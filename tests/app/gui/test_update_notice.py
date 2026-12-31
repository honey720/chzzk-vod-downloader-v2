"""새 버전 알림(메뉴바)과 설정 창 고급 탭의 「최신 버전」 칸 (#919).

요청 자리(`fetch_latest_release`)만 대역이다 — 워커 스레드 · 큐 연결 · 버튼은 실제 배선을 탄다.
"""

import os
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QRect, Qt, QTranslator, QUrl
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QWidget
from pytestqt.qtbot import QtBot

import app.theme as theme
import app.widgets.update_notice as notice_module
import config.config as config
import CVDv2 as main_module
from app.system import release_check
from app.system.release_check import CheckFailure, Release, ReleaseCheckError
from app.viewmodels.update_check import CheckState, UpdateCheck
from app.views.main_window import VodDownloader
from app.views.settings_dialog import SettingDialog
from tests.app.gui.test_setting_advanced import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    make_window,
    sandbox,
)
from tests.app.gui.test_setting_row_rules import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    language,
    opened,
    styled,
)
from tests.app.gui.test_shell_menu_tip import _activate
from tests.app.gui.test_theme_choice import _in_settings
from tests.app.gui.window_resize import resize_synced
from tests.support.settings_db import write_settings

ROOT = Path(__file__).resolve().parents[3]
WAIT_MS = 5000  # 워커 스레드의 답을 기다리는 한도(ms)
PAGE = "https://github.com/honey720/chzzk-vod-downloader-v2/releases/tag/v9.1.0"
WIDE = 400  # 메뉴바에 알림의 긴 글이 다 들어가게 창 최소폭에 더하는 폭(px)


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> list[Release | Exception]:
    """요청 대역의 답 — 마지막 값으로 답한다. 지금 버전 9.0.0, 처음 답은 정식 9.1.0."""
    given: list[Release | Exception] = [Release("9.1.0", PAGE)]

    def fetch() -> Release:
        if isinstance(given[-1], Exception):
            raise given[-1]
        return given[-1]

    monkeypatch.setattr(release_check, "fetch_latest_release", fetch)
    monkeypatch.setattr(config, "get_app_version", lambda: "9.0.0")
    return given


@pytest.fixture
def opened_urls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """브라우저로 연 주소 — 실제로 열지 않는다."""
    urls: list[str] = []

    def open_url(url: QUrl) -> bool:
        urls.append(url.toString())
        return True

    monkeypatch.setattr(notice_module.QDesktopServices, "openUrl", staticmethod(open_url))
    return urls


@pytest.fixture
def translated(qapp: QApplication) -> Iterator[Callable[[str], None]]:
    """그 언어의 번역을 설치하는 함수 — 끝에 뗀다."""
    installed: list[QTranslator] = []

    def install(code: str) -> None:
        translator = QTranslator()
        assert translator.load(main_module.resource_path(f"translations/{code}.qm"))
        qapp.installTranslator(translator)
        installed.append(translator)

    yield install
    for translator in installed:
        qapp.removeTranslator(translator)


def _settle(qtbot: QtBot, updates: UpdateCheck) -> None:
    """도는 확인이 끝나고 화면이 다시 놓일 때까지 기다린다."""
    qtbot.waitUntil(lambda: updates.state is not CheckState.CHECKING, timeout=WAIT_MS)
    QApplication.processEvents()


def _started(qtbot: QtBot, window: VodDownloader) -> VodDownloader:
    """켤 때의 확인을 마친 본 창."""
    window.updateCheck.checkAtStart()
    _settle(qtbot, window.updateCheck)
    return window


def _click(widget: QWidget) -> None:
    assert widget.isVisible(), "전제 — 버튼이 보인다"
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))


def _popups(window: VodDownloader) -> list[QWidget]:
    """본 창 위에 뜬 대화상자."""
    return [w for w in QApplication.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible()]


# ============ 메뉴바 알림 ============


