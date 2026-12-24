"""자식 프로세스 전송 — 엔진을 같은 실행 파일의 ``--engine`` 자식으로 띄워 표준 입출력으로 줄을 주고받는다 (#825).

앱은 늘 이 전송으로 받는다. 엔진을 띄우지 못해도 같은 프로세스 전송(``InProcessTransport``)으로 바꾸지
않는다 — 그 카드를 엔진이 죽었을 때와 같은 실패로 끝내고 다음 제출이 다시 띄운다. 환경 변수
``CVDV2_ENGINE_PROCESS=0``은 테스트 · 개발에서 같은 프로세스 전송을 쓰는 스위치다.

- 명령은 UTF-8, 줄 바꿈 문자 LF(``\\n``)로 쓴다. 텍스트 쓰기의 줄 바꿈 문자 변환을 끈다(``newline="\\n"``) — 켜
  두면 Windows에서 ``\\r\\n``이 된다(설계 11.2-1)
- 띄우자마자 ``hello``를 보내고, 첫 통지로 ``ready``를 기다린다. 프로토콜 번호(``protocol``)가 다르면 그 엔진은
  쓰지 않는다 — ``unusable``을 세우고 읽기는 끝(``None``)을 돌려준다. 대리가 엔진을 끝내고 죽음으로 처리한다
- 엔진의 표준 오류는 데이터 폴더 ``logs/engine-stderr.log``로 받는다. 파이프로 받고 읽지 않으면
  파이프가 차서 엔진이 멈춘다(설계 11.1 #16)
- 엔진은 앱과 함께 끝난다: Windows는 앱의 잡 객체에 넣고(``end_with_parent`` — ffmpeg와 같은 잡),
  어느 OS든 앱이 끝나면 명령 파이프가 닫혀 엔진이 EOF를 받고 끝난다
- macOS · Linux는 엔진을 새 세션 · 프로세스 그룹으로 띄우고(``start_new_session``), 강제로 끝낼
  때(terminate · kill) 그 그룹 전체에 신호를 보낸다(``os.killpg``) — 엔진이 띄운 ffmpeg와 Linux
  onefile 부트스트랩 아래의 실제 엔진도 함께 끝난다 (#832). 새 세션이라 터미널의 Ctrl+C(SIGINT)는
  엔진에 닿지 않는다 — 엔진은 앱이 끝날 때 명령 파이프 EOF로 끝난다
- 그룹이 있는 엔진은 끝난 것을 회수하지 않고 본다(``os.waitid``의 ``WNOWAIT``). 엔진이 스스로
  끝났으면 그룹에 남은 ffmpeg를 kill한 뒤 회수한다 — 회수하기 전에는 그룹 id(= 엔진 pid)가 다시
  쓰이지 않아 다른 그룹에 신호가 가지 않는다. 회수는 끝내기 잠금 안에서만 한다 (#836)
- JSON으로 보낼 수 없는 옆 넘기기(``handover``)는 없다
- 명령은 쓰기 스레드가 쓴다(``send``는 큐에 넣고 바로 돌아온다). 엔진이 명령을 읽지 않아 파이프가
  차도 부른 스레드(메인)가 막히지 않는다 (#825)
- 앱이 엔진을 끝낼 때(``close`` · ``kill``)는 ``closing``을 먼저 세운다 — 대리는 그 뒤의 EOF를 엔진의
  죽음으로 세지 않는다. 끝나지 않으면 ``terminate`` → ``KILL_WAIT_SECONDS`` 뒤 ``kill``(설계 3.3)
- 엔진마다 충돌 기록 파일을 하나 예약해 ``--crash-file``로 넘긴다 (#885). 엔진이 끝나면 따로 띄운 스레드가
  기록을 읽어 ``on_crashed``로 넘기고 파일을 정리한다 — 저장소가 답하지 않아도 끝 처리가 기다리지 않는다
- 엔진이 죽었는지(EOF · ``exited``) · 멈췄는지(heartbeat)를 가리는 일은 대리(``EngineClient``)가 한다
"""

import io
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import BinaryIO

import config.config as config
from app.download.engine_process import CRASH_FILE_FLAG, DATA_DIR_FLAG, ENGINE_FLAG, ENGINE_KIND
from app.system.crash_files import BUSY_SECONDS, CrashFile
from core.models.engine_wire import (
    PROTOCOL,
    HeartbeatNotice,
    HelloCommand,
    ReadyNotice,
    WireError,
    decode,
    encode,
)
from core.utils.ffmpeg import end_with_parent

logger = logging.getLogger(__name__)

