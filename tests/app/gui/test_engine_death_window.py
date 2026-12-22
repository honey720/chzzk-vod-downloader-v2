# ruff: noqa: F811 — 픽스처 _environment · answers를 다른 테스트 모듈에서 가져와 인자로 받는다
"""자식 엔진의 죽음 · 멈춤 · 앱 닫기와 하단바 메모리 — 실제 메인 창 경계 테스트 (#825).

메인 창은 제품 그대로 만든다. 제품의 엔진 대리 공장(``_product_engine``)만 바꿔, 대리가 테스트의
전송 공장을 쓰게 한다 — 뷰모델이 대리에 죽음 · 멈춤 콜백을 거는 배선은 제품 그대로 탄다.

- 죽음은 자식 전송의 줄 통로(``PipeEngineTransport`` — 제품의 줄 처리 · heartbeat를 보내는 호스트)에서
  통지 파이프의 엔진 쪽 끝을 닫아 낸다. 엔진 프로세스를 실제로 죽이는 것은
  ``tests/app/logic/test_engine_process.py``가 잰다
- 멈춤 · 메모리 · 닫기는 줄을 테스트가 넣는 자식 전송 대역으로 잰다. 멈춤의 시계는 테스트가 돌린다
"""

import queue
import threading
from collections.abc import Callable, Iterator
from functools import partial

import pytest
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import app.download.engine_client as client_module
import app.views.main_window as mw_mod
from app.download.engine_client import EngineClient, EngineTransport, InProcessTransport
from app.viewmodels import download_viewmodel
from app.viewmodels.card_text import slot_texts
from app.viewmodels.content_item import ContentItem
from app.views.main_window import VodDownloader
from core.models.download_state import DownloadState
from core.models.engine_wire import EndedNotice, HeartbeatNotice, StopCommand, decode, encode
from tests.app.gui import test_footer_bar as footer
from tests.app.gui.test_engine_launch_failure import _Service
from tests.app.gui.test_footer_bar import _environment, answers  # noqa: F401 — 같은 환경 · 확인 창 대역
from tests.support.engine_transports import PipeEngineTransport

WAIT_MS = 5000  # 통지가 메인 스레드에 오기를 기다리는 한도(ms)
APP_MEMORY = 1000  # 앱 프로세스 상주 메모리 대역 값(바이트)
ENGINE_MEMORY = 500  # 엔진 heartbeat가 싣는 상주 메모리(바이트)


class _ChildStandIn:
    """자식 전송 대역 — 보낸 명령을 적고, 테스트가 넣은 통지 줄을 돌려준다. 끝내면 EOF를 낸다."""

    handover = None
    heartbeats = True

    def __init__(self) -> None:
        self.sent: list = []
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.closing = False
        self.closed = threading.Event()
        self.killed = threading.Event()
        self.answers_stop = True  # 중지 명령에 ended로 답한다 — 멈춘 엔진은 False
        self._seq = 0  # 보낸 통지의 seq

    def send(self, line: str) -> None:
        command = decode(line)
        self.sent.append(command)
        if isinstance(command, StopCommand) and self.answers_stop:
            self._seq += 1
            ended = EndedNotice(
                job=command.job, attempt=command.attempt, seq=self._seq, how="stopped"
            )
            self.lines.put(encode(ended))

    def receive(self) -> str | None:
        return self.lines.get()

    def exited(self) -> bool:
        return False

    def close(self) -> None:
        self.closing = True
        self.closed.set()
        self.lines.put(None)

    def kill(self) -> None:
        self.closing = True
        self.killed.set()
        self.lines.put(None)


class _StuckChild(_ChildStandIn):
    """멈춘 엔진의 자식 전송 대역 — 중지 명령에 답하지 않는다."""

    def __init__(self) -> None:
        super().__init__()
        self.answers_stop = False


class _RecordingInProcess(InProcessTransport):
    """같은 프로세스 전송 — 보낸 명령 줄을 적는다."""

    def __init__(self, service: _Service) -> None:
        super().__init__(service)
        self.sent: list = []

    def send(self, line: str) -> None:
        self.sent.append(decode(line))
        super().send(line)


class _Factory:
    """부를 때마다 ``make``로 새 전송을 만들어 적는 전송 공장."""

    def __init__(self, make: Callable[[], EngineTransport]) -> None:
        self.make = make
        self.made: list = []

    def __call__(self) -> EngineTransport:
        transport = self.make()
        self.made.append(transport)
        return transport