def test_a_newer_release_shows_in_the_menu_bar_and_opens_its_page(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    opened_urls: list[str],
) -> None:
    """새 버전이 있으면 메뉴바에 알림이 보이고, 누르면 릴리즈 페이지를 열고 그대로 남아야 한다.

    지금 9.0.0 · 최신 9.1.0 -> 켜기 전 숨음, 확인 뒤 「New version 9.1.0」 · 대화상자 0 · 초점 그대로,
    누름 -> 연 주소 [v9.1.0 페이지]
    """
    window = make_window()
    resize_synced(window, window.minimumWidth() + WIDE, window.height())
    assert not window.updateNotice.isVisible()
    focused = QApplication.focusWidget()
    _started(qtbot, window)
    button = window.updateNotice.openButton
    assert button.isVisible()
    assert button.text() == "New version 9.1.0"
    assert _popups(window) == []
    assert QApplication.focusWidget() is focused
    _click(button)
    assert opened_urls == [PAGE]
    assert button.isVisible()


def test_closing_hides_the_notice_until_the_next_run(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    opened_urls: list[str],
) -> None:
    """닫기 버튼을 누르면 알림이 사라지고, 다음 실행에서는 다시 떠야 한다.

    ✕ 누름 -> 숨음 · 연 주소 없음 · 초점은 목록 쪽, 새 본 창에서 다시 확인 -> 보임
    """
    window = _started(qtbot, make_window())
    close = window.updateNotice.closeButton
    _click(close)
    assert not window.updateNotice.isVisible()
    assert opened_urls == []
    assert QApplication.focusWidget() not in window.updateNotice.findChildren(QWidget)
    assert not window.settingsButton.hasFocus()
    again = _started(qtbot, make_window())
    assert again.updateNotice.isVisible()


@pytest.mark.parametrize(
    ("code", "text"),
    [("ko_KR", "새 버전 알림 닫기"), ("en_US", "Dismiss new version notice")],
)
def test_the_close_button_says_what_it_closes(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    translated: Callable[[str], None],
    code: str,
    text: str,
) -> None:
    """알림이 보이면 ✕의 툴팁과 접근성 이름이 새 버전 알림을 닫는다는 글이어야 한다.

    ko · en -> 툴팁 = 접근성 이름 = 매개변수
    """
    translated(code)
    close = _started(qtbot, make_window()).updateNotice.closeButton
    assert close.isVisible()
    assert (close.toolTip(), close.accessibleName()) == (text, text)


def test_check_now_in_settings_brings_the_closed_notice_back(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
) -> None:
    """알림을 닫은 뒤 설정 창에서 「지금 확인」을 누르면 메뉴바에 알림이 다시 보여야 한다.

    9.1.0 알림 닫음 -> 숨음, 설정 창에서 지금 확인 → 9.1.0 -> 알림 보임 · 글에 9.1.0
    """
    window = _started(qtbot, make_window())
    _click(window.updateNotice.closeButton)
    assert not window.updateNotice.isVisible()

    def check(dialog: SettingDialog) -> None:
        dialog.showTab(4)
        _click(dialog.latestVersion.checkButton)
        _settle(qtbot, window.updateCheck)
        dialog.cancelButton.click()

    _in_settings(window, check)
    assert window.updateNotice.isVisible()
    assert "9.1.0" in window.updateNotice.openButton.text()


@pytest.mark.parametrize("failure", list(CheckFailure))
def test_a_failed_start_check_shows_nothing(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    failure: CheckFailure,
) -> None:
    """켤 때의 확인이 실패하면 본 창에 아무것도 뜨지 않아야 한다.

    네 가지 실패 -> 알림 숨음 · 대화상자 0
    """
    answers.append(ReleaseCheckError(failure, "x"))
    window = _started(qtbot, make_window())
    assert not window.updateNotice.isVisible()
    assert _popups(window) == []


