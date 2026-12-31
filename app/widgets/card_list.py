import math
import sys
from collections.abc import Callable

from PySide6.QtWidgets import QApplication, QMessageBox, QScrollArea, QWidget, QVBoxLayout
from PySide6.QtCore import QCoreApplication, QEvent, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCursor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDragLeaveEvent,
    QDropEvent,
    QKeyEvent,
    QShowEvent,
    QWheelEvent,
    QKeySequence,
    QPainter,
    QColor,
)
import app.theme as theme
from app.widgets.focus_ring import FocusRing, watch_dialog_buttons
from app.widgets.lazy_images import LazyImages
from app.widgets.narrow_steps import RETURN_SLACK
from app.widgets.overlay_scrollbar import OverlayScrollBar
from app.widgets.step_scroll import StepScroller
from app.widgets.card import BUSY_STATES, ContentItemWidget
from app.viewmodels import card_display, card_text
from app.viewmodels.content_item import ContentItem

# 카드 높이(px) — 안쪽 여백 위아래 + 세 줄(16 · 18 · 20) + 줄 사이 둘 = 행 80, 그 밑 구분선 1 = 81(설계 §13).
# 구분선은 카드 면의 아래 테두리다(style.qss `#contentFrame`)
CARD_HEIGHT = (
    theme.METRICS["cardSeparator"]
    + 2 * theme.METRICS["cardPadY"]
    + theme.METRICS["cardRow1Height"]
    + theme.METRICS["cardRow2Height"]
    + theme.METRICS["cardRow3Height"]
    + 2 * theme.METRICS["cardRowSpacing"]
)
# 카드 목록의 한 칸(px) — 행 80 + 구분선 1 = 81(카드 사이 0). 목록의 휠 · 스크롤 위치가 이 단위다(#599 · #611)
CARD_CELL = CARD_HEIGHT + theme.METRICS["cardGap"]


def widget_under_pointer() -> QWidget | None:
    """포인터 밑의 위젯 — 목록이 바뀐 뒤 호버를 다시 맞출 때 쓴다(#550). 테스트가 갈아 끼운다."""
    return QApplication.widgetAt(QCursor.pos())


def is_delete_key(event: QKeyEvent) -> bool:
    """지우기 키인지 — 그 OS의 표준 Delete, macOS는 ⌘+Backspace도(#561 — 표준 Delete에 없다).

    키는 단축키(`QShortcut`)가 아니라 초점 위젯의 키 이벤트로 받는다 — 단축키는 창이 활성일 때만 돌아, 창
    관리자가 없는 화면(xvfb)에서는 실제 길로 잴 수 없다. 키 이벤트는 초점 위젯에서 받지 않으면 부모로 올라간다.
    """
    if event.matches(QKeySequence.StandardKey.Delete):
        return True
    return (
        sys.platform == "darwin"  # Qt의 Ctrl은 macOS에서 ⌘다
        and event.key() == Qt.Key.Key_Backspace
        and event.modifiers() == Qt.KeyboardModifier.ControlModifier
    )


