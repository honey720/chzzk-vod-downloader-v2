"""테마 고르기(#649) — 고른 값의 토큰 · OS 신호 · 시작 차례 · 저장 · 취소 · 초기화.

OS 테마는 가짜 앱(`_FakeApp`)이 흉내 낸다 — offscreen은 `QStyleHints.setColorScheme()` 뒤에도 `Unknown`이고
신호가 없으며, 실제 화면은 그 기기의 OS 값이 섞인다. 저장 경로는 본 창의 설정 버튼 동작으로 연 실제 설정 창을 탄다.
"""

import os
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Never

import pytest
from PySide6.QtCore import QObject, Qt, QTimer, QTranslator, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox
from pytestqt.qtbot import QtBot

import app.system.settings as settings_module
import app.theme as theme
import app.widgets.card_list as view_module
import CVDv2 as main_module
from app.system.free_space import FreeSpaceProbe
from app.views.settings_dialog import SettingDialog
from app.views.main_window import VodDownloader
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels
from tests.app.gui.test_theme_switch import (
    FIXED_FREE_BYTES,
    Scene,
    _differences,
    theme_sandbox,
)
from tests.support.settings_db import read_settings, write_settings

ROOT = Path(__file__).resolve().parents[3]
QSS_PATH = main_module.resource_path(theme.QSS_RELATIVE_PATH)
TOKENS = {"dark": theme.DARK, "light": theme.LIGHT}
QT_SCHEMES = {"dark": Qt.ColorScheme.Dark, "light": Qt.ColorScheme.Light}
PAIRS = [("dark", "light"), ("light", "dark")]
DIALOG_WAIT_MS = 3000  # 설정 창이 뜨기를 기다리는 한도(ms)
POLL_MS = 10  # 설정 창이 떴는지 다시 보는 간격(ms)
START_TIMEOUT_S = 120  # 진입점을 돌린 하위 프로세스를 기다리는 한도(초)


# ============ 가짜 앱 ============


class _FakeHints(QObject):
    """OS 테마가 `os_scheme`인 `QStyleHints` — 고정이 바뀌면 신호를 바로 낸다."""

    colorSchemeChanged = Signal(Qt.ColorScheme)

    def __init__(self, os_scheme: Qt.ColorScheme) -> None:
        super().__init__()
        self.os_scheme = os_scheme
        self.requested = Qt.ColorScheme.Unknown
        self.requests: list[Qt.ColorScheme] = []

    def colorScheme(self) -> Qt.ColorScheme:
        """고정한 값, 없으면 OS 값."""
        return self.os_scheme if self.requested == Qt.ColorScheme.Unknown else self.requested

    def setColorScheme(self, scheme: Qt.ColorScheme) -> None:
        """고정을 바꾸고 값이 달라졌으면 신호를 낸다."""
        self.requests.append(scheme)
        before = self.colorScheme()
        self.requested = scheme
        if self.colorScheme() != before:
            self.colorSchemeChanged.emit(self.colorScheme())


class _FakeApp:
    """`theme`이 부르는 앱 함수만 있는 앱 — 건 스타일시트를 차례로 적는다."""

    def __init__(self, os_scheme: Qt.ColorScheme) -> None:
        self.hints = _FakeHints(os_scheme)
        self.sheets: list[str] = []

    def styleHints(self) -> _FakeHints:
        """OS 테마 힌트."""
        return self.hints

    def palette(self) -> QPalette:
        """빈 팔레트."""
        return QPalette()

    def setPalette(self, palette: QPalette) -> None:
        """팔레트는 보지 않는다."""

    def setStyleSheet(self, sheet: str) -> None:
        """건 스타일시트를 적는다."""
        self.sheets.append(sheet)


@pytest.fixture
def fake_app(qapp: QApplication) -> Iterator[Callable[..., _FakeApp]]:
    """OS 테마와 시작 고르기로 가짜 앱을 시작 상태까지 만드는 함수. 끝에 전역 상태를 되돌린다."""
    apps: list[tuple[_FakeApp, object]] = []

    def start(os_scheme: str, choice: str = "system") -> _FakeApp:
        app = _FakeApp(QT_SCHEMES[os_scheme])
        theme.set_theme_choice(app, choice)
        theme.apply_color_scheme(app, theme.chosen_scheme(app), QSS_PATH)
        apps.append((app, theme.follow_os_color_scheme(app, QSS_PATH)))
        app.sheets.clear()
        app.hints.requests.clear()
        return app

    scheme = theme._current_scheme
    yield start
    for app, slot in apps:
        theme.unfollow_os_color_scheme(app, slot)
        theme.set_theme_choice(app, "system")
    theme.set_color_scheme(scheme)


