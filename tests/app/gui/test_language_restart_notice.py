"""언어는 다음 실행부터 — 설정 창 언어 칸 왼쪽 안내 글과 저장 뒤 본 창의 한 번 알림 (#649).

알림은 본 창의 설정 동작으로 연 실제 설정 창에서 저장 · 취소를 눌러 본다.
"""

from collections.abc import Callable, Iterator

import pytest
from PySide6.QtCore import QPoint, QRect, Qt, QTimer, QTranslator
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QDialogButtonBox, QWidget
from pytestqt.qtbot import QtBot

import CVDv2 as main_module
from app.views.dialog import ATTACHED_GAP, COLUMN_GAP, SettingDialog
import app.views.mainWindow as main_window_module
from app.views.mainWindow import VodDownloader
from tests.app.gui.error_tip_helpers import (
    PressCounter,
    bubble_point_over,
    click_window_at_global,
)
from tests.app.gui.test_setting_advanced import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    make_window,
    opened,
    sandbox,
)
from tests.app.gui.test_setting_row_rules import styled  # noqa: F401 — 픽스처는 이름으로 쓴다
from tests.app.gui.test_theme_choice import _in_settings
from tests.support.settings_db import read_settings, write_settings
from tests.app.gui.window_resize import resize_synced

NOTICE_EN = "The language changes after you restart the app."  # 본 창 알림 원문
RESTART_WORDS = ("restart", "다시 시작")  # 다시 시작 버튼이 있다면 글에 들 낱말
FOCUS_WAIT_MS = 3000  # 창 활성 · 초점을 기다리는 한도(ms)
SHORT_NOTICE_MS = 200  # 테스트에서 알림이 저절로 닫히는 시간(ms) — 5초를 기다리지 않는다
POPUP_GUARD_MS = 300  # 잘못 열린 메뉴를 닫는 때(ms) — 메뉴가 실행 루프를 막아 테스트가 멈추지 않게


@pytest.fixture
def translated(qapp: QApplication) -> Iterator[Callable[[str], None]]:
    """그 언어의 번역을 설치하는 함수 — 끝에 설치한 번역을 뗀다."""
    installed: list[QTranslator] = []

    def install(code: str) -> None:
        translator = QTranslator()
        assert translator.load(main_module.resource_path(f"translations/{code}.qm"))
        qapp.installTranslator(translator)
        installed.append(translator)

    yield install
    for translator in installed:
        qapp.removeTranslator(translator)


def _save(dialog: SettingDialog) -> None:
    dialog.dialogButtonBox.button(QDialogButtonBox.StandardButton.Save).click()


def _pick_other_language(dialog: SettingDialog) -> str:
    """언어 칸을 지금과 다른 선택지로 바꾸고 그 값을 돌려준다."""
    index = 1 - dialog.language.currentIndex()
    dialog.language.setCurrentIndex(index)
    return dialog.language.itemData(index)


def _restart_buttons(root: QWidget) -> list[str]:
    """root 아래 버튼 가운데 글에 「다시 시작」 낱말이 든 것의 글."""
    texts = [button.text() for button in root.findChildren(QAbstractButton)]
    return [text for text in texts if any(word in text.lower() for word in RESTART_WORDS)]


# ============ 안내 글 ============


@pytest.mark.parametrize(
    ("code", "text"),
    [("ko_KR", "다시 시작하면 적용됩니다"), ("en_US", "Takes effect after restart")],
)
def test_language_note_reads_the_restart_text_in_the_ui_language(
    opened: Callable[[], SettingDialog],  # noqa: F811
    translated: Callable[[str], None],
    code: str,
    text: str,
) -> None:
    """일반 탭 언어 칸 왼쪽 안내 줄이 보이고 화면 언어로 다시 시작 안내를 적어야 한다.

    ko · en 번역 -> 글 「다시 시작하면 적용됩니다」 · 「Takes effect after restart」
    """
    translated(code)
    dialog = opened()
    dialog.showTab(0)  # 일반 탭
    assert dialog.languageNote.isVisible()
    assert dialog.languageNote.text() == text


def test_language_note_sits_left_of_the_combo_on_the_same_line(
    styled: None,  # noqa: F811
    opened: Callable[[], SettingDialog],  # noqa: F811
) -> None:
    """안내 줄은 언어 칸과 같은 줄에서 칸 바로 왼쪽 ATTACHED_GAP 떨어지고 세로 가운데가 같아야 한다.

    앱 스타일 · QSS(다크), 일반 탭 -> 안내 오른쪽 끝 + 1 + 4 = 칸 왼쪽 끝, 두 세로 가운데 y 같음, 글 오른쪽 정렬
    """
    dialog = opened()
    dialog.showTab(0)
    combo, note = dialog.language, dialog.languageNote
    assert combo.isVisible() and note.isVisible()
    page = dialog.pages
    comboRect = combo.geometry().translated(combo.parentWidget().mapTo(page, QPoint(0, 0)))
    noteRect = note.geometry().translated(note.parentWidget().mapTo(page, QPoint(0, 0)))
    assert comboRect.left() - (noteRect.right() + 1) == ATTACHED_GAP
    assert noteRect.center().y() == comboRect.center().y()
    assert note.alignment() & Qt.AlignmentFlag.AlignRight


