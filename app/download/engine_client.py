"""앱 대리 — ``DownloadService`` · ``DownloadHandle``과 같은 꼴을 엔진 명령 · 통지로 바꾼다 (#812).

뷰모델은 ``DownloadViewModel(content, service=…)`` 이음새로 이 대리를 쓴다. 대리는 제출한 컨텐츠를
``ContentSpec``으로, 이어받기 모델을 기록(``ResumeRecord``)으로 바꿔 명령 줄로 보내고, 읽기 스레드가
엔진의 통지 줄을 읽어 뷰모델이 넘긴 콜백으로 넘긴다. 콜백은 읽기 스레드에서 불린다 — 지금 엔진
관측 스레드에서 불리는 것과 같은 자리다(뷰모델은 콜백 안에서 시그널 emit까지만 한다).

- ``job``은 제출한 ``Content.id``, ``attempt``는 이 대리가 매기는 일련번호다
- 읽기 스레드는 ``(job, attempt)``가 이 대리가 제출한 시도가 아니면 통지를 버린다. 한 건 안에서
  ``seq``가 오르지 않으면 결함으로 기록하고 버린다
- 앱 쪽 상태 기계(제출 때 넘긴 ``data.model``)는 거울이다. 화면은 거울을 바로 바꾸고 명령을
  보낸다(``EngineJob.run_command``). 엔진의 ``state`` 통지는 보낸 명령의 답이 모두 온 뒤에만
  거울에 옮긴다 — 엔진이 거절하면(``rejected``) 뒤따르는 ``state``가 거울을 바로잡는다
- 대리는 서비스가 아니라 전송 공장을 받는다(``EngineTransport``, #825) — 서비스는 엔진 쪽이
  만든다. 같은 프로세스 큐 전송(``InProcessTransport``)과 자식 프로세스 전송
  (``app/download/child_transport.py``)이 있다
- 다운로드 로그 파일은 엔진 쪽이 만든다(#825). 대리는 앱이 만든 시작 정보 블록을
  ``submit.log_info``로 싣는다
- 같은 프로세스 전송은 JSON으로 보낼 수 없는 ``abandon``을 ``InProcessHandover``로 옆에 넘긴다.
  자식 전송의 ``abandon``은 엔진 프로세스를 끝낸다 — 다음 제출이 그 끝 확인을 한도까지 기다린 뒤
  새로 띄운다(오너 12-18)
- 엔진의 죽음과 멈춤은 자식 전송에서만 일어난다(#825, 설계 3.3):

  - 죽음 — 통지 EOF, 또는 엔진 프로세스가 끝났는데 ``EXIT_EOF_GRACE_SECONDS`` 안에 EOF가 없음.
    그 전송의 남은 시도를 ``Engine stopped`` 실패로 끝내고 전송을 버린다 — 다음 제출이 새로
    띄운다. 몇 번 죽어도 같다 — 알리기만 하고 시작을 막지 않는다(오너 12-18). 앱이 끝낸
    엔진(``closing``)의 EOF는 죽음으로 세지 않는다
  - 띄우지 못함 — 실행 실패(``OSError``) · 프로토콜 번호가 다름 · ``READY_SECONDS`` 안에 ``ready``가
    없음. 죽음과 같이 처리한다. 같은 프로세스 전송으로 바꾸지 않는다
  - 멈춤 — 통지(``heartbeat`` 포함)가 ``UNRESPONSIVE_SECONDS`` 동안 없음. 다시 오면 풀린다

  둘 다 ``watch``로 받은 콜백으로 알린다 — 읽기 · 감시 스레드에서 불린다
- 구간을 정할 때 받은 moov(``content.mp4_head`` · ``mp4_pending``)는 파일로 써 제출 명령의
  ``moov``에 싣는다(``app/download/moov_handoff.py``, #818). 구간 파일 경로는 후보로 보내고, 엔진이
  예약한 경로를 ``accepted`` 통지로 받아 ``on_accepted``로 넘긴다

스레드는 첫 제출 때 띄운다 — 뷰모델만 만들고 받지 않는 곳에서 스레드가 생기지 않게.
"""

import logging
import queue
import threading
import time
import weakref
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol

from core.models.content import Content
from core.models.content_convert import spec_of, stream_spec
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.download_task import DownloadTaskModel
from core.models.engine_wire import (
    AcceptedNotice,
    EndedNotice,
    FailedNotice,
    FileRef,
    FinishedNotice,
    HeartbeatNotice,
    MergeStartNotice,
    PauseCommand,
    ProgressNotice,
    RejectedNotice,
    ResumeCommand,
    ResumeRecord,
    ShutdownCommand,
    StateNotice,
    StopCommand,
    SubmitCommand,
    WireError,
    decode,
    encode,
)
from core.models.events import (
    DownloadCounters,
    FailedKeyCallback,
    FinishedCountersCallback,
    ProgressCallback,
    ProgressEvent,
)
from core.services.download_service import DownloadService, FailedRecordCallback
from core.services.engine_host import BYTES_PER_MB, EngineHost, InProcessHandover, TaskLogger

from app.download.child_transport import KILL_WAIT_SECONDS
from app.download.moov_handoff import discard_moov_file, write_moov_file

logger = logging.getLogger(__name__)

_COMMANDS = {"pause": PauseCommand, "resume": ResumeCommand, "stop": StopCommand}

