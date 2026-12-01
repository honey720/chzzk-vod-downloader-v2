"""파일명 템플릿 — 설정 창 행 · 새 카드만 적용 · 받는 이름 · 편집 창 앞뒤 글 (#648).

실제 전역 QSS · 앱 스타일로 잰다. 설정 저장 · 등록 · 받기는 본 창의 실제 배선을 탄다. 기대값은 제품 상수를 읽지 않고
이 파일의 숫자와 위젯 기하로 낸다.
"""

import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QPushButton, QWidget
from pytestqt.qtbot import QtBot

import app.theme as theme
import app.viewmodels.content_viewmodel as content_viewmodel_module
from app.views.dialog import TAB_KEYS, SettingDialog
from app.views.mainWindow import VodDownloader
from core.models.download_state import DownloadState
from core.models.plan import TimeRange
from core.utils.paths import release_output_paths
from tests.app.gui.test_card_edit_dialog import _open as _open_edit
from tests.app.gui.test_download_tab import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    _drop_windows,
    _in_settings,
    _production_style,
    _register,
    fetch_streams,
    folders,
    open_window,
    warnings,
)
from tests.app.gui.test_section_edit_resume import _Engine
from tests.app.gui.test_section_editor import _make_item
from tests.support.settings_db import read_rows, read_settings, write_settings

# 설정 창을 활성으로 만드는 테스트가 있다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

ATTACHED = 4  # 입력 칸 ↔ 칩 ↔ 미리 보기, 칩 사이(px) — SPEC §10.1
COLUMNS = 3  # 칩 열 수
TOKENS = ["title", "resolution", "upload_date", "download_date", "video_id", "channel"]
DEFAULT = "{title} {resolution}"
WAIT_MS = 3000  # 창 활성 · 말풍선을 기다리는 한도(ms)
LIMIT = 100  # 템플릿 글자 수 상한
LONG = "긴채널" * 60  # 카드 편집 창 기본 폭을 넘는 채널명

Opener = Callable[..., SettingDialog]


def _pump() -> None:
    for _ in range(4):
        QApplication.processEvents()


@pytest.fixture
def opened(qtbot: QtBot) -> Opener:
    """다운로드 탭이 고른 채 활성인 설정 창을 여는 함수 — 파일명 템플릿 행이 보이게 굴린다."""

    def open_(template: str | None = None) -> SettingDialog:
        write_settings({} if template is None else {"fileNameTemplate": template})
        dialog = SettingDialog()
        qtbot.addWidget(dialog, before_close_func=lambda widget: widget.hide())
        dialog.show()
        qtbot.waitExposed(dialog)
        dialog.activateWindow()
        qtbot.waitUntil(dialog.isActiveWindow, timeout=WAIT_MS)
        dialog.showTab(TAB_KEYS.index("download"))
        _pump()
        bar = dialog.pageScroll["download"].verticalScrollBar()
        bar.setValue(bar.maximum())
        _pump()
        assert dialog.nameTemplate.isVisible(), "전제 — 보인다"
        return dialog

    return open_


def _rect(widget: QWidget, box: QWidget) -> QRect:
    return QRect(widget.mapTo(box, QPoint(0, 0)), widget.size())


def _save(dialog: SettingDialog) -> QPushButton:
    return dialog.dialogButtonBox.button(QDialogButtonBox.StandardButton.Save)


def _click_chip(dialog: SettingDialog, token: str) -> None:
    QTest.mouseClick(dialog.nameChips[token], Qt.MouseButton.LeftButton)
    _pump()


# ================================================================ 배치


