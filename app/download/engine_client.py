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
  만든다. 이번에는 같은 프로세스 큐 전송만 둔다(``InProcessTransport``). 자식 프로세스 전송은 다음
  단계(P3b-2)가 더한다
- 다운로드 로그 파일은 엔진 쪽이 만든다(#825). 대리는 앱이 만든 시작 정보 블록을
  ``submit.log_info``로 싣는다
- 같은 프로세스 전송은 JSON으로 보낼 수 없는 ``abandon``을 ``InProcessHandover``로 옆에 넘긴다 —
  P3b-3이 걷어 낸다
- ``heartbeat`` 통지는 받아서 버린다 — 멈춤 판정은 P3b-3이 더한다
- 구간을 정할 때 받은 moov(``content.mp4_head`` · ``mp4_pending``)는 파일로 써 제출 명령의
  ``moov``에 싣는다(``app/download/moov_handoff.py``, #818). 구간 파일 경로는 후보로 보내고, 엔진이
  예약한 경로를 ``accepted`` 통지로 받아 ``on_accepted``로 넘긴다

스레드는 첫 제출 때 띄운다 — 뷰모델만 만들고 받지 않는 곳에서 스레드가 생기지 않게.
"""

import logging
import queue
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol

from core.models.content import Content
from core.models.content_spec import spec_of, stream_spec
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.download_task import DownloadTaskModel
from core.models.engine_wire import (
    AcceptedNotice,
    EndedNotice,
    FailedNotice,
    FinishedNotice,
    HeartbeatNotice,
    MergeStartNotice,
    PauseCommand,
    ProgressNotice,
    RejectedNotice,
    ResumeCommand,
    ResumeRecord,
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

from app.download.moov_handoff import write_moov_file

logger = logging.getLogger(__name__)

_COMMANDS = {"pause": PauseCommand, "resume": ResumeCommand, "stop": StopCommand}


class EngineTransport(Protocol):
    """앱 쪽에서 본 전송 — 명령 줄을 보내고 통지 줄을 받는다."""

    handover: InProcessHandover | None  # 같은 프로세스 전송에서만 있다

    def send(self, line: str) -> None:
        """명령 줄 하나를 보낸다."""

    def receive(self) -> str | None:
        """통지 줄 하나를 기다려 받는다. 끝이면 None."""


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
        self.on_progress = on_progress
        self.on_merge_start = on_merge_start
        self.on_finished_counters = on_finished_counters
        self.on_failed_key = on_failed_key
        self.on_failed_record = on_failed_record
        self.on_accepted = on_accepted  # 엔진이 예약한 구간 파일 경로를 받는다 (#818)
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
        self._client._send(_COMMANDS[name](job=self.key[0], attempt=self.key[1]))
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
            transport_factory: 전송을 만드는 함수. 첫 제출 때 한 번 부른다
        """
        self._transport_factory = transport_factory
        self._transport: EngineTransport | None = None
        self._lock = threading.Lock()
        self._jobs: dict[tuple[str, int], EngineJob] = {}
        self._attempt = 0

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
        try:
            transport = self._ensure_started()
        except OSError:
            logger.exception("엔진 프로세스를 띄우지 못했다 — 이 다운로드를 실패로 끝낸다")
            transport = None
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
            self._jobs[key] = job
        if transport is None:
            self._fail_unlaunched(job)
            return job
        if transport.handover is not None:
            transport.handover.hand(key)
        self._send(
            SubmitCommand(
                job=key[0],
                attempt=key[1],
                content=spec_of(content),
                resume=_record_of(content),
                moov=write_moov_file(content.mp4_head or content.mp4_pending),
                log_info=dict(log_info or {}),
            )
        )
        return job

    def abandon(self, job: EngineJob) -> None:
        """응답 없는 시도의 서비스 슬롯을 회수한다 (#137) — 같은 프로세스 전송에서만 할 수 있다."""
        transport = self._transport
        if transport is not None and transport.handover is not None:
            transport.handover.abandon(job.key)

    # ============ 전송 ============

    def _ensure_started(self) -> EngineTransport:
        """전송과 읽기 스레드를 처음 한 번 만든다."""
        with self._lock:
            if self._transport is None:
                self._transport = self._transport_factory()
                threading.Thread(
                    target=self._read_loop,
                    args=(self._transport,),
                    name="EngineClient-reader",
                    daemon=True,
                ).start()
            return self._transport

    def _fail_unlaunched(self, job: EngineJob) -> None:
        """엔진을 띄우지 못한 시도를 실패로 끝낸다 — 실패 · ended 통지를 받은 것처럼 넘긴다 (#825).

        다른 스레드에서 넘긴다. 콜백은 읽기 스레드에서 불린다는 계약이라, 뷰모델은 콜백을 받으면
        시그널을 emit하고 메인 스레드 슬롯에서 실패를 처리한다. ``submit``을 부른 스레드(메인)에서
        바로 부르면 그 슬롯이 ``submit``이 돌아오기 전에 돌아, 아직 핸들이 없는 시도의 늦은
        실패로 보고 버린다. 안내 키는 없다 — 엔진 다시 띄우기 · 새 안내는 다음 단계(P3b-3)다.
        엔진은 다음 제출에서 다시 띄운다.
        """

        def fail() -> None:
            with self._lock:
                self._jobs.pop(job.key, None)
            try:
                _deliver_failure(job, None, DownloadCounters(), None)
            except Exception:
                logger.exception("엔진을 띄우지 못한 실패를 넘기지 못했다: %s", job.key)
            finally:
                job._ended.set()  # 뒤따르는 ended 통지가 없다 — 콜백이 실패해도 wait를 끝낸다

        threading.Thread(target=fail, name="EngineClient-launch-failed", daemon=True).start()

    def _send(self, command) -> None:
        """명령을 줄로 바꿔 보낸다. 엔진을 띄우지 못했으면 버린다 — 그 시도는 실패로 끝난다."""
        transport = self._transport
        if transport is None:
            logger.debug("엔진이 없어 명령을 버린다: %s", type(command).__name__)
            return
        transport.send(encode(command))

    def _read_loop(self, transport: EngineTransport) -> None:
        """통지 줄을 읽어 그 시도의 콜백으로 넘긴다 — 읽기 스레드 본체."""
        while True:
            line = transport.receive()
            if line is None:
                return
            try:
                notice = decode(line)
            except WireError:
                logger.exception("엔진 통지 줄을 읽지 못했다 — 버린다")
                continue
            try:
                self._deliver(notice)
            except Exception:
                logger.exception("엔진 통지를 넘기지 못했다: %s", type(notice).__name__)

    def _deliver(self, notice) -> None:
        """통지 하나를 그 시도의 거울 · 콜백에 넘긴다. 이 대리의 시도가 아니면 버린다."""
        if isinstance(notice, HeartbeatNotice):
            return  # 엔진이 살아 있다는 표시 — 멈춤 판정은 P3b-3이 더한다
        key = (getattr(notice, "job", None), getattr(notice, "attempt", None))
        with self._lock:
            job = self._jobs.get(key)
        if job is None:
            logger.debug("지금 시도가 아닌 엔진 통지는 버린다: %s %s", type(notice).__name__, key)
            return
        seq = getattr(notice, "seq", None)
        if seq is not None and not job._fresh(seq):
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
            job._elapsed = notice.elapsed
            if job.on_finished_counters is not None:
                job.on_finished_counters(notice.counters)
        elif isinstance(notice, FailedNotice):
            _deliver_failure(job, notice.key, notice.counters, notice.record)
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


def _deliver_failure(
    job: EngineJob, key: str | None, counters: DownloadCounters, record: ResumeRecord | None
) -> None:
    """실패 통지를 넘긴다 — 기록 콜백이 있으면 그것을, 없으면 키 콜백을 부른다."""
    if job.on_failed_record is not None:
        job.on_failed_record(key, counters, record)
    elif job.on_failed_key is not None:
        job.on_failed_key(key, counters)
