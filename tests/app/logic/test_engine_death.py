"""엔진 대리(EngineClient)의 엔진 죽음 · 다시 띄우기 · 멈춤 · 끝내기 테스트 (#825).

전송은 자식 전송과 같은 속성(``heartbeats`` · ``closing`` · ``exited`` · ``close`` · ``kill``)을 가진
대역이다. 통지 끝(EOF)은 테스트가 넣는다. 멈춤 판정의 시계는 테스트가 바꿔 끼운다.
"""

import dataclasses
import gc
import queue
import threading
import time
import weakref
from collections.abc import Iterator
from pathlib import Path

import pytest

import app.download.engine_client as client_module
from app.download.engine_client import ENGINE_STOPPED_KEY, EngineClient, EngineJob
from core.models.download_data import DownloadData
from core.models.engine_wire import (
    FailedNotice,
    FileRef,
    EndedNotice,
    HeartbeatNotice,
    MergeStartNotice,
    ShutdownCommand,
    decode,
    encode,
)
from core.models.events import DownloadCounters
from tests.core.models.test_engine_wire import RECORD

WAIT = 5.0  # 콜백 · ended를 기다리는 한도(초)


class _ChildTransport:
    """자식 전송 대역 — 보낸 명령을 적고, 넣어 둔 통지 줄을 돌려준다. None을 넣으면 EOF다."""

    handover = None
    heartbeats = True

    def __init__(self) -> None:
        self.sent: list = []
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.closing = False
        self.process_ended = False  # exited()가 돌려줄 값
        self.closed = threading.Event()
        self.killed = threading.Event()

    def send(self, line: str) -> None:
        self.sent.append(decode(line))

    def receive(self) -> str | None:
        return self.lines.get()

    def exited(self) -> bool:
        return self.process_ended

    def close(self) -> None:
        self.closing = True
        self.closed.set()
        self.lines.put(None)

    def kill(self) -> None:
        self.closing = True
        self.killed.set()
        self.lines.put(None)

    def eof(self) -> None:
        self.lines.put(None)


class _Factory:
    """부를 때마다 새 전송 대역을 만들어 적는 전송 공장."""

    def __init__(self) -> None:
        self.made: list[_ChildTransport] = []

    def __call__(self) -> _ChildTransport:
        transport = _ChildTransport()
        self.made.append(transport)
        return transport


class _Events:
    """죽음 · 멈춤 · 실패 콜백이 불린 차례를 적는다."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._changed = threading.Condition()

    def add(self, *call: object) -> None:
        with self._changed:
            self.calls.append(call)
            self._changed.notify_all()

    def wait_for(self, count: int) -> list[tuple]:
        with self._changed:
            assert self._changed.wait_for(lambda: len(self.calls) >= count, WAIT), self.calls
            return list(self.calls)


@pytest.fixture
def watched() -> Iterator[tuple[EngineClient, _Factory, _Events]]:
    """죽음 · 멈춤 콜백을 건 대리 · 전송 공장 · 콜백 기록. 끝에 남은 전송을 끝낸다."""
    factory = _Factory()
    events = _Events()
    client = EngineClient(factory)
    client.watch(
        lambda: events.add("died"),
        lambda responsive: events.add("responsive", responsive),
    )
    yield client, factory, events
    for transport in factory.made:
        transport.closing = True
        transport.eof()


def _data() -> DownloadData:
    return DownloadData(
        base_url="https://example.invalid/a.m3u8",
        vod_url="https://chzzk.naver.com/video/1",
        output_path="unused.mp4",
        resolution=144,
        content_type="m3u8",
    )


def _submit(client: EngineClient, events: _Events) -> EngineJob:
    data = _data()

    def on_failed_key(key: str | None, counters: DownloadCounters | None) -> None:
        events.add("failed", key)

    return client.submit(data.content, data=data, on_failed_key=on_failed_key)


def test_eof_fails_the_running_attempt_as_engine_stopped(watched) -> None:
    """도는 시도가 있을 때 자식 엔진의 통지 EOF가 오면 죽음을 알린 뒤 그 시도가 엔진 멈춤 실패로 끝나야 한다.

    제출 1번 → 통지 EOF
    -> 콜백 차례 [died, failed("Engine stopped")] · wait() 참
    """
    client, factory, events = watched
    job = _submit(client, events)

    factory.made[0].eof()

    assert job.wait(WAIT)
    assert events.wait_for(2) == [("died",), ("failed", ENGINE_STOPPED_KEY)]


def test_submit_after_a_death_launches_a_new_engine(watched) -> None:
    """엔진이 한 번 죽은 뒤의 제출은 전송 공장을 다시 불러 새 엔진에 보내야 한다.

    제출 → EOF → 다시 제출
    -> 전송 공장 2번 · 두 번째 전송에 제출 명령 1개
    """
    client, factory, events = watched
    first = _submit(client, events)
    factory.made[0].eof()
    assert first.wait(WAIT)

    _submit(client, events)

    assert len(factory.made) == 2
    assert [type(c).__name__ for c in factory.made[1].sent] == ["SubmitCommand"]


def test_every_death_is_handled_alike_and_the_next_submit_launches_a_new_engine(watched) -> None:
    """엔진이 여러 번 죽어도 죽을 때마다 같은 멈춤 실패로 끝나고 다음 제출은 새 엔진에 가야 한다.

    (제출 → EOF) 3번 → 제출
    -> 콜백 차례 [died, failed("Engine stopped")] × 3 · 전송 공장 4번 ·
       네 번째 전송에 제출 명령 1개
    """
    client, factory, events = watched
    for n in range(3):
        job = _submit(client, events)
        factory.made[n].eof()
        assert job.wait(WAIT)

    _submit(client, events)

    assert events.wait_for(6) == [("died",), ("failed", ENGINE_STOPPED_KEY)] * 3
    assert len(factory.made) == 4
    assert [type(c).__name__ for c in factory.made[3].sent] == ["SubmitCommand"]


def test_eof_after_the_app_closed_the_engine_is_not_a_death(watched) -> None:
    """앱이 끝내는 중인 엔진(closing)의 EOF는 죽음으로 세지 않고 시도의 ended만 세워야 한다.

    제출 → closing을 세움 → EOF → 표식 콜백
    -> 콜백 [("marker",)] 하나 · wait() 참
    """
    client, factory, events = watched
    job = _submit(client, events)
    factory.made[0].closing = True

    factory.made[0].eof()

    assert job.wait(WAIT)
    events.add("marker")  # 이 앞에 죽음 · 실패 콜백이 없음을 잰다
    assert events.wait_for(1) == [("marker",)]


def test_ended_process_without_eof_is_a_death(watched, monkeypatch) -> None:
    """엔진 프로세스가 끝났는데 통지 EOF가 오지 않아도 한도 뒤 죽음으로 처리해야 한다.

    살피는 간격 0.05초 · EOF 한도 0.1초 → 제출 → 프로세스 끝남(EOF 없음)
    -> 콜백 [died, failed("Engine stopped")] · wait() 참
    """
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(client_module, "EXIT_EOF_GRACE_SECONDS", 0.1)
    client, factory, events = watched
    job = _submit(client, events)

    factory.made[0].process_ended = True

    assert job.wait(WAIT)
    assert events.wait_for(2) == [("died",), ("failed", ENGINE_STOPPED_KEY)]


class _Clock:
    """테스트가 돌리는 시계 — 읽힌 횟수를 센다."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.reads = 0
        self._read = threading.Condition()

    def __call__(self) -> float:
        with self._read:
            self.reads += 1
            self._read.notify_all()
        return self.now

    def wait_reads(self, count: int) -> bool:
        """지금부터 시계가 ``count``번 더 읽히기를 기다린다."""
        with self._read:
            target = self.reads + count
            return self._read.wait_for(lambda: self.reads >= target, WAIT)


