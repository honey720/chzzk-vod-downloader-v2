"""SectionResume — 이전 실행이 끝낸 구간과 받아 둔 데이터를 담는 모델 (#309).

- 어느 실행에 쓸 수 있는지(``fits``)는 구간 목록과 끝낸 구간의 경로로 가린다
- 받아 둔 것(moov · 플레이리스트 · 프레임 정보)은 repr에 나오지 않는다 — 서명 값이 붙은
  세그먼트 주소 · 키 주소 · 받은 바이트가 이 모델의 repr을 따라 로그로 나가지 않는다
"""

import dataclasses
import json
from fractions import Fraction

import pytest

from core.media.fmp4_index import Fmp4Head, Fmp4Init, Fmp4Track
from core.media.hls import HlsKey, HlsPlaylist
from core.models.content import Content, ContentType
from core.media.mp4_index import Mp4Head
from core.models.engine_wire import ResumeRecord, StreamSpec
from core.models.plan import TimeRange
from core.models.section_resume import SectionResume
from core.media.ts_index import TsHead

SELECTIONS = (TimeRange(1.0, 2.0), TimeRange(3.0, 4.0), TimeRange(5.0, 6.0))
PATHS = ("out/방송 1080p_1.mp4", "out/방송 1080p_2.mp4", "out/방송 1080p_3.mp4")
# 요청마다 바뀌는 서명 값의 자리 — 실제 값이 아니다
SIGNED_SEGMENT = "https://cdn.test/v/segment-000001.ts?hdntl=exp~SIGNED-SEGMENT-VALUE"
SIGNED_KEY_URI = "https://key.test/k?token=SIGNED-KEY-VALUE"
MOOV_BYTES = b"MOOV-BYTES-MARKER"


def test_fits_a_run_with_the_same_sections_and_the_same_paths_of_the_finished_ones() -> None:
    """fits는 구간 목록이 같고 끝낸 구간의 경로가 같으면 참이어야 한다 — 끝나지 않은 구간의 경로는 달라도 된다.

    끝낸 구간 {0, 2}. 같은 구간 목록에 1번 경로만 "… (1).mp4"로 바뀐 경로
    -> True
    """
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset({0, 2}))
    renamed = (PATHS[0], "out/방송 1080p_2 (1).mp4", PATHS[2])

    assert resume.fits(SELECTIONS, renamed) is True


def test_does_not_fit_a_run_whose_finished_section_has_another_path() -> None:
    """fits는 끝낸 구간의 경로가 다르면 거짓이어야 한다.

    끝낸 구간 {0, 2}. 같은 구간 목록에 0번 경로가 "… (1).mp4"로 바뀐 경로
    -> False
    """
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset({0, 2}))
    renamed = ("out/방송 1080p_1 (1).mp4", PATHS[1], PATHS[2])

    assert resume.fits(SELECTIONS, renamed) is False


def test_does_not_fit_a_run_with_other_sections() -> None:
    """fits는 구간 목록이 다르면 거짓이어야 한다.

    끝낸 구간 {0}. 둘째 구간의 끝이 다른 구간 목록, 경로는 그대로
    -> False
    """
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset({0}))
    others = (SELECTIONS[0], TimeRange(3.0, 4.5), SELECTIONS[2])

    assert resume.fits(others, PATHS) is False


