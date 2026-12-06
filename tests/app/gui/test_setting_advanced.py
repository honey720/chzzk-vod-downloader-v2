"""일반 · 고급 탭의 #649 항목 — 언어 기본값 · 상세 로그 · 폴더 · 복사 · 설정 초기화.

저장 · 초기화는 본 창의 설정 동작으로 연 실제 설정 창을 탄다. 확인 대화상자는 실제로 띄우고 버튼을 누른다.
"""

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Never

import pytest
from PySide6.QtCore import QPoint, QStandardPaths, Qt, QTimer, QTranslator, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QPushButton
from pytestqt.qtbot import QtBot

import app.system.diagnostics as diagnostics_module
import app.system.settings as settings_module
import app.system.ui_language as ui_language
import app.theme as theme
import app.viewmodels.save_location as save_location_module
import app.views.dialog as dialog_module
import CVDv2 as main_module
from app.system.free_space import FreeSpaceProbe
from app.viewmodels import card_display
from app.views.dialog import SettingDialog
from app.views.mainWindow import VodDownloader
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels
from tests.support.portable_run import set_portable
from tests.app.gui.test_header_layout import _waiting_item
from tests.app.gui.test_theme_choice import _in_settings
from tests.app.gui.test_theme_switch import theme_sandbox
from tests.support.settings_db import read_rows, read_settings, write_settings

QSS_PATH = main_module.resource_path(theme.QSS_RELATIVE_PATH)
PROMPT_WAIT_MS = 3000  # 확인 대화상자가 뜨기를 기다리는 한도(ms)
POLL_MS = 10  # 확인 대화상자가 떴는지 다시 보는 간격(ms)
COPIED_WAIT_MS = 5000  # 복사 버튼 글이 돌아오기를 기다리는 한도(ms)


