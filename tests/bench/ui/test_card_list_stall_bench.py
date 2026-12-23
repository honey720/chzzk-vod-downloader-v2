"""카드 목록 크기 바꾸기 · 스크롤의 큰 멈춤 자리 벤치마크 — Qt 이벤트 · 창 메시지 타임라인 (#232).

`CVDV2_BENCH=1`일 때만 돈다(`tests/conftest.py`). 측정값은 junit 속성 `bench`(JSON)로만 내보낸다.

- 지연: 메인 스레드 10ms `Qt.PreciseTimer`의 틱 간격. 동작(크기 바꾸기 · 스크롤)은 다른 타이머가 일정 간격으로 낸다
- 회차 둘: 지연만 재는 회차(계측 없음)와 자리를 찾는 회차(타임라인 켬). 타임라인은 이벤트마다 Python을 거쳐 시간을
  늘리므로 지연 값은 앞 회차 것을 쓴다
- 타임라인: 앱 이벤트 필터(Qt 이벤트 배달 시작) · 창 메시지 필터(Windows 창 메시지) · 목록 열 배치
  (`_CardColumn.setGeometry`) 시작 · 끝 표지. 멈춘 틱 간격 안에서 가장 긴 「표지 없는 틈」과 그 앞뒤 표지를 남긴다
- 목록 열 배치 시간: 멈춤 안에서 가장 바깥 배치 시작 ~ 끝을 더한 값(`layout_ms`)
- GIL: 따로 도는 스레드가 1ms마다 깨어 시각을 적는다. 틈 안에 그 시각이 없으면 메인 스레드가 GIL을 쥔 채 C++에
  있었고, 있으면 GIL을 놓고(OS 호출 · 기다림) 있었다

단언은 기기와 상관없는 것만 한다 — 잡힌 예외 0, 동작이 실제로 돌았음. 시간은 기록만 한다.
`CVDV2_STALL_SECONDS`(기본 12)로 한 회차 길이를, `CVDV2_BENCH_REPS`(기본 3)로 지연 회차 수를 바꾼다.
"""

import ctypes
import json
import os
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from typing import Never

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, QObject, QRect, Qt, QTimer
from PySide6.QtWidgets import QApplication, QStyleFactory

import CVDv2 as main_module
import app.theme as theme
import app.widgets.card_list as view_module
from app.views.main_window import VodDownloader
from app.viewmodels.content_item import ContentItem
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import (
    drop_new_top_levels,
    hold_style,
    hover_from_tests_only,
    snapshot_top_levels,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:record_property is incompatible:pytest.PytestWarning"
)