class TestChoice:
    @pytest.mark.parametrize("os_scheme", ["dark", "light"])
    @pytest.mark.parametrize("choice", ["system", "dark", "light"])
    def test_tokens_follow_the_choice(
        self, fake_app: Callable[..., _FakeApp], os_scheme: str, choice: str
    ) -> None:
        """토큰 표가 고정 값이면 그 테마, 「시스템」이면 OS 테마여야 한다.

        OS 다크 · 라이트 × system · dark · light로 시작 -> 토큰 표 = 고른 테마(system은 OS)
        """
        fake_app(os_scheme, choice)
        assert theme.current_tokens() is TOKENS[os_scheme if choice == "system" else choice]

    @pytest.mark.parametrize("pinned,other", PAIRS)
    def test_a_pinned_theme_ignores_os_signals(
        self, fake_app: Callable[..., _FakeApp], pinned: str, other: str
    ) -> None:
        """고정한 테마가 OS 신호를 받으면 그대로여야 한다.

        고정 pinned, colorSchemeChanged(other) -> 토큰 표 pinned · 스타일시트 다시 안 검
        """
        app = fake_app(pinned, pinned)
        app.hints.colorSchemeChanged.emit(QT_SCHEMES[other])
        assert theme.current_tokens() is TOKENS[pinned]
        assert app.sheets == []

    @pytest.mark.parametrize("first,then", PAIRS)
    def test_system_follows_os_signals(
        self, fake_app: Callable[..., _FakeApp], first: str, then: str
    ) -> None:
        """「시스템」이 OS 신호를 받으면 그 테마여야 한다.

        OS first로 시작, colorSchemeChanged(then) -> 토큰 표 then · 스타일시트 한 번
        """
        app = fake_app(first)
        app.hints.colorSchemeChanged.emit(QT_SCHEMES[then])
        assert theme.current_tokens() is TOKENS[then]
        assert len(app.sheets) == 1

    def test_a_signal_with_the_current_scheme_is_skipped(
        self, fake_app: Callable[..., _FakeApp]
    ) -> None:
        """「시스템」이 지금과 같은 스킴의 신호를 받으면 다시 걸지 않아야 한다.

        OS 다크로 시작, colorSchemeChanged(Dark) -> 스타일시트 0번
        """
        app = fake_app("dark")
        app.hints.colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        assert app.sheets == []

    @pytest.mark.parametrize("os_scheme,pinned", PAIRS)
    def test_pinning_and_returning_to_system(
        self, fake_app: Callable[..., _FakeApp], os_scheme: str, pinned: str
    ) -> None:
        """고정했다가 「시스템」으로 돌아오면 OS 테마이고 OS 신호를 다시 따라야 한다.

        OS os_scheme, 고정 pinned -> 시스템 -> 신호 pinned
        -> 토큰 표 pinned · os_scheme · pinned, Qt 고정 요청 [pinned, Unknown], 스타일시트 한 번씩
        """
        app = fake_app(os_scheme)
        assert theme.apply_theme_choice(app, pinned)
        assert theme.current_tokens() is TOKENS[pinned]
        assert len(app.sheets) == 1

        assert theme.apply_theme_choice(app, "system")
        assert theme.current_tokens() is TOKENS[os_scheme]
        assert len(app.sheets) == 2
        assert app.hints.requests == [QT_SCHEMES[pinned], Qt.ColorScheme.Unknown]

        app.hints.os_scheme = QT_SCHEMES[pinned]
        app.hints.colorSchemeChanged.emit(QT_SCHEMES[pinned])
        assert theme.current_tokens() is TOKENS[pinned]

    def test_the_same_choice_does_nothing(self, fake_app: Callable[..., _FakeApp]) -> None:
        """걸린 값을 다시 고르면 아무것도 하지 않아야 한다.

        고정 dark, dark -> 스타일시트 0번 · Qt 고정 요청 0번
        """
        app = fake_app("light", "dark")
        assert theme.apply_theme_choice(app, "dark")
        assert (app.sheets, app.hints.requests) == ([], [])

    def test_an_unknown_choice_changes_nothing(self, fake_app: Callable[..., _FakeApp]) -> None:
        """세 값 밖의 이름이면 ValueError이고 고르기 값이 그대로여야 한다.

        고정 dark, "sepia" -> ValueError, theme_choice() "dark", Qt 고정 요청 0번
        """
        app = fake_app("light", "dark")
        with pytest.raises(ValueError):
            theme.apply_theme_choice(app, "sepia")
        assert theme.theme_choice() == "dark"
        assert app.hints.requests == []

    def test_a_missing_stylesheet_keeps_the_old_theme(
        self, fake_app: Callable[..., _FakeApp], tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """스타일시트를 읽지 못하면 거짓 · 경고이고 고르기 값 · 토큰 · Qt 고정이 전과 같아야 한다.

        고정 dark, 없는 QSS로 light -> False, theme_choice() "dark", 토큰 다크, Qt 고정 Dark
        """
        app = fake_app("light", "dark")
        slot = theme.follow_os_color_scheme(app, str(tmp_path / "missing.qss"))
        with caplog.at_level("WARNING", logger="app.theme"):
            assert theme.apply_theme_choice(app, "light") is False
        theme.unfollow_os_color_scheme(app, slot)
        assert theme.theme_choice() == "dark"
        assert theme.current_tokens() is theme.DARK
        assert app.hints.requested == Qt.ColorScheme.Dark
        assert [r.name for r in caplog.records if "theme choice failed" in r.message] == [
            "app.theme"
        ]


# ============ 실제 앱 ============


@pytest.fixture
def started(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """설정 행 `theme`을 쓰고 같은 고르기로 앱 테마를 거는 함수. 끝에 전역 상태를 되돌린다."""

    class _FailingSession:
        def head(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())
    # 장면마다 같은 렌더 — 여유 공간 값 · 실제 포인터 위치를 고정한다(test_theme_switch와 같다)
    monkeypatch.setattr(FreeSpaceProbe, "request", lambda self, path: None)
    monkeypatch.setattr(FreeSpaceProbe, "value", lambda self, path: FIXED_FREE_BYTES)
    monkeypatch.setattr(view_module, "widget_under_pointer", lambda: None)
    before = snapshot_top_levels()
    slots = []

    def start(choice: str) -> None:
        write_settings({"theme": choice})
        theme.set_theme_choice(qapp, choice)
        theme.apply_color_scheme(qapp, theme.chosen_scheme(qapp), QSS_PATH)
        slots.append(theme.follow_os_color_scheme(qapp, QSS_PATH))

    with theme_sandbox(qapp):
        yield start
        drop_new_top_levels(before)
        for slot in slots:
            theme.unfollow_os_color_scheme(qapp, slot)
        theme.set_theme_choice(qapp, "system")


@pytest.fixture
def make_window() -> Iterator[Callable[[], VodDownloader]]:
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


def _in_settings(window: VodDownloader, act: Callable[[SettingDialog], None]) -> None:
    """본 창의 설정 동작으로 연 설정 창에서 `act`를 돌린다 — 창이 닫힐 때까지 돈다."""
    seen: dict = {"done": False, "error": None}
    tries = DIALOG_WAIT_MS // POLL_MS

    def poll() -> None:
        nonlocal tries
        dialog = getattr(window, "dialog", None)
        if not isinstance(dialog, SettingDialog) or not dialog.isVisible():
            tries -= 1
            if tries > 0:
                QTimer.singleShot(POLL_MS, poll)
                return
            modal = QApplication.activeModalWidget()
            if isinstance(modal, QDialog):
                modal.done(QDialog.DialogCode.Rejected)  # 모달을 끝내 아래 단언이 실패하게 한다
            return
        try:
            act(dialog)
            seen["done"] = True
        except BaseException as error:  # noqa: BLE001 — 창을 닫아 테스트가 멈추지 않게 하고 다시 올린다
            seen["error"] = error
        if dialog.isVisible():
            dialog.reject()

    QTimer.singleShot(POLL_MS, poll)
    window.onSetting()
    QApplication.processEvents()
    if seen["error"] is not None:
        raise seen["error"]
    assert seen["done"], "설정 창이 뜨지 않았다"


def _pick(dialog: SettingDialog, choice: str) -> None:
    dialog.showTab(0)  # 일반 탭
    assert dialog.theme.isVisible(), "전제 — 테마 칸이 보인다"
    dialog.theme.setCurrentIndex(dialog.theme.findData(choice))


def _save(choice: str) -> Callable[[SettingDialog], None]:
    """테마를 고르고 저장 버튼을 누르는 동작."""

    def act(dialog: SettingDialog) -> None:
        _pick(dialog, choice)
        save = dialog.dialogButtonBox.button(QDialogButtonBox.StandardButton.Save)
        assert save.isEnabled(), "저장이 켜지지 않았다"
        save.click()

    return act


class TestSettingWindow:
    def test_the_row_follows_language_and_holds_three_choices(
        self, started: Callable[[str], None], qtbot: QtBot
    ) -> None:
        """테마 칸이 일반 탭의 언어와 애니메이션 사이이고 선택지 셋이 시스템 · 다크 · 라이트 차례여야 한다.

        설정 행 light -> 칸이 언어보다 아래 · 애니메이션보다 위, 값 [system, dark, light], 고른 값 light
        """
        started("light")
        dialog = SettingDialog()
        dialog.show()
        dialog.showTab(0)  # 일반 탭
        QApplication.processEvents()
        assert dialog.themeLabel.isVisible() and dialog.theme.isVisible()
        assert dialog.language.isVisible() and dialog.animations.isVisible()
        assert dialog.language.geometry().bottom() < dialog.theme.geometry().top()
        assert dialog.theme.geometry().bottom() < dialog.animations.geometry().top()
        assert [dialog.theme.itemData(n) for n in range(dialog.theme.count())] == [
            "system",
            "dark",
            "light",
        ]
        assert dialog.theme.currentData() == "light"
        dialog.hide()

    @pytest.mark.parametrize(
        "code,label,choices",
        [
            ("ko_KR", "테마", ["시스템", "다크", "라이트"]),
            ("en_US", "Theme", ["System", "Dark", "Light"]),
        ],
    )
    def test_texts(
        self,
        qapp: QApplication,
        qtbot: QtBot,
        request: pytest.FixtureRequest,
        code: str,
        label: str,
        choices: list[str],
    ) -> None:
        """옵션명 · 선택지 글이 그 언어의 정한 글이어야 한다.

        ko · en 번역 -> 테마 / 시스템 · 다크 · 라이트, Theme / System · Dark · Light
        """
        translator = QTranslator()
        assert translator.load(main_module.resource_path(f"translations/{code}.qm"))
        qapp.installTranslator(translator)
        request.addfinalizer(lambda: qapp.removeTranslator(translator))
        dialog = SettingDialog()
        qtbot.addWidget(dialog)
        assert dialog.themeLabel.text() == label
        assert [dialog.theme.itemText(n) for n in range(dialog.theme.count())] == choices

    @pytest.mark.parametrize("start,then", PAIRS)
    def test_saving_applies_at_once(
        self,
        qapp: QApplication,
        started: Callable[[str], None],
        make_window: Callable[[], VodDownloader],
        start: str,
        then: str,
    ) -> None:
        """테마를 바꿔 저장하면 행이 쓰이고 토큰 · 팔레트 · QSS가 바로 새 테마여야 한다.

        고정 start, then 저장 -> 행 theme = then, 토큰 then, Window 색 · QSS에 then의 windowBg
        """
        started(start)
        _in_settings(make_window(), _save(then))
        assert read_settings()["theme"] == then
        assert theme.current_tokens() is TOKENS[then]
        ground = TOKENS[then]["windowBg"]
        assert qapp.palette().color(QPalette.ColorRole.Window) == QColor(ground)
        assert qapp.styleSheet() == theme.load_stylesheet(QSS_PATH, TOKENS[then])

    def test_saving_system_follows_os_signals_again(
        self,
        qapp: QApplication,
        started: Callable[[str], None],
        make_window: Callable[[], VodDownloader],
    ) -> None:
        """고정에서 「시스템」으로 저장하면 OS 신호를 다시 따라야 한다.

        고정 dark, system 저장, 신호 Light · Dark -> 토큰 라이트 · 다크
        """
        started("dark")
        _in_settings(make_window(), _save("system"))
        assert read_settings()["theme"] == "system"
        for scheme in ("light", "dark"):
            qapp.styleHints().colorSchemeChanged.emit(QT_SCHEMES[scheme])
            assert theme.current_tokens() is TOKENS[scheme]

    def test_no_preview_and_cancel_keeps_the_theme(
        self,
        started: Callable[[str], None],
        make_window: Callable[[], VodDownloader],
    ) -> None:
        """콤보박스를 바꾸는 동안과 취소한 뒤 테마 · 행이 그대로여야 한다.

        고정 dark, light 고름 -> 토큰 다크 / 취소 -> 토큰 다크 · 행 dark · theme_choice() dark
        """
        started("dark")
        during = []

        def act(dialog: SettingDialog) -> None:
            _pick(dialog, "light")
            QApplication.processEvents()
            during.append(theme.current_tokens())
            dialog.dialogButtonBox.button(QDialogButtonBox.StandardButton.Cancel).click()

        _in_settings(make_window(), act)
        assert during[0] is theme.DARK
        assert theme.current_tokens() is theme.DARK
        assert theme.theme_choice() == "dark"
        assert read_settings()["theme"] == "dark"

    def test_reset_returns_to_system(
        self,
        qapp: QApplication,
        started: Callable[[str], None],
        make_window: Callable[[], VodDownloader],
    ) -> None:
        """전체 초기화 뒤 테마를 다시 걸면 「시스템」이고 OS 신호를 따라야 한다.

        고정 dark, reset_settings() · applyTheme() -> theme_choice() system, 신호 Light -> 토큰 라이트
        """
        started("dark")
        window = make_window()
        settings_module.reset_settings()
        window.applyTheme()
        assert theme.theme_choice() == "system"
        qapp.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Light)
        assert theme.current_tokens() is theme.LIGHT

    @pytest.mark.parametrize("start,then", PAIRS)
    def test_saved_switch_renders_like_a_fresh_start(
        self,
        qtbot: QtBot,
        started: Callable[[str], None],
        start: str,
        then: str,
    ) -> None:
        """저장으로 바꾼 화면이 처음부터 그 테마로 띄운 화면과 같은 픽셀이어야 한다.

        카드 다섯 상태, then으로 시작한 화면 · start에서 then을 저장한 화면 -> 다른 구성 요소 0개
        """
        images = []
        for first in (then, start):
            started(first)
            scene = Scene()
            try:
                if first == start:
                    _in_settings(scene.window, _save(then))
                    scene.window.urlInput.clearFocus()
                images.append(scene.snapshot(qtbot))
            finally:
                scene.close()
        assert _differences(*images) == []


class TestSystemDetection:
    def test_detection_does_not_read_the_palette_the_app_set(
        self, qapp: QApplication, started: Callable[[str], None]
    ) -> None:
        """「시스템」의 감지 결과가 앱이 건 팔레트와 상관없이 같고 팔레트를 바꾸지 않아야 한다.

        앱 팔레트 다크 · 라이트 -> chosen_scheme() 같은 값, 부르기 전후 팔레트 같음
        """
        started("system")
        seen = set()
        for scheme in ("dark", "light"):
            theme.apply_color_scheme(qapp, scheme, QSS_PATH)
            before = qapp.palette()
            seen.add(theme.chosen_scheme(qapp))
            assert qapp.palette() == before
        assert len(seen) == 1


_START = textwrap.dedent(
    """
    import runpy, sys, types
    sys.path.insert(0, {root!r})
    import app.theme as theme
    import app.views.main_window as main_window
    from PySide6.QtCore import QObject
    from PySide6.QtWidgets import QApplication
    from tests.support.settings_db import write_settings

    write_settings({{"theme": {choice!r}}})
    apply = theme.apply_color_scheme

    def noted(app, scheme, path):
        print("apply", scheme)
        apply(app, scheme, path)

    class Window(QObject):
        def __init__(self):
            super().__init__()
            print("window", theme._current_scheme, theme.theme_choice())
            self.updateCheck = types.SimpleNamespace(checkAtStart=lambda: None)  # 요청 없음(#919)

    theme.apply_color_scheme = noted
    main_window.VodDownloader = Window
    QApplication.exec = lambda *args: 0
    runpy.run_path({entry!r}, run_name="__main__")
    """
)


class TestStart:
    @pytest.mark.parametrize("choice", ["dark", "light"])
    def test_the_first_theme_is_the_saved_one(self, tmp_path: Path, choice: str) -> None:
        """앱이 시작하면 첫 테마 적용부터 저장된 테마여야 한다.

        설정 행 theme = dark · light, 진입점을 하위 프로세스로 실행
        -> 테마 적용 한 번(그 테마) 뒤 본 창 생성
        """
        script = tmp_path / "start.py"
        script.write_text(
            _START.format(root=str(ROOT), choice=choice, entry=str(ROOT / "CVDv2.py")),
            encoding="utf-8",
        )
        home = str(tmp_path / "home")
        done = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=START_TIMEOUT_S,
            cwd=ROOT,
            env={
                **os.environ,
                "PYTHONIOENCODING": "utf-8",
                "QT_QPA_PLATFORM": "offscreen",
                "HOME": home,
                "USERPROFILE": home,
                "APPDATA": home,
                "XDG_CONFIG_HOME": home,
            },
        )
        assert done.returncode == 0, done.stderr
        lines = [x for x in done.stdout.splitlines() if x.startswith(("apply ", "window "))]
        assert lines == [f"apply {choice}", f"window {choice} {choice}"]