def test_engine_is_unresponsive_only_after_ten_seconds_without_notices(
    watched, monkeypatch
) -> None:
    """통지가 10초 넘게 없을 때만 멈춤을 알리고 다시 통지가 오면 풀어야 한다.

    살피는 간격 0.05초 · 시계를 돌림 → 제출 → 9.9초 지남 → 10.1초 지남 → heartbeat 1줄
    -> 9.9초에는 unresponsive() 거짓 · 10.1초에 responsive(False) · heartbeat 뒤 responsive(True)
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.05)
    client, factory, events = watched
    _submit(client, events)

    clock.now += 9.9
    # 감시 한 바퀴는 시계 읽기와 판정을 한 잠금 안에서 한다 — 두 번 더 읽혔으면 9.9초를 본 바퀴가 끝났다
    assert clock.wait_reads(2)
    assert not client.unresponsive()
    clock.now += 0.2

    assert events.wait_for(1) == [("responsive", False)]
    assert client.unresponsive()
    factory.made[0].lines.put(encode(HeartbeatNotice(rss=123)))
    assert events.wait_for(2)[1] == ("responsive", True)
    assert not client.unresponsive()


def test_heartbeat_rss_is_the_engine_resident_bytes(watched) -> None:
    """자식 엔진의 heartbeat가 실은 상주 메모리가 resident_bytes여야 하고 엔진이 죽으면 None이어야 한다.

    제출 → heartbeat(rss=4096) → EOF
    -> heartbeat 뒤 4096 · 죽은 뒤 None
    """
    client, factory, events = watched
    job = _submit(client, events)
    factory.made[0].lines.put(encode(HeartbeatNotice(rss=4096)))
    for _ in range(100):
        if client.resident_bytes() == 4096:
            break
        threading.Event().wait(0.02)
    assert client.resident_bytes() == 4096

    factory.made[0].eof()

    assert job.wait(WAIT)
    assert client.resident_bytes() is None


def test_abandon_kills_the_child_engine_without_counting_a_death(watched) -> None:
    """자식 전송의 시도를 abandon하면 그 엔진을 끝내고 죽음으로 세지 않으며 다음 제출은 새로 띄워야 한다.

    제출 → abandon → 다시 제출
    -> kill 불림 · 첫 시도 wait() 참 · 죽음 · 실패 콜백 없음 · 전송 공장 2번
    """
    client, factory, events = watched
    job = _submit(client, events)

    client.abandon(job)

    assert factory.made[0].killed.wait(WAIT)
    assert job.wait(WAIT)
    _submit(client, events)
    events.add("marker")
    assert events.wait_for(1) == [("marker",)]
    assert len(factory.made) == 2


class _NoEofOnKill(_ChildTransport):
    """kill해도 통지 EOF를 내지 않는 자식 전송 대역 — 끝낸 엔진이 띄운 프로세스가 통지 파이프를 쥔 경우."""

    def kill(self) -> None:
        self.closing = True
        self.killed.set()


def test_abandoned_attempt_ends_after_kill_even_without_eof() -> None:
    """abandon으로 끝낸 엔진의 통지 EOF가 오지 않아도 kill이 돌아오면 그 시도의 wait()가 끝나야 한다.

    kill해도 EOF가 없는 전송 → 제출 → abandon
    -> kill 불림 · wait() 참 · 죽음 · 실패 콜백 없음
    """
    made: list[_NoEofOnKill] = []

    def factory() -> _NoEofOnKill:
        made.append(_NoEofOnKill())
        return made[-1]

    events = _Events()
    client = EngineClient(factory)
    client.watch(
        lambda: events.add("died"),
        lambda responsive: events.add("responsive", responsive),
    )
    try:
        job = _submit(client, events)

        client.abandon(job)

        assert made[0].killed.wait(WAIT)
        assert job.wait(WAIT)
        events.add("marker")  # 이 앞에 죽음 · 실패 콜백이 없음을 잰다
        assert events.wait_for(1) == [("marker",)]
    finally:
        for transport in made:
            transport.eof()


def test_submit_fails_as_engine_stopped_when_the_engine_ended_before_registration(
    watched, monkeypatch
) -> None:
    """띄운 엔진의 끝 처리가 제출 등록보다 먼저 끝나면 그 시도는 엔진 멈춤 실패로 끝나야 한다.

    전송을 띄운 직후 그 전송의 끝(EOF) 처리 → 제출 등록
    -> 콜백 차례 [died, failed("Engine stopped")] · wait() 참
    """
    client, _factory, events = watched
    started = client._ensure_started

    def start_then_end() -> _ChildTransport:
        transport = started()
        client._transport_ended(transport)  # 읽기 스레드가 EOF를 등록보다 먼저 처리한 차례
        return transport

    monkeypatch.setattr(client, "_ensure_started", start_then_end)

    job = _submit(client, events)

    assert job.wait(WAIT)
    assert events.wait_for(2) == [("died",), ("failed", ENGINE_STOPPED_KEY)]


def test_ended_transport_is_not_kept_alive_by_the_client(watched) -> None:
    """끝을 처리한 전송은 대리가 붙잡지 않아 다른 참조가 없으면 회수돼야 한다.

    제출 → EOF → 시도 · 공장 기록의 참조를 놓음 → gc
    -> 전송의 약한 참조가 None
    """
    client, factory, events = watched
    job = _submit(client, events)
    factory.made[0].eof()
    assert job.wait(WAIT)
    gone = weakref.ref(factory.made.pop())
    del job

    for _ in range(100):  # 읽기 스레드가 끝 처리에서 돌아올 틈
        gc.collect()
        if gone() is None:
            break
        threading.Event().wait(0.02)

    assert gone() is None


def test_shutdown_sends_shutdown_then_closes_the_child_engine(watched) -> None:
    """shutdown은 자식 엔진에 shutdown 명령을 보낸 뒤 전송을 닫아야 한다.

    제출 → shutdown
    -> 보낸 명령 [SubmitCommand, ShutdownCommand] · close 불림 · 죽음 콜백 없음
    """
    client, factory, events = watched
    _submit(client, events)

    client.shutdown()

    assert factory.made[0].closed.is_set()
    assert [type(c) for c in factory.made[0].sent][-1] is ShutdownCommand
    assert type(factory.made[0].sent[0]).__name__ == "SubmitCommand"
    events.add("marker")
    assert events.wait_for(1)[0] == ("marker",)


class _InProcessTransport:
    """같은 프로세스 전송 대역 — heartbeat · 끝내기가 없다."""

    def __init__(self) -> None:
        from core.services.engine_host import InProcessHandover

        self.handover = InProcessHandover()
        self.sent: list = []
        self.lines: queue.Queue[str | None] = queue.Queue()

    def send(self, line: str) -> None:
        self.sent.append(decode(line))

    def receive(self) -> str | None:
        return self.lines.get()


def test_shutdown_does_nothing_for_the_in_process_transport() -> None:
    """같은 프로세스 전송이면 shutdown이 명령을 보내지 않아야 한다.

    같은 프로세스 전송 대역 → 제출 → shutdown
    -> 보낸 명령 [SubmitCommand]
    """
    transport = _InProcessTransport()
    client = EngineClient(lambda: transport)
    data = _data()
    client.submit(data.content, data=data)

    client.shutdown()

    assert [type(c).__name__ for c in transport.sent] == ["SubmitCommand"]
    transport.lines.put(None)


def _failed(job: EngineJob, key: str, record=None) -> str:
    """그 시도의 실패 통지 줄."""
    notice = FailedNotice(
        job=job.key[0],
        attempt=job.key[1],
        seq=1,
        key=key,
        counters=DownloadCounters(),
        record=record,
    )
    return encode(notice)


def test_engine_death_after_a_failure_does_not_fail_the_attempt_again(watched) -> None:
    """실패 통지를 넘긴 뒤 ended 전에 엔진이 죽으면 그 시도에 실패를 다시 넘기지 않아야 한다.

    제출 → 실패 통지(key="Network") → 통지 EOF
    -> 콜백 [failed("Network"), died] · 표식 앞에 실패 1번 · wait() 참
    """
    client, factory, events = watched
    job = _submit(client, events)
    factory.made[0].lines.put(_failed(job, "Network"))
    assert events.wait_for(1) == [("failed", "Network")]

    factory.made[0].eof()

    assert job.wait(WAIT)
    events.add("marker")
    assert events.wait_for(3) == [("failed", "Network"), ("died",), ("marker",)]


def _moov(tmp_path: Path) -> FileRef:
    path = tmp_path / "moov.bin"
    path.write_bytes(b"moov")
    return FileRef(path=str(path), size=4)


def test_engine_death_removes_the_submitted_moov_file(watched, tmp_path: Path) -> None:
    """엔진이 시도를 끝내기 전에 죽으면 그 시도의 제출 moov 파일을 지워야 한다.

    제출(제출 moov 파일 있음) → 통지 EOF
    -> wait() 참 · moov 파일 없음
    """
    client, factory, events = watched
    job = _submit(client, events)
    job.moov_file = _moov(tmp_path)  # 제출이 쓴 moov 파일 대역

    factory.made[0].eof()

    assert job.wait(WAIT)
    assert not Path(job.moov_file.path).exists()


def test_engine_death_keeps_the_moov_file_a_failure_record_points_to(
    watched, tmp_path: Path
) -> None:
    """실패 기록이 제출 moov 파일을 가리키면 엔진이 죽어도 그 파일을 남겨야 한다.

    제출(제출 moov 파일 있음) → 그 파일을 가리키는 기록을 실은 실패 통지 → 통지 EOF
    -> wait() 참 · moov 파일 있음
    """
    client, factory, events = watched
    job = _submit(client, events)
    job.moov_file = _moov(tmp_path)
    record = dataclasses.replace(RECORD, moov_file=job.moov_file)
    factory.made[0].lines.put(_failed(job, "Network", record))
    assert events.wait_for(1)

    factory.made[0].eof()

    assert job.wait(WAIT)
    assert Path(job.moov_file.path).exists()


def test_abandoned_engine_is_forgotten_once_its_end_is_confirmed(watched) -> None:
    """abandon으로 끝낸 엔진이 끝난 것을 확인하면 앱을 닫을 때 다시 끝낼 목록에서 빠져야 한다.

    제출 → abandon → wait() 참
    -> 다시 끝낼 목록이 빔
    """
    client, _factory, events = watched
    job = _submit(client, events)

    client.abandon(job)

    assert job.wait(WAIT)
    for _ in range(100):  # 끝내기 스레드가 목록을 고칠 틈
        if not client._retired:
            break
        threading.Event().wait(0.02)
    assert client._retired == []


class _Unkillable(_ChildTransport):
    """kill해도 엔진이 끝나지 않는 자식 전송 대역 — ``ends``가 거짓이면 끝난 것을 확인하지 못한다."""

    def __init__(self) -> None:
        super().__init__()
        self.ends = False  # kill이 돌려줄 값 — 엔진이 끝난 것을 확인했는지

    def kill(self) -> bool:
        self.closing = True
        self.killed.set()
        return self.ends


def test_abandoned_attempt_stays_unended_when_the_engine_does_not_end() -> None:
    """abandon으로 끝낸 엔진이 끝난 것을 확인하지 못하면 그 시도를 끝내지 않고 다시 끝낼 목록에 둬야 한다.

    kill이 False를 돌려주는 전송 → 제출 → abandon
    -> kill 불림 · 0.5초 동안 wait() 거짓 · 다시 끝낼 목록에 그 전송
    """
    made: list[_Unkillable] = []

    def factory() -> _Unkillable:
        made.append(_Unkillable())
        return made[-1]

    client = EngineClient(factory)
    events = _Events()
    try:
        job = _submit(client, events)

        client.abandon(job)

        assert made[0].killed.wait(WAIT)
        assert not job.wait(0.5)
        assert client._retired == [made[0]]
    finally:
        for transport in made:
            transport.eof()


def test_watch_thread_ends_after_shutdown(watched, monkeypatch) -> None:
    """shutdown 뒤에는 감시 스레드가 끝나야 한다.

    살피는 간격 0.05초 → 제출(감시 스레드 뜸) → shutdown
    -> 감시 스레드가 끝남
    """
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.05)
    client, _factory, events = watched
    before = set(threading.enumerate())  # 다른 대리의 감시 스레드와 가른다
    _submit(client, events)
    [watcher] = [
        t for t in threading.enumerate() if t.name == "EngineClient-watch" and t not in before
    ]

    client.shutdown()

    watcher.join(WAIT)
    assert not watcher.is_alive()


def test_failure_notice_read_before_the_engine_end_is_dropped_after_the_end(
    watched, tmp_path: Path
) -> None:
    """읽기 스레드가 실패 통지의 시도를 찾은 뒤 엔진의 끝 처리가 먼저 끝나면 그 통지는 버려야 한다.

    제출(제출 moov 파일 있음) → 그 파일을 가리키는 기록을 실은 실패 통지 — 시도를 찾은 직후
    끝 처리(프로세스 끝, EOF 없음)가 끼어듦
    -> 콜백 [died, failed("Engine stopped")] · 늦은 실패 통지는 넘기지 않음 · moov 파일 없음
    """
    client, factory, events = watched
    job = _submit(client, events)
    transport = factory.made[0]
    job.moov_file = _moov(tmp_path)
    record = dataclasses.replace(RECORD, moov_file=job.moov_file)
    fresh = job._fresh

    def end_first(seq: int) -> bool:
        client._transport_ended(transport)  # 감시 스레드의 끝 처리가 이 통지보다 먼저 끝난 차례
        return fresh(seq)

    job._fresh = end_first
    deliver = client._deliver
    delivered = threading.Event()  # 읽기 스레드가 실패 통지 처리에서 돌아왔다

    def deliver_then_mark(notice, sent_by) -> None:
        deliver(notice, sent_by)
        if isinstance(notice, FailedNotice):
            delivered.set()

    client._deliver = deliver_then_mark

    transport.lines.put(_failed(job, "Network", record))

    assert delivered.wait(WAIT)
    assert job.wait(WAIT)
    events.add("marker")
    assert events.wait_for(3) == [("died",), ("failed", ENGINE_STOPPED_KEY), ("marker",)]
    assert not Path(job.moov_file.path).exists()


def _client_of(transport_type: type) -> tuple[EngineClient, list, _Events]:
    """``transport_type`` 대역을 만드는 공장을 쓰는 대리 · 만든 전송 목록 · 콜백 기록."""
    made: list = []

    def factory() -> _ChildTransport:
        made.append(transport_type())
        return made[-1]

    events = _Events()
    client = EngineClient(factory)
    client.watch(
        lambda: events.add("died"),
        lambda responsive: events.add("responsive", responsive),
    )
    return client, made, events


class _EofBeforeUnconfirmedKill(_Unkillable):
    """kill이 통지 EOF를 낸 뒤, 대리가 그 EOF를 처리하고 나서 끝을 확인하지 못했다(False)고 답하는 대역."""

    def __init__(self) -> None:
        super().__init__()
        self.eof_handled = threading.Event()  # 대리의 끝 처리가 이 전송으로 불렸다

    def kill(self) -> bool:
        self.closing = True
        self.killed.set()
        self.lines.put(None)
        self.eof_handled.wait(WAIT)
        return False


def test_eof_before_an_unconfirmed_kill_leaves_the_attempt_and_its_moov_file(
    tmp_path: Path,
) -> None:
    """끝내는 엔진의 통지 EOF가 kill의 끝 확인보다 먼저 와도 확인하지 못하면 시도와 moov 파일을 남겨야 한다.

    kill이 EOF를 낸 뒤 그 EOF의 끝 처리가 불리고 나서 False를 돌려주는 전송 → 제출(제출 moov 파일
    있음) → abandon
    -> 끝 처리가 불림 · 0.5초 동안 wait() 거짓 · moov 파일 있음 · 다시 끝낼 목록에 그 전송
    """
    client, made, events = _client_of(_EofBeforeUnconfirmedKill)
    ended = client._transport_ended

    def ended_then_mark(transport) -> None:
        ended(transport)
        transport.eof_handled.set()

    client._transport_ended = ended_then_mark
    try:
        job = _submit(client, events)
        job.moov_file = _moov(tmp_path)

        client.abandon(job)

        assert made[0].eof_handled.wait(WAIT)
        assert not job.wait(0.5)
        assert Path(job.moov_file.path).exists()
        assert client._retired == [made[0]]
    finally:
        for transport in made:
            transport.eof()


def test_shutdown_ends_the_attempt_of_an_abandoned_engine_once_its_end_is_confirmed() -> None:
    """abandon 때 끝을 확인하지 못한 엔진을 shutdown이 끝내고 확인하면 그 시도를 끝내야 한다.

    kill이 False를 돌려주는 전송 → 제출 → abandon → kill이 True를 돌려주게 바꿈 → shutdown
    -> abandon 뒤 wait() 거짓 · shutdown 뒤 wait() 참 · 다시 끝낼 목록이 빔 · 죽음 콜백 없음
    """
    client, made, events = _client_of(_Unkillable)
    try:
        job = _submit(client, events)
        client.abandon(job)
        assert made[0].killed.wait(WAIT)
        assert not job.wait(0.5)
        made[0].ends = True

        client.shutdown()

        assert job.wait(WAIT)
        assert client._retired == []
        events.add("marker")
        assert events.wait_for(1) == [("marker",)]
    finally:
        for transport in made:
            transport.eof()


def test_engine_death_right_after_registration_removes_the_moov_file(
    watched, tmp_path: Path, monkeypatch
) -> None:
    """제출이 moov 파일을 쓰는 사이 엔진이 죽어도 그 시도는 엔진 멈춤 실패로 끝나고 파일은 지워져야 한다.

    moov 파일을 쓰는 중에 그 엔진의 끝(EOF) 처리가 끼어듦 → 제출
    -> 콜백 [died, failed("Engine stopped")] · wait() 참 · moov 파일 없음
    """
    client, factory, events = watched
    written: list[FileRef] = []

    def write_while_the_engine_dies(_head: object) -> FileRef:
        client._transport_ended(factory.made[-1])  # 엔진이 죽어 끝 처리가 끝난 차례
        written.append(_moov(tmp_path))
        return written[-1]

    monkeypatch.setattr(client_module, "write_moov_file", write_while_the_engine_dies)

    job = _submit(client, events)

    assert job.wait(WAIT)
    assert events.wait_for(2) == [("died",), ("failed", ENGINE_STOPPED_KEY)]
    assert not Path(written[0].path).exists()


class _HeldKill(_ChildTransport):
    """kill이 ``release``가 세워질 때까지 돌아오지 않는 대역 — 끝내기가 오래 걸리는 엔진."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()  # 세우면 kill이 엔진의 끝을 확인하고 돌아온다

    def kill(self) -> bool:
        self.closing = True
        self.killed.set()
        self.release.wait()
        self.lines.put(None)
        return True


