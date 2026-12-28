"""켜져 있는 앱과 새로 켠 앱이 주고받는 통로 (#917).

켜져 있는 앱은 로컬 서버(``QLocalServer`` — Windows는 named pipe, 그 밖은 Unix 소켓)로 답한다. **답은 메인
스레드의 이벤트 루프가 한다** — 화면이 멈춘 앱은 답하지 못하므로, 답이 없으면 응답하지 않는 앱이다. 서버
이름은 실행마다 새로 짓고 잠금 파일에 적는다. 충돌한 앱이 남긴 소켓이나 다른 프로그램의 이름과 겹치지 않는다.

새로 켠 앱은 Qt 없이 연결한다(``meet_running_app``). 창을 띄울 일이 없는 때 ``QApplication``을 만들지 않아야
빨리 끝나고, macOS Dock에 아이콘이 더 생기지 않는다.

주고받는 글은 JSON 한 줄씩이다. 요청 ``{"request": "open" | "quit", "version": …}``, 답 ``{"answer": "shown" |
"different" | "quitting", "version": …, "downloading": …}``. 버전이 다른 앱끼리도 쓰므로 모르는 칸은 무시한다.
"""

import json
import logging
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol

from PySide6.QtCore import QObject

from app.system.instance_lock import Holder, InstanceLock
from app.system.platform_adapter import allow_foreground
from app.system.process_identity import ProcessMark, end_group_after, end_process, is_running

logger = logging.getLogger(__name__)

# 켜져 있는 앱의 답을 기다리는 한도(초) — 카드를 많이 되살릴 때 화면이 7 ~ 8초 멈출 수 있어 그보다 길게 둔다
ANSWER_SECONDS = 10.0
# 켜지는 중인 앱이 서버를 적을 때까지 기다리는 한도(초) — 느린 디스크에서 창이 뜨기까지의 시간
STARTING_SECONDS = 30.0
# 정상 종료를 부탁한 뒤 끝나기를 기다리는 한도(초) — 받던 것을 멈추고 엔진을 끝내는 한도의 합보다 길다
QUIT_SECONDS = 30.0
FORCE_SECONDS = 10.0  # 강제로 끝낸 앱이 사라지기를 기다리는 한도(초)
ENGINE_SECONDS = 3.0  # 앱을 끝낸 뒤 엔진이 스스로 끝나기를 기다리는 한도(초). 넘으면 끝낸다
_POLL_SECONDS = 0.05  # 잠금 · 답을 되풀이해 보는 간격(초)
_LINE_LIMIT = 4096  # 한 줄의 상한(바이트) — 넘으면 우리 앱의 글이 아니다


# ============ 켜져 있는 앱 ============


class RunningWindow(Protocol):
    """켜져 있는 앱이 요청을 받아 하는 일 — 화면 쪽(``app/views/running_instance.py``)이 만든다."""

    def show(self) -> bool:
        """창을 앞으로 가져온다. 이미 닫힌 창이면 False."""

    def downloading(self) -> bool:
        """받는 중인지."""

    def quit(self) -> None:
        """묻지 않고 정상 종료를 시작한다. 바로 돌아온다."""