ENGINE_PROCESS_ENV = "CVDV2_ENGINE_PROCESS"  # "0"이면 같은 프로세스 전송 — 테스트 · 개발용
ENGINE_STDERR_NAME = "engine-stderr.log"  # 엔진 표준 오류를 받는 파일 — 데이터 폴더 logs/ 안
# Windows CreateProcess 플래그 — 콘솔 프로그램(소스 실행의 python.exe)이어도 콘솔 창을 띄우지 않는다
_CREATE_NO_WINDOW = 0x08000000
# 엔진을 끝낼 때 스스로 끝나기를 기다리는 한도(초). 넘으면 terminate한다
CLOSE_WAIT_SECONDS = 2.0
# terminate 뒤 끝나기를 기다리는 한도(초). 넘으면 kill한다(설계 3.3 — 오너 12-16 J694-3)
KILL_WAIT_SECONDS = 2.0
# 앱을 닫을 때 충돌 기록 파일의 정리를 기다리는 한도(초). 넘으면 다음 시작이 정리한다 (#885)
SETTLE_WAIT_SECONDS = 1.0
# 회수하지 않고 엔진의 끝을 되풀이해 볼 때 쉬는 시간의 처음 값 · 상한(초) — Popen.wait와 같다
_PEEK_FIRST_SECONDS = 0.0005
_PEEK_MAX_SECONDS = 0.05
# Nuitka로 컴파일한 실행 파일인지 — Nuitka는 컴파일한 모듈에 __compiled__를 둔다
_COMPILED = "__compiled__" in globals()
# 이 실행을 띄운 실행 파일 — 불러올 때 절대 경로로 굳힌다. 컴파일한 실행 파일의 sys.executable은
# 실행 파일이 아니다(macOS standalone에서 없는 「MacOS/python」을 가리킴 — runner build-run으로 확인)
_LAUNCHED_AS = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else sys.executable
# 소스 실행의 진입 파일 — 저장소 루트의 CVDv2.py
_ENTRY_SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "CVDv2.py"
)


def engine_process_enabled() -> bool:
    """엔진을 자식 프로세스로 띄울지 돌려준다 — 환경 변수가 ``0``일 때만 False."""
    return os.environ.get(ENGINE_PROCESS_ENV) != "0"


def engine_command(data_dir: str) -> list[str]:
    """엔진 프로세스를 띄울 명령 — 이 실행과 같은 실행 파일에 ``--engine --data-dir``을 붙인다.

    컴파일한 실행 파일은 그 실행 파일 자체(``sys.argv[0]``)를 띄운다 — ``sys.executable``은 실행
    파일이 아니다. 소스 실행은 인터프리터로 ``CVDv2.py``를 띄운다. onefile 실행 파일에서 무엇이
    맞는지는 실행 파일로 확인한다(설계 11.2-3).
    """
    if _COMPILED:
        return [_LAUNCHED_AS, ENGINE_FLAG, DATA_DIR_FLAG, data_dir]
    return [sys.executable, _ENTRY_SCRIPT, ENGINE_FLAG, DATA_DIR_FLAG, data_dir]