def _submit_within(client: EngineClient, events: _Events, seconds: float) -> EngineJob | None:
    """다른 스레드에서 제출하고 ``seconds``까지 기다린다 — 그 안에 돌아오지 않으면 None."""
    submitted: list[EngineJob] = []
    thread = threading.Thread(target=lambda: submitted.append(_submit(client, events)), daemon=True)
    thread.start()
    thread.join(seconds)
    return submitted[0] if submitted else None


def test_submit_launches_the_new_engine_after_the_abandoned_engine_end_is_confirmed() -> None:
    """■로 끝내는 중인 엔진이 있으면 다음 제출은 그 끝 확인 뒤에 새 엔진을 띄워야 한다.

    kill이 0.3초 뒤 돌아오는 전송 → 제출 → abandon → 다시 제출
    -> 두 번째 전송을 만들 때 첫 시도 wait() 참 · 전송 2개
    """
    made: list[_HeldKill] = []
    jobs: list[EngineJob] = []
    first_ended_at_launch: list[bool] = []

    def factory() -> _HeldKill:
        if jobs:
            first_ended_at_launch.append(jobs[0].wait(0))
        made.append(_HeldKill())
        return made[-1]

    events = _Events()
    client = EngineClient(factory)
    try:
        jobs.append(_submit(client, events))
        client.abandon(jobs[0])
        assert made[0].killed.wait(WAIT)
        threading.Timer(0.3, made[0].release.set).start()

        _submit(client, events)

        assert first_ended_at_launch == [True]
        assert len(made) == 2
    finally:
        for transport in made:
            transport.release.set()
            transport.eof()