# 통지가 이만큼(초) 없으면 엔진이 멈춘 것으로 본다 — 엔진은 1초마다 heartbeat를 보낸다(설계 3.3)
UNRESPONSIVE_SECONDS = 10.0
WATCH_SECONDS = 1.0  # 엔진의 멈춤 · 끝남을 살피는 간격(초)
# 엔진 프로세스가 끝난 것을 본 뒤 통지 EOF를 기다리는 한도(초) — 넘으면 EOF 없이 죽음으로 본다.
# 엔진이 띄운 프로세스가 통지 파이프를 물려받아 열어 두면 EOF가 오지 않는다
EXIT_EOF_GRACE_SECONDS = 1.0
# 새 엔진을 띄우기 전에 ■로 끝내는 중인 엔진의 끝 확인을 기다리는 한도(초) — 끝내기의 terminate 뒤
# 기다림과 kill 뒤 기다림을 합친 시간. 넘으면 기다리지 않고 새 엔진을 띄운다(오너 12-18)
RETIRED_END_WAIT_SECONDS = 2 * KILL_WAIT_SECONDS
# 띄운 엔진의 ready를 기다리는 한도(초) — 넘으면 띄우지 못한 것으로 보고 끝낸다. onefile 실행 파일의
# 풀기와 백신 검사 시간을 넉넉히 둔 값으로, 실행 파일 점검(ENGINE_CHECK_SECONDS)과 같다
READY_SECONDS = 30.0
# 엔진이 죽었거나 띄우지 못해 끝난 시도의 안내 키 — 다음 제출이 다시 띄운다
ENGINE_STOPPED_KEY = "Engine stopped"

_clock = time.monotonic  # 멈춤을 재는 시계 — 테스트가 바꿔 끼운다


class EngineTransport(Protocol):
    """앱 쪽에서 본 전송 — 명령 줄을 보내고 통지 줄을 받는다."""

    handover: InProcessHandover | None  # 같은 프로세스 전송에서만 있다

    def send(self, line: str) -> None:
        """명령 줄 하나를 보낸다."""

    def receive(self) -> str | None:
        """통지 줄 하나를 기다려 받는다. 끝이면 None."""


# 자식 전송은 이 밖에 ``heartbeats``(True) · ``closing`` · ``exited()`` · ``close()`` · ``kill()`` ·
# ``ready``(받기 전 None) · ``unusable``을 갖는다(``ChildProcessTransport``). 같은 프로세스 전송과 테스트의 전송
# 대역에는 없다 — 대리는 없으면 죽지도 멈추지도 않는 전송으로 본다(``_heartbeats`` · ``_closing`` ·
# ``_exited`` · ``_awaits_ready``)


class InProcessTransport:
    """같은 프로세스 안 전송 — 큐 둘로 이 프로세스의 엔진 호스트와 줄을 주고받는다."""

    def __init__(
        self,
        service: DownloadService,
        *,
        logger_factory: Callable[[], TaskLogger] | None = None,
    ) -> None:
        """호스트를 만들어 띄운다.

        Args:
            service: 엔진 쪽에서 다운로드를 돌릴 서비스
            logger_factory: 시도마다 다운로드 로그 파일을 만드는 함수 (#825). None이면 호스트가
                로거를 만들지 않는다(서비스가 무동작 로거를 쓴다)
        """
        self._commands: queue.Queue[str | None] = queue.Queue()
        self._notices: queue.Queue[str | None] = queue.Queue()
        self.handover = InProcessHandover()
        self.host = EngineHost(
            service,
            read_command=self._commands.get,
            write_line=self._notices.put,
            handover=self.handover,
            logger_factory=logger_factory,
        )
        self.host.start()

    def send(self, line: str) -> None:
        """명령 줄 하나를 호스트의 명령 큐에 넣는다."""
        self._commands.put(line)

    def receive(self) -> str | None:
        """호스트가 쓴 통지 줄 하나를 기다려 꺼낸다."""
        return self._notices.get()


