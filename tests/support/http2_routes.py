"""열린 HTTP/2 전송을 세는 pytest 플러그인 — ``-p tests.support.http2_routes`` (#867).

기존 테스트를 HTTP/2를 켠 채 돌릴 때, 켠 값이 엔진까지 닿아 풀이 실제로 만들어졌는지 본다. 세지 않으면
풀이 한 번도 안 만들어져도 모두 통과한다.
"""

import core.engine.http2_route as route_module

LINE = "HTTP2-ROUTES"  # 끝에 찍는 줄의 머리 — 뒤에 연 전송 수가 온다

_opened: list[object] = []
_open = route_module._open


def _counted(model: object) -> route_module.SegmentRoute | None:
    route = _open(model)  # type: ignore[arg-type]
    if route is not None:
        _opened.append(None)
    return route


def pytest_configure() -> None:
    """전송을 여는 함수를 세는 것으로 바꾼다."""
    route_module._open = _counted


def pytest_terminal_summary(terminalreporter: object) -> None:
    """연 전송 수를 한 줄로 찍는다."""
    terminalreporter.write_line(f"{LINE} {len(_opened)}")  # type: ignore[attr-defined]
