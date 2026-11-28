"""native 실행에서 테스트 창이 실제 커서를 덮지 않게 처음 보일 때 옮기는 도우미 (#667).

실제 커서(OS 커서) 아래에 테스트 창이 뜨면 OS가 아무 때나 그 자리로 Enter를 보내, hover가 합성 이동의
목표가 아니라 실제 커서 아래 위젯으로 옮겨 간다. Qt는 새 창을 화면 가운데에 띄우므로 커서가 가운데에
있으면 창이 매번 커서를 덮는다.

커서는 옮기지 않는다(`QCursor.pos()`로 읽기만 한다). 대신 창이 처음 보일 때(`QEvent.Show` — 네이티브 창이
화면에 나오기 전) 창을 커서를 덮지 않는 자리로 옮긴다. 창 크기는 바꾸지 않는다.

옮기지 않는 창:

- 테스트나 앱이 자리를 정한 창(`Qt.WA_Moved`) — 창 자리 저장 · 복원을 재는 테스트의 의도를 깨지 않는다
- 일반 창 · 대화상자가 아닌 것(팝업 · 툴팁 등), 최대화 · 전체 화면 창
- 화면이 좁아 커서를 피하면서 창 전체가 화면에 들어가는 자리가 없는 창 — 그 수는 `no_room`으로 센다
"""

from collections.abc import Mapping

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication, QWidget

from tests.qt_platform import NATIVE_SWITCH

# 창 프레임과 커서 사이에 두는 거리(px). 표시 전에 모르는 제목 표시줄 높이(macOS 약 28px)보다 커야
# 표시 뒤 프레임이 커서 쪽으로 자라도 덮지 않는다
CURSOR_GAP = 48
# 표시 전에 프레임 여백을 모를 때(`frameGeometry()` == `geometry()`) 창 높이에 더해 두는 제목 표시줄 몫(px).
# 테두리 없는 창(`FramelessWindowHint`)에는 더하지 않는다
TITLE_GUESS = 40
# 한 번 살펴본 창에 다는 동적 속성 이름 — 다시 보일 때(숨겼다 다시 보임)는 옮기지 않는다
SEEN_PROPERTY = "_cvdv2WindowOffCursorSeen"
# 옮기는 창 종류 — `windowType()`이 정확히 이 값일 때만
MOVABLE_TYPES = (Qt.WindowType.Window, Qt.WindowType.Dialog)


def window_off_cursor_wanted(environ: Mapping[str, str]) -> bool:
    """창을 실제 커서 밖으로 옮기는 필터를 걸지 정한다 — native 실행(`CVDV2_TEST_NATIVE=1`)에서만 건다."""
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

    커서의 오른쪽 · 왼쪽 · 아래 · 위 네 자리를 보고 지금 자리에서 가장 덜 움직이는 것을 고른다. 다른 축은
    지금 자리에서 `available` 안으로만 민다.

    Returns:
        새 왼쪽 위(프레임 기준). 들어가는 자리가 없으면 None
    """
    width, height = frame.width(), frame.height()
    same_x = _clamp(frame.x(), width, available.left(), available.right())
    same_y = _clamp(frame.y(), height, available.top(), available.bottom())
    candidates: list[QPoint] = []
    if same_y is not None:
        for x in (cursor.x() + CURSOR_GAP + 1, cursor.x() - CURSOR_GAP - width):
            if available.left() <= x and x + width - 1 <= available.right():
                candidates.append(QPoint(x, same_y))
    if same_x is not None:
        for y in (cursor.y() + CURSOR_GAP + 1, cursor.y() - CURSOR_GAP - height):
            if available.top() <= y and y + height - 1 <= available.bottom():
                candidates.append(QPoint(same_x, y))
    if not candidates:
        return None
    return min(candidates, key=lambda p: (p - frame.topLeft()).manhattanLength())


class WindowOffCursor(QObject):
    """앱 이벤트 필터 — 최상위 창이 처음 보일 때 실제 커서를 덮으면 덮지 않는 자리로 옮긴다.

    native 실행에서만 `QApplication`에 건다(`tests/app/gui/conftest.py`). 무엇을 했는지는 `take()`로 테스트마다
    꺼낸다 — `moved`(옮김) · `no_room`(자리가 없어 그대로 둠).
    """

    def __init__(self) -> None:
        """센 것이 비어 있는 필터를 만든다."""
        super().__init__()
        self._counts: dict[str, int] = {}

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt 재정의 이름
        """`QEvent.Show`를 받은 최상위 창을 살핀다. 이벤트는 막지 않는다."""
        if event.type() == QEvent.Type.Show and isinstance(watched, QWidget) and watched.isWindow():
            self._place(watched)
        return False

    def take(self) -> dict[str, int]:
        """지금까지 센 것을 돌려주고 비운다."""
        counts, self._counts = self._counts, {}
        return counts

    def _place(self, window: QWidget) -> None:
        if window.property(SEEN_PROPERTY):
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
        frame = window.frameGeometry()
        frameless = bool(window.windowFlags() & Qt.WindowType.FramelessWindowHint)
        if frame == window.geometry() and not frameless:
            frame = QRect(frame.topLeft(), frame.size() + QSize(0, TITLE_GUESS))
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


# 필터를 건 Qt 앱 — 앱은 프로세스에 하나라 앱마다 한 번만 건다
_FILTERED: list[tuple[QApplication, WindowOffCursor]] = []


def installed_on(app: QApplication) -> WindowOffCursor | None:
    """`app`에 건 필터 — 걸지 않았으면 None."""
    for filtered, keeper in _FILTERED:
        if filtered is app:
            return keeper
    return None


def install_once(app: QApplication) -> WindowOffCursor:
    """`app`에 필터를 한 번만 걸고 그 필터를 돌려준다. 이미 걸었으면 그 필터를 돌려준다."""
    keeper = installed_on(app)
    if keeper is None:
        keeper = WindowOffCursor()
        app.installEventFilter(keeper)
        _FILTERED.append((app, keeper))
    return keeper