class InstanceServer(QObject):
    """새로 켠 앱의 요청에 답하는 로컬 서버 — 메인 스레드에서 만들고 이벤트 루프에서 답한다."""

    def __init__(self, window: RunningWindow, version: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        # 이 라이브러리를 불러오지 못하는 시스템에서도 앱은 켜져야 한다 — 부르는 쪽이 ImportError를 잡는다
        from PySide6.QtNetwork import QLocalServer

        self._window = window
        self._version = version
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._onConnection)

    def listen(self) -> str:
        """듣기를 시작하고 연결할 전체 이름을 돌려준다. 시작하지 못하면 빈 글."""
        if not self._server.listen(f"cvdv2-{uuid.uuid4().hex[:16]}"):
            logger.warning("Could not open the instance server: %s", self._server.errorString())
            return ""
        return self._server.fullServerName()

    def close(self) -> None:
        """듣기를 끝낸다 — 앱이 끝날 때 부른다."""
        self._server.close()

    def _onConnection(self) -> None:
        while (client := self._server.nextPendingConnection()) is not None:
            _Caller(client, self._answer)

    def _answer(self, request: dict) -> tuple[dict | None, Callable[[], None] | None]:
        """요청 하나의 답과, 답을 보낸 뒤 할 일. 답하지 않을 요청이면 (None, None)."""
        kind = request.get("request")
        if kind == "quit":
            logger.info("Another start (%s) asked this app to quit", request.get("version"))
            return {"answer": "quitting", "version": self._version}, self._window.quit
        if kind != "open":
            return None, None
        if request.get("version") != self._version:
            logger.info("Another version (%s) was started", request.get("version"))
            downloading = self._window.downloading()
            answer = {"answer": "different", "version": self._version, "downloading": downloading}
            return answer, None
        logger.info("The app was started again — bringing this window to the front")
        if not self._window.show():
            return None, None
        return {"answer": "shown", "version": self._version}, None


class _Caller(QObject):
    """연결 하나 — 요청 한 줄을 읽어 답하고 끊는다. 소켓의 자식이라 소켓과 함께 지워진다."""

    def __init__(
        self,
        client: QObject,
        answer: Callable[[dict], tuple[dict | None, Callable[[], None] | None]],
    ) -> None:
        super().__init__(client)
        self._client = client
        self._answer = answer
        self._done = False
        client.setReadBufferSize(_LINE_LIMIT)
        client.disconnected.connect(client.deleteLater)
        client.readyRead.connect(self._read)
        self._read()  # 연결을 받기 전에 이미 온 글은 readyRead를 다시 내지 않는다

    def _read(self) -> None:
        if self._done:
            return
        if not self._client.canReadLine():
            if self._client.bytesAvailable() >= _LINE_LIMIT:
                self._finish()
            return
        request = _parse(bytes(self._client.readLine().data()))
        answer, after = self._answer(request) if request is not None else (None, None)
        if answer is not None:
            self._client.write(_line(answer))
            self._client.flush()
        self._finish()
        if after is not None:
            after()

    def _finish(self) -> None:
        self._done = True
        self._client.disconnectFromServer()


def _line(values: dict) -> bytes:
    return json.dumps(values).encode("utf-8") + b"\n"


def _parse(line: bytes) -> dict | None:
    """JSON 한 줄을 읽는다. 객체가 아니면 None."""
    try:
        values = json.loads(line)
    except ValueError:
        return None
    return values if isinstance(values, dict) else None


# ============ 새로 켠 앱 ============


class Choices(Protocol):
    """새로 켠 앱이 사용자에게 묻는 안내 창 — 화면 쪽이 만든다."""

    def replace_version(self, running: Holder, version: str, downloading: bool) -> bool:
        """켜져 있는 앱의 버전이 다르다 — 끝내고 이 버전으로 켤지."""

    def end_silent(self, running: Holder | None) -> bool:
        """켜져 있는 앱이 응답하지 않는다 — 끝내고 새로 켤지."""

    def cannot_end(self, running: Holder | None) -> None:
        """켜져 있는 앱을 끝내지 못했다고 알린다."""


class _Kind(Enum):
    FREE = auto()  # 켜져 있던 앱이 끝나 이 앱이 잠금을 얻었다
    SHOWN = auto()  # 켜져 있는 창이 앞으로 왔다
    DIFFERENT = auto()  # 버전이 다르다
    QUITTING = auto()  # 정상 종료를 시작했다
    SILENT = auto()  # 한도 안에 답하지 않았다
    REPLACED = auto()  # 끝내기로 한 앱은 끝났고 다른 실행이 잠금을 얻었다


@dataclass(frozen=True)
class _Outcome:
    kind: _Kind
    holder: Holder | None = None  # 답한 앱의 정보. 답이 없으면 마지막으로 읽은 켜져 있는 앱의 정보
    downloading: bool = False


