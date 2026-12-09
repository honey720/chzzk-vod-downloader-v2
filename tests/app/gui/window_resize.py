"""최상위 창 크기를 바꾸고 창 시스템의 크기 알림까지 처리하는 테스트 도우미 (#780).

xcb에서 보이는 최상위 창에 `resize()`를 부르면 위젯 크기는 바로 바뀌고, X 서버의 ConfigureNotify(창 크기가
바뀌었다는 알림)는 늦게 온다. 앞 요청의 알림만 와 있을 때 이벤트를 처리하면 위젯이 앞 크기로 잠깐 돌아가고,
그 순간에 폭 · 글을 단언하면 테스트가 실패한다. `QGuiApplication.sync()`는 X 서버와 한 번 왕복해 이번 요청의
알림까지 받은 뒤 쌓인 이벤트를 처리하므로 위젯이 요청한 크기에서 멈춘다.

xcb가 아닌 플랫폼(Windows · macOS · offscreen)은 `sync()`가 왕복하지 않는다 — 이벤트를 처리하는 것과 같다.
"""

from PySide6.QtCore import QSize
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget


def resize_synced(widget: QWidget, *size: int | QSize) -> None:
    """`widget.resize(*size)` 뒤 창 시스템과 맞추고 이벤트를 처리한다.

    보이는 최상위 창의 크기를 바꾸고 바로 폭 · 레이아웃 · 글을 단언하는 자리에서 `resize()` 대신 부른다.
    인자는 `QWidget.resize`와 같다(폭 · 높이 또는 `QSize`). 바로 뒤에 `processEvents()`를 한 번 더 부르지 않는다 —
    두 번째 처리가 늦게 온 크기 알림을 받아 되돌림을 가리면, `sync()`를 빼도 테스트가 통과해 결함 주입이 아무것도
    재지 못한다(#780).
    """
    widget.resize(*size)
    QGuiApplication.sync()
    QApplication.processEvents()
