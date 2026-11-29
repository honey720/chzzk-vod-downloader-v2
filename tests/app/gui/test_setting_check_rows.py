"""설정 창 체크박스 행 — 옵션명 라벨 열 · 칸 열 상자 · 행 띠 · 앱 스타일 상자 (#673).

실제 전역 QSS · 앱 스타일로 설정 창을 띄우고 화면 탭 체크박스 행을 화소로 잰다. 상자 자리는 제품 계산 함수를 부르지
않고 격자 `cellRect`와 그림의 화소로 찾는다. 마우스는 창의 `QWindow`에 합성 이벤트로, 키보드 초점은 실제 Tab 키로 낸다.
"""

from collections.abc import Callable, Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QPoint, QRect, Qt, QTranslator
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QWidget

import app.system.settings as settings
import app.theme as theme
import CVDv2 as main_module
from app.views.dialog import DISPLAY_KEYS, SettingDialog
from tests.app.gui.card_helpers import hold_style, tab_reaches_all_controls
from tests.support.settings_db import write_settings

# 모든 테스트가 설정 창을 활성으로 만든다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

SLACK = 24  # 색이 같다고 보는 한도 — 세 채널 차의 합
ACTIVE_WAIT_MS = 3000  # 창 활성 · 초점을 기다리는 한도(ms) — X11 · xvfb는 활성이 비동기로 온다
TAB_PRESSES = 30  # 체크박스에 닿을 때까지 누르는 Tab 한도 — 설정 창 Tab 순서보다 넉넉하다
WIDE = 480  # 넓은 폭 — 창 최소폭에 더하는 값(px)
DISPLAY_TAB = 2  # 화면 탭 차례
FILL_DROP = (
    4  # 켬 상자의 채움을 읽는 자리 — 상자 세로 가운데에서 위로(px). ✓ 선에서 3px 넘게 떨어진다
)
#: 옵션명 — 언어마다(`translations/*.ts`의 SettingDialog 원문 · 번역)
OPTION_NAMES = {
    "ko_KR": ["완료 · 실패 카드 색조", "썸네일 줄이기", "부드러운 애니메이션"],
    "en_US": ["Tint finished and failed cards", "Smaller thumbnails", "Smooth animations"],
}


def _pump() -> None:
    for _ in range(3):
        QApplication.processEvents()


def _apply(qapp: QApplication, name: str) -> None:
    theme.set_color_scheme(name)
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))


@pytest.fixture(params=["dark", "light"])
def scheme(qapp: QApplication, request: pytest.FixtureRequest) -> Iterator[str]:
    """앱 스타일 · 실제 QSS를 그 테마로 건다. 끝에 다크 · 빈 QSS로 되돌린다."""
    _apply(qapp, request.param)
    yield request.param
    qapp.setStyleSheet("")
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


@pytest.fixture
def dark(qapp: QApplication) -> Iterator[str]:
    """앱 스타일 · 실제 QSS(다크). 끝에 빈 QSS로 되돌린다."""
    _apply(qapp, "dark")
    yield "dark"
    qapp.setStyleSheet("")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


@pytest.fixture
def language(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[str], None]]:
    """그 언어의 번역기를 거는 함수(`CVDv2.set_language`) — 끝나면 건 번역기를 전부 뗀다."""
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


@pytest.fixture
def opened(qtbot: QtBot) -> Callable[[int], SettingDialog]:
    """화면 탭을 연 설정 창을 만드는 함수 — 최소폭 + `extra`, 보이고 활성이다. 정리 때 닫기 전에 숨긴다."""

    def open_(extra: int = 0) -> SettingDialog:
        write_settings(settings.default_settings())
        dialog = SettingDialog()
        qtbot.addWidget(dialog, before_close_func=lambda widget: widget.hide())
        dialog.show()
        qtbot.waitExposed(dialog)
        dialog.showTab(DISPLAY_TAB)
        dialog.resize(dialog.minimumSizeHint().width() + extra, dialog.height())
        _pump()
        assert dialog.width() == dialog.minimumSizeHint().width() + extra, "전제: 요청한 폭"
        dialog.activateWindow()
        qtbot.waitUntil(dialog.isActiveWindow, timeout=ACTIVE_WAIT_MS)
        _park(dialog)
        return dialog

    return open_