@pytest.mark.parametrize("extra", [0, 10])
def test_chips_share_one_width_and_the_edges_of_the_field(opened: Opener, extra: int) -> None:
    """넣기 칩이 3열 같은 폭이고 두 끝이 입력 칸과 같으며 사이가 4여야 한다.

    최소폭 + 0 · + 10 -> 열마다 왼쪽 끝 하나, 첫 열 왼쪽 = 칸 왼쪽, 끝 열 오른쪽 = 칸 오른쪽,
    폭 차 ≤ 1(나머지 px), 칸 ↔ 칩 · 칩 줄 사이 · 칩 열 사이 · 칩 ↔ 미리 보기 = 4
    """
    dialog = opened()
    dialog.resize(dialog.minimumSizeHint().width() + extra, dialog.height())
    _pump()
    assert dialog.width() == dialog.minimumSizeHint().width() + extra, "전제 — 요청한 폭"
    box = dialog.nameTemplateBox
    field = _rect(dialog.nameTemplate, box)
    chips = [_rect(dialog.nameChips[token], box) for token in TOKENS]
    first, second = chips[:COLUMNS], chips[COLUMNS:]
    assert [c.left() for c in first] == [c.left() for c in second]
    assert (first[0].left(), first[-1].right()) == (field.left(), field.right())
    widths = [c.width() for c in chips]
    assert max(widths) - min(widths) <= 1, widths
    for row in (first, second):
        assert [b.left() - a.right() - 1 for a, b in zip(row, row[1:])] == [ATTACHED] * 2
    assert first[0].top() - field.bottom() - 1 == ATTACHED
    assert second[0].top() - first[0].bottom() - 1 == ATTACHED
    assert _rect(dialog.namePreview, box).top() - second[0].bottom() - 1 == ATTACHED


def test_preview_starts_on_the_left_of_the_field(opened: Opener) -> None:
    """미리 보기 글 왼쪽 끝이 입력 칸 왼쪽 끝과 같아야 한다.

    기본 템플릿 -> 미리 보기 라벨 왼쪽 = 입력 칸 왼쪽, 글 왼쪽 정렬
    """
    dialog = opened()
    preview = dialog.namePreview
    assert preview.isVisible()
    box = dialog.nameTemplateBox
    assert _rect(preview, box).left() == _rect(dialog.nameTemplate, box).left()
    assert preview.alignment() & Qt.AlignmentFlag.AlignLeft


# ================================================================ 넣기 칩


@pytest.mark.parametrize("token", TOKENS)
def test_chip_inserts_its_token_at_the_cursor(opened: Opener, token: str) -> None:
    """칩을 누르면 커서 자리에 그 토큰이 들어가고 커서가 토큰 뒤에 있어야 한다.

    "ab", 커서 1 · 칩 누름 -> "a{토큰}b", 커서 1 + 토큰 길이, 입력 칸 초점 그대로
    """
    dialog = opened("ab")
    dialog.nameTemplate.setFocus()
    dialog.nameTemplate.setCursorPosition(1)
    _click_chip(dialog, token)
    inserted = "{" + token + "}"
    assert dialog.nameTemplate.text() == f"a{inserted}b"
    assert dialog.nameTemplate.cursorPosition() == 1 + len(inserted)
    assert dialog.nameTemplate.hasFocus()


def test_chip_replaces_the_selected_text(opened: Opener) -> None:
    """고른 글이 있으면 칩이 그 글을 토큰으로 바꿔야 한다.

    "abc" 전체 고름 · 채널 칩 -> "{channel}"
    """
    dialog = opened("abc")
    dialog.nameTemplate.selectAll()
    _click_chip(dialog, "channel")
    assert dialog.nameTemplate.text() == "{channel}"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("a" * (LIMIT - 7), "a" * (LIMIT - 7) + "{title}"),
        ("a" * (LIMIT - 6), "a" * (LIMIT - 6)),
    ],
    ids=["fits", "over"],
)
def test_chip_does_not_insert_a_cut_token(opened: Opener, before: str, after: str) -> None:
    """토큰을 넣으면 100글자를 넘을 때 칩이 아무것도 넣지 않아야 한다.

    93글자 + {title}(7) -> 100글자, 94글자 + {title} -> 94글자 그대로
    """
    dialog = opened(before)
    dialog.nameTemplate.end(False)
    _click_chip(dialog, "title")
    assert dialog.nameTemplate.text() == after