def test_repr_does_not_show_what_was_received() -> None:
    """SectionResume과 그것을 담은 Content의 repr에는 받아 둔 것의 내용이 없어야 한다.

    서명 값이 붙은 세그먼트 주소 · 키 주소를 든 플레이리스트의 TsHead와, 표식 바이트를 든 Mp4Head를 담음
    -> repr(SectionResume) · repr(Content) 어디에도 서명 값 · 키 주소 · 표식 바이트가 없고,
       구간 파일 경로는 있다(repr이 비어 있지 않다)
    """
    playlist = HlsPlaylist(
        segments=(SIGNED_SEGMENT,), key=HlsKey(method="AES-128", uri=SIGNED_KEY_URI)
    )
    resume = SectionResume(
        selections=SELECTIONS,
        paths=PATHS,
        done=frozenset({0}),
        mp4_head=Mp4Head(index=None, data=MOOV_BYTES),
        ts_head=TsHead(playlist=playlist, segment_dir="out/CVDv2_temp"),
    )
    content = Content(content_type=ContentType.CHZZK_VIDEO_HLS_AES, url="https://chzzk.test/v/1")
    content.section_resume = resume

    for text in (repr(resume), repr(content)):
        assert PATHS[0] in text
        for secret in ("SIGNED-SEGMENT-VALUE", "SIGNED-KEY-VALUE", "hdntl", "MOOV-BYTES-MARKER"):
            assert secret not in text


# ================================================================ 끝낸 구간 파일의 확인 (#309)


def _files(tmp_path, sizes: dict[int, int]) -> tuple[str, ...]:
    """구간 파일 셋의 경로 — sizes에 든 번호만 그 크기로 만든다."""
    paths = tuple(str(tmp_path / f"방송 1080p_{number + 1}.mp4") for number in range(3))
    for number, size in sizes.items():
        with open(paths[number], "wb") as f:
            f.write(b"x" * size)
    return paths


def test_sizes_of_reads_the_size_of_each_finished_file_that_exists(tmp_path) -> None:
    """sizes_of는 끝낸 구간 가운데 파일이 있는 것의 (번호, 크기)를 번호순으로 돌려줘야 한다.

    파일 0번 5바이트 · 2번 7바이트(1번 없음), 끝낸 구간을 [2, 1, 0]의 순서로 줌
    -> ((0, 5), (2, 7))
    """
    paths = _files(tmp_path, {0: 5, 2: 7})

    assert SectionResume.sizes_of(paths, [2, 1, 0]) == ((0, 5), (2, 7))


def test_checked_record_is_the_same_object_when_every_finished_file_is_as_recorded(
    tmp_path,
) -> None:
    """끝낸 구간의 파일이 모두 적어 둔 크기 그대로면 with_files_checked는 그 객체를 돌려줘야 한다.

    파일 0번 5바이트 · 2번 7바이트, 끝낸 구간 {0, 2}, 적어 둔 크기 ((0, 5), (2, 7)) -> 같은 객체
    """
    paths = _files(tmp_path, {0: 5, 2: 7})
    resume = SectionResume(
        selections=SELECTIONS, paths=paths, done=frozenset({0, 2}), done_sizes=((0, 5), (2, 7))
    )

    assert resume.with_files_checked() is resume


def test_finished_section_whose_file_is_gone_is_not_finished_any_more(tmp_path) -> None:
    """끝낸 구간의 파일이 없으면 그 구간은 끝낸 것에서 빠져야 한다 — 크기 기록도 함께 빠진다.

    파일 2번만 있음(0번 없음), 끝낸 구간 {0, 2}, 적어 둔 크기 ((0, 5), (2, 7))
    -> 끝낸 구간 {2}, 크기 기록 ((2, 7),). 그 밖의 칸은 그대로
    """
    paths = _files(tmp_path, {2: 7})
    resume = SectionResume(
        selections=SELECTIONS, paths=paths, done=frozenset({0, 2}), done_sizes=((0, 5), (2, 7))
    )

    checked = resume.with_files_checked()

    assert (checked.done, checked.done_sizes) == (frozenset({2}), ((2, 7),))
    assert (checked.selections, checked.paths) == (resume.selections, resume.paths)