@pytest.fixture
def sandbox(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """본 창을 띄우는 테스트의 전역 상태(테마 · 남은 창)를 끝에 되돌리고 네트워크 · 디스크 측정을 막는다."""

    class _FailingSession:
        def head(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.widgets.widget.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr(FreeSpaceProbe, "request", lambda self, path: None)
    monkeypatch.setattr(FreeSpaceProbe, "value", lambda self, path: 10**12)
    before = snapshot_top_levels()
    with theme_sandbox(qapp):
        theme.set_theme_choice(qapp, "system")
        theme.apply_color_scheme(qapp, theme.chosen_scheme(qapp), QSS_PATH)
        slot = theme.follow_os_color_scheme(qapp, QSS_PATH)
        yield
        drop_new_top_levels(before)
        theme.unfollow_os_color_scheme(qapp, slot)
        theme.set_theme_choice(qapp, "system")


@pytest.fixture
def make_window(sandbox: None) -> Iterator[Callable[[], VodDownloader]]:
    """본 창을 만드는 함수 — 끝에 숨긴다(닫으면 창 자리를 기억한다)."""
    made: list[VodDownloader] = []

    def make() -> VodDownloader:
        window = VodDownloader()
        window.show()
        QApplication.processEvents()
        made.append(window)
        return window

    yield make
    for window in made:
        window.hide()


@pytest.fixture
def opened(qtbot: QtBot) -> Callable[[], SettingDialog]:
    """설정 창을 띄우는 함수."""

    def open_() -> SettingDialog:
        dialog = SettingDialog()
        qtbot.addWidget(dialog, before_close_func=lambda widget: widget.hide())
        dialog.show()
        qtbot.waitExposed(dialog)
        return dialog

    return open_


def _answer_reset(dialog: SettingDialog, act: Callable) -> dict:
    """초기화 버튼을 누르고 뜬 확인 대화상자에 `act`를 한다 — 본 것을 돌려준다.

    한도 안에 뜨지 않으면 shown이 거짓이다.
    """
    seen: dict = {"shown": False}
    tries = PROMPT_WAIT_MS // POLL_MS

    def poll() -> None:
        nonlocal tries
        box = dialog.resetPrompt
        if box is None or not box.isVisible():
            tries -= 1
            if tries > 0:
                QTimer.singleShot(POLL_MS, poll)
            return
        seen["shown"] = True
        seen["text"] = box.text()
        seen["detail"] = box.informativeText()
        seen["default"] = box.defaultButton().objectName()
        seen["escape"] = box.escapeButton().objectName()
        act(box)

    dialog.showTab(4)  # 고급 탭
    assert dialog.resetButton.isVisible(), "전제 — 초기화 버튼이 보인다"
    QTimer.singleShot(POLL_MS, poll)
    dialog.resetButton.click()
    QApplication.processEvents()
    assert seen["shown"], "확인 대화상자가 뜨지 않았다"
    return seen


def _press(name: str) -> Callable:
    return lambda box: box.findChild(QPushButton, name).click()


def _changed_settings(tmp_path: Path) -> dict:
    """표의 키마다 기본값이 아닌 값 — 표에 키를 더하면 여기도 더해야 한다."""
    folder = tmp_path / "saved"
    folder.mkdir(exist_ok=True)
    other = tmp_path / "other"
    other.mkdir(exist_ok=True)
    return {
        "cookies": {"NID_AUT": "aut-placeholder", "NID_SES": "ses-placeholder"},
        "afterDownload": "sleep",
        "finishNotice": False,
        "language": "ko_KR",
        "downloadPath": str(folder),
        "favoritePaths": [{"name": "fav", "path": str(folder)}],
        "defaultResolution": 720,
        "fileNameTemplate": "{channel}",
        "recentPaths": [str(other)],
        "sortOrder": "title:desc",
        "window": {"x": 40, "y": 50, "width": 900, "height": 700, "maximized": False},
        "cardCompactThumbnail": True,
        "cardStateTint": False,
        "animations": False,
        "theme": "light",
        "verboseLog": True,
    }


# ============ 언어 기본값 ============


@pytest.mark.parametrize("system", ["ko_KR", "en_US"])
def test_language_shows_the_system_language_until_chosen(
    opened: Callable[[], SettingDialog], monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    """언어를 고르지 않았으면 시스템 언어를 보이고, 다른 칸만 저장하면 language 행이 없어야 한다.

    행 0, 시스템 언어 ko_KR · en_US -> 칸 = 시스템 언어, 저장 꺼짐. 상세 로그만 켜 저장 -> 행 {verboseLog}
    """
    monkeypatch.setattr(ui_language, "system_language", lambda: system)
    write_settings({})
    dialog = opened()
    assert dialog.language.currentData() == system
    assert not dialog.saveButton.isEnabled()
    dialog.verboseLog.click()
    dialog.saveButton.click()
    assert read_settings() == {"verboseLog": True}


# ============ 상세 로그 ============


@pytest.mark.parametrize(("before", "after"), [(False, logging.DEBUG), (True, logging.INFO)])
def test_saving_the_detailed_log_sets_the_root_level_at_once(
    make_window: Callable[[], VodDownloader], before: bool, after: int
) -> None:
    """상세 로그를 바꿔 저장하면 루트 로거 레벨이 바로 바뀌고, 취소하면 그대로여야 한다.

    끔 → 켬 저장 -> DEBUG · 켬 → 끔 저장 -> INFO, 저장 앞의 취소 -> 전 레벨
    """
    write_settings({"verboseLog": before})
    window = make_window()
    root = logging.getLogger()
    root.setLevel(logging.WARNING)  # 앱이 거는 두 값이 아닌 표식

    def cancel(dialog: SettingDialog) -> None:
        dialog.verboseLog.click()
        dialog.cancelButton.click()

    _in_settings(window, cancel)
    assert root.level == logging.WARNING

    def save(dialog: SettingDialog) -> None:
        dialog.verboseLog.click()
        dialog.dialogButtonBox.button(QDialogButtonBox.StandardButton.Save).click()

    _in_settings(window, save)
    assert root.level == after


# ============ 폴더 · 복사 ============


def test_folder_buttons_open_the_settings_and_the_logs_folder(
    opened: Callable[[], SettingDialog], monkeypatch: pytest.MonkeyPatch
) -> None:
    """설정 폴더 · 로그 폴더 버튼이 각각 앱 데이터 폴더와 그 안의 logs를 열어야 한다.

    두 버튼 누름 -> 연 주소 [앱 데이터 폴더, 앱 데이터 폴더/logs]
    """
    urls: list[QUrl] = []
    monkeypatch.setattr(
        dialog_module.QDesktopServices,
        "openUrl",
        staticmethod(lambda url: bool(urls.append(url)) or True),
    )
    dialog = opened()
    dialog.settingsFolder.click()
    dialog.logsFolder.click()
    root = Path(settings_module.DATA_DIR)
    assert [Path(url.toLocalFile()) for url in urls] == [root, root / "logs"]


def test_a_refused_folder_is_reported_in_the_ui_language(
    opened: Callable[[], SettingDialog], monkeypatch: pytest.MonkeyPatch
) -> None:
    """OS가 폴더 열기를 거부하면 경고 글이 화면 언어로 나와야 한다.

    번역 없음(영어 원문), 열기 거부 -> 경고 ("Warning", "Could not open '<앱 데이터 폴더>'.")
    """
    warned: list[tuple[str, str]] = []
    monkeypatch.setattr(dialog_module.QDesktopServices, "openUrl", staticmethod(lambda url: False))
    monkeypatch.setattr(
        dialog_module.QMessageBox,
        "warning",
        staticmethod(lambda parent, title, text: warned.append((title, text))),
    )
    opened().settingsFolder.click()
    assert warned == [("Warning", f"Could not open '{settings_module.DATA_DIR}'.")]


@pytest.mark.parametrize("name", ["versionCopy", "diagnosticsCopy"])
def test_copy_buttons_fill_the_clipboard_and_show_copied_for_a_while(
    opened: Callable[[], SettingDialog], qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """복사 버튼을 누르면 전체 글이 클립보드에 들어가고 글이 잠시 「Copied」였다가 돌아와야 한다.

    버전 · 진단 복사 -> 클립보드 = 그 글, 버튼 글 Copied → Copy, 폭 그대로
    """
    monkeypatch.setattr(dialog_module.config, "get_app_version", lambda: "9.8.7+dev.1-gabc")
    monkeypatch.setattr(diagnostics_module, "ffmpeg_version", lambda: "7.1")
    monkeypatch.setattr(
        diagnostics_module, "diagnostics_text", lambda ffmpeg: f"App: x\nffmpeg: {ffmpeg}"
    )
    expected = {"versionCopy": "9.8.7+dev.1-gabc", "diagnosticsCopy": "App: x\nffmpeg: 7.1"}[name]
    clipboard = QGuiApplication.clipboard()
    clipboard.setText("before")
    dialog = opened()
    dialog.showTab(4)
    QApplication.processEvents()
    button = dialog.findChild(QPushButton, name)
    assert button.isVisible(), "전제 — 버튼이 보인다"
    width = button.width()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))
    qtbot.waitUntil(lambda: button.text() == "Copied", timeout=COPIED_WAIT_MS)
    assert clipboard.text() == expected
    assert (button.text(), button.width()) == ("Copied", width)
    qtbot.waitUntil(lambda: button.text() == "Copy", timeout=COPIED_WAIT_MS)
    assert button.width() == width


def test_copy_button_keeps_its_width_for_a_longer_copied_text(
    opened: Callable[[], SettingDialog],
) -> None:
    """복사한 뒤 글이 평소 글보다 길어도 복사 버튼 폭이 바뀌지 않아야 한다.

    평소 글 "A", 복사한 뒤 글 "Copied" 10번 -> 누르기 전 폭 = 누른 뒤 폭
    """
    dialog = opened()
    dialog.showTab(4)
    dialog.versionCopy.setTexts("A", "Copied" * 10)
    QApplication.processEvents()
    before = dialog.versionCopy.width()
    dialog.versionCopy.click()
    QApplication.processEvents()
    assert dialog.versionCopy.text() == "Copied" * 10, "전제 — 글이 바뀌었다"
    assert dialog.versionCopy.width() == before


def test_version_text_is_the_whole_version(
    opened: Callable[[], SettingDialog], monkeypatch: pytest.MonkeyPatch
) -> None:
    """버전 글이 커밋까지 담은 전체 버전이어야 한다(좁으면 화면에서만 줄인다).

    get_app_version "9.8.7+dev.1-gabc", 넓은 창 -> 보이는 글 그대로
    """
    monkeypatch.setattr(dialog_module.config, "get_app_version", lambda: "9.8.7+dev.1-gabc")
    dialog = opened()
    dialog.showTab(4)
    dialog.resize(dialog.maximumWidth(), dialog.height())
    QApplication.processEvents()
    assert dialog.versionText.isVisible(), "전제 — 글이 보인다"
    assert dialog.versionText.text() == "9.8.7+dev.1-gabc"


@pytest.mark.parametrize(
    ("name", "expected"),
    (
        ("versionCopy", "9.8.7+dev.1-gabc"),
        ("diagnosticsCopy", "App: 9.8.7+dev.1-gabc Portable"),
    ),
)
def test_a_portable_run_adds_portable_only_to_the_diagnostics_copy(
    opened: Callable[[], SettingDialog],
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    expected: str,
) -> None:
    """standalone 실행에서 버전 복사는 버전 그대로이고 진단 복사 첫 줄에만 Portable이 붙어야 한다 (#752).

    get_app_version "9.8.7+dev.1-gabc" · standalone 판정 참 -> 버전 복사 = "9.8.7+dev.1-gabc",
    진단 복사 첫 줄 = "App: 9.8.7+dev.1-gabc Portable"
    """
    monkeypatch.setattr(dialog_module.config, "get_app_version", lambda: "9.8.7+dev.1-gabc")
    monkeypatch.setattr(diagnostics_module, "ffmpeg_version", lambda: "7.1")
    set_portable(monkeypatch, True)
    clipboard = QGuiApplication.clipboard()
    clipboard.setText("before")
    dialog = opened()
    dialog.showTab(4)
    QApplication.processEvents()
    button = dialog.findChild(QPushButton, name)
    assert button.isVisible(), "전제 — 버튼이 보인다"
    QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))
    qtbot.waitUntil(lambda: clipboard.text() != "before", timeout=COPIED_WAIT_MS)
    assert clipboard.text().split("\n")[0] == expected