def test_submit_launches_the_new_engine_once_the_wait_bound_passes(monkeypatch) -> None:
    """■로 끝내는 엔진의 끝을 한도 안에 확인하지 못하면 다음 제출은 기다림을 멈추고 새 엔진을 띄워야 한다.

    한도 0.3초 · kill이 돌아오지 않는 전송 → 제출 → abandon → 다시 제출
    -> 다시 제출이 5초 안에 돌아옴 · 전송 2개 · 첫 시도 wait() 거짓 · 다시 끝낼 목록에 첫 전송
    """
    monkeypatch.setattr(client_module, "RETIRED_END_WAIT_SECONDS", 0.3)
    client, made, events = _client_of(_HeldKill)
    try:
        job = _submit(client, events)
        client.abandon(job)
        assert made[0].killed.wait(WAIT)

        second = _submit_within(client, events, WAIT)

        assert second is not None
        assert len(made) == 2
        assert not job.wait(0)
        assert client._retired == [made[0]]
    finally:
        for transport in made:
            transport.release.set()
            transport.eof()


def test_submit_does_not_wait_when_no_engine_is_being_ended(watched, monkeypatch) -> None:
    """■로 끝내는 중인 엔진이 없으면 제출은 기다리지 않고 바로 돌아와야 한다.

    한도 60초 → 제출 → 그 엔진 죽음(EOF) → 다시 제출
    -> 두 제출 모두 5초 안에 돌아옴 · 전송 2개
    """
    monkeypatch.setattr(client_module, "RETIRED_END_WAIT_SECONDS", 60.0)
    client, factory, events = watched

    assert _submit_within(client, events, WAIT) is not None
    factory.made[0].eof()
    events.wait_for(2)  # died · failed — 죽은 엔진의 끝 처리가 끝났다
    assert _submit_within(client, events, WAIT) is not None
    assert len(factory.made) == 2


