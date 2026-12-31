"""조회 요청이 429(Too Many Requests)로 거절됐을 때의 다시 보내기 (#934).

서버 대신 정해 둔 응답을 차례로 돌려주는 가짜 세션을 쓴다. 기다림은 실제로 쉬지 않고 시간만 적는다.
"""

import json
import logging
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
import requests

import app.network as network
from app.network import RATE_LIMIT_WAITS, RETRY_AFTER_LIMIT, NetworkManager
from core.chzzk.metadata_service import MetadataError, fetch_content

WAIT = 5  # 스레드 하나를 기다리는 한도(초)
IN_KEY = "test-in-key"
MANIFEST = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet mimeType="video/mp4">
<Representation id="1" bandwidth="1000" width="1920" height="1080"><BaseURL>https://v.invalid/1</BaseURL>
</Representation></AdaptationSet></Period></MPD>"""
VIDEO_INFO = json.dumps({"content": {"videoId": "id", "inKey": IN_KEY, "videoTitle": "제목"}})


def _response(
    status: int = 200, text: str = "", retry_after: str | None = None
) -> requests.Response:
    """상태 코드 · 본문 · Retry-After를 정한 응답."""
    response = requests.Response()
    response.status_code = status
    response._content = text.encode()
    response.encoding = "utf-8"
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


class _Session:
    """응답을 차례대로 돌려주는 가짜 세션 — 마지막 응답은 되풀이한다."""

    def __init__(self, *responses: requests.Response) -> None:
        self._responses = list(responses)
        self.calls = 0

    def get(self, _url: str, **_kwargs: object) -> requests.Response:
        self.calls += 1
        return self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]


class _Clock:
    """`_closing` 대역 — 쉬지 않고 기다리라고 한 시간을 적는다. 앱은 끝나지 않는다."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        return False


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """기다리는 시간을 적고, 무작위로 더하는 시간은 0으로 둔다."""
    clock = _Clock()
    monkeypatch.setattr(network, "_closing", clock)
    monkeypatch.setattr(network.random, "uniform", lambda low, _high: low)
    return clock


