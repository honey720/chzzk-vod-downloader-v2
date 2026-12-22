"""파일명 템플릿 — 설정 창 행 · 등록 때 채우는 이름 · 받는 이름 · 편집 창 파일명 칸 (#648).

실제 전역 QSS · 앱 스타일로 잰다. 설정 저장 · 등록 · 받기는 본 창의 실제 배선을 탄다. 기대값은 제품 상수를 읽지 않고
이 파일의 숫자와 위젯 기하로 낸다.
"""

import os
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QPushButton, QWidget
from pytestqt.qtbot import QtBot

import app.theme as theme
import app.viewmodels.content_viewmodel as content_viewmodel_module
from app.viewmodels.content_item import ContentItem
from app.views.settings_dialog import TAB_KEYS, SettingDialog
from app.views.main_window import VodDownloader
from core.models.plan import TimeRange
from core.utils.paths import release_output_paths
from app.widgets import tip_bubble
from tests.app.gui.card_helpers import bubble_text_for, send_enter
from tests.app.gui.test_card_edit_dialog import _open as _open_edit
from tests.app.gui.test_card_edit_dialog import _pick as _pick_edit
from tests.app.gui.test_download_tab import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    CARD_WAIT_MS,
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
from tests.app.gui.test_dialog_tip_delay import _hide_bubble  # noqa: F401 — 픽스처
from tests.app.gui.test_setting_check_rows import language  # noqa: F401 — 픽스처
from tests.support.settings_db import read_rows, read_settings, write_settings
from tests.app.gui.active_wait import activate_and_wait
from tests.app.gui.window_resize import resize_synced

# 설정 창을 활성으로 만드는 테스트가 있다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