@pytest.mark.parametrize("size_now", [6, 8], ids=["smaller", "larger"])
def test_finished_section_whose_file_changed_size_is_not_finished_any_more(
    tmp_path, size_now
) -> None:
    """끝낸 구간의 파일 크기가 적어 둔 값과 다르면 그 구간은 끝낸 것에서 빠져야 한다.

    적어 둔 크기 2번 = 7바이트, 지금의 파일 6 또는 8바이트 -> 끝낸 구간 {0}
    """
    paths = _files(tmp_path, {0: 5, 2: size_now})
    resume = SectionResume(
        selections=SELECTIONS, paths=paths, done=frozenset({0, 2}), done_sizes=((0, 5), (2, 7))
    )

    assert resume.with_files_checked().done == frozenset({0})


def test_finished_section_without_a_recorded_size_is_kept_while_its_file_exists(tmp_path) -> None:
    """크기가 적히지 않은 끝낸 구간은 파일이 있으면 끝낸 것으로 남고, 없으면 빠져야 한다.

    크기 기록 없음, 끝낸 구간 {0, 2}, 파일은 0번만 있음 -> 끝낸 구간 {0}
    """
    paths = _files(tmp_path, {0: 5})
    resume = SectionResume(selections=SELECTIONS, paths=paths, done=frozenset({0, 2}))

    assert resume.with_files_checked().done == frozenset({0})


# ================================================================ 이어받기 기록과의 변환 (#810)

RECORD_IDENTITY = {
    "url": "https://chzzk.test/video/1",
    "resolution": 1080,
    "stream": StreamSpec(
        width=1920, height=1080, frame_rate=30.0, bandwidth=6_000_000, average_bandwidth=None
    ),
    "output_path": "out/방송 1080p.mp4",
    "written_at": "2026-12-13T09:00:00+00:00",
}
PLAYLIST = HlsPlaylist(segments=("seg-0.ts", "seg-1.ts", "seg-2.ts"), durations=(2.0, 2.0, 1.5))
FRAME_RATE = Fraction(30000, 1001)
VIDEO_TRACK = Fmp4Track(
    track_id=1,
    handler="vide",
    codec="avc1",
    timescale=90000,
    empty_edit=Fraction(0),
    media_time=0,
    default_duration=3003,
    default_size=0,
    default_flags=0,
)


def _through_json(record: ResumeRecord) -> ResumeRecord:
    """기록을 JSON 글로 바꿨다 다시 읽는다."""
    return ResumeRecord.from_wire(json.loads(json.dumps(record.to_wire())))


def test_mp4_resume_round_trips_through_a_record() -> None:
    """해석된 객체가 없는 SectionResume은 기록 → JSON → 기록 → SectionResume을 거치면 같은 객체여야 한다.

    끝낸 구간 {0, 2} · 그 크기 · 임시 원본 경로 · 크기 · 담은 구간 {0, 1, 2}를 든 SectionResume
    -> SectionResume.from_record(왕복한 기록) == 원래 SectionResume
    """
    resume = SectionResume(
        selections=SELECTIONS,
        paths=PATHS,
        done=frozenset({0, 2}),
        done_sizes=((0, 100), (2, 300)),
        source_path="out/CVDv2_temp/source.mp4",
        source_size=4096,
        source_sections=frozenset({0, 1, 2}),
    )

    record = _through_json(resume.to_record(**RECORD_IDENTITY))

    assert SectionResume.from_record(record) == resume


def test_record_of_a_resume_carries_the_run_identity() -> None:
    """to_record가 만든 기록은 구간 다운로드 종류이고 넘긴 컨텐츠 값과 구간 목록을 identity로 들어야 한다.

    RECORD_IDENTITY 값으로 to_record
    -> kind == "sections", version == 1, identity가 그 값 · SELECTIONS, written_at이 그 값,
       parts == (), moov_file is None
    """
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset())

    record = resume.to_record(**RECORD_IDENTITY)

    assert (record.kind, record.version) == ("sections", 1)
    assert record.identity.url == RECORD_IDENTITY["url"]
    assert record.identity.resolution == RECORD_IDENTITY["resolution"]
    assert record.identity.stream == RECORD_IDENTITY["stream"]
    assert record.identity.output_path == RECORD_IDENTITY["output_path"]
    assert record.identity.selections == SELECTIONS
    assert record.written_at == RECORD_IDENTITY["written_at"]
    assert (record.parts, record.moov_file) == ((), None)