HEIGHT = 760  # 창 높이(px) — J690 벤치와 같다
START_WIDTH = 1100  # 시작 창 폭(px)
RESIZE_WIDTHS = (
    900,
    1300,
    700,
    1100,
)  # 크기 바꾸기 경우에 차례로 쓰는 창 폭(px) — J690 벤치와 같다
RESIZE_EVERY_MS = 50  # 크기 바꾸기 간격(ms)
SCROLL_EVERY_MS = 16  # 스크롤 간격(ms) — 한 프레임
SCROLL_STEP = 120  # 스크롤 한 번에 옮기는 값(px)
TICK_MS = 10  # 지연 측정 타이머 주기(ms)
STALL_MS = 100  # 이보다 긴 틱 간격을 큰 멈춤으로 보고 자리를 찾는다(ms)
GIL_TICK_S = 0.001  # GIL 표지 스레드가 깨는 간격(초)
SECONDS = float(os.environ.get("CVDV2_STALL_SECONDS", "12"))  # 한 회차 길이(초)
REPS = int(os.environ.get("CVDV2_BENCH_REPS", "3"))  # 지연 회차 수
TOP_STALLS = 8  # 자리를 남기는 큰 멈춤 수(긴 것부터)
TIMELINE_KEEP = 2_000_000  # 타임라인에 남기는 표지 수 — 카드 1000장 12초 회차에 20만 개를 넘는다
LAST_TICK_WAIT_S = 5.0  # 끝 시각 뒤 마지막 간격을 닫을 틱을 기다리는 한도(초)
CARD_COUNTS = [100, 300, 1000]  # 카드 수(#232 조건)
_WINDOWS_MSG_TYPE = b"windows_generic_MSG"  # Qt가 Windows 창 메시지에 붙이는 이벤트 종류 이름
# 자주 보는 Windows 창 메시지 이름(winuser.h) — 나머지는 16진수로 남긴다
_WM_NAMES = {
    0x0003: "WM_MOVE",
    0x0005: "WM_SIZE",
    0x000F: "WM_PAINT",
    0x0014: "WM_ERASEBKGND",
    0x0018: "WM_SHOWWINDOW",
    0x001C: "WM_ACTIVATEAPP",
    0x0020: "WM_SETCURSOR",
    0x0024: "WM_GETMINMAXINFO",
    0x0046: "WM_WINDOWPOSCHANGING",
    0x0047: "WM_WINDOWPOSCHANGED",
    0x007F: "WM_GETICON",
    0x0083: "WM_NCCALCSIZE",
    0x0084: "WM_NCHITTEST",
    0x0085: "WM_NCPAINT",
    0x0086: "WM_NCACTIVATE",
    0x00A0: "WM_NCMOUSEMOVE",
    0x0113: "WM_TIMER",
    0x0200: "WM_MOUSEMOVE",
    0x0281: "WM_IME_SETCONTEXT",
    0x02A3: "WM_MOUSELEAVE",
    0x031F: "WM_DWMNCRENDERINGCHANGED",
    0x0400: "WM_USER",
}
# 만든 카드 글 — 좁은 폭에서 제목 · 경로가 말줄임된다. 실제 영상 제목 · 경로가 아니다
TITLE = "벤치마크 카드 제목 " + "가" * 60
FOLDER = "bench/아주 길고 긴 저장 폴더 이름/" + "나" * 30


@pytest.fixture(autouse=True)
def _production_qss(qapp) -> Iterator[None]:
    """실제 전역 QSS · 다크 테마로 재고, 끝나면 스타일 · 팔레트 · QSS를 되돌린다."""
    before_style = qapp.style().name()
    before_palette = qapp.palette()
    before_sheet = qapp.styleSheet()
    theme.set_color_scheme("dark")
    qapp.setStyle(theme.build_style())
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield
    qapp.setStyleSheet(before_sheet)
    qapp.setPalette(before_palette)
    qapp.setStyle(hold_style(QStyleFactory.create(before_style)))


@pytest.fixture(autouse=True)
def _drop_windows(qapp) -> Iterator[None]:
    """테스트가 띄운 창을 테스트 끝에 파괴한다."""
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """썸네일 요청이 네트워크로 나가지 않게 한다."""

    class _FailingSession:
        def head(self, *a: object, **k: object) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *a: object, **k: object) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())


@pytest.fixture(autouse=True)
def _hover_from_tests_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 hover는 테스트가 정한다 — 실제 포인터 자리에 기대지 않는다 (#587)."""
    hover_from_tests_only(monkeypatch)


# ================================================================ 타임라인


class _Msg(ctypes.Structure):
    """Windows `MSG` 구조체의 앞 두 칸 — 창 핸들과 메시지 번호만 읽는다."""

    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint)]


class _Timeline(QObject):
    """Qt 이벤트 배달 시작 · 창 메시지 · 목록 열 배치 표지를 시각과 함께 쌓는다."""

    def __init__(self) -> None:
        super().__init__()
        self.marks: deque[tuple[float, str]] = deque(maxlen=TIMELINE_KEEP)
        self.on = False

    def mark(self, label: str) -> None:
        """켜져 있으면 지금 시각에 표지 `label`을 남긴다."""
        if self.on:
            self.marks.append((time.perf_counter(), label))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        if self.on:
            self.marks.append(
                (time.perf_counter(), f"ev {_event_name(event)} {type(watched).__name__}")
            )
        return False