class ChildProcessTransport:
    """자식 프로세스(또는 테스트의 파이프) 전송 — 명령 줄을 쓰고 통지 줄을 읽는다.

    ``launch``가 엔진 프로세스를 띄운다. 생성자는 바이트 스트림 둘만 받는다 — 테스트는 파이프 끝을
    넘겨 같은 줄 처리(인코딩 · 줄 바꿈 문자 · hello/ready)를 탄다.
    """

    handover = None  # JSON 밖으로 넘기는 것이 없다
    heartbeats = True  # 엔진 호스트가 heartbeat를 보낸다 — 대리가 멈춤을 잰다

    def __init__(
        self,
        commands: BinaryIO,
        notices: BinaryIO,
        process: subprocess.Popen | None = None,
    ) -> None:
        """스트림에 줄 처리를 붙이고 ``hello``를 보낸다.

        Args:
            commands: 엔진의 명령 입력에 이어진 쓰기 스트림
            notices: 엔진의 통지 출력에 이어진 읽기 스트림
            process: 띄운 엔진 프로세스. 테스트의 파이프면 None
        """
        self.process = process
        # 엔진이 자기 프로세스 그룹의 맨 앞이다(그룹 id = pid) — 강제로 끝낼 때 그룹에 신호를 보낸다.
        # ``launch``가 macOS · Linux에서 세운다 (#832)
        self.own_group = False
        # 끝내기(close · kill)를 한 번에 하나만 — ■과 앱 닫기가 같은 엔진을 함께 끝내도 엔진 회수와
        # 그룹 신호의 차례가 섞이지 않게 (#832)
        self._end_lock = threading.Lock()
        # ■의 kill이 불렸다 — 잠금을 기다리기 전에 세운다. 먼저 잠금을 쥔 close가 엔진을 회수하면 이
        # 표시를 보고 그룹에 남은 프로세스를 kill한다 (#832)
        self._kill_requested = False
        # 엔진이 스스로 끝났다(앱이 끝내기 전의 통지 EOF · 프로세스 끝) — 누가 회수하든 그 전에
        # 그룹에 남은 프로세스를 kill한다 (#836)
        self._died = False
        # ``_died``와 ``closing``은 먼저 선 쪽이 이긴다 — 이 잠금 안에서만 세운다 (#885)
        self._verdict_lock = threading.Lock()
        # 앱이 엔진을 끝내는 중이다 — 그 뒤의 EOF는 엔진의 죽음이 아니다. 대리가 읽는다
        self.closing = False
        # 통지 EOF 뒤 강제로 끝내도 엔진의 끝을 확인하지 못했다 — 대리가 다시 끝낸다 (#836)
        self.unended = False
        # 이 엔진만 쓰는 충돌 기록 파일 — ``launch``가 세운다. 정리를 맡은 스레드가 가져가면 None (#885)
        self._crash_file: CrashFile | None = None
        self._settler: threading.Thread | None = None  # 충돌 기록을 넘기고 파일을 정리하는 스레드
        # 충돌 기록(가려진 글)을 받을 콜백 — 대리가 세운다. 정리 스레드에서 불린다 (#885)
        self.on_crashed: Callable[[str], None] | None = None
        self.unusable = False  # 프로토콜 번호가 달라 쓰지 않는 엔진이다 — 대리가 끝낸다
        # newline="\n" — LF를 OS 줄 바꿈 문자로 바꾸지 않는다(Windows에서 "\r\n"이 되지 않게)
        self._commands = io.TextIOWrapper(
            commands, encoding="utf-8", newline="\n", write_through=True
        )
        self._notices = io.TextIOWrapper(notices, encoding="utf-8", errors="replace", newline="\n")
        # 쓸 명령 줄 — 쓰기 스레드가 꺼내 쓴다. None은 다 썼으니 파이프를 닫으라는 표시다
        self._outbox: queue.Queue[str | None] = queue.Queue()
        self._write_failed = False  # 쓰기가 실패했다 — 그 뒤의 줄은 버린다
        self._writer = threading.Thread(
            target=self._write_loop, name="EngineChild-writer", daemon=True
        )
        self._writer.start()
        self.ready: ReadyNotice | None = None  # 엔진이 hello에 답한 ready. 받기 전에는 None
        self.send(
            encode(
                HelloCommand(
                    protocol=PROTOCOL,
                    app_version=config.get_app_version(),
                    parent_pid=os.getpid(),
                )
            )
        )

    @classmethod
    def launch(
        cls, data_dir: str, *, command: Sequence[str] | None = None
    ) -> "ChildProcessTransport":
        """엔진 프로세스를 띄워 전송을 만든다. 엔진 대리가 첫 제출 때 부른다.

        Args:
            data_dir: 앱이 정한 데이터 폴더 — 엔진에 ``--data-dir``로 넘기고, 그 ``logs/``에
                엔진 표준 오류 파일을 둔다
            command: 띄울 명령. None이면 ``engine_command(data_dir)``. 테스트가 바꿔 넣는다

        Raises:
            OSError: 프로세스를 띄우지 못했을 때
        """
        logs_dir = os.path.join(data_dir, "logs")
        os.makedirs(logs_dir, exist_ok=True)
        argv = list(command) if command is not None else engine_command(data_dir)
        windows = sys.platform == "win32"
        flags = _CREATE_NO_WINDOW if windows else 0
        crash_file = _reserve_crash_file(logs_dir)
        if crash_file is not None:
            argv += [CRASH_FILE_FLAG, crash_file.path]
        try:
            with open(os.path.join(logs_dir, ENGINE_STDERR_NAME), "wb") as stderr_file:
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=stderr_file,
                    creationflags=flags,
                    # macOS · Linux: 새 세션 = 엔진 pid를 id로 하는 새 프로세스 그룹. 엔진이 띄운 ffmpeg도
                    # 이 그룹에 든다 — 강제로 끝낼 때 그룹째 끝낸다 (#832)
                    start_new_session=not windows,
                )
        except OSError:
            if crash_file is not None:
                crash_file.settle(crashed=False)
            raise
        joined = end_with_parent(process)
        logger.info(
            "엔진 프로세스를 띄웠다: pid %d · 앱과 함께 끝내기 %s",
            process.pid,
            "걸림" if joined else "안 걸림(명령 파이프 EOF로 끝남)",
        )
        transport = cls(process.stdin, process.stdout, process)
        transport.own_group = not windows
        transport._crash_file = crash_file
        return transport

    def send(self, line: str) -> None:
        """명령 줄 하나를 쓰기 큐에 넣는다 — 기다리지 않는다 (#825).

        엔진이 명령을 읽지 않아(멈춤) 파이프가 차도 부른 스레드(메인)는 막히지 않는다. 쓰기가
        이미 실패했거나 닫는 중이면 버린다.
        """
        if self._write_failed:
            return
        self._outbox.put(line)

    def receive(self) -> str | None:
        """통지 줄 하나를 기다려 읽는다. EOF거나 엔진의 프로토콜 번호가 다르면 None.

        첫 통지는 ``ready``여야 한다 — 그 전에 온 줄은 버린다. ``ready``는 돌려주지 않고
        ``self.ready``에 둔다.

        앱이 끝내지 않은 엔진의 EOF면 엔진이 띄운 프로세스를 끝낸 뒤 돌려준다(``_end_dead_engine``) —
        대리가 실패를 알려 다음 제출이 같은 파일을 쓰기 전에 남은 ffmpeg를 끝낸다 (#836).
        """
        while True:
            raw = self._notices.readline()
            if not raw:
                # 파이프를 닫기 전에 적는다 — 그 사이 close가 엔진을 회수해도 그룹을 정리하게
                died = self._mark_died()
                self._release()
                if died:
                    self._end_dead_engine()
                    self._settle_crash_file()
                return None
            line = raw.rstrip("\n")
            if self.ready is not None:
                return line
            if not self._greet(line):
                return None

    def _release(self) -> None:
        """통지 EOF — 통지 파이프를 닫고 쓰기 스레드를 끝낸다(명령 파이프도 닫힌다) (#825).

        엔진이 끝났으니 더 주고받을 것이 없다. 죽은 엔진마다 파이프 · 쓰기 스레드가 남지 않게 한다.
        읽기 스레드만 부른다 — 통지 파이프를 읽는 스레드가 하나뿐이다.
        """
        self._outbox.put(None)
        try:
            self._notices.close()
        except (OSError, ValueError):
            pass

    def exited(self) -> bool:
        """엔진 프로세스가 끝났는지. 테스트의 파이프(프로세스 없음)는 늘 False.

        엔진이 스스로 끝났으면 그룹에 남은 프로세스를 kill하고 회수한다. 앱이 끝내는 중
        (``closing``)이면 회수하지 않는다 — ``close`` · ``kill``이 회수한다. 다른 스레드가 끝내기
        잠금을 쥐고 있으면 기다리지 않는다 — 그쪽이 ``_died``를 보고 정리한다 (#836).
        """
        if self.process is None or not self._ended():
            return False
        # 끝난 것을 본 뒤에 closing을 읽는다 — 앱이 끝낸 엔진을 스스로 끝난 것으로 보지 않게
        if not self._mark_died():
            return True
        if self.own_group:
            if self._end_lock.acquire(blocking=False):
                try:
                    self._reap()
                finally:
                    self._end_lock.release()
        self._settle_crash_file()
        return True

    def _mark_died(self) -> bool:
        """엔진이 스스로 끝난 것으로 적는다. 앱이 먼저 끝내기 시작했으면 적지 않고 False (#885)."""
        with self._verdict_lock:
            if self.closing:
                return False
            self._died = True
            return True

    def _mark_closing(self) -> None:
        """앱이 엔진을 끝내기 시작했다고 적는다 — 그 뒤로 ``_died``는 바뀌지 않는다 (#885)."""
        with self._verdict_lock:
            self.closing = True

    def _settle_crash_file(self) -> None:
        """끝난 엔진의 충돌 기록을 넘기고 파일을 정리하는 스레드를 띄운다 — 엔진마다 한 번 (#885).

        ``_mark_died``나 ``_mark_closing`` 뒤에 부른다. 기다리지 않는다.
        """
        with self._verdict_lock:
            crash_file, self._crash_file = self._crash_file, None
            if crash_file is None:
                return
            self._settler = threading.Thread(
                target=self._settle_loop, args=(crash_file,), name="EngineChild-crash", daemon=True
            )
            self._settler.start()

    def _settle_loop(self, crash_file: CrashFile) -> None:
        """스스로 끝난 엔진이 충돌 기록을 남겼으면 넘기고, 엔진의 끝을 확인한 뒤 파일을 정리한다 (#885).

        기록 없이 죽었거나 앱이 끝낸 엔진은 넘기지 않는다. 이름은 넘긴 뒤에 바꾼다 — 바꾸지 못해도 알림과
        앱 로그는 남는다. 읽지 못했거나 엔진이 아직 돌면 파일을 그대로 둔다 — 다음 시작이 정리한다.
        """
        record = None
        if self._died:
            try:
                record = crash_file.crash_record()
            except OSError:
                logger.warning("엔진의 충돌 기록을 읽지 못했다", exc_info=True)
                crash_file.release()
                return
        if record:
            self._report_crash(record)
        # Windows는 통지 EOF가 프로세스의 끝보다 먼저 올 수 있고, 그동안은 이름을 바꾸지 못한다
        if self.process is None or self._wait_ended(KILL_WAIT_SECONDS):
            crash_file.settle(crashed=bool(record), wait=BUSY_SECONDS)
        else:
            crash_file.release()

    def _report_crash(self, record: str) -> None:
        """충돌 기록을 앱 로그에 적고 ``on_crashed``로 넘긴다. 콜백의 예외는 기록하고 삼킨다 (#885)."""
        logger.error("엔진이 충돌로 끝났다 — 충돌 기록:\n%s", record)
        if self.on_crashed is None:
            return
        try:
            self.on_crashed(record)
        except Exception:
            logger.exception("엔진 충돌을 넘기지 못했다")

    def _end_dead_engine(self) -> None:
        """스스로 끝난 엔진의 그룹에 남은 프로세스를 kill하고 엔진을 회수한다. 읽기 스레드가 EOF에서 부른다.

        EOF는 프로세스의 끝보다 조금 먼저 올 수 있어 ``KILL_WAIT_SECONDS``까지 끝을 기다린다. 그 안에
        끝나지 않으면 terminate · kill한다 — 대리는 EOF가 온 엔진을 죽은 것으로 보고 다음 제출에서 새
        엔진을 띄우므로, 남겨 두면 두 엔진이 같은 파일을 쓸 수 있다. kill 뒤에도 끝을 확인하지 못하면
        ``unended``를 세운다 — 대리가 그 엔진을 놓치지 않고 앱을 닫을 때까지 다시 끝낸다. 그룹이 없는 엔진(Windows ·
        테스트의 파이프)은 할 일이 없다 (#836).
        """
        if self.process is not None and self.own_group:
            self.unended = not self._end_process(KILL_WAIT_SECONDS)

    def _ended(self) -> bool:
        """엔진이 끝났는지 본다 — 그룹이 있는 엔진은 회수하지 않는다(``WNOWAIT``) (#836)."""
        process = self.process
        if process.returncode is not None:
            return True
        if not self.own_group:
            return process.poll() is not None
        try:
            flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
            return os.waitid(os.P_PID, process.pid, flags) is not None
        except ChildProcessError:
            return process.poll() is not None  # 이미 회수됐다 — poll이 returncode를 채운다

    def _wait_ended(self, timeout: float) -> bool:
        """``timeout``초 안에 엔진이 끝나는지 기다린다 — 그룹이 있는 엔진은 회수하지 않는다 (#836)."""
        if not self.own_group:
            try:
                self.process.wait(timeout)
                return True
            except subprocess.TimeoutExpired:
                return False
        deadline = time.monotonic() + timeout
        delay = _PEEK_FIRST_SECONDS
        while not self._ended():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(delay, left))
            delay = min(delay * 2, _PEEK_MAX_SECONDS)
        return True

    def _reap(self, *, forced: bool = False) -> None:
        """끝난 엔진을 회수한다. 정상 종료가 아니면 회수하기 전에 그룹에 남은 프로세스를 kill한다.

        끝난 것을 확인한 뒤(``_ended`` · ``_wait_ended``) 끝내기 잠금 안에서 부른다. 이미 회수된
        엔진이면 신호를 보내지 않는다 — 그룹 id가 다른 그룹에 다시 쓰였을 수 있다 (#836).

        Args:
            forced: 앱이 terminate로 끝냈다. ■의 ``kill``이 불렸거나 엔진이 스스로 끝났으면 이
                값과 상관없이 남은 프로세스를 kill한다
        """
        if self.process.returncode is not None:
            return
        if forced or self._kill_requested or self._died:
            self._end_group_rest()
        self.process.wait()

    def close(self, timeout: float = CLOSE_WAIT_SECONDS) -> None:
        """명령 파이프를 닫아 엔진을 끝낸다. 한도 안에 끝나지 않으면 terminate · kill한다.

        ``closing``을 먼저 세운다 — 대리가 그 뒤의 EOF를 죽음으로 세지 않게. 남은 명령 줄은 쓰기
        스레드가 다 쓴 뒤 파이프를 닫는다. 엔진이 명령을 읽지 않아 쓰기가 막혀 있으면 한도가 지나
        terminate가 엔진을 끝내 막힌 쓰기가 풀린다. 앱을 닫을 때(``EngineClient.shutdown``) 부른다.
        """
        self._mark_closing()
        self._outbox.put(None)
        self._writer.join(timeout)
        if self.process is not None:
            self._end_process(timeout)
            self._settle_crash_file()
            settler = self._settler
            if settler is not None:
                settler.join(SETTLE_WAIT_SECONDS)

    def kill(self) -> bool:
        """엔진을 기다리지 않고 끝낸다 — terminate 뒤 ``KILL_WAIT_SECONDS`` 안에 안 끝나면 kill.

        ■ 뒤 시도가 끝나지 않을 때 대리가 부른다(오너 12-18). ``closing``을 세워 죽음으로 세지
        않는다. terminate · kill을 기다리는 동안 부른 스레드가 멈추므로 대리는 다른 스레드에서 부른다.

        Returns:
            엔진 프로세스가 끝난 것을 확인했는지. kill 뒤에도 끝나지 않았으면 False — 그 엔진의
            시도는 아직 파일을 쓰고 있을 수 있다. 테스트의 파이프(프로세스 없음)는 True
        """
        self._mark_closing()
        self._outbox.put(None)
        if self.process is None:
            return True
        self._kill_requested = True
        ended = self._end_process(0.0)
        self._settle_crash_file()
        return ended

    def _end_process(self, grace: float) -> bool:
        """엔진 프로세스가 ``grace``초 안에 끝나지 않으면 terminate하고, 또 안 끝나면 kill한다.

        끝내기 신호를 보낸 뒤에 로그를 쓴다 — 로그 핸들러 잠금이 신호를 늦추지 않게.

        그룹에 남은 프로세스는 이 호출이 엔진을 회수하기 바로 전에 kill한다(``_reap``). 이미 회수된
        엔진이면 신호를 보내지 않는다 — 그룹이 비었으면 그 번호가 다른 프로세스 그룹에 다시 쓰였을
        수 있다(``Popen.send_signal``이 회수한 pid에 보내지 않는 것과 같다) (#832, #836).

        ■의 ``kill``이 불렸거나(``_kill_requested``) 엔진이 스스로 끝났으면(``_died``) 엔진이
        ``grace`` 안에(이미) 끝났어도 그룹에 남은 프로세스를 kill한다 — 그 ``kill``이 잠금을 기다리는
        동안 ``close``가 엔진을 회수해도 같다. 정상 끝내기(``close``)는 엔진이 한도 안에 끝나면
        신호를 보내지 않는다.

        Returns:
            엔진 프로세스가 끝난 것을 확인했는지
        """
        with self._end_lock:
            if self.process.returncode is not None:
                return True
            if self._wait_ended(grace):
                self._reap()
                return True
            return self._force_end(grace)

    def _force_end(self, grace: float) -> bool:
        """``grace`` 안에 끝나지 않은 엔진을 terminate하고, 또 안 끝나면 kill한다. 끝내기 잠금 안에서 부른다."""
        process = self.process
        self._signal(kill=False)
        logger.warning("엔진이 %.1f초 안에 끝나지 않아 terminate했다: pid %d", grace, process.pid)
        if self._wait_ended(KILL_WAIT_SECONDS):
            self._reap(forced=True)
            return True
        self._signal(kill=True)
        logger.warning("엔진이 terminate 뒤에도 끝나지 않아 kill했다: pid %d", process.pid)
        if self._wait_ended(KILL_WAIT_SECONDS):
            self._reap(forced=True)
            return True
        logger.error("엔진이 kill 뒤에도 끝나지 않았다: pid %d", process.pid)
        return False

    def _end_group_rest(self) -> None:
        """끝난 엔진을 회수하기 전에 그룹에 남은 프로세스를 kill한다 — 자기 그룹일 때만 (#832, #836).

        ``_wait_ended``는 엔진 프로세스 하나의 끝만 확인한다. 엔진이 띄운 프로세스가 SIGTERM을 무시하면
        엔진만 끝나고 그 프로세스는 남는다. 일시정지로 SIGSTOP된 ffmpeg도 SIGTERM을 처리하지 못해 남는다
        (SIGKILL은 멈춘 프로세스에도 듣는다). 끝난 엔진의 일을 이어 받을 쪽이 없으니 바로 SIGKILL한다.
        기다리지 않는다(끝내기 한도는 그대로). 남은 것이 없으면 넘어간다.
        """
        if self.own_group:
            _signal_group(self.process.pid, signal.SIGKILL)

    def _signal(self, *, kill: bool) -> None:
        """엔진에 terminate(False) · kill(True)을 보낸다 — 자기 그룹이면 그룹 전체에 (#832).

        macOS · Linux에서 엔진 프로세스 하나에만 보내면 엔진이 띄운 ffmpeg(Linux onefile이면 부트스트랩
        아래의 실제 엔진까지)가 신호를 받지 않고 남는다. 그래서 ``launch``가 띄운 엔진은 그룹에
        SIGTERM · SIGKILL을 보낸다. SIGTERM으로 끝나지 않은 구성원(SIGTERM 무시 · 일시정지로 SIGSTOP된
        ffmpeg)은 엔진이 끝난 뒤 ``_end_group_rest``가 끝낸다. 그룹이 이미 비었으면 넘어간다.
        Windows와 그룹이 없는 엔진(테스트가 넘긴 프로세스)은 지금처럼 ``Popen.terminate`` ·
        ``Popen.kill``이다.
        """
        process = self.process
        if not self.own_group:
            if kill:
                process.kill()
            else:
                process.terminate()
            return
        _signal_group(process.pid, signal.SIGKILL if kill else signal.SIGTERM)

    def _write_loop(self) -> None:
        """쓰기 큐의 명령 줄을 차례로 쓴다. 끝 표시(None)나 쓰기 실패면 파이프를 닫고 끝난다."""
        while True:
            line = self._outbox.get()
            if line is None:
                break
            try:
                self._commands.write(line + "\n")
                self._commands.flush()
            except (OSError, ValueError):
                self._write_failed = True
                logger.warning("엔진에 명령을 보내지 못했다 — 엔진이 끝났다", exc_info=True)
                break
        try:
            self._commands.close()
        except (OSError, ValueError):
            pass

    def _greet(self, line: str) -> bool:
        """``ready`` 전의 줄 하나를 본다. 계속 읽을지 돌려준다 — 프로토콜 번호가 다르면 False."""
        try:
            notice = decode(line)
        except WireError:
            logger.warning("엔진의 ready 전에 온 줄을 버린다: %r", line[:200])
            return True
        if isinstance(notice, HeartbeatNotice):
            return True
        if not isinstance(notice, ReadyNotice):
            logger.warning("엔진의 ready 전에 온 통지를 버린다: %s", type(notice).__name__)
            return True
        if notice.protocol != PROTOCOL:
            logger.error(
                "엔진 프로토콜 번호가 다르다(앱 %d · 엔진 %d) — 엔진을 쓰지 않는다",
                PROTOCOL,
                notice.protocol,
            )
            self.unusable = True
            return False
        self.ready = notice
        logger.info("엔진 준비: pid %d · 프로토콜 %d", notice.pid, notice.protocol)
        return True


