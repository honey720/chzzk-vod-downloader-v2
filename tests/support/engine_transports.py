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
HOST_END_SECONDS = 5.0  # 통로를 닫을 때 호스트가 끝나기를 기다리는 한도(초)
OPEN_PIPES: list["PipeEngineTransport"] = []  # 이 테스트가 만들고 아직 닫지 않은 줄 통로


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
        self._engine_ends = (os.fdopen(command_read, "rb"), os.fdopen(notice_write, "wb"))
        self._client_notices = os.fdopen(notice_read, "rb")
        self.host: EngineHost = serve(service, *self._engine_ends, logger_factory=logger_factory)
        super().__init__(os.fdopen(command_write, "wb"), self._client_notices)
        OPEN_PIPES.append(self)

    def shut(self) -> None:
        """파이프 네 끝을 닫는다 — 명령 EOF로 호스트를 끝내고, 통지 EOF로 대리의 읽기 스레드를 끝낸다."""
        self.close(timeout=HOST_END_SECONDS)
        self.host.join(HOST_END_SECONDS)
        for stream in (*self._engine_ends, self._client_notices):
            try:
                stream.close()
            except OSError:
                pass


def shut_open_pipes() -> None:
    """이 테스트가 만든 줄 통로를 모두 닫는다 — 파이프 디스크립터가 테스트 뒤에 쌓이지 않게."""
    while OPEN_PIPES:
        OPEN_PIPES.pop().shut()


def child_round() -> bool:
    """이번 실행이 자식 전송 회차인지."""
    return os.environ.get(TRANSPORT_ENV) == CHILD


def engine_transport() -> Callable[..., EngineTransport]:
    """이번 회차의 전송 클래스 — ``(service, logger_factory=...)``로 만든다."""
    return PipeEngineTransport if child_round() else InProcessTransport
