"""설정 창 탭 쪽 세로 스크롤 — 창 최소 높이 · 줄인 창 · 초점 따라 굴리기 · 휠 · 스크롤바 자리 (#676).

실제 전역 QSS · 앱 스타일로 설정 창을 띄운다. 기대값은 제품 상수를 읽지 않고 이 파일의 숫자와 위젯 기하로 낸다.
휠은 창 경로(`QTest.wheelEvent`), 초점은 실제 Tab 키로 낸다.
"""

from collections.abc import Callable, Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QPoint, QPointF, QRect, Qt, QTranslator
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QPushButton,
    QScrollBar,
    QWidget,
)

import app.system.settings as settings
import app.theme as theme
import app.widgets.overlay_scrollbar as overlay_scrollbar
import app.widgets.step_scroll as step_scroll
import CVDv2 as main_module
from app.views.dialog import TAB_KEYS, SettingDialog
from tests.app.gui.card_helpers import hold_style, tab_reaches_all_controls
from tests.support.settings_db import write_settings
from tests.app.gui.active_wait import activate_and_wait
from tests.app.gui.window_resize import resize_synced

# 모든 테스트가 대화상자를 활성으로 만든다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

OUTER = 12  # 창 바깥 여백(px) = 스크롤바 자리 폭
CONTROL = 32  # 컨트롤 높이(px)
ROW = 48  # 한 줄 행 높이(px)
ROWS = 3  # 창 최소 높이에서 보이는 행 수
NOTCH = 120  # 휠 한 칸(QWheelEvent angleDelta)
ACTIVE_WAIT_MS = 3000  # 창 활성 · 초점을 기다리는 한도(ms)
TAB_PRESSES = 40  # 한 바퀴 도는 Tab 한도
CODES = ("ko_KR", "en_US")  # 재는 언어
FAVORITES = [{"name": f"폴더 {n}", "path": f"/tmp/favorite-{n}"} for n in range(10)]
FITTING = ("display",)  # 최소 높이에서도 다 보이는 탭
SCROLLING = ("general", "download", "account", "advanced")  # 최소 높이에서 굴러가는 탭


def _pump() -> None:
    for _ in range(4):
        QApplication.processEvents()


@pytest.fixture
def styled(qapp: QApplication) -> Iterator[None]:
    """앱 스타일 · 실제 QSS(다크)를 건다. 끝에 빈 QSS로 되돌린다."""
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield
    qapp.setStyleSheet("")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


@pytest.fixture
def language(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[str], None]]:
    """그 언어의 번역기를 거는 함수 — 끝나면 건 번역기를 전부 뗀다."""
    monkeypatch.setattr(main_module, "app", qapp, raising=False)
    installed: list[QTranslator] = []

    def use(code: str) -> None:
        for translator in installed:
            qapp.removeTranslator(translator)
        installed.clear()
        main_module._qt_translators.clear()
        cfg = settings.default_settings() | {"language": code}
        installed.extend(main_module.set_language(cfg, QTranslator()))
        _pump()

    yield use
    for translator in installed:
        qapp.removeTranslator(translator)
    main_module._qt_translators.clear()
    _pump()


@pytest.fixture(autouse=True)
def _no_high_contrast(monkeypatch: pytest.MonkeyPatch) -> None:
    """OS 고대비 설정을 끈 것으로 고정한다 — 고대비면 스크롤바가 흐려지지 않는다(실행 머신 설정에 기대지 않는다)."""
    monkeypatch.setattr(overlay_scrollbar, "high_contrast", lambda: False)


@pytest.fixture(autouse=True)
def _no_scroll_animation(monkeypatch: pytest.MonkeyPatch) -> None:
    """휠 애니메이션 시간을 0으로 둔다 — 휠 한 칸이 바로 옮긴다(#711). 애니메이션은 test_wheel_scroll.py가 잰다."""
    monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", 0)


Opener = Callable[..., SettingDialog]


