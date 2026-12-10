"""선택 칸(`ChoiceCombo`) 강조 테두리 · 설정 창 빈 곳 누름 — 설정 창 · 카드 편집 창 (#673).

실제 전역 QSS · 앱 스타일로 창을 띄우고 칸 왼쪽 변을 pixel로 잰다. 마우스는 창 · 메뉴의 `QWindow`에 합성 이벤트로,
키보드 초점은 실제 Tab 키로 낸다. 기대색은 토큰이다.
"""

import gc
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import shiboken6
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

import app.system.settings as settings
import app.theme as theme
import CVDv2 as main_module
from app.views.dialog import DISPLAY_KEYS, TAB_KEYS, SettingDialog
from app.widgets.choice_combo import ChoiceCombo
from tests.app.gui.card_helpers import hold_style, tab_reaches_all_controls
from tests.app.gui.test_card_edit_dialog import _open as open_edit_dialog
from tests.app.gui.test_section_editor import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    _destroy_windows,
    _make_item,
    _no_network,
    basis,
    open_window,
)
from tests.support.settings_db import write_settings
from tests.app.gui.active_wait import activate_and_wait

# 모든 테스트가 대화상자를 활성으로 만든다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

SLACK = 24  # 색이 같다고 보는 한도 — 세 채널 차의 합
ACTIVE_WAIT_MS = 3000  # 창 활성 · 초점을 기다리는 한도(ms)
TAB_PRESSES = 40  # 목표에 닿을 때까지 누르는 Tab 한도
OUTER = 12  # 창 바깥 여백(px)


def _pump() -> None:
    for _ in range(3):
        QApplication.processEvents()


def _apply(qapp: QApplication, name: str) -> None:
    theme.set_color_scheme(name)
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))


@pytest.fixture(autouse=True, params=["dark", "light"])
def scheme(qapp: QApplication, request: pytest.FixtureRequest) -> Iterator[str]:
    """앱 스타일 · 실제 QSS를 그 테마로 건다. 끝에 다크 · 빈 QSS로 되돌린다."""
    _apply(qapp, request.param)
    yield request.param
    qapp.setStyleSheet("")
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


def _ready(qtbot: QtBot, dialog: QWidget) -> None:
    """창을 활성으로 만들고 포인터를 왼쪽 위 귀퉁이에 둔다(합성 이동)."""
    qtbot.waitExposed(dialog)
    activate_and_wait(qtbot, dialog, ACTIVE_WAIT_MS)
    _park(dialog)


def _park(dialog: QWidget) -> None:
    QTest.mouseMove(dialog.windowHandle(), QPoint(3, 3))
    QTest.mouseMove(dialog.windowHandle(), QPoint(1, 1))
    _pump()


@pytest.fixture
def setting(qtbot: QtBot) -> SettingDialog:
    """설정 창(일반 탭) — 보이고 활성이다."""
    write_settings(settings.default_settings())
    dialog = SettingDialog()
    qtbot.addWidget(dialog, before_close_func=lambda widget: widget.hide())
    dialog.show()
    _ready(qtbot, dialog)
    return dialog


@pytest.fixture(params=["setting", "edit"])
def field(
    request: pytest.FixtureRequest, qtbot: QtBot, tmp_path: Path
) -> Iterator[tuple[QWidget, ChoiceCombo]]:
    """설정 창(언어) · 카드 편집 창(해상도)의 선택 칸 — 창은 보이고 활성이다.

    편집 창 쪽은 부모인 메인 창 `win`을 테스트가 끝날 때까지 붙잡는다. 지역 변수로만 두고 돌려주면 `win`에는
    순환 참조만 남아, 본문 중에 도는 순환 GC가 `win`을 거둘 때 편집 창 · 선택 칸도 함께 파괴된다(#788).
    정리는 `_destroy_windows`가 한다.
    """
    if request.param == "setting":
        dialog: QWidget = request.getfixturevalue("setting")
        yield dialog, dialog.language
        return
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    edit = open_edit_dialog(win, item)
    _apply(QApplication.instance(), request.getfixturevalue("scheme"))
    _ready(qtbot, edit)
    yield edit, edit.resolutionCombo


