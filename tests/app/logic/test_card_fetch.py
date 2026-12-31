"""카드의 HTTP 받기가 보내는 요청 — 시간제한 · 쿠키 · 실패 처리 (#716).

네트워크 자리는 대역 세션이 맡고, 함수는 테스트 스레드에서 바로 부른다. 재시도 · 같은 주소 합치기는
tests/app/gui/test_card_image_retry.py가 잰다.
"""

import pytest
import requests

import app.viewmodels.card_fetch as fetch_module

URL = "https://media.invalid/file"
TIMEOUT = (5, 15)  # 초 — (연결, 읽기)


class _Response:
    """응답 대역 — 상태 코드 · content-length · 본문."""

    def __init__(self, status: int = 200, length: int = 0, content: bytes = b"") -> None:
        self.status_code = status
        self.headers = {"content-length": str(length)}
        self.content = content
        self.closed = False

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error")

    def close(self) -> None:
        self.closed = True


class _Session:
    """세션 대역 — 메서드마다 정해 둔 결과를 내고 받은 요청의 인자를 적는다."""

    def __init__(self, **outcomes: _Response | Exception) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def _answer(self, method: str, url: str, kwargs: dict[str, object]) -> _Response:
        self.calls.append((method, url, kwargs))
        outcome = self.outcomes[method]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def head(self, url: str, **kwargs: object) -> _Response:
        return self._answer("head", url, kwargs)

    def get(self, url: str, **kwargs: object) -> _Response:
        return self._answer("get", url, kwargs)


class _Card:
    """`MainCall` 대역 — 넘어온 이름과 인자를 적는다."""

    def __init__(self) -> None:
        self.received: list[tuple[object, ...]] = []

    def __call__(self, name: str, *args: object) -> None:
        self.received.append((name, *args))


def _use(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    monkeypatch.setattr(fetch_module, "get_thread_session", lambda: session)


def test_size_requests_carry_only_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """HEAD가 크기를 주지 않으면 HEAD · GET 두 요청 모두 시간제한을 싣고 쿠키를 싣지 않아야 한다.

    HEAD content-length 0, GET content-length 1048576
    -> HEAD(timeout), GET(stream, timeout), 카드에 크기 글 한 번, GET 응답 닫힘
    """
    got = _Response(length=1048576)
    session = _Session(head=_Response(length=0), get=got)
    _use(monkeypatch, session)
    card = _Card()
    fetch_module.fetch_rep_size(card, 2, URL)
    assert session.calls == [
        ("head", URL, {"timeout": TIMEOUT}),
        ("get", URL, {"stream": True, "timeout": TIMEOUT}),
    ]
    assert card.received == [("_repSizeFetched", 2, "1.00 MB", URL)]
    assert got.closed


@pytest.mark.parametrize(
    "outcome", [_Response(status=404, length=10), requests.ReadTimeout("read timed out")]
)
def test_failed_size_request_sends_nothing_to_the_card(
    monkeypatch: pytest.MonkeyPatch, outcome: _Response | Exception
) -> None:
    """크기 조회가 404나 시간 초과로 실패하면 예외 없이 끝나고 카드에 아무것도 넘기지 않아야 한다."""
    _use(monkeypatch, _Session(head=outcome))
    card = _Card()
    fetch_module.fetch_rep_size(card, 0, URL)
    assert card.received == []


def test_image_request_carries_only_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """이미지 요청은 시간제한을 싣고 쿠키를 싣지 않아야 한다.

    GET 200, 본문 b"png"
    -> GET(timeout), 기다리는 카드에 본문 한 번
    """
    session = _Session(get=_Response(content=b"png"))
    _use(monkeypatch, session)
    card = _Card()
    monkeypatch.setattr(fetch_module, "_image_waiters", {URL: [(card, "thumbnail", 62)]})
    fetch_module._fetch_image(URL)
    assert session.calls == [("get", URL, {"timeout": TIMEOUT})]
    assert card.received == [("_imageFetched", "thumbnail", b"png", URL, 62)]