@pytest.fixture
def opened(qtbot: QtBot, styled: None, language: Callable[[str], None]) -> Opener:
    """설정 창을 만들어 보이는 함수 — `favorites`로 즐겨찾기를 채운다. 정리 때 닫기 전에 숨긴다."""

    def open_(code: str = "ko_KR", favorites: list[dict] | None = None) -> SettingDialog:
        language(code)
        write_settings(settings.default_settings() | {"favoritePaths": favorites or []})
        dialog = SettingDialog()
        qtbot.addWidget(dialog, before_close_func=lambda widget: widget.hide())
        dialog.show()
        qtbot.waitExposed(dialog)
        activate_and_wait(qtbot, dialog, ACTIVE_WAIT_MS)
        _pump()
        return dialog

    return open_


def _shrink(dialog: SettingDialog) -> None:
    """창을 최소 크기로 줄인다."""
    resize_synced(dialog, dialog.minimumSizeHint())
    _pump()
    assert dialog.height() == dialog.minimumSizeHint().height(), "전제 — 최소 높이"


def _show(dialog: SettingDialog, key: str) -> None:
    dialog.showTab(TAB_KEYS.index(key))
    _pump()
    assert dialog.page[key].isVisible(), "전제 — 보인다"


def _bar(dialog: SettingDialog, key: str) -> QScrollBar:
    return dialog.pageScroll[key].verticalScrollBar()


def _in_viewport(dialog: SettingDialog, key: str, widget: QWidget) -> QRect:
    """위젯 사각형(뷰포트 좌표)."""
    return QRect(
        widget.mapTo(dialog.pageScroll[key].viewport(), QPoint(0, 0)),
        widget.size(),
    )


def _fully_shown(dialog: SettingDialog, key: str, widget: QWidget) -> bool:
    return dialog.pageScroll[key].viewport().rect().contains(_in_viewport(dialog, key, widget))


def _wheel(dialog: SettingDialog, widget: QWidget, notches: int) -> None:
    """위젯 가운데에 창 경로로 휠을 보낸다 — 음수는 아래로."""
    pos = QPointF(widget.mapTo(dialog, widget.rect().center()))
    QTest.wheelEvent(dialog.windowHandle(), pos, QPoint(0, NOTCH * notches), QPoint(0, 0))
    _pump()


# ================================================================ 창 최소 높이


@pytest.mark.parametrize("favorites", [[], FAVORITES], ids=["none", "ten"])
def test_minimum_height_is_three_rows_between_tabs_and_buttons(
    opened: Opener, favorites: list[dict]
) -> None:
    """창 최소 높이가 탭 줄 + 행 셋 + 버튼 줄이어야 한다 — 즐겨찾기 수와 상관없다.

    즐겨찾기 0 · 10개 -> 여백 12 × 2 + 탭 줄 32 + 행 48 × 3 + 버튼 32 + 레이아웃 간격 × 2, 가장 높은 쪽보다 작다
    """
    dialog = opened(favorites=favorites)
    spacing = dialog.settingLayout.spacing()
    want = OUTER * 2 + CONTROL + ROWS * ROW + CONTROL + spacing * 2
    assert dialog.minimumSizeHint().height() == want
    assert dialog.minimumHeight() == want
    _show(dialog, "download")
    assert want < dialog.page["download"].minimumSizeHint().height()


@pytest.mark.parametrize("code", CODES)
def test_tabs_and_buttons_stay_inside_the_shrunk_window(opened: Opener, code: str) -> None:
    """창을 최소 크기로 줄이면 탭 줄 · 저장 · 취소가 창 안에 다 보여야 한다.

    ko · en, 다섯 탭 -> 탭 · 버튼 사각형이 창 사각형 안, 스크롤 영역과 겹치지 않음
    """
    dialog = opened(code)
    _shrink(dialog)
    for key in TAB_KEYS:
        _show(dialog, key)
        scroll = dialog.pageScroll[key]
        area = QRect(scroll.mapTo(dialog, QPoint(0, 0)), scroll.size())
        for widget in (*dialog.tabs.values(), dialog.saveButton, dialog.cancelButton):
            rect = QRect(widget.mapTo(dialog, QPoint(0, 0)), widget.size())
            assert widget.isVisible() and dialog.rect().contains(rect), widget.objectName()
            assert not rect.intersects(area), f"{key}: {widget.objectName()}"


