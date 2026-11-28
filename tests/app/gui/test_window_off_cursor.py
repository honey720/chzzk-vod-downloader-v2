"""native 실행에서 테스트 창을 실제 커서 밖으로 옮기는 도우미 테스트 (#667)."""

import os
from collections.abc import Iterator

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication, QWidget

from tests.app.gui import window_off_cursor
from tests.app.gui.window_off_cursor import (
    CURSOR_GAP,
    WindowOffCursor,
    covers,
    installed_on,
    spot_off_cursor,
    window_off_cursor_wanted,
)
from tests.qt_platform import NATIVE_SWITCH

AVAILABLE = QRect(0, 0, 1600, 900)  # 순수 함수 테스트의 작업 영역(가상 값)
SIZE = (500, 400)  # 순수 함수 테스트의 창 크기(px)


def _frame_at(x: int, y: int) -> QRect:
    return QRect(QPoint(x, y), QRect(0, 0, *SIZE).size())


# 창 왼쪽 위, 커서 -> 고른 왼쪽 위. 위아래로 비키면 248 · 249px를 움직이므로 옆이 그보다 가까운 경우를 고른다
SPOTS = [
    # 커서가 창 왼쪽 가까이: 오른쪽(600 + 49 — 99px 움직임)이 왼쪽(600 - 48 - 500)보다 가깝다
    ((550, 250), (600, 450), (649, 250)),
    # 커서가 창 오른쪽 가까이: 왼쪽(1000 - 48 - 500 — 98px 움직임)이 가깝다
    ((550, 250), (1000, 450), (452, 250)),
    # 왼쪽 끝 창: 왼쪽엔 자리가 없어 오른쪽으로(149px 움직임)
    ((0, 250), (100, 450), (149, 250)),
    # 오른쪽 끝 창: 오른쪽엔 자리가 없어 왼쪽으로(148px 움직임)
    ((1100, 250), (1500, 450), (952, 250)),
]


@pytest.mark.parametrize(("top_left", "cursor", "expected"), SPOTS)
def test_spot_is_the_nearest_side_that_fits(
    top_left: tuple[int, int], cursor: tuple[int, int], expected: tuple[int, int]
) -> None:
    """커서를 덮는 창의 새 자리는 들어가는 방향 가운데 가장 덜 움직이는 자리여야 한다.

    작업 영역 AVAILABLE, 창 SIZE -> 표의 고른 왼쪽 위
    """
    spot = spot_off_cursor(_frame_at(*top_left), QPoint(*cursor), AVAILABLE)
    assert spot == QPoint(*expected)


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


