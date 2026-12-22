"""native 실행에서 테스트 창을 실제 커서 밖으로 옮기는 도우미 테스트 (#667)."""

import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt
from PySide6.QtGui import QEnterEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QVBoxLayout, QWidget

from app.viewmodels.content_item import ContentItem
from app.viewmodels.content_list_model import ContentListModel
from app.widgets import card_list as view_module
from app.widgets.card_list import ContentListView
from tests.app.gui import window_off_cursor
from tests.app.gui.card_helpers import enter
from tests.app.gui.window_off_cursor import (
    CURSOR_GAP,
    WindowOffCursor,
    covering_windows,
    covers,
    expected_frame,
    grown_frame,
    os_hover_filter,
    pointer_outside_filtered,
    spot_off_cursor,
    window_off_cursor_wanted,
)
from tests.qt_platform import NATIVE_SWITCH
from tests.app.gui.window_resize import resize_synced

# 감싸기 전 `QWidget.show` — native 실행에서 공용 픽스처가 테스트마다 감싸기 전, 모듈을 읽을 때 잡아 둔다.
# 테스트의 도우미는 이것을 감싸야 공용 픽스처의 감싸기와 겹치지 않는다
ORIGINAL_SHOW = QWidget.show
ORIGINAL_RESIZE = QWidget.resize  # `ORIGINAL_SHOW`와 같은 까닭으로 감싸기 전에 잡아 둔다
ORIGINAL_MOVE = QWidget.move  # 위와 같다
ORIGINAL_SET_GEOMETRY = QWidget.setGeometry  # 위와 같다
AVAILABLE = QRect(0, 0, 1600, 900)  # 순수 함수 테스트의 작업 영역(가상 값)
SIZE = (500, 400)  # 순수 함수 테스트의 창 크기(px)


def _frame_at(x: int, y: int) -> QRect:
    return QRect(QPoint(x, y), QRect(0, 0, *SIZE).size())


# 창 왼쪽 위, 커서 -> 고른 왼쪽 위. 오른쪽 · 아래 · 왼쪽 · 위 차례로 처음 들어가는 자리
SPOTS = [
    # 오른쪽(800 + 49)에 들어간다
    ((550, 250), (800, 450), (849, 250)),
    # 오른쪽엔 자리가 없고 아래(450 + 49)에 들어간다
    ((1100, 250), (1500, 450), (1100, 499)),
    # 오른쪽 · 아래엔 자리가 없고 왼쪽(1500 - 48 - 500)에 들어간다
    ((1100, 450), (1500, 600), (952, 450)),
]


@pytest.mark.parametrize(("top_left", "cursor", "expected"), SPOTS)
def test_spot_is_the_first_side_that_fits_from_right_below_left(
    top_left: tuple[int, int], cursor: tuple[int, int], expected: tuple[int, int]
) -> None:
    """커서를 덮는 창의 새 자리는 오른쪽 · 아래 · 왼쪽 차례로 처음 들어가는 자리여야 한다.

    작업 영역 AVAILABLE, 창 SIZE -> 표의 고른 왼쪽 위
    """
    spot = spot_off_cursor(_frame_at(*top_left), QPoint(*cursor), AVAILABLE)
    assert spot == QPoint(*expected)


def test_spot_is_above_when_nothing_else_fits() -> None:
    """오른쪽 · 아래 · 왼쪽에 자리가 없으면 위로 비켜야 한다.

    작업 영역 AVAILABLE, 창 QRect(50, 500, 1500, 300) · 커서 (800, 800) -> 위 (50, 452)
    """
    frame = QRect(50, 500, 1500, 300)
    assert spot_off_cursor(frame, QPoint(800, 800), AVAILABLE) == QPoint(50, 800 - CURSOR_GAP - 300)


@pytest.mark.parametrize(("top_left", "cursor", "expected"), SPOTS)
def test_spot_leaves_the_cursor_outside_and_the_frame_inside(
    top_left: tuple[int, int], cursor: tuple[int, int], expected: tuple[int, int]
) -> None:
    """새 자리의 창은 커서에서 `CURSOR_GAP` 넘게 떨어지고 작업 영역 안에 다 들어가야 한다.

    표의 입력 -> 새 프레임이 커서를 덮지 않음 · 작업 영역 ⊇ 새 프레임 · 크기 그대로
    """
    frame = _frame_at(*top_left)
    spot = spot_off_cursor(frame, QPoint(*cursor), AVAILABLE)
    assert spot is not None
    moved = QRect(spot, frame.size())
    assert not covers(moved, QPoint(*cursor))
    assert AVAILABLE.contains(moved)


def test_spot_moves_below_when_no_side_fits() -> None:
    """양옆에 자리가 없으면 아래로 비켜야 한다.

    작업 영역 AVAILABLE, 창 QRect(50, 300, 1500, 300) · 커서 (800, 350) -> 아래 (50, 399)
    """
    frame = QRect(50, 300, 1500, 300)
    assert spot_off_cursor(frame, QPoint(800, 350), AVAILABLE) == QPoint(50, 350 + CURSOR_GAP + 1)


def test_spot_is_none_when_nothing_fits() -> None:
    """어느 방향으로도 들어가지 않으면 자리가 없어야 한다.

    작업 영역 AVAILABLE, 창 QRect(100, 50, 1400, 800) · 커서 (800, 450) -> None
    """
    frame = QRect(100, 50, 1400, 800)
    assert spot_off_cursor(frame, QPoint(800, 450), AVAILABLE) is None


@pytest.mark.parametrize(
    ("cursor", "expected"),
    [
        ((100 - CURSOR_GAP, 100), True),  # 간격 끝
        ((100 - CURSOR_GAP - 1, 100), False),  # 간격 밖
        ((300, 300), True),  # 창 안
    ],
)
def test_covers_counts_the_gap(cursor: tuple[int, int], expected: bool) -> None:
    """창을 `CURSOR_GAP`만큼 넓힌 사각형 안의 커서는 덮인 것으로 쳐야 한다.

    창 (100, 100, 400, 300) -> 표의 결과
    """
    assert covers(QRect(100, 100, 400, 300), QPoint(*cursor)) is expected


@pytest.mark.parametrize(
    ("environ", "expected"),
    [({}, False), ({NATIVE_SWITCH: "0"}, False), ({NATIVE_SWITCH: "1"}, True)],
)
def test_wrapping_is_wanted_only_in_native_runs(environ: dict[str, str], expected: bool) -> None:
    """`QWidget.show` · `QDialog.open` 감싸기는 `CVDV2_TEST_NATIVE=1`일 때만 해야 한다.

    표의 환경 변수 -> 표의 결과
    """
    assert window_off_cursor_wanted(environ) is expected


def test_the_gui_fixture_wraps_show_exactly_in_native_runs() -> None:
    """gui 공용 픽스처가 `QWidget.show` · `QDialog.open`을 감싼 것은 native 실행일 때와 같아야 한다.

    offscreen(스위치 없음) -> 원래 함수 그대로, native -> 감싼 함수
    """
    wrapped = {QWidget.show.__name__, QDialog.open.__name__} == {"shown_off_cursor"}
    assert wrapped is window_off_cursor_wanted(os.environ)


def test_the_gui_fixture_wraps_resize_exactly_in_native_runs() -> None:
    """gui 공용 픽스처가 `QWidget.resize`를 감싼 것은 native 실행일 때와 같아야 한다.

    offscreen(스위치 없음) -> 원래 함수 그대로, native -> 감싼 함수
    """
    wrapped = QWidget.resize.__name__ == "resized_off_cursor"
    assert wrapped is window_off_cursor_wanted(os.environ)


class _FakeCursor:
    """`QCursor.pos()`만 흉내 낸다 — 실제 커서를 읽지도 옮기지도 않는다. 읽은 자리는 `read`에 남는다."""

    at = QPoint()
    read: list[QPoint] = []

    @classmethod
    def pos(cls) -> QPoint:
        """흉내 낸 커서 자리."""
        cls.read.append(cls.at)
        return cls.at


@pytest.fixture
def keeper(monkeypatch: pytest.MonkeyPatch) -> WindowOffCursor:
    """테스트 동안만 쓰는 도우미 — 커서 자리는 `_FakeCursor.at`."""
    monkeypatch.setattr(window_off_cursor, "QCursor", _FakeCursor)
    monkeypatch.setattr(_FakeCursor, "read", [])
    return WindowOffCursor()