@pytest.mark.parametrize("code", CODES)
def test_only_tall_pages_scroll_in_the_shrunk_window(opened: Opener, code: str) -> None:
    """최소 높이에서 뷰포트보다 높은 쪽만 세로 스크롤 범위가 있고 가로 범위는 없어야 한다.

    ko · en, 최소 크기 -> 일반 · 다운로드 · 계정 · 고급 범위 = 쪽 높이 - 뷰포트 높이 > 0, 화면 범위 0, 가로 0
    """
    dialog = opened(code)
    _shrink(dialog)
    for key in TAB_KEYS:
        _show(dialog, key)
        scroll = dialog.pageScroll[key]
        room = dialog.page[key].height() - scroll.viewport().height()
        assert _bar(dialog, key).maximum() == max(room, 0), key
        assert (_bar(dialog, key).maximum() > 0) is (key in SCROLLING), key
        assert scroll.overlayBar.isVisible() is (key in SCROLLING), key
        assert scroll.horizontalScrollBar().maximum() == 0, key
    assert set(SCROLLING) | set(FITTING) == set(TAB_KEYS)


def test_switching_tabs_keeps_the_window_size(opened: Opener) -> None:
    """탭을 넘겨도 창 크기가 그대로여야 한다 — 최소 크기와 여는 크기에서.

    여는 크기 · 최소 크기, 다섯 탭 -> 창 크기 = 넘기기 전 크기
    """
    dialog = opened()
    for shrink in (False, True):
        if shrink:
            _shrink(dialog)
        before = dialog.size()
        seen = []
        for key in TAB_KEYS:
            _show(dialog, key)
            seen.append(dialog.size())
        assert seen == [before] * len(TAB_KEYS)


# ================================================================ 여는 높이


def _height_at(page: QWidget, width: int) -> int:
    """쪽이 그 폭에서 다 보이는 높이 — 높이가 폭을 따르는 쪽은 heightForWidth, 아니면 sizeHint."""
    if page.hasHeightForWidth():
        return page.heightForWidth(width)
    return page.sizeHint().height()


def test_window_opens_at_the_height_that_shows_every_page(opened: Opener) -> None:
    """창을 열면 가장 높은 쪽이 다 보이는 높이이고, 화면이 낮으면 화면 작업 영역 안이어야 한다.

    즐겨찾기 0개 -> 창 높이 = min(여백 + 탭 줄 + 가장 높은 쪽 + 버튼 줄 + 간격, 작업 영역 높이 - 제목 표시줄),
    쪽 높이는 창 폭에서 잰 값(줄 바꿈 미리 보기가 있는 쪽은 heightForWidth, #648)
    """
    dialog = opened()
    tallest = max(_height_at(dialog.page[key], dialog.width()) for key in TAB_KEYS)
    chrome = OUTER * 2 + CONTROL * 2 + dialog.settingLayout.spacing() * 2
    room = dialog.screen().availableGeometry().height()
    if chrome + tallest < room - 80:  # 작업 표시줄 · 제목 표시줄 몫(px) — 넉넉한 값
        assert dialog.height() == chrome + tallest
        for key in TAB_KEYS:
            _show(dialog, key)
            assert _bar(dialog, key).maximum() == 0, key


def test_window_height_is_capped_by_the_screen_room(
    opened: Opener, monkeypatch: pytest.MonkeyPatch
) -> None:
    """화면 작업 영역이 가장 높은 쪽보다 낮으면 창이 작업 영역 높이를 넘지 않아야 한다.

    작업 영역 높이 360 주입 -> 창 높이 ≤ 360, ≥ 최소 높이, 저장 · 취소가 창 안, 다운로드 스크롤 범위 > 0
    """
    room = 360  # 창 최소 높이(244)보다 크고 다운로드 쪽보다 작은 값(px)
    monkeypatch.setattr(SettingDialog, "_availableHeight", lambda self: room)
    dialog = opened()
    _show(dialog, "download")
    assert dialog.minimumHeight() <= dialog.height() <= room
    assert _bar(dialog, "download").maximum() > 0
    rect = QRect(dialog.saveButton.mapTo(dialog, QPoint(0, 0)), dialog.saveButton.size())
    assert dialog.rect().contains(rect)