def test_spot_moves_vertically_when_no_side_fits() -> None:
    """양옆에 자리가 없고 위아래에 있으면 위아래로 비켜야 한다.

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
def test_filter_is_wanted_only_in_native_runs(environ: dict[str, str], expected: bool) -> None:
    """필터는 `CVDV2_TEST_NATIVE=1`일 때만 걸어야 한다.

    표의 환경 변수 -> 표의 결과
    """
    assert window_off_cursor_wanted(environ) is expected


def test_the_gui_fixture_installs_the_filter_exactly_in_native_runs(qapp: QApplication) -> None:
    """gui 공용 픽스처가 앱에 필터를 건 것은 native 실행일 때와 같아야 한다.

    offscreen(스위치 없음) -> 필터 없음, native -> 필터 있음
    """
    assert (installed_on(qapp) is not None) is window_off_cursor_wanted(os.environ)


class _FakeCursor:
    """`QCursor.pos()`만 흉내 낸다 — 실제 커서를 읽지도 옮기지도 않는다."""

    at = QPoint()

    @classmethod
    def pos(cls) -> QPoint:
        """흉내 낸 커서 자리."""
        return cls.at


@pytest.fixture
def keeper(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[WindowOffCursor]:
    """테스트 동안만 앱에 건 필터 — 커서 자리는 `_FakeCursor.at`."""
    monkeypatch.setattr(window_off_cursor, "QCursor", _FakeCursor)
    keeper = WindowOffCursor()
    qapp.installEventFilter(keeper)
    yield keeper
    qapp.removeEventFilter(keeper)


def _window(size: tuple[int, int] = (300, 200)) -> QWidget:
    top = QWidget()
    top.resize(*size)
    return top


def _cursor_over(window: QWidget) -> QPoint:
    """첫 표시 전 창 자리의 가운데에 흉내 커서를 둔다."""
    _FakeCursor.at = window.frameGeometry().center()
    return _FakeCursor.at


def test_a_window_over_the_cursor_is_moved_off_it(keeper: WindowOffCursor) -> None:
    """처음 보이는 창이 커서를 덮으면 크기는 그대로 커서를 덮지 않는 자리로 옮겨져야 한다.

    300×200 창 · 커서 = 창 가운데 -> 보인 뒤 프레임이 커서를 덮지 않음 · 크기 300×200 · moved 1
    """
    win = _window()
    cursor = _cursor_over(win)
    win.show()
    QApplication.processEvents()
    assert win.isVisible()
    assert not covers(win.frameGeometry(), cursor)
    assert win.size().toTuple() == (300, 200)
    assert keeper.take() == {"moved": 1}
    win.hide()


def test_a_window_away_from_the_cursor_stays(keeper: WindowOffCursor) -> None:
    """처음 보이는 창이 커서를 덮지 않으면 그 자리에 있어야 한다.

    커서 = 창 프레임에서 `CURSOR_GAP` + 10px 왼쪽 -> 표시 전 자리 그대로 · 센 것 없음
    """
    win = _window()
    before = win.pos()
    _FakeCursor.at = QPoint(win.frameGeometry().left() - CURSOR_GAP - 10, before.y())
    win.show()
    QApplication.processEvents()
    assert win.pos() == before
    assert keeper.take() == {}
    win.hide()


def test_a_window_placed_by_the_test_is_left_alone(keeper: WindowOffCursor) -> None:
    """테스트가 `move()`로 자리를 정한 창은 커서를 덮어도 옮기지 않아야 한다.

    move(120, 90) · 커서 = 창 가운데 -> 보인 뒤 pos() == (120, 90) · 센 것 없음
    """
    win = _window()
    win.move(120, 90)
    _cursor_over(win)
    win.show()
    QApplication.processEvents()
    assert win.pos().toTuple() == (120, 90)
    assert keeper.take() == {}
    win.hide()


def test_a_window_is_placed_only_on_its_first_show(keeper: WindowOffCursor) -> None:
    """한 번 옮긴 창을 숨겼다 다시 보이면 다시 옮기지 않아야 한다.

    첫 표시(옮김) · 숨김 · 커서를 새 자리 가운데로 · 다시 표시 -> 자리 그대로 · moved 1
    """
    win = _window()
    _cursor_over(win)
    win.show()
    QApplication.processEvents()
    win.hide()
    placed = win.pos()
    _FakeCursor.at = win.frameGeometry().center()
    win.show()
    QApplication.processEvents()
    assert win.pos() == placed
    assert keeper.take() == {"moved": 1}
    win.hide()


def test_a_popup_is_left_alone(keeper: WindowOffCursor) -> None:
    """팝업 창은 커서를 덮어도 옮기지 않아야 한다.

    Qt.Popup 창 · 커서 = 창 가운데 -> 보인 뒤에도 프레임이 커서를 덮음 · 센 것 없음
    """
    win = _window()
    win.setWindowFlag(Qt.WindowType.Popup)
    cursor = _cursor_over(win)
    win.show()
    QApplication.processEvents()
    assert win.isVisible()
    assert covers(win.frameGeometry(), cursor)
    assert keeper.take() == {}
    win.hide()


def test_a_window_with_no_room_is_counted_and_left_alone(
    qapp: QApplication, keeper: WindowOffCursor
) -> None:
    """작업 영역이 좁아 비킬 자리가 없으면 옮기지 않고 no_room으로 세어야 한다.

    창 = 작업 영역에서 `CURSOR_GAP`씩 뺀 크기 · 커서 = 창 가운데 -> 자리 그대로 · no_room 1
    """
    available = qapp.primaryScreen().availableGeometry()
    win = _window((available.width() - CURSOR_GAP, available.height() - CURSOR_GAP))
    before = win.pos()
    _cursor_over(win)
    win.show()
    QApplication.processEvents()
    assert win.pos() == before
    assert keeper.take() == {"no_room": 1}
    win.hide()
