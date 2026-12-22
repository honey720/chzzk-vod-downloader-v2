"""카드 GUI 게이트 공용 헬퍼 (#245 [F] — "거짓 초록" 구조적 차단).

두 헬퍼는 각각 한 가지 우연 통과 경로를 막는다:

- `resize_to()` — 카드는 top-level일 때 최소폭 아래로 **조용히 클램프**된다
  (offscreen 폰트에서 5-pill 대기 카드 560px 요청 → 실제 686px). 폭이 안 바뀌면
  "단조 감소" 같은 단언이 아무것도 재지 않은 채 통과한다. 요청 폭과 실제 폭이
  다르면 즉시 실패시킨다.
- `shown()` — 숨은 라벨은 마지막(낡은) 표시 문자열·기하를 그대로 돌려줘 "잘리지
  않았다/잘렸다" 단언이 우연히 통과한다(#245 박제 테스트 실사례, E-2 감사에서
  같은 부류 25개 확인). `isVisible()`을 먼저 단언한 뒤에만 표시 문자열을 준다.

개별 단언을 고치는 대신 이 헬퍼를 거치게 해서 다음 사람이 같은 것을 다시
쓰지 못하게 한다. 폭은 절대 px가 아니라 카드 자체 기하로 유도한 값을 넣는다.
"""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, Qt
from PySide6.QtGui import QEnterEvent, QGuiApplication, QHelpEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyle, QToolTip, QWidget

import app.theme as theme
from app.widgets.eliding_label import ElidingLabel
from app.widgets.status_row import RowPart, TextPart
from tests.app.gui.window_resize import resize_synced


def resize_to(widget: QWidget, width: int) -> None:
    """카드를 `width`로 놓고 보인 뒤, **실제 폭이 요청과 같은지** 단언한다.

    높이는 자연값(sizeHint)을 쓴다 — 임의 고정 높이를 주면 세로 여분이 행 사이로
    분배돼 실제 목록과 다른 조건에서 재게 된다.
    """
    resize_synced(widget, width, widget.sizeHint().height())
    widget.show()
    QApplication.processEvents()
    if widget.width() != width:
        # 최상위 창의 최소폭은 레이아웃이 **직전 표시 모드에서 캐시**한 값이다
        # (경로가 텍스트→아이콘으로 바뀌면 몇 px 내려간다). 첫 resize는 옛 최소폭에
        # 걸리고 모드가 바뀐 뒤에야 새 값이 적용된다 — 실제 창 드래그도 두 단계로
        # 진행되므로 한 번 더 시도한다. 그래도 다르면 진짜 클램프다.
        resize_synced(widget, width, widget.sizeHint().height())
    assert widget.width() == width, (
        f"요청 폭 {width}px인데 실제 {widget.width()}px — 최소폭({widget.minimumSizeHint().width()}px)에 "
        "클램프됐다. 이 폭에서는 게이트가 아무것도 재지 않는다 — 폭을 카드 기하로 유도할 것"
    )


# 작업 영역 높이는 실행 중에도 몇 px 바뀐다(macOS) — 화면에서 크기를 유도할 때 남기는 여유(px)
SCREEN_SLACK = 10


def room_on_screen(window: QWidget) -> QSize:
    """보이는 최상위 창이 프레임까지 작업 영역에 들어가는 가장 큰 클라이언트 크기를 돌려준다.

    macOS는 화면보다 큰 창을 줄인다 — 고정 크기를 요청하면 낮은 화면에서 요청과 실제가 다르다.
    """
    assert window.isWindow() and window.isVisible(), "보이는 최상위 창이라야 프레임을 잴 수 있다"
    frame = window.frameGeometry().size() - window.size()
    slack = QSize(SCREEN_SLACK, SCREEN_SLACK)
    return window.screen().availableGeometry().size() - frame - slack


ROOMY_WIDTH = 2400  # 폭을 유도하기 전에 놓는 폭(px) — 대체 글꼴에서도 3줄이 안 접힌다


def row3_need(card: QWidget) -> int:
    """지금 3줄 모양이 바라는 폭 — 보이는 항목의 글 폭(+4) · 아이콘 폭 · 사이 간격을 독립 합산한다.

    숨은 항목은 간격을 받지 않는다.
    """
    widths = []
    for part in card.statusRow.parts():
        if part.isHidden():
            continue
        widths.append(text_need(part) if isinstance(part, TextPart) else part.width())
    return sum(widths) + theme.METRICS["cardRowSpacing"] * (len(widths) - 1)


def text_need(label: QWidget | TextPart) -> int:
    """글 하나가 잘리지 않고 다 보이는 폭 — 글 폭 + 4. 제품의 폭 함수를 부르지 않고 센다."""
    return label.fontMetrics().horizontalAdvance(label.text()) + 4


