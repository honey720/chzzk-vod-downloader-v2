"""창마다 하나씩 두는 frame clock — 화면 주사율에 맞춰 애니메이션에 프레임을 알린다 (#808).

Qt 애니메이션(`QVariantAnimation`)은 화면과 상관없이 16ms 고정 타이머로 돈다. 그 간격을 바꾸는 API가
PySide6에 없어 고주사율 화면에서도 애니메이션이 60Hz 안팎으로 그려진다. 이 시계가 애니메이션을 대신 굴린다.

- macOS(`cocoa`): 창 `QWindow.requestUpdate()`가 그 화면의 display link로 오므로 화면 vsync에 맞는다.
  창이 가려지거나 숨어 요청이 오지 않으면 몇 프레임 뒤 타이머로 한 프레임을 낸다(`STALL_FRAMES`)
- Windows · 그 밖: raster 창의 `requestUpdate()`는 vsync가 아니라(Windows는 5ms 타이머) 창 화면
  `refreshRate`로 정한 간격의 `PreciseTimer`로 돈다. 창이 다른 화면으로 옮겨 가거나(`screenChanged`) 화면
  주사율이 바뀌면(`refreshRateChanged`) 간격을 다시 정한다

애니메이션이 하나라도 등록돼 있을 때만 돈다 — 쉬는 동안은 타이머도 요청도 없다. 애니메이션 값은 프레임 수가
아니라 시작 시각부터 지난 시간으로 정한다(`Glide`) — 프레임이 늦거나 빨라도 끝나는 시각은 같다.
"""

import time
from collections.abc import Callable
from functools import partial

from PySide6.QtCore import QEasingCurve, QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QScreen, QWindow
from PySide6.QtWidgets import QWidget

# 화면이 주사율을 알려 주지 않을 때(0 이하) 쓰는 주사율(Hz) — Qt 애니메이션 기본 간격(16ms)과 같은 60Hz
FALLBACK_HZ = 60.0

# vsync 요청이 이 프레임 수만큼 오지 않으면 타이머로 한 프레임을 낸다 — 창이 가려지거나 숨어 display link가
# 멈춰도 애니메이션이 끝나게 한다. 한 프레임 늦는 것은 흔하므로 몇 프레임 여유를 둔다
STALL_FRAMES = 3


def now_ms() -> float:
    """frame clock의 지금 시각(ms) — 단조 증가하며 프레임과 애니메이션 시작 시각이 이 값을 쓴다."""
    return time.perf_counter() * 1000


def frame_interval(rate: float) -> int:
    """화면 주사율(Hz)의 한 프레임 간격(ms) — 0 이하면 `FALLBACK_HZ`로 보고, 1ms보다 짧게 두지 않는다.

    `int`로 내림한다 — 타이머가 화면보다 조금 일찍 와야 프레임을 건너뛰지 않는다.
    """
    return max(1, int(1000 / (rate if rate > 0 else FALLBACK_HZ)))


def uses_vsync() -> bool:
    """창 `requestUpdate()`가 화면 vsync에 맞춰 오는 플랫폼인지 — 지금은 macOS(`cocoa`)만."""
    return QGuiApplication.platformName() == "cocoa"


class Glide:
    """시작 시각부터 지난 시간으로 값을 정하는 OutCubic 애니메이션 하나.

    `end`는 굴리는 중에 바꿀 수 있다 — 같은 진행 비율에서 새 끝으로 간다(`QVariantAnimation.setEndValue`와
    같다).

    Args:
        start: 시작 값
        end: 끝 값
        duration_ms: 걸리는 시간(ms, 1 이상)
        started_ms: 시작 시각(`now_ms` 기준)
    """

    _CURVE = QEasingCurve(QEasingCurve.Type.OutCubic)  # 진행 비율 → 값 비율

    def __init__(self, start: float, end: float, duration_ms: int, started_ms: float) -> None:
        self.start = start
        self.end = end
        self.duration_ms = duration_ms
        self.started_ms = started_ms

    def isDone(self, now: float) -> bool:
        """now에 끝났는지 — 시작부터 `duration_ms`가 지났다."""
        return now - self.started_ms >= self.duration_ms

    def value(self, now: float) -> float:
        """now의 값 — 끝났으면 `end`."""
        if self.isDone(now):
            return self.end
        progress = max(0.0, (now - self.started_ms) / self.duration_ms)
        return self.start + (self.end - self.start) * self._CURVE.valueForProgress(progress)