def _edge_token(widget: QWidget, names: tuple[str, ...]) -> str:
    """칸 왼쪽 변 가운데 pixel에 맞는 토큰 이름 — `names` 가운데 하나, 없으면 pixel 색."""
    dialog = widget.window()
    _pump()
    image = dialog.grab().toImage()
    ratio = image.devicePixelRatio()
    at = widget.mapTo(dialog, QPoint(0, widget.height() // 2))
    seen = image.pixelColor(int(at.x() * ratio), int(at.y() * ratio))
    for name in names:
        want = QColor(theme.current_tokens()[name])
        if (
            abs(seen.red() - want.red())
            + abs(seen.green() - want.green())
            + abs(seen.blue() - want.blue())
        ) <= SLACK:
            return name
    return seen.name()


EDGES = ("accent", "fieldEdge", "fieldEdgeHover")


def _edge(widget: QWidget) -> str:
    return _edge_token(widget, EDGES)


def _leave(qtbot: QtBot, dialog: QWidget, combo: ChoiceCombo) -> None:
    """메뉴가 닫힌 뒤 포인터를 칸 위 → 귀퉁이로 옮긴다 — 창이 활성이고 칸에 초점이 있고 호버가 아니다.

    칸을 한 번 거쳐야 Qt가 나감을 보낸다(메뉴가 열린 동안 마지막으로 받은 위젯이 메뉴다). 키를 메뉴의 `QWindow`에 보내면
    offscreen에서 창 활성이 메뉴에 남으므로 다시 활성으로 만든다.
    """
    activate_and_wait(qtbot, dialog, ACTIVE_WAIT_MS)
    middle = combo.mapTo(dialog, combo.rect().center())
    for step in (0, 3):  # 누른 자리와 같은 자리로 가는 이동은 무시될 수 있다 — 두 점을 지난다
        QTest.mouseMove(dialog.windowHandle(), middle + QPoint(step, 0))
    _park(dialog)
    qtbot.waitUntil(combo.hasFocus, timeout=ACTIVE_WAIT_MS)
    assert not combo.underMouse(), "전제: 호버가 아니다"


def _click_window(dialog: QWidget, spot: QPoint, button: Qt.MouseButton) -> None:
    QTest.mouseClick(dialog.windowHandle(), button, Qt.KeyboardModifier(0), spot)
    _pump()


def _click(dialog: QWidget, widget: QWidget) -> None:
    _click_window(dialog, widget.mapTo(dialog, widget.rect().center()), Qt.MouseButton.LeftButton)


def _open_by_mouse(qtbot: QtBot, dialog: QWidget, combo: ChoiceCombo) -> None:
    """칸을 마우스로 눌러 메뉴를 연다."""
    _click(dialog, combo)
    qtbot.waitUntil(combo.menuWidget.isVisible, timeout=ACTIVE_WAIT_MS)
    _pump()


def _pick_by_mouse(qtbot: QtBot, combo: ChoiceCombo, row: int) -> None:
    """열린 메뉴에서 그 줄로 포인터를 옮겨 누른다."""
    menu = combo.menuWidget
    action = next(a for a in menu.choices() if a.data() == row)
    window = menu.windowHandle()
    at = menu.actionGeometry(action).center()
    QTest.mouseMove(window, QPoint(2, 2))
    QTest.mouseMove(window, at)
    _pump()
    QTest.mousePress(window, Qt.MouseButton.LeftButton, pos=at)
    _pump()
    QTest.mouseRelease(window, Qt.MouseButton.LeftButton, pos=at)
    qtbot.waitUntil(lambda: not menu.isVisible(), timeout=ACTIVE_WAIT_MS)
    _pump()
    assert combo.currentIndex() == row, "전제: 누른 줄이 골라졌다"


def _other_row(combo: ChoiceCombo) -> int:
    """지금 고른 줄이 아닌 줄."""
    assert combo.count() > 1, "전제: 줄이 둘 이상"
    return 1 if combo.currentIndex() == 0 else 0


def _tab_to(qtbot: QtBot, dialog: QWidget, target: QWidget) -> None:
    """실제 Tab 키로 `target`에 초점을 옮긴다."""
    with tab_reaches_all_controls():
        for _ in range(TAB_PRESSES):
            if target.hasFocus():
                break
            QTest.keyClick(QApplication.focusWidget() or dialog, Qt.Key.Key_Tab)
            _pump()
    qtbot.waitUntil(target.hasFocus, timeout=ACTIVE_WAIT_MS)
    _pump()


# ---- 픽스처 ----


def test_field_survives_cyclic_gc(field: tuple[QWidget, ChoiceCombo]) -> None:
    """`field`가 돌려준 창 · 선택 칸은 본문 앞에서 순환 GC가 돌아도 C++ 객체가 살아 있어야 한다.

    설정 창 · 편집 창, 다크 · 라이트, 본문 첫 줄 `gc.collect()` -> 창 · 칸 모두 `shiboken6.isValid` 참 (#788)
    """
    dialog, combo = field
    gc.collect()
    assert shiboken6.isValid(dialog), "창이 파괴됐다"
    assert shiboken6.isValid(combo), "선택 칸이 파괴됐다"


# ---- 선택 칸 강조 테두리 ----


def test_mouse_pick_leaves_the_plain_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """선택 칸을 마우스로 열고 마우스로 고르면 초점이 있어도 테두리가 fieldEdge여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, 칸 누름 → 다른 메뉴 줄 누름 → 포인터를 귀퉁이로 -> 왼쪽 변 = fieldEdge
    """
    dialog, combo = field
    _open_by_mouse(qtbot, dialog, combo)
    _pick_by_mouse(qtbot, combo, _other_row(combo))
    _leave(qtbot, dialog, combo)
    assert combo.hasFocus(), "전제: 칸에 초점이 있다"
    assert _edge(combo) == "fieldEdge"


def test_mouse_open_then_escape_leaves_the_plain_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """선택 칸을 마우스로 열고 Esc로 닫으면 테두리가 fieldEdge여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, 칸 누름 → Esc → 포인터를 귀퉁이로 -> 왼쪽 변 = fieldEdge
    """
    dialog, combo = field
    _open_by_mouse(qtbot, dialog, combo)
    QTest.keyClick(combo.menuWidget.windowHandle(), Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not combo.menuWidget.isVisible(), timeout=ACTIVE_WAIT_MS)
    _leave(qtbot, dialog, combo)
    assert combo.hasFocus(), "전제: 칸에 초점이 있다"
    assert _edge(combo) == "fieldEdge"


def test_menu_open_by_mouse_draws_the_accent_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """선택 칸을 마우스로 연 동안에는 테두리가 accent여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, 칸 누름(메뉴 보임) -> 왼쪽 변 = accent
    """
    dialog, combo = field
    _open_by_mouse(qtbot, dialog, combo)
    seen = _edge(combo)
    combo.hidePopup()
    _pump()
    assert seen == "accent"


def test_tab_focus_draws_the_accent_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """Tab 키로 선택 칸에 초점이 오면 테두리가 accent여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, 실제 Tab 키 -> 왼쪽 변 = accent
    """
    dialog, combo = field
    _tab_to(qtbot, dialog, combo)
    assert _edge(combo) == "accent"


def test_keyboard_pick_keeps_the_accent_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """Tab으로 온 선택 칸을 Space로 열고 Enter로 고르면 테두리가 accent로 남아야 한다.

    설정 창 · 편집 창, 다크 · 라이트, Tab → Space → Enter -> 왼쪽 변 = accent
    """
    dialog, combo = field
    _tab_to(qtbot, dialog, combo)
    QTest.keyClick(combo, Qt.Key.Key_Space)
    qtbot.waitUntil(combo.menuWidget.isVisible, timeout=ACTIVE_WAIT_MS)
    QTest.keyClick(combo.menuWidget.windowHandle(), Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: not combo.menuWidget.isVisible(), timeout=ACTIVE_WAIT_MS)
    _leave(qtbot, dialog, combo)
    assert combo.hasFocus(), "전제: 칸에 초점이 있다"
    assert _edge(combo) == "accent"


@pytest.mark.parametrize("opener", ["mouse", "key"])
def test_mouse_pick_after_tab_focus_drops_the_accent_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo], opener: str
) -> None:
    """Tab으로 온 선택 칸도 마우스로 고른 뒤에는 테두리가 fieldEdge여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, Tab → 마우스 누름 · Space로 열기 → 다른 메뉴 줄 누름 → 포인터를 귀퉁이로
    -> 왼쪽 변 = fieldEdge
    """
    dialog, combo = field
    _tab_to(qtbot, dialog, combo)
    assert _edge(combo) == "accent", "전제: Tab 초점"
    if opener == "mouse":
        _open_by_mouse(qtbot, dialog, combo)
    else:
        QTest.keyClick(combo, Qt.Key.Key_Space)
        qtbot.waitUntil(combo.menuWidget.isVisible, timeout=ACTIVE_WAIT_MS)
        _pump()
    _pick_by_mouse(qtbot, combo, _other_row(combo))
    _leave(qtbot, dialog, combo)
    assert combo.hasFocus(), "전제: 칸에 초점이 있다"
    assert _edge(combo) == "fieldEdge"


