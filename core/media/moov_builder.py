"""받은 fMP4 세그먼트를 옮기지 않고 일반 mp4로 만드는 moov를 쓴다 (#190).

세그먼트를 파일 하나에 놓아 두면, 샘플 바이트는 이미 제자리에 있다. moof에 흩어진 샘플의 위치 ·
크기 · 시각을 moov 하나로 모으고 세그먼트 전체를 mdat 상자 하나로 덮으면 조각나지 않은 mp4가 된다.
이 모듈은 그 moov의 bytes만 만든다 — 파일을 놓고 쓰는 일은 하지 않는다.

- **트랙의 머리**: 첫 초기화 세그먼트의 것을 옮긴다. 만든 시각 · 고친 시각은 0으로 쓴다 — 실제
  초기화 세그먼트에는 방송 시작 시각이 있다. 대체 그룹은 영상 0 · 오디오 1이다. 둘 다 ffmpeg로
  옮겨 담은 파일과 같은 값이다
- **코덱 설정**: 방송이 끊긴 자리마다 초기화 세그먼트가 새로 나온다. 설정이 다르면 샘플 설명을
  더하고, 청크마다 그 세그먼트의 설정을 가리킨다
- **시각**: 세그먼트에 적힌 값을 그대로 쓴다. 비어 있는 시간은 앞 샘플의 길이가 메운다. 앞
  세그먼트와 겹치면 ffmpeg처럼 DTS를 앞 샘플의 다음 틱으로 민다
- **시작 맞추기**: 가장 먼저 표시되는 트랙이 0초다. 늦게 시작하는 트랙은 그만큼을 빈 편집으로 둔다

청크는 파일 안에서 앞에서 뒤로 놓여야 한다. 순서가 섞이면 ffmpeg는 풀지만 Windows와 macOS의 OS
디코더가 프레임을 빠뜨리거나 소리를 풀지 못한다. 그래서 뒤로 가는 위치는 거부한다.
"""

import array
import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import accumulate, groupby, pairwise
from operator import add

from core.media.fmp4 import parse_init_segment
from core.media.fmp4_index import Fmp4Init, Fmp4Track, SampleRun
from core.media.moov_boxes import (
    _box,
    _chunk_tables,
    _edit_list,
    _packed,
    _Runs,
    _source_boxes,
    _trak,
    _with_duration,
)
from core.media.mp4 import MP4_INVALID, MP4_UNSUPPORTED, Mp4Error, _boxes
from core.media.sample_column import reading_tables

# 청크 하나에 담는 최대 샘플 수 — 60fps 영상과 48kHz AAC에서 1초 안팎이다. 세그먼트가 길어도
# 한 청크가 커지지 않게 한다
_CHUNK_SAMPLES = {"vide": 60, "soun": 47}

# 영상 timescale의 하한(초당 틱). 이보다 작으면 두 배씩 키운다 — ffmpeg의 mov muxer와 같은
# 규칙이라, 겹친 시각을 1틱씩 밀 때의 폭이 같다
_MIN_VIDEO_TIMESCALE = 10_000

_ALTERNATE_GROUP = {"vide": 0, "soun": 1}  # tkhd의 대체 그룹 — ffmpeg의 mov muxer가 쓰는 값


@dataclass(frozen=True)
class PlacedSegment:
    """산출물 안에 놓인 미디어 세그먼트 하나."""

    init: int  # 이 세그먼트에 걸린 초기화 세그먼트 — ``build_moov``의 inits 안의 번호
    offset: int  # 산출물 안에서 세그먼트가 시작하는 위치(바이트)
    runs: Sequence[SampleRun]  # 이 세그먼트의 ``read_sample_runs`` 결과