class _NativeLog(QAbstractNativeEventFilter):
    """Windows 창 메시지를 타임라인에 남긴다 — 다른 플랫폼에서는 아무것도 하지 않는다."""

    def __init__(self, timeline: _Timeline) -> None:
        super().__init__()
        self._timeline = timeline

    def nativeEventFilter(self, eventType, message) -> tuple[bool, int]:  # noqa: N802 — Qt의 이름
        if self._timeline.on and bytes(eventType) == _WINDOWS_MSG_TYPE:
            number = _Msg.from_address(int(message)).message
            self._timeline.mark(f"wm {_WM_NAMES.get(number, hex(number))}")
        return False, 0


class _GilTicks:
    """따로 도는 스레드가 GIL을 얻을 때마다 시각을 적는다."""

    def __init__(self) -> None:
        self.times: deque[float] = deque(maxlen=TIMELINE_KEEP)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="bench-gil-ticks", daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.times.append(time.perf_counter())
            time.sleep(GIL_TICK_S)

    def start(self) -> None:
        """스레드를 띄운다."""
        self._thread.start()

    def stop(self) -> None:
        """스레드를 멈추고 끝날 때까지 기다린다."""
        self._stop.set()
        self._thread.join(timeout=5)


def _event_name(event: QEvent) -> str:
    try:
        return event.type().name
    except (AttributeError, ValueError):
        return str(int(event.type()))


def _locate(start: float, end: float, timeline: _Timeline, gil: _GilTicks) -> dict:
    """틱 간격 [start, end] 안에서 표지 없는 가장 긴 틈과 그 앞뒤 표지 · GIL 표지 수를 돌려준다.

    버퍼가 넘쳐 간격 앞쪽 표지가 밀려났으면 `complete`가 거짓이다 — 그 결과의 틈 · 배치 시간은 표지가 없어서가
    아니라 지워져서일 수 있다.
    """
    oldest_mark = timeline.marks[0][0] if timeline.marks else end
    oldest_gil = gil.times[0] if gil.times else end
    complete = oldest_mark <= start and oldest_gil <= start
    inside = [(at, label) for at, label in timeline.marks if start <= at <= end]
    points = [(start, "tick"), *inside, (end, "tick")]
    gap, index = max((points[i + 1][0] - points[i][0], i) for i in range(len(points) - 1))
    gap_start, gap_end = points[index][0], points[index + 1][0]
    gil_in_gap = sum(1 for at in gil.times if gap_start < at < gap_end)
    layout_s = 0.0
    depth, opened = 0, start
    for at, label in inside:
        if label == "layout begin":
            if depth == 0:
                opened = at
            depth += 1
        elif label == "layout end" and depth:
            depth -= 1
            if depth == 0:
                layout_s += at - opened
    kinds = Counter(label.split(" ")[0] + " " + label.split(" ")[1] for _, label in inside)
    return {
        "ms": round((end - start) * 1000, 1),
        "gap_ms": round(gap * 1000, 1),
        "before": [label for _, label in points[max(0, index - 4) : index + 1]],
        "after": [label for _, label in points[index + 1 : index + 4]],
        "gil_ticks_in_gap": gil_in_gap,
        "layout_ms": round(layout_s * 1000, 1),
        "marks_in_stall": len(inside),
        "complete": complete,
        "top_kinds": kinds.most_common(8),
    }


# ================================================================ 창 · 동작


def _item(index: int) -> ContentItem:
    item = ContentItem(
        f"https://example.invalid/video/{index + 1}",
        {
            "title": f"{TITLE} {index}",
            "category": "",
            "channelName": f"벤치마크 채널 {index % 17}",
            "createdDate": "2026-10-26 10:00:00",
            "duration": 3600,
        },
        [[1080, "u1080"]],
        None,
        "",
        FOLDER,
        "video",
        None,
    )
    item.downloadState = DownloadState.FINISHED if index % 2 else DownloadState.WAITING
    return item


