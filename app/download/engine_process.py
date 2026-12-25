"""엔진 프로세스 진입 — ``CVDv2.py --engine``으로 뜬 자식 프로세스가 엔진 호스트를 돌린다 (#825).

앱(``app/download/child_transport.py``)이 같은 실행 파일을 ``--engine --data-dir <폴더>``로 띄운다.
이 프로세스는 Qt를 불러오지 않는다 — ``CVDv2.py``는 PySide6를 불러오기 전에 이 갈래로 온다.
``tests/meta/test_engine_process_no_qt.py``가 잰다.

- 표준 입력은 명령 줄, 표준 출력은 통지 줄만 싣는다(UTF-8 JSON 한 줄, 끝은 ``\\n``). 다른 글
  (``print`` · C 확장의 출력)은 표준 오류로 간다 — 앱은 표준 오류를 파일로 받는다(``claim_stdio``)
- 데이터 폴더는 앱이 정해 ``--data-dir``로 넘긴다(설계 11.4-6). 엔진은 판정하지 않는다
- 엔진 앱 로그는 ``logs/engine.log``다(설계 정할 것 4). 충돌 기록은 앱이 ``--crash-file``로 넘긴, 이 엔진만
  쓰는 파일에 직접 쓴다. 그 파일의 이름은 앱이 엔진이 끝난 뒤 정한다(``app/system/crash_files.py``, #885)
  다운로드 로그 파일은 호스트가 ``DownloadLogger``로 만든다(P3b-1)
- 받는 동안 타이머 단위 1ms를 청한다(설계 11.4-5) — 창 없는 자식은 부모의 청을 받지 못한다
- 명령 EOF(앱이 끝나 파이프가 닫힘) · ``shutdown``이면 호스트가 도는 시도를 중지하고 끝난다.
  ``SHUTDOWN_GRACE_SECONDS`` 넘게 갇힌 워커가 있어도 프로세스는 끝난다(``os._exit``, 설계 11.1 #11)
- 서비스에 조작 감시(``user_interacting``)는 넣지 않는다 — 엔진 프로세스는 화면 입력을 볼 수 없다.
  색인 메모리 기록은 Qt 없는 감시(``watch_index_release``)로 한다
"""

import logging
import os
import sys
import threading
import weakref
from collections.abc import Callable, Sequence
from functools import partial
from typing import BinaryIO

from app.download.logger import DownloadLogger
from app.download.resolvers import resolve_aes_key, resolve_m3u8_base_url
from app.system import settings
from app.system.crash_diagnostics import (
    DEBUG_CRASH_ENGINE,
    crash_if_requested,
    mark_clean_exit,
)
from app.system.crash_files import install_own_crash_record, settle_leftovers
from app.system.platform_adapter import (
    begin_background_work,
    enable_responsive_timing,
    end_background_work,
)
from app.system.process_memory import log_process_memory, resident_bytes
from core.media.mp4_index import PendingMp4Head
from core.services.download_service import DownloadHandle, DownloadService
from core.services.engine_host import HEARTBEAT_SECONDS, SHUTDOWN_GRACE_SECONDS, EngineHost
from core.utils import logging_setup

logger = logging.getLogger(__name__)