# ================================================================ 초점 따라 굴리기


def _expected_visible(dialog: SettingDialog, widget: QWidget) -> QWidget:
    """초점 위젯에서 보여야 하는 부분 — 즐겨찾기 목록은 고른 줄(빈 목록이면 안내 글), 그 밖은 위젯 전체."""
    if widget is dialog.favoriteList:
        chosen = dialog.favoriteList.selected()
        return dialog.favoriteList.emptyLabel if chosen < 0 else dialog.favoriteList.row(chosen)
    return widget


@pytest.mark.parametrize("favorites", [[], FAVORITES], ids=["none", "ten"])
@pytest.mark.parametrize("backward", [False, True], ids=["tab", "backtab"])
def test_tab_keeps_the_focused_control_in_view(
    opened: Opener, favorites: list[dict], backward: bool
) -> None:
    """줄인 창에서 Tab · Shift+Tab으로 초점을 옮기면 초점 컨트롤이 뷰포트 안에 다 보여야 한다.

    다운로드 탭, 최소 크기, 즐겨찾기 0 · 10개, 실제 Tab 키 한 바퀴 -> 쪽 안 컨트롤마다 뷰포트 안(목록은 고른 줄)
    """
    dialog = opened(favorites=favorites)
    _shrink(dialog)
    _show(dialog, "download")
    page = dialog.page["download"]
    key = Qt.Key.Key_Backtab if backward else Qt.Key.Key_Tab
    modifier = Qt.KeyboardModifier.ShiftModifier if backward else Qt.KeyboardModifier.NoModifier
    dialog.cancelButton.setFocus()
    start = QApplication.focusWidget()
    visited: list[QWidget] = []
    with tab_reaches_all_controls():
        for _ in range(TAB_PRESSES):
            QTest.keyClick(QApplication.focusWidget() or dialog, key, modifier)
            _pump()
            focused = QApplication.focusWidget()
            assert focused is not None
            if focused is start:
                break
            if page.isAncestorOf(focused):
                visited.append(focused)
                part = _expected_visible(dialog, focused)
                assert part.isVisible(), focused.objectName()
                assert _fully_shown(dialog, "download", part), focused.objectName()
    assert dialog.favoriteList in visited and dialog.defaultResolution in visited, "전제 — 한 바퀴"
    assert dialog.nameTemplate in visited, "전제 — 한 바퀴"


def test_switch_key_into_a_scrolled_page_shows_the_first_control(opened: Opener) -> None:
    """칸에 초점을 두고 Ctrl+Tab으로 넘긴 쪽의 첫 컨트롤이 스크롤이 내려가 있어도 보여야 한다.

    최소 크기, 다운로드 쪽을 맨 아래로 굴림 → 일반 탭 칸 초점에서 다음 탭 -> 첫 컨트롤이 뷰포트 안
    """
    dialog = opened()
    _shrink(dialog)
    _show(dialog, "download")
    _bar(dialog, "download").setValue(_bar(dialog, "download").maximum())
    _show(dialog, "general")
    dialog.language.setFocus()
    _pump()
    with tab_reaches_all_controls():
        dialog.nextTabShortcut.activated.emit()
        _pump()
    focused = QApplication.focusWidget()
    assert focused is dialog.downloadPathBrowse, "전제 — 첫 컨트롤"
    assert _fully_shown(dialog, "download", focused)