class EngineJob:
    """제출한 한 시도의 핸들 — ``DownloadHandle``에서 뷰모델이 쓰는 꼴(``wait`` · ``elapsed_seconds``).

    상태 명령은 ``run_command``로 보낸다 — 거울(앱 쪽 상태 기계)의 전이와 명령 등록을 한 잠금
    안에서 한다. 읽기 스레드의 state 반영도 같은 잠금 안에서 해, 명령을 등록하기 전에 계산한
    "답이 다 왔다"로 그 뒤의 전이를 덮어쓰지 않는다.
    """

    def __init__(
        self,
        client: "EngineClient",
        key: tuple[str, int],
        mirror: DownloadTaskModel | None,
        *,
        on_progress: ProgressCallback | None,
        on_merge_start: Callable[[], None] | None,
        on_finished_counters: FinishedCountersCallback | None,
        on_failed_key: FailedKeyCallback | None,
        on_failed_record: FailedRecordCallback | None,
        on_accepted: Callable[[tuple[str, ...]], None] | None = None,
    ) -> None:
        self._client = client
        self.key = key
        self.mirror = mirror
        self.transport: EngineTransport | None = None  # 이 시도를 보낸 전송 — 제출한 뒤 정한다
        # 제출 명령에 실은 moov 파일 — 엔진이 시도를 끝내며 지운다. 엔진이 그 전에 끝나면 대리가 지운다
        self.moov_file: FileRef | None = None
        self.kept_moov: str | None = None  # 실패 기록이 가리켜 카드가 드는 moov 파일의 경로
        # 완료 · 실패를 넘겼다 — 그 뒤 엔진이 끝나도 실패를 다시 넘기지 않는다 (#825)
        self.concluded = False
        # 대리가 엔진의 끝으로 이 시도를 끝냈다 — 그 뒤 읽기 스레드에 남은 완료 · 실패 통지는 버린다
        self.closed_out = False
        self.on_progress = on_progress
        self.on_merge_start = on_merge_start
        self.on_finished_counters = on_finished_counters
        self.on_failed_key = on_failed_key
        self.on_failed_record = on_failed_record
        self.on_accepted = on_accepted  # 엔진이 예약한 구간 파일 경로를 받는다 (#818)
        # 통지 하나를 넘기는 동안과 끝 처리(``_close_out``)에서 쥔다 — 실패로 끝낸 뒤에 앞서 확인을
        # 지난 통지가 닿지 않게 한다. 통지를 넘기는 스레드가 끝 처리를 부를 수 있어 재진입을 허용한다.
        # ``_lock``보다 먼저 잡는다
        self.delivery = threading.RLock()
        self._lock = threading.Lock()
        self._pending = 0  # 보냈지만 답(state 통지)이 아직 오지 않은 상태 명령 수
        self._last_seq = 0  # 마지막으로 받은 seq
        self._elapsed = 0.0  # 완료 통지가 실은 걸린 시간(초)
        self._ended = threading.Event()

    def run_command(self, name: str, move: Callable[[], bool], *, always: bool = False) -> bool:
        """거울을 전이(move)하고, 바뀌었으면 상태 명령을 엔진에 보낸다. 답을 기다리지 않는다.

        전이와 명령 등록은 state 반영과 같은 잠금 안에서 한다 — 읽기 스레드가 답을 반영하는 사이에
        새 명령이 끼어 그 명령의 거울 전이가 앞선 답으로 덮이지 않게.

        Args:
            name: ``pause`` · ``resume`` · ``stop``
            move: 거울을 전이하고 바뀌었는지 돌려주는 함수
            always: True면 거울이 바뀌지 않았어도 명령을 보낸다(중지)

        Returns:
            거울이 바뀌었는지(move의 결과)
        """
        with self._lock:
            changed = bool(move())
            if not (changed or always):
                return changed
            self._pending += 1
        self._client._send(_COMMANDS[name](job=self.key[0], attempt=self.key[1]), self.transport)
        return changed

    def wait(self, timeout: float | None = None) -> bool:
        """그 시도의 ``ended`` 통지를 기다린다. 제한 시간 안에 왔으면 True."""
        return self._ended.wait(timeout)

    def elapsed_seconds(self) -> float:
        """다운로드에 걸린 시간(초) — 완료 통지가 실은 값. 완료 전이면 0."""
        return self._elapsed

    # ============ 읽기 스레드에서 부른다 ============

    def _fresh(self, seq: int) -> bool:
        """seq가 지난 것보다 크면 받아 적고 True. 아니면 결함으로 기록하고 False."""
        with self._lock:
            if seq <= self._last_seq:
                logger.error(
                    "엔진 통지의 seq가 오르지 않았다(%d → %d) — 버린다: %s",
                    self._last_seq,
                    seq,
                    self.key,
                )
                return False
            self._last_seq = seq
            return True

    def _conclude(self, kept_moov: str | None = None) -> bool:
        """완료 · 실패 통지를 넘기기 전에 부른다 — 넘길지 돌려준다 (#825).

        대리의 끝 처리(``_close_out``)와 같은 잠금 안에서 결과를 적는다. 끝 처리가 먼저 끝났으면
        False — 그 통지는 버린다(실패는 끝 처리가 넘겼다). 아니면 끝 처리가 이 결과를 보고 실패를
        다시 넘기지 않고, 실패 기록이 가리키는 moov 파일을 지우지 않는다.
        """
        with self._lock:
            if self.closed_out:
                return False
            self.concluded = True
            if kept_moov is not None:
                self.kept_moov = kept_moov
            return True

    def _close_out(self) -> bool:
        """엔진의 끝으로 이 시도를 끝낸다고 적는다 — 이미 결과를 넘겼는지 돌려준다 (#825).

        넘기는 중인 통지가 있으면 그 콜백이 끝나기를 기다린다.
        """
        with self.delivery, self._lock:
            self.closed_out = True
            return self.concluded

    def _take_state(self, state: DownloadState) -> None:
        """``state`` 통지 — 보낸 명령의 답이 모두 왔으면 거울에 옮긴다. 명령 등록과 같은 잠금 안에서."""
        with self._lock:
            if self._pending:
                self._pending -= 1
            if self._pending == 0 and self.mirror is not None:
                self.mirror.adopt(state)


