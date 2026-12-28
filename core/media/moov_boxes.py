"""moov를 이루는 상자를 bytes로 쓴다 — 구간 파일과 전체 파일이 함께 쓰는 도우미 (#190).

읽는 쪽은 ``core.media.mp4``다. 여기에는 쓰는 쪽에서 어느 산출물이든 같은 것만 둔다 — 상자 머리,
길이 칸, 편집 목록, 샘플 표. 무엇을 담을지는 부르는 쪽이 정한다.

- 구간 파일: ``core.sections.mp4_writer``
- 세그먼트를 이은 전체 파일: ``core.media.moov_builder``

긴 영상은 샘플이 수백만 개다. 표를 도는 C 반복은 조각으로 잘라 돈다(``core.media.sample_column``).
"""

import array
import struct
import sys
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import compress, groupby, repeat
from operator import add, ne, or_
from typing import Protocol

from core.media.mp4 import MP4_INVALID, Mp4Error, _boxes, _leaf_boxes, _timescale
from core.media.sample_column import array_in_chunks, fill_in_chunks, in_chunks

# 지금 머리의 길이만 재는 중인지 — 그때는 긴 표의 내용을 만들지 않고 같은 길이의 0으로 둔다.
# 배치를 정할 때 옮기는 샘플만으로 쓴 머리의 길이가 필요한데, 긴 영상에서는 표의 내용을
# 채우는 데 배치 계산의 절반이 든다 (#309)
_measuring: ContextVar[bool] = ContextVar("_measuring", default=False)

_U32_LIMIT = 1 << 32


def _box(kind: bytes, payload: bytes) -> bytes:
    """머리(크기 · 종류)를 붙인 상자 하나."""
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def _minf_other(moov: bytes, start: int, end: int) -> bytes:
    """trak 안 minf의, stbl이 아닌 상자들을 머리째로 이어 돌려준다."""
    for box_type, body, body_end in _boxes(moov, start, end):
        if box_type == b"mdia":
            for inner_type, inner, inner_end in _boxes(moov, body, body_end):
                if inner_type == b"minf":
                    return b"".join(
                        _box(kind, moov[kind_body:kind_end])
                        for kind, kind_body, kind_end in _boxes(moov, inner, inner_end)
                        if kind != b"stbl"
                    )
    return b""


@dataclass(frozen=True)
class _SourceTrack:
    leaf: dict[bytes, tuple[int, int]]  # 트랙 안의 상자 — {종류: (본문 시작, 본문 끝)}
    minf_other: bytes


def _source_boxes(moov: bytes) -> tuple[int, bytes, _SourceTrack, _SourceTrack | None]:
    """moov에서 (무비 timescale, mvhd 본문, 영상 트랙, 오디오 트랙)을 찾는다. 종류마다 첫 트랙이다."""
    top = list(_boxes(moov, 0, len(moov)))
    if len(top) != 1 or top[0][0] != b"moov":
        raise Mp4Error(MP4_INVALID, "moov 상자가 아니다")
    _, moov_body, moov_end = top[0]
    mvhd = b""
    tracks: dict[bytes, _SourceTrack] = {}
    for box_type, body, body_end in _boxes(moov, moov_body, moov_end):
        if box_type == b"mvhd":
            mvhd = moov[body:body_end]
        elif box_type == b"trak":
            leaf = _leaf_boxes(moov, body, body_end)
            if b"hdlr" not in leaf or b"mdhd" not in leaf or b"tkhd" not in leaf:
                continue
            handler = moov[leaf[b"hdlr"][0] + 8 : leaf[b"hdlr"][0] + 12]
            if handler in (b"vide", b"soun") and handler not in tracks:
                tracks[handler] = _SourceTrack(leaf, _minf_other(moov, body, body_end))
    if not mvhd or b"vide" not in tracks:
        raise Mp4Error(MP4_INVALID, "mvhd나 영상 트랙이 없다")
    return _timescale(mvhd, 0), mvhd, tracks[b"vide"], tracks.get(b"soun")


def _with_duration(body: bytes, duration: int, at: int) -> bytes:
    """mvhd · mdhd(at=12) · tkhd(at=16) 본문의 길이 칸을 고친 본문을 돌려준다.

    at은 버전 0에서 길이 칸 앞의 칸(timescale 또는 예약)이 시작하는 자리다. 버전 0의 32비트
    칸에 담기지 않는 길이는 버전 1(64비트 시각 칸)로 바꿔 쓴다.
    """
    if body[0] == 1:
        patched = bytearray(body)
        struct.pack_into(">Q", patched, at + 12, duration)  # 시각 칸 둘이 8바이트씩이다
    elif duration < _U32_LIMIT:
        patched = bytearray(body)
        struct.pack_into(">I", patched, at + 4, duration)
    else:
        created, modified = struct.unpack_from(">II", body, 4)
        patched = bytearray(
            bytes([1]) + body[1:4] + struct.pack(">QQ", created, modified)
            + body[12 : at + 4] + struct.pack(">Q", duration) + body[at + 8 :]
        )  # fmt: skip
    return bytes(patched)


