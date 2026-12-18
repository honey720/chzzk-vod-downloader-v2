"""엔진 대리(EngineClient)의 엔진 죽음 · 다시 띄우기 · 멈춤 · 끝내기 테스트 (#825).

전송은 자식 전송과 같은 속성(``heartbeats`` · ``closing`` · ``exited`` · ``close`` · ``kill``)을 가진
대역이다. 통지 끝(EOF)은 테스트가 넣는다. 멈춤 판정의 시계는 테스트가 바꿔 끼운다.
"""

import queue
import threading
from collections.abc import Iterator

import pytest

import app.download.engine_client as client_module
from app.download.engine_client import (
    ENGINE_STOPPED_AGAIN_KEY,
    ENGINE_STOPPED_KEY,
    EngineClient,
    EngineJob,
)
from core.models.download_data import DownloadData
from core.models.engine_wire import HeartbeatNotice, ShutdownCommand, decode, encode
from core.models.events import DownloadCounters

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
        lambda disabled: events.add("died", disabled),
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
    -> 콜백 차례 [died(False), failed("Engine stopped")] · wait() 참 · available() 참
    """
    client, factory, events = watched
    job = _submit(client, events)

    factory.made[0].eof()

    assert job.wait(WAIT)
    assert events.wait_for(2) == [("died", False), ("failed", ENGINE_STOPPED_KEY)]
    assert client.available()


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


def test_second_death_disables_the_engine(watched) -> None:
    """엔진이 두 번째로 죽으면 더 띄우지 않고 그 시도는 다시 멈춤 실패로 끝나야 한다.

    제출 → EOF → 제출 → EOF → 제출
    -> 두 번째 죽음 콜백 died(True) · 두 번째 시도 failed("Engine stopped again") ·
       available() 거짓 · 세 번째 제출도 failed("Engine stopped again") · 전송 공장 2번
    """
    client, factory, events = watched
    first = _submit(client, events)
    factory.made[0].eof()
    assert first.wait(WAIT)
    second = _submit(client, events)
    factory.made[1].eof()
    assert second.wait(WAIT)

    third = _submit(client, events)

    assert third.wait(WAIT)
    calls = events.wait_for(5)
    assert calls[2:] == [
        ("died", True),
        ("failed", ENGINE_STOPPED_AGAIN_KEY),
        ("failed", ENGINE_STOPPED_AGAIN_KEY),
    ]
    assert not client.available()
    assert len(factory.made) == 2


def test_eof_after_the_app_closed_the_engine_is_not_a_death(watched) -> None:
    """앱이 끝내는 중인 엔진(closing)의 EOF는 죽음으로 세지 않고 시도의 ended만 세워야 한다.

    제출 → closing을 세움 → EOF → 표식 콜백
    -> 콜백 [("marker",)] 하나 · wait() 참 · available() 참
    """
    client, factory, events = watched
    job = _submit(client, events)
    factory.made[0].closing = True

    factory.made[0].eof()

    assert job.wait(WAIT)
    events.add("marker")  # 이 앞에 죽음 · 실패 콜백이 없음을 잰다
    assert events.wait_for(1) == [("marker",)]
    assert client.available()


def test_ended_process_without_eof_is_a_death(watched, monkeypatch) -> None:
    """엔진 프로세스가 끝났는데 통지 EOF가 오지 않아도 한도 뒤 죽음으로 처리해야 한다.

    살피는 간격 0.05초 · EOF 한도 0.1초 → 제출 → 프로세스 끝남(EOF 없음)
    -> 콜백 [died(False), failed("Engine stopped")] · wait() 참
    """
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(client_module, "EXIT_EOF_GRACE_SECONDS", 0.1)
    client, factory, events = watched
    job = _submit(client, events)

    factory.made[0].process_ended = True

    assert job.wait(WAIT)
    assert events.wait_for(2) == [("died", False), ("failed", ENGINE_STOPPED_KEY)]


class _Clock:
    """테스트가 돌리는 시계."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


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
    threading.Event().wait(0.3)  # 감시 스레드가 몇 번 돌 틈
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