_ANSWERS = {"shown": _Kind.SHOWN, "different": _Kind.DIFFERENT, "quitting": _Kind.QUITTING}


def meet_running_app(lock: InstanceLock, version: str, choices: Choices) -> bool:
    """이미 켜져 있는 앱에 연결해 이 실행을 계속할지 정한다. 잠금을 얻지 못했을 때 부른다.

    기다리는 동안에도 잠금을 되풀이해 본다 — 켜져 있던 앱이 끝나는 중이었으면(방금 닫고 다시 켠 때) 묻지
    않고 이어서 켠다. 사용자가 끝내기로 한 앱에만 종료를 요청한다 — 그 사이 다른 실행이 잠금을 얻었으면 그
    앱에 처음부터 다시 연결한다.

    Returns:
        True면 이 앱이 잠금을 얻었으니 계속 켠다. False면 이 실행을 끝낸다
    """
    outcome = _ask(lock, "open", version)
    while True:
        logger.info("Running app: %s", outcome.kind.name)
        if outcome.kind is _Kind.FREE:
            return True
        if outcome.kind is _Kind.DIFFERENT and outcome.holder is not None:
            if not choices.replace_version(outcome.holder, version, outcome.downloading):
                return False
            outcome = _ask_to_quit(lock, version, outcome.holder)
        elif outcome.kind is _Kind.REPLACED:
            outcome = _ask(lock, "open", version)
        elif outcome.kind is _Kind.SILENT:
            if not choices.end_silent(outcome.holder):
                return False
            now = lock.holder()
            if now is not None and (
                outcome.holder is None or now.process != outcome.holder.process
            ):
                outcome = _ask(lock, "open", version)  # 묻는 사이 다른 실행이 켜졌다
                continue
            if not _force_end(lock, version, now or outcome.holder):
                choices.cannot_end(outcome.holder)
                return False
            # 다른 실행이 잠금을 먼저 얻었으면 그 앱에 연결한다
            outcome = _ask(lock, "open", version)
        else:
            return False


def _ask(
    lock: InstanceLock, request: str, version: str, only: ProcessMark | None = None
) -> _Outcome:
    """켜져 있는 앱에 요청하고 답을 기다린다 — 한도가 지나면 ``SILENT``다.

    Args:
        only: 이 프로세스에만 요청한다. 다른 앱이 잠금을 쥐고 있으면 요청하지 않고 ``REPLACED``다.
            서버 이름은 실행마다 달라, 읽은 정보의 프로세스가 맞으면 연결하는 앱도 그 앱이다
    """
    deadline = time.monotonic() + STARTING_SECONDS
    server_seen = False
    exchange: _Exchange | None = None
    holder: Holder | None = None
    # 지금 연결한 앱 — 답한 뒤 잠금을 쥔 앱이 바뀌어도 답은 이 앱의 것이다
    asked: Holder | None = None
    while time.monotonic() < deadline:
        if lock.claim(version):
            return _Outcome(_Kind.FREE)
        holder = lock.holder() or holder
        if only is not None and holder is not None and holder.process != only:
            return _Outcome(_Kind.REPLACED, holder)
        if exchange is None and holder is not None and holder.server:
            if not server_seen:
                server_seen = True
                deadline = time.monotonic() + ANSWER_SECONDS
            allow_foreground(holder.process.pid)
            asked = holder
            exchange = _Exchange(holder.server, {"request": request, "version": version})
        if exchange is not None and exchange.ended.is_set():
            answer = exchange.answer or {}
            kind = _ANSWERS.get(str(answer.get("answer")))
            if kind is not None:
                return _Outcome(kind, asked, bool(answer.get("downloading")))
            exchange = None  # 연결하지 못했거나 답 없이 끊겼다 — 끝나는 중일 수 있어 다시 해 본다
        time.sleep(_POLL_SECONDS)
    return _Outcome(_Kind.SILENT, holder)