def map_to(source: QWidget | RowPart, target: QWidget, point: QPoint) -> QPoint:
    """`source` 좌표의 점을 `target` 좌표로 옮긴다 — 카드 3줄 항목(`RowPart`)은 줄 위젯을 거친다 (#232)."""
    if isinstance(source, RowPart):
        return source.row().mapTo(target, source.geometry().topLeft() + point)
    return source.mapTo(target, point)


def tip_target(source: QWidget | RowPart) -> QWidget:
    """말풍선의 대상 위젯 — 카드 3줄 항목이면 그 항목을 그리는 줄 위젯이다 (#232)."""
    return source.row() if isinstance(source, RowPart) else source


def unfold(card: QWidget) -> int:
    """카드를 3줄이 하나도 접히지 않는 가장 좁은 폭에 놓고 그 폭을 돌려준다(#555).

    넉넉한 폭에서 3줄 모양의 폭을 독립 합산하고(`row3_need`) 3줄 밖의 폭(썸네일 · 여백 · 테두리)을
    더한다. 글꼴마다 이 폭이 달라 절대 px로 박으면 글자가 넓은 글꼴에서 카드가 설계대로 접힌다.
    넉넉한 폭에서 이미 접혔으면 합산 폭이 접힌 모양 기준이 되어 뒤 단언이 실패한다 — 거짓 통과는 없다.
    """
    resize_to(card, ROOMY_WIDTH)
    chrome = card.width() - card.statusRow.width()
    width = chrome + row3_need(card)
    resize_to(card, width)
    return width


def shown(widget: QWidget | RowPart) -> str:
    """`widget`이 **보이는지 단언한 뒤** 실제 표시 문자열을 돌려준다.

    말줄임 라벨은 `shownText()`(`text()`는 전체 글이다), 나머지는 자신의 `text()`. 숨은 위젯의 낡은 값을 읽는 경로를 없앤다.
    """
    assert widget.isVisible(), (
        f"{_name_of(widget)}이(가) 보이지 않는다 — "
        "숨은 위젯의 표시 문자열·기하는 낡은 값이라 단언 대상이 아니다"
    )
    return widget.shownText() if isinstance(widget, ElidingLabel | TextPart) else widget.text()


def _name_of(widget: QWidget | RowPart) -> str:
    name = "" if isinstance(widget, RowPart) else widget.objectName()
    return name or type(widget).__name__


#: hold_style()이 보관하는 스타일 객체들 — 프로세스가 끝날 때까지 절대 비우지 않는다.
_STYLE_REFS: list = []


def hold_style(style) -> QStyle:
    """`setStyle()`에 넘길 스타일 객체의 파이썬 참조를 **앱 수명 동안** 붙든다 (#243).

    `theme.build_style()` 결과는 제품이 스스로 보관하므로 이 헬퍼를 거치지 않는다. 여기는 그 밖의 스타일
    (`QStyleFactory.create()`로 되돌리는 스타일 · 테스트가 만든 프록시 스타일)만 거친다.

    `setStyle()`로 Qt가 소유한 앱 스타일은 다른 파이썬 참조가 없으면 다음 `setStyle()`이 C++ 객체를 지우는
    소멸자 안에서 래퍼까지 해제된다. macOS에서는 이 경우에 `setStyle()` 지점 SIGSEGV(exit 139)가 재현됐다.
    `build_style()` 밖의 스타일도 같은 경로를 타는지는 재지 않았으므로 보관을 남긴다.
    """
    _STYLE_REFS.append(style)
    return style


@contextmanager
def tab_reaches_all_controls() -> Iterator[None]:
    """Tab이 모든 컨트롤에 가는 규칙(`TabFocusAllControls`)을 세우고, 끝나면 원래 값으로 되돌린다 (#653).

    macOS는 시스템 설정 「키보드 탐색」이 꺼져 있으면(기본값) Tab이 `Qt.TabFocus` 정책인 위젯을 건너뛴다 —
    카드(`ContentItemWidget`)가 그렇다. Qt가 꺼진 위젯의 초점을 다음 위젯으로 넘길 때도 같은 규칙이라 ■이
    꺼지면 초점이 카드를 건너뛴다. 카드에 Tab · 넘김이 닿는다는 전제를 쓰는 테스트는 이 규칙을 스스로 세운다.
    """
    hints = QGuiApplication.styleHints()
    before = hints.tabFocusBehavior()
    if not isinstance(before, Qt.TabFocusBehavior):
        before = Qt.TabFocusBehavior(int(before))  # macOS 기본값 3(글 칸 | 목록)은 열거 이름이 없다
    hints.setTabFocusBehavior(Qt.TabFocusBehavior.TabFocusAllControls)
    try:
        yield
    finally:
        hints.setTabFocusBehavior(before)


