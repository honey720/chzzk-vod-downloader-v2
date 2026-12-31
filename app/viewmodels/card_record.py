"""카드(`ContentItem`)와 DB의 저장 값(`CardRow`)을 서로 바꾼다 (#228).

저장하지 않는 것: 해상도마다의 받기 주소 · 라이브 다시보기 재생 정보 · 해석한 색인 · 이어받기 기록 · 진행률.
되살린 카드는 받기 주소가 없으므로 `needs_lookup`이 켜져 있고, 받거나 편집할 때 영상 정보를 다시 조회한다.

영상 주소는 물음표 뒤를 빼고, 썸네일 · 채널 이미지 주소는 크기를 고르는 `type`만 남긴다 — 서명이나 토큰이
주소에 붙어 와도 DB에 남지 않는다.
"""

import json
import math
from datetime import date
from fractions import Fraction
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.section_input.basis import SectionBasis
from app.system import card_store
from app.system.card_store import CardRow
from app.viewmodels.content_item import (
    SECTION_CHECK_PENDING,
    SECTION_CHECK_UNVERIFIED,
    ContentItem,
)
from app.viewmodels.failure_text import failure_text
from app.viewmodels.item_state import ItemState
from app.viewmodels.name_template import name_fields
from core.chzzk.url_parser import extract_content_no
from core.models.content import StreamKey
from core.models.download_state import DownloadState
from core.models.plan import TimeRange

_IMAGE_QUERY = ("type",)  # 이미지 주소에 남기는 쿼리 — 크기 · 흐림을 고르는 값이다

# 카드 상태 → 저장하는 글. 다시 조회하는 중인 카드는 대기다
_STATE_TEXT = {
    DownloadState.WAITING: card_store.WAITING,
    ItemState.LOADING: card_store.WAITING,
    DownloadState.RUNNING: card_store.PAUSED,
    DownloadState.PAUSED: card_store.PAUSED,
    DownloadState.FINISHED: card_store.FINISHED,
    DownloadState.FAILED: card_store.FAILED,
}
# 저장한 글 → 되살린 상태. 받던 카드는 이어받기(#190)가 들어오기 전까지 대기로 돌아가 처음부터 받는다
_RESTORED_STATE = {
    card_store.WAITING: DownloadState.WAITING,
    card_store.PAUSED: DownloadState.WAITING,
    card_store.FINISHED: DownloadState.FINISHED,
    card_store.FAILED: DownloadState.FAILED,
}

# 저장한 값이 깨졌을 때 `item_of`가 내는 예외 — 부르는 쪽이 그 카드만 건너뛴다
BROKEN_ROW = (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, LookupError)


def without_query(url: str, keep: tuple[str, ...] = ()) -> str:
    """주소에서 쿼리와 조각을 뺀다 — `keep`에 적은 이름의 쿼리만 남긴다."""
    parts = urlsplit(url or "")
    kept = [(name, value) for name, value in parse_qsl(parts.query) if name in keep]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), ""))


