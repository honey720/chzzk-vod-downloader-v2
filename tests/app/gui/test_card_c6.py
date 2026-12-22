"""카드 C6 — 카드 사이 간격 · 카드 목록 한 칸 스크롤 · 구간 편집 버튼 · 카드 툴팁 (#599).

실제 배선을 탄다: 휠은 창 경로(`QTest.wheelEvent`), 카드 버튼은 마우스 클릭 → 카드 시그널 → 목록 릴레이 →
`VodDownloader.onCardSectionEdit` → 구간 창. 구간 창의 기준값 조회는 대역(`basis`, 60fps · 1시간)이다.

기대값은 손으로 계산한 값이다 — 제품의 표기 함수로 만들지 않는다.
"""

from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QVariantAnimation
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractSlider, QApplication, QWidget

import app.viewmodels.card_display as card_display
from app.viewmodels.content_item import SECTION_CHECK_UNVERIFIED, ContentItem
from app.views.main_window import VodDownloader
from app.widgets import step_scroll, tip_bubble
from app.widgets.status_row import RowPart
from app.widgets.card import ContentItemWidget
from core.models.download_state import DownloadState
from core.models.plan import TimeRange
from tests.app.gui import card_helpers
from tests.app.gui.card_helpers import enter, resize_to, shown, unfold
from tests.app.gui.active_wait import activate_and_wait
from tests.app.gui.test_section_editor import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    _apply_production_qss,
    _destroy_windows,
    _make_item,
    _no_network,
    _pump,
    basis,
    open_window,
    press_cancel,
    press_ok,
    set_rows,
)
from tests.app.gui.window_resize import resize_synced

CARD_LEFT = 0  # 카드 행 왼쪽 끝 ↔ 목록 왼쪽 끝(px) — 띠 목록(설계 §13, #611)
CARD_GAP = 0  # 카드 사이(px) — 띠 목록은 행 사이 구분선 하나(#611)
CARD_HEIGHT = 81  # 카드 높이(px) — 행 80 + 아래 구분선 1(설계 §13)
CELL = CARD_HEIGHT + CARD_GAP  # 카드 목록의 한 칸(px) — 81
LIST_TOP = 0  # 카드 목록 위 여백(px) — 띠 목록은 0(#611)
LIST_BOTTOM = 0  # 카드 목록 아래 여백(px)
RING_REACH = 0  # focus ring이 카드 밖으로 나간 px — 행 안쪽에 그린다(#611)
WHEEL_NOTCH = 120  # 휠 한 칸의 angleDelta(1/8도 단위 — Qt 문서)
ANIMATION_MS = 120  # 애니메이션 테스트가 쓰는 굴리기 시간(ms)