def test_mouse_focus_does_not_scroll(opened: Opener) -> None:
    """마우스로 받은 초점은 반쯤 가려진 컨트롤이어도 스크롤 자리를 옮기지 않아야 한다.

    일반 탭, 최소 크기, 다운로드 후 동작 칸 가운데가 뷰포트 아래끝에 걸리게 굴림, 마우스 까닭 초점 -> 스크롤 값 그대로
    """
    dialog = opened()
    _shrink(dialog)
    _show(dialog, "general")
    combo = dialog.afterDownload
    viewport = dialog.pageScroll["general"].viewport()
    _bar(dialog, "general").setValue(
        _in_viewport(dialog, "general", combo).center().y() - viewport.height()
    )
    before = _bar(dialog, "general").value()
    assert before > 0 and not _fully_shown(dialog, "general", combo), "전제 — 걸쳤다"
    combo.setFocus(Qt.FocusReason.MouseFocusReason)
    _pump()
    assert combo.hasFocus(), "전제 — 초점"
    assert _bar(dialog, "general").value() == before


def test_arrow_keys_in_the_favorite_list_keep_the_chosen_row_in_view(opened: Opener) -> None:
    """줄인 창에서 즐겨찾기 목록을 화살표로 옮기면 고른 줄이 뷰포트 안에 보여야 한다.

    즐겨찾기 10개, 최소 크기, 목록 초점, 아래 화살표 9번 → 위 화살표 9번 -> 매번 고른 줄이 뷰포트 안
    """
    dialog = opened(favorites=FAVORITES)
    _shrink(dialog)
    _show(dialog, "download")
    dialog.favoriteList.setFocus(Qt.FocusReason.TabFocusReason)
    _pump()
    for key, want in ((Qt.Key.Key_Down, range(1, 10)), (Qt.Key.Key_Up, range(8, -1, -1))):
        for index in want:
            QTest.keyClick(dialog.favoriteList, key)
            _pump()
            assert dialog.favoriteList.selected() == index
            assert _fully_shown(dialog, "download", dialog.favoriteList.row(index)), index


# ================================================================ 휠


def test_wheel_scrolls_the_page(opened: Opener) -> None:
    """줄인 창의 쪽 빈 곳 위 휠이 쪽을 굴려야 한다 — 끝에서 멈추고 탭 줄 · 버튼은 그대로다.

    다운로드 탭, 최소 크기, 옵션명 위에서 휠 아래 -> 값 0 → 양수, 저장 버튼 자리 그대로. 휠 위 -> 0
    """
    dialog = opened()
    _shrink(dialog)
    _show(dialog, "download")
    save = dialog.saveButton.mapTo(dialog, QPoint(0, 0))
    _wheel(dialog, dialog.downloadPathLabel, -1)
    assert _bar(dialog, "download").value() > 0
    assert dialog.saveButton.mapTo(dialog, QPoint(0, 0)) == save
    for _ in range(10):
        _wheel(dialog, dialog.pageScroll["download"].viewport(), 1)
    assert _bar(dialog, "download").value() == 0


def test_wheel_over_an_unfocused_choice_field_scrolls_and_keeps_its_value(opened: Opener) -> None:
    """초점 없는 선택 칸 위 휠은 쪽을 굴리고 값은 그대로여야 한다. 초점이 있으면 값만 바꾼다.

    일반 탭, 최소 크기, 언어 칸 위 휠 아래 -> 값 그대로 · 스크롤 양수. 초점을 주고 휠 -> 스크롤 그대로 · 값 바뀜
    """
    dialog = opened()
    _shrink(dialog)
    _show(dialog, "general")
    dialog.language.setCurrentIndex(0)
    _wheel(dialog, dialog.language, -1)
    assert dialog.language.currentIndex() == 0
    assert _bar(dialog, "general").value() > 0
    _bar(dialog, "general").setValue(0)
    dialog.language.setFocus()
    _pump()
    _wheel(dialog, dialog.language, -1)
    assert dialog.language.currentIndex() == 1
    assert _bar(dialog, "general").value() == 0


# ================================================================ 띠 · 스크롤바 자리 · 빈 곳