def snapshot_top_levels() -> set:
    """지금 살아 있는 최상위 위젯 집합 — `drop_new_top_levels`의 기준점."""
    return {id(w) for w in QApplication.topLevelWidgets()}


def drop_new_top_levels(before: set) -> None:
    """테스트가 만든 최상위 창을 닫고 **실제로 파괴**한다 — 숨은 채 남기지 않는다.

    close()만 하면 창은 숨은 채 살아 있고, 다음 테스트의 `qapp.setStyle()`이 그 창들까지
    다시 폴리시한다 — 파이썬 참조가 끊긴 자식 위젯을 건드리면 xvfb(리눅스 CI)에서
    SIGSEGV로 죽었다(PR #248 CI, test_failure_display의 setStyle에서 터짐). 창을 만든
    테스트가 끝날 때 deleteLater + 이벤트 처리 + gc로 확실히 없앤다.
    """
    import gc

    for widget in QApplication.topLevelWidgets():
        if id(widget) not in before:
            widget.close()
            widget.deleteLater()
    for _ in range(3):
        QApplication.processEvents()
    gc.collect()
    QApplication.processEvents()


_SENDING_POINTER_EVENT = [
    0
]  # 테스트가 들어감 · 나감을 보내는 중인 깊이 — 0이면 창 시스템이 보낸 것


def enter(widget: QWidget | RowPart) -> None:
    """위젯에 들어감 이벤트를 보내고 쌓인 이벤트를 처리한다(포인터는 옮기지 않는다 — safety 규칙)."""
    send_enter(widget)
    QApplication.processEvents()


def send_enter(widget: QWidget | RowPart) -> None:
    """위젯에 들어감 이벤트만 보낸다 — 이벤트 루프를 돌리지 않아 0ms 타이머도 아직 터지지 않는다(#610).

    카드 3줄 항목이면 줄 위젯에 그 항목의 가운데로 들어간다(#232).
    """
    rect = widget.geometry() if isinstance(widget, RowPart) else widget.rect()
    center = QPointF(rect.center())
    widget = tip_target(widget)
    _send_pointer_event(widget, QEnterEvent(center, center, widget.mapToGlobal(center)))


def leave(widget: QWidget | RowPart) -> None:
    """위젯에 나감 이벤트를 보낸다(포인터는 옮기지 않는다 — safety 규칙)."""
    send_leave(widget)
    QApplication.processEvents()


def send_leave(widget: QWidget | RowPart) -> None:
    """위젯에 나감 이벤트만 보낸다 — 이벤트 루프를 돌리지 않아 애니메이션 tick도 아직 처리되지 않는다(#744)."""
    _send_pointer_event(tip_target(widget), QEvent(QEvent.Type.Leave))


def _send_pointer_event(widget: QWidget, event: QEvent) -> None:
    """테스트가 보낸 것으로 표시하고 들어감 · 나감을 보낸다 — `hover_from_tests_only`가 이것만 통과시킨다."""
    _SENDING_POINTER_EVENT[0] += 1
    try:
        QApplication.sendEvent(widget, event)
    finally:
        _SENDING_POINTER_EVENT[0] -= 1


