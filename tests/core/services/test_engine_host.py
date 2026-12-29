"""엔진 호스트(EngineHost)의 통지 차례 · 끝 통지 · 거절 응답 테스트 (#812).

서비스는 받은 콜백을 적어 두는 대역으로 바꾸고, 테스트가 그 콜백을 불러 엔진이 낸 일을 흉내 낸다.
명령은 큐로 넣고 통지 줄은 쓴 스레드 이름과 함께 적는다.
"""

import logging
import queue
import threading
import time
from collections.abc import Callable, Iterator

import pytest

from core.models.content_convert import spec_of
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.download_task import InvalidStateTransitionError
from core.models.engine_wire import (
    AcceptedNotice,
    EndedNotice,
    FailedNotice,
    FinishedNotice,
    PauseCommand,
    ProgressNotice,
    RejectedNotice,
    ResumePointNotice,
    StateNotice,
    SubmitCommand,
    SuspendCommand,
    decode,
    encode,
)
from core.models.events import DownloadCounters, ProgressEvent
from core.models.whole_resume import whole_record
import core.services.engine_host as host_module
from core.services.engine_host import EngineHost, InProcessHandover

JOB = "job-1"
WAIT = 5.0  # 통지를 기다리는 한도(초)
STUCK_SECONDS = (
    30.0  # 멈춘 로그 핸들러가 스스로 풀리는 한도(초) — WAIT보다 길어야 기다림 안에 안 풀린다
)


class _Handle:
    """서비스 핸들 대역 — 상태 명령이 받아들여질지를 테스트가 정한다."""

    def __init__(self) -> None:
        self.state = DownloadState.RUNNING
        self.engine: object | None = object()  # 엔진을 만든 뒤라는 표시
        self.refuse = False  # True면 상태 명령이 허용되지 않는 전이다
        self.stopped = threading.Event()  # stop을 불렀다
        self.suspended = False  # suspend를 받아들였다

    def _move(self) -> bool:
        if self.refuse:
            raise InvalidStateTransitionError("허용되지 않는 전이")
        return True

    pause = resume = _move

    def suspend(self) -> bool:
        accepted = not self.refuse and not self.suspended
        self.suspended = self.suspended or accepted
        return accepted

    def stop(self) -> bool:
        self.stopped.set()
        return self._move()


class _Service:
    """submit이 받은 콜백을 적어 두는 서비스 대역."""

    def __init__(self) -> None:
        self.calls: dict = {}
        self.handle = _Handle()
        self.submitted = threading.Event()
        self.fail_submit: Exception | None = None
        self.host: EngineHost | None = None  # 픽스처가 띄운 호스트
        self.dequeue = False  # abandon이 대기 큐에서 뺀 것으로 답할지

    def submit(self, content, **kwargs) -> _Handle:
        if self.fail_submit is not None:
            raise self.fail_submit
        self.calls = kwargs
        self.content = content
        self.submitted.set()
        return self.handle

    def abandon(self, handle) -> bool:
        return self.dequeue  # 대기 큐에서 뺐는지 — 테스트가 정한다


class _Lines:
    """쓴 통지 줄과 쓴 스레드 이름을 적는다. 쓰기는 일부러 느리게 한다."""

    def __init__(self) -> None:
        self.notices: list = []
        self.threads: list[str] = []
        self._changed = threading.Condition()

    def write(self, line: str) -> None:
        time.sleep(0.001)  # 쓰기가 느리면 차례가 어긋날 틈이 넓어진다
        with self._changed:
            self.notices.append(decode(line))
            self.threads.append(threading.current_thread().name)
            self._changed.notify_all()

    def wait_for(self, ready: Callable[[list], bool]) -> list:
        with self._changed:
            assert self._changed.wait_for(lambda: ready(self.notices), WAIT), self.notices
            return list(self.notices)


@pytest.fixture
def host() -> Iterator[tuple[_Service, _Lines, queue.Queue]]:
    """서비스 대역 · 줄 기록 · 명령 큐를 묶은 호스트를 띄운다. 끝에 명령 읽기를 끝낸다."""
    service = _Service()
    lines = _Lines()
    commands: queue.Queue[str | None] = queue.Queue()
    engine_host = EngineHost(service, read_command=commands.get, write_line=lines.write)
    engine_host.start()
    service.host = engine_host
    yield service, lines, commands
    commands.put(None)
    if "on_done" in service.calls:
        service.calls["on_done"]()  # 끝내지 않은 시도를 끝낸다 — 두 번 불려도 ended는 하나다
    assert engine_host.join(WAIT), "호스트 쓰기 스레드가 끝나지 않았다"


