"""되살린 카드의 썸네일 · 채널 이미지를 화면에 보일 때 받는다 (#228).

앱을 켤 때 카드 수백 장을 한꺼번에 넣으므로, 넣자마자 받으면 이미지 요청이 카드 수만큼 한꺼번에 나간다.
"""

import shiboken6
from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QScrollArea

from app.widgets.card import ContentItemWidget

SETTLE_MS = (
    50  # 스크롤 · 배치가 바뀐 뒤 보이는 카드를 찾기까지 기다리는 시간(ms) — 이어지는 변화를 모은다
)


class LazyImages(QObject):
    """이미지를 아직 받지 않은 카드를 들고 있다가, 뷰포트에 들어온 카드만 받게 한다."""

    def __init__(self, area: QScrollArea) -> None:
        super().__init__(area)
        self._area = area
        self._waiting: dict[ContentItemWidget, None] = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(SETTLE_MS)
        self._timer.timeout.connect(self._loadShown)
        area.verticalScrollBar().valueChanged.connect(self.schedule)
        area.verticalScrollBar().rangeChanged.connect(self.schedule)

    def add(self, card: ContentItemWidget) -> None:
        """이미지를 미룬 카드를 맡는다."""
        self._waiting[card] = None
        self.schedule()

    def waitingCount(self) -> int:
        """아직 이미지를 받지 않은 카드 수."""
        return len(self._waiting)

    def schedule(self, *_args: object) -> None:
        """보이는 카드를 곧 다시 찾게 한다. 맡은 카드가 없으면 아무것도 하지 않는다."""
        if self._waiting and not self._timer.isActive():
            self._timer.start()

    def _loadShown(self) -> None:
        """뷰포트에 걸친 카드의 이미지를 받게 하고 놓는다. 지워진 카드도 놓는다."""
        top = -self._area.widget().y()
        bottom = top + self._area.viewport().height()
        for card in list(self._waiting):
            if not shiboken6.isValid(card):
                del self._waiting[card]
            elif card.isVisible() and card.y() < bottom and card.y() + card.height() > top:
                del self._waiting[card]
                card.loadImages()
