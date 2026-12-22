"""휠 스크롤 공용 부품 — 설정 창 탭 쪽 · 구간 창 목록 · 카드 목록의 애니메이션 끔 (#711).

실제 배선을 탄다: 휠은 창 경로(`QTest.wheelEvent`)로 보내고, 초점은 Tab 사유로 준다. 기대값은 이 파일의 숫자와
위젯 기하로 낸다 — 제품의 거리 함수를 부르지 않는다.
"""

# ruff: noqa: F811 — 가져온 픽스처를 이름으로 받는다

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea, QScrollBar, QWidget

import app.viewmodels.card_display as card_display
import app.widgets.step_scroll as step_scroll
from app.views.settings_dialog import SettingDialog
from app.views.main_window import VodDownloader
from app.views.section_dialog import SectionEditDialog
from tests.app.gui.test_section_dialog_c5 import _editor, _keep_windows  # noqa: F401
from tests.app.gui.test_section_editor import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    _apply_production_qss,
    _destroy_windows,
    _make_item,
    _no_network,
    basis,
    open_window,
)
from tests.app.gui.test_setting_page_scroll import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    FAVORITES,
    Opener,
    _fully_shown,
    _no_high_contrast,
    _shrink,
    _show,
    language,
    opened,
    styled,
)
from tests.app.gui.window_resize import resize_synced

# 모든 설정 창 테스트가 대화상자를 활성으로 만든다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

NOTCH = 120  # 휠 한 칸의 angleDelta(1/8도 단위 — Qt 문서)
OPTION_ROW = 48  # 설정 창 옵션 한 행(px) — 위아래 여백 8 + 컨트롤 32 + 8
CARD_CELL = 81  # 카드 목록 한 칸(px) — 행 80 + 구분선 1
ANIMATION_MS = 120  # 애니메이션을 재는 테스트의 굴리기 시간(ms)
LONG_ANIMATION_MS = 5000  # 굴리는 중에 다른 일을 끼워 넣는 테스트의 굴리기 시간(ms)
SETTLE_MS = 2000  # 애니메이션이 끝나기를 기다리는 한도(ms)
SECTION_ROWS = 12  # 구간 창을 굴릴 수 있게 채우는 행 수


def _pump() -> None:
    for _ in range(3):
        QApplication.processEvents()


