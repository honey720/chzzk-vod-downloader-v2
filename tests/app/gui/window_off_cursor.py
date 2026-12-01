"""native 실행에서 테스트 창이 실제 커서를 덮지 않게 처음 띄우기 전과 키우기 전에 자리를 정하는 도우미 (#667).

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

처음 뜰 때는 커서를 덮지 않던 창도 커지면 덮을 수 있다. 그래서 보이는 창을 키우는 호출(`QWidget.resize`) 직전에도
키운 뒤의 프레임이 커서를 덮는지 보고, 덮으면 먼저 옮긴다. macOS는 화면보다 큰 창을 화면 크기로 줄이므로 키운
프레임을 작업 영역 크기로 줄여 센다 — 줄이지 않으면 실제로는 들어가는 자리를 없다고 본다. macOS는 커지며 아래가
작업 영역을 넘는 창을 위로 밀기도 하므로 민 자리로 센다(세로만). Windows는 밀지 않는다. 줄어드는 호출과 C++
안에서 부르는 `resize`(`adjustSize` 등), `setGeometry`는 보지 않는다.

옮기지 않는 창:

- 테스트나 앱이 자리를 정한 창(`Qt.WA_Moved`) — 창 자리 저장 · 복원을 재는 테스트의 의도를 깨지 않는다. 이
  도우미가 옮긴 자리에 그대로 있는 창은 자리를 정한 창으로 치지 않는다(키울 때 다시 옮긴다). 도우미가 옮긴 뒤
  테스트나 앱이 Python에서 `move` · `setGeometry`를 부르면 같은 좌표여도 자리를 정한 창이다(#681). 도우미가 옮긴
  창을 macOS가 커질 때 민 자리도 도우미의 자리다
- 일반 창 · 대화상자가 아닌 것(팝업 · 툴팁 등), 최대화 · 전체 화면 창, 숨겼다 다시 띄우는 창
- 화면이 좁아 커서를 피하면서 창 전체가 화면에 들어가는 자리가 없는 창 — 그 수는 `no_room`(키울 때는
  `grow_no_room`)으로 센다

키우려는데 자리가 없어 그대로 둔 창(`grow_no_room`)은 커서를 덮은 채로 남으므로, OS가 그 창에 보낸 Enter · Leave를
버린다(`OsHoverFilter`, #681). 필터는 그 창의 `QWindow` 하나에만 걸고, 뒤에 커서를 덮지 않게 커지거나 옮겨지면
뗀다. 처음 띄울 때 자리가 없던 창(`no_room`)에는 걸지 않는다. 합성 이동(`QTest.mouseMove`)은 Enter가 아니라 이동
이벤트라 그대로 간다. 앱이 `QCursor.pos()`로 호버를 다시 맞추는 길은 이벤트가 아니라 필터에 걸리지 않으므로,
필터가 걸린 창에서는 포인터 밑 위젯을 없다고 본다(`pointer_outside_filtered`).
"""

import sys
from collections.abc import Callable, Mapping
from typing import Any

import shiboken6
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QCursor, QWindow
from PySide6.QtWidgets import QApplication, QWidget

from tests.qt_platform import NATIVE_SWITCH

# 창 프레임과 커서 사이에 두는 거리(px). 띄우기 전에 모르는 제목 표시줄 높이(macOS 약 28px)보다 커야
# 띄운 뒤 프레임이 커서 쪽으로 자라도 덮지 않는다
CURSOR_GAP = 48
# 띄우기 전에 프레임 여백을 모를 때(`frameGeometry()` == `geometry()`) 창 위에 더해 두는 제목 표시줄 몫(px).
# 테두리 없는 창(`FramelessWindowHint`)에는 더하지 않는다
TITLE_GUESS = 40
# 한 번 살펴본 창에 다는 동적 속성 이름 — 다시 띄울 때(숨겼다 다시 보임)는 옮기지 않는다
SEEN_PROPERTY = "_cvdv2WindowOffCursorSeen"
# `OsHoverFilter`가 버리는 이벤트 — OS가 보낸(자발적) 것만
OS_HOVER_EVENTS = (QEvent.Type.Enter, QEvent.Type.Leave)
# 도우미가 옮긴 자리(`QPoint`)를 창에 다는 동적 속성 이름 — 테스트가 정한 자리와 가른다
SPOT_PROPERTY = "_cvdv2WindowOffCursorSpot"
# 도우미가 옮긴 창을 macOS가 커질 때 민 자리(`QPoint`)를 창에 다는 동적 속성 이름
PUSHED_PROPERTY = "_cvdv2WindowOffCursorPushed"
# 옮기는 창 종류 — `windowType()`이 정확히 이 값일 때만
MOVABLE_TYPES = (Qt.WindowType.Window, Qt.WindowType.Dialog)


