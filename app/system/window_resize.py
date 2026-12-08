"""사용자가 창 가장자리를 끌어 크기를 바꾸는 중인지 알린다 — 플랫폼 갈래는 이 모듈 한 곳에 둔다.

창 크기를 끄는 동안 목록은 화면 밖 카드의 배치를 미루고 카드 hover를 끈다. 그러려면 끌기가 언제
시작하고 끝나는지 알아야 하는데, 그것을 아는 방법은 OS마다 다르다(SPEC §8.4 — 한 OS의 API를 분기 없이
부르지 않는다).

- Windows(Qt 플랫폼 `windows`): 창 관리자의 크기 조절 루프가 시작 · 끝에 `WM_ENTERSIZEMOVE` · `WM_EXITSIZEMOVE`를 보낸다.
  최대화 · 화면 가장자리 붙이기 · 앱이 부른 `resize()`는 루프를 거치지 않아 끌기로 치지 않는다.
  제목 줄로 창을 옮길 때도 같은 루프가 돌지만 크기가 바뀌지 않으므로 미룬 배치가 없다.
- 그 밖(macOS · Linux, 화면 없는 offscreen): Qt가 끌기의 시작 · 끝을 알려 주지 않는다. 창 크기 변경이 `QUIET_MS` 안에
  잇달아 오면 끌기로 보고, 마지막 변경 뒤 `QUIET_MS` 동안 변경이 없으면 끝난 것으로 본다. 한 번만 오는
  크기 변경(최대화)은 끌기로 치지 않는다. 앱이 부른 `resize()`는 창 시스템을 거치지 않아(spontaneous 아님)
  세지 않는다.
"""

import ctypes

import shiboken6
from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget

# 끌기가 멈췄다고 보는 시간(ms) — 끄는 동안 창 크기는 화면 프레임(60Hz면 16.7ms)마다 바뀐다. 아홉 프레임 넘게
# 바뀌지 않으면 손을 놓았거나 멈춘 것이다. 멈춘 채 누르고 있어도 미룬 배치를 끝내는 것이라 해가 없다
QUIET_MS = 150
# Windows 창 메시지 번호(winuser.h)
WM_ENTERSIZEMOVE = 0x0231  # 크기 조절 · 옮기기 루프 시작
WM_EXITSIZEMOVE = 0x0232  # 그 루프 끝
_WINDOWS_MSG_TYPE = b"windows_generic_MSG"  # Qt가 Windows 창 메시지에 붙이는 이벤트 종류 이름
# 창 메시지를 받는 Qt 플랫폼 이름 — Windows에서도 offscreen(테스트)이면 창 메시지가 없어 멈춤 타이머로 간다
_WINDOWS_PLATFORM = "windows"


def uses_window_messages() -> bool:
    """이 앱이 Windows 창 메시지로 끌기를 아는지 — Qt 플랫폼이 `windows`일 때만."""
    return QGuiApplication.platformName() == _WINDOWS_PLATFORM


class _Msg(ctypes.Structure):
    """Windows `MSG` 구조체의 앞 두 칸 — 창 핸들과 메시지 번호만 읽는다."""

    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint)]


class _SizeMoveFilter(QAbstractNativeEventFilter):
    """앱의 Windows 창 메시지 중 크기 조절 루프 시작 · 끝만 골라 `WindowResizeWatch`에 넘긴다."""

    def __init__(self, watch: "WindowResizeWatch") -> None:
        super().__init__()
        self._watch = watch

    def nativeEventFilter(self, eventType, message) -> tuple[bool, int]:  # noqa: N802 — Qt의 이름
        # 창이 먼저 사라져 지켜보던 객체가 없으면 아무것도 하지 않는다 — 필터는 창이 사라질 때 함께 뗀다
        if bytes(eventType) == _WINDOWS_MSG_TYPE and shiboken6.isValid(self._watch):
            msg = _Msg.from_address(int(message))
            if msg.message in (WM_ENTERSIZEMOVE, WM_EXITSIZEMOVE):
                self._watch.onSizeMoveMessage(msg.hwnd or 0, msg.message)
        return False, 0


class WindowResizeWatch(QObject):
    """한 최상위 창의 끌어서 크기 바꾸기가 시작 · 끝날 때 `resizingChanged`를 낸다.

    창을 부모로 만들어 창과 함께 사라진다. 시그널은 메인 스레드에서 바로 낸다.
    """

    resizingChanged = Signal(bool)  # 끌기가 시작했다(True) · 끝났다(False)

    def __init__(self, window: QWidget, native: bool | None = None) -> None:
        """`window`의 크기 끌기를 지켜본다.

        Args:
            window: 지켜볼 최상위 창 — 이 객체의 부모가 된다
            native: Windows 창 메시지로 볼지. None이면 `uses_window_messages()` — 테스트가 갈래를 고른다
        """
        super().__init__(window)
        self._window = window
        self._resizing = False
        self._native = uses_window_messages() if native is None else native
        self._filter: _SizeMoveFilter | None = None
        # 멈춤 타이머 갈래 — 마지막 크기 변경 뒤 QUIET_MS가 지나면 끝으로 본다
        self._quiet = QTimer(self)
        self._quiet.setSingleShot(True)
        self._quiet.setInterval(QUIET_MS)
        self._quiet.timeout.connect(self._onQuiet)
        if self._native:
            self._filter = _SizeMoveFilter(self)
            QApplication.instance().installNativeEventFilter(self._filter)
            window.destroyed.connect(self.removeFilter)
        else:
            window.installEventFilter(self)

    def isResizing(self) -> bool:
        """지금 창 크기를 끄는 중인지."""
        return self._resizing

    def usesWindowMessages(self) -> bool:
        """Windows 창 메시지로 보는지 — 아니면 멈춤 타이머로 본다."""
        return self._native

    def onSizeMoveMessage(self, hwnd: int, message: int) -> None:
        """Windows 크기 조절 루프 메시지 하나를 받는다 — 이 창의 것만 본다."""
        # 아직 OS 창 핸들이 없으면 이 창의 메시지일 수 없다 — winId()는 없는 핸들을 새로 만든다
        created = self._window.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
        if not created or hwnd != int(self._window.winId()):
            return
        self._setResizing(message == WM_ENTERSIZEMOVE)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        # 창 시스템이 보낸 크기 변경만 본다 — 앱이 부른 resize()(창 크기 되살리기 · 테스트)는 끌기가 아니다
        if watched is self._window and event.type() == QEvent.Type.Resize and event.spontaneous():
            if self._quiet.isActive():
                self._setResizing(True)  # 앞 변경이 QUIET_MS 안이었다 — 끌기다
            self._quiet.start()
        return False

    def _onQuiet(self) -> None:
        self._setResizing(False)

    def _setResizing(self, on: bool) -> None:
        if on == self._resizing:
            return
        self._resizing = on
        self.resizingChanged.emit(on)

    def removeFilter(self) -> None:
        """앱에 건 창 메시지 필터를 뗀다 — 창이 사라질 때 부른다. 다시 불러도 된다."""
        app = QApplication.instance()
        if app is not None and self._filter is not None:
            app.removeNativeEventFilter(self._filter)
        self._filter = None
