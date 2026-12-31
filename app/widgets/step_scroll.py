"""스크롤 영역의 휠 스크롤을 한 칸씩 부드럽게 굴린다 — 앱의 휠 스크롤 공용 부품 (#599 · #711).

쓰는 곳과 한 칸(오너 2026-11-14 「한 칸씩 내리게」 · 2026-12-03 「설정 창도 부드럽게」):

- 카드 목록 — 카드 한 장(81px). 스크롤 위치를 칸 경계에 맞춘다(`snap=True`). 터치패드 제스처 동안만 손가락을
  따라 칸 사이에 서고, 손을 떼면 가까운 칸 경계로 간다
- 설정 창 탭 쪽 — 옵션 한 행(48px). 칸 경계에 맞추지 않는다
- 구간 창 목록 — 구간 한 줄(글꼴에 따라 바뀌어 함수로 준다). 칸 경계에 맞추지 않는다

칸 경계는 0, 칸, 2칸, …에 맨 끝(스크롤 범위의 최댓값)을 더한 자리다. 전체 높이가 칸의 배수가 아니면
(목록 위아래 여백 · 창 높이) 맨 끝은 칸 경계가 아니다 — 마지막 카드가 다 보이도록 맨 끝도 설 수 있는
자리로 둔다. 맨 끝 바로 앞 칸에서 한 칸 내리면 맨 끝으로, 맨 끝에서 한 칸 올리면 그 앞 칸 경계로 간다.
칸 경계에 맞추지 않는 영역은 범위 안의 모든 자리가 설 수 있는 자리다.
"""

import math
from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QAbstractScrollArea, QAbstractSlider

from app.widgets import frame_clock
from app.widgets.frame_clock import FrameClock, Glide

# 한 칸을 움직이는 휠의 양 — 마우스 휠 한 칸(angleDelta 120, 1/8도 단위 — Qt 문서)이 한 칸이다(오너
# 2026-11-14 「한 칸씩 내리게」). 고해상도 휠 · 터치패드의 작은 값은 이만큼 모아 한 칸씩
WHEEL_NOTCH = 120

# 휠로 칸을 옮기는 애니메이션 시간(ms, ease-out) — 오너 2026-11-14 「부드럽게」. 앱의 모든 휠 스크롤이 이
# 한 값을 쓴다(#711). 0이거나 설정 「부드러운 애니메이션」이 꺼져 있으면 바로 옮긴다. 굴리는 중에 다음 휠이
# 오면 목표 칸을 더해 지금 자리에서 다시 이 시간으로 간다
SCROLL_ANIMATION_MS = 120

# 터치패드 End 뒤 제스처가 끝났다고 보기까지 기다리는 시간(ms) — 손을 뗀 End 뒤에는 관성(Momentum)이 이어질
# 수 있어 바로 칸에 맞추지 않는다. 관성은 화면 한 프레임(약 16ms) 간격으로 오므로 몇 프레임을 기다린다(#770)
TOUCH_END_MS = 80

# End 없이 터치패드 입력이 끊긴 제스처를 끝났다고 보는 시간(ms) — End를 보내지 않는 장치 · phase 없는
# pixelDelta를 위한 것이다. 관성 사이 간격(한 프레임)보다 넉넉히 길게 둔다(#770)
TOUCH_IDLE_MS = 150

# 스크롤바 동작 가운데 아래로 · 위로 걸음 — 그 자리를 칸 경계로 맞춘다. 페이지는 뷰포트 높이라 칸의 배수가
# 아니고, 화살표 한 걸음도 칸 경계가 아닌 자리(맨 끝 · 굴리다 멈춘 자리)에서 시작하면 경계를 벗어난다
_STEPS_DOWN = (
    QAbstractSlider.SliderAction.SliderSingleStepAdd,
    QAbstractSlider.SliderAction.SliderPageStepAdd,
)
_STEPS_UP = (
    QAbstractSlider.SliderAction.SliderSingleStepSub,
    QAbstractSlider.SliderAction.SliderPageStepSub,
)


def _always() -> bool:
    return True