def hover_from_tests_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 호버가 실제 포인터 자리를 따르지 않게 한다 — 호버는 테스트가 정한다 (#587).

    실제 화면에서는 테스트 창이 실제 포인터 밑에 뜨면 창 시스템이 들어감을 보내고, 그 이벤트는 창이
    뜬 뒤 몇 턴 늦게 올 수 있다 — 테스트가 `setHovered(False)`로 호버를 끈 뒤 이벤트를 처리하면 다시
    켜져, 호버 없는 모양을 재던 단언이 호버 바탕 · 카드 버튼을 쟀다. Qt가 창 시스템의 들어감을 위젯에
    넘길 때도 `spontaneous()`가 거짓이라 이벤트로는 가를 수 없어, 테스트가 보낸 것(`enter` · `leave`)만
    카드의 들어감 · 나감 처리에 닿게 한다. 목록의 호버 다시 맞추기는 포인터 밑에 카드가 없다고 본다
    (#575의 `test_theme_switch.py`와 같은 방식). 실제 포인터는 옮기지 않는다.

    호버를 재는 파일의 autouse 픽스처에서 부른다. `QTest`로 창에 합성 마우스 이벤트를 보내 누름 ·
    호버를 재는 테스트에는 쓰지 않는다 — 그 이벤트가 만드는 들어감도 막힌다.
    """
    from app.widgets import card_list as view_module
    from app.widgets.card import ContentItemWidget

    monkeypatch.setattr(view_module, "widget_under_pointer", lambda: None)
    original_enter = ContentItemWidget.enterEvent
    original_leave = ContentItemWidget.leaveEvent

    def enter_from_tests(card: ContentItemWidget, event: QEnterEvent) -> None:
        if _SENDING_POINTER_EVENT[0]:
            original_enter(card, event)

    def leave_from_tests(card: ContentItemWidget, event: QEvent) -> None:
        if _SENDING_POINTER_EVENT[0]:
            original_leave(card, event)

    monkeypatch.setattr(ContentItemWidget, "enterEvent", enter_from_tests)
    monkeypatch.setattr(ContentItemWidget, "leaveEvent", leave_from_tests)


TOOLTIP_SENTINEL = "⁣tooltip-sentinel"  # Qt 툴팁에 미리 넣는 글 — 위젯 툴팁과 겹치지 않는다


def qt_tooltip_shown(widget: QWidget) -> bool:
    """위젯에 Qt 툴팁 이벤트를 보내 Qt 기본 툴팁(`QToolTip`)이 그 위젯의 글로 떴는지 돌려준다.

    말풍선 필터(`TipFilter`)는 툴팁 글이 있으면 툴팁 이벤트를 삼킨다 — 그러면 `QToolTip.showText`가
    불리지 않는다. 실제 화면(Windows)은 툴팁을 잠깐 뒤에 보이므로 보임이 아니라 글로 잰다: 먼저
    `TOOLTIP_SENTINEL`을 띄워 두고, 이벤트 뒤 Qt 툴팁의 글이 위젯 툴팁으로 바뀌었는지 본다.
    """
    QToolTip.showText(widget.mapToGlobal(QPoint(0, 0)), TOOLTIP_SENTINEL)
    point = QPoint(2, 2)
    event = QHelpEvent(QEvent.Type.ToolTip, point, widget.mapToGlobal(point))
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()
    shown = bool(widget.toolTip()) and QToolTip.text() == widget.toolTip()
    QToolTip.hideText()
    return shown


def bubble_text_for(widget: QWidget | RowPart) -> str | None:
    """지금 말풍선이 `widget`에 떠 있으면 그 글, 아니면 None.

    카드 3줄 항목이면 줄 위젯에 떠 있고 포인터가 그 항목에 있어야 한다(#232).
    """
    from app.widgets import tip_bubble

    bubble = tip_bubble.current_bubble()
    if bubble is None or not bubble.isVisible() or bubble.target is not tip_target(widget):
        return None
    if isinstance(widget, RowPart) and widget.row().pointedPart() is not widget:
        return None
    return bubble.text


# 지연 끝에 띄운 바로 그때의 말풍선 — (대상, 보임, 불투명도, 페이드 있음). 말풍선이 없으면 None
DelayedShow = tuple[QWidget | None, bool, float, bool] | None


@contextmanager
def shows_at_delay_end() -> Iterator[list[DelayedShow]]:
    """툴팁 지연이 끝나 말풍선을 띄운 바로 그때의 말풍선 상태를 적는 목록을 돌려준다(#610).

    지연 타이머의 timeout에 `TipFilter._showPending` 뒤로 슬롯 하나를 더 잇는다 — 같은 시그널의 슬롯은 이은
    차례로 돌므로, 이벤트 루프가 페이드를 한 단계라도 움직이기 전의 값이다. 폴링으로 첫 값을 재면 폴링 간격이
    페이드보다 길 때 첫 관측이 이미 1일 수 있다. 블록을 나가면 슬롯을 뗀다(필터는 테스트 사이에 남는다).
    """
    from app.widgets import tip_bubble

    shows: list[DelayedShow] = []

    def record() -> None:
        bubble = tip_bubble.current_bubble()
        shows.append(
            None
            if bubble is None
            else (bubble.target, bubble.isVisible(), bubble.opacity(), bubble.fade() is not None)
        )

    timer = tip_bubble.tip_filter()._timer  # 지연 타이머 — 제품에 공개 이름이 없다
    timer.timeout.connect(record)
    try:
        yield shows
    finally:
        timer.timeout.disconnect(record)


#: 창 시스템 크기 변경이 창에 닿기를 기다리는 한도(ms)
SYSTEM_RESIZE_TIMEOUT_MS = 3000


def system_resize(window: QWidget, width: int) -> None:
    """창 시스템을 거쳐(spontaneous 크기 변경) 창 폭을 바꾸고 창이 그 폭이 될 때까지 기다린다 (#774).

    X 서버(xvfb)는 크기 변경을 나중에 알린다 — `processEvents()` 한 번으로는 아직 오지 않았거나 여러 걸음이
    한 번으로 합쳐진다. Windows · offscreen은 바로 바뀐다.
    """
    window.windowHandle().resize(width, window.height())
    QApplication.processEvents()
    waited = 0
    while window.width() != width:
        assert waited < SYSTEM_RESIZE_TIMEOUT_MS, f"창 폭이 {width}가 되지 않았다({window.width()})"
        QTest.qWait(5)
        waited += 5
