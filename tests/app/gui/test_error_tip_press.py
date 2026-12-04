"""오류 말풍선(`ErrorTip`)을 누른 클릭이 아래에 겹친 위젯으로 가지 않는지 재는 테스트 (#713).

공용 부품 하나(`ErrorTip`)를 쓰는 자리마다 한 번씩 잰다 — 부품만 띄운 창(콤보박스 위) · URL 등록 오류(상태 필터
드롭다운 위) · 파일명 템플릿 오류(토큰 칩 위). 누름은 창(QWindow)에 보내는 합성 누름이다(`error_tip_helpers`).
"""

from collections.abc import Callable, Iterator

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QVBoxLayout, QWidget
from pytestqt.qtbot import QtBot

import app.viewmodels.card_display as card_display
from app.views.dialog import SettingDialog
from app.views.mainWindow import VodDownloader
from app.widgets import tip_bubble
from app.widgets.tip_bubble import ErrorTip
from tests.app.gui.error_tip_helpers import PressCounter, bubble_point_over, click_window_at_global
from tests.app.gui.test_name_template_row import opened  # noqa: F401 — 픽스처
from tests.app.gui.test_register_error_line import app_style, window  # noqa: F401 — 픽스처

# 설정 창을 활성으로 만드는 테스트가 있다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

WAIT_MS = 3000  # 말풍선 · 창을 기다리는 한도(ms)
LONG_URL = "https://chzzk.naver.com/video/" + "1" * 80  # 말풍선을 폭 상한까지 넓히는 주소
SLOW_FADE_OUT_MS = 5000  # 닫히는 페이드 시간(ms) — 누르는 동안 말풍선이 아직 보이게
POPUP_GUARD_MS = 300  # 잘못 열린 메뉴를 닫는 때(ms) — 메뉴가 실행 루프를 막아 테스트가 멈추지 않게


def _close_popup_later() -> None:
    """잘못 열린 팝업(메뉴 · 콤보박스 목록)을 잠시 뒤 닫는다 — 열렸는지는 테스트가 따로 센다."""

    def close() -> None:
        popup = QApplication.activePopupWidget()
        if popup is not None:
            popup.close()

    QTimer.singleShot(POPUP_GUARD_MS, close)


def _combo_under_input(qtbot: QtBot) -> tuple[QWidget, QLineEdit, QComboBox]:
    """입력 칸 바로 아래에 콤보박스(항목 "a" · "b", 고름 0)가 있는 창을 띄운다."""
    host = QWidget()
    qtbot.addWidget(host)
    layout = QVBoxLayout(host)
    layout.setSpacing(0)
    edit = QLineEdit()
    combo = QComboBox()
    combo.addItems(["a", "b"])
    layout.addWidget(edit)
    layout.addWidget(combo)
    layout.addStretch(1)
    host.resize(400, 200)
    host.show()
    qtbot.waitExposed(host)
    return host, edit, combo


@pytest.mark.parametrize("sticky", [False, True], ids=["follows-focus", "sticky"])
def test_pressing_the_bubble_over_a_combo_box_does_not_open_it(qtbot: QtBot, sticky: bool) -> None:
    """콤보박스 위에 뜬 오류 말풍선을 누르면 말풍선이 닫히고 콤보박스 목록이 열리지 않으며 값이 그대로여야 한다.

    입력 칸 바로 아래 콤보박스(항목 "a" · "b", 고름 0), 오류 "잘못된 주소" → 겹친 자리 누름
    -> isShowing 거짓 · 콤보박스 누름 0 · 목록 안 보임 · 고름 0
    """
    host, edit, combo = _combo_under_input(qtbot)
    error = ErrorTip(edit, sticky=sticky)
    error.show("잘못된 주소")
    point = bubble_point_over(error, combo)
    presses = PressCounter(combo)
    _close_popup_later()
    click_window_at_global(host, point)
    assert not error.isShowing()
    assert presses.events == 0
    assert not combo.view().isVisible()
    assert combo.currentIndex() == 0


def test_a_bubble_shown_again_still_takes_the_press(qtbot: QtBot) -> None:
    """눌러 닫은 오류 말풍선이 새 오류로 다시 뜨면 그 말풍선을 누른 클릭도 콤보박스에 가지 않아야 한다.

    오류 "첫 오류" → 말풍선 누름 → 숨을 때까지 기다림 → 오류 "둘째 오류" → 겹친 자리 누름
    -> isShowing 거짓 · 콤보박스 누름 0 · 목록 안 보임
    """
    host, edit, combo = _combo_under_input(qtbot)
    error = ErrorTip(edit)
    error.show("첫 오류")
    click_window_at_global(host, bubble_point_over(error, combo))
    qtbot.waitUntil(lambda: not error.bubble().isVisible(), timeout=WAIT_MS)
    error.show("둘째 오류")
    point = bubble_point_over(error, combo)
    presses = PressCounter(combo)
    _close_popup_later()
    click_window_at_global(host, point)
    assert not error.isShowing()
    assert presses.events == 0
    assert not combo.view().isVisible()


