"""풀이 받은 요청을 세는 pytest 플러그인 — ``-p tests.support.http2_routes`` (#867).

기존 테스트를 HTTP/2를 켠 채 돌릴 때 켠 값이 엔진까지 닿았는지 본다. 세지 않으면 풀이 한 번도 안
만들어지거나 요청이 풀로 가지 않아도 모두 통과한다.

기존 테스트가 받기 모듈에 꽂은 가짜 세션은 ``SegmentRoute.get``을 거치지 않는다. 전환한 뒤 가짜 세션으로
보낸 요청은 HTTP/1.1 요청이므로, 그 요청이 실패하면 전송에 대신 알린다 (#869).
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager

import core.engine.http2_route as route_module
import core.engine.transport as transport_module
from core.engine.multiplex import CurlMultiplexPool, MultiplexResponse
from core.engine.transport import TransferWatch, Transport, TransportResponse

LINE = "HTTP2-ROUTES"  # 끝에 찍는 줄의 머리 — 뒤에 연 풀 수와 풀이 응답한 GET 수가 온다

_opened: list[None] = []
_answered: list[None] = []

# 작업자의 지금 시도 — http1_unseen은 전환한 뒤 시작했고 아직 전송의 get을 거치지 않았는가
_attempt = threading.local()
_watching = transport_module.watching


class _CountedPool(CurlMultiplexPool):
    def __init__(self, **options: object) -> None:
        super().__init__(**options)  # type: ignore[arg-type]
        _opened.append(None)

    def get(self, url: str, **options: object) -> object:  # type: ignore[override]
        response = super().get(url, **options)  # type: ignore[arg-type]
        if isinstance(response, MultiplexResponse):  # 스레드별 전송이 대신 받은 것은 세지 않는다
            _answered.append(None)
        return response


class _ToldRoute(route_module.SegmentRoute):
    """가짜 세션으로 보낸 HTTP/1.1 요청이 실패한 것도 아는 전송."""

    def get(self, url: str, **options: object) -> TransportResponse:  # type: ignore[override]
        _attempt.http1_unseen = False
        return super().get(url, **options)  # type: ignore[arg-type]

    def settle_failure(self, *args: object) -> float | None:  # type: ignore[override]
        if getattr(_attempt, "http1_unseen", False):
            self._http1_tried = True
        return super().settle_failure(*args)  # type: ignore[arg-type]


@contextmanager
def _told_watching(route: Transport | None = None) -> Iterator[TransferWatch]:
    """작업자의 시도 하나가 전환한 뒤 시작했는지 적고 ``watching``을 건다."""
    _attempt.http1_unseen = isinstance(route, _ToldRoute) and route.switch_reason() is not None
    try:
        with _watching(route) as watch:
            yield watch
    finally:
        _attempt.http1_unseen = False


def pytest_configure() -> None:
    """엔진이 여는 풀과 전송을 이 파일의 것으로 바꾼다."""
    route_module.CurlMultiplexPool = _CountedPool  # type: ignore[misc]
    route_module.SegmentRoute = _ToldRoute  # type: ignore[misc]
    transport_module.watching = _told_watching


def pytest_terminal_summary(terminalreporter: object) -> None:
    """연 풀 수와 풀이 응답한 GET 수를 한 줄로 찍는다."""
    terminalreporter.write_line(  # type: ignore[attr-defined]
        f"{LINE} {len(_opened)} {len(_answered)}"
    )
