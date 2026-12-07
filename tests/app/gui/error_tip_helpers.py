"""오류 말풍선(`ErrorTip`) 누름 테스트가 함께 쓰는 도우미 (#713).

누름은 모두 창(QWindow)에 보내는 합성 누름이다 — 실제 입력이 지나가는 자리이고, 실기 커서를 옮기지 않는다
(safety 규칙). 위젯에 바로 보내면 창의 이벤트 필터와 「그 자리의 위젯 찾기」를 건너뛴다.
"""

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from app.widgets.tip_bubble import ErrorTip


class PressCounter(QObject):
    """한 위젯에 오는 마우스 누름 · 뗌 · 두 번 누름을 센다 — 이벤트는 그대로 흘려 보낸다."""

    KINDS = (
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseButtonRelease,
        QEvent.Type.MouseButtonDblClick,
    )  # 세는 이벤트 종류

    def __init__(self, widget: QWidget) -> None:
        super().__init__(widget)
        self.count = 0  # 누름 수
        self.events = 0  # 누름 · 뗌 · 두 번 누름 수
        widget.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() in self.KINDS:
            self.events += 1
            if event.type() == QEvent.Type.MouseButtonPress:
                self.count += 1
        return False


def _global(widget: QWidget) -> QRect:
    return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())


def bubble_body(tip: ErrorTip) -> QRect:
    """말풍선 몸통 사각형(전역) — 그림자 · 꼬리 자리를 뺀 글 상자."""
    bubble = tip.bubble()
    assert bubble is not None and bubble.isVisible(), "전제: 말풍선이 보인다"
    return bubble.bodyRect().toRect().translated(bubble.mapToGlobal(QPoint(0, 0)))


def bubble_point_over(tip: ErrorTip, widget: QWidget) -> QPoint:
    """말풍선 몸통과 `widget`이 겹친 사각형의 가운데(전역) — 겹치지 않으면 테스트 전제가 깨진 것이다."""
    assert widget.isVisible(), "전제: 아래 위젯이 보인다"
    overlap = bubble_body(tip).intersected(_global(widget))
    assert not overlap.isEmpty(), "전제: 말풍선이 아래 위젯 위에 겹쳐 떴다"
    return overlap.center()


def click_window_at_global(window: QWidget, point: QPoint) -> None:
    """창의 그 전역 점을 창(QWindow)에 합성 누름으로 누른다."""
    QTest.mouseClick(
        window.windowHandle(),
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        window.mapFromGlobal(point),
    )
    QApplication.processEvents()


def click_bubble(window: QWidget, tip: ErrorTip) -> None:
    """말풍선 몸통 가운데를 창에 합성 누름으로 누른다."""
    click_window_at_global(window, bubble_body(tip).center())
