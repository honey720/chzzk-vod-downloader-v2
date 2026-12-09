"""창을 아주 빠르게 좁힐 때 옛 화면이 보이는 문제의 고침 후보 시험 — 환경 변수로만 켠다 (#783).

창 가장자리를 아주 빠르게 끌어 좁히면 하단바 자리에 카드가 잠깐 보이고, 왼쪽 가장자리를 끌면 창 내용이
흔들린다. 원인은 아직 추정이다 — 줄어든 창에 OS가 옛 클라이언트 내용을 왼쪽 위 기준으로 남기고
(`WM_NCCALCSIZE` 기본 동작), Qt가 다시 칠할 때까지 그 옛 내용이 보인다. 실기 비교로 후보를 고르기 위해
아래 셋을 따로 켜고 끌 수 있게 둔다. 환경 변수가 하나도 없으면 아무것도 걸지 않는다 — 지금 동작 그대로다.

- 후보 A(`CVDV2_RESIZE_PAINT_NOW=1`): 창 시스템이 보낸 크기 변경을 처리한 직후 창을 바로 다시 칠하고
  화면에 내보낸다(`repaint()`). 크기가 바뀐 뒤 칠하기까지의 틈을 줄인다
- 후보 B(`CVDV2_RESIZE_NO_COPY=1`): `WM_NCCALCSIZE`에서 옛 클라이언트 내용을 복사할 영역을 1px로 줄여
  OS가 옛 화면을 새 창에 남기지 않게 한다. Windows 창 메시지를 받는 플랫폼에서만 건다
- 기록(`CVDV2_RESIZE_TRACE=1`): `WM_SIZE`(Windows가 아니면 Qt 크기 이벤트)부터 Qt 크기 이벤트 · 하단바 칠하기 ·
  목록 칠하기까지 걸린 시간(ms)을 로그 폴더의 `resize-trace-<시각>.jsonl`에 남긴다. 끌기가 끝날 때 파일에 쓴다

A와 B는 서로 막지 않는다 — 둘 다 켜도 된다.
"""

import ctypes
import json
import logging
import os
import statistics
import time
import weakref
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass

import shiboken6
from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication, QEvent, QObject

from app.system.window_resize import WM_EXITSIZEMOVE, uses_window_messages

logger = logging.getLogger(__name__)

PAINT_NOW_VARIABLE = "CVDV2_RESIZE_PAINT_NOW"  # 후보 A — 크기 변경 직후 바로 칠하기
NO_COPY_VARIABLE = "CVDV2_RESIZE_NO_COPY"  # 후보 B — WM_NCCALCSIZE 옛 내용 복사 막기
TRACE_VARIABLE = "CVDV2_RESIZE_TRACE"  # 크기 변경 → 칠하기 시간 기록
TRACE_FILE_PREFIX = (
    "resize-trace-"  # 로그 폴더 안의 기록 파일 이름 앞부분 — 뒤에 시작 시각이 붙는다
)

# Windows 창 메시지 번호(winuser.h)
WM_SIZE = 0x0005  # 클라이언트 크기가 바뀌었다
WM_NCCALCSIZE = 0x0083  # 새 클라이언트 영역 · 옛 내용을 옮길 영역을 정한다
WVR_VALIDRECTS = 0x0400  # WM_NCCALCSIZE 반환값 — rgrc[1](옮길 곳) · rgrc[2](옮길 것)를 쓰라는 뜻
_WINDOWS_MSG_TYPE = b"windows_generic_MSG"  # Qt가 Windows 창 메시지에 붙이는 이벤트 종류 이름
# 한 번에 파일로 옮기는 기록 줄 수 상한 — 끌기 한 번은 보통 수십 줄이다. 끝 메시지를 못 받아도 늘어나지 않게
_TRACE_ROWS_MAX = 2000


@dataclass(frozen=True)
class TrialSwitches:
    """켠 시험 스위치 — 환경 변수 값이 정확히 `"1"`일 때만 켜진다."""

    paint_now: bool = False  # 후보 A
    no_copy: bool = False  # 후보 B
    trace: bool = False  # 기록

    def anyOn(self) -> bool:
        """하나라도 켜졌는지."""
        return self.paint_now or self.no_copy or self.trace


