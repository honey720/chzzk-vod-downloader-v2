"""카드 3줄(상태 원 · 상태 글 · 저장 위치 · 정보)을 위젯 하나로 그린다 (#232).

항목마다 위젯을 두면 접는 단계가 바뀔 때 부르는 `setVisible` · `setText`가 레이아웃에 크기 변경을 알려,
창 폭을 바꿀 때 카드마다 안쪽 레이아웃이 다시 돈다. 여기서는 항목이 위젯이 아니라 값(`RowPart`)이고,
자리 · 말줄임은 그리거나 물을 때 지금 폭으로 정한다. 줄의 크기는 글과 무관해서 레이아웃에 알릴 것이 없다.

무엇을 적고 어느 단계로 접을지는 카드(`app/widgets/widget.py::_fitRow3`)가 정한다.
"""

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QResizeEvent,
)
from PySide6.QtWidgets import QLabel, QWidget

import app.theme as theme
from app.widgets.eliding_label import visual_text_flags
from app.widgets.icons import (
    BUBBLE_FILL_TOKENS,
    BUBBLE_STATES,
    action_pixmap,
    bubble_pixmap,
)
from app.widgets.tip_bubble import tip_filter

STATUS_KEEP_CHARS = (
    3  # 상태 글을 끝까지 줄여도 남기는 앞 글자 수 — 프로토 가 「✕ 사유를…」의 「사유를」
)
TEXT_PAD = 4  # 글 항목이 글 폭에 더해 바라는 폭(px) — `ElidingLabel.sizeHint`와 같은 값


class RowPart:
    """3줄의 항목 하나 — 위젯이 아니라 `StatusRow`가 그리는 자리다.

    보임 · 자리 · 툴팁을 위젯과 같은 이름으로 답한다. 값이 바뀌면 줄에 알리고, 줄은 다시 그리기만 한다.
    """

    def __init__(self, row: "StatusRow", visible: bool = True) -> None:
        self._row = row
        self._visible = visible
        self._tip = ""  # 늘 다는 툴팁 — 빈 글이면 없음

    def row(self) -> "StatusRow":
        """이 항목을 그리는 줄 위젯."""
        return self._row

    def isHidden(self) -> bool:
        """카드가 이 항목을 숨겼는지 — 줄이 화면에 보이는지는 묻지 않는다."""
        return not self._visible

    def isVisible(self) -> bool:
        """항목이 화면에 보이는지 — 숨기지 않았고 줄 위젯도 보일 때다."""
        return self._visible and self._row.isVisible()

    def setVisible(self, visible: bool) -> None:
        """항목을 보이고 숨긴다."""
        if visible != self._visible:
            self._visible = visible
            self._row.partChanged()

    def geometry(self) -> QRect:
        """지금 폭에서의 자리(줄 좌표) — 숨은 항목은 빈 사각형이다."""
        return self._row.partRect(self)

    def width(self) -> int:
        """지금 폭에서 받은 폭(px)."""
        return self.geometry().width()

    def toolTip(self) -> str:
        """이 자리의 툴팁 — 없으면 빈 글."""
        return self._tip

    def setToolTip(self, tip: str) -> None:
        """잘렸는지와 무관하게 늘 다는 툴팁을 정한다 — 빈 글이면 없앤다."""
        self._tip = tip


class IconPart(RowPart):
    """그림 항목 — 한 변이 고정된 정사각형이다."""

    def __init__(self, row: "StatusRow", side: int) -> None:
        super().__init__(row, visible=False)
        self.side = side  # 자리의 한 변(px)


class BubblePart(IconPart):
    """상태 원 — 메뉴의 상태 버블과 같은 그림 · 같은 상태 색이다."""

    def __init__(self, row: "StatusRow", side: int) -> None:
        super().__init__(row, side)
        self._state = ""
        self._name = ""

    def state(self) -> str:
        """그리는 상태 — 숨었으면 빈 글."""
        return self._state

    def setState(self, state: str) -> None:
        """상태를 바꾼다 — 빈 글이면 숨는다."""
        if state and state not in BUBBLE_STATES:
            raise ValueError(f"알 수 없는 버블 상태: {state!r}")
        if state != self._state:
            self._state = state
            self._visible = bool(state)
            self._row.partChanged()

    def accessibleName(self) -> str:
        """화면 낭독기가 읽는 상태 이름."""
        return self._name

    def setAccessibleName(self, name: str) -> None:
        """화면 낭독기가 읽을 상태 이름을 정한다 — `StatusRow.settle`이 줄의 이름에 넣는다."""
        self._name = name