def build_moov(inits: Sequence[bytes], segments: Iterable[PlacedSegment]) -> bytes:
    """세그먼트들을 재생하는 moov 상자를 만든다. 세그먼트를 모두 받은 뒤에 부른다.

    segments는 한 번만 훑고, 앞의 것을 붙들지 않는다 — 읽으면서 넘기면 메모리에는 샘플 표만 남는다.

    Args:
        inits: 초기화 세그먼트들. 하나 이상이다
        segments: 재생 순서의 세그먼트. 산출물 안의 위치도 그 순서여야 한다

    Raises:
        Mp4Error: 표시되는 영상 샘플이 없거나, 위치가 뒤로 가거나, 상자가 손상된 경우(``MP4_INVALID``).
            초기화 세그먼트끼리 트랙 구성 · timescale · 편집 목록이 다르거나 샘플 설명이 하나가
            아니면 ``MP4_UNSUPPORTED``
    """
    if not inits:
        raise ValueError("초기화 세그먼트가 없다")
    try:
        with reading_tables():  # 이 스레드의 조각을 잘게 — 조작 중이면 조각 사이에서 쉰다
            return _build_moov(inits, segments)
    except (struct.error, IndexError, OverflowError) as e:
        raise Mp4Error(MP4_INVALID, str(e)) from e


# ================================================================ 내부


@dataclass(frozen=True)
class _Head:
    """산출물의 trak에 쓸 상자의 본문 — 길이 칸은 ``_trak``이 채운다."""

    tkhd: bytes
    mdhd: bytes
    hdlr: bytes
    minf_other: bytes


