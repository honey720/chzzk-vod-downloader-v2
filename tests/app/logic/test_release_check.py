"""최신 정식 릴리즈 읽기 · 버전 비교 (#919) — 요청은 requests 어댑터에서 대역이 받는다."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import requests
from urllib3.exceptions import ReadTimeoutError

from app.system import release_check
from app.system.release_check import CheckFailure, Release, ReleaseCheckError, is_newer
from core.engine import session as chzzk_session

# 제품 상수를 쓰지 않고 따로 적는다
API = "https://api.github.com/repos/honey720/chzzk-vod-downloader-v2/releases/latest"
PAGES = "https://github.com/honey720/chzzk-vod-downloader-v2/releases/tag/"


def _answer(**changes: object) -> dict:
    """GitHub 최신 릴리즈 응답에서 앱이 읽는 칸 — 정식 v2.13.0."""
    answer = {
        "tag_name": "v2.13.0",
        "html_url": PAGES + "v2.13.0",
        "draft": False,
        "prerelease": False,
    }
    return answer | changes


def _response(
    body: object, status: int = 200, headers: dict[str, str] | None = None
) -> requests.Response:
    """본문이 `body`인 응답 — 글이면 그대로, 아니면 JSON으로 담는다."""
    response = requests.Response()
    response.status_code = status
    response._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    response.headers.update(headers or {})
    return response


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[requests.PreparedRequest]]:
    """요청에 정해 둔 응답 · 예외로 답하게 하는 함수 — 나간 요청이 쌓이는 목록을 돌려준다."""

    def answer_with(outcome: requests.Response | Exception) -> list[requests.PreparedRequest]:
        sent: list[requests.PreparedRequest] = []

        def send(
            self: requests.adapters.HTTPAdapter, request: requests.PreparedRequest, **_: object
        ) -> requests.Response:
            sent.append(request)
            if isinstance(outcome, Exception):
                raise outcome
            outcome.request, outcome.url = request, request.url
            return outcome

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
        return sent

    return answer_with


# ============ 요청 ============


def test_the_request_carries_no_cookie_token_or_app_version(
    github: Callable[..., list[requests.PreparedRequest]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """최신 릴리즈 요청은 GET 하나이고 정해 둔 헤더 말고는 아무것도 실리지 않아야 한다.

    치지직 세션에 쿠키가 들어 있고 netrc에 GitHub 토큰이 있음
    -> 요청 1개, 주소 = 최신 릴리즈 API, 본문 없음, 헤더 여섯(Cookie · Authorization 없음)
    """
    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.github.com login someone password placeholder\n", "utf-8")
    monkeypatch.setenv("NETRC", str(netrc))
    assert requests.utils.get_netrc_auth(API) is not None, "전제 — requests가 이 netrc를 읽는다"
    shared = requests.Session()
    shared.cookies.set("NID_AUT", "placeholder")
    monkeypatch.setattr(chzzk_session, "_session", shared)
    monkeypatch.setattr("app.network._session", shared)
    monkeypatch.setattr(chzzk_session, "get_thread_session", lambda: shared)
    sent = github(_response(_answer()))

    release_check.fetch_latest_release()

    [request] = sent
    assert (request.method, request.url, request.body) == ("GET", API, None)
    headers = dict(request.headers)
    headers.pop("Accept-Encoding")  # 설치된 압축 모듈에 따라 다르다
    assert headers == {
        "User-Agent": "chzzk-vod-downloader-v2",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Connection": "keep-alive",
    }


def test_a_final_release_is_read(github: Callable[..., list]) -> None:
    """정식 릴리즈 응답이면 v를 뺀 버전과 릴리즈 페이지 주소를 돌려줘야 한다.

    tag_name v2.13.0 -> version 2.13.0, page = 이 저장소의 v2.13.0 페이지
    """
    github(_response(_answer()))
    assert release_check.fetch_latest_release() == Release("2.13.0", PAGES + "v2.13.0")


@pytest.mark.parametrize(
    ("outcome", "failure"),
    [
        (requests.ConnectionError("x"), CheckFailure.OFFLINE),
        (requests.ConnectTimeout("x"), CheckFailure.TIMEOUT),
        (requests.ReadTimeout("x"), CheckFailure.TIMEOUT),
        (requests.exceptions.ContentDecodingError("x"), CheckFailure.BAD_ANSWER),
        (_response({}, 429), CheckFailure.RATE_LIMIT),
        (_response({}, 403, {"X-RateLimit-Remaining": "0"}), CheckFailure.RATE_LIMIT),
        (_response({}, 403, {"Retry-After": "60"}), CheckFailure.RATE_LIMIT),
        (_response({}, 403), CheckFailure.BAD_ANSWER),
        (_response({}, 404), CheckFailure.BAD_ANSWER),
        (_response(_answer(), 500), CheckFailure.BAD_ANSWER),
        (_response("<html>"), CheckFailure.BAD_ANSWER),
    ],
    ids=[
        "offline",
        "connect-timeout",
        "read-timeout",
        "broken-body",
        "429",
        "403-no-requests-left",
        "403-retry-after",
        "403-other",
        "404",
        "500",
        "not-json",
    ],
)
def test_a_failed_request_reports_why(
    github: Callable[..., list],
    outcome: requests.Response | Exception,
    failure: CheckFailure,
) -> None:
    """요청이 실패하면 까닭을 담은 ReleaseCheckError 하나로 올려야 한다.

    연결 실패 · 시간 초과 · 요청 제한 · 그 밖의 상태 · JSON이 아닌 본문 -> failure = 매개변수
    """
    github(outcome)
    with pytest.raises(ReleaseCheckError) as caught:
        release_check.fetch_latest_release()
    assert caught.value.failure is failure


def test_a_timeout_while_reading_the_body_is_a_timeout(github: Callable[..., list]) -> None:
    """헤더를 받은 뒤 본문을 읽다가 시간이 넘으면 연결 실패가 아니라 시간 초과여야 한다.

    200 헤더 뒤 본문 읽기에서 urllib3 ReadTimeoutError -> TIMEOUT
    """

    class SlowBody:
        """본문을 읽으면 시간 초과가 나는 응답 원본."""

        def stream(self, *_: object, **__: object) -> Iterator[bytes]:
            raise ReadTimeoutError(None, API, "Read timed out.")

        def release_conn(self) -> None: ...

        def close(self) -> None: ...

    response = requests.Response()
    response.status_code = 200
    response.raw = SlowBody()
    github(response)
    with pytest.raises(ReleaseCheckError) as caught:
        release_check.fetch_latest_release()
    assert caught.value.failure is CheckFailure.TIMEOUT


def test_a_redirect_is_not_followed(github: Callable[..., list]) -> None:
    """리다이렉트 응답이면 다른 주소로 요청하지 않고 읽을 수 없는 답으로 봐야 한다.

    301 Location https://example.invalid/ -> 요청 1개, BAD_ANSWER
    """
    sent = github(_response("", 301, {"Location": "https://example.invalid/"}))
    with pytest.raises(ReleaseCheckError) as caught:
        release_check.fetch_latest_release()
    assert caught.value.failure is CheckFailure.BAD_ANSWER
    assert [request.url for request in sent] == [API]


@pytest.mark.parametrize(
    "answer",
    [
        _answer(tag_name="v2.13.0-rc1", html_url=PAGES + "v2.13.0-rc1"),
        _answer(tag_name="nightly", html_url=PAGES + "nightly"),
        _answer(tag_name=None),
        _answer(prerelease=True),
        _answer(draft=True),
        {"tag_name": "v2.13.0", "html_url": PAGES + "v2.13.0"},
        _answer(html_url="https://example.invalid/releases/tag/v2.13.0"),
        _answer(html_url="https://github.com/someone/other/releases/tag/v2.13.0"),
        _answer(html_url=PAGES + "v2.12.0"),
        _answer(html_url=None),
        [],
        None,
    ],
    ids=[
        "rc-tag",
        "other-tag",
        "no-tag",
        "prerelease",
        "draft",
        "no-flags",
        "other-host",
        "other-repository",
        "other-tag-page",
        "no-page",
        "list",
        "null",
    ],
)
def test_an_answer_that_is_not_our_final_release_is_rejected(
    github: Callable[..., list], answer: object
) -> None:
    """이 저장소의 정식 릴리즈가 아닌 응답이면 읽을 수 없는 답으로 봐야 한다.

    rc · 초안 · 모르는 태그 · 다른 저장소의 주소 · 다른 태그의 주소 · 객체가 아님 -> BAD_ANSWER
    """
    github(_response(answer))
    with pytest.raises(ReleaseCheckError) as caught:
        release_check.fetch_latest_release()
    assert caught.value.failure is CheckFailure.BAD_ANSWER


# ============ 버전 비교 ============


@pytest.mark.parametrize(
    ("latest", "current", "newer"),
    [
        ("2.13.0", "2.12.2", True),
        ("2.13.0", "2.9.7", True),  # 글로 비교하면 "2.9.7"이 크다
        ("2.9.7", "2.13.0", False),
        ("2.12.10", "2.12.9", True),
        ("3.0.0", "2.99.99", True),
        ("2.13.0", "2.13.0", False),
        ("2.12.2", "2.13.0", False),
        ("2.13.0", "2.13.0-rc1", True),
        ("2.13.0", "2.13.0+dev.3-gabc1234", True),
        ("2.13.0", "2.13.0+dev", True),
        ("2.13.0", "2.13.0-rc2+dev.gabc1234", True),
        ("2.12.2", "2.13.0-rc1", False),
        ("2.12.2", "2.13.0+dev.3-gabc1234", False),
        ("2.13.1", "2.13.0-rc1", True),
        ("2.13.0", "unknown", False),
        ("nightly", "2.13.0", False),
    ],
)
def test_is_newer_compares_the_numbers(latest: str, current: str, newer: bool) -> None:
    """정식 버전의 번호가 더 크거나, 번호가 같고 지금 앱이 rc · 개발 버전일 때만 새것이어야 한다.

    (최신, 지금) -> 새것인지 = 매개변수, 읽을 수 없는 버전 -> False
    """
    assert is_newer(latest, current) is newer