def row_of(item: ContentItem) -> CardRow:
    """카드의 지금 값을 저장 값으로 바꾼다. 카드 번호와 자리(`card_id` · `position`)가 정해져 있어야 한다."""
    kind, video_no = extract_content_no(item.vod_url)
    state = _STATE_TEXT[item.downloadState]
    finished = state == card_store.FINISHED
    size_text = str(item.total_size or "")
    return CardRow(
        id=item.card_id,
        position=item.position,
        url=without_query(item.vod_url),
        kind=kind or "",
        video_no=video_no or "",
        content_type=str(item.content_type or ""),
        title=str(item.title or ""),
        channel=str(item.channel_name or ""),
        channel_image_url=without_query(item.channel_image_url, _IMAGE_QUERY),
        thumbnail_url=without_query(item.thumbnail_url, _IMAGE_QUERY),
        live_date=str(item.live_open_date or ""),
        duration=float(item.duration or 0),
        download_path=str(item.download_path or ""),
        name_template=item.name_template,
        added_date=item.name_fields.added_date,
        added_at=item.added_at,
        resolution=int(item.resolution) if item.resolution else None,
        resolution_tag=item.resolution_tag,
        frame_rate=item.selected_frame_rate,
        stream=_stream_text(item.stream),
        # 크기 조회가 끝나기 전의 「확인 중...」은 글이 화면 언어를 따르므로 저장하지 않는다
        size_text=size_text if size_text[:1].isdigit() else "",
        sections=_sections_text(item),
        file_name=item.file_name,
        state=state,
        failure_key=item.failure_key if state == card_store.FAILED else None,
        output_path=item.output_path or "",
        section_paths=json.dumps(list(item.section_paths), ensure_ascii=False),
        sections_done=item.sections_done,
        sections_failed=item.sections_failed,
        output_bytes=item.output_bytes if finished else None,
        download_time=item.download_time if finished else "",
    )


def item_of(row: CardRow) -> ContentItem:
    """저장 값에서 카드를 만든다. 네트워크를 쓰지 않는다.

    Raises:
        BROKEN_ROW: 칸의 값이 깨졌다. 어느 예외인지는 정해져 있지 않다
    """
    if row.state not in _RESTORED_STATE:
        raise ValueError("unknown state")
    if extract_content_no(row.url) != (row.kind, row.video_no):
        raise ValueError("url does not match its video number")
    texts = (row.title, row.channel, row.content_type, row.live_date, row.file_name)
    paths = (row.download_path, row.output_path)
    images = (row.channel_image_url, row.thumbnail_url)
    others = (row.name_template, row.added_at, row.resolution_tag, row.size_text, row.download_time)
    others += (row.added_date, row.failure_key or "")
    if not all(isinstance(text, str) for text in (*texts, *paths, *images, *others)):
        raise TypeError("a text column is not text")
    if not (math.isfinite(row.position) and math.isfinite(row.duration)):
        raise ValueError("a number is not finite")
    item = ContentItem(
        row.url,
        {
            "title": row.title,
            "channelName": row.channel,
            "channelImageUrl": row.channel_image_url,
            "thumbnailImageUrl": row.thumbnail_url,
            "createdDate": row.live_date,
            "duration": int(row.duration) if row.duration == int(row.duration) else row.duration,
        },
        [],
        None if row.resolution is None else int(row.resolution),
        "",
        row.download_path,
        row.content_type,
        None,
    )
    item.card_id = int(row.id)
    item.position = float(row.position)
    item.added_at = row.added_at
    item.needs_lookup = True
    item.stream = _stream_of(row.stream)
    if row.frame_rate is not None:
        if not 0 < row.frame_rate < math.inf:
            raise ValueError("frame rate is not a positive number")
        item.selected_frame_rate = float(row.frame_rate)
    item.resolution_tag = row.resolution_tag
    item.total_size = row.size_text
    item.name_template = row.name_template
    if row.added_date:  # 파일 이름을 아직 채우지 않은 카드는 빈 글이다
        item.name_fields = name_fields(item, date.fromisoformat(row.added_date))
    item.file_name = row.file_name
    _put_sections(item, row.sections)
    item.output_path = row.output_path
    item.section_paths = _section_paths_of(row.section_paths)
    item.downloadState = _RESTORED_STATE[row.state]
    if item.downloadState != DownloadState.WAITING:
        item.sections_done = int(row.sections_done)
        item.sections_failed = int(row.sections_failed)
        item.output_bytes = None if row.output_bytes is None else int(row.output_bytes)
        item.download_time = row.download_time
    if item.downloadState == DownloadState.FAILED:
        item.failure_key = row.failure_key
        item.stateMessage = failure_text(row.failure_key)
    return item


