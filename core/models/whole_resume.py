"""전체 받기의 이어받기 기록 — 만들기와, 이번 실행에 쓸 수 있는지의 확인 (#190).

파일 하나에 받는 방식(core/sources/single_file_downloader.py)이 쓴다. 받던 파일의 경로는 기록에 따로
싣지 않는다. 산출물의 경로(``identity.output_path``)에서 ``core.utils.paths.segment_file_path_for``로
정해진다. ``temp_dir``은 파일에 담지 못한 세그먼트를 두는 폴더다.

플레이리스트의 주소는 경로만으로도 싣지 않는다(``playlist_ref``는 None) — 다시보기의 주소는 경로에도
서명 값이 있을 수 있다. 해상도가 바뀐 것은 ``identity``의 해상도 · 변형으로 가린다.

``stored``는 앱이 받은 양을 아는 데 쓴다. 이어받는 엔진은 이 번호를 믿지 않고, 파일의 자리마다 적힌
crc32로 온전한 세그먼트를 다시 가려낸다.
"""

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from core.models.content import Content
from core.models.content_convert import stream_spec
from core.models.engine_wire import (
    RECORD_VERSION,
    PlaylistFingerprint,
    ResumeIdentity,
    ResumeRecord,
)
from core.utils.paths import temp_dir_for

WHOLE_SEGMENTS = "whole_segments"  # 이 모듈이 만들고 읽는 기록의 종류


def _identity(content: Content) -> ResumeIdentity:
    return ResumeIdentity(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        selections=(),
    )


def _fingerprint(durations: Sequence[float]) -> PlaylistFingerprint:
    return PlaylistFingerprint(segments=len(durations), duration=sum(durations))


def whole_record(
    content: Content, durations: Sequence[float], stored: Iterable[int]
) -> ResumeRecord:
    """지금까지 받은 것의 기록을 만든다.

    Args:
        content: 받고 있는 컨텐츠
        durations: 플레이리스트의 세그먼트마다의 길이(초)
        stored: 온전히 받은 세그먼트의 번호
    """
    return ResumeRecord(
        version=RECORD_VERSION,
        kind=WHOLE_SEGMENTS,
        identity=_identity(content),
        temp_dir=temp_dir_for(content.output_path),
        paths=(),
        done=(),
        done_sizes=(),
        stored=tuple(sorted(stored)),
        parts=(),
        source=None,
        moov_file=None,
        playlist_fingerprint=_fingerprint(durations),
        playlist_ref=None,
        frame_rate=None,
        written_at=datetime.now(UTC).isoformat(),
    )


def record_refusal(
    record: ResumeRecord, content: Content, durations: Sequence[float]
) -> str | None:
    """기록을 이번 실행에 쓸 수 없는 까닭. 쓸 수 있으면 None이다.

    까닭은 다운로드 로그에 그대로 적으므로 주소 · 제목 · 경로를 넣지 않는다.

    Args:
        content: 이번 실행의 컨텐츠
        durations: 다시 받은 플레이리스트의 세그먼트마다의 길이(초)
    """
    wanted, kept = _identity(content), record.identity
    if record.version != RECORD_VERSION:
        return "record version changed"
    if (kept.resolution, kept.stream) != (wanted.resolution, wanted.stream):
        return "resolution changed"
    if kept != wanted:
        return "record of another download"
    if record.playlist_fingerprint != _fingerprint(durations):
        return "playlist changed"
    return None