@pytest.fixture(autouse=True)
def _hover_from_tests_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 호버는 테스트가 보낸 들어감 · 나감만 받는다 — 실제 포인터 자리에 기대지 않는다 (#587)."""
    card_helpers.hover_from_tests_only(monkeypatch)


@pytest.fixture(autouse=True)
def _no_scroll_animation(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 목록 휠 애니메이션을 끈다(시간 0 — 바로 옮김). 애니메이션을 재는 테스트가 스스로 켠다."""
    monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", 0)


def _plain_items(tmp_path: Path, count: int) -> list[ContentItem]:
    return [_make_item(str(tmp_path), title=f"카드 {n:02d}") for n in range(count)]


def _card_any(win: VodDownloader, item: ContentItem) -> ContentItemWidget:
    """목록의 그 카드 — 뷰포트 밖이어도 된다."""
    card = win.listView.widgetFor(item)
    assert card is not None, "전제: 카드가 목록에 있다"
    return card


def _left_in_list(win: VodDownloader, widget: QWidget) -> int:
    """위젯 왼쪽 끝의 x — 카드 목록(스크롤 영역) 왼쪽 끝 기준."""
    return widget.mapTo(win.listView, QPoint(0, 0)).x()


class TestGap:
    """카드 목록은 띠다 — 행 사이 0, 행은 목록 왼쪽 끝부터(설계 §13, #611)."""

    def test_gap_between_cards_equals_the_outer_side_margin(self, tmp_path: Path) -> None:
        """이웃한 두 카드 행 사이가 0이고 행 왼쪽 끝이 목록 왼쪽 끝이어야 한다(#611).

        카드 3 · 창 폭 1000 -> 카드 왼쪽 끝 x = 0, 둘째 윗선 − 첫째 아래끝 = 0, 셋째도 같다, 카드 높이 81
        """
        items = _plain_items(tmp_path, 3)
        win = open_window(tmp_path, *items)
        cards = [_card_any(win, item) for item in items]
        assert all(card.isVisible() for card in cards), "전제: 카드 셋이 보인다"
        margin = _left_in_list(win, cards[0])
        gaps = [lower.y() - (upper.y() + upper.height()) for upper, lower in zip(cards, cards[1:])]
        assert margin == CARD_LEFT
        assert gaps == [CARD_GAP, CARD_GAP]
        assert [card.height() for card in cards] == [CARD_HEIGHT] * 3


# ---- 카드 목록 한 칸 스크롤 ----


def _list_wheel(win: VodDownloader, notches: int) -> None:
    """카드 목록 뷰포트 왼쪽 여백(카드 밖, x=4 · y=10)에 창 경로로 휠을 보낸다 — 음수는 아래로.

    포인터는 옮기지 않는다. 위젯에 `sendEvent`로 보낸 휠은 Qt가 부모로 넘기지 않는다 — 실제 휠처럼
    창이 받는 쪽을 고르게 창 경로(`QTest.wheelEvent`)로 보낸다(168a).
    """
    viewport = win.listView.viewport()
    pos = QPointF(viewport.mapTo(win, QPoint(4, 10)))
    QTest.wheelEvent(win.windowHandle(), pos, QPoint(0, WHEEL_NOTCH * notches), QPoint(0, 0))
    _pump()


def _on_grid(win: VodDownloader) -> bool:
    """카드 목록 위치가 칸 경계(81의 배수)이거나 맨 끝인지."""
    bar = win.listView.verticalScrollBar()
    return bar.value() % CELL == 0 or bar.value() == bar.maximum()


def _off_grid_end(win: VodDownloader) -> None:
    """맨 끝(스크롤 범위 최댓값)이 칸 경계가 아니게 창 높이를 맞춘다 — 높이를 10px씩 줄여 최대 9번."""
    bar = win.listView.verticalScrollBar()
    for _ in range(9):
        if bar.maximum() % CELL:
            return
        resize_synced(win, win.width(), win.height() - 10)
        _pump()
    raise AssertionError("맨 끝이 칸 경계가 아닌 창 높이를 찾지 못했다")


def _focus_card(qtbot: QtBot, win: VodDownloader, card: ContentItemWidget) -> None:
    """창이 활성이 된 뒤 카드에 Tab 초점을 준다(#561 — 활성 전 초점은 사유가 바뀐다)."""
    activate_and_wait(qtbot, win, 3000)
    card.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(card.hasFocus, timeout=3000)


class TestListScroll:
    """카드 목록의 휠 · 스크롤바는 카드 한 칸(행 80 + 구분선 1 = 81) 단위다(오너 2026-11-14)."""

    @pytest.mark.parametrize(("notches", "expected"), [(1, CELL), (3, 3 * CELL), (-1, 0)])
    def test_one_wheel_notch_moves_one_card_cell(
        self, tmp_path: Path, notches: int, expected: int
    ) -> None:
        """카드 목록 위 휠 한 칸은 카드 한 칸(81)만큼 움직여야 한다 — 한 이벤트에 여러 칸이면 그 칸 수만큼.

        카드 30 · 아래로 1칸 -> 81, 아래로 3칸(angleDelta −360 한 번) -> 243, 맨 위에서 위로 1칸 -> 0
        """
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        _list_wheel(win, -notches)
        assert win.listView.verticalScrollBar().value() == expected

    def test_ten_quick_notches_move_ten_cells_with_a_card_top_at_the_list_top(
        self, tmp_path: Path
    ) -> None:
        """휠을 빠르게 열 칸 굴리면 열 칸(810) 움직이고 칸마다 카드 윗선이 목록 위 여백 자리에 와야 한다.

        카드 30 · 아래로 1칸씩 10번 -> k번째 뒤 값 92k, k번째 카드(0부터)의 뷰포트 윗선 = 12
        """
        items = _plain_items(tmp_path, 30)
        win = open_window(tmp_path, *items)
        bar = win.listView.verticalScrollBar()
        for notch in range(1, 11):
            _list_wheel(win, -1)
            assert bar.value() == CELL * notch
            card = _card_any(win, items[notch])
            assert card.y() - bar.value() == LIST_TOP

    def test_the_end_shows_the_last_card_whole_and_steps_back_to_a_cell(
        self, tmp_path: Path
    ) -> None:
        """맨 끝이 칸 경계가 아니면 맨 끝까지 내려가 마지막 카드가 다 보이고, 올리면 앞 칸 경계로 가야 한다.

        카드 20 · 맨 끝이 81의 배수가 아닌 창 높이 · 아래로 1칸씩 40번 -> 값 = 맨 끝, 마지막 카드 아래 끝 =
        뷰포트 높이 − 아래 여백 0; 맨 끝에서 아래로 1칸 -> 그대로; 위로 1칸 -> 81 × (맨 끝 // 81);
        아래로 1칸 -> 맨 끝
        """
        items = _plain_items(tmp_path, 20)
        win = open_window(tmp_path, *items)
        _off_grid_end(win)
        bar = win.listView.verticalScrollBar()
        end = bar.maximum()
        for _ in range(40):
            _list_wheel(win, -1)
        assert bar.value() == end
        last = _card_any(win, items[-1])
        height = win.listView.viewport().height()
        assert last.y() + last.height() - bar.value() == height - LIST_BOTTOM
        _list_wheel(win, -1)
        assert bar.value() == end
        _list_wheel(win, 1)
        assert bar.value() == CELL * (end // CELL)
        _list_wheel(win, -1)
        assert bar.value() == end

    def test_wheel_while_sliding_adds_to_the_target(
        self, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """카드 목록이 굴러가는 중에 온 휠은 앞 목표에 칸을 더해야 한다.

        SCROLL_ANIMATION_MS 120 · 카드 30 · 아래로 1칸 -> 굴리는 중 · 목표 81 · 값 81 미만,
        굴리는 중 아래로 2칸 -> 목표 276, 끝나면 276 · 목록 바로 아래 애니메이션 0개
        """
        monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", ANIMATION_MS)
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        view = win.listView
        bar = view.verticalScrollBar()
        _list_wheel(win, -1)
        assert view.isAnimating() and view.scrollTarget() == CELL
        assert bar.value() < CELL
        _list_wheel(win, -2)
        assert view.scrollTarget() == 3 * CELL
        qtbot.waitUntil(lambda: not view.isAnimating(), timeout=2000)
        assert bar.value() == 3 * CELL
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        # 굴리기 애니메이션은 목록 바로 아래 자식이다 — 겹친 스크롤바의 나타남은 그 막대의 자식이라 따로 잰다(#611)
        direct = Qt.FindChildOption.FindDirectChildrenOnly
        assert view.findChildren(QVariantAnimation, options=direct) == []

    def test_wheel_over_the_scroll_bar_moves_one_card_cell(self, tmp_path: Path) -> None:
        """카드 목록 스크롤바 위의 휠 한 칸도 카드 한 칸(81)만큼 움직여야 한다 (#608 리뷰 · #611).

        카드 30 · 겹친 스크롤바 위(가운데 x · y=30)에 창 경로로 아래로 1칸 -> 81
        """
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        overlay = win.listView.overlayScrollBar()
        bar = win.listView.verticalScrollBar()
        assert overlay.isVisible(), "전제: 스크롤바가 있다"
        pos = QPointF(overlay.mapTo(win, QPoint(overlay.width() // 2, 30)))
        assert win.childAt(pos.toPoint()) is overlay, "전제: 그 자리는 겹친 스크롤바다"
        QTest.wheelEvent(win.windowHandle(), pos, QPoint(0, -WHEEL_NOTCH), QPoint(0, 0))
        _pump()
        assert bar.value() == CELL

    def test_slide_to_the_end_follows_a_new_end(
        self, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """맨 끝으로 굴러가는 중에 카드가 늘면 새 맨 끝에 멈춰야 한다 (#608 리뷰).

        SCROLL_ANIMATION_MS 120 · 카드 30 · 맨 끝이 칸 경계가 아닌 창 높이 · 맨 끝 앞 칸 경계에서 아래로 1칸
        -> 굴리는 중 · 목표 = 맨 끝, 굴리는 중 카드 하나 더함 -> 끝나면 위치 = 새 맨 끝
        """
        monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", ANIMATION_MS)
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        _off_grid_end(win)
        view = win.listView
        bar = view.verticalScrollBar()
        bar.setValue(bar.maximum() // CELL * CELL)
        _pump()
        _list_wheel(win, -1)
        old_end = bar.maximum()
        assert view.isAnimating() and view.scrollTarget() == old_end, "전제: 맨 끝으로 굴러간다"
        win.contentManager.model.addItem(_make_item(str(tmp_path), title="더한 카드"))
        _pump()
        assert bar.maximum() > old_end, "전제: 맨 끝이 늘었다"
        qtbot.waitUntil(lambda: not view.isAnimating(), timeout=2000)
        _pump()
        assert bar.value() == bar.maximum()

    def test_pressing_the_handle_while_sliding_stops_the_slide(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """카드 목록이 굴러가는 중에 손잡이를 누르면 굴리기가 멈춰 끄는 자리를 덮지 않아야 한다.

        SCROLL_ANIMATION_MS 120 · 카드 30 · 아래로 3칸 · 굴리는 중 손잡이 누름 · 500으로 끎
        -> 굴리는 중 아님, 처리 뒤에도 500; 놓음 -> 486(가장 가까운 칸 경계 81 × 6)
        """
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", ANIMATION_MS)
        view = win.listView
        bar = view.verticalScrollBar()
        _list_wheel(win, -3)
        assert view.isAnimating(), "전제: 굴리는 중"
        bar.setSliderDown(True)
        bar.setSliderPosition(500)
        assert not view.isAnimating()
        _pump()
        assert bar.value() == 500
        monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", 0)
        bar.setSliderDown(False)
        _pump()
        assert bar.value() == 6 * CELL

    @pytest.mark.parametrize(("dragged", "expected"), [(100, CELL), (130, 2 * CELL)])
    def test_releasing_the_dragged_handle_snaps_to_a_cell_boundary(
        self, tmp_path: Path, dragged: int, expected: int
    ) -> None:
        """카드 목록 손잡이를 끌다 놓으면 가장 가까운 칸 경계로 맞춰져야 한다.

        카드 30 · 손잡이 누름 · 100으로 끎 -> 놓음 -> 81(100 − 81 = 19 < 162 − 100 = 62);
        130으로 끎 -> 162(130 − 81 = 49 > 162 − 130 = 32)
        """
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        bar = win.listView.verticalScrollBar()
        bar.setSliderDown(True)
        bar.setSliderPosition(dragged)
        _pump()
        assert bar.value() == dragged
        bar.setSliderDown(False)
        _pump()
        assert bar.value() == expected

    def test_arrow_is_one_cell_and_page_drops_the_partial_cell(self, tmp_path: Path) -> None:
        """스크롤바 화살표는 한 칸, 바탕 누름(페이지)은 뷰포트 높이에서 넘친 칸을 버린 칸 경계여야 한다.

        카드 30 · singleStep 81, 화살표 한 걸음 -> 81; 0에서 페이지 한 걸음 -> 81 × (뷰포트 높이 // 81)
        (81보다 작으면 81), 거기서 페이지 뒤로 -> 0
        """
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        bar = win.listView.verticalScrollBar()
        assert bar.singleStep() == CELL
        bar.triggerAction(QAbstractSlider.SliderAction.SliderSingleStepAdd)
        _pump()
        assert bar.value() == CELL
        bar.setValue(0)
        _pump()
        page = max(CELL, CELL * (win.listView.viewport().height() // CELL))
        bar.triggerAction(QAbstractSlider.SliderAction.SliderPageStepAdd)
        _pump()
        assert bar.value() == page
        bar.triggerAction(QAbstractSlider.SliderAction.SliderPageStepSub)
        _pump()
        assert bar.value() == 0

    @pytest.mark.parametrize(
        ("action", "expected"),
        [("up", "앞 칸 경계"), ("down", "맨 끝")],
        ids=["위로", "아래로"],
    )
    def test_arrow_from_the_end_off_the_grid_lands_on_a_boundary(
        self, tmp_path: Path, action: str, expected: str
    ) -> None:
        """칸 경계가 아닌 맨 끝에서 스크롤바 화살표를 누르면 칸 경계(위로)나 맨 끝(아래로)에 서야 한다.

        카드 30 · 맨 끝이 81의 배수가 아닌 창 높이 · 맨 끝에서 화살표 위로 한 걸음 -> 81 × (맨 끝 // 81);
        아래로 한 걸음 -> 맨 끝 그대로
        """
        win = open_window(tmp_path, *_plain_items(tmp_path, 30))
        _off_grid_end(win)
        bar = win.listView.verticalScrollBar()
        end = bar.maximum()
        bar.setValue(end)
        _pump()
        step = (
            QAbstractSlider.SliderAction.SliderSingleStepSub
            if action == "up"
            else QAbstractSlider.SliderAction.SliderSingleStepAdd
        )
        bar.triggerAction(step)
        _pump()
        assert bar.value() == (CELL * (end // CELL) if expected == "앞 칸 경계" else end)

    def test_arrow_keys_keep_the_list_on_cell_boundaries(
        self, qtbot: QtBot, tmp_path: Path
    ) -> None:
        """↑↓로 초점 카드를 옮기면 목록이 그 카드(· focus ring)를 보이게 따라가되 칸 경계에 서야 한다.

        카드 20 · 첫 카드에 Tab 초점 · ↓ 19번 · ↑ 19번 -> 키마다 위치가 81의 배수이거나 맨 끝, 초점 카드의
        위끝 − 4 ≥ 위치 · 아래끝 + 4 ≤ 위치 + 뷰포트 높이(키보드 초점일 때), 굴리는 중 아님; 끝에 오면 맨 끝 ·
        다시 맨 위에서 0
        """
        items = _plain_items(tmp_path, 20)
        win = open_window(tmp_path, *items)
        cards = [_card_any(win, item) for item in items]
        view = win.listView
        bar = view.verticalScrollBar()
        _focus_card(qtbot, win, cards[0])
        height = view.viewport().height()

        def check(card: ContentItemWidget) -> None:
            qtbot.waitUntil(card.hasFocus, timeout=3000)
            reach = RING_REACH if card.hasKeyFocus() else 0
            assert _on_grid(win), f"위치 {bar.value()}"
            assert not view.isAnimating()
            assert card.y() - reach >= bar.value()
            assert card.y() + card.height() + reach <= bar.value() + height

        for index in range(1, 20):
            QTest.keyClick(cards[index - 1], Qt.Key.Key_Down)
            _pump()
            check(cards[index])
        assert bar.value() == bar.maximum()
        for index in range(18, -1, -1):
            QTest.keyClick(cards[index + 1], Qt.Key.Key_Up)
            _pump()
            check(cards[index])
        assert bar.value() == 0

    def test_filter_sort_removal_and_resize_keep_the_list_on_a_boundary(
        self, tmp_path: Path
    ) -> None:
        """필터 · 정렬 · 지우기 · 창 크기 바꾸기로 목록 높이가 바뀌어도 위치가 칸 경계여야 한다.

        카드 30(짝수 번째 완료) · 위치 276 -> 완료 필터 · 전체로 · 제목 내림차순 · 카드 둘 지움 · 맨 끝으로 간
        뒤 창 높이 +37 · −53 · +101 각각 뒤 위치가 81의 배수이거나 맨 끝
        """
        items = _plain_items(tmp_path, 30)
        for index in range(0, 30, 2):
            items[index].downloadState = DownloadState.FINISHED
        win = open_window(tmp_path, *items)
        bar = win.listView.verticalScrollBar()
        bar.setValue(3 * CELL)
        _pump()
        order = win.contentManager.order
        steps = {
            "완료 필터": lambda: order.setFilter("finished"),
            "전체로": lambda: order.setFilter("all"),
            "제목 내림차순": lambda: order.setSort("title", True),
            "지움": lambda: win.contentManager.removeItems(items[10:12]),
            "맨 끝": lambda: bar.setValue(bar.maximum()),
            "창 +37": lambda: resize_synced(win, win.width(), win.height() + 37),
            "창 −53": lambda: resize_synced(win, win.width(), win.height() - 53),
            "창 +101": lambda: resize_synced(win, win.width(), win.height() + 101),
        }
        for name, step in steps.items():
            step()
            _pump()
            assert _on_grid(win), f"{name} 뒤 위치 {bar.value()}(맨 끝 {bar.maximum()})"

    def test_the_list_at_the_end_stays_at_the_end_when_the_range_changes(
        self, tmp_path: Path
    ) -> None:
        """맨 끝에 있던 카드 목록은 창 높이 · 카드 수가 바뀌어도 새 맨 끝에 남아야 한다.

        카드 30 · 맨 끝 -> 창 높이 −53 · +37 · 카드 하나 더 · 카드 둘 지움 각각 뒤 위치 = 맨 끝;
        대조: 위치 276 -> 창 높이 −53 뒤 276(맨 끝으로 가지 않음)
        """
        items = _plain_items(tmp_path, 30)
        win = open_window(tmp_path, *items)
        bar = win.listView.verticalScrollBar()
        bar.setValue(bar.maximum())
        _pump()
        steps = {
            "창 −53": lambda: resize_synced(win, win.width(), win.height() - 53),
            "창 +37": lambda: resize_synced(win, win.width(), win.height() + 37),
            "카드 더함": lambda: win.contentManager.model.addItem(
                _make_item(str(tmp_path), title="더한 카드")
            ),
            "지움": lambda: win.contentManager.removeItems(items[3:5]),
        }
        for name, step in steps.items():
            before = bar.maximum()
            step()
            _pump()
            assert bar.maximum() != before, f"전제: {name}로 맨 끝이 바뀐다"
            assert bar.value() == bar.maximum(), f"{name} 뒤 {bar.value()}(맨 끝 {bar.maximum()})"
        bar.setValue(3 * CELL)
        _pump()
        resize_synced(win, win.width(), win.height() - 53)
        _pump()
        assert bar.value() == 3 * CELL


# ---- 카드 툴팁 — 정보 글 · 제목에는 없고, 카드 버튼은 머문 뒤에만 (#599) ----

# 구간 넷 — 60fps에서 프레임 경계인 시각(초). ①과 ②가 겹친다
FOUR_SECTIONS = (
    TimeRange(0.0, 60.0),
    TimeRange(30.0, 90.0),
    TimeRange(120.0, 130.0),
    TimeRange(200.0, 210.0),
)
UNVERIFIED_SHORT = (
    "length not checked"  # 길이를 확인하지 못한 구간 카드가 정보 글 끝에 다는 짧은 경고
)
# 테스트가 거는 카드 툴팁 지연(ms) — 버튼 · 글 둘 다. 제품 값(버튼 0 · 글 600) 대신 지연 장치를 짧게 잰다(#610)
TEST_TIP_DELAY_MS = 40


@pytest.fixture
def _short_tip_delay(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """카드 버튼 · 글 툴팁 지연을 `TEST_TIP_DELAY_MS`로 걸고(지연 장치 재기), 앞뒤로 말풍선을 닫는다."""
    monkeypatch.setattr(tip_bubble, "BUTTON_TIP_DELAY_MS", TEST_TIP_DELAY_MS)
    monkeypatch.setattr(tip_bubble, "TEXT_TIP_DELAY_MS", TEST_TIP_DELAY_MS)
    tip_bubble.hide_tip()
    yield
    tip_bubble.hide_tip()


def _bubble_shown() -> bool:
    bubble = tip_bubble.current_bubble()
    return bubble is not None and bubble.isVisible()


def _unverified_card(tmp_path: Path, state: DownloadState) -> ContentItemWidget:
    """FOUR_SECTIONS(60fps)를 든, 길이를 확인하지 못한 구간 카드 하나를 띄운다."""
    item = _make_item(str(tmp_path))
    item.selections = FOUR_SECTIONS
    item.section_frame_rate = Fraction(60)
    item.section_check = SECTION_CHECK_UNVERIFIED
    item.downloadState = state
    card = ContentItemWidget(item, 0)
    card.loadRepresentations()
    card.setData(item, 0)
    return card


class TestNoInfoTip:
    """카드 정보 글에는 툴팁이 없다 — 잘려도, 경고가 있어도(오너 2026-11-15)."""

    def test_unfolded_waiting_info_shows_the_short_warning_and_has_no_tooltip(
        self, tmp_path: Path
    ) -> None:
        """정보 글이 다 보이는 대기 구간 카드는 정보 글에 짧은 경고가 있고 툴팁이 없어야 한다.

        구간 넷(① · ② 겹침) · 길이 미확인 · 3줄이 접히지 않는 가장 좁은 폭
        -> 정보 글 끝 " · length not checked", 정보 글 툴팁 ""
        """
        card = _unverified_card(tmp_path, DownloadState.WAITING)
        unfold(card)
        info = card.fileSizeLabel
        assert info.isVisible(), "전제: 정보 글이 보인다"
        assert shown(info).endswith(" · " + UNVERIFIED_SHORT)
        assert info.toolTip() == ""

    def test_folded_waiting_info_has_no_tooltip(self, tmp_path: Path) -> None:
        """정보 글이 접혀 줄어든 대기 구간 카드의 정보 글에도 툴팁이 없어야 한다.

        구간 넷 · 길이 미확인 · 접히지 않는 가장 좁은 폭에서 본 정보 글 = 전체, 그 폭 − 1
        -> 보이는 정보 글 ≠ 전체, 정보 글 툴팁 ""
        """
        card = _unverified_card(tmp_path, DownloadState.WAITING)
        width = unfold(card)
        full = shown(card.fileSizeLabel)
        resize_to(card, width - 1)
        info = card.fileSizeLabel
        assert info.isVisible(), "전제: 정보 글이 보인다"
        assert shown(info) != full, "전제: 정보 글이 접혀 줄었다"
        assert info.toolTip() == ""

    @pytest.mark.parametrize(
        "state", [DownloadState.RUNNING, DownloadState.PAUSED, DownloadState.FINISHED]
    )
    def test_cards_past_waiting_have_no_info_tooltip(
        self, tmp_path: Path, state: DownloadState
    ) -> None:
        """대기가 아닌 구간 카드의 정보 글에 툴팁이 없어야 한다.

        구간 넷 · 길이 미확인 · 받는 중 / 일시정지 / 완료 · 넓은 폭 -> 정보 글 보임, 툴팁 ""
        """
        card = _unverified_card(tmp_path, state)
        resize_to(card, card_helpers.ROOMY_WIDTH)
        assert card.fileSizeLabel.isVisible(), "전제: 정보 글이 보인다"
        assert card.fileSizeLabel.toolTip() == ""


@pytest.mark.usefixtures("_short_tip_delay")
class TestCardButtonTipDelay:
    """버튼 지연을 양수로 걸면 카드 버튼 툴팁은 그만큼 머문 뒤에만 뜬다 — 헤더바는 바로(#599 장치, 기본값 0은 #610)."""

    def test_card_button_tip_shows_only_after_the_delay(self, qtbot: QtBot, tmp_path: Path) -> None:
        """카드 버튼에 들어가면 말풍선이 바로 뜨지 않고 지연 뒤에 그 버튼 이름으로 떠야 한다.

        지연 40ms · 대기 카드 들어감 · ✎ 들어감
        -> 들어감 직후 말풍선 없음 · 기다리는 위젯 = ✎, 지연 뒤 말풍선 "Edit"(✎ 대상)
        """
        item = _make_item(str(tmp_path))
        win = open_window(tmp_path, item)
        card = _hovered_card(win, item)
        card_helpers.send_enter(card.editButton)
        assert not _bubble_shown()
        assert tip_bubble.tip_filter().pending() is card.editButton
        qtbot.waitUntil(
            lambda: card_helpers.bubble_text_for(card.editButton) == "Edit", timeout=2000
        )

    def test_leaving_before_the_delay_shows_nothing(self, qtbot: QtBot, tmp_path: Path) -> None:
        """지연 전에 카드 버튼에서 나가면 지연이 지나도 말풍선이 뜨지 않아야 한다.

        지연 40ms · 대기 카드 들어감 · ✎ 들어감 · 바로 나감 · 지연의 세 배를 기다림
        -> 기다리는 위젯 없음, 말풍선 없음
        다시 ✎ 들어감 -> 지연 뒤 말풍선 "Edit"(말풍선이 뜨는 상태임을 확인)
        """
        item = _make_item(str(tmp_path))
        win = open_window(tmp_path, item)
        card = _hovered_card(win, item)
        card_helpers.send_enter(card.editButton)
        card_helpers.leave(card.editButton)
        assert tip_bubble.tip_filter().pending() is None
        qtbot.wait(3 * TEST_TIP_DELAY_MS)
        assert not _bubble_shown()
        enter(card.editButton)
        qtbot.waitUntil(
            lambda: card_helpers.bubble_text_for(card.editButton) == "Edit", timeout=2000
        )

    def test_moving_to_another_button_waits_again(self, qtbot: QtBot, tmp_path: Path) -> None:
        """말풍선이 떠 있는 카드 버튼에서 옆 버튼으로 옮기면 지연을 다시 기다린 뒤 새 이름으로 떠야 한다.

        지연 40ms · 대기 카드 · ✎ 들어감 → 말풍선 "Edit" · ✎ 나감 · ✕ 들어감
        -> 들어감 직후 말풍선 없음 · 기다리는 위젯 = ✕, 지연 뒤 말풍선 "Delete"(✕ 대상)
        """
        item = _make_item(str(tmp_path))
        win = open_window(tmp_path, item)
        card = _hovered_card(win, item)
        enter(card.editButton)
        qtbot.waitUntil(
            lambda: card_helpers.bubble_text_for(card.editButton) == "Edit", timeout=2000
        )
        card_helpers.leave(card.editButton)
        card_helpers.send_enter(card.deleteButton)
        assert not _bubble_shown()
        assert tip_bubble.tip_filter().pending() is card.deleteButton
        qtbot.waitUntil(
            lambda: card_helpers.bubble_text_for(card.deleteButton) == "Delete", timeout=2000
        )

    def test_header_button_tip_shows_at_once(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """헤더바 버튼의 툴팁은 카드 버튼 지연과 무관하게 들어가자마자 떠야 한다.

        카드 버튼 지연 10000ms · 등록 버튼(툴팁 있음) 들어감
        -> 들어감 직후 말풍선 = 등록 버튼 툴팁, 기다리는 위젯 없음
        """
        monkeypatch.setattr(tip_bubble, "BUTTON_TIP_DELAY_MS", 10_000)
        monkeypatch.setattr(tip_bubble, "TEXT_TIP_DELAY_MS", 10_000)
        win = open_window(tmp_path)
        button = win.fetchButton
        assert button.isVisible() and button.toolTip(), "전제: 등록 버튼이 보이고 툴팁이 있다"
        enter(button)
        assert card_helpers.bubble_text_for(button) == button.toolTip()
        assert tip_bubble.tip_filter().pending() is None


LONG_CHANNEL = "이름이아주아주긴채널" * 6  # 채널명 칸(최대 150px)에서 잘리는 채널명
LONG_TITLE = "아주 긴 다시보기 제목 " * 300  # 어느 창 폭에서도 잘리는 제목


def _text_tip_card(
    tmp_path: Path, which: str
) -> tuple[VodDownloader, ContentItemWidget, QWidget | RowPart]:
    """툴팁이 달린 카드 글 하나를 든 카드를 창에 띄우고 (창, 카드, 그 글)을 돌려준다.

    channel = 잘린 긴 채널명, status = 상세 줄이 있는 실패 사유, directory = 기본 위치와 다른 저장 위치,
    title = 잘린 긴 제목
    """
    item = _make_item(str(tmp_path))
    if which == "title":
        item.title = LONG_TITLE
    elif which == "channel":
        item.channel_name = LONG_CHANNEL
    elif which == "status":
        item.downloadState = DownloadState.FAILED
        item.stateMessage = "파일을 저장하지 못했습니다\n상세 줄"
    else:
        other = tmp_path / "다른 곳"
        other.mkdir()
        item.download_path = str(other)
    win = open_window(tmp_path, item)
    card = _hovered_card(win, item)
    label = {
        "channel": card.channelNameLabel,
        "status": card.statusLabel,
        "directory": card.directoryLabel,
        "title": card.titleLabel,
    }[which]
    assert label.isVisible() and label.toolTip(), f"전제: {which} 글이 보이고 툴팁이 있다"
    return win, card, label


@pytest.mark.usefixtures("_short_tip_delay")
class TestCardTextTipDelay:
    """글 지연을 양수로 걸면 카드 글 툴팁(제목 · 채널명 · 상태 글 · 저장 위치)도 그만큼 머문 뒤에만 뜬다(#599 장치)."""

    @pytest.mark.parametrize("which", ["title", "channel", "status", "directory"])
    def test_card_text_tip_shows_only_after_the_delay(
        self, qtbot: QtBot, tmp_path: Path, which: str
    ) -> None:
        """카드 글에 들어가면 말풍선이 바로 뜨지 않고 지연 뒤에 그 글의 툴팁으로 떠야 한다.

        지연 40ms · 카드 들어감 · 잘린 제목 / 잘린 채널명 / 상세 줄 있는 실패 사유 / 다른 저장 위치 글 들어감
        -> 들어감 직후 말풍선 없음 · 기다리는 위젯 = 그 글, 지연 뒤 말풍선 = 그 글의 툴팁
        """
        _win, _card, label = _text_tip_card(tmp_path, which)
        card_helpers.send_enter(label)
        assert not _bubble_shown()
        assert tip_bubble.tip_filter().pending() is card_helpers.tip_target(label)
        qtbot.waitUntil(
            lambda: card_helpers.bubble_text_for(label) == label.toolTip(), timeout=2000
        )

    def test_window_switch_before_the_delay_shows_nothing(
        self, qtbot: QtBot, tmp_path: Path
    ) -> None:
        """지연 전에 다른 창이 활성이 되면(나감 없이) 지연이 지나도 말풍선이 뜨지 않아야 한다 (#608 리뷰).

        지연 40ms · 본 창 활성 · 대기 카드 ✎ 들어감 -> 다른 창 활성 -> 기다리는 위젯 없음,
        지연의 세 배를 기다림 -> 말풍선 없음
        """
        item = _make_item(str(tmp_path))
        win = open_window(tmp_path, item)
        activate_and_wait(qtbot, win, 3000)
        card = _hovered_card(win, item)
        card_helpers.send_enter(card.editButton)
        assert tip_bubble.tip_filter().pending() is card.editButton, "전제: ✎를 기다린다"
        other = QWidget()
        other.resize(120, 80)
        other.show()
        other.activateWindow()
        try:
            qtbot.waitUntil(lambda: QApplication.activeWindow() is other, timeout=3000)
            assert tip_bubble.tip_filter().pending() is None
            qtbot.wait(3 * TEST_TIP_DELAY_MS)
            assert not _bubble_shown()
        finally:
            other.hide()
            other.deleteLater()


FADE_IN_MS = 60  # 바로 뜨는 툴팁 테스트가 거는 나타남 페이드 시간(ms) — 공통 픽스처의 0을 덮는다


@pytest.fixture
def _default_delay_with_fade(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """카드 툴팁 지연은 제품 기본값 그대로, 나타남 페이드를 켠다(애니메이션 켬) — 앞뒤로 말풍선을 닫는다."""
    monkeypatch.setattr(tip_bubble, "TIP_FADE_IN_MS", FADE_IN_MS)
    card_display.use(card_display.CardDisplay(animations=True))
    tip_bubble.hide_tip()
    yield
    bubble = tip_bubble.current_bubble()
    if bubble is not None:
        bubble.hideNow()
    card_display.use(None)


@pytest.mark.usefixtures("_default_delay_with_fade")
class TestCardButtonTipsAtOnce:
    """기본값에서 카드 버튼 툴팁은 지연 없이 바로 페이드로 나타난다(오너 2026-11-15, #610)."""

    def test_card_button_tip_starts_fading_in_on_enter(self, qtbot: QtBot, tmp_path: Path) -> None:
        """기본 지연에서 카드 버튼에 들어가면 말풍선이 바로 불투명도 0에서 나타나기 시작해야 한다.

        나타남 60ms · 대기 카드 들어감 · ✎ 들어감
        -> 들어감을 보낸 직후(이벤트 루프 전) 기다리는 위젯 없음 · 말풍선 보임 · 대상 = ✎ · 불투명도 0 ·
        페이드 있음, 페이드 뒤 불투명도 1 · 말풍선 글 = ✎ 툴팁
        """
        item = _make_item(str(tmp_path))
        win = open_window(tmp_path, item)
        target = _hovered_card(win, item).editButton
        card_helpers.send_enter(target)  # 0ms 타이머로 미뤄 띄우면 여기서는 아직 안 떠 있다
        assert tip_bubble.tip_filter().pending() is None
        bubble = tip_bubble.current_bubble()
        assert bubble is not None and bubble.isVisible() and bubble.target is target
        assert bubble.opacity() == 0.0
        assert bubble.fade() is not None
        qtbot.waitUntil(lambda: bubble.fade() is None, timeout=2000)
        assert bubble.opacity() == 1.0
        assert card_helpers.bubble_text_for(target) == target.toolTip()


BEFORE_TEXT_DELAY_MS = (
    300  # 글 툴팁 지연(600ms)보다 짧게 기다리는 시간(ms) — 그 동안 뜨지 않아야 한다
)
AFTER_TEXT_DELAY_MS = (
    900  # 글 툴팁 지연(600ms)보다 길게 기다리는 시간(ms) — 그 뒤에도 뜨지 않아야 한다
)


@pytest.mark.usefixtures("_default_delay_with_fade")
class TestCardTextTipsAfterDelay:
    """기본값에서 카드 글 툴팁은 600ms 머문 뒤 페이드로 나타나고, 잘리지 않은 제목에는 없다(오너 2026-11-15, #610)."""

    @pytest.mark.parametrize("which", ["title", "channel", "status", "directory"])
    def test_card_text_tip_fades_in_after_the_text_delay(
        self, qtbot: QtBot, tmp_path: Path, which: str
    ) -> None:
        """기본 지연에서 카드 글에 들어가면 300ms 동안 말풍선이 없고, 그 뒤 투명에서 그 글의 툴팁으로 떠야 한다.

        나타남 60ms · 카드 들어감 · 잘린 제목 / 잘린 채널명 / 상세 줄 있는 실패 사유 / 다른 저장 위치 글 들어감
        -> 기다리는 위젯 = 그 글 · 300ms 뒤에도 말풍선 없음 · 기다리는 위젯 = 그 글,
        띄운 바로 그때 대상 = 그 글 · 보임 · 불투명도 0 · 페이드 있음, 페이드 뒤 불투명도 1 · 말풍선 글 = 그 글의 툴팁
        """
        _win, _card, label = _text_tip_card(tmp_path, which)
        with card_helpers.shows_at_delay_end() as shows:
            card_helpers.send_enter(label)
            assert tip_bubble.tip_filter().pending() is card_helpers.tip_target(label)
            qtbot.wait(BEFORE_TEXT_DELAY_MS)
            assert not _bubble_shown() and shows == []
            assert tip_bubble.tip_filter().pending() is card_helpers.tip_target(label)
            qtbot.waitUntil(lambda: bool(shows), timeout=3000)
        assert shows == [(card_helpers.tip_target(label), True, 0.0, True)]
        bubble = tip_bubble.current_bubble()
        assert bubble is not None
        qtbot.waitUntil(lambda: bubble.fade() is None, timeout=2000)
        assert bubble.opacity() == 1.0
        assert card_helpers.bubble_text_for(label) == label.toolTip()

    def test_elided_title_tip_is_the_whole_title(self, tmp_path: Path) -> None:
        """잘린 파일 이름의 툴팁은 확장자까지 붙은 전체 파일 이름이어야 한다 (#703).

        제목 LONG_TITLE · 1080p -> 보이는 글 ≠ 전체, 툴팁 = "제목 채널 " + 정제한 LONG_TITLE + " 1080p.mp4"
        """
        _win, card, label = _text_tip_card(tmp_path, "title")
        assert card.titleLabel.isElided()
        # 기본 템플릿 "{video_id} {channel} {title} {resolution}" — 영상 id는 주소 끝 "제목"이다
        assert label.toolTip() == "제목 채널 " + LONG_TITLE.rstrip() + " 1080p.mp4"

    def test_fitting_title_has_no_tip(self, qtbot: QtBot, tmp_path: Path) -> None:
        """잘리지 않은 제목은 툴팁이 없고, 들어가 글 지연이 지나도 말풍선이 뜨지 않아야 한다.

        기본 제목 · 창 폭 ROOMY_WIDTH · 카드 들어감 · 제목 들어감 -> 제목 안 잘림 · 툴팁 "", 900ms 뒤 말풍선 없음
        """
        item = _make_item(str(tmp_path))
        win = open_window(tmp_path, item)
        resize_synced(win, card_helpers.ROOMY_WIDTH, win.height())
        card = _hovered_card(win, item)
        title = card.titleLabel
        assert title.isVisible() and not title.isElided(), "전제: 제목이 보이고 다 보인다"
        assert title.toolTip() == ""
        enter(title)
        qtbot.wait(AFTER_TEXT_DELAY_MS)
        assert not _bubble_shown()

    def test_widening_until_the_title_fits_removes_the_tip(
        self, qtbot: QtBot, tmp_path: Path
    ) -> None:
        """창을 넓혀 제목이 다 보이게 되면 제목 툴팁이 없어지고 말풍선도 뜨지 않아야 한다.

        제목 "넓히면 다 보이는 제목 " × 6 · 1080p · 창을 최소폭으로 -> 잘림 · 툴팁 = 전체 파일 이름(#703),
        창 폭 ROOMY_WIDTH -> 제목 안 잘림 · 툴팁 "", 제목 들어감 · 900ms 뒤 말풍선 없음
        """
        item = _make_item(str(tmp_path))
        item.title = "넓히면 다 보이는 제목 " * 6
        win = open_window(tmp_path, item)
        resize_synced(win, win.minimumSizeHint().width(), win.height())
        card = _hovered_card(win, item)
        title = card.titleLabel
        assert title.isVisible() and title.isElided(), "전제: 좁은 창에서 제목이 잘린다"
        # 기본 템플릿 "{video_id} {channel} {title} {resolution}" — 영상 id는 주소 끝 "제목"이다
        assert title.toolTip() == "제목 채널 " + item.title.rstrip() + " 1080p.mp4"
        resize_synced(win, card_helpers.ROOMY_WIDTH, win.height())
        assert not title.isElided(), "전제: 넓힌 창에서 제목이 다 보인다"
        assert title.toolTip() == ""
        enter(title)
        qtbot.wait(AFTER_TEXT_DELAY_MS)
        assert not _bubble_shown()


# ---- 구간 편집 버튼(✂) (#599) ----

NOT_WAITING = (
    DownloadState.RUNNING,
    DownloadState.PAUSED,
    DownloadState.FINISHED,
    DownloadState.FAILED,
)


def _hovered_card(win: VodDownloader, item: ContentItem) -> ContentItemWidget:
    """목록의 그 카드에 들어감 이벤트를 보내 카드 버튼을 보인다(포인터는 옮기지 않는다)."""
    card = _card_any(win, item)
    assert card.isVisible(), "전제: 카드가 보인다"
    enter(card)
    _pump()
    return card


def _click_section_button(card: ContentItemWidget) -> None:
    """✂를 마우스로 누른다 — 카드 시그널 → 목록 릴레이 → 메인 창 길을 탄다."""
    assert card.sectionButton.isVisible(), "전제: ✂가 보인다"
    QTest.mouseClick(card.sectionButton, Qt.MouseButton.LeftButton)
    _pump()


class TestSectionButton:
    """대기 카드 버튼 줄의 ✂ — 구간 창을 바로 연다(오너 2026-11-15)."""

    @pytest.mark.parametrize("sections", [(), FOUR_SECTIONS], ids=["구간 없음", "구간 넷"])
    def test_hovered_waiting_card_shows_the_section_button_between_edit_and_delete(
        self, tmp_path: Path, sections: tuple
    ) -> None:
        """호버한 대기 카드는 구간이 있든 없든 ✎ · ✂ · ✕ 차례로 버튼을 보여야 하고 ✂ 도형은 가위여야 한다.

        대기 카드(구간 없음 / 구간 넷) · 들어감 -> 놓인 버튼 ["editButton", "sectionButton", "deleteButton"],
        ✂ 보임, 도형 "scissors", 툴팁 "Edit sections"
        """
        item = _make_item(str(tmp_path))
        item.selections = sections
        win = open_window(tmp_path, item)
        card = _hovered_card(win, item)
        assert card.visibleCardButtons() == ["editButton", "sectionButton", "deleteButton"]
        assert card.sectionButton.isVisible()
        assert card.sectionButton.iconName() == "scissors"
        assert card.sectionButton.toolTip() == "Edit sections"

    @pytest.mark.parametrize("state", NOT_WAITING, ids=[s.name for s in NOT_WAITING])
    def test_cards_past_waiting_have_no_section_button(
        self, tmp_path: Path, state: DownloadState
    ) -> None:
        """대기가 아닌 카드는 호버해도 ✂가 없어야 한다.

        받는 중 / 일시정지 / 완료 / 실패 카드 · 들어감 -> 놓인 버튼에 "sectionButton" 없음, ✂ 숨음
        """
        item = _make_item(str(tmp_path))
        item.downloadState = state
        win = open_window(tmp_path, item)
        card = _hovered_card(win, item)
        assert card.hoverBox.isVisible(), "전제: 카드 버튼 상자가 보인다"
        assert "sectionButton" not in card.visibleCardButtons()
        assert not card.sectionButton.isVisible()

    def test_waiting_clip_card_has_no_section_button(self, tmp_path: Path) -> None:
        """구간을 받을 수 없는 종류(클립)의 대기 카드는 ✂가 없어야 한다.

        대기 클립 카드 · 들어감 -> 놓인 버튼 ["editButton", "deleteButton"]
        """
        item = _make_item(str(tmp_path), content_type="clip")
        win = open_window(tmp_path, item)
        card = _hovered_card(win, item)
        assert card.visibleCardButtons() == ["editButton", "deleteButton"]

    @pytest.mark.usefixtures("basis")
    @pytest.mark.parametrize("sections", [(), FOUR_SECTIONS], ids=["구간 없음", "구간 넷"])
    def test_clicking_the_section_button_opens_the_section_dialog_not_the_card_editor(
        self, qtbot: QtBot, tmp_path: Path, sections: tuple
    ) -> None:
        """✂를 누르면 카드 편집 창 없이 그 카드의 구간 창이 열려야 한다.

        대기 카드(구간 없음 / 구간 넷) · 들어감 · ✂ 누름 -> 구간 창 열림(그 카드), 카드 편집 창 없음
        """
        item = _make_item(str(tmp_path))
        item.selections = sections
        win = open_window(tmp_path, item)
        _click_section_button(_hovered_card(win, item))
        assert win._sectionDialog is not None
        assert win._sectionEditItem is item
        assert win._editDialog is None
        dialog = win._sectionDialog
        qtbot.waitUntil(lambda: dialog.viewModel().state != "loading", timeout=3000)
        press_cancel(dialog)

    @pytest.mark.usefixtures("basis")
    def test_confirming_the_dialog_opened_by_the_button_updates_the_info_text(
        self, qtbot: QtBot, tmp_path: Path
    ) -> None:
        """✂로 연 구간 창에서 구간 둘을 넣고 확인하면 카드 정보 글이 새 구간을 따라야 한다.

        구간 없는 대기 카드 · ✂ · 행 00:10:00:00~00:20:00:00 · 00:30:00:30~00:31:00:00 · 확인
        -> 구간 둘, 정보 글 끝 「 · Sections 2」, 정보 글 툴팁 ""
        """
        item = _make_item(str(tmp_path))
        win = open_window(tmp_path, item)
        _click_section_button(_hovered_card(win, item))
        dialog = win._sectionDialog
        assert dialog is not None, "전제: 구간 창이 열렸다"
        qtbot.waitUntil(lambda: dialog.viewModel().state != "loading", timeout=3000)
        set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:30:00:30", "00:31:00:00")])
        press_ok(dialog)
        card = _card_any(win, item)
        assert len(item.selections) == 2
        assert shown(card.fileSizeLabel).endswith(" · Sections 2")
        assert card.fileSizeLabel.toolTip() == ""

    @pytest.mark.usefixtures("basis")
    def test_cancelling_the_dialog_opened_by_the_button_leaves_the_card_as_it_was(
        self, qtbot: QtBot, tmp_path: Path
    ) -> None:
        """✂로 연 구간 창에서 행을 바꾸고 취소하면 카드 정보 글 · 툴팁이 그대로여야 한다.

        구간 넷 대기 카드 · ✂ · 행을 00:10:00:00~00:20:00:00 하나로 바꿈 · 취소
        -> 구간 넷 그대로, 정보 글 · 툴팁이 열기 전과 같다
        """
        item = _make_item(str(tmp_path))
        item.selections = FOUR_SECTIONS
        item.section_frame_rate = Fraction(60)
        win = open_window(tmp_path, item)
        card = _hovered_card(win, item)
        before = (shown(card.fileSizeLabel), card.fileSizeLabel.toolTip())
        _click_section_button(card)
        dialog = win._sectionDialog
        assert dialog is not None, "전제: 구간 창이 열렸다"
        qtbot.waitUntil(lambda: dialog.viewModel().state != "loading", timeout=3000)
        set_rows(dialog, [("00:10:00:00", "00:20:00:00")])
        press_cancel(dialog)
        card = _card_any(win, item)
        assert item.selections == FOUR_SECTIONS
        assert (shown(card.fileSizeLabel), card.fileSizeLabel.toolTip()) == before