def _available(window: QWidget) -> QRect:
    """`window`가 놓인(띄우기 전이면 놓일) 화면의 작업 영역.

    주 화면이 아니라 그 창의 화면이다 — 화면이 여럿이면 창이 주 화면이 아닌 화면에 놓일 수 있다(#784).
    """
    return window.screen().availableGeometry()


def _screen_centre(window: QWidget) -> QPoint:
    """`window`의 화면 작업 영역 가운데."""
    return _available(window).center()


def _on_its_screen(window: QWidget, x: int, y: int) -> QPoint:
    """`window`의 화면 작업 영역 왼쪽 위에서 (x, y)만큼 떨어진 전역 좌표.

    고정 전역 좌표는 원점에 있는 화면 안이다 — 창이 다른 화면에 있으면 그 좌표로 옮길 때 화면을 넘는다(#784).
    """
    return _available(window).topLeft() + QPoint(x, y)


def _show(keeper: WindowOffCursor, window: QWidget) -> QWidget:
    """감싼 `QWidget.show`로 창을 띄운다."""
    keeper.wrap(ORIGINAL_SHOW)(window)
    QApplication.processEvents()
    assert window.isVisible()
    return window


def _window(size: tuple[int, int] = (300, 200)) -> QWidget:
    top = QWidget()
    top.resize(*size)
    return top