def window_off_cursor_wanted(environ: Mapping[str, str]) -> bool:
    """창을 실제 커서 밖으로 옮길지 정한다 — native 실행(`CVDV2_TEST_NATIVE=1`)에서만 옮긴다."""
    return environ.get(NATIVE_SWITCH) == "1"


def pushes_grown_windows() -> bool:
    """OS가 커지며 작업 영역 아래로 넘는 창을 위로 미는지 본다 — macOS만 민다."""
    return sys.platform == "darwin"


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


def _client_after(window: QWidget, size: QSize) -> QSize:
    """`resize(size)` 뒤의 클라이언트 크기 — 요청을 창의 최소 · 최대 크기로 줄인 값."""
    return size.boundedTo(window.maximumSize()).expandedTo(window.minimumSize())


def grown_frame(window: QWidget, size: QSize) -> QRect:
    """보이는 `window`에 `resize(size)`를 부르면 될 프레임 사각형.

    왼쪽 위는 그대로다. 클라이언트 크기는 창의 최소 · 최대 크기로, 프레임 크기는 작업 영역 크기로 줄여 센다
    (macOS는 화면보다 큰 창을 화면 크기로 줄인다). 창의 최소 크기에 프레임 여백을 더한 것보다 작게는 줄이지
    않는다(#681). macOS에서 아래가 작업 영역을 넘으면 세로만 작업 영역 안으로 민다 — 작업 영역보다 높으면 위를
    맞춘다. 가로는 넘쳐도 밀지 않는다.
    """
    frame = window.frameGeometry()
    margins = frame.size() - window.size()
    grown = _client_after(window, size) + margins
    available = window.screen().availableGeometry()
    fitted = grown.boundedTo(available.size()).expandedTo(window.minimumSize() + margins)
    result = QRect(frame.topLeft(), fitted)
    if pushes_grown_windows() and result.bottom() > available.bottom():
        result.moveBottom(available.bottom())
        result.moveTop(max(result.top(), available.top()))
    return result


def _placed_by_others(window: QWidget) -> bool:
    """테스트나 앱이 자리를 정한 창인지 본다 — 도우미가 옮긴 자리나 거기서 macOS가 민 자리에 있으면 아니다."""
    if not window.testAttribute(Qt.WidgetAttribute.WA_Moved):
        return False
    return window.pos() not in (window.property(SPOT_PROPERTY), window.property(PUSHED_PROPERTY))


def _not_movable(window: QWidget) -> str | None:
    """종류 · 자리 · 상태로 보아 옮기면 안 되는 까닭 — 옮겨도 되면 None."""
    if window.windowType() not in MOVABLE_TYPES:
        return "type"
    if _placed_by_others(window):
        return "placed_by_others"
    if window.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen):
        return "window_state"
    return None


class OsHoverFilter(QObject):
    """OS가 보낸 Enter · Leave를 버리는 창 하나의 이벤트 필터 (#681).

    Qt가 위젯에 넘기는 Enter · Leave는 `spontaneous()`가 거짓이라 위젯에서는 가를 수 없다. 그래서 OS 이벤트가
    처음 닿는 `QWindow`에 건다. 그 `QWindow`의 자식이라 네이티브 창이 사라질 때 함께 사라진다.
    """

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt 이름
        """자발적 Enter · Leave면 True(버림), 그 밖은 False."""
        return event.type() in OS_HOVER_EVENTS and event.spontaneous()