def _isTouch(event: QWheelEvent) -> bool:
    """터치패드 입력인지 — phase가 있거나(맥 트랙패드 · Magic Mouse · libinput) pixelDelta가 있다.

    마우스 휠은 phase가 `NoScrollPhase`이고 pixelDelta가 없다. pixelDelta도 phase도 없는 작은 angleDelta(Windows
    정밀 터치패드 · 고해상도 휠)는 둘을 가를 수 없어 마우스 휠로 본다(#770).
    """
    return event.phase() != Qt.ScrollPhase.NoScrollPhase or bool(event.pixelDelta().y())


class StepScroller(QObject):
    """스크롤 영역 하나의 세로 휠 스크롤을 한 칸씩 부드럽게 맡는다.

    휠은 스크롤바에 건 이벤트 필터가 `wheel`로 돌린다. 스크롤바 위의 휠은 스크롤바가 받고(#608 리뷰), 뷰포트
    위의 휠은 Qt 스크롤 영역의 기본 `wheelEvent`가 세로 스크롤바로 보내므로 영역이 `wheelEvent`를 고치지 않아도
    이 필터에 온다(#711). 그대로 두면 스크롤바는 한 번에 휠 줄 수 × singleStep만큼 간다. 그 밖(스크롤바
    화살표 · 손잡이 · 바탕 누름 · 범위 바뀜)은 스스로 스크롤바 시그널에 건다.

    칸 경계에 맞추는 영역(`snap=True` — 카드 목록):

    - 마우스 휠(phase 없음 · pixelDelta 없음): 한 칸(`WHEEL_NOTCH`)의 angleDelta를 모아 한 칸. 방향이
      바뀌면 모은 값을 버린다
    - 터치패드(phase가 `NoScrollPhase`가 아니거나 pixelDelta가 있음): 제스처 동안 손가락을 1:1로 따라가 칸
      사이에도 선다. pixelDelta가 없으면 angleDelta를 칸 비율로 옮긴다. 손을 떼면 가까운 칸 경계로 미끄러져
      간다 — End 뒤 `TOUCH_END_MS` 안에 관성이 이어지지 않거나, 입력이 `TOUCH_IDLE_MS` 동안 끊기면 끝으로
      본다. 제스처 동안 범위가 바뀌어도 칸 맞추기는 끝날 때 한다(#770)
    - 화살표는 다음 칸 경계(singleStep = 칸), 바탕 누름(페이지)은 넘어간 칸을 버린 칸 경계
    - 범위가 바뀌어(창 크기 · 카드 추가 · 지우기 · 필터) 위치가 칸 경계를 벗어나면 가장 가까운 칸 경계로
      바로 옮긴다. 맨 끝에 있던 목록은 새 맨 끝에 남는다 — 마지막 카드가 다 보인 채다
    - 손잡이를 놓으면 가까운 칸 경계로 미끄러져 간다

    칸 경계에 맞추지 않는 영역(`snap=False` — 설정 창 · 구간 창, #711):

    - 휠: angleDelta 한 칸(`WHEEL_NOTCH`)에 한 칸 거리. 고해상도 휠의 작은 값은 그 비율만큼 간다
    - pixelDelta(터치패드 등)는 애니메이션 없이 그 픽셀만큼 바로 옮겨 손가락을 그대로 따라간다
    - 화살표 · 페이지 · 키보드 · 손잡이 끌기는 Qt 그대로다(singleStep을 바꾸지 않는다)

    둘 다:

    - 이 방향으로 더 움직일 수 없으면 받지 않아 Qt가 부모로 넘긴다
    - 휠로 옮기는 자리는 `SCROLL_ANIMATION_MS` 동안 미끄러져 간다. 굴리는 중의 다음 휠은 목표에 더한다.
      스크롤바를 직접 만지면 그 자리에서 멈춘다. `animate`가 거짓이면(설정 「부드러운 애니메이션」 끔) 바로
      옮긴다 — 부를 때마다 읽어 설정을 바꾸면 다음 휠부터 따른다

    미끄러짐은 창의 frame clock이 화면 주사율에 맞춰 굴리고, 값은 시작부터 지난 시간으로 정한다(#808).
    굴리는 동안만 시계에 등록한다 — 끝나면 빼므로 쉬는 동안은 타이머가 없다(카드의 모션 객체는 움직이는
    동안만 있다, #571).

    Args:
        area: 맡을 스크롤 영역 — 이 객체의 부모가 된다
        cell: 한 칸 거리(px). 정수, 또는 지금 거리를 돌려주는 함수(항목 높이가 글꼴에 따라 바뀔 때) — 함수는
            휠마다 부른다. `snap=True`면 만들 때 한 번 읽어 고정한다(칸 경계가 움직이면 안 된다)
        animate: 애니메이션을 쓸지 돌려주는 함수(기본: 늘 참)
        snap: 스크롤 위치를 칸 경계에 맞출지
    """

    def __init__(
        self,
        area: QAbstractScrollArea,
        cell: int | Callable[[], int],
        animate: Callable[[], bool] = _always,
        snap: bool = True,
    ) -> None:
        super().__init__(area)
        self._area = area
        # 휠마다 한 칸 거리(px)를 읽는 함수 — 칸 경계에 맞추지 않는 영역에 함수를 줬을 때만
        self._cellOf = cell if callable(cell) and not snap else None
        # 한 칸 높이(px) — 칸 경계의 단위. 휠마다 읽는 함수가 있으면 쓰지 않는다
        self._cell = cell() if callable(cell) and snap else (0 if callable(cell) else cell)
        self._animate = animate
        self._snap = snap
        self._lastMaximum = area.verticalScrollBar().maximum()  # 바로 앞 범위의 맨 끝
        self._rest = 0  # 아직 한 칸 몫이 차지 않은 휠 값 — 아래 _byPixels의 단위
        self._byPixels = False  # _rest가 pixelDelta(px) 값인지 — 아니면 angleDelta
        self._target = 0  # 굴리는 중이면 가는 자리 — 굴리지 않을 때는 쓰지 않는다
        self._slide: Glide | None = None  # 굴리는 중이면 그 미끄러짐 — 끝 값은 늘 _target과 같다
        self._clock: FrameClock | None = None  # 굴리는 동안 등록한 frame clock
        self._holding = False  # 범위가 바뀌어도 자리를 옮기지 않는 중인지(`setHolding`)
        self._touching = False  # 터치패드 제스처가 이어지는 중인지 — 칸 경계에 맞추는 영역만 쓴다
        # 터치패드 제스처의 끝을 알리는 타이머 — 입력마다 다시 건다
        self._touchTimer = QTimer(self)
        self._touchTimer.setSingleShot(True)
        self._touchTimer.timeout.connect(self._endTouch)
        bar = area.verticalScrollBar()
        bar.sliderPressed.connect(self.stop)
        bar.actionTriggered.connect(self._onBarAction)
        bar.rangeChanged.connect(self._onRangeChanged)
        if snap:
            bar.setSingleStep(self._cell)
            bar.sliderReleased.connect(self._snapReleased)
        bar.installEventFilter(self)  # 스크롤바 위의 휠 — 이 스크롤바 하나에만 건다

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """스크롤바 위의 휠을 `wheel`로 돌린다 — 받았으면 스크롤바의 기본 처리(여러 줄 이동)를 막는다."""
        if event.type() == QEvent.Type.Wheel and obj is self._bar():
            self.wheel(event)
            return event.isAccepted()
        return False

    # ---- 칸 경계 ----

    def _last(self) -> int:
        """맨 끝 자리의 칸 번호 — 맨 끝이 칸 경계가 아니면 그 앞 칸 다음 번호다."""
        return math.ceil(self._bar().maximum() / self._cell)

    def _place(self, index: int) -> int:
        """칸 번호의 스크롤 위치 — 맨 끝 칸은 스크롤 범위의 최댓값."""
        bar = self._bar()
        index = min(max(index, 0), self._last())
        return min(index * self._cell, bar.maximum())

    def _index(self, value: int) -> int:
        """스크롤 위치에서 가장 가까운 칸 경계의 칸 번호."""
        bar = self._bar()
        value = min(max(value, 0), bar.maximum())
        below = value // self._cell
        candidates = (below, below + 1)
        return min(candidates, key=lambda index: (abs(self._place(index) - value), index))

    def boundary(self, value: int) -> int:
        """value에서 가장 가까운 칸 경계(맨 끝 포함) — 칸 경계에 맞추지 않으면 범위 안으로 자른 value."""
        if not self._snap:
            bar = self._bar()
            return min(max(value, bar.minimum()), bar.maximum())
        return self._place(self._index(value))

    def isOnBoundary(self, value: int) -> bool:
        """value가 칸 경계(맨 끝 포함)인지."""
        return self.boundary(value) == value

    def revealPlace(self, top: int, bottom: int) -> int:
        """콘텐츠의 top ~ bottom(끝 포함 안 함)이 뷰포트 안에 들도록 가장 적게 움직인 칸 경계.

        이미 다 보이면 지금 위치. 위로 벗어났으면 top이 들어오는 칸 경계까지 올리고, 아래로 벗어났으면
        bottom이 들어오는 칸 경계까지 내린다. 뷰포트보다 크면 위를 먼저 보인다.
        """
        value = self.target()
        height = self._area.viewport().height()
        if top < value:
            return self._place(top // self._cell)
        if bottom > value + height:
            index = math.ceil((bottom - height) / self._cell)
            place = self._place(index)
            return place if place <= top else self._place(top // self._cell)
        return value

    def setHolding(self, on: bool) -> None:
        """켠 동안에는 범위가 바뀌어도 자리를 옮기지 않는다 — 맨 끝에 있던 목록도 새 맨 끝으로 가지 않는다.

        저장된 카드를 되살리는 동안 카드 목록이 쓴다. 사용자가 넣은 카드가 아니라서 보던 카드를 그대로 둔다.
        굴리는 중이면 끌 때 가던 목표만 새 범위의 칸 경계로 맞춘다.
        """
        self._holding = on
        if not on and self._slide is not None:
            self._target = self.boundary(self._target)
            self._slide.end = self._target

    def shift(self, distance: int) -> None:
        """위쪽 내용의 높이가 `distance`만큼 바뀌었다 — 지금 자리와 굴리는 중인 자리를 함께 옮긴다."""
        if self._slide is not None:
            self._target += distance
            self._slide.start += distance
            self._slide.end += distance
        self._bar().setValue(self._bar().value() + distance)

    # ---- 굴리기 ----

    def target(self) -> int:
        """가려는 스크롤 위치 — 굴리는 중이면 가는 자리, 아니면 지금 위치."""
        if self.isAnimating():
            return self._target
        return self._bar().value()

    def isAnimating(self) -> bool:
        """휠로 옮긴 자리로 아직 미끄러져 가는 중인지."""
        return self._slide is not None

    def wheel(self, event: QWheelEvent) -> None:
        """휠 한 칸에 한 칸씩 움직인다 — 더 움직일 수 없는 방향이면 받지 않는다(ignore).

        칸 경계에 맞추는 영역의 터치패드 입력은 `_touch`가 손가락을 따라간다(#770).
        """
        if self._snap and _isTouch(event):
            self._touch(event)
            return
        if self._touching:
            # 제스처 중에 온 마우스 휠 — 제스처를 끝내 칸 경계로 보낸 뒤 그 칸에서 휠 길로 간다. 끝내기만 하면
            # 휠이 한 칸이 안 찰 때 목록이 칸 사이에 남는다
            self._endTouch()
        pixels = event.pixelDelta().y()
        by_pixels = bool(pixels)
        amount = pixels if by_pixels else event.angleDelta().y()
        if not amount:
            event.ignore()
            return
        if by_pixels != self._byPixels or self._rest * amount < 0:
            self._rest = 0
        self._byPixels = by_pixels
        bar = self._bar()
        target = self.target()
        # 칸 경계에 맞추지 않는 pixelDelta는 굴리기를 멈추고 지금 자리에서 움직인다 — 끝도 지금 자리로 본다.
        # 가던 목표로 보면 맨 끝으로 굴러가는 중에 온 같은 방향 손가락 입력이 남은 거리가 있어도 버려진다
        start = bar.value() if by_pixels and not self._snap else target
        # 휠을 위로(+) 굴리면 위치가 줄어든다 — 그 방향의 끝이면 부모에 넘긴다
        if self._atEnd(start, amount):
            self._rest = 0
            # 가던 목표만 끝이면 받고 굴리기를 그대로 둔다 — 넘기면 스크롤바의 기본 처리가 굴리기를 멈추고
            # 지금 자리에서 Qt 거리만큼 움직인다(#725 리뷰)
            if self._atEnd(bar.value(), amount):
                event.ignore()
            else:
                event.accept()
            return
        if not self._snap:
            self._glide(amount, by_pixels)
            event.accept()
            return
        # 여기 오는 것은 마우스 휠의 angleDelta뿐이다 — pixelDelta는 위에서 `_touch`로 갔다
        self._rest += amount
        steps = int(self._rest / WHEEL_NOTCH)  # 0 쪽으로 버린다 — 남은 값은 다음 휠에 더한다
        self._rest -= steps * WHEEL_NOTCH
        if steps:
            self.scrollTo(self._place(self._index(target) - steps))
        event.accept()

    def _touch(self, event: QWheelEvent) -> None:
        """터치패드 입력 하나 — 손가락이 움직인 만큼 바로 옮기고, 제스처가 끝나는 때를 다시 잡는다.

        제스처의 첫 입력이면 굴리기를 그 자리에서 멈추고 모은 휠 값을 버린다. End 뒤 칸 맞추기 전에 온
        Begin도 새 제스처라 앞 제스처의 나머지를 버린다(#771 리뷰). End면 관성이 이어질 수 있어
        `TOUCH_END_MS`, 그 밖은 `TOUCH_IDLE_MS` 뒤에 `_endTouch`가 칸 경계로 맞춘다 — 그 안에 다음 입력이
        오면 다시 기다린다(#770).

        1px이 안 돼 나머지로만 모은 각도 입력도 받는다(accept) — 넘기면 스크롤바 위에서는 스크롤바의 기본
        처리가 같은 입력으로 목록을 따로 움직인다(#771 리뷰).
        """
        if not self._touching:
            self._touching = True
            self._rest = 0
            self.stop()
        elif event.phase() == Qt.ScrollPhase.ScrollBegin:
            self._rest = 0
        ended = event.phase() == Qt.ScrollPhase.ScrollEnd
        self._touchTimer.start(TOUCH_END_MS if ended else TOUCH_IDLE_MS)
        pixels = event.pixelDelta().y()
        angle = event.angleDelta().y()
        amount = pixels if pixels else self._touchAngle(angle)
        direction = pixels if pixels else angle
        bar = self._bar()
        # 휠을 위로(+) 굴리면 위치가 줄어든다 — 입력이 없거나 그 방향의 끝이면 부모에 넘긴다
        if not direction or self._atEnd(bar.value(), direction):
            event.ignore()
            return
        if amount:
            self.stop()
            bar.setValue(bar.value() - amount)
        event.accept()

    def _touchAngle(self, angle: int) -> int:
        """pixelDelta 없는 터치패드 입력의 angleDelta를 움직일 픽셀로 바꾼다.

        angleDelta 한 칸(`WHEEL_NOTCH`)이 한 칸 거리다. 1px이 안 되는 나머지는 `_rest`에 남겨 다음 입력에
        더한다 — 작은 값을 이어 받아도 합이 같은 양의 한 번 입력과 같다. 방향이 바뀌면 나머지를 버린다.
        """
        if self._rest * angle < 0:
            self._rest = 0
        self._rest += angle * self._cell
        pixels = int(self._rest / WHEEL_NOTCH)  # 0 쪽으로 버린다 — 남은 값은 다음 입력에 더한다
        self._rest -= pixels * WHEEL_NOTCH
        return pixels

    def _endTouch(self) -> None:
        """터치패드 제스처가 끝났다 — 지금 자리에서 가까운 칸 경계로 미끄러져 간다.

        손잡이를 끄는 중이면 맞추지 않는다 — 놓을 때 `_snapReleased`가 맞춘다.
        """
        if not self._touching:
            return
        self._cancelTouch()
        bar = self._bar()
        if bar.isSliderDown():
            return
        self.scrollTo(bar.value())

    def _cancelTouch(self) -> None:
        """터치패드 제스처를 칸 맞추기 없이 끝낸다 — 제스처의 나머지(`_touchAngle`)는 버린다."""
        self._touching = False
        self._touchTimer.stop()
        self._rest = 0

    def _atEnd(self, value: int, amount: int) -> bool:
        """value가 휠 amount 방향의 끝인지 — 위로(+)면 맨 위, 아래로(−)면 맨 끝."""
        bar = self._bar()
        return (amount > 0 and value <= bar.minimum()) or (amount < 0 and value >= bar.maximum())

    def _glide(self, amount: int, by_pixels: bool) -> None:
        """칸 경계에 맞추지 않는 영역의 휠 — pixelDelta는 바로 따라가고 angleDelta는 비율만큼 미끄러진다.

        angleDelta 한 칸(`WHEEL_NOTCH`)이 한 칸 거리다. 1px이 안 되는 나머지는 `_rest`에 남겨 다음 휠에
        더한다 — 고해상도 휠의 작은 값이 버려지지 않는다.
        """
        if by_pixels:
            self.stop()
            self._bar().setValue(self.boundary(self._bar().value() - amount))
            return
        cell = self._cellOf() if self._cellOf is not None else self._cell
        self._rest += amount * cell
        pixels = int(self._rest / WHEEL_NOTCH)  # 0 쪽으로 버린다 — 남은 값은 다음 휠에 더한다
        self._rest -= pixels * WHEEL_NOTCH
        if pixels:
            self.scrollTo(self.target() - pixels)

    def scrollTo(self, value: int, animate: bool = True) -> None:
        """스크롤 위치를 value에서 가장 가까운 칸 경계로 — 숨어 있거나 시간이 0이거나 애니메이션을 끄면 바로 놓는다."""
        bar = self._bar()
        target = self.boundary(value)
        self.stop()
        if (
            not animate
            or SCROLL_ANIMATION_MS <= 0
            or not self._animate()
            or not self._area.isVisible()
            or target == bar.value()
        ):
            bar.setValue(target)
            return
        self._target = target
        self._slide = Glide(bar.value(), target, SCROLL_ANIMATION_MS, frame_clock.now_ms())
        self._clock = FrameClock.of(self._area)
        self._clock.start(self, self._onFrame)

    def stop(self) -> None:
        """굴리기를 그 자리에서 멈추고 frame clock에서 뺀다 — 굴리는 중이 아니면 아무것도 하지 않는다."""
        self._slide = None
        clock, self._clock = self._clock, None
        if clock is not None:
            clock.stop(self)

    def finish(self) -> None:
        """굴리는 중이면 멈추고 목표 자리(범위 안의 칸 경계)에 바로 놓는다."""
        if not self.isAnimating():
            return
        self.stop()
        self._bar().setValue(self.boundary(self._target))

    def _bar(self) -> QAbstractSlider:
        return self._area.verticalScrollBar()

    def _onFrame(self, now: float) -> None:
        """frame clock의 한 프레임 — 지난 시간의 자리에 놓고, 시간이 다 됐으면 목표에 놓고 끝낸다."""
        glide = self._slide
        if glide is None:
            return
        self._bar().setValue(round(glide.value(now)))
        if glide.isDone(now) and self._slide is glide:
            self._onGlideFinished()

    def _onGlideFinished(self) -> None:
        """굴리기가 끝났다 — 굴리는 동안 범위가 바뀌어 목표가 칸 경계가 아니게 됐으면 맞춘다."""
        self.stop()
        bar = self._bar()
        if not self.isOnBoundary(bar.value()):
            bar.setValue(self.boundary(bar.value()))

    def _onBarAction(self, action: int) -> None:
        """스크롤바를 직접 만졌다 — 굴리기를 멈추고, 화살표 · 페이지 걸음이면 칸 경계로 맞춘다.

        걸음은 시작 자리 다음(앞) 칸 경계까지는 꼭 가고, 페이지가 그보다 멀면 넘어간 칸을 버린 경계에 선다.

        신호가 올 때 sliderPosition은 이미 걸음만큼 옮겨져 있고 값에는 아직 들지 않았다(Qt 문서) —
        여기서 고친 자리가 값이 된다.
        """
        self.stop()
        if not self._snap:
            return
        action = QAbstractSlider.SliderAction(action)  # 시그널은 정수로 온다
        bar = self._bar()
        position = bar.sliderPosition()
        start = bar.value()
        if action in _STEPS_DOWN:
            index = max(self._floorIndex(position), self._floorIndex(start) + 1)
        elif action in _STEPS_UP:
            index = min(self._ceilIndex(position), self._ceilIndex(start) - 1)
        else:
            return
        bar.setSliderPosition(self._place(index))

    def _floorIndex(self, value: int) -> int:
        """value 이하에서 가장 큰 칸 경계의 칸 번호(맨 끝이면 맨 끝 칸)."""
        if value >= self._bar().maximum():
            return self._last()
        return max(value, 0) // self._cell

    def _ceilIndex(self, value: int) -> int:
        """value 이상에서 가장 작은 칸 경계의 칸 번호."""
        return math.ceil(max(value, 0) / self._cell)

    def _snapReleased(self) -> None:
        """손잡이를 놓은 자리를 가까운 칸 경계로 맞춘다."""
        self.scrollTo(self._bar().value())

    def _onRangeChanged(self, _minimum: int, _maximum: int) -> None:
        """범위가 바뀌었다 — 손잡이를 끄는 중이 아니고 굴리는 중도 아니면 가까운 칸 경계로 바로 옮긴다.

        앞 범위의 맨 끝(0보다 큼)에 있었으면 새 맨 끝으로 옮긴다. 굴리는 중이면 끝날 때
        맞춘다(`_onGlideFinished`) — 다만 앞 맨 끝으로 가던 중이면 목표를 새 맨 끝으로 바꾼다. 그대로 두면
        앞 맨 끝에 선 뒤 새 범위의 칸 경계로 되돌아가 맨 끝에 남지 않는다(#608 리뷰). 신호가 올 때 값은 아직
        앞 범위의 값이다 — Qt는 이 신호 뒤에 값을 새 범위로 다시 자르고, 여기서 고친 값은 범위 안이라 그대로
        남는다.
        """
        bar = self._bar()
        if self._holding:
            self._lastMaximum = bar.maximum()
            return
        if not self._snap:
            # 칸 경계에 맞추지 않는다 — 가던 목표만 새 범위 안으로 자른다(Qt가 값을 자른다)
            self._lastMaximum = bar.maximum()
            if self.isAnimating() and self._target != self.boundary(self._target):
                self._target = self.boundary(self._target)
                self._slide.end = self._target
            return
        was_end = self._lastMaximum > 0 and bar.value() >= self._lastMaximum
        heading_end = (
            self.isAnimating() and self._lastMaximum > 0 and self._target >= self._lastMaximum
        )
        self._lastMaximum = bar.maximum()
        if heading_end and self._target != bar.maximum():
            self._target = bar.maximum()
            self._slide.end = self._target
        if bar.isSliderDown() or self.isAnimating():
            return
        if was_end:
            if bar.value() != bar.maximum():
                bar.setValue(bar.maximum())
            return
        # 터치패드 제스처 중이면 칸 경계는 끝날 때 `_endTouch`가 맞춘다 — 맨 끝에 남기는 것은 위에서 했다(#770)
        if self._touching:
            return
        value = min(bar.value(), bar.maximum())
        place = self.boundary(value)
        if place != bar.value():
            bar.setValue(place)