@pytest.fixture
def animation_ms(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """휠 애니메이션 시간을 정하는 함수 — 0이면 바로 옮긴다."""

    def set_ms(ms: int) -> None:
        monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", ms)

    return set_ms


@pytest.fixture
def animations_off() -> Iterator[None]:
    """설정 「부드러운 애니메이션」 끔으로 둔다 — 끝나면 다음 읽기가 설정을 다시 읽게 비운다."""
    card_display.use(card_display.CardDisplay(animations=False))
    yield
    card_display.use(None)


def _wheel(window: QWidget, widget: QWidget, at: QPoint, angle: int, pixels: int = 0) -> None:
    """widget의 at 자리에 창 경로로 휠을 보낸다 — angle은 angleDelta, pixels는 pixelDelta(음수는 아래로)."""
    pos = QPointF(widget.mapTo(window, at))
    QTest.wheelEvent(window.windowHandle(), pos, QPoint(0, angle), QPoint(0, pixels))
    _pump()


class _WheelArrival(QObject):
    """스크롤바에 휠 이벤트가 닿은 때의 스크롤 값을 모은다.

    휠을 보내기 전에 읽은 값은 기준이 되지 못한다 — `QTest.wheelEvent`가 이벤트를 넘기는 동안 때가 지난
    애니메이션 tick이 먼저 처리되어 값이 움직일 수 있다(#740). 이벤트 필터는 나중에 건 것이 먼저 불리므로
    (Qt 문서) 제품의 휠 필터보다 먼저 이 값을 본다.
    """

    def __init__(self, bar: QScrollBar) -> None:
        super().__init__(bar)
        self._bar = bar
        self.values: list[int] = []  # 휠이 닿을 때마다 그때의 스크롤 값
        bar.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """휠이면 그때의 값을 적고, 이벤트는 그대로 넘긴다."""
        if obj is self._bar and event.type() == QEvent.Type.Wheel:
            self.values.append(self._bar.value())
        return False


def _page(dialog: SettingDialog, key: str) -> QScrollArea:
    return dialog.pageScroll[key]


def _page_bar(dialog: SettingDialog, key: str) -> QScrollBar:
    return _page(dialog, key).verticalScrollBar()


def _page_wheel(dialog: SettingDialog, key: str, angle: int, pixels: int = 0) -> None:
    """탭 쪽 뷰포트 왼쪽 여백(x=4 · 가운데 높이)에 휠을 보낸다 — 행 컨트롤 밖이다."""
    viewport = _page(dialog, key).viewport()
    _wheel(dialog, viewport, QPoint(4, viewport.height() // 2), angle, pixels)


def _tall_download_page(opened: Opener) -> SettingDialog:
    """즐겨찾기 10개 · 최소 크기 · 다운로드 탭 — 옵션 세 행 넘게 굴릴 수 있다."""
    dialog = opened(favorites=FAVORITES)
    _shrink(dialog)
    _show(dialog, "download")
    assert _page_bar(dialog, "download").maximum() > 3 * OPTION_ROW, "전제 — 세 행 넘게 굴린다"
    return dialog


# ================================================================ 설정 창 탭 쪽


def test_one_notch_on_a_settings_page_moves_one_option_row(
    opened: Opener, animation_ms: Callable[[int], None]
) -> None:
    """설정 창 탭 쪽의 휠 한 칸은 옵션 한 행(48)만큼 움직여야 한다 — 한 이벤트에 두 칸이면 두 행.

    애니메이션 0 · 다운로드 탭 · 아래로 1칸 -> 48, 아래로 2칸(angleDelta −240 한 번) -> 144
    """
    animation_ms(0)
    dialog = _tall_download_page(opened)
    bar = _page_bar(dialog, "download")
    _page_wheel(dialog, "download", -NOTCH)
    assert bar.value() == OPTION_ROW
    _page_wheel(dialog, "download", -2 * NOTCH)
    assert bar.value() == 3 * OPTION_ROW


def test_a_settings_page_wheel_slides_to_the_next_row_when_animations_are_on(
    opened: Opener, animation_ms: Callable[[int], None], qtbot: QtBot
) -> None:
    """애니메이션을 켜면 설정 창 탭 쪽의 휠 한 칸은 미끄러져 가서 48에 멈춰야 한다.

    애니메이션 120ms · 아래로 1칸 -> 굴리는 중 · 값 48 미만, 끝나면 48
    """
    animation_ms(ANIMATION_MS)
    dialog = _tall_download_page(opened)
    page = _page(dialog, "download")
    bar = page.verticalScrollBar()
    _page_wheel(dialog, "download", -NOTCH)
    assert page.scroller.isAnimating()
    assert bar.value() < OPTION_ROW
    qtbot.waitUntil(lambda: not page.scroller.isAnimating(), timeout=SETTLE_MS)
    assert bar.value() == OPTION_ROW


def test_a_settings_page_wheel_moves_at_once_when_the_animation_setting_is_off(
    opened: Opener, animation_ms: Callable[[int], None], animations_off: None
) -> None:
    """설정 「부드러운 애니메이션」이 꺼져 있으면 설정 창 탭 쪽의 휠 한 칸은 바로 48에 가야 한다.

    애니메이션 120ms · 애니메이션 설정 끔 · 아래로 1칸 -> 굴리지 않음 · 값 48
    """
    animation_ms(ANIMATION_MS)
    dialog = _tall_download_page(opened)
    page = _page(dialog, "download")
    _page_wheel(dialog, "download", -NOTCH)
    assert not page.scroller.isAnimating()
    assert page.verticalScrollBar().value() == OPTION_ROW


def test_a_settings_page_follows_touchpad_pixels_at_once(
    opened: Opener, animation_ms: Callable[[int], None]
) -> None:
    """pixelDelta가 있는 휠(터치패드)은 설정 창 탭 쪽을 그 픽셀만큼 바로 움직여야 한다.

    애니메이션 120ms · pixelDelta −7(angleDelta −21) -> 굴리지 않음 · 값 7, 이어 pixelDelta −5 -> 12
    """
    animation_ms(ANIMATION_MS)
    dialog = _tall_download_page(opened)
    page = _page(dialog, "download")
    bar = page.verticalScrollBar()
    _page_wheel(dialog, "download", -21, pixels=-7)
    assert not page.scroller.isAnimating()
    assert bar.value() == 7
    _page_wheel(dialog, "download", -15, pixels=-5)
    assert bar.value() == 12


def test_touchpad_pixels_during_a_slide_to_the_end_stop_the_slide_and_move_from_there(
    opened: Opener, animation_ms: Callable[[int], None], qtbot: QtBot
) -> None:
    """맨 끝으로 굴러가는 중에 아래로 온 pixelDelta는 굴리기를 멈추고 지금 자리에서 움직여야 한다.

    애니메이션 5000ms · 다운로드 탭 · 아래로 50칸 -> 목표 맨 끝 · 굴리는 중, pixelDelta −7 -> 굴리지 않음 ·
    값 = 휠이 스크롤바에 닿은 때의 값 + 7 · 그 뒤 값 그대로 (#740)
    """
    animation_ms(LONG_ANIMATION_MS)
    dialog = _tall_download_page(opened)
    page = _page(dialog, "download")
    bar = page.verticalScrollBar()
    _page_wheel(dialog, "download", -50 * NOTCH)
    qtbot.waitUntil(lambda: bar.value() > 0, timeout=SETTLE_MS)
    assert page.scroller.isAnimating() and page.scroller.target() == bar.maximum(), "전제"
    arrival = _WheelArrival(bar)
    _page_wheel(dialog, "download", -21, pixels=-7)
    assert len(arrival.values) == 1, "전제 — 휠 하나가 스크롤바에 닿았다"
    before = arrival.values[0]
    assert not page.scroller.isAnimating()
    assert bar.value() == before + 7
    qtbot.wait(ANIMATION_MS)
    assert bar.value() == before + 7


def test_a_notch_past_the_end_target_keeps_the_slide_to_the_end(
    opened: Opener, animation_ms: Callable[[int], None], qtbot: QtBot
) -> None:
    """맨 끝으로 굴러가는 중에 아래로 한 칸 더 오면 굴리기와 목표가 그대로여야 한다(#725 리뷰).

    애니메이션 5000ms · 다운로드 탭 · 아래로 50칸 -> 목표 맨 끝 · 값 < 맨 끝, 아래로 1칸 -> 굴리는 중 ·
    목표 맨 끝
    """
    animation_ms(LONG_ANIMATION_MS)
    dialog = _tall_download_page(opened)
    page = _page(dialog, "download")
    bar = page.verticalScrollBar()
    _page_wheel(dialog, "download", -50 * NOTCH)
    qtbot.waitUntil(lambda: bar.value() > 0, timeout=SETTLE_MS)
    assert page.scroller.isAnimating() and page.scroller.target() == bar.maximum(), "전제"
    assert bar.value() < bar.maximum(), "전제 — 지금 자리는 아직 맨 끝이 아니다"
    _page_wheel(dialog, "download", -NOTCH)
    assert page.scroller.isAnimating()
    assert page.scroller.target() == bar.maximum()


def test_a_high_resolution_wheel_moves_its_share_of_an_option_row(
    opened: Opener, animation_ms: Callable[[int], None]
) -> None:
    """한 칸보다 작은 angleDelta는 설정 창 탭 쪽을 그 비율만큼 움직여야 한다.

    애니메이션 0 · angleDelta −30(한 칸의 1/4) -> 12, 이어 −90 -> 48
    """
    animation_ms(0)
    dialog = _tall_download_page(opened)
    bar = _page_bar(dialog, "download")
    _page_wheel(dialog, "download", -30)
    assert bar.value() == 12
    _page_wheel(dialog, "download", -90)
    assert bar.value() == OPTION_ROW


def test_a_settings_page_wheel_stops_at_both_ends(
    opened: Opener, animation_ms: Callable[[int], None]
) -> None:
    """설정 창 탭 쪽은 휠로 맨 끝 · 맨 위를 넘지 않아야 한다.

    애니메이션 0 · 아래로 1칸씩 50번 -> 값 = 맨 끝, 한 칸 더 -> 그대로, 위로 1칸씩 50번 -> 0
    """
    animation_ms(0)
    dialog = _tall_download_page(opened)
    bar = _page_bar(dialog, "download")
    for _ in range(50):
        _page_wheel(dialog, "download", -NOTCH)
    end = bar.maximum()
    assert bar.value() == end
    _page_wheel(dialog, "download", -NOTCH)
    assert bar.value() == end
    for _ in range(50):
        _page_wheel(dialog, "download", NOTCH)
    assert bar.value() == 0


def test_a_settings_page_keeps_the_qt_single_step(opened: Opener) -> None:
    """설정 창 탭 쪽 스크롤바의 한 걸음(singleStep)은 Qt 스크롤 영역 기본값 그대로여야 한다.

    다운로드 탭 -> singleStep = 새 QScrollArea의 세로 스크롤바 singleStep
    """
    dialog = _tall_download_page(opened)
    plain = QScrollArea()
    try:
        expected = plain.verticalScrollBar().singleStep()
    finally:
        plain.deleteLater()
    assert _page_bar(dialog, "download").singleStep() == expected


def test_tab_focus_during_a_wheel_slide_stops_the_slide_and_shows_the_control(
    opened: Opener, animation_ms: Callable[[int], None], qtbot: QtBot
) -> None:
    """휠로 굴리는 중에 Tab 사유로 초점이 오면 굴리기가 멈추고 그 컨트롤이 보인 채로 있어야 한다.

    애니메이션 5000ms · 일반 탭 · 최소 크기 · 아래로 10칸 -> 언어 칸이 가려진 굴리는 중, 언어 칸에 Tab 초점 -> 굴리지 않음 ·
    언어 칸이 뷰포트 안 · 그 뒤 값 그대로
    """
    animation_ms(LONG_ANIMATION_MS)
    dialog = opened()
    _shrink(dialog)
    _show(dialog, "general")
    page = _page(dialog, "general")
    bar = page.verticalScrollBar()
    _page_wheel(dialog, "general", -10 * NOTCH)
    # 언어 칸이 가려질 때까지 기다린다 — 굴리기가 그 자리를 지나는 중이다
    qtbot.waitUntil(
        lambda: not _fully_shown(dialog, "general", dialog.language), timeout=LONG_ANIMATION_MS
    )
    assert page.scroller.isAnimating(), "전제 — 굴리는 중"
    dialog.language.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(dialog.language.hasFocus, timeout=SETTLE_MS)
    _pump()
    assert not page.scroller.isAnimating()
    assert _fully_shown(dialog, "general", dialog.language)
    shown_at = bar.value()
    qtbot.wait(ANIMATION_MS)
    assert bar.value() == shown_at


# ================================================================ 구간 창 목록


def test_one_notch_in_the_section_list_moves_one_section_row(
    qtbot: QtBot,
    tmp_path: Path,
    basis: type,
    animation_ms: Callable[[int], None],
) -> None:
    """구간 창 목록의 휠 한 칸은 구간 한 줄(행 사이 간격 = 다음 행 윗선 − 행 윗선)만큼 움직여야 한다.

    애니메이션 0 · 행 12 · 아래로 1칸 -> 한 줄, 아래로 1칸 더 -> 두 줄
    """
    animation_ms(0)
    dialog: SectionEditDialog = _editor(qtbot, tmp_path, basis, [])
    while len(dialog._rows) < SECTION_ROWS:
        dialog.addButton.click()
        _pump()
    area = dialog.scrollArea
    bar = area.verticalScrollBar()
    pitch = dialog._rows[1].y() - dialog._rows[0].y()
    assert pitch > 0 and bar.maximum() > 2 * pitch, "전제 — 두 줄 넘게 굴린다"
    bar.setValue(0)
    _pump()
    viewport = area.viewport()
    _wheel(dialog, viewport, QPoint(2, viewport.height() // 2), -NOTCH)
    assert bar.value() == pitch
    _wheel(dialog, viewport, QPoint(2, viewport.height() // 2), -NOTCH)
    assert bar.value() == 2 * pitch


def test_tab_from_a_hidden_row_during_a_wheel_slide_stops_the_slide_and_shows_the_next_field(
    qtbot: QtBot,
    tmp_path: Path,
    basis: type,
    animation_ms: Callable[[int], None],
) -> None:
    """구간 목록을 휠로 굴리는 중에 가려진 첫 행에서 Tab을 누르면 굴리기가 멈추고 다음 칸이 보여야 한다(#725 리뷰).

    애니메이션 5000ms · 행 12 · 첫 행 시작 칸 초점 · 아래로 6칸 -> 첫 행이 가려진 굴리는 중, Tab -> 굴리지 않음 ·
    초점 칸이 뷰포트 안 · 그 뒤 값 그대로
    """
    animation_ms(LONG_ANIMATION_MS)
    dialog: SectionEditDialog = _editor(qtbot, tmp_path, basis, [])
    while len(dialog._rows) < SECTION_ROWS:
        dialog.addButton.click()
        _pump()
    area = dialog.scrollArea
    bar = area.verticalScrollBar()
    viewport = area.viewport()
    first = dialog._rows[0].startEdit.clockEdit
    bar.setValue(0)
    first.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(first.hasFocus, timeout=SETTLE_MS)
    _wheel(dialog, viewport, QPoint(2, viewport.height() // 2), -6 * NOTCH)
    bottom = first.mapTo(dialog._rowContainer, QPoint(0, first.height())).y()
    qtbot.waitUntil(lambda: bar.value() >= bottom, timeout=LONG_ANIMATION_MS)
    assert dialog.rowScroller.isAnimating(), "전제 — 굴리는 중"
    QTest.keyClick(first, Qt.Key.Key_Tab)
    _pump()
    focused = QApplication.focusWidget()
    assert (
        focused is not None and focused is not first and dialog._rowContainer.isAncestorOf(focused)
    )
    assert not dialog.rowScroller.isAnimating()
    top = focused.mapTo(dialog._rowContainer, QPoint(0, 0)).y()
    assert bar.value() <= top and top + focused.height() <= bar.value() + viewport.height()
    shown_at = bar.value()
    qtbot.wait(ANIMATION_MS)
    assert bar.value() == shown_at


# ================================================================ 카드 목록


def test_card_list_wheel_moves_at_once_when_the_animation_setting_is_off(
    tmp_path: Path, animation_ms: Callable[[int], None], animations_off: None
) -> None:
    """설정 「부드러운 애니메이션」이 꺼져 있으면 카드 목록의 휠 한 칸은 바로 카드 한 칸(81)에 가야 한다.

    애니메이션 120ms · 애니메이션 설정 끔 · 카드 30 · 아래로 1칸 -> 굴리지 않음 · 값 81
    """
    animation_ms(ANIMATION_MS)
    items = [_make_item(str(tmp_path), title=f"카드 {n:02d}") for n in range(30)]
    win: VodDownloader = open_window(tmp_path, *items)
    viewport = win.listView.viewport()
    _wheel(win, viewport, QPoint(4, 10), -NOTCH)
    assert not win.listView.isAnimating()
    assert win.listView.verticalScrollBar().value() == CARD_CELL


# ================================================================ 카드 목록 터치패드 (#770)

PHASE = Qt.ScrollPhase
TOUCH_SETTLE_MS = 3000  # 터치패드 제스처 끝의 칸 맞추기를 기다리는 한도(ms)


def _card_list(tmp_path: Path) -> VodDownloader:
    """카드 30장 창 — 카드 목록을 여러 칸 굴릴 수 있다."""
    items = [_make_item(str(tmp_path), title=f"카드 {n:02d}") for n in range(30)]
    win: VodDownloader = open_window(tmp_path, *items)
    assert win.listView.verticalScrollBar().maximum() > 3 * CARD_CELL, "전제 — 세 칸 넘게 굴린다"
    return win


def _touch(
    win: VodDownloader,
    phase: Qt.ScrollPhase,
    pixels: int,
    angle: int | None = None,
    on_bar: bool = False,
) -> None:
    """카드 목록 뷰포트 왼쪽 여백(x=4 · y=10)에 창 경로로 터치패드 휠을 보낸다 — 음수는 아래로.

    pixelDelta는 pixels, angleDelta는 angle(없으면 pixels의 두 배 — 맥 트랙패드가 함께 보내는 값의 꼴)이다.
    on_bar면 뷰포트 대신 겹친 스크롤바 위(가운데 x · y=30)에 보낸다.
    """
    if on_bar:
        overlay = win.listView.overlayScrollBar()
        pos = QPointF(overlay.mapTo(win, QPoint(overlay.width() // 2, 30)))
        assert win.childAt(pos.toPoint()) is overlay, "전제 — 그 자리는 겹친 스크롤바다"
    else:
        pos = QPointF(win.listView.viewport().mapTo(win, QPoint(4, 10)))
    QTest.wheelEvent(
        win.windowHandle(),
        pos,
        QPoint(0, pixels * 2 if angle is None else angle),
        QPoint(0, pixels),
        Qt.KeyboardModifier.NoModifier,
        phase,
    )
    _pump()


def test_card_list_touchpad_updates_follow_the_finger_one_to_one(tmp_path: Path) -> None:
    """카드 목록에 터치패드 Update가 오면 스크롤 위치가 손가락 누계와 같아야 한다.

    카드 30 · Begin → Update −6px × 20
    -> Update마다 스크롤 값 = 6, 12, …, 120
    """
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    moved = []
    for _ in range(20):
        _touch(win, PHASE.ScrollUpdate, -6)
        moved.append(bar.value())
    assert moved == [6 * n for n in range(1, 21)]


def test_card_list_touchpad_momentum_end_settles_on_the_nearest_cell_boundary(
    tmp_path: Path, qtbot: QtBot, animation_ms: Callable[[int], None]
) -> None:
    """카드 목록의 터치패드 제스처가 관성 End로 끝나면 가까운 칸 경계에 서야 한다.

    애니메이션 120ms · Begin → Update −10px × 10 → End → Momentum −10px × 3 → End
    -> 끝나기 전 130 · 끝난 뒤 162(81 × 2 — 130에서 162가 81보다 가깝다)
    """
    animation_ms(ANIMATION_MS)
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    for _ in range(10):
        _touch(win, PHASE.ScrollUpdate, -10)
    _touch(win, PHASE.ScrollEnd, 0)
    for _ in range(3):
        _touch(win, PHASE.ScrollMomentum, -10)
    assert bar.value() == 130
    _touch(win, PHASE.ScrollEnd, 0)
    qtbot.waitUntil(lambda: bar.value() == 2 * CARD_CELL, timeout=TOUCH_SETTLE_MS)
    qtbot.waitUntil(lambda: not win.listView.isAnimating(), timeout=SETTLE_MS)
    assert bar.value() == 2 * CARD_CELL


def test_card_list_touchpad_without_end_settles_on_the_nearest_cell_boundary(
    tmp_path: Path, qtbot: QtBot
) -> None:
    """카드 목록의 터치패드 입력이 End 없이 끊기면 가까운 칸 경계에 서야 한다.

    Begin → Update −10px × 5(End 없음)
    -> 끊긴 때 50 · 그 뒤 81(50에서 81이 0보다 가깝다)
    """
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    for _ in range(5):
        _touch(win, PHASE.ScrollUpdate, -10)
    assert bar.value() == 50
    qtbot.waitUntil(lambda: bar.value() == CARD_CELL, timeout=TOUCH_SETTLE_MS)


def test_card_list_range_change_during_a_touchpad_gesture_waits_for_the_end(
    tmp_path: Path, qtbot: QtBot
) -> None:
    """카드 목록의 터치패드 제스처 중에 스크롤 범위가 바뀌면 끝날 때까지 칸 경계로 옮기지 않아야 한다.

    Begin → Update −10px × 3 → 창 높이 −10 → End
    -> 범위가 바뀐 직후 30 · 끝난 뒤 0(30에서 0이 81보다 가깝다)
    """
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    for _ in range(3):
        _touch(win, PHASE.ScrollUpdate, -10)
    maximum = bar.maximum()
    resize_synced(win, win.width(), win.height() - 10)
    _pump()
    assert bar.maximum() != maximum, "전제 — 스크롤 범위가 바뀌었다"
    assert bar.value() == 30
    _touch(win, PHASE.ScrollEnd, 0)
    qtbot.waitUntil(lambda: bar.value() == 0, timeout=TOUCH_SETTLE_MS)


def test_card_list_range_growth_at_the_end_during_a_touchpad_gesture_keeps_the_new_end(
    tmp_path: Path,
) -> None:
    """카드 목록이 터치패드 제스처로 맨 끝에 있을 때 스크롤 범위가 늘면 새 맨 끝에 있어야 한다.

    Begin → Update로 맨 끝까지 → 창 높이 −10(범위가 10 늚)
    -> 스크롤 값 = 새 최댓값
    """
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    _touch(win, PHASE.ScrollUpdate, -bar.maximum())
    assert bar.value() == bar.maximum(), "전제 — 맨 끝에 있다"
    maximum = bar.maximum()
    resize_synced(win, win.width(), win.height() - 10)
    _pump()
    assert bar.maximum() > maximum, "전제 — 스크롤 범위가 늘었다"
    assert bar.value() == bar.maximum()


def test_card_list_touchpad_angle_without_pixels_carries_the_remainder(tmp_path: Path) -> None:
    """카드 목록에 pixelDelta 없는 터치패드 입력이 오면 angleDelta 합 한 칸이 카드 한 칸이어야 한다.

    Begin → Update angleDelta −30 × 4(pixelDelta 0)
    -> 스크롤 값 20, 40, 60, 81(30 × 81 / 120 = 20.25 — 나머지를 이어 더한다)
    """
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    moved = []
    for _ in range(4):
        _touch(win, PHASE.ScrollUpdate, 0, angle=-NOTCH // 4)
        moved.append(bar.value())
    assert moved == [20, 40, 60, CARD_CELL]


def test_card_list_touchpad_begin_right_after_an_end_drops_the_last_gesture_remainder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """카드 목록에 End 뒤 칸 맞추기 전에 새 Begin이 오면 앞 제스처의 각도 나머지를 이어 더하지 않아야 한다.

    End 대기 10초 · Begin → Update angleDelta −1 → End → Begin → Update angleDelta −1(pixelDelta 0)
    -> 스크롤 값 0(나머지를 이으면 1 × 81 × 2 / 120 = 1.35 → 1)
    """
    monkeypatch.setattr(
        step_scroll, "TOUCH_END_MS", 10_000
    )  # 두 제스처 사이에 칸 맞추기가 돌지 않게
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    _touch(win, PHASE.ScrollUpdate, 0, angle=-1)
    _touch(win, PHASE.ScrollEnd, 0)
    _touch(win, PHASE.ScrollBegin, 0)
    _touch(win, PHASE.ScrollUpdate, 0, angle=-1)
    assert bar.value() == 0


def test_card_list_touchpad_angle_under_a_pixel_on_the_scroll_bar_does_not_move(
    tmp_path: Path,
) -> None:
    """카드 목록 겹친 스크롤바 위에 1px이 안 되는 터치패드 각도 입력이 오면 목록이 움직이지 않아야 한다.

    카드 30 · 겹친 스크롤바 위 · Begin → Update angleDelta −1(pixelDelta 0)
    -> 스크롤 값 0(1 × 81 / 120 = 0.675 — 나머지로 남는다)
    """
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    assert win.listView.overlayScrollBar().isVisible(), "전제 — 스크롤바가 있다"
    _touch(win, PHASE.ScrollBegin, 0, on_bar=True)
    _touch(win, PHASE.ScrollUpdate, 0, angle=-1, on_bar=True)
    assert bar.value() == 0


def test_card_list_mouse_wheel_during_a_touchpad_gesture_settles_on_a_cell_boundary(
    tmp_path: Path, qtbot: QtBot, animation_ms: Callable[[int], None]
) -> None:
    """카드 목록의 터치패드 제스처 중에 마우스 휠 반 칸이 오면 가까운 칸 경계에 서야 한다.

    애니메이션 시간 0 · Begin → Update −10px × 3 → angleDelta −60(phase · pixelDelta 없음)
    -> 휠 뒤 0(30에서 0이 81보다 가깝다 · 반 칸은 한 칸을 넘지 않는다)
    """
    animation_ms(0)
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    _touch(win, PHASE.ScrollBegin, 0)
    for _ in range(3):
        _touch(win, PHASE.ScrollUpdate, -10)
    assert bar.value() == 30, "전제 — 칸 사이에 있다"
    _wheel(win, win.listView.viewport(), QPoint(4, 10), -NOTCH // 2)
    assert bar.value() == 0


def test_card_list_mouse_wheel_half_notches_still_move_one_cell(
    tmp_path: Path, animation_ms: Callable[[int], None]
) -> None:
    """카드 목록에 phase · pixelDelta 없는 휠 반 칸이 두 번 오면 첫 번에는 그대로, 둘째에 한 칸 가야 한다.

    애니메이션 시간 0 · angleDelta −60 두 번
    -> 첫 번 뒤 0 · 둘째 뒤 81
    """
    animation_ms(0)
    win = _card_list(tmp_path)
    bar = win.listView.verticalScrollBar()
    viewport = win.listView.viewport()
    _wheel(win, viewport, QPoint(4, 10), -NOTCH // 2)
    first = bar.value()
    _wheel(win, viewport, QPoint(4, 10), -NOTCH // 2)
    second = bar.value()
    assert (first, second) == (0, CARD_CELL)