def _page_controls(page: QWidget) -> list[QWidget]:
    return [
        w
        for kind in (QComboBox, QCheckBox, QPushButton)
        for w in page.findChildren(kind)
        if w.isVisible()
    ]


@pytest.mark.parametrize("code", CODES)
def test_controls_end_before_the_scrollbar_zone(opened: Opener, code: str) -> None:
    """칸 열 오른쪽 끝 컨트롤이 스크롤바 자리 바로 앞에서 끝나야 한다 — 띠는 그 아래로 창 끝까지 간다.

    ko · en, 최소 크기, 다섯 탭 -> 스크롤바 자리 = 뷰포트 오른쪽 12px, 컨트롤 오른쪽 끝 = 뷰포트 폭 - 12,
    띠 좌우 = 0 ~ 뷰포트 폭 = 창 폭
    """
    dialog = opened(code)
    _shrink(dialog)
    for key in TAB_KEYS:
        _show(dialog, key)
        scroll = dialog.pageScroll[key]
        width = scroll.viewport().width()
        assert width == dialog.width(), key
        zone = scroll.overlayBar.geometry()
        assert (zone.left(), zone.right() + 1) == (width - OUTER, width), key
        ends = [_in_viewport(dialog, key, w).right() + 1 for w in _page_controls(dialog.page[key])]
        assert ends and max(ends) <= width - OUTER, key
        bands = dialog.page[key].findChildren(QFrame, "settingsBand")
        assert bands and {
            (_in_viewport(dialog, key, b).left(), _in_viewport(dialog, key, b).right() + 1)
            for b in bands
        } == {(0, width)}, key


def test_band_reaches_the_window_edge_under_the_scrollbar(opened: Opener, qtbot: QtBot) -> None:
    """스크롤바가 흐려져 있으면 띠 면이 창 오른쪽 끝 열까지 칠해져야 한다 — 빈 바탕이 남지 않는다.

    일반 탭, 최소 크기, 오른쪽 끝 열의 띠 가운데 줄 pixel -> cardBg, 오버레이 불투명도 0
    """
    dialog = opened()
    _shrink(dialog)
    _show(dialog, "general")
    scroll = dialog.pageScroll["general"]
    QTest.mouseMove(dialog.windowHandle(), QPoint(3, 3))
    _pump()
    qtbot.waitUntil(lambda: scroll.overlayBar.opacity() == 0.0, timeout=ACTIVE_WAIT_MS)
    bands = dialog.page["general"].findChildren(QFrame, "settingsBand")
    band = min(bands, key=lambda b: b.mapTo(dialog, QPoint(0, 0)).y())
    y = band.mapTo(dialog, QPoint(0, band.height() // 2)).y()
    image = dialog.grab().toImage()
    ratio = image.devicePixelRatio()
    want = QColor(theme.current_tokens()["cardBg"]).name()
    for x in (0, dialog.width() - OUTER, dialog.width() - 1):
        assert image.pixelColor(int(x * ratio), int(y * ratio)).name() == want, x


def test_pressing_a_blank_spot_in_a_scrolled_page_clears_the_focus(opened: Opener) -> None:
    """스크롤한 쪽의 빈 곳을 누르면 창의 초점 위젯이 없어야 한다 — 스크롤 영역이 초점을 받지 않는다.

    다운로드 탭, 최소 크기, 휠 아래, 목록 초점 → 띠 왼쪽 여백 누름 -> focusWidget() None
    """
    dialog = opened(favorites=FAVORITES)
    _shrink(dialog)
    _show(dialog, "download")
    dialog.favoriteList.setFocus()
    _wheel(dialog, dialog.pageScroll["download"].viewport(), -1)
    assert dialog.favoriteList.hasFocus() and _bar(dialog, "download").value() > 0, "전제"
    top = dialog.pageScroll["download"].mapTo(dialog, QPoint(0, 0)).y()
    spot = QPoint(OUTER // 2, top + dialog.pageScroll["download"].height() // 2)
    QTest.mouseClick(
        dialog.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot
    )
    _pump()
    assert dialog.focusWidget() is None