def _reserve_crash_file(logs_dir: str) -> CrashFile | None:
    """새 엔진의 충돌 기록 파일을 예약한다. 만들지 못하면 None — 엔진은 그대로 띄운다 (#885)."""
    try:
        return CrashFile.reserve(logs_dir, ENGINE_KIND)
    except OSError:
        logger.warning("엔진의 충돌 기록 파일을 만들지 못했다", exc_info=True)
        return None


def _signal_group(group: int, sig: int) -> None:
    """프로세스 그룹에 신호를 보낸다. 보낼 프로세스가 없으면 넘어간다 (#832).

    그룹이 비었으면 ``ProcessLookupError``다. macOS는 좀비만 남은 그룹에 ``PermissionError``를 낼 수
    있다(확인하지 않음 — 리뷰 지적). 우리가 띄운 그룹이라 그 밖의 까닭으로 권한이 없을 일이 없으므로
    둘 다 「보낼 프로세스 없음」으로 본다.
    """
    try:
        os.killpg(group, sig)
    except (ProcessLookupError, PermissionError) as e:
        logger.debug("엔진 그룹 %d에 신호 %d를 보내지 않았다: %s", group, sig, e)


ENGINE_CHECK_FLAG = (
    "--engine-check"  # 실행 파일이 엔진 자식을 띄워 hello/ready를 보고 결과를 찍는다
)
ENGINE_CHECK_SECONDS = 30.0  # 점검에서 ready를 기다리는 한도(초) — 실행 파일 시작 · 풀기 포함
# 점검의 끝내기 길을 고르는 인자 앞부분. 값은 close(기본 — 명령 파이프를 닫는 정상 끝내기) ·
# kill(■과 같은 ``kill``)
ENGINE_CHECK_END_PREFIX = "--end="
ENGINE_CHECK_ENDS = ("close", "kill")  # 점검이 받는 끝내기 길
# kill 뒤 남은 엔진 쪽 프로세스가 사라지기를 기다리는 한도(초) — kill이 부트스트랩만 기다리므로
# 그 자식(실제 엔진)이 뒤따라 끝날 틈을 준다
ENGINE_CHECK_LEFT_WAIT_SECONDS = KILL_WAIT_SECONDS
_STILL_ACTIVE = 259  # Windows GetExitCodeProcess가 아직 도는 프로세스에 돌려주는 값
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000  # Windows OpenProcess 권한 — 종료 코드만 읽는다