def test_a_portable_run_keeps_the_version_text(
    opened: Callable[[], SettingDialog], monkeypatch: pytest.MonkeyPatch
) -> None:
    """standalone 실행에서도 설정 버전 칸 글이 버전 그대로여야 한다 (#752).

    get_app_version "9.8.7+dev.1-gabc" · standalone 판정 참, 넓은 창 -> 보이는 글 "9.8.7+dev.1-gabc"
    """
    monkeypatch.setattr(dialog_module.config, "get_app_version", lambda: "9.8.7+dev.1-gabc")
    set_portable(monkeypatch, True)
    dialog = opened()
    dialog.showTab(4)
    dialog.resize(dialog.maximumWidth(), dialog.height())
    QApplication.processEvents()
    assert dialog.versionText.isVisible(), "전제 — 글이 보인다"
    assert dialog.versionText.text() == "9.8.7+dev.1-gabc"


# ============ 설정 초기화 ============


def test_changed_settings_cover_every_key(tmp_path: Path) -> None:
    """초기화 테스트의 씨앗이 표의 모든 키에 기본값이 아닌 값을 주어야 한다.

    -> 키 집합 = 표의 키 집합, 기본값과 같은 키 0
    """
    changed = _changed_settings(tmp_path)
    defaults = settings_module.default_settings()
    assert set(changed) == set(defaults)
    assert [key for key in changed if changed[key] == defaults[key]] == []


