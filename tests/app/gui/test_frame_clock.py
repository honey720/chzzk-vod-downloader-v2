"""frame clock과 휠 미끄러짐 — 지난 시간으로 값을 정하고, 화면 주사율로 간격을 정하고, 쉬면 멈춘다 (#808).

시각은 테스트가 정한다(`frame_clock.now_ms`를 바꾼다). 불규칙한 프레임은 `FrameClock.pulse`를 테스트가 정한
시각마다 불러 만든다 — 그 사이에는 이벤트 루프를 돌리지 않는다. 기대값은 이 파일의 OutCubic 식으로 낸다.
"""

from collections.abc import Callable, Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QObject
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget

import app.widgets.step_scroll as step_scroll
from app.widgets import frame_clock
from app.widgets.frame_clock import FrameClock
from app.widgets.step_scroll import StepScroller

SLIDE_MS = 120  # 미끄러짐 시간(ms) — 제품 기본값과 같게 건다
DISTANCE = 400  # 미끄러지는 거리(px)
START_MS = 1000.0  # 테스트 시계의 시작 시각(ms)
CONTENT_HEIGHT = 5000  # 스크롤할 내용 높이(px)
SETTLE_MS = 2000  # 실제 시계로 미끄러짐이 끝나기를 기다리는 한도(ms)


def _eased(elapsed_ms: float) -> int:
    """OutCubic 식으로 낸 elapsed_ms 때의 스크롤 값 — 1 - (1 - x)^3."""
    x = min(1.0, elapsed_ms / SLIDE_MS)
    return round(DISTANCE * (1 - (1 - x) ** 3))


@pytest.fixture
def area(qtbot: QtBot) -> Iterator[QScrollArea]:
    """긴 내용을 든 스크롤 영역 하나를 띄운다 — 창은 테스트가 끝날 때까지 붙잡는다."""
    widget = QScrollArea()
    qtbot.addWidget(widget)
    content = QWidget()
    content.setFixedSize(200, CONTENT_HEIGHT)
    widget.setWidget(content)
    widget.resize(240, 300)
    widget.show()
    QTest.qWaitForWindowExposed(widget)
    yield widget


