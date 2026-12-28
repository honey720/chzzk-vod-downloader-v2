"""세그먼트용 moov 만들기(core/media/moov_builder.py) 단위 테스트 (#190).

합성 세그먼트(tests/support/placed_vod.py)를 산출물 하나에 놓고, moov의 표가 가리키는 샘플의
바이트 · 시각 · 키프레임 · 샘플 설명을 조립기의 기록과 비교한다.
"""

import struct
from dataclasses import replace
from fractions import Fraction

import pytest

from core.media.fmp4 import parse_init_segment, read_sample_runs
from core.media.moov_builder import PlacedSegment, build_moov
from core.media.mp4 import MP4_INVALID, MP4_UNSUPPORTED, Mp4Error, read_mp4_index
from tests.support.placed_vod import (
    AAC,
    AUDIO_RATE,
    CREATED,
    FRAME,
    VIDEO_RATE,
    Placed,
    Samples,
    Vod,
    cells,
    read_samples,
    read_tracks,
    seconds_of,
    usual_vod,
)


def _placed(vod: Vod) -> list[PlacedSegment]:
    inits = [parse_init_segment(init) for init in vod.inits]
    return [
        PlacedSegment(
            number, at, read_sample_runs(lambda a, n, data=data: data[a : a + n], inits[number])
        )
        for at, (number, data) in zip(vod.offsets(), vod.segments, strict=True)
    ]


def _build(vod: Vod) -> tuple[bytes, dict[bytes, dict[bytes, bytes]]]:
    """(산출물, 트랙마다의 상자)."""
    moov = build_moov(vod.inits, _placed(vod))
    return vod.output(moov), read_tracks(moov)[1]


def _assert_samples(vod: Vod) -> dict[bytes, dict[bytes, bytes]]:
    """산출물의 샘플이 기록과 모두 같은지 단언하고 트랙마다의 상자를 돌려준다."""
    output, tracks = _build(vod)
    for kind, wanted in vod.wanted.items():
        if wanted:
            assert read_samples(output, tracks[kind], wanted[0].dts) == _stretched(wanted)
        else:
            assert kind not in tracks
    return tracks


def _stretched(wanted: list[Placed]) -> list[Placed]:
    """비어 있는 시간을 앞 샘플의 길이로 옮긴 기록 — mp4의 표는 시각을 길이의 합으로 적는다."""
    return [
        replace(now, duration=after.dts - now.dts) for now, after in zip(wanted, wanted[1:])
    ] + wanted[-1:]


def _shown(tracks: dict[bytes, dict[bytes, bytes]], kind: bytes) -> list[tuple[int, int]]:
    """편집 목록의 (길이, media_time)."""
    return [(length, time) for length, time, _rate in cells(tracks[kind][b"elst"], "IiI")]


def test_usual_vod_keeps_every_sample() -> None:
    """실제 다시보기의 구조면 모든 샘플의 바이트 · 시각 · 키프레임이 원본과 같아야 한다.

    첫 세그먼트 1초 · moof 1 ~ 3개 · emsg · 키프레임 없는 moof · B프레임 없음
    -> 영상 480 · 오디오 375샘플이 기록과 같고 ctts가 없다
    """
    vod = usual_vod()
    tracks = _assert_samples(vod)
    assert len(vod.wanted[b"vide"]) == 480
    assert len(vod.wanted[b"soun"]) == 375
    assert b"ctts" not in tracks[b"vide"]
    assert b"stss" in tracks[b"vide"]
    assert b"stss" not in tracks[b"soun"]


def test_b_frames_keep_their_presentation_times() -> None:
    """B프레임이 있으면 샘플마다의 PTS가 원본과 같고, 첫 표시 프레임이 0초여야 한다.

    디코드 순서 I P B B, PTS − DTS = 1 · 3 · 0 · 0프레임(첫 PTS는 DTS보다 1프레임 뒤)
    -> 편집 목록의 media_time 256틱
    """
    vod = Vod()
    vod.add_init()
    for second in range(2):
        _, audio = seconds_of(second)
        shifts = [FRAME, 3 * FRAME, 0, 0] * 15
        video = Samples((3 + second) * VIDEO_RATE, [FRAME] * 60, {0}, shifts)
        vod.add_segment([(video, audio)])
    tracks = _assert_samples(vod)
    assert _shown(tracks, b"vide")[-1][1] == FRAME