class EngineClient:
    """``DownloadService``와 같은 꼴(``submit`` · ``abandon``)로 엔진에 명령을 보내는 앱 대리."""

    def __init__(self, transport_factory: Callable[[], EngineTransport]) -> None:
        """대리를 만든다. 전송 · 스레드는 첫 제출 때 만든다.

        서비스는 받지 않는다 — 엔진 쪽(같은 프로세스 전송이면 전송 공장)이 만든다 (#825).

        Args:
            transport_factory: 전송을 만드는 함수. 첫 제출 때, 그리고 엔진이 죽거나 앱이 끝낸 뒤의
                제출 때 부른다
        """
        self._transport_factory = transport_factory
        self._transport: EngineTransport | None = None
        self._lock = threading.Lock()
        self._jobs: dict[tuple[str, int], EngineJob] = {}
        self._attempt = 0
        self._deaths = 0  # 엔진이 죽은 횟수(로그용) — 띄우지 못한 것도 센다
        # 끝을 처리한 전송 — EOF와 프로세스 끝을 한 번만 처리한다. id가 아니라 객체의 약한 참조를 든다:
        # 놓인 전송의 id는 새 전송이 다시 받을 수 있고, 끝난 전송을 이 목록이 붙잡아 두지 않는다
        self._gone: list[weakref.ref[EngineTransport]] = []
        self._retired: list[
            EngineTransport
        ] = []  # 앱이 끝내는 중인 전송 — 앱을 닫을 때 마저 끝낸다
        # 끝내기 스레드가 아직 돌아오지 않은 끝내기 — 끝을 확인했거나 확인하지 못하고 끝나면 세운다.
        # 새 엔진을 띄우기 전에 기다린다(``_await_retired_ends``)
        self._ending: list[threading.Event] = []
        self._launched_at = 0.0  # 지금 전송을 만든 때(_clock) — ready가 늦는지 잰다
        self._last_notice = 0.0  # 지금 전송의 마지막 통지를 받은 때(_clock)
        self._unresponsive = False  # 지금 전송이 멈춘 것으로 보인다
        self._resident: int | None = None  # 지금 엔진 프로세스의 상주 메모리(바이트) — heartbeat 값
        self._watching = False  # 감시 스레드를 띄웠다
        # 감시 스레드의 세대 — shutdown이 올린다. 띄울 때의 세대와 다르면 감시 스레드가 끝난다
        self._watch_generation = 0
        self._on_died: Callable[[], None] | None = None
        self._on_responsive: Callable[[bool], None] | None = None
        self._on_crashed: Callable[[str], None] | None = None

    def watch(
        self,
        on_died: Callable[[], None],
        on_responsive: Callable[[bool], None],
        on_crashed: Callable[[str], None] | None = None,
    ) -> None:
        """엔진의 죽음 · 멈춤을 받을 콜백을 건다. 제출 전에 한 번 부른다 (#825).

        콜백은 읽기 · 감시 스레드에서 불린다 — 받는 쪽은 큐 연결 시그널로 메인 스레드에 넘긴다.
        죽음 콜백은 그 전송에 등록된 시도들의 실패 콜백보다 먼저 불린다. 엔진이 끝난 뒤 등록하려던
        시도(``submit``)의 실패는 다른 스레드에서 넘기므로 죽음 콜백과 차례가 정해지지 않는다 —
        받는 쪽은 둘의 차례에 기대지 않는다(뷰모델의 죽음 슬롯은 「응답 없음」만 끈다).

        Args:
            on_died: 엔진이 죽었다. 다음 제출이 새 엔진을 띄운다
            on_responsive: 엔진이 멈췄다(False) · 다시 통지가 온다(True)
            on_crashed: 엔진이 충돌 기록을 남기고 죽었다 — 가려진 기록을 받는다. 다른 콜백과 차례가 정해지지 않는다 (#885)
        """
        self._on_died = on_died
        self._on_crashed = on_crashed
        self._on_responsive = on_responsive

    def unresponsive(self) -> bool:
        """지금 엔진이 멈춘 것으로 보이는지 — 통지가 ``UNRESPONSIVE_SECONDS`` 넘게 없다."""
        return self._unresponsive

    def resident_bytes(self) -> int | None:
        """엔진 프로세스의 상주 메모리(바이트) — 마지막 heartbeat 값. 자식 엔진이 없으면 None."""
        return self._resident

    def submit(
        self,
        content: Content,
        *,
        data: DownloadData,
        log_info: Mapping[str, str] | None = None,
        on_progress: ProgressCallback | None = None,
        on_merge_start: Callable[[], None] | None = None,
        on_finished_counters: FinishedCountersCallback | None = None,
        on_failed_key: FailedKeyCallback | None = None,
        on_failed_record: FailedRecordCallback | None = None,
        on_accepted: Callable[[tuple[str, ...]], None] | None = None,
    ) -> EngineJob:
        """다운로드를 엔진에 제출한다 — 제출 명령을 보내고 바로 돌아온다.

        ``data.model``을 그 시도의 상태 거울로 쓴다(부르는 쪽이 제출 전에 RUNNING으로 둔다).
        이어받기 모델(``content.section_resume``)은 기록으로 바꿔 싣는다. 구간을 정할 때 받은
        moov는 파일로 써 싣는다(#818) — 이 대리가 부르는 스레드(메인)에서 쓴다.

        엔진을 띄우지 못했으면 그 시도를 엔진 죽음과 같은 실패(``ENGINE_STOPPED_KEY``)로 끝낸다 —
        실패 콜백은 다른 스레드에서 불린다.

        Args:
            log_info: 다운로드 로그 시작 정보 블록 — 이름 → 글, 적을 차례대로 (#825). 엔진이
                로그 파일을 만들어 적는다
            on_accepted: 엔진이 받아 예약한 구간 파일 경로(구간 목록 순서)를 받는 콜백 (#818).
                읽기 스레드에서 불린다. 구간 다운로드가 아니면 빈 튜플이다

        Raises:
            ValueError: data.content가 content가 아닐 때
        """
        if data.content is not content:
            raise ValueError("data.content가 제출한 content와 같은 객체여야 한다")
        transport = self._ensure_started()
        # moov 파일은 등록 전에 쓴다 — 등록 직후 엔진이 죽으면 끝 처리가 이 파일을 지울 수 있게 (#825)
        moov_file = None
        if transport is not None:
            moov_file = write_moov_file(content.mp4_head or content.mp4_pending)
        with self._lock:
            self._attempt += 1
            key = (content.id, self._attempt)
            job = EngineJob(
                self,
                key,
                data.model,
                on_progress=on_progress,
                on_merge_start=on_merge_start,
                on_finished_counters=on_finished_counters,
                on_failed_key=on_failed_key,
                on_failed_record=on_failed_record,
                on_accepted=on_accepted,
            )
            job.transport = transport
            job.moov_file = moov_file
            # 띄운 직후 엔진이 죽어 끝 처리가 이 등록보다 먼저 끝났다 — 그 전송에 등록하면 이 시도를
            # 끝낼 곳이 없다. 끝 처리와 같은 잠금 안에서 본다 (#825)
            # ready가 없어 끝내는 중인 전송도 같다 — 그 시도들의 실패를 이미 넘겼을 수 있다
            stopped = transport is not None and (
                _held(self._gone, transport) or any(held is transport for held in self._retired)
            )
            if transport is not None and not stopped:
                self._jobs[key] = job
        if transport is None:
            self._fail_unlaunched(job)
            return job
        if stopped:
            logger.warning("제출하기 전에 엔진이 끝났다 — 이 시도를 실패로 끝낸다: %s", key)
            discard_moov_file(moov_file)
            self._fail_unlaunched(job)
            return job
        if transport.handover is not None:
            transport.handover.hand(key)
        transport.send(
            encode(
                SubmitCommand(
                    job=key[0],
                    attempt=key[1],
                    content=spec_of(content),
                    resume=_record_of(content),
                    moov=job.moov_file,
                    log_info=dict(log_info or {}),
                )
            )
        )
        return job

    def abandon(self, job: EngineJob) -> None:
        """응답 없는 시도를 놓는다 (#137).

        같은 프로세스 전송은 서비스 슬롯을 회수한다. 자식 전송은 그 엔진 프로세스를 끝낸다 — 앱이
        끝낸 것이라 죽음으로 세지 않고, 다음 제출이 새로 띄운다(오너 12-18). 끝내기(terminate →
        kill)는 다른 스레드에서 한다 — 부르는 쪽(메인)을 기다리게 하지 않는다. 다음 제출은 새 엔진을
        띄우기 전에 이 끝내기가 돌아오기를 기다린다(``_await_retired_ends``).
        """
        transport = job.transport
        if transport is None:
            return
        if transport.handover is not None:
            transport.handover.abandon(job.key)
            return
        if not _heartbeats(transport):
            return
        returned = threading.Event()
        with self._lock:
            if self._transport is transport:
                self._transport = None
                self._unresponsive = False
                self._resident = None
            if transport not in self._retired:
                self._retired.append(transport)
            self._ending.append(returned)
        logger.warning("시도가 끝나지 않아 엔진 프로세스를 끝낸다 — 다음 다운로드에서 새로 띄운다")

        def end() -> None:
            # 끝낸 엔진이 띄운 프로세스가 통지 파이프를 쥐고 있으면 EOF가 오지 않는다 — 감시 스레드도
            # 놓인 전송은 살피지 않는다. 엔진이 끝난 것을 확인하면 그 전송의 시도들을 직접 끝낸다.
            # 확인하지 못했으면 시도를 끝내지 않는다 — 카드 기록이 남고, 앱을 닫을 때 다시 끝낸다
            try:
                if transport.kill() is False:
                    logger.error("끝낸 엔진이 끝나지 않았다 — 그 시도를 끝나지 않은 것으로 둔다")
                    return
                self._forget_retired(transport)
                self._transport_ended(transport)
            finally:
                with self._lock:
                    # 컴프리헨션을 쓰지 않는다 — try 안의 return 때문에 Nuitka가 finally 절을
                    # 나가는 길마다 복제하고, 복제한 컴프리헨션의 임시 변수 이름이 겹쳐 빌드가 멈춘다
                    self._ending.remove(returned)
                returned.set()

        threading.Thread(target=end, name="EngineClient-kill", daemon=True).start()

    def shutdown(self) -> None:
        """앱을 닫을 때 엔진 프로세스를 끝낸다 — ``shutdown`` 명령을 보내고 끝나기를 한도까지 기다린다.

        자식 전송에만 할 일이 있다. 같은 프로세스 전송은 아무것도 하지 않는다 — 닫는 순서가
        지금까지와 같다. ``abandon``으로 끝내는 중인 엔진도 여기서 마저 끝낸다. 메인 스레드에서
        부르며, 엔진이 명령에 따르지 않으면 terminate · kill까지 몇 초 걸릴 수 있다.
        """
        with self._lock:
            transport = self._transport
            if transport is not None and not _heartbeats(transport):
                transport = None
            if transport is not None:
                self._transport = None
            retired = list(self._retired)
            self._watch_generation += 1  # 감시 스레드를 끝낸다 — 다음 제출이 새로 띄운다
            self._watching = False
        if transport is not None:
            transport.send(encode(ShutdownCommand()))
            transport.close()
        for old in retired:
            if old.kill() is False:
                logger.error(
                    "앱을 닫는데 끝낸 엔진이 끝나지 않았다 — 그 시도를 끝나지 않은 것으로 둔다"
                )
                continue
            self._forget_retired(old)
            self._transport_ended(old)

    def _forget_retired(self, transport: EngineTransport) -> None:
        """끝난 것을 확인한 엔진을 앱이 끝내는 중인 목록에서 뺀다 — 그 뒤 끝 처리가 그 시도를 끝낸다."""
        with self._lock:
            self._retired = [held for held in self._retired if held is not transport]

    # ============ 전송 ============

    def _ensure_started(self) -> EngineTransport | None:
        """지금 전송을 돌려준다. 없으면 만들고 읽기 스레드를 띄운다.

        엔진이 몇 번 죽었어도 새로 띄운다(오너 12-18). 띄우지 못하면 죽음으로 세고 알린 뒤 None을
        돌려준다 — 다음 제출이 다시 띄워 본다. 새로 띄우기 전에 ■로 끝내는 중인 엔진의 끝 확인을
        기다린다(``_await_retired_ends``).
        """
        with self._lock:
            if self._transport is not None:
                return self._transport
            ending = list(self._ending)
        if ending:
            self._await_retired_ends(ending)
        with self._lock:
            if self._transport is not None:
                return self._transport
            try:
                transport = self._transport_factory()
            except OSError:
                logger.exception("엔진 프로세스를 띄우지 못했다 — 이 다운로드를 실패로 끝낸다")
                transport = None
            if transport is not None:
                if _heartbeats(transport):
                    transport.on_crashed = self._on_crashed
                self._transport = transport
                self._launched_at = _clock()
                self._last_notice = self._launched_at
                self._unresponsive = False
                self._resident = None
                threading.Thread(
                    target=self._read_loop,
                    args=(transport,),
                    name="EngineClient-reader",
                    daemon=True,
                ).start()
                if _heartbeats(transport) and not self._watching:
                    self._watching = True
                    threading.Thread(
                        target=self._watch_loop,
                        args=(self._watch_generation,),
                        name="EngineClient-watch",
                        daemon=True,
                    ).start()
                return transport
            self._deaths += 1
        self._notify_died()
        return None

    def _await_retired_ends(self, ending: list[threading.Event]) -> None:
        """■로 끝내는 중인 엔진의 끝내기가 돌아오기를 기다린다 — 다 합쳐 ``RETIRED_END_WAIT_SECONDS``까지.

        끝을 확인하기 전에 새 엔진을 띄우면 두 엔진이 같은 이어받기 임시 파일 · 구간 경로를 받을
        수 있다 — 두 엔진은 예약 표를 공유하지 않는다. 보통은 바로 돌아온다. 엔진이 안 끝나는
        최악에는 부른 스레드(메인)가 한도만큼 멈춘다(오너 12-18). 한도를 넘기면 그 시도 · 카드
        기록을 남긴 채(앱을 닫을 때 다시 끝낸다) 새 엔진을 띄운다. 잠금 밖에서 부른다 — 끝내기
        스레드가 끝 처리에서 잠금을 잡는다.
        """
        deadline = time.monotonic() + RETIRED_END_WAIT_SECONDS
        for returned in ending:
            if not returned.wait(max(0.0, deadline - time.monotonic())):
                logger.warning(
                    "끝내는 엔진의 끝을 %.0f초 안에 확인하지 못했다 — 새 엔진을 띄운다",
                    RETIRED_END_WAIT_SECONDS,
                )
                return

    def _notify_died(self) -> None:
        """죽음 콜백을 부른다 — 잠금 밖에서. 콜백의 예외는 기록하고 삼킨다."""
        logger.error("엔진이 죽었다(%d번째) — 다음 다운로드에서 다시 띄운다", self._deaths)
        if self._on_died is None:
            return
        try:
            self._on_died()
        except Exception:
            logger.exception("엔진 죽음을 넘기지 못했다")

    def _notify_responsive(self, responsive: bool) -> None:
        """멈춤 콜백을 부른다 — 잠금 밖에서. 콜백의 예외는 기록하고 삼킨다."""
        if responsive:
            logger.info("엔진이 다시 응답한다")
        else:
            logger.warning("엔진이 %.0f초 넘게 응답하지 않는다", UNRESPONSIVE_SECONDS)
        if self._on_responsive is None:
            return
        try:
            self._on_responsive(responsive)
        except Exception:
            logger.exception("엔진 응답 상태를 넘기지 못했다")

    def _fail_unlaunched(self, job: EngineJob) -> None:
        """엔진에 닿지 못한 시도를 실패로 끝낸다 — 실패 · ended 통지를 받은 것처럼 넘긴다 (#825).

        띄우지 못했을 때와 띄운 엔진이 제출 전에 죽었을 때 모두 ``ENGINE_STOPPED_KEY``로 끝낸다 —
        어느 쪽이든 다음 제출이 다시 띄운다.

        다른 스레드에서 넘긴다. 콜백은 읽기 스레드에서 불린다는 계약이라, 뷰모델은 콜백을 받으면
        시그널을 emit하고 메인 스레드 슬롯에서 실패를 처리한다. ``submit``을 부른 스레드(메인)에서
        바로 부르면 그 슬롯이 ``submit``이 돌아오기 전에 돌아, 아직 핸들이 없는 시도의 늦은
        실패로 보고 버린다.
        """

        def fail() -> None:
            try:
                _deliver_failure(job, ENGINE_STOPPED_KEY, DownloadCounters(), None)
            except Exception:
                logger.exception("엔진에 닿지 못한 실패를 넘기지 못했다: %s", job.key)
            finally:
                job._ended.set()  # 뒤따르는 ended 통지가 없다 — 콜백이 실패해도 wait를 끝낸다

        threading.Thread(target=fail, name="EngineClient-launch-failed", daemon=True).start()

    def _send(self, command, transport: EngineTransport | None) -> None:
        """명령을 줄로 바꿔 그 시도의 전송으로 보낸다. 전송이 없거나 끝났으면 버린다.

        엔진이 죽었거나 앱이 끝낸 전송에는 보내지 않는다 — 그 시도는 실패 · ended로 끝난다.
        """
        if transport is None or _closing(transport) or _held(self._gone, transport):
            logger.debug("엔진이 없어 명령을 버린다: %s", type(command).__name__)
            return
        transport.send(encode(command))

    def _read_loop(self, transport: EngineTransport) -> None:
        """통지 줄을 읽어 그 시도의 콜백으로 넘긴다 — 읽기 스레드 본체. 끝(None)이면 전송을 끝낸다."""
        while True:
            line = transport.receive()
            if line is None:
                if getattr(transport, "unusable", False):
                    self._end_unready(transport, "프로토콜 번호가 다르다")
                    return
                if getattr(transport, "unended", False):
                    taken = self._end_unready(transport, "통지 EOF 뒤에도 끝나지 않는다")
                    # 그 사이 shutdown이 전송을 가져갔다 — 끝이 확인되면 여기서 남은 시도를 끝낸다 (#836)
                    if not taken and transport.kill() is not False:
                        self._transport_ended(transport)
                    return
                # 같은 프로세스 전송은 끝이 없다 — 지금까지처럼 조용히 끝난다(전송 · 시도 그대로)
                if _heartbeats(transport):
                    self._transport_ended(transport)
                return
            with self._lock:
                if self._transport is transport:
                    self._last_notice = _clock()
                    revived = self._unresponsive
                    self._unresponsive = False
                else:
                    revived = False
            if revived:
                self._notify_responsive(True)
            try:
                notice = decode(line)
            except WireError:
                logger.exception("엔진 통지 줄을 읽지 못했다 — 버린다")
                continue
            try:
                self._deliver(notice, transport)
            except Exception:
                logger.exception("엔진 통지를 넘기지 못했다: %s", type(notice).__name__)

    def _watch_loop(self, generation: int) -> None:
        """지금 자식 전송의 멈춤 · 프로세스 끝을 살핀다 — 감시 스레드 본체 (#825).

        통지가 ``UNRESPONSIVE_SECONDS`` 넘게 없으면 멈춤을 알린다(풀림은 읽기 스레드가 알린다).
        프로세스가 끝났는데 ``EXIT_EOF_GRACE_SECONDS`` 안에 EOF가 없으면 그 전송을 끝낸다.
        ``READY_SECONDS`` 안에 ``ready``가 없으면 엔진을 끝내고 죽음으로 처리한다. ``shutdown``이 세대를 올리면 끝난다.
        """
        exited: tuple[EngineTransport, float] | None = None  # 끝난 것을 본 전송과 그때
        while True:
            time.sleep(WATCH_SECONDS)
            with self._lock:
                if self._watch_generation != generation:
                    return
                transport = self._transport
                if transport is None or not _heartbeats(transport):
                    exited = None
                    continue
                now = _clock()
                stalled = not self._unresponsive and now - self._last_notice > UNRESPONSIVE_SECONDS
                if stalled:
                    self._unresponsive = True
                overdue = _awaits_ready(transport) and now - self._launched_at > READY_SECONDS
            if overdue:
                self._end_unready(transport, f"{READY_SECONDS:.0f}초 안에 ready를 보내지 않았다")
                exited = None
                continue
            if stalled:
                self._notify_responsive(False)
            if not _exited(transport):
                exited = None
                continue
            if exited is None or exited[0] is not transport:
                exited = (transport, now)
            elif now - exited[1] >= EXIT_EOF_GRACE_SECONDS:
                logger.warning("엔진 프로세스가 끝났는데 통지 EOF가 없다 — 끝난 것으로 본다")
                self._transport_ended(transport)
                exited = None

    def _end_unready(self, transport: EngineTransport, why: str) -> bool:
        """쓸 수 없는 엔진을 끝내고 그 시도들을 죽음과 같은 실패로 끝낸다.

        ``ready``가 한도 안에 없으면 감시 스레드가, 프로토콜 번호가 다르거나 통지 EOF 뒤 엔진의 끝을
        확인하지 못하면(``unended``, #836) 읽기 스레드가 부른다.

        끝내기가 돌아온 뒤 실패를 넘긴다. 실패를 받은 쪽이 곧바로 다음 카드를 제출하므로, 먼저 넘기면
        두 엔진이 함께 돈다. 끝을 확인하지 못해도 실패는 넘긴다(``_fail_unended``) — 넘기지 않으면
        카드가 계속 받는 중으로 남는다.

        Returns:
            이 호출이 전송을 맡았는지. 이미 지금 전송이 아니면(죽음 처리 · ``abandon`` · ``shutdown``이
            가져감) 아무것도 하지 않고 False
        """
        returned = threading.Event()
        with self._lock:
            if self._transport is not transport:
                return False  # 그 사이 죽었거나 앱이 끝냈다 — 그쪽이 시도를 끝낸다
            self._transport = None
            self._unresponsive = False
            self._resident = None
            self._retired.append(transport)
            self._ending.append(returned)
        logger.error("엔진을 쓸 수 없어 끝낸다 — %s", why)
        try:
            confirmed = transport.kill() is not False
        except Exception:
            logger.exception("쓸 수 없는 엔진을 끝내지 못했다")
            confirmed = False
        with self._lock:
            self._ending.remove(returned)
        returned.set()
        if confirmed:
            self._transport_ended(transport, died=True)
        else:
            self._fail_unended(transport)
        return True

    def _fail_unended(self, transport: EngineTransport) -> None:
        """끝난 것을 확인하지 못한 엔진의 시도들을 실패로 넘긴다 — ended는 세우지 않는다.

        엔진이 아직 돌 수 있다. 전송은 앱이 끝내는 중인 목록에, 시도는 등록된 채로, 제출 moov 파일은
        지우지 않고 둔다 — 앱을 닫을 때(``shutdown``) 다시 끝내 확인되면 그때 정리한다. 엔진이 늦게
        보낸 통지는 ``ended``만 받는다(``_deliver``).
        """
        logger.error("쓸 수 없는 엔진이 끝나지 않았다 — 앱을 닫을 때 다시 끝낸다")
        with self._lock:
            jobs = [job for job in self._jobs.values() if job.transport is transport]
            self._deaths += 1
        self._notify_died()
        for job in jobs:
            if job._close_out():
                continue
            try:
                _deliver_failure(job, ENGINE_STOPPED_KEY, DownloadCounters(), None)
            except Exception:
                logger.exception("쓸 수 없는 엔진의 실패를 넘기지 못했다: %s", job.key)

    def _transport_ended(self, transport: EngineTransport, *, died: bool | None = None) -> None:
        """전송이 끝났다(EOF · 프로세스 끝) — 그 전송의 남은 시도를 끝낸다. 한 번만 처리한다.

        ``abandon``으로 끝내는 중인 전송(``_retired``)이면 아무것도 하지 않는다 — 엔진이 끝난 것을
        확인한 쪽이 목록에서 뺀 뒤 다시 부른다. 앱이 끝낸 전송(``closing``)이면 시도들의 ended만
        세운다. 아니면 엔진의 죽음이다: 죽음을
        세고 알린 뒤, 시도들을 ``Engine stopped`` 실패로 끝낸다. 지금 전송이면 버린다 — 다음
        제출이 새로 띄운다. 몇 번째 죽음이든 같다(#825, 오너 12-18).

        Args:
            died: 죽음으로 셀지. None이면 전송의 ``closing``으로 정한다. 값을 넘기는 쪽은 엔진이
                끝난 것을 확인했다 — 끝내는 중인 목록에서 빼는 일과 끝 처리를 한 잠금 안에서 해,
                그 사이에 읽기 스레드의 EOF가 실패 없이 시도를 끝내지 못하게 한다
        """
        with self._lock:
            if _held(self._gone, transport):
                return
            if died is not None:
                self._retired = [held for held in self._retired if held is not transport]
            elif any(retired is transport for retired in self._retired):
                # 앱이 끝내는 중인 엔진의 EOF — 엔진이 끝난 것을 확인한 쪽(끝내기 스레드 · shutdown)이
                # 목록에서 뺀 뒤 다시 부른다. 그 전에는 시도를 끝내지도 파일을 지우지도 않는다 (#825)
                return
            self._gone = [ref for ref in self._gone if ref() is not None]
            self._gone.append(weakref.ref(transport))
            if self._transport is transport:
                self._transport = None
                self._unresponsive = False
                self._resident = None
            jobs = [job for job in self._jobs.values() if job.transport is transport]
            for job in jobs:
                self._jobs.pop(job.key, None)
            if died is None:
                died = not _closing(transport)
            if died:
                self._deaths += 1
        concluded = {job.key: job._close_out() for job in jobs}
        for job in jobs:
            _discard_unkept_moov(job)
        if not died:
            logger.info("엔진 전송이 끝났다 — 남은 시도 %d개", len(jobs))
            for job in jobs:
                job._ended.set()
            return
        self._notify_died()
        for job in jobs:
            if concluded[job.key]:
                # 완료 · 실패를 이미 넘겼다 — ended만 오지 않았다. 그 결과를 그대로 둔다
                job._ended.set()
                continue
            try:
                _deliver_failure(job, ENGINE_STOPPED_KEY, DownloadCounters(), None)
            except Exception:
                logger.exception("엔진 죽음의 실패를 넘기지 못했다: %s", job.key)
            finally:
                job._ended.set()

    def _deliver(self, notice, transport: EngineTransport) -> None:
        """통지 하나를 그 시도의 거울 · 콜백에 넘긴다. 이 대리의 시도가 아니면 버린다."""
        if isinstance(notice, HeartbeatNotice):
            with self._lock:
                if self._transport is transport:
                    self._resident = notice.rss
            return
        key = (getattr(notice, "job", None), getattr(notice, "attempt", None))
        with self._lock:
            job = self._jobs.get(key)
        if job is None:
            logger.debug("지금 시도가 아닌 엔진 통지는 버린다: %s %s", type(notice).__name__, key)
            return
        with job.delivery:
            self._deliver_to(job, notice)

    def _deliver_to(self, job: EngineJob, notice) -> None:
        """통지 하나를 그 시도에 넘긴다 — ``job.delivery``를 쥐고 부른다."""
        key = job.key
        seq = getattr(notice, "seq", None)
        if seq is not None and not job._fresh(seq):
            return
        if job.closed_out and not isinstance(notice, EndedNotice):
            # 대리가 이미 끝낸 시도 — 끝나지 않은 엔진의 늦은 통지가 실패한 카드를 바꾸지 않게 한다
            if isinstance(notice, FailedNotice):
                _discard_late_moov(job, notice.record)
            return
        if isinstance(notice, StateNotice):
            job._take_state(notice.state)
        elif isinstance(notice, ProgressNotice):
            if job.on_progress is not None:
                job.on_progress(_progress_event(notice))
        elif isinstance(notice, MergeStartNotice):
            if job.on_merge_start is not None:
                job.on_merge_start()
        elif isinstance(notice, FinishedNotice):
            if not job._conclude():
                return
            job._elapsed = notice.elapsed
            if job.on_finished_counters is not None:
                job.on_finished_counters(notice.counters)
        elif isinstance(notice, FailedNotice):
            record = notice.record
            kept = record.moov_file.path if record is not None and record.moov_file else None
            if not job._conclude(kept):
                return
            _deliver_failure(job, notice.key, notice.counters, record)
        elif isinstance(notice, EndedNotice):
            with self._lock:
                self._jobs.pop(key, None)
            job._ended.set()
        elif isinstance(notice, AcceptedNotice):
            # 엔진이 예약한 구간 파일 경로 — 후보와 다를 수 있다 (#818). 거울은 바꾸지 않는다
            if job.on_accepted is not None:
                job.on_accepted(tuple(notice.section_paths))
        elif isinstance(notice, RejectedNotice):
            # 거절은 거울을 바꾸지 않는다 — 거절 뒤에는 state 통지가 따른다
            logger.debug("엔진 통지: %s %s", type(notice).__name__, key)