def test_reset_deletes_every_row_and_applies_the_defaults(
    make_window: Callable[[], VodDownloader], qapp: QApplication, tmp_path: Path
) -> None:
    """초기화를 확인하면 행이 0이고 창이 닫히며 본 창에 기본값이 걸려야 한다.

    모든 키를 바꿔 둔 본 창(테마 light 고정) -> 행 0 · 창 닫힘 · 테마 system · 루트 레벨 INFO · 정렬 추가된 순서 ·
    즐겨찾기 · 최근 0 · 카드 화면 기본값
    """
    write_settings(_changed_settings(tmp_path))
    theme.set_theme_choice(qapp, "light")
    card_display.refresh()
    window = make_window()
    logging.getLogger().setLevel(logging.DEBUG)
    assert window.contentManager.order._sortBy == "title", "전제 — 정렬이 바뀌어 있다"
    assert window.saveLocations.favorites(), "전제 — 즐겨찾기가 있다"
    shown: list[bool] = []

    def reset(dialog: SettingDialog) -> None:
        _answer_reset(dialog, _press("resetConfirm"))
        shown.append(dialog.isVisible())  # `_in_settings`가 남은 창을 닫기 전에 본다

    _in_settings(window, reset)
    assert read_rows() == {}
    assert shown == [False]
    assert theme.theme_choice() == "system"
    assert logging.getLogger().level == logging.INFO
    order = window.contentManager.order
    assert (order._sortBy, order._descending) == ("added", False)
    assert (window.saveLocations.favorites(), window.saveLocations._recent) == ([], [])
    assert card_display.current() == card_display.CardDisplay()


