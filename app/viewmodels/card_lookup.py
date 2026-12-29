"""되살린 카드의 영상 정보를 필요할 때 한 장씩 다시 조회한다 (#228).

앱을 다시 켜서 되살린 카드는 받기 주소를 모른다. 켤 때 모두 조회하면 요청이 한꺼번에 나가므로, 받을 차례가
된 카드와 편집 창을 열려는 카드만 조회한다. 조회하는 동안 카드는 「조회 중」 상태이고, 끝나면 저장해 둔
해상도를 새 목록에서 찾아 고른다.

고른 해상도가 새 목록에 없으면 다른 해상도로 바꿔 받지 않는다. 목록만 카드에 넣고 `needs_lookup`을 켠 채
둔다 — 받으려던 카드는 실패로 끝나고, 편집하려던 카드는 창이 열려 해상도를 다시 고를 수 있다.
"""

import logging
from collections.abc import Callable

from PySide6.QtCore import QObject, QThreadPool, Signal

from app.system.thread_handoff import start_job
from app.viewmodels.content_item import SECTION_CHECK_UNVERIFIED, ContentItem
from app.viewmodels.content_list_model import ContentListModel
from app.viewmodels.failure_text import RESOLUTION_GONE
from app.viewmodels.item_state import ItemState
from core.media.representations import SHOWN_FRAME_RATE_FROM, is_original, shown_frame_rate
from core.models.download_state import DownloadState

logger = logging.getLogger(__name__)

FETCH_FAILED = "Failed to fetch video information"  # 조회가 까닭 키를 남기지 않은 실패


def matching_rep(item: ContentItem, reps: list[list]) -> list | None:
    """카드가 저장해 둔 해상도와 같은 항목을 새 목록에서 찾는다. 없으면 None.

    해상도(짧은 변)와 표시 프레임률(50fps 이상일 때만 적는 값)이 같아야 한다. 프레임률은 양쪽 다 알 때만
    비교한다. 여럿이 남으면 스트림의 크기 · 원본 여부 · 대역폭이 가까운 것을 고른다.
    """
    same = [rep for rep in reps if str(rep[0]) == str(item.resolution)]
    if item.selected_frame_rate is not None:
        rate = item.selected_frame_rate
        saved = round(rate) if rate >= SHOWN_FRAME_RATE_FROM else None
        same = [
            rep
            for rep in same
            if getattr(rep, "frame_rate", None) is None or shown_frame_rate(rep) == saved
        ]
    if not same:
        return None
    return max(enumerate(same), key=lambda pair: (*_closeness(item, pair[1]), pair[0]))[1]


def _closeness(item: ContentItem, rep: list) -> tuple:
    """저장한 스트림과 가까운 정도 — 클수록 가깝다. 스트림을 모르는 목록이면 원본 여부만 본다."""
    old, new = item.stream, getattr(rep, "stream", None)
    tagged = is_original(rep) == bool(item.resolution_tag)
    if old is None or new is None:
        return (False, tagged, 0)
    distance = abs((old.bandwidth or 0) - (new.bandwidth or 0))
    return ((old.width, old.height) == (new.width, new.height), tagged, -distance)


class _LookupRelay(QObject):
    """조회 하나의 결과를 카드와 함께 메인 스레드로 넘긴다 — 바운드 메서드 연결을 지킨다(#124)."""

    def __init__(self, lookup: "CardLookup", item: ContentItem) -> None:
        super().__init__(lookup)
        self._lookup = lookup
        self._item = item

    def onFinished(self, result: tuple, content_type: str) -> None:
        self._lookup._onFinished(self._item, self, result, content_type)

    def onError(self, _message: str) -> None:
        self._lookup._onError(self._item, self)


