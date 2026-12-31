"""저장된 카드를 묶음으로 넣는 동안 카드 목록의 배치와 스크롤 자리를 맡는다 (#936).

보이는 목록에 카드를 한 장씩 보이면 그때마다 모든 카드를 다시 배치한다. 묶음을 넣는 동안 배치를 멈추고 끝에 한 번
배치한다. 여러 장 작업(`bulkChanged`)처럼 목록을 숨기지는 않는다 — 묶음은 사용자가 목록을 쓰는 중에 이어서 오므로,
숨기면 누르고 있던 버튼과 hover가 묶음마다 풀린다.
"""

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QApplication, QLayout, QScrollArea

from app.widgets.card import ContentItemWidget
from app.widgets.step_scroll import StepScroller


class CardFill(QObject):
    """모델의 `fillChanged`를 받아 묶음마다 한 번 배치하고, 뷰포트 맨 위의 카드를 그 자리에 둔다.

    Args:
        area: 카드 목록 — 이 객체의 부모가 된다
        column: 카드가 놓이는 레이아웃
        scroller: 목록의 스크롤을 맡은 객체
    """

    def __init__(self, area: QScrollArea, column: QLayout, scroller: StepScroller) -> None:
        super().__init__(area)
        self._area = area
        self._column = column
        self._scroller = scroller
        self._filling = False  # 한 묶음을 넣는 중
        # 묶음을 넣기 전 뷰포트 맨 위의 카드와 세로 자리
        self._anchor: tuple[ContentItemWidget, int] | None = None

    def follow(self, model: QObject) -> None:
        """모델의 묶음 알림을 받는다. 알림이 없는 대역 모델이면 아무것도 하지 않는다."""
        fill = getattr(model, "fillChanged", None)
        if fill is not None:
            fill.connect(self._onFill)

    def isFilling(self) -> bool:
        """한 묶음을 넣는 중인지."""
        return self._filling

    def prepare(self, card: ContentItemWidget, height: int) -> None:
        """묶음으로 넣는 카드를 보이기 전에 놓일 크기로 만든다 — 임시 폭으로 보이면 3줄 접기를 두 번 계산한다."""
        if self._filling:
            card.resize(self._area.widget().width(), height)

    def _onFill(self, on: bool) -> None:
        self._filling = on
        if on:
            self._column.activate()  # 정렬 · 지우기로 밀린 배치를 끝낸다 — 옛 자리를 기준으로 삼지 않게
            self._anchor = self._topCard()
            self._column.setEnabled(False)
            return
        self._column.setEnabled(True)
        self._column.invalidate()  # 멈춘 동안의 무효화는 배치로 이어지지 않았다
        anchor, self._anchor = self._anchor, None
        if self._area.isVisible():  # 숨어 있으면 창이 뜰 때 배치한다
            self._settle(anchor)

    def _settle(self, anchor: tuple[ContentItemWidget, int] | None) -> None:
        """넣은 카드를 바로 배치하고 기준 카드를 보던 자리에 둔다.

        다음 이벤트 루프 턴으로 미루면 자리를 맞추기 전에 한 번 그려질 수 있다.
        """
        self._scroller.setHolding(True)
        try:
            # 스크롤 영역이 컨테이너 높이와 스크롤 범위를 바로 다시 정한다
            QApplication.sendEvent(self._area, QEvent(QEvent.Type.LayoutRequest))
            self._column.activate()
            if anchor is not None and anchor[0].y() != anchor[1]:
                self._scroller.shift(anchor[0].y() - anchor[1])
        finally:
            self._scroller.setHolding(False)

    def _topCard(self) -> tuple[ContentItemWidget, int] | None:
        """뷰포트 맨 위에 걸친 카드와 그 세로 자리. 목록이 맨 위에 있거나 보이는 카드가 없으면 None.

        맨 위에 있으면 그대로 맨 위에 둔다 — 정렬을 바꾼 직후에는 새 정렬의 첫 카드가 위에 끼어든다.
        """
        top = self._area.verticalScrollBar().value()
        if not top:
            return None
        for index in range(self._column.count()):
            card = self._column.itemAt(index).widget()
            if isinstance(card, ContentItemWidget) and card.isVisible():
                if card.y() + card.height() > top:
                    return card, card.y()
        return None