class _TrackTables:
    """트랙 하나의 샘플 표를 세그먼트 순서대로 모으는 그릇."""

    def __init__(self, track: Fmp4Track, scale: int) -> None:
        self.track = track
        self.scale = scale  # 세그먼트의 틱 하나가 산출물에서 몇 틱인지
        self.timescale = track.timescale * scale  # 산출물의 초당 틱 수
        self.sizes = array.array("I")
        self.deltas = _Runs()  # 샘플의 길이 — 마지막 샘플의 것은 last_duration에 있다
        self.composition = _Runs()
        self.sync = array.array("I")  # 키프레임인 샘플의 번호(1부터)
        self.chunk_positions = array.array("Q")
        self.chunk_counts = array.array("I")
        self.chunk_descriptions = array.array("I")  # 청크마다의 샘플 설명 번호(1부터)
        self.end = 0  # 지금까지 놓은 샘플 바이트가 끝나는 위치
        self.first = 0  # 첫 샘플의 DTS(틱)
        self.lead = 0  # 산출물의 PTS를 늦춘 틱 — ``finish``가 정한다
        self.last = 0  # 마지막 샘플의 DTS(틱)
        self.last_duration = 0
        self.hidden = track.media_time * scale  # 원본의 편집 목록이 가린 앞부분의 끝(틱)
        self.shown_from: int | None = None  # 처음 표시되는 시각(틱). 모두 가려졌으면 None
        self.last_shown = 0  # 마지막 샘플의 PTS(틱)
        self.shown_until = 0  # 가장 늦은 표시 끝(틱). 길이가 정해지지 않은 마지막 샘플은 뺀다

    def add(self, run: SampleRun, base: int, description: int) -> None:
        """이어진 샘플 묶음 하나를 더한다. base는 그 세그먼트가 산출물 안에서 시작하는 위치다."""
        run = _scaled(run, self.scale)
        before = len(self.sizes)
        if before:
            run = _after(run, self.last)
            self._settle_last(run.start - self.last)
        else:
            self.first = run.start
        self.deltas.extend(*_grouped(run.durations[:-1]))
        self.composition.extend(*_grouped(run.composition))
        self._stretch(run)
        self.sizes.extend(run.sizes)
        self.sync.extend([before + number + 1 for number in run.sync_samples])
        self._place(run.sizes, base + run.offset, description)

    def _settle_last(self, duration: int) -> None:
        """마지막 샘플의 길이를 정한다 — 다음 샘플이 오면 그 시작까지, 끝이면 원래 길이다."""
        self.deltas.extend([1], [duration])
        self._show([self.last_shown], [duration])

    def _show(self, times: Sequence[int], durations: Sequence[int]) -> None:
        """길이가 정해진 샘플의 PTS와 길이로 표시 범위를 늘린다. 편집 목록이 가린 샘플은 뺀다."""
        for at, duration in zip(times, durations):
            end = at + duration
            if end <= self.hidden:
                continue
            start = max(at, self.hidden)
            if self.shown_from is None or start < self.shown_from:
                self.shown_from = start
            self.shown_until = max(self.shown_until, end)

    def _stretch(self, run: SampleRun) -> None:
        """마지막 샘플을 run의 것으로 바꾸고, 그 앞까지 표시 범위를 늘린다."""
        times = list(accumulate(run.durations[:-1], initial=run.start))
        shown = list(map(add, times, run.composition))
        self._show(shown[:-1], run.durations)
        self.last, self.last_shown = times[-1], shown[-1]
        self.last_duration = run.durations[-1]

    def _place(self, sizes: Sequence[int], position: int, description: int) -> None:
        """이어진 샘플을 청크로 나눠 놓는다."""
        if position < self.end:
            raise Mp4Error(MP4_INVALID, f"샘플의 위치가 뒤로 간다: {self.end} → {position}")
        step = _CHUNK_SAMPLES[self.track.handler]
        for start in range(0, len(sizes), step):
            chunk = sizes[start : start + step]
            self.chunk_positions.append(position)
            self.chunk_counts.append(len(chunk))
            self.chunk_descriptions.append(description)
            position += sum(chunk)
        self.end = position

    def finish(self) -> None:
        """마지막 샘플의 길이를 정하고 시각을 마무리한다. 표를 모두 모은 뒤 한 번 부른다."""
        self._settle_last(self.last_duration)
        if self.shown_from is None:
            return
        # 첫 DTS보다 먼저 표시되는 샘플이 있으면 편집 목록의 시작이 음수가 된다(-1은 빈 편집이라는
        # 뜻이다). 트랙의 PTS를 모두 같은 만큼 늦추고 편집 목록도 그만큼 뒤에서 시작한다
        self.lead = max(0, self.first - self.shown_start)
        if self.lead:
            self.composition.values = array.array(
                "q", [value + self.lead for value in self.composition.values]
            )

    @property
    def edit_start(self) -> int:
        """편집 목록에 적을 시작(틱) — 산출물의 첫 DTS를 0으로 센 PTS다."""
        return self.shown_start + self.lead - self.first

    @property
    def duration(self) -> int:
        """첫 DTS부터 마지막 샘플의 끝까지(틱)."""
        return self.last + self.last_duration - self.first

    @property
    def shown_start(self) -> int:
        """실제로 표시되는 첫 시각(틱) — 표시되는 샘플이 있는 트랙에서만 부른다."""
        if self.shown_from is None:
            raise Mp4Error(MP4_INVALID, "표시되는 샘플이 없다")
        return self.shown_from

    @property
    def start_seconds(self) -> Fraction:
        """원본의 시간축에서 표시가 시작하는 시각(초)."""
        return self.track.empty_edit + Fraction(self.shown_start - self.hidden, self.timescale)

    def boxes(self) -> bytes:
        """stbl에서 샘플 설명 뒤에 놓이는 표들. ``finish`` 뒤에 부른다."""
        out = self.deltas.table(b"stts")
        if any(self.composition.values):
            out += self.composition.table(b"ctts")
        # stss가 없으면 모든 샘플이 키프레임이라는 뜻이다. 오디오는 늘 그렇게 둔다
        if self.track.handler == "vide" and len(self.sync) != len(self.sizes):
            count = len(self.sync)
            out += _box(b"stss", struct.pack(">II", 0, count) + _packed("I", self.sync, count))
        out += _chunk_tables(self.chunk_positions, self.chunk_counts, 0, self.chunk_descriptions)
        count = len(self.sizes)
        out += _box(b"stsz", struct.pack(">III", 0, 0, count) + _packed("I", self.sizes, count))
        if self.track.codec == "mp4a":
            out += _aac_roll(count)
        return out


def _aac_roll(count: int) -> bytes:
    """AAC 샘플은 바로 앞 샘플이 있어야 풀린다는 표시(sgpd · sbgp) — ffmpeg의 mov muxer가 쓰는 값이다.

    없으면 macOS의 CoreAudio가 앞의 2,112샘플(44ms)을 인코더 지연으로 보고 버린다.
    """
    return _box(b"sgpd", struct.pack(">I4sIIh", 1 << 24, b"roll", 2, 1, -1)) + _box(
        b"sbgp", struct.pack(">I4sIII", 0, b"roll", 1, count, 1)
    )


