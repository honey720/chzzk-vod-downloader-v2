"""엔진 호스트 — 명령 줄을 읽어 ``DownloadService``를 부르고 서비스 콜백을 통지 줄로 바꾼다 (#812).

엔진을 별도 프로세스로 나누는 단계의 엔진 쪽 입구다. 앱은 객체를 넘기지 않고 JSON 줄
(``core/models/engine_wire.py``)만 주고받는다. 입출력은 주입받는다 — 줄 하나를 읽는 함수와 줄
하나를 쓰는 함수. 같은 프로세스 전송(큐 둘)과 자식 프로세스 전송(표준 입출력, 다음 단계)이 같은
호스트를 쓴다.

차례 규칙:

- 통지는 큐 하나에 넣고 쓰기 스레드 하나가 쓴다. 서비스 콜백은 여러 스레드(실행 · 관측 · 컷)에서
  오지만 직접 쓰지 않는다 — 줄이 섞이거나 차례가 뒤집힌다. ``seq``는 그 건의 잠금 안에서 매기고
  같은 잠금 안에서 큐에 넣는다. 그래서 쓰인 차례가 ``seq`` 차례다
- 한 건 안의 차례: ``accepted`` → (``state`` · ``progress`` · ``merge_start``)* → ``finished`` 또는
  ``failed`` 0 ~ 1번 → ``ended`` 1번. ``finished`` · ``failed``를 보낸 뒤의 ``state`` · ``progress`` ·
  ``merge_start``는 보내지 않는다. ``ended``는 서비스 워커가 끝날 때(워커의 ``finally``) 한 번
- 엔진의 상태 기계는 제출 직후 RUNNING으로 둔다. 앱 쪽 거울도 제출 전에 같은 전이를 한다 — 시작
  때 ``state`` 통지가 생기지 않는다
- 상태 명령(``pause`` · ``resume`` · ``stop``)은 답이 늘 하나 온다: 전이했으면 그 ``state`` 통지,
  못 했으면(허용되지 않거나 이미 그 상태) ``rejected``와 지금 상태의 ``state`` 통지. 앱 쪽 거울은
  그 ``state``로 바로잡는다
- ``suspend``는 받은 것을 남기고 멈춘다 (#190). 받아들이면 ``state``(WAITING) → 마지막 ``resume_point`` →
  ``ended(how="suspended")``이다. 남길 수 없는 받기 · 시작 전 · 완성을 마치는 중이면 ``rejected``다.
  받아들인 뒤에 실패하면 ``failed`` · ``ended(how="failed")``로 끝난다
- ``resume_point``는 받기를 시작할 때 · 받는 중 일정한 간격으로 · 일시정지할 때도 보낸다
- 실패해도 엔진의 상태 기계를 실패 상태로 옮기지 않는다. 실행 루프는 대기(WAITING)만 끝내라는
  신호로 본다 — 앱이 ``stop``을 보내 대기로 돌린다(지금 뷰모델과 같은 길)

다운로드 로그 (#825):

- 다운로드 로그 파일은 엔진 쪽이 만든다. 호스트는 주입받은 로거 공장으로 시도마다 로거를 만들고,
  앱이 보낸 시작 정보 블록(``submit.log_info``)을 첫 줄들로 적은 뒤 서비스에 넘긴다. 공장이 없으면
  로거를 넘기지 않는다(서비스가 무동작 로거를 쓴다)
- 예약하면서 구간 파일 이름을 바꿨으면 바뀐 이름을 시작 블록 바로 뒤에 한 줄 적는다. 일시정지 ·
  재개 명령으로 전이했으면 그 줄을 적는다 — 예전에는 앱이 같은 파일에 적었다

heartbeat (#825): 간격을 주면 그 간격마다 ``heartbeat``(프로세스 상주 메모리)를 쓰기 큐에 넣는다.
받는 일이 없어도 보낸다. 끝 명령 뒤에는 보내지 않는다.

JSON으로 보낼 수 없는 ``abandon``은 같은 프로세스 전송에서만 ``InProcessHandover``를 거쳐 옆으로
넘긴다.

구간 파일 이름과 moov 파일 (#818):

- 앱은 디스크 · 남긴 임시 파일만 피한 후보 경로를 보낸다. 호스트가 프로세스의 예약 표로 다시
  검사해 예약하고, 예약한 경로를 ``accepted.section_paths``로 알린다. 엔진(다운로더 ``run``)이 돈
  시도는 다운로더가 끝날 때 푼다. 엔진이 돌기 전에 끝난 시도(대기 중 정지 · 제출 실패)는 호스트가
  푼다 — 엔진이 돈 시도를 호스트가 다시 풀면 그사이 같은 이름을 예약한 다음 다운로드의 예약을
  지울 수 있다
- 구간을 정할 때 받은 moov는 앱이 쓴 파일(``submit.moov``)로 온다. 이어받기 기록의 moov 파일
  (``resume.moov_file``)과 함께 엔진이 읽는다. 시도가 끝나면(어느 길로든) 호스트가 넘겨받은 moov
  파일을 지우고, 실패 기록이 가리키는 파일만 남긴다 — 그 기록으로 다시 받는 실행이 읽는다
- 이어받기 기록의 파일은 앱 카드가 든 기록이 가리킨다. 호스트는 완료했을 때만 지운다. 정지 · 대기
  중 정지 · 기록 없는 실패 · 제출 실패에서는 카드가 그 기록을 그대로 들고 다음 다운로드에 다시
  싣는다 — 지우면 moov를 다시 받는다. 새 기록과 함께 실패해도 남긴다 — 카드가 그 기록을 받았는지는
  앱만 안다(정지하는 사이 온 기록은 받지 않는다). 카드가 기록을 바꾸거나 버릴 때, 받지 않은 기록의
  파일은 앱이 지운다(``app.download.moov_handoff``) (#819)
"""

