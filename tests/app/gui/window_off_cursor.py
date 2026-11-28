"""native 실행에서 테스트 창이 실제 커서를 덮지 않게 처음 띄우기 전에 자리를 정하는 도우미 (#667).

실제 커서(OS 커서) 아래에 테스트 창이 뜨면 OS가 그 자리로 Enter를 보내, hover가 합성 이동의 목표가 아니라
실제 커서 아래 위젯으로 옮겨 간다. Qt는 자리를 정하지 않은 새 창을 화면 가운데에 띄우므로 커서가 가운데에
있으면 창이 매번 커서를 덮는다.

커서는 옮기지 않는다(`QCursor.pos()`로 읽기만 한다). 대신 창을 처음 띄우는 호출(`QWidget.show` ·
`QDialog.open`) 직전에, Qt가 놓을 자리가 커서를 덮으면 창을 커서를 덮지 않는 자리로 옮긴다. 창 크기는
바꾸지 않는다. Windows native 실행에서 확인한 두 가지 때문에 이 때와 방법을 골랐다.

- 네이티브 창이 만들어진 뒤(`QEvent.Show` 때)에 옮기면 늦다 — Windows는 옮긴 뒤에도 처음 자리에서 받은
  Enter를 보내, 커서가 창 밖인데 옮긴 창 좌표로 환산한 커서 자리의 위젯이 hover가 된다
- 앱 전체에 Python 이벤트 필터(`QApplication.installEventFilter`)를 걸면 아무것도 하지 않는 필터여도
  `tests/app/gui/test_card_state_matrix.py`가 힙 손상(0xc0000374)으로 죽는다

창을 띄운 뒤 테스트가 창을 넓히는 일이 많다(왼쪽 위는 그대로). 그래서 커서 오른쪽 · 아래 자리를 먼저 고른다
— 창이 오른쪽 · 아래로 자라도 커서에서 멀어진다.

옮기지 않는 창:

- 테스트나 앱이 자리를 정한 창(`Qt.WA_Moved`) — 창 자리 저장 · 복원을 재는 테스트의 의도를 깨지 않는다
- 일반 창 · 대화상자가 아닌 것(팝업 · 툴팁 등), 최대화 · 전체 화면 창, 한 번 띄운 적이 있는 창
- 화면이 좁아 커서를 피하면서 창 전체가 화면에 들어가는 자리가 없는 창 — 그 수는 `no_room`으로 센다
"""

from collections.abc import Callable, Mapping
from typing import Any

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QWidget

from tests.qt_platform import NATIVE_SWITCH

# 창 프레임과 커서 사이에 두는 거리(px). 띄우기 전에 모르는 제목 표시줄 높이(macOS 약 28px)보다 커야
# 띄운 뒤 프레임이 커서 쪽으로 자라도 덮지 않는다
CURSOR_GAP = 48
# 띄우기 전에 프레임 여백을 모를 때(`frameGeometry()` == `geometry()`) 창 위에 더해 두는 제목 표시줄 몫(px).
# 테두리 없는 창(`FramelessWindowHint`)에는 더하지 않는다
TITLE_GUESS = 40
# 한 번 살펴본 창에 다는 동적 속성 이름 — 다시 띄울 때(숨겼다 다시 보임)는 옮기지 않는다
SEEN_PROPERTY = "_cvdv2WindowOffCursorSeen"
# 옮기는 창 종류 — `windowType()`이 정확히 이 값일 때만
MOVABLE_TYPES = (Qt.WindowType.Window, Qt.WindowType.Dialog)


def window_off_cursor_wanted(environ: Mapping[str, str]) -> bool:
    """창을 실제 커서 밖으로 옮길지 정한다 — native 실행(`CVDV2_TEST_NATIVE=1`)에서만 옮긴다."""
    return environ.get(NATIVE_SWITCH) == "1"


def covers(frame: QRect, cursor: QPoint) -> bool:
    """`frame`을 `CURSOR_GAP`만큼 넓힌 사각형이 `cursor`를 담는지 본다."""
    return frame.adjusted(-CURSOR_GAP, -CURSOR_GAP, CURSOR_GAP, CURSOR_GAP).contains(cursor)


def _clamp(start: int, length: int, low: int, high: int) -> int | None:
    """`[start, start + length)`를 `[low, high]` 안으로 민 시작점 — 길이가 넘치면 None."""
    if length > high - low + 1:
        return None
    return max(low, min(start, high - length + 1))


