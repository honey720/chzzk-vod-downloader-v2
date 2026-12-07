"""앱 모달 창이 떠 있을 때 「사용자가 다른 창으로 옮겨 감」을 흉내 내는 도우미 (#672).

카드 편집 창 · 구간 창은 앱 모달로 뜬다. 앱 모달 창이 떠 있으면 Qt는 같은 앱의 다른 최상위 창을 모달에
막힌 창으로 보고, Windows native 실행에서는 그 창이 활성이 되지 못한다(부모 없는 `QWidget` · `Qt.Tool` 창
모두 `activateWindow()`가 무시된다).

그래서 다른 창을 대화상자의 자식 최상위 창(`Qt.Window`)으로 띄운다. 모달 창의 자식은 그 모달에 막히지
않으므로 Windows · macOS 모두 활성이 되고, 대화상자는 `WindowDeactivate` · `ActivationChange`만 받는다 —
다른 앱으로 옮겨 갈 때처럼 모달에 막히지 않고 비활성만 된다. 다른 창도 `ApplicationModal`로 띄우면 활성은
되지만 대화상자가 `WindowBlocked`까지 받아 막힌 창이 되므로 쓰지 않는다.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget


def activate_other_window(dialog: QWidget) -> QWidget:
    """대화상자가 막지 않는 다른 최상위 창을 띄워 활성을 요청하고 그 창을 돌려준다.

    활성이 될 때까지 기다리지 않는다 — 부르는 쪽이 재려는 조건으로 기다린다. 다 쓴 뒤 부르는 쪽이
    `hide()` · `deleteLater()`로 치운다(대화상자가 먼저 지워지면 자식이라 함께 지워진다).

    Args:
        dialog: 앱 모달로 떠 있는 대화상자 — 그 위젯이 든 창의 자식으로 띄운다
    """
    other = QWidget(dialog.window(), Qt.WindowType.Window)
    other.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, False)
    other.resize(120, 80)
    other.show()
    other.activateWindow()
    return other