@pytest.mark.parametrize("code", ["ko_KR", "en_US"])
def test_the_notice_fits_the_narrowest_window(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    translated: Callable[[str], None],
    code: str,
) -> None:
    """창 최소폭에서도 알림이 메뉴바 안에 겹치지 않고 들어가고 가로 스크롤바가 없어야 한다.

    최신 99.99.99, 창 최소폭 -> VOD 다운 · 알림 · 닫기 · 설정이 왼쪽부터 겹침 없이 바 안, 글이 버튼에 들어감
    """
    translated(code)
    answers.append(Release("99.99.99", PAGE))
    window = _started(qtbot, make_window())
    resize_synced(window, window.minimumWidth(), window.height())
    QApplication.processEvents()
    notice = window.updateNotice
    row = [
        window.menuDownloadButton,
        notice.openButton,
        notice.closeButton,
        window.settingsButton,
    ]
    assert all(widget.isVisible() for widget in row)
    edges = [0]
    for widget in row:
        left = widget.mapTo(window.appMenuBar, QPoint(0, 0)).x()
        edges += [left, left + widget.width()]
    assert edges == sorted(edges)
    assert edges[-1] <= window.appMenuBar.width()
    assert "99.99.99" in notice.openButton.text()
    text_width = notice.openButton.fontMetrics().horizontalAdvance(notice.openButton.text())
    assert text_width <= notice.openButton.width()
    assert not window.windowScrollArea.horizontalScrollBar().isVisible()


def _far(one: QColor, other: QColor) -> int:
    """두 색의 세 채널 차의 합."""
    return sum(abs(a - b) for a, b in zip(one.getRgb()[:3], other.getRgb()[:3]))


def _shot(window: VodDownloader) -> QImage:
    """메뉴바에서 알림 자리만 찍은 그림 — 배율이 1이 아닌 화면에서도 위젯 좌표로 읽게 크기를 맞춘다."""
    notice = window.updateNotice
    return window.appMenuBar.grab(notice.geometry()).toImage().scaled(notice.size())


@pytest.mark.parametrize("extra", [0, WIDE], ids=["minimum", "wide"])
@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_one_edge_wraps_the_text_and_the_close_button(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    styled: None,  # noqa: F811
    qapp: QApplication,
    qtbot: QtBot,
    answers: list,
    scheme: str,
    extra: int,
) -> None:
    """알림에 테두리 하나가 둘리고 ✕는 그 안쪽 오른쪽 끝에 붙어야 한다.

    다크 · 라이트 × 창 최소폭 · 넓은 폭 -> 알림 높이 = 톱니 높이, 버튼 둘은 알림을 틈 없이 채움,
    네 변 가운데 pixel은 테두리 색(borderStrong), 두 버튼이 맞닿는 자리는 바 면(barBg), ✕ 도형은 테두리 안쪽
    """
    theme.set_color_scheme(scheme)
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    window = _started(qtbot, make_window())
    resize_synced(window, window.minimumWidth() + extra, window.height())
    QApplication.processEvents()
    notice = window.updateNotice
    text, close = notice.openButton, notice.closeButton
    assert text.isVisible() and close.isVisible()
    assert notice.height() == window.settingsButton.height()
    assert text.geometry().united(close.geometry()) == notice.rect()
    assert text.geometry().right() + 1 == close.x()
    assert close.geometry().right() == notice.rect().right()
    glyph = QRect(0, 0, close.glyphSize(), close.glyphSize())
    glyph.moveCenter(close.geometry().center())
    assert notice.rect().adjusted(1, 1, -1, -1).contains(glyph)  # 테두리 1px 안쪽
    image = _shot(window)
    middle, center = notice.height() // 2, notice.width() // 2
    tokens = theme.current_tokens()
    edges = [(0, middle), (notice.width() - 1, middle), (center, 0), (center, notice.height() - 1)]
    for x, y in edges:
        assert _far(image.pixelColor(x, y), QColor(tokens["borderStrong"])) <= 3, (x, y)
    for x in (text.geometry().right(), close.x()):
        assert _far(image.pixelColor(x, middle), QColor(tokens["barBg"])) <= 3, x


