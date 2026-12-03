"""헤더바 상태 필터 선택 칸 — 고르기 · 개수 · 필터 강조 · 실패 줄 색 · 카드 추가에도 필터 그대로 · 키보드 (#710).

메인 창을 띄우고 실제 배선을 탄다 — 메뉴는 `ChoiceCombo` 메뉴의 항목을 `trigger`하고, 카드 추가는 URL 칸 ·
「+」 버튼으로 한다(조회 작업은 아무것도 하지 않는 대역). 키보드는 선택 칸에 키 이벤트를 보낸다.
"""

from collections.abc import Iterator
from typing import Never

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

import app.theme as theme
import app.viewmodels.content_viewmodel as content_viewmodel_module
import CVDv2 as main_module
from app.viewmodels.card_order import FILTER_KEYS
from app.viewmodels.data import ContentItem
from app.views.mainWindow import VodDownloader
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import hold_style
from tests.app.gui.filter_pick import pick_status

SLACK = 24  # 색이 같다고 보는 한도 — 세 채널 차의 합
ACTIVE_WAIT_MS = 3000  # 창 활성 · 초점을 기다리는 한도(ms)


class _IdleFetchJob:
    """아무것도 하지 않는 조회 작업 — 등록한 카드는 조회 중으로 남는다(네트워크 없음)."""

    def __init__(self, *args: object) -> None:
        class _Signals(QObject):
            finished = Signal(object, str)
            error = Signal(str)

        self._signals = _Signals()
        self.finished = self._signals.finished
        self.error = self._signals.error

    def run(self) -> None:
        pass


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 썸네일 · 크기 조회 · 영상 정보 조회가 실네트워크에 나가지 않게 막는다."""

    class _FailingSession:
        def head(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.widgets.widget.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr(content_viewmodel_module, "FetchJob", _IdleFetchJob)


@pytest.fixture
def window(qapp: QApplication, tmp_path) -> Iterator[VodDownloader]:
    win = VodDownloader()
    assert win.saveLocations.choose(str(tmp_path))
    yield win
    win.hide()
    win.deleteLater()
    QApplication.processEvents()


def _item(title: str) -> ContentItem:
    metadata = {
        "title": title,
        "category": "",
        "channelName": "채널",
        "createdDate": "",
        "duration": 60,
    }
    return ContentItem("https://chzzk.naver.com/video/1", metadata, [], None, "", "", "video", None)


def _add(win: VodDownloader, *states: DownloadState) -> list[ContentItem]:
    items = []
    for n, state in enumerate(states):
        item = _item(f"카드 {n}")
        item.downloadState = state
        win.contentManager.model.addItem(item)
        items.append(item)
    QApplication.processEvents()
    return items


def _register(win: VodDownloader) -> ContentItem:
    """URL 칸에 주소를 넣고 「+」를 눌러 카드를 하나 등록하고 그 카드를 돌려준다."""
    model = win.contentManager.model
    before = model.rowCount()
    win.urlInput.setText("https://chzzk.naver.com/video/99")
    win.fetchButton.click()
    QApplication.processEvents()
    assert model.rowCount() == before + 1, "전제: 카드가 하나 늘었다"
    return model.itemAt(model.rowCount() - 1)


def _shown(win: VodDownloader, item: ContentItem) -> bool:
    return win.listView.widgetFor(item).isVisibleTo(win.listView)


class TestChoosing:
    def test_closed_text_is_the_chosen_state_and_its_count(self, window: VodDownloader) -> None:
        """닫힌 칸 글은 고른 상태 이름과 그 상태의 카드 수여야 한다.

        대기 2 · 완료 1 -> 처음 「All 3」, 완료 고름 -> 「Finished 1」
        """
        D = DownloadState
        _add(window, D.WAITING, D.WAITING, D.FINISHED)
        assert window.statusFilter.currentText() == "All 3"
        pick_status(window, "finished")
        assert window.statusFilter.currentText() == "Finished 1"

    def test_the_menu_lists_every_state_with_its_count(self, window: VodDownloader) -> None:
        """펼친 메뉴는 상태마다 「이름 개수」 한 줄이고 고른 줄에만 표시가 있어야 한다.

        대기 2 · 완료 1 -> 메뉴 줄 [All 3, Waiting 2, In progress 0, Paused 0, Finished 1, Failed 0], 표시 = 0번 줄
        """
        D = DownloadState
        _add(window, D.WAITING, D.WAITING, D.FINISHED)
        combo = window.statusFilter
        combo.showPopup()
        QApplication.processEvents()
        try:
            menu = combo.menuWidget
            assert menu.isVisible(), "전제: 메뉴가 열렸다"
            assert [action.text() for action in menu.choices()] == [
                "All 3",
                "Waiting 2",
                "In progress 0",
                "Paused 0",
                "Finished 1",
                "Failed 0",
            ]
            assert menu.markedKeys() == [0]
        finally:
            combo.hidePopup()
            QApplication.processEvents()

    def test_picking_a_state_filters_the_list(self, window: VodDownloader) -> None:
        """메뉴에서 실패를 고르면 실패 카드만 보이고 뷰모델 필터가 실패여야 한다."""
        D = DownloadState
        waiting, failed = _add(window, D.WAITING, D.FAILED)
        pick_status(window, "failed")
        assert window.contentManager.order.filterKey() == "failed"
        assert _shown(window, failed) and not _shown(window, waiting)

    def test_counts_follow_a_state_change_without_moving_the_choice(
        self, window: VodDownloader
    ) -> None:
        """대기를 고른 채 대기 카드가 완료로 바뀌면 닫힌 칸 글은 「Waiting 0」이고 고른 상태는 대기여야 한다.

        대기 1, 대기 고름 -> 카드 상태 FINISHED + 갱신 알림 -> 「Waiting 0」, filterKey == "waiting"
        """
        (item,) = _add(window, DownloadState.WAITING)
        pick_status(window, "waiting")
        item.downloadState = DownloadState.FINISHED
        window.contentManager.model.notifyChanged(item)
        QApplication.processEvents()
        assert window.statusFilter.currentText() == "Waiting 0"
        assert window.statusFilter.filterKey() == "waiting"


class TestFilteredMark:
    def test_the_filtered_property_is_set_only_while_not_all(self, window: VodDownloader) -> None:
        """「전체」면 `filtered` 속성이 거짓, 다른 상태를 고르면 참, 「전체」로 돌아오면 거짓이어야 한다."""
        combo = window.statusFilter
        assert combo.property("filtered") is False
        pick_status(window, "waiting")
        assert combo.property("filtered") is True
        pick_status(window, "all")
        assert combo.property("filtered") is False


@pytest.fixture(params=["dark", "light"])
def scheme(qapp: QApplication, request: pytest.FixtureRequest) -> Iterator[str]:
    """앱 스타일 · 실제 QSS를 그 테마로 건다. 끝에 다크 · 빈 QSS로 되돌린다."""
    theme.set_color_scheme(request.param)
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield request.param
    qapp.setStyleSheet("")
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


def _gap(a: QColor, b: QColor) -> int:
    return abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue())


def _edge_and_ink(combo: QWidget) -> tuple[QColor, QColor]:
    """칸 왼쪽 변 세로 가운데 화소와, 글 자리에서 칸 면과 가장 먼 화소(글 잉크)."""
    image = combo.grab().toImage()
    ratio = image.devicePixelRatio()

    def at(x: int, y: int) -> QColor:
        return image.pixelColor(int(x * ratio), int(y * ratio))

    middle = combo.height() // 2
    face = at(4, middle)
    edge = at(0, middle)
    caret = combo.caretRect().left()
    ink = max(
        (at(x, y) for x in range(3, caret - 2) for y in range(3, combo.height() - 3)),
        key=lambda colour: _gap(colour, face),
    )
    return edge, ink


class TestFilteredLook:
    def test_a_filter_paints_only_the_text_in_accent(
        self, window: VodDownloader, scheme: str
    ) -> None:
        """대기를 고르면 초점 없는 칸의 테두리는 fieldEdge 그대로이고 글 잉크는 text보다 accentHover에 가까워야 한다.

        창 폭 = 최소폭 + 400, 포인터 · 초점 없음 -> 왼쪽 변 세로 가운데 화소 · 글 자리에서 면과 가장 먼 화소
        """
        window.resize(window.minimumWidth() + 400, 600)
        window.show()
        QApplication.processEvents()
        combo = window.statusFilter
        assert combo.isVisible() and not combo.hasFocus(), "전제: 보이고 초점이 없다"
        tokens = theme.current_tokens()
        edge_colour, accent_text, text = (
            QColor(tokens[k]) for k in ("fieldEdge", "accentHover", "text")
        )
        _edge, ink = _edge_and_ink(combo)
        assert _gap(ink, text) < _gap(ink, accent_text), f"{scheme} 전체: 글 {ink.name()}"
        pick_status(window, "waiting")
        edge, ink = _edge_and_ink(combo)
        assert _gap(edge, edge_colour) <= SLACK, f"{scheme} 대기: 테두리 {edge.name()}"
        assert _gap(ink, accent_text) < _gap(ink, text), f"{scheme} 대기: 글 {ink.name()}"


def _focus_by(window: VodDownloader, qtbot, reason: Qt.FocusReason) -> None:
    """창을 띄우고 활성이 된 뒤 상태 필터에 `reason` 까닭의 초점을 준다."""
    window.resize(window.minimumWidth() + 400, 600)
    window.show()

    def ready() -> bool:
        if not window.isActiveWindow():
            window.activateWindow()
            return False
        window.statusFilter.setFocus(reason)
        return window.statusFilter.hasFocus()

    qtbot.waitUntil(ready, timeout=ACTIVE_WAIT_MS)
    QApplication.processEvents()


class TestFilteredBorder:
    def test_a_filtered_field_with_keyboard_focus_has_the_accent_border(
        self, window: VodDownloader, scheme: str, qtbot
    ) -> None:
        """대기를 고른 칸에 Tab 까닭 초점이 오면 테두리가 accent여야 한다.

        대기 고름 -> setFocus(TabFocusReason) -> 왼쪽 변 ≈ accent
        """
        pick_status(window, "waiting")
        _focus_by(window, qtbot, Qt.FocusReason.TabFocusReason)
        edge, _ink = _edge_and_ink(window.statusFilter)
        accent = QColor(theme.current_tokens()["accent"])
        assert _gap(edge, accent) <= SLACK, f"{scheme}: 테두리 {edge.name()}"

    def test_a_filtered_field_with_mouse_focus_keeps_the_plain_border(
        self, window: VodDownloader, scheme: str, qtbot
    ) -> None:
        """대기를 고른 칸에 마우스 까닭 초점이 오면 테두리가 fieldEdge여야 한다.

        대기 고름 -> setFocus(MouseFocusReason), 포인터 없음 -> 왼쪽 변 ≈ fieldEdge
        """
        pick_status(window, "waiting")
        _focus_by(window, qtbot, Qt.FocusReason.MouseFocusReason)
        edge, _ink = _edge_and_ink(window.statusFilter)
        plain = QColor(theme.current_tokens()["fieldEdge"])
        assert _gap(edge, plain) <= SLACK, f"{scheme}: 테두리 {edge.name()}"

    def test_a_filtered_field_has_the_accent_border_while_open(
        self, window: VodDownloader, scheme: str
    ) -> None:
        """대기를 고른 칸은 초점 없이 펼친 동안 테두리가 accent여야 한다.

        대기 고름, 초점 없음 -> showPopup(메뉴 보임) -> 왼쪽 변 ≈ accent
        """
        window.resize(window.minimumWidth() + 400, 600)
        window.show()
        QApplication.processEvents()
        pick_status(window, "waiting")
        combo = window.statusFilter
        combo.showPopup()
        QApplication.processEvents()
        try:
            assert combo.isPopupVisible(), "전제: 메뉴가 열렸다"
            edge, _ink = _edge_and_ink(combo)
        finally:
            combo.hidePopup()
            QApplication.processEvents()
        accent = QColor(theme.current_tokens()["accent"])
        assert _gap(edge, accent) <= SLACK, f"{scheme}: 테두리 {edge.name()}"


def _failed_row_ink(combo: QWidget) -> QColor:
    """펼친 메뉴의 「실패」 줄 이름 자리에서 메뉴 면과 가장 먼 화소(글 잉크)."""
    menu = combo.menuWidget
    action = next(a for a in menu.choices() if a.data() == FILTER_KEYS.index("failed"))
    assert menu.activeAction() is not action, "전제: 실패 줄에 호버 면이 없다"
    image = menu.grab().toImage()
    ratio = image.devicePixelRatio()
    face = QColor(theme.current_tokens()["surface"])
    rect = menu.actionGeometry(action)
    left = menu.textLeft()
    return max(
        (
            image.pixelColor(int(x * ratio), int(y * ratio))
            for x in range(left, rect.right() - 2)
            for y in range(rect.top() + 2, rect.bottom() - 1)
        ),
        key=lambda colour: _gap(colour, face),
    )


class TestFailedRow:
    def _open(self, window: VodDownloader) -> None:
        window.resize(window.minimumWidth() + 400, 600)
        window.show()
        QApplication.processEvents()
        window.statusFilter.showPopup()
        QApplication.processEvents()
        assert window.statusFilter.isPopupVisible(), "전제: 메뉴가 열렸다"

    def test_the_failed_row_is_in_the_failed_colour_with_failures(
        self, window: VodDownloader, scheme: str
    ) -> None:
        """실패 카드가 있으면 펼친 메뉴의 「실패」 줄 글 잉크가 text보다 stateFailed에 가까워야 한다.

        대기 1 · 실패 1, 「전체」 고름 -> 메뉴 펼침 -> 실패 줄 이름 자리의 글 잉크
        """
        D = DownloadState
        _add(window, D.WAITING, D.FAILED)
        self._open(window)
        try:
            ink = _failed_row_ink(window.statusFilter)
        finally:
            window.statusFilter.hidePopup()
            QApplication.processEvents()
        tokens = theme.current_tokens()
        failed, text = QColor(tokens["stateFailed"]), QColor(tokens["text"])
        assert _gap(ink, failed) < _gap(ink, text), f"{scheme}: 글 {ink.name()}"

    def test_the_failed_row_is_in_the_text_colour_without_failures(
        self, window: VodDownloader, scheme: str
    ) -> None:
        """실패 카드가 없으면 펼친 메뉴의 「실패」 줄 글 잉크가 stateFailed보다 text에 가까워야 한다.

        대기 1, 「전체」 고름 -> 메뉴 펼침 -> 실패 줄 이름 자리의 글 잉크
        """
        _add(window, DownloadState.WAITING)
        self._open(window)
        try:
            ink = _failed_row_ink(window.statusFilter)
        finally:
            window.statusFilter.hidePopup()
            QApplication.processEvents()
        tokens = theme.current_tokens()
        failed, text = QColor(tokens["stateFailed"]), QColor(tokens["text"])
        assert _gap(ink, text) < _gap(ink, failed), f"{scheme}: 글 {ink.name()}"

    def test_a_failure_while_open_turns_the_failed_row_to_the_failed_colour(
        self, window: VodDownloader
    ) -> None:
        """메뉴를 펼친 채 대기 카드가 실패로 바뀌면 「실패」 줄이 「Failed 1」이고 글 잉크가 stateFailed 쪽이어야 한다.

        대기 1, 메뉴 펼침 -> 카드 상태 FAILED + 갱신 알림 -> 실패 줄 글 「Failed 1」 · 글 잉크
        """
        (item,) = _add(window, DownloadState.WAITING)
        self._open(window)
        combo = window.statusFilter
        try:
            item.downloadState = DownloadState.FAILED
            window.contentManager.model.notifyChanged(item)
            QApplication.processEvents()
            action = next(
                a for a in combo.menuWidget.choices() if a.data() == FILTER_KEYS.index("failed")
            )
            shown = action.text()
            ink = _failed_row_ink(combo)
        finally:
            combo.hidePopup()
            QApplication.processEvents()
        tokens = theme.current_tokens()
        failed, text = QColor(tokens["stateFailed"]), QColor(tokens["text"])
        assert shown == "Failed 1"
        assert _gap(ink, failed) < _gap(ink, text), f"글 {ink.name()}"


class TestAddingKeepsTheFilter:
    def test_a_card_hidden_by_the_filter_keeps_the_filter(self, window: VodDownloader) -> None:
        """완료를 고른 채 카드를 등록하면 필터는 완료 그대로이고 새 카드는 숨어야 한다.

        완료 1, 완료 고름 -> URL 넣고 「+」(새 카드는 조회 중 = 대기 칸) -> filterKey "finished", 닫힌 칸
        「Finished 1」, filtered 참, 새 카드 숨음
        """
        _add(window, DownloadState.FINISHED)
        pick_status(window, "finished")
        added = _register(window)
        assert window.contentManager.order.filterKey() == "finished"
        assert window.statusFilter.currentText() == "Finished 1"
        assert window.statusFilter.property("filtered") is True
        assert not _shown(window, added)

    def test_a_card_the_filter_shows_keeps_the_filter(self, window: VodDownloader) -> None:
        """대기를 고른 채 카드를 등록하면 필터는 대기 그대로이고 새 카드가 보여야 한다.

        대기 1, 대기 고름 -> URL 넣고 「+」 -> filterKey "waiting", 닫힌 칸 「Waiting 2」, 새 카드 보임
        """
        _add(window, DownloadState.WAITING)
        pick_status(window, "waiting")
        added = _register(window)
        assert window.contentManager.order.filterKey() == "waiting"
        assert window.statusFilter.currentText() == "Waiting 2"
        assert _shown(window, added)

    def test_undoing_a_removal_keeps_the_filter(self, window: VodDownloader) -> None:
        """완료를 고른 채 대기 카드를 지우고 되살리면 필터는 완료 그대로여야 한다.

        대기 1 · 완료 1, 완료 고름 -> 대기 카드 지우기 -> 되살리기 -> filterKey "finished", 대기 카드 숨음
        """
        D = DownloadState
        waiting, _finished = _add(window, D.WAITING, D.FINISHED)
        pick_status(window, "finished")
        manager = window.contentManager
        manager.removeItems([waiting])
        QApplication.processEvents()
        manager.undoRemove()
        QApplication.processEvents()
        assert manager.model.getRow(waiting) is not None, "전제: 되살아났다"
        assert manager.order.filterKey() == "finished"
        assert not _shown(window, waiting)


class TestKeyboard:
    @pytest.fixture
    def focused(self, window: VodDownloader, qtbot) -> VodDownloader:
        """창을 띄우고 상태 필터에 Tab 까닭 초점을 둔다."""
        window.show()

        def ready() -> bool:
            if not window.isActiveWindow():
                window.activateWindow()
                return False
            window.statusFilter.setFocus(Qt.FocusReason.TabFocusReason)
            return window.statusFilter.hasFocus()

        qtbot.waitUntil(ready, timeout=ACTIVE_WAIT_MS)
        return window

    def test_arrow_down_on_the_closed_field_picks_the_next_state(
        self, focused: VodDownloader
    ) -> None:
        """닫힌 칸에서 ↓를 누르면 다음 줄(대기)이 골라지고 뷰모델 필터가 대기여야 한다."""
        QTest.keyClick(focused.statusFilter, Qt.Key.Key_Down)
        QApplication.processEvents()
        assert focused.contentManager.order.filterKey() == "waiting"
        assert focused.statusFilter.property("filtered") is True

    @pytest.mark.parametrize("key", [Qt.Key.Key_F4, Qt.Key.Key_Space])
    def test_the_open_key_opens_the_menu(self, focused: VodDownloader, key: Qt.Key) -> None:
        """닫힌 칸에서 F4 · Space를 누르면 메뉴가 열려야 한다."""
        combo = focused.statusFilter
        QTest.keyClick(combo, key)
        QApplication.processEvents()
        try:
            assert combo.isPopupVisible()
        finally:
            combo.hidePopup()
            QApplication.processEvents()

    def test_f4_again_closes_the_menu_and_keeps_the_filter(self, focused: VodDownloader) -> None:
        """F4로 연 메뉴에서 ↓ 뒤 F4를 다시 누르면 메뉴가 닫히고 필터는 전체 그대로여야 한다."""
        combo = focused.statusFilter
        QTest.keyClick(combo, Qt.Key.Key_F4)
        QApplication.processEvents()
        assert combo.isPopupVisible(), "전제: 메뉴가 열렸다"
        QTest.keyClick(combo.menuWidget, Qt.Key.Key_Down)
        QTest.keyClick(combo.menuWidget, Qt.Key.Key_F4)
        QApplication.processEvents()
        assert not combo.isPopupVisible()
        assert focused.contentManager.order.filterKey() == "all"

    def test_space_in_the_open_menu_picks_the_highlighted_state(
        self, focused: VodDownloader
    ) -> None:
        """Space로 연 메뉴에서 ↓ 뒤 Space를 누르면 대기가 골라지고 메뉴가 닫혀야 한다."""
        combo = focused.statusFilter
        QTest.keyClick(combo, Qt.Key.Key_Space)
        QApplication.processEvents()
        assert combo.isPopupVisible(), "전제: 메뉴가 열렸다"
        QTest.keyClick(combo.menuWidget, Qt.Key.Key_Down)
        QTest.keyClick(combo.menuWidget, Qt.Key.Key_Space)
        QApplication.processEvents()
        assert not combo.isPopupVisible()
        assert focused.contentManager.order.filterKey() == "waiting"
