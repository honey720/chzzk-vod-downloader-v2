"""창 크기 끌기 — 화면 밖 카드 배치 미루기 · 끄는 동안 hover 끄기.

끌기는 창 시스템을 거친 크기 변경(`QWindow.resize` — spontaneous)으로 만든다. 메인 창의 `WindowResizeWatch`가
그것을 보고 목록에 알리는 실제 배선을 탄다. 실제 화면(Qt 플랫폼 `windows`)에서는 창 메시지로 시작 · 끝을 보낸다.
"""

import ctypes
from collections import Counter
from collections.abc import Iterator
from typing import Never

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QWidget

import CVDv2 as main_module
import app.theme as theme
import app.widgets.view as view_module
from app.system import window_resize
from app.system.window_resize import WM_ENTERSIZEMOVE, WM_EXITSIZEMOVE
from app.views.mainWindow import VodDownloader
from app.viewmodels.data import ContentItem
from app.widgets.widget import ContentItemWidget
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import (
    drop_new_top_levels,
    enter,
    hold_style,
    hover_from_tests_only,
    send_enter,
    snapshot_top_levels,
    system_resize,
)

CARDS = 40  # 목록 카드 수 — 뷰포트에 다 들어가지 않아 화면 밖 카드가 20장 넘게 남는다
START = (1000, 700)  # 끌기 전 창 크기(px)
STEP = 40  # 끌기 한 걸음(px)
# 창을 좁히면 날짜에서 연도가 빠지는 채널 이름 — 채널명 최대폭(150px)을 채운다
LONG_CHANNEL = "아주 길고 긴 채널 이름입니다 · Streamer_Name_Long"
# 창을 좁히면 3줄이 접히는 저장 위치 — 폴더 이름이 길다
LONG_FOLDER = "C:/dl/아주 길고 긴 저장 폴더 이름입니다_Downloads_Archive"
FINE_STEP = 2  # 접힘이 풀리는 폭을 찾을 때 한 걸음(px)
# 멈춤 타이머 갈래에서 끌기가 끝났다고 보는 시간(ms) — 걸음 사이에 두 창을 배치하는 시간이 느린 러너에서
# 제품값(150ms)을 넘으면 테스트 도중 끌기가 끝난다
TEST_QUIET_MS = 1000


@pytest.fixture(autouse=True)
def _apply_production_qss(qapp) -> Iterator[None]:
    """실제 전역 QSS · 다크 테마로 잰다."""
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield


@pytest.fixture(autouse=True)
def _long_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """멈춤 타이머 갈래의 끌기가 테스트가 끝내기 전에 끝나지 않게 한다."""
    monkeypatch.setattr(window_resize, "QUIET_MS", TEST_QUIET_MS)


@pytest.fixture(autouse=True)
def _drop_windows(qapp) -> Iterator[None]:
    """이 파일의 테스트가 띄운 창을 테스트 끝에 파괴한다."""
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture(autouse=True)
def no_network(monkeypatch) -> None:
    class _FailingSession:
        def head(self, *a, **k) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *a, **k) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.widgets.widget.get_thread_session", lambda: _FailingSession())