class CardLookup(QObject):
    """되살린 카드의 재조회를 맡는다. 카드마다 한 번에 하나만 돈다.

    시그널:
        repsLoaded(카드): 해상도 목록이 들어왔다 — 목록 뷰가 카드 위젯에 넣는다
        failed(카드, 키): 조회하지 못했거나 고른 해상도가 없다. 카드 상태는 받는 쪽이 바꾼다
        settled: 조회 하나가 끝났다(성공 · 실패) — 이 조회를 기다리던 배치가 이어 간다
    """

    repsLoaded = Signal(object)
    failed = Signal(object, str)
    settled = Signal()

    def __init__(
        self,
        model: ContentListModel,
        pool: QThreadPool,
        make_job: Callable[[ContentItem], QObject],
        refit: Callable[[ContentItem], None],
        parent: QObject | None = None,
    ) -> None:
        """
        Args:
            make_job: 카드의 조회 작업(`FetchJob`)을 만드는 함수
            refit: 구간을 지금 해상도의 길이에 다시 맞추게 하는 함수
        """
        super().__init__(parent)
        self._model = model
        self._pool = pool
        self._makeJob = make_job
        self._refit = refit
        # 도는 조회 — 카드 → (작업, 중계, 끝난 뒤 할 일). 결과가 올 때까지 참조를 든다(#124)
        self._running: dict[ContentItem, tuple] = {}
        # 배치가 조회의 끝을 기다린다 — `ContentViewModel`이 켜고 끈다. 메인 창의 ■는
        # `stopBatch`로 끈다
        self.batchWaiting = False
        self._dropped: dict[QObject, QObject] = {}  # 그만둔 조회 — 중계 → 작업. 결과가 오면 놓는다

    def isRunning(self) -> bool:
        """끝나지 않은 조회가 있는지."""
        return bool(self._running)

    def request(self, item: ContentItem, then: Callable[[ContentItem], None] | None = None) -> None:
        """대기 카드의 영상 정보를 조회한다. 이미 조회 중이면 아무것도 하지 않는다.

        Args:
            then: 목록이 들어온 뒤 할 일(편집 창 열기). 고른 해상도가 없어도 부른다. None이면 받으려는
                조회다 — 고른 해상도가 없으면 실패로 끝난다
        """
        if item in self._running or item.downloadState != DownloadState.WAITING:
            return
        job = self._makeJob(item)
        relay = _LookupRelay(self, item)
        self._running[item] = (job, relay, then)
        job.finished.connect(relay.onFinished)
        job.error.connect(relay.onError)
        item.downloadState = ItemState.LOADING
        self._model.notifyChanged(item)
        start_job(self._pool, job)

    def cancel(self, item: ContentItem) -> None:
        """그 카드의 조회를 그만둔다 — 카드가 지워졌거나 배치를 멈췄다. 카드는 대기로 돌아가고 결과는 버린다."""
        entry = self._running.pop(item, None)
        if entry is None:
            return
        job, relay, _then = entry
        self._dropped[relay] = job
        item.downloadState = DownloadState.WAITING

    def stopBatch(self) -> None:
        """배치를 멈췄다 — 받으려던 카드의 조회를 그만두고 대기로 돌린다. 편집하려는 조회는 그대로 둔다."""
        self.batchWaiting = False
        for item in [item for item, (_, _, then) in self._running.items() if then is None]:
            self.cancel(item)
            self._model.notifyChanged(item)

    def _take(self, item: ContentItem, relay: QObject) -> tuple | None:
        """끝난 조회를 목록에서 뺀다. 그만둔 조회면 None."""
        relay.deleteLater()
        if self._dropped.pop(relay, None) is not None:
            return None
        entry = self._running.pop(item)
        item.downloadState = DownloadState.WAITING
        return entry

    def _onFinished(
        self, item: ContentItem, relay: QObject, result: tuple, content_type: str
    ) -> None:
        entry = self._take(item, relay)
        if entry is None:
            return
        _url, metadata, reps, _resolution, _base_url, _path, live_playback = result
        changed_type = item.content_type != content_type
        item.content_type = content_type
        item.liveRewindPlaybackJson = live_playback
        item.duration = metadata.get("duration") or item.duration
        item.unique_reps = reps
        item.select_rep(matching_rep(item, reps))  # 찾으면 `needs_lookup`이 꺼진다
        self.repsLoaded.emit(item)
        self._model.notifyChanged(item)
        then = entry[2]
        if item.needs_lookup:
            logger.info("재조회한 목록에 고른 해상도가 없음: %sp", item.resolution)
        elif item.selections and (changed_type or item.section_check == SECTION_CHECK_UNVERIFIED):
            self._refit(item)
        if then is not None:
            then(item)
        elif item.needs_lookup:
            self.failed.emit(item, RESOLUTION_GONE)
        self.settled.emit()

    def _onError(self, item: ContentItem, relay: QObject) -> None:
        entry = self._take(item, relay)
        if entry is None:
            return
        self.failed.emit(item, getattr(entry[0], "failure_key", None) or FETCH_FAILED)
        self.settled.emit()
