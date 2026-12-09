"""설정 창 체크박스 행 — 옵션명 글자 + 상자 누름 · 상자 자신의 호버 · 키보드 초점 · 앱 스타일 상자 (#673).

실제 전역 QSS · 앱 스타일로 설정 창을 띄우고 화면 탭 체크박스 행을 pixel로 잰다. 상자 자리는 제품 계산 함수를 부르지
않고 그림의 pixel로 찾는다. 마우스는 창의 `QWindow`에 합성 이벤트로, 키보드 초점은 실제 Tab 키로 낸다.
"""

from collections.abc import Callable, Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt, QTranslator
from PySide6.QtGui import QColor, QImage, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QWidget

import app.system.settings as settings
import app.theme as theme
import CVDv2 as main_module
from app.views.dialog import DISPLAY_KEYS, SettingDialog
from tests.app.gui.card_helpers import hold_style, tab_reaches_all_controls
from tests.support.settings_db import write_settings
from tests.app.gui.active_wait import activate_and_wait
from tests.app.gui.window_resize import resize_synced

# 모든 테스트가 설정 창을 활성으로 만든다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

SLACK = 24  # 색이 같다고 보는 한도 — 세 채널 차의 합
ACTIVE_WAIT_MS = 3000  # 창 활성 · 초점을 기다리는 한도(ms) — X11 · xvfb는 활성이 비동기로 온다
TAB_PRESSES = 30  # 체크박스에 닿을 때까지 누르는 Tab 한도 — 설정 창 Tab 순서보다 넉넉하다
GENERAL_TAB = 0  # 일반 탭 차례
DISPLAY_TAB = 2  # 화면 탭 차례
OFF_ROW = 0  # 화면 탭에서 기본값이 끔인 행(썸네일 줄이기)
FILL_DROP = (
    4  # 켬 상자의 채움을 읽는 자리 — 상자 세로 가운데에서 위로(px). ✓ 선에서 3px 넘게 떨어진다
)
PAST_TEXT = 3  # 옵션명 글자 오른쪽 끝에서 빈 곳으로 나가는 거리(px)
#: 옵션명 — 언어마다(`translations/*.ts`의 SettingDialog 원문 · 번역)
OPTION_NAMES = {
    "ko_KR": ["썸네일 줄이기", "완료 · 실패 카드 색조"],
    "en_US": ["Smaller thumbnails", "Tint finished and failed cards"],
}
#: 일반 탭 애니메이션 옵션명 — 언어마다(#649)
ANIMATION_NAMES = {"ko_KR": "부드러운 애니메이션", "en_US": "Smooth animations"}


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
        resize_synced(dialog, dialog.minimumSizeHint().width() + extra, dialog.height())
        _pump()
        assert dialog.width() == dialog.minimumSizeHint().width() + extra, "전제: 요청한 폭"
        activate_and_wait(qtbot, dialog, ACTIVE_WAIT_MS)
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
    """화면 탭 그 행의 옵션명 라벨(objectName `<키>Label`) — 보인다."""
    label = dialog.findChild(QLabel, f"{DISPLAY_KEYS[row]}Label")
    assert label is not None and label.isVisible(), f"행 {row}: 옵션명 라벨"
    return label


def _row_y(dialog: SettingDialog, row: int) -> int:
    """그 행 체크박스 세로 가운데(창 좌표)."""
    check = _checks(dialog)[row]
    return check.mapTo(dialog, check.rect().center()).y()


def _text_end(dialog: SettingDialog, row: int) -> int:
    """옵션명 글자 오른쪽 끝 x(창 좌표) — 라벨 왼쪽 끝 + 글자 폭. 라벨 위젯 폭은 쓰지 않는다."""
    label = _label(dialog, row)
    left = label.mapTo(dialog, label.contentsRect().topLeft()).x()
    return left + label.fontMetrics().horizontalAdvance(label.text())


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
    """그 행 세로 가운데 줄에서 옵션명 글자 뒤 처음으로 띠 면과 다른 pixel의 x(창 좌표) — 상자 왼쪽 끝."""
    y = _row_y(dialog, row)
    for x in range(_text_end(dialog, row) + 1, dialog.width()):
        if _gap(_pixel(image, x, y), "cardBg") > SLACK:
            return x
    raise AssertionError(f"행 {row}: 상자를 찾지 못했다")