ENGINE_FLAG = "--engine"  # 이 인자가 있으면 CVDv2.py가 화면 대신 엔진으로 뜬다
DATA_DIR_FLAG = "--data-dir"  # 다음 인자가 앱이 정한 데이터 폴더다
ENGINE_LOG_NAME = "engine.log"  # 엔진 프로세스의 앱 로그 파일 이름 — 앱의 app.log와 따로
CRASH_FILE_FLAG = "--crash-file"  # 다음 인자가 이 엔진이 충돌 기록을 쓸 파일이다 (#885)
ENGINE_KIND = "engine"  # 엔진의 충돌 기록 파일 이름 앞부분
# 앞 버전의 모든 엔진이 함께 쓰던 충돌 기록 파일 — 이제 쓰지 않는다
_OLD_CRASH_NAME = "engine-crash.log"
# 색인이 사라진 뒤 메모리를 적기까지 두는 틈(초) — 앱 쪽 알리미(section_edit)와 같은 값.
# 약한 참조 알림은 객체가 사라지기 시작할 때 와 그 순간에는 메모리가 아직 풀리지 않았다
INDEX_RELEASE_LOG_DELAY_SECONDS = 1.0
# 끝날 때 끝 로그를 쓰고 로그 핸들러를 닫기를 기다리는 한도(초) — 파일 쓰기에 갇힌 워커가 잠금을
# 쥐면 넘는다
LOG_SHUTDOWN_SECONDS = 2.0
USAGE_EXIT_CODE = 2  # 인자가 틀렸거나 표준 입출력을 잡지 못했다


def main(argv: Sequence[str]) -> int:
    """엔진 프로세스 본체 — 호스트를 띄우고 명령이 끝날 때까지 돈다. 종료 코드를 돌려준다.

    ``CVDv2.py``가 ``--engine``을 보면 부른다. 부르는 쪽은 돌려받은 코드로 ``os._exit``한다 —
    갇힌 워커 스레드가 남아도 프로세스가 끝나게.

    Args:
        argv: 프로그램 이름을 뺀 인자 — ``--engine --data-dir <폴더> --crash-file <파일>``
    """
    try:
        commands, notices = claim_stdio()
    except OSError as e:
        print(f"engine: cannot claim stdio: {e}", file=sys.stderr)
        return USAGE_EXIT_CODE
    data_dir = _value_of(argv, DATA_DIR_FLAG)
    if data_dir is not None:
        settings.DATA_DIR = data_dir  # 앱이 정한 폴더 — 엔진은 판정하지 않는다(설계 11.4-6)
    logging_setup.setup_logging(settings.logs_dir(), file_name=ENGINE_LOG_NAME, console=False)
    install_own_crash_record(settings.logs_dir(), ENGINE_KIND, _value_of(argv, CRASH_FILE_FLAG))
    crash_if_requested(DEBUG_CRASH_ENGINE)
    enable_responsive_timing()
    logger.info("엔진 프로세스 시작: pid %d · 데이터 폴더 %s", os.getpid(), settings.DATA_DIR)
    host = serve(
        engine_service(),
        commands,
        notices,
        logger_factory=DownloadLogger,
        heartbeat_seconds=HEARTBEAT_SECONDS,
        resident_bytes=resident_bytes,
    )
    host.wait_closing()
    _finish(host, SHUTDOWN_GRACE_SECONDS + LOG_SHUTDOWN_SECONDS)
    return 0


def _finish(host: EngineHost, timeout: float) -> None:
    """호스트의 정리 · 끝 로그 · 로그 핸들러 닫기를 한도까지만 기다린다 (#825).

    끝에 들어선 뒤 부른다. 파일 쓰기에 갇힌 워커가 핸들러 잠금을 쥐고 있으면 로그 한 줄도 끝나지
    않는다 — 호스트의 경고(남은 시도), 끝 로그, ``logging.shutdown`` 모두. 그래서 셋을 한 스레드에서
    돌리고 한도가 지나면 기다리지 않고 돌아가 부르는 쪽이 프로세스를 끝낸다.

    Args:
        timeout: 기다리는 한도(초) — 호스트가 시도를 기다리는 한도에 로그 닫기 한도를 더한 값
    """

    def close() -> None:
        host.join()
        mark_clean_exit()
        logger.info("엔진 프로세스 끝: pid %d", os.getpid())
        logging.shutdown()

    closer = threading.Thread(target=close, name="EngineHost-finish", daemon=True)
    closer.start()
    closer.join(timeout)