def _record_of(content: Content) -> ResumeRecord | None:
    """제출할 컨텐츠의 이어받기 모델을 기록으로 바꾼다. 없으면 None."""
    resume = content.section_resume
    if resume is None:
        return None
    return resume.to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at=datetime.now(UTC).isoformat(),
    )


def _progress_event(notice: ProgressNotice) -> ProgressEvent:
    """진행 통지를 엔진이 낸 꼴의 진행 이벤트로 되돌린다 — 속도는 MB/s로."""
    return ProgressEvent(
        downloaded_size=notice.downloaded,
        total_size=notice.total,
        speed=None if notice.speed is None else notice.speed / BYTES_PER_MB,
        active_threads=notice.active,
        counters=notice.counters,
    )


def _held(refs: list[weakref.ref[EngineTransport]], transport: EngineTransport) -> bool:
    """약한 참조 목록에 그 전송 객체가 있는지 — 같은 객체인지로 잰다(전송의 ``==``를 부르지 않는다)."""
    return any(ref() is transport for ref in refs)


def _heartbeats(transport: EngineTransport) -> bool:
    """전송이 heartbeat를 보내는 자식 전송인지 — 죽음 · 멈춤을 잴 전송이다."""
    return bool(getattr(transport, "heartbeats", False))


def _closing(transport: EngineTransport) -> bool:
    """앱이 그 전송의 엔진을 끝내는 중인지 — 그 뒤의 끝은 죽음이 아니다."""
    return bool(getattr(transport, "closing", False))


