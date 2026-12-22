"""진단 정보 복사 — ffmpeg 버전을 메인 스레드 밖에서 읽는다 (#649).

ffmpeg 자리에 붙잡아 둘 수 있는 대역을 넣고, 설정 창의 복사 버튼을 실제로 누른다.
"""

import threading
import time
from collections.abc import Callable, Iterator

import pytest
from PySide6.QtCore import QCoreApplication, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

import app.system.diagnostics as diagnostics
from app.views.settings_dialog import SettingDialog

WAIT_MS = 5000  # 조건을 기다리는 한도(ms)
GATE_SECONDS = 20.0  # 대역이 문을 기다리는 한도(초) — 테스트가 열지 못해도 스레드가 끝난다
SHORT_LIMIT_MS = 50  # 제한 시간 테스트에서 쓰는 한도(ms)
BEFORE = "before"  # 누르기 전 클립보드 글


class _Ffmpeg:
    """버전 읽기 대역 — 문(`go`)이 열릴 때까지 붙잡고, 부른 스레드를 적는다."""

    def __init__(self) -> None:
        self.go = threading.Event()
        self.callers: list[threading.Thread] = []
        self.error: Exception | None = None

    def __call__(self) -> str:
        self.callers.append(threading.current_thread())
        assert self.go.wait(GATE_SECONDS), "대역의 문이 열리지 않았다"
        if self.error is not None:
            raise self.error
        return "7.1"

    def finish(self) -> None:
        """문을 열고 워커가 끝나기를 기다린 뒤, 큐에 남은 답을 메인 스레드에서 받는다."""
        self.go.set()
        for thread in self.callers:
            if thread is not threading.main_thread():
                thread.join(GATE_SECONDS)
        QApplication.processEvents()


@pytest.fixture
def ffmpeg(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Ffmpeg]:
    """붙잡아 두는 버전 읽기 — 끝에 늘 푼다."""
    made = _Ffmpeg()
    monkeypatch.setattr(diagnostics, "ffmpeg_version", made)
    yield made
    made.finish()


@pytest.fixture
def dialog(qtbot: QtBot, ffmpeg: _Ffmpeg) -> SettingDialog:
    """고급 탭을 연 설정 창. 클립보드에는 `BEFORE`가 들어 있다."""
    made = SettingDialog()
    qtbot.addWidget(made, before_close_func=lambda widget: widget.hide())
    made.show()
    qtbot.waitExposed(made)
    made.showTab(4)  # 고급 탭
    QApplication.processEvents()
    assert made.diagnosticsCopy.isVisible(), "전제 — 버튼이 보인다"
    QGuiApplication.clipboard().setText(BEFORE)
    return made


def _click(dialog: SettingDialog) -> None:
    QTest.mouseClick(dialog.diagnosticsCopy, Qt.MouseButton.LeftButton)


def _clipboard() -> str:
    return QGuiApplication.clipboard().text()


def _started(qtbot: QtBot, ffmpeg: _Ffmpeg, count: int = 1) -> None:
    qtbot.waitUntil(lambda: len(ffmpeg.callers) == count, timeout=WAIT_MS)


def test_main_thread_runs_while_the_version_is_read(
    qtbot: QtBot, dialog: SettingDialog, ffmpeg: _Ffmpeg
) -> None:
    """버전 읽기가 붙잡혀 있어도 메인 스레드가 이벤트를 처리하고, 풀리면 글이 복사되어야 한다.

    읽기 붙잡음 → 누름 -> 0ms 타이머가 돎 · 클립보드 그대로 · 버튼 글 Copy, 풀기 -> "ffmpeg: 7.1"로 끝나는 글 · Copied
    """
    watchdog = threading.Timer(WAIT_MS / 1000, ffmpeg.go.set)  # 막히면 풀어 테스트가 멈추지 않게
    watchdog.start()
    try:
        _click(dialog)
        _started(qtbot, ffmpeg)
        ticks: list[int] = []
        QTimer.singleShot(0, lambda: ticks.append(1))
        qtbot.waitUntil(lambda: ticks == [1], timeout=WAIT_MS)
        assert not ffmpeg.go.is_set(), "메인 스레드가 읽기를 기다렸다"
    finally:
        watchdog.cancel()
    assert ffmpeg.callers[0] is not threading.main_thread()
    assert (_clipboard(), dialog.diagnosticsCopy.text()) == (BEFORE, "Copy")
    ffmpeg.go.set()
    qtbot.waitUntil(lambda: dialog.diagnosticsCopy.text() == "Copied", timeout=WAIT_MS)
    assert _clipboard().startswith("App: ")
    assert _clipboard().endswith("\nffmpeg: 7.1")


def test_clicks_while_reading_start_nothing(
    qtbot: QtBot, dialog: SettingDialog, ffmpeg: _Ffmpeg
) -> None:
    """읽는 동안 다시 눌러도 읽기는 한 번, 글은 한 번만 나와야 하고 끝난 뒤에는 다시 읽어야 한다.

    누름 세 번 → 풀기 -> 읽기 1 · ready 1, 다시 누름 -> 읽기 2 · ready 2
    """
    ready: list[str] = []
    dialog.diagnostics.ready.connect(ready.append)
    _click(dialog)
    _started(qtbot, ffmpeg)
    _click(dialog)
    _click(dialog)
    QTest.qWait(20)  # 잘못 시작한 워커가 있으면 부를 틈
    ffmpeg.finish()
    qtbot.waitUntil(lambda: bool(ready), timeout=WAIT_MS)
    QApplication.processEvents()
    assert (len(ffmpeg.callers), len(ready)) == (1, 1)
    _click(dialog)
    qtbot.waitUntil(lambda: len(ready) == 2, timeout=WAIT_MS)
    assert len(ffmpeg.callers) == 2