def _broken_vod(second_config: bytes) -> Vod:
    """2초 뒤에 방송이 끊기고, 초기화 세그먼트가 새로 나오며 영상 29ms · 소리 77ms가 빈 다시보기."""
    vod = Vod()
    vod.add_init(b"high")
    vod.add_segment([seconds_of(0)], styp=False)
    vod.add_segment([seconds_of(1)])
    vod.add_init(second_config)
    for second in (2, 3):
        video, audio = seconds_of(second)
        video.start += 29 * VIDEO_RATE // 1000
        audio.start += 77 * AUDIO_RATE // 1000
        vod.add_segment([(video, audio)])
    return vod


def test_break_keeps_the_empty_time() -> None:
    """초기화 세그먼트가 새로 나오고 시각이 비면 그 뒤의 샘플도 원본의 시각에 있어야 한다."""
    tracks = _assert_samples(_broken_vod(b"high"))
    # 설정이 같으면 샘플 설명을 더하지 않는다
    assert struct.unpack_from(">I", tracks[b"vide"][b"stsd"], 4)[0] == 1


def test_break_with_a_new_config_links_each_segment_to_its_own() -> None:
    """끊긴 자리에서 코덱 설정이 바뀌면 샘플마다 그 세그먼트의 설정이 걸려야 한다.

    영상 설정 high → main, 오디오 설정은 같음
    -> 영상의 샘플 설명 2개, 오디오 1개. 샘플마다의 설정은 기록과 같다
    """
    tracks = _assert_samples(_broken_vod(b"main"))
    assert struct.unpack_from(">I", tracks[b"vide"][b"stsd"], 4)[0] == 2
    assert struct.unpack_from(">I", tracks[b"soun"][b"stsd"], 4)[0] == 1


def test_overlapping_time_is_pushed_after_the_last_sample() -> None:
    """앞 세그먼트와 시각이 겹치면 겹친 샘플의 DTS가 바로 앞의 다음 틱이어야 한다.

    앞 세그먼트의 DTS 0 · 256 · 512, 뒤 세그먼트의 DTS 256 · 512 · 768
    -> 0 · 256 · 512 · 513 · 514 · 768. PTS는 DTS와 같다
    """
    vod = Vod()
    vod.add_init(audio=False)
    vod.add_segment([(Samples(0, [FRAME] * 3, {0}), None)])
    vod.add_segment([(Samples(FRAME, [FRAME] * 3, {0}), None)])
    output, tracks = _build(vod)
    found = read_samples(output, tracks[b"vide"])
    assert [sample.dts for sample in found] == [0, 256, 512, 513, 514, 768]
    assert [sample.pts for sample in found] == [0, 256, 512, 513, 514, 768]


def test_dates_are_cleared_and_audio_has_its_own_group() -> None:
    """초기화 세그먼트에 만든 시각이 있어도 산출물에는 0이고, 대체 그룹은 영상 0 · 오디오 1이어야 한다."""
    vod = usual_vod()
    assert struct.pack(">I", CREATED) in vod.inits[0]
    moov = build_moov(vod.inits, _placed(vod))
    movie, tracks = read_tracks(moov)
    bodies = [movie] + [leaf[name] for leaf in tracks.values() for name in (b"tkhd", b"mdhd")]
    assert [body[4:12] for body in bodies] == [bytes(8)] * 5
    groups = {kind: struct.unpack_from(">H", leaf[b"tkhd"], 34)[0] for kind, leaf in tracks.items()}
    assert groups == {b"vide": 0, b"soun": 1}


def test_late_audio_starts_after_an_empty_edit() -> None:
    """오디오가 영상보다 늦게 시작하면 그만큼의 빈 편집이 오디오 앞에 있어야 한다.

    오디오가 63틱(1.3125ms) 늦음, 무비 timescale 48000 -> 오디오의 빈 편집 63
    """
    _, tracks = _build(usual_vod())
    assert _shown(tracks, b"soun")[0] == (63, -1)
    assert _shown(tracks, b"vide") == [(8 * AUDIO_RATE, 0)]