def read_switches(environ: Mapping[str, str] | None = None) -> TrialSwitches:
    """환경 변수에서 시험 스위치를 읽는다.

    Args:
        environ: 읽을 환경 변수 — None이면 `os.environ`
    """
    env = os.environ if environ is None else environ
    return TrialSwitches(
        paint_now=env.get(PAINT_NOW_VARIABLE) == "1",
        no_copy=env.get(NO_COPY_VARIABLE) == "1",
        trace=env.get(TRACE_VARIABLE) == "1",
    )


class _Msg(ctypes.Structure):
    """Windows `MSG` 구조체의 앞 네 칸 — 창 핸들 · 메시지 번호 · wParam · lParam."""

    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
    ]


class _Rect(ctypes.Structure):
    """Windows `RECT`."""

    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _NcCalcSizeParams(ctypes.Structure):
    """Windows `NCCALCSIZE_PARAMS` — `WM_NCCALCSIZE`의 wParam이 참일 때 lParam이 가리킨다."""

    _fields_ = [("rgrc", _Rect * 3), ("lppos", ctypes.c_void_p)]


# DefWindowProcW 꼴 — (창 핸들, 메시지, wParam, lParam) -> 결과
DefWindowProc = Callable[[int, int, int, int], int]


def _system_def_window_proc() -> DefWindowProc:
    """Windows의 `DefWindowProcW`를 돌려준다 — Windows 창 메시지를 받을 때만 부른다(SPEC §8.4)."""
    proc = ctypes.windll.user32.DefWindowProcW  # type: ignore[attr-defined] — Windows 전용, 호출부에서 갈랐다
    proc.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    proc.restype = ctypes.c_ssize_t
    return proc


def block_old_content_copy(params: _NcCalcSizeParams) -> int:
    """기본 처리를 마친 `NCCALCSIZE_PARAMS`에서 옛 내용을 옮길 영역을 1px로 줄이고 반환값을 돌려준다.

    rgrc[0]은 기본 처리가 정한 새 클라이언트 영역이다. 옮길 곳(rgrc[1]) · 옮길 것(rgrc[2])을 그 왼쪽 위 1px로
    두면 OS는 그 1px만 옮기고 나머지는 다시 칠할 영역으로 둔다. 0 크기로 두면 OS가 무시하고 기본 복사를 한다.
    """
    client = params.rgrc[0]
    one = _Rect(client.left, client.top, client.left + 1, client.top + 1)
    params.rgrc[1] = one
    params.rgrc[2] = one
    return WVR_VALIDRECTS


class _TrialFilter(QAbstractNativeEventFilter):
    """앱의 Windows 창 메시지 중 시험 창의 것을 골라 `ResizeTrial`에 넘긴다."""

    def __init__(self, trial: "ResizeTrial", def_window_proc: DefWindowProc | None = None) -> None:
        super().__init__()
        # 필터는 앱에 걸려 창보다 오래 산다 — 시험 객체를 붙잡지 않는다
        self._trial = _WeakTrial(trial)
        self._def_window_proc = def_window_proc

    def nativeEventFilter(self, eventType, message) -> tuple[bool, int]:  # noqa: N802 — Qt의 이름
        if bytes(eventType) != _WINDOWS_MSG_TYPE:
            return False, 0
        trial = self._trial.get()
        if trial is None:
            return False, 0
        msg = _Msg.from_address(int(message))
        if msg.message not in (WM_SIZE, WM_NCCALCSIZE, WM_EXITSIZEMOVE):
            return False, 0
        if (msg.hwnd or 0) != trial.windowHandle():
            return False, 0
        if msg.message == WM_NCCALCSIZE:
            if not (trial.switches().no_copy and msg.wParam):
                return False, 0
            if self._def_window_proc is None:
                self._def_window_proc = _system_def_window_proc()
            # 기본 처리(새 클라이언트 영역 계산)는 그대로 하고 옮길 영역만 바꾼다
            self._def_window_proc(msg.hwnd or 0, msg.message, msg.wParam, msg.lParam)
            params = _NcCalcSizeParams.from_address(msg.lParam)
            return True, block_old_content_copy(params)
        if msg.message == WM_SIZE:
            trial.onNativeSize(msg.lParam & 0xFFFF, (msg.lParam >> 16) & 0xFFFF)
        else:
            trial.flushTrace()
        return False, 0


