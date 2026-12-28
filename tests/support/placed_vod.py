"""실제 다시보기의 구조를 따른 합성 세그먼트와, 산출물의 샘플을 표에서 직접 읽는 도구 (#190).

조립기가 샘플마다 다른 바이트를 써 넣고 위치 · 시각을 기록한다. 테스트는 산출물의 moov가 가리키는
바이트 · 시각을 그 기록과 비교한다. 제품의 해석기(core.media)는 쓰지 않는다.
"""

import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import accumulate

from tests.support.fmp4_builder import (
    KEY,
    NON_KEY,
    Fragment,
    InitTrack,
    Run,
    Sample,
    Traf,
    init_segment,
    moof,
)
from tests.support.mp4_builder import box, full_box

VIDEO_ID, AUDIO_ID = 1, 2  # 트랙 번호
VIDEO_RATE = 15_360  # 영상 timescale — 60fps 한 프레임이 256틱
AUDIO_RATE = 48_000  # 오디오 timescale
FRAME = 256  # 영상 한 프레임(틱)
AAC = 1_024  # 오디오 한 샘플(틱)
CREATED = 3_900_000_000  # 초기화 세그먼트의 만든 시각 — 0이 아닌 값이면 된다
PLACE = 1_000  # 산출물에서 첫 세그먼트가 놓이는 위치 — 앞에는 다른 상자가 있다

