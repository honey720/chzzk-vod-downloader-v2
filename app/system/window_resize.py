"""사용자가 창 가장자리를 끌어 크기를 바꾸는 중인지 알린다 — 플랫폼 갈래는 이 모듈 한 곳에 둔다.

창 크기를 끄는 동안 목록은 화면 밖 카드의 배치를 미루고 카드 hover를 끈다. 그러려면 끌기가 언제
시작하고 끝나는지 알아야 하는데, 그것을 아는 방법은 OS마다 다르다(SPEC §8.4 — 한 OS의 API를 분기 없이
부르지 않는다).

- Windows(Qt 플랫폼 `windows`): 창 관리자의 크기 조절 루프가 시작 · 끝에 `WM_ENTERSIZEMOVE` · `WM_EXITSIZEMOVE`를 보낸다.
  최대화 · 화면 가장자리 붙이기 · 앱이 부른 `resize()`는 루프를 거치지 않아 끌기로 치지 않는다.
  제목 줄로 창을 옮길 때도 같은 루프가 돌지만 크기가 바뀌지 않으므로 미룬 배치가 없다.
- 그 밖(macOS · Linux, 화면 없는 offscreen): Qt가 끌기의 시작 · 끝을 알려 주지 않는다. 창 크기 변경이 `QUIET_MS` 안에
  잇달아 오면 끌기로 보고, 마지막 변경 뒤 `QUIET_MS` 동안 변경이 없으면 끝난 것으로 본다. 한 번만 오는
  크기 변경(최대화)은 끌기로 치지 않는다. 창 시스템이 보낸(spontaneous) 크기 변경만 센다. offscreen에서는
  앱이 부른 `resize()`가 spontaneous가 아니라 세지 않는다. macOS(`cocoa`)에서는 앱이 부른 `resize()`도 창 시스템을
  거쳐 spontaneous 크기 변경으로 돌아온다 — 앱이 `QUIET_MS` 안에 `resize()`를 잇달아 부르면 끌기로 보고
  `QUIET_MS` 동안 화면 밖 카드 배치를 미루며, 그 뒤 스스로 맞춰진다(#803).
"""

import ctypes
import weakref

import shiboken6
from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QCoreApplication,
    QEvent,
    QObject,
    Qt,
    QTimer,
    Signal,
)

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
    """이 앱이 Windows 창 메시지로 끌기를 아는지 — Qt 플랫폼이 `windows`일 때만.

    뷰모델 계층이라 QtGui를 import하지 않는다 — 앱 객체(`QGuiApplication`)의 `platformName`을 그대로 묻는다.
    """
    app = QCoreApplication.instance()
    platform_name = getattr(app, "platformName", None)
    return platform_name is not None and platform_name() == _WINDOWS_PLATFORM


class _Msg(ctypes.Structure):
    """Windows `MSG` 구조체의 앞 두 칸 — 창 핸들과 메시지 번호만 읽는다."""

    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint)]


class _SizeMoveFilter(QAbstractNativeEventFilter):
    """앱의 Windows 창 메시지 중 크기 조절 루프 시작 · 끝만 골라 `WindowResizeWatch`에 넘긴다."""

    def __init__(self, watch: "WindowResizeWatch") -> None:
        super().__init__()
        # 필터는 앱에 걸려 창보다 오래 산다 — 지켜보는 객체를 붙잡지 않는다
        self._watch = weakref.ref(watch)

    def nativeEventFilter(self, eventType, message) -> tuple[bool, int]:  # noqa: N802 — Qt의 이름
        if bytes(eventType) != _WINDOWS_MSG_TYPE:
            return False, 0
        msg = _Msg.from_address(int(message))
        if msg.message in (WM_ENTERSIZEMOVE, WM_EXITSIZEMOVE):
            watch = self._watch()
            # 창이 먼저 사라졌으면 아무것도 하지 않는다 — 필터는 창이 사라질 때 함께 뗀다
            if watch is not None and shiboken6.isValid(watch):
                watch.onSizeMoveMessage(msg.hwnd or 0, msg.message)
        return False, 0


class WindowResizeWatch(QObject):
    """한 최상위 창의 끌어서 크기 바꾸기가 시작 · 끝날 때 `resizingChanged`를 낸다.

    창을 부모로 만들어 창과 함께 사라진다. 시그널은 메인 스레드에서 바로 낸다.
    """

    resizingChanged = Signal(bool)  # 끌기가 시작했다(True) · 끝났다(False)

    def __init__(self, window: QObject, native: bool | None = None) -> None:
        """`window`의 크기 끌기를 지켜본다.

        Args:
            window: 지켜볼 최상위 창(`QWidget`) — 이 객체의 부모가 된다. 뷰모델 계층이라 QtWidgets를
                import하지 않고 창 메서드(`winId` · `testAttribute`)를 객체에 바로 부른다
            native: Windows 창 메시지로 볼지. None이면 `uses_window_messages()` — 테스트가 갈래를 고른다
        """
        super().__init__(window)
        self._resizing = False
        self._native = uses_window_messages() if native is None else native
        self._filter: _SizeMoveFilter | None = None
        # 멈춤 타이머 갈래 — 마지막 크기 변경 뒤 QUIET_MS가 지나면 끝으로 본다
        self._quiet = QTimer(self)
        self._quiet.setSingleShot(True)
        self._quiet.setInterval(QUIET_MS)
        self._quiet.timeout.connect(self._onQuiet)
        if self._native:
            app = QCoreApplication.instance()
            self._filter = _SizeMoveFilter(self)
            app.installNativeEventFilter(self._filter)
            # 창이 사라질 때 뗀다 — 이 객체의 메서드가 아니라 필터만 쥔 함수로(그때 이 객체는 이미 정리 중이다)
            window.destroyed.connect(lambda *_, f=self._filter: _remove_filter(f))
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
        window = self.parent()
        # 아직 OS 창 핸들이 없으면 이 창의 메시지일 수 없다 — winId()는 없는 핸들을 새로 만든다
        if window is None or not window.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            return
        if hwnd != int(window.winId()):
            return
        self._setResizing(message == WM_ENTERSIZEMOVE)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        # 창 시스템이 보낸 크기 변경만 본다 — 앱이 부른 resize()(창 크기 되살리기 · 테스트)는 끌기가 아니다.
        # 단 cocoa에서는 앱이 부른 resize()도 spontaneous로 와서 함께 센다(모듈 docstring · #803).
        # 이벤트 종류부터 본다 — 창이 파괴되는 중에도 이벤트가 오고, 그때는 이 객체의 파이썬 속성이 이미 없다
        if event.type() == QEvent.Type.Resize and event.spontaneous() and watched is self.parent():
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
        """앱에 건 창 메시지 필터를 뗀다 — 창이 사라질 때 저절로 떼므로 테스트만 부른다. 다시 불러도 된다."""
        if self._filter is not None:
            _remove_filter(self._filter)
        self._filter = None


def _remove_filter(native_filter: QAbstractNativeEventFilter) -> None:
    """앱에서 창 메시지 필터를 뗀다 — 앱이 이미 끝났으면 아무것도 하지 않는다."""
    app = QCoreApplication.instance()
    if app is not None:
        app.removeNativeEventFilter(native_filter)