@pytest.fixture
def clock_at(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """frame clock의 지금 시각을 정하는 함수 — 처음은 `START_MS`."""
    now = [START_MS]
    monkeypatch.setattr(frame_clock, "now_ms", lambda: now[0])
    monkeypatch.setattr(step_scroll, "SCROLL_ANIMATION_MS", SLIDE_MS)

    def set_now(ms: float) -> None:
        now[0] = ms

    return set_now


def _frame_at(area: QScrollArea, set_now: Callable[[float], None], ms: float) -> None:
    """시각을 ms로 정하고 그 창의 frame clock이 한 프레임을 낸다."""
    set_now(ms)
    FrameClock.of(area).pulse()


# ================================================================ 지난 시간으로 값 정하기


def test_a_slide_with_irregular_frames_ends_exactly_at_its_duration(
    area: QScrollArea, clock_at: Callable[[float], None]
) -> None:
    """미끄러짐이 프레임 간격이 흔들려도 시작 120ms 뒤에 끝나야 한다.

    0 → 400 · 프레임 시각 +3 · +28 · +35 · +75 · +80 · +119.9 -> 굴리는 중,
    +120 프레임 -> 400 · 굴리기 끝
    """
    scroller = StepScroller(area, 81, snap=False)
    bar = area.verticalScrollBar()
    scroller.scrollTo(DISTANCE)
    for offset in (3, 28, 35, 75, 80, 119.9):
        _frame_at(area, clock_at, START_MS + offset)
        assert scroller.isAnimating()
    _frame_at(area, clock_at, START_MS + SLIDE_MS)
    assert bar.value() == DISTANCE
    assert not scroller.isAnimating()


def test_a_slide_value_follows_the_elapsed_time_not_the_frame_count(
    area: QScrollArea, clock_at: Callable[[float], None]
) -> None:
    """미끄러짐 값이 프레임 수와 상관없이 지난 시간의 OutCubic 값이어야 한다.

    0 → 400 · 프레임 +5 · +7 · +60 -> +60 때 값 350, 프레임 +90 -> 394
    """
    scroller = StepScroller(area, 81, snap=False)
    bar = area.verticalScrollBar()
    scroller.scrollTo(DISTANCE)
    for offset in (5, 7, 60):
        _frame_at(area, clock_at, START_MS + offset)
    assert bar.value() == _eased(60)  # 350
    _frame_at(area, clock_at, START_MS + 90)
    assert bar.value() == _eased(90)  # 394


# ================================================================ 쉬면 멈춤


def test_the_clock_stops_after_a_slide_ends(qtbot: QtBot, area: QScrollArea) -> None:
    """frame clock이 미끄러짐이 끝나면 타이머 · 요청 없이 멈춰 있어야 한다.

    실제 시계 · 0 → 400 -> 굴리는 중 · 시계 돎, 끝난 뒤 -> 400 · 시계 멈춤
    """
    scroller = StepScroller(area, 81, snap=False)
    scroller.scrollTo(DISTANCE)
    clock = FrameClock.of(area)
    assert scroller.isAnimating() and clock.isRunning(), "전제 — 굴리는 동안 시계가 돈다"
    qtbot.waitUntil(lambda: not scroller.isAnimating(), timeout=SETTLE_MS)
    assert area.verticalScrollBar().value() == DISTANCE
    assert not clock.isRunning()


def test_the_clock_stops_when_a_slide_is_stopped(area: QScrollArea) -> None:
    """frame clock이 굴리는 중에 `stop`하면 멈춰야 한다.

    0 → 400 · 바로 stop -> 굴리기 끝 · 시계 멈춤
    """
    scroller = StepScroller(area, 81, snap=False)
    scroller.scrollTo(DISTANCE)
    clock = FrameClock.of(area)
    assert clock.isRunning(), "전제"
    scroller.stop()
    assert not scroller.isAnimating()
    assert not clock.isRunning()


def test_the_clock_stops_when_its_last_owner_is_destroyed(area: QScrollArea) -> None:
    """frame clock이 등록한 객체가 파괴되면 멈춰야 한다.

    객체 하나 등록 · 그 객체 파괴 -> 시계 멈춤
    """
    clock = FrameClock(area, vsync=False)
    owner = QObject()
    clock.start(owner, lambda _now: None)
    assert clock.isRunning(), "전제"
    owner.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not clock.isRunning()


def test_one_window_has_one_clock(area: QScrollArea) -> None:
    """같은 창의 두 위젯이 같은 frame clock을 받아야 한다.

    스크롤 영역 · 그 내용 위젯 -> 같은 시계
    """
    assert FrameClock.of(area) is FrameClock.of(area.widget())


# ================================================================ 화면 주사율


@pytest.fixture
def screen_rate(area: QScrollArea) -> Iterator[Callable[[float], None]]:
    """창 화면의 `refreshRateChanged`를 보내는 함수 — 끝나면 원래 주사율을 다시 보낸다."""
    screen = area.windowHandle().screen()
    original = screen.refreshRate()
    yield screen.refreshRateChanged.emit
    screen.refreshRateChanged.emit(original)


def test_a_timer_clock_starts_at_the_screen_frame_interval(area: QScrollArea) -> None:
    """타이머 frame clock 간격이 창 화면 주사율의 한 프레임(ms, 내림)이어야 한다.

    화면 refreshRate r -> int(1000 / r)
    """
    rate = area.windowHandle().screen().refreshRate()
    assert rate > 0, "전제 — 화면이 주사율을 알린다"
    clock = FrameClock(area, vsync=False)
    assert clock.interval() == int(1000 / rate)


def test_a_refresh_rate_change_changes_the_timer_interval(
    area: QScrollArea, screen_rate: Callable[[float], None]
) -> None:
    """타이머 frame clock이 화면 주사율이 바뀌면 간격을 다시 정해야 한다.

    120Hz -> 8ms, 굴리는 중 240Hz -> 4ms · 타이머 계속 돎
    """
    clock = FrameClock(area, vsync=False)
    screen_rate(120.0)
    assert clock.interval() == 8  # int(1000 / 120)
    clock.start(area, lambda _now: None)
    screen_rate(240.0)
    assert clock.interval() == 4  # int(1000 / 240)
    assert clock.isRunning()
    clock.stop(area)


def test_a_zero_refresh_rate_falls_back_to_sixty_hertz(
    area: QScrollArea, screen_rate: Callable[[float], None]
) -> None:
    """타이머 frame clock이 주사율 0을 받으면 60Hz 간격이어야 한다.

    0Hz -> 16ms
    """
    clock = FrameClock(area, vsync=False)
    screen_rate(0.0)
    assert clock.interval() == 16  # int(1000 / 60)


# ================================================================ vsync 갈래


def test_a_vsync_clock_delivers_frames_and_stops_without_owners(
    qtbot: QtBot, area: QScrollArea
) -> None:
    """vsync frame clock이 창 요청으로 프레임을 내고 등록이 빠지면 멈춰야 한다.

    vsync 시계 · 객체 하나 등록 -> 프레임 3번 넘게 옴, 등록 뺌 -> 시계 멈춤 · 프레임 더 안 옴
    """
    clock = FrameClock(area, vsync=True)
    frames: list[float] = []
    owner = QObject()
    clock.start(owner, frames.append)
    qtbot.waitUntil(lambda: len(frames) > 3, timeout=SETTLE_MS)
    clock.stop(owner)
    assert not clock.isRunning()
    count = len(frames)
    QTest.qWait(100)
    assert len(frames) == count


class _PaintCount(QObject):
    """위젯이 받은 `Paint` 이벤트를 센다 — 이벤트는 그대로 넘긴다."""

    def __init__(self, widget: QWidget) -> None:
        super().__init__(widget)
        self.count = 0  # 받은 Paint 이벤트 수
        widget.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Paint면 센다."""
        if event.type() == QEvent.Type.Paint:
            self.count += 1
        return False


def test_a_vsync_clock_does_not_repaint_the_whole_window_each_frame(
    qtbot: QtBot, area: QScrollArea
) -> None:
    """vsync frame clock이 도는 동안 아무것도 바뀌지 않으면 창이 다시 그려지지 않아야 한다.

    vsync 시계 · 아무것도 바꾸지 않는 객체 등록 · 프레임 5번 넘게 -> 창(스크롤 영역) Paint 0번
    """
    QTest.qWait(100)
    paints = _PaintCount(area)
    clock = FrameClock(area, vsync=True)
    frames: list[float] = []
    owner = QObject()
    clock.start(owner, frames.append)
    qtbot.waitUntil(lambda: len(frames) > 5, timeout=SETTLE_MS)
    clock.stop(owner)
    assert paints.count == 0


def test_an_animation_removed_earlier_in_the_same_frame_is_not_called(area: QScrollArea) -> None:
    """frame clock이 같은 프레임에서 앞 애니메이션이 뺀 뒤 애니메이션을 부르지 않아야 한다.

    객체 A · B 차례로 등록, A가 프레임에서 B를 뺌 · 한 프레임 -> A 1번 · B 0번
    """
    clock = FrameClock(area, vsync=False)
    first, second = QObject(), QObject()
    calls: list[str] = []

    def first_step(_now: float) -> None:
        calls.append("A")
        clock.stop(second)

    clock.start(first, first_step)
    clock.start(second, lambda _now: calls.append("B"))
    clock.pulse()
    assert calls == ["A"]
    clock.stop(first)


def test_an_animation_error_does_not_skip_the_later_animations(area: QScrollArea) -> None:
    """frame clock이 앞 애니메이션이 예외를 내도 뒤 애니메이션에 프레임을 주고 그 예외를 내야 한다.

    객체 A(예외) · B 차례로 등록 · 한 프레임 -> B 1번 불림 · ValueError
    """
    clock = FrameClock(area, vsync=False)
    first, second = QObject(), QObject()
    calls: list[str] = []

    def failing_step(_now: float) -> None:
        raise ValueError("A")

    clock.start(first, failing_step)
    clock.start(second, lambda _now: calls.append("B"))
    with pytest.raises(ValueError, match="A"):
        clock.pulse()
    assert calls == ["B"]
    clock.stop(first)
    clock.stop(second)


def test_a_clock_started_before_the_window_exists_follows_the_window_once_shown(
    qtbot: QtBot, screen_rate: Callable[[float], None]
) -> None:
    """창이 생기기 전에 켠 타이머 frame clock이 창이 보이면 그 화면 주사율을 따라야 한다.

    숨은 창에 시계 · 객체 등록 -> 창 보임 · 프레임 한 번 뒤 화면 120Hz -> 간격 8ms
    """
    window = QWidget()
    qtbot.addWidget(window)
    assert window.windowHandle() is None, "전제 — 창이 아직 없다"
    clock = FrameClock(window, vsync=False)
    frames: list[float] = []
    owner = QObject()
    clock.start(owner, frames.append)
    window.show()
    QTest.qWaitForWindowExposed(window)
    count = len(frames)
    qtbot.waitUntil(lambda: len(frames) > count, timeout=SETTLE_MS)
    screen_rate(120.0)
    assert clock.interval() == 8  # int(1000 / 120)
    clock.stop(owner)