import logging
import os
import queue
import threading
from collections.abc import Callable
from typing import Protocol
from dataclasses import dataclass, field

from core.models.content_convert import content_of
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.download_task import InvalidStateTransitionError
from core.models.engine_wire import (
    PROTOCOL,
    AcceptedNotice,
    EndedNotice,
    FailedNotice,
    FinishedNotice,
    HeartbeatNotice,
    HelloCommand,
    MergeStartNotice,
    Notice,
    PauseCommand,
    ProgressNotice,
    ReadyNotice,
    RejectedNotice,
    ResumeCommand,
    ResumePointNotice,
    ResumeRecord,
    ShutdownCommand,
    StateNotice,
    StopCommand,
    SubmitCommand,
    SuspendCommand,
    WireError,
    decode,
    encode,
)
from core.models.events import DownloadCounters, ProgressEvent
from core.models.section_resume import SectionResume
from core.models.whole_resume import WHOLE_SEGMENTS
from core.services.download_service import DownloadHandle, DownloadService
from core.services.failure_keys import failure_message_key
from core.utils.paths import (
    release_output_paths,
    reserve_new_section_output_paths,
    reserve_section_output_paths,
)

logger = logging.getLogger(__name__)

# 진행 통지의 속도는 바이트/초로 싣는다. 엔진의 ProgressEvent.speed는 MB/s다 — 2의 거듭제곱이라
# 곱하고 나눠도 값이 그대로 돌아온다
BYTES_PER_MB = 1024 * 1024
# 끝 명령 뒤 중지한 시도가 ended를 보내기를 기다리는 한도(초). 파일 I/O에 갇힌 워커(#137)는 끝내
# 돌아오지 않을 수 있다 — 넘으면 남은 시도를 기다리지 않고 쓰기를 끝낸다
SHUTDOWN_GRACE_SECONDS = 10.0

JobKey = tuple[str, int]  # (job, attempt) — 다운로드 한 건의 한 시도
# 엔진 프로세스가 heartbeat를 보내는 간격(초). 앱은 10초 동안 받지 못하면 멈춘 것으로 본다(P3b-3)
HEARTBEAT_SECONDS = 1.0


class TaskLogger(Protocol):
    """호스트가 시도마다 만드는 다운로드 로거의 꼴 — 서비스 · 엔진이 부르는 메서드는 덕 타이핑이다 (#825)."""

    def log_start_info(self, info: dict[str, str]) -> None:
        """시작 정보 블록을 ``이름: 값`` 한 줄씩 적는다."""

    def log_section_paths_changed(
        self, candidates: tuple[str, ...], reserved: tuple[str, ...]
    ) -> None:
        """예약하면서 바뀐 구간 파일 이름을 한 줄 적는다."""

    def info(self, message: str) -> None:
        """정보 줄을 적는다."""

    def save_and_close(self) -> None:
        """파일을 닫는다. 다시 불러도 아무 일도 없다."""


@dataclass
class _Handed:
    """같은 프로세스 전송에서 한 시도에 옆으로 넘긴 것."""

    abandon: Callable[[], None] | None = None  # 갇힌 워커의 슬롯을 회수하는 함수 — 호스트가 채운다
    abandon_requested: bool = (
        False  # 회수 함수를 붙이기 전에 회수를 요청받았다 — 붙이는 즉시 회수한다
    )