def test_field_takes_at_most_a_hundred_characters(opened: Opener) -> None:
    """입력 칸에 100글자를 넘게 치면 100글자까지만 들어가야 한다.

    빈 칸에 "a" × 101 입력 -> 100글자
    """
    dialog = opened("")
    QTest.keyClicks(dialog.nameTemplate, "a" * (LIMIT + 1))
    assert dialog.nameTemplate.text() == "a" * LIMIT


# ================================================================ 오류


@pytest.mark.parametrize(
    "template", ["{title}/{resolution}", "{title}:", "{foo}", "{title}\x07"], ids=str.__repr__
)
def test_invalid_template_turns_the_field_red_and_save_off(
    qtbot: QtBot, opened: Opener, template: str
) -> None:
    """쓸 수 없는 템플릿이면 테두리가 빨강이고 오류 글이 뜨며 저장이 꺼지고 미리 보기가 비어야 한다.

    금지 문자 · 모르는 토큰 · 제어 문자 -> 테두리 stateFailed, 말풍선 글 있음, 저장 꺼짐, 미리 보기 ""
    """
    dialog = opened()
    dialog.nameTemplate.setText(template)
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    assert dialog.nameError.text()
    assert not _save(dialog).isEnabled()
    assert dialog.isDirty()
    assert dialog.namePreview.text() == ""
    image = dialog.nameTemplate.grab().toImage()
    edge = image.pixelColor(0, image.height() // 2)
    assert edge == QColor(theme.current_tokens()["stateFailed"])


def test_fixing_the_template_clears_the_error(qtbot: QtBot, opened: Opener) -> None:
    """오류가 난 템플릿을 고치면 테두리 · 오류 글이 사라지고 저장이 켜져야 한다.

    "{foo}" → "{title}" -> invalid 거짓, 오류 없음, 저장 켜짐, 미리 보기 글 있음
    """
    dialog = opened()
    dialog.nameTemplate.setText("{foo}")
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    dialog.nameTemplate.setText("{title}")
    _pump()
    assert dialog.nameTemplate.property("invalid") is False
    assert not dialog.nameError.hasError()
    assert _save(dialog).isEnabled()
    assert dialog.namePreview.text().endswith(".mp4")


def test_other_changes_do_not_turn_save_on_while_invalid(opened: Opener) -> None:
    """템플릿 오류가 있으면 다른 칸을 바꿔도 저장이 꺼져 있고 저장 키 · accept가 아무것도 쓰지 않아야 한다.

    "{foo}" · 해상도 바꿈 → 저장 키 · accept() -> 저장 꺼짐, 행 그대로, 창 보임
    """
    dialog = opened()
    before = read_rows()
    dialog.nameTemplate.setText("{foo}")
    dialog.defaultResolution.setCurrentIndex(1)
    assert not _save(dialog).isEnabled()
    QTest.keySequence(dialog, QKeySequence(QKeySequence.StandardKey.Save))
    dialog.accept()
    _pump()
    assert read_rows() == before
    assert dialog.isVisible()


def test_close_prompt_cannot_save_an_invalid_template(opened: Opener) -> None:
    """템플릿 오류가 있는 채로 닫으면 확인 창의 저장 버튼이 꺼져 있어야 한다.

    "{foo}" → close -> 확인 창 저장 꺼짐, 돌아가기 -> 창 보임
    """
    dialog = opened()
    dialog.nameTemplate.setText("{foo}")
    seen: dict = {}
    tries = WAIT_MS // 10

    def poll() -> None:
        nonlocal tries
        box = dialog.closePrompt
        if box is None or not box.isVisible():
            tries -= 1
            if tries > 0:
                QTimer.singleShot(10, poll)
            return
        seen["save"] = box.findChild(QPushButton, "closeSave").isEnabled()
        box.findChild(QPushButton, "closeBack").click()

    QTimer.singleShot(10, poll)
    dialog.close()
    _pump()
    assert seen == {"save": False}
    assert dialog.isVisible()


def test_escape_closes_the_error_first_and_then_the_window(qtbot: QtBot, opened: Opener) -> None:
    """오류 말풍선이 보이면 Esc가 말풍선만 닫고, 다시 누른 Esc가 창을 닫아야 한다.

    "{foo}" → Esc -> 말풍선 닫힘 · 창 보임 · 오류 남음, Esc -> 창 닫힘
    """
    dialog = opened()
    dialog.nameTemplate.setFocus()
    dialog.nameTemplate.setText("{foo}")
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    QTest.keyClick(dialog.windowHandle(), Qt.Key.Key_Escape)
    _pump()
    assert dialog.isVisible() and not dialog.nameError.isShowing()
    assert dialog.nameError.hasError()
    QTest.keyClick(dialog.windowHandle(), Qt.Key.Key_Escape)
    _pump()
    assert not dialog.isVisible()


def test_error_bubble_follows_the_field_when_the_page_scrolls(qtbot: QtBot, opened: Opener) -> None:
    """쪽을 굴리면 오류 말풍선이 입력 칸을 따라가고, 입력 칸이 가려지면 닫혀야 한다.

    최소 높이 창, 끝에서 10 위로 -> 말풍선 ↔ 칸 세로 거리 그대로, 맨 위로 -> 말풍선 닫힘
    """
    dialog = opened()
    dialog.resize(dialog.minimumSizeHint())
    _pump()
    bar = dialog.pageScroll["download"].verticalScrollBar()
    bar.setValue(bar.maximum() - 20)
    _pump()
    dialog.nameTemplate.setText("{foo}")
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)

    def gap() -> int:
        bubble = dialog.nameError.bubble()
        assert bubble is not None
        field = dialog.nameTemplate.mapToGlobal(QPoint(0, 0)).y()
        return bubble.mapToGlobal(QPoint(0, 0)).y() - field

    before = gap()
    bar.setValue(bar.value() + 10)
    _pump()
    assert dialog.nameError.isShowing()
    assert gap() == before
    bar.setValue(0)
    _pump()
    assert not dialog.nameError.isShowing() and dialog.nameError.hasError()


