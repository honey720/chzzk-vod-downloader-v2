"""GitHub의 최신 정식 릴리즈를 읽고 지금 버전보다 새것인지 가린다 (#919).

읽기만 한다 — 내려받거나 설치하지 않는다. 이 모듈은 Qt를 모른다. 워커 스레드에서 부른다
(app/viewmodels/update_check.py).

요청은 치지직 요청에 쓰는 세션(core/engine/session.py)을 쓰지 않고 부를 때마다 새 세션으로 보낸다. 쿠키 · 토큰 ·
앱 버전 · 기기를 구분하는 값은 싣지 않는다.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

import requests
from urllib3.exceptions import ReadTimeoutError

REPOSITORY = "honey720/chzzk-vod-downloader-v2"
# 초안 · 프리릴리즈(rc)를 뺀 최신 릴리즈 하나를 돌려주는 주소
LATEST_RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
RELEASE_PAGE = f"https://github.com/{REPOSITORY}/releases/tag/"  # 뒤에 태그가 붙는다
REQUEST_TIMEOUT = (5, 10)  # 연결 · 읽기 제한 시간(초) — 응답은 작은 JSON 하나다
REQUEST_HEADERS = {
    # GitHub API는 User-Agent가 없는 요청을 거절한다 — 앱 이름만 적고 버전은 적지 않는다
    "User-Agent": "chzzk-vod-downloader-v2",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

_FINAL_TAG = re.compile(r"v([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})")  # 정식 릴리즈 태그
# 앱 버전 — 뒤에 `-rc1` · `+dev.<커밋>`이 붙을 수 있다(config.get_app_version)
_APP_VERSION = re.compile(r"([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})([-+].*)?")


class CheckFailure(StrEnum):
    """확인하지 못한 까닭."""

    OFFLINE = "offline"  # 서버에 연결하지 못했다
    TIMEOUT = "timeout"  # 제한 시간 안에 답이 오지 않았다
    RATE_LIMIT = "rate_limit"  # GitHub의 요청 제한에 걸렸다
    BAD_ANSWER = "bad_answer"  # 답을 읽을 수 없다


class ReleaseCheckError(Exception):
    """최신 릴리즈를 읽지 못했다 — `failure`가 까닭이다."""

    def __init__(self, failure: CheckFailure, detail: str) -> None:
        """
        Args:
            failure: 화면에 보일 까닭
            detail: 로그에 남길 글 — 주소 · 응답 본문을 담지 않는다
        """
        super().__init__(detail)
        self.failure = failure


@dataclass(frozen=True)
class Release:
    """정식 릴리즈 하나."""

    version: str  # 태그에서 v를 뺀 버전 — "2.13.0"
    page: str  # 릴리즈 페이지 주소 — 이 저장소의 릴리즈인지 확인한 것


def _no_credentials(request: requests.PreparedRequest) -> requests.PreparedRequest:
    """인증을 붙이지 않는다 — 주지 않으면 requests가 사용자의 netrc 파일에서 GitHub 토큰을 찾아 싣는다."""
    return request


def fetch_latest_release() -> Release:
    """GitHub에서 최신 정식 릴리즈를 읽는다. 네트워크를 기다리므로 메인 스레드에서 부르지 않는다.

    리다이렉트를 따라가지 않는다 — 200이 아니면 읽을 수 없는 답이다.

    Raises:
        ReleaseCheckError: 연결 실패 · 시간 초과 · 요청 제한 · 읽을 수 없는 답
    """
    try:
        with requests.Session() as session:
            response = session.get(
                LATEST_RELEASE_API,
                headers=REQUEST_HEADERS,
                auth=_no_credentials,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
    except requests.Timeout as error:  # ConnectTimeout은 ConnectionError이기도 하다 — 먼저 본다
        raise ReleaseCheckError(CheckFailure.TIMEOUT, type(error).__name__) from error
    except requests.ConnectionError as error:
        # 본문을 읽다가 시간이 넘으면 requests가 ReadTimeoutError를 ConnectionError로 감싼다
        body_timeout = bool(error.args) and isinstance(error.args[0], ReadTimeoutError)
        failure = CheckFailure.TIMEOUT if body_timeout else CheckFailure.OFFLINE
        raise ReleaseCheckError(failure, type(error).__name__) from error
    except requests.RequestException as error:
        raise ReleaseCheckError(CheckFailure.BAD_ANSWER, type(error).__name__) from error
    if _is_rate_limited(response):
        raise ReleaseCheckError(CheckFailure.RATE_LIMIT, f"HTTP {response.status_code}")
    if response.status_code != 200:
        raise ReleaseCheckError(CheckFailure.BAD_ANSWER, f"HTTP {response.status_code}")
    try:
        answer = response.json()
    except ValueError as error:
        raise ReleaseCheckError(CheckFailure.BAD_ANSWER, "not JSON") from error
    return parse_release(answer)


def _is_rate_limited(response: requests.Response) -> bool:
    """요청 제한 응답인지 — 429이거나, 403에 남은 요청 0 · 다시 시도할 때가 적혀 있다."""
    if response.status_code == 429:
        return True
    return response.status_code == 403 and (
        response.headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in response.headers
    )


def parse_release(answer: object) -> Release:
    """GitHub의 릴리즈 응답(JSON)을 `Release`로 바꾼다.

    정식 태그(`vX.Y.Z`)가 아니거나, 프리릴리즈 · 초안이거나, 페이지 주소가 이 저장소의 그 태그 페이지가 아니면
    읽을 수 없는 답으로 본다.

    Raises:
        ReleaseCheckError: 읽을 수 없는 답
    """
    if not isinstance(answer, dict):
        raise ReleaseCheckError(CheckFailure.BAD_ANSWER, "not an object")
    tag = answer.get("tag_name")
    if not isinstance(tag, str) or _FINAL_TAG.fullmatch(tag) is None:
        raise ReleaseCheckError(CheckFailure.BAD_ANSWER, "not a final release tag")
    if answer.get("prerelease") is not False or answer.get("draft") is not False:
        raise ReleaseCheckError(CheckFailure.BAD_ANSWER, "prerelease or draft")
    if answer.get("html_url") != RELEASE_PAGE + tag:
        raise ReleaseCheckError(CheckFailure.BAD_ANSWER, "release page is not in this repository")
    return Release(version=tag.removeprefix("v"), page=RELEASE_PAGE + tag)


def is_newer(latest: str, current: str) -> bool:
    """정식 버전 `latest`가 지금 앱 버전 `current`보다 새것인지 — 자리마다 수로 비교한다.

    `current`가 rc나 개발 버전(`2.13.0-rc1` · `2.13.0+dev.…`)이면 같은 번호의 정식을 새것으로 본다. 어느 한쪽을
    읽을 수 없으면 거짓이다.
    """
    new, now = _APP_VERSION.fullmatch(latest), _APP_VERSION.fullmatch(current)
    if new is None or now is None:
        return False
    new_numbers = tuple(int(part) for part in new.groups()[:3])
    now_numbers = tuple(int(part) for part in now.groups()[:3])
    if new_numbers == now_numbers:
        return now.group(4) is not None
    return new_numbers > now_numbers