def test_fmp4_resume_keeps_what_a_record_can_carry() -> None:
    """Fmp4Head를 든 SectionResume의 기록은 받아 둔 세그먼트의 폴더 · 목록 · 프레임률을 들어야 하고, 되돌린 SectionResume은 fmp4_head만 None이어야 한다.

    segment_dir="out/CVDv2_temp" · stored {2, 0} · frame_rate 30000/1001 · 세그먼트 3개(길이 합 5.5초)인
    Fmp4Head와 끝낸 구간 {1} · 그 크기를 든 SectionResume
    -> 왕복한 기록: temp_dir == "out/CVDv2_temp", stored == (0, 2), frame_rate == "30000/1001",
       playlist_fingerprint == (3, 5.5), playlist_ref is None
    -> SectionResume.from_record(기록) == 원래 SectionResume에서 fmp4_head만 None으로 바꾼 것
    """
    head = Fmp4Head(
        playlist=PLAYLIST,
        init_data=b"INIT",
        init=Fmp4Init(video=VIDEO_TRACK, audio=None),
        frame_rate=FRAME_RATE,
        segment_dir="out/CVDv2_temp",
        stored={2, 0},
    )
    resume = SectionResume(
        selections=SELECTIONS,
        paths=PATHS,
        done=frozenset({1}),
        done_sizes=((1, 200),),
        fmp4_head=head,
    )

    record = _through_json(resume.to_record(**RECORD_IDENTITY))

    assert record.temp_dir == "out/CVDv2_temp"
    assert record.stored == (0, 2)
    assert record.frame_rate == "30000/1001"
    assert Fraction(record.frame_rate) == FRAME_RATE
    assert (record.playlist_fingerprint.segments, record.playlist_fingerprint.duration) == (3, 5.5)
    assert record.playlist_ref is None
    assert SectionResume.from_record(record) == dataclasses.replace(resume, fmp4_head=None)


def test_ts_resume_keeps_what_a_record_can_carry() -> None:
    """TsHead를 든 SectionResume의 기록은 받아 둔 세그먼트의 폴더 · 목록 · 프레임률 · 플레이리스트 주소를 들어야 하고, 되돌린 SectionResume은 ts_head만 None이어야 한다.

    segment_dir="out/CVDv2_temp" · stored {1} · frame_rate 60 · playlist_ref가 있는 TsHead와
    끝낸 구간 {0, 2}를 든 SectionResume
    -> 왕복한 기록: temp_dir · stored == (1,) · frame_rate == "60/1" · playlist_ref가 그 값
    -> SectionResume.from_record(기록) == 원래 SectionResume에서 ts_head만 None으로 바꾼 것
    """
    head = TsHead(
        playlist=PLAYLIST,
        frame_rate=Fraction(60),
        segment_dir="out/CVDv2_temp",
        stored={1},
        playlist_ref="https://cdn.test/v/1080p/playlist.m3u8",
    )
    resume = SectionResume(
        selections=SELECTIONS,
        paths=PATHS,
        done=frozenset({0, 2}),
        done_sizes=((0, 100), (2, 300)),
        ts_head=head,
    )

    record = _through_json(resume.to_record(**RECORD_IDENTITY))

    assert record.temp_dir == "out/CVDv2_temp"
    assert record.stored == (1,)
    assert record.frame_rate == "60/1"
    assert record.playlist_ref == "https://cdn.test/v/1080p/playlist.m3u8"
    assert SectionResume.from_record(record) == dataclasses.replace(resume, ts_head=None)