def test_submit_does_not_wait_after_the_kill_has_returned_without_confirming(
    monkeypatch,
) -> None:
    """■로 끝낸 엔진의 kill이 끝을 확인하지 못하고 이미 돌아왔으면 다음 제출은 기다리지 않아야 한다.

    한도 60초 · kill이 바로 False를 돌려주는 전송 → 제출 → abandon → kill이 돌아옴 → 다시 제출
    -> 다시 제출이 5초 안에 돌아옴 · 전송 2개 · 다시 끝낼 목록에 첫 전송
    """
    monkeypatch.setattr(client_module, "RETIRED_END_WAIT_SECONDS", 60.0)
    client, made, events = _client_of(_Unkillable)
    try:
        job = _submit(client, events)
        client.abandon(job)
        assert made[0].killed.wait(WAIT)
        for _ in range(250):  # 끝내기 스레드가 돌아와 기다릴 목록을 비울 틈
            if not client._ending:
                break
            threading.Event().wait(0.02)
        assert client._ending == []

        assert _submit_within(client, events, WAIT) is not None
        assert len(made) == 2
        assert client._retired == [made[0]]
    finally:
        for transport in made:
            transport.eof()


class _NeverReady(_ChildTransport):
    """띄웠지만 ready를 보내지 않는 엔진의 전송 대역 — kill이 돌아올 때를 테스트가 정한다."""

    ready = None

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        self.ends = True  # kill이 돌려줄 값 — 엔진이 끝난 것을 확인했는지

    def kill(self) -> bool:
        self.closing = True
        self.killed.set()
        if self.ends:
            self.eof()  # 끝나지 않는 엔진은 통지 파이프를 쥐고 있어 EOF가 없다
        self.release.wait(WAIT)
        return self.ends


