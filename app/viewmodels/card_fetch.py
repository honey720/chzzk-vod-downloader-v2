"""카드가 쓰는 HTTP 받기 — 해상도 크기 조회와 썸네일 · 채널 이미지 받기 (#716).

카드(`app/widgets/card.py`)는 뷰라서 core의 HTTP 세션을 직접 부르지 않고 이 모듈을 부른다. 이 모듈은
위젯을 모른다 — 결과는 `MainCall`이 메인 스레드에서 카드의 시그널로 넘긴다.
"""

import logging
import threading
import time

import requests

from app.network import REQUEST_TIMEOUT
from app.system.thread_handoff import MainCall
from app.viewmodels import card_text
from core.engine.session import get_thread_session

logger = logging.getLogger(__name__)


def fetch_rep_size(card: MainCall, index: int, base_url: str) -> None:
    """해상도 하나의 파일 크기를 조회해 카드에 넘긴다 — 워커 스레드 (#168 · #564).

    네트워크만 담당한다 — 위젯 · 아이템 반영은 카드의 `_onRepSizeFetched`(메인 스레드)가 한다.
    카드는 `MainCall`로만 가리킨다. 조회 실패는 조용히 "Checking..."으로 남긴다(기존 동작).
    세그먼트 방식(m3u8 · hls_aes)은 크기를 미리 알 수 없어 부르지 않는다(#731).
    """
    try:
        resp = get_thread_session().head(base_url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        size = int(resp.headers.get("content-length", 0))
        if size == 0:
            resp = get_thread_session().get(base_url, stream=True, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            size = int(resp.headers.get("content-length", 0))
            resp.close()
        size_text = card_text.size_text(size)
    except Exception:
        return
    card("_repSizeFetched", index, size_text, base_url)


# 이미지 받기의 일시 실패 뒤 다시 받기 전에 쉬는 시간(초) — DNS 조회가 잠깐 실패한 경우를
# 넘기는 정도로 짧게 둔다(#704). 모듈 전역을 호출 시점에 조회하므로 테스트에서 monkeypatch 가능하다
IMAGE_RETRY_DELAY = 1.0

# 한 번 다시 받는 일시 실패 — DNS 조회 · 연결 실패(ConnectionError)와 시간 초과(Timeout)(#704).
# HTTP 상태 오류(4xx · 5xx)는 HTTPError라 여기에 들지 않는다
_TRANSIENT_IMAGE_ERRORS = (requests.ConnectionError, requests.Timeout)

# 받는 중인 이미지 주소 → 결과를 기다리는 (카드, 종류, 높이) 목록(#704). 같은 주소를 동시에 부르는
# 카드(같은 채널의 채널 이미지 등)는 요청 하나의 결과를 나눠 받는다. 받기가 끝나면 주소를 뺀다
_image_waiters: dict[str, list[tuple[MainCall, str, int]]] = {}
_image_waiters_lock = threading.Lock()  # _image_waiters를 메인 · 워커 스레드가 함께 고친다


def _get_image_bytes(url: str) -> bytes:
    """이미지 바이트를 받는다. 일시 실패면 `IMAGE_RETRY_DELAY`초 쉬고 한 번만 다시 받는다 (#704).

    Raises:
        Exception: 다시 받아도 실패했거나 일시 실패가 아닌 실패(4xx 등). 호출자가 로그를 남긴다
    """
    try:
        return _get_image_once(url)
    except _TRANSIENT_IMAGE_ERRORS as e:
        logger.debug(f"Retrying image load from {url} once: {e}")
    time.sleep(IMAGE_RETRY_DELAY)
    return _get_image_once(url)


def _get_image_once(url: str) -> bytes:
    """이미지 요청을 한 번 보내 본문을 돌려준다. 4xx · 5xx면 HTTPError를 던진다."""
    response = get_thread_session().get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.content


def _fetch_image(url: str) -> None:
    """이미지 바이트를 받아 그 주소를 기다리는 카드 모두에 넘긴다 — 워커 스레드 (#168 · #564 · #704).

    QPixmap 생성 · 스케일 · setPixmap은 GUI 스레드 전용이라 여기서 하지 않는다. 디코드 이후는
    카드의 `_onImageFetched`(메인 스레드)가 한다. 카드는 `MainCall`로만 가리킨다. 실패하면 카드에
    아무것도 넘기지 않아 라벨이 기본 이미지로 남고, 로그는 주소마다 한 줄이다.
    """
    data: bytes | None = None
    try:
        data = _get_image_bytes(url)
    except Exception as e:
        logger.error(f"Error loading image from {url}: {e}")
    with _image_waiters_lock:
        waiters = _image_waiters.pop(url, [])
    if data is None:
        return
    for card, kind, max_height in waiters:
        card("_imageFetched", kind, data, url, max_height)


def request_image(card: MainCall, kind: str, url: str, max_height: int) -> None:
    """카드가 주소의 이미지를 기다리게 하고, 그 주소를 받는 중이 아니면 받기를 시작한다 (#704).

    같은 주소를 받는 중이면 요청을 더 보내지 않는다 — 결과는 받는 중인 요청이 함께 넘긴다.
    """
    with _image_waiters_lock:
        waiting = _image_waiters.get(url)
        if waiting is not None:
            waiting.append((card, kind, max_height))
            return
        _image_waiters[url] = [(card, kind, max_height)]
    try:
        threading.Thread(target=_fetch_image, args=(url,), daemon=True).start()
    except RuntimeError:
        # 스레드를 못 띄우면 그 주소를 뺀다 — 남기면 뒤에 같은 주소를 부르는 카드가 기다리기만 한다
        with _image_waiters_lock:
            _image_waiters.pop(url, None)
        raise