def _window(cards: int) -> VodDownloader:
    win = VodDownloader()
    win.hide()
    # 앱이 부른 resize()를 끌기로 보지 않게 끊는다 — macOS 실제 화면에서는 spontaneous로 돌아온다(#803)
    win.resizeWatch.resizingChanged.disconnect(win.listView.setResizing)
    win.resize(START_WIDTH, HEIGHT)
    for index in range(cards):
        win.contentManager.model.addItem(_item(index))
    win.show()
    for _ in range(3):
        QApplication.processEvents()
    return win


def _resizer(win: VodDownloader, counter: list[int]) -> QTimer:
    timer = QTimer(win)
    timer.setInterval(RESIZE_EVERY_MS)

    def resize() -> None:
        win.resize(RESIZE_WIDTHS[counter[0] % len(RESIZE_WIDTHS)], win.height())
        counter[0] += 1

    timer.timeout.connect(resize)
    return timer


def _scroller(win: VodDownloader, counter: list[int]) -> QTimer:
    timer = QTimer(win)
    timer.setInterval(SCROLL_EVERY_MS)
    bar = win.listView.verticalScrollBar()
    direction = [1]

    def scroll() -> None:
        value = bar.value() + direction[0] * SCROLL_STEP
        if value >= bar.maximum() or value <= bar.minimum():
            direction[0] = -direction[0]
        bar.setValue(max(bar.minimum(), min(bar.maximum(), value)))
        counter[0] += 1

    timer.timeout.connect(scroll)
    return timer


def _run(action: QTimer, timeline: _Timeline | None) -> list[tuple[float, float]]:
    """`SECONDS` 동안 동작을 돌리며 틱 시각을 모아 (앞 틱, 이 틱) 간격 목록을 돌려준다."""
    ticks: list[float] = []
    tick = QTimer()
    tick.setTimerType(Qt.TimerType.PreciseTimer)
    tick.setInterval(TICK_MS)
    tick.timeout.connect(lambda: ticks.append(time.perf_counter()))
    if timeline is not None:
        timeline.on = True
    tick.start()
    action.start()
    deadline = time.perf_counter() + SECONDS
    while time.perf_counter() < deadline:
        QApplication.processEvents()
        time.sleep(0.0005)
    action.stop()
    # 끝 시각을 넘겨 멈춘 마지막 간격도 닫는다 — 다음 틱이 올 때까지 이벤트를 처리한다
    last = len(ticks)
    wait_until = time.perf_counter() + LAST_TICK_WAIT_S
    while len(ticks) == last and time.perf_counter() < wait_until:
        QApplication.processEvents()
        time.sleep(0.0005)
    tick.stop()
    if timeline is not None:
        timeline.on = False
    return list(zip(ticks, ticks[1:], strict=False))


def _lag_summary(spans: list[tuple[float, float]]) -> dict:
    gaps = sorted(((end - start) * 1000 for start, end in spans), reverse=True)
    lags = [max(0.0, gap - TICK_MS) for gap in gaps]
    return {
        "max_gap_ms": round(gaps[0], 1) if gaps else 0.0,
        "over_50": sum(1 for gap in gaps if gap > 50),
        "over_100": sum(1 for gap in gaps if gap > 100),
        "over_250": sum(1 for gap in gaps if gap > 250),
        "avg_lag_ms": round(sum(lags) / len(lags), 2) if lags else 0.0,
        "top_ms": [round(gap, 1) for gap in gaps[:5]],
    }


