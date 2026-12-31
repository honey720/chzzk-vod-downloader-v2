"""목록의 카드를 DB에 저장하고, 앱을 켤 때 되살린다 (#228).

카드를 추가 · 편집하거나 지우거나 상태가 바뀔 때마다 그 카드의 행만 바로 쓴다 — 앱이 비정상 종료해도 마지막
변경까지 남는다. 진행률은 저장하지 않으므로 받는 동안의 진행 통지로는 쓰지 않는다.

켤 때는 저장된 카드를 추가된 차례대로 조금씩 넣는다. 한 번에 넣으면 카드 위젯을 만드는 동안 창이 멈춘다.
아직 넣지 않은 카드는 이 객체가 들고 있고 DB 행도 그대로라, 넣는 중에 창을 닫아도 잃지 않는다.

저장하지 못해도 카드 조작과 다운로드는 계속된다. 로그에 남기고 이번 실행에 한 번만 알린다.
"""

import logging
import math
import sqlite3
import time
from collections import deque

from PySide6.QtCore import QObject, QTimer, Signal

from app.system import card_store
from app.system.card_store import CardRow
from app.viewmodels.card_record import BROKEN_ROW, item_of, row_of
from app.viewmodels.content_item import ContentItem
from app.viewmodels.content_viewmodel import ContentViewModel
from app.viewmodels.item_state import ItemState
from core.models.download_state import DownloadState

logger = logging.getLogger(__name__)

SLICE_SECONDS = (
    0.012  # 되살릴 때 이벤트 루프로 돌아가기 전까지 카드를 넣는 시간(초) — 한 프레임보다 짧게
)
# 저장에 실패한 뒤 다시 쓰기까지 쉬는 시간(ms). DB가 잠겨 있으면 쓰기 한 번이 몇 초를 기다리므로, 쉬지 않으면
# 카드가 바뀔 때마다 창이 멈춘다
RETRY_MS = 30_000

_WRITE_ERRORS = (sqlite3.Error, OSError)


