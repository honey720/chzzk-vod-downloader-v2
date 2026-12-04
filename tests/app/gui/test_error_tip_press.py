"""오류 말풍선(`ErrorTip`)을 누른 클릭이 아래에 겹친 위젯으로 가지 않는지 재는 테스트 (#713).

공용 부품 하나(`ErrorTip`)를 쓰는 자리마다 한 번씩 잰다 — 부품만 띄운 창(콤보박스 위) · URL 등록 오류(상태 필터
드롭다운 위) · 파일명 템플릿 오류(토큰 칩 위). 누름은 창(QWindow)에 보내는 합성 누름이다(`error_tip_helpers`).
"""

from collections.abc import Callable

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QVBoxLayout, QWidget
from pytestqt.qtbot import QtBot

from app.views.dialog import SettingDialog
from app.views.mainWindow import VodDownloader
from app.widgets.tip_bubble import ErrorTip
from tests.app.gui.error_tip_helpers import PressCounter, bubble_point_over, click_window_at_global
from tests.app.gui.test_name_template_row import opened  # noqa: F401 — 픽스처
from tests.app.gui.test_register_error_line import _press_enter, window  # noqa: F401 — 픽스처

# 설정 창을 활성으로 만드는 테스트가 있다 — 실제 화면 병렬 실행에서는 건너뛴다(#523)
pytestmark = pytest.mark.os_window

WAIT_MS = 3000  # 말풍선 · 창을 기다리는 한도(ms)
POPUP_GUARD_MS = 300  # 잘못 열린 메뉴를 닫는 때(ms) — 메뉴가 실행 루프를 막아 테스트가 멈추지 않게


def _close_popup_later() -> None:
    """잘못 열린 팝업(메뉴 · 콤보박스 목록)을 잠시 뒤 닫는다 — 열렸는지는 테스트가 따로 센다."""

    def close() -> None:
        popup = QApplication.activePopupWidget()
        if popup is not None:
            popup.close()

    QTimer.singleShot(POPUP_GUARD_MS, close)


@pytest.mark.parametrize("sticky", [False, True], ids=["follows-focus", "sticky"])
def test_pressing_the_bubble_over_a_combo_box_does_not_open_it(qtbot: QtBot, sticky: bool) -> None:
    """콤보박스 위에 뜬 오류 말풍선을 누르면 말풍선이 닫히고 콤보박스 목록이 열리지 않으며 값이 그대로여야 한다.

    입력 칸 바로 아래 콤보박스(항목 "a" · "b", 고름 0), 오류 "잘못된 주소" → 겹친 자리 누름
    -> isShowing 거짓 · 콤보박스 누름 0 · 목록 안 보임 · 고름 0
    """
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


def test_pressing_the_url_error_over_the_filter_dropdown_does_not_open_it(
    window: VodDownloader,  # noqa: F811
) -> None:
    """상태 필터 드롭다운 위에 뜬 URL 등록 오류 말풍선을 누르면 말풍선이 닫히고 메뉴가 열리지 않으며 값이 그대로여야 한다.

    빈 칸 Enter(드롭다운 줄 모드 — 칩 숨음) → 말풍선과 드롭다운이 겹친 자리 누름
    -> isShowing 거짓 · 드롭다운 누름 0 · 메뉴 aboutToShow 0 · 드롭다운 글 그대로
    """
    _press_enter(window, "")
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
