"""선택 줄 세 상태 체크박스(`SelectCheck`) 상자 색 — 호버 · 눌림 · 초점 · 설정 창 상자와 같은 색 (#677).

실제 전역 QSS · 앱 스타일로 메인 창을 띄우고 선택 모드의 체크박스 상자를 pixel로 잰다. 상자 자리는 제품 계산 함수를
부르지 않고 그림의 pixel로 찾는다. 마우스는 창의 `QWindow`에 합성 이벤트로 낸다(실제 커서는 그대로).
색 고르기 함수 `theme.check_box_colors`의 상태 표는 손으로 적은 토큰 이름과 비교한다.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest

import app.theme as theme
from app.viewmodels import card_display
from app.views.settings_dialog import SettingDialog
from app.views.main_window import VodDownloader
from app.widgets.select_bar import SelectCheck
from tests.app.gui.test_section_editor import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    _destroy_windows,
    _make_item,
    _no_network,
    _pump,
    basis,
    open_window,
)
from tests.app.gui.active_wait import activate_and_wait
from tests.app.gui.test_setting_check_rows import (  # noqa: F401 — 픽스처는 이름으로 쓴다
    OFF_ROW,
    _box_edge,
    _label,
    opened,
    scheme,
)

# 모든 테스트가 메인 창을 활성으로 만든다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

SLACK = 24  # 색이 같다고 보는 한도 — 세 채널 차의 합
WAIT_MS = 3000  # 창 활성 · 선택 줄 표시를 기다리는 한도(ms) — X11 · xvfb는 활성이 비동기로 온다
SIDE = 16  # 상자 한 변(px) — theme.METRICS["selectCheckBox"]를 읽지 않고 적는다
FILL_DROP = (
    4  # 켬 상자의 채움을 읽는 자리 — 상자 세로 가운데에서 위로(px). ✓ 선에서 3px 넘게 떨어진다
)
RING_GAP = 2  # focus ring이 상자 바깥으로 나간 거리(px)
FACE = "tipBg"  # 선택 줄 면 토큰


@pytest.fixture(autouse=True)
def animations_off() -> Iterator[None]:
    """선택 줄이 투명도 애니메이션 없이 바로 나타난다."""
    card_display.use(card_display.CardDisplay(animations=False))
    yield
    card_display.use(None)


@pytest.fixture
def selecting(
    qtbot: QtBot,
    tmp_path: Path,
    scheme: str,  # noqa: F811 — 픽스처
    basis: type,  # noqa: F811 — 픽스처
) -> Iterator[VodDownloader]:
    """대기 카드 하나를 둔 메인 창 — 선택 모드 · 선택 줄 보임 · 창 활성 · 포인터는 왼쪽 위. 끝나면 숨긴다."""
    win = open_window(tmp_path, _make_item(str(tmp_path)))
    activate_and_wait(qtbot, win, WAIT_MS)
    win.selectButton.click()
    bar = win.selectBar
    qtbot.waitUntil(lambda: bar.isVisible() and bar.graphicsEffect() is None, timeout=WAIT_MS)
    _park(win)
    yield win
    win.hide()


def _park(win: VodDownloader) -> None:
    """포인터를 창 왼쪽 위 귀퉁이로 옮긴다(합성 이동)."""
    handle = win.windowHandle()
    QTest.mouseMove(handle, QPoint(3, 3))
    QTest.mouseMove(handle, QPoint(1, 1))
    _pump()


def _check(win: VodDownloader) -> SelectCheck:
    check = win.selectBar.checkBox
    assert check.isVisible(), "전제: 선택 줄 체크박스가 보인다"
    return check


def _centre(win: VodDownloader) -> QPoint:
    """체크박스 가운데(창 좌표)."""
    check = _check(win)
    return check.mapTo(win, check.rect().center())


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


def _box_left(win: VodDownloader, image: QImage) -> int:
    """체크박스 세로 가운데 줄에서 위젯 왼쪽 끝부터 처음으로 선택 줄 면과 다른 pixel의 x(창 좌표)."""
    check = _check(win)
    left = check.mapTo(win, QPoint(0, 0)).x()
    y = _centre(win).y()
    for x in range(left, left + check.width()):
        if _gap(_pixel(image, x, y), FACE) > SLACK:
            return x
    raise AssertionError("상자를 찾지 못했다")


def _edge(win: VodDownloader) -> QColor:
    """상자 왼쪽 테두리 pixel 색(세로 가운데)."""
    image = win.grab().toImage()
    return _pixel(image, _box_left(win, image), _centre(win).y())


def _hover(win: VodDownloader) -> None:
    """포인터를 체크박스 가운데로 옮긴다(합성 이동)."""
    QTest.mouseMove(win.windowHandle(), _centre(win))
    _pump()
    assert _check(win).underMouse(), "전제: 체크박스 위 포인터"


def _check_all(win: VodDownloader) -> None:
    """체크박스를 눌러(프로그램 누름) 모두 고른다 — 상태 2(☑)."""
    _check(win).click()
    _pump()
    assert _check(win).state() == 2, "전제: 모두 고름"


# ================================================================ 호버


def test_unchecked_hover_draws_the_text_border(selecting: VodDownloader) -> None:
    """포인터가 꺼진 선택 줄 체크박스에 오면 상자 테두리가 text여야 한다.

    다크 · 라이트, 선택 모드 · 하나도 안 고름(상태 0), 체크박스 가운데로 합성 이동 -> 상자 왼쪽 테두리 pixel = text
    """
    assert _gap(_edge(selecting), "text") > SLACK, "전제: 평소 테두리는 text가 아니다"
    _hover(selecting)
    assert _gap(_edge(selecting), "text") <= SLACK


def test_unchecked_hover_draws_no_accent_border(selecting: VodDownloader) -> None:
    """포인터가 꺼진 선택 줄 체크박스에 와도 상자 테두리가 accent가 아니어야 한다.

    다크 · 라이트, 선택 모드 · 상태 0, 체크박스 가운데로 합성 이동 -> 상자 왼쪽 테두리 pixel ≠ accent
    """
    _hover(selecting)
    assert _gap(_edge(selecting), "accent") > SLACK


def test_checked_hover_fills_the_box_with_accent_hover(selecting: VodDownloader) -> None:
    """포인터가 켠 선택 줄 체크박스에 오면 상자 채움이 accentHover여야 한다.

    다크 · 라이트, 선택 모드 · 모두 고름(상태 2), 포인터 귀퉁이 -> 채움 accent,
    체크박스 가운데로 합성 이동 -> 상자 가로 가운데 · 세로 가운데에서 위로 4px pixel = accentHover
    """
    _check_all(selecting)
    _park(selecting)
    image = selecting.grab().toImage()
    spot = QPoint(_box_left(selecting, image) + SIDE // 2, _centre(selecting).y() - FILL_DROP)
    assert _gap(_pixel(image, spot.x(), spot.y()), "accent") <= SLACK, "전제: 평소 채움 accent"
    _hover(selecting)
    after = selecting.grab().toImage()
    assert _gap(_pixel(after, spot.x(), spot.y()), "accentHover") <= SLACK


def test_unchecked_hover_matches_the_setting_dialog_box(
    selecting: VodDownloader,
    opened: Callable[[int], SettingDialog],  # noqa: F811 — 픽스처
) -> None:
    """꺼진 상자 호버 테두리 색이 선택 줄 체크박스와 설정 창 체크박스에서 같아야 한다.

    다크 · 라이트, 선택 줄 상태 0 · 체크박스 위 합성 이동, 설정 창 화면 탭 썸네일 줄이기 행 끔 · 옵션명 위 합성 이동
    -> 두 상자 왼쪽 테두리 pixel의 세 채널 차의 합 ≤ 24
    """
    _hover(selecting)
    bar_edge = _edge(selecting)
    dialog = opened(0)
    label = _label(dialog, OFF_ROW)
    QTest.mouseMove(dialog.windowHandle(), label.mapTo(dialog, label.rect().center()))
    _pump()
    dialog_edge = _box_edge(dialog, OFF_ROW)
    gap = (
        abs(bar_edge.red() - dialog_edge.red())
        + abs(bar_edge.green() - dialog_edge.green())
        + abs(bar_edge.blue() - dialog_edge.blue())
    )
    assert gap <= SLACK, f"선택 줄 {bar_edge.name()} ↔ 설정 창 {dialog_edge.name()}"


# ================================================================ 그대로인 것 — 눌림 · 평소 · 초점


def test_unchecked_press_keeps_the_accent_border_and_pressed_face(
    selecting: VodDownloader,
) -> None:
    """꺼진 선택 줄 체크박스를 누르고 있으면 상자 테두리가 accent · 안쪽이 surfacePressed여야 한다.

    다크 · 라이트, 선택 모드 · 상태 0, 체크박스 가운데에서 합성 누름(놓기 전)
    -> 상자 왼쪽 테두리 pixel = accent · 상자 가운데 pixel = surfacePressed
    """
    image = selecting.grab().toImage()
    left = _box_left(selecting, image)
    y = _centre(selecting).y()
    handle = selecting.windowHandle()
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, Qt.KeyboardModifier(0), _centre(selecting))
    _pump()
    try:
        assert _check(selecting).isDown(), "전제: 눌림"
        pressed = selecting.grab().toImage()
        assert _gap(_pixel(pressed, left, y), "accent") <= SLACK
        assert _gap(_pixel(pressed, left + SIDE // 2, y), "surfacePressed") <= SLACK
    finally:
        QTest.mouseRelease(
            handle, Qt.MouseButton.LeftButton, Qt.KeyboardModifier(0), _centre(selecting)
        )
        _pump()


def test_unchecked_box_border_stands_out_from_the_bar(selecting: VodDownloader) -> None:
    """포인터가 밖에 있으면 꺼진 선택 줄 체크박스 상자 테두리와 선택 줄 면의 대비가 3.0 이상이어야 한다.

    다크 · 라이트, 선택 모드 · 상태 0, 포인터 귀퉁이 -> 상자 왼쪽 테두리 pixel ↔ tipBg 대비 ≥ 3.0
    """
    edge = _edge(selecting)
    face = theme.current_tokens()[FACE]
    assert theme.contrast_ratio(edge.name(), face) >= 3.0, f"{edge.name()} ↔ {face}"


def test_focus_draws_the_accent_ring_outside_the_box(selecting: VodDownloader) -> None:
    """선택 줄 체크박스에 초점이 오면 상자 바깥 2px에 accent focus ring이 그려져야 한다.

    다크 · 라이트, 선택 모드 · 상태 0, setFocus(Tab 이유) -> 상자 왼쪽 끝 − 2px · 세로 가운데 pixel = accent
    """
    image = selecting.grab().toImage()
    left = _box_left(selecting, image)
    y = _centre(selecting).y()
    assert _gap(_pixel(image, left - RING_GAP, y), FACE) <= SLACK, "전제: 초점 전 바깥은 면"
    check = _check(selecting)
    check.setFocus(Qt.FocusReason.TabFocusReason)
    _pump()
    assert check.hasFocus(), "전제: 초점"
    focused = selecting.grab().toImage()
    assert _gap(_pixel(focused, left - RING_GAP, y), "accent") <= SLACK


# ================================================================ 색 고르기 함수 상태 표


@pytest.mark.parametrize(
    ("checked", "hover", "pressed", "enabled", "want"),
    [
        (False, True, False, True, {"fill": "", "border": "text", "mark": ""}),
        (
            True,
            True,
            False,
            True,
            {"fill": "accentHover", "border": "accentHover", "mark": "onAccent"},
        ),
        (False, True, True, True, {"fill": "surfacePressed", "border": "accent", "mark": ""}),
        (False, False, True, True, {"fill": "surfacePressed", "border": "accent", "mark": ""}),
        (
            True,
            False,
            True,
            True,
            {"fill": "accentPressed", "border": "accentPressed", "mark": "onAccent"},
        ),
        (True, False, False, True, {"fill": "accent", "border": "accent", "mark": "onAccent"}),
        (False, True, False, False, {"fill": "", "border": "border", "mark": ""}),
        (
            True,
            True,
            False,
            False,
            {"fill": "textDisabled", "border": "textDisabled", "mark": "windowBg"},
        ),
    ],
    ids=[
        "off-hover",
        "on-hover",
        "off-hover-pressed",
        "off-pressed",
        "on-pressed",
        "on-plain",
        "off-disabled-hover",
        "on-disabled-hover",
    ],
)
def test_check_box_colors_table(
    checked: bool, hover: bool, pressed: bool, enabled: bool, want: dict[str, str]
) -> None:
    """체크박스 색 고르기가 상태마다 정한 토큰이어야 한다.

    꺼짐 호버 -> 테두리 text, 켬 호버 -> accentHover, 꺼짐 눌림 -> 테두리 accent · 면 surfacePressed,
    켬 눌림 -> accentPressed, 켬 평소 -> accent, 비활성 -> border · textDisabled
    """
    got = theme.check_box_colors(checked, hover=hover, pressed=pressed, enabled=enabled)
    assert got == want
