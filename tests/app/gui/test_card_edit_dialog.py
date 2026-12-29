"""카드 편집 창 — 여는 길 · 한 번에 쓰는 저장 · 취소 · 구간 초안 · 해상도 (#545 · #550).

실제 메인 창 배선을 탄다(✎ 버튼 · 카드 더블 클릭 → 목록 → 메인 창 → 편집 창). 네트워크는 타지 않는다 —
카드의 해상도 크기 조회는 막혀 「확인 중...」으로 남고, 크기가 필요한 테스트는 조회 결과 신호를 직접 낸다.
구간 창의 기준값 조회는 대역(`basis`)이다.
"""

import os
import threading
from collections.abc import Callable, Iterator

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QStyle

import app.views.card_edit_dialog as dialog_mod
import app.widgets.card_list as view_module
from app.viewmodels.content_item import SECTION_CHECK_UNVERIFIED, ContentItem
from app.views.card_edit_dialog import CardEditDialog
from app.views.main_window import VodDownloader
from app.widgets.choice_combo import ChoiceCombo
from app.widgets.header_controls import ChoiceMenu
from core.models.download_state import DownloadState
from core.models.plan import TimeRange
from app.widgets import tip_bubble
from tests.app.gui.card_helpers import bubble_text_for, enter, shown, qt_tooltip_shown
from tests.app.gui.mouse_buttons import double_click
from tests.app.gui.test_section_editor import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    _apply_production_qss,
    _destroy_windows,
    _make_item,
    _no_network,
    _pump,
    basis,
    open_window,
    press_ok,
    set_rows,
    started,
)
from tests.app.gui.window_resize import resize_synced

STATES = (
    DownloadState.WAITING,
    DownloadState.RUNNING,
    DownloadState.PAUSED,
    DownloadState.FINISHED,
    DownloadState.FAILED,
)
IDS = [s.name for s in STATES]


def _window(tmp_path, *items: ContentItem) -> VodDownloader:
    return open_window(tmp_path, *items)


def _hover(card) -> None:
    """카드에 들어감 이벤트를 보낸다 — 카드 버튼은 호버 때만 보인다(#550). 포인터는 옮기지 않는다."""
    center = QPointF(card.rect().center())
    QApplication.sendEvent(card, QEnterEvent(center, center, card.mapToGlobal(center)))
    _pump()


def _open(win: VodDownloader, item: ContentItem) -> CardEditDialog:
    """카드에 호버해 ✎를 실제로 눌러 편집 창을 연다.

    누르는 동안 앱의 포인터 밑 위젯을 그 카드로 둔다 — 합성 들어감과 맞춘다. 등록 뒤 늦게 온 조회 결과가 목록의
    호버 다시 맞추기를 걸어 두면, 실제 포인터 밑(카드 밖)으로 호버가 꺼져 ✎가 숨는다(#648 macOS CI).
    """
    card = win.listView.widgetFor(item)
    under_pointer = view_module.widget_under_pointer
    view_module.widget_under_pointer = lambda: card
    try:
        _hover(card)
        assert card.editButton.isVisible(), "전제: 호버한 대기 카드에 ✎가 보인다"
        QTest.mouseClick(card.editButton, Qt.MouseButton.LeftButton)
        _pump()
    finally:
        view_module.widget_under_pointer = under_pointer
    dialog = win._editDialog
    assert dialog is not None and dialog.isVisible(), "✎를 눌렀는데 편집 창이 열리지 않았다"
    return dialog


def _open_resolution_menu(qtbot, dialog: CardEditDialog) -> ChoiceMenu:
    """해상도 칸의 메뉴를 펼친다(키 · 누르기가 부르는 `showPopup`)."""
    combo = dialog.resolutionCombo
    assert isinstance(combo, ChoiceCombo), "전제: 해상도 칸이 ChoiceCombo다"
    combo.showPopup()
    qtbot.waitUntil(combo.menuWidget.isVisible)
    return combo.menuWidget


def _pick(dialog: CardEditDialog, resolution: int) -> None:
    """해상도 드롭다운에서 그 해상도 줄을 고른다."""
    combo = dialog.resolutionCombo
    for row in range(combo.count()):
        if dialog._item.unique_reps[combo.itemData(row)][0] == resolution:
            combo.setCurrentIndex(row)
            return
    raise AssertionError(f"드롭다운에 {resolution}p가 없다")


def _snapshot(item: ContentItem) -> tuple:
    """편집 창이 쓰는 값 — 파일 이름 · 저장 위치 · 해상도 · 주소 · 스트림 · 크기 · 원본 표시 · 구간."""
    return (
        item.file_name,
        item.download_path,
        item.resolution,
        item.base_url,
        item.stream,
        item.total_size,
        item.resolution_tag,
        tuple(item.selections),
    )


@pytest.fixture
def folder(monkeypatch, tmp_path) -> Callable[[str], None]:
    """폴더 선택 대화상자 대역 — 고를 폴더를 테스트가 정한다(편집 창 · 카드 둘 다)."""
    chosen = {"path": ""}

    def pick(*_a, **_k) -> str:
        return chosen["path"]

    monkeypatch.setattr(dialog_mod.QFileDialog, "getExistingDirectory", pick)

    def choose(path: str) -> None:
        chosen["path"] = path

    return choose


# ---- 여는 길 ----


class TestOpening:
    """✎ · 더블 클릭으로 대기 카드에서만 열린다."""

    @pytest.mark.parametrize("state", STATES, ids=IDS)
    def test_edit_button_shows_only_on_waiting_cards(
        self, qtbot, tmp_path, state: DownloadState
    ) -> None:
        """호버한 카드의 ✎는 대기 상태에서만 보이고 툴팁이 「Edit」이어야 한다.

        상태 다섯 · 호버 -> 대기만 ✎ 보임
        """
        item = _make_item(str(tmp_path))
        item.downloadState = state
        win = _window(tmp_path, item)
        card = win.listView.widgetFor(item)
        _hover(card)
        assert card.editButton.isVisible() == (state == DownloadState.WAITING)
        assert card.editButton.toolTip() == "Edit"

    def test_edit_button_opens_the_dialog(self, qtbot, tmp_path) -> None:
        """대기 카드의 ✎를 누르면 그 카드의 편집 창이 열려야 한다.

        ✎ 클릭 -> 편집 창 보임, 파일명 칸 = 카드의 파일 이름 "제목 1080p"(#648)
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        assert dialog.nameEdit.text() == item.file_name == "제목 1080p"

    @pytest.mark.parametrize("state", STATES, ids=IDS)
    def test_double_click_opens_the_dialog_only_on_waiting_cards(
        self, qtbot, tmp_path, monkeypatch, state: DownloadState
    ) -> None:
        """카드 썸네일을 더블 클릭하면 대기 카드만 편집 창이 열려야 한다.

        상태 다섯 -> 대기만 편집 창(완료 카드의 폴더 열기 경고는 기록만 한다)
        """
        monkeypatch.setattr("app.widgets.card.QMessageBox.warning", lambda *args: None)
        item = _make_item(str(tmp_path))
        item.downloadState = state
        win = _window(tmp_path, item)
        card = win.listView.widgetFor(item)
        double_click(card.thumbnailLabel)
        _pump()
        assert (win._editDialog is not None) == (state == DownloadState.WAITING)

    def test_dialog_does_not_open_over_the_section_dialog(self, qtbot, tmp_path, basis) -> None:  # noqa: F811
        """구간 창이 열린 동안에는 편집 창이 열리지 않아야 한다(반대도 같다).

        구간 창 열림 -> ✎ 무시, 편집 창 열림 -> 구간 요약 클릭 무시
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        win.onCardSectionEdit(item)
        _pump()
        assert win._sectionDialog is not None, "전제: 구간 창이 열렸다"
        win.onCardEdit(item)
        assert win._editDialog is None
        win._sectionDialog.reject()
        _pump()
        _open(win, item)
        win.onCardSectionEdit(item)
        assert win._sectionDialog is None