def _submit(service: _Service, commands: queue.Queue) -> DownloadData:
    data = DownloadData(
        base_url="https://example.invalid/a.m3u8",
        vod_url="https://chzzk.naver.com/video/1",
        output_path="unused.mp4",
        resolution=144,
        content_type="m3u8",
    )
    commands.put(
        encode(
            SubmitCommand(job=JOB, attempt=1, content=spec_of(data.content), resume=None, moov=None)
        )
    )
    assert service.submitted.wait(WAIT)
    return data


def _progress(downloaded: int) -> ProgressEvent:
    return ProgressEvent(downloaded_size=downloaded, total_size=100, speed=1.0, active_threads=1)


def _ended(notices: list) -> bool:
    return any(isinstance(notice, EndedNotice) for notice in notices)


def _seqs(notices: list) -> list[int]:
    return [notice.seq for notice in notices if hasattr(notice, "seq")]


def test_host_notices_go_accepted_then_progress_then_finished_then_ended(host) -> None:
    """끝까지 받은 시도의 통지는 accepted · state · progress · finished · ended 차례여야 한다.

    제출 → 콜백 차례: state(RUNNING) · progress · finished · 끝난 뒤 progress · state · 워커 끝
    -> 통지 종류 == [accepted, state, progress, finished, ended], finished 뒤 진행 통지 0건,
       ended 1개(how="finished"), seq == [1, 2, 3, 4]
    """
    service, lines, commands = host
    _submit(service, commands)
    calls = service.calls

    calls["on_state_change"](DownloadState.RUNNING)
    calls["on_progress"](_progress(10))
    calls["on_finished_counters"](DownloadCounters())
    calls["on_progress"](_progress(20))  # 끝 통지 뒤 — 보내지 않아야 한다
    calls["on_state_change"](DownloadState.WAITING)
    calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert [type(notice) for notice in notices] == [
        AcceptedNotice,
        StateNotice,
        ProgressNotice,
        FinishedNotice,
        EndedNotice,
    ]
    assert notices[-1].how == "finished"
    assert _seqs(notices) == [1, 2, 3, 4]


def test_host_sends_failed_with_the_record_then_one_ended(host) -> None:
    """실패한 시도는 failed 하나 뒤에 ended 하나로 끝나야 한다.

    제출 → on_failed_record("download_failed", 카운터, None) → 실패 뒤 progress → 워커 끝
    -> 끝 두 통지가 [failed(key="download_failed"), ended(how="failed")], 진행 통지 0건
    """
    service, lines, commands = host
    _submit(service, commands)
    calls = service.calls

    calls["on_failed_record"]("download_failed", DownloadCounters(), None)
    calls["on_progress"](_progress(10))
    calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert [type(notice) for notice in notices[-2:]] == [FailedNotice, EndedNotice]
    assert notices[-2].key == "download_failed"
    assert notices[-1].how == "failed"
    assert not any(isinstance(notice, ProgressNotice) for notice in notices)