@pytest.mark.parametrize("chosen", [True, False])
def test_reset_moves_the_current_location_to_the_default(
    make_window: Callable[[], VodDownloader],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    chosen: bool,
) -> None:
    """초기화하면 헤더의 지금 저장 위치가 기본 위치로 바로 바뀌고 있던 카드의 위치는 그대로여야 한다.

    downloadPath = saved, 고른 위치 other(또는 고르지 않음), 시스템 위치 system, 대기 · 받는 중 카드의 위치 other
    -> 지금 = 기본 = system · 버튼 글 "system" · 카드 위치 other 둘
    """
    system = tmp_path / "system"
    system.mkdir()

    class _Paths:
        StandardLocation = QStandardPaths.StandardLocation

        @staticmethod
        def writableLocation(_location: object) -> str:
            return str(system)

    monkeypatch.setattr(save_location_module, "QStandardPaths", _Paths)
    write_settings(_changed_settings(tmp_path))
    other = str(tmp_path / "other")
    window = make_window()
    if chosen:
        assert window.saveLocations.choose(other), "전제 — 다른 위치를 골랐다"
    cards = [_waiting_item(0), _waiting_item(1)]
    for card in cards:
        card.download_path = other
        window.contentManager.model.addItem(card)
    cards[1].downloadState = DownloadState.RUNNING
    before = window.saveLocations.current()
    assert before == (other if chosen else str(tmp_path / "saved")), "전제 — 지금 위치"
    _in_settings(window, lambda dialog: _answer_reset(dialog, _press("resetConfirm")))
    assert window.saveLocations.current() == str(system)
    assert window.saveLocations.is_default()
    assert window.saveLocations.display_name() == "system"
    assert window.saveLocationButton.fullText() == "system"
    assert [card.download_path for card in cards] == [other, other]
    cards[1].downloadState = DownloadState.WAITING  # 창 정리가 받는 중으로 보지 않게


def test_saving_the_settings_keeps_the_chosen_location(
    make_window: Callable[[], VodDownloader], tmp_path: Path
) -> None:
    """초기화가 아닌 설정 저장은 골라 둔 지금 저장 위치를 그대로 두어야 한다.

    고른 위치 other, 상세 로그를 바꿔 저장 -> 지금 위치 other
    """
    write_settings(_changed_settings(tmp_path))
    window = make_window()
    other = str(tmp_path / "other")
    assert window.saveLocations.choose(other), "전제 — 다른 위치를 골랐다"

    def save(dialog: SettingDialog) -> None:
        dialog.verboseLog.click()
        dialog.saveButton.click()

    _in_settings(window, save)
    assert read_settings()["verboseLog"] is False, "전제 — 저장됐다"
    assert window.saveLocations.current() == other


def test_reopened_dialog_shows_the_defaults_after_a_reset(
    make_window: Callable[[], VodDownloader], tmp_path: Path
) -> None:
    """초기화한 뒤 다시 연 설정 창의 칸이 기본값이어야 한다 — 저장하지 않은 값도 남지 않는다.

    모든 키를 바꾸고 쿠키 칸을 더 고침 → 초기화 → 다시 열기 -> 칸마다 아래 값, 저장 꺼짐
    """
    write_settings(_changed_settings(tmp_path))
    window = make_window()

    def reset(dialog: SettingDialog) -> None:
        dialog.nidaut.setText("typed-but-not-saved")
        _answer_reset(dialog, _press("resetConfirm"))

    _in_settings(window, reset)
    seen: dict = {}

    def look(dialog: SettingDialog) -> None:
        seen.update(dialog.values(), save=dialog.saveButton.isEnabled())

    _in_settings(window, look)
    assert seen == {
        "cookies": {"NID_AUT": "", "NID_SES": ""},
        "afterDownload": "none",
        "language": "en_US",  # 시스템 언어(conftest가 고정)
        "downloadPath": "",
        "favoritePaths": [],
        "defaultResolution": "best",
        "fileNameTemplate": "{video_id} {channel} {title} {resolution}",  # #648 기본 템플릿
        "theme": "system",
        "finishNotice": True,
        "verboseLog": False,
        "animations": True,
        "cardCompactThumbnail": False,
        "cardStateTint": True,
        "save": False,
    }