def run_engine_check(argv: Sequence[str] = ()) -> int:
    """엔진 자식을 띄워 ``hello``/``ready``를 주고받고 결과를 표준 출력에 JSON 한 줄로 찍는다.

    ``CVDv2.py --engine-check``가 부른다. 실행 파일에서만 확인되는 것(자식 실행 명령 · 파이프
    핸들)을 runner ``build-run``으로 보는 점검이다 — build-run은 빈 표준 입력으로 띄우므로 실행 파일이
    스스로 엔진을 띄운다. 데이터 폴더는 새 임시 폴더다(사용자 데이터 폴더에 쓰지 않는다). 로그 파일
    끝을 결과에 옮긴 뒤 지운다.

    ``--end=kill``이면 ready 뒤 ■과 같은 ``kill``로 끝내고, 그 뒤 엔진 쪽 프로세스(띄운 프로세스와
    ``ready.pid`` — Linux onefile에서는 부트스트랩과 실제 엔진)가 남았는지 결과에 싣는다(#825).
    남은 것은 결과를 적은 뒤 끝낸다 — 점검이 기기에 프로세스를 남기지 않게.

    Args:
        argv: 실행 인자(``sys.argv[1:]``). ``--end=close|kill``만 읽는다

    Returns:
        종료 코드 — 정상 끝내기는 ``ready``를 받고 엔진이 0으로 끝났으면 0. kill은 ``ready``를 받고
        kill이 끝을 확인했고 남은 엔진 쪽 프로세스가 없고 macOS · Linux에서 엔진 쪽 프로세스가 모두
        띄운 프로세스의 그룹에 들었으면 0(그룹은 결과 ``groups``). 아니면 1
    """
    import json
    import shutil
    import tempfile

    end = "close"
    for arg in argv:
        if arg.startswith(ENGINE_CHECK_END_PREFIX):
            end = arg[len(ENGINE_CHECK_END_PREFIX) :]
    data_dir = tempfile.mkdtemp(prefix="cvdv2-engine-check-")
    result: dict[str, object] = {
        "compiled": _COMPILED,
        "executable": sys.executable,
        "argv0": sys.argv[0],
        "command": engine_command(data_dir),
        "end": end,
    }
    ok = False
    if end not in ENGINE_CHECK_ENDS:
        result["error"] = f"end: {end}"
    else:
        try:
            transport = ChildProcessTransport.launch(data_dir)
        except OSError as e:
            result["error"] = f"launch: {e}"
        else:
            first: list[str | None] = []
            reader = threading.Thread(target=lambda: first.append(transport.receive()), daemon=True)
            reader.start()
            reader.join(ENGINE_CHECK_SECONDS)
            ready = transport.ready
            result["ready"] = (
                None if ready is None else {"protocol": ready.protocol, "pid": ready.pid}
            )
            result["engine_pid"] = transport.process.pid
            result["first_line_after_ready"] = first[0] if first else None
            if end == "kill":
                ok = _check_kill(transport, data_dir, result)
            else:
                transport.close(timeout=ENGINE_CHECK_SECONDS)
                # close가 회수한 값만 읽는다 — 여기서 poll로 회수하면 끝내기 잠금 밖의 회수가 된다 (#836)
                result["engine_exit"] = transport.process.returncode
                ok = bool(result.get("ready")) and result.get("engine_exit") == 0
            result["files"] = _check_files(os.path.join(data_dir, "logs"))
    shutil.rmtree(data_dir, ignore_errors=True)
    result["ok"] = ok
    # ASCII로만 쓴다 — 표준 출력 인코딩은 OS 로케일을 따르므로(Windows cp1252 등) 한글을 그대로 쓰면 깨진다
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return 0 if ok else 1


