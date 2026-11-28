"""native 실행에서 테스트 창을 실제 커서 밖으로 옮기는 도우미 테스트 (#667)."""

import os


import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QDialog, QVBoxLayout, QWidget

from tests.app.gui import window_off_cursor
from tests.app.gui.window_off_cursor import (
    CURSOR_GAP,
    WindowOffCursor,
    covers,
    expected_frame,
    spot_off_cursor,
    window_off_cursor_wanted,
)
from tests.qt_platform import NATIVE_SWITCH

# 감싸기 전 `QWidget.show` — native 실행에서 공용 픽스처가 테스트마다 감싸기 전, 모듈을 읽을 때 잡아 둔다.
# 테스트의 도우미는 이것을 감싸야 공용 픽스처의 감싸기와 겹치지 않는다
ORIGINAL_SHOW = QWidget.show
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


def _screen_centre(qapp: QApplication) -> QPoint:
    return qapp.primaryScreen().availableGeometry().center()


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
    _FakeCursor.at = _screen_centre(qapp)
    win = _show(keeper, _window())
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
    _FakeCursor.at = _screen_centre(qapp)
    win = _show(keeper, _window())
    win.resize(400, 300)
    QApplication.processEvents()
    assert win.size().toTuple() == (400, 300)
    assert not covers(win.frameGeometry(), _FakeCursor.at)
    win.hide()


def test_a_window_away_from_the_cursor_stays(qapp: QApplication, keeper: WindowOffCursor) -> None:
    """놓일 자리가 커서를 덮지 않는 창은 옮기지 않아야 한다.

    300×200 창 · 커서 = 작업 영역 왼쪽 위 귀퉁이 -> 커서를 한 번 읽음 · 센 것 없음
    """
    _FakeCursor.at = qapp.primaryScreen().availableGeometry().topLeft()
    win = _show(keeper, _window())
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
    _FakeCursor.at = _screen_centre(qapp)
    win = _show(keeper, _window())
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
    _FakeCursor.at = _screen_centre(qapp)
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
    available = qapp.primaryScreen().availableGeometry()
    win = _window((available.width() - CURSOR_GAP, available.height() - CURSOR_GAP))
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
