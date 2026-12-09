"""헤더바 등록 오류 말풍선 · 등록 버튼 도는 표시 · 완료 지우기 자리 게이트 (#495 — 셸 S1 · #536 — 설계 알림 자리).

- 잘못된 URL · 조회 실패는 대화상자가 아니라 URL 칸 아래 오류 말풍선이다(#536 — 그 전에는 빨간 글 한 줄).
  포인터가 나가도 · 다른 곳을 눌러도 · 초점이 떠나도 남는다. 말풍선을 누르거나 Esc면 말풍선만 닫히고, URL 칸을
  누르면 빨간 테두리만 꺼진다. 입력을 고치거나 다시 등록하면 둘 다 사라진다(#713 — 그 전에는 초점을 따름, #611)
- 헤더바에 오류 줄 자리가 없다 — 말풍선이 떠 있어 오류가 뜨고 사라져도 목록이 움직이지 않는다
- 불러오는 동안 등록 버튼 안에 도는 표시가 있고, 버튼 폭은 그대로다
- 완료 지우기는 헤더바 2줄 오른쪽 끝이다

등록은 실제 배선(URL 칸 Enter · 등록 버튼 클릭)으로 하고, 조회 작업만 대역으로 바꾼다(네트워크 없음).
누름 · 키는 QTest로 보낸다(창의 입력 경로를 탄다).
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QFocusEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleFactory

import app.theme as theme

import app.viewmodels.content_viewmodel as content_viewmodel_module
import app.views.mainWindow as mw_mod
from app.views.mainWindow import VodDownloader
from tests.app.gui.card_helpers import hold_style
from tests.app.gui.error_tip_helpers import PressCounter, click_bubble
from tests.app.gui.active_wait import activate_and_wait


class _ControlledFetchJob(QObject):
    """끝을 테스트가 정하는 조회 작업 — `run()`은 아무것도 하지 않고, 만든 작업을 `made`에 모은다."""

    finished = Signal(object, str)
    error = Signal(str)
    made: list = []

    def __init__(self, vod_url, cookies, path) -> None:
        super().__init__()
        self.vod_url = vod_url
        _ControlledFetchJob.made.append(self)

    def run(self) -> None:
        pass


@pytest.fixture
def app_style(qapp: QApplication) -> Iterator[None]:
    """앱 스타일(`theme.build_style()`)을 세우고, 끝나면 원래 스타일 종류로 되돌린다(#717).

    macOS 기본 스타일은 layout item 여백을 위젯보다 크게 잡아 헤더 줄 높이가 달라진다.
    """
    before = qapp.style().name()
    product = hold_style(theme.build_style())
    qapp.setStyle(product)
    yield
    if before != product.name():
        qapp.setStyle(hold_style(QStyleFactory.create(before)))


@pytest.fixture
def window(
    qapp: QApplication, app_style: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[VodDownloader]:
    _ControlledFetchJob.made = []
    monkeypatch.setattr(content_viewmodel_module, "FetchJob", _ControlledFetchJob)
    popups = []
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(
            mw_mod.QMessageBox,
            name,
            lambda parent, title, text, *a, _n=name, **k: popups.append(text),
        )
    win = VodDownloader()
    assert win.saveLocations.choose(str(tmp_path))
    win.resize(win.minimumWidth() + 200, win.minimumHeight() + 200)
    win.show()
    QApplication.processEvents()
    win.popups = popups
    yield win
    win.hide()
    win.deleteLater()
    QApplication.processEvents()


def _press_enter(win, text: str) -> None:
    win.urlInput.setText(text)
    QTest.keyClick(win.urlInput, Qt.Key.Key_Return)
    QApplication.processEvents()


def _list_top(win) -> int:
    return win.listView.mapTo(win, win.listView.rect().topLeft()).y()


def _global(widget) -> QRect:
    return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())


def _click_window_at(win, widget) -> None:
    """그 위젯 가운데를 창(QWindow)에 합성 누름으로 누른다 — 실기 커서를 옮기지 않는다(safety 규칙)."""
    point = widget.mapTo(win, widget.rect().center())
    QTest.mouseClick(
        win.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point
    )
    QApplication.processEvents()


class TestErrorLine:
    def test_an_empty_url_shows_the_error_bubble_without_a_dialog(self, window) -> None:
        """URL 칸이 빈 채 Enter를 누르면 오류 말풍선에 안내가 뜨고 URL 칸이 오류 표시가 되며 대화상자는 없어야 한다."""
        _press_enter(window, "")
        assert window.registerError.isShowing()
        assert window.registerError.text() == "Please enter VOD URL."
        assert window.urlInput.property("invalid") is True
        assert window.popups == []

    def test_the_bubble_hangs_below_the_url_input_without_covering_it(self, window) -> None:
        """오류 말풍선은 URL 칸 아래(꼬리 위)에 tipGap 띄워 뜨고 URL 칸과 겹치지 않으며 면은 오류 색 묶음이어야 한다."""
        _press_enter(window, "")
        bubble = window.registerError.bubble()
        url = _global(window.urlInput)
        assert bubble.side == "below" and bubble.tone == "error"
        assert bubble.globalRect().top() == url.bottom() + 1 + theme.METRICS["tipGap"]
        assert not bubble.globalRect().intersects(url)

    def test_leaving_the_input_keeps_the_bubble(self, window) -> None:
        """오류가 뜬 뒤 포인터가 URL 칸을 나가도 오류 말풍선은 남아야 한다."""
        _press_enter(window, "")
        QApplication.sendEvent(window.urlInput, QEvent(QEvent.Type.Leave))
        QApplication.processEvents()
        assert window.registerError.isShowing()

    def test_escape_closes_the_bubble(self, window) -> None:
        """오류가 뜬 뒤 Esc를 누르면 오류 말풍선이 닫혀야 한다."""
        _press_enter(window, "")
        QTest.keyClick(window.urlInput, Qt.Key.Key_Escape)
        QApplication.processEvents()
        assert not window.registerError.isShowing()

    def test_pressing_elsewhere_keeps_the_bubble(self, window) -> None:
        """오류가 뜬 뒤 목록(URL 칸 밖)을 누르면 오류 말풍선이 남고 누름은 목록에 가야 한다(#713).

        누름 = 창(QWindow)에 보내는 합성 누름 — 실제 입력이 지나가는 자리(위젯에 바로 보내면 창을 건너뛴다)
        -> isShowing 참 · 목록 viewport 누름 1번
        """
        _press_enter(window, "")
        presses = PressCounter(window.listView.viewport())
        _click_window_at(window, window.listView.viewport())
        assert window.registerError.isShowing()
        assert presses.count == 1

    def test_pressing_inside_the_input_keeps_the_bubble(self, window) -> None:
        """오류가 뜬 뒤 URL 칸 안을 누르면 오류 말풍선이 남아야 한다(고치러 들어가는 누름)."""
        _press_enter(window, "")
        _click_window_at(window, window.urlInput)
        assert window.registerError.isShowing()

    def test_the_header_has_no_error_row(self, window) -> None:
        """헤더바 높이는 안쪽 여백 위아래 + 두 줄(바 컨트롤) + 줄 사이 간격 + 프레임 위아래 테두리여야 한다 — 오류 줄 자리가 없다.

        barPadY 8 · barControl 32 · 줄 사이 8, 테두리는 놓인 프레임에서 잰다(전역 QSS면 아래 경계선 1 -> 89,
        #536 — 프로토 헤더바와 같다)
        """
        frame = window.headerFrame
        border = frame.height() - frame.contentsRect().height()
        expected = (
            2 * theme.METRICS["barPadY"]
            + 2 * theme.METRICS["barControl"]
            + window.headerFrameLayout.spacing()
            + border
        )
        assert frame.height() == expected

    def test_the_list_does_not_move_when_the_error_appears_or_goes(self, window) -> None:
        """오류가 뜨고 사라져도 목록의 위끝 · 높이가 그대로여야 한다(줄 자리를 늘 잡아 둔다)."""
        before = (_list_top(window), window.listView.height())
        _press_enter(window, "")
        shown = (_list_top(window), window.listView.height())
        window.urlInput.setText("h")
        QApplication.processEvents()
        after = (_list_top(window), window.listView.height())
        assert before == shown == after

    def test_editing_the_input_clears_the_error(self, window) -> None:
        """오류가 뜬 뒤 URL 칸에 글을 넣으면 오류 말풍선이 닫히고 URL 칸 오류 표시가 꺼져야 한다."""
        _press_enter(window, "")
        QTest.keyClicks(window.urlInput, "h")
        QApplication.processEvents()
        assert not window.registerError.isShowing()
        assert window.registerError.text() == ""
        assert not window.urlInput.property("invalid")

    def test_a_fetch_failure_shows_the_reason_and_the_url_in_the_bubble(self, window) -> None:
        """조회가 실패하면 조회 중 카드가 빠지고 오류 말풍선에 「까닭 · 주소」가 뜨며 대화상자는 없어야 한다."""
        url = "https://chzzk.naver.com/video/404"
        _press_enter(window, url)
        assert window.contentManager.model.rowCount() == 1, "전제: 조회 중 카드가 생겨야 한다"
        _ControlledFetchJob.made[-1].error.emit(f"{url}\nVideo not found")
        QApplication.processEvents()
        assert window.contentManager.model.rowCount() == 0
        assert window.registerError.text() == f"Video not found · {url}"
        assert window.popups == []

    def test_a_vanished_location_shows_the_error_bubble(self, window, tmp_path) -> None:
        """고른 저장 위치가 사라진 뒤 등록하면 오류 말풍선에 「Path does not exist.」가 떠야 한다."""
        gone = tmp_path / "분리"
        gone.mkdir()
        assert window.saveLocations.choose(str(gone))
        gone.rmdir()
        _press_enter(window, "https://chzzk.naver.com/video/1")
        assert window.registerError.text() == "Path does not exist."
        assert window.contentManager.model.rowCount() == 0

    def test_a_long_error_wraps_in_the_bubble_without_widening_the_window(self, window) -> None:
        """아주 긴 오류 글이 떠도 창 최소폭 · 콘텐츠 최소폭이 그대로이고, 말풍선은 폭 상한 안에서 전문을 보여야 한다.

        주소 = 빈칸 없는 400자 -> 말풍선 몸통 폭 ≤ tipMaxWidth + 안쪽 여백 · 테두리, 그린 글 = 전문
        """
        base = window.contentColumn.minimumSizeHint().width()
        long_url = "https://chzzk.naver.com/video/" + "9" * 400
        _press_enter(window, long_url)
        _ControlledFetchJob.made[-1].error.emit(f"{long_url}\nVideo not found")
        QApplication.processEvents()
        assert window.contentColumn.minimumSizeHint().width() == base
        bubble = window.registerError.bubble()
        limit = theme.METRICS["tipMaxWidth"] + 2 * theme.METRICS["tipPadX"] + 2
        assert bubble.bodyRect().width() <= limit
        assert bubble.shownText() == f"Video not found · {long_url}"


def _focus_url(qtbot: QtBot, win: VodDownloader) -> None:
    """창을 활성으로 하고 URL 칸에 Tab 초점을 준다."""
    activate_and_wait(qtbot, win, 3000)
    win.urlInput.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(win.urlInput.hasFocus, timeout=3000)


def _error_shown_with_focus(qtbot: QtBot, win: VodDownloader) -> None:
    """URL 칸에 초점을 둔 채 빈 칸 Enter로 오류를 띄운다."""
    _focus_url(qtbot, win)
    _press_enter(win, "")
    assert win.registerError.isShowing(), "전제: 오류 말풍선이 떴다"
    assert win.urlInput.hasFocus(), "전제: 초점이 URL 칸에 있다"


class TestErrorStaysUntilPressed:
    """오류 말풍선은 누르거나 Esc로만 닫히고, 빨간 테두리는 URL 칸을 누르면 꺼진다(#713)."""

    def test_focus_leaving_the_input_keeps_the_bubble_and_border(
        self, qtbot: QtBot, window: VodDownloader
    ) -> None:
        """오류가 뜬 뒤 초점이 목록으로 가도 말풍선 · 빨간 테두리가 남아야 한다.

        URL 칸 초점 · 빈 칸 Enter → 목록에 Tab 초점 -> isShowing 참 · invalid 참
        """
        _error_shown_with_focus(qtbot, window)
        window.listView.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        assert not window.urlInput.hasFocus(), "전제: 초점이 URL 칸을 떠났다"
        assert window.registerError.isShowing()
        assert window.urlInput.property("invalid") is True

    def test_pressing_elsewhere_keeps_the_red_border(
        self, qtbot: QtBot, window: VodDownloader
    ) -> None:
        """오류가 뜬 뒤 목록을 누르면 말풍선 · 빨간 테두리가 남아야 한다.

        누름 = 창(QWindow)에 합성 누름 -> isShowing 참 · invalid 참
        """
        _error_shown_with_focus(qtbot, window)
        _click_window_at(window, window.listView.viewport())
        assert window.registerError.isShowing()
        assert window.urlInput.property("invalid") is True

    def test_pressing_the_input_turns_off_only_the_border(
        self, qtbot: QtBot, window: VodDownloader
    ) -> None:
        """오류가 뜬 뒤 URL 칸을 한 번 누르면 빨간 테두리는 꺼지고 말풍선은 남아야 한다.

        빈 칸 Enter → URL 칸 가운데에 창 합성 누름 -> invalid 거짓 · isShowing 참 · hasError 참
        """
        _error_shown_with_focus(qtbot, window)
        _click_window_at(window, window.urlInput)
        assert window.urlInput.property("invalid") is False
        assert window.registerError.isShowing()
        assert window.registerError.hasError()

    def test_pressing_the_bubble_closes_it_for_good(
        self, qtbot: QtBot, window: VodDownloader
    ) -> None:
        """말풍선을 누르면 닫히고 빨간 테두리는 남으며, 초점이 떠났다 돌아와도 다시 뜨지 않아야 한다.

        말풍선 몸통 가운데에 창 합성 누름 -> isShowing 거짓 · invalid 참,
        목록 초점 → URL 칸 초점 -> isShowing 거짓
        """
        _error_shown_with_focus(qtbot, window)
        click_bubble(window, window.registerError)
        assert not window.registerError.isShowing()
        assert window.urlInput.property("invalid") is True
        window.listView.setFocus(Qt.FocusReason.TabFocusReason)
        window.urlInput.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        assert not window.registerError.isShowing()

    def test_escape_closes_the_bubble_for_good_and_keeps_the_border(
        self, qtbot: QtBot, window: VodDownloader
    ) -> None:
        """Esc는 말풍선만 닫고 빨간 테두리를 남기며, 초점이 떠났다 돌아와도 말풍선이 다시 뜨지 않아야 한다.

        Esc -> isShowing 거짓 · invalid 참, 목록 초점 → URL 칸 초점 -> isShowing 거짓
        """
        _error_shown_with_focus(qtbot, window)
        QTest.keyClick(window.urlInput, Qt.Key.Key_Escape)
        QApplication.processEvents()
        assert not window.registerError.isShowing()
        assert window.urlInput.property("invalid") is True
        window.listView.setFocus(Qt.FocusReason.TabFocusReason)
        window.urlInput.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        assert not window.registerError.isShowing()

    def test_editing_after_the_bubble_closed_clears_both(
        self, qtbot: QtBot, window: VodDownloader
    ) -> None:
        """말풍선을 눌러 닫은 뒤 입력을 고치면 빨간 테두리 · 오류가 함께 지워져야 한다.

        말풍선 누름 → URL 칸에 글 "h" -> isShowing 거짓 · invalid 거짓 · hasError 거짓
        """
        _error_shown_with_focus(qtbot, window)
        click_bubble(window, window.registerError)
        QTest.keyClicks(window.urlInput, "h")
        QApplication.processEvents()
        assert not window.registerError.isShowing()
        assert not window.urlInput.property("invalid")
        assert not window.registerError.hasError()

    def test_registering_again_clears_the_error_left_by_a_failed_fetch(
        self, window: VodDownloader
    ) -> None:
        """조회 실패 오류가 빈 URL 칸에 남은 채 주소를 다시 등록하면 말풍선 · 빨간 테두리가 없어야 한다.

        등록 "…/404" → 조회 실패(칸은 이미 비었음) → 등록 요청 시그널로 "…/2" 등록
        -> isShowing 거짓 · invalid 거짓 · hasError 거짓
        """
        url = "https://chzzk.naver.com/video/404"
        _press_enter(window, url)
        _ControlledFetchJob.made[-1].error.emit(f"{url}\nVideo not found")
        QApplication.processEvents()
        assert window.registerError.isShowing(), "전제: 조회 실패 오류가 떴다"
        assert window.urlInput.text() == "", "전제: URL 칸이 비었다"
        window.contentManager.fetchRequested.emit("https://chzzk.naver.com/video/2")
        QApplication.processEvents()
        assert len(_ControlledFetchJob.made) == 2, "전제: 두 번째 조회가 시작됐다"
        assert not window.registerError.isShowing()
        assert not window.urlInput.property("invalid")
        assert not window.registerError.hasError()

    def test_window_activation_changes_do_not_hide_it(
        self, qtbot: QtBot, window: VodDownloader
    ) -> None:
        """창 활성 변화로 오는 초점 나감(ActiveWindowFocusReason)에는 말풍선이 그대로여야 한다.

        URL 칸에 FocusOut(ActiveWindowFocusReason) 보냄 -> isShowing 참
        """
        _error_shown_with_focus(qtbot, window)
        QApplication.sendEvent(
            window.urlInput,
            QFocusEvent(QEvent.Type.FocusOut, Qt.FocusReason.ActiveWindowFocusReason),
        )
        QApplication.processEvents()
        assert window.registerError.isShowing()


class TestErrorBubbleInTheWindow:
    def test_the_error_bubble_is_a_child_of_the_main_window(self, window) -> None:
        """오류 말풍선은 따로 뜬 창이 아니라 본 창의 자식 위젯이어야 한다 — 본 창과 함께 뒤로 간다."""
        _press_enter(window, "")
        bubble = window.registerError.bubble()
        assert bubble.isVisible()
        assert not bubble.isWindow()
        assert bubble.window() is window
        assert bubble not in QApplication.topLevelWidgets()

    def test_it_stays_inside_the_window_on_top_of_its_siblings(self, window) -> None:
        """오류 말풍선은 창 안에 있고, 레이아웃에 들지 않으며, 형제 위젯 가운데 맨 위(겹쳐 그림)여야 한다."""
        _press_enter(window, "")
        bubble = window.registerError.bubble()
        assert _global(window).contains(bubble.globalRect())
        assert window.layout().indexOf(bubble) == -1
        siblings = [w for w in bubble.parentWidget().children() if w.isWidgetType()]
        assert siblings[-1] is bubble

    def test_minimizing_hides_it_and_restoring_brings_it_back(self, window) -> None:
        """오류가 뜬 채 본 창을 최소화하면 말풍선이 따로 남지 않고, 다시 띄우면 같은 오류가 다시 보여야 한다.

        최소화는 닫는 조건(입력 고침 · Esc · 다른 곳 누름)이 아니다 — 오류는 그대로 남아 있다
        """
        _press_enter(window, "")
        window.showMinimized()
        QApplication.processEvents()
        assert window.isMinimized(), "전제: 창이 최소화됐다"
        visible = [w for w in QApplication.topLevelWidgets() if w.isVisible() and w is not window]
        assert window.registerError.bubble() not in visible
        assert window.registerError.bubble().window() is window
        window.showNormal()
        QApplication.processEvents()
        assert window.registerError.isShowing()
        assert window.registerError.text() == "Please enter VOD URL."


class TestBusyIndicator:
    def test_the_add_button_spins_while_loading_and_keeps_its_width(self, window) -> None:
        """등록한 조회가 끝나기 전에는 등록 버튼이 도는 상태이고, 끝나면 멈추며 폭은 내내 같아야 한다."""
        width = window.fetchButton.width()
        assert not window.fetchButton.isBusy()
        _press_enter(window, "https://chzzk.naver.com/video/1")
        assert window.fetchButton.isBusy()
        assert window.fetchButton.width() == width
        _ControlledFetchJob.made[-1].error.emit("https://chzzk.naver.com/video/1\nVideo not found")
        QApplication.processEvents()
        assert not window.fetchButton.isBusy()
        assert window.fetchButton.width() == width

    def test_it_spins_until_the_last_of_several_fetches_ends(self, window) -> None:
        """조회 둘을 등록하면 첫 조회가 끝나도 돌고, 둘째까지 끝나야 멈춰야 한다."""
        _press_enter(window, "https://chzzk.naver.com/video/1")
        _press_enter(window, "https://chzzk.naver.com/video/2")
        first, second = _ControlledFetchJob.made[-2:]
        first.error.emit("u1\nVideo not found")
        QApplication.processEvents()
        assert window.fetchButton.isBusy()
        second.error.emit("u2\nVideo not found")
        QApplication.processEvents()
        assert not window.fetchButton.isBusy()


class TestSelectButtonPlace:
    def test_select_button_is_the_last_item_of_the_second_line(self, window) -> None:
        """선택 버튼은 헤더바 2줄 마지막 항목(오른쪽 묶음의 끝)이고 하단바에는 없어야 한다(#561 · #651)."""
        line = window.filterRowLayout
        tools = line.itemAt(line.count() - 1).layout()
        assert tools is window.viewToolsLayout
        assert tools.itemAt(tools.count() - 1).widget() is window.selectButton
        assert not window.infoFrame.isAncestorOf(window.selectButton)

    def test_its_right_edge_lines_up_with_the_add_button(self, window) -> None:
        """선택 버튼의 오른쪽 끝은 1줄 VOD 추가의 오른쪽 끝과 같아야 한다(헤더바 안쪽 오른쪽 끝)."""

        def right(widget) -> int:
            return widget.mapTo(window, widget.rect().topRight()).x()

        assert window.selectButton.isVisible()
        assert right(window.selectButton) == right(window.fetchButton)