class FolderPart(IconPart):
    """저장 위치의 폴더 윤곽 아이콘 — 누를 수 없고 호버에도 바뀌지 않는다."""

    def iconName(self) -> str:
        """그리는 도형 이름(`icons.ICON_NAMES`)."""
        return "folder_outline"


class TextPart(RowPart):
    """한 줄 글 항목 — 받은 폭을 넘으면 그릴 때 줄인다."""

    def __init__(
        self,
        row: "StatusRow",
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
        align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft,
        tip_when_elided: bool = False,
        visible: bool = True,
    ) -> None:
        """글 항목을 만든다.

        Args:
            tip_when_elided: 참이면 잘렸을 때 전체 글을 툴팁으로 단다 — 늘 다는 툴팁(`setToolTip`)이 먼저다
        """
        super().__init__(row, visible)
        self.elide_mode = elide_mode
        self.align = align | Qt.AlignmentFlag.AlignVCenter
        self._tip_when_elided = tip_when_elided
        self._text = ""
        self._natural = -1  # 바라는 폭(px) — 글 · 글꼴이 바뀌면 -1로 비운다
        self._fitted: tuple[int, str] = (-1, "")  # 마지막으로 줄인 폭과 그 글

    def text(self) -> str:
        """전체 글 — 화면에 그리는 글은 `shownText`다."""
        return self._text

    def setText(self, text: str) -> None:
        """글을 바꾼다."""
        if text != self._text:
            self._text = text
            self.forgetMeasures()
            self._row.partChanged()

    def fontMetrics(self) -> QFontMetrics:
        """이 글을 그리는 글꼴의 잣대 — 줄 전체가 한 글꼴이다."""
        return self._row.fontMetrics()

    def widthOf(self, text: str) -> int:
        """`text`를 다 보이는 데 바라는 폭(px)."""
        return self.fontMetrics().horizontalAdvance(text) + TEXT_PAD

    def naturalWidth(self) -> int:
        """지금 글을 다 보이는 데 바라는 폭(px)."""
        if self._natural < 0:
            self._natural = self.widthOf(self._text)
        return self._natural

    def shownText(self) -> str:
        """지금 폭에서 화면에 그리는 글 — 넘치면 줄인 글이다."""
        width = self.width()
        if self._fitted[0] != width:
            shown = self.fontMetrics().elidedText(self._text, self.elide_mode, width)
            self._fitted = (width, shown)
        return self._fitted[1]

    def isElided(self) -> bool:
        """지금 폭에서 글이 잘렸는지."""
        return self.shownText() != self._text

    def toolTip(self) -> str:
        if self._tip or not self._tip_when_elided:
            return self._tip
        return self._text if self.isElided() else ""

    def forgetMeasures(self) -> None:
        """재어 둔 폭 · 줄인 글을 버린다 — 글이나 글꼴이 바뀌었을 때."""
        self._natural = -1
        self._fitted = (-1, "")