def test_mouse_press_after_tab_focus_drops_the_accent_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """Tab으로 온 선택 칸을 마우스로 눌러 연 뒤 Esc로 닫으면 테두리가 fieldEdge여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, Tab → 칸 누름 → Esc → 포인터를 귀퉁이로 -> 왼쪽 변 = fieldEdge
    """
    dialog, combo = field
    _tab_to(qtbot, dialog, combo)
    _open_by_mouse(qtbot, dialog, combo)
    QTest.keyClick(combo.menuWidget.windowHandle(), Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not combo.menuWidget.isVisible(), timeout=ACTIVE_WAIT_MS)
    _leave(qtbot, dialog, combo)
    assert _edge(combo) == "fieldEdge"


def test_holding_the_press_and_escaping_after_tab_focus_drops_the_accent_border(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """Tab으로 온 선택 칸을 누른 채 Esc로 메뉴를 닫고 놓아도 테두리가 fieldEdge여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, Tab → 칸 누름(놓지 않음) → Esc → 놓음 → 포인터를 귀퉁이로 -> 왼쪽 변 = fieldEdge
    """
    dialog, combo = field
    _tab_to(qtbot, dialog, combo)
    window, at = dialog.windowHandle(), combo.mapTo(dialog, combo.rect().center())
    QTest.mousePress(window, Qt.MouseButton.LeftButton, pos=at)
    qtbot.waitUntil(combo.menuWidget.isVisible, timeout=ACTIVE_WAIT_MS)
    QTest.keyClick(combo.menuWidget.windowHandle(), Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not combo.menuWidget.isVisible(), timeout=ACTIVE_WAIT_MS)
    QTest.mouseRelease(window, Qt.MouseButton.LeftButton, pos=at)
    _leave(qtbot, dialog, combo)
    assert _edge(combo) == "fieldEdge"


def test_mouse_focused_choice_field_still_hovers(
    qtbot: QtBot, field: tuple[QWidget, ChoiceCombo]
) -> None:
    """마우스로 고른 선택 칸에 포인터가 오면 테두리가 fieldEdgeHover여야 한다.

    설정 창 · 편집 창, 다크 · 라이트, 칸 누름 → 다른 줄 누름 → 귀퉁이 → 칸 가운데로 합성 이동 -> fieldEdgeHover
    """
    dialog, combo = field
    _open_by_mouse(qtbot, dialog, combo)
    _pick_by_mouse(qtbot, combo, _other_row(combo))
    _leave(qtbot, dialog, combo)
    QTest.mouseMove(dialog.windowHandle(), combo.mapTo(dialog, combo.rect().center()))
    _pump()
    assert combo.hasFocus() and combo.underMouse(), "전제: 초점 · 호버"
    assert _edge(combo) == "fieldEdgeHover"


@pytest.mark.parametrize(("tab", "name"), [("account", "nidaut"), ("download", "favoriteList")])
def test_mouse_focus_still_draws_the_accent_border_on_fields(
    setting: SettingDialog, tab: str, name: str
) -> None:
    """입력 칸 · 즐겨찾기 목록은 마우스로 누른 초점에도 테두리가 accent여야 한다.

    설정 창, 다크 · 라이트, 계정 입력 칸 · 다운로드 즐겨찾기 목록 누름 -> 왼쪽 변 = accent
    """
    setting.showTab(TAB_KEYS.index(tab))
    _pump()
    widget = getattr(setting, name)
    _click(setting, widget)
    _park(setting)
    assert widget.isVisible() and widget.hasFocus(), "전제: 보이고 초점이 있다"
    assert _edge(widget) == "accent"


# ---- 설정 창 빈 곳 누름 ----


def _band_gap(dialog: SettingDialog, tab: str) -> QPoint:
    """띠의 빈 곳 — 첫 띠 왼쪽 끝 여백 안 가운데(창 좌표)."""
    band = next(w for w in dialog.page[tab].findChildren(QWidget, "settingsBand") if w.isVisible())
    return band.mapTo(dialog, QPoint(OUTER // 2, band.height() // 2))


def _ground(dialog: SettingDialog, tab: str) -> QPoint:
    """창 바탕 — 마지막 띠와 버튼 상자 사이(창 좌표)."""
    bands = [w for w in dialog.page[tab].findChildren(QWidget, "settingsBand") if w.isVisible()]
    bottom = max(b.mapTo(dialog, QPoint(0, b.height())).y() for b in bands)
    top = dialog.dialogButtonBox.mapTo(dialog, QPoint(0, 0)).y()
    assert bottom < top, "전제: 띠 아래가 비었다"
    return QPoint(dialog.width() // 2, (bottom + top) // 2)


def _tab_line(dialog: SettingDialog, tab: str) -> QPoint:
    """탭 줄 왼쪽 여백(창 좌표)."""
    bar = dialog.tabBar
    return bar.mapTo(dialog, QPoint(OUTER // 2, bar.height() // 2))


def _header(dialog: SettingDialog, tab: str) -> QPoint:
    """첫 묶음 머리글의 글자 오른쪽(창 좌표)."""
    head = next(
        w for w in dialog.page[tab].findChildren(QLabel, "settingsGroupHeader") if w.isVisible()
    )
    return head.mapTo(dialog, QPoint(head.width() - 2, head.height() // 2))


def _focus_by_mouse(setting: SettingDialog, tab: str, widget: QWidget) -> None:
    setting.showTab(TAB_KEYS.index(tab))
    _pump()
    _click(setting, widget)
    assert widget.hasFocus(), "전제: 누른 컨트롤에 초점"


@pytest.mark.parametrize("blank", [_band_gap, _ground, _tab_line], ids=["band", "ground", "tabs"])
def test_pressing_a_blank_spot_clears_the_field_focus(
    setting: SettingDialog, blank: Callable[[SettingDialog, str], QPoint]
) -> None:
    """입력 칸에 초점이 있을 때 창 바탕 · 띠의 빈 곳을 누르면 창의 초점 위젯이 없어야 한다.

    설정 창 계정 탭, 다크 · 라이트, 입력 칸 누름 → 띠 왼쪽 여백 · 띠 아래 바탕 · 탭 줄 왼쪽 여백 누름
    -> focusWidget() None, 왼쪽 변 = fieldEdge
    """
    _focus_by_mouse(setting, "account", setting.nidaut)
    _click_window(setting, blank(setting, "account"), Qt.MouseButton.LeftButton)
    assert setting.focusWidget() is None
    assert _edge(setting.nidaut) == "fieldEdge"


def test_pressing_a_header_clears_the_choice_field_focus(
    qtbot: QtBot, setting: SettingDialog
) -> None:
    """Tab으로 선택 칸에 초점이 있을 때 묶음 머리글 줄의 빈 곳을 누르면 창의 초점 위젯이 없어야 한다.

    설정 창 일반 탭, 다크 · 라이트, Tab으로 언어 칸 → 머리글 오른쪽 끝 누름 -> focusWidget() None, 왼쪽 변 = fieldEdge
    """
    _tab_to(qtbot, setting, setting.language)
    _click_window(setting, _header(setting, "general"), Qt.MouseButton.LeftButton)
    assert setting.focusWidget() is None
    assert _edge(setting.language) == "fieldEdge"


def test_tab_after_clearing_starts_at_the_first_control(
    qtbot: QtBot, setting: SettingDialog
) -> None:
    """빈 곳을 눌러 초점을 비운 뒤 Tab을 누르면 고른 탭 칩에 초점이 와야 한다.

    설정 창 일반 탭, 다크 · 라이트, 빈 곳 누름 → 실제 Tab 키 -> 초점 = 일반 탭 칩
    """
    _click_window(setting, _ground(setting, "general"), Qt.MouseButton.LeftButton)
    assert setting.focusWidget() is None, "전제: 초점이 비었다"
    with tab_reaches_all_controls():
        QTest.keyClick(setting, Qt.Key.Key_Tab)
    qtbot.waitUntil(setting.tabs["general"].hasFocus, timeout=ACTIVE_WAIT_MS)


def test_pressing_a_control_in_a_band_focuses_it(setting: SettingDialog) -> None:
    """띠 안 다른 입력 칸을 누르면 그 칸에 초점이 와야 한다.

    설정 창 계정 탭, 다크 · 라이트, 첫 입력 칸 누름 → 둘째 입력 칸 누름 -> focusWidget() = 둘째 입력 칸
    """
    _focus_by_mouse(setting, "account", setting.nidaut)
    _click(setting, setting.nidses)
    assert setting.focusWidget() is setting.nidses


def test_pressing_a_check_option_name_focuses_the_check(setting: SettingDialog) -> None:
    """화면 탭 옵션명을 누르면 체크박스에 초점이 와야 한다.

    설정 창 화면 탭, 다크 · 라이트, 둘째 행 옵션명 누름 -> focusWidget() = 둘째 체크박스
    """
    setting.showTab(TAB_KEYS.index("display"))
    _pump()
    key = DISPLAY_KEYS[1]
    _click(setting, setting.displayRows[key].label)
    assert setting.focusWidget() is setting.displayChecks[key]


@pytest.mark.parametrize("target", ["save", "check", "checkText"])
def test_pressing_a_disabled_control_keeps_the_focus(setting: SettingDialog, target: str) -> None:
    """꺼진 저장 버튼 · 체크박스 · 그 옵션명을 누르면 초점이 그대로여야 한다.

    설정 창 화면 탭, 다크 · 라이트, 첫 체크박스에 초점 · 둘째 체크박스 꺼짐 · 저장 꺼짐, 꺼진 컨트롤 누름
    -> focusWidget() = 첫 체크박스
    """
    setting.showTab(TAB_KEYS.index("display"))
    first, second = (setting.displayChecks[key] for key in DISPLAY_KEYS[:2])
    second.setEnabled(False)
    first.setFocus(Qt.FocusReason.OtherFocusReason)
    _pump()
    widget = {
        "save": setting.saveButton,
        "check": second,
        "checkText": setting.displayRows[DISPLAY_KEYS[1]].label,
    }[target]
    assert not widget.isEnabled() and first.hasFocus(), (
        "전제: 누를 컨트롤은 꺼짐 · 초점은 첫 체크박스"
    )
    _click(setting, widget)
    assert setting.focusWidget() is first


def test_right_press_on_a_blank_spot_keeps_the_focus(setting: SettingDialog) -> None:
    """오른쪽 버튼으로 빈 곳을 누르면 초점이 그대로여야 한다.

    설정 창 계정 탭, 다크 · 라이트, 입력 칸 누름 → 띠 아래 바탕 오른쪽 누름 -> focusWidget() = 그 입력 칸
    """
    _focus_by_mouse(setting, "account", setting.nidaut)
    _click_window(setting, _ground(setting, "account"), Qt.MouseButton.RightButton)
    assert setting.focusWidget() is setting.nidaut