def test_limit_is_five_seconds() -> None:
    """버전 답을 기다리는 한도가 5초여야 한다."""
    assert diagnostics.READ_LIMIT_MS == 5000


def test_over_the_limit_copies_unknown_and_drops_the_late_answer(
    qtbot: QtBot, dialog: SettingDialog, ffmpeg: _Ffmpeg
) -> None:
    """제한 시간 안에 답이 없으면 unknown으로 복사하고, 늦게 온 답은 버려야 한다.

    한도 50ms, 읽기 붙잡음 → 누름 -> "ffmpeg: unknown", 다시 눌러 읽는 중에 첫 답이 와도 ready는 그대로
    """
    ready: list[str] = []
    dialog.diagnostics.ready.connect(ready.append)
    dialog.diagnostics._limit.setInterval(SHORT_LIMIT_MS)
    start = time.monotonic()
    _click(dialog)
    qtbot.waitUntil(lambda: dialog.diagnosticsCopy.text() == "Copied", timeout=WAIT_MS)
    assert time.monotonic() - start < GATE_SECONDS
    assert _clipboard().endswith("\nffmpeg: unknown")
    dialog.diagnostics._limit.setInterval(int(GATE_SECONDS * 1000))
    _click(dialog)
    _started(qtbot, ffmpeg, 2)
    assert dialog.diagnostics._number == 2, "전제 — 두 번째 읽기 중"
    dialog.diagnostics._onVersion(1, "old")  # 첫 읽기의 늦은 답
    assert len(ready) == 1
    ffmpeg.finish()
    qtbot.waitUntil(lambda: len(ready) == 2, timeout=WAIT_MS)
    QApplication.processEvents()
    assert [text.rpartition(": ")[2] for text in ready] == ["unknown", "7.1"]


def test_an_unexpected_error_copies_unknown_without_waiting_for_the_limit(
    qtbot: QtBot, dialog: SettingDialog, ffmpeg: _Ffmpeg
) -> None:
    """버전 읽기가 예상 못 한 예외를 내면 한도를 기다리지 않고 unknown으로 복사해야 한다.

    읽기 → ValueError, 한도 20초 -> 5초 안에 "ffmpeg: unknown"
    """
    ffmpeg.error = ValueError("boom")
    ffmpeg.go.set()
    dialog.diagnostics._limit.setInterval(int(GATE_SECONDS * 1000))
    _click(dialog)
    qtbot.waitUntil(lambda: dialog.diagnosticsCopy.text() == "Copied", timeout=WAIT_MS)
    assert _clipboard().endswith("\nffmpeg: unknown")


def _reject(dialog: SettingDialog) -> None:
    dialog.reject()


def _hide(dialog: SettingDialog) -> None:
    dialog.hide()


def _quit(_dialog: SettingDialog) -> None:
    QCoreApplication.instance().aboutToQuit.emit()


@pytest.mark.parametrize("leave", [_reject, _hide, _quit])
@pytest.mark.parametrize("late", ["answer", "limit"])
def test_result_is_dropped_after_the_window_closes_or_the_app_quits(
    qtbot: QtBot,
    dialog: SettingDialog,
    ffmpeg: _Ffmpeg,
    leave: Callable[[SettingDialog], None],
    late: str,
) -> None:
    """읽는 동안 창을 닫거나 앱이 끝나기 시작하면 답도 제한 시간도 클립보드를 바꾸지 않아야 한다.

    누름 → 취소 · 숨김 · aboutToQuit → (답이 옴 · 한도가 지남) -> 클립보드 "before" · ready 0
    """
    ready: list[str] = []
    dialog.diagnostics.ready.connect(ready.append)
    if late == "limit":
        dialog.diagnostics._limit.setInterval(SHORT_LIMIT_MS)
    _click(dialog)
    _started(qtbot, ffmpeg)
    assert dialog.diagnostics._reading, "전제 — 읽는 중이다"
    leave(dialog)
    if late == "answer":
        ffmpeg.finish()
    else:
        QTest.qWait(SHORT_LIMIT_MS * 3)
    assert (ready, _clipboard()) == ([], BEFORE)


def test_another_tab_keeps_the_reading(
    qtbot: QtBot, dialog: SettingDialog, ffmpeg: _Ffmpeg
) -> None:
    """읽는 동안 다른 탭으로 가도 글이 복사되어야 한다.

    누름 → 일반 탭 → 풀기 -> "ffmpeg: 7.1"로 끝나는 글
    """
    _click(dialog)
    _started(qtbot, ffmpeg)
    dialog.showTab(0)
    ffmpeg.finish()
    qtbot.waitUntil(lambda: _clipboard().endswith("\nffmpeg: 7.1"), timeout=WAIT_MS)


def test_destroyed_window_drops_the_answer(qtbot: QtBot, ffmpeg: _Ffmpeg) -> None:
    """읽는 동안 설정 창이 지워지면 답이 와도 버려야 한다.

    누름 → 창 지움 → 풀기 -> 클립보드 "before"
    """
    made = SettingDialog()
    made.show()
    made.showTab(4)  # 고급 탭
    QGuiApplication.clipboard().setText(BEFORE)
    _click(made)
    _started(qtbot, ffmpeg)
    made.hide()
    with qtbot.waitSignal(made.destroyed, timeout=WAIT_MS):
        made.deleteLater()
    ffmpeg.finish()
    assert _clipboard() == BEFORE