def os_hover_filter(handle: QWindow) -> OsHoverFilter | None:
    """`handle`에 걸린 `OsHoverFilter` — 없으면 None."""
    return handle.findChild(OsHoverFilter, options=Qt.FindChildOption.FindDirectChildrenOnly)


def _drop_os_hover(window: QWidget, drop: bool) -> None:
    """`window`에 OS Enter · Leave를 버리는 필터를 걸거나 뗀다 — 이미 그 상태면 그대로 둔다."""
    handle = window.windowHandle()
    if handle is None:
        return
    found = os_hover_filter(handle)
    if drop and found is None:
        handle.installEventFilter(OsHoverFilter(handle))
    elif not drop and found is not None:
        handle.removeEventFilter(found)
        found.setParent(None)
        found.deleteLater()


def pointer_outside_filtered(
    under_pointer: Callable[[], QWidget | None],
) -> Callable[[], QWidget | None]:
    """`under_pointer`가 OS 호버를 버리는 창의 위젯을 돌려주면 None으로 바꾸는 함수를 돌려준다.

    공용 픽스처가 앱의 `widget_under_pointer`를 감싼다. 테스트가 뒤에 스스로 갈아 끼우면 그것이 쓰인다.
    """

    def under_pointer_outside_filtered() -> QWidget | None:
        widget = under_pointer()
        handle = widget.window().windowHandle() if widget is not None else None
        if handle is not None and os_hover_filter(handle) is not None:
            return None
        return widget

    return under_pointer_outside_filtered


def covering_windows() -> int:
    """실제 커서를 프레임 안에 담은 보이는 창(일반 창 · 대화상자) 수.

    `QWidget.frameGeometry()`는 OS가 창을 민 직후에 낡은 값이라 `QWindow`의 프레임으로 본다.
    """
    cursor = QCursor.pos()
    count = 0
    for window in QApplication.topLevelWidgets():
        if not shiboken6.isValid(window) or not window.isVisible():
            continue
        handle = window.windowHandle()
        if handle is None or window.windowType() not in MOVABLE_TYPES:
            continue
        count += handle.frameGeometry().contains(cursor)
    return count


