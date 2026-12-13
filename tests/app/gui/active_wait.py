"""창 활성을 요청하고 Qt가 그 창을 활성 창으로 처리할 때까지 기다리는 도우미 (#778).

`QWidget.isActiveWindow()`는 `QApplication.activeWindow()`가 아니어도 플랫폼 창이 활성이면 참이다.
Windows에서는 OS 포그라운드 창이 되는 것만으로 참이 되어, Qt가 `WindowActivate` · `FocusIn`을 처리하기
전에 기다림이 끝난다. 그 뒤에 보낸 키 · 초점 요청은 초점 객체가 없어 처리되지 않는다(#776).
그래서 Qt의 활성 창이 그 창이 된 것을 기다린다.
"""

from PySide6.QtWidgets import QApplication, QWidget
from pytestqt.qtbot import QtBot


def activate_and_wait(qtbot: QtBot, window: QWidget, timeout: int) -> None:
    """`window`에 활성을 요청하고 `QApplication.activeWindow()`가 그 창이 될 때까지 기다린다.

    활성 요청은 한 번만 보낸다. 시간 안에 활성이 되지 않으면 `qtbot.waitUntil`이 실패를 낸다.

    Args:
        window: 최상위 창 — `QApplication.activeWindow()`는 최상위 창을 돌려준다
        timeout: 기다릴 최대 시간(ms)
    """
    window.activateWindow()
    qtbot.waitUntil(lambda: QApplication.activeWindow() is window, timeout=timeout)
