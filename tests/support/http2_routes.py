"""풀이 받은 요청을 세는 pytest 플러그인 — ``-p tests.support.http2_routes`` (#867).

기존 테스트를 HTTP/2를 켠 채 돌릴 때 켠 값이 엔진까지 닿았는지 본다. 세지 않으면 풀이 한 번도 안
만들어지거나 요청이 풀로 가지 않아도 모두 통과한다.
"""

import core.engine.http2_route as route_module
from core.engine.multiplex import CurlMultiplexPool, MultiplexResponse

LINE = "HTTP2-ROUTES"  # 끝에 찍는 줄의 머리 — 뒤에 연 풀 수와 풀이 응답한 GET 수가 온다

_opened: list[None] = []
_answered: list[None] = []


class _CountedPool(CurlMultiplexPool):
    def __init__(self, **options: object) -> None:
        super().__init__(**options)  # type: ignore[arg-type]
        _opened.append(None)

    def get(self, url: str, **options: object) -> object:  # type: ignore[override]
        response = super().get(url, **options)  # type: ignore[arg-type]
        if isinstance(response, MultiplexResponse):  # 스레드별 전송이 대신 받은 것은 세지 않는다
            _answered.append(None)
        return response


def pytest_configure() -> None:
    """엔진이 여는 풀을 세는 풀로 바꾼다."""
    route_module.CurlMultiplexPool = _CountedPool  # type: ignore[misc]


def pytest_terminal_summary(terminalreporter: object) -> None:
    """연 풀 수와 풀이 응답한 GET 수를 한 줄로 찍는다."""
    terminalreporter.write_line(  # type: ignore[attr-defined]
        f"{LINE} {len(_opened)} {len(_answered)}"
    )