def test_host_writes_every_notice_from_one_thread_in_seq_order(host) -> None:
    """두 스레드가 동시에 진행을 알려도 통지는 쓰기 스레드 하나가 seq 차례대로 써야 한다.

    제출 → 두 스레드가 Barrier로 함께 시작해 progress를 50번씩 → finished → 워커 끝
    -> 쓴 스레드 이름이 모두 "EngineHost-writer", 진행 통지 100개, seq가 1부터 빠짐없이 1씩 오른다
    """
    service, lines, commands = host
    _submit(service, commands)
    calls = service.calls
    start = threading.Barrier(2)

    def report() -> None:
        start.wait()
        for downloaded in range(50):
            calls["on_progress"](_progress(downloaded))

    workers = [threading.Thread(target=report) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    calls["on_finished_counters"](DownloadCounters())
    calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert set(lines.threads) == {"EngineHost-writer"}
    assert sum(isinstance(notice, ProgressNotice) for notice in notices) == 100
    seqs = _seqs(notices)
    assert seqs == list(range(1, len(seqs) + 1))


def test_host_answers_a_refused_command_with_rejected_and_the_current_state(host) -> None:
    """허용되지 않는 상태 명령에는 rejected와 지금 상태의 state 통지로 답해야 한다.

    제출 → 핸들이 전이를 거절하게 함, 지금 상태 RUNNING → pause 명령
    -> rejected(command="pause", state=RUNNING) 다음에 state(RUNNING)
    """
    service, lines, commands = host
    _submit(service, commands)
    service.handle.refuse = True

    commands.put(encode(PauseCommand(job=JOB, attempt=1)))
    notices = lines.wait_for(lambda found: bool(found) and isinstance(found[-1], StateNotice))

    assert isinstance(notices[-2], RejectedNotice)
    assert (notices[-2].command, notices[-2].state) == ("pause", DownloadState.RUNNING)
    assert notices[-1].state == DownloadState.RUNNING


def test_host_reports_a_refused_submit_as_failed_then_ended(host) -> None:
    """서비스가 제출을 받지 않으면 failed 뒤에 ended(how="failed")를 보내야 한다.

    서비스 submit이 ValueError → 제출 명령
    -> 통지 종류 == [accepted, failed, ended], ended.how == "failed"
    """
    service, lines, commands = host
    service.fail_submit = ValueError("지원하지 않는 컨텐츠")
    data = DownloadData(
        base_url="https://example.invalid/a.m3u8",
        vod_url="https://chzzk.naver.com/video/1",
        output_path="unused.mp4",
        resolution=144,
        content_type="m3u8",
    )

    commands.put(
        encode(
            SubmitCommand(job=JOB, attempt=1, content=spec_of(data.content), resume=None, moov=None)
        )
    )
    notices = lines.wait_for(_ended)

    assert [type(notice) for notice in notices] == [AcceptedNotice, FailedNotice, EndedNotice]
    assert notices[-1].how == "failed"


def test_host_ends_a_job_stopped_before_its_engine_started_as_skipped(host) -> None:
    """엔진을 만들기 전에 끝난 시도의 ended는 how="skipped"여야 한다.

    제출 → 핸들의 engine을 None으로 둠 → 워커 끝
    -> 마지막 통지 ended(how="skipped")
    """
    service, lines, commands = host
    service.handle.engine = None
    _submit(service, commands)

    service.calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert notices[-1].how == "skipped"


def test_host_sends_nothing_after_ended(host) -> None:
    """ended를 보낸 시도의 콜백이 뒤늦게 불려도 아무 통지도 보내지 않아야 한다.

    제출 → 워커 끝(끝 통지 없이 — 중지) → state(WAITING) · progress 콜백 → shutdown → 쓰기 스레드 끝
    -> 마지막 통지 ended(how="stopped"), ended 뒤 통지 0건
    """
    service, lines, commands = host
    _submit(service, commands)
    calls = service.calls

    calls["on_done"]()
    calls["on_state_change"](DownloadState.WAITING)
    calls["on_progress"](_progress(10))
    commands.put(None)

    assert service.host.join(WAIT)
    assert isinstance(lines.notices[-1], EndedNotice)
    assert lines.notices[-1].how == "stopped"


def test_host_writer_ends_after_the_stopped_job_sends_ended(host) -> None:
    """끝 명령으로 중지한 시도가 ended를 보낸 뒤에 쓰기 스레드가 끝나야 한다.

    제출 → shutdown(호스트가 도는 시도를 중지) → 0.2초 뒤 쓰기 스레드가 살아 있음 → 워커 끝
    -> 핸들 stop이 불림, 워커 끝 전 쓰기 스레드 살아 있음, 그 뒤 쓰기 스레드 끝, 마지막 통지 ended
    """
    service, lines, commands = host
    _submit(service, commands)

    commands.put(None)
    assert service.handle.stopped.wait(WAIT)
    alive_before = not service.host.join(0.2)
    service.calls["on_done"]()

    assert alive_before
    assert service.host.join(WAIT)
    assert isinstance(lines.notices[-1], EndedNotice)


@pytest.mark.parametrize("dequeued", [True, False], ids=["대기 중", "실행 중"])
def test_host_ends_a_job_only_when_its_abandon_took_it_out_of_the_queue(dequeued: bool) -> None:
    """슬롯 회수가 대기 큐에서 시도를 뺐을 때만 호스트가 ended(how="skipped")를 보내야 한다.

    옆 넘기기가 있는 호스트, 핸들의 engine None → 제출 → 회수(서비스 abandon이 dequeued를 돌려줌)
    -> 대기 중: 마지막 통지 ended(how="skipped") / 실행 중: 0.2초 동안 ended 없음
    """
    service = _Service()
    service.dequeue = dequeued
    service.handle.engine = None
    lines = _Lines()
    commands: queue.Queue[str | None] = queue.Queue()
    handover = InProcessHandover()
    engine_host = EngineHost(
        service, read_command=commands.get, write_line=lines.write, handover=handover
    )
    engine_host.start()
    try:
        _submit(service, commands)
        deadline = time.monotonic() + WAIT
        while handover._items.get((JOB, 1)) is None or handover._items[(JOB, 1)].abandon is None:
            assert time.monotonic() < deadline, "제출 처리가 회수 함수를 붙이지 않았다"
            time.sleep(0.005)

        handover.abandon((JOB, 1))

        if dequeued:
            notices = lines.wait_for(_ended)
            assert notices[-1].how == "skipped"
        else:
            time.sleep(0.2)
            assert not _ended(lines.notices)
    finally:
        if not dequeued:
            service.calls["on_done"]()
        commands.put(None)


def test_host_sends_only_the_first_end_notice(host) -> None:
    """끝 통지가 두 번 불려도 첫 것만 보내고 ended는 그 종류여야 한다.

    제출 → finished 콜백 → failed 콜백 → 워커 끝
    -> 완료 통지 1개, 실패 통지 0건, ended.how == "finished"
    """
    service, lines, commands = host
    _submit(service, commands)
    calls = service.calls

    calls["on_finished_counters"](DownloadCounters())
    calls["on_failed_record"]("download_failed", DownloadCounters(), None)
    calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert not any(isinstance(notice, FailedNotice) for notice in notices)
    assert sum(isinstance(notice, FinishedNotice) for notice in notices) == 1
    assert notices[-1].how == "finished"


def test_host_writer_ends_after_the_grace_even_if_a_job_never_ends(host, monkeypatch) -> None:
    """끝 명령 뒤 ended를 보내지 않는 시도가 있어도 한도가 지나면 쓰기 스레드가 끝나야 한다.

    한도 0.2초 → 제출 → shutdown → 워커가 끝나지 않음 -> 5초 안에 쓰기 스레드가 끝난다
    """
    monkeypatch.setattr(host_module, "SHUTDOWN_GRACE_SECONDS", 0.2)
    service, lines, commands = host
    _submit(service, commands)

    commands.put(None)

    assert service.host.join(WAIT)


def test_abandon_requested_before_the_host_attaches_it_runs_on_attach() -> None:
    """회수 함수를 붙이기 전에 요청한 회수는 붙이는 즉시 한 번 돌아야 한다.

    hand(열쇠) → abandon(열쇠)(함수 없음) → set_abandon(열쇠, 함수) -> 함수 호출 1회
    """
    handover = InProcessHandover()
    key = (JOB, 1)
    calls: list[int] = []
    handover.hand(key)

    handover.abandon(key)
    handover.set_abandon(key, lambda: calls.append(1))

    assert calls == [1]


def test_host_ends_a_queued_job_whose_abandon_came_before_submit() -> None:
    """제출 처리 전에 요청한 회수가 대기 큐에서 시도를 빼면 ended를 보내고 다음 명령을 받아야 한다.

    옆 넘기기가 있는 호스트, 서비스 abandon이 True, 핸들의 engine None
    → hand · abandon(함수 없음) → 제출 → shutdown
    -> 마지막 통지 ended(how="skipped"), 쓰기 스레드가 끝난다
    """
    service = _Service()
    service.dequeue = True
    service.handle.engine = None
    lines = _Lines()
    commands: queue.Queue[str | None] = queue.Queue()
    handover = InProcessHandover()
    engine_host = EngineHost(
        service, read_command=commands.get, write_line=lines.write, handover=handover
    )
    engine_host.start()
    handover.hand((JOB, 1))
    handover.abandon((JOB, 1))

    _submit(service, commands)
    notices = lines.wait_for(_ended)
    commands.put(None)

    assert notices[-1].how == "skipped"
    assert engine_host.join(WAIT)


def test_abandon_attached_after_the_job_was_forgotten_never_runs() -> None:
    """시도를 놓은 뒤에 붙인 회수 함수는 그 뒤 회수 요청에도 돌지 않아야 한다.

    hand → take → forget → set_abandon(열쇠, 함수) → abandon(열쇠) -> 함수 호출 0회
    """
    handover = InProcessHandover()
    key = (JOB, 1)
    calls: list[int] = []
    handover.hand(key)
    handover.take(key)
    handover.forget(key)

    handover.set_abandon(key, lambda: calls.append(1))
    handover.abandon(key)

    assert calls == []


def test_host_ends_once_and_keeps_nothing_when_the_worker_ends_before_abandon_attaches() -> None:
    """워커가 회수 함수를 붙이기 전에 끝나면 ended를 한 번 보내고 옆 넘기기에 남는 것이 없어야 한다.

    옆 넘기기가 있는 호스트, 서비스 abandon이 True, 핸들의 engine None
    → hand · abandon(함수 없음) → 제출 → 회수 함수를 붙이기 직전에 다른 스레드가 on_done을 부름
    -> 그 스레드가 1초 안에 끝난다, ended 1개(how="skipped"), 서비스 abandon 0회, 옆 넘기기 항목 없음
    """
    service = _Service()
    service.dequeue = True
    service.handle.engine = None
    abandon_calls: list[object] = []
    worker_finished: list[bool] = []

    def abandon(handle) -> bool:
        abandon_calls.append(handle)
        return True

    service.abandon = abandon

    class _WorkerEndsFirst(InProcessHandover):
        def set_abandon(self, key, abandon) -> None:
            worker = threading.Thread(target=service.calls["on_done"])
            worker.start()
            worker.join(1.0)  # 제출 완료 신호 전이면 _end가 그 신호를 기다려 이 한도를 넘긴다
            worker_finished.append(not worker.is_alive())
            super().set_abandon(key, abandon)

    lines = _Lines()
    commands: queue.Queue[str | None] = queue.Queue()
    handover = _WorkerEndsFirst()
    engine_host = EngineHost(
        service, read_command=commands.get, write_line=lines.write, handover=handover
    )
    engine_host.start()
    handover.hand((JOB, 1))
    handover.abandon((JOB, 1))

    _submit(service, commands)
    lines.wait_for(_ended)
    commands.put(None)

    assert engine_host.join(WAIT)
    ended = [notice for notice in lines.notices if isinstance(notice, EndedNotice)]
    assert worker_finished == [True]
    assert [notice.how for notice in ended] == ["skipped"]
    assert abandon_calls == []
    assert (JOB, 1) not in handover._items


class _StuckHandler(logging.Handler):
    """로그 핸들러 대역 — 첫 레코드에서 핸들러 잠금을 쥔 채 풀어 줄 때까지 멈춘다."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()  # 레코드를 받아 멈췄다
        self.unblock = threading.Event()  # 테스트가 풀어 준다

    def emit(self, record: logging.LogRecord) -> None:
        self.entered.set()
        self.unblock.wait(STUCK_SECONDS)


def test_host_enters_ending_on_eof_while_command_logging_is_stuck() -> None:
    """명령 처리 스레드가 로그 핸들러 잠금에 갇혀도 명령 EOF가 오면 끝에 들어서야 한다(#825).

    깨진 명령 줄 → 처리 스레드가 그 줄의 오류 로그에서 멈춤 → 명령 EOF
    -> wait_closing이 5초 안에 True
    """
    stuck = _StuckHandler()
    host_logger = logging.getLogger(host_module.__name__)
    host_logger.addHandler(stuck)
    commands: queue.Queue[str | None] = queue.Queue()
    engine_host = EngineHost(_Service(), read_command=commands.get, write_line=lambda line: None)
    try:
        engine_host.start()
        commands.put("{깨진 줄")
        assert stuck.entered.wait(WAIT), "처리 스레드가 로그에서 멈추지 않았다"
        assert not engine_host.wait_closing(0.2)  # EOF 전에는 끝이 아니다

        commands.put(None)

        assert engine_host.wait_closing(WAIT)
    finally:
        host_logger.removeHandler(stuck)
        stuck.unblock.set()


def test_host_ends_a_suspended_job_after_its_last_resume_point(host) -> None:
    """suspend를 받아들인 시도는 마지막 resume_point 뒤에 ended(how="suspended")로 끝나야 한다.

    제출 → suspend 명령 → resume_point 콜백 → 워커 끝
    -> 끝 두 통지가 [resume_point, ended(how="suspended")]
    """
    service, lines, commands = host
    data = _submit(service, commands)
    record = whole_record(data.content, (1.0, 1.0), [0], "temp")

    commands.put(encode(SuspendCommand(job=JOB, attempt=1)))
    deadline = time.monotonic() + WAIT
    while not service.handle.suspended and time.monotonic() < deadline:
        time.sleep(0.001)
    service.calls["on_resume_point"](record)
    service.calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert [type(notice) for notice in notices[-2:]] == [ResumePointNotice, EndedNotice]
    assert notices[-2].record == record
    assert notices[-1].how == "suspended"


def test_host_ends_a_job_that_refused_suspend_as_stopped(host) -> None:
    """suspend를 거절한 시도가 정지로 끝나면 ended는 how="stopped"여야 한다.

    제출 → 핸들이 suspend에 거짓을 돌려줌 → suspend 명령 → 워커 끝
    -> rejected(command="suspend"), ended(how="stopped")
    """
    service, lines, commands = host
    _submit(service, commands)
    service.handle.suspend = lambda: False

    commands.put(encode(SuspendCommand(job=JOB, attempt=1)))
    lines.wait_for(lambda found: bool(found) and isinstance(found[-1], StateNotice))
    service.calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert [n.command for n in notices if isinstance(n, RejectedNotice)] == ["suspend"]
    assert notices[-1].how == "stopped"


def test_host_keeps_suspended_when_a_later_command_is_refused(host) -> None:
    """suspend를 받아들인 뒤 둘째 suspend가 거절돼도 ended는 how="suspended"여야 한다."""
    service, lines, commands = host
    _submit(service, commands)

    for _ in range(2):
        commands.put(encode(SuspendCommand(job=JOB, attempt=1)))
    lines.wait_for(lambda found: any(isinstance(n, RejectedNotice) for n in found))
    service.calls["on_done"]()
    notices = lines.wait_for(_ended)

    assert notices[-1].how == "suspended"


def test_host_ends_as_stopped_when_the_job_ends_while_suspend_is_refused(host) -> None:
    """먼저 정지한 시도가 suspend를 거절하는 도중에 끝나면 ended는 how="stopped"여야 한다.

    제출 → suspend 명령을 처리하는 동안 워커 끝, 핸들은 거짓을 돌려줌 -> ended(how="stopped")
    """
    service, lines, commands = host
    _submit(service, commands)

    def refused() -> bool:
        service.calls["on_done"]()
        return False

    service.handle.suspend = refused
    commands.put(encode(SuspendCommand(job=JOB, attempt=1)))
    notices = lines.wait_for(_ended)

    assert next(n for n in notices if isinstance(n, EndedNotice)).how == "stopped"


def test_host_hands_the_whole_record_to_the_content(host) -> None:
    """전체 받기의 기록으로 제출하면 컨텐츠의 whole_resume에 그 기록이 있어야 한다."""
    service, _lines, commands = host
    data = DownloadData(
        base_url="",
        vod_url="https://example.invalid/video/1",
        output_path="unused.mp4",
        resolution=144,
        content_type="m3u8",
    )
    record = whole_record(data.content, (1.0, 1.0), [1], "temp")
    commands.put(
        encode(
            SubmitCommand(
                job=JOB, attempt=1, content=spec_of(data.content), resume=record, moov=None
            )
        )
    )

    assert service.submitted.wait(WAIT)
    assert service.content.whole_resume == record
    assert service.content.section_resume is None