def test_durations_cover_the_whole_vod() -> None:
    """길이 칸은 샘플 길이의 합 · 표시 길이와 같아야 한다.

    영상 8초, 오디오 375샘플 = 8초(63틱 늦게 시작)
    -> mvhd 8 × 48000 + 63 · 영상 tkhd 8 × 48000 · mdhd 8 × 15360 · 375 × 1024
    """
    vod = usual_vod()
    movie, tracks = read_tracks(build_moov(vod.inits, _placed(vod)))
    assert struct.unpack_from(">II", movie, 12) == (AUDIO_RATE, 8 * AUDIO_RATE + 63)
    assert struct.unpack_from(">I", tracks[b"vide"][b"tkhd"], 20)[0] == 8 * AUDIO_RATE
    assert struct.unpack_from(">II", tracks[b"vide"][b"mdhd"], 12) == (VIDEO_RATE, 8 * VIDEO_RATE)
    assert struct.unpack_from(">II", tracks[b"soun"][b"mdhd"], 12) == (AUDIO_RATE, 375 * AAC)


def test_coarse_video_timescale_is_doubled() -> None:
    """영상 timescale이 10000보다 작으면 두 배씩 키우고 시각도 같은 배로 적어야 한다.

    timescale 6000 · 프레임 100틱 · PTS − DTS 100틱 -> 12000 · 200틱 · 200틱
    """
    vod = Vod()
    vod.add_init(audio=False, video_rate=6_000)
    vod.add_segment([(Samples(600, [100] * 5, {0}, [100] * 5), None)])
    _, tracks = _build(vod)
    assert struct.unpack_from(">I", tracks[b"vide"][b"mdhd"], 12)[0] == 12_000
    assert cells(tracks[b"vide"][b"stts"], "II") == [(5, 200)]
    assert cells(tracks[b"vide"][b"ctts"], "Ii") == [(5, 200)]


def test_hidden_start_of_the_source_stays_hidden() -> None:
    """원본의 편집 목록이 앞부분을 가리면 산출물의 편집 목록도 그만큼을 가려야 한다.

    편집 목록의 media_time 512 · 첫 DTS 0 -> 산출물의 media_time 512 · 길이는 512틱 짧음
    """
    vod = Vod()
    vod.add_init(audio=False, video_edits=[(0, 2 * FRAME)])
    vod.add_segment([(Samples(0, [FRAME] * 10, {0}), None)])
    _, tracks = _build(vod)
    assert _shown(tracks, b"vide") == [(8 * FRAME, 2 * FRAME)]


def test_frame_shown_before_the_first_decode_time_is_kept() -> None:
    """첫 DTS보다 먼저 표시되는 프레임이 있으면 PTS를 모두 늦춰 편집 목록이 0에서 시작해야 한다.

    DTS 15360부터 · PTS − DTS = −1 · 0 · 0 -> media_time 0 · PTS − DTS = 0 · 1 · 1
    """
    vod = Vod()
    vod.add_init(audio=False)
    vod.add_segment([(Samples(VIDEO_RATE, [FRAME] * 3, {0}, [-1, 0, 0]), None)])
    _, tracks = _build(vod)
    assert _shown(tracks, b"vide") == [(3 * FRAME + 1, 0)]
    assert cells(tracks[b"vide"][b"ctts"], "Ii") == [(1, 0), (2, 1)]


def test_shortened_last_sample_shortens_the_shown_length() -> None:
    """다음 세그먼트가 앞 샘플의 끝보다 먼저 시작하면 표시 길이도 줄어든 길이로 적어야 한다.

    앞 샘플 0부터 15360틱, 다음 샘플 256부터 256틱 -> 표시 길이 · mdhd 모두 512
    """
    vod = Vod()
    vod.add_init(audio=False)
    vod.add_segment([(Samples(0, [VIDEO_RATE], {0}), None)])
    vod.add_segment([(Samples(FRAME, [FRAME], {0}), None)])
    _, tracks = _build(vod)
    assert _shown(tracks, b"vide") == [(2 * FRAME, 0)]
    assert struct.unpack_from(">I", tracks[b"vide"][b"mdhd"], 16)[0] == 2 * FRAME