def test_error_bubble_closes_when_the_tab_changes(qtbot: QtBot, opened: Opener) -> None:
    """탭을 바꾸면 오류 말풍선이 닫혀야 한다.

    "{foo}" → 화면 탭 -> 말풍선 닫힘, 오류 남음
    """
    dialog = opened()
    dialog.nameTemplate.setText("{foo}")
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    dialog.showTab(TAB_KEYS.index("display"))
    _pump()
    assert not dialog.nameError.isShowing() and dialog.nameError.hasError()


# ================================================================ 미리 보기


def test_preview_shows_the_fixed_sample_without_a_waiting_card(opened: Opener) -> None:
    """대기 카드가 없으면 미리 보기가 고정 견본으로 푼 이름이어야 한다.

    "{upload_date} {video_id} {resolution} {download_date}"
    -> 「… 2026-01-01 1234567 1080p YYYY-MM-DD HH-MM.mp4」
    """
    dialog = opened("{upload_date} {video_id} {resolution} {download_date}")
    assert re.search(
        r"2026-01-01 1234567 1080p \d{4}-\d{2}-\d{2} \d{2}-\d{2}\.mp4$", dialog.namePreview.text()
    )


def test_preview_uses_the_first_waiting_card(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
) -> None:
    """목록에 대기 카드가 있으면 미리 보기가 보이는 차례의 첫 대기 카드로 푼 이름이어야 한다.

    완료 「가」 · 대기 「나」 · 대기 「다」 -> 「나 1080p.mp4」, "{channel}_{title}"로 바꿈 -> 「채널_나.mp4」
    """
    win = open_window()
    items = [_make_item(str(tmp_path), title=title) for title in ("가", "나", "다")]
    items[0].downloadState = DownloadState.FINISHED
    for item in items:
        win.contentManager.model.addItem(item)
    _pump()
    seen: list[str] = []

    def change(dialog: SettingDialog) -> None:
        seen.append(dialog.namePreview.text())
        dialog.nameTemplate.setText("{channel}_{title}")
        seen.append(dialog.namePreview.text())

    _in_settings(win, change, button="cancel")
    assert seen[0].endswith(" 나 1080p.mp4") and seen[1].endswith(" 채널_나.mp4")


