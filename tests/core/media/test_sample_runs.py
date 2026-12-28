"""세그먼트 안의 샘플 위치 읽기(core/media/fmp4.py의 read_sample_runs) 단위 테스트 (#190).

입력은 tests/support/placed_vod.py의 합성 세그먼트다. 샘플마다 바이트가 달라, 위치가 1바이트만
어긋나도 기록과 다르다.
"""

import struct
from collections.abc import Callable
from itertools import accumulate

import pytest

from core.media.fmp4 import parse_init_segment, read_media_segment, read_sample_runs
from core.media.mp4 import MP4_INVALID, MP4_UNSUPPORTED, Mp4Error
from tests.support.fmp4_builder import (
    KEY,
    NON_KEY,
    Fragment,
    InitTrack,
    Run,
    Sample,
    Traf,
    init_segment,
    media_segment,
)
from tests.support.placed_vod import FRAME, Samples, Vod, usual_vod

_DEFAULT_BASE = b"\x02\x00\x00"  # tfhd 플래그 default-base-is-moof


def _reader(data: bytes) -> Callable[[int, int], bytes]:
    return lambda offset, size: data[offset : offset + size]


def test_runs_point_at_every_sample() -> None:
    """moof가 여럿이고 사이에 emsg가 있으면 묶음마다의 위치가 그 샘플의 바이트를 가리켜야 한다.

    세그먼트 4개 · moof 1 · 2 · 3 · 2개
    -> 위치에서 크기만큼 읽은 바이트가 조립기의 기록과 같다
    """
    vod = usual_vod()
    init = parse_init_segment(vod.inits[0])
    found: dict[str, list[bytes]] = {"vide": [], "soun": []}
    for _, data in vod.segments:
        for run in read_sample_runs(_reader(data), init):
            for at, size in zip(accumulate(run.sizes, initial=run.offset), run.sizes):
                found[run.handler].append(data[at : at + size])
    assert found["vide"] == [sample.data for sample in vod.wanted[b"vide"]]
    assert found["soun"] == [sample.data for sample in vod.wanted[b"soun"]]


def test_runs_have_the_same_values_as_the_segment_reader() -> None:
    """같은 세그먼트를 읽으면 시각 · 크기 · 키프레임이 read_media_segment와 같아야 한다."""
    vod = usual_vod()
    shuffled = [2 * FRAME, 0, 0, FRAME]
    vod.add_segment([(Samples(200_000, [FRAME] * 4, {0}, shuffled), None)])
    init = parse_init_segment(vod.inits[0])
    for _, data in vod.segments:
        wanted = read_media_segment(_reader(data), init)
        runs = read_sample_runs(_reader(data), init)
        for handler, samples in (("vide", wanted.video), ("soun", wanted.audio)):
            decode, shown, sizes, durations, sync = [], [], [], [], []
            for run in (run for run in runs if run.handler == handler):
                times = list(accumulate(run.durations[:-1], initial=run.start))
                sync += [len(decode) + number for number in run.sync_samples]
                decode += times
                shown += [dts + shift for dts, shift in zip(times, run.composition)]
                sizes += run.sizes
                durations += run.durations
            assert tuple(decode) == samples.decode_times
            assert tuple(shown) == samples.presentation_times
            assert tuple(sizes) == samples.sizes
            assert tuple(durations) == samples.durations
            assert tuple(sync) == samples.sync_samples


def _segment(runs: list[Run], **traf: int | None) -> bytes:
    return media_segment([Fragment([Traf(1, runs, **traf)], mdat_size=600)], styp=False)


def _video_init(trex: tuple[int, int, int] = (FRAME, 10, NON_KEY)):  # noqa: ANN202
    return parse_init_segment(init_segment([InitTrack(1, b"vide", 15_360, trex=trex)]))


def test_missing_cells_use_the_defaults() -> None:
    """trun에 샘플마다의 칸이 없으면 tfhd와 trex의 기본값을 쓰고, 첫 샘플의 플래그만 따로 읽어야 한다.

    trex 길이 256 · 크기 10, tfhd 크기 20, 첫 샘플만 키프레임
    -> 길이 256 셋 · 크기 20 셋 · 키프레임 [0]
    """
    run = Run([Sample()] * 3, first_sample_flags=KEY, data_offset=100)
    (found,) = read_sample_runs(_reader(_segment([run], default_size=20)), _video_init())
    assert list(found.durations) == [FRAME] * 3
    assert list(found.sizes) == [20] * 3
    assert list(found.composition) == [0] * 3
    assert found.sync_samples == (0,)


def test_run_without_an_offset_follows_the_run_before() -> None:
    """둘째 trun에 위치가 없으면 앞 trun의 샘플 바로 뒤와 그 시각에 이어져야 한다.

    첫 trun: 위치 100 · 크기 7 · 9 · 시작 5000
    -> 둘째 trun의 위치 116 · 시작 5000 + 2 × 256
    """
    runs = [
        Run([Sample(size=7), Sample(size=9)], data_offset=100),
        Run([Sample(size=5)]),
    ]
    first, second = read_sample_runs(_reader(_segment(runs, decode_time=5_000)), _video_init())
    assert (first.offset, first.start) == (100, 5_000)
    assert (second.offset, second.start) == (116, 5_000 + 2 * FRAME)