def _check_kill(transport: ChildProcessTransport, data_dir: str, result: dict[str, object]) -> bool:
    """점검의 kill 길 — ■과 같은 ``kill``을 부르고 남은 엔진 쪽 프로세스를 결과에 싣는다.

    kill 바로 뒤와 ``ENGINE_CHECK_LEFT_WAIT_SECONDS`` 뒤에 두 번 본다. 바로 뒤에만 남은 것은 뒤따라
    끝난 것이고, 기다린 뒤에도 남은 것이 「kill 뒤 남은 프로세스」다. 남은 것은 적은 뒤 끝낸다.

    Returns:
        ready를 받았고 kill이 끝을 확인했고 기다린 뒤 남은 엔진 쪽 프로세스가 없고, macOS · Linux에서는
        엔진 쪽 프로세스가 모두 띄운 프로세스의 그룹에 들었는지
    """
    ready = transport.ready
    pids = [transport.process.pid]
    if ready is not None and ready.pid not in pids:
        pids.append(ready.pid)
    # 끝내기 전 엔진 쪽 프로세스의 그룹 id — macOS · Linux에서는 모두 띄운 프로세스의 pid여야 그룹째
    # 끝내기가 실제 엔진(Linux onefile 부트스트랩의 자식)까지 닿는다 (#832)
    groups = _process_groups(pids)
    result["groups"] = groups
    in_group = all(group == transport.process.pid for group in groups.values())
    started = time.monotonic()
    ended = transport.kill()
    result["kill_returned"] = ended
    result["kill_seconds"] = round(time.monotonic() - started, 3)
    result["engine_exit"] = transport.process.returncode
    try:
        left = _engine_processes(pids, data_dir)
        result["left_after_kill"] = left
        deadline = time.monotonic() + ENGINE_CHECK_LEFT_WAIT_SECONDS
        while left and time.monotonic() < deadline:
            time.sleep(0.1)
            left = _engine_processes(pids, data_dir)
    except OSError as e:
        # 남은 프로세스를 보지 못했다 — 「남은 것 없음」으로 치지 않고 점검을 실패로 둔다
        result["error"] = f"processes: {e}"
        return False
    result["left_after_wait"] = left
    for row in left:
        _end_left(int(row["pid"]))
    return ready is not None and ended and not left and in_group