class StatusRow(QLabel):
    """3줄 위젯 — 항목 다섯을 왼쪽(상태 원 · 상태 글)과 오른쪽(폴더 · 폴더 이름 · 정보)에 붙여 그린다.

    글꼴과 상태 글 색은 전역 QSS(`#statusRow`, 동적 속성 `state`)가 정하고, 나머지 글 · 폴더 아이콘은 그릴
    때마다 `textMuted` 토큰을 읽는다(실행 중 테마 전환).

    `QLabel`을 상속하는 것은 화면 낭독기가 글(StaticText)로 읽게 하려는 것이다. `QLabel`에 글을 넣지는
    않고, 읽을 글은 접근성 이름 · 설명에 넣는다(`settle`).
    """

    def __init__(self, parent: QWidget, height: int, gap: int, icon_side: int) -> None:
        """빈 줄을 만든다.

        Args:
            height: 줄 높이(px, 고정)
            gap: 항목 사이 간격(px)
            icon_side: 상태 원 · 폴더 아이콘 자리의 한 변(px)
        """
        super().__init__(parent)
        self.setFixedHeight(height)
        self.setMouseTracking(True)  # 자리마다 툴팁이 다르다 — 누르지 않은 포인터 이동도 받는다
        self.gap = gap
        self.bubble = BubblePart(self, icon_side)
        self.status = TextPart(self, tip_when_elided=True)
        self.folderIcon = FolderPart(self, icon_side)
        self.folder = TextPart(self, Qt.TextElideMode.ElideMiddle, visible=False)
        self.info = TextPart(self, align=Qt.AlignmentFlag.AlignRight)
        self._rects: dict[RowPart, QRect] = {}
        self._arrangedWidth = -1  # `_rects`를 정한 줄 폭(px) — -1이면 다시 정한다
        self._pointer: QPoint | None = None  # 줄 위 포인터 자리(줄 좌표) — 없으면 None
        self._pointed: RowPart | None = None  # 포인터가 있는 항목

    def parts(self) -> tuple[RowPart, ...]:
        """항목 전부 — 왼쪽부터."""
        return self.bubble, self.status, self.folderIcon, self.folder, self.info

    # ---- 크기 — 글과 무관하다

    def sizeHint(self) -> QSize:
        """높이만 청한다 — 폭은 카드 격자가 준다. 글 폭을 청하면 글이 바뀔 때마다 레이아웃이 다시 돈다."""
        return QSize(0, self.height())

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    # ---- 자리

    def statusFloor(self, text: str) -> int:
        """상태 글을 말줄임할 때 남기는 폭 — 앞 `STATUS_KEEP_CHARS`글자 + 「…」(프로토 가 「✕ 사유를…」).

        실패 사유 앞은 끝까지 줄여도 무엇이 실패했는지 몇 글자가 남는다. 글이 그보다 짧으면 글 전체다.
        """
        if len(text) <= STATUS_KEEP_CHARS:
            return self.status.widthOf(text)
        return self.status.widthOf(text[:STATUS_KEEP_CHARS] + "…")

    def partRect(self, part: RowPart) -> QRect:
        """항목의 자리(줄 좌표) — 숨은 항목은 빈 사각형이다."""
        if self._arrangedWidth != self.width():
            self._rects = self._arrange(self.width())
            self._arrangedWidth = self.width()
        return self._rects.get(part, QRect())

    def _arrange(self, width: int) -> dict[RowPart, QRect]:
        """줄 폭이 `width`일 때 보이는 항목의 자리를 정한다.

        숨은 항목은 간격도 받지 않는다. 바라는 폭의 합이 넘치면 상태 글(`statusFloor`까지) → 정보 글 차례로 줄인다.
        """
        widths: dict[RowPart, int] = {}
        for part in self.parts():
            if not part.isHidden():
                widths[part] = part.side if isinstance(part, IconPart) else part.naturalWidth()
        over = sum(widths.values()) + self.gap * (len(widths) - 1) - width
        if over > 0:
            floor = self.statusFloor(self.status.text())
            natural = widths[self.status]
            widths[self.status] = min(natural, max(natural - over, floor))
            if self.info in widths:
                rest = natural - floor  # 상태 글이 바닥까지 줄 때 내놓는 폭
                widths[self.info] = min(
                    widths[self.info], max(widths[self.info] - (over - rest), 0)
                )
            # 바닥도 못 주는 폭(창 최소폭보다 좁은 카드)이면 상태 글이 남은 만큼만 받는다 — 줄을 넘지 않는다
            others = sum(widths.values()) - widths[self.status] + self.gap * (len(widths) - 1)
            widths[self.status] = max(min(widths[self.status], width - others), 0)

        rects: dict[RowPart, QRect] = {}
        left = 0
        for part in (self.bubble, self.status):
            if part in widths:
                rects[part] = self._box(part, left, widths[part])
                left += widths[part] + self.gap
        right = width
        for part in (self.info, self.folder, self.folderIcon):
            if part in widths:
                rects[part] = self._box(part, right - widths[part], widths[part])
                right -= widths[part] + self.gap
        return rects

    def _box(self, part: RowPart, x: int, width: int) -> QRect:
        """항목의 사각형 — 글은 줄 높이 전체, 그림은 세로 가운데다."""
        if isinstance(part, IconPart):
            return QRect(x, (self.height() - part.side) // 2, width, part.side)
        return QRect(x, 0, width, self.height())

    def partChanged(self) -> None:
        """항목의 글 · 보임이 바뀌었다 — 자리를 다시 정하고 다시 그린다. 항목이 부른다.

        포인터 밑 항목은 여기서 고르지 않는다 — 카드는 항목을 하나씩 놓으므로 중간 모양에서 고르면 떠 있던
        툴팁이 진행 통지마다 닫힌다. 다 놓은 뒤 `settle`이 고른다.
        """
        self._arrangedWidth = -1
        self.update()

    def settle(self) -> None:
        """카드가 항목을 다 놓았다 — 화면 낭독기의 글과 포인터 밑 항목을 지금 모양에 맞춘다."""
        self._syncAccessible()
        self._repoint()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._repoint()

    def changeEvent(self, event: QEvent) -> None:
        """글꼴이 바뀌면(QSS 글 크기) 재어 둔 폭을 버린다."""
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            for part in (self.status, self.folder, self.info):
                part.forgetMeasures()
            self.partChanged()
            self._repoint()

    # ---- 자리별 툴팁 — 말풍선 필터(`TipFilter`)가 묻는다

    def toolTip(self) -> str:
        """포인터가 있는 항목의 툴팁 — 항목 밖이면 빈 글."""
        return self._pointed.toolTip() if self._pointed is not None else ""

    def tipRect(self) -> QRect:
        """툴팁을 띄울 대상 사각형(전역 좌표) — 포인터가 있는 항목의 자리다."""
        rect = self._pointed.geometry() if self._pointed is not None else self.rect()
        return QRect(self.mapToGlobal(rect.topLeft()), rect.size())

    def pointTip(self, pos: QPoint) -> bool:
        """포인터 자리(줄 좌표)를 받아 그 자리의 항목을 고른다 — 항목이 달라졌는지 돌려준다.

        상태 원은 고르지 않는다 — 툴팁이 없다.
        """
        self._pointer = pos
        before = self._pointed
        self._pointed = next(
            (p for p in self.parts() if p is not self.bubble and p.geometry().contains(pos)), None
        )
        return self._pointed is not before

    def pointedPart(self) -> RowPart | None:
        """포인터가 있는 항목 — 없으면 None."""
        return self._pointed

    def _repoint(self) -> None:
        """자리가 바뀐 뒤 포인터 밑 항목을 다시 고른다 — 항목이 숨거나 옮겨 가면 그 툴팁을 닫는다.

        새 항목의 툴팁은 활성 창에서만 띄운다 — 다른 창으로 바꾼 뒤에는 포인터가 나가지 않은 채 카드 자료만
        바뀌므로, 띄우면 다른 창 위에 뜬다.
        """
        if self._pointer is not None and self.pointTip(self._pointer):
            tip_filter().respot(self, show=self.isActiveWindow())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        """다른 항목으로 옮겨 가면 툴팁을 그 항목 것으로 바꾼다 — 버튼을 누른 채면 뗄 때까지 둔다."""
        super().mouseMoveEvent(event)
        if not event.buttons() and self.pointTip(event.position().toPoint()):
            tip_filter().respot(self)

    def leaveEvent(self, event: QEvent) -> None:
        super().leaveEvent(event)
        self._pointer = self._pointed = None

    # ---- 접근성

    def _syncAccessible(self) -> None:
        """화면 낭독기가 읽는 이름(보이는 글)과 설명(실패 사유 전문 · 전체 경로)을 지금 항목에 맞춘다.

        이름에는 말줄임하지 않은 글을 넣는다.
        """
        texts = [self.bubble.accessibleName()] if not self.bubble.isHidden() else []
        texts += [p.text() for p in (self.status, self.folder, self.info) if not p.isHidden()]
        self.setAccessibleName(", ".join(text for text in texts if text))
        tips = [RowPart.toolTip(p) for p in (self.status, self.folderIcon) if not p.isHidden()]
        self.setAccessibleDescription("\n".join(tip for tip in tips if tip))

    # ---- 그리기

    def paintEvent(self, event: QPaintEvent) -> None:
        """보이는 항목을 지금 폭의 자리에 지금 테마로 그린다."""
        tokens = theme.current_tokens()
        ratio = self.devicePixelRatioF()
        painter = QPainter(self)
        if not self.bubble.isHidden():
            state = self.bubble.state()
            fill = tokens[BUBBLE_FILL_TOKENS[state]]
            pixmap = bubble_pixmap(state, fill, tokens["onAccent"], self.bubble.side, ratio)
            painter.drawPixmap(self.bubble.geometry().topLeft(), pixmap)
        muted = tokens["textMuted"]
        if not self.folderIcon.isHidden():
            glyph = theme.METRICS["actionGlyph"]
            inset = (self.folderIcon.side - glyph) // 2
            pixmap = action_pixmap(self.folderIcon.iconName(), muted, glyph, ratio)
            painter.drawPixmap(self.folderIcon.geometry().topLeft() + QPoint(inset, inset), pixmap)
        self._drawText(painter, self.status, self.foregroundRole())
        painter.setPen(QColor(muted))
        for part in (self.folder, self.info):
            if not part.isHidden():
                self._drawText(painter, part, QPalette.ColorRole.NoRole)
        painter.end()

    def _drawText(self, painter: QPainter, part: TextPart, role: QPalette.ColorRole) -> None:
        """글 항목을 `QLabel`과 같은 정렬로 그린다 — `role`이 `NoRole`이면 painter의 펜 색이다.

        획이 글 폭 밖으로 나가는 글자가 있어 항목의 자리 밖은 그리지 않는다 — 라벨이 자기 밖을 못 그리는 것과 같다.
        """
        painter.setClipRect(part.geometry())
        shown = part.shownText()
        align, force = visual_text_flags(shown, part.align)
        self.style().drawItemText(
            painter,
            part.geometry(),
            align.value | force.value,
            self.palette(),
            self.isEnabled(),
            shown,
            role,
        )