def spot_off_cursor(frame: QRect, cursor: QPoint, available: QRect) -> QPoint | None:
    """창 프레임을 커서에서 `CURSOR_GAP` 넘게 떨어뜨리고 `available` 안에 다 들어가는 왼쪽 위 자리를 찾는다.

    커서의 오른쪽 · 아래 · 왼쪽 · 위 차례로 보고 처음 들어가는 자리를 고른다. 다른 축은 지금 자리에서
    `available` 안으로만 민다.

    Returns:
        새 왼쪽 위(프레임 기준). 들어가는 자리가 없으면 None
    """
    width, height = frame.width(), frame.height()
    same_x = _clamp(frame.x(), width, available.left(), available.right())
    same_y = _clamp(frame.y(), height, available.top(), available.bottom())
    right = QPoint(cursor.x() + CURSOR_GAP + 1, same_y) if same_y is not None else None
    below = QPoint(same_x, cursor.y() + CURSOR_GAP + 1) if same_x is not None else None
    left = QPoint(cursor.x() - CURSOR_GAP - width, same_y) if same_y is not None else None
    above = QPoint(same_x, cursor.y() - CURSOR_GAP - height) if same_x is not None else None
    for spot in (right, below, left, above):
        if spot is not None and available.contains(QRect(spot, frame.size())):
            return spot
    return None


def _first_show_size(window: QWidget) -> QSize:
    """첫 `show()` 뒤의 클라이언트 크기를 어림한다.

    크기를 정하지 않은 창(`Qt.WA_Resized` 없음)은 Qt가 첫 `show()`에서 `adjustSize()`로 `sizeHint()`에 맞춘다.
    그래서 지금 크기와 `sizeHint()` 중 큰 쪽으로 잡는다. 스타일이 크기에 들어가게 먼저 polish한다(Qt도 첫
    `show()`에서 한다).
    """
    if window.testAttribute(Qt.WidgetAttribute.WA_Resized):
        return window.size()
    window.ensurePolished()
    return window.size().expandedTo(window.sizeHint())


def expected_frame(window: QWidget) -> QRect:
    """`window`를 지금 띄우면 Qt가 놓을 프레임 사각형.

    네이티브 창이 이미 있으면(`winId()`를 불렀음) 그 자리 그대로다. 없으면 Qt가 자리를 정하지 않은 창을 놓는
    규칙을 따른다 — 부모가 있는 대화상자는 부모 창 가운데, 그 밖은 창이 놓일 화면 작업 영역의 가운데에
    클라이언트 사각형을 둔다. 크기는 첫 `show()` 뒤의 크기다(`_first_show_size`). 프레임 여백을 모르면 위에
    `TITLE_GUESS`를 더한다.
    """
    frameless = bool(window.windowFlags() & Qt.WindowType.FramelessWindowHint)
    if window.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
        frame = window.frameGeometry()
        if frame != window.geometry() or frameless:
            return frame
        client = frame
    else:
        client = QRect(QPoint(0, 0), _first_show_size(window))
        parent = window.parentWidget()
        if parent is not None:
            client.moveCenter(parent.window().frameGeometry().center())
        else:
            client.moveCenter(window.screen().availableGeometry().center())
    if frameless:
        return client
    return client.adjusted(0, -TITLE_GUESS, 0, 0)


class WindowOffCursor:
    """창을 처음 띄우기 직전에 Qt가 놓을 자리가 실제 커서를 덮으면 덮지 않는 자리로 옮긴다.

    native 실행에서만 `QWidget.show` · `QDialog.open`을 감싸 쓴다(`tests/app/gui/conftest.py`). 무엇을 했는지는
    `take()`로 테스트마다 꺼낸다 — `moved`(옮김) · `no_room`(자리가 없어 그대로 둠).
    """

    def __init__(self) -> None:
        """센 것이 비어 있는 도우미를 만든다."""
        self._counts: dict[str, int] = {}

    def wrap(self, show: Callable[..., Any]) -> Callable[..., Any]:
        """원래 `show`(또는 `open`) 앞에서 `before_show`를 부르는 함수를 돌려준다."""

        def shown_off_cursor(widget: QWidget, *args: Any, **kwargs: Any) -> Any:
            self.before_show(widget)
            return show(widget, *args, **kwargs)

        return shown_off_cursor

    def take(self) -> dict[str, int]:
        """지금까지 센 것을 돌려주고 비운다."""
        counts, self._counts = self._counts, {}
        return counts

    def before_show(self, window: QWidget) -> None:
        """`window`를 처음 띄우기 직전에 부른다 — 옮길 창이면 옮긴다."""
        if not window.isWindow() or window.isVisible() or window.property(SEEN_PROPERTY):
            return
        window.setProperty(SEEN_PROPERTY, True)
        if window.windowType() not in MOVABLE_TYPES or window.testAttribute(
            Qt.WidgetAttribute.WA_Moved
        ):
            return
        if window.windowState() & (
            Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen
        ):
            return
        frame = expected_frame(window)
        cursor = QCursor.pos()
        if not covers(frame, cursor):
            return
        spot = spot_off_cursor(frame, cursor, window.screen().availableGeometry())
        if spot is None:
            self._count("no_room")
            return
        window.move(spot)
        self._count("moved")

    def _count(self, kind: str) -> None:
        self._counts[kind] = self._counts.get(kind, 0) + 1