def test_a_window_that_would_cover_the_cursor_is_moved_off_it(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """화면 가운데에 놓일 창은 커서가 화면 가운데면 크기는 그대로 커서를 덮지 않는 자리에 떠야 한다.

    300×200 창 · 커서 = 작업 영역 가운데 -> 띄운 뒤 프레임이 커서를 덮지 않음 · 크기 그대로 · moved 1
    """
    win = _window()
    _FakeCursor.at = _screen_centre(win)
    win = _show(keeper, win)
    assert not covers(win.frameGeometry(), _FakeCursor.at)
    assert win.size().toTuple() == (300, 200)
    assert keeper.take() == {"moved": 1}
    win.hide()


def test_a_moved_window_can_grow_right_and_down_without_covering_the_cursor(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """옮긴 창을 띄운 뒤 오른쪽 · 아래로 넓혀도 커서를 덮지 않아야 한다.

    300×200 창 · 커서 = 작업 영역 가운데 · 띄운 뒤 resize(400, 300) -> 프레임이 커서를 덮지 않음
    """
    win = _window()
    _FakeCursor.at = _screen_centre(win)
    win = _show(keeper, win)
    resize_synced(win, 400, 300)
    assert win.size().toTuple() == (400, 300)
    assert not covers(win.frameGeometry(), _FakeCursor.at)
    win.hide()


def test_a_window_away_from_the_cursor_stays(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """놓일 자리가 커서를 덮지 않는 창은 옮기지 않아야 한다.

    300×200 창 · 커서 = 작업 영역 왼쪽 위 귀퉁이 -> 커서를 한 번 읽음 · 센 것 없음
    """
    win = _window()
    _FakeCursor.at = _available(win).topLeft()
    win = _show(keeper, win)
    assert len(_FakeCursor.read) == 1
    assert keeper.take() == {}
    win.hide()


def test_a_window_placed_by_the_test_is_left_alone(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """테스트가 `move()`로 자리를 정한 창은 커서를 덮어도 옮기지 않아야 한다.

    move(120, 90) · 커서 = 창 가운데 -> 띄운 뒤 pos() == (120, 90) · 커서를 읽지 않음 · 센 것 없음
    """
    win = _window()
    win.move(120, 90)
    _FakeCursor.at = win.frameGeometry().center()
    _show(keeper, win)
    assert win.pos().toTuple() == (120, 90)
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


def test_a_window_is_placed_only_on_its_first_show(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """한 번 띄운 창을 숨겼다 다시 띄우면 다시 살피지 않아야 한다.

    첫 표시(옮김) · 숨김 · 커서를 창 가운데로 · 다시 표시 -> 자리 그대로 · 커서를 한 번만 읽음 · moved 1
    """
    win = _window()
    _FakeCursor.at = _screen_centre(win)
    win = _show(keeper, win)
    win.hide()
    placed = win.pos()
    _FakeCursor.at = win.frameGeometry().center()
    _show(keeper, win)
    assert win.pos() == placed
    assert len(_FakeCursor.read) == 1
    assert keeper.take() == {"moved": 1}
    win.hide()


def test_a_popup_is_left_alone(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """팝업 창은 커서를 덮어도 옮기지 않아야 한다.

    Qt.Popup 창 · 커서 = 작업 영역 가운데 -> 커서를 읽지 않음 · 센 것 없음
    """
    win = _window()
    win.setWindowFlag(Qt.WindowType.Popup)
    _FakeCursor.at = _screen_centre(win)
    _show(keeper, win)
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


def test_a_window_with_no_room_is_counted_and_left_alone(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """작업 영역이 좁아 비킬 자리가 없으면 옮기지 않고 no_room으로 세어야 한다.

    창 = 작업 영역에서 `CURSOR_GAP`씩 뺀 크기 · 커서 = 작업 영역 가운데 -> 자리를 정하지 않음 · no_room 1
    """
    win = _window()
    available = _available(win)
    win.resize(available.width() - CURSOR_GAP, available.height() - CURSOR_GAP)
    _FakeCursor.at = available.center()
    _show(keeper, win)
    assert not win.testAttribute(Qt.WidgetAttribute.WA_Moved)
    assert keeper.take() == {"no_room": 1}
    win.hide()


def test_expected_frame_of_an_unsized_window_uses_its_size_hint(qapp: QApplication) -> None:
    """크기를 정하지 않은 창의 예상 프레임은 첫 표시에서 맞춰질 `sizeHint()`만큼 커야 한다.

    고정 900×700 자식 하나를 레이아웃에 둔 창(resize 없음) -> 예상 프레임 폭 ≥ 900 · 높이 ≥ 700
    """
    win = QWidget()
    child = QWidget()
    child.setFixedSize(900, 700)  # 최상위 창 기본 크기(640×480)보다 커야 둘을 가른다
    layout = QVBoxLayout(win)
    layout.addWidget(child)
    assert not win.testAttribute(Qt.WidgetAttribute.WA_Resized), "전제: 크기를 정하지 않았다"
    frame = expected_frame(win)
    assert frame.width() >= 900
    assert frame.height() >= 700
    win.deleteLater()


def test_expected_frame_of_a_sized_window_keeps_its_size(qapp: QApplication) -> None:
    """크기를 정한 창의 예상 프레임 폭은 정한 폭 그대로여야 한다.

    resize(300, 200)인 창 -> 예상 프레임 폭 300
    """
    win = _window()
    assert expected_frame(win).width() == 300
    win.deleteLater()


GROWN_BY = 200  # 키우는 폭(px) — 커서를 창 오른쪽 `CURSOR_AWAY`에 두므로 키우면 커서를 덮는다
CURSOR_AWAY = (
    100  # 창 프레임 오른쪽 끝과 커서 사이(px) — `CURSOR_GAP`보다 커서 키우기 전에는 덮지 않는다
)


def _resize(keeper: WindowOffCursor, window: QWidget, width: int, height: int) -> None:
    """감싼 `QWidget.resize`로 창 크기를 바꾼다."""
    keeper.wrap_resize(ORIGINAL_RESIZE)(window, width, height)
    QApplication.processEvents()


def _shown_left_of_the_cursor(qapp: QApplication, keeper: WindowOffCursor) -> QWidget:
    """도우미가 옮기지 않은 200×150 창을 띄우고, 커서를 창 오른쪽 `CURSOR_AWAY`에 둔다."""
    win = _window((200, 150))
    _FakeCursor.at = _available(win).topLeft()
    win = _show(keeper, win)
    frame = win.frameGeometry()
    _FakeCursor.at = QPoint(frame.right() + CURSOR_AWAY, frame.center().y())
    assert keeper.take() == {}, "전제: 띄울 때는 옮기지 않았다"
    assert not covers(win.frameGeometry(), _FakeCursor.at), "전제: 키우기 전에는 덮지 않는다"
    _FakeCursor.read.clear()
    return win


def test_a_window_that_would_grow_over_the_cursor_is_moved_off_it(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """보이는 창이 커지며 커서를 덮게 되면 요청한 크기로 커지되 커서를 덮지 않아야 한다.

    200×150 창 · 커서 = 창 오른쪽 100px · resize(400, 150) -> 400×150 · 프레임이 커서를 덮지 않음 · grow_moved 1
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    _resize(keeper, win, 200 + GROWN_BY, 150)
    assert win.size().toTuple() == (200 + GROWN_BY, 150)
    assert not covers(win.frameGeometry(), _FakeCursor.at)
    assert keeper.take() == {"grow_moved": 1}
    win.hide()


def test_resize_given_a_qsize_is_handled_the_same(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """`resize(QSize)` 꼴로 키워도 커서를 덮지 않아야 한다.

    200×150 창 · 커서 = 창 오른쪽 100px · resize(QSize(400, 150)) -> 프레임이 커서를 덮지 않음 · grow_moved 1
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    keeper.wrap_resize(ORIGINAL_RESIZE)(win, QSize(200 + GROWN_BY, 150))
    QApplication.processEvents()
    assert win.size().toTuple() == (200 + GROWN_BY, 150)
    assert not covers(win.frameGeometry(), _FakeCursor.at)
    assert keeper.take() == {"grow_moved": 1}
    win.hide()


def test_a_window_asked_to_grow_taller_than_the_screen_still_moves(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """작업 영역보다 높은 크기로 키워도 옆에 자리가 있으면 커서를 덮지 않는 자리로 옮겨야 한다.

    200×150 창 · 커서 = 창 오른쪽 100px · 폭 300, 높이 = 작업 영역 + 200 -> 프레임이 커서를 덮지 않음 · grow_moved 1
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    _resize(keeper, win, 300, win.screen().availableGeometry().height() + 200)
    assert not covers(win.frameGeometry(), _FakeCursor.at)
    assert keeper.take() == {"grow_moved": 1}
    win.hide()


def test_a_growing_window_with_no_room_is_counted_and_left_alone(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키운 창이 커서를 피할 자리가 없으면 옮기지 않고 grow_no_room으로 세어야 한다.

    200×150 창 · 커서 = 작업 영역 가운데 · 작업 영역에서 `CURSOR_GAP`씩 뺀 크기로 키움
    -> 자리를 정하지 않음 · grow_no_room 1
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    available = win.screen().availableGeometry()
    _FakeCursor.at = available.center()
    _resize(keeper, win, available.width() - CURSOR_GAP, available.height() - CURSOR_GAP)
    assert not win.testAttribute(Qt.WidgetAttribute.WA_Moved)
    assert keeper.take() == {"grow_no_room": 1}
    win.hide()


def test_a_window_growing_away_from_the_cursor_stays(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키워도 커서를 덮지 않는 창은 옮기지 않아야 한다.

    200×150 창 · 커서 = 창 오른쪽 100px · resize(210, 200) -> 커서를 한 번 읽음 · 자리를 정하지 않음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    _resize(keeper, win, 210, 200)
    assert len(_FakeCursor.read) == 1
    assert not win.testAttribute(Qt.WidgetAttribute.WA_Moved)
    assert keeper.take() == {}
    win.hide()


def test_a_shrinking_window_is_left_alone(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """줄어드는 창은 커서를 덮고 있어도 옮기지 않아야 한다.

    200×150 창 · 커서 = 창 가운데 · resize(180, 150) -> 커서를 읽지 않음 · 센 것 없음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    _FakeCursor.at = win.frameGeometry().center()
    _resize(keeper, win, 180, 150)
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


def test_a_window_kept_at_its_maximum_is_left_alone(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """최대 크기 때문에 커지지 않는 요청에는 커서를 덮고 있어도 옮기지 않아야 한다.

    200×150 창 · 최대 200×150 · 커서 = 창 가운데 · resize(400, 150) -> 200×150 · 커서를 읽지 않음 · 센 것 없음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    win.setMaximumSize(200, 150)
    _FakeCursor.at = win.frameGeometry().center()
    _resize(keeper, win, 200 + GROWN_BY, 150)
    assert win.size().toTuple() == (200, 150)
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


def test_a_growing_window_placed_by_the_test_is_left_alone(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """테스트가 `move()`로 자리를 정한 창은 키우며 커서를 덮어도 옮기지 않아야 한다.

    창 화면 작업 영역 왼쪽 위 + (120, 90)으로 move · 커서 = 창 가운데 · resize(250, 200)
    -> pos() == 그 자리 · 커서를 읽지 않음 · 센 것 없음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    placed = _on_its_screen(win, 120, 90)
    win.move(placed)
    QApplication.processEvents()
    _FakeCursor.at = win.frameGeometry().center()
    _resize(keeper, win, 250, 200)
    assert win.pos() == placed
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


def test_a_window_moved_by_the_helper_is_moved_again_when_it_grows(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """도우미가 띄울 때 옮긴 창도 커지며 커서를 덮게 되면 다시 옮겨야 한다.

    200×150 창(띄울 때 옮김) · 커서 = 창 오른쪽 100px · resize(400, 150) -> 커서를 덮지 않음 · grow_moved 1
    """
    win = _window((200, 150))
    _FakeCursor.at = _screen_centre(win)
    win = _show(keeper, win)
    assert keeper.take() == {"moved": 1}, "전제: 띄울 때 옮겼다"
    frame = win.frameGeometry()
    _FakeCursor.at = QPoint(frame.right() + CURSOR_AWAY, frame.center().y())
    _resize(keeper, win, 200 + GROWN_BY, 150)
    assert not covers(win.frameGeometry(), _FakeCursor.at)
    assert keeper.take() == {"grow_moved": 1}
    win.hide()


def test_a_window_moved_by_the_helper_then_placed_by_the_test_is_left_alone(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """도우미가 옮긴 뒤 테스트가 다시 자리를 정한 창은 키울 때 옮기지 않아야 한다.

    200×150 창(띄울 때 옮김) · 창 화면 작업 영역 왼쪽 위 + (120, 90)으로 move · 커서 = 창 가운데
    · resize(250, 200) -> pos() == 그 자리 · 센 것 없음
    """
    win = _window((200, 150))
    _FakeCursor.at = _screen_centre(win)
    win = _show(keeper, win)
    assert keeper.take() == {"moved": 1}, "전제: 띄울 때 옮겼다"
    placed = _on_its_screen(win, 120, 90)
    win.move(placed)
    QApplication.processEvents()
    _FakeCursor.at = win.frameGeometry().center()
    _resize(keeper, win, 250, 200)
    assert win.pos() == placed
    assert keeper.take() == {}
    win.hide()


def test_growing_a_popup_is_left_alone(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """팝업은 커지며 커서를 덮어도 옮기지 않아야 한다.

    보이는 Qt.Popup 창 · 커서 = 창 가운데 · resize(400, 300) -> 커서를 읽지 않음 · 센 것 없음
    """
    win = _window()
    win.setWindowFlag(Qt.WindowType.Popup)
    _show(keeper, win)
    _FakeCursor.at = win.frameGeometry().center()
    _resize(keeper, win, 400, 300)
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


def test_growing_a_child_is_left_alone(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """창이 아닌 자식 위젯은 커져도 옮기지 않아야 한다.

    보이는 창의 자식 · 커서 = 자식 가운데 · 자식 resize(150, 120) -> 자식 자리 그대로 · 커서를 읽지 않음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    child = QWidget(win)
    ORIGINAL_RESIZE(child, 50, 40)
    ORIGINAL_SHOW(child)
    _FakeCursor.at = child.mapToGlobal(child.rect().center())
    before = child.pos()
    _resize(keeper, child, 150, 120)
    assert child.pos() == before
    assert _FakeCursor.read == []
    win.hide()


def test_growing_a_hidden_window_is_left_alone(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """보이지 않는 창은 키울 때 살피지 않아야 한다.

    띄우지 않은 창 · 커서 = 작업 영역 가운데 · resize(400, 300) -> 커서를 읽지 않음 · 센 것 없음
    """
    win = _window()
    _FakeCursor.at = _screen_centre(win)
    _resize(keeper, win, 400, 300)
    assert win.size().toTuple() == (400, 300)
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.deleteLater()


def test_grown_frame_keeps_the_top_left_and_adds_the_growth(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키운 프레임은 왼쪽 위가 그대로이고 늘어난 만큼 커야 한다.

    200×150 창 · 요청 (250, 200) -> 프레임 왼쪽 위 그대로 · 폭 +50 · 높이 +50
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    frame = win.frameGeometry()
    grown = grown_frame(win, QSize(250, 200))
    assert grown == QRect(frame.topLeft(), frame.size() + QSize(50, 50))
    win.hide()


def test_grown_frame_stays_within_the_window_maximum(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """최대 크기가 있는 창의 키운 프레임은 최대 크기를 넘지 않아야 한다.

    200×150 창 · 최대 220×160 · 요청 (400, 300) -> 프레임 폭 +20 · 높이 +10
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    win.setMaximumSize(220, 160)
    frame = win.frameGeometry()
    assert grown_frame(win, QSize(400, 300)).size() == frame.size() + QSize(20, 10)
    win.hide()


def test_grown_frame_stays_within_the_screen(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """작업 영역보다 큰 요청의 키운 프레임은 작업 영역 크기여야 한다.

    200×150 창 · 요청 = 작업 영역 + (200, 200) -> 프레임 크기 = 작업 영역 크기
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    available = win.screen().availableGeometry().size()
    assert grown_frame(win, available + QSize(200, 200)).size() == available
    win.hide()


def test_grown_frame_stays_above_the_window_minimum(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """최소 크기가 있는 창의 키운 프레임은 최소 크기보다 작아지지 않아야 한다.

    200×150 창 · 최소 200×150 · 요청 (100, 200) -> 프레임 폭 그대로 · 높이 +50
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    win.setMinimumSize(200, 150)
    frame = win.frameGeometry()
    assert grown_frame(win, QSize(100, 200)).size() == frame.size() + QSize(0, 50)
    win.hide()


@pytest.mark.parametrize("state", [Qt.WindowState.WindowMaximized, Qt.WindowState.WindowFullScreen])
def test_growing_a_maximized_or_full_screen_window_is_left_alone(
    qapp: QApplication,
    keeper: WindowOffCursor,
    monkeypatch: pytest.MonkeyPatch,
    state: Qt.WindowState,
) -> None:
    """최대화 · 전체 화면 창은 키울 때 커서를 덮어도 옮기지 않아야 한다.

    200×150 창(상태만 흉내 냄) · 커서 = 창 가운데 · before_resize(400×150) -> 커서를 읽지 않음 · 센 것 없음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    _FakeCursor.at = win.frameGeometry().center()
    monkeypatch.setattr(win, "windowState", lambda: state)
    keeper.before_resize(win, QSize(200 + GROWN_BY, 150))
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


@pytest.mark.parametrize("name", ["move", "setGeometry"])
def test_native_run_wraps_the_calls_that_place_a_window(name: str) -> None:
    """native 실행에서만 자리를 정하는 호출이 감싸져 있어야 한다.

    offscreen(스위치 없음) -> 원래 함수 그대로, native -> 감싼 함수
    """
    wrapped = getattr(QWidget, name).__name__ == "placed_by_caller"
    assert wrapped is window_off_cursor_wanted(os.environ)


def _moved_at_show(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch
) -> QWidget:
    """도우미가 띄울 때 옮긴 200×150 창 — 자리를 정하는 호출은 이 도우미가 감싼다."""
    monkeypatch.setattr(QWidget, "move", keeper.wrap_place(ORIGINAL_MOVE))
    monkeypatch.setattr(QWidget, "setGeometry", keeper.wrap_place(ORIGINAL_SET_GEOMETRY))
    win = _window((200, 150))
    _FakeCursor.at = _screen_centre(win)
    win = _show(keeper, win)
    assert keeper.take() == {"moved": 1}, "전제: 띄울 때 옮겼다"
    return win


def _grow_over_the_cursor(keeper: WindowOffCursor, win: QWidget) -> None:
    """커서를 창 오른쪽 `CURSOR_AWAY`에 두고 커서를 덮게 되는 크기로 키운다."""
    frame = win.frameGeometry()
    _FakeCursor.at = QPoint(frame.right() + CURSOR_AWAY, frame.center().y())
    _FakeCursor.read.clear()
    _resize(keeper, win, 200 + GROWN_BY, 150)


def test_the_helper_still_owns_the_spot_it_chose_through_the_wrapped_move(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`move`를 감싼 상태에서도 도우미가 옮긴 창은 커지며 커서를 덮게 되면 다시 옮겨야 한다.

    200×150 창(띄울 때 감싼 move로 옮김) · 커서 = 창 오른쪽 100px · resize(400, 150) -> grow_moved 1
    """
    win = _moved_at_show(qapp, keeper, monkeypatch)
    _grow_over_the_cursor(keeper, win)
    assert keeper.take() == {"grow_moved": 1}
    win.hide()


def test_a_window_the_test_put_back_where_the_helper_put_it_is_left_alone(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """테스트가 창을 다른 데로 옮겼다가 도우미가 고른 좌표로 되돌리면 키울 때 옮기지 않아야 한다 (#681).

    200×150 창(띄울 때 옮김) · move(창 화면 작업 영역 왼쪽 위 + (120, 90)) · move(도우미 자리)
    · 커서 = 창 오른쪽 100px · resize(400, 150)
    -> pos() 그대로 · 커서를 읽지 않음 · 센 것 없음
    """
    win = _moved_at_show(qapp, keeper, monkeypatch)
    spot = win.pos()
    win.move(_on_its_screen(win, 120, 90))
    win.move(spot)
    QApplication.processEvents()
    _grow_over_the_cursor(keeper, win)
    assert win.pos() == spot
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


def test_a_window_whose_geometry_the_test_set_is_left_alone(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """테스트가 `setGeometry`로 도우미 자리 그대로를 다시 정한 창은 키울 때 옮기지 않아야 한다 (#681).

    200×150 창(띄울 때 옮김) · setGeometry(지금 geometry) · 커서 = 창 오른쪽 100px · resize(400, 150)
    -> 커서를 읽지 않음 · 센 것 없음
    """
    win = _moved_at_show(qapp, keeper, monkeypatch)
    win.setGeometry(win.geometry())
    QApplication.processEvents()
    _grow_over_the_cursor(keeper, win)
    assert _FakeCursor.read == []
    assert keeper.take() == {}
    win.hide()


@pytest.mark.parametrize("axis", ["width", "height"])
def test_grown_frame_is_not_cut_below_a_minimum_larger_than_the_screen(
    qapp: QApplication, keeper: WindowOffCursor, axis: str
) -> None:
    """최소 크기가 작업 영역보다 큰 창의 키운 프레임은 최소 크기에 프레임 여백을 더한 것이어야 한다 (#681).

    200×150 창 · 한 축의 최소 = 작업 영역 + 100 · 요청 = 그 최소 -> 그 축 프레임 = 최소 + 여백, 다른 축 그대로
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    available = win.screen().availableGeometry().size()
    frame = win.frameGeometry().size()
    margins = frame - win.size()
    wide = axis == "width"
    least = QSize(available.width() + 100, 150) if wide else QSize(200, available.height() + 100)
    win.hide()  # 보이는 창은 최소 크기를 걸 때 바로 커진다 — 키우기 전 크기로 잰다
    win.setMinimumSize(least)
    assert grown_frame(win, least).size() == least + margins


@pytest.mark.parametrize("axis", ["width", "height"])
def test_a_window_with_a_minimum_larger_than_the_screen_has_no_room_to_grow(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch, axis: str
) -> None:
    """최소 크기가 작업 영역보다 큰 창은 커지며 커서를 덮어도 옮기지 않고 grow_no_room으로 세어야 한다 (#681).

    200×150 창(최소 크기만 흉내 냄 — 한 축 = 작업 영역 + 100) · 커서 = 작업 영역 가운데 · 최소 크기로 키움
    -> 자리를 정하지 않음 · grow_no_room 1
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    available = win.screen().availableGeometry()
    wide = axis == "width"
    least = QSize(available.width() + 100, 150) if wide else QSize(200, available.height() + 100)
    monkeypatch.setattr(win, "minimumSize", lambda: least)
    # 커지는 축 쪽에 커서를 둔다 — 그 축으로 커지면 커서를 덮는다
    frame = win.frameGeometry()
    beside = QPoint(frame.center().x(), frame.bottom() + CURSOR_AWAY)
    _FakeCursor.at = QPoint(frame.right() + CURSOR_AWAY, frame.center().y()) if wide else beside
    keeper.before_resize(win, least)
    assert not win.testAttribute(Qt.WidgetAttribute.WA_Moved)
    assert keeper.take() == {"grow_no_room": 1}
    win.hide()


class _OsEvent(QEnterEvent):
    """OS가 보낸 것처럼 `spontaneous()`가 참인 Enter — Python에서는 그 표시를 세울 길이 없다."""

    def __init__(self) -> None:
        super().__init__(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5))

    def spontaneous(self) -> bool:
        """늘 참."""
        return True


class _OsPlain(QEvent):
    """`spontaneous()`가 참인 다른 종류의 이벤트."""

    def spontaneous(self) -> bool:
        """늘 참."""
        return True


class _Seen(QObject):
    """`QWindow`에 닿은 이벤트 종류를 적는다 — 먼저 걸어 두면 뒤에 건 필터가 버린 것은 적히지 않는다."""

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self.kinds: list[QEvent.Type] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt 이름
        """종류를 적고, 위젯까지 가지 않게 Enter · Leave는 여기서 멈춘다."""
        self.kinds.append(event.type())
        return event.type() in (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.User)


def _os_events() -> list[QEvent]:
    return [_OsEvent(), _OsPlain(QEvent.Type.Leave)]


def _seen_by(win: QWidget, events: list[QEvent]) -> list[QEvent.Type]:
    """`win`의 `QWindow`에 `events`를 보내고, 걸린 필터를 지나온 종류를 돌려준다."""
    handle = win.windowHandle()
    seen = handle.property("_seen")
    seen.kinds.clear()
    for event in events:
        QApplication.sendEvent(handle, event)
    return list(seen.kinds)


def _watched(win: QWidget) -> QWidget:
    """이벤트를 적는 필터를 먼저 건다."""
    handle = win.windowHandle()
    seen = _Seen(handle)
    handle.installEventFilter(seen)
    handle.setProperty("_seen", seen)
    return win


BOTH = [QEvent.Type.Enter, QEvent.Type.Leave]


def _no_room_window(qapp: QApplication, keeper: WindowOffCursor) -> QWidget:
    """키우다 자리가 없어 그대로 둔 보이는 창 — 이벤트를 적는 필터를 먼저 걸어 둔다."""
    win = _watched(_shown_left_of_the_cursor(qapp, keeper))
    assert _seen_by(win, _os_events()) == BOTH, "전제: 키우기 전에는 거르지 않는다"
    available = win.screen().availableGeometry()
    _FakeCursor.at = available.center()
    _resize(keeper, win, available.width() - CURSOR_GAP, available.height() - CURSOR_GAP)
    assert keeper.take() == {"grow_no_room": 1}, "전제: 자리가 없다"
    return win


def test_a_growing_window_with_no_room_drops_os_enter_and_leave(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키우다 자리가 없던 창은 OS가 보낸 Enter · Leave를 버려야 한다 (#681).

    grow_no_room 창의 QWindow에 자발적 Enter · Leave -> 닿은 것 없음
    """
    win = _no_room_window(qapp, keeper)
    assert _seen_by(win, _os_events()) == []
    win.hide()


def test_the_filter_is_in_place_before_the_window_grows(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """자리가 없는 창은 원래 `resize`가 불릴 때 이미 OS Enter · Leave를 버려야 한다 (#681).

    grow_no_room이 될 창을 감싼 resize로 키움 -> 원래 resize 안에서 보낸 자발적 Enter · Leave가 닿지 않음
    """
    win = _watched(_shown_left_of_the_cursor(qapp, keeper))
    available = win.screen().availableGeometry()
    _FakeCursor.at = available.center()
    during: list[list[QEvent.Type]] = []

    def resize(widget: QWidget, *args: int) -> None:
        during.append(_seen_by(widget, _os_events()))
        ORIGINAL_RESIZE(widget, *args)

    keeper.wrap_resize(resize)(win, available.width() - CURSOR_GAP, available.height() - CURSOR_GAP)
    assert keeper.take() == {"grow_no_room": 1}, "전제: 자리가 없다"
    assert during == [[]]
    win.hide()


def test_a_no_room_window_passes_events_not_from_the_os(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키우다 자리가 없던 창도 자발적이 아닌 Enter · Leave는 받아야 한다 (#681).

    grow_no_room 창의 QWindow에 sendEvent(Enter · Leave) -> 둘 다 닿음
    """
    win = _no_room_window(qapp, keeper)
    point = QPointF(5, 5)
    events = [QEnterEvent(point, point, point), QEvent(QEvent.Type.Leave)]
    assert _seen_by(win, events) == BOTH
    win.hide()


def test_a_no_room_window_passes_other_os_events(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키우다 자리가 없던 창도 Enter · Leave가 아닌 자발적 이벤트는 받아야 한다 (#681).

    grow_no_room 창의 QWindow에 자발적 User 이벤트 -> 닿음
    """
    win = _no_room_window(qapp, keeper)
    assert _seen_by(win, [_OsPlain(QEvent.Type.User)]) == [QEvent.Type.User]
    win.hide()


def test_a_no_room_window_still_hovers_by_synthetic_moves(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키우다 자리가 없던 창도 합성 이동으로 자식 위젯의 hover가 켜지고 꺼져야 한다 (#681).

    grow_no_room 창 · 자식 (20, 20) 50×40 -> 창 경로 이동(자식 가운데) underMouse, 이동(120, 120) 아님
    """
    win = _no_room_window(qapp, keeper)
    child = QWidget(win)
    child.setGeometry(20, 20, 50, 40)
    ORIGINAL_SHOW(child)
    QApplication.processEvents()
    QTest.mouseMove(win.windowHandle(), QPoint(45, 40))
    assert child.underMouse()
    QTest.mouseMove(win.windowHandle(), QPoint(120, 120))
    assert not child.underMouse()
    win.hide()


def test_only_the_window_with_no_room_is_filtered(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """자리가 없던 창이 있어도 다른 창은 OS Enter · Leave를 받아야 한다 (#681).

    grow_no_room 창 하나 · 도우미가 다루지 않은 창 하나 -> 뒤 창에 자발적 Enter · Leave가 둘 다 닿음
    """
    win = _no_room_window(qapp, keeper)
    other = _window()
    ORIGINAL_SHOW(other)
    QApplication.processEvents()
    assert _seen_by(_watched(other), _os_events()) == BOTH
    other.hide()
    win.hide()


def test_a_growing_window_moved_off_the_cursor_is_not_filtered(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """커서를 덮게 커지지만 자리가 있어 옮긴 창은 OS Enter · Leave를 받아야 한다 (#681).

    200×150 창 · 커서 = 창 오른쪽 100px · resize(400, 150) -> grow_moved 1 · 자발적 Enter · Leave가 둘 다 닿음
    """
    win = _watched(_shown_left_of_the_cursor(qapp, keeper))
    _resize(keeper, win, 200 + GROWN_BY, 150)
    assert keeper.take() == {"grow_moved": 1}
    assert _seen_by(win, _os_events()) == BOTH
    win.hide()


def test_a_window_growing_away_from_the_cursor_is_not_filtered(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """커져도 커서를 덮지 않는 창은 OS Enter · Leave를 받아야 한다 (#681).

    200×150 창 · 커서 = 창 오른쪽 100px · resize(210, 200) -> 센 것 없음 · 자발적 Enter · Leave가 둘 다 닿음
    """
    win = _watched(_shown_left_of_the_cursor(qapp, keeper))
    _resize(keeper, win, 210, 200)
    assert keeper.take() == {}
    assert _seen_by(win, _os_events()) == BOTH
    win.hide()


def test_a_window_with_no_room_at_first_show_is_not_filtered(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """처음 띄울 때 자리가 없던 창은 키우기 전에는 OS Enter · Leave를 받아야 한다 (#681).

    창 = 작업 영역에서 `CURSOR_GAP`씩 뺀 크기 · 커서 = 작업 영역 가운데 -> no_room 1 · 필터 없음 · 둘 다 닿음
    """
    win = _window()
    available = _available(win)
    win.resize(available.width() - CURSOR_GAP, available.height() - CURSOR_GAP)
    _FakeCursor.at = available.center()
    _watched(_show(keeper, win))
    assert keeper.take() == {"no_room": 1}, "전제: 자리가 없다"
    # 이벤트를 적는 필터가 뒤에 걸려 먼저 받으므로, 버리는 필터가 없는지 따로 본다
    assert os_hover_filter(win.windowHandle()) is None
    assert _seen_by(win, _os_events()) == BOTH
    win.hide()


def test_a_window_that_stops_covering_the_cursor_is_no_longer_filtered(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """자리가 없던 창이 뒤에 커서를 덮지 않게 커지면 OS Enter · Leave를 다시 받아야 한다 (#681).

    grow_no_room 창 · 커서를 작업 영역 밖으로 · 5px 더 키움 -> 필터 없음 · 자발적 Enter · Leave가 둘 다 닿음
    """
    win = _no_room_window(qapp, keeper)
    _FakeCursor.at = QPoint(-9999, -9999)
    _resize(keeper, win, win.width() + 5, win.height())
    assert os_hover_filter(win.windowHandle()) is None
    assert _seen_by(win, _os_events()) == BOTH
    win.hide()


def test_a_window_that_grows_twice_with_no_room_keeps_one_filter(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """자리가 없는 채로 두 번 커진 창은 필터를 하나만 두고, 덮지 않게 되면 남는 것이 없어야 한다 (#681).

    grow_no_room 창을 5px 더 키움 -> 같은 필터. 커서를 밖으로 하고 5px 더 -> 자발적 Enter · Leave가 둘 다 닿음
    """
    win = _no_room_window(qapp, keeper)
    first = os_hover_filter(win.windowHandle())
    assert first is not None
    _resize(keeper, win, win.width() + 5, win.height())
    assert keeper.take() == {"grow_no_room": 1}, "전제: 또 자리가 없다"
    assert os_hover_filter(win.windowHandle()) is first
    _FakeCursor.at = QPoint(-9999, -9999)
    _resize(keeper, win, win.width() + 5, win.height())
    assert _seen_by(win, _os_events()) == BOTH
    win.hide()


@pytest.mark.parametrize(("away", "expected"), [(True, BOTH), (False, [])], ids=["off", "on"])
@pytest.mark.parametrize("name", ["move", "setGeometry"])
def test_placing_a_no_room_window_drops_the_filter_only_off_the_cursor(
    qapp: QApplication,
    keeper: WindowOffCursor,
    name: str,
    away: bool,
    expected: list[QEvent.Type],
) -> None:
    """자리가 없던 창을 테스트가 커서를 덮지 않게 옮기면 필터를 떼고, 여전히 덮으면 두어야 한다 (#681).

    grow_no_room 창 · 감싼 move · setGeometry로 창 화면 작업 영역 왼쪽 위 + (5, 5)에 둠 · 커서 = 작업 영역
    밖이면 자발적 Enter · Leave가 둘 다 닿음, 창 가운데면 닿지 않음
    """
    win = _no_room_window(qapp, keeper)
    if away:
        _FakeCursor.at = QPoint(-9999, -9999)
    placed = _on_its_screen(win, 5, 5)
    if name == "move":
        keeper.wrap_place(ORIGINAL_MOVE)(win, placed.x(), placed.y())
    else:
        keeper.wrap_place(ORIGINAL_SET_GEOMETRY)(win, QRect(placed, win.size()))
    assert _seen_by(win, _os_events()) == expected
    win.hide()


@pytest.fixture
def pushing(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """키운 창을 OS가 미는지를 테스트가 정한다 — 도는 OS와 무관하게 잰다."""

    def set_pushing(on: bool) -> None:
        monkeypatch.setattr(window_off_cursor, "pushes_grown_windows", lambda: on)

    return set_pushing


@pytest.mark.parametrize(
    ("platform", "expected"), [("darwin", True), ("win32", False), ("linux", False)]
)
def test_grown_windows_are_pushed_only_on_macos(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: bool
) -> None:
    """키운 창을 OS가 미는 것으로 세는 것은 macOS에서만이어야 한다 (#699).

    표의 `sys.platform` -> 표의 결과
    """
    monkeypatch.setattr(window_off_cursor.sys, "platform", platform)
    assert window_off_cursor.pushes_grown_windows() is expected


def _low_window(qapp: QApplication, keeper: WindowOffCursor) -> tuple[QWidget, QRect]:
    """작업 영역 아래에서 10px 위에 프레임이 끝나는 보이는 200×150 창과 그 작업 영역."""
    win = _shown_left_of_the_cursor(qapp, keeper)
    available = win.screen().availableGeometry()
    frame = win.frameGeometry()
    # 왼쪽 끝에서 띄운다 — 작업 영역 폭으로 키우면 오른쪽이 넘는다
    x = max(frame.x(), available.left() + 20)
    ORIGINAL_MOVE(win, x, available.bottom() - 10 - frame.height() + 1)
    QApplication.processEvents()
    assert win.frameGeometry().bottom() == available.bottom() - 10, "전제: 아래에 가깝다"
    return win, available


@pytest.mark.parametrize("pushed", [True, False], ids=["macos", "others"])
def test_grown_frame_past_the_bottom_is_pushed_up_only_where_the_os_pushes(
    qapp: QApplication, keeper: WindowOffCursor, pushing: Callable[[bool], None], pushed: bool
) -> None:
    """아래가 작업 영역을 넘는 키운 프레임은 OS가 밀 때만 아래를 작업 영역 끝에 맞춘 자리여야 한다 (#699).

    아래까지 10px인 창 · 높이 +60 -> 밀면 위로 50px, 밀지 않으면 위 그대로. x · 크기는 둘 다 같다
    """
    pushing(pushed)
    win, _ = _low_window(qapp, keeper)
    frame = win.frameGeometry()
    grown = grown_frame(win, win.size() + QSize(0, 60))
    top = frame.y() - 50 if pushed else frame.y()
    assert grown == QRect(QPoint(frame.x(), top), frame.size() + QSize(0, 60))
    win.hide()


def test_grown_frame_past_the_right_edge_keeps_its_x(
    qapp: QApplication, keeper: WindowOffCursor, pushing: Callable[[bool], None]
) -> None:
    """오른쪽이 작업 영역을 넘어도 OS가 미는 키운 프레임의 x는 그대로여야 한다 (#699).

    아래까지 10px인 창 · 작업 영역 폭 · 높이 +60으로 키움 -> x 그대로 · 아래 = 작업 영역 끝
    """
    pushing(True)
    win, available = _low_window(qapp, keeper)
    frame = win.frameGeometry()
    grown = grown_frame(win, QSize(available.width(), win.height() + 60))
    assert grown.right() > available.right(), "전제: 오른쪽이 넘는다"
    assert grown.x() == frame.x()
    assert grown.bottom() == available.bottom()
    win.hide()


def test_grown_frame_inside_the_bottom_is_not_pushed(
    qapp: QApplication, keeper: WindowOffCursor, pushing: Callable[[bool], None]
) -> None:
    """아래가 작업 영역 끝까지인 키운 프레임은 OS가 밀어도 왼쪽 위가 그대로여야 한다 (#699).

    아래까지 10px인 창 · 높이 +10 -> 왼쪽 위 그대로
    """
    pushing(True)
    win, available = _low_window(qapp, keeper)
    grown = grown_frame(win, win.size() + QSize(0, 10))
    assert grown.bottom() == available.bottom(), "전제: 끝에 닿는다"
    assert grown.topLeft() == win.frameGeometry().topLeft()
    win.hide()


def test_grown_frame_taller_than_the_screen_is_pushed_to_its_top(
    qapp: QApplication, keeper: WindowOffCursor, pushing: Callable[[bool], None]
) -> None:
    """최소 높이가 작업 영역보다 큰 키운 프레임은 OS가 밀면 위가 작업 영역 위여야 한다 (#699).

    200×150 창(숨김) · 최소 높이 = 작업 영역 + 100 · 요청 = 그 최소 -> 위 = 작업 영역 위 · x 그대로
    """
    pushing(True)
    win = _shown_left_of_the_cursor(qapp, keeper)
    available = win.screen().availableGeometry()
    least = QSize(200, available.height() + 100)
    x = win.frameGeometry().x()
    win.hide()  # 보이는 창은 최소 크기를 걸 때 바로 커진다 — 키우기 전 크기로 잰다
    win.setMinimumSize(least)
    assert grown_frame(win, least).topLeft() == QPoint(x, available.top())


@pytest.mark.parametrize("pushed", [True, False], ids=["macos", "others"])
def test_a_window_that_would_be_pushed_over_the_cursor_is_moved_off_it(
    qapp: QApplication, keeper: WindowOffCursor, pushing: Callable[[bool], None], pushed: bool
) -> None:
    """OS가 밀면 커서를 덮게 되는 창은 키우기 전에 옮겨야 하고, 밀지 않으면 그대로 두어야 한다 (#699).

    아래까지 10px인 창 · 커서 = 창 위 GAP + 30px · 높이 +60(밀면 50px 위로) -> 밀면 grow_moved 1, 아니면 센 것 없음
    """
    pushing(pushed)
    win, _ = _low_window(qapp, keeper)
    # 테스트가 둔 자리를 도우미의 자리로 친다 — 감싸지 않은 move로 두었다
    win.setProperty(window_off_cursor.SPOT_PROPERTY, win.pos())
    frame = win.frameGeometry()
    _FakeCursor.at = QPoint(frame.center().x(), frame.y() - CURSOR_GAP - 30)
    assert not covers(frame, _FakeCursor.at), "전제: 밀리기 전에는 덮지 않는다"
    _resize(keeper, win, win.width(), win.height() + 60)
    assert keeper.take() == ({"grow_moved": 1} if pushed else {})
    win.hide()


def _pushed_at_resize(
    qtbot: QtBot, keeper: WindowOffCursor, win: QWidget, by: int, grow: int = 5
) -> QPoint:
    """`grow`px 높이며 OS가 `by`px 위로 민 것처럼 하고, 위젯이 민 자리에 닿으면 그 자리를 돌려준다.

    xcb는 `QWindow.setFramePosition`을 X 서버에 요청만 하고, 위젯 `pos()`는 X 서버가 돌려준
    ConfigureNotify를 처리한 뒤에 바뀐다. 그래서 `processEvents()` 한 번이 아니라 닿을 때까지 기다린다.
    """
    spot = win.pos() - QPoint(0, by)

    def resize(widget: QWidget, *args: int) -> None:
        ORIGINAL_RESIZE(widget, *args)
        widget.windowHandle().setFramePosition(spot)

    def at_spot() -> None:
        assert win.pos() == spot, "전제: 민 자리에 있다"

    _FakeCursor.at = QPoint(-9999, -9999)
    keeper.wrap_resize(resize)(win, win.width(), win.height() + grow)
    qtbot.waitUntil(at_spot)
    assert win.testAttribute(Qt.WidgetAttribute.WA_Moved), "전제: 자리를 정한 창이다"
    return spot


@pytest.mark.parametrize("pushes", [1, 2], ids=["once", "twice"])
def test_the_helper_still_owns_the_spot_the_os_pushed_its_window_to(
    qapp: QApplication,
    qtbot: QtBot,
    keeper: WindowOffCursor,
    monkeypatch: pytest.MonkeyPatch,
    pushing: Callable[[bool], None],
    pushes: int,
) -> None:
    """도우미가 옮긴 창을 OS가 커질 때 밀어도 다음에 커서를 덮게 커지면 다시 옮겨야 한다 (#699).

    200×150 창(띄울 때 옮김) · 키우며 20px 위로 밀림 1 · 2번 · 커서 = 창 오른쪽 100px · 폭 +200
    -> grow_moved 1 · 보지 않은 것 없음
    """
    pushing(True)
    win = _moved_at_show(qapp, keeper, monkeypatch)
    for _ in range(pushes):
        _pushed_at_resize(qtbot, keeper, win, 20)
    _grow_over_the_cursor(keeper, win)
    assert keeper.take() == {"grow_moved": 1}
    assert keeper.take_skipped() == {}
    win.hide()


def test_a_pushed_window_is_still_owned_before_events_are_processed(
    qapp: QApplication,
    qtbot: QtBot,
    keeper: WindowOffCursor,
    monkeypatch: pytest.MonkeyPatch,
    pushing: Callable[[bool], None],
) -> None:
    """OS가 민 자리가 위젯에 닿기 전에 또 커져도 도우미의 창으로 보아야 한다 (#699).

    밀린 창을 한 번 더 밀되 이벤트를 처리하지 않음(pos = 앞서 밀린 자리) · 키움 -> 보지 않은 것 없음
    """
    pushing(True)
    win = _moved_at_show(qapp, keeper, monkeypatch)
    first = _pushed_at_resize(qtbot, keeper, win, 20)
    # 이벤트를 처리하기 전의 낡은 `pos()` — 네이티브 창은 이미 더 위에 있다
    monkeypatch.setattr(win, "pos", lambda: first)

    def resize(widget: QWidget, *args: int) -> None:
        ORIGINAL_RESIZE(widget, *args)
        widget.windowHandle().setFramePosition(first - QPoint(0, 20))

    keeper.wrap_resize(resize)(win, win.width(), win.height() + 5)
    keeper.before_resize(win, win.size() + QSize(0, 5))
    assert keeper.take_skipped() == {}
    win.hide()


def test_a_pushed_window_the_test_then_moved_is_left_alone(
    qapp: QApplication,
    qtbot: QtBot,
    keeper: WindowOffCursor,
    monkeypatch: pytest.MonkeyPatch,
    pushing: Callable[[bool], None],
) -> None:
    """OS가 민 창을 테스트가 민 자리 그대로 다시 정하면 키울 때 옮기지 않아야 한다 (#699).

    밀린 창 · move(민 자리) · 커서 = 창 오른쪽 100px · 폭 +200 -> 센 것 없음 · placed_by_others 1
    """
    pushing(True)
    win = _moved_at_show(qapp, keeper, monkeypatch)
    spot = _pushed_at_resize(qtbot, keeper, win, 20)
    win.move(spot)
    _grow_over_the_cursor(keeper, win)
    assert keeper.take() == {}
    assert keeper.take_skipped() == {"placed_by_others": 1}
    win.hide()


def test_a_window_placed_while_resizing_is_not_owned(
    qapp: QApplication,
    keeper: WindowOffCursor,
    monkeypatch: pytest.MonkeyPatch,
    pushing: Callable[[bool], None],
) -> None:
    """`resize` 도중 앱이 자리를 정한 창은 OS가 민 창으로 치지 않아야 한다 (#699).

    200×150 창(띄울 때 옮김) · resize 안에서 감싼 move로 20px 위 · 네이티브 창은 20px 더 위 · 커서 = 창 오른쪽 100px · 폭 +200
    -> 센 것 없음 · placed_by_others 1
    """
    pushing(True)
    win = _moved_at_show(qapp, keeper, monkeypatch)

    def resize(widget: QWidget, *args: int) -> None:
        ORIGINAL_RESIZE(widget, *args)
        widget.move(widget.pos() - QPoint(0, 20))
        # 정한 자리와 다르게 네이티브 창이 더 밀린다
        widget.windowHandle().setFramePosition(widget.pos() - QPoint(0, 20))

    _FakeCursor.at = QPoint(-9999, -9999)
    keeper.wrap_resize(resize)(win, win.width(), win.height() + 5)
    QApplication.processEvents()
    _grow_over_the_cursor(keeper, win)
    assert keeper.take() == {}
    assert keeper.take_skipped() == {"placed_by_others": 1}
    win.hide()


def test_a_window_moved_by_the_system_where_it_does_not_push_is_left_alone(
    qapp: QApplication,
    qtbot: QtBot,
    keeper: WindowOffCursor,
    monkeypatch: pytest.MonkeyPatch,
    pushing: Callable[[bool], None],
) -> None:
    """키운 창을 밀지 않는 OS에서는 도우미 자리를 벗어난 창을 자리를 정한 창으로 보아야 한다 (#699).

    밀지 않는 OS · 키우며 20px 위로 옮겨진 창 · 커서 = 창 오른쪽 100px · 폭 +200 -> placed_by_others 1
    """
    pushing(False)
    win = _moved_at_show(qapp, keeper, monkeypatch)
    _pushed_at_resize(qtbot, keeper, win, 20)
    _grow_over_the_cursor(keeper, win)
    assert keeper.take() == {}
    assert keeper.take_skipped() == {"placed_by_others": 1}
    win.hide()


def test_the_pointer_is_over_nothing_in_a_window_with_no_room(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """키우다 자리가 없던 창의 위젯은 포인터 밑 위젯이 아니어야 하고, 필터를 떼면 다시 맞아야 한다 (#699).

    grow_no_room 창의 자식 -> None, 커서를 밖으로 하고 5px 더 키움 -> 그 자식
    """
    win = _no_room_window(qapp, keeper)
    child = QWidget(win)
    under = pointer_outside_filtered(lambda: child)
    assert under() is None
    _FakeCursor.at = QPoint(-9999, -9999)
    _resize(keeper, win, win.width() + 5, win.height())
    assert under() is child
    win.hide()


def test_the_pointer_still_finds_widgets_of_other_windows(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """자리가 없던 창이 있어도 다른 창의 위젯 · 위젯 없음은 그대로여야 한다 (#699).

    grow_no_room 창 하나 · 다른 보이는 창의 자식 -> 그 자식, 띄우지 않은 창 -> 그 창, None -> None
    """
    win = _no_room_window(qapp, keeper)
    other = _window()
    child = QWidget(other)
    ORIGINAL_SHOW(other)
    QApplication.processEvents()
    hidden = _window()
    assert pointer_outside_filtered(lambda: child)() is child
    assert pointer_outside_filtered(lambda: hidden)() is hidden
    assert pointer_outside_filtered(lambda: None)() is None
    other.hide()
    win.hide()


def test_the_gui_fixture_wraps_the_pointer_lookup_exactly_in_native_runs() -> None:
    """gui 공용 픽스처가 앱의 `widget_under_pointer`를 감싼 것은 native 실행일 때와 같아야 한다 (#699).

    offscreen(스위치 없음) -> 원래 함수 그대로, native -> 감싼 함수
    """
    wrapped = view_module.widget_under_pointer.__name__ == "under_pointer_outside_filtered"
    assert wrapped is window_off_cursor_wanted(os.environ)


def _item(title: str) -> ContentItem:
    """목록에 넣을 대기 카드 하나."""
    info = {
        "title": title,
        "category": "",
        "channelName": "채널",
        "createdDate": "2026-10-26 10:00:00",
        "duration": 3600,
    }
    return ContentItem("", info, [[1080, "u1080"]], None, "", "", "video", None)


def _no_room_list(
    qapp: QApplication, keeper: WindowOffCursor
) -> tuple[ContentListView, QWidget, QWidget]:
    """키우다 자리가 없던 카드 두 장짜리 목록 창과 두 카드."""
    view = ContentListView()
    model = ContentListModel()
    view.setModel(model)
    ORIGINAL_RESIZE(view, 500, 300)
    items = [_item(f"제목{number}") for number in range(2)]
    for item in items:
        model.addItem(item)
    _FakeCursor.at = view.screen().availableGeometry().topLeft()
    _show(keeper, view)
    available = view.screen().availableGeometry()
    _FakeCursor.at = available.center()
    _resize(keeper, view, available.width() - CURSOR_GAP, available.height() - CURSOR_GAP)
    assert keeper.take() == {"grow_no_room": 1}, "전제: 자리가 없다"
    return view, view.widgetFor(items[0]), view.widgetFor(items[1])


def test_a_list_with_no_room_does_not_rehover_the_card_under_the_real_cursor(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """키우다 자리가 없던 목록은 다시 맞출 때 실제 커서 밑 카드를 호버로 켜지 않아야 한다 (#699).

    grow_no_room 목록 · 실제 커서 밑 = 카드 0 · 다시 맞춤 -> 감싸면 호버 없음, 감싸지 않으면 카드 0
    """
    view, first, _ = _no_room_list(qapp, keeper)
    monkeypatch.setattr(
        view_module, "widget_under_pointer", pointer_outside_filtered(lambda: first)
    )
    view._rehover()
    assert view.hoverCard() is None
    monkeypatch.setattr(view_module, "widget_under_pointer", lambda: first)
    view._rehover()
    assert view.hoverCard() is first
    view.hide()


def test_the_lookup_a_test_puts_in_itself_wins_in_a_window_with_no_room(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """키우다 자리가 없던 목록에서도 테스트가 갈아 끼운 포인터 밑 카드로 호버가 옮겨야 한다 (#699).

    grow_no_room 목록 · 감싼 뒤 테스트가 카드 1로 갈아 끼움 · 카드 0 호버 · 다시 맞춤 -> 호버 카드 = 카드 1
    """
    view, first, second = _no_room_list(qapp, keeper)
    monkeypatch.setattr(
        view_module, "widget_under_pointer", pointer_outside_filtered(lambda: first)
    )
    monkeypatch.setattr(view_module, "widget_under_pointer", lambda: second)
    enter(first)
    view._rehover()
    assert view.hoverCard() is second
    view.hide()


@pytest.mark.parametrize("why", ["placed_by_others", "window_state", "type"])
def test_growing_windows_that_are_not_looked_at_are_counted_by_reason(
    qapp: QApplication, keeper: WindowOffCursor, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """커지지만 옮기면 안 되는 창은 까닭별로 세고, 센 것을 꺼내면 비어야 한다 (#699).

    200×150 창 · 표의 까닭 하나 · 400×150으로 키움 -> 그 까닭 1, 다시 꺼내면 없음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    if why == "placed_by_others":
        ORIGINAL_MOVE(win, win.pos())
    elif why == "window_state":
        monkeypatch.setattr(win, "windowState", lambda: Qt.WindowState.WindowMaximized)
    else:
        monkeypatch.setattr(win, "windowType", lambda: Qt.WindowType.Tool)
    keeper.before_resize(win, QSize(200 + GROWN_BY, 150))
    assert keeper.take_skipped() == {why: 1}
    assert keeper.take_skipped() == {}
    win.hide()


def test_shrinking_is_not_counted_as_not_looked_at(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """줄어드는 창은 보지 않은 것으로 세지 않아야 한다 (#699).

    테스트가 자리를 정한 200×150 창 · 150×100으로 줄임 -> 센 것 없음
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    ORIGINAL_MOVE(win, win.pos())
    keeper.before_resize(win, QSize(150, 100))
    assert keeper.take_skipped() == {}
    win.hide()


def test_covering_windows_counts_visible_windows_with_the_cursor_in_their_frame(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """커서를 덮은 창 수는 커서를 프레임 안에 담은 보이는 창만큼 늘어야 한다 (#699).

    200×150 창 · 커서 = 창 가운데 -> +1, 프레임 오른쪽 1px 밖 -> +0, 숨김 -> +0
    """
    win = _shown_left_of_the_cursor(qapp, keeper)
    frame = win.frameGeometry()
    inside, outside = frame.center(), QPoint(frame.right() + 1, frame.center().y())
    win.hide()
    # 앞 테스트가 남긴 창이 있을 수 있어 이 창이 숨어 있을 때와의 차이로 잰다
    base = []
    for at in (inside, outside):
        _FakeCursor.at = at
        base.append(covering_windows())
    ORIGINAL_SHOW(win)
    QApplication.processEvents()
    now = []
    for at in (inside, outside):
        _FakeCursor.at = at
        now.append(covering_windows())
    assert [after - before for after, before in zip(now, base, strict=True)] == [1, 0]
    win.hide()


def test_covering_windows_leaves_out_popups(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """툴팁 창은 커서를 담아도 커서를 덮은 창으로 세지 않아야 한다 (#699).

    200×150 툴팁 창 · 커서 = 창 가운데 -> 띄우기 전과 같은 수
    """
    tip = QWidget(None, Qt.WindowType.ToolTip)
    tip.setGeometry(50, 50, 200, 150)
    _FakeCursor.at = tip.geometry().center()
    before = covering_windows()
    ORIGINAL_SHOW(tip)
    QApplication.processEvents()
    assert covering_windows() == before
    tip.hide()


@pytest.mark.parametrize(
    ("native", "count", "expected"),
    [
        ("1", 2, [("window_off_cursor_covering_at_end", 2)]),
        ("1", 0, []),
        ("0", 2, []),
    ],
    ids=["covering", "none", "offscreen"],
)
@pytest.mark.parametrize("fails", [False, True], ids=["passed", "failed"])
def test_the_covering_count_is_recorded_when_the_body_ends_in_native_runs(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    native: str,
    count: int,
    expected: list[tuple[str, int]],
    fails: bool,
) -> None:
    """본문이 끝나면(실패 포함) 커서를 덮은 창 수를 native 실행에서만, 0이 아닐 때만 남겨야 한다 (#699).

    gui conftest의 본문 훅 · 표의 스위치와 창 수 -> 표의 속성. 본문의 반환 · 예외는 그대로 나온다
    """
    manager = request.config.pluginmanager
    path = Path(__file__).with_name("conftest.py")
    plugin = next(
        found for found in manager.get_plugins() if getattr(found, "__file__", None) == str(path)
    )
    monkeypatch.setenv(NATIVE_SWITCH, native)
    monkeypatch.setattr(plugin, "covering_windows", lambda: count)
    item = SimpleNamespace(user_properties=[])
    hook = plugin.pytest_runtest_call(item)
    next(hook)
    if fails:
        with pytest.raises(ZeroDivisionError):
            hook.throw(ZeroDivisionError())
    else:
        with pytest.raises(StopIteration) as stopped:
            hook.send("결과")
        assert stopped.value.value == "결과"
    assert item.user_properties == expected
