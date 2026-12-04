"""헤더바 상태 필터 선택 칸을 실제 배선으로 고르는 도우미 (#710).

칩을 누르던 테스트(`filterChips[key].click()`)가 쓴다. 선택 칸 메뉴를 연 뒤 그 줄의 항목을 고른다 — 메뉴
`triggered` → 선택 칸 `activated` → 뷰모델 `setFilter`를 그대로 탄다(핸들러를 직접 부르지 않는다).
"""

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from app.viewmodels.card_order import FILTER_KEYS

ACTIVE_WAIT_MS = 3000  # 메뉴를 닫은 뒤 창이 다시 활성이 되기를 기다리는 한도(ms)
ACTIVE_STEP_MS = 10  # 창 활성을 다시 보는 간격(ms)


def pick_status(window: QWidget, key: str) -> None:
    """상태 필터 메뉴를 열어 `key` 줄을 고르고 메뉴를 닫는다.

    열기 전에 창이 활성이었으면 닫은 뒤에도 활성으로 둔다 — macOS offscreen은 팝업이 닫혀도 활성을 창에 돌려주지
    않는다(활성 창 없음). Linux offscreen · macOS 실제 화면은 돌려준다.
    """
    combo = window.statusFilter
    was_active = window.isActiveWindow()
    combo.showPopup()
    QApplication.processEvents()
    menu = combo.menuWidget
    assert menu.isVisible(), "전제: 상태 필터 메뉴가 열렸다"
    row = FILTER_KEYS.index(key)
    next(action for action in menu.choices() if action.data() == row).trigger()
    menu.hide()
    QApplication.processEvents()
    if was_active and not window.isActiveWindow():
        window.activateWindow()
        for _ in range(ACTIVE_WAIT_MS // ACTIVE_STEP_MS):
            if window.isActiveWindow():
                break
            QTest.qWait(ACTIVE_STEP_MS)
        assert window.isActiveWindow(), "전제: 메뉴를 닫은 뒤 창이 다시 활성이다"


def status_counts(window: QWidget) -> dict[str, int]:
    """상태 필터 줄마다 글 끝의 숫자 — 「이름 N」의 N."""
    combo = window.statusFilter
    return {
        combo.keyAt(row): int(combo.itemText(row).rsplit(" ", 1)[1]) for row in range(combo.count())
    }