_CONTAINERS = (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts")


@dataclass
class Samples:
    """moof 하나에 든 한 트랙의 샘플."""

    start: int  # 첫 샘플의 DTS(틱)
    durations: list[int]
    keys: set[int] = field(default_factory=set)  # 키프레임의 자리 — 영상에만 쓴다
    composition: list[int] | None = None  # 샘플별 (PTS − DTS). None이면 trun에 칸이 없다


@dataclass(frozen=True)
class Placed:
    """샘플 하나 — 기록과 읽은 결과가 같은 꼴이다."""

    dts: int
    pts: int
    duration: int
    key: bool
    data: bytes
    config: bytes  # 그 샘플에 걸린 샘플 엔트리


@dataclass
class Vod:
    """합성 다시보기 하나와 조립기의 기록."""

    inits: list[bytes] = field(default_factory=list)
    segments: list[tuple[int, bytes]] = field(default_factory=list)  # (초기화 번호, 세그먼트)
    wanted: dict[bytes, list[Placed]] = field(default_factory=lambda: {b"vide": [], b"soun": []})
    configs: list[dict[bytes, bytes]] = field(default_factory=list)  # 초기화마다 — 샘플 엔트리
    counter: int = 0

    def add_init(
        self,
        video_config: bytes = b"high",
        *,
        video_rate: int = VIDEO_RATE,
        audio: bool = True,
        video_edits: list[tuple[int, int]] | None = None,
        audio_edits: list[tuple[int, int]] | None = None,
    ) -> None:
        """초기화 세그먼트를 더한다. 뒤이어 더하는 세그먼트는 이것에 걸린다."""
        config = video_config.ljust(8, b"\0")
        tracks = [
            InitTrack(
                VIDEO_ID, b"vide", video_rate, config=config,
                edits=video_edits, minf_other=full_box(b"vmhd", bytes(8)),
            )
        ]  # fmt: skip
        entry = struct.pack(">I", 28 + 8) + b"mp4a" + bytes(28)
        if audio:
            tracks.append(
                InitTrack(
                    AUDIO_ID, b"soun", AUDIO_RATE, b"mp4a", config=bytes(28),
                    edits=audio_edits,
                    minf_other=full_box(b"smhd", bytes(4)),
                )
            )  # fmt: skip
        self.inits.append(init_segment(tracks, created=CREATED))
        video = struct.pack(">I", 8 + len(config)) + b"avc1" + config
        self.configs.append({b"vide": video, b"soun": entry})

    def add_segment(
        self, fragments: Sequence[tuple[Samples | None, Samples | None]], *, styp: bool = True
    ) -> None:
        """(영상, 오디오)마다 moof · mdat · emsg를 놓은 세그먼트를 더한다."""
        out = box(b"styp", b"msdh" + bytes(4)) if styp else b""
        for video, audio in fragments:
            out += self._fragment(video, audio) + full_box(b"emsg", b'{"serverTime":1}')
        self.segments.append((len(self.inits) - 1, out))

    def _fragment(self, video: Samples | None, audio: Samples | None) -> bytes:
        parts = [
            (VIDEO_ID, b"vide", video),
            (AUDIO_ID, b"soun", audio),
        ]
        payloads = {kind: self._record(kind, s) for _, kind, s in parts if s is not None}

        def fragment(offsets: dict[bytes, int]) -> bytes:
            trafs = [
                Traf(number, [_run(kind, s, payloads[kind], offsets[kind])], decode_time=s.start)
                for number, kind, s in parts
                if s is not None
            ]
            return moof(Fragment(trafs))

        at = len(fragment(dict.fromkeys(payloads, 0))) + 8  # mdat 머리 뒤
        offsets = {}
        for kind, rows in payloads.items():
            offsets[kind] = at
            at += sum(map(len, rows))
        return fragment(offsets) + box(b"mdat", b"".join(b"".join(r) for r in payloads.values()))

    def _record(self, kind: bytes, samples: Samples) -> list[bytes]:
        """샘플마다 다른 바이트를 만들고 기록에 더한다."""
        rows = []
        for n, dts in enumerate(accumulate(samples.durations[:-1], initial=samples.start)):
            self.counter += 1
            rows.append(struct.pack(">I", self.counter) * (2 + self.counter % 5))
            shift = samples.composition[n] if samples.composition else 0
            key = kind == b"soun" or n in samples.keys
            config = self.configs[-1][kind]
            self.wanted[kind].append(
                Placed(dts, dts + shift, samples.durations[n], key, rows[-1], config)
            )
        return rows

    def offsets(self) -> list[int]:
        """산출물 안에서 세그먼트마다의 시작 위치 — 사이에 칸 머리 48바이트를 둔다."""
        sizes = [len(data) + 48 for _, data in self.segments[:-1]]
        return list(accumulate(sizes, initial=PLACE))

    def output(self, moov: bytes) -> bytes:
        """세그먼트를 놓고 끝에 moov를 붙인 산출물."""
        out = bytearray(PLACE)
        for at, (_, data) in zip(self.offsets(), self.segments, strict=True):
            out += bytes(at - len(out)) + data
        return bytes(out) + moov


def _run(kind: bytes, samples: Samples, payload: list[bytes], offset: int) -> Run:
    rows = [
        Sample(
            duration=duration,
            size=len(payload[n]),
            flags=KEY if kind == b"soun" or n in samples.keys else NON_KEY,
            composition=samples.composition[n] if samples.composition else None,
        )
        for n, duration in enumerate(samples.durations)
    ]
    return Run(rows, version=1, data_offset=offset)


def seconds_of(second: int, *, keys: Sequence[int] = (0,), frames: int = 60) -> tuple[Samples, Samples]:  # fmt: skip
    """second초(시작은 3초)에 시작하는 1초 분량 — B프레임이 없는 영상과 그 시각의 오디오."""
    begin, end = (n * AUDIO_RATE // AAC for n in (second, second + 1))
    # 실제 자료처럼 오디오가 영상보다 1.3125ms(63틱) 늦게 시작한다
    audio = Samples(3 * AUDIO_RATE + 63 + begin * AAC, [AAC] * (end - begin))
    return Samples((3 + second) * VIDEO_RATE, [FRAME] * frames, set(keys)), audio


def usual_vod() -> Vod:
    """실제 다시보기의 구조 — 1초짜리 첫 세그먼트, moof 둘, moof 셋(하나는 키프레임 없음), emsg."""
    vod = Vod()
    vod.add_init()
    vod.add_segment([seconds_of(0)], styp=False)
    vod.add_segment([seconds_of(1), seconds_of(2)])
    # 키프레임이 10번째 프레임 뒤로 밀리고, 그다음 moof에는 키프레임이 없다
    vod.add_segment([seconds_of(3, keys=(10,)), seconds_of(4, keys=()), seconds_of(5)])
    vod.add_segment([seconds_of(6), seconds_of(7)])
    return vod


# ================================================================ 읽기


def boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """[start, end) 안의 상자를 (종류, 본문 시작, 끝)으로 낸다."""
    while start < end:
        size, kind = struct.unpack_from(">I4s", data, start)
        assert size >= 8
        assert start + size <= end
        yield kind, start + 8, start + size
        start += size


def leaves(data: bytes, start: int, end: int) -> dict[bytes, bytes]:
    """안쪽 상자까지 펼친 {종류: 본문}."""
    found: dict[bytes, bytes] = {}
    for kind, body, stop in boxes(data, start, end):
        if kind in _CONTAINERS:
            found |= leaves(data, body, stop)
        else:
            assert kind not in found
            found[kind] = data[body:stop]
    return found


def read_tracks(moov: bytes) -> tuple[bytes, dict[bytes, dict[bytes, bytes]]]:
    """moov의 (mvhd 본문, {트랙 종류: {상자 종류: 본문}})."""
    ((kind, start, end),) = boxes(moov, 0, len(moov))
    assert kind == b"moov"
    movie, tracks = b"", {}
    for kind, body, stop in boxes(moov, start, end):
        if kind == b"mvhd":
            movie = moov[body:stop]
        else:
            leaf = leaves(moov, body, stop)
            tracks[leaf[b"hdlr"][8:12]] = leaf
    return movie, tracks


def cells(body: bytes, columns: str) -> list[tuple[int, ...]]:
    """버전 · 항목 수 뒤의 표를 줄마다 읽는다. 항목 수가 표의 길이와 맞아야 한다."""
    rows = list(struct.iter_unpack(">" + columns, body[8:]))
    assert struct.unpack_from(">I", body, 4)[0] == len(rows)
    return rows


def read_samples(output: bytes, leaf: dict[bytes, bytes], first_dts: int = 0) -> list[Placed]:
    """표에서 트랙의 샘플을 모두 읽는다. DTS는 first_dts부터 센다."""
    durations = [value for count, value in cells(leaf[b"stts"], "II") for _ in range(count)]
    shifts = [value for count, value in cells(leaf[b"ctts"], "Ii") for _ in range(count)] if b"ctts" in leaf else [0] * len(durations)  # fmt: skip
    sizes = [size for (size,) in struct.iter_unpack(">I", leaf[b"stsz"][12:])]
    assert struct.unpack_from(">II", leaf[b"stsz"], 4) == (0, len(sizes))
    keys = {number for (number,) in cells(leaf[b"stss"], "I")} if b"stss" in leaf else None
    entries, at = [], 8
    while at < len(leaf[b"stsd"]):
        size = struct.unpack_from(">I", leaf[b"stsd"], at)[0]
        entries.append(leaf[b"stsd"][at : at + size])
        at += size
    assert struct.unpack_from(">I", leaf[b"stsd"], 4)[0] == len(entries)

    chunks = [position for (position,) in cells(leaf[b"co64"], "Q")]
    rows = cells(leaf[b"stsc"], "III")
    places, configs = [], []
    for (first, count, description), after in zip(
        rows, [row[0] for row in rows[1:]] + [len(chunks) + 1], strict=True
    ):
        for chunk in range(first, after):
            position = chunks[chunk - 1]
            for _ in range(count):
                places.append(position)
                configs.append(entries[description - 1])
                position += sizes[len(places) - 1]
    assert len(durations) == len(shifts) == len(sizes) == len(places)
    times = accumulate(durations[:-1], initial=first_dts)
    return [
        Placed(
            dts, dts + shifts[n], durations[n], keys is None or n + 1 in keys,
            output[places[n] : places[n] + sizes[n]], configs[n],
        )
        for n, dts in enumerate(times)
    ]  # fmt: skip