def _edit_list(movie_duration: int, media_time: int, empty: int = 0) -> bytes:
    """edts 상자 — 앞의 빈 편집(empty, 무비 틱)과 구간 하나."""
    rows = [(empty, -1)] if empty else []
    rows.append((movie_duration, media_time))
    if any(length >= _U32_LIMIT or time >= 1 << 31 for length, time in rows):
        payload = struct.pack(">BxxxI", 1, len(rows)) + b"".join(
            struct.pack(">QqI", length, time, 0x00010000) for length, time in rows
        )
    else:
        payload = struct.pack(">BxxxI", 0, len(rows)) + b"".join(
            struct.pack(">IiI", length, time, 0x00010000) for length, time in rows
        )
    return _box(b"edts", _box(b"elst", payload))


class _TrackHead(Protocol):
    """``_trak``이 원본에서 옮기는 상자의 본문."""

    @property
    def tkhd(self) -> bytes: ...
    @property
    def mdhd(self) -> bytes: ...
    @property
    def hdlr(self) -> bytes: ...
    @property
    def minf_other(self) -> bytes: ...  # minf 안의 stbl이 아닌 상자들 — 머리째로


def _trak(
    part: _TrackHead, stsd: bytes, tables: bytes, media_duration: int, movie_duration: int, edits: bytes
) -> bytes:  # fmt: skip
    """trak 상자 — part의 머리 상자에 길이를 적고 샘플 설명 · 샘플 표 · 편집 목록과 묶는다."""
    stbl = _box(b"stbl", _box(b"stsd", stsd) + tables)
    mdia = _box(
        b"mdia",
        _box(b"mdhd", _with_duration(part.mdhd, media_duration, 12))
        + _box(b"hdlr", part.hdlr)
        + _box(b"minf", part.minf_other + stbl),
    )
    tkhd = _box(b"tkhd", _with_duration(part.tkhd, movie_duration, 16))
    return _box(b"trak", tkhd + edits + mdia)


def _packed(typecode: str, values, count: int) -> bytes:
    """정수 count개를 빅엔디언으로 이어 쓴다. 길이만 재는 중이면 같은 길이의 0을 돌려준다."""
    if _measuring.get():
        return bytes(count * array.array(typecode).itemsize)
    table = array_in_chunks(typecode, values)
    if sys.byteorder == "little":
        table.byteswap()
    return table.tobytes()


class _Runs:
    """(개수, 값) 구간을 이어 붙인다 — 이어지는 같은 값은 한 구간으로 합친다."""

    def __init__(self) -> None:
        self.counts = array.array("Q")
        self.values = array.array("q")

    def extend(self, counts, values) -> None:
        if not len(counts):
            return
        if self.counts and self.values[-1] == values[0]:
            self.counts[-1] += counts[0]
            counts, values = counts[1:], values[1:]
        fill_in_chunks(self.counts, counts)
        fill_in_chunks(self.values, values)

    def extend_values(self, values: Sequence[int]) -> None:
        for value, group in groupby(values):
            self.extend([sum(1 for _ in group)], [value])

    def table(self, kind: bytes) -> bytes:
        """stts · ctts 상자. 음수가 있으면 버전 1(부호 있는 값)로 쓴다."""
        if _measuring.get():
            # 버전은 길이를 바꾸지 않는다
            return _box(
                kind, struct.pack(">BxxxI", 0, len(self.counts)) + bytes(8 * len(self.counts))
            )
        negative = bool(self.values) and min(map(min, in_chunks(self.values))) < 0
        cells = array.array("I", bytes(8 * len(self.counts)))
        cells[0::2] = array_in_chunks("I", self.counts)
        cells[1::2] = array_in_chunks(
            "I", (value & 0xFFFFFFFF for value in self.values) if negative else self.values
        )
        head = struct.pack(">BxxxI", 1 if negative else 0, len(self.counts))
        return _box(kind, head + _packed("I", cells, len(cells)))


def _chunk_tables(
    positions: Sequence[int],
    counts: Sequence[int],
    body_offset: int,
    descriptions: Sequence[int] | None = None,
) -> bytes:
    """stsc · co64 — 청크마다의 샘플 수 · 샘플 설명 번호와 위치.

    Args:
        positions: 청크마다의 위치 — body_offset부터 센 바이트
        counts: 청크마다의 샘플 수
        body_offset: positions의 기준이 되는 파일 안의 위치
        descriptions: 청크마다의 샘플 설명 번호(1부터). None이면 모두 첫 번째 것이다
    """
    # stsc는 샘플 수나 샘플 설명이 바뀌는 청크만 적는다(청크 번호는 1부터). 바뀌는 자리를 청크마다
    # 파이썬 코드를 돌지 않고 찾는다
    counts = array_in_chunks("I", counts)
    changes = array.array("I", [0] if counts else [])
    changed = map(ne, counts[1:], counts)
    if descriptions is not None:
        descriptions = array_in_chunks("I", descriptions)
        changed = map(or_, changed, map(ne, descriptions[1:], descriptions))
    fill_in_chunks(changes, compress(range(1, len(counts)), changed))
    cells = array.array("I", bytes(12 * len(changes)))
    cells[0::3] = array_in_chunks("I", map(add, changes, repeat(1)))
    cells[1::3] = array_in_chunks("I", map(counts.__getitem__, changes))
    if descriptions is None:
        cells[2::3] = array.array("I", [1]) * len(changes)
    else:
        cells[2::3] = array_in_chunks("I", map(descriptions.__getitem__, changes))
    stsc = struct.pack(">II", 0, len(changes)) + _packed("I", cells, len(cells))
    offsets = map(add, positions, repeat(body_offset))
    return _box(b"stsc", stsc) + _box(
        b"co64", struct.pack(">II", 0, len(positions)) + _packed("Q", offsets, len(positions))
    )
