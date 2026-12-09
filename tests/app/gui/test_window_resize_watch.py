"""창 크기 끌기 알림(`WindowResizeWatch`) — Windows 창 메시지 갈래 · 멈춤 타이머 갈래."""

import ctypes
from collections.abc import Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QByteArray
from PySide6.QtWidgets import QApplication, QWidget

from app.system import window_resize
from app.system.window_resize import (
    QUIET_MS,
    WM_ENTERSIZEMOVE,
    WM_EXITSIZEMOVE,
    WindowResizeWatch,
)
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels, system_resize

WM_SIZE = 0x0005  # 크기 조절 루프와 무관한 창 메시지
# 잇단 크기 변경을 끌기로 보게 하는 멈춤 시간(ms) — 걸음 사이에 창 시스템을 기다리는 시간이 느린 러너에서
# 제품값(150ms)을 넘으면 둘째 걸음이 끌기 시작으로 세어지지 않는다
TEST_QUIET_MS = 1000


@pytest.fixture(autouse=True)
def _drop_windows(qapp) -> Iterator[None]:
    """이 파일의 테스트가 띄운 창을 테스트 끝에 파괴한다."""
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


def _window() -> QWidget:
    window = QWidget()
    window.resize(400, 300)
    window.show()
    QApplication.processEvents()
    return window


def _watch(window: QWidget, native: bool) -> tuple[WindowResizeWatch, list[bool]]:
    watch = WindowResizeWatch(window, native=native)
    seen: list[bool] = []
    watch.resizingChanged.connect(seen.append)
    return watch, seen


def _system_resize(window: QWidget, width: int) -> None:
    """창 시스템을 거쳐 폭을 바꾼다(spontaneous 크기 변경)."""
    system_resize(window, width)


class TestQuietTimer:
    """멈춤 타이머 갈래 — 잇단 크기 변경이 끌기, 멈추면 끝."""

    def test_single_system_resize_is_not_a_drag(self, qapp, qtbot: QtBot) -> None:
        """창 시스템 크기 변경이 한 번뿐이면 끌기 알림이 없어야 한다.

        크기 변경 1번 · QUIET_MS의 두 배 기다림 -> resizingChanged 0번
        """
        window = _window()
        watch, seen = _watch(window, native=False)
        _system_resize(window, 420)
        qtbot.wait(2 * QUIET_MS)
        assert seen == []
        assert not watch.isResizing()

    def test_quick_system_resizes_start_a_drag_that_ends_when_they_stop(
        self, qapp, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """창 시스템 크기 변경이 잇달아 오면 끌기 시작, 멈추면 끝 알림이 와야 한다.

        QUIET_MS=TEST_QUIET_MS · 크기 변경 3번(이어서) -> [True], 멈춤 -> [True, False]
        """
        monkeypatch.setattr(window_resize, "QUIET_MS", TEST_QUIET_MS)
        window = _window()
        watch, seen = _watch(window, native=False)
        for width in (420, 440, 460):
            _system_resize(window, width)
        assert seen == [True]
        assert watch.isResizing()
        qtbot.waitUntil(lambda: seen == [True, False])
        assert not watch.isResizing()

    def test_app_resizes_are_not_a_drag(self, qapp, qtbot: QtBot) -> None:
        """앱이 부른 resize()는 잇달아 와도 끌기 알림이 없어야 한다.

        QWidget.resize 3번(이어서) · QUIET_MS의 두 배 기다림 -> resizingChanged 0번
        """
        window = _window()
        watch, seen = _watch(window, native=False)
        for width in (420, 440, 460):
            window.resize(width, window.height())
            QApplication.processEvents()
        qtbot.wait(2 * QUIET_MS)
        assert seen == []


class TestWindowMessages:
    """Windows 창 메시지 갈래 — 크기 조절 루프 시작 · 끝."""

    def test_enter_and_exit_size_move_of_this_window_start_and_end_a_drag(self, qapp) -> None:
        """이 창의 WM_ENTERSIZEMOVE · WM_EXITSIZEMOVE면 끌기 시작 · 끝 알림이 와야 한다.

        이 창 핸들로 시작 · 끝 -> [True, False]
        """
        window = _window()
        watch, seen = _watch(window, native=True)
        hwnd = int(window.winId())
        watch.onSizeMoveMessage(hwnd, WM_ENTERSIZEMOVE)
        assert watch.isResizing()
        watch.onSizeMoveMessage(hwnd, WM_EXITSIZEMOVE)
        assert seen == [True, False]
        watch.removeFilter()

    def test_size_move_of_another_window_is_ignored(self, qapp) -> None:
        """다른 창의 크기 조절 루프 메시지면 알림이 없어야 한다.

        다른 창 핸들로 시작 -> resizingChanged 0번
        """
        window, other = _window(), _window()
        watch, seen = _watch(window, native=True)
        watch.onSizeMoveMessage(int(other.winId()), WM_ENTERSIZEMOVE)
        assert seen == []
        watch.removeFilter()

    @pytest.mark.parametrize(("message", "expected"), [(WM_ENTERSIZEMOVE, [True]), (WM_SIZE, [])])
    def test_filter_passes_only_size_move_messages_to_the_watch(
        self, qapp, message: int, expected: list[bool]
    ) -> None:
        """창 메시지 필터는 MSG 구조체에서 크기 조절 루프 메시지만 골라 넘겨야 한다.

        MSG(이 창 핸들, WM_ENTERSIZEMOVE) -> [True], MSG(이 창 핸들, WM_SIZE) -> []
        """
        window = _window()
        watch, seen = _watch(window, native=True)
        msg = window_resize._Msg(int(window.winId()), message)
        handled = window_resize._SizeMoveFilter(watch).nativeEventFilter(
            QByteArray(b"windows_generic_MSG"), ctypes.addressof(msg)
        )
        assert handled == (False, 0)
        assert seen == expected
        watch.removeFilter()

    def test_offscreen_app_uses_the_quiet_timer(self, qapp) -> None:
        """Qt 플랫폼이 windows가 아니면(offscreen 포함) 멈춤 타이머 갈래여야 한다.

        플랫폼 이름 != "windows" -> usesWindowMessages False
        """
        window = _window()
        watch = WindowResizeWatch(window)
        assert watch.usesWindowMessages() is (QApplication.platformName() == "windows")