@pytest.mark.parametrize("which", ["openButton", "closeButton"])
def test_hovering_one_side_paints_only_that_side_inside_the_edge(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    styled: None,  # noqa: F811
    qtbot: QtBot,
    answers: list,
    which: str,
) -> None:
    """한쪽 버튼에 마우스를 올리면 그쪽 면만 바뀌고 테두리와 그 바깥은 그대로여야 한다.

    다크, 글 · ✕ 가운데 하나에 올림 -> 바뀐 pixel이 모두 그 버튼에서 테두리 1px를 뺀 안쪽, 버튼 위쪽 가운데는
    barHover, 둥근 모서리 안쪽 귀퉁이 pixel은 그대로
    """
    window = _started(qtbot, make_window())
    notice = window.updateNotice
    button = getattr(notice, which)
    assert button.isVisible()
    before = _shot(window)
    # 창에 합성 이동을 보낸다 — 실제 커서는 움직이지 않는다
    QTest.mouseMove(window.windowHandle(), button.mapTo(window, button.rect().center()))
    qtbot.waitUntil(button.underMouse, timeout=WAIT_MS)
    after = _shot(window)
    changed = [
        QPoint(x, y)
        for x in range(before.width())
        for y in range(before.height())
        if before.pixelColor(x, y) != after.pixelColor(x, y)
    ]
    assert changed, "전제 — 올리면 면이 바뀐다"
    inside = button.geometry().adjusted(1, 1, -1, -1)
    assert [p for p in changed if not inside.contains(p)] == []
    spot = QPoint(button.geometry().center().x(), button.y() + 3)
    assert _far(after.pixelColor(spot), QColor(theme.current_tokens()["barHover"])) <= 3
    # 바깥쪽 둥근 모서리에는 면이 닿지 않는다
    corner = inside.topLeft() if which == "openButton" else inside.topRight()
    assert before.pixelColor(corner) == after.pixelColor(corner)


def test_tab_runs_from_the_text_to_the_close_button_to_settings(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    styled: None,  # noqa: F811
    qtbot: QtBot,
    answers: list,
) -> None:
    """알림이 보일 때 Tab 차례는 글 → ✕ → 톱니이고, 키보드 초점은 그 버튼 테두리를 강조색으로 바꿔야 한다.

    글 버튼에 Tab 초점 → Tab → Tab -> 초점 글 · ✕ · 톱니, 글 · ✕의 위 테두리 가운데 pixel = accent
    """
    window = _started(qtbot, make_window())
    _activate(window)  # 활성 전에 준 초점은 키보드 초점으로 남지 않는다
    notice = window.updateNotice
    accent = QColor(theme.current_tokens()["accent"])
    notice.openButton.setFocus(Qt.FocusReason.TabFocusReason)
    for button in (notice.openButton, notice.closeButton):
        qtbot.waitUntil(button.hasFocus, timeout=WAIT_MS)
        box = button.geometry()
        pixel = _shot(window).pixelColor(box.center().x(), box.top())
        assert _far(pixel, accent) <= 3, button.objectName()
        QTest.keyClick(button, Qt.Key.Key_Tab)
    qtbot.waitUntil(window.settingsButton.hasFocus, timeout=WAIT_MS)


def test_the_notice_text_follows_the_room(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
) -> None:
    """알림 버튼의 폭이 긴 글보다 좁으면 버전만, 넉넉하면 긴 글을 보여야 한다.

    넓은 창 -> 「New version 9.1.0」, 버튼을 최소 크기 힌트 폭으로 -> 「9.1.0」, 힌트 두 값은 그대로
    """
    window = make_window()
    resize_synced(window, window.minimumWidth() + WIDE, window.height())
    _started(qtbot, window)
    button = window.updateNotice.openButton
    hints = (button.sizeHint(), button.minimumSizeHint())
    assert button.isVisible() and button.text() == "New version 9.1.0"
    button.resize(hints[1].width(), button.height())
    assert button.text() == "9.1.0"
    assert (button.sizeHint(), button.minimumSizeHint()) == hints