class CardKeeper(QObject):
    """카드 목록과 DB를 잇는다. 모델에 잇는 다른 객체(목록 뷰 · `CardOrder`)보다 뒤에 만든다.

    시그널:
        troubled(글): 카드를 저장하거나 읽지 못했다 — 이번 실행에 한 번만 낸다
        restored: 저장된 카드를 모두 넣었다
    """

    troubled = Signal(str)
    restored = Signal()

    def __init__(self, content: ContentViewModel, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._model = content.model
        self._order = content.order
        self._saved: dict[int, CardRow] = {}  # DB에 있는 행 — 같은 값을 다시 쓰지 않는다
        self._pending: dict[int, CardRow | None] = {}  # 아직 쓰지 못한 변경. None은 지우기다
        self._live: set[int] = set()  # 목록에 있는 카드의 번호
        self._queue: deque[CardRow] = deque()  # 아직 목록에 넣지 않은 되살릴 카드
        self._nextId = 1
        self._off = False  # 이번 실행은 저장하지 않는다
        self._resting = False  # 저장에 실패해 쉬는 중이다
        self._told = False  # 저장 실패를 이미 알렸다
        self._inserting = False  # 되살린 카드를 넣는 중 — 넣기로는 쓰지 않는다
        # 마지막으로 시작한 다운로드의 (카드, 이력 행 번호, 적은 결과)
        self._run: tuple[ContentItem, int, str] | None = None
        self._model.itemInserted.connect(self._onInserted)
        self._model.itemRemoved.connect(self._onRemoved)
        self._model.itemChanged.connect(self._onChanged)
        self._model.bulkChanged.connect(self._onBulk)
        content.itemStarted.connect(self._onStarted)
        content.itemStopped.connect(self._onEnded)
        content.itemPaused.connect(self.save)
        content.itemResumed.connect(self.save)
        content.itemFinished.connect(self._onEnded)

    # ---- 되살리기 ----

    def restore(self) -> None:
        """저장된 카드를 읽고 목록에 넣기 시작한다. 앱을 켤 때 한 번 부른다.

        읽지 못하면 이번 실행은 카드를 저장하지 않는다 — 저장된 카드의 번호를 모른 채 쓰면 그 카드를 덮는다.
        """
        try:
            rows = card_store.load_cards()
        except _WRITE_ERRORS:
            logger.exception("저장된 카드를 읽지 못함 — 이번 실행은 카드를 저장하지 않음")
            self._off = True
            QTimer.singleShot(0, self, self._tell)  # 창이 뜬 뒤에 알린다
            return
        if not card_store.available():
            self._off = True  # 까닭은 설정이 이미 로그에 남겼다
            return
        self._saved = {row.id: row for row in rows}
        self._nextId = max(self._saved, default=0) + 1
        places = [row.position for row in rows if isinstance(row.position, (int, float))]
        self._order.reserveUntil(max(filter(math.isfinite, places), default=0.0))
        self._queue.extend(rows)
        if rows:
            logger.info("저장된 카드 %d장을 되살림", len(rows))
            QTimer.singleShot(0, self, self._insertSome)

    def isRestoring(self) -> bool:
        """아직 목록에 넣지 않은 카드가 있는지."""
        return bool(self._queue)

    def _insertSome(self) -> None:
        """`SLICE_SECONDS` 동안 카드를 넣고, 남았으면 다음 차례를 예약한다. 적어도 한 장은 넣는다."""
        until = time.perf_counter() + SLICE_SECONDS
        while self._queue:
            self._insert(self._queue.popleft())
            if time.perf_counter() >= until:
                break
        if self._queue:
            QTimer.singleShot(0, self, self._insertSome)
        else:
            self.restored.emit()

    def _insert(self, row: CardRow) -> None:
        """카드 한 장을 제 차례의 행에 넣는다. 값이 깨졌으면 건너뛰고 DB 행은 그대로 둔다."""
        try:
            item = item_of(row)
        except BROKEN_ROW as error:
            # 제목 · 주소는 적지 않는다
            logger.warning("저장된 카드를 건너뜀 — 번호 %s: %s", row.id, type(error).__name__)
            return
        self._inserting = True
        try:
            self._model.addItem(item, self._model.rowAt(item.position))
        finally:
            self._inserting = False

    # ---- 저장 ----

    def save(self, item: ContentItem) -> None:
        """카드의 저장 값이 바뀌었으면 쓴다. 목록에 없는 카드와 조회 중 자리표시는 쓰지 않는다."""
        if self._off or item.card_id not in self._live:
            return
        try:
            row = row_of(item)
        except BROKEN_ROW:
            logger.exception("카드를 저장 값으로 바꾸지 못함 — 번호 %s", item.card_id)
            return
        if row == self._pending.get(row.id, self._saved.get(row.id)):
            return
        self._pending[row.id] = row
        self._flush()

    def _onInserted(self, item: ContentItem) -> None:
        if self._off or (item.card_id is None and item.downloadState == ItemState.LOADING):
            return
        if item.card_id is None:
            item.card_id, self._nextId = self._nextId, self._nextId + 1
            item.added_at = card_store.now_text()
        self._live.add(item.card_id)
        if not self._inserting:
            self.save(item)

    def _onRemoved(self, item: ContentItem) -> None:
        if self._off or item.card_id not in self._live:
            return
        self._live.discard(item.card_id)
        self._pending[item.card_id] = None
        self._flush()

    def _onChanged(self, item: ContentItem) -> None:
        self.save(item)
        run = self._run
        ended = item.downloadState in (DownloadState.FINISHED, DownloadState.FAILED)
        if ended and run is not None and run[0] is item and run[2] == card_store.STOPPED:
            self._endHistory(item)  # 멈추는 사이에 이미 끝난 다운로드였다 (#823)

    def _onBulk(self, on: bool) -> None:
        if not on:
            self._flush()

    def _flush(self) -> None:
        """밀린 변경을 한 트랜잭션으로 쓴다. 여러 장 작업 중이면 끝날 때까지 모은다."""
        if self._off or self._resting or not self._pending or self._model.inBulk():
            return
        saved = {**self._saved, **self._pending}
        saved = {number: row for number, row in saved.items() if row is not None}
        try:
            count = card_store.write_cards(self._pending)
            if count is not None and count < len(saved):
                # DB가 손상돼 비켜 두고 새로 만들었다 — 나머지 카드도 새 DB에 쓴다
                logger.warning("카드 테이블이 비어 있어 카드 %d장을 다시 씀", len(saved))
                for number in card_store.rewrite_cards(saved.values()):
                    # 빼 두지 않으면 DB의 카드 수가 늘 모자라 저장할 때마다 전체를 다시 쓴다
                    del saved[number]
                    logger.warning("값이 깨진 카드를 새 DB에 옮기지 못함 — 번호 %s", number)
        except _WRITE_ERRORS:
            self._rest()
            return
        self._saved = saved
        self._pending.clear()
        self._off = not card_store.available()

    def _rest(self) -> None:
        """쓰지 못했다 — 로그를 남기고 `RETRY_MS` 뒤 다시 쓴다."""
        logger.exception("카드를 저장하지 못함 — 밀린 카드 %d장", len(self._pending))
        self._resting = True
        QTimer.singleShot(RETRY_MS, self, lambda: self._retry())
        self._tell()

    def _retry(self) -> None:
        self._resting = False
        self._flush()

    def _tell(self) -> None:
        if self._told:
            return
        self._told = True
        self.troubled.emit(
            self.tr("Could not save the card list. Cards may be missing the next time you start.")
        )

    # ---- 이력 ----

    def _onStarted(self, item: ContentItem) -> None:
        self.save(item)
        self._run = None
        if self._off or self._resting:
            return
        try:
            number = card_store.start_history(row_of(item))
        except (*_WRITE_ERRORS, *BROKEN_ROW):
            logger.exception("다운로드 이력을 적지 못함")
            return
        if number is not None:
            self._run = (item, number, "")

    def _onEnded(self, item: ContentItem, _finished: bool = False) -> None:
        self.save(item)
        run = self._run
        if run is None or run[0] is not item:
            return
        if run[2]:
            self._run = None  # 그 다운로드는 이미 끝났다 — 시작하지 못한 다음 다운로드의 실패다
        else:
            self._endHistory(item)

    def _endHistory(self, item: ContentItem) -> None:
        """이력에 끝난 시각과 결과를 적는다. 완료 · 실패가 아니면 사용자가 멈춘 것이다."""
        number = self._run[1]
        try:
            row = row_of(item)
            result = row.state
            if result not in (card_store.FINISHED, card_store.FAILED):
                result = card_store.STOPPED
            paths = item.section_paths if item.selections else ()
            card_store.end_history(number, result, row, paths[0] if paths else row.output_path)
        except (*_WRITE_ERRORS, *BROKEN_ROW):
            logger.exception("다운로드 이력을 적지 못함")
            return
        self._run = (item, number, result)