def _park(window: QWidget) -> None:
    """포인터를 창 왼쪽 위 귀퉁이로 옮긴다(합성 이동 — 실제 커서는 그대로)."""
    handle = window.windowHandle()
    QTest.mouseMove(handle, QPoint(3, 3))
    QTest.mouseMove(handle, QPoint(1, 1))
    _pump()


def _checks(dialog: SettingDialog) -> list[QCheckBox]:
    return [dialog.findChild(QCheckBox, key) for key in DISPLAY_KEYS]


def _label(dialog: SettingDialog, row: int) -> QLabel:
    """화면 탭 격자 라벨 열의 그 행 위젯."""
    item = dialog.displayGridLayout.itemAtPosition(row, 0)
    labels = [
        w
        for w in dialog.page["display"].findChildren(QLabel)
        if w.isVisible() and w.geometry().intersects(dialog.displayGridLayout.cellRect(row, 0))
    ]
    assert item is not None and len(labels) == 1, f"행 {row}: 라벨 열 위젯이 하나가 아니다"
    return labels[0]


def _cell_left(dialog: SettingDialog, row: int) -> QPoint:
    """칸 열 그 행 칸의 왼쪽 끝 · 세로 가운데(창 좌표)."""
    cell = dialog.displayGridLayout.cellRect(row, 1)
    return dialog.page["display"].mapTo(dialog, QPoint(cell.left(), cell.center().y()))


def _pixel(image: QImage, x: int, y: int) -> QColor:
    ratio = image.devicePixelRatio()
    return image.pixelColor(int(x * ratio), int(y * ratio))


def _gap(colour: QColor, token: str) -> int:
    want = QColor(theme.current_tokens()[token])
    return (
        abs(colour.red() - want.red())
        + abs(colour.green() - want.green())
        + abs(colour.blue() - want.blue())
    )


def _box_left(dialog: SettingDialog, image: QImage, row: int) -> int:
    """그 행 세로 가운데 줄에서 라벨 오른쪽 끝 뒤 처음으로 창 바탕과 다른 화소의 x(창 좌표) — 상자 왼쪽 끝."""
    label = _label(dialog, row)
    start = label.mapTo(dialog, QPoint(label.width(), 0)).x()
    y = _cell_left(dialog, row).y()
    for x in range(start, dialog.width()):
        if _gap(_pixel(image, x, y), "windowBg") > SLACK:
            return x
    raise AssertionError(f"행 {row}: 상자를 찾지 못했다")


def _band_edge(dialog: SettingDialog, row: int) -> QPoint:
    """그 행 띠의 왼쪽 가장자리 · 세로 가운데(창 좌표) — 라벨 왼쪽 6px 바깥."""
    label = _label(dialog, row)
    return QPoint(label.mapTo(dialog, QPoint(0, 0)).x() - 6, _cell_left(dialog, row).y())


def _click(dialog: SettingDialog, widget: QWidget) -> None:
    """위젯 가운데를 창의 QWindow에 합성 누름 · 놓음으로 누른다."""
    spot = widget.mapTo(dialog, widget.rect().center())
    QTest.mouseClick(dialog.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier(0), spot)
    _pump()


def _tab_to(qtbot: QtBot, dialog: SettingDialog, target: QWidget) -> None:
    """실제 Tab 키로 `target`에 초점을 옮긴다 — 창에 WA_KeyboardFocusChange가 선다."""
    dialog.tabs["display"].setFocus(Qt.FocusReason.OtherFocusReason)
    qtbot.waitUntil(dialog.tabs["display"].hasFocus, timeout=ACTIVE_WAIT_MS)
    for _ in range(TAB_PRESSES):
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        _pump()
        if target.hasFocus():
            break
    qtbot.waitUntil(target.hasFocus, timeout=ACTIVE_WAIT_MS)
    _pump()
    assert dialog.testAttribute(Qt.WidgetAttribute.WA_KeyboardFocusChange), "전제: 키보드 초점 이동"