def test_base_data_offset_moves_the_origin() -> None:
    """tfhd에 base-data-offset이 있으면 moof가 아니라 그 위치에서 세야 한다.

    base-data-offset 40 · trun 위치 100 -> 140
    """
    data = _segment([Run([Sample(size=7)], data_offset=100)])
    at = data.index(b"tfhd")
    # 플래그를 base-data-offset으로 바꾸고 8바이트 칸을 넣는다. 감싸는 상자의 크기도 8씩 늘린다
    patched = bytearray(data[: at + 12] + struct.pack(">Q", 40) + data[at + 12 :])
    patched[at + 5 : at + 8] = b"\x00\x00\x01"
    for kind in (b"moof", b"traf", b"tfhd"):
        place = patched.index(kind) - 4
        struct.pack_into(">I", patched, place, struct.unpack_from(">I", patched, place)[0] + 8)
    (run,) = read_sample_runs(_reader(bytes(patched)), _video_init())
    assert run.offset == 140


def test_origin_in_the_traf_before_is_rejected() -> None:
    """둘째 traf에 위치의 기준이 없으면 위치를 추정하지 않고 거부해야 한다."""
    vod = usual_vod()
    data = bytearray(vod.segments[0][1])
    second = data.index(b"tfhd", data.index(b"tfhd") + 4)
    assert data[second + 5 : second + 8] == _DEFAULT_BASE
    data[second + 5 : second + 8] = bytes(3)
    with pytest.raises(Mp4Error) as caught:
        read_sample_runs(_reader(bytes(data)), parse_init_segment(vod.inits[0]))
    assert caught.value.message_key == MP4_UNSUPPORTED


def test_sample_count_beyond_the_box_is_rejected() -> None:
    """trun이 상자에 담기지 않는 샘플 수를 선언하면 거부해야 한다."""
    vod = Vod()
    vod.add_init()
    vod.add_segment([(Samples(0, [FRAME] * 3, {0}), None)])
    data = bytearray(vod.segments[0][1])
    struct.pack_into(">I", data, data.index(b"trun") + 8, 4)
    with pytest.raises(Mp4Error) as caught:
        read_sample_runs(_reader(bytes(data)), parse_init_segment(vod.inits[0]))
    assert caught.value.message_key == MP4_INVALID


def _with_cut_box(kind: bytes, body: int) -> bytes:
    """kind 상자의 본문을 body바이트로 자르고 감싸는 상자의 크기를 맞춘 세그먼트."""
    data = bytearray(_segment([Run([Sample(size=7)], data_offset=100)], default_size=20))
    at = data.index(kind) - 4
    cut = struct.unpack_from(">I", data, at)[0] - 8 - body
    del data[at + 8 + body : at + 8 + body + cut]
    for box in (b"moof", b"traf", kind):
        place = data.index(box) - 4
        struct.pack_into(">I", data, place, struct.unpack_from(">I", data, place)[0] - cut)
    return bytes(data)


@pytest.mark.parametrize(("kind", "body"), [(b"tfdt", 0), (b"tfdt", 8), (b"tfhd", 8), (b"trun", 8)])
def test_cut_box_is_not_read_into_the_next(kind: bytes, body: int) -> None:
    """tfdt · tfhd · trun의 칸이 잘려 있으면 다음 상자의 bytes를 값으로 읽지 않고 거부해야 한다.

    tfdt 버전 1은 본문 12바이트, tfhd는 기본 크기 칸까지 12바이트, trun은 위치 칸까지 12바이트가 필요
    """
    with pytest.raises(Mp4Error) as caught:
        read_sample_runs(_reader(_with_cut_box(kind, body)), _video_init())
    assert caught.value.message_key == MP4_INVALID


def test_missing_base_data_offset_is_rejected() -> None:
    """tfhd가 base-data-offset을 선언했는데 칸이 없으면 다음 상자를 위치로 읽지 않고 거부해야 한다."""
    data = bytearray(_segment([Run([Sample(size=7)], data_offset=100)]))
    at = data.index(b"tfhd")
    data[at + 5 : at + 8] = b"\x00\x00\x01"
    with pytest.raises(Mp4Error) as caught:
        read_sample_runs(_reader(bytes(data)), _video_init())
    assert caught.value.message_key == MP4_INVALID


def test_missing_start_time_is_rejected() -> None:
    """tfdt가 없으면 시작 시각을 추정하지 않고 거부해야 한다."""
    data = _segment([Run([Sample(size=7)], data_offset=100)], decode_time=None)
    with pytest.raises(Mp4Error) as caught:
        read_sample_runs(_reader(data), _video_init())
    assert caught.value.message_key == MP4_UNSUPPORTED