def settle_engine_leftovers(log_dir: str) -> None:
    """앞 실행의 엔진이 남긴 충돌 기록 파일을 정리한다. 앱 시작 때 앱 로그 설정 뒤에 부른다 (#885).

    앞 버전의 ``engine-crash.log``는 비었으면 지운다 — 충돌하지 않았는데 crash라는 이름이 남지 않게 한다.
    내용이 있으면 옮기지도 지우지도 않는다. 언제의 기록인지 파일만으로는 알 수 없다. 알림도 띄우지 않는다.
    """
    settle_leftovers(log_dir, ENGINE_KIND)
    old = os.path.join(log_dir, _OLD_CRASH_NAME)
    try:
        if os.path.getsize(old) == 0:
            os.remove(old)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Could not remove the empty %s", _OLD_CRASH_NAME, exc_info=True)


def _value_of(argv: Sequence[str], flag: str) -> str | None:
    """인자에서 ``flag`` 다음 값을 꺼낸다. 없으면 None."""
    args = list(argv)
    if flag in args:
        index = args.index(flag)
        if index + 1 < len(args):
            return args[index + 1]
    return None


def claim_stdio() -> tuple[BinaryIO, BinaryIO]:
    """표준 입출력을 엔진 메시지 전용으로 잡는다 — (명령 읽기, 통지 쓰기)를 돌려준다.

    표준 출력 파일 디스크립터(1)는 복제해 통지 쓰기로만 쓰고, 1번 자리는 표준 오류로 돌린다 —
    그 뒤의 ``print``나 C 확장이 1번에 쓴 글은 표준 오류(앱이 주는 파일)로 가고 통지 줄에 섞이지
    않는다. 메시지보다 먼저 부른다.

    Raises:
        OSError: 표준 입출력 디스크립터가 없을 때
    """
    commands = os.fdopen(os.dup(0), "rb")
    notices = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    if sys.stderr is not None:
        sys.stdout = sys.stderr
    sys.stdin = None  # 명령은 commands로만 읽는다 — 다른 코드가 같은 파이프를 읽지 않게
    return commands, notices


def serve(
    service: object,
    commands: BinaryIO,
    notices: BinaryIO,
    **host_options: object,
) -> EngineHost:
    """바이트 스트림 둘(명령 · 통지)에 엔진 호스트를 붙여 띄운다.

    엔진 프로세스는 표준 입출력을, 테스트는 파이프를 넘긴다. 줄은 UTF-8이고 끝은 ``\\n``이다.

    Args:
        service: ``DownloadService``와 같은 꼴(``submit`` · ``abandon``)
        host_options: ``EngineHost``의 나머지 인자(``logger_factory`` 등)
    """
    host = EngineHost(
        service,
        read_command=partial(read_line, commands),
        write_line=partial(write_line, notices),
        **host_options,
    )
    host.start()
    return host


def read_line(stream: BinaryIO) -> str | None:
    """명령 줄 하나를 읽는다. EOF면 None — 호스트가 끝 명령으로 본다.

    UTF-8로 풀지 못한 바이트는 바꿔 넣는다 — 그 줄은 ``decode``가 거절하고 호스트가 버린다.
    """
    raw = stream.readline()
    if not raw:
        return None
    return raw.decode("utf-8", errors="replace")


def write_line(stream: BinaryIO, line: str) -> None:
    """통지 줄 하나를 UTF-8 · ``\\n`` 끝으로 쓰고 바로 내보낸다 — 앱이 줄 단위로 읽는다."""
    stream.write(line.encode("utf-8") + b"\n")
    stream.flush()


def engine_service() -> "TimedService":
    """엔진 프로세스의 서비스 — resolver와 Qt 없는 색인 감시를 끼우고, 받는 동안 타이머를 청한다."""
    return TimedService(
        DownloadService(
            base_url_resolver=resolve_m3u8_base_url,
            key_resolver=resolve_aes_key,
            index_watcher=watch_index_release,
        )
    )