def _awaits_ready(transport: EngineTransport) -> bool:
    """자식 전송이 아직 ``ready``를 받지 못했는지. ``ready``가 없는 전송은 False."""
    return getattr(transport, "ready", True) is None


def _exited(transport: EngineTransport) -> bool:
    """전송의 엔진 프로세스가 끝났는지. 프로세스가 없는 전송은 False."""
    exited = getattr(transport, "exited", None)
    return bool(exited()) if exited is not None else False


def _discard_unkept_moov(job: EngineJob) -> None:
    """끝난 엔진이 지우지 못한 그 시도의 제출 moov 파일을 지운다 (#825).

    엔진은 시도를 끝내며 제출 moov 파일을 지운다. 엔진이 그 전에 끝나면(죽음 · 앱이 끝냄) 파일이
    남는다. 실패 기록이 그 파일을 가리키면 카드가 기록과 함께 들므로 지우지 않는다(#818).
    """
    moov_file = job.moov_file
    if moov_file is None or moov_file.path == job.kept_moov:
        return
    discard_moov_file(moov_file)


def _discard_late_moov(job: EngineJob, record: ResumeRecord | None) -> None:
    """버리는 실패 기록이 제출 moov 파일을 가리키면 지운다 — 호스트는 기록이 가리키는 파일을 남긴다.

    다른 파일이면 카드가 든 앞 기록의 것이라 지우지 않는다.
    """
    kept = record.moov_file if record is not None else None
    if kept is not None and job.moov_file is not None and kept.path == job.moov_file.path:
        discard_moov_file(kept)


def _deliver_failure(
    job: EngineJob, key: str | None, counters: DownloadCounters, record: ResumeRecord | None
) -> None:
    """실패 통지를 넘긴다 — 기록 콜백이 있으면 그것을, 없으면 키 콜백을 부른다."""
    if job.on_failed_record is not None:
        job.on_failed_record(key, counters, record)
    elif job.on_failed_key is not None:
        job.on_failed_key(key, counters)