def _section_paths_of(text: str) -> tuple[str, ...]:
    """저장한 구간 파일 경로. 배열이 아니면 거른다 — 글을 그대로 돌면 글자마다 경로가 된다."""
    paths = json.loads(text)
    if not isinstance(paths, list):
        raise TypeError("section paths are not a list")
    return tuple(str(path) for path in paths)


def _stream_text(stream: StreamKey | None) -> str | None:
    if stream is None:
        return None
    return json.dumps(
        {
            "width": stream.width,
            "height": stream.height,
            "frame_rate": stream.frame_rate,
            "bandwidth": stream.bandwidth,
            "average_bandwidth": stream.average_bandwidth,
        }
    )


def _stream_of(text: str | None) -> StreamKey | None:
    """저장한 스트림. 숫자가 아닌 값은 여기서 거른다 — 두면 재조회한 목록과 비교할 때 예외가 난다."""
    if text is None:
        return None
    stream = StreamKey(**json.loads(text))
    optional = (stream.frame_rate, stream.bandwidth, stream.average_bandwidth)
    numbers = (stream.width, stream.height, *(value for value in optional if value is not None))
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in numbers):
        raise ValueError("a stream value is not a number")
    return stream


def _rate_text(rate: Fraction | None) -> str | None:
    return None if rate is None else str(Fraction(rate))


def _rate_of(text: str | None) -> Fraction | None:
    if text is None:
        return None
    rate = Fraction(text)
    if rate <= 0:
        raise ValueError("frame rate is not positive")
    return rate


def _pairs(ranges: tuple[TimeRange, ...]) -> list[list[float]]:
    return [[part.start, part.end] for part in ranges]


def _ranges(pairs: list[list[float]]) -> tuple[TimeRange, ...]:
    return tuple(TimeRange(start, end) for start, end in pairs)


def _sections_text(item: ContentItem) -> str | None:
    """구간 목록과 구간을 맞춘 기준 — 해상도를 바꾸면 이 기준에서 다시 맞춘다. 구간이 없으면 None."""
    if not item.selections:
        return None
    verified = None
    if item.section_verified is not None:
        ranges, basis = item.section_verified
        verified = [_pairs(ranges), _rate_text(basis.fps), basis.duration]
    return json.dumps(
        {
            "ranges": _pairs(item.selections),
            "fps": _rate_text(item.section_frame_rate),
            "verified": verified,
            "check": item.section_check,
            "refit_fps": _rate_text(item.section_refit_fps),
            "end_pulled": item.section_end_pulled,
            "end_extended": item.section_end_extended,
            "unfit": sorted(item.section_unfit),
            "bytes": item.section_bytes,
        }
    )


def _put_sections(item: ContentItem, text: str | None) -> None:
    """저장한 구간을 카드에 넣는다.

    길이를 확인하는 조회 중에 저장된 카드는 확인하지 못한 것으로 되살린다 — 조회 중으로 두면 조회를 끝낼 것이
    없어 다운로드 대상에서 계속 빠진다. 다시 조회할 때(`CardLookup`) 길이도 다시 확인한다.
    """
    if text is None:
        return
    saved = json.loads(text)
    item.selections = _ranges(saved["ranges"])
    item.section_frame_rate = _rate_of(saved["fps"])
    if saved["verified"] is not None:
        pairs, fps, duration = saved["verified"]
        item.section_verified = (
            _ranges(pairs),
            SectionBasis(fps=_rate_of(fps), duration=float(duration)),
        )
    pending = saved["check"] == SECTION_CHECK_PENDING
    item.section_check = SECTION_CHECK_UNVERIFIED if pending else str(saved["check"])
    item.section_refit_fps = _rate_of(saved["refit_fps"])
    item.section_end_pulled = bool(saved["end_pulled"])
    item.section_end_extended = bool(saved["end_extended"])
    item.section_unfit = frozenset(int(number) for number in saved["unfit"])
    item.section_bytes = None if saved["bytes"] is None else int(saved["bytes"])