class FrameClock(QObject):
    """창 하나의 frame clock — 등록된 애니메이션마다 프레임에 지금 시각을 알린다.

    창(최상위 위젯)의 자식으로 하나만 둔다 — `of`로 얻는다. 애니메이션은 `start`로 등록하고 끝나거나 멈추면
    `stop`으로 뺀다. 마지막 하나가 빠지면 시계가 멈춘다. 등록한 객체가 파괴되면 저절로 빠진다.

    Args:
        window: 시계를 둘 창(최상위 위젯) — 이 객체의 부모가 된다
        vsync: 창 `requestUpdate()`로 돌지(기본: `uses_vsync()`). 거짓이면 화면 주사율 간격의 타이머로 돈다
    """

    def __init__(self, window: QWidget, vsync: bool | None = None) -> None:
        super().__init__(window)
        self._window = window
        self._vsync = uses_vsync() if vsync is None else vsync
        # 등록한 애니메이션 — 등록한 객체의 id → (프레임마다 부를 함수, 파괴 시그널 연결)
        self._steps: dict[int, tuple[Callable[[float], None], QObject, object]] = {}
        self._handle: QWindow | None = (
            None  # 시그널 · 이벤트 필터를 건 창 — 창이 보이기 전에는 없다
        )
        self._screen: QScreen | None = None  # refreshRateChanged를 건 화면
        self._requested = False  # 프레임을 기다리는지 — vsync 갈래만. 멈추면 거짓이 된다
        self._pending = (
            False  # 건 requestUpdate가 아직 오지 않았는지 — 멈춘 뒤에도 그 요청이 올 때까지 참
        )
        # 프레임을 내는 타이머 — 타이머 갈래는 화면 주사율 간격으로 되풀이, vsync 갈래는 요청이 멈췄을 때 한 번
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setSingleShot(self._vsync)
        self._timer.setInterval(frame_interval(FALLBACK_HZ))
        self._timer.timeout.connect(self._onTimer)
        self._attach()

    @staticmethod
    def of(widget: QWidget) -> "FrameClock":
        """widget이 든 창의 frame clock — 없으면 만든다."""
        window = widget.window()
        clock = window.findChild(FrameClock, "", Qt.FindChildOption.FindDirectChildrenOnly)
        return clock if clock is not None else FrameClock(window)

    # ---- 등록 ----

    def start(self, owner: QObject, step: Callable[[float], None]) -> None:
        """owner의 애니메이션을 등록한다 — 다음 프레임부터 step(지금 시각 ms)을 부른다.

        이미 등록돼 있으면 step만 바꾼다. 멈춰 있던 시계면 켠다.
        """
        key = id(owner)
        if key in self._steps:
            _step, _owner, connection = self._steps[key]
        else:
            connection = owner.destroyed.connect(partial(self._forget, key))
        self._steps[key] = (step, owner, connection)
        self._run()

    def stop(self, owner: QObject) -> None:
        """owner의 애니메이션을 뺀다 — 등록돼 있지 않으면 아무것도 하지 않는다. 마지막이면 시계를 멈춘다."""
        entry = self._steps.pop(id(owner), None)
        if entry is None:
            return
        _step, _owner, connection = entry
        QObject.disconnect(connection)
        if not self._steps:
            self._halt()

    def isRunning(self) -> bool:
        """시계가 도는지 — 타이머가 켜져 있거나 vsync 요청을 걸어 두었다."""
        return self._timer.isActive() or self._requested

    def interval(self) -> int:
        """타이머 간격(ms) — 타이머 갈래는 한 프레임, vsync 갈래는 요청이 멈췄다고 보는 시간."""
        return self._timer.interval()

    def pulse(self) -> None:
        """한 프레임을 낸다 — 등록된 애니메이션마다 지금 시각을 알린다.

        타이머 · vsync 요청이 부른다. 부르는 동안 등록이 바뀌어도 된다 — 목록을 복사해 돌고, 부르기 직전에
        아직 등록돼 있는지 다시 본다. 앞 애니메이션이 같은 프레임에서 뒤 애니메이션을 빼거나 그 객체를
        파괴해도 뺀 함수는 부르지 않는다.

        한 애니메이션이 예외를 내도 나머지는 이 프레임을 받는다 — 다 부른 뒤 첫 예외를 다시 낸다(Qt 애니메이션은
        하나가 예외를 내도 다른 애니메이션이 멈추지 않는다).
        """
        now = now_ms()
        error: BaseException | None = None
        for key, (step, _owner, _connection) in list(self._steps.items()):
            entry = self._steps.get(key)
            if entry is None or entry[0] is not step:
                continue
            try:
                step(now)
            except Exception as exc:  # 나머지를 부른 뒤 다시 낸다
                error = error or exc
        if error is not None:
            raise error

    # ---- 굴리기 ----

    def _run(self) -> None:
        self._attach()
        if self._vsync:
            if not self._requested:
                self._request()
        elif not self._timer.isActive():
            self._timer.start()

    def _halt(self) -> None:
        # 걸어 둔 vsync 요청은 거둘 수 없다 — 도착해도 `_requested`가 거짓이라 프레임을 내지 않는다
        self._requested = False
        self._timer.stop()

    def _request(self) -> None:
        """다음 vsync에 프레임을 받도록 요청하고, 요청이 멈췄을 때를 대비해 타이머를 건다.

        창이 아직 없었으면 여기서 다시 붙는다 — 창이 보이기 전에 등록한 애니메이션도 창이 생기면 vsync로 돈다.
        """
        self._attach()
        self._requested = True
        if self._handle is not None:
            self._pending = True
            self._handle.requestUpdate()
        self._timer.start()

    def _onTimer(self) -> None:
        """타이머 갈래는 한 프레임, vsync 갈래는 요청이 멈춘 것이라 한 프레임을 내고 다시 요청한다."""
        if self._vsync:
            self._onVsync()
            return
        if self._handle is None:
            self._attach()  # 창이 보이기 전에 켠 시계 — 창이 생기면 그 화면의 간격을 따른다
        self.pulse()

    def _onVsync(self) -> None:
        """걸어 둔 요청의 프레임을 낸다 — 애니메이션이 예외를 내도 남은 애니메이션을 위해 다시 요청한다."""
        if not self._requested:
            return
        self._requested = False
        try:
            self.pulse()
        finally:
            if self._steps and not self._requested:
                self._request()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """창의 `UpdateRequest`를 프레임으로 받는다 — 이 시계가 건 요청이면 창에 넘기지 않는다.

        창(`QWidgetWindow`)은 `UpdateRequest`를 받으면 최상위 위젯 전체를 `repaint()`한다(qtbase
        `qwidgetwindow.cpp`). 넘기면 프레임마다 창 전체를 다시 그린다. 위젯의 다시 그리기는 위젯 자신에게 오는
        `UpdateRequest`라 이 이벤트와 상관없다. 멈춘 뒤 도착한 요청도 넘기지 않는다. 이 시계가 걸지 않은
        요청은 그대로 넘긴다.
        """
        if obj is self._handle and event.type() == QEvent.Type.UpdateRequest and self._pending:
            self._pending = False
            self._onVsync()
            return True
        return False

    def _forget(self, key: int, _obj: QObject | None = None) -> None:
        """등록한 객체가 파괴됐다 — 그 애니메이션을 빼고, 마지막이면 시계를 멈춘다."""
        if self._steps.pop(key, None) is not None and not self._steps:
            self._halt()

    # ---- 화면 ----

    def _attach(self) -> None:
        """창의 `QWindow`에 시그널 · 이벤트 필터를 건다 — 창이 아직 없거나 이미 걸었으면 그대로 둔다."""
        handle = self._window.windowHandle()
        if handle is None or handle is self._handle:
            return
        if self._handle is not None:
            self._handle.screenChanged.disconnect(self._onScreenChanged)
            self._handle.removeEventFilter(self)
        self._handle = handle
        handle.screenChanged.connect(self._onScreenChanged)
        if self._vsync:
            handle.installEventFilter(self)
        self._onScreenChanged(handle.screen())

    def _onScreenChanged(self, screen: QScreen | None) -> None:
        """창이 다른 화면으로 옮겨 갔다 — 그 화면의 주사율로 간격을 다시 정하고 주사율 바뀜을 따른다."""
        if self._screen is not None:
            self._screen.refreshRateChanged.disconnect(self._onRefreshRateChanged)
        self._screen = screen
        if screen is None:
            self._setRate(FALLBACK_HZ)
            return
        screen.refreshRateChanged.connect(self._onRefreshRateChanged)
        self._setRate(screen.refreshRate())

    def _onRefreshRateChanged(self, rate: float) -> None:
        self._setRate(rate)

    def _setRate(self, rate: float) -> None:
        """화면 주사율로 타이머 간격을 정한다 — vsync 갈래는 요청이 멈췄다고 보는 시간(`STALL_FRAMES`)."""
        frames = STALL_FRAMES if self._vsync else 1
        interval = frame_interval(rate) * frames
        if interval != self._timer.interval():
            # 켜진 QTimer의 setInterval은 그 자리에서 다시 시작한다(Qt 문서)
            self._timer.setInterval(interval)