def test_engine_without_ready_fails_the_attempt_as_engine_stopped(monkeypatch) -> None:
    """ready가 한도 안에 오지 않으면 엔진을 끝낸 뒤 그 시도를 죽음과 같은 실패로 끝내고 다음 제출은 새 엔진에 가야 한다.

    ready 없는 전송 · 살피는 간격 0.02초 → 제출 → 시계 30.0초 → 시계 30.1초 → kill이 돌아옴 → 제출
    -> 30.0초에는 kill 안 불림 · kill이 돌아오기 전 실패 없음 · 그 뒤 died · failed("Engine stopped") ·
       전송 공장 2번
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.02)
    client, made, events = _client_of(_NeverReady)
    job = _submit(client, events)
    clock.now += 30.0
    assert events.wait_for(1) == [("responsive", False)]
    assert clock.wait_reads(2)  # 30.0초를 본 바퀴가 끝났다
    assert not made[0].killed.is_set()

    clock.now += 0.1
    assert made[0].killed.wait(WAIT)
    assert not job.wait(0.1)
    made[0].release.set()

    assert job.wait(WAIT)
    assert events.wait_for(3)[1:] == [("died",), ("failed", ENGINE_STOPPED_KEY)]
    _submit(client, events)
    assert len(made) == 2
    made[1].release.set()
    client.shutdown()


def test_eof_racing_the_end_of_an_engine_without_ready_still_fails_the_attempt(monkeypatch) -> None:
    """ready 없는 엔진을 끝낸 뒤 EOF가 끝 처리와 겹쳐도 그 시도는 엔진 멈춤 실패로 끝나야 한다.

    ready 없는 전송 → 제출 → 시계 30.1초 → kill이 돌아옴 → 끝내는 중인 목록에서 빠지는 순간마다 EOF 처리
    -> 실패 키 ["Engine stopped"] · wait() 참
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.02)
    client, made, events = _client_of(_NeverReady)
    forget = client._forget_retired

    def forget_then_eof(transport: _NeverReady) -> None:
        forget(transport)
        client._transport_ended(transport)  # 읽기 스레드의 EOF 처리가 바로 뒤에 낀다

    monkeypatch.setattr(client, "_forget_retired", forget_then_eof)
    job = _submit(client, events)
    clock.now += 30.1
    assert made[0].killed.wait(WAIT)
    made[0].release.set()

    assert job.wait(WAIT)
    assert [call for call in events.wait_for(2) if call[0] == "failed"] == [
        ("failed", ENGINE_STOPPED_KEY)
    ]
    client.shutdown()