def confirm_stop_and_delete(parent: QWidget, total: int = 1, working: int = 1) -> bool:
    """받는 중 카드를 지우려 한다 — 「멈추고 지우기」를 묻는다. 기본 단추 · Esc는 취소다 (#550 설계 §12.1).

    카드 ✕ · Delete 키 · 선택 지우기가 같은 창을 쓴다(#561). 고른 것이 「멈추고 지우기」면 참. 테스트가 갈아 끼운다.

    Args:
        total: 지우려는 카드 수
        working: 그 가운데 받는 중 · 일시정지 · 자르는 중 · 합치는 중인 카드 수
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(QCoreApplication.translate("ContentListView", "Delete"))
    if total <= 1:
        text = QCoreApplication.translate(
            "ContentListView", "This VOD is downloading. Stop the download and delete it?"
        )
    else:
        text = QCoreApplication.translate(
            "ContentListView",
            "%1 of the %2 selected VODs are downloading. Stop the download and delete them?",
        )
        text = text.replace("%1", str(working)).replace("%2", str(total))
    box.setText(text)
    stop = box.addButton(
        QCoreApplication.translate("ContentListView", "Stop and delete"),
        QMessageBox.ButtonRole.DestructiveRole,
    )
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    watch_dialog_buttons(box)  # 두 버튼 모두 보조 버튼 — 키보드 초점에만 테두리(#622)
    box.exec()
    return box.clickedButton() is stop


def confirm_hidden_delete(parent: QWidget, total: int, hidden: int) -> bool:
    """고른 카드 가운데 지금 필터로 보이지 않는 것이 있다 — 그래도 지울지 묻는다 (#561 설계 §12.1).

    기본 단추 · Esc는 취소다. 고른 것이 「지우기」면 참. 테스트가 갈아 끼운다.
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(QCoreApplication.translate("ContentListView", "Delete"))
    text = QCoreApplication.translate(
        "ContentListView", "This deletes %1 VODs, including %2 that are not shown."
    )
    box.setText(text.replace("%1", str(total)).replace("%2", str(hidden)))
    remove = box.addButton(
        QCoreApplication.translate("ContentListView", "Delete"),
        QMessageBox.ButtonRole.DestructiveRole,
    )
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    watch_dialog_buttons(box)  # 두 버튼 모두 보조 버튼 — 키보드 초점에만 테두리(#622)
    box.exec()
    return box.clickedButton() is remove


def _has_date(card: ContentItemWidget) -> bool:
    """카드에 날짜가 있는지 — 모르는 날짜(빈 글)는 연도와 무관한 폭이라 연도 판정에 넣지 않는다(#554)."""
    return bool(card_text.upload_date_text(card.item))


class _Overlay(QWidget):
    """`ContentListView` 위에 얹는 오버레이 — 드래그 반투명·빈 리스트 안내 (#226).

    `QAbstractItemView`는 항목을 뷰포트에 직접 그려서 view의 `paintEvent`가
    끝까지 그 위에 덧그릴 수 있었지만, `QScrollArea`는 카드 컨테이너가
    뷰포트의 자식 위젯이라 뷰포트에 그린 건 컨테이너가 그 위를 덮어버린다
    (실측으로 확인 — 빈 리스트 안내가 안 보였다). 그래서 오버레이를
    `ContentListView`의 형제뻘 자식으로 얹어 항상 맨 위에 띄운다.
    """

    def __init__(self, owner: "ContentListView") -> None:
        super().__init__(owner)
        self._owner = owner
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

    def paintEvent(self, event) -> None:
        self._owner._paintOverlay(self)


class _CardColumn(QVBoxLayout):
    """카드 열 레이아웃 — 창 크기를 끄는 동안 폭만 바뀐 걸음에서는 화면 근처 카드만 새 폭으로 놓는다.

    Qt의 상자 레이아웃은 폭이 바뀔 때마다 모든 카드를 다시 놓는다. 화면 밖 카드까지 걸음마다 다시 놓아
    카드 300장에서 폭 한 걸음이 한 프레임(16.7ms)을 넘었고, 창이 두 프레임에 한 번만 바뀌었다. 카드 높이는
    폭과 무관하다(세 줄 높이 고정) — 폭만 바뀐 걸음에서 카드의 세로 자리는 그대로다.

    끄는 동안(`setDeferring(True)`)에는 `band`가 돌려주는 세로 범위(컨테이너 좌표)에 걸친 카드와 레이아웃
    차례로 첫 보이는 카드만 새 폭으로 놓는다. 첫 카드를 늘 놓는 것은 목록이 날짜 연도를 정할 때 그 카드의
    1줄 자리를 재기 때문이다(`ContentListView._row1Room`). 나머지는 옛 폭으로 남았다가, 스크롤로 범위에
    들어오면(`fitBand`) · 끄기가 끝나면(`setDeferring(False)`) 새 폭이 된다. 카드가 들고 나거나 숨어 세로
    자리가 바뀌었으면 끄는 중이어도 모두 다시 놓는다.

    옛 폭으로 남은 카드도 걸음마다 3줄 접는 단계는 따라간다(`ContentItemWidget.followWidth`) — 단계는 지나온 폭에
    따라 달라서, 끝 폭 하나만 받으면 같은 폭의 화면 안 카드와 모양이 다를 수 있다.

    카드를 놓는 동안 들어오는 무효화는 그 자리에서 받지 않고 놓기가 끝난 뒤 한 번만 낸다(#791). 카드가 새 폭에서
    3줄 접는 단계를 바꾸며 라벨을 보이게 하면 Qt가 보이는 조상 레이아웃을 그 자리에서 `activate()`한다 — 그때 이
    레이아웃이 무효화돼 있으면 놓기가 처음부터 다시 돌고 다음 카드에서 또 들어가, 중첩이 카드 수에 비례해 카드
    1000장에서 Python 재귀 한도를 넘었다. 무효화되지 않은 레이아웃의 `activate()`는 바로 돌아온다. 카드 높이는
    고정이라 놓는 중에 바뀐 크기 힌트가 다른 카드의 자리를 바꾸지 않는다 — 끝난 뒤 한 번 다시 놓으면 된다.
    """

    def __init__(self, parent: QWidget, band: Callable[[], tuple[int, int]]) -> None:
        """`band`는 지금 새 폭이어야 하는 세로 범위 (위, 아래)를 컨테이너 좌표로 돌려준다."""
        super().__init__(parent)
        self._band = band
        self._deferring = False
        self._stale = False  # 옛 폭으로 남은 카드가 있을 수 있는지
        # 마지막으로 모든 카드를 놓은 사각형 — `QLayout.geometry()`는 무효화(카드 안 글이 바뀌어도 올라온다)마다
        # 비워져 쓸 수 없다
        self._placed = QRect()
        self._cardRect = QRect()  # 끄는 중 카드가 가질 가로 자리(x · 폭만 쓴다)
        self._placing = 0  # 카드를 놓는 중인 겹 수 — 0보다 크면 무효화를 미룬다(#791)
        self._missedInvalidate = False  # 놓는 중에 미룬 무효화가 있는지

    def invalidate(self) -> None:
        """레이아웃을 무효화한다 — 카드를 놓는 중이면 미뤘다가 놓기가 끝난 뒤 한 번 낸다(#791)."""
        if self._placing:
            self._missedInvalidate = True
            return
        super().invalidate()

    def _beginPlacing(self) -> None:
        """카드 놓기를 시작한다 — 끝나면 반드시 `_endPlacing`을 부른다."""
        self._placing += 1

    def _endPlacing(self) -> None:
        """카드 놓기를 끝낸다 — 바깥 겹이면 미룬 무효화를 낸다(다음 이벤트 루프 턴에 한 번 다시 놓인다)."""
        self._placing -= 1
        if not self._placing and self._missedInvalidate:
            self._missedInvalidate = False
            super().invalidate()

    def isDeferring(self) -> bool:
        """화면 밖 카드 배치를 미루는 중인지."""
        return self._deferring

    def setDeferring(self, on: bool) -> None:
        """화면 밖 카드 배치 미루기를 켜고 끈다 — 끄면 옛 폭으로 남은 카드를 바로 모두 놓는다."""
        if on == self._deferring:
            return
        self._deferring = on
        if not on and self._stale:
            # 상자 레이아웃은 받은 사각형이 마지막 것과 같으면 다시 놓지 않는다 — 끄는 동안 사각형을 넘기지
            # 않았으므로 끄기 전 폭으로 돌아왔으면 옛 폭 카드가 그대로 남는다. 먼저 비운다
            self.invalidate()
            self.activate()  # setGeometry가 모두 놓고 글을 맞춘다

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 — Qt의 이름
        self._beginPlacing()
        try:
            self._setGeometry(rect)
        finally:
            self._endPlacing()

    def _setGeometry(self, rect: QRect) -> None:
        """`setGeometry`의 몸통 — 끄는 중 폭만 바뀌었으면 범위 안 카드만, 아니면 모두 놓는다."""
        if self._deferring and self._fitInPlace(rect):
            return
        was_stale = self._stale
        self._stale = False
        self._placed = QRect(rect)
        super().setGeometry(rect)
        if was_stale:
            self._settleCards()

    def _settleCards(self) -> None:
        """옛 폭으로 남았던 카드를 모두 놓은 뒤 따라간 접는 단계의 글을 놓는다.

        끄기 전과 같은 폭으로 돌아온 카드는 다시 놓여도 resizeEvent가 없다 — 끌기가 끝날 때나, 끄는 중 카드가
        들고 나 모두 다시 놓을 때 부른다.
        """
        for index in range(self.count()):
            widget = self.itemAt(index).widget()
            if isinstance(widget, ContentItemWidget) and not widget.isHidden():
                widget.settleRow3()

    def fitBand(self) -> None:
        """옛 폭으로 남은 카드 중 지금 범위에 든 카드를 새 폭으로 놓는다 — 스크롤이 그리기 전에 부른다."""
        if not self._stale:
            return
        top, bottom = self._band()
        self._beginPlacing()
        try:
            for index in range(self.count()):
                widget = self.itemAt(index).widget()
                if widget is None or widget.isHidden():
                    continue
                y = widget.y()
                if y >= bottom:
                    break
                if y + widget.height() > top:
                    self._place(widget)
        finally:
            self._endPlacing()

    def _fitInPlace(self, rect: QRect) -> bool:
        """폭만 바뀌었으면 범위 안 카드만 놓고 True — 그 밖의 변화면 아무것도 하지 않고 False."""
        old = self._placed
        if (
            old.isNull()
            or rect.x() != old.x()
            or rect.y() != old.y()
            or rect.height() != old.height()
        ):
            return False
        margins = self.contentsMargins()
        spacing = self.spacing()
        top, bottom = self._band()
        y = rect.y() + margins.top()
        fit: list[QWidget] = []
        left_behind: list[ContentItemWidget] = []
        for index in range(self.count()):
            widget = self.itemAt(index).widget()
            if widget is None or widget.isHidden():
                continue
            if widget.y() != y:
                return False  # 세로 자리가 바뀌었다 — 모두 다시 놓는다
            if not fit or (y < bottom and y + widget.height() > top):
                fit.append(widget)
            elif isinstance(widget, ContentItemWidget):
                left_behind.append(widget)
            y += widget.height() + spacing
        self._cardRect = QRect(
            rect.x() + margins.left(), 0, rect.width() - margins.left() - margins.right(), 0
        )
        self._stale = True
        for widget in fit:
            self._place(widget)
        for card in left_behind:
            card.followWidth(self._cardRect.width())
        return True

    def _place(self, widget: QWidget) -> None:
        """카드 하나를 세로 자리 그대로 끄는 중의 가로 자리에 놓는다."""
        x, width = self._cardRect.x(), self._cardRect.width()
        if widget.x() != x or widget.width() != width:
            widget.setGeometry(x, widget.y(), width, widget.height())
        if isinstance(widget, ContentItemWidget):
            widget.settleRow3()  # 폭이 그대로면 resizeEvent가 없다 — 따라간 접는 단계의 글을 놓는다


class ContentListView(QScrollArea):
    """✅ 카드 목록을 표시하는 View — `QVBoxLayout` 직접 삽입 (#226).

    `QListView`+`setIndexWidget()`을 버렸다 — 삽입 단가가 리스트 크기에
    비례해 커지는 게 실측으로 확인됐고(#208, 카드 1000개 34.5초), Qt 공식
    문서도 `setIndexWidget()`을 정적 콘텐츠 전용이라 명시한다. 카드를
    `QVBoxLayout`에 직접 `insertWidget()`하면 삽입 단가가 O(1)이 된다(같은
    조건 2.26초). 아이템↔위젯 매핑은 `dict`로 O(1) 조회한다 — 모델
    시그널이 넘기는 건 항상 아이템 하나뿐이라 전체 재스캔이 구조적으로
    불가능하다.
    """

    deleteRequest = Signal(object)
    fetchRequested = Signal(str)
    # 상태별 조작(#245) — 카드의 ⏸/↻ 를 아이템과 함께 상위로 중계한다.
    # deleteRequest와 같은 패턴: 위젯은 자기 아이템을 모르는 무인자 시그널만
    # 내고, 뷰가 아이템을 붙여 앱 계층(main_window)으로 올린다.
    pauseRequested = Signal(object)
    retryRequested = Signal(object)
    # 받는 중 카드의 ✕에서 「멈추고 지우기」를 골랐다 (#550) — 엔진을 멈추는 쪽(main_window)이 받는다
    stopAndDeleteRequested = Signal(object)
    editRequested = Signal(object)  # 대기 카드의 ✎ · 더블 클릭 — 카드 편집 창 (#545)
    sectionEditRequested = Signal(object)  # 대기 카드의 ✂ — 구간 창을 바로 연다 (#599)
    # 선택 지우기(#561) — 여러 장을 한 번에(되돌리기 한 번에 함께 되살아난다). 받는 중 카드가 섞였으면 엔진을
    # 멈추는 쪽(main_window)이 받는 stopAndRemoveRequested, 아니면 removeRequested
    removeRequested = Signal(list)
    stopAndRemoveRequested = Signal(list)
    selectionChanged = Signal()  # 고른 카드 · 보이는 카드가 바뀌었다 — 선택 줄의 수 · 체크박스
    sizeFetched = Signal(object)  # 카드의 파일 크기 조회 하나가 끝났다 — 카드 저장이 받는다 (#228)
    selectingChanged = Signal(bool)  # 선택 모드에 들어갔다(True) · 나왔다(False)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        # 카드는 창 폭에 맞춰야 한다 — 넘치는 제목·경로·상태 문구는 ElidingLabel이
        # 알아서 잘라 보여준다(PR #229 후속). 가로 스크롤은 그 자체가 버그였다.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 휠 · 스크롤바는 카드 한 칸(행 80 + 구분선 1 = 81 — #611) 단위다(오너 2026-11-14, #599). 맨 끝에 있던 목록은
        # 창 크기 · 카드 수가 바뀌어도 맨 끝에 남는다 — 마지막 카드가 다 보이는 것이 우선(오너 2026-11-14)
        # 설정 「부드러운 애니메이션」을 끄면 휠도 바로 옮긴다(#711)
        self._scroller = StepScroller(
            self, CARD_CELL, animate=lambda: card_display.current().animations
        )
        # 세로 스크롤바는 행 위에 겹쳐 그린다(overlay scrollbar) — 자리를 차지하지 않아 행은 늘 목록 끝까지 가고,
        # 행 안 버튼 · 글은 스크롤바 유무와 무관하게 행 오른쪽 안쪽 여백(cardPadding) 앞에서 끝난다. 막대는 그
        # 여백 자리 안에만 그려진다(오너 실기 2026-11-15, #611). Qt의 transient 힌트는 QSS로 스타일된 스크롤바에
        # 적용되지 않아(실측 — 위젯 기준 styleHint 0) 막대를 따로 그린다. 원래 스크롤바는 숨은 채 값을 맡는다
        self._overlayBar = OverlayScrollBar(
            self,
            theme.METRICS["cardPadding"],
            theme.METRICS["overlayBarThin"],
            theme.METRICS["overlayBarThick"],
            lambda: card_display.current().animations,
        )

        self._container = QWidget()
        # 창 크기를 끄는 동안 화면 밖 카드 배치를 미룬다(`_CardColumn`) — 끄는지는 창이 알려 준다(`setResizing`)
        self._layout = _CardColumn(self._container, self._cardBand)
        # 띠 목록 — 카드 행이 목록 좌우 끝까지 가고(바깥 여백 0), 행 사이 · 위아래 여백도 0이다. 행은 아래
        # 구분선 하나로 나뉜다(설계 §13, #611). 썸네일 · 글의 정렬선은 행 안쪽 여백이 진다
        gap = theme.METRICS["cardGap"]
        self._layout.setContentsMargins(0, gap, 0, gap)
        self._layout.setSpacing(gap)
        self._layout.addStretch(1)  # 카드는 항상 이 스트레치 앞에 insertWidget된다
        self.setWidget(self._container)
        # 키보드 초점 행의 안쪽 고리(#561 · #611) — 목록에 하나뿐이다. 컨테이너의 자식이라 카드와 함께 굴러가고
        # 뷰포트에 잘리며, 목록 밖의 선택 줄보다 아래다. 레이아웃에는 넣지 않는다(카드 자리를 따라 스스로 놓인다)
        self._ring = FocusRing(self._container)

        self.setAcceptDrops(True)

        self._model = None
        # 보이는 차례 · 필터(#495 — CardOrder). 없으면(모델만 건 대역) 목록 행 차례, 필터 없음
        self._order = None
        self._widgets: dict[ContentItem, ContentItemWidget] = {}
        # 지웠지만 되살릴 수 있는 카드의 위젯(#561) — 숨겨 들고 있다가 되살리면 다시 끼운다. 새로 만들면
        # 해상도 크기를 다시 묻고 고른 해상도가 처음으로 돌아가며, 1000장이면 몇 초가 걸린다(inbox 139 실측)
        self._parked: dict[ContentItem, ContentItemWidget] = {}
        self._dragActive = False  # 드래그 상태 플래그 TODO: 대체 가능한 메서드 사용
        self._renumberPending = False  # 삭제 뒤 번호 재계산 배치 대기 플래그 (#235)
        self._hoverCard: ContentItemWidget | None = None  # 호버라고 보는 카드 하나(#550)
        self._rehoverPending = False  # 호버 다시 맞추기를 다음 턴에 한 번만 (#550)
        self._steppingFocus = False  # 목록이 카드 초점을 옮기는 중 — 들어옴으로 보지 않는다
        # 카드 컨테이너를 숨기는 동안 적어 둔 초점 카드 · 키보드 초점이었는지 · 레이아웃 자리(#561 · #658)
        self._heldFocus: tuple[ContentItemWidget, bool, int] | None = None
        self._showYear = True  # 카드 날짜에 연도를 적는지 — 목록 전체가 함께 정한다(#554)
        self._datesPending = False  # 날짜 연도 전체 판정을 다음 턴에 한 번만(#554)
        self._newCards: list[ContentItemWidget] = []  # 다음 턴에 연도를 볼 새 카드(#554)
        # 보이는 날짜 카드 중 연도 있는 1줄 폭이 가장 큰 값과 그때의 장치 화소 배율 — 없으면 다음 판정이 센다.
        # 보이는 카드 · 카드의 1줄 폭이 바뀌면 비운다(`_forgetNeedMax`)
        self._needMax: tuple[int, float] | None = None
        # 선택 모드(#561 — 설계 §12.1 「선택 모드」). 고른 카드는 필터에 가려도 남는다(지울 때 확인 창이 알린다)
        self._selecting = False
        self._selected: dict[ContentItem, None] = {}  # 고른 카드(고른 차례)
        self._joined = False  # 구분선 자리에서 이은 띠가 하나라도 있는지(#611)
        self._joinsPending = False  # 띠 잇기 다시 정하기가 다음 턴에 예약됐는지
        # Shift 범위의 기준 카드 — 마지막으로 하나를 고르거나 푼 카드
        self._anchor: ContentItem | None = None
        self._lazyImages = LazyImages(self)  # 되살린 카드의 이미지는 보일 때 받는다 (#228)
        self._filling = False  # 저장된 카드 한 묶음을 넣는 중
        # 그 묶음을 넣기 전 뷰포트 맨 위의 카드와 세로 자리 — 넣은 뒤 그 자리에 둔다
        self._fillAnchor: tuple[ContentItemWidget, int] | None = None
        self._resizing = False  # 창 크기를 끄는 중 — 화면 밖 카드 배치를 미루고 카드 hover를 끈다

        self._overlay = _Overlay(self)
        self._overlay.setGeometry(self.rect())
        self._overlay.raise_()
        self._overlay.show()

    def showEvent(self, event: QShowEvent) -> None:
        """창이 처음 그려지기 전에 날짜 연도를 정한다 — 되살린 카드의 날짜가 뜬 뒤에 바뀌지 않는다."""
        super().showEvent(event)
        self._fitDates()

    @staticmethod
    def cardsWithin(height: int) -> int:
        """높이 `height`(px)를 채우는 카드 수."""
        return math.ceil(height / CARD_CELL)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._overlay.setGeometry(self.rect())
        self._scheduleRehover()
        if event.size().width() != event.oldSize().width():
            # 연도는 1줄 폭에만 달렸다 — 높이만 바뀌면 보지 않는다. 다음 턴으로 미루면 옛 날짜로 한 번
            # 그린 뒤 날짜 · 채널명이 옮겨진다 — 그리기 전에 여기서 끝낸다. 처음 보일 때의 크기 이벤트는
            # 카드가 보이기 전에 온다 — 보이는 카드가 없어 판정하지 못했으면 다음 턴으로 미룬다
            if not self._fitDates():
                self._scheduleDates()

    # ---- 창 크기 끌기 — 화면 밖 카드 배치 미루기 · hover 끄기 ----
    # 끄는 동안 걸음마다 모든 카드를 다시 놓으면 카드 300장에서 한 걸음이 한 프레임을 넘는다. 또 커서가 창
    # 가장자리보다 앞서 가 커서 밑 카드에 hover 버튼이 뜬다. 끄는 동안은 화면 근처 카드만 놓고 hover를 끈다

    def isResizing(self) -> bool:
        """창 크기를 끄는 중이라고 들었는지."""
        return self._resizing

    def setResizing(self, on: bool) -> None:
        """창 크기 끌기가 시작했다(True) · 끝났다(False) — 창(`WindowResizeWatch`)이 부른다.

        시작하면 화면 밖 카드 배치를 미루고 hover 카드를 끈다. 끝나면 미룬 카드를 모두 지금 폭으로 놓고 포인터
        밑 카드의 hover를 다시 맞춘다.
        """
        if on == self._resizing:
            return
        self._resizing = on
        self._layout.setDeferring(on)
        if on:
            if self._hoverCard is not None:
                self._hoverCard.setHovered(False)
        else:
            self._scheduleRehover()

    def _cardBand(self) -> tuple[int, int]:
        """지금 새 폭이어야 하는 카드 범위 (위, 아래) — 뷰포트에 위아래로 한 칸씩 더한 컨테이너 좌표."""
        top = -self._container.y()
        return top - CARD_CELL, top + self.viewport().height() + CARD_CELL

    # ---- 날짜 연도 — 목록 전체가 함께 뺀다 (#554) ----
    # 같은 폭에서 연도가 있는 카드와 없는 카드가 섞이지 않게 목록이 한 번에 정한다. 판정은 창 폭 · 필터가
    # 바뀔 때와 카드가 지워질 때(보이는 카드 전부), 카드가 들어올 때(들어온 카드만)뿐이다 — 카드 상태가
    # 바뀔 때는 하지 않는다(상태 변경으로 가려졌다 보이게 된 카드는 들어온 카드로 본다, #772). 창 폭마다 도는 판정이 카드 수만큼 재지 않게, 카드는 연도 있는 1줄 폭을 들고
    # 있고(`ContentItemWidget.row1Need`) 목록은 그 가장 큰 값만 들고 있다. 목록 카드는 폭이 모두 같아 1줄
    # 자리는 한 장에서만 잰다

    def showsYear(self) -> bool:
        """카드 날짜에 연도를 적는지."""
        return self._showYear

    def _scheduleDates(self) -> None:
        """날짜 연도 전체 판정을 다음 이벤트 루프 턴에 한 번 돌린다."""
        if not self._datesPending:
            self._datesPending = True
            QTimer.singleShot(0, self, self._fitDates)

    def _fitDates(self) -> bool:
        """보이는 카드의 1줄이 연도 있는 날짜로 들어가는지 보고 목록 전체의 연도를 정한다.

        연도를 적는 중이면 한 장이라도 안 들어갈 때 뺀다. 뺀 뒤에는 모든 카드에 +8px이 남을 때
        되돌린다(`narrow_steps.RETURN_SLACK` — 경계에서 오가지 않게).

        Returns:
            판정했는지 — 보이는 날짜 카드가 없거나 카드가 아직 배치되지 않았으면 False
        """
        self._datesPending = False
        self._newCards.clear()
        self._container.layout().activate()
        need = self._row1NeedMax()
        return need is not None and self._decideYear(need, allow_show=True)

    def _fitNewDates(self) -> None:
        """들어온 카드만 본다 — 연도를 적는 중인데 들어가지 않는 카드가 있으면 목록 전체에서 뺀다.

        카드가 들어와도 연도를 되돌리지 않는다(#554). 다만 보이는 날짜 카드가 없던 목록(빈 목록 · 날짜
        없는 카드만 남음 · 날짜 카드가 칩에 모두 가려짐)에서는 연도를 뺀 까닭이 된 카드가 이미 없다 —
        들어온 날짜 카드로 되돌림까지 판정한다. 안 그러면 창 폭이 바뀔 때까지 연도가 빠진 채 남는다.
        """
        new = self._newCards[:]
        self._newCards.clear()
        dated = [card for card in new if card.isVisible() and _has_date(card)]
        if not dated:
            return
        if self._showYear:
            allow_show = False
        elif self._shownDatesExcept(new):
            return
        else:
            allow_show = True
        self._container.layout().activate()
        self._decideYear(max(card.row1Need(True) for card in dated), allow_show=allow_show)

    def _shownDatesExcept(self, cards: list[ContentItemWidget]) -> bool:
        """`cards` 밖에 보이는 날짜 카드가 있는지."""
        skip = {id(card) for card in cards}
        return any(
            card.isVisible() and _has_date(card)
            for card in self._widgets.values()
            if id(card) not in skip
        )

    def _row1NeedMax(self) -> int | None:
        """보이는 날짜 카드의 연도 있는 1줄 폭 중 가장 큰 값 — 들고 있는 값이 없을 때만 카드를 돈다.

        보이는 날짜 카드가 없으면(빈 목록 · 카드 컨테이너를 숨긴 동안) None이고 담아 두지 않는다.
        """
        ratio = self.devicePixelRatioF()
        if self._needMax is None or self._needMax[1] != ratio:
            needs = [
                card.row1Need(True)
                for card in self._widgets.values()
                if card.isVisible() and _has_date(card)
            ]
            if not needs:
                return None
            self._needMax = (max(needs), ratio)
        return self._needMax[0]

    def _forgetNeedMax(self) -> None:
        """들고 있는 가장 큰 1줄 폭을 버린다 — 보이는 카드나 카드의 1줄 폭이 바뀌었다."""
        self._needMax = None

    def _row1Room(self) -> int:
        """레이아웃 차례로 첫 보이는 카드의 1줄 자리 — 목록 카드는 폭이 모두 같다. 보이는 카드가 없으면 0.

        창 크기를 끄는 동안 화면 밖 카드는 옛 폭이다 — 첫 보이는 카드는 카드 열이 늘 새 폭으로 놓는다(`_CardColumn`).
        """
        for index in range(self._layout.count()):
            card = self._layout.itemAt(index).widget()
            if isinstance(card, ContentItemWidget) and card.isVisible():
                return card.row1Room()
        return 0

    def _decideYear(self, need: int, allow_show: bool) -> bool:
        """연도 있는 1줄 폭 `need`가 1줄 자리에 들어가는지로 목록 전체의 연도를 정한다.

        Returns:
            1줄 자리를 쟀는지 — 보이는 카드가 아직 배치되지 않았으면(자리 0) False
        """
        room = self._row1Room()
        if room <= 0:
            return False
        if self._showYear:
            show = need <= room
        elif allow_show:
            show = need + RETURN_SLACK <= room
        else:
            return True
        if show != self._showYear:
            self._showYear = show
            for widget in self._widgets.values():
                widget.setShowYear(show)
        return True

    # ---- 카드 화면 설정 (#645) ----

    def applyDisplay(
        self, before: card_display.CardDisplay, after: card_display.CardDisplay
    ) -> None:
        """카드 화면 설정이 `before` → `after`로 바뀌었다 — 바뀐 것만 목록의 카드에 건다 (#645).

        썸네일 줄이기는 카드마다 모양을 바꾸고 날짜 연도를 다시 정한다(1줄 폭이 바뀐다). 색조는 완료 · 실패
        카드의 면을 다시 칠한다. 애니메이션은 쓰는 때마다 읽으므로 걸 것이 없다. 지웠지만 되살릴 수 있는
        카드도 같이 바꾼다 — 되살리면 다른 카드와 모양이 같아야 한다.
        """
        cards = [*self._widgets.values(), *self._parked.values()]
        if before.compact_thumbnail != after.compact_thumbnail:
            for card in cards:
                card.setCompactThumbnail(after.compact_thumbnail)
            self._scheduleDates()
        if before.state_tint != after.state_tint:
            for card in cards:
                card.refreshTint()

    def wheelEvent(self, event: QWheelEvent) -> None:
        """휠 한 칸에 카드 한 칸씩 움직인다 — 끝이면 받지 않는다(`StepScroller.wheel`)."""
        self._scroller.wheel(event)

    def scrollTarget(self) -> int:
        """휠이 가려는 스크롤 위치 — 굴리는 중이면 가는 자리, 아니면 지금 위치."""
        return self._scroller.target()

    def isAnimating(self) -> bool:
        """휠로 옮긴 칸으로 아직 미끄러져 가는 중인지."""
        return self._scroller.isAnimating()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        self._layout.fitBand()  # 창 크기를 끄는 중 옛 폭으로 남은 카드가 들어오면 그리기 전에 새 폭으로
        self._scheduleRehover()  # 굴리면 포인터 밑 카드가 바뀐다

    # ---- 호버 다시 맞추기 (#550) ----
    # Qt는 포인터가 움직일 때만 들어감 · 나감을 보낸다. 지우기 · 정렬 · 필터 · 굴림 · 창 크기로 카드가
    # 포인터 밑에서 바뀌면 옛 카드가 호버인 채 남는다 — 목록이 바뀐 뒤 포인터 밑 카드를 다시 맞춘다

    def _onCardHover(self, widget: ContentItemWidget, hovered: bool) -> None:
        """카드 하나의 호버가 바뀌었다 — 호버 카드는 늘 하나다."""
        if hovered:
            previous = self._hoverCard
            if previous is not None and previous is not widget:
                previous.setHovered(False)
            self._hoverCard = widget
        elif self._hoverCard is widget:
            self._hoverCard = None

    def hoverCard(self) -> ContentItemWidget | None:
        """호버라고 보는 카드 — 없으면 None."""
        return self._hoverCard

    def _scheduleRehover(self) -> None:
        """호버 다시 맞추기를 다음 이벤트 루프 턴에 한 번 돌린다 — 한 번의 조작에서 여러 번 불려도 한 번."""
        if not self._rehoverPending:
            self._rehoverPending = True
            QTimer.singleShot(0, self, self._rehover)

    def _rehover(self) -> None:
        """포인터 밑의 카드를 호버로, 그 밖의 카드를 호버 아님으로 맞춘다 — 카드 수와 무관하다."""
        self._rehoverPending = False
        self._lazyImages.schedule()
        # 창 크기를 끄는 동안은 어느 카드도 hover가 아니다 — 끝나면 다시 맞춘다(`setResizing`)
        under = widget_under_pointer() if self.isVisible() and not self._resizing else None
        card = None
        if under is not None and (under is self._container or self._container.isAncestorOf(under)):
            while under is not None and not isinstance(under, ContentItemWidget):
                under = under.parentWidget()
            card = under
        if card is self._hoverCard:
            return
        if self._hoverCard is not None:
            self._hoverCard.setHovered(False)
        if card is not None:
            card.setHovered(True)

    # ---- 카드 초점 — 보이는 차례로 Tab (#550) ----

    def _visibleCards(self, forward: bool, start: int) -> ContentItemWidget | None:
        """레이아웃 자리 `start`부터 한 방향으로 첫 보이는 카드."""
        step = 1 if forward else -1
        index = start
        while 0 <= index < self._layout.count():
            candidate = self._layout.itemAt(index).widget()
            if isinstance(candidate, ContentItemWidget) and not candidate.isHidden():
                return candidate
            index += step
        return None

    def _revealCard(self, card: ContentItemWidget) -> None:
        """초점을 받은 카드를 굴려 보이게 한다 — focus ring은 행 안쪽이라 행만 보이면 된다 (#561 · #611).

        스크롤 위치는 칸 경계로 맞춘다(#599) — 카드가 위로 벗어났으면 그 카드의 칸 경계, 아래로 벗어났으면 카드
        아래 끝이 들어오는 가장 가까운 칸 경계. 애니메이션 없이 바로 옮긴다 — 초점과 고리가 바로 옮겨
        가고, 키를 누르고 있으면 다음 카드가 이어 오기 때문이다.
        """
        top = card.y()
        bottom = card.y() + card.height()
        self._scroller.finish()
        place = self._scroller.revealPlace(top, bottom)
        if place != self.verticalScrollBar().value():
            self._scroller.scrollTo(place, animate=False)

    def _focusCard(self, card: ContentItemWidget, reason: Qt.FocusReason) -> None:
        self._steppingFocus = True
        try:
            card.setFocus(reason)
        finally:
            self._steppingFocus = False
        self._revealCard(card)

    def stepCardFocus(self, widget: ContentItemWidget, forward: bool) -> bool:
        """초점을 보이는 차례(정렬 · 필터 뒤)의 다음(앞) 카드로 옮긴다 — 끝이면 목록 밖으로.

        카드가 부른다(`ContentItemWidget.focusNextPrevChild`). 옮겼으면 참. 카드는 만든 차례로 초점
        사슬에 들어 있어 Qt에 맡기면 정렬 · 필터와 다른 차례로 간다.
        """
        index = self._layout.indexOf(widget)
        if index < 0:
            return False
        reason = Qt.FocusReason.TabFocusReason if forward else Qt.FocusReason.BacktabFocusReason
        card = self._visibleCards(forward, index + (1 if forward else -1))
        if card is not None:
            self._focusCard(card, reason)
            return True
        # 목록 밖으로 — 초점 사슬에서 카드 · 목록이 아닌 다음(앞) 위젯
        current = widget.nextInFocusChain() if forward else widget.previousInFocusChain()
        while current is not None and current is not widget:
            inside = current is self or self.isAncestorOf(current)
            takes_tab = current.focusPolicy().value & Qt.FocusPolicy.TabFocus.value
            if (
                not inside
                and takes_tab
                and current.isVisible()
                and current.isEnabled()
                and current.window() is widget.window()
            ):
                current.setFocus(reason)
                return True
            current = current.nextInFocusChain() if forward else current.previousInFocusChain()
        return False

    def cardFocusEntered(self, widget: ContentItemWidget, reason: Qt.FocusReason) -> None:
        """카드가 초점을 받았다 — 목록 밖에서 Tab으로 들어왔으면 보이는 차례의 첫(끝) 카드로 옮긴다."""
        if self._steppingFocus:
            return
        if reason in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason):
            forward = reason == Qt.FocusReason.TabFocusReason
            start = 0 if forward else self._layout.count() - 1
            target = self._visibleCards(forward, start)
            if target is not None and target is not widget:
                self._focusCard(target, reason)
                return
        self._revealCard(widget)

    def moveCardFocus(self, widget: ContentItemWidget, forward: bool) -> bool:
        """↑↓ — 초점을 보이는 차례의 다음(앞) 카드로 옮긴다. 끝이면 그대로다(#561). 옮겼으면 참."""
        index = self._layout.indexOf(widget)
        if index < 0:
            return False
        card = self._visibleCards(forward, index + (1 if forward else -1))
        if card is None:
            return False
        reason = Qt.FocusReason.TabFocusReason if forward else Qt.FocusReason.BacktabFocusReason
        self._focusCard(card, reason)
        return True

    def _focusedCard(self) -> ContentItemWidget | None:
        """키보드 초점이 있는 이 목록의 카드 — 없으면 None.

        창의 초점 위젯으로 본다(`QWidget.focusWidget`) — 앱의 초점 위젯은 창이 활성일 때만 있다(xvfb에는 없다).
        """
        focus = self.window().focusWidget()
        while focus is not None and not isinstance(focus, ContentItemWidget):
            focus = focus.parentWidget()
        if focus is not None and self._widgets.get(focus.item) is focus:
            return focus
        return None

    def focusRing(self) -> FocusRing:
        """키보드 초점 카드를 따라다니는 고리 — 목록에 하나다(#561)."""
        return self._ring

    def cardKeyFocusChanged(self, widget: ContentItemWidget, on: bool) -> None:
        """카드의 키보드 초점이 켜지거나 꺼졌다 — 고리를 그 카드로 옮기거나 숨긴다 (#561).

        카드가 부른다(`ContentItemWidget._setKeyFocus`). 마우스로 온 초점은 키보드 초점이 아니라 여기 오지
        않는다. 초점이 카드에서 카드로 옮겨 가면 꺼짐 · 켜짐이 차례로 온다 — 꺼짐은 고리가 그 카드를 따라가던
        때만 숨긴다.
        """
        if on:
            self._ring.follow(widget)
        elif self._ring.target() is widget:
            self._ring.follow(None)

    def _hideCards(self) -> None:
        """카드 컨테이너를 숨긴다 — 초점이 카드에 있으면 그 카드를 적어 둔다 (#561).

        보이는 창에서 컨테이너를 숨기면 Qt가 그 안의 초점을 목록 밖의 위젯으로 옮긴다. 적어 두지 않으면 필터 칩을
        누르거나 지운 카드를 되살릴 때마다 초점이 카드에서 빠져 focus ring이 사라진다. `_showCards`와 짝으로 부른다.
        확인 대화상자가 떠 있어 창이 비활성이어도 창의 초점 위젯으로 적는다 — 초점 종류는 비활성이 되기 전의
        것이다(#658).
        """
        focus = self.window().focusWidget()
        if isinstance(focus, ContentItemWidget) and self._widgets.get(focus.item) is focus:
            self._heldFocus = (focus, focus.heldKeyFocus(), self._layout.indexOf(focus))
        self._container.hide()

    def _showCards(self) -> None:
        """카드 컨테이너를 다시 보이고, 적어 둔 초점 카드가 아직 보이면 초점을 돌려준다 (#561).

        그 카드가 지워졌으면 그 자리의 다음 카드(없으면 앞 카드)가 같은 종류로 초점을 받는다 — Delete 키로 지울 때와
        같은 차례다(#658). 맡기면 초점이 Qt가 옮긴 목록 밖 메뉴 탭에 남는다. 필터로 숨었으면 초점은 Qt가 옮긴 자리에
        둔다. 마우스로 받았던 초점은 마우스 초점으로 돌려준다 — 고리가 새로 나타나지 않는다.
        """
        self._container.show()
        held, self._heldFocus = self._heldFocus, None
        if held is None:
            return
        card, key, place = held
        if self._widgets.get(card.item) is not card:
            after = self._visibleCards(True, place) or self._visibleCards(False, place - 1)
            if after is not None:
                self._steppingFocus = True
                try:
                    after.takeFocus(key)
                finally:
                    self._steppingFocus = False
            return
        if card.isHidden():
            return
        reason = Qt.FocusReason.OtherFocusReason if key else Qt.FocusReason.MouseFocusReason
        self._steppingFocus = True  # 자리를 굴리지 않는다 — 레이아웃이 아직 다시 계산되지 않았다
        try:
            card.setFocus(reason)
        finally:
            self._steppingFocus = False

    # ---- 선택 모드 (#561 — 설계 §12.1 「선택 모드」 · §7 「카드 선택」, 프로토 shell.py) ----
    # 들어가는 길: 선택 버튼 · Ctrl/⌘+클릭 · Shift+클릭 · Ctrl/⌘+A. 나가는 길: 취소 · 선택 버튼 · Esc · 지우기.
    # 고르고 풀 때는 바뀐 카드만 다시 그린다 — 선택 모드에 들어가고 나올 때만 모든 카드를 본다

    def isSelecting(self) -> bool:
        """선택 모드인지."""
        return self._selecting

    def setSelecting(self, on: bool) -> None:
        """선택 모드에 들어가거나 나온다 — 나오면 고른 카드를 모두 푼다."""
        if on == self._selecting:
            return
        self._selecting = on
        if not on:
            self._setSelected(())
            self._anchor = None
        for widget in self._widgets.values():
            widget.setPicking(on)
        self.selectingChanged.emit(on)
        self.selectionChanged.emit()

    def visibleItems(self) -> list[ContentItem]:
        """지금 보이는 카드 — 보이는 차례(정렬 · 필터 뒤)."""
        items = []
        for index in range(self._layout.count()):
            widget = self._layout.itemAt(index).widget()
            if isinstance(widget, ContentItemWidget) and not widget.isHidden():
                items.append(widget.item)
        return items

    def selectedItems(self) -> list[ContentItem]:
        """고른 카드 전부(필터에 가린 것까지) — 보이는 차례."""
        if self._order is None:
            rows = self._model.items if self._model is not None else []
            return [item for item in rows if item in self._selected]
        return [item for item in self._order.ordered() if item in self._selected]

    def selectedCount(self) -> int:
        """고른 카드 수(필터에 가린 것까지)."""
        return len(self._selected)

    def hiddenSelectedCount(self) -> int:
        """고른 카드 가운데 지금 필터로 보이지 않는 수."""
        return sum(1 for item in self._selected if not self._accepts(item))

    def checkState(self) -> int:
        """선택 줄 체크박스 상태 — 보이는 카드 기준 0 하나도 · 1 일부 · 2 모두."""
        visible = self.visibleItems()
        picked = sum(1 for item in visible if item in self._selected)
        if visible and picked == len(visible):
            return 2
        return 1 if picked else 0

    def _setSelected(self, items) -> None:
        """고른 카드를 `items`로 바꾼다 — 고름이 바뀐 카드만 다시 그린다.

        카드 한 장만 바뀌고 그 카드가 화면에 보이면 왼쪽 띠가 자라고 줄어든다(애니메이션 설정이 켜져 있을 때).
        여러 장이 한꺼번에 바뀌면(모두 선택 · Shift 범위 · 모두 풀기) 바로 바뀐다(오너 2026-11-15, #611).
        """
        new = dict.fromkeys(items)
        dropped = self._selected.keys() - new.keys()
        added = new.keys() - self._selected.keys()
        animate = len(dropped) + len(added) == 1 and card_display.current().animations
        for picked, changed in ((False, dropped), (True, added)):
            for item in changed:
                widget = self._widgets.get(item)
                if widget is not None:
                    shown = animate and not widget.visibleRegion().isEmpty()
                    widget.setSelected(picked, shown)
        self._selected = new
        self._syncJoins()
        self.selectionChanged.emit()

    def _scheduleJoins(self) -> None:
        """보이는 차례가 바뀌었다 — 고른 띠 잇기를 다음 턴에 한 번 다시 정한다(고른 카드가 있을 때만).

        카드 삽입마다 목록 전체를 보면 삽입이 O(n)이 된다(#226) — 고른 카드도 이은 띠도 없으면 아무것도 하지
        않고, 있으면 한 턴의 여러 바뀜을 한 번으로 묶는다.
        """
        if (self._selected or self._joined) and not self._joinsPending:
            self._joinsPending = True
            QTimer.singleShot(0, self, self._syncJoins)

    def _syncJoins(self) -> None:
        """보이는 차례에서 고른 카드 바로 아래 카드도 골랐으면 두 띠를 구분선 자리에서 잇는다 (#611)."""
        self._joinsPending = False
        if not (self._selected or self._joined):
            return
        above: ContentItemWidget | None = None
        joined = False
        for index in range(self._layout.count()):
            widget = self._layout.itemAt(index).widget()
            if not isinstance(widget, ContentItemWidget) or widget.isHidden():
                continue
            if above is not None:
                join = above.item in self._selected and widget.item in self._selected
                above.contentFrame.setJoinBelow(join)
                joined = joined or join
            above = widget
        if above is not None:
            above.contentFrame.setJoinBelow(False)
        self._joined = joined

    def cardPressed(self, widget: ContentItemWidget, modifiers: Qt.KeyboardModifier) -> bool:
        """카드를 눌렀다 — 초점을 목록으로 옮기고, 이 누름이 고르기를 시작하는지 답한다.

        고르지는 않는다 — 참이면 카드가 이어서 `cardPicked`를 부른다(누를 때 고름, #611). 누르면 초점은 목록으로 간다 — URL 칸에
        있던 초점이 남지 않게(그 뒤 Ctrl/⌘+A · Delete · Ctrl/⌘+Z가 목록에 듣는다).

        Returns:
            선택 모드이거나 Ctrl/⌘ · Shift와 함께 눌렀으면 참 — 카드가 그 자리에서 고른다.
            평소 클릭은 거짓이다(더블 클릭은 편집 창 · 폴더 열기)
        """
        if self._focusedCard() is not widget:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
        picks = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        return self._selecting or bool(modifiers & picks)

    def cardPicked(self, widget: ContentItemWidget, modifiers: Qt.KeyboardModifier) -> None:
        """카드를 골랐다 — 선택 모드면 고르고, 아니면 Ctrl/⌘ · Shift가 선택 모드로 들어가며 고른다.

        카드가 부른다 — 왼쪽 버튼을 누를 때, 선택 모드의 Space를 누를 때(#611). 선택
        모드 안에서는 그 카드를 고르거나 풀고, Shift는 기준 카드부터 그 카드까지(보이는 차례)를 더한다.
        """
        item = widget.item
        ctrl = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
        if not self._selecting:
            if not (ctrl or shift):
                return
            self.setSelecting(True)
        visible = self.visibleItems()
        if shift and self._anchor in visible and item in visible:
            first, last = sorted((visible.index(self._anchor), visible.index(item)))
            self._setSelected([*self._selected, *visible[first : last + 1]])
            return  # 기준은 그대로 — 범위를 다시 고를 수 있게
        if item in self._selected:
            self._setSelected([i for i in self._selected if i is not item])
        else:
            self._setSelected([*self._selected, item])
        self._anchor = item

    def selectAllVisible(self) -> None:
        """Ctrl/⌘+A · 체크박스 — 보이는 카드를 모두 고른다(가린 고른 카드는 그대로). 선택 모드로 들어간다."""
        self.setSelecting(True)
        self._setSelected([*self._selected, *self.visibleItems()])

    def clearSelection(self) -> None:
        """고른 카드를 모두 푼다 — 선택 모드는 그대로다."""
        self._setSelected(())
        self._anchor = None

    def toggleAll(self) -> None:
        """선택 줄 체크박스 — 보이는 카드가 모두 골라져 있으면 모두 풀고, 아니면(일부여도) 모두 고른다."""
        if self.checkState() == 2:
            self.clearSelection()
        else:
            self.selectAllVisible()

    def deleteSelected(self) -> None:
        """고른 카드를 지운다(필터에 가린 것까지) — 선택 줄 지우기 · 선택 모드의 Delete.

        고른 카드 가운데 지금 보이지 않는 것이 있으면 먼저 확인 창을 띄운다. 모두 보이면 바로 지운다(Ctrl/⌘+Z로
        되살린다). 지운 뒤 선택 모드에서 나온다.
        """
        items = self.selectedItems()
        if not items:
            return
        hidden = self.hiddenSelectedCount()
        if hidden and not confirm_hidden_delete(self, len(items), hidden):
            return
        if self.requestRemove(items):
            self.setSelecting(False)

    def requestRemove(self, items: list[ContentItem]) -> bool:
        """카드 여럿을 지우려 한다 — 받는 중 카드가 섞였으면 「멈추고 지우기」를 물은 뒤에만 (#561).

        확인 창은 모달 이벤트 루프를 돌리므로 열린 동안 카드가 끝나거나 지워질 수 있다 — 닫힌 뒤 다시 본다.
        그때 더는 받는 중인 카드가 없으면 멈추지 않고 지우기만 한다. 지웠으면 참, 취소했으면 거짓.
        """
        working = [item for item in items if item.downloadState in BUSY_STATES]
        if working and not confirm_stop_and_delete(self, len(items), len(working)):
            return False
        present = [item for item in items if item in self._widgets]
        if any(item.downloadState in BUSY_STATES for item in present):
            self.stopAndRemoveRequested.emit(present)
        elif present:
            self.removeRequested.emit(present)
        return True

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """선택 키 — Ctrl/⌘+A · Delete(macOS ⌘+Backspace) (#561).

        목록이나 카드에 초점이 있을 때만 온다 — 카드가 받지 않은 키는 목록으로 올라온다. URL 칸의 Ctrl+A · Delete는
        URL 칸이 받는다. 그 밖 키는 스크롤 영역의 기본 처리(↑↓ · PageUp 등으로 굴리기)다.
        """
        if event.matches(QKeySequence.StandardKey.SelectAll):
            event.accept()
            self.selectAllVisible()
            return
        if is_delete_key(event):
            event.accept()
            self._onDeleteKey()
            return
        super().keyPressEvent(event)

    def _onDeleteKey(self) -> None:
        """Delete(macOS ⌘+Backspace) — 선택 모드면 고른 카드, 아니면 초점 카드의 ✕와 같다."""
        if self._selecting:
            self.deleteSelected()
            return
        card = self._focusedCard()
        if card is None:
            return
        # 지운 뒤 초점은 보이는 차례의 다음 카드(없으면 앞 카드)로 — 키보드로 이어서 지울 수 있게
        index = self._layout.indexOf(card)
        after = self._visibleCards(True, index + 1) or self._visibleCards(False, index - 1)
        self.onDeleteItem(card.item)
        if card.item not in self._widgets and after is not None and after.item in self._widgets:
            self._focusCard(after, Qt.FocusReason.TabFocusReason)

    def overlayScrollBar(self) -> OverlayScrollBar:
        """행 위에 겹쳐 그리는 세로 스크롤바(#611)."""
        return self._overlayBar

    def setModel(self, model) -> None:
        """✅ 모델을 설정하고 위젯을 자동으로 연결"""
        self._model = model
        model.itemInserted.connect(self._onItemInserted)
        model.itemRemoved.connect(self._onItemRemoved)
        model.itemChanged.connect(self._onItemChanged)
        released = getattr(model, "itemReleased", None)  # 대역 모델에는 없을 수 있다
        if released is not None:
            released.connect(self._onItemReleased)
        bulk = getattr(model, "bulkChanged", None)
        if bulk is not None:
            bulk.connect(self._onBulk)
        fill = getattr(model, "fillChanged", None)
        if fill is not None:
            fill.connect(self._onFill)
        # 방어적 동기화 — 지금은 setModel이 항상 빈 모델로 불리지만(생성 직후),
        # 나중에 미리 채워진 모델이 들어와도 깨지지 않게 기존 항목을 반영한다
        for row in range(model.rowCount()):
            item = model.itemAt(row)
            if item is not None and item not in self._widgets:
                self._insertWidget(item, row)

    def widgetFor(self, item: ContentItem) -> ContentItemWidget | None:
        """아이템에 대응하는 위젯을 O(1) 조회한다 — 테스트·외부 호출용."""
        return self._widgets.get(item)

    # ---- 모델 시그널 핸들러 — 항상 아이템 하나만, 전체 재스캔 없음 ----

    def _onItemInserted(self, item: ContentItem) -> None:
        row = self._model.getRow(item)
        if row is not None:
            self._insertWidget(item, row)

    def _placeOf(self, item: ContentItem, row: int) -> int:
        """레이아웃에서 그 카드가 놓일 자리 — 보이는 차례(#495). 순서 객체가 없으면 목록 행."""
        return self._order.indexOf(item) if self._order is not None else row

    def _accepts(self, item: ContentItem) -> bool:
        """그 카드가 지금 필터에서 보이는지 — 순서 객체가 없으면 늘 보인다."""
        return self._order is None or self._order.accepts(item)

    def bindOrder(self, order) -> None:
        """필터 · 정렬 상태(`CardOrder`)와 잇는다 (#495).

        정렬이 바뀌면 카드를 다시 놓고, 칩이 바뀌면 보임을 다시 정한다 — 둘 다 사용자 조작 한 번에
        한 번이다. 카드 하나의 상태가 바뀌면 그 카드만 옮기고 그 카드의 보임만 고친다. 카드 위젯은
        다시 만들지 않는다.
        """
        self._order = order
        order.orderReset.connect(self._relayout)
        order.filterChanged.connect(self._applyFilter)
        order.itemMoved.connect(self._moveWidget)
        order.itemStateChanged.connect(self._applyVisibility)
        self._relayout()
        self._applyFilter()

    def _relayout(self) -> None:
        """보이는 차례대로 카드를 다시 놓는다 — 레이아웃 항목만 옮기고 위젯은 그대로."""
        if self._order is None:
            return
        for index, item in enumerate(self._order.ordered()):
            widget = self._widgets.get(item)
            if widget is not None and self._layout.indexOf(widget) != index:
                self._layout.removeWidget(widget)
                self._layout.insertWidget(index, widget)
        self._overlay.update()
        self._scheduleRehover()
        self._scheduleJoins()

    def _moveWidget(self, item: ContentItem) -> None:
        """카드 하나를 보이는 차례의 새 자리로 옮긴다."""
        widget = self._widgets.get(item)
        if widget is None:
            return
        self._layout.removeWidget(widget)
        self._layout.insertWidget(self._order.indexOf(item), widget)
        self._scheduleRehover()
        self._scheduleJoins()

    def _applyFilter(self) -> None:
        """고른 칩에 맞춰 모든 카드의 보임을 정한다.

        카드 컨테이너를 잠깐 숨긴 채 바꾼 뒤 한 번에 다시 보인다 — 보이는 컨테이너 안에서 카드를
        하나씩 보이면 그때마다 목록 레이아웃이 다시 계산돼, 숨었던 카드 800장을 다시 보이는 데
        16초가 걸렸다(#495 offscreen 실측, 카드 1000장).
        """
        self._hideCards()
        for item, widget in self._widgets.items():
            widget.setVisible(self._accepts(item))
        self._forgetNeedMax()
        self._showCards()
        self._overlay.update()
        self._scheduleRehover()
        self._scheduleJoins()
        self._scheduleDates()  # 다시 보인 카드가 연도를 못 넣을 수 있다 — 칩 조작 한 번에 한 번
        # 고른 카드는 필터를 바꿔도 그대로다(#561). Shift 범위의 기준이 가려졌으면 기준만 놓는다
        if self._anchor is not None and not self._accepts(self._anchor):
            self._anchor = None
        if self._selecting:
            self.selectionChanged.emit()  # 보이는 카드가 바뀌면 체크박스가 바뀐다

    def _applyVisibility(self, item: ContentItem) -> None:
        """카드 하나의 보임을 지금 칩에 맞춘다.

        상태가 바뀌어도 연도는 판정하지 않는다(#554). 다만 가려졌다가 보이게 된 카드는 연도 판정을
        거치지 않은 카드라 새로 들어온 카드처럼 본다 — 안 그러면 연도를 뺀 까닭이 된 긴 날짜 카드가
        연도를 적은 채 보여 1줄을 넘는다(#772).
        """
        widget = self._widgets.get(item)
        if widget is not None:
            shown = self._accepts(item)
            if shown and widget.isHidden() and widget not in self._newCards:
                if not self._newCards:
                    QTimer.singleShot(0, self, self._fitNewDates)
                self._newCards.append(widget)
            widget.setVisible(shown)
            self._forgetNeedMax()
            self._scheduleRehover()
            self._scheduleJoins()
            if self._selecting:
                self.selectionChanged.emit()

    def _insertWidget(self, item: ContentItem, row: int) -> None:
        parked = self._parked.pop(item, None)
        if parked is not None:
            self._restoreWidget(item, row, parked)
            return
        widget = ContentItemWidget(item, row, self._container)
        widget.setData(item, row)
        widget.deleteRequest.connect(lambda it=item: self.onDeleteItem(it))
        widget.pauseRequest.connect(lambda it=item: self.pauseRequested.emit(it))
        widget.retryRequest.connect(lambda it=item: self.retryRequested.emit(it))
        widget.editRequest.connect(lambda it=item: self.editRequested.emit(it))
        widget.sectionEditRequest.connect(lambda it=item: self.sectionEditRequested.emit(it))
        widget.hoverChanged.connect(lambda hovered, w=widget: self._onCardHover(w, hovered))
        widget.row1NeedChanged.connect(self._forgetNeedMax)
        widget.repSizeChanged.connect(lambda _index, _size, it=item: self.sizeFetched.emit(it))
        widget.loadRepresentations()
        if widget.imagesDeferred:
            self._lazyImages.add(widget)
        if row < self._model.rowCount() - 1:
            self._scheduleRenumber()  # 되살리는 중에 추가한 카드 앞에 끼웠다 (#228)
        widget.setShowYear(self._showYear)
        widget.setPicking(self._selecting)
        self._layout.insertWidget(self._placeOf(item, row), widget)
        if self._filling:
            # 배치는 묶음 끝에 한다 — 임시 폭으로 보이면 3줄 접기를 두 번 계산한다
            widget.resize(self._container.width(), CARD_HEIGHT)
        widget.setVisible(self._accepts(item))
        self._widgets[item] = widget
        self._forgetNeedMax()
        if not self._filling or self._model.rowCount() == 1:
            self._overlay.update()  # 빈 리스트 안내를 즉시 감춘다
        self._scheduleJoins()  # 고른 카드 사이에 끼면 띠가 끊긴다 — 고른 카드가 없으면 아무것도 안 한다
        # 날짜 연도 — 들어온 카드만 다음 턴에 한 번에 본다(배치 뒤라야 폭이 있다)
        if not self._newCards:
            QTimer.singleShot(0, self, self._fitNewDates)
        self._newCards.append(widget)

    def _restoreWidget(self, item: ContentItem, row: int, widget: ContentItemWidget) -> None:
        """들고 있던 위젯을 되살린 카드의 자리에 다시 끼운다 (#561) — 위젯을 새로 만들지 않는다."""
        widget.setShowYear(self._showYear)
        widget.setPicking(self._selecting)
        widget.setSelected(False)
        widget.setData(item, row)
        self._layout.insertWidget(self._placeOf(item, row), widget)
        widget.setVisible(self._accepts(item))
        self._widgets[item] = widget
        self._forgetNeedMax()
        self._overlay.update()
        self._scheduleRenumber()  # 되살린 카드 뒤의 번호가 밀린다(#235 — 한 턴에 한 번)
        self._scheduleRehover()
        self._scheduleJoins()
        if not self._newCards:
            QTimer.singleShot(0, self, self._fitNewDates)
        self._newCards.append(widget)

    def _onBulk(self, on: bool) -> None:
        """여러 장 작업(선택 지우기 · 되살리기, #561) 동안 카드 컨테이너를 숨겨 둔다 — 끝나면 한 번에 보인다.

        보이는 컨테이너 안에서 카드를 한 장씩 빼고 끼우면 그때마다 목록 레이아웃이 다시 계산된다 — 1000장
        되살리기에서 그 몫이 절반을 넘었다(inbox 139 실측, `_applyFilter`와 같은 까닭).
        """
        if on:
            self._hideCards()
            return
        self._showCards()
        self._overlay.update()
        self._scheduleRehover()

    def _onFill(self, on: bool) -> None:
        """저장된 카드 한 묶음을 넣는 동안 배치를 멈추고, 끝에 한 번 배치한다. 보이는 카드는 움직이지 않는다.

        보이는 컨테이너에 카드를 한 장씩 보이면 그때마다 모든 카드를 다시 배치한다. 여러 장 작업(`_onBulk`)처럼
        컨테이너를 숨기지는 않는다 — 묶음이 이어서 오므로 누르고 있던 버튼과 hover가 묶음마다 풀린다.
        """
        self._filling = on
        if on:
            self._layout.activate()  # 정렬 · 지우기로 밀린 배치를 끝낸다 — 옛 자리를 기준으로 삼지 않게
            self._fillAnchor = self._topCard()
            self._layout.setEnabled(False)
            return
        anchor, self._fillAnchor = self._fillAnchor, None
        self._layout.setEnabled(True)
        self._layout.invalidate()  # 멈춘 동안의 무효화는 배치로 이어지지 않았다
        if not self.isVisible():
            return  # 창이 뜰 때 배치한다
        self._scroller.setHolding(True)
        try:
            # 스크롤 영역이 컨테이너 높이와 스크롤 범위를 바로 다시 정하게 한다 — 다음 턴이면 보던 자리를
            # 맞추기 전에 한 번 그려질 수 있다
            QApplication.sendEvent(self, QEvent(QEvent.Type.LayoutRequest))
            self._layout.activate()
            if anchor is not None and anchor[0].y() != anchor[1]:
                self._scroller.shift(anchor[0].y() - anchor[1])
        finally:
            self._scroller.setHolding(False)
        self._scheduleRehover()

    def _topCard(self) -> tuple[ContentItemWidget, int] | None:
        """뷰포트 맨 위에 걸친 카드와 그 세로 자리. 목록이 맨 위에 있거나 보이는 카드가 없으면 None.

        맨 위에 있으면 그대로 맨 위에 둔다 — 정렬을 바꾼 직후에는 새 정렬의 첫 카드가 위에 끼어든다.
        """
        top = self.verticalScrollBar().value()
        if not top:
            return None
        for index in range(self._layout.count()):
            card = self._layout.itemAt(index).widget()
            if isinstance(card, ContentItemWidget) and card.isVisible():
                if card.y() + card.height() > top:
                    return card, card.y()
        return None

    def _onItemReleased(self, item: ContentItem) -> None:
        """되살릴 수 없게 된 카드의 위젯을 지운다 (#561)."""
        widget = self._parked.pop(item, None)
        if widget is not None:
            widget.deleteLater()

    def _onItemRemoved(self, item: ContentItem) -> None:
        widget = self._widgets.pop(item, None)
        if widget is not None:
            if self._hoverCard is widget:
                self._hoverCard = None
            if widget in self._newCards:
                self._newCards.remove(widget)
            if self._ring.target() is widget:
                self._ring.follow(None)  # 지워질 카드에서 뗀다 — 초점이 옮겨 가면 다시 따라간다
            held = self._heldFocus
            if held is not None and self._layout.indexOf(widget) < held[2]:
                # 여러 장 지우기에서 초점 카드 앞의 카드가 빠지면 적어 둔 자리도 당긴다(#658)
                self._heldFocus = (held[0], held[1], held[2] - 1)
            self._layout.removeWidget(widget)
            kept = getattr(self._model, "isKept", None)
            if kept is not None and kept(item):
                widget.setHovered(False)
                widget.hide()
                self._parked[item] = widget  # 되살리면 다시 끼운다(#561)
            else:
                widget.deleteLater()  # 생명주기 직접 관리 — 빠뜨리면 누수 (#226)
            self._forgetNeedMax()
        if item in self._selected:
            del self._selected[item]
            self.selectionChanged.emit()
        self._scheduleJoins()  # 지운 카드 위아래 띠를 다시 잇거나 끊는다
        if self._anchor is item:
            self._anchor = None
        self._overlay.update()  # 마지막 카드가 지워졌으면 빈 리스트 안내를 다시 띄운다
        self._scheduleRenumber()  # 뒤쪽 카드 번호를 당긴다 (#235)
        self._scheduleRehover()  # 아래 카드가 포인터 밑으로 올라온다
        self._scheduleDates()  # 연도를 막던 카드가 지워졌을 수 있다 — 일괄 삭제도 판정은 한 번

    def _scheduleRenumber(self) -> None:
        """삭제 뒤 남은 카드들의 번호(표시용, `ContentItemWidget.setIndex`)를 다시 매긴다.

        `QTimer.singleShot(0, ...)`으로 다음 이벤트 루프 턴까지 미룬다 —
        선택 지우기 · 되살리기(`removeItems` · `undoRemove`, #561)처럼 한 번의 호출에서
        `removeRows` · `addItem`이 여러 번 연달아 일어나는 일괄 작업이 있다
        (`app/viewmodels/content_viewmodel.py`).
        매번 즉시 전체를 다시 매기면 일괄 삭제 한 번이 O(n) 재번호매김을
        n번 반복해 O(n²)가 된다 — `_renumberPending` 플래그로 그 반복 호출을
        하나로 눌러, 배치가 끝난 뒤(다음 이벤트 루프 턴) 딱 한 번만 돈다.
        새 카드 삽입(`_insertWidget`)에서는 이 메서드를 부르지 않는다 —
        새 카드는 항상 끝에 붙어 앞 카드들의 번호에 영향이 없고, 삽입 단가를
        O(1)로 지키는 게 #226의 핵심이었다(전체 재번호매김을 얹으면 도로
        O(n)이 된다).

        `self`를 컨텍스트 객체로 넘긴다 — 콜백이 돌기 전에 `self`(이 뷰)가
        파괴되면 Qt가 알아서 호출을 취소한다. 뷰는 앱 생명주기 내내 살아
        있어 실사용에선 거의 안 걸리는 경로지만, 테스트마다 새 뷰를 만들고
        버리는 상황에서 이전 테스트가 예약해 둔 콜백이 다음 테스트로 새어
        들어가는 걸 막는다.
        """
        if not self._renumberPending:
            self._renumberPending = True
            QTimer.singleShot(0, self, self._renumberAll)

    def _renumberAll(self) -> None:
        self._renumberPending = False
        if self._model is None:
            return
        for row in range(self._model.rowCount()):
            item = self._model.itemAt(row)
            widget = self._widgets.get(item)
            if widget is not None and widget.index != row:
                widget.setIndex(row)

    def _onItemChanged(self, item: ContentItem) -> None:
        widget = self._widgets.get(item)
        if widget is not None:
            row = self._model.getRow(item)
            widget.setData(item, row)

    def onDeleteItem(self, item: ContentItem) -> None:
        """카드의 ✕ — 받는 중 카드는 「멈추고 지우기」를 물은 뒤에만 지운다 (#550).

        받는 중 · 일시정지 카드는 엔진이 쥐고 있다 — 고르면 `stopAndDeleteRequested`(엔진을 멈추고
        지운다), 취소면 아무 일도 없다. 그 밖 카드는 바로 `deleteRequest`다.

        확인 창은 모달 이벤트 루프를 돌리므로 열린 동안 그 카드가 끝날 수 있다(배치는 다음 카드로
        넘어간다). 그래서 닫힌 뒤 상태를 다시 보고, 더는 받는 중이 아니면 그냥 지운다 — 멈추면 다음
        카드의 다운로드가 멈춘다.
        """
        if item.downloadState in BUSY_STATES:
            if not confirm_stop_and_delete(self):
                return
            if item.downloadState in BUSY_STATES:
                self.stopAndDeleteRequested.emit(item)
                return
        self.deleteRequest.emit(item)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        # 드래그된 데이터가 텍스트인지 확인
        if event.mimeData().hasText():
            self._dragActive = True  # 드래그 시작 플래그 활성화
            self._overlay.update()  # 뷰 갱신(화면에 표시)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        # 드래그 중인 데이터가 텍스트일 경우 계속 수락
        if event.mimeData().hasText():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._dragActive = False  # 드래그 종료 플래그 비활성화
        self._overlay.update()  # 화면 갱신
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        # 드롭된 데이터가 텍스트라면 처리
        if event.mimeData().hasText():
            self._dragActive = False  # 드래그 상태 해제
            self._overlay.update()  # 뷰 갱신
            dropped_text = event.mimeData().text()
            self.fetchRequested.emit(dropped_text)
            event.acceptProposedAction()
        else:
            event.ignore()

    def _paintOverlay(self, viewport_widget) -> None:
        # 드래그 중일 때만 오버레이 텍스트 출력
        if self._dragActive:
            painter = QPainter(viewport_widget)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 전체 영역에 반투명 검은색 오버레이를 그립니다.
            overlay_color = QColor(0, 0, 0, 128)  # (R, G, B, Alpha) Alpha=128은 50% 투명도
            painter.fillRect(viewport_widget.rect(), overlay_color)
            # 중앙에 흰색 텍스트를 그립니다.
            painter.drawText(
                viewport_widget.rect(), Qt.AlignmentFlag.AlignCenter, self.tr("Drag the URL here.")
            )
            painter.end()
        elif self._model is not None and self._model.isEmpty():
            painter = QPainter(viewport_widget)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 중앙에 흰색 텍스트를 그립니다.
            painter.drawText(
                viewport_widget.rect(),
                Qt.AlignmentFlag.AlignCenter,
                self.tr("Add VOD or Drag the URL here."),
            )
            painter.end()

    def bind(self, viewmodel) -> None:
        """뷰모델과 배선한다 (#259 B2 — 구 ContentManager 바인더의 8줄).

        구체 클래스를 알지 않는다 — `model`, 시그널 5개(itemStarted/itemStopped/
        itemPaused/itemResumed/itemFinished)와 `fetchRequested`, `removeItem`만
        있으면 된다(테스트가 대역을 넣을 수 있게). 목록 뷰는 부품이라 자기 배선을
        스스로 안다 — 탭이 늘어도 배선을 복사하지 않는다.
        """
        self.setModel(viewmodel.model)
        order = getattr(viewmodel, "order", None)  # 대역 뷰모델에는 없을 수 있다
        if order is not None:
            self.bindOrder(order)
        self.deleteRequest.connect(viewmodel.removeItem)
        remove_items = getattr(viewmodel, "removeItems", None)  # 대역 뷰모델에는 없을 수 있다
        if remove_items is not None:
            self.removeRequested.connect(remove_items)
        self.fetchRequested.connect(viewmodel.fetchRequested)
        # 구 view 직접 호출 6곳의 반전 (#169): 뷰모델은 시그널로 말하고 뷰가 자기를 건다
        viewmodel.itemStarted.connect(self.onDownloadStarted)
        viewmodel.itemStopped.connect(self.onDownloadStoped)
        viewmodel.itemPaused.connect(self.onDownloadPaused)
        viewmodel.itemResumed.connect(self.onDownloadResumed)
        viewmodel.itemFinished.connect(self.onDownloadFinished)
        lookups = getattr(viewmodel, "lookups", None)  # 대역 뷰모델에는 없을 수 있다
        if lookups is not None:
            lookups.repsLoaded.connect(self._onRepsLoaded)

    def _onRepsLoaded(self, item: ContentItem) -> None:
        """되살린 카드의 해상도 목록이 들어왔다 — 고른 해상도는 그대로 둔다 (#228)."""
        widget = self._widgets.get(item)
        if widget:
            widget.loadRepresentations(keep_choice=True)

    def onDownloadStarted(self, item: ContentItem) -> None:
        widget = self._widgets.get(item)
        if widget:
            widget.setData(item, self._model.getRow(item))

    # 중지 · 일시정지 · 재개도 카드를 아이템의 지금 값으로 다시 그린다
    onDownloadStoped = onDownloadPaused = onDownloadResumed = onDownloadStarted

    def onDownloadFinished(self, item: ContentItem, isFinish: bool) -> None:
        widget = self._widgets.get(item)
        if widget:
            # 완료·실패 색은 여기서 칠하지 않는다 (#227) — setData가 아이템 상태로 맞춘다
            widget.setData(item, self._model.getRow(item))