def _measure(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    cards: int,
    make_action: Callable[[VodDownloader, list[int]], QTimer],
) -> dict:
    """지연 회차 `REPS`번과 자리 찾기 회차 한 번을 돌려 기록할 값을 돌려준다."""
    timeline = _Timeline()
    original = view_module._CardColumn.setGeometry

    def marked(layout: view_module._CardColumn, rect: QRect) -> None:
        timeline.mark("layout begin")
        try:
            original(layout, rect)
        finally:
            timeline.mark("layout end")

    # Qt가 부르는 가상 함수라 레이아웃을 만들기 전에 갈아 끼운다
    monkeypatch.setattr(view_module._CardColumn, "setGeometry", marked)
    app = QApplication.instance()
    native = _NativeLog(timeline)
    gil = _GilTicks()
    with qtbot.capture_exceptions() as caught:
        win = _window(cards)
        assert win.isVisible()
        counter = [0]
        action = make_action(win, counter)
        reps = [_lag_summary(_run(action, None)) for _ in range(REPS)]
        app.installEventFilter(timeline)
        app.installNativeEventFilter(native)
        gil.start()
        try:
            spans = _run(action, timeline)
        finally:
            gil.stop()
            app.removeNativeEventFilter(native)
            app.removeEventFilter(timeline)
        stalls = sorted(
            (span for span in spans if (span[1] - span[0]) * 1000 > STALL_MS),
            key=lambda span: span[0] - span[1],
        )[:TOP_STALLS]
        located = [_locate(start, end, timeline, gil) for start, end in stalls]
    assert [type(error).__name__ for _, error, _ in caught] == []
    assert counter[0] > 0  # 동작이 실제로 돌았다
    return {
        "cards": cards,
        "seconds": SECONDS,
        "actions": counter[0],
        "reps_lag": reps,
        "located_lag": _lag_summary(spans),
        "located": located,
        "platform": QApplication.platformName(),
    }


def _record(record_property: Callable[[str, object], None], values: dict) -> None:
    record_property("bench", json.dumps(values, ensure_ascii=False, sort_keys=True))


# ================================================================ 경우


@pytest.mark.parametrize("cards", [0, *CARD_COUNTS], ids=lambda count: f"n{count:04d}")
def test_stall_resize(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    cards: int,
) -> None:
    """앱이 창 폭을 50ms마다 바꾸면 예외 없이 크기 바꾸기가 돌아야 한다 (#232).

    카드 0 · 100 · 300 · 1000장, 창 높이 760, 폭 900 → 1300 → 700 → 1100 되풀이(`win.resize`, 끌기 알림 끊음)
    -> 잡힌 예외 0, 크기 바꾸기 1번 이상
    """
    values = _measure(qtbot, monkeypatch, cards, _resizer)
    _record(record_property, {"bench": "S1", "case": "resize", **values})


@pytest.mark.parametrize("cards", CARD_COUNTS, ids=lambda count: f"n{count:04d}")
def test_stall_scroll(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    cards: int,
) -> None:
    """스크롤 값을 16ms마다 120씩 옮기면 예외 없이 스크롤이 돌아야 한다 (#232).

    카드 100 · 300 · 1000장, 창 높이 760 · 폭 1100, 스크롤 값 120씩 위아래 되풀이
    -> 잡힌 예외 0, 스크롤 1번 이상
    """
    values = _measure(qtbot, monkeypatch, cards, _scroller)
    _record(record_property, {"bench": "S2", "case": "scroll", **values})


def test_stall_idle(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    """동작 없이 카드 300장 창을 띄워 두면 예외 없이 틱이 돌아야 한다 — 대조군 (#232).

    카드 300장, 창 높이 760 · 폭 1100, 아무 동작 없음(간격 1시간 타이머)
    -> 잡힌 예외 0
    """

    def idle(win: VodDownloader, counter: list[int]) -> QTimer:
        counter[0] = 1
        timer = QTimer(win)
        timer.setInterval(3_600_000)
        return timer

    values = _measure(qtbot, monkeypatch, 300, idle)
    _record(record_property, {"bench": "S0", "case": "idle", **values})