class _Clock:
    """테스트가 돌리는 시계."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def service() -> Iterator[_Service]:
    """엔진 쪽 서비스 대역 — 끝에 끝내지 않은 시도를 끝낸다."""
    made = _Service()
    yield made
    for _content, kwargs in made.submissions:
        kwargs["on_done"]()


@pytest.fixture
def window(qapp, tmp_path, monkeypatch, _environment) -> Callable[..., VodDownloader]:
    """제품 메인 창을 만드는 함수 — 엔진 대리는 받은 전송 공장을 쓴다. 대기 카드 `cards`장."""
    made: list[VodDownloader] = []
    factories: list[_Factory] = []

    def build(factory: _Factory, cards: int) -> VodDownloader:
        factories.append(factory)
        monkeypatch.setattr(download_viewmodel, "_product_engine", lambda: EngineClient(factory))
        win = VodDownloader()
        win.monitorTimer.stop()
        win.resize(1200, win.height())
        win.show()
        QTest.qWaitForWindowExposed(win)
        for n in range(1, cards + 1):
            win.contentManager.model.addItem(footer._card(str(tmp_path), n))
        footer._pump()
        made.append(win)
        return win

    yield build
    for factory in factories:
        for transport in factory.made:
            if isinstance(transport, _ChildStandIn):
                transport.kill()


def _cards(win: VodDownloader) -> list[ContentItem]:
    model = win.contentManager.model
    return [model.itemAt(row) for row in range(model.rowCount())]


def _die(transport: PipeEngineTransport) -> None:
    """엔진 프로세스가 죽은 것처럼 통지 파이프의 엔진 쪽 끝을 닫는다 — 대리가 EOF를 받는다."""
    transport._engine_ends[1].close()


def test_engine_death_fails_the_card_and_the_next_card_runs_on_a_new_engine(
    qtbot,
    window,
    service,
    answers,
) -> None:
    """받는 중에 자식 엔진이 죽으면 그 카드는 엔진 멈춤 사유로 실패하고 다음 카드는 새 엔진으로 받아야 한다.

    대기 카드 둘 → ▶ → 첫 엔진의 통지 파이프 끊김
    -> 첫 카드 FAILED · 사유 첫 줄 "Download engine stopped · press retry" · 둘째 카드 RUNNING ·
       전송 공장 2번 · 확인 대화상자 없음 · ▶ 켜짐
    """
    asked, _reply = answers
    factory = _Factory(partial(PipeEngineTransport, service))
    win = window(factory, cards=2)
    first, second = _cards(win)
    win.downloadButton.click()
    qtbot.waitUntil(lambda: len(service.submissions) == 1, timeout=WAIT_MS)

    _die(factory.made[0])

    qtbot.waitUntil(lambda: first.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    qtbot.waitUntil(lambda: len(service.submissions) == 2, timeout=WAIT_MS)
    assert first.stateMessage.splitlines()[0] == "Download engine stopped · press retry"
    assert second.downloadState == DownloadState.RUNNING
    assert len(factory.made) == 2
    assert asked == []
    assert win.downloadButton.isEnabled()


def test_repeated_engine_deaths_keep_download_startable_on_a_new_engine(
    qtbot,
    window,
    service,
    answers,
    tmp_path,
) -> None:
    """자식 엔진이 거듭 죽어도 카드만 실패하고 ▶는 켜져 있어 새 카드를 새 엔진으로 받아야 한다.

    대기 카드 둘 → ▶ → 첫 엔진 끊김 → 둘째 엔진 끊김 → 대기 카드 하나 더 → ▶
    -> 두 카드 FAILED · 사유 첫 줄 모두 "Download engine stopped · press retry" ·
       더한 뒤 ▶ 켜짐 · 셋째 카드 RUNNING · 전송 공장 3번 · 확인 대화상자 없음
    """
    asked, _reply = answers
    factory = _Factory(partial(PipeEngineTransport, service))
    win = window(factory, cards=2)
    first, second = _cards(win)
    win.downloadButton.click()
    qtbot.waitUntil(lambda: len(service.submissions) == 1, timeout=WAIT_MS)
    _die(factory.made[0])
    qtbot.waitUntil(lambda: len(service.submissions) == 2, timeout=WAIT_MS)
    _die(factory.made[1])
    qtbot.waitUntil(lambda: second.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    qtbot.waitUntil(lambda: not win.downloadViewModel.isDownloading(), timeout=WAIT_MS)

    win.contentManager.model.addItem(footer._card(str(tmp_path), 3))
    footer._pump()
    started = win.downloadButton.isEnabled()
    win.downloadButton.click()

    qtbot.waitUntil(lambda: len(service.submissions) == 3, timeout=WAIT_MS)
    third = _cards(win)[2]
    assert started
    for card in (first, second):
        assert card.downloadState == DownloadState.FAILED
        assert card.stateMessage.splitlines()[0] == "Download engine stopped · press retry"
    assert third.downloadState == DownloadState.RUNNING
    assert len(factory.made) == 3
    assert asked == []


def test_unresponsive_engine_shows_not_responding_and_stop_ends_it(
    qtbot,
    window,
    service,
    answers,
    monkeypatch,
) -> None:
    """자식 엔진의 통지가 10초 넘게 없으면 카드에 「응답 없음」이 보이고 ■를 누르면 그 엔진을 끝내야 한다.

    살피는 간격 0.05초 · 시계를 돌림 → 대기 카드 하나 → ▶ → 시계 10.1초 → ■(중지 확인 예)
    -> ■ 전 카드 상태 글 끝이 "Not responding" · ■ 뒤 kill 불림 · 카드의 응답 없음 꺼짐 · 확인 1번
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.05)
    asked, _reply = answers
    factory = _Factory(_StuckChild)
    win = window(factory, cards=1)
    [card] = _cards(win)
    win.downloadButton.click()
    footer._pump()
    assert card.downloadState == DownloadState.RUNNING

    clock.now += 10.1

    qtbot.waitUntil(lambda: card.engine_unresponsive, timeout=WAIT_MS)
    assert slot_texts(card).status.endswith(" · Not responding")
    win.onStop()
    assert factory.made[0].killed.wait(WAIT_MS / 1000)
    assert not card.engine_unresponsive
    assert len(asked) == 1