@pytest.fixture(autouse=True)
def _hover_from_tests_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 hover는 테스트가 정한다 — 실제 포인터 자리에 기대지 않는다 (#587)."""
    hover_from_tests_only(monkeypatch)


def _item(
    index: int, channel: str = "채널", folder: str = "C:/dl", created: str = "2026-10-26 10:00:00"
) -> ContentItem:
    item = ContentItem(
        f"https://chzzk.naver.com/video/{index + 1}",
        {
            "title": f"제목 {index}",
            "category": "",
            "channelName": channel,
            "createdDate": created,
            "duration": 3600,
        },
        [[1080, "u1080"]],
        None,
        "",
        folder,
        "video",
        None,
    )
    item.downloadState = DownloadState.FINISHED if index % 2 else DownloadState.WAITING
    return item


def _window(cards: int = CARDS, channel: str = "채널", folder: str = "C:/dl") -> VodDownloader:
    win = VodDownloader()
    for index in range(cards):
        win.contentManager.model.addItem(_item(index, channel, folder))
    win.resize(*START)
    win.show()
    QApplication.processEvents()
    QApplication.processEvents()
    return win


def _system_resize(win: VodDownloader, width: int) -> None:
    """창 시스템을 거쳐 폭을 바꾼다 — 끌기 한 걸음."""
    system_resize(win, width)


def _begin(win: VodDownloader) -> None:
    """끌기를 시작한다 — 창 메시지 갈래면 시작 메시지, 멈춤 타이머 갈래면 잇단 크기 변경 둘."""
    watch = win.resizeWatch
    if watch.usesWindowMessages():
        ctypes.windll.user32.SendMessageW(int(win.winId()), WM_ENTERSIZEMOVE, 0, 0)
    else:
        _system_resize(win, win.width() - 1)
        _system_resize(win, win.width() + 1)
    assert watch.isResizing()


def _end(win: VodDownloader, qtbot: QtBot) -> None:
    """끌기를 끝낸다 — 창 메시지 갈래면 끝 메시지, 멈춤 타이머 갈래면 멈춘 채 기다린다."""
    watch = win.resizeWatch
    if watch.usesWindowMessages():
        ctypes.windll.user32.SendMessageW(int(win.winId()), WM_EXITSIZEMOVE, 0, 0)
    qtbot.waitUntil(lambda: not watch.isResizing())
    QApplication.processEvents()


def _cards(win: VodDownloader) -> list[ContentItemWidget]:
    """목록 카드를 레이아웃 차례로."""
    layout = win.listView.widget().layout()
    found = (layout.itemAt(index).widget() for index in range(layout.count()))
    return [card for card in found if isinstance(card, ContentItemWidget)]


def _on_screen(win: VodDownloader, card: QWidget) -> bool:
    """카드가 목록 뷰포트에 걸쳐 보이는지."""
    viewport = win.listView.viewport()
    return card.geometry().translated(card.parentWidget().pos()).intersects(viewport.rect())


def _far(win: VodDownloader, card: QWidget) -> bool:
    """카드가 뷰포트에서 카드 두 장 넘게 떨어져 있는지."""
    viewport = win.listView.viewport()
    top = card.y() + card.parentWidget().y()
    return top >= viewport.height() + 2 * card.height() or top + 3 * card.height() <= 0


def _row3(card: ContentItemWidget) -> tuple[str, bool, bool, str]:
    """카드 3줄이 보여 주는 모양 — 상태 글 · 폴더 아이콘 · 폴더 이름 · 정보 글."""
    assert card.isVisible()
    return (
        card.statusLabel.text(),
        card.pathIcon.isVisible(),
        card.directoryLabel.isVisible(),
        card.fileSizeLabel.text(),
    )


def _rows3(win: VodDownloader) -> list[tuple[str, bool, bool, str]]:
    return [_row3(card) for card in _cards(win)]


def _app_resize(win: VodDownloader, width: int) -> None:
    """앱이 부른 resize로 폭을 바꾼다 — 끌기가 아니다."""
    win.resize(width, win.height())
    QApplication.processEvents()


class _Events(QObject):
    """카드마다 받은 크기 변경 수와 처음 그릴 때의 폭을 적는다."""

    def __init__(self, cards: list[ContentItemWidget]) -> None:
        super().__init__()
        self.resizes: Counter = Counter()
        self.painted: dict[ContentItemWidget, int] = {}
        self._cards = set(cards)
        for card in cards:
            card.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        if watched in self._cards:
            if event.type() == QEvent.Type.Resize:
                self.resizes[watched] += 1
            elif event.type() == QEvent.Type.Paint and watched not in self.painted:
                self.painted[watched] = watched.width()
        return False


class TestOffscreenCards:
    """끄는 동안 화면 밖 카드 — 미뤘다가 끝날 때 · 보일 때 맞춘다."""

    def test_far_cards_get_no_resize_while_dragging(self, qapp) -> None:
        """끌기 중 폭이 바뀌면 화면에서 먼 카드는 크기 변경이 0번이어야 한다.

        카드 40장 · 끌기 시작 · 폭 -40 -> 먼 카드 20장 이상의 크기 변경 0번, 보이는 카드 폭 = 뷰포트 폭
        """
        win = _window()
        _begin(win)
        cards = _cards(win)
        events = _Events(cards)
        _system_resize(win, win.width() - STEP)
        far = [card for card in cards if _far(win, card)]
        assert len(far) >= 20
        assert [events.resizes[card] for card in far] == [0] * len(far)
        viewport_width = win.listView.viewport().width()
        shown = [card for card in cards if _on_screen(win, card)]
        assert shown
        assert {card.width() for card in shown} == {viewport_width}

    @pytest.mark.parametrize("back", [False, True], ids=["narrower", "back-to-start"])
    def test_every_card_matches_the_list_width_after_the_drag_ends(
        self, qapp, qtbot: QtBot, back: bool
    ) -> None:
        """끌기가 끝나면 모든 카드 폭이 목록 폭과 같아야 한다 — 시작 폭으로 돌아온 끌기도.

        카드 40장 · 폭 -40 · -80 (back이면 다시 시작 폭) · 끌기 끝 -> 모든 카드 폭 = 뷰포트 폭 = 컨테이너 폭
        """
        win = _window()
        start = win.width()
        _begin(win)
        _system_resize(win, start - STEP)
        _system_resize(win, start - 2 * STEP)
        if back:
            _system_resize(win, start)
        _end(win, qtbot)
        viewport_width = win.listView.viewport().width()
        assert win.listView.widget().width() == viewport_width
        assert {card.width() for card in _cards(win)} == {viewport_width}

    def test_card_scrolled_into_view_while_dragging_has_the_list_width_before_painting(
        self, qapp
    ) -> None:
        """끌기 중 스크롤로 처음 보이는 카드는 그리기 전에 폭이 뷰포트 폭이어야 한다.

        카드 40장 · 끌기 시작 · 폭 -40 · 맨 끝으로 스크롤 -> 스크롤 직후 보이는 카드 폭 = 뷰포트 폭,
        스크롤 뒤 처음 그린 카드의 그릴 때 폭 = 뷰포트 폭
        """
        win = _window()
        view = win.listView
        _begin(win)
        _system_resize(win, win.width() - STEP)
        cards = _cards(win)
        events = _Events(cards)
        view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
        viewport_width = view.viewport().width()
        shown = [card for card in cards if _on_screen(win, card)]
        assert shown and shown[-1] is cards[-1]
        assert {card.width() for card in shown} == {viewport_width}
        QApplication.processEvents()
        assert cards[-1] in events.painted
        assert set(events.painted.values()) == {viewport_width}

    def test_cards_moved_by_an_added_card_while_dragging_are_stacked_again(self, qapp) -> None:
        """끌기 중 카드가 들어오면 모든 카드가 빈틈 · 겹침 없이 다시 쌓여야 한다.

        카드 40장 · 끌기 시작 · 폭 -40 · 카드 1장 추가 -> 이웃 카드의 세로 자리 차 = 앞 카드 높이,
        보이는 카드 폭 = 뷰포트 폭
        """
        win = _window()
        _begin(win)
        _system_resize(win, win.width() - STEP)
        win.contentManager.model.addItem(_item(CARDS))
        QApplication.processEvents()
        cards = [card for card in _cards(win) if not card.isHidden()]
        assert len(cards) == CARDS + 1
        gaps = {after.y() - before.y() - before.height() for before, after in zip(cards, cards[1:])}
        assert gaps == {win.listView.widget().layout().spacing()}
        viewport_width = win.listView.viewport().width()
        assert {card.width() for card in cards if _on_screen(win, card)} == {viewport_width}

    def test_list_content_never_gets_wider_than_the_viewport_while_dragging(self, qapp) -> None:
        """끌기 중 최소폭까지 줄여도 목록 안쪽 위젯이 뷰포트보다 넓어지지 않고 가로 스크롤바가 없어야 한다.

        카드 40장 · 끌기 시작 · 폭을 40씩 창 최소폭까지 -> 걸음마다 안쪽 위젯 최소폭 <= 뷰포트 폭,
        안쪽 위젯 폭 = 뷰포트 폭, 보이는 가로 스크롤바 0개
        """
        win = _window()
        view = win.listView
        _begin(win)
        steps = 0
        while win.width() > win.minimumWidth():
            _system_resize(win, max(win.width() - STEP, win.minimumWidth()))
            steps += 1
            viewport_width = view.viewport().width()
            content = view.widget()
            assert content.minimumSizeHint().width() <= viewport_width
            assert content.width() == viewport_width
            areas = win.findChildren(QAbstractScrollArea)
            assert [a for a in areas if a.horizontalScrollBar().isVisible()] == []
        assert steps >= 3

    def test_year_on_dates_follows_the_same_widths_as_without_dragging(self, qapp) -> None:
        """끌기 중 날짜 연도는 끌지 않고 같은 폭을 지날 때와 걸음마다 같아야 한다.

        긴 채널 이름 카드 40장 두 창 · 맨 끝으로 스크롤 · 한 창은 끌기, 한 창은 앱이 부른 resize · 폭을 40씩 최소폭까지 ->
        걸음마다 두 창의 연도 표시가 같고, 그 사이에 연도가 빠지는 걸음이 있다
        """
        dragged, plain = _window(channel=LONG_CHANNEL), _window(channel=LONG_CHANNEL)
        for win in (dragged, plain):
            bar = win.listView.verticalScrollBar()
            bar.setValue(bar.maximum())  # 첫 카드가 화면 밖이다
        QApplication.processEvents()
        assert not _on_screen(dragged, _cards(dragged)[0])
        _begin(dragged)
        plain.resize(dragged.width(), plain.height())
        QApplication.processEvents()
        years = []
        while dragged.width() > dragged.minimumWidth():
            width = max(dragged.width() - STEP, dragged.minimumWidth())
            _system_resize(dragged, width)
            plain.resize(width, plain.height())
            QApplication.processEvents()
            years.append((dragged.listView.showsYear(), plain.listView.showsYear()))
        assert [a for a, _ in years] == [b for _, b in years]
        assert not years[-1][1]

    @pytest.mark.parametrize("from_band", [False, True], ids=["from-start", "from-the-band"])
    def test_row3_folds_follow_the_same_widths_as_without_dragging(
        self, qapp, qtbot: QtBot, from_band: bool
    ) -> None:
        """끌기가 끝나면 모든 카드의 3줄 접힘은 끌지 않고 같은 폭을 지난 창과 같아야 한다.

        긴 폴더 이름 카드 40장 두 창 · 접힌 채 남는 폭 W(최소폭에서 FINE_STEP씩 넓혀 접힘이 풀리기 한 걸음 전) ·
        끌기: 시작 폭(START 또는 W) -> 40씩 최소폭 -> W -> 끝, 다른 창은 같은 폭을 앱이 부른 resize로 ->
        카드마다 3줄 모양이 같고, 화면 밖 카드 중 START에서의 모양과 다른(접힌 채) 카드가 있다
        """
        dragged, plain = _window(folder=LONG_FOLDER), _window(folder=LONG_FOLDER)
        unfolded = _rows3(plain)
        band = _drag_through_the_fold(dragged, plain, from_band)
        _end(dragged, qtbot)
        assert dragged.width() == plain.width() == band
        far = [index for index, card in enumerate(_cards(dragged)) if _far(dragged, card)]
        assert far
        rows = _rows3(plain)
        assert any(rows[index] != unfolded[index] for index in far)
        assert _rows3(dragged) == rows

    def test_card_scrolled_in_at_its_old_width_shows_the_followed_fold(self, qapp) -> None:
        """끌기 중 끌기 전 폭 그대로 스크롤로 보인 카드의 3줄 접힘은 끌지 않은 창과 같아야 한다.

        긴 폴더 이름 카드 40장 두 창 · 끌기: W -> 40씩 최소폭 -> W(끌기 전 폭) · 끄는 중 맨 끝으로 스크롤 ->
        뷰포트에 보이는 카드마다 3줄 모양이 같고, 그중 처음 모양과 다른(접힌 채) 카드가 있다
        """
        dragged, plain = _window(folder=LONG_FOLDER), _window(folder=LONG_FOLDER)
        unfolded = _rows3(plain)
        _drag_through_the_fold(dragged, plain, from_band=True)
        bar = dragged.listView.verticalScrollBar()
        bar.setValue(bar.maximum())
        QApplication.processEvents()
        assert dragged.resizeWatch.isResizing()
        cards = _cards(dragged)
        shown = [index for index, card in enumerate(cards) if _on_screen(dragged, card)]
        assert shown[0] > 0  # 맨 끝으로 스크롤했다
        rows = _rows3(plain)
        assert any(rows[index] != unfolded[index] for index in shown)
        assert [_row3(cards[index]) for index in shown] == [rows[index] for index in shown]

    def test_card_removed_while_dragging_keeps_the_followed_folds(self, qapp, qtbot: QtBot) -> None:
        """끌기 중 카드가 빠져 모두 다시 놓여도 끌기가 끝나면 3줄 접힘은 끌지 않은 창과 같아야 한다.

        긴 폴더 이름 카드 40장 두 창 · 끌기: W -> 40씩 최소폭 -> W(끌기 전 폭) · 끄는 중 두 창에서 첫 카드 지움 · 끝 ->
        카드마다 3줄 모양이 같고, 그중 처음 모양과 다른(접힌 채) 카드가 있다
        """
        dragged, plain = _window(folder=LONG_FOLDER), _window(folder=LONG_FOLDER)
        unfolded = set(_rows3(plain))
        _drag_through_the_fold(dragged, plain, from_band=True)
        for win in (dragged, plain):
            win.contentManager.model.removeRows(0)
            QApplication.processEvents()
        assert dragged.resizeWatch.isResizing()
        _end(dragged, qtbot)
        rows = _rows3(plain)
        assert len(rows) == CARDS - 1
        assert any(row not in unfolded for row in rows)
        assert _rows3(dragged) == rows


def _drag_through_the_fold(dragged: VodDownloader, plain: VodDownloader, from_band: bool) -> int:
    """두 창을 같은 폭으로 지나가게 한다 — `dragged`는 끌기(끝내지 않음), `plain`은 앱이 부른 resize.

    접힌 채 남는 폭 W는 `plain`을 최소폭에서 FINE_STEP씩 넓혀 모든 카드의 접힘이 풀리기 한 걸음 전이다.
    시작 폭(START 또는 W) -> STEP씩 최소폭 -> W. W를 돌려준다.
    """
    unfolded = _rows3(plain)
    floor = plain.minimumWidth()
    _app_resize(plain, floor)
    assert _rows3(plain) != unfolded  # 최소폭에서는 접힌다
    width = floor
    while _rows3(plain) != unfolded:
        width += FINE_STEP
        _app_resize(plain, width)
    band = width - FINE_STEP
    start = band if from_band else START[0]
    for win in (dragged, plain):
        _app_resize(win, START[0])
        _app_resize(win, start)
    _begin(dragged)
    for step in [*range(dragged.width() - STEP, floor, -STEP), floor, band]:
        _system_resize(dragged, step)
        _app_resize(plain, step)
    return band


class TestHoverWhileDragging:
    """끄는 동안 카드 hover를 끄고, 끝나면 포인터 밑 카드를 다시 맞춘다."""

    def test_card_entered_while_dragging_shows_no_hover_buttons(self, qapp) -> None:
        """끌기 중 포인터가 카드에 들어오면 이벤트 루프를 돌기 전에도 hover가 아니고 카드 버튼이 보이지 않아야 한다.

        카드 40장 · 끌기 시작 · 예약된 이벤트 처리 · 첫 카드에 들어감 -> 들어감 직후와 이벤트 처리 뒤 모두
        isHovered False, 카드 버튼 숨음
        """
        win = _window()
        _begin(win)
        QApplication.processEvents()
        card = _cards(win)[0]
        send_enter(card)
        assert not card.isHovered()
        assert not card.hoverBox.isVisible()
        QApplication.processEvents()
        assert not card.isHovered()
        assert not card.hoverBox.isVisible()

    def test_hovered_card_loses_hover_when_dragging_starts(self, qapp) -> None:
        """hover 카드가 있을 때 끌기가 시작하면 그 카드의 hover와 버튼이 꺼져야 한다.

        카드 40장 · 첫 카드 hover · 끌기 시작 -> isHovered False, 카드 버튼 숨음, 목록 hover 카드 None
        """
        win = _window()
        card = _cards(win)[0]
        enter(card)
        assert card.isHovered() and card.hoverBox.isVisible()
        _begin(win)
        assert not card.isHovered()
        assert not card.hoverBox.isVisible()
        assert win.listView.hoverCard() is None

    def test_card_under_the_pointer_is_hovered_again_after_the_drag(
        self, qapp, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """끌기가 끝나면 포인터 밑 카드가 hover가 되어야 한다.

        카드 40장 · 끌기 시작 · 포인터 밑 = 둘째 카드 · 폭 -40 · 끌기 끝 -> 둘째 카드 hover, 카드 버튼 보임
        """
        win = _window()
        second = _cards(win)[1]
        _begin(win)
        monkeypatch.setattr(view_module, "widget_under_pointer", lambda: second.contentFrame)
        _system_resize(win, win.width() - STEP)
        assert not second.isHovered()
        _end(win, qtbot)
        qtbot.waitUntil(second.isHovered)
        assert second.hoverBox.isVisible()


# ================================================================ 터치패드 스크롤 (#770) · 날짜 카드 연도 되돌림 (#772)

TOUCH_SETTLE_MS = 3000  # 터치패드 제스처 끝의 칸 맞추기를 기다리는 한도(ms)
SHORT_CHANNEL = "LCK"  # 연도가 빠지는 폭에서도 연도와 함께 1줄에 들어가는 채널 이름


def _touch(win: VodDownloader, phase: Qt.ScrollPhase, pixels: int) -> None:
    """카드 목록 뷰포트 왼쪽 여백(x=4 · y=10)에 창 경로로 터치패드 휠을 보낸다 — 음수는 아래로."""
    pos = QPointF(win.listView.viewport().mapTo(win, QPoint(4, 10)))
    QTest.wheelEvent(
        win.windowHandle(),
        pos,
        QPoint(0, pixels * 2),
        QPoint(0, pixels),
        Qt.KeyboardModifier.NoModifier,
        phase,
    )
    QApplication.processEvents()


def _settle() -> None:
    for _ in range(3):
        QApplication.processEvents()


class TestTouchpadAndYearWhileDragging:
    """끄는 동안 터치패드 스크롤 · 날짜 카드가 들고 날 때의 연도 판정."""

    def test_cards_shown_by_touchpad_scroll_while_dragging_have_the_list_width(
        self, qapp, qtbot: QtBot
    ) -> None:
        """끌기 중 터치패드로 칸 사이까지 굴려도, 칸에 선 뒤에도 보이는 카드 폭이 뷰포트 폭이어야 한다.

        카드 40장 · 끌기 시작 · 폭 -40 · 터치패드 Begin → Update −40px × 20 → End
        -> End 전 스크롤 값 800(칸 경계 아님) · 보이는 카드 폭 = 뷰포트 폭,
        칸 맞추기 뒤 스크롤 값 810(81 × 10) · 보이는 카드 폭 = 뷰포트 폭
        """
        win = _window()
        bar = win.listView.verticalScrollBar()
        _begin(win)
        _system_resize(win, win.width() - STEP)
        _touch(win, Qt.ScrollPhase.ScrollBegin, 0)
        for _ in range(20):
            _touch(win, Qt.ScrollPhase.ScrollUpdate, -40)
        assert win.resizeWatch.isResizing()
        assert bar.value() == 800
        assert bar.value() % view_module.CARD_CELL, "전제: 칸 사이에 섰다"
        viewport_width = win.listView.viewport().width()
        shown = [card for card in _cards(win) if _on_screen(win, card)]
        assert len(shown) >= 2
        assert {card.width() for card in shown} == {viewport_width}
        _touch(win, Qt.ScrollPhase.ScrollEnd, 0)
        qtbot.waitUntil(lambda: bar.value() == 10 * view_module.CARD_CELL, timeout=TOUCH_SETTLE_MS)
        qtbot.waitUntil(lambda: not win.listView.isAnimating(), timeout=TOUCH_SETTLE_MS)
        shown = [card for card in _cards(win) if _on_screen(win, card)]
        assert {card.width() for card in shown} == {viewport_width}

    def test_year_returns_like_without_dragging_when_a_date_card_enters_a_dateless_list(
        self, qapp, qtbot: QtBot
    ) -> None:
        """끌기 중 날짜 카드가 모두 빠진 목록에 짧은 날짜 카드가 들어오면 끌지 않은 창처럼 연도가 돌아와야 한다.

        긴 채널 이름 날짜 카드 2장 + 날짜 없는 카드 38장 두 창 · 한 창은 끌기, 한 창은 앱이 부른 resize ·
        폭을 40씩(마지막은 최소폭) 줄여 연도가 빠진 걸음에서 멈춤 · 두 창에서 날짜 카드 2장 지움 · 「LCK」 날짜 카드 넣음
        -> 끄는 중 두 창 모두 연도 표시, 끌기 끝 뒤 새 카드 날짜 "2026. 10. 26."
        """
        dragged, plain = _window(cards=0), _window(cards=0)
        for win in (dragged, plain):
            model = win.contentManager.model
            for index in range(CARDS):
                if index < 2:
                    model.addItem(_item(index, LONG_CHANNEL))
                else:
                    model.addItem(_item(index, created=""))
            _settle()
        assert dragged.listView.showsYear() and plain.listView.showsYear(), "전제: 시작 폭은 연도"
        _begin(dragged)
        plain.resize(dragged.width(), plain.height())
        _settle()
        while plain.listView.showsYear():
            assert dragged.width() > dragged.minimumWidth(), "전제: 최소폭까지 줄이면 연도가 빠진다"
            width = max(dragged.width() - STEP, dragged.minimumWidth())
            _system_resize(dragged, width)
            plain.resize(width, plain.height())
            _settle()
        assert not dragged.listView.showsYear()
        added = []
        for win in (dragged, plain):
            win.contentManager.model.removeRows(0, 2)
            _settle()
            assert not win.listView.showsYear(), "전제: 날짜 카드가 빠져도 연도는 빠진 채다"
            item = _item(CARDS, SHORT_CHANNEL)
            win.contentManager.model.addItem(item)
            _settle()
            added.append(win.listView.widgetFor(item))
        assert dragged.resizeWatch.isResizing()
        assert plain.listView.showsYear()
        assert dragged.listView.showsYear()
        _end(dragged, qtbot)
        assert added[0].dateLabel.text() == "2026. 10. 26."