def _open_card_edit(win: VodDownloader, item: ContentItem) -> QDialog | None:
    """✎로 카드 편집 창을 연다."""
    return _open(win, item)


def _ok_center(sections: QDialog) -> QPoint:
    """구간 창의 확인 버튼 가운데(창 좌표)."""
    return sections.okButton.mapTo(sections, sections.okButton.rect().center())


def _open_section_from_card(win: VodDownloader, item: ContentItem) -> QDialog | None:
    """카드의 ✂로 구간 창을 바로 연다."""
    card = win.listView.widgetFor(item)
    _hover(card)
    assert card.sectionButton.isVisible(), "전제: 호버한 대기 카드에 ✂가 보인다"
    QTest.mouseClick(card.sectionButton, Qt.MouseButton.LeftButton)
    _pump()
    return win._sectionDialog


def _open_section_from_edit(win: VodDownloader, item: ContentItem) -> QDialog | None:
    """카드 편집 창의 구간 버튼으로 구간 창을 연다."""
    edit = _open(win, item)
    edit.sectionButton.click()
    _pump()
    return edit.sectionDialog


OPENERS = (_open_card_edit, _open_section_from_card, _open_section_from_edit)
OPENER_IDS = ["card-edit", "section-from-card", "section-from-edit"]


class TestModality:
    """편집 창 · 구간 창은 앱 모달 창으로 뜬다 — macOS sheet로 띄우지 않는다 (#672)."""

    @pytest.mark.parametrize("opener", OPENERS, ids=OPENER_IDS)
    def test_dialog_is_application_modal_and_not_a_sheet(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
        opener: Callable[[VodDownloader, ContentItem], QDialog | None],
    ) -> None:
        """편집 창 · 구간 창이 열리면 앱 모달이고 창 종류가 Sheet가 아니어야 한다.

        ✎ · ✂ · 편집 창의 구간 버튼으로 열기
        -> 보임, windowModality() = ApplicationModal, windowType() != Sheet
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = opener(win, item)
        assert dialog is not None and dialog.isVisible(), "전제: 창이 열렸다"
        assert dialog.windowModality() == Qt.WindowModality.ApplicationModal
        assert dialog.windowType() != Qt.WindowType.Sheet


# ---- 저장 · 취소 ----


class TestSaveAndCancel:
    """저장은 네 값을 한 번에 쓰고, 취소는 아무것도 쓰지 않는다."""

    def _change_everything(self, qtbot, dialog: CardEditDialog, folder, other: str) -> None:
        """파일명 · 해상도 · 저장 위치 · 구간(초안)을 모두 바꾼다."""
        dialog.nameEdit.setText("NewName")
        _pick(dialog, 480)
        folder(other)
        dialog.browseButton.click()
        dialog.sectionButton.click()
        _pump()
        sections = dialog.sectionDialog
        assert sections is not None, "전제: 구간 창이 열렸다"
        qtbot.waitUntil(lambda: sections.viewModel().state != "loading", timeout=3000)
        set_rows(sections, [("00:01:00:00", "00:02:00:00")])
        press_ok(sections)
        assert dialog.sectionDialog is None, "전제: 구간 창이 닫혔다"

    def test_save_writes_all_four_values_at_once(self, qtbot, tmp_path, basis, folder) -> None:  # noqa: F811
        """저장을 누르면 파일명 · 해상도 · 저장 위치 · 구간이 한 번에 카드에 들어가야 한다.

        파일 이름 → "NewName", 1080p → 480p, 저장 위치 → other, 구간 → 1:00 ~ 2:00 한 개
        """
        other = str(tmp_path / "other")
        os.makedirs(other)
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        self._change_everything(qtbot, dialog, folder, other)
        assert _snapshot(item)[0] == "제목 1080p", "전제: 저장 전에는 카드가 그대로다"
        dialog.saveButton.click()
        _pump()
        assert (item.file_name, item.resolution, item.download_path) == ("NewName", 480, other)
        assert item.selections == (TimeRange(60.0, 120.0),)
        # 카드 둘째 줄은 저장될 파일 이름 — 구간 하나라 "_1"(#703)
        assert shown(win.listView.widgetFor(item).titleLabel) == "NewName_1"

    def test_cancel_writes_nothing(self, qtbot, tmp_path, basis, folder) -> None:  # noqa: F811
        """취소를 누르면 바꾼 것(구간 초안 포함)이 하나도 카드에 들어가지 않아야 한다.

        네 값을 모두 바꾼 뒤 취소 -> 카드 값이 열기 전과 같다
        """
        other = str(tmp_path / "other")
        os.makedirs(other)
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        before = _snapshot(item)
        dialog = _open(win, item)
        self._change_everything(qtbot, dialog, folder, other)
        dialog.cancelButton.click()
        _pump()
        assert _snapshot(item) == before

    def test_section_draft_is_dropped_on_cancel(self, qtbot, tmp_path, basis) -> None:  # noqa: F811
        """구간 창에서 확인한 구간이라도 편집 창을 취소하면 카드의 구간이 그대로여야 한다.

        구간 없음 → 구간 창에서 1:00 ~ 2:00 확인 → 편집 창 취소 -> 카드 구간 ()
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.sectionButton.click()
        _pump()
        sections = dialog.sectionDialog
        qtbot.waitUntil(lambda: sections.viewModel().state != "loading", timeout=3000)
        set_rows(sections, [("00:01:00:00", "00:02:00:00")])
        press_ok(sections)
        assert "1:00 ~ 2:00" in dialog.sectionLinesLabel.text(), "전제: 창의 구간 요약에는 들어갔다"
        dialog.reject()
        _pump()
        assert item.selections == ()

    def test_unregistered_card_shows_the_default_name_and_cancel_keeps_it_empty(
        self, qtbot, tmp_path
    ) -> None:
        """이름이 빈 카드는 칸에 기본 템플릿 이름을 보이고, 취소하면 카드 이름이 빈 채여야 한다(#648).

        file_name "" -> 칸 "제목 채널 제목 1080p", 취소 -> item.file_name ""
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        item.file_name, item.name_template = "", ""
        dialog = _open(win, item)
        assert dialog.nameEdit.text() == "제목 채널 제목 1080p"
        dialog.cancelButton.click()
        _pump()
        assert item.file_name == ""

    def test_empty_field_shows_the_automatic_name_as_placeholder(self, qtbot, tmp_path) -> None:
        """파일명 칸을 비우면 자리표시 글이 자동 이름이고 저장 버튼이 켜져 있어야 한다(#648).

        템플릿 "{title} {resolution}" · 1080p · 칸 "" -> 자리표시 "제목 1080p", 저장 켜짐
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("")
        assert dialog.nameEdit.placeholderText() == "제목 1080p"
        assert dialog.saveButton.isEnabled()

    @pytest.mark.parametrize("text", ["", "   ", '/:*?"<>|'])
    def test_saving_an_empty_field_resets_to_the_automatic_name(
        self, qtbot, tmp_path, text: str
    ) -> None:
        """파일명 칸이 비거나 쓸 수 없는 글자만 남은 채 저장하면 카드 이름이 자동 이름이어야 한다(#648).

        카드 이름 "내 이름"(고친 이름) → 칸 "" · "   " · 금지 글자만 · 저장 -> item.file_name "제목 1080p",
        그 뒤 480p를 고르면 -> "제목 480p"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        item.file_name = "내 이름"
        dialog = _open(win, item)
        assert dialog.nameEdit.text() == "내 이름", "전제 — 고친 이름이다"
        dialog.nameEdit.setText(text)
        dialog.saveButton.click()
        _pump()
        assert not dialog.isVisible()
        assert item.file_name == "제목 1080p"
        item.select_rep(next(rep for rep in item.unique_reps if rep[0] == 480))
        assert item.file_name == "제목 480p"

    def test_forbidden_characters_are_taken_out_on_save(self, qtbot, tmp_path) -> None:
        """파일명 칸의 금지 글자는 빼고 저장해야 한다 — 카드 이름이 실제 파일 이름과 같다(#648).

        칸 " a/b:c? " 저장 -> item.file_name "abc"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText(" a/b:c? ")
        dialog.saveButton.click()
        _pump()
        assert item.file_name == "abc"

    @pytest.mark.parametrize("change", ["running", "removed"])
    def test_save_writes_nothing_when_the_card_changed_while_open(
        self, qtbot, tmp_path, change: str
    ) -> None:
        """창이 열린 사이 카드가 받기 시작했거나 지워졌으면 저장이 쓰지 않고 닫아야 한다.

        열린 사이 RUNNING / 목록에서 지움 → 이름 "NewName" 저장 -> 파일 이름 그대로, 창 닫힘
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        if change == "running":
            item.downloadState = DownloadState.RUNNING
        else:
            win.contentManager.model.removeRows(win.contentManager.model.getRow(item))
        dialog.nameEdit.setText("NewName")
        dialog.saveButton.click()
        _pump()
        assert item.file_name == "제목 1080p"
        assert not dialog.isVisible() and win._editDialog is None


# ---- 해상도 ----


class TestResolution:
    """해상도 목록 · 다시 맞춤 · 늦게 온 크기."""

    def test_list_shows_the_frame_rate_and_the_looked_up_size(self, qtbot, tmp_path) -> None:
        """해상도 목록이 카드의 pill과 같은 차례 · fps · 조회한 크기를 보여야 한다.

        1080p 60fps · 480p 30fps, 1080p 크기 "1.00 GB" 도착 -> ["1080p 60fps · 1.00 GB", "480p · Checking..."]
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        card = win.listView.widgetFor(item)
        card._repSizeFetched.emit(0, "1.00 GB", card.item.unique_reps[0][1])
        _pump()
        dialog = _open(win, item)
        texts = [
            dialog.resolutionCombo.itemText(row) for row in range(dialog.resolutionCombo.count())
        ]
        assert texts == ["1080p 60fps · 1.00 GB", "480p · Checking..."]

    def test_size_arriving_while_open_updates_the_list(self, qtbot, tmp_path) -> None:
        """창이 열린 사이 크기 조회가 도착하면 그 해상도 줄이 고쳐져야 한다.

        열린 뒤 480p 크기 "300.00 MB" 도착 -> 둘째 줄 "480p · 300.00 MB"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        win.listView.widgetFor(item)._repSizeFetched.emit(1, "300.00 MB", item.unique_reps[1][1])
        _pump()
        assert dialog.resolutionCombo.itemText(1) == "480p · 300.00 MB"

    def test_menu_rows_put_the_size_in_the_muted_column(self, qtbot, tmp_path) -> None:
        """해상도 메뉴 줄은 이름이 왼쪽 칸, 크기가 오른쪽 흐린 칸이어야 하고 닫힌 칸 글은 그대로여야 한다.

        1080p 60fps · 480p 30fps, 1080p 크기 "1.00 GB" 도착 뒤 펼침
        -> 메뉴 [("1080p 60fps", "1.00 GB"), ("480p", "Checking...")], 닫힌 칸 "1080p 60fps · 1.00 GB"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        win.listView.widgetFor(item)._repSizeFetched.emit(0, "1.00 GB", item.unique_reps[0][1])
        _pump()
        dialog = _open(win, item)
        menu = _open_resolution_menu(qtbot, dialog)
        rows = [(ChoiceMenu.nameOf(a), ChoiceMenu.detailOf(a)) for a in menu.choices()]
        assert rows == [("1080p 60fps", "1.00 GB"), ("480p", "Checking...")]
        assert dialog.resolutionCombo.currentText() == "1080p 60fps · 1.00 GB"

    def test_size_arriving_while_the_menu_is_open_updates_its_row(self, qtbot, tmp_path) -> None:
        """해상도 메뉴가 열린 사이 크기 조회가 도착하면 그 줄의 흐린 칸이 고쳐져야 한다.

        메뉴 펼침 뒤 480p 크기 "300.00 MB" 도착 -> 메뉴 둘째 줄 ("480p", "300.00 MB"), 메뉴 열린 채
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        menu = _open_resolution_menu(qtbot, dialog)
        second = menu.choices()[1]
        assert ChoiceMenu.detailOf(second) == "Checking...", "전제: 조회 중"
        win.listView.widgetFor(item)._repSizeFetched.emit(1, "300.00 MB", item.unique_reps[1][1])
        _pump()
        assert menu.isVisible()
        assert (ChoiceMenu.nameOf(second), ChoiceMenu.detailOf(second)) == ("480p", "300.00 MB")

    def test_deleting_the_dialog_with_the_menu_open_raises_nothing(self, qtbot, tmp_path) -> None:
        """해상도 메뉴가 열린 채 편집 창이 지워지면 슬롯 예외가 0건이어야 한다.

        메뉴 펼침 → 편집 창 `deleteLater` · 지연 삭제 처리 -> 잡힌 예외 [] (#850)
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        _open_resolution_menu(qtbot, dialog)
        with qtbot.capture_exceptions() as caught:
            dialog.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            _pump()
        assert [str(value) for _, value, _ in caught] == []

    def test_size_arriving_after_the_dialog_closed_is_safe(self, qtbot, tmp_path) -> None:
        """창이 닫혀 지워진 뒤 크기 조회가 도착해도 앱이 멈추지 않고 카드에만 들어가야 한다.

        창 취소 · 지움 → 480p 크기 "300.00 MB" 도착 -> 카드 해상도 항목 크기 = "300.00 MB"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.reject()
        _pump()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        win.listView.widgetFor(item)._repSizeFetched.emit(1, "300.00 MB", item.unique_reps[1][1])
        _pump()
        assert item.unique_reps[1][-1] == "300.00 MB"

    def test_segment_variant_leaves_the_size_blank(self, qtbot, tmp_path) -> None:
        """세그먼트 방식(m3u8) 카드는 해상도 드롭다운 크기 칸이 비어 있고 이름만 보여야 한다.

        m3u8 1080p 60fps · 480p 30fps, 카드 등록 직후 편집 창 · 메뉴 열기
        -> 닫힌 칸 ["1080p 60fps", "480p"] · 메뉴 이름 같음 · 메뉴 크기 칸 ["", ""] (#731)
        """
        item = _make_item(str(tmp_path), content_type="m3u8")
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        menu = _open_resolution_menu(qtbot, dialog)
        combo = dialog.resolutionCombo

        assert [combo.itemText(row) for row in range(combo.count())] == ["1080p 60fps", "480p"]
        assert [ChoiceMenu.nameOf(action) for action in menu.choices()] == ["1080p 60fps", "480p"]
        assert [ChoiceMenu.detailOf(action) for action in menu.choices()] == ["", ""]

    def test_file_variant_shows_size_when_the_lookup_arrives(
        self, qtbot, tmp_path, monkeypatch
    ) -> None:
        """mp4 카드는 크기 조회가 끝나기 전에는 「확인 중...」, 조회가 오면 그 크기여야 한다.

        mp4 1080p · 480p, 조회 응답 content-length = 1 GiB(1073741824) · 문을 연 뒤 도착
        -> 도착 전 ["1080p 60fps · Checking...", "480p · Checking..."]
        -> 도착 뒤 ["1080p 60fps · 1.00 GB", "480p · 1.00 GB"] (#731)
        """
        gate = threading.Event()

        class _Response:
            headers = {"content-length": str(1024**3)}

            def raise_for_status(self) -> None:
                return None

        class _GatedSession:
            def head(self, *_a: object, **_k: object) -> _Response:
                assert gate.wait(5), "크기 조회 대역의 문이 열리지 않았다"
                return _Response()

        monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _GatedSession())
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        combo = dialog.resolutionCombo

        def texts() -> list[str]:
            return [combo.itemText(row) for row in range(combo.count())]

        assert texts() == ["1080p 60fps · Checking...", "480p · Checking..."]
        gate.set()
        qtbot.waitUntil(
            lambda: texts() == ["1080p 60fps · 1.00 GB", "480p · 1.00 GB"], timeout=3000
        )

    def test_changing_the_resolution_refits_the_sections(
        self, qtbot, tmp_path, monkeypatch
    ) -> None:
        """구간이 있는 카드의 해상도를 바꿔 저장하면 구간 다시 맞추기를 한 번 청해야 한다.

        구간 1개 · 1080p → 480p 저장 -> refitSections(item) 1번, 해상도 그대로 저장은 0번
        """
        item = _make_item(str(tmp_path))
        item.selections = (TimeRange(60.0, 120.0),)
        win = _window(tmp_path, item)
        calls: list = []
        monkeypatch.setattr(win.contentManager, "refitSections", calls.append)
        dialog = _open(win, item)
        dialog.saveButton.click()
        _pump()
        assert calls == [], "해상도를 바꾸지 않은 저장이 다시 맞추기를 청했다"
        dialog = _open(win, item)
        _pick(dialog, 480)
        dialog.saveButton.click()
        _pump()
        assert calls == [item]

    def test_name_and_meta_follow_the_resolution(self, qtbot, tmp_path) -> None:
        """해상도를 바꾸면 파일명 칸 이름 안의 해상도 글과 머리 줄 해상도가 따라야 한다(#648).

        1080p -> "제목 1080p" · 머리 "채널 · 1080p", 480p로 바꿈 -> "제목 480p" · "채널 · 480p",
        저장 -> 카드 파일 이름 "제목 480p"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        assert dialog.nameEdit.text() == "제목 1080p"
        assert dialog.metaLabel.text() == "채널 · 1080p"
        _pick(dialog, 480)
        assert dialog.nameEdit.text() == "제목 480p"
        assert dialog.metaLabel.text() == "채널 · 480p"
        dialog.saveButton.click()
        _pump()
        assert item.file_name == "제목 480p"

    def test_edited_name_stays_when_the_resolution_changes(self, qtbot, tmp_path) -> None:
        """칸에서 고친 이름은 해상도를 바꿔도 그대로여야 한다 — 이름 안의 해상도 글도 바꾸지 않는다(#648).

        칸 "앞 1080p 뒤"로 고침 · 480p -> "앞 1080p 뒤", 자리표시 "제목 480p"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("앞 1080p 뒤")
        _pick(dialog, 480)
        assert dialog.nameEdit.text() == "앞 1080p 뒤"
        assert dialog.nameEdit.placeholderText() == "제목 480p"

    def test_name_edited_back_to_the_automatic_name_follows_again(self, qtbot, tmp_path) -> None:
        """칸을 고쳤다가 자동 이름과 같게 되돌리면 해상도를 바꿀 때 새 자동 이름이 들어가야 한다(#648).

        칸 "다른 이름" → "제목 1080p" · 480p -> "제목 480p"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("다른 이름")
        dialog.nameEdit.setText("제목 1080p")
        _pick(dialog, 480)
        assert dialog.nameEdit.text() == "제목 480p"

    def test_empty_field_changes_only_the_placeholder(self, qtbot, tmp_path) -> None:
        """빈 칸에서 해상도를 바꾸면 칸은 빈 채로 자리표시 글만 새 자동 이름이고 저장하면 그 이름이어야 한다(#648).

        칸 "" · 480p -> 칸 "", 자리표시 "제목 480p", 저장 -> item.file_name "제목 480p"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("")
        _pick(dialog, 480)
        assert dialog.nameEdit.text() == ""
        assert dialog.nameEdit.placeholderText() == "제목 480p"
        dialog.saveButton.click()
        _pump()
        assert item.file_name == "제목 480p"

    def test_name_without_resolution_stays(self, qtbot, tmp_path) -> None:
        """칸에서 해상도 글을 지웠으면 해상도를 바꿔도 이름이 그대로여야 한다(#648).

        칸 "내 이름" · 480p · 저장 -> "내 이름", 다시 열어 1080p · 저장 -> "내 이름"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("내 이름")
        _pick(dialog, 480)
        assert dialog.nameEdit.text() == "내 이름"
        dialog.saveButton.click()
        _pump()
        dialog = _open(win, item)
        _pick(dialog, 1080)
        dialog.saveButton.click()
        _pump()
        assert item.file_name == "내 이름"


# ---- 다운로드 차례 ----


class TestDownloadOrder:
    """창이 열린 동안 그 카드는 다운로드 차례에서 빠진다."""

    def test_open_card_is_skipped_until_the_dialog_closes(self, qtbot, tmp_path, started) -> None:  # noqa: F811
        """편집 창이 열린 카드는 다운로드를 눌러도 시작되지 않고, 창을 닫으면 차례가 이어져야 한다.

        카드 둘(A 편집 중 · B) → 다운로드 -> B만 시작, A 창 닫음 -> 배치가 A를 기다리지 않는다
        """
        first = _make_item(str(tmp_path), title="A")
        second = _make_item(str(tmp_path), title="B")
        win = _window(tmp_path, first, second)
        dialog = _open(win, first)
        win.downloadButton.click()
        _pump()
        assert started == [second]
        dialog.reject()
        _pump()
        assert win.contentManager._editingItem is None


# ---- 키 · 휠 · 버튼 ----


class TestKeysAndButtons:
    """Enter · Esc · 휠 · 버튼 차례."""

    def test_enter_in_the_name_field_saves(self, qtbot, tmp_path) -> None:
        """파일명 칸에서 Enter를 치면 저장하고 닫혀야 한다.

        칸에 초점 · "NewName" · Enter -> 창 닫힘, 카드 파일 이름 "NewName"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setFocus()
        dialog.nameEdit.setText("NewName")
        QTest.keyClick(dialog.nameEdit, Qt.Key.Key_Return)
        _pump()
        assert not dialog.isVisible() and item.file_name == "NewName"

    def test_enter_on_the_resolution_choice_does_not_close(self, qtbot, tmp_path) -> None:
        """해상도 선택 칸에서 Enter를 치면 창이 닫히지 않아야 한다.

        선택 칸에 초점 · 이름 "NewName" · Enter -> 창 보임, 카드 파일 이름 그대로
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("NewName")
        dialog.resolutionCombo.setFocus()
        QTest.keyClick(dialog.resolutionCombo, Qt.Key.Key_Return)
        _pump()
        assert dialog.isVisible() and item.file_name == "제목 1080p"

    def test_pressing_a_blank_spot_clears_the_focus(self, qtbot, tmp_path) -> None:
        """창의 빈 곳(제목 글)을 누르면 창의 초점 위젯이 없어야 한다.

        파일명 칸 초점 · 제목 글 가운데 누름 -> focusWidget() None
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.activateWindow()
        assert QTest.qWaitForWindowActive(dialog), "전제: 편집 창이 활성이다"
        dialog.nameEdit.setFocus()
        _pump()
        assert dialog.nameEdit.hasFocus(), "전제: 파일명 칸에 초점이 있다"
        label = dialog.titleLabel
        assert label.focusPolicy() == Qt.FocusPolicy.NoFocus, "전제: 제목 글은 초점을 받지 않는다"
        spot = label.mapTo(dialog, label.rect().center())
        QTest.mouseClick(
            dialog.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot
        )
        _pump()
        assert dialog.focusWidget() is None

    def test_pressing_the_name_field_keeps_its_focus(self, qtbot, tmp_path) -> None:
        """파일명 칸을 누르면 그 칸의 초점이 그대로여야 한다.

        파일명 칸 초점 · 파일명 칸 가운데 누름 -> 파일명 칸 초점
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.activateWindow()
        assert QTest.qWaitForWindowActive(dialog), "전제: 편집 창이 활성이다"
        dialog.nameEdit.setFocus()
        _pump()
        spot = dialog.nameEdit.mapTo(dialog, dialog.nameEdit.rect().center())
        QTest.mouseClick(
            dialog.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot
        )
        _pump()
        assert dialog.nameEdit.hasFocus()

    def test_enter_on_a_focused_button_presses_it(self, qtbot, tmp_path) -> None:
        """초점이 있는 저장 버튼에서 Enter를 치면 저장해야 한다.

        이름 "NewName" · 저장 버튼 초점 · Enter -> 창 닫힘, 파일 이름 "NewName"
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("NewName")
        dialog.saveButton.setFocus()
        QTest.keyClick(dialog.saveButton, Qt.Key.Key_Return)
        _pump()
        assert not dialog.isVisible() and item.file_name == "NewName"

    def _open_sections(self, qtbot, dialog: CardEditDialog) -> QDialog:
        """Tab으로 「구간 편집…」에 초점을 두고 Space로 구간 창을 열어 조회가 끝난 구간 창을 돌려준다."""
        dialog.activateWindow()
        assert QTest.qWaitForWindowActive(dialog), "전제: 편집 창이 활성이다"
        for _ in range(20):  # 창의 초점 위젯보다 넉넉한 횟수 — Tab 순서는 OS마다 다르다
            if dialog.sectionButton.hasFocus():
                break
            dialog.focusNextChild()
        assert dialog.sectionButton.hasFocus(), "전제: 구간 버튼에 초점이 있다"
        QTest.keyClick(dialog.windowHandle(), Qt.Key.Key_Space)
        _pump()
        sections = dialog.sectionDialog
        assert sections is not None and sections.isVisible(), "Space로 구간 창이 열리지 않았다"
        qtbot.waitUntil(lambda: sections.viewModel().state != "loading", timeout=3000)
        sections.activateWindow()
        assert QTest.qWaitForWindowActive(sections), "전제: 구간 창이 활성이다"
        set_rows(sections, [("00:01:00:00", "00:02:00:00")])
        return sections

    def test_enter_on_the_section_button_opens_sections(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
    ) -> None:
        """「구간 편집…」에 초점을 두고 Enter를 치면 구간 창이 열리고 편집 창은 저장하지 않아야 한다.

        이름 "NewName" · 구간 버튼 초점 · Enter -> 구간 창 열림, 편집 창 보임, 카드 파일 이름 그대로
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("NewName")
        dialog.activateWindow()
        assert QTest.qWaitForWindowActive(dialog), "전제: 편집 창이 활성이다"
        for _ in range(20):  # 창의 초점 위젯보다 넉넉한 횟수 — Tab 순서는 OS마다 다르다
            if dialog.sectionButton.hasFocus():
                break
            dialog.focusNextChild()
        assert dialog.sectionButton.hasFocus(), "전제: 구간 버튼에 초점이 있다"
        QTest.keyClick(dialog.windowHandle(), Qt.Key.Key_Return)
        _pump()
        sections = dialog.sectionDialog
        assert sections is not None and sections.isVisible()
        assert dialog.isVisible() and item.file_name == "제목 1080p"
        qtbot.waitUntil(lambda: sections.viewModel().state != "loading", timeout=3000)
        sections.reject()
        _pump()

    def _save_sections_by_enter(self, qtbot, dialog: CardEditDialog) -> None:
        """구간 창을 열어 마지막 행의 끝 칸에서 Enter를 이어 쳐 저장하고 닫는다.

        키는 창(QWindow)에 보낸다 — 위젯에 바로 보내면 마지막 입력 종류(`track_input`)가 적히지 않는다.
        """
        sections = self._open_sections(qtbot, dialog)
        field = sections._rows[-1].endEdit.clockEdit
        field.setFocus()
        QTest.keyClick(sections.windowHandle(), Qt.Key.Key_Return)
        assert sections.focusWidget() is sections.okButton, "전제: 끝 칸 Enter는 확인 버튼으로 간다"
        QTest.keyClick(sections.windowHandle(), Qt.Key.Key_Return)
        _pump()
        assert dialog.sectionDialog is None, "전제: 구간 창이 닫혔다"
        dialog.activateWindow()
        assert QTest.qWaitForWindowActive(dialog), "전제: 편집 창이 다시 활성이다"

    @pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter], ids=["return", "keypad"])
    def test_enter_after_saving_sections_saves_the_dialog(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
        key: Qt.Key,
    ) -> None:
        """구간 창을 Enter로 저장하고 돌아온 편집 창에서 Enter를 치면 저장하고 닫혀야 한다(#697).

        구간 1:00 ~ 2:00 · 구간 창 Enter 저장 · 편집 창의 초점 위젯에 Enter
        -> 구간 창 안 열림, 편집 창 닫힘, 카드 구간 == 1:00 ~ 2:00 한 개
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        self._save_sections_by_enter(qtbot, dialog)
        QTest.keyClick(dialog.focusWidget(), key)
        _pump()
        assert dialog.sectionDialog is None
        assert not dialog.isVisible()
        assert item.selections == (TimeRange(60.0, 120.0),)

    def test_space_reopens_sections_after_saving_them(self, qtbot, tmp_path, basis) -> None:  # noqa: F811
        """구간 창을 저장하고 돌아와도 Tab으로 구간 버튼에 가서 Space를 누르면 구간 창이 열려야 한다(#697).

        구간 창 Enter 저장 -> 초점 == 저장 버튼 · 이어 Tab으로 구간 버튼 + Space -> 구간 창 보임
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        self._save_sections_by_enter(qtbot, dialog)
        assert dialog.focusWidget() is dialog.saveButton
        self._open_sections(qtbot, dialog)

    def test_saving_sections_by_keyboard_marks_keyboard_focus_on_save(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
    ) -> None:
        """구간 창을 키보드로 열고 키보드로 저장하면 저장 버튼에 키보드 초점 표시가 있어야 한다(#697).

        구간 버튼 Space · 구간 창 Enter 저장 -> 저장 버튼 초점, keyFocus == True
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        self._save_sections_by_enter(qtbot, dialog)
        qtbot.waitUntil(dialog.saveButton.hasFocus, timeout=3000)
        assert dialog.saveButton.property("keyFocus") is True

    def test_saving_sections_by_mouse_leaves_no_keyboard_focus_on_save(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
    ) -> None:
        """구간 창의 확인을 마우스로 눌러 저장하면 저장 버튼에 키보드 초점 표시가 없어야 한다(#697).

        구간 버튼 Space · 구간 창 확인 클릭 -> 저장 버튼 초점, keyFocus == False
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        sections = self._open_sections(qtbot, dialog)
        QTest.mouseClick(
            sections.windowHandle(), Qt.MouseButton.LeftButton, pos=_ok_center(sections)
        )
        _pump()
        assert dialog.sectionDialog is None, "전제: 구간 창이 닫혔다"
        dialog.activateWindow()
        assert QTest.qWaitForWindowActive(dialog), "전제: 편집 창이 다시 활성이다"
        qtbot.waitUntil(dialog.saveButton.hasFocus, timeout=3000)
        assert dialog.saveButton.property("keyFocus") is False

    def test_enter_in_a_field_after_saving_sections_saves_the_dialog(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
    ) -> None:
        """구간 창을 저장하고 돌아와 파일명 칸에서 Enter를 치면 구간 창을 열지 않고 저장 · 닫혀야 한다(#697).

        구간 1:00 ~ 2:00 · 구간 창 Enter 저장 · 파일명 칸에 초점 · Enter
        -> 편집 창 닫힘, 구간 창 안 열림, 카드 구간 == 1:00 ~ 2:00 한 개
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        self._save_sections_by_enter(qtbot, dialog)
        dialog.nameEdit.setFocus()
        QTest.keyClick(dialog.nameEdit, Qt.Key.Key_Return)
        _pump()
        assert not dialog.isVisible() and dialog.sectionDialog is None
        assert item.selections == (TimeRange(60.0, 120.0),)

    def test_cancelling_sections_keeps_focus_on_the_section_button(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
    ) -> None:
        """구간 창을 취소하고 돌아오면 초점이 구간 버튼에 그대로 있어야 한다(#697).

        구간 버튼 Space로 열기 · Esc -> 구간 창 닫힘, 초점 == 구간 버튼
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        sections = self._open_sections(qtbot, dialog)
        QTest.keyClick(sections, Qt.Key.Key_Escape)
        _pump()
        assert dialog.sectionDialog is None, "전제: 구간 창이 닫혔다"
        assert dialog.focusWidget() is dialog.sectionButton

    def test_escape_cancels(self, qtbot, tmp_path) -> None:
        """Esc를 치면 아무것도 쓰지 않고 닫혀야 한다.

        이름 "NewName" · Esc -> 창 닫힘, 파일 이름 그대로
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.nameEdit.setText("NewName")
        QTest.keyClick(dialog.nameEdit, Qt.Key.Key_Escape)
        _pump()
        assert not dialog.isVisible() and item.file_name == "제목 1080p"

    @pytest.mark.parametrize("focused", [False, True], ids=["unfocused", "focused"])
    def test_wheel_changes_the_resolution_only_when_focused(
        self, qtbot, tmp_path, focused: bool
    ) -> None:
        """초점이 없는 해상도 드롭다운은 휠로 값이 바뀌지 않고, 초점이 있으면 바뀌어야 한다.

        첫 줄에서 아래로 휠 한 칸 -> 초점 없음: 그대로, 초점 있음: 둘째 줄
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        combo = dialog.resolutionCombo
        if focused:
            combo.setFocus()
            _pump()
        else:
            dialog.nameEdit.setFocus()
            _pump()
        assert combo.hasFocus() == focused, "전제: 초점 조건"
        center = QPointF(combo.width() / 2, combo.height() / 2)
        wheel = QWheelEvent(
            center,
            combo.mapToGlobal(center),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(combo, wheel)
        _pump()
        assert combo.currentIndex() == (1 if focused else 0)

    def test_buttons_follow_the_platform_order(self, qtbot, tmp_path) -> None:
        """저장 · 취소 차례가 그 스타일의 대화상자 버튼 배치 힌트를 따라야 한다(설계 §12.1).

        힌트가 macOS 배치면 취소 → 저장, 그 밖(Windows · KDE · GNOME)이면 저장이 취소보다 앞(Windows) 또는
        뒤(KDE · GNOME) — Qt 버튼 상자가 정한 자리와 힌트가 맞는다
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        layout = dialog.style().styleHint(QStyle.StyleHint.SH_DialogButtonLayout, None, dialog)
        save_x = dialog.saveButton.mapTo(dialog, QPoint(0, 0)).x()
        cancel_x = dialog.cancelButton.mapTo(dialog, QPoint(0, 0)).x()
        save_first = save_x < cancel_x
        expected = {
            QDialogButtonBox.ButtonLayout.WinLayout.value: True,
            QDialogButtonBox.ButtonLayout.MacLayout.value: False,
            QDialogButtonBox.ButtonLayout.KdeLayout.value: True,
            QDialogButtonBox.ButtonLayout.GnomeLayout.value: False,
        }
        assert save_first == expected[layout], (
            f"버튼 배치 힌트 {layout}에서 저장이 앞인가: {save_first}"
        )
        assert dialog.saveButton.property("role") == "primary"

    def test_save_button_is_filled_as_the_main_action(self, qtbot, tmp_path) -> None:
        """저장 버튼은 주 동작 채움 색이라 가운데 화소가 취소 버튼과 달라야 한다(설계 §12.1 채움 색 규칙).

        저장 · 취소 버튼 grab()의 왼쪽 4px · 세로 가운데 화소(글자를 피함) -> 색이 다르다
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)

        def face(button) -> int:
            image = button.grab().toImage()
            return image.pixel(4, image.height() // 2)

        assert face(dialog.saveButton) != face(dialog.cancelButton)


def _with_sections(item: ContentItem, count: int) -> ContentItem:
    """구간 count개(1분씩, 2분 간격)를 넣는다."""
    item.selections = tuple(TimeRange(120.0 * n, 120.0 * n + 60.0) for n in range(count))
    return item


UNFIT_LINE = "Sections outside the video are skipped."  # 영상 밖 구간이 있을 때 구간 줄 뒤 안내
UNVERIFIED_LINE = "Open the section editor to check the length again."  # 길이 미확인일 때 안내


class TestSectionNotices:
    """편집 창 구간 요약은 영상 밖 구간 · 길이 미확인의 뜻을 구간 줄 뒤에 한 줄씩 적는다(오너 2026-11-15)."""

    @pytest.mark.parametrize(
        ("unfit", "unverified", "tail"),
        [
            (True, False, [UNFIT_LINE]),
            (False, True, [UNVERIFIED_LINE]),
            (True, True, [UNFIT_LINE, UNVERIFIED_LINE]),
            (False, False, []),
        ],
        ids=["영상 밖", "길이 미확인", "둘 다", "없음"],
    )
    def test_section_lines_end_with_the_notices(
        self, tmp_path, unfit: bool, unverified: bool, tail: list[str]
    ) -> None:
        """구간 요약의 구간 줄 뒤에 그 카드에 해당하는 안내만 차례로 붙어야 한다.

        구간 둘 대기 카드 · 영상 밖 구간(②) 있음/없음 · 길이 미확인 예/아니오
        -> 구간 줄 2줄("1. " · "2. "로 시작) 뒤에 안내 tail
        """
        item = _with_sections(_make_item(str(tmp_path)), 2)
        if unfit:
            item.section_unfit = frozenset({1})
        if unverified:
            item.section_check = SECTION_CHECK_UNVERIFIED
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        lines = dialog.sectionLinesLabel.text().split("\n")
        assert dialog.sectionLinesLabel.isVisible()
        assert [line[:3] for line in lines[:2]] == ["1. ", "2. "]
        assert lines[2:] == tail


class TestSectionButtonPlace:
    """「구간 편집…」은 구간 요약 오른쪽 끝에 위 정렬로 선다(오너 2026-11-09)."""

    def _place(self, dialog: CardEditDialog) -> tuple[int, int, int]:
        """(버튼 왼쪽 − 요약 오른쪽, 버튼 위끝 − 요약 위끝, 버튼 오른쪽 − 기본 위치 오른쪽) — 창 좌표."""
        button = dialog.sectionButton.geometry().translated(
            dialog.sectionButton.parentWidget().mapTo(dialog, QPoint(0, 0))
        )
        summary = dialog.sectionSummaryLabel.geometry().translated(
            dialog.sectionSummaryLabel.parentWidget().mapTo(dialog, QPoint(0, 0))
        )
        rightmost = dialog.defaultPathButton.geometry().translated(
            dialog.defaultPathButton.parentWidget().mapTo(dialog, QPoint(0, 0))
        )
        return (
            button.left() - summary.right(),
            button.top() - summary.top(),
            button.right() - rightmost.right(),
        )

    @pytest.mark.parametrize("count", [1, 5, 20])
    def test_button_sits_right_of_the_summary_at_the_top(self, qtbot, tmp_path, count: int) -> None:
        """구간 수가 1 · 5 · 20이어도 버튼이 요약 오른쪽에, 위끝이 요약 첫 줄 위끝과 같게, 저장 위치 줄의 맨 오른쪽 버튼과 같은 오른쪽 열에 서야 한다.

        구간 count개 카드 -> 버튼 왼쪽 > 요약 오른쪽, 위끝 차이 0, 오른쪽 끝 차이 0
        """
        item = _with_sections(_make_item(str(tmp_path)), count)
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        assert dialog.sectionButton.isVisible() and dialog.sectionSummaryLabel.isVisible(), (
            "전제: 구간 줄이 보인다"
        )
        gap, top, right = self._place(dialog)
        assert gap > 0 and top == 0 and right == 0, (
            f"구간 {count}개: 사이 {gap} · 위끝 {top} · 오른쪽 {right}"
        )

    def test_long_notice_wraps_without_clipping_at_the_minimum_width(self, qtbot, tmp_path) -> None:
        """요약 뒤 경고 안내가 길어도 창 최소폭에서 감겨 잘리지 않아야 한다.

        경고 다섯(fps · 끝 당김 · 끝 늘림 · 길이 밖 · 길이 확인 중) · 창 최소폭(≥ 520, 내용 최소폭 이상)
        -> 요약 칸 높이 ≥ 그 폭의 필요 높이 (#555)
        """
        from fractions import Fraction

        from app.viewmodels.content_item import SECTION_CHECK_PENDING

        item = _with_sections(_make_item(str(tmp_path)), 2)
        item.section_refit_fps = Fraction(30)
        item.section_end_pulled = item.section_end_extended = True
        item.section_unfit = frozenset({1})
        item.section_check = SECTION_CHECK_PENDING
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        resize_synced(dialog, dialog.minimumWidth(), dialog.height())
        _pump()
        assert dialog.width() == dialog.minimumWidth() >= dialog_mod.DIALOG_WIDTH, "전제: 창 최소폭"
        label = dialog.sectionSummaryLabel
        assert label.isVisible(), "전제: 요약이 보인다"
        assert "checking length" in label.text(), "전제: 긴 경고가 요약에 있다"
        assert label.height() >= label.heightForWidth(label.width())
        assert dialog.sectionButton.geometry().left() > label.geometry().right()

    def test_long_button_text_widens_the_minimum_width_without_squeezing(
        self, qtbot, tmp_path
    ) -> None:
        """버튼 글이 길어져 내용 최소폭이 520을 넘으면 창 최소폭이 따라 늘어 버튼이 글 폭보다 좁아지지 않아야 한다.

        「구간 편집…」 글을 원래 글 8번 반복으로 바꿈(긴 번역 대신) -> 창 최소폭 > 520,
        최소폭으로 줄인 창에서 그 버튼 폭 ≥ 그 버튼 sizeHint 폭 (#555)
        """
        item = _with_sections(_make_item(str(tmp_path)), 2)
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        button = dialog.sectionButton
        button.setText(button.text() * 8)  # 글꼴과 상관없이 내용 최소폭이 520을 넘게 늘린다
        _pump()
        assert button.isVisible(), "전제: 구간 편집 버튼이 보인다"
        assert button.sizeHint().width() > dialog_mod.DIALOG_WIDTH, "전제: 버튼 하나가 520보다 넓다"
        assert dialog.minimumWidth() > dialog_mod.DIALOG_WIDTH
        resize_synced(dialog, dialog.minimumWidth(), dialog.height())
        _pump()
        assert dialog.width() == dialog.minimumWidth(), "전제: 창 최소폭"
        assert button.width() >= button.sizeHint().width(), (
            f"버튼 {button.width()} < 글 폭 {button.sizeHint().width()}"
        )

    def test_long_channel_name_does_not_widen_the_minimum_width(self, qtbot, tmp_path) -> None:
        """채널 이름이 아주 길어도 창 최소폭이 머리 줄 글 폭만큼 늘지 않아야 한다.

        채널 이름 「채널」 200번 반복 -> 머리 줄 원문은 그대로, 창 최소폭 < 머리 줄 원문 글 폭 (#555)
        """
        item = _make_item(str(tmp_path))
        item.channel_name = "채널" * 200
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        meta = dialog.metaLabel
        assert meta.isVisible(), "전제: 머리 줄이 보인다"
        assert meta.text().startswith(item.channel_name), "전제: 머리 줄 원문에 긴 채널 이름이 있다"
        full = meta.fontMetrics().horizontalAdvance(meta.text())
        assert dialog.minimumWidth() < full, f"창 최소폭 {dialog.minimumWidth()} ≥ 글 폭 {full}"


class TestWaitingHint:
    """다운로드 차례가 이 카드를 기다리면 창 아래에 구간 창과 같은 안내가 뜬다."""

    def test_hint_appears_while_the_batch_waits_and_hides_when_it_stops(
        self,
        qtbot,
        tmp_path,
        started,  # noqa: F811
    ) -> None:
        """배치가 편집 중인 카드를 기다리는 동안에만 안내가 보여야 한다.

        A 편집 중 · B 대기 → 받기(B 받는 중) -> 안내 숨김, B 끝나 남은 대상이 A뿐 -> 안내 보임(구간 창과 같은 문구),
        A를 지움 -> 안내 숨김
        """
        first, second = _make_item(str(tmp_path), title="A"), _make_item(str(tmp_path), title="B")
        win = _window(tmp_path, first, second)
        dialog = _open(win, first)
        assert not dialog.waitHintLabel.isVisible(), "전제: 처음에는 안내가 없다"
        win.contentManager.downloadItem()
        _pump()
        assert started == [second]
        assert not dialog.waitHintLabel.isVisible(), "다른 카드를 받는 중인데 안내가 보인다"
        second.downloadState = DownloadState.FINISHED
        win.contentManager.emitFinishedRequest(second)
        _pump()
        assert win.contentManager.isWaitingOnEdit(), "전제: 배치가 A를 기다린다"
        assert dialog.waitHintLabel.isVisible()
        assert dialog.waitHintLabel.text() == (
            "A download is waiting for this card — it continues when you close this window"
        )
        win.contentManager.removeItem(first)
        _pump()
        assert not dialog.waitHintLabel.isVisible()


TITLE_PIECE = "긴 제목 견본 "  # 되풀이해 긴 제목을 만드는 지어낸 글
LONG_CHANNEL = "긴 채널 이름 견본 " * 12  # 창 최소폭에서 정보 줄을 자르는 지어낸 채널 이름
HEADER_LABELS = ("titleLabel", "metaLabel")  # 편집 창 머리 두 줄 — 제목 · 정보 줄


def _clipped_title(tmp_path) -> str:
    """창 최소폭의 제목 줄에서 잘리는 가장 짧은 되풀이에 한 조각을 더한 제목을 돌려준다.

    되풀이 수를 고정하면 글 전체 폭이 좁은 화면의 폭을 넘어, 잘림이 풀리는 폭까지 창을 넓힐 수 없다.
    띄우지 않은 편집 창을 최소폭으로 놓고 그려 제목 줄의 폭과 글꼴을 잰다.
    """
    probe = CardEditDialog(
        _make_item(str(tmp_path)),
        str(tmp_path),
        lambda item: None,
        lambda item: None,
        lambda item: True,
    )
    probe.grab()  # 글꼴 · 여백(QSS)과 레이아웃을 입힌다
    _pump()
    probe.resize(probe.minimumWidth(), probe.height())
    probe.grab()
    label = probe.titleLabel
    room, piece = label.width(), label.fontMetrics().horizontalAdvance(TITLE_PIECE)
    assert room >= piece > 0, f"전제: 제목 줄 폭 {room}을 조각 폭 {piece}으로 잴 수 있다"
    probe.deleteLater()
    return TITLE_PIECE * (room // piece + 2)


def _header_item(tmp_path, name: str, long: bool) -> ContentItem:
    """머리 줄 `name`의 글이 긴(또는 짧은) 대기 카드 — 제목 줄은 제목, 정보 줄은 채널 이름으로 늘린다."""
    title = _clipped_title(tmp_path) if long and name == "titleLabel" else "제목"
    item = _make_item(str(tmp_path), title=title)
    if long and name == "metaLabel":
        item.channel_name = LONG_CHANNEL
    return item


def _resize_dialog(dialog: CardEditDialog, width: int) -> None:
    """편집 창을 `width`로 놓고 실제 폭이 요청과 같은지 단언한다."""
    resize_synced(dialog, width, dialog.height())
    _pump()
    assert dialog.width() == width, f"요청 폭 {width} · 실제 {dialog.width()} — 클램프됐다"


def _narrow_dialog(dialog: CardEditDialog) -> int:
    """편집 창을 최소폭으로 좁히고 그 폭을 돌려준다.

    처음 폭은 글 전체 폭을 바라는 라벨 sizeHint와 화면 폭으로 정해진다. 화면이 넓으면 긴 글도 처음 폭에 다
    들어간다(#629 — 실제 화면에서 정보 줄). 최소폭은 화면과 무관하게 `DIALOG_WIDTH` 이상 내용 최소폭이다.
    """
    _resize_dialog(dialog, dialog.minimumWidth())
    return dialog.width()


class TestHeaderTips:
    """편집 창 머리 두 줄(제목 · 정보 줄)은 잘렸을 때만 툴팁을 단다 — 카드 글과 같다 (#626)."""

    @pytest.fixture(autouse=True)
    def _hide_bubble(self) -> Iterator[None]:
        tip_bubble.hide_tip()
        yield
        tip_bubble.hide_tip()

    @pytest.mark.parametrize("name", HEADER_LABELS)
    def test_unclipped_text_has_no_tip(self, qtbot, tmp_path, name: str) -> None:
        """머리 줄 글이 잘리지 않았으면 툴팁이 없고 들어가도 말풍선이 뜨지 않아야 한다.

        제목 「제목」 · 채널 「채널」 · 창 처음 폭 -> 툴팁 "", 들어감 -> 말풍선 없음
        """
        item = _header_item(tmp_path, name, long=False)
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        label = getattr(dialog, name)
        assert shown(label) == label.text(), "전제: 글이 잘리지 않았다"
        assert label.toolTip() == ""
        enter(label)
        assert bubble_text_for(label) is None

    @pytest.mark.parametrize("name", HEADER_LABELS)
    def test_clipped_text_tips_the_full_text(self, qtbot, tmp_path, name: str) -> None:
        """머리 줄 글이 잘렸으면 툴팁이 전체 글이고 들어가면 글 지연 뒤에 그 글이 말풍선으로 떠야 한다.

        긴 제목 · 긴 채널 이름(지어낸 글) · 창 최소폭 -> 툴팁 = 전체 글, 들어감 -> 지연 뒤 말풍선 글 = 전체 글
        (글 툴팁은 머문 뒤에 뜬다 — #629)
        """
        item = _header_item(tmp_path, name, long=True)
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        label = getattr(dialog, name)
        _narrow_dialog(dialog)
        assert shown(label) != label.text(), "전제: 글이 잘렸다"
        assert label.toolTip() == label.text()
        enter(label)
        qtbot.waitUntil(lambda: bubble_text_for(label) == label.text(), timeout=3000)

    @pytest.mark.parametrize("name", HEADER_LABELS)
    def test_tip_follows_clipping_as_the_dialog_resizes(self, qtbot, tmp_path, name: str) -> None:
        """창을 넓혀 잘림이 풀리면 툴팁이 없어지고 다시 좁혀 잘리면 전체 글 툴팁이 돌아와야 한다.

        긴 글 · 창 폭 = 최소폭 - 라벨 폭 + 글 폭 + 8 -> 잘림 없음 · 툴팁 "",
        창 최소폭으로 되돌림 -> 잘림 · 툴팁 = 전체 글
        """
        item = _header_item(tmp_path, name, long=True)
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        label = getattr(dialog, name)
        narrow = _narrow_dialog(dialog)
        assert shown(label) != label.text(), "전제: 최소폭에서 글이 잘렸다"
        full = label.fontMetrics().horizontalAdvance(label.text())
        # 창 폭에서 라벨 바깥 몫은 그대로 두고 라벨에 글 폭 + 여유(8 — sizeHint의 +4보다 넉넉히)를 준다
        _resize_dialog(dialog, narrow - label.width() + full + 8)
        assert shown(label) == label.text(), "전제: 넓힌 창에서 글이 다 보인다"
        assert label.toolTip() == ""
        _resize_dialog(dialog, narrow)
        assert shown(label) != label.text(), "전제: 되돌린 폭에서 글이 다시 잘렸다"
        assert label.toolTip() == label.text()


class TestTipBubbles:
    """편집 창 · 구간 창의 툴팁은 말풍선으로 뜨고 Qt 기본 툴팁은 뜨지 않는다 (#550 inbox 128 · 지연은 #629)."""

    @pytest.fixture(autouse=True)
    def _hide_bubble(self) -> Iterator[None]:
        tip_bubble.hide_tip()
        yield
        tip_bubble.hide_tip()

    def test_edit_dialog_path_shows_the_full_path_in_the_bubble(self, qtbot, tmp_path) -> None:
        """편집 창의 저장 위치 글에 들어가면 글 지연 뒤에 전체 경로가 말풍선으로 뜨고 Qt 툴팁은 뜨지 않아야 한다.

        카드 편집 창 · 저장 위치 글 들어감 -> 지연 뒤 말풍선 글 = 저장 위치 글의 툴팁(전체 경로), Qt 툴팁 안 뜸
        (글 툴팁은 머문 뒤에 뜬다 — #629)
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        label = dialog.pathLabel
        assert label.toolTip(), "전제: 저장 위치 글에 툴팁이 있다"
        enter(label)
        qtbot.waitUntil(lambda: bubble_text_for(label) == label.toolTip(), timeout=3000)
        assert not qt_tooltip_shown(label)

    def test_section_dialog_buttons_show_their_tooltips_in_the_bubble(
        self,
        qtbot,
        tmp_path,
        basis,  # noqa: F811
    ) -> None:
        """구간 창의 첫 행 ✕ · 나중에 만든 행의 손잡이에 들어가면 그 툴팁이 말풍선으로 떠야 한다.

        편집 창 → 「구간 편집…」 · 조회 끝 · 「구간 추가」로 둘째 행 -> 첫 행 ✕와 둘째 행 손잡이에 들어가면
        각자 툴팁이 말풍선, Qt 툴팁 안 뜸(#586 — 구간 창의 툴팁은 손잡이와 ✕에만 있다)
        """
        item = _make_item(str(tmp_path))
        win = _window(tmp_path, item)
        dialog = _open(win, item)
        dialog.sectionButton.click()
        _pump()
        sections = dialog.sectionDialog
        assert sections is not None, "전제: 구간 창이 열렸다"
        qtbot.waitUntil(lambda: sections.viewModel().state != "loading", timeout=3000)
        _pump()
        sections.addButton.click()
        _pump()
        for widget in (sections._rows[0].deleteButton, sections._rows[1].handle):
            assert widget.toolTip(), f"전제: {widget.objectName()}에 툴팁이 있다"
            enter(widget)
            assert bubble_text_for(widget) == widget.toolTip()
            assert not qt_tooltip_shown(widget)