def test_record_of_a_resume_with_both_heads_takes_everything_from_the_fmp4_head() -> None:
    """Fmp4Head와 TsHead를 함께 든 SectionResume의 기록은 Fmp4Head의 값만 들고 playlist_ref는 None이어야 한다 (#810).

    segment_dir="out/fmp4" · stored {0} · frame_rate 30000/1001인 Fmp4Head와
    segment_dir="out/ts" · stored {2} · frame_rate 60 · playlist_ref가 있는 TsHead를 함께 든 SectionResume
    -> 기록: temp_dir == "out/fmp4", stored == (0,), frame_rate == "30000/1001", playlist_ref is None
    """
    fmp4_head = Fmp4Head(
        playlist=PLAYLIST,
        init_data=b"INIT",
        init=Fmp4Init(video=VIDEO_TRACK, audio=None),
        frame_rate=FRAME_RATE,
        segment_dir="out/fmp4",
        stored={0},
    )
    ts_head = TsHead(
        playlist=PLAYLIST,
        frame_rate=Fraction(60),
        segment_dir="out/ts",
        stored={2},
        playlist_ref="https://cdn.test/v/1080p/playlist.m3u8",
    )
    resume = SectionResume(
        selections=SELECTIONS,
        paths=PATHS,
        done=frozenset(),
        fmp4_head=fmp4_head,
        ts_head=ts_head,
    )

    record = _through_json(resume.to_record(**RECORD_IDENTITY))

    assert record.temp_dir == "out/fmp4"
    assert record.stored == (0,)
    assert record.frame_rate == "30000/1001"
    assert record.playlist_ref is None


def test_mp4_head_does_not_come_back_from_a_record() -> None:
    """Mp4Head를 든 SectionResume을 기록으로 바꿨다 되돌리면 mp4_head만 None이어야 한다.

    표식 바이트를 든 Mp4Head와 끝낸 구간 {0}을 든 SectionResume
    -> 기록 JSON에 표식 바이트가 없고, moov_file is None,
       SectionResume.from_record(기록) == 원래 SectionResume에서 mp4_head만 None으로 바꾼 것
    """
    resume = SectionResume(
        selections=SELECTIONS,
        paths=PATHS,
        done=frozenset({0}),
        mp4_head=Mp4Head(index=None, data=MOOV_BYTES),
    )

    record = resume.to_record(**RECORD_IDENTITY)

    assert "MOOV-BYTES-MARKER" not in json.dumps(record.to_wire())
    assert record.moov_file is None
    assert SectionResume.from_record(_through_json(record)) == dataclasses.replace(
        resume, mp4_head=None
    )


def test_record_of_another_kind_does_not_become_a_section_resume() -> None:
    """SectionResume.from_record는 구간 다운로드가 아닌 종류의 기록이면 ValueError를 내야 한다.

    to_record가 만든 기록에서 kind만 "whole_segments"로 바꾼 것
    -> ValueError
    """
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset())
    record = dataclasses.replace(resume.to_record(**RECORD_IDENTITY), kind="whole_segments")

    with pytest.raises(ValueError):
        SectionResume.from_record(record)


def _keys_of(value: object) -> set[str]:
    """JSON 값 안의 객체 키 전부 — 중첩된 객체 · 리스트 안까지."""
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys_of(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys_of(item)}
    return set()