def test_late_unresponsive_notice_does_not_cover_a_recovered_engine(
    qtbot,
    window,
    answers,
    monkeypatch,
) -> None:
    """엔진이 다시 응답한 뒤 늦게 도착한 멈춤 알림은 카드에 「응답 없음」을 다시 켜지 않아야 한다.

    살피는 간격 0.05초 · 시계를 돌림 → 대기 카드 하나 → ▶ → 시계 10.1초 → heartbeat 1줄 →
    다른 스레드에서 멈춤 알림(False) 한 번 더
    -> heartbeat 뒤 응답 없음 꺼짐 · 늦은 알림 뒤에도 꺼짐 · 대리도 응답함
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.05)
    factory = _Factory(_StuckChild)
    win = window(factory, cards=1)
    [card] = _cards(win)
    win.downloadButton.click()
    footer._pump()
    clock.now += 10.1
    qtbot.waitUntil(lambda: card.engine_unresponsive, timeout=WAIT_MS)
    factory.made[0].lines.put(encode(HeartbeatNotice(rss=ENGINE_MEMORY)))
    qtbot.waitUntil(lambda: not card.engine_unresponsive, timeout=WAIT_MS)
    client = win.downloadViewModel._service

    late = threading.Thread(target=client._notify_responsive, args=(False,))
    late.start()
    late.join()
    QApplication.processEvents()  # 큐 연결로 넘어온 알림을 메인 스레드 슬롯에 배달한다

    assert card.downloadState == DownloadState.RUNNING
    assert not card.engine_unresponsive
    assert not client.unresponsive()


def test_card_started_on_an_unresponsive_engine_shows_not_responding(
    qtbot,
    window,
    answers,
    monkeypatch,
    tmp_path,
) -> None:
    """받지 않는 동안 엔진이 멈췄으면 그 뒤 시작한 카드에 바로 「응답 없음」이 보여야 한다.

    살피는 간격 0.05초 · 시계를 돌림 → 대기 카드 하나 → ▶ → ■(엔진이 ended로 답함) →
    시계 10.1초(받는 카드 없음) → 대기 카드 하나 더 → ▶
    -> 멈춤은 받는 카드 없이 알려짐 · 새로 시작한 카드 RUNNING · 응답 없음 켜짐 ·
       상태 글 끝 "Not responding"
    """
    clock = _Clock()
    monkeypatch.setattr(client_module, "_clock", clock)
    monkeypatch.setattr(client_module, "WATCH_SECONDS", 0.05)
    factory = _Factory(_ChildStandIn)
    win = window(factory, cards=1)
    win.downloadButton.click()
    footer._pump()
    win.onStop()
    qtbot.waitUntil(lambda: not win.downloadViewModel.isDownloading(), timeout=WAIT_MS)
    client = win.downloadViewModel._service
    clock.now += 10.1
    qtbot.waitUntil(client.unresponsive, timeout=WAIT_MS)
    win.contentManager.model.addItem(footer._card(str(tmp_path), 2))
    footer._pump()

    win.downloadButton.click()
    footer._pump()

    running = [card for card in _cards(win) if card.downloadState == DownloadState.RUNNING]
    assert len(running) == 1
    assert running[0].engine_unresponsive
    assert slot_texts(running[0]).status.endswith(" · Not responding")


def test_footer_memory_adds_the_child_engine_memory(
    qtbot,
    window,
    answers,
    monkeypatch,
) -> None:
    """자식 엔진으로 받는 중이면 하단바 메모리가 앱과 엔진 heartbeat 메모리의 합이어야 한다.

    앱 메모리 1000 · 자식 전송 대역 → ▶ → heartbeat(rss=500) → 1초 갱신
    -> 하단바 메모리 1500
    """
    monkeypatch.setattr(mw_mod, "resident_bytes", lambda: APP_MEMORY)
    factory = _Factory(_ChildStandIn)
    win = window(factory, cards=1)
    win.downloadButton.click()
    footer._pump()
    factory.made[0].lines.put(encode(HeartbeatNotice(rss=ENGINE_MEMORY)))
    qtbot.waitUntil(
        lambda: win.downloadViewModel.engineResidentBytes() == ENGINE_MEMORY, timeout=WAIT_MS
    )

    footer._tick(win)

    assert win._footerSnapshot.memory == APP_MEMORY + ENGINE_MEMORY


def test_footer_memory_is_empty_when_the_app_memory_cannot_be_read(
    qtbot,
    window,
    answers,
    monkeypatch,
) -> None:
    """앱 프로세스 메모리를 읽지 못하면 자식 엔진 메모리가 있어도 하단바 메모리가 비어야 한다.

    앱 메모리 None · 자식 전송 대역 → ▶ → heartbeat(rss=500) → 1초 갱신
    -> 갱신이 예외 없이 끝남 · 하단바 메모리 None
    """
    monkeypatch.setattr(mw_mod, "resident_bytes", lambda: None)
    factory = _Factory(_ChildStandIn)
    win = window(factory, cards=1)
    win.downloadButton.click()
    footer._pump()
    factory.made[0].lines.put(encode(HeartbeatNotice(rss=ENGINE_MEMORY)))
    qtbot.waitUntil(
        lambda: win.downloadViewModel.engineResidentBytes() == ENGINE_MEMORY, timeout=WAIT_MS
    )

    footer._tick(win)

    assert win._footerSnapshot.memory is None


def test_footer_memory_is_the_app_memory_for_the_in_process_engine(
    window,
    service,
    answers,
    monkeypatch,
) -> None:
    """같은 프로세스 엔진으로 받는 중이면 하단바 메모리가 앱 프로세스 값만이어야 한다.

    앱 메모리 1000 · 같은 프로세스 전송 → ▶ → 1초 갱신
    -> 하단바 메모리 1000 · 엔진 메모리 None
    """
    monkeypatch.setattr(mw_mod, "resident_bytes", lambda: APP_MEMORY)
    factory = _Factory(partial(InProcessTransport, service))
    win = window(factory, cards=1)
    win.downloadButton.click()
    footer._pump()

    footer._tick(win)

    assert win._footerSnapshot.memory == APP_MEMORY
    assert win.downloadViewModel.engineResidentBytes() is None


def _close(win: VodDownloader) -> QCloseEvent:
    """창에 닫기 이벤트를 보낸다 — 창을 실제로 닫지 않는다."""
    event = QCloseEvent()
    QApplication.sendEvent(win, event)
    return event


def test_close_sends_shutdown_to_the_child_engine(
    qtbot,
    window,
    service,
    answers,
) -> None:
    """받는 중에 창을 닫으면(확인 예) 자식 엔진에 중지 · shutdown 명령을 보내고 전송을 닫아야 한다.

    자식 전송 대역 → ▶ → 창 닫기 → 확인 예
    -> 보낸 명령의 끝 둘 [StopCommand, ShutdownCommand] · close 불림 · 닫기 이벤트 받아들임
    """
    factory = _Factory(_ChildStandIn)
    win = window(factory, cards=1)
    win.downloadButton.click()
    footer._pump()

    event = _close(win)

    transport = factory.made[0]
    assert event.isAccepted()
    assert transport.closed.is_set()
    assert [type(c).__name__ for c in transport.sent[-2:]] == ["StopCommand", "ShutdownCommand"]


def test_close_sends_no_shutdown_to_the_in_process_engine(
    window,
    service,
    answers,
) -> None:
    """같은 프로세스 엔진이면 창을 닫을 때 중지 명령만 보내고 shutdown 명령은 보내지 않아야 한다.

    같은 프로세스 전송 → ▶ → 창 닫기 → 확인 예
    -> 보낸 명령 [SubmitCommand, StopCommand] · 닫기 이벤트 받아들임
    """
    factory = _Factory(partial(_RecordingInProcess, service))
    win = window(factory, cards=1)
    win.downloadButton.click()
    footer._pump()

    event = _close(win)

    assert event.isAccepted()
    assert [type(c).__name__ for c in factory.made[0].sent] == ["SubmitCommand", "StopCommand"]