def _box_edge(dialog: SettingDialog, row: int) -> QColor:
    """그 행 상자 왼쪽 테두리 pixel 색(세로 가운데)."""
    image = dialog.grab().toImage()
    return _pixel(image, _box_left(dialog, image, row), _row_y(dialog, row))


def _click_at(dialog: SettingDialog, spot: QPoint) -> None:
    """창 좌표 한 점을 창의 QWindow에 합성 누름 · 놓음으로 누른다."""
    QTest.mouseClick(dialog.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier(0), spot)
    _pump()


def _click(dialog: SettingDialog, widget: QWidget) -> None:
    """위젯 가운데를 누른다."""
    _click_at(dialog, widget.mapTo(dialog, widget.rect().center()))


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
    y = _row_y(dialog, 0) - FILL_DROP
    side = theme.METRICS["selectCheckBox"]
    assert _gap(_pixel(image, left + side // 2, y), "accent") <= SLACK


def test_unchecked_box_border_stands_out_from_the_band(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """끈 체크박스 상자 테두리와 띠 면의 대비가 3.0 이상이어야 한다.

    다크 · 라이트, 화면 탭 첫 행을 끔, 상자 왼쪽 끝 pixel ↔ cardBg -> 대비 ≥ 3.0
    """
    dialog = opened(0)
    check = _checks(dialog)[0]
    check.setChecked(False)
    _pump()
    assert check.isVisible()
    edge = _box_edge(dialog, 0)
    band = theme.current_tokens()["cardBg"]
    assert theme.contrast_ratio(edge.name(), band) >= 3.0, f"{edge.name()} ↔ {band}"


def test_disabled_row_label_is_drawn_in_the_disabled_text_colour(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """체크박스가 꺼지면 같은 행 옵션명 글자가 textDisabled여야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 체크박스 setEnabled(False)
    -> 라벨 꺼짐 · 라벨 안 pixel에 textDisabled가 있고 text는 없음
    """
    dialog = opened(0)
    _checks(dialog)[OFF_ROW].setEnabled(False)
    _pump()
    label = _label(dialog, OFF_ROW)
    assert not label.isEnabled()
    image = dialog.grab().toImage()
    rect = QRect(label.mapTo(dialog, QPoint(0, 0)), label.size())
    pixels = [
        _pixel(image, x, y)
        for x in range(rect.left(), rect.right() + 1)
        for y in range(rect.top(), rect.bottom() + 1)
    ]
    assert any(_gap(p, "textDisabled") <= SLACK for p in pixels), "textDisabled 글자가 없다"
    assert not any(_gap(p, "text") <= SLACK for p in pixels), "text 색 글자가 남았다"


# ================================================================ 옵션명 · 이름


@pytest.mark.parametrize("code", sorted(OPTION_NAMES))
def test_row_labels_show_the_option_names(
    dark: str, language: Callable[[str], None], opened: Callable[[int], SettingDialog], code: str
) -> None:
    """화면 탭 옵션명이 위에서 아래 차례로 보여야 한다.

    ko -> 썸네일 줄이기 · 완료 · 실패 카드 색조, en -> Smaller … · Tint finished …
    """
    language(code)
    dialog = opened(0)
    labels = [_label(dialog, row) for row in range(len(DISPLAY_KEYS))]
    assert [label.y() for label in labels] == sorted(label.y() for label in labels)
    assert [label.text() for label in labels] == OPTION_NAMES[code]


@pytest.mark.parametrize("code", sorted(OPTION_NAMES))
def test_check_accessible_name_is_the_option_name(
    dark: str, language: Callable[[str], None], opened: Callable[[int], SettingDialog], code: str
) -> None:
    """체크박스 accessibleName이 같은 행 옵션명이어야 한다.

    ko · en -> 화면 탭 체크박스 둘의 accessibleName = OPTION_NAMES[언어]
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


def test_label_buddy_is_the_check(dark: str, opened: Callable[[int], SettingDialog]) -> None:
    """화면 탭 옵션명 라벨의 buddy가 같은 행 체크박스여야 한다.

    화면 탭 행 둘 -> 라벨 buddy = 그 행 체크박스
    """
    dialog = opened(0)
    for row, check in enumerate(_checks(dialog)):
        assert _label(dialog, row).buddy() is check, f"행 {row}"


@pytest.mark.parametrize("code", sorted(ANIMATION_NAMES))
def test_animations_row_in_the_general_tab_names_its_check(
    dark: str, language: Callable[[str], None], opened: Callable[[int], SettingDialog], code: str
) -> None:
    """일반 탭 애니메이션 행의 옵션명 · accessibleName이 그 언어의 글이고 라벨 buddy가 체크박스여야 한다.

    ko -> 부드러운 애니메이션, en -> Smooth animations, 라벨 buddy = animations 체크박스
    """
    language(code)
    dialog = opened(0)
    dialog.showTab(GENERAL_TAB)
    _pump()
    check = dialog.findChild(QCheckBox, "animations")
    label = dialog.findChild(QLabel, "animationsLabel")
    assert check.isVisible() and label.isVisible(), "전제 — 일반 탭에서 보인다"
    assert (label.text(), check.accessibleName()) == (ANIMATION_NAMES[code],) * 2
    assert label.buddy() is check


def test_clicking_the_animations_text_toggles_the_check(
    dark: str, opened: Callable[[int], SettingDialog]
) -> None:
    """일반 탭 애니메이션 옵션명을 누르면 체크가 바뀌고 저장 버튼이 켜져야 한다.

    옵션명 라벨 가운데 누름 -> toggled 1번 · 저장 켜짐
    """
    dialog = opened(0)
    dialog.showTab(GENERAL_TAB)
    _pump()
    check = dialog.findChild(QCheckBox, "animations")
    label = dialog.findChild(QLabel, "animationsLabel")
    assert label.isVisible() and not dialog.saveButton.isEnabled(), "전제 — 보임 · 저장 꺼짐"
    flips: list[bool] = []
    check.toggled.connect(flips.append)
    _click(dialog, label)
    assert len(flips) == 1
    assert dialog.saveButton.isEnabled()


# ================================================================ 누르는 곳


def test_clicking_the_option_text_toggles_the_check_and_turns_save_on(
    dark: str, opened: Callable[[int], SettingDialog]
) -> None:
    """옵션명 글자를 마우스로 누르면 그 행 체크가 바뀌고 저장 버튼이 켜져야 한다.

    화면 탭 썸네일 줄이기 행 끔, 옵션명 글자 가운데 누름 -> 켬 · 저장 켜짐
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    assert not check.isChecked() and not dialog.saveButton.isEnabled(), "전제: 끔 · 저장 꺼짐"
    label = _label(dialog, OFF_ROW)
    left = label.mapTo(dialog, label.contentsRect().topLeft()).x()
    _click_at(dialog, QPoint((left + _text_end(dialog, OFF_ROW)) // 2, _row_y(dialog, OFF_ROW)))
    assert check.isChecked()
    assert dialog.saveButton.isEnabled()


def test_clicking_the_box_toggles_the_check_once(
    dark: str, opened: Callable[[int], SettingDialog]
) -> None:
    """상자를 마우스로 한 번 누르면 체크가 한 번만 바뀌어야 한다.

    화면 탭 썸네일 줄이기 행 끔, 상자 가운데 누름 -> 켬(toggled 1번)
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    flips: list[bool] = []
    check.toggled.connect(flips.append)
    _click(dialog, check)
    assert flips == [True]


@pytest.mark.parametrize("row", range(len(DISPLAY_KEYS)))
def test_clicking_just_right_of_the_option_text_leaves_the_check(
    dark: str, opened: Callable[[int], SettingDialog], row: int
) -> None:
    """옵션명 글자 오른쪽 빈 곳을 누르면 체크가 바뀌지 않아야 한다.

    화면 탭 행마다, 글자 오른쪽 끝 + 3px · 행 세로 가운데 누름 -> toggled 0번
    """
    dialog = opened(0)
    check = _checks(dialog)[row]
    flips: list[bool] = []
    check.toggled.connect(flips.append)
    _click_at(dialog, QPoint(_text_end(dialog, row) + PAST_TEXT, _row_y(dialog, row)))
    assert flips == []


def _send_button(label: QLabel, kind: QEvent.Type, spot: QPoint) -> None:
    """라벨에 왼쪽 버튼 누름 · 놓음 이벤트 하나를 보낸다 — 창 좌표 `spot`, 앞선 이동 이벤트 없음.

    창의 QWindow로 보내면 QGuiApplication이 앞선 위치와 다른 놓음 앞에 이동 이벤트를 만들어 넣어, 「이동 없이 밖에서
    놓음」을 낼 수 없다.
    """
    local = QPointF(label.mapFrom(label.window(), spot))
    buttons = (
        Qt.MouseButton.LeftButton if kind == QEvent.Type.MouseButtonPress else Qt.MouseButton(0)
    )
    event = QMouseEvent(
        kind,
        local,
        QPointF(label.mapToGlobal(local)),
        Qt.MouseButton.LeftButton,
        buttons,
        Qt.KeyboardModifier(0),
    )
    QApplication.sendEvent(label, event)
    _pump()


def _text_middle(dialog: SettingDialog, row: int) -> QPoint:
    """그 행 옵션명 글자 가운데(창 좌표)."""
    label = _label(dialog, row)
    left = label.mapTo(dialog, label.contentsRect().topLeft()).x()
    return QPoint((left + _text_end(dialog, row)) // 2, _row_y(dialog, row))


def test_releasing_outside_the_option_text_leaves_the_check(
    dark: str, opened: Callable[[int], SettingDialog]
) -> None:
    """옵션명 글자에서 누른 뒤 이동 없이 글자 오른쪽 빈 곳에서 놓으면 체크가 그대로고 상자 눌림이 풀려야 한다.

    화면 탭 썸네일 줄이기 행 끔, 라벨에 글자 가운데 누름 -> 글자 오른쪽 끝 + 3px 놓음 -> toggled 0번 · isDown 거짓
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    label = _label(dialog, OFF_ROW)
    flips: list[bool] = []
    check.toggled.connect(flips.append)
    _send_button(label, QEvent.Type.MouseButtonPress, _text_middle(dialog, OFF_ROW))
    assert check.isDown(), "전제: 글자를 누르면 상자가 눌림"
    outside = QPoint(_text_end(dialog, OFF_ROW) + PAST_TEXT, _row_y(dialog, OFF_ROW))
    assert not label.rect().contains(label.mapFrom(dialog, outside)), "전제: 놓는 자리는 라벨 밖"
    _send_button(label, QEvent.Type.MouseButtonRelease, outside)
    assert flips == []
    assert not check.isDown()


def test_releasing_on_the_option_text_toggles_the_check(
    dark: str, opened: Callable[[int], SettingDialog]
) -> None:
    """옵션명 글자에서 누른 뒤 이동 없이 글자 위에서 놓으면 체크가 한 번 바뀌어야 한다.

    화면 탭 썸네일 줄이기 행 끔, 라벨에 글자 가운데 누름 · 놓음 -> toggled [True] · isDown 거짓
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    label = _label(dialog, OFF_ROW)
    flips: list[bool] = []
    check.toggled.connect(flips.append)
    _send_button(label, QEvent.Type.MouseButtonPress, _text_middle(dialog, OFF_ROW))
    _send_button(label, QEvent.Type.MouseButtonRelease, _text_middle(dialog, OFF_ROW))
    assert flips == [True]
    assert not check.isDown()


# ================================================================ 호버 · 초점 — 상자 자신


def test_hovering_the_option_text_hovers_the_box(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """포인터가 옵션명 글자에 오면 끈 상자 테두리가 text여야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 끔, 옵션명 가운데로 합성 이동 -> 상자 왼쪽 테두리 pixel = text
    """
    dialog = opened(0)
    label = _label(dialog, OFF_ROW)
    assert _gap(_box_edge(dialog, OFF_ROW), "text") > SLACK, "전제: 평소 테두리는 text가 아니다"
    QTest.mouseMove(dialog.windowHandle(), label.mapTo(dialog, label.rect().center()))
    _pump()
    assert _gap(_box_edge(dialog, OFF_ROW), "text") <= SLACK


def test_option_text_hover_after_the_box_edge_still_hovers_the_box(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """포인터가 체크박스 위젯의 상자 밖 자리를 지난 뒤 옵션명 글자에 와도 끈 상자 테두리가 text여야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 끔, 체크박스 위젯 위끝 + 2px(상자 위 빈 자리) → 옵션명 가운데로 합성 이동
    -> 상자 왼쪽 테두리 pixel = text
    """
    dialog = opened(0)
    handle = dialog.windowHandle()
    check, label = _checks(dialog)[OFF_ROW], _label(dialog, OFF_ROW)
    QTest.mouseMove(handle, check.mapTo(dialog, QPoint(check.width() // 2, 2)))
    _pump()
    QTest.mouseMove(handle, label.mapTo(dialog, label.rect().center()))
    _pump()
    assert _gap(_box_edge(dialog, OFF_ROW), "text") <= SLACK


def test_hovering_the_box_draws_the_text_border(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """포인터가 끈 상자에 오면 상자 테두리가 text여야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 끔, 상자 가운데로 합성 이동 -> 상자 왼쪽 테두리 pixel = text
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    QTest.mouseMove(dialog.windowHandle(), check.mapTo(dialog, check.rect().center()))
    _pump()
    assert _gap(_box_edge(dialog, OFF_ROW), "text") <= SLACK


def test_hovering_right_of_the_option_text_leaves_the_box(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """포인터가 옵션명 글자 오른쪽 빈 곳에 오면 상자 테두리가 평소 그대로여야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 끔, 글자 오른쪽 끝 + 3px로 합성 이동 -> 상자 왼쪽 테두리 pixel = 이동 전
    """
    dialog = opened(0)
    before = _box_edge(dialog, OFF_ROW)
    spot = QPoint(_text_end(dialog, OFF_ROW) + PAST_TEXT, _row_y(dialog, OFF_ROW))
    QTest.mouseMove(dialog.windowHandle(), spot)
    _pump()
    assert _box_edge(dialog, OFF_ROW) == before


@pytest.mark.parametrize(("checked", "token"), [(False, "accent"), (True, "focusOnAccent")])
def test_tab_key_focus_draws_the_box_border(
    scheme: str,
    qtbot: QtBot,
    opened: Callable[[int], SettingDialog],
    checked: bool,
    token: str,
) -> None:
    """Tab 키로 체크박스에 초점이 오면 상자 테두리가 강조색(켬이면 focusOnAccent)이어야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 끔 · 켬, 실제 Tab 키로 초점 -> 상자 왼쪽 테두리 pixel = accent · focusOnAccent
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    check.setChecked(checked)
    _pump()
    with tab_reaches_all_controls():
        _tab_to(qtbot, dialog, check)
    assert _gap(_box_edge(dialog, OFF_ROW), token) <= SLACK


def test_mouse_focus_draws_no_accent_border(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """옵션명을 마우스로 눌러 체크박스에 초점이 오면 상자 테두리가 강조색이 아니어야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 옵션명 두 번 누름(끔으로 돌아옴) · 포인터를 귀퉁이로
    -> 체크박스 초점 · 상자 왼쪽 테두리 pixel ≠ accent
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    _click(dialog, _label(dialog, OFF_ROW))
    _click(dialog, _label(dialog, OFF_ROW))
    _park(dialog)
    assert check.hasFocus() and not check.isChecked(), "전제: 누름으로 초점 · 끔"
    assert _gap(_box_edge(dialog, OFF_ROW), "accent") > SLACK


def test_tab_key_focus_leaves_the_box_inside_unchanged(
    scheme: str, qtbot: QtBot, opened: Callable[[int], SettingDialog]
) -> None:
    """Tab 키로 초점이 와도 끈 상자 안쪽 pixel이 바뀌지 않아야 한다(Fusion 초점 사각형 없음).

    다크 · 라이트, 실제 Tab 키로 화면 탭 썸네일 줄이기 행 체크박스 초점 -> 상자 테두리 · 둥근 귀퉁이 안쪽(한 변 − 6) pixel이 초점 전과 같음
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    image = dialog.grab().toImage()
    side = theme.METRICS["selectCheckBox"]
    left, y = _box_left(dialog, image, OFF_ROW), _row_y(dialog, OFF_ROW)
    inside = QRect(left + 3, y - side // 2 + 3, side - 6, side - 6)  # 모서리 3의 안티에일리어싱 밖
    with tab_reaches_all_controls():
        _tab_to(qtbot, dialog, check)
    after = dialog.grab().toImage()
    changed = [
        (x, yy)
        for x in range(inside.left(), inside.right() + 1)
        for yy in range(inside.top(), inside.bottom() + 1)
        if _pixel(after, x, yy) != _pixel(image, x, yy)
    ]
    assert changed == []


@pytest.mark.parametrize("spot", ["text", "box"])
def test_key_focus_border_stands_out_from_the_hovered_checked_box(
    scheme: str, qtbot: QtBot, opened: Callable[[int], SettingDialog], spot: str
) -> None:
    """켠 체크박스에 키보드 초점이 있고 포인터가 오면 채움이 accent이고 테두리와 대비가 3.0 이상이어야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 켬, 실제 Tab 키로 초점, 옵션명 · 상자 가운데로 합성 이동
    -> 안쪽 pixel = accent, 상자 왼쪽 테두리 pixel ↔ 안쪽 pixel 대비 ≥ 3.0
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    check.setChecked(True)
    _pump()
    with tab_reaches_all_controls():
        _tab_to(qtbot, dialog, check)
    target = _label(dialog, OFF_ROW) if spot == "text" else check
    QTest.mouseMove(dialog.windowHandle(), target.mapTo(dialog, target.rect().center()))
    _pump()
    hovered = check.underMouse() if spot == "box" else check.property("optionHover") is True
    assert hovered, "전제: 호버"
    image = dialog.grab().toImage()
    left = _box_left(dialog, image, OFF_ROW)
    side = theme.METRICS["selectCheckBox"]
    fill = _pixel(image, left + side // 2, _row_y(dialog, OFF_ROW) - FILL_DROP)
    edge = _pixel(image, left, _row_y(dialog, OFF_ROW))
    assert fill.name() == theme.current_tokens()["accent"]
    assert theme.contrast_ratio(edge.name(), fill.name()) >= 3.0, f"{edge.name()} ↔ {fill.name()}"


def test_hovering_a_checked_box_without_key_focus_fills_with_the_hover_accent(
    scheme: str, opened: Callable[[int], SettingDialog]
) -> None:
    """키보드 초점이 없는 켠 체크박스에 포인터가 오면 채움이 accentHover여야 한다.

    다크 · 라이트, 화면 탭 썸네일 줄이기 행 켬, 초점은 탭 칩, 상자 가운데로 합성 이동 -> 안쪽 pixel = accentHover
    """
    dialog = opened(0)
    check = _checks(dialog)[OFF_ROW]
    check.setChecked(True)
    QTest.mouseMove(dialog.windowHandle(), check.mapTo(dialog, check.rect().center()))
    _pump()
    assert check.underMouse() and not check.hasFocus(), "전제: 호버 · 초점 없음"
    image = dialog.grab().toImage()
    left = _box_left(dialog, image, OFF_ROW)
    side = theme.METRICS["selectCheckBox"]
    fill = _pixel(image, left + side // 2, _row_y(dialog, OFF_ROW) - FILL_DROP)
    assert fill.name() == theme.current_tokens()["accentHover"]