def _grouped(values: Sequence[int]) -> tuple[list[int], list[int]]:
    """이어지는 같은 값을 묶은 (개수들, 값들)."""
    if not len(values):
        return [], []
    if min(values) == max(values):  # 대부분의 묶음 — 샘플마다 돌지 않는다
        return [len(values)], [values[0]]
    groups = [(sum(1 for _ in group), value) for value, group in groupby(values)]
    return [count for count, _ in groups], [value for _, value in groups]


def _scaled(run: SampleRun, scale: int) -> SampleRun:
    """시각을 scale배 촘촘한 틱으로 바꾼다."""
    if scale == 1:
        return run
    return replace(
        run,
        start=run.start * scale,
        durations=array.array("I", [value * scale for value in run.durations]),
        composition=array.array("i", [value * scale for value in run.composition]),
    )


def _after(run: SampleRun, last: int) -> SampleRun:
    """앞 샘플의 DTS(last)와 겹치는 묶음을 그 뒤로 민다. 겹치지 않으면 그대로다.

    ffmpeg의 muxer와 같은 규칙이다 — DTS는 적어도 바로 앞의 다음 틱이고, 밀린 샘플의 PTS는
    원래 값을 지키되 DTS보다 앞서지 않는다. 밀리지 않은 샘플은 PTS도 그대로다.
    """
    if run.start > last:
        return run
    times, composition = [], array.array("i")
    source = accumulate(run.durations[:-1], initial=run.start)
    for dts, shift in zip(source, run.composition):
        last = max(dts, last + 1)
        times.append(last)
        composition.append(shift if last == dts else max(dts + shift, last) - last)
    durations = array.array("I", [after - before for before, after in pairwise(times)])
    durations.append(run.durations[-1])
    return replace(run, start=times[0], durations=durations, composition=composition)


def _tracks(init: Fmp4Init) -> dict[str, Fmp4Track]:
    return {track.handler: track for track in (init.video, init.audio) if track is not None}


def _time_base(init: Fmp4Init) -> dict[str, tuple[int, Fraction, int]]:
    """트랙마다의 시각 기준 — 초기화 세그먼트끼리 같아야 하는 값."""
    return {
        kind: (track.timescale, track.empty_edit, track.media_time)
        for kind, track in _tracks(init).items()
    }


def _moov_of(init: bytes) -> bytes:
    """초기화 세그먼트에서 moov 상자를 머리째로 꺼낸다."""
    for kind, body, end in _boxes(init, 0, len(init)):
        if kind == b"moov":
            return _box(b"moov", init[body:end])
    raise Mp4Error(MP4_INVALID, "초기화 세그먼트에 moov가 없다")


class _Descriptions:
    """초기화 세그먼트들의 샘플 설명을 트랙마다 겹치지 않게 모은다."""

    def __init__(self, inits: Sequence[bytes]) -> None:
        self.entries: dict[str, list[bytes]] = {"vide": [], "soun": []}
        self.numbers: list[dict[str, int]] = []  # 초기화 세그먼트마다 — 트랙의 샘플 설명 번호
        for init in inits:
            moov = _moov_of(init)
            _timescale, _mvhd, video, audio = _source_boxes(moov)
            numbers = {}
            for kind, source in (("vide", video), ("soun", audio)):
                if source is not None and b"stsd" in source.leaf:
                    numbers[kind] = self._number(kind, moov[slice(*source.leaf[b"stsd"])])
            self.numbers.append(numbers)

    def _number(self, kind: str, stsd: bytes) -> int:
        if struct.unpack_from(">I", stsd, 4)[0] != 1:
            raise Mp4Error(MP4_UNSUPPORTED, "초기화 세그먼트의 샘플 설명이 하나가 아니다")
        entries, entry = self.entries[kind], stsd[8:]
        if entry not in entries:
            entries.append(entry)
        return entries.index(entry) + 1

    def stsd(self, kind: str) -> bytes:
        """모은 샘플 설명을 담은 stsd 상자의 본문."""
        entries = self.entries[kind]
        return struct.pack(">II", 0, len(entries)) + b"".join(entries)