def test_dismissing_gives_the_minimum_width_back(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """알림 때문에 넓어진 창 최소폭은 알림을 닫으면 원래 값으로 돌아와야 한다.

    메뉴바가 창 최소폭보다 넓어지는 긴 버전 -> 최소폭 = 메뉴바 최소폭 > 처음 값, ✕ 누름 -> 처음 값
    """
    window = make_window()
    before = window.minimumWidth()
    long = "9" * (before // window.updateNotice.fontMetrics().horizontalAdvance("9") + 1)
    answers.append(Release(f"{long}.0.0", PAGE))
    # 버전 자릿수 한도를 넘는 글이라 비교는 거치지 않는다
    monkeypatch.setattr(UpdateCheck, "hasNewer", lambda self: self.release is not None)
    _started(qtbot, window)
    assert window.minimumWidth() == window.menuRow.minimumSize().width() > before
    _click(window.updateNotice.closeButton)
    assert window.minimumWidth() == before


def test_a_browser_that_does_not_open_is_reported(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """브라우저를 열지 못하면 주소를 적은 경고가 떠야 한다.

    openUrl False -> 경고 1번, 글에 릴리즈 페이지 주소
    """
    warned: list[str] = []
    monkeypatch.setattr(notice_module.QDesktopServices, "openUrl", staticmethod(lambda url: False))
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda parent, title, text: warned.append(text))
    )
    window = _started(qtbot, make_window())
    _click(window.updateNotice.openButton)
    assert warned == [f"Could not open '{PAGE}'."]


# ============ 설정 창 고급 탭 ============


@pytest.fixture
def dialog(qtbot: QtBot, answers: list) -> SettingDialog:
    """고급 탭을 연 설정 창."""
    made = SettingDialog()
    qtbot.addWidget(made, before_close_func=lambda widget: widget.hide())
    made.show()
    made.showTab(4)
    resize_synced(made, made.maximumWidth(), made.height())
    QApplication.processEvents()
    return made


def test_check_now_shows_the_latest_version(
    dialog: SettingDialog, qtbot: QtBot, answers: list, opened_urls: list[str]
) -> None:
    """「지금 확인」을 누르면 최신 버전과 새것인지가 보이고 열기 버튼이 켜져야 한다.

    누르기 전 「Not checked yet」 · 열기 꺼짐 → 9.1.0 -> 「9.1.0 · New version」 · 열기 켜짐 · 누르면 페이지,
    최신이 9.0.0 -> 「9.0.0 · No new version」. 저장 버튼은 꺼진 그대로
    """
    box = dialog.latestVersion
    assert box.result.isVisible()
    assert (box.result.text(), box.openButton.isEnabled()) == ("Not checked yet", False)
    _click(box.checkButton)
    _settle(qtbot, dialog.updates)
    assert box.result.text() == "9.1.0 · New version"
    assert box.checkButton.isEnabled()
    _click(box.openButton)
    assert opened_urls == [PAGE]
    answers.append(Release("9.0.0", PAGE))
    _click(box.checkButton)
    _settle(qtbot, dialog.updates)
    assert box.result.text() == "9.0.0 · No new version"
    assert not dialog.saveButton.isEnabled()


@pytest.mark.parametrize(
    ("failure", "text"),
    [
        (CheckFailure.OFFLINE, "Could not connect"),
        (CheckFailure.TIMEOUT, "The server did not respond in time"),
        (CheckFailure.RATE_LIMIT, "Too many requests. Try again later"),
        (CheckFailure.BAD_ANSWER, "Could not read the response"),
    ],
)
def test_a_failed_check_now_is_shown_in_place(
    dialog: SettingDialog, qtbot: QtBot, answers: list, failure: CheckFailure, text: str
) -> None:
    """「지금 확인」이 실패하면 대화상자 없이 최신 버전 자리에 까닭이 보여야 한다.

    네 가지 실패 -> 결과 글 = 매개변수, 보이는 대화상자는 설정 창뿐, 다시 확인할 수 있음
    """
    answers.append(ReleaseCheckError(failure, "x"))
    box = dialog.latestVersion
    _click(box.checkButton)
    _settle(qtbot, dialog.updates)
    assert box.result.isVisible()
    assert box.result.text() == text
    assert [w for w in QApplication.topLevelWidgets() if w.isVisible()] == [dialog]
    assert box.checkButton.isEnabled()


def test_the_settings_window_shares_the_check_with_the_main_window(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    qtbot: QtBot,
    answers: list,
) -> None:
    """본 창에서 연 설정 창은 켤 때의 결과를 보이고, 거기서 찾은 새 버전은 본 창에도 떠야 한다.

    켤 때 최신 9.0.0 -> 설정 창 「9.0.0 · No new version」, 지금 확인 → 9.1.0 -> 메뉴바 알림 보임
    """
    newer = answers[-1]
    answers.append(Release("9.0.0", PAGE))
    window = _started(qtbot, make_window())
    assert not window.updateNotice.isVisible()
    seen: list[str] = []

    def check(dialog: SettingDialog) -> None:
        dialog.showTab(4)
        seen.append(dialog.latestVersion.result.text())
        answers.append(newer)
        _click(dialog.latestVersion.checkButton)
        _settle(qtbot, window.updateCheck)
        dialog.cancelButton.click()

    _in_settings(window, check)
    assert seen == ["9.0.0 · No new version"]
    assert window.updateNotice.isVisible()


def test_the_result_does_not_change_the_settings_window_width(
    dialog: SettingDialog, qtbot: QtBot, answers: list
) -> None:
    """확인 결과가 바뀌어도 설정 창 최소폭은 그대로여야 한다.

    확인 전 → 새 버전 → 요청 제한 -> 레이아웃 최소폭 같은 값
    """
    widths = [dialog.settingLayout.totalMinimumSize().width()]
    for answer in (answers[-1], ReleaseCheckError(CheckFailure.RATE_LIMIT, "x")):
        answers.append(answer)
        _click(dialog.latestVersion.checkButton)
        _settle(qtbot, dialog.updates)
        widths.append(dialog.settingLayout.totalMinimumSize().width())
    assert len(set(widths)) == 1


def _misplaced(dialog: SettingDialog) -> list[str]:
    """최신 버전 칸에서 어긋난 것 — 결과 글이 라벨을 넘침 · 라벨이 버튼 윗줄이 아님 · 버튼 줄이 오른쪽 끝이 아님."""
    box = dialog.latestVersion
    label, first, last = box.result, box.openButton, box.checkButton
    assert label.isVisible() and first.isVisible() and last.isVisible(), "전제 — 칸이 보인다"
    room = label.contentsRect()
    # 라벨이 줄을 바꾸면 그 폭에서 드는 크기, 바꾸지 않으면 한 줄 크기 — 글꼴 측정으로 따로 잰다
    flags = Qt.TextFlag.TextWordWrap.value if label.wordWrap() else 0
    need = label.fontMetrics().boundingRect(QRect(0, 0, room.width(), 10_000), flags, label.text())
    found = []
    if need.width() > room.width() or need.height() > room.height():
        found.append(f"글 {need.size().toTuple()} > 라벨 {room.size().toTuple()}")
    if label.geometry().bottom() >= min(first.y(), last.y()):
        found.append("결과 글이 버튼 윗줄에 있지 않다")
    if first.y() != last.y() or first.geometry().right() >= last.x():
        found.append("버튼이 왼쪽부터 열기 · 지금 확인 한 줄이 아니다")
    if last.geometry().right() != box.rect().right():
        found.append("버튼 줄이 오른쪽 끝에 붙지 않았다")
    return found


@pytest.mark.parametrize("at", ["minimum", "opening"])
@pytest.mark.parametrize("code", ["ko_KR", "en_US"])
def test_every_result_fits_and_keeps_the_row_size(
    opened: Callable[[str, int], SettingDialog],  # noqa: F811
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    answers: list,
    code: str,
    at: str,
) -> None:
    """어떤 결과가 와도 글이 잘리지 않고 칸 높이와 창 폭이 그대로여야 한다.

    ko · en × 창 최소폭 · 처음 여는 폭, 확인 안 함 → 확인 중 → 실패 넷 → 새 버전 → 새 버전 없음
    -> 글이 라벨 안 · 버튼 둘은 그 아래 오른쪽 끝, 칸 높이 · 창 폭 · 창 최소폭 한 값, 글 여덟 가지
    """
    dialog = opened(code, 0)
    dialog.showTab(4)
    if at == "opening":
        fresh = SettingDialog()  # 크기를 바꾸지 않은 창 — 처음 여는 폭을 읽는다
        qtbot.addWidget(fresh, before_close_func=lambda widget: widget.hide())
        fresh.show()
        resize_synced(dialog, fresh.width(), dialog.height())
        fresh.hide()
    box = dialog.latestVersion
    gate = threading.Event()  # 열 때까지 「확인 중」에 머문다
    answer = release_check.fetch_latest_release

    def held() -> Release:
        assert gate.wait(WAIT_MS / 1000)
        return answer()

    monkeypatch.setattr(release_check, "fetch_latest_release", held)
    texts: list[str] = []
    sizes: set[tuple[int, int, int]] = set()
    wrong: dict[str, list[str]] = {}

    def look() -> None:
        for _ in range(3):
            QApplication.processEvents()
        texts.append(box.result.text())
        sizes.add((box.height(), dialog.width(), dialog.minimumSizeHint().width()))
        if found := _misplaced(dialog):
            wrong[texts[-1]] = found

    look()
    try:
        _click(box.checkButton)
        look()
        assert dialog.updates.state is CheckState.CHECKING
    finally:
        gate.set()
    _settle(qtbot, dialog.updates)
    for given in (
        *(ReleaseCheckError(failure, "x") for failure in CheckFailure),
        Release("99.10.10", PAGE),
        Release("9.0.0", PAGE),
    ):
        answers.append(given)
        _click(box.checkButton)
        _settle(qtbot, dialog.updates)
        look()
    assert wrong == {}
    assert len(sizes) == 1, sizes
    assert len(set(texts)) == 8, texts


@pytest.mark.parametrize("code", ["ko_KR", "en_US"])
def test_a_result_that_wraps_keeps_the_row_height(
    opened: Callable[[str, int], SettingDialog],  # noqa: F811
    qtbot: QtBot,
    answers: list,
    code: str,
) -> None:
    """가장 긴 결과 글이 한 줄에 들지 않는 폭이면 줄을 바꿔 다 보이고, 짧은 글일 때도 칸 높이가 같아야 한다.

    ko · en, 따로 띄운 최신 버전 칸의 폭 = 칸 최소폭, 연결 실패(짧은 글) → 요청 제한(가장 긴 글)
    -> 글이 라벨 안, 요청 제한 글은 두 줄 이상, 그 폭에서 바라는 칸 높이 한 값
    """
    updates = opened(code, 0).updates
    box = notice_module.LatestVersionBox(None, updates)
    qtbot.addWidget(box)
    box.show()
    # 버튼 줄이 넓으면 긴 글이 한 줄에 든다 — 버튼을 빼고 가장 긴 낱말까지 좁힌다
    box.openButton.hide()
    box.checkButton.hide()
    heights = set()
    for failure in (CheckFailure.OFFLINE, CheckFailure.RATE_LIMIT):
        answers.append(ReleaseCheckError(failure, "x"))
        updates.checkNow()
        _settle(qtbot, updates)
        width = box.minimumSizeHint().width()
        heights.add(box.heightForWidth(width))
        box.resize(width, box.heightForWidth(width))
        QApplication.processEvents()
        room, metrics = box.result.contentsRect(), box.result.fontMetrics()
        need = metrics.boundingRect(
            QRect(0, 0, room.width(), 10_000), Qt.TextFlag.TextWordWrap.value, box.result.text()
        )
        assert box.result.isVisible()
        assert need.width() <= room.width() and need.height() <= room.height(), box.result.text()
    assert metrics.horizontalAdvance(box.result.text()) > room.width(), "전제 — 한 줄에 들지 않는다"
    assert len(heights) == 1, heights


@pytest.mark.parametrize(("code", "text"), [("ko_KR", "현재 버전"), ("en_US", "Current version")])
def test_the_app_version_row_is_named_current_version(
    opened: Callable[[str, int], SettingDialog],  # noqa: F811
    code: str,
    text: str,
) -> None:
    """고급 탭을 열면 앱 버전 줄의 이름이 「현재 버전」이어야 한다.

    ko · en -> 라벨 글 = 복사 버튼 접근성 설명 = 매개변수
    """
    dialog = opened(code, 0)
    dialog.showTab(4)
    assert dialog.versionLabel.isVisible()
    assert (dialog.versionLabel.text(), dialog.versionCopy.accessibleDescription()) == (text, text)


# ============ 시작 경로 ============

# 진입점을 __main__으로 돌린다. 요청 자리는 대역이고, 확인이 끝나면(늦어도 30초 뒤) 메인 창을 닫는다
_START = textwrap.dedent(
    """
    import runpy
    import sys
    import time

    root, enabled = sys.argv[1:3]
    sys.path.insert(0, root)
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMainWindow

    import config.config as config
    from app.system import release_check, settings

    settings.update_settings({"checkUpdates": enabled == "on"})
    config.get_app_version = lambda: "9.0.0"

    def fetch():
        print("fetch")
        return release_check.Release("9.1.0", "https://example.invalid/")

    release_check.fetch_latest_release = fetch
    real_exec = QApplication.exec

    deadline = time.monotonic() + 30

    def look():
        [window] = [w for w in QApplication.topLevelWidgets() if isinstance(w, QMainWindow)]
        if window.updateCheck.state == "checking" and time.monotonic() < deadline:
            QTimer.singleShot(20, look)
            return
        print("notice", window.updateNotice.isVisible())
        window.close()

    def exec_and_look(*_args):
        QTimer.singleShot(0, look)
        return real_exec()

    QApplication.exec = exec_and_look
    sys.argv = [root + "/CVDv2.py"]
    runpy.run_path(sys.argv[0], run_name="__main__")
    """
)


@pytest.mark.parametrize(
    ("enabled", "printed"), [("on", ["fetch", "notice True"]), ("off", ["notice False"])]
)
def test_the_app_checks_once_at_startup(tmp_path: Path, enabled: str, printed: list[str]) -> None:
    """앱을 켜면 한 번만 확인하고, 켤 때 확인하기를 껐으면 확인하지 않아야 한다.

    진입점을 하위 프로세스로 실행, checkUpdates 켬 · 끔 -> 읽기 1번 · 알림 보임, 읽기 0번 · 알림 없음
    """
    script = tmp_path / "start.py"
    script.write_text(_START, encoding="utf-8")
    places = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")
    done = subprocess.run(
        [sys.executable, str(script), str(ROOT), enabled],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        cwd=ROOT,
        env={
            **os.environ,
            **dict.fromkeys(places, str(tmp_path / "home")),
            "PYTHONIOENCODING": "utf-8",
            "QT_QPA_PLATFORM": "offscreen",
        },
    )
    assert done.returncode == 0, done.stderr
    lines = [x for x in done.stdout.splitlines() if x.startswith(("fetch", "notice "))]
    assert lines == printed


def test_the_settings_key_is_read_at_startup_only(
    make_window: Callable[[], VodDownloader],  # noqa: F811
    answers: list,
) -> None:
    """본 창을 만드는 것만으로는 확인하지 않아야 한다 — 확인은 진입점이 시작한다.

    켤 때 확인하기 켬, 본 창 생성 -> UNKNOWN
    """
    write_settings({"checkUpdates": True})
    assert make_window().updateCheck.state is CheckState.UNKNOWN