def test_start_is_the_first_frame_after_the_hidden_part() -> None:
    """편집 목록이 가린 끝과 다음 프레임 사이가 비면 그 프레임이 0초여야 한다.

    PTS 0 · 512 · 768 · 길이 256 · media_time 384 -> 산출물의 media_time 512 · 길이 512
    """
    vod = Vod()
    vod.add_init(audio=False, video_edits=[(0, 384)])
    vod.add_segment([(Samples(0, [FRAME] * 3, {0}, [0, FRAME, FRAME]), None)])
    _, tracks = _build(vod)
    assert _shown(tracks, b"vide") == [(2 * FRAME, 2 * FRAME)]


def test_sample_that_was_not_pushed_keeps_its_presentation_time() -> None:
    """겹친 묶음에서도 DTS가 밀리지 않은 샘플은 PTS가 원본과 같아야 한다.

    앞의 마지막 DTS 512, 뒤의 DTS 256 · 512 · 768 · 1024 · PTS − DTS = 0 · 0 · −128 · 0
    -> 뒤의 PTS 513 · 514 · 640 · 1024
    """
    vod = Vod()
    vod.add_init(audio=False)
    vod.add_segment([(Samples(0, [FRAME] * 3, {0}), None)])
    vod.add_segment([(Samples(FRAME, [FRAME] * 4, {0}, [0, 0, -128, 0]), None)])
    output, tracks = _build(vod)
    found = read_samples(output, tracks[b"vide"])[3:]
    assert [sample.pts for sample in found] == [513, 514, 640, 1024]


def test_track_hidden_entirely_is_left_out() -> None:
    """오디오가 모두 편집 목록에 가려지면 오디오 트랙 없이 영상만 있어야 한다."""
    vod = Vod()
    vod.add_init(audio_edits=[(0, 2 * AAC)])
    vod.add_segment([(Samples(0, [FRAME] * 3, {0}), Samples(0, [AAC]))])
    _, tracks = _build(vod)
    assert list(tracks) == [b"vide"]


@pytest.mark.parametrize(
    ("length", "following", "edit"),
    [(500, FRAME, (FRAME, 2 * FRAME)), (FRAME, 2 * FRAME, (640, 384))],
)
def test_shown_start_uses_the_settled_length(
    length: int, following: int, edit: tuple[int, int]
) -> None:
    """앞 샘플의 길이가 다음 세그먼트 때문에 바뀌면 표시 시작도 바뀐 길이로 정해야 한다.

    media_time 384 · 첫 샘플 PTS 0, 둘째 샘플의 길이 256
    - 길이 500 · 둘째 DTS 256(PTS 512) -> 첫 샘플이 256으로 줄어 가려짐: 512에서 시작 · 길이 256
    - 길이 256 · 둘째 DTS 512(PTS 768) -> 첫 샘플이 512로 늘어 보임: 384에서 시작 · 길이 640
    """
    vod = Vod()
    vod.add_init(audio=False, video_edits=[(0, 384)])
    vod.add_segment([(Samples(0, [length], {0}), None)])
    vod.add_segment([(Samples(following, [FRAME], {0}, [FRAME]), None)])
    _, tracks = _build(vod)
    assert _shown(tracks, b"vide") == [edit]


def test_track_hidden_after_its_sample_got_shorter_is_left_out() -> None:
    """겹침 때문에 줄어든 오디오가 모두 가려지면 오디오 트랙 없이 영상만 있어야 한다.

    오디오 media_time 900 · (PTS, 길이) = (0, 1024) · (100, 100) -> 첫 샘플의 길이 100
    """
    vod = Vod()
    vod.add_init(audio_edits=[(0, 900)])
    vod.add_segment([(Samples(0, [FRAME] * 3, {0}), Samples(0, [1_024]))])
    vod.add_segment([(None, Samples(100, [100]))])
    _, tracks = _build(vod)
    assert list(tracks) == [b"vide"]