def test_engine_without_ready_that_does_not_end_is_kept_until_shutdown(
    monkeypatch, tmp_path: Path
) -> None:
    """ready 없는 엔진의 끝을 확인하지 못하면 카드는 실패하고 엔진 · moov 파일은 앱을 닫을 때까지 남아야 한다.

    kill이 False인 ready 없는 전송 · moov 파일 → 제출 → 시계 30.1초 → kill이 참을 돌려주게 바꿈 → shutdown
    -> 실패 키 "Engine stopped" 한 번 · shutdown 전 wait() 거짓 · 파일 있음 · 뒤 wait() 참 · 파일 없음
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.02)
    client, made, events = _client_of(_NeverReady)
    job = _submit(client, events)
    job.moov_file = _moov(tmp_path)
    moov_path = Path(job.moov_file.path)
    made[0].ends = False
    made[0].release.set()

    clock.now += 30.1

    assert events.wait_for(2)[-1] == ("failed", ENGINE_STOPPED_KEY)
    assert client._retired == [made[0]]
    assert not job.wait(0)
    assert moov_path.exists()
    made[0].ends = True
    client.shutdown()
    assert job.wait(WAIT)
    assert not moov_path.exists()
    assert [call[0] for call in events.calls].count("failed") == 1


def test_late_notices_of_an_engine_without_ready_do_not_reach_the_failed_attempt(
    monkeypatch,
) -> None:
    """끝을 확인하지 못한 엔진이 실패 뒤에 보낸 통지는 버리고 ended만 받아야 한다.

    kill이 False인 ready 없는 전송 → 제출 → 시계 30.1초 → 실패 → merge_start(seq 1) → ended(seq 2)
    -> 병합 콜백 0번 · wait() 참
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.02)
    client, made, events = _client_of(_NeverReady)
    data = _data()
    merges: list[int] = []
    job = client.submit(
        data.content,
        data=data,
        on_merge_start=lambda: merges.append(1),
        on_failed_key=lambda key, counters: events.add("failed", key),
    )
    made[0].ends = False
    made[0].release.set()
    clock.now += 30.1
    assert events.wait_for(2)[-1] == ("failed", ENGINE_STOPPED_KEY)

    made[0].lines.put(encode(MergeStartNotice(job=job.key[0], attempt=job.key[1], seq=1)))
    made[0].lines.put(encode(EndedNotice(job=job.key[0], attempt=job.key[1], seq=2, how="stopped")))

    assert job.wait(WAIT)
    assert merges == []
    made[0].ends = True
    client.shutdown()