def _process_groups(pids: Sequence[int]) -> dict[str, int | None]:
    """pid마다 프로세스 그룹 id — 읽지 못하면 None. Windows는 그룹이 없어 빈 사전이다."""
    if sys.platform == "win32":
        return {}
    groups: dict[str, int | None] = {}
    for pid in pids:
        try:
            groups[str(pid)] = os.getpgid(pid)
        except OSError:
            groups[str(pid)] = None
    return groups


def _engine_processes(pids: Sequence[int], data_dir: str) -> list[dict[str, object]]:
    """살아 있는 엔진 쪽 프로세스 — ``pids`` 가운데 살아 있는 것과, POSIX에서는 명령에 데이터 폴더가 든 것.

    부트스트랩이 kill로 먼저 끝나면 실제 엔진은 다른 부모 밑으로 옮겨 가 띄운 프로세스의 자손으로
    찾을 수 없다 — 그래서 pid와 명령(점검마다 새로 만드는 데이터 폴더)으로 찾는다. 좀비는 끝난
    것으로 본다.

    Raises:
        OSError: 프로세스 목록을 읽지 못했을 때(``ps`` 없음 · 시간 초과 · 0이 아닌 종료 코드)
    """
    if sys.platform == "win32":
        return [{"pid": pid} for pid in pids if _windows_alive(pid)]
    try:
        completed = subprocess.run(
            ["ps", "axww", "-o", "pid=,stat=,args="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except subprocess.SubprocessError as e:
        raise OSError(f"ps: {e}") from e
    if completed.returncode != 0:
        raise OSError(f"ps: 종료 코드 {completed.returncode}")
    listing = completed.stdout
    found: list[dict[str, object]] = []
    for row in listing.splitlines():
        parts = row.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or parts[1].startswith("Z"):
            continue
        pid = int(parts[0])
        args = parts[2] if len(parts) > 2 else ""
        if pid in pids or (data_dir in args and pid != os.getpid()):
            found.append({"pid": pid, "args": args})
    return found


def _windows_alive(pid: int) -> bool:
    """Windows에서 pid의 프로세스가 아직 도는지 — 종료 코드가 ``STILL_ACTIVE``인지로 본다."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _end_left(pid: int) -> None:
    """점검이 남긴 엔진 쪽 프로세스를 끝낸다. 이미 끝났으면 넘어간다.

    Windows는 엔진이 앱의 잡 객체에 들어 있어 점검이 끝날 때 함께 끝난다 — 따로 끝내지 않는다.
    """
    if sys.platform == "win32":
        return
    import signal

    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _check_files(logs_dir: str) -> dict[str, str]:
    """점검의 엔진 로그 폴더 파일 — 이름 → 끝 2,000자."""
    files: dict[str, str] = {}
    if not os.path.isdir(logs_dir):
        return files
    for name in sorted(os.listdir(logs_dir)):
        path = os.path.join(logs_dir, name)
        # 목록을 읽은 뒤 충돌 기록 파일이 정리돼 없을 수 있다 (#885)
        with suppress(FileNotFoundError), open(path, encoding="utf-8", errors="replace") as f:
            files[name] = f.read()[-2000:]
    return files