def _undated(body: bytes) -> bytes:
    """mvhd · tkhd · mdhd 본문의 만든 시각 · 고친 시각을 0으로 쓴다."""
    times = 16 if body[0] == 1 else 8  # 버전 1은 시각 칸 둘이 8바이트씩이다
    return body[:4] + bytes(times) + body[4 + times :]


def _with_timescale(body: bytes, timescale: int) -> bytes:
    """mvhd · mdhd 본문의 timescale 칸을 고친다."""
    patched = bytearray(body)
    struct.pack_into(">I", patched, 20 if body[0] == 1 else 12, timescale)
    return bytes(patched)


def _with_group(body: bytes, group: int) -> bytes:
    """tkhd 본문의 대체 그룹 칸을 고친다."""
    patched = bytearray(body)
    struct.pack_into(">H", patched, 46 if body[0] == 1 else 34, group)
    return bytes(patched)


def _heads(moov: bytes, tables: dict[str, _TrackTables]) -> tuple[bytes, dict[str, _Head]]:
    """(mvhd 본문, 트랙마다의 머리) — 원본의 상자에서 시각 · timescale · 대체 그룹만 고친다."""
    _timescale, mvhd, video, audio = _source_boxes(moov)
    heads = {}
    for kind, source in (("vide", video), ("soun", audio)):
        if source is None or kind not in tables:
            continue
        tkhd, mdhd, hdlr = (moov[slice(*source.leaf[name])] for name in (b"tkhd", b"mdhd", b"hdlr"))
        heads[kind] = _Head(
            tkhd=_with_group(_undated(tkhd), _ALTERNATE_GROUP[kind]),
            mdhd=_with_timescale(_undated(mdhd), tables[kind].timescale),
            hdlr=hdlr,
            minf_other=source.minf_other,
        )
    return _undated(mvhd), heads


def _video_scale(timescale: int) -> int:
    scale = 1
    while timescale * scale < _MIN_VIDEO_TIMESCALE:
        scale *= 2
    return scale


def _build_moov(inits: Sequence[bytes], segments: Iterable[PlacedSegment]) -> bytes:
    parsed = [parse_init_segment(init) for init in inits]
    if any(_time_base(other) != _time_base(parsed[0]) for other in parsed[1:]):
        raise Mp4Error(
            MP4_UNSUPPORTED, "초기화 세그먼트끼리 트랙 구성이나 timescale · 편집 목록이 다르다"
        )
    descriptions = _Descriptions(inits)
    collected = {
        kind: _TrackTables(track, _video_scale(track.timescale) if kind == "vide" else 1)
        for kind, track in _tracks(parsed[0]).items()
    }
    for segment in segments:
        numbers = descriptions.numbers[segment.init]
        for run in segment.runs:
            collected[run.handler].add(run, segment.offset, numbers[run.handler])
    for made in collected.values():
        if made.sizes:
            made.finish()
    # 샘플이 없거나 모두 편집 목록에 가려진 트랙은 뺀다
    tables = {kind: made for kind, made in collected.items() if made.shown_from is not None}
    if "vide" not in tables:
        raise Mp4Error(MP4_INVALID, "표시되는 영상 샘플이 없다")

    mvhd, heads = _heads(_moov_of(inits[0]), tables)
    movie_timescale = max(made.timescale for made in tables.values())
    origin = min(made.start_seconds for made in tables.values())
    traks, movie_duration = b"", 0
    for kind, made in tables.items():
        empty = round((made.start_seconds - origin) * movie_timescale)
        shown = Fraction(made.shown_until - made.shown_start, made.timescale)
        length = round(shown * movie_timescale)
        movie_duration = max(movie_duration, empty + length)
        edits = _edit_list(length, made.edit_start, empty)
        traks += _trak(
            heads[kind], descriptions.stsd(kind), made.boxes(), made.duration, empty + length, edits
        )
    mvhd = _with_duration(_with_timescale(mvhd, movie_timescale), movie_duration, 12)
    return _box(b"moov", _box(b"mvhd", mvhd) + traks)