ATTACHED = 4  # 입력 칸 ↔ 칩 ↔ 미리 보기, 칩 사이(px) — SPEC §10.1
COLUMNS = 3  # 칩 열 수
TOKENS = ["title", "resolution", "live_date", "added_date", "video_id", "channel"]
DEFAULT = "{video_id} {channel} {title} {resolution}"  # 기본 템플릿(오너 2026-12-02)
SHORT = "{video_id}"  # 미리 보기가 어느 창 폭에서나 한 줄인 템플릿
WAIT_MS = 3000  # 창 활성 · 말풍선을 기다리는 한도(ms)
LIMIT = 100  # 템플릿 글자 수 상한
# 창 최소폭에서 미리 보기가 세 줄을 넘는 템플릿 — 토큰 7자가 견본 제목 29자로 늘어 글자 폭에 덜 기댄다(#732)
OVERFLOW = "{title}" * (LIMIT // len("{title}"))
MAX_WINDOW = 584  # 설정 창 최대 폭(px) — 칸 560 + 바깥 여백 12 × 2(SPEC §10.1)
LONG = "긴채널" * 60  # 카드 편집 창 기본 폭을 넘는 채널명
# 언어 → 토큰 → (칩 글, 툴팁) — 오너 2026-12-03
CHIP_NAMES = {
    "ko_KR": {
        "title": ("원래 제목", "영상의 원래 제목"),
        "resolution": ("해상도", "고른 해상도(예: 1080p)"),
        "live_date": ("라이브 날짜", "방송이 켜진 날"),
        "added_date": ("추가한 날짜", "영상을 목록에 추가한 날"),
        "video_id": ("영상 ID", "영상 주소 끝의 번호"),
        "channel": ("채널", "채널 이름"),
    },
    "en_US": {
        "title": ("Title", "The video's original title"),
        "resolution": ("Resolution", "The chosen resolution, like 1080p"),
        "live_date": ("Live date", "The day the stream went live"),
        "added_date": ("Date added", "The day the video was added to the list"),
        "video_id": ("Video ID", "The number at the end of the video address"),
        "channel": ("Channel", "The channel name"),
    },
}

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
        activate_and_wait(qtbot, dialog, WAIT_MS)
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


def _edge(field: QWidget) -> QColor:
    """칸 왼쪽 끝 가운데 픽셀 — 테두리 색."""
    image = field.grab().toImage()
    return image.pixelColor(0, image.height() // 2)


def _failed() -> QColor:
    return QColor(theme.current_tokens()["stateFailed"])


def _click_chip(dialog: SettingDialog, token: str) -> None:
    QTest.mouseClick(dialog.nameChips[token], Qt.MouseButton.LeftButton)
    _pump()


# ================================================================ 배치


@pytest.mark.parametrize("extra", [0, 10])
def test_chips_share_one_width_and_the_edges_of_the_field(opened: Opener, extra: int) -> None:
    """넣기 칩이 3열 같은 폭이고 두 끝이 입력 칸과 같으며 사이가 4여야 한다.

    칩 여섯(3 + 3)
    최소폭 + 0 · + 10 -> 열마다 왼쪽 끝 하나, 첫 열 왼쪽 = 칸 왼쪽, 끝 열 오른쪽 = 칸 오른쪽,
    폭 차 ≤ 1(나머지 px), 칸 ↔ 칩 · 칩 줄 사이 · 칩 열 사이 · 칩 ↔ 미리 보기 = 4
    """
    dialog = opened()
    resize_synced(dialog, dialog.minimumSizeHint().width() + extra, dialog.height())
    _pump()
    assert dialog.width() == dialog.minimumSizeHint().width() + extra, "전제 — 요청한 폭"
    box = dialog.nameTemplateBox
    field = _rect(dialog.nameTemplate, box)
    chips = [_rect(dialog.nameChips[token], box) for token in TOKENS]
    first, second = chips[:COLUMNS], chips[COLUMNS:]
    assert [c.left() for c in first[: len(second)]] == [c.left() for c in second]
    assert (first[0].left(), first[-1].right()) == (field.left(), field.right())
    widths = [c.width() for c in chips]
    assert max(widths) - min(widths) <= 1, widths
    for row in (first, second):
        assert [b.left() - a.right() - 1 for a, b in zip(row, row[1:])] == [ATTACHED] * (
            len(row) - 1
        )
    assert first[0].top() - field.bottom() - 1 == ATTACHED
    assert second[0].top() - first[0].bottom() - 1 == ATTACHED
    assert _rect(dialog.namePreview, box).top() - second[0].bottom() - 1 == ATTACHED


@pytest.mark.parametrize("code", ["ko_KR", "en_US"])
def test_chips_show_the_token_names_and_tips(
    opened: Opener,
    language: Callable[[str], None],  # noqa: F811
    code: str,
) -> None:
    """넣기 칩의 글이 「+ 칩 이름」이고 툴팁이 그 토큰의 뜻이어야 한다.

    ko_KR · en_US -> CHIP_NAMES 표
    """
    language(code)
    dialog = opened()
    shown = {token: (chip.text(), chip.toolTip()) for token, chip in dialog.nameChips.items()}
    assert shown == {token: ("+ " + text, tip) for token, (text, tip) in CHIP_NAMES[code].items()}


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


def test_saved_template_with_an_emoji_opens_with_the_cursor_at_the_end(opened: Opener) -> None:
    """이모지가 든 템플릿으로 창을 열면 커서가 글 끝이고 칩이 끝에 들어가야 한다.

    "😀{title}"(UTF-16 9단위) · 칩 「해상도」 -> 커서 9, 글 "😀{title}{resolution}"
    """
    dialog = opened("😀{title}")
    field = dialog.nameTemplate
    assert field.cursorPosition() == 9  # 이모지 2 + 「{title}」 7
    field.setFocus()
    _click_chip(dialog, "resolution")
    assert field.text() == "😀{title}{resolution}"


def test_token_inserted_by_a_chip_is_painted(qtbot: QtBot, opened: Opener) -> None:
    """칩으로 넣은 토큰이면 그 토큰 범위에 연한 강조 면이 있어야 한다.

    "ab", 커서 1 · 제목 칩 -> 「{title}」 범위(1 ~ 8) 가운데 세로 줄에 accent를 fieldBg 위 0.2로 얹은 픽셀
    """
    dialog = opened("ab")
    field = dialog.nameTemplate
    field.setFocus()
    field.setCursorPosition(1)
    _click_chip(dialog, "title")
    tokens = theme.current_tokens()
    face = (
        round(
            int(tokens["fieldBg"][i : i + 2], 16) * 0.8 + int(tokens["accent"][i : i + 2], 16) * 0.2
        )
        for i in (1, 3, 5)
    )
    accent = QColor("#" + "".join(f"{value:02x}" for value in face))

    def painted() -> bool:
        field.setCursorPosition(1)
        left = field.cursorRect().center().x()
        field.setCursorPosition(8)
        right = field.cursorRect().center().x()
        image = field.grab().toImage()
        # 그림은 기기 픽셀 — 위젯 좌표 · 테두리 폭을 배율만큼 늘린다
        ratio = image.devicePixelRatio()
        x = int((left + right) // 2 * ratio)
        edge = round(2 * ratio)
        # 위아래 테두리 두 줄(초점이면 accent)은 보지 않는다
        return any(image.pixelColor(x, y) == accent for y in range(edge, image.height() - edge))

    qtbot.waitUntil(painted, timeout=WAIT_MS)


def test_ctrl_z_after_a_chip_removes_only_the_chip_token(opened: Opener) -> None:
    """글자를 친 뒤 칩을 누르고 Ctrl+Z를 치면 칩 토큰만 빠져야 한다.

    빈 칸 · 「ab」 입력 · 제목 칩 -> "ab{title}", Ctrl+Z -> "ab", Ctrl+Z -> ""
    """
    dialog = opened()
    field = dialog.nameTemplate
    field.clear()
    field.setFocus()
    QTest.keyClicks(field, "ab")
    _click_chip(dialog, "title")
    assert field.text() == "ab{title}" and field.hasFocus(), "전제"
    QTest.keyClick(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "ab"
    QTest.keyClick(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == ""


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
    dialog = opened()
    dialog.nameTemplate.clear()
    QTest.keyClicks(dialog.nameTemplate, "a" * (LIMIT + 1))
    assert dialog.nameTemplate.text() == "a" * LIMIT


# ================================================================ 오류


@pytest.mark.parametrize(
    "template", ["{title}/{resolution}", "{title}:", "{foo}", "{title}\x07"], ids=str.__repr__
)
def test_invalid_template_turns_the_field_red_and_save_off(
    qtbot: QtBot, opened: Opener, template: str
) -> None:
    """쓸 수 없는 템플릿이면 오류 글이 뜨고 저장이 꺼지며 미리 보기가 비고 초점이 있어도 테두리가 오류색이어야 한다.

    금지 문자 · 모르는 토큰 · 제어 문자, 칸에 초점 -> invalid 참, 테두리 = stateFailed(focus ring 색 아님),
    툴팁 글 있음, 저장 꺼짐, 미리 보기 ""
    """
    dialog = opened()
    dialog.nameTemplate.setFocus()
    _pump()
    assert dialog.nameTemplate.hasFocus(), "전제 — 칸에 초점"
    assert _edge(dialog.nameTemplate) != _failed(), "전제 — focus ring은 오류색이 아니다"
    dialog.nameTemplate.setText(template)
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    assert dialog.nameError.text()
    assert not _save(dialog).isEnabled()
    assert dialog.isDirty()
    assert dialog.namePreview.text() == ""
    assert dialog.nameTemplate.isInvalid()
    assert dialog.nameTemplate.hasFocus()
    assert _edge(dialog.nameTemplate) == _failed()


def test_unknown_token_edge_is_red_without_focus(qtbot: QtBot, opened: Opener) -> None:
    """초점이 없는 템플릿 칸에 모르는 토큰이 있으면 테두리가 오류색이어야 한다.

    초점은 기본 해상도 칸, "{titl}" -> 템플릿 칸 초점 없음, 테두리 = stateFailed
    """
    dialog = opened()
    dialog.defaultResolution.setFocus()
    _pump()
    assert not dialog.nameTemplate.hasFocus(), "전제 — 초점이 다른 칸"
    assert _edge(dialog.nameTemplate) != _failed(), "전제 — 평소 테두리는 오류색이 아니다"
    dialog.nameTemplate.setText("{titl}")
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    assert not dialog.nameTemplate.hasFocus()
    assert _edge(dialog.nameTemplate) == _failed()


def test_fixing_the_token_brings_back_the_focus_edge(qtbot: QtBot, opened: Opener) -> None:
    """초점이 있는 칸에서 모르는 토큰을 고치면 테두리가 바로 평소 focus ring으로 돌아와야 한다.

    focus ring 색 기록 → "{titl}"(오류색) → "{title}" -> 테두리 = 기록한 focus ring 색
    """
    dialog = opened()
    dialog.nameTemplate.setFocus()
    _pump()
    focused = _edge(dialog.nameTemplate)
    dialog.nameTemplate.setText("{titl}")
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    assert _edge(dialog.nameTemplate) == _failed(), "전제 — 오류색"
    dialog.nameTemplate.setText("{title}")
    _pump()
    assert dialog.nameTemplate.hasFocus()
    assert _edge(dialog.nameTemplate) == focused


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
    resize_synced(dialog, dialog.minimumSizeHint())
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


@pytest.mark.parametrize(
    ("today", "live"),
    [
        (date(2026, 12, 3), "2026-12-01"),
        (date(2026, 3, 1), "2026-02-27"),  # 달 · 2월 끝을 넘는다
        (date(2027, 1, 1), "2026-12-30"),  # 해를 넘는다
    ],
    ids=str,
)
def test_preview_shows_the_sample_dates_and_numbers(
    opened: Opener, monkeypatch: pytest.MonkeyPatch, today: date, live: str
) -> None:
    """미리 보기의 라이브 날짜가 오늘 − 2일, 추가한 날짜가 오늘, 영상 ID · 해상도가 견본 값이어야 한다.

    오늘 고정, "{live_date} {video_id} {resolution} {added_date}"
    -> 「{live} 10482937 1080p {today}.mp4」
    """
    monkeypatch.setattr("app.views.settings_dialog.date", _Day)
    monkeypatch.setattr(_Day, "current", today)
    dialog = opened("{live_date} {video_id} {resolution} {added_date}")
    expected = f"{live} 10482937 1080p {today.isoformat()}.mp4"
    assert dialog.namePreview.text().endswith(expected)


# 언어 → 미리 보기 "{channel} - {title}"의 이름(오너 2026-12-03)
SAMPLE_NAMES = {
    "ko_KR": "하루방송 - 주말 저녁 게임 방송 다시보기.mp4",
    "en_US": "DailyStream - Weekend evening gaming stream.mp4",
}


@pytest.mark.parametrize("code", ["ko_KR", "en_US"])
def test_preview_shows_the_sample_channel_and_title(
    opened: Opener,
    language: Callable[[str], None],  # noqa: F811
    code: str,
) -> None:
    """미리 보기의 채널 · 제목이 화면 언어의 견본 값이어야 한다.

    ko_KR · en_US, "{channel} - {title}" -> SAMPLE_NAMES 표
    """
    language(code)
    dialog = opened("{channel} - {title}")
    assert dialog.namePreview.text().endswith(SAMPLE_NAMES[code])


def test_preview_ignores_the_waiting_cards(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
) -> None:
    """목록에 대기 카드가 있어도 미리 보기가 고정 견본으로 푼 이름이어야 한다.

    대기 「나」 · 대기 「다」(채널 「채널」), "{channel}_{title}"로 바꿈
    -> 미리 보기에 「나」 · 「다」 없음, 「DailyStream_Weekend evening gaming stream.mp4」
    """
    win = open_window()
    for title in ("나", "다"):
        win.contentManager.model.addItem(_make_item(str(tmp_path), title=title))
    _pump()
    seen: list[str] = []

    def change(dialog: SettingDialog) -> None:
        dialog.nameTemplate.setText("{channel}_{title}")
        seen.append(dialog.namePreview.text())

    _in_settings(win, change, button="cancel")
    assert seen[0].endswith("DailyStream_Weekend evening gaming stream.mp4")
    assert "나" not in seen[0] and "다" not in seen[0]


def _shown_lines(preview: QLabel) -> list[str]:
    """미리 보기에 보이는 줄 목록 — 라벨이 실제로 그리는 글."""
    return QLabel.text(preview).split("\n")


def _assert_fits(preview: QLabel) -> None:
    """미리 보기 높이가 보이는 글을 다 그릴 만큼이고 한 줄을 더 남기지 않는지 단언한다.

    필요한 높이는 Qt가 여러 줄 글을 그릴 때 쓰는 `QFontMetrics.boundingRect`로 잰다 — 대체 글꼴(한글) 줄 높이 포함.
    """
    metrics = QFontMetrics(preview.font())
    flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
    need = metrics.boundingRect(QRect(0, 0, 100000, 100000), flags, QLabel.text(preview)).height()
    assert need <= preview.height() < need + metrics.lineSpacing(), (preview.height(), need)


def _just_over(dialog: SettingDialog, unit: str, width: int) -> str:
    """`unit`을 이어 붙여 미리 보기 전체 이름이 `width`를 처음 넘는 템플릿을 넣고 돌려준다."""
    preview = dialog.namePreview
    metrics = QFontMetrics(preview.font())
    template = unit
    while len(template) + len(unit) <= LIMIT:
        dialog.nameTemplate.setText(template)
        _pump()
        if metrics.horizontalAdvance(preview.text()) > width:
            return template
        template += unit
    raise AssertionError(f"전제 — {LIMIT}자 안에 폭 {width}을 넘는 이름이 없다")


def _width_to(dialog: SettingDialog, width: int) -> None:
    """창 폭을 바꾸고 실제 폭이 요청과 같은지 단언한다."""
    resize_synced(dialog, width, dialog.height())
    _pump()
    assert dialog.width() == width, f"전제 — 요청 폭 {width}, 실제 {dialog.width()}"


def test_short_preview_is_one_line(opened: Opener) -> None:
    """짧은 템플릿이면 미리 보기가 한 줄 · 잘리지 않음 · 툴팁 없음이어야 한다.

    창 최소폭 · "{video_id}" -> 보이는 줄 하나 = 전체 글, 높이 = 그 줄을 그리는 높이, 툴팁 ""
    """
    dialog = opened(SHORT)
    _width_to(dialog, dialog.minimumSizeHint().width())
    preview = dialog.namePreview
    assert preview.isVisible()
    assert _shown_lines(preview) == [preview.text()]
    _assert_fits(preview)
    assert not preview.isElided() and preview.toolTip() == ""


@pytest.mark.parametrize("unit", ["{title} ", "{video_id}"], ids=["spaces", "no-spaces"])
def test_long_preview_wraps_and_shows_the_whole_name(opened: Opener, unit: str) -> None:
    """한 줄을 넘는 미리 보기면 줄 바꿈으로 전체 이름이 보이고 행 높이가 줄 수만큼 늘어야 한다.

    창 최소폭 · 이름이 한 줄을 처음 넘는 템플릿(「{title} 」 반복 · 띄어쓰기 없는 「{video_id}」 반복)
    -> 보이는 줄 2 ~ 3, 줄을 이으면 전체 글, 잘리지 않음, 툴팁 "", 미리 보기 높이 = 그 줄들을 그리는 높이,
    템플릿 상자가 미리 보기가 높아진 만큼 높아짐, 창 최소폭 그대로
    """
    dialog = opened()
    least = dialog.minimumSizeHint().width()
    _width_to(dialog, least)
    preview = dialog.namePreview
    dialog.nameTemplate.setText(SHORT)
    _pump()
    assert len(_shown_lines(preview)) == 1, "전제 — 짧은 템플릿은 한 줄"
    box_before = dialog.nameTemplateBox.height()
    preview_before = preview.height()
    _just_over(dialog, unit, preview.width())
    lines = _shown_lines(preview)
    assert preview.isVisible()
    assert 2 <= len(lines) <= 3, lines
    assert "".join(lines) == preview.text()
    if unit == "{video_id}":
        assert " " not in preview.text().split(" ", 1)[1]
    assert not preview.isElided() and preview.toolTip() == ""
    _assert_fits(preview)
    assert dialog.nameTemplateBox.height() - box_before == preview.height() - preview_before > 0
    assert dialog.minimumSizeHint().width() == least


@pytest.mark.usefixtures("_hide_bubble")
def test_very_long_preview_elides_the_end_and_tips_the_whole_name(
    qtbot: QtBot, opened: Opener
) -> None:
    """세 줄을 넘는 미리 보기면 셋째 줄 끝이 말줄임이고 머문 뒤 툴팁이 전체 이름이어야 한다.

    창 최소폭 · "{title}" × 14 -> 세 줄, 셋째 줄 끝 「…」, 잘림, 툴팁 = 전체 글, 창 최소폭 그대로
    미리 보기 들어감 -> 바로는 툴팁 없음 · 기다리는 위젯 = 미리 보기, 600ms 뒤 툴팁 글 = 전체 이름
    """
    dialog = opened()
    least = dialog.minimumSizeHint().width()
    _width_to(dialog, least)
    dialog.nameTemplate.setText(OVERFLOW)
    _pump()
    preview = dialog.namePreview
    metrics = QFontMetrics(preview.font())
    assert metrics.horizontalAdvance(preview.text()) > 3 * preview.width(), "전제 — 세 줄을 넘는다"
    lines = _shown_lines(preview)
    assert preview.isVisible()
    assert len(lines) == 3 and lines[-1].endswith("…")
    assert preview.text().startswith("".join(lines)[:-1])
    assert preview.isElided() and preview.toolTip() == preview.text()
    _assert_fits(preview)
    assert dialog.minimumSizeHint().width() == least
    send_enter(preview)
    assert bubble_text_for(preview) is None
    assert tip_bubble.tip_filter().pending() is preview
    qtbot.waitUntil(lambda: bubble_text_for(preview) == preview.text(), timeout=WAIT_MS)


def test_preview_lines_follow_the_window_width(opened: Opener) -> None:
    """창을 넓히고 좁히면 미리 보기 줄 수 · 높이가 폭에 맞춰 바뀌어야 한다.

    창 최소폭에서 이름이 한 줄을 처음 넘는 템플릿("W" 반복) -> 두 줄, 창 최대 폭(584) -> 한 줄, 다시 최소폭 -> 두 줄,
    높이는 늘 보이는 줄들을 그리는 높이
    """
    dialog = opened()
    least = dialog.minimumSizeHint().width()
    _width_to(dialog, least)
    preview = dialog.namePreview
    _just_over(dialog, "W", preview.width())
    assert len(_shown_lines(preview)) == 2, "전제 — 최소폭에서 두 줄"
    _width_to(dialog, MAX_WINDOW)
    metrics = QFontMetrics(preview.font())
    assert metrics.horizontalAdvance(preview.text()) <= preview.width(), (
        "전제 — 최대 폭에서 한 줄에 든다"
    )
    assert _shown_lines(preview) == [preview.text()]
    _assert_fits(preview)
    _width_to(dialog, least)
    assert len(_shown_lines(preview)) == 2
    _assert_fits(preview)


def test_changing_the_template_redoes_the_lines_and_the_tip(opened: Opener) -> None:
    """템플릿을 바꾸면 미리 보기 줄 수 · 잘림 · 툴팁이 새 이름으로 다시 맞춰져야 한다.

    창 최소폭 · "{title}" × 14(세 줄 · 툴팁 있음) -> "{video_id}" -> 한 줄 · 툴팁 "" · 높이 = 그 줄을 그리는 높이
    -> 다시 "{title}" × 14 -> 세 줄 · 툴팁 = 전체 글
    """
    dialog = opened()
    _width_to(dialog, dialog.minimumSizeHint().width())
    preview = dialog.namePreview
    dialog.nameTemplate.setText(OVERFLOW)
    _pump()
    assert preview.isElided(), "전제 — 잘림"
    dialog.nameTemplate.setText(SHORT)
    _pump()
    assert _shown_lines(preview) == [preview.text()]
    assert not preview.isElided() and preview.toolTip() == ""
    _assert_fits(preview)
    dialog.nameTemplate.setText(OVERFLOW)
    _pump()
    assert len(_shown_lines(preview)) == 3
    assert preview.toolTip() == preview.text()


# ================================================================ 등록 때 채우는 이름 · 받는 이름


def test_empty_template_shows_the_default_in_the_field_and_preview(opened: Opener) -> None:
    """빈 템플릿을 저장해 두었으면 칸 · 미리 보기가 기본 템플릿이어야 하고, 비운 칸은 흐린 글로 기본 템플릿을 보여야 한다.

    저장된 "" -> 칸 "{video_id} {channel} {title} {resolution}" · 미리 보기 「10482937 DailyStream Weekend evening gaming stream 1080p.mp4」,
    칸 비움 -> 흐린 글 = 기본 템플릿 · 미리 보기 같음
    """
    dialog = opened("")
    assert dialog.nameTemplate.text() == DEFAULT
    expected = "10482937 DailyStream Weekend evening gaming stream 1080p.mp4"
    assert dialog.namePreview.text().endswith(expected)
    dialog.nameTemplate.clear()
    assert dialog.nameTemplate.placeholderText() == DEFAULT
    assert dialog.namePreview.text().endswith(expected)


@pytest.mark.usefixtures("fetch_streams")
def test_saving_an_empty_template_saves_the_default(
    open_window: Callable[[], VodDownloader],  # noqa: F811
) -> None:
    """템플릿 칸을 비우고 저장하면 설정에 기본 템플릿이 저장되어야 한다.

    저장된 "{channel}" → 칸 비움 · 저장 -> 설정 fileNameTemplate "{video_id} {channel} {title} {resolution}"
    """
    write_settings({"fileNameTemplate": "{channel}"})
    win = open_window()
    _in_settings(win, _choose_template(""))
    assert read_settings()["fileNameTemplate"] == DEFAULT


def _choose_template(value: str) -> Callable[[SettingDialog], None]:
    return lambda dialog: dialog.nameTemplate.setText(value)


def _started(monkeypatch: pytest.MonkeyPatch) -> list:
    """받기 시작을 엔진에 넘기지 않고 모은다 — 산출물 경로는 정해진 뒤다."""
    started: list = []
    monkeypatch.setattr(
        "app.views.main_window.DownloadViewModel.start", lambda self, item: started.append(item)
    )
    return started


@pytest.mark.usefixtures("fetch_streams")
def test_cards_added_after_saving_use_the_template(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """템플릿을 저장하면 그 뒤 추가하는 카드만 새 템플릿 이름으로 받아야 한다.

    카드 1 등록(기본) → "{channel}_{video_id}" 저장 → 카드 2 등록 → 받기
    -> 행 = 새 템플릿, 카드 1 "1 채널 제목 1080p.mp4", 카드 2 "채널_2.mp4"
    """
    started = _started(monkeypatch)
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
    assert names == ["1 채널 제목 1080p.mp4", "채널_2.mp4"]


@pytest.mark.usefixtures("fetch_streams")
def test_registered_name_follows_the_default_resolution(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
) -> None:
    """기본 해상도가 조회 결과의 가장 높은 것과 다르면 등록한 이름의 해상도 글이 기본 해상도여야 한다.

    기본 해상도 720 · 조회 360/720/1080 · 등록 -> 카드 파일 이름 "1 채널 제목 720p"
    """
    write_settings({"defaultResolution": 720})
    win = open_window()
    assert win.saveLocations.choose(folders("받기"))
    assert _register(qtbot, win, 1)[0] == 720, "전제 — 기본 해상도를 골랐다"
    assert win.contentManager.model.itemAt(0).file_name == "1 채널 제목 720p"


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
    """조회 중에 템플릿을 저장하면 그 카드는 등록한 때의 템플릿으로 채운 이름이어야 한다.

    등록(기본 템플릿) → "{channel}" 저장 → 조회 끝 -> 카드 파일 이름 "1 채널 제목 1080p"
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
    assert win.contentManager.model.itemAt(0).file_name == "1 채널 제목 1080p"
    assert read_settings()["fileNameTemplate"] == "{channel}"


@pytest.mark.parametrize(
    ("count", "expected"),
    [(1, ["채널 제목_1.mp4"]), (2, ["채널 제목_1.mp4", "채널 제목_2.mp4"])],
)
def test_section_files_use_the_card_name(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
    count: int,
    expected: list[str],
) -> None:
    """구간 카드를 받으면 구간 파일 이름이 카드의 파일 이름 + _N이어야 한다 — 구간 하나도 _1이다.

    파일 이름 "채널 제목" · 구간 하나 · 둘 · 받기 -> 위 표
    """
    item = _make_item(str(tmp_path))
    item.file_name = "채널 제목"
    item.selections = (TimeRange(0.0, 60.0), TimeRange(120.0, 180.0))[:count]
    win = open_window()
    win.contentManager.model.addItem(item)
    _pump()
    engine = _Engine()
    win.downloadViewModel._service = engine
    win.downloadButton.click()
    _pump()
    paths = engine.submissions[0]["content"].selection_paths
    release_output_paths(paths)
    assert [os.path.basename(path) for path in paths] == expected


# ================================================================ 카드 편집 창


@pytest.mark.usefixtures("fetch_streams")
def test_edited_name_is_the_saved_file_name(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """편집 창 파일명 칸은 등록한 이름 전체이고, 어디든 고쳐 저장한 이름으로 받아야 한다.

    "[{channel}] {title} {resolution}"으로 등록 -> 칸 "[채널] 제목 1080p",
    "1 앞 [채널] 새 제목 1080p 뒤"로 고쳐 저장 · 받기 -> "1 앞 [채널] 새 제목 1080p 뒤.mp4"
    """
    started = _started(monkeypatch)
    write_settings({"fileNameTemplate": "[{channel}] {title} {resolution}"})
    win = open_window()
    assert win.saveLocations.choose(folders("받기"))
    _register(qtbot, win, 1)
    item = win.contentManager.model.itemAt(0)
    dialog = _open_edit(win, item)
    assert dialog.nameEdit.text() == "[채널] 제목 1080p"
    dialog.nameEdit.setText("1 앞 [채널] 새 제목 1080p 뒤")
    dialog.saveButton.click()
    _pump()
    win.contentManager.onDownload(item)
    _pump()
    assert os.path.basename(started[0].output_path) == "1 앞 [채널] 새 제목 1080p 뒤.mp4"


class _Day(date):
    """`date.today()`가 `_Day.current`인 날짜 — 카드를 추가한 날과 그 뒤의 날을 테스트가 정한다."""

    current = date(2026, 12, 1)

    @classmethod
    def today(cls) -> date:
        return cls.current


ADDED = date(2026, 12, 1)  # 카드를 추가한 날
LATER = date(2026, 12, 3)  # 그 뒤 받기 · 해상도 바꿈을 하는 날


def _register_on_the_added_day(
    qtbot: QtBot,
    win: VodDownloader,
    monkeypatch: pytest.MonkeyPatch,
) -> ContentItem:
    """ADDED에 카드 하나를 등록하고 오늘을 LATER로 넘긴 뒤 그 카드를 돌려준다."""
    monkeypatch.setattr("app.viewmodels.name_template.date", _Day)
    monkeypatch.setattr(_Day, "current", ADDED)
    _register(qtbot, win, 1)
    monkeypatch.setattr(_Day, "current", LATER)
    return win.contentManager.model.itemAt(0)


@pytest.mark.usefixtures("fetch_streams")
def test_added_date_stays_when_the_download_starts_on_a_later_day(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """{added_date}는 카드를 추가한 날이고 다른 날 받아도 그 날이어야 한다.

    "{title} {added_date}"로 12-01에 등록 -> 이름 "제목 2026-12-01", 12-03에 받기 -> "제목 2026-12-01.mp4"
    """
    started = _started(monkeypatch)
    write_settings({"fileNameTemplate": "{title} {added_date}"})
    win = open_window()
    assert win.saveLocations.choose(folders("받기"))
    item = _register_on_the_added_day(qtbot, win, monkeypatch)
    assert item.file_name == "제목 2026-12-01"
    win.contentManager.onDownload(item)
    _pump()
    assert os.path.basename(started[0].output_path) == "제목 2026-12-01.mp4"


@pytest.mark.usefixtures("fetch_streams")
def test_added_date_is_the_day_the_fetch_started(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """조회가 다음 날 끝나도 {added_date}는 URL을 넣어 카드를 추가한 날이어야 한다 (#719).

    "{title} {added_date}", 12-01에 가져오기를 누르고 조회 결과가 오기 전에 12-03으로 넘김
    -> 이름 "제목 2026-12-01"
    """
    write_settings({"fileNameTemplate": "{title} {added_date}"})
    win = open_window()
    monkeypatch.setattr("app.viewmodels.name_template.date", _Day)
    monkeypatch.setattr(_Day, "current", ADDED)
    win.urlInput.setText("https://chzzk.naver.com/video/1")
    win.fetchButton.click()
    # 조회 결과는 큐 연결 시그널로 오므로 이벤트 루프를 돌리기 전에 날을 넘기면 자정을 넘긴 조회다
    monkeypatch.setattr(_Day, "current", LATER)
    win.contentManager.threadpool.waitForDone(CARD_WAIT_MS)
    qtbot.waitUntil(lambda: not win.contentManager.isFetching(), timeout=CARD_WAIT_MS)
    assert win.contentManager.model.itemAt(0).file_name == "제목 2026-12-01"


@pytest.mark.usefixtures("fetch_streams")
def test_name_rebuilt_for_a_new_resolution_keeps_the_added_date(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """다른 날 편집 창에서 해상도를 바꿔 다시 만든 자동 이름도 {added_date}가 추가한 날이어야 한다.

    "{title} {resolution} {added_date}"로 12-01에 등록, 12-03에 편집 창 720p · 저장 · 받기
    -> 칸 "제목 720p 2026-12-01" · "제목 720p 2026-12-01.mp4"
    """
    started = _started(monkeypatch)
    write_settings({"fileNameTemplate": "{title} {resolution} {added_date}"})
    win = open_window()
    assert win.saveLocations.choose(folders("받기"))
    item = _register_on_the_added_day(qtbot, win, monkeypatch)
    assert item.file_name == "제목 1080p 2026-12-01", "전제 — 등록한 이름"
    dialog = _open_edit(win, item)
    _pick_edit(dialog, 720)
    assert dialog.nameEdit.text() == "제목 720p 2026-12-01"
    dialog.saveButton.click()
    _pump()
    win.contentManager.onDownload(item)
    _pump()
    assert os.path.basename(started[0].output_path) == "제목 720p 2026-12-01.mp4"


@pytest.mark.usefixtures("fetch_streams")
def test_edited_name_stays_when_a_later_download_starts(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """{added_date} 템플릿 카드의 이름을 고치면 다른 날 받아도 고친 이름이어야 한다.

    "{title} {added_date}"로 12-01에 등록, 12-03에 "내 이름"으로 고쳐 저장 · 받기 -> "내 이름.mp4"
    """
    started = _started(monkeypatch)
    write_settings({"fileNameTemplate": "{title} {added_date}"})
    win = open_window()
    assert win.saveLocations.choose(folders("받기"))
    item = _register_on_the_added_day(qtbot, win, monkeypatch)
    dialog = _open_edit(win, item)
    dialog.nameEdit.setText("내 이름")
    dialog.saveButton.click()
    _pump()
    win.contentManager.onDownload(item)
    _pump()
    assert os.path.basename(started[0].output_path) == "내 이름.mp4"


@pytest.mark.usefixtures("fetch_streams")
def test_name_taken_on_disk_gets_a_number(
    qtbot: QtBot,
    open_window: Callable[[], VodDownloader],  # noqa: F811
    folders: Callable[[str], str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """같은 이름의 파일이 이미 있으면 받는 이름에 「 (1)」이 붙어야 한다.

    폴더에 "1 채널 제목 1080p.mp4"가 있음 · 등록 · 받기 -> "1 채널 제목 1080p (1).mp4"
    """
    started = _started(monkeypatch)
    folder = folders("받기")
    Path(folder, "1 채널 제목 1080p.mp4").write_bytes(b"")
    win = open_window()
    assert win.saveLocations.choose(folder)
    _register(qtbot, win, 1)
    win.contentManager.onDownload(win.contentManager.model.itemAt(0))
    _pump()
    assert os.path.basename(started[0].output_path) == "1 채널 제목 1080p (1).mp4"


def test_long_name_does_not_widen_the_edit_dialog(
    open_window: Callable[[], VodDownloader],  # noqa: F811
    tmp_path: Path,
) -> None:
    """파일 이름이 길어도 편집 창 최소폭이 짧은 이름일 때와 같고 칸 폭이 160 이상이어야 한다.

    파일 이름 「제목」 · 「긴채널」 × 60 -> 최소폭 그대로, 칸 폭 ≥ 160
    """
    item = _make_item(str(tmp_path))
    item.file_name = "제목"
    win = open_window()
    win.contentManager.model.addItem(item)
    _pump()
    dialog = _open_edit(win, item)
    width = dialog.minimumWidth()
    dialog.reject()
    _pump()
    item.file_name = LONG
    dialog = _open_edit(win, item)
    assert dialog.nameEdit.text() == LONG, "전제 — 긴 이름이 칸에 들었다"
    assert dialog.minimumWidth() == width
    assert dialog.nameEdit.width() >= 160