# ================================================================ 상자


def test_checked_box_is_filled_with_the_accent(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """켠 체크박스 상자 안쪽이 강조색이어야 한다.

    다크 · 라이트, 화면 탭 첫 행을 켬, 상자 가로 가운데 · 세로 가운데에서 위로 4px -> accent
    """
    dialog = opened(0)
    check = _checks(dialog)[0]
    check.setChecked(True)
    _pump()
    assert check.isVisible()
    image = dialog.grab().toImage()
    left = _box_left(dialog, image, 0)
    y = _cell_left(dialog, 0).y() - FILL_DROP
    side = theme.METRICS["selectCheckBox"]
    assert _gap(_pixel(image, left + side // 2, y), "accent") <= SLACK


def test_unchecked_box_border_stands_out_from_the_window(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """끈 체크박스 상자 테두리와 창 바탕의 대비가 3.0 이상이어야 한다.

    다크 · 라이트, 화면 탭 첫 행을 끔, 상자 왼쪽 끝 화소 ↔ windowBg -> 대비 ≥ 3.0
    """
    dialog = opened(0)
    check = _checks(dialog)[0]
    check.setChecked(False)
    _pump()
    assert check.isVisible()
    image = dialog.grab().toImage()
    left = _box_left(dialog, image, 0)
    edge = _pixel(image, left, _cell_left(dialog, 0).y())
    window = theme.current_tokens()["windowBg"]
    assert theme.contrast_ratio(edge.name(), window) >= 3.0, f"{edge.name()} ↔ {window}"


def test_disabled_row_label_is_drawn_in_the_disabled_text_colour(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """체크박스가 꺼지면 같은 행 옵션명 글자가 textDisabled여야 한다.

    다크 · 라이트, 화면 탭 둘째 행 체크박스 setEnabled(False)
    -> 라벨 꺼짐 · 라벨 안 화소에 textDisabled가 있고 text는 없음
    """
    dialog = opened(0)
    _checks(dialog)[1].setEnabled(False)
    _pump()
    label = _label(dialog, 1)
    assert label.isVisible() and not label.isEnabled()
    image = dialog.grab().toImage()
    rect = QRect(label.mapTo(dialog, QPoint(0, 0)), label.size())
    pixels = [
        _pixel(image, x, y)
        for x in range(rect.left(), rect.right() + 1)
        for y in range(rect.top(), rect.bottom() + 1)
    ]
    assert any(_gap(p, "textDisabled") <= SLACK for p in pixels), "textDisabled 글자가 없다"
    assert not any(_gap(p, "text") <= SLACK for p in pixels), "text 색 글자가 남았다"


# ================================================================ 배치


@pytest.mark.parametrize("extra", [0, WIDE])
@pytest.mark.parametrize("code", sorted(OPTION_NAMES))
def test_box_left_edge_sits_on_the_field_column_left_edge(
    dark: str,
    language: Callable[[str], None],
    opened: Callable[[int], SettingDialog],
    code: str,
    extra: int,
) -> None:
    """화면 탭 체크박스 상자 왼쪽 끝이 같은 탭 칸 열 왼쪽 끝과 같아야 한다.

    ko · en, 최소폭 · 최소폭 + 480, 행 셋 -> 상자 왼쪽 끝 x = 격자 cellRect(행, 1) 왼쪽 x
    """
    language(code)
    dialog = opened(extra)
    image = dialog.grab().toImage()
    for row in range(len(DISPLAY_KEYS)):
        assert _checks(dialog)[row].isVisible()
        assert _box_left(dialog, image, row) == _cell_left(dialog, row).x(), f"행 {row}"


@pytest.mark.parametrize("code", sorted(OPTION_NAMES))
def test_row_labels_show_the_option_names(
    dark: str, language: Callable[[str], None], opened: Callable[[int], SettingDialog], code: str
) -> None:
    """화면 탭 라벨 열이 옵션명을 위에서 아래 차례로 보여야 한다.

    ko -> 완료 · 실패 카드 색조 · 썸네일 줄이기 · 부드러운 애니메이션, en -> Tint finished … · Smaller … · Smooth …
    """
    language(code)
    dialog = opened(0)
    labels = [_label(dialog, row) for row in range(len(DISPLAY_KEYS))]
    assert [label.text() for label in labels] == OPTION_NAMES[code]


@pytest.mark.parametrize("code", sorted(OPTION_NAMES))
def test_row_height_is_the_taller_of_label_and_choice_field(
    dark: str, language: Callable[[str], None], opened: Callable[[int], SettingDialog], code: str
) -> None:
    """화면 탭 행 높이가 옵션명 라벨 높이와 일반 탭 선택 칸 높이 가운데 큰 쪽이어야 한다.

    ko · en, 일반 탭 언어 칸 높이를 따로 읽음 -> 화면 탭 격자 행 셋의 높이 = max(라벨 높이, 언어 칸 높이)
    """
    language(code)
    dialog = opened(0)
    dialog.showTab(0)
    _pump()
    assert dialog.language.isVisible()
    field = dialog.language.height()
    dialog.showTab(DISPLAY_TAB)
    _pump()
    for row in range(len(DISPLAY_KEYS)):
        label = _label(dialog, row)
        height = dialog.displayGridLayout.cellRect(row, 1).height()
        assert height == max(label.height(), field), f"행 {row}: {height}"


# ================================================================ 라벨 누름 · 이름


def test_clicking_the_label_toggles_the_check_and_turns_save_on(
    dark: str, opened: Callable[[int], SettingDialog]
) -> None:
    """옵션명 라벨을 마우스로 누르면 그 행 체크가 바뀌고 저장 버튼이 켜져야 한다.

    화면 탭 둘째 행 끔, 라벨 가운데 누름 -> 켬 · 저장 켜짐
    """
    dialog = opened(0)
    check = _checks(dialog)[1]
    assert not check.isChecked() and not dialog.saveButton.isEnabled(), "전제: 끔 · 저장 꺼짐"
    _click(dialog, _label(dialog, 1))
    assert check.isChecked()
    assert dialog.saveButton.isEnabled()


def test_clicking_the_box_toggles_the_check_once(
    dark: str, opened: Callable[[int], SettingDialog]
) -> None:
    """상자를 마우스로 한 번 누르면 체크가 한 번만 바뀌어야 한다.

    화면 탭 둘째 행 끔, 상자 가운데 누름 -> 켬(toggled 1번)
    """
    dialog = opened(0)
    check = _checks(dialog)[1]
    flips: list[bool] = []
    check.toggled.connect(flips.append)
    _click(dialog, check)
    assert flips == [True]


@pytest.mark.parametrize("code", sorted(OPTION_NAMES))
def test_check_accessible_name_is_the_option_name(
    dark: str, language: Callable[[str], None], opened: Callable[[int], SettingDialog], code: str
) -> None:
    """체크박스 accessibleName이 같은 행 옵션명이어야 한다.

    ko · en -> 화면 탭 체크박스 셋의 accessibleName = OPTION_NAMES[언어]
    """
    language(code)
    dialog = opened(0)
    assert [check.accessibleName() for check in _checks(dialog)] == OPTION_NAMES[code]


def test_check_accessible_name_follows_a_language_change(
    dark: str, language: Callable[[str], None], opened: Callable[[int], SettingDialog]
) -> None:
    """언어를 바꾸고 다시 번역하면 체크박스 accessibleName이 새 언어 옵션명이어야 한다.

    ko로 연 창, en 번역기로 바꾼 뒤 retranslateUi -> accessibleName = 영어 옵션명
    """
    language("ko_KR")
    dialog = opened(0)
    assert [c.accessibleName() for c in _checks(dialog)] == OPTION_NAMES["ko_KR"], "전제"
    language("en_US")
    dialog.retranslateUi(dialog)
    assert [c.accessibleName() for c in _checks(dialog)] == OPTION_NAMES["en_US"]


# ================================================================ 띠 · 초점


def test_hover_band_stays_while_the_pointer_moves_from_label_to_box(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """포인터가 옵션명에서 상자로 옮겨 가는 동안 그 행 띠 면이 rowHoverBg로 남아야 한다.

    다크 · 라이트, 화면 탭 둘째 행: 라벨 가운데 → 라벨 · 상자 사이 → 상자 가운데로 합성 이동
    -> 자리마다 띠 왼쪽 안쪽 화소 = rowHoverBg
    """
    dialog = opened(0)
    handle = dialog.windowHandle()
    label, check = _label(dialog, 1), _checks(dialog)[1]
    label_spot = label.mapTo(dialog, label.rect().center())
    box_spot = check.mapTo(dialog, check.rect().center())
    between = QPoint(
        (label.mapTo(dialog, QPoint(label.width(), 0)).x() + box_spot.x()) // 2, box_spot.y()
    )
    inside = _band_edge(dialog, 1) + QPoint(3, 0)
    for spot in (label_spot, between, box_spot):
        QTest.mouseMove(handle, spot)
        _pump()
        image = dialog.grab().toImage()
        assert _gap(_pixel(image, inside.x(), inside.y()), "rowHoverBg") <= SLACK, f"{spot}"


def test_tab_key_focus_draws_the_accent_band_edge(
    scheme: str, qtbot: QtBot, opened: Callable[[int], SettingDialog]
) -> None:
    """Tab 키로 체크박스에 초점이 오면 그 행 띠 가장자리가 강조색이어야 한다.

    다크 · 라이트, 실제 Tab 키로 화면 탭 둘째 행 체크박스 초점 -> 띠 왼쪽 가장자리 화소 = accent
    """
    dialog = opened(0)
    check = _checks(dialog)[1]
    with tab_reaches_all_controls():
        _tab_to(qtbot, dialog, check)
    edge = _band_edge(dialog, 1)
    assert _gap(_pixel(dialog.grab().toImage(), edge.x(), edge.y()), "accent") <= SLACK


def test_mouse_focus_draws_no_band_edge(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """옵션명을 마우스로 눌러 체크박스에 초점이 와도 그 행 띠 가장자리가 강조색이 아니어야 한다.

    다크 · 라이트, 화면 탭 둘째 행 라벨 누름 -> 체크박스 초점 · 띠 왼쪽 가장자리 화소 ≠ accent
    """
    dialog = opened(0)
    check = _checks(dialog)[1]
    _click(dialog, _label(dialog, 1))
    assert check.hasFocus(), "전제: 누름으로 초점"
    edge = _band_edge(dialog, 1)
    assert _gap(_pixel(dialog.grab().toImage(), edge.x(), edge.y()), "accent") > SLACK


def test_tab_key_focus_leaves_the_box_unchanged(
    scheme: str, qtbot: QtBot, opened: Callable[[int], SettingDialog]
) -> None:
    """Tab 키로 초점이 와도 체크박스 위젯 안 그림이 바뀌지 않아야 한다(Fusion 초점 사각형 없음).

    다크 · 라이트, 실제 Tab 키로 화면 탭 둘째 행 체크박스 초점 -> 체크박스 사각형(위 · 아래 끝 1줄 제외) 안 화소가 초점 전과 같음
    """
    dialog = opened(0)
    check = _checks(dialog)[1]
    # 위 · 아래 끝 1줄은 뺀다 — 행 띠 테두리(초점 때 강조색)가 체크박스와 같은 높이라 그 줄에 걸린다
    rect = QRect(check.mapTo(dialog, QPoint(0, 0)), check.size()).adjusted(0, 1, 0, -1)
    before = dialog.grab().toImage()
    with tab_reaches_all_controls():
        _tab_to(qtbot, dialog, check)
    after = dialog.grab().toImage()
    changed = [
        (x, y)
        for x in range(rect.left(), rect.right() + 1)
        for y in range(rect.top(), rect.bottom() + 1)
        if _pixel(after, x, y) != _pixel(before, x, y)
    ]
    assert changed == []