class TimedService:
    """시도마다 받는 동안을 백그라운드 일 하나로 세는 서비스 감싸개 — 타이머 단위를 청한다.

    지금까지는 앱이 받는 동안 1ms를 청했고(``begin_background_work``), 같은 프로세스라 엔진
    스레드도 그 단위를 받았다. 창 없는 자식 프로세스는 부모의 청을 받지 못한다(설계 11.2-2) —
    엔진이 스스로 청한다(설계 11.4-5). 제출할 때 세고, 그 시도의 ``on_done``에서 내린다.
    """

    def __init__(self, service: DownloadService) -> None:
        self._service = service
        self._lock = threading.Lock()
        self._ends: dict[int, _Once] = {}  # 도는 시도의 핸들 id → 세어 둔 것을 내리는 함수

    def submit(
        self, content: object, *, on_done: Callable[[], None] | None = None, **options: object
    ) -> DownloadHandle:
        """세어 둔 뒤 서비스에 제출한다. 제출이 실패하면 바로 내린다.

        Raises:
            Exception: 서비스의 ``submit``이 던진 것 그대로
        """
        end_once = _Once(end_background_work)
        begin_background_work()
        handle_id: list[int] = []  # 제출이 돌려준 핸들의 id — 끝날 때 표에서 뺀다

        def done() -> None:
            try:
                if on_done is not None:
                    on_done()
            finally:
                end_once()
                with self._lock:
                    for key in handle_id:
                        self._ends.pop(key, None)

        try:
            handle = self._service.submit(content, on_done=done, **options)
        except BaseException:
            end_once()
            raise
        with self._lock:
            if not end_once.called:
                handle_id.append(id(handle))
                self._ends[id(handle)] = end_once
        return handle

    def abandon(self, handle: DownloadHandle) -> bool:
        """서비스의 ``abandon`` 그대로. 대기 큐에서 뺐으면 ``on_done``이 불리지 않으니 여기서 내린다."""
        removed = self._service.abandon(handle)
        if removed:
            with self._lock:
                end_once = self._ends.pop(id(handle), None)
            if end_once is not None:
                end_once()
        return removed


class _Once:
    """한 번만 부르는 함수 — 시도의 끝이 두 길로 와도 세어 둔 것을 한 번만 내린다."""

    def __init__(self, call: Callable[[], None]) -> None:
        self._call: Callable[[], None] | None = call
        self._lock = threading.Lock()

    @property
    def called(self) -> bool:
        """이미 불렀는지."""
        return self._call is None

    def __call__(self) -> None:
        with self._lock:
            call, self._call = self._call, None
        if call is not None:
            call()


def watch_index_release(head: object) -> None:
    """그 moov 색인이 메모리에서 사라지면 잠시 뒤 프로세스 메모리를 적는다 — Qt 없는 감시.

    앱 쪽 알리미(``app/viewmodels/section_edit.watch_section_head``)와 같은 일을 엔진
    프로세스에서 한다. 해석한 색인에만 건다 — 아직 해석하지 않은 것(``PendingMp4Head``)은 놓여도
    적지 않는다. 약한 참조를 걸 수 없는 객체도 적지 않는다. 어느 스레드에서 불러도 된다.
    """
    if head is None or isinstance(head, PendingMp4Head):
        return
    try:
        watcher = weakref.finalize(head, _log_index_released_later)
    except TypeError:
        return
    watcher.atexit = False  # 프로세스가 끝날 때는 적지 않는다


def _log_index_released_later() -> None:
    """색인을 놓은 뒤 틈을 두고 메모리를 적게 한다 — 놓은 스레드를 붙잡지 않는다."""
    timer = threading.Timer(
        INDEX_RELEASE_LOG_DELAY_SECONDS, log_process_memory, args=("색인을 놓은 뒤",)
    )
    timer.daemon = True
    timer.start()