def test_language_note_elides_with_a_full_tooltip_when_short_of_room(
    opened: Callable[[], SettingDialog],  # noqa: F811
    qtbot: QtBot,
) -> None:
    """안내 줄 자리가 글보다 좁으면 말줄임 · 전체 글 툴팁이고, 넉넉하면 다 보이고 툴팁이 없어야 한다.

    언어 행 칸 폭 = 선택 칸 + 4 + 글 폭 // 2 -> 잘림 · 툴팁 = 전체 글,
    칸 폭 = 선택 칸 + 4 + 글 폭 + 8 -> 안 잘림 · 툴팁 ""
    """
    dialog = opened()
    dialog.showTab(0)
    box, combo, note = dialog.languageBox, dialog.language, dialog.languageNote
    assert note.isVisible()
    full = note.text()
    text_width = note.fontMetrics().horizontalAdvance(full)
    box.setFixedWidth(combo.width() + ATTACHED_GAP + text_width // 2)
    qtbot.waitUntil(lambda: note.isElided())
    assert note.isVisible() and note.toolTip() == full
    box.setFixedWidth(combo.width() + ATTACHED_GAP + text_width + 8)
    qtbot.waitUntil(lambda: not note.isElided())
    assert note.isVisible() and note.toolTip() == ""


def _in_page(widget: QWidget, page: QWidget) -> QRect:
    """위젯 사각형을 탭 쪽 좌표로 옮긴다."""
    return widget.rect().translated(widget.mapTo(page, QPoint(0, 0)))


LANGUAGES = ["ko_KR", "en_US"]  # 설정 창 화면 언어 — 기본 크기가 언어마다 다르다


@pytest.mark.parametrize("code", LANGUAGES)
def test_language_note_starts_a_column_gap_after_the_option_name(
    styled: None,  # noqa: F811
    opened: Callable[[], SettingDialog],  # noqa: F811
    translated: Callable[[str], None],
    code: str,
) -> None:
    """안내 줄 왼쪽 끝이 옵션명 「언어」 오른쪽 끝에서 COLUMN_GAP 떨어진 자리여야 한다.

    앱 스타일 · QSS(다크), ko · en, 설정 창 기본 크기, 일반 탭
    -> 안내 왼쪽 끝 = 옵션명 오른쪽 끝 + 1 + 16(탭 쪽 좌표)
    """
    translated(code)
    dialog = opened()
    dialog.showTab(0)
    label, note = dialog.languageLabel, dialog.languageNote
    assert label.isVisible() and note.isVisible()
    labelRect, noteRect = _in_page(label, dialog.pages), _in_page(note, dialog.pages)
    assert noteRect.left() == labelRect.right() + 1 + COLUMN_GAP


@pytest.mark.parametrize("code", LANGUAGES)
def test_language_note_shows_the_whole_text_at_the_default_size(
    styled: None,  # noqa: F811
    opened: Callable[[], SettingDialog],  # noqa: F811
    translated: Callable[[str], None],
    code: str,
) -> None:
    """설정 창 기본 크기에서 안내 글이 잘리지 않고 옵션명과 겹치지 않아야 한다.

    앱 스타일 · QSS(다크), ko · en, 설정 창 기본 크기, 일반 탭
    -> 글 전체 폭 ≤ 안내 줄 폭, 말줄임 아님 · 툴팁 "", 안내 왼쪽 끝 > 옵션명 오른쪽 끝
    """
    translated(code)
    dialog = opened()
    dialog.showTab(0)
    label, note = dialog.languageLabel, dialog.languageNote
    assert label.isVisible() and note.isVisible()
    text_width = note.fontMetrics().horizontalAdvance(note.text())
    assert text_width <= note.contentsRect().width()
    assert not note.isElided() and note.toolTip() == ""
    assert _in_page(note, dialog.pages).left() > _in_page(label, dialog.pages).right()


def test_saving_a_changed_language_shows_the_notice_once(
    make_window: Callable[[], VodDownloader],  # noqa: F811
) -> None:
    """언어를 바꿔 저장하면 언어 행이 쓰이고 설정 버튼 아래 알림이 떠야 한다.

    language en_US 저장됨 → 설정 창에서 다른 언어 → 저장 -> 행 = 고른 값, 알림 보임 · 글 원문
    """
    write_settings({"language": "en_US"})
    window = make_window()
    picked: list[str] = []

    def act(dialog: SettingDialog) -> None:
        picked.append(_pick_other_language(dialog))
        _save(dialog)

    _in_settings(window, act)
    assert read_settings()["language"] == picked[0]
    assert window.languageNotice.isShowing()
    assert window.languageNotice.text() == NOTICE_EN
    bubble = window.languageNotice.bubble()
    settings_bottom = window.settingsButton.mapTo(window, QPoint(0, window.settingsButton.height()))
    assert bubble.geometry().top() >= settings_bottom.y()  # 설정 버튼 아래로


def test_notice_closes_by_itself_after_the_timeout_and_register_error_stays(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """알림은 정한 시간이 지나면 저절로 닫히고, 같은 동안 띄운 등록 오류 말풍선은 남아야 한다.

    LANGUAGE_NOTICE_MS = 200 · 등록 오류를 띄우고 언어 바꿔 저장 -> 알림 보임 → 닫힘(조건 대기), 등록 오류 여전히 보임
    """
    monkeypatch.setattr(main_window_module, "LANGUAGE_NOTICE_MS", SHORT_NOTICE_MS)
    write_settings({"language": "en_US"})
    window = make_window()
    window.registerError.show("error")

    def act(dialog: SettingDialog) -> None:
        _pick_other_language(dialog)
        _save(dialog)

    _in_settings(window, act)
    assert window.languageNotice.isShowing(), "전제: 알림이 떴다"
    qtbot.waitUntil(lambda: not window.languageNotice.isShowing(), timeout=FOCUS_WAIT_MS)
    assert not window.languageNotice.hasError()
    assert window.registerError.isShowing()


def test_saving_without_a_language_change_shows_no_notice(
    make_window: Callable[[], VodDownloader],  # noqa: F811
) -> None:
    """언어를 두고 다른 칸만 바꿔 저장하면 알림이 뜨지 않아야 한다.

    상세 로그만 켜 저장 -> 행 verboseLog 참 · 알림 안 보임 · 글 없음
    """
    write_settings({"language": "en_US"})
    window = make_window()

    def act(dialog: SettingDialog) -> None:
        dialog.verboseLog.click()
        _save(dialog)

    _in_settings(window, act)
    assert read_settings()["verboseLog"] is True
    assert not window.languageNotice.isShowing()
    assert not window.languageNotice.hasError()


def test_cancelling_a_language_change_shows_no_notice(
    make_window: Callable[[], VodDownloader],  # noqa: F811
) -> None:
    """언어를 바꾸고 취소하면 행이 그대로이고 알림이 뜨지 않아야 한다.

    language en_US → 다른 언어 → 취소 -> 행 en_US · 알림 안 보임
    """
    write_settings({"language": "en_US"})
    window = make_window()

    def act(dialog: SettingDialog) -> None:
        _pick_other_language(dialog)
        dialog.cancelButton.click()

    _in_settings(window, act)
    assert read_settings()["language"] == "en_US"
    assert not window.languageNotice.isShowing()


def test_pressed_away_notice_does_not_come_back_on_focus(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
) -> None:
    """알림은 다른 곳을 누르면 닫히고 설정 버튼에 초점이 와도 다시 뜨지 않아야 한다.

    언어 바꿔 저장 → 목록을 창(QWindow)에 합성 누름 -> 안 보임, 설정 버튼 Tab 초점 -> 여전히 안 보임
    """
    write_settings({"language": "en_US"})
    window = make_window()

    def act(dialog: SettingDialog) -> None:
        _pick_other_language(dialog)
        _save(dialog)

    _in_settings(window, act)
    assert window.languageNotice.isShowing(), "전제: 알림이 떴다"
    viewport = window.listView.viewport()
    point = viewport.mapTo(window, viewport.rect().center())
    QTest.mouseClick(
        window.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point
    )
    QApplication.processEvents()
    assert not window.languageNotice.isShowing()
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=FOCUS_WAIT_MS)
    window.settingsButton.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(window.settingsButton.hasFocus, timeout=FOCUS_WAIT_MS)
    QApplication.processEvents()
    assert not window.languageNotice.isShowing()


def _close_popup_later() -> None:
    """잘못 열린 팝업(메뉴)을 잠시 뒤 닫는다 — 열렸는지는 테스트가 따로 센다."""

    def close() -> None:
        popup = QApplication.activePopupWidget()
        if popup is not None:
            popup.close()

    QTimer.singleShot(POPUP_GUARD_MS, close)


def _notice_over_save_location(window: VodDownloader) -> QPoint:
    """언어를 바꿔 저장해 알림을 띄우고, 알림과 저장 위치 드롭다운이 겹친 자리(전역)를 돌려준다.

    창을 최소폭으로 둔다 — 알림이 드롭다운 위에 겹치는지가 창 폭에 달리지 않게(#713).
    """
    resize_synced(window, window.minimumWidth(), window.height())
    QApplication.processEvents()
    assert window.width() == window.minimumWidth(), "전제: 창이 최소폭이다"

    def act(dialog: SettingDialog) -> None:
        _pick_other_language(dialog)
        _save(dialog)

    _in_settings(window, act)
    assert window.languageNotice.isShowing(), "전제: 알림이 떴다"
    return bubble_point_over(window.languageNotice, window.saveLocationButton)


def test_pressing_the_notice_over_the_save_location_dropdown_closes_only_the_notice(
    make_window: Callable[[], VodDownloader],  # noqa: F811
) -> None:
    """저장 위치 드롭다운 위에 뜬 언어 알림을 누르면 알림만 닫히고 드롭다운은 눌리지 않아야 한다.

    language en_US · 창 최소폭 → 다른 언어 저장 → 알림과 드롭다운이 겹친 자리를 창(QWindow)에 합성 누름
    -> 알림 안 보임 · 글 없음, 드롭다운 누름 0 · 메뉴 aboutToShow 0 · 드롭다운 글 그대로
    """
    write_settings({"language": "en_US"})
    window = make_window()
    point = _notice_over_save_location(window)
    drop = window.saveLocationButton
    before = drop.fullText()
    shown: list[bool] = []
    drop.menuWidget.aboutToShow.connect(lambda: shown.append(True))
    presses = PressCounter(drop)
    _close_popup_later()
    click_window_at_global(window, point)
    assert not window.languageNotice.isShowing()
    assert not window.languageNotice.hasError()
    assert presses.events == 0
    assert shown == []
    assert drop.fullText() == before


def test_notice_closed_by_its_timeout_lets_the_press_reach_the_dropdown(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """누르지 않은 언어 알림은 정한 시간 뒤 저절로 닫히고, 그 뒤 같은 자리 누름은 저장 위치 드롭다운에 가야 한다.

    LANGUAGE_NOTICE_MS = 200, language en_US · 창 최소폭 → 다른 언어 저장 → 알림 창이 숨을 때까지 조건 대기
    → 겹쳤던 자리를 창(QWindow)에 합성 누름 -> 드롭다운 누름 1
    """
    monkeypatch.setattr(main_window_module, "LANGUAGE_NOTICE_MS", SHORT_NOTICE_MS)
    write_settings({"language": "en_US"})
    window = make_window()
    point = _notice_over_save_location(window)
    bubble = window.languageNotice.bubble()
    qtbot.waitUntil(lambda: not bubble.isVisible(), timeout=FOCUS_WAIT_MS)
    presses = PressCounter(window.saveLocationButton)
    _close_popup_later()
    click_window_at_global(window, point)
    assert presses.count == 1


def test_no_restart_button_in_the_dialog_or_after_saving(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    translated: Callable[[str], None],
) -> None:
    """설정 창과 저장 뒤 본 창 어디에도 다시 시작 버튼이 없고 새로 뜬 창도 없어야 한다.

    ko 번역 · 언어 바꿔 저장 -> 설정 창 · 본 창 버튼 글에 「restart」 · 「다시 시작」 없음, 보이는 최상위 창 = 본 창
    """
    translated("ko_KR")
    write_settings({"language": "en_US"})
    window = make_window()
    in_dialog: list[list[str]] = []

    def act(dialog: SettingDialog) -> None:
        in_dialog.append(_restart_buttons(dialog))
        _pick_other_language(dialog)
        _save(dialog)

    _in_settings(window, act)
    assert window.languageNotice.isShowing(), "전제: 알림이 떴다"
    assert in_dialog == [[]]
    assert _restart_buttons(window) == []
    shown = [w for w in QApplication.topLevelWidgets() if w.isVisible() and w.isWindow()]
    assert shown == [window]


def test_language_option_name_sits_on_the_combo_line(
    styled: None,  # noqa: F811
    opened: Callable[[], SettingDialog],  # noqa: F811
) -> None:
    """안내 줄이 붙어도 옵션명 「언어」 세로 가운데가 언어 칸 세로 가운데와 같아야 한다.

    앱 스타일 · QSS(다크), 일반 탭 -> 라벨 가운데 y(탭 쪽 좌표) = 선택 칸 가운데 y
    """
    dialog = opened()
    dialog.showTab(0)
    page, label, combo = dialog.pages, dialog.languageLabel, dialog.language
    assert label.isVisible() and combo.isVisible()
    label_y = label.mapTo(page, label.rect().topLeft()).y() + label.height() / 2
    combo_y = combo.mapTo(page, combo.rect().topLeft()).y() + combo.height() / 2
    assert label_y == combo_y