def _ask_to_quit(lock: InstanceLock, version: str, leaving: Holder) -> _Outcome:
    """사용자가 끝내기로 한 앱에 종료를 요청하고, 그 앱이 끝나 잠금을 얻을 때까지 기다린다.

    한도가 지나면 ``SILENT``, 다른 실행이 잠금을 먼저 얻으면 ``REPLACED``다.
    """
    outcome = _ask(lock, "quit", version, leaving.process)
    if outcome.kind is not _Kind.QUITTING:
        return outcome
    deadline = time.monotonic() + QUIT_SECONDS
    while not lock.claim(version):
        now = lock.holder()
        if now is not None and now.process != leaving.process:
            return _Outcome(_Kind.REPLACED, now)
        if time.monotonic() >= deadline:
            return _Outcome(_Kind.SILENT, leaving)
        time.sleep(_POLL_SECONDS)
    return _Outcome(_Kind.FREE)


def _force_end(lock: InstanceLock, version: str, holder: Holder | None) -> bool:
    """응답하지 않는 앱과 그 엔진을 강제로 끝낸다. 그 앱이 끝났으면 True.

    잠금 파일에 적힌 pid와 시작 시각이 모두 맞는 프로세스만 끝낸다. 아니면 아무것도 끝내지 않는다. 엔진은
    잠금을 얻기 전에 정리한다 — 잠금을 얻으면 엔진 기록을 덮어쓰고, 다른 실행이 잠금을 먼저 얻어도 엔진은
    남지 않아야 한다.
    """
    if holder is None:
        return lock.claim(version)
    engines = [engine for engine in holder.engines if is_running(engine)]
    logger.warning("Ending the app that does not respond: pid %d", holder.process.pid)
    if end_process(holder.process):
        gone = _wait_gone(holder.process, FORCE_SECONDS)
    else:  # 묻는 사이 스스로 끝났거나 끝낼 권한이 없다 — 잠금으로 가린다
        now = lock.holder()
        gone = lock.claim(version) or (now is not None and now.process != holder.process)
    if not gone:
        logger.warning("Could not end the app that does not respond")
        return False
    last = lock.holder()
    if last is not None and last.process == holder.process:  # 정보를 읽은 뒤에 띄운 엔진
        engines += [e for e in last.engines if e not in engines and is_running(e)]
    for engine in engines:
        end_group_after(engine, ENGINE_SECONDS)
    return True


def _wait_gone(process: ProcessMark, seconds: float) -> bool:
    """프로세스가 끝날 때까지 기다린다. 한도 안에 끝나면 True."""
    deadline = time.monotonic() + seconds
    while is_running(process):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_SECONDS)
    return True


class _Exchange:
    """요청 하나를 보내고 답 한 줄을 받는 스레드 — 멈춘 앱에 연결해도 부른 쪽은 막히지 않는다."""

    def __init__(self, server: str, request: dict) -> None:
        self.answer: dict | None = None
        self.ended = threading.Event()
        self._server = server
        self._request = _line(request)
        threading.Thread(target=self._run, name="InstanceExchange", daemon=True).start()

    def _run(self) -> None:
        try:
            line = self._over_pipe() if sys.platform == "win32" else self._over_socket()
            self.answer = _parse(line)
        except OSError as e:
            logger.debug("Could not reach the running app: %s", type(e).__name__)
        finally:
            self.ended.set()

    def _over_pipe(self) -> bytes:
        with open(self._server, "r+b", buffering=0) as pipe:
            pipe.write(self._request)
            return _read_line(pipe.read)

    def _over_socket(self) -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(self._server)
            client.sendall(self._request)
            return _read_line(client.recv)


def _read_line(read: Callable[[int], bytes | None]) -> bytes:
    """줄 바꿈 문자나 끝이 올 때까지 읽는다."""
    line = b""
    while not line.endswith(b"\n") and len(line) < _LINE_LIMIT:
        part = read(_LINE_LIMIT)
        if not part:
            break
        line += part
    return line