@pytest.mark.parametrize("answer", ["cancel", "escape", "enter"])
def test_cancelling_the_reset_changes_nothing(
    make_window: Callable[[], VodDownloader], tmp_path: Path, answer: str
) -> None:
    """확인에서 취소 · Esc · Enter(기본 버튼)를 누르면 행이 그대로이고 설정 창이 열려 있어야 한다.

    -> 행 문자열 그대로 · 설정 창 보임 · 기본 버튼 = Esc 버튼 = 취소
    """
    write_settings(_changed_settings(tmp_path))
    window = make_window()
    before = read_rows()
    seen: dict = {}

    def act(box: object) -> None:
        if answer == "cancel":
            _press("resetCancel")(box)
        else:
            QTest.keyClick(box, Qt.Key.Key_Escape if answer == "escape" else Qt.Key.Key_Return)

    def reset(dialog: SettingDialog) -> None:
        seen.update(_answer_reset(dialog, act), visible=dialog.isVisible())

    _in_settings(window, reset)
    assert (seen["default"], seen["escape"], seen["visible"]) == (
        "resetCancel",
        "resetCancel",
        True,
    )
    assert read_rows() == before


@pytest.mark.parametrize(
    ("code", "text", "detail"),
    [
        (
            "ko_KR",
            "모든 설정을 초기화할까요?",
            "쿠키 · 즐겨찾기도 지웁니다.\n언어는 앱을 다시 켠 뒤 바뀝니다.",
        ),
        (
            "en_US",
            "Reset all settings to their defaults?",
            "This also deletes your cookies and favorites.\n"
            "The language changes the next time you open the app.",
        ),
    ],
)
def test_reset_prompt_text(
    opened: Callable[[], SettingDialog],
    qapp: QApplication,
    code: str,
    text: str,
    detail: str,
) -> None:
    """확인 대화상자가 쿠키 · 즐겨찾기도 지운다고 화면 언어로 적어야 한다.

    ko · en 번역 -> 글 · 덧붙인 글
    """
    translator = QTranslator()
    assert translator.load(main_module.resource_path(f"translations/{code}.qm"))
    qapp.installTranslator(translator)
    try:
        seen = _answer_reset(opened(), _press("resetCancel"))
    finally:
        qapp.removeTranslator(translator)
    assert (seen["text"], seen["detail"]) == (text, detail)


def test_a_failed_reset_keeps_the_dialog_open(
    opened: Callable[[], SettingDialog], monkeypatch: pytest.MonkeyPatch
) -> None:
    """지우기가 실패하면 설정 창이 그대로 열려 있고 초기화 시그널이 없어야 한다.

    reset_settings → OSError -> 예외가 올라옴 · 창 보임 · settingsReset 0번
    """

    def fail() -> Never:
        raise OSError("disk")

    monkeypatch.setattr(dialog_module.settings, "reset_settings", fail)
    dialog = opened()
    monkeypatch.setattr(dialog, "askReset", lambda: True)
    sent: list[int] = []
    dialog.settingsReset.connect(lambda: sent.append(1))
    with pytest.raises(OSError, match="disk"):
        dialog.resetSettings()
    assert (dialog.isVisible(), sent) == (True, [])


@pytest.mark.parametrize("moved", [False, True])
def test_window_record_stays_deleted_until_the_window_moves(
    make_window: Callable[[], VodDownloader], tmp_path: Path, moved: bool
) -> None:
    """초기화한 뒤 창을 움직이지 않고 닫으면 window 행이 없고, 크기를 바꾸고 닫으면 생겨야 한다.

    초기화 → (그대로 · 크기 바꿈) → 창 상태 기록 -> 행 없음 · window 행 하나
    """
    write_settings(_changed_settings(tmp_path))
    window = make_window()
    _in_settings(window, lambda dialog: _answer_reset(dialog, _press("resetConfirm")))
    assert read_rows() == {}, "전제 — 초기화됐다"
    if moved:
        before = window.size()
        window.resize(before.width() - 20, before.height() + 20)
        QApplication.processEvents()
        assert window.size() != before, "전제 — 크기가 바뀌었다"
    window._rememberWindowState()
    assert set(read_rows()) == ({"window"} if moved else set())