@pytest.fixture
def slow_fade_out(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """애니메이션을 켜고 닫히는 페이드를 길게 건다 — 끝나면 설정을 되돌린다."""
    monkeypatch.setattr(tip_bubble, "TIP_FADE_OUT_MS", SLOW_FADE_OUT_MS)
    card_display.use(card_display.CardDisplay(animations=True))
    yield
    card_display.use(None)


def test_a_closing_bubble_lets_the_press_through(qtbot: QtBot, slow_fade_out: None) -> None:
    """닫히는 페이드 중인 오류 말풍선 자리를 누르면 그 클릭은 아래 콤보박스에 가야 한다.

    애니메이션 켬 · 닫힘 페이드 5000ms, 오류 "잘못된 주소" → 나타남 끝 → hide(닫히는 페이드 시작, 아직 보임)
    → 겹친 자리 누름 -> 콤보박스 누름 1
    """
    host, edit, combo = _combo_under_input(qtbot)
    error = ErrorTip(edit)
    error.show("잘못된 주소")
    bubble = error.bubble()
    qtbot.waitUntil(lambda: bubble.fade() is None, timeout=WAIT_MS)
    point = bubble_point_over(error, combo)
    error.hide()
    assert bubble.isVisible() and bubble.isFadingOut(), "전제: 닫히는 페이드 중"
    presses = PressCounter(combo)
    _close_popup_later()
    click_window_at_global(host, point)
    assert presses.count == 1


def test_pressing_the_url_error_over_the_filter_dropdown_does_not_open_it(
    window: VodDownloader,  # noqa: F811
) -> None:
    """상태 필터 드롭다운 위에 뜬 URL 등록 오류 말풍선을 누르면 말풍선이 닫히고 메뉴가 열리지 않으며 값이 그대로여야 한다.

    창 최소폭 · 상태 필터 드롭다운 모양(setCompact(True)), 조회 실패 「까닭 · 긴 주소」(말풍선 폭 상한까지 넓음)
    → 말풍선과 드롭다운이 겹친 자리 누름
    -> isShowing 거짓 · 드롭다운 누름 0 · 메뉴 aboutToShow 0 · 드롭다운 글 그대로
    """
    window.resize(window.minimumWidth(), window.height())
    QApplication.processEvents()
    assert window.width() == window.minimumWidth(), "전제: 창이 최소폭이다"
    window.filterChipBar.setCompact(True)  # 칩이 들어가는 폭(글꼴)이어도 드롭다운 모양으로 잰다
    QApplication.processEvents()
    window.onFetchError(LONG_URL + "\nVideo not found")
    QApplication.processEvents()
    drop = window.filterChipBar.dropButton
    before = drop.fullText()
    shown: list[bool] = []
    window.filterChipBar.dropMenu.aboutToShow.connect(lambda: shown.append(True))
    point = bubble_point_over(window.registerError, drop)
    presses = PressCounter(drop)
    _close_popup_later()
    click_window_at_global(window, point)
    assert not window.registerError.isShowing()
    assert presses.events == 0
    assert shown == []
    assert drop.fullText() == before


def test_pressing_the_template_error_over_a_chip_does_not_click_it(
    qtbot: QtBot,
    opened: Callable[..., SettingDialog],  # noqa: F811
) -> None:
    """토큰 칩 위에 뜬 파일명 템플릿 오류 말풍선을 누르면 말풍선이 닫히고 칩이 눌리지 않아 템플릿 글이 그대로여야 한다.

    템플릿 "{foo}" → 말풍선과 「해상도」 칩이 겹친 자리 누름
    -> isShowing 거짓 · 칩 누름 0 · clicked 0 · 템플릿 "{foo}"
    """
    dialog = opened()
    dialog.nameTemplate.setText("{foo}")
    qtbot.waitUntil(dialog.nameError.isShowing, timeout=WAIT_MS)
    chip = dialog.nameChips["resolution"]
    clicked: list[bool] = []
    chip.clicked.connect(lambda: clicked.append(True))
    point = bubble_point_over(dialog.nameError, chip)
    presses = PressCounter(chip)
    click_window_at_global(dialog, point)
    assert not dialog.nameError.isShowing()
    assert presses.events == 0
    assert clicked == []
    assert dialog.nameTemplate.text() == "{foo}"