def test_all_key_frames_leave_out_the_sync_table() -> None:
    """모든 프레임이 키프레임이면 stss를 쓰지 않아야 한다."""
    vod = Vod()
    vod.add_init(audio=False)
    vod.add_segment([(Samples(0, [FRAME] * 3, {0, 1, 2}), None)])
    tracks = _assert_samples(vod)
    assert b"stss" not in tracks[b"vide"]


def test_chunks_hold_about_a_second() -> None:
    """샘플이 이어져 있어도 청크 하나에는 영상 60 · 오디오 47샘플까지만 담아야 한다."""
    vod = Vod()
    vod.add_init()
    video = Samples(0, [FRAME] * 150, {0})
    vod.add_segment([(video, Samples(0, [AAC] * 100))])
    tracks = _assert_samples(vod)
    assert cells(tracks[b"vide"][b"stsc"], "III") == [(1, 60, 1), (3, 30, 1)]
    assert cells(tracks[b"soun"][b"stsc"], "III") == [(1, 47, 1), (3, 6, 1)]


def test_boxes_beside_the_sample_table_are_copied() -> None:
    """초기화 세그먼트의 vmhd · smhd가 산출물에 그대로 있고, 오디오에는 roll 표시가 있어야 한다."""
    _, tracks = _build(usual_vod())
    assert tracks[b"vide"][b"vmhd"] == bytes(12)
    assert tracks[b"soun"][b"smhd"] == bytes(8)
    assert tracks[b"soun"][b"sgpd"] == struct.pack(">I4sIIh", 1 << 24, b"roll", 2, 1, -1)
    assert tracks[b"soun"][b"sbgp"] == struct.pack(">I4sIII", 0, b"roll", 1, 375, 1)
    assert not {b"sgpd", b"sbgp"} & tracks[b"vide"].keys()


def test_our_index_reads_the_result() -> None:
    """만든 moov를 앱의 색인 해석기로 읽으면 프레임 시각 · 키프레임이 원본과 같아야 한다."""
    vod = usual_vod()
    output, _ = _build(vod)
    moov_at = output.rindex(b"moov") - 4
    data = struct.pack(">I4s", moov_at, b"mdat") + output[8:]
    index = read_mp4_index(lambda offset, size: data[offset : offset + size])
    wanted = vod.wanted[b"vide"]
    assert index.frame_pts == [
        float(Fraction(sample.pts - wanted[0].pts, VIDEO_RATE)) for sample in wanted
    ]
    assert index.keyframes == [n for n, sample in enumerate(wanted) if sample.key]


def test_positions_going_back_are_rejected() -> None:
    """세그먼트가 재생 순서와 다르게 놓여 있으면 거부해야 한다."""
    vod = usual_vod()
    first, second, *rest = _placed(vod)
    swapped = [replace(first, offset=second.offset), replace(second, offset=first.offset), *rest]
    with pytest.raises(Mp4Error) as caught:
        build_moov(vod.inits, swapped)
    assert caught.value.message_key == MP4_INVALID


@pytest.mark.parametrize("other", [{"video_rate": 6_000}, {"audio": False}])
def test_inits_with_another_time_base_are_rejected(other: dict[str, int | bool]) -> None:
    """초기화 세그먼트끼리 timescale이나 트랙 구성이 다르면 거부해야 한다."""
    vod = usual_vod()
    vod.add_init(**other)
    with pytest.raises(Mp4Error) as caught:
        build_moov(vod.inits, _placed(vod))
    assert caught.value.message_key == MP4_UNSUPPORTED


def test_vod_without_video_samples_is_rejected() -> None:
    """영상 샘플이 하나도 없으면 거부해야 한다."""
    vod = Vod()
    vod.add_init()
    vod.add_segment([(None, seconds_of(0)[1])])
    with pytest.raises(Mp4Error) as caught:
        build_moov(vod.inits, _placed(vod))
    assert caught.value.message_key == MP4_INVALID


def test_no_init_is_a_caller_error() -> None:
    """초기화 세그먼트 없이 부르면 ValueError여야 한다."""
    with pytest.raises(ValueError, match="초기화 세그먼트"):
        build_moov([], [])