def test_long_preview_is_elided_in_the_middle(opened: Opener) -> None:
    """미리 보기가 칸보다 길면 가운데가 말줄임되고 확장자가 보이며 창 최소폭이 그대로여야 한다.

    "W" × 100 -> 보이는 글 가운데 「…」, 끝 ".mp4", 최소폭 그대로
    """
    dialog = opened()
    width = dialog.minimumSizeHint().width()
    dialog.nameTemplate.setText("W" * LIMIT)
    _pump()
    preview = dialog.namePreview
    assert preview.isVisible() and preview.isElided()
    shown = super(type(preview), preview).text()
    assert "…" in shown[1:-1] and shown.endswith("mp4")
    assert dialog.minimumSizeHint().width() == width


# ================================================================ 새 카드만 · 받는 이름


def _choose_template(value: str) -> Callable[[SettingDialog], None]:
    return lambda dialog: dialog.nameTemplate.setText(value)


@pytest.mark.usefixtures("fetch_streams")
def test_cards_added_after_saving_use_the_template(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """템플릿을 저장하면 그 뒤 추가하는 카드만 새 템플릿 이름으로 받아야 한다.

    카드 1 등록 → "{channel}_{video_id}" 저장 → 카드 2 등록 → 받기
    -> 행 = 새 템플릿, 카드 1 "제목 1080p.mp4", 카드 2 "채널_2.mp4"
    """
    started: list = []
    monkeypatch.setattr(
        "app.views.mainWindow.DownloadViewModel.start", lambda self, item: started.append(item)
    )
    win = open_window()
    assert win.saveLocations.choose(folders("받기"))
    _register(qtbot, win, 1)
    _in_settings(win, _choose_template("{channel}_{video_id}"))
    assert read_settings()["fileNameTemplate"] == "{channel}_{video_id}"
    _register(qtbot, win, 2)
    for row in (0, 1):
        win.contentManager.onDownload(win.contentManager.model.itemAt(row))
    _pump()
    names = [os.path.basename(item.output_path) for item in started]
    assert names == ["제목 1080p.mp4", "채널_2.mp4"]


class _HeldFetchJob(QObject):
    """끝을 테스트가 정하는 조회 작업 — 만든 작업을 `made`에 모은다."""

    finished = Signal(object, str)
    error = Signal(str)
    made: list = []

    def __init__(self, vod_url: str, cookies: dict, path: str) -> None:
        super().__init__()
        self.vod_url, self.path = vod_url, path
        _HeldFetchJob.made.append(self)

    def run(self) -> None:
        pass


@pytest.mark.usefixtures("fetch_streams")
def test_template_is_taken_when_the_card_is_registered(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """조회 중에 템플릿을 저장하면 그 카드는 등록한 때의 템플릿이어야 한다.

    등록(기본 템플릿) → "{channel}" 저장 → 조회 끝 -> 카드 템플릿 "{title} {resolution}"
    """
    _HeldFetchJob.made = []
    monkeypatch.setattr(content_viewmodel_module, "FetchJob", _HeldFetchJob)
    win = open_window()
    assert win.saveLocations.choose(folders("받기"))
    win.urlInput.setText("https://chzzk.naver.com/video/1")
    win.fetchButton.click()
    _in_settings(win, _choose_template("{channel}"))
    job = _HeldFetchJob.made[0]
    metadata = {"title": "제목", "channelName": "채널", "createdDate": "", "duration": 60}
    job.finished.emit((job.vod_url, metadata, [[1080, "u"]], 1080, "u", job.path, None), "video")
    qtbot.waitUntil(lambda: not win.contentManager.isFetching(), timeout=WAIT_MS)
    assert win.contentManager.model.itemAt(0).name_template == DEFAULT
    assert read_settings()["fileNameTemplate"] == "{channel}"


def test_section_files_use_the_card_template(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
) -> None:
    """구간 카드를 받으면 구간 파일 이름이 카드의 템플릿 + _N이어야 한다.

    "{channel} {title}" · 구간 둘 · 받기 -> "채널 제목_1.mp4" · "채널 제목_2.mp4"
    """
    item = _make_item(str(tmp_path))
    item.name_template = "{channel} {title}"
    item.selections = (TimeRange(0.0, 60.0), TimeRange(120.0, 180.0))
    win = open_window()
    win.contentManager.model.addItem(item)
    _pump()
    engine = _Engine()
    win.downloadViewModel._service = engine
    win.downloadButton.click()
    _pump()
    paths = engine.submissions[0]["content"].selection_paths
    release_output_paths(paths)
    assert [os.path.basename(path) for path in paths] == ["채널 제목_1.mp4", "채널 제목_2.mp4"]


# ================================================================ 카드 편집 창


def test_edit_dialog_shows_the_template_around_the_title(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
) -> None:
    """편집 창은 칸에 제목만, 앞뒤에 카드 템플릿의 나머지를 보이고 저장하면 제목만 바꿔야 한다.

    "[{channel}] {title} {resolution}" -> 앞 "[채널] " · 칸 "제목" · 뒤 " 1080p.mp4", 「새 이름」 저장 -> item.title
    """
    item = _make_item(str(tmp_path))
    item.name_template = "[{channel}] {title} {resolution}"
    win = open_window()
    win.contentManager.model.addItem(item)
    _pump()
    dialog = _open_edit(win, item)
    assert dialog.headLabel.isVisible() and dialog.tailLabel.isVisible()
    shown = (dialog.headLabel.text(), dialog.nameEdit.text(), dialog.tailLabel.text())
    assert shown == ("[채널] ", "제목", " 1080p.mp4")
    dialog.nameEdit.setText("새 이름")
    dialog.saveButton.click()
    _pump()
    assert (item.title, item.name_template) == ("새 이름", "[{channel}] {title} {resolution}")


def test_edit_dialog_hides_the_empty_head(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
) -> None:
    """기본 템플릿이면 편집 창의 앞 글이 숨고 뒤 글이 잘리지 않아야 한다.

    "{title} {resolution}" -> 앞 글 숨음, 뒤 글 보임 · 말줄임 없음
    """
    item = _make_item(str(tmp_path))
    win = open_window()
    win.contentManager.model.addItem(item)
    _pump()
    dialog = _open_edit(win, item)
    assert not dialog.headLabel.isVisible()
    assert dialog.tailLabel.isVisible() and not dialog.tailLabel.isElided()


def test_long_channel_does_not_widen_the_edit_dialog(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
) -> None:
    """앞뒤 글이 길면 말줄임되고 창 최소폭이 기본 템플릿일 때와 같아야 한다.

    채널 180글자 · "{channel} {title} {channel}" -> 최소폭 그대로, 앞뒤 글 말줄임, 칸 폭 ≥ 160
    """
    item = _make_item(str(tmp_path))
    win = open_window()
    win.contentManager.model.addItem(item)
    _pump()
    dialog = _open_edit(win, item)
    width = dialog.minimumWidth()
    dialog.reject()
    _pump()
    item.channel_name = LONG
    item.name_template = "{channel} {title} {channel}"
    dialog = _open_edit(win, item)
    assert dialog.minimumWidth() == width
    assert dialog.headLabel.isElided() and dialog.tailLabel.isElided()
    assert dialog.nameEdit.width() >= 160