class _WeakTrial:
    """`ResizeTrial`을 붙잡지 않고 가리킨다 — 창과 함께 C++ 쪽이 사라졌으면 None."""

    def __init__(self, trial: "ResizeTrial") -> None:
        self._ref = weakref.ref(trial)

    def get(self) -> "ResizeTrial | None":
        trial = self._ref()
        if trial is None or not shiboken6.isValid(trial):
            return None
        return trial


class ResizeTrial(QObject):
    """한 최상위 창에 켠 시험 스위치를 건다 — 창을 부모로 만들어 창과 함께 사라진다."""

    def __init__(
        self,
        window: QObject,
        switches: TrialSwitches,
        log_dir: str,
        watched: Mapping[str, QObject] | None = None,
        native: bool | None = None,
        def_window_proc: DefWindowProc | None = None,
    ) -> None:
        """`window`에 `switches`대로 시험을 건다.

        Args:
            window: 시험할 최상위 창(`QWidget`) — 이 객체의 부모가 된다
            switches: 켠 스위치
            log_dir: 기록 파일을 둘 로그 폴더 — 기록을 켰을 때만 쓴다(없으면 만든다)
            watched: 기록에서 칠하기 시각을 잴 위젯 — 이름 → 위젯(예: 하단바 `footer`, 목록 `list`)
            native: Windows 창 메시지를 받는지. None이면 `uses_window_messages()` — 테스트가 갈래를 고른다
            def_window_proc: 후보 B가 기본 처리를 맡길 함수 — None이면 Windows `DefWindowProcW`(테스트가 바꾼다)
        """
        super().__init__(window)
        self._switches = switches
        self._log_dir = log_dir
        self._native = uses_window_messages() if native is None else native
        self._watched = {obj: name for name, obj in (watched or {}).items()}
        self._repainting = False
        self._rows: list[dict] = []
        self._open: dict | None = None
        self._trace_path: str | None = None
        self._filter: _TrialFilter | None = None
        # 창 핸들은 시작 때 한 번 받아 둔다 — 필터 안에서 winId()를 부르면 없는 핸들을 새로 만들 수 있다
        self._hwnd = int(window.winId()) if self._native else 0
        if self._native and (switches.no_copy or switches.trace):
            self._filter = _TrialFilter(self, def_window_proc)
            QCoreApplication.instance().installNativeEventFilter(self._filter)
            window.destroyed.connect(lambda *_, f=self._filter: _remove_filter(f))
        if switches.trace:
            window.installEventFilter(self)
            for obj in self._watched:
                obj.installEventFilter(self)
            window.destroyed.connect(lambda *_, s=self: _flush_quietly(s))
        logger.info("resize trial on: %s (window messages: %s)", asdict(switches), self._native)

    def switches(self) -> TrialSwitches:
        """켠 스위치."""
        return self._switches

    def windowHandle(self) -> int:
        """시험 창의 OS 핸들 — Windows 창 메시지를 받지 않으면 0."""
        return self._hwnd

    def nativeFilter(self) -> QAbstractNativeEventFilter | None:
        """앱에 건 창 메시지 필터 — 걸지 않았으면 None."""
        return self._filter

    def afterResize(self, spontaneous: bool) -> None:
        """창의 크기 이벤트 처리가 끝난 뒤 부른다 — 후보 A가 켜졌고 창 시스템이 보낸 변경이면 바로 칠한다.

        창의 `resizeEvent` 끝에서 부른다. 이때는 창 레이아웃이 새 크기로 자식을 이미 옮겼다. 미뤄 둔 배치 요청을
        먼저 처리하고 칠해, 크기와 배치가 맞는 화면을 내보낸다. 칠하는 동안 다시 불리면 아무것도 하지 않는다.
        """
        if not (self._switches.paint_now and spontaneous) or self._repainting:
            return
        window = self.parent()
        if window is None:
            return
        self._repainting = True
        try:
            QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            window.repaint()
        finally:
            self._repainting = False

    # ---------------------------------------------------------------- 기록

    def onNativeSize(self, width: int, height: int) -> None:
        """시험 창의 `WM_SIZE` 하나를 받는다 — 기록이 켜졌으면 새 줄을 연다."""
        if self._switches.trace:
            self._startRow("WM_SIZE", width, height)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        kind = event.type()
        if kind == QEvent.Type.Resize and watched is self.parent() and event.spontaneous():
            if self._native:
                self._mark("resize_ms")
            else:
                size = event.size()
                self._startRow("Resize", size.width(), size.height())
        elif kind == QEvent.Type.Paint and watched in self._watched:
            self._mark(f"{self._watched[watched]}_paint_ms")
        return False

    def _startRow(self, source: str, width: int, height: int) -> None:
        self._closeRow()
        self._open = {"t_ns": time.perf_counter_ns(), "source": source, "size": [width, height]}

    def _mark(self, key: str) -> None:
        row = self._open
        if row is None or key in row:
            return
        row[key] = round((time.perf_counter_ns() - row["t_ns"]) / 1_000_000, 2)

    def _closeRow(self) -> None:
        if self._open is not None and len(self._rows) < _TRACE_ROWS_MAX:
            self._rows.append(self._open)
        self._open = None

    def traceRows(self) -> list[dict]:
        """아직 파일에 옮기지 않은 기록 줄(열린 줄 포함) — 테스트가 읽는다."""
        return self._rows + ([self._open] if self._open is not None else [])

    def tracePath(self) -> str | None:
        """기록 파일 경로 — 아직 쓰지 않았으면 None."""
        return self._trace_path

    def flushTrace(self) -> None:
        """모아 둔 기록 줄을 파일에 잇는다 — 끌기가 끝날 때(`WM_EXITSIZEMOVE`) · 창이 사라질 때 부른다.

        Windows가 아니면 끌기 끝을 모르므로 테스트 · 창이 사라질 때만 쓴다. 다시 불러도 된다.
        쓰지 못하면 경고만 남기고 줄을 그대로 둔다 — 다음 호출이 다시 쓴다. 예외를 내지 않는다(창 메시지 필터 안에서 불린다).
        """
        if not self._switches.trace:
            return
        self._closeRow()
        if not self._rows:
            return
        if self._trace_path is None:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self._trace_path = os.path.join(self._log_dir, f"{TRACE_FILE_PREFIX}{stamp}.jsonl")
        switches = asdict(self._switches)
        # 한 번에 쓴다 — 몇 줄만 쓰고 실패해 다음 호출에서 같은 줄이 겹치는 일을 줄인다
        text = "".join(json.dumps({**row, "switches": switches}) + "\n" for row in self._rows)
        try:
            os.makedirs(self._log_dir, exist_ok=True)
            with open(self._trace_path, "a", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            logger.warning(
                "resize trace write failed — rows kept for the next flush", exc_info=True
            )
            return
        rows, self._rows = self._rows, []
        footer = [r["footer_paint_ms"] for r in rows if "footer_paint_ms" in r]
        logger.info(
            "resize trace: %d sizes, footer paint median %s ms",
            len(rows),
            f"{statistics.median(footer):.1f}" if footer else "-",
        )


def install_resize_trial(
    window: QObject,
    log_dir: str,
    watched: Mapping[str, QObject] | None = None,
    environ: Mapping[str, str] | None = None,
    native: bool | None = None,
) -> ResizeTrial | None:
    """환경 변수로 켠 시험이 있으면 `window`에 걸고 돌려준다. 하나도 없으면 아무것도 걸지 않고 None.

    창을 만든 뒤 한 번 부른다. 인자는 `ResizeTrial`과 같다(`environ`은 `read_switches`).
    """
    switches = read_switches(environ)
    if not switches.anyOn():
        return None
    return ResizeTrial(window, switches, log_dir, watched=watched, native=native)


def _remove_filter(native_filter: QAbstractNativeEventFilter) -> None:
    """앱에서 창 메시지 필터를 뗀다 — 앱이 이미 끝났으면 아무것도 하지 않는다."""
    app = QCoreApplication.instance()
    if app is not None:
        app.removeNativeEventFilter(native_filter)


def _flush_quietly(trial: ResizeTrial) -> None:
    """창이 사라질 때 남은 기록을 쓴다 — 이미 정리된 객체면 아무것도 하지 않는다."""
    if shiboken6.isValid(trial):
        trial.flushTrace()