@pytest.fixture
def closing(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """테스트만의 종료 표시 — 켠 것이 다른 테스트에 남지 않는다."""
    event = threading.Event()
    monkeypatch.setattr(network, "_closing", event)
    yield event
    event.set()


def _use(monkeypatch: pytest.MonkeyPatch, *responses: requests.Response) -> _Session:
    session = _Session(*responses)
    monkeypatch.setattr(network, "_session", session)
    return session


CALLS: dict[str, tuple[Callable[[], object], str]] = {
    "video-info": (lambda: NetworkManager.get_video_info("1", {}), VIDEO_INFO),
    "dash": (lambda: NetworkManager.get_video_dash_manifest("id", IN_KEY, {}), MANIFEST),
    "sea": (lambda: NetworkManager.get_video_sea_manifest("id", IN_KEY, {}), MANIFEST),
    "frame-rates": (lambda: NetworkManager.get_video_frame_rates("id", IN_KEY, {}), MANIFEST),
}


@pytest.mark.parametrize("name", CALLS)
def test_rate_limited_request_is_sent_again(
    name: str, monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """영상 정보 · 매니페스트 요청이 429를 받으면 기다렸다가 다시 보내 그 응답을 써야 한다.

    429 두 번 뒤 200 -> 예외 없음, 요청 3번, 기다림 [1.0, 2.0]
    """
    call, text = CALLS[name]
    session = _use(monkeypatch, _response(429), _response(429), _response(text=text))

    call()

    assert session.calls == 3
    assert clock.waits == [1.0, 2.0]


@pytest.mark.parametrize("name", CALLS)
def test_rate_limited_request_gives_up(
    name: str, monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """429가 계속되면 정한 횟수만 다시 보내고 HTTPError로 실패해야 한다.

    늘 429 -> HTTPError(응답 429), 요청 4번, 기다림 [1.0, 2.0, 4.0]
    """
    session = _use(monkeypatch, _response(429))

    with pytest.raises(requests.HTTPError) as error:
        CALLS[name][0]()

    assert error.value.response.status_code == 429
    assert session.calls == 4
    assert clock.waits == [1.0, 2.0, 4.0]


@pytest.mark.parametrize("name", CALLS)
@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
def test_other_status_is_not_sent_again(
    name: str, status: int, monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """429가 아닌 오류 상태면 다시 보내지 않고 바로 HTTPError로 실패해야 한다.

    401 · 403 · 404 · 500 · 503 -> HTTPError, 요청 1번, 기다림 없음
    """
    session = _use(monkeypatch, _response(status))

    with pytest.raises(requests.HTTPError):
        CALLS[name][0]()

    assert session.calls == 1
    assert clock.waits == []


@pytest.mark.parametrize(
    ("told", "expected"),
    [
        ("3", 3.0),
        ("0", 0.0),
        ("3600", RETRY_AFTER_LIMIT),
        ("Thu, 01 Jan 1970 00:00:00 GMT", 0.0),
        ("Thu, 01 Jan 1970 00:00:00 -0000", 0.0),
        ("", RATE_LIMIT_WAITS[0]),
        ("soon", RATE_LIMIT_WAITS[0]),
        ("-5", RATE_LIMIT_WAITS[0]),
        ("Thu, 01 Jan 99999999999 00:00:00 GMT", RATE_LIMIT_WAITS[0]),  # 연도가 C int를 넘는다
    ],
)
def test_retry_after_sets_the_wait(
    told: str, expected: float, monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """429에 Retry-After가 있으면 그 시간을 상한까지 기다리고, 읽을 수 없는 값이면 정한 간격을 써야 한다.

    초 · 상한을 넘는 초 · 지난 날짜 · 빈 값 · 글자 · 음수 · 범위를 넘는 연도 -> 기다림 == expected
    """
    _use(monkeypatch, _response(429, retry_after=told), _response(text=MANIFEST))

    NetworkManager.get_video_dash_manifest("id", IN_KEY)

    assert clock.waits == [expected]


@pytest.mark.parametrize("error", [ValueError, OverflowError])
def test_unreadable_date_uses_the_set_wait(
    error: type[Exception], monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """표준 라이브러리가 Retry-After 날짜를 읽다 예외를 내면 정한 간격을 기다렸다 다시 보내야 한다.

    parsedate_to_datetime이 ValueError · OverflowError(Python 3.13.10) -> 기다림 [1.0]
    """

    def broken(_value: str) -> datetime:
        raise error("year is out of range")

    monkeypatch.setattr(network, "parsedate_to_datetime", broken)
    _use(monkeypatch, _response(429, retry_after="date"), _response(text=MANIFEST))

    NetworkManager.get_video_dash_manifest("id", IN_KEY)

    assert clock.waits == [1.0]


def test_retry_after_date_is_the_time_left(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    """Retry-After가 앞으로 올 날짜면 그때까지 남은 시간을 기다려야 한다.

    지금부터 6초 뒤의 HTTP 날짜(초 단위로 잘림) -> 기다림 4 ~ 6초
    """
    until = format_datetime(datetime.now(UTC) + timedelta(seconds=6), usegmt=True)
    _use(monkeypatch, _response(429, retry_after=until), _response(text=MANIFEST))

    NetworkManager.get_video_dash_manifest("id", IN_KEY)

    assert len(clock.waits) == 1
    assert 4 <= clock.waits[0] <= 6


@pytest.mark.parametrize("told", [None, "0", "3"])
def test_waits_are_spread(told: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """함께 거절된 요청의 기다림은 서로 달라야 하고 정한 시간보다 짧지 않아야 한다.

    429 → 200을 20번, Retry-After 없음 · 0 · 3 -> 서로 다른 기다림 20개, 모두 정한 시간 이상
    """
    clock = _Clock()
    monkeypatch.setattr(network, "_closing", clock)
    for _ in range(20):
        _use(monkeypatch, _response(429, retry_after=told), _response(text=MANIFEST))
        NetworkManager.get_video_dash_manifest("id", IN_KEY)

    assert len(set(clock.waits)) == 20
    assert min(clock.waits) >= (RATE_LIMIT_WAITS[0] if told is None else float(told))


def test_closing_the_app_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch, closing: threading.Event
) -> None:
    """기다리는 중에 앱이 끝나면 다시 보내지 않고 바로 429로 실패해야 한다.

    Retry-After 10초로 기다리는 조회 스레드, stop_waiting_for_retries()
    -> 스레드가 5초 안에 끝남, HTTPError, 요청 1번
    """
    session = _use(monkeypatch, _response(429, retry_after="10"))
    waiting = threading.Event()
    errors: list[Exception] = []
    real_wait = closing.wait

    def wait(seconds: float) -> bool:
        waiting.set()
        return real_wait(seconds)

    monkeypatch.setattr(closing, "wait", wait)

    def look() -> None:
        try:
            NetworkManager.get_video_dash_manifest("id", IN_KEY)
        except requests.HTTPError as error:
            errors.append(error)

    worker = threading.Thread(target=look, daemon=True)
    worker.start()
    try:
        assert waiting.wait(WAIT), "전제: 조회가 기다리고 있다"
        network.stop_waiting_for_retries()
        worker.join(WAIT)
        assert not worker.is_alive()
    finally:  # 검사가 실패해도 대역이 되돌려지기 전에 스레드를 끝낸다
        closing.set()
        worker.join(WAIT)

    assert len(errors) == 1
    assert session.calls == 1


def test_lookup_fails_with_the_same_message_after_giving_up(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """영상을 조회하는 동안 매니페스트가 끝까지 429면 지금까지와 같은 문구 키로 실패해야 한다.

    영상 정보 200, 매니페스트 늘 429 -> message_key == "Failed to fetch video information"
    """
    _use(monkeypatch, _response(text=VIDEO_INFO), _response(429))

    with pytest.raises(MetadataError) as error:
        fetch_content("https://chzzk.naver.com/video/1", {}, "downloads", api=NetworkManager)

    assert error.value.message_key == "Failed to fetch video information"


def test_retry_log_has_no_key(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """429로 다시 보낼 때의 로그에는 차례가 남고 inKey는 없어야 한다.

    429 → 200 -> app.network의 INFO 1건, "(1/3)" 있음, inKey 없음
    """
    _use(monkeypatch, _response(429), _response(text=MANIFEST))

    with caplog.at_level(logging.INFO):
        NetworkManager.get_video_dash_manifest("id", IN_KEY)

    messages = [r.getMessage() for r in caplog.records if r.name == "app.network"]
    assert len(messages) == 1
    assert "(1/3)" in messages[0]
    assert IN_KEY not in caplog.text