def test_record_does_not_show_keys_cookies_or_signed_addresses() -> None:
    """서명 값이 붙은 주소를 든 SectionResume의 기록은 repr · JSON에 그 값이 없어야 하고 키 · 쿠키 필드가 없어야 한다.

    서명 값이 붙은 세그먼트 주소 · 키 주소를 든 플레이리스트의 TsHead와 표식 바이트를 든 Mp4Head를 담은
    SectionResume
    -> repr(기록) · 기록 JSON에 서명 값 · 키 주소 · 표식 바이트가 없고 구간 파일 경로는 있다.
       기록 JSON의 키 어디에도 "key" · "cookie"가 들어간 이름이 없다
    """
    playlist = HlsPlaylist(
        segments=(SIGNED_SEGMENT,),
        key=HlsKey(method="AES-128", uri=SIGNED_KEY_URI),
        durations=(2.0,),
    )
    resume = SectionResume(
        selections=SELECTIONS,
        paths=PATHS,
        done=frozenset({0}),
        mp4_head=Mp4Head(index=None, data=MOOV_BYTES),
        ts_head=TsHead(
            playlist=playlist,
            segment_dir="out/CVDv2_temp",
            playlist_ref="https://cdn.test/v/playlist.m3u8",
        ),
    )

    record = resume.to_record(**RECORD_IDENTITY)
    wire = record.to_wire()

    for text in (repr(record), json.dumps(wire, ensure_ascii=False)):
        assert PATHS[0] in text
        for secret in ("SIGNED-SEGMENT-VALUE", "SIGNED-KEY-VALUE", "hdntl", "MOOV-BYTES-MARKER"):
            assert secret not in text
    assert not [key for key in _keys_of(wire) if "key" in key or "cookie" in key]


def test_resume_from_a_record_keeps_that_record() -> None:
    """기록으로 만든 SectionResume은 그 기록을 record로 들어야 한다 (#812).

    stored (0, 2) · temp_dir "out/CVDv2_temp"인 fMP4 기록 -> from_record(기록).record == 기록
    """
    head = Fmp4Head(
        playlist=PLAYLIST,
        init_data=b"INIT",
        init=Fmp4Init(video=VIDEO_TRACK, audio=None),
        frame_rate=FRAME_RATE,
        segment_dir="out/CVDv2_temp",
        stored={2, 0},
    )
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset({1}), fmp4_head=head)
    record = _through_json(resume.to_record(**RECORD_IDENTITY))

    assert SectionResume.from_record(record).record == record


def test_record_of_a_resume_made_from_a_record_carries_what_the_first_record_received() -> None:
    """해석된 객체 없이 기록만 든 SectionResume을 다시 기록으로 바꾸면 받아 둔 것은 처음 기록의 것이어야 한다 (#812).

    stored (0, 2) · temp_dir · frame_rate 30000/1001 · 세그먼트 3개(5.5초)인 fMP4 기록 → from_record →
    끝낸 구간을 {0, 1}로 바꿈 → to_record
    -> 새 기록의 temp_dir · stored · frame_rate · playlist_fingerprint · playlist_ref가 처음 기록과 같다,
       done == (0, 1)
    """
    head = Fmp4Head(
        playlist=PLAYLIST,
        init_data=b"INIT",
        init=Fmp4Init(video=VIDEO_TRACK, audio=None),
        frame_rate=FRAME_RATE,
        segment_dir="out/CVDv2_temp",
        stored={2, 0},
    )
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset({1}), fmp4_head=head)
    first = _through_json(resume.to_record(**RECORD_IDENTITY))
    again = dataclasses.replace(SectionResume.from_record(first), done=frozenset({0, 1}))

    second = _through_json(again.to_record(**RECORD_IDENTITY))

    carried = ("temp_dir", "stored", "frame_rate", "playlist_fingerprint", "playlist_ref")
    assert [getattr(second, name) for name in carried] == [getattr(first, name) for name in carried]
    assert second.done == (0, 1)


def test_kept_record_is_left_out_of_comparison_and_repr() -> None:
    """record 필드는 SectionResume의 비교와 repr에 들지 않아야 한다 (#812).

    기록에서 만든 SectionResume과 record만 None으로 바꾼 것
    -> 둘이 같다, repr에 "record"가 없다
    """
    resume = SectionResume(selections=SELECTIONS, paths=PATHS, done=frozenset({0}))
    restored = SectionResume.from_record(_through_json(resume.to_record(**RECORD_IDENTITY)))

    assert restored == dataclasses.replace(restored, record=None)
    assert "record" not in repr(restored)
