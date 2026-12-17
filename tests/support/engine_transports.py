"""경계 테스트의 엔진 전송 고르기 — 같은 프로세스 큐 전송 또는 자식 전송의 줄 통로 (#825).

경계 테스트는 엔진 쪽 서비스를 대역으로 바꾸고 테스트가 그 대역의 콜백을 부른다. 대역은 테스트
프로세스 안에 있어야 하므로, 자식 전송 회차는 엔진 호스트를 이 프로세스의 스레드에 두고 앱 쪽과
엔진 쪽을 OS 파이프 둘로 잇는다. 앱 쪽은 제품의 ``ChildProcessTransport``를, 엔진 쪽은 엔진 프로세스와
같은 ``engine_process.serve``를 그대로 쓴다 — 줄 쓰기 · 읽기(UTF-8 · ``\\n``) · ``hello``/``ready``가
제품과 같다. 프로세스를 띄우는 일(실행 명령 · 잡 객체 · 표준 오류 파일)은
``tests/app/logic/test_engine_process.py``가 실제 자식 프로세스로 잰다.

환경 변수 ``CVDV2_TEST_ENGINE_TRANSPORT``가 ``child``면 자식 전송 회차다. 없으면 같은 프로세스다.
"""

import os
from collections.abc import Callable

from app.download.child_transport import ChildProcessTransport
from app.download.engine_client import EngineTransport, InProcessTransport
from app.download.engine_process import serve
from core.services.engine_host import EngineHost, TaskLogger

TRANSPORT_ENV = "CVDV2_TEST_ENGINE_TRANSPORT"  # "child"면 경계 테스트가 자식 전송의 줄 통로로 돈다
CHILD = "child"  # TRANSPORT_ENV에서 자식 전송 회차를 고르는 값


class PipeEngineTransport(ChildProcessTransport):
    """자식 전송의 줄 통로 — 엔진 호스트는 이 프로세스의 스레드, 앱 쪽과는 OS 파이프로 잇는다.

    ``InProcessTransport(service, logger_factory=...)``와 같은 꼴로 만든다.
    """

    def __init__(
        self,
        service: object,
        *,
        logger_factory: Callable[[], TaskLogger] | None = None,
    ) -> None:
        command_read, command_write = os.pipe()
        notice_read, notice_write = os.pipe()
        self.host: EngineHost = serve(
            service,
            os.fdopen(command_read, "rb"),
            os.fdopen(notice_write, "wb"),
            logger_factory=logger_factory,
        )
        super().__init__(os.fdopen(command_write, "wb"), os.fdopen(notice_read, "rb"))


def child_round() -> bool:
    """이번 실행이 자식 전송 회차인지."""
    return os.environ.get(TRANSPORT_ENV) == CHILD


def engine_transport() -> Callable[..., EngineTransport]:
    """이번 회차의 전송 클래스 — ``(service, logger_factory=...)``로 만든다."""
    return PipeEngineTransport if child_round() else InProcessTransport