@pytest.fixture
def unended(monkeypatch) -> Iterator[tuple[EngineClient, list, _Events, _Clock]]:
    """kill해도 끝을 확인하지 못하는 ready 없는 엔진의 대리. 끝에 엔진이 끝난 것으로 바꿔 닫는다."""
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.02)

    class Unended(_NeverReady):
        def __init__(self) -> None:
            super().__init__()
            self.ends = False
            self.release.set()

    client, made, events = _client_of(Unended)
    yield client, made, events, clock
    for transport in made:
        transport.ends = True
    client.shutdown()


def test_attempt_registered_while_the_unready_engine_is_ended_fails(
    unended, monkeypatch, tmp_path: Path
) -> None:
    """moov 파일을 쓰는 사이 ready 한도가 지나면 늦게 등록하려던 시도도 엔진 멈춤 실패로 끝나야 한다.

    제출의 moov 쓰기 안에서 시계 30.1초 · 엔진 끝내기 실패까지 기다림 → 등록
    -> 실패 키 "Engine stopped" · wait() 참 · 보낸 명령 없음 · moov 파일 없음
    """
    client, made, events, clock = unended
    moov = _moov(tmp_path)

    def slow_write(_head: object) -> FileRef:
        clock.now += 30.1
        events.wait_for(1)  # died — 그 전송의 시도들에 실패를 넘기는 처리가 시작됐다
        return moov

    monkeypatch.setattr(client_module, "write_moov_file", slow_write)

    job = _submit(client, events)

    assert job.wait(WAIT)
    assert events.wait_for(2)[-1] == ("failed", ENGINE_STOPPED_KEY)
    assert made[0].sent == []
    assert not Path(moov.path).exists()


@pytest.mark.parametrize("ends", [False, True], ids=["end-unconfirmed", "end-confirmed"])
def test_failure_waits_for_the_notice_being_delivered(unended, ends: bool) -> None:
    """통지를 넘기는 중에 ready 한도가 지나면 그 콜백이 끝난 뒤에 실패를 넘겨야 한다.

    병합 콜백이 멈춰 있음 → 시계 30.1초 → kill이 False · True → 콜백을 풂
    -> 병합 콜백이 실패 콜백보다 먼저 · 실패 1번
    """
    client, made, events, clock = unended
    data = _data()
    entered, go = threading.Event(), threading.Event()

    def on_merge_start() -> None:
        entered.set()
        go.wait(WAIT)
        events.add("merge")

    job = client.submit(
        data.content,
        data=data,
        on_merge_start=on_merge_start,
        on_failed_key=lambda key, counters: events.add("failed"),
    )
    made[0].ends = ends
    made[0].lines.put(encode(MergeStartNotice(job=job.key[0], attempt=job.key[1], seq=1)))
    assert entered.wait(WAIT)

    clock.now += 30.1
    assert made[0].killed.wait(WAIT)
    time.sleep(0.2)  # 순서를 지키지 않으면 이 사이에 실패가 먼저 온다
    go.set()

    calls = [call[0] for call in events.wait_for(3) if call[0] != "died"]
    assert calls == ["merge", "failed"]


@pytest.mark.parametrize("own", [True, False], ids=["submitted-moov", "card-record-moov"])
def test_late_failure_record_discards_only_the_submitted_moov(
    unended, tmp_path: Path, own: bool
) -> None:
    """실패로 끝낸 시도의 늦은 실패 기록은 제출 moov 파일이면 지우고 카드가 든 다른 파일이면 남겨야 한다.

    실패 뒤 늦은 failed(record.moov_file = 제출 파일 · 다른 파일) → ended
    -> 제출 파일이면 없음 · 다른 파일이면 있음
    """
    client, made, events, clock = unended
    job = _submit(client, events)
    pointed = _moov(tmp_path)
    job.moov_file = pointed if own else FileRef(path=str(tmp_path / "other.bin"), size=4)
    clock.now += 30.1
    assert events.wait_for(2)[-1] == ("failed", ENGINE_STOPPED_KEY)

    record = dataclasses.replace(RECORD, moov_file=pointed)
    made[0].lines.put(_failed(job, "late", record))
    made[0].lines.put(encode(EndedNotice(job=job.key[0], attempt=job.key[1], seq=99, how="failed")))

    assert job.wait(WAIT)
    assert Path(pointed.path).exists() is not own
    assert [call for call in events.calls if call[0] == "failed"] == [
        ("failed", ENGINE_STOPPED_KEY)
    ]