class WindowOffCursor:
    """창을 처음 띄우기 직전과 키우기 직전에 창이 실제 커서를 덮게 되면 덮지 않는 자리로 옮긴다.

    native 실행에서만 `QWidget.show` · `QDialog.open` · `QWidget.resize` · `QWidget.move` ·
    `QWidget.setGeometry`를 감싸 쓴다(`tests/app/gui/conftest.py`). 무엇을 했는지는 `take()`로 테스트마다 꺼낸다 — 띄울 때 `moved`(옮김) ·
    `no_room`(자리가 없어 그대로 둠), 키울 때 `grow_moved` · `grow_no_room`. 커지지만 옮기면 안 되는 창이라 보지
    않은 수는 `take_skipped()`로 까닭별로 꺼낸다 — `type` · `placed_by_others` · `window_state`.
    """

    def __init__(self) -> None:
        """센 것이 비어 있는 도우미를 만든다."""
        self._counts: dict[str, int] = {}
        self._skipped: dict[str, int] = {}

    def wrap(self, show: Callable[..., Any]) -> Callable[..., Any]:
        """원래 `show`(또는 `open`) 앞에서 `before_show`를 부르는 함수를 돌려준다."""

        def shown_off_cursor(widget: QWidget, *args: Any, **kwargs: Any) -> Any:
            self.before_show(widget)
            return show(widget, *args, **kwargs)

        return shown_off_cursor

    def wrap_resize(self, resize: Callable[..., Any]) -> Callable[..., Any]:
        """원래 `resize` 앞에서 `before_resize`를, 뒤에서 `_remember_push`를 부르는 함수를 돌려준다."""

        def resized_off_cursor(widget: QWidget, *args: Any) -> Any:
            self.before_resize(widget, QSize(*args))
            owned = widget.property(SPOT_PROPERTY) is not None and not _placed_by_others(widget)
            result = resize(widget, *args)
            if owned:
                self._remember_push(widget)
            return result

        return resized_off_cursor

    def wrap_place(self, place: Callable[..., Any]) -> Callable[..., Any]:
        """원래 `move`(또는 `setGeometry`) 앞에서 도우미가 옮긴 자리라는 표시를 지우는 함수를 돌려준다.

        도우미도 `move`로 옮기지만 표시는 옮긴 뒤에 달아 남는다. OS Enter · Leave를 버리던 창이 커서를 덮지 않는
        자리로 가면 필터도 뗀다 — 자리를 정한 창은 뒤에 커져도 보지 않아 그때는 뗄 수 없다.
        """

        def placed_by_caller(widget: QWidget, *args: Any) -> Any:
            if widget.property(SPOT_PROPERTY) is not None:
                widget.setProperty(SPOT_PROPERTY, None)
                widget.setProperty(PUSHED_PROPERTY, None)
            result = place(widget, *args)
            handle = widget.windowHandle()
            if handle is not None and os_hover_filter(handle) is not None:
                _drop_os_hover(widget, covers(widget.frameGeometry(), QCursor.pos()))
            return result

        return placed_by_caller

    def take(self) -> dict[str, int]:
        """지금까지 센 것을 돌려주고 비운다."""
        counts, self._counts = self._counts, {}
        return counts

    def take_skipped(self) -> dict[str, int]:
        """키울 때 보지 않은 까닭별 수를 돌려주고 비운다."""
        skipped, self._skipped = self._skipped, {}
        return skipped

    def before_show(self, window: QWidget) -> None:
        """`window`를 처음 띄우기 직전에 부른다 — 옮길 창이면 옮긴다."""
        if not window.isWindow() or window.isVisible() or window.property(SEEN_PROPERTY):
            return
        window.setProperty(SEEN_PROPERTY, True)
        if _not_movable(window) is None:
            self._keep_off(window, expected_frame(window), "")

    def before_resize(self, window: QWidget, size: QSize) -> None:
        """`window`에 `resize(size)`를 부르기 직전에 부른다 — 보이는 창이 커지면 옮길지 본다."""
        if not window.isWindow() or not window.isVisible():
            return
        client = _client_after(window, size)
        if client.boundedTo(window.size()) == client:
            return
        why = _not_movable(window)
        if why is not None:
            self._skipped[why] = self._skipped.get(why, 0) + 1
            return
        fits = self._keep_off(window, grown_frame(window, size), "grow_")
        _drop_os_hover(window, not fits)

    def _keep_off(self, window: QWidget, frame: QRect, prefix: str) -> bool:
        """`frame`이 커서를 덮으면 `window`를 덮지 않는 자리로 옮기고 센다.

        Returns:
            창이 커서를 덮지 않게 됐는지 — 자리가 없어 그대로 뒀으면 False
        """
        cursor = QCursor.pos()
        if not covers(frame, cursor):
            return True
        spot = spot_off_cursor(frame, cursor, window.screen().availableGeometry())
        if spot is None:
            self._count(f"{prefix}no_room")
            return False
        window.move(spot)
        window.setProperty(SPOT_PROPERTY, spot)
        window.setProperty(PUSHED_PROPERTY, None)
        self._count(f"{prefix}moved")
        return True

    def _remember_push(self, window: QWidget) -> None:
        """도우미가 옮긴 창을 macOS가 커질 때 민 자리를 기억한다 — 다음에 키울 때도 도우미의 자리다.

        `QWidget.pos()`는 이벤트를 처리한 뒤에야 민 자리로 바뀐다. 그래서 `QWindow`의 프레임에서 읽고, 지금의
        `pos()`도 함께 도우미의 자리로 둔다. `resize` 도중 테스트나 앱이 자리를 정했으면 기억하지 않는다.
        """
        handle = window.windowHandle()
        if not pushes_grown_windows() or handle is None or window.property(SPOT_PROPERTY) is None:
            return
        pushed = handle.frameGeometry().topLeft()
        if pushed != window.pos():
            window.setProperty(SPOT_PROPERTY, window.pos())
            window.setProperty(PUSHED_PROPERTY, pushed)

    def _count(self, kind: str) -> None:
        self._counts[kind] = self._counts.get(kind, 0) + 1