class InProcessHandover:
    """같은 프로세스 전송에서 JSON 밖으로 넘기는 ``abandon``을 ``(job, attempt)`` 열쇠로 붙여 둔다 (#812).

    **P3b-3이 걷어 낼 자리다.** ``abandon``은 파일 I/O에 갇힌 워커의 슬롯을 회수한다(#137). 자식
    프로세스 전송은 엔진 프로세스를 끝낸다. moov는 P4(#818)가 moov 파일(``submit.moov``)로, 다운로드
    로거는 P3b-1(#825)이 엔진 쪽 로거 공장 · ``submit.log_info``로 바꿔 여기서 뺐다.

    앱 대리가 ``hand``로 자리를 잡고 호스트가 ``take``로 같은 자리를 잡는다. 자식 프로세스 전송에는
    이 객체가 없다.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[JobKey, _Handed] = {}

    def hand(self, key: JobKey) -> None:
        """제출 명령을 보내기 전에 그 시도의 자리를 잡는다 — 그 뒤의 회수 요청이 사라지지 않게."""
        with self._lock:
            self._items[key] = _Handed()

    def take(self, key: JobKey) -> None:
        """호스트가 제출 명령을 받을 때 그 시도의 자리를 잡는다. 앱 대리가 잡아 두었으면 그대로 둔다."""
        with self._lock:
            self._items.setdefault(key, _Handed())

    def set_abandon(self, key: JobKey, abandon: Callable[[], None]) -> None:
        """호스트가 그 시도의 슬롯 회수 함수를 붙인다. 그 전에 회수를 요청받았으면 바로 회수한다.

        그 시도가 이미 끝나 놓았으면 붙이지 않는다 — 다시 만든 항목은 아무도 놓지 않는다.
        """
        with self._lock:
            handed = self._items.get(key)
            if handed is None:
                return
            handed.abandon = abandon
            requested = handed.abandon_requested
        if requested:
            abandon()

    def abandon(self, key: JobKey) -> None:
        """앱 대리가 그 시도의 슬롯을 회수한다. 이미 끝나 떼어 냈으면 아무 일도 없다.

        호스트가 회수 함수를 아직 붙이지 않았으면(제출 명령을 처리하기 전) 요청을 적어 두고, 붙일 때
        회수한다 — 요청이 사라지지 않게.
        """
        with self._lock:
            handed = self._items.get(key)
            abandon = None if handed is None else handed.abandon
            if handed is not None and abandon is None:
                handed.abandon_requested = True
        if abandon is not None:
            abandon()

    def forget(self, key: JobKey) -> None:
        """그 시도가 끝났다 — 붙은 것을 모두 놓는다."""
        with self._lock:
            self._items.pop(key, None)


@dataclass
class _Job:
    """호스트가 도는 한 시도에 대해 드는 것."""

    key: JobKey
    data: DownloadData | None
    handle: DownloadHandle | None = None
    task_logger: TaskLogger | None = None  # 이 시도의 다운로드 로거 — 서비스가 닫는다 (#825)
    lock: threading.Lock = field(default_factory=threading.Lock)  # seq 매기기 · 큐 넣기 잠금
    seq: int = 0  # 마지막으로 매긴 seq
    ended_by: str | None = None  # 보낸 끝 통지 — "finished" · "failed". 보내기 전에는 None
    suspended: bool = False  # suspend를 받아들였다 — 받은 것을 남기고 끝난다 (#190)
    closed: bool = False  # ended를 보냈다 — 그 뒤의 통지는 무엇이든 버린다
    # 제출 명령 처리가 끝났다(핸들을 받았거나 제출이 실패했다). 워커가 핸들을 받기 전에 끝나도
    # ended는 이것을 기다린 뒤 보낸다 — 잠금이 아니라 신호라 제출하는 스레드를 막지 않는다
    submitted: threading.Event = field(default_factory=threading.Event)
    # 넘겨받은 moov 파일의 경로(#818) — 제출의 것과 이어받기 기록의 것. 끝날 때 지운다
    moov_files: tuple[str, ...] = ()
    kept_moov: str | None = None  # 실패 기록이 가리켜 남기는 moov 파일의 경로
    # 이어받기 기록이 가리키는 moov 파일의 경로 — 앱 카드가 그 기록을 든다. 호스트는 지우지 않는다 (#823)
    resume_moov: str | None = None


class EngineHost:
    """명령 줄을 읽어 서비스를 부르고, 서비스 콜백을 통지 줄로 써 내는 엔진 쪽 명령 루프.

    ``start()``가 명령 읽기 · 처리 스레드와 쓰기 스레드를 띄운다. 명령 읽기 함수가 None을 돌려주거나
    ``shutdown`` 명령이 오면 도는 일을 모두 중지하고 명령 읽기를 그만둔다.
    """

    def __init__(
        self,
        service: DownloadService,
        *,
        read_command: Callable[[], str | None],
        write_line: Callable[[str], object],
        handover: InProcessHandover | None = None,
        logger_factory: Callable[[], TaskLogger] | None = None,
        heartbeat_seconds: float | None = None,
        resident_bytes: Callable[[], int | None] = lambda: None,
    ) -> None:
        """호스트를 만든다.

        Args:
            service: 다운로드를 실제로 돌리는 서비스
            read_command: 명령 줄 하나를 읽는 함수. 막혀 기다리다 줄을 돌려준다. None이면 끝이다
            write_line: 통지 줄 하나를 쓰는 함수. 쓰기 스레드 하나만 부른다
            handover: 같은 프로세스 전송에서 옆으로 넘긴 것. 자식 프로세스 전송이면 None
            logger_factory: 시도마다 다운로드 로그 파일을 만드는 함수 (#825). None이면 로거를
                넘기지 않는다
            heartbeat_seconds: ``heartbeat``를 보내는 간격(초). None이면 보내지 않는다 (#825)
            resident_bytes: 이 프로세스의 상주 메모리(바이트)를 읽는 함수. 읽지 못하면 None —
                ``heartbeat.rss``에 0을 싣는다
        """
        self._service = service
        self._read_command = read_command
        self._write_line = write_line
        self._handover = handover
        self._logger_factory = logger_factory
        self._heartbeat_seconds = heartbeat_seconds
        self._resident_bytes = resident_bytes
        self._closing = threading.Event()  # 끝 명령을 받았다 — heartbeat를 그만 보낸다
        # 끝에 들어섰다 — 명령 입력이 끝났거나(EOF) 끝 명령 · 통지 쓰기 실패. 명령 처리가 로그 잠금
        # 등에 갇혀도 읽기 스레드가 EOF로 세운다 — 엔진 프로세스가 끝내기 한도를 잴 수 있게 (#825)
        self._ending = threading.Event()
        # 읽기 스레드가 읽은 명령 줄 — 처리 스레드가 꺼낸다. None은 입력의 끝이다
        self._inbox: queue.Queue[str | None] = queue.Queue()
        # heartbeat 넣기와 끝 표시를 한 잠금 안에서 한다 — 끝 표식(None) 뒤에 heartbeat가 들어가지 않게
        self._beat_lock = threading.Lock()
        self._jobs: dict[JobKey, _Job] = {}
        self._jobs_lock = (
            threading.Condition()
        )  # 시도가 빠질 때 알린다 — 끝낼 때 다 빠지기를 기다린다
        self._out: queue.Queue[str | None] = queue.Queue()  # None은 쓰기를 끝내는 표식
        self._writer = threading.Thread(
            target=self._write_loop, name="EngineHost-writer", daemon=True
        )

    def start(self) -> None:
        """명령 읽기 · 처리 스레드와 쓰기 스레드(간격을 받았으면 heartbeat 스레드도)를 띄운다. 한 번만 부른다."""
        self._writer.start()
        threading.Thread(target=self._read_loop, name="EngineHost-reader", daemon=True).start()
        threading.Thread(target=self._command_loop, name="EngineHost-commands", daemon=True).start()
        if self._heartbeat_seconds is not None:
            threading.Thread(
                target=self._heartbeat_loop,
                args=(self._heartbeat_seconds,),
                name="EngineHost-heartbeat",
                daemon=True,
            ).start()

    def wait_closing(self, timeout: float | None = None) -> bool:
        """끝에 들어서기를 기다린다 — 명령 입력의 끝(EOF) · ``shutdown`` · 통지 쓰기 실패.

        끝에 들어선 뒤의 정리(도는 시도 중지 · 기다림)는 ``join``으로 기다린다. 엔진 프로세스는
        이 둘을 나눠 정리에만 시간 제한을 둔다 (#825).

        명령 입력의 끝은 읽기 스레드가 알린다 — 명령 처리 스레드가 로그 핸들러 잠금을 기다리며
        갇혀 있어도 끝을 알 수 있다.

        Returns:
            제한 시간 안에 끝에 들어섰는지
        """
        return self._ending.wait(timeout)

    def join(self, timeout: float | None = None) -> bool:
        """쓰기 스레드가 끝나기를 기다린다 — 끝(명령 읽기 끝 · shutdown) 뒤 도는 시도가 다 끝나면 끝난다.

        Returns:
            제한 시간 안에 끝났는지
        """
        self._writer.join(timeout)
        return not self._writer.is_alive()

    # ============ 쓰기 ============

    def _write_loop(self) -> None:
        """큐의 줄을 넣은 차례대로 쓴다 — 통지를 쓰는 유일한 스레드. 끝 표식(None)에서 돌아간다."""
        while True:
            line = self._out.get()
            if line is None:
                return
            try:
                self._write_line(line)
            except Exception:
                # 읽을 쪽이 없으니 heartbeat도 그만 넣는다 — 큐가 끝없이 늘지 않게 (#825). 끝 표시를
                # 로그보다 먼저 세운다 — 로그 핸들러 잠금에 갇혀도 엔진 프로세스가 끝을 안다
                with self._beat_lock:
                    self._closing.set()
                self._ending.set()
                logger.exception("통지 줄을 쓰지 못해 쓰기를 그만둔다")
                return

    def _heartbeat_loop(self, seconds: float) -> None:
        """간격마다 ``heartbeat``를 쓰기 큐에 넣는다 — 끝 명령을 받으면 그만둔다 (#825)."""
        while not self._closing.wait(seconds):
            try:
                rss = self._resident_bytes()
            except Exception:
                logger.debug("상주 메모리를 읽지 못했다", exc_info=True)
                rss = None
            with self._beat_lock:
                if self._closing.is_set():
                    return
                self._put(HeartbeatNotice(rss=rss or 0))

    def _put(self, notice: Notice) -> None:
        """통지를 줄로 바꿔 쓰기 큐에 넣는다."""
        self._out.put(encode(notice))

    def _emit(self, job: _Job, build: Callable[[int], Notice], *, ends: str | None = None) -> None:
        """그 건의 다음 seq로 통지를 만들어 큐에 넣는다. 끝 통지를 보냈으면 진행 통지는 버린다.

        Args:
            build: seq를 받아 통지를 만드는 함수
            ends: 이 통지가 끝 통지면 그 종류("finished" · "failed"). ``ended``는 "ended"
        """
        with job.lock:
            if job.closed:
                return  # ended 뒤에는 아무것도 보내지 않는다
            if job.ended_by is not None and ends != "ended":
                return  # 끝 통지 뒤에는 ended만 — 둘째 끝 통지 · state · progress도 보내지 않는다
            job.seq += 1
            self._put(build(job.seq))
            if ends in ("finished", "failed"):
                job.ended_by = ends
            elif ends == "ended":
                job.closed = True

    # ============ 명령 ============

    def _read_loop(self) -> None:
        """명령 줄을 읽어 처리 스레드에 넘긴다. 입력이 끝나면 끝 표시를 세운다 (#825).

        로그를 쓰지 않는다 — 다른 스레드가 로그 핸들러 잠금을 쥐고 갇혀도 EOF를 읽어 끝을 알린다.
        예전에는 명령을 처리하는 스레드가 읽기까지 해서, 처리 중의 로그가 막히면 EOF를 읽지 못했다.
        """
        try:
            while True:
                line = self._read_command()
                self._inbox.put(line)
                if line is None:
                    return
        finally:
            self._ending.set()
            self._inbox.put(None)  # 읽기 함수가 예외를 내도 처리 스레드가 끝을 받는다

    def _command_loop(self) -> None:
        """넘겨받은 명령을 처리한다. 끝이면 도는 일을 모두 중지하고, 다 끝난 뒤 쓰기를 끝낸다."""
        while True:
            line = self._inbox.get()
            if line is None:
                break
            try:
                command = decode(line)
            except WireError:
                logger.exception("명령 줄을 읽지 못했다 — 버린다")
                continue
            if isinstance(command, ShutdownCommand):
                self._ending.set()
                break
            try:
                self._dispatch(command)
            except Exception:
                logger.exception("명령을 처리하지 못했다: %s", type(command).__name__)
        # 끝 명령 뒤에는 heartbeat를 보내지 않는다 — 도는 시도가 끝나기를 기다리는 동안에도 (#825)
        with self._beat_lock:
            self._closing.set()
        with self._jobs_lock:
            running = list(self._jobs.values())
        for job in running:
            if job.handle is not None:
                self._try(job.handle.stop)
        # 중지한 시도의 ended까지 쓴 뒤에 쓰기 스레드를 끝낸다 — 끝 표식은 마지막 줄 뒤에 들어간다
        with self._jobs_lock:
            settled = self._jobs_lock.wait_for(lambda: not self._jobs, SHUTDOWN_GRACE_SECONDS)
            left = list(self._jobs)
        if not settled:
            logger.warning("끝 명령 뒤 ended를 보내지 않은 시도를 두고 쓰기를 끝낸다: %s", left)
        self._out.put(None)

    def _dispatch(self, command) -> None:
        """명령 하나를 처리한다."""
        if isinstance(command, HelloCommand):
            self._put(ReadyNotice(protocol=PROTOCOL, pid=os.getpid()))
        elif isinstance(command, SubmitCommand):
            self._submit(command)
        elif isinstance(command, (PauseCommand, ResumeCommand, StopCommand, SuspendCommand)):
            self._transition(command)
        else:
            logger.warning("엔진이 받지 않는 명령: %s", type(command).__name__)

    def _submit(self, command: SubmitCommand) -> None:
        """다운로드 한 건을 서비스에 제출한다 — 상태 기계를 RUNNING에 두고 ``accepted``부터 알린다."""
        key = (command.job, command.attempt)
        content = content_of(command.content, command.job)
        if self._handover is not None:
            self._handover.take(key)
        content.moov_file = command.moov
        if command.resume is not None and command.resume.kind == WHOLE_SEGMENTS:
            content.whole_resume = command.resume
        elif command.resume is not None:
            content.section_resume = SectionResume.from_record(command.resume)
        candidates = tuple(content.selection_paths)
        content.selection_paths = _reserve(content.selection_paths, command.resume)
        data = DownloadData.from_content(content)
        data.model.start()  # 앱 쪽 거울이 제출 전에 한 전이와 같다 — 통지하지 않는다
        job = _Job(
            key,
            data,
            moov_files=_moov_paths(command),
            resume_moov=_resume_moov_path(command),
        )
        with self._jobs_lock:
            self._jobs[key] = job
        with job.lock:
            self._put(
                AcceptedNotice(
                    job=key[0], attempt=key[1], section_paths=tuple(content.selection_paths)
                )
            )
        try:
            job.task_logger = self._open_log(command, candidates, tuple(content.selection_paths))
            job.handle = self._service.submit(
                content,
                data=data,
                task_logger=job.task_logger,
                on_state_change=lambda state: self._emit(job, self._state_notice(key, state)),
                on_progress=lambda event: self._emit(job, self._progress_notice(key, event)),
                on_merge_start=lambda: self._emit(
                    job, lambda seq: MergeStartNotice(job=key[0], attempt=key[1], seq=seq)
                ),
                on_finished_counters=lambda counters: self._emit(
                    job, self._finished_notice(key, counters, data), ends="finished"
                ),
                on_failed_record=lambda failure, counters, record: self._fail(
                    job, failure, counters, record
                ),
                on_done=lambda: self._end(job),
                on_resume_point=lambda record: self._emit(
                    job,
                    lambda seq: ResumePointNotice(
                        job=key[0], attempt=key[1], seq=seq, record=record
                    ),
                ),
            )
        except Exception as e:
            # 지원하지 않는 컨텐츠 등 — 서비스가 받지 않았다. 실패로 알리고 끝낸다. 서비스가 닫을
            # 로거를 받지 못했으니 여기서 닫는다
            logger.exception("다운로드를 제출하지 못했다")
            if job.task_logger is not None:
                _close_log(job.task_logger)
            self._emit(
                job,
                self._failed_notice(key, failure_message_key(e), data.counters(), None),
                ends="failed",
            )
            job.submitted.set()
            self._end(job)
            return
        # 회수 함수를 붙이기 전에 제출 완료를 알린다 — 붙이면서 보류된 회수를 돌리면 _end가 이 신호를
        # 같은 스레드에서 기다린다
        job.submitted.set()
        if self._handover is not None:
            handle = job.handle
            self._handover.set_abandon(key, lambda: self._abandon(job, handle))

    def _open_log(
        self, command: SubmitCommand, candidates: tuple[str, ...], reserved: tuple[str, ...]
    ) -> TaskLogger | None:
        """이 시도의 다운로드 로거를 만들어 시작 정보 블록을 적는다 (#825). 공장이 없으면 None.

        시작 블록의 구간 경로는 앱이 보낸 후보다. 예약하면서 이름을 바꿨으면 바뀐 이름을 한 줄 더
        적는다(#818) — 예전에는 앱이 ``accepted``를 받아 같은 줄을 적었다.
        """
        if self._logger_factory is None:
            return None
        task_logger = self._logger_factory()
        try:
            task_logger.log_start_info(dict(command.log_info))
            if reserved and reserved != candidates:
                task_logger.log_section_paths_changed(candidates, reserved)
        except Exception:
            # 서비스에 넘기기 전이라 서비스가 닫지 않는다 — 파일 핸들러가 열린 채 남지 않게 닫는다
            _close_log(task_logger)
            raise
        return task_logger

    def _fail(
        self,
        job: _Job,
        failure: str | None,
        counters: DownloadCounters,
        record: ResumeRecord | None,
    ) -> None:
        """실패를 알린다. 기록이 moov 파일을 가리키면 그 파일은 끝날 때 지우지 않는다 (#818).

        앞 기록(이어받기 기록)의 파일도 남긴다 — 카드가 새 기록을 받았는지는 앱만 안다. 받았으면 앱이
        앞 기록의 파일을, 받지 않았으면 새 기록의 파일을 지운다 (#819).
        """
        if record is not None and record.moov_file is not None:
            job.kept_moov = record.moov_file.path
        self._emit(job, self._failed_notice(job.key, failure, counters, record), ends="failed")

    def _abandon(self, job: _Job, handle: DownloadHandle) -> None:
        """그 시도의 슬롯을 회수한다. 대기 큐에서 뺐으면 워커가 없으니 여기서 끝낸다.

        실행 중이던 시도는 갇힌 워커가 나중에 깨어나 끝낼 때 ``on_done``이 끝낸다 — 두 번 끝내지
        않는다.
        """
        if self._service.abandon(handle):
            self._end(job)

    def _transition(self, command) -> None:
        """상태 명령을 엔진의 상태 기계에 건다. 못 걸면 ``rejected``와 지금 상태를 알린다."""
        key = (command.job, command.attempt)
        with self._jobs_lock:
            job = self._jobs.get(key)
        if job is None or job.handle is None:
            logger.debug("끝난 시도의 명령은 버린다: %s %s", command.T, key)
            return
        handle = job.handle
        # 멈춘 워커가 전이하자마자 끝날 수 있다 — 걸기 전에 적고, 못 걸었으면 되돌린다. 받아들인
        # 뒤에 온 명령은 이 표시를 바꾸지 않는다
        suspending = command.T == "suspend" and not job.suspended
        if suspending:
            job.suspended = True
        changed = self._try(getattr(handle, command.T))  # 명령의 이름이 핸들의 메서드 이름이다
        if suspending and not changed:
            job.suspended = False
        if changed:
            # 전이 콜백이 state 통지를 보냈다. 일시정지 · 재개는 다운로드 로그에 한 줄 남긴다 (#78 ·
            # #825) — UI에서 엔진까지 닿았는지 로그로 본다
            line = _TRANSITION_LINES.get(command.T)
            task_logger = job.task_logger
            if line is not None and task_logger is not None:
                task_logger.info(line)
            return
        state = handle.state
        with job.lock:
            if job.closed:
                return  # 그 사이 ended를 보냈다 — 거절도 state도 보내지 않는다
            self._put(RejectedNotice(job=key[0], attempt=key[1], command=command.T, state=state))
        self._emit(job, self._state_notice(key, state))

    @staticmethod
    def _try(move: Callable[[], bool]) -> bool:
        """전이를 걸어 바뀌었는지 돌려준다. 허용되지 않는 전이는 바뀌지 않은 것이다."""
        try:
            return bool(move())
        except InvalidStateTransitionError:
            return False

    # ============ 끝 ============

    def _end(self, job: _Job) -> None:
        """``ended``를 보내고 그 시도를 놓는다. 서비스 워커가 끝날 때 워커 스레드에서 부른다."""
        job.submitted.wait()
        handle = job.handle
        if job.ended_by is not None:
            how = job.ended_by
        elif handle is None or handle.engine is None:
            how = "skipped"  # 시작하기 전에 중지했다
        elif job.suspended:
            how = "suspended"
        else:
            how = "stopped"
        key = job.key
        self._emit(
            job, lambda seq: EndedNotice(job=key[0], attempt=key[1], seq=seq, how=how), ends="ended"
        )
        with self._jobs_lock:
            self._jobs.pop(key, None)
            self._jobs_lock.notify_all()
        if self._handover is not None:
            self._handover.forget(key)
        if (handle is None or handle.engine is None) and job.data is not None:
            # 엔진이 돌지 않았다(대기 중 정지 · 제출 실패) — 다운로더가 풀 예약을 호스트가 푼다 (#818).
            # 끝난 방식(how)으로 가리지 않는다 — 제출 실패는 failed로 끝난다
            release_output_paths(job.data.content.selection_paths)
        _discard_moov_files(path for path in job.moov_files if path not in _kept_moov_paths(job))
        if job.data is not None:
            # 넘겨받은 해석된 객체를 놓는다 — 엔진 객체는 실패의 traceback 등으로 순환 수집기가 돌
            # 때까지 남을 수 있다. 예전에는 뷰모델이 엔진과 같은 Content의 이 칸을 비웠다(#309)
            content = job.data.content
            content.mp4_head = content.mp4_pending = None
            content.fmp4_head = content.ts_head = content.section_resume = None
            content.whole_resume = None
        # 콜백이 이 객체를 든다 — 이 객체가 핸들 · 공유 데이터를 놓아야 순환 없이 풀린다. 로거는
        # 서비스가 이미 닫았다
        job.handle = None
        job.data = None
        job.task_logger = None

    # ============ 통지 만들기 ============

    @staticmethod
    def _state_notice(key: JobKey, state: DownloadState) -> Callable[[int], Notice]:
        return lambda seq: StateNotice(job=key[0], attempt=key[1], seq=seq, state=state)

    @staticmethod
    def _progress_notice(key: JobKey, event: ProgressEvent) -> Callable[[int], Notice]:
        speed = None if event.speed is None else float(event.speed) * BYTES_PER_MB
        return lambda seq: ProgressNotice(
            job=key[0],
            attempt=key[1],
            seq=seq,
            downloaded=event.downloaded_size,
            total=event.total_size,
            speed=speed,
            active=event.active_threads,
            counters=event.counters or DownloadCounters(),
        )

    @staticmethod
    def _finished_notice(
        key: JobKey, counters: DownloadCounters, data: DownloadData
    ) -> Callable[[int], Notice]:
        elapsed = float(data.end_time - data.start_time)
        return lambda seq: FinishedNotice(
            job=key[0], attempt=key[1], seq=seq, counters=counters, elapsed=elapsed
        )

    @staticmethod
    def _failed_notice(
        key: JobKey, failure: str | None, counters: DownloadCounters, record: ResumeRecord | None
    ) -> Callable[[int], Notice]:
        return lambda seq: FailedNotice(
            job=key[0], attempt=key[1], seq=seq, key=failure, counters=counters, record=record
        )


# 전이한 상태 명령 → 다운로드 로그에 남기는 줄 (#78). 예전에는 앱 쪽 어댑터(DownloadTask)가 적었다
_TRANSITION_LINES = {"pause": "Download paused", "resume": "Download resumed"}


def _close_log(task_logger: TaskLogger) -> None:
    """서비스에 넘기지 못한 로거를 닫는다. 닫지 못해도 실패 · ended 통지는 이어 보낸다 (#825)."""
    try:
        task_logger.save_and_close()
    except Exception:
        logger.exception("다운로드 로그를 닫지 못했다")


def _reserve(paths: tuple[str, ...], resume: ResumeRecord | None) -> tuple[str, ...]:
    """앱이 보낸 후보 구간 경로를 예약 표로 다시 검사해 예약한다 (#818). 구간이 없으면 빈 튜플이다.

    이어받으면 기록의 경로(앞 실행의 것)로 다시 예약한다(``reserve_section_output_paths``) — 끝낸
    구간의 경로는 그대로 두고, 나머지는 디스크 · 예약 표를 피한다. 끝나지 않은 구간의 남긴 본문이
    있는 자리라 남긴 임시 파일은 피하지 않는다. 앱의 후보는 같은 경로에서 예약 표만 빼고 만든
    것이다(``resumed_section_candidates``). 새로 받으면 후보를 예약 표와 남긴 임시 파일로 다시
    검사한다(``reserve_new_section_output_paths``).
    """
    if not paths:
        return ()
    if resume is not None and len(resume.paths) == len(paths):
        return reserve_section_output_paths(resume.paths, frozenset(resume.done))
    return reserve_new_section_output_paths(paths)


def _moov_paths(command: SubmitCommand) -> tuple[str, ...]:
    """제출 명령이 넘긴 moov 파일의 경로 — 제출의 것과 이어받기 기록의 것 (#818)."""
    refs = (command.moov, None if command.resume is None else command.resume.moov_file)
    return tuple(dict.fromkeys(ref.path for ref in refs if ref is not None))


def _resume_moov_path(command: SubmitCommand) -> str | None:
    """제출 명령의 이어받기 기록이 가리키는 moov 파일 경로. 없으면 None (#819)."""
    resume = command.resume
    if resume is None or resume.moov_file is None:
        return None
    return resume.moov_file.path


def _kept_moov_paths(job: _Job) -> frozenset[str | None]:
    """시도가 끝날 때 지우지 않을 moov 파일 경로 (#819).

    실패 기록이 가리키는 파일과 이어받기 기록의 파일은 늘 남긴다. 이어받기 기록은 앱 카드가 든다 —
    카드가 다음 다운로드에 다시 싣거나, 완료 · 새 기록을 받으며 지운다. 완료를 알렸어도 앱이 그 통지를
    받았는지 호스트는 모른다 — 정지와 겹치면 앱은 완료를 버리고 기록을 계속 든다 (#823).
    """
    return frozenset({job.kept_moov, job.resume_moov})


def _discard_moov_files(paths) -> None:
    """넘겨받은 moov 파일을 지운다 (#818). 이미 없으면 아무 일도 없다 — 지우지 못해도 다운로드는 끝났다."""
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("moov 파일을 지우지 못했다: %s", path, exc_info=True)
