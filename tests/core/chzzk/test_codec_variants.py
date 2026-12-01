"""같은 해상도에 HEVC · AVC 변형이 함께 있는 마스터 플레이리스트 — 목록 접기와 변형 고르기 (#693)."""

import pytest

from core.chzzk.playback_tracks import (
    STREAM_NOT_FOUND,
    PlaybackTrack,
    StreamSelectionError,
    list_streams,
    select_stream,
    select_variant,
    select_variant_by_height,
)
from core.media.representations import is_original
from core.models.content import StreamKey

HEVC = "hvc1.1.2.L123.90,mp4a.40.2"
HEV1 = "hev1.1.2.L123.90,mp4a.40.2"
AVC = "avc1.64002A,mp4a.40.2"
AV1 = "av01.0.09M.08,mp4a.40.2"

# 목록이 카드 · 구간 창에 넘기는 값 — 1920x1080 60fps
KEY = StreamKey(1920, 1080, 60.0, 8192000)

Variant = tuple[str | None, str]  # (CODECS, 주소). CODECS가 None이면 선언하지 않는다


def _line(
    codecs: str | None,
    *,
    size: str = "1920x1080",
    fps: str | None = "60.00",
    bandwidth: int = 8192000,
) -> str:
    """STREAM-INF 줄 하나."""
    parts = [f"BANDWIDTH={bandwidth}"]
    if codecs is not None:
        parts.append(f'CODECS="{codecs}"')
    parts.append(f"RESOLUTION={size}")
    if fps is not None:
        parts.append(f"FRAME-RATE={fps}")
    return "#EXT-X-STREAM-INF:" + ",".join(parts)


def _master(*variants: Variant) -> str:
    """CODECS와 주소만 다른 1920x1080 변형들의 마스터 플레이리스트."""
    return _text(*((_line(codecs), uri) for codecs, uri in variants))


def _text(*pairs: tuple[str, str]) -> str:
    """(STREAM-INF 줄, 주소) 쌍들의 마스터 플레이리스트."""
    return "#EXTM3U\n" + "".join(f"{line}\n{uri}\n" for line, uri in pairs)


def _track(
    *, original: bool = False, video: int = 8000000, fps: float | None = 60.0
) -> PlaybackTrack:
    """1920x1080 트랙 — 코덱은 들지 않는다."""
    return PlaybackTrack("1080p", 1080, 1920, 1080, fps, video, 192000, original)


# (이름, 변형들) — 골라야 하는 것은 모두 avc.m3u8
AVC_FIRST: dict[str, list[Variant]] = {
    "hevc-first": [(HEVC, "hevc.m3u8"), (AVC, "avc.m3u8")],
    "avc-first": [(AVC, "avc.m3u8"), (HEVC, "hevc.m3u8")],
    "hev1": [(HEV1, "hevc.m3u8"), (AVC, "avc.m3u8")],
    "three": [(HEVC, "hevc.m3u8"), (AV1, "av1.m3u8"), (AVC, "avc.m3u8")],
    "upper-case": [(HEVC, "hevc.m3u8"), (AVC.upper(), "avc.m3u8")],
    "audio-listed-first": [(HEVC, "hevc.m3u8"), ("mp4a.40.2, avc1.64002A", "avc.m3u8")],
}


@pytest.mark.parametrize("variants", AVC_FIRST.values(), ids=AVC_FIRST)
def test_select_stream_picks_avc_when_only_the_codec_differs(variants: list[Variant]) -> None:
    """크기 · 프레임률 · BANDWIDTH가 같은 변형이 둘 이상이면 AVC 변형을 골라야 한다.

    주석의 경우마다 1920x1080 60fps 8192000 변형들
    -> "avc.m3u8"
    """
    assert select_stream(_master(*variants), KEY) == "avc.m3u8"


@pytest.mark.parametrize("variants", AVC_FIRST.values(), ids=AVC_FIRST)
def test_select_variant_picks_avc_when_only_the_codec_differs(variants: list[Variant]) -> None:
    """트랙으로 고를 때도 크기 · 프레임률 · BANDWIDTH가 같으면 AVC 변형을 골라야 한다.

    주석의 경우마다 1920x1080 변형들, 트랙 8000000 + 192000
    -> "avc.m3u8"
    """
    assert select_variant(_master(*variants), _track()) == "avc.m3u8"


@pytest.mark.parametrize("variants", AVC_FIRST.values(), ids=AVC_FIRST)
def test_select_variant_by_height_picks_avc_when_only_the_codec_differs(
    variants: list[Variant],
) -> None:
    """세로값으로 고를 때도 같은 크기 · 프레임률의 AVC 변형을 골라야 한다.

    주석의 경우마다 1920x1080 변형들, 해상도 1080
    -> "avc.m3u8"
    """
    assert select_variant_by_height(_master(*variants), 1080) == "avc.m3u8"


@pytest.mark.parametrize("variants", AVC_FIRST.values(), ids=AVC_FIRST)
def test_list_folds_the_other_codecs_of_the_same_size_and_frame_rate(
    variants: list[Variant],
) -> None:
    """크기 · 프레임률이 같은 AVC 변형이 있으면 다른 코덱 변형은 목록에 없어야 한다.

    주석의 경우마다 1920x1080 변형들
    -> 항목 하나, 스트림 값은 KEY
    """
    entries = list_streams(_master(*variants), [])

    assert [(entry[0], entry.stream) for entry in entries] == [(1080, KEY)]


@pytest.mark.parametrize(
    "variants",
    [
        [(AVC, "a.m3u8"), (AVC, "b.m3u8")],
        [(HEVC, "a.m3u8"), (HEVC, "b.m3u8")],
        [(HEVC, "a.m3u8"), (AVC, "b.m3u8"), (AVC, "c.m3u8")],
        [(HEVC, "a.m3u8"), (AV1, "b.m3u8")],
        [(None, "a.m3u8"), (AVC, "b.m3u8")],
        [(None, "a.m3u8"), (None, "b.m3u8")],
    ],
    ids=["avc-avc", "hevc-hevc", "hevc-avc-avc", "hevc-av1", "undeclared-avc", "undeclared"],
)
def test_select_stream_still_fails_when_the_codec_does_not_leave_one(
    variants: list[Variant],
) -> None:
    """코덱으로도 하나로 정해지지 않으면 키 기반 오류로 실패해야 한다.

    주석의 경우마다 1920x1080 변형들
    -> StreamSelectionError, message_key == STREAM_NOT_FOUND
    """
    with pytest.raises(StreamSelectionError) as caught:
        select_stream(_master(*variants), KEY)

    assert caught.value.message_key == STREAM_NOT_FOUND


def test_hevc_stays_when_the_size_has_no_avc() -> None:
    """같은 크기에 AVC 변형이 없으면 HEVC 변형이 목록에 남고 그대로 골라져야 한다.

    변형 1920x1080 HEVC · 1280x720 AVC
    -> 해상도 [720, 1080], 1080은 "hevc.m3u8"(세 가지 고르기 모두)
    """
    master = _text((_line(HEVC), "hevc.m3u8"), (_line(AVC, size="1280x720"), "720.m3u8"))

    entries = list_streams(master, [])

    assert [entry[0] for entry in entries] == [720, 1080]
    assert select_stream(master, entries[-1].stream) == "hevc.m3u8"
    assert select_variant(master, _track()) == "hevc.m3u8"
    assert select_variant_by_height(master, 1080) == "hevc.m3u8"


def test_hevc_of_another_frame_rate_is_not_folded() -> None:
    """프레임률이 다른 HEVC 변형은 목록의 글자가 달라 접지 않아야 한다.

    변형 1920x1080 HEVC 60fps · AVC 30fps
    -> 항목 둘, 각각 자기 변형이 골라진다
    """
    master = _text((_line(HEVC), "hevc60.m3u8"), (_line(AVC, fps="30.00"), "avc30.m3u8"))

    entries = list_streams(master, [])

    assert {e.stream.frame_rate: select_stream(master, e.stream) for e in entries} == {
        60.0: "hevc60.m3u8",
        30.0: "avc30.m3u8",
    }
    assert len(entries) == 2


def test_hevc_of_another_orientation_is_not_replaced() -> None:
    """세로값이 같아도 크기(가로x세로)가 다르면 AVC 변형으로 바꾸지 않아야 한다.

    변형 1920x1080 HEVC · 608x1080 AVC, 해상도 1080
    -> "hevc.m3u8"
    """
    master = _text((_line(HEVC), "hevc.m3u8"), (_line(AVC, size="608x1080"), "narrow.m3u8"))

    assert select_variant_by_height(master, 1080) == "hevc.m3u8"


def test_hevc_of_another_bandwidth_is_folded_and_the_avc_key_finds_avc() -> None:
    """BANDWIDTH가 다른 HEVC 변형도 글자가 같으므로 접고, 남은 값은 AVC 변형을 찾아야 한다.

    변형 1920x1080 60fps HEVC 5192000 · AVC 8192000, HEVC와 비트레이트가 같은 트랙
    -> 항목 하나(8192000), select_stream · select_variant 모두 "avc.m3u8"
    """
    master = _text((_line(HEVC, bandwidth=5192000), "hevc.m3u8"), (_line(AVC), "avc.m3u8"))

    entries = list_streams(master, [])

    assert [entry.stream.bandwidth for entry in entries] == [8192000]
    assert select_stream(master, entries[0].stream) == "avc.m3u8"
    assert select_variant(master, _track(video=5000000)) == "avc.m3u8"


def test_track_of_hevc_is_replaced_after_it_is_told_apart() -> None:
    """트랙이 가리키는 변형을 정한 뒤에 AVC로 바꿔야 한다 — 먼저 빼면 하나로 정할 수 없다.

    1920x1080 HEVC 60fps 5192000 · AVC 60fps 8192000 · HEVC 30fps 4192000,
    프레임률을 모르는 트랙 5000000 + 192000
    -> "avc.m3u8"
    """
    master = _text(
        (_line(HEVC, bandwidth=5192000), "hevc.m3u8"),
        (_line(AVC), "avc.m3u8"),
        (_line(HEVC, fps="30.00", bandwidth=4192000), "hevc30.m3u8"),
    )

    assert select_variant(master, _track(video=5000000, fps=None)) == "avc.m3u8"


def test_fold_without_a_declared_frame_rate() -> None:
    """두 변형이 모두 FRAME-RATE를 선언하지 않으면 같은 것으로 보고, 한쪽만 선언하면 접지 않아야 한다.

    1920x1080 HEVC(없음) · AVC(없음) -> 항목 하나
    1920x1080 HEVC(60) · AVC(없음) -> 항목 둘
    """
    both = _text((_line(HEVC, fps=None), "hevc.m3u8"), (_line(AVC, fps=None), "avc.m3u8"))
    one = _text((_line(HEVC), "hevc.m3u8"), (_line(AVC, fps=None), "avc.m3u8"))

    assert len(list_streams(both, [])) == 1
    assert len(list_streams(one, [])) == 2


@pytest.mark.parametrize("average", [None, 7000000])
def test_key_picked_before_the_fold_finds_avc(average: int | None) -> None:
    """접기 전 목록에서 HEVC를 고른 스트림 값도 AVC 변형을 찾아야 한다.

    StreamKey(1920, 1080, 60.0, 8192000, 평균 비트레이트 주석의 값)
    -> "avc.m3u8"
    """
    key = StreamKey(1920, 1080, 60.0, 8192000, average)

    assert select_stream(_master(*AVC_FIRST["hevc-first"]), key) == "avc.m3u8"


def test_original_is_not_put_on_avc_when_the_original_is_folded() -> None:
    """원본 트랙과 짝인 변형이 접힌 HEVC면 남은 AVC 변형에 원본을 표시하지 않아야 한다.

    변형 1920x1080 60fps HEVC 8192000 · AVC 5192000, 원본 트랙 8000000 + 192000
    -> 항목 하나, 원본 아님
    """
    master = _text((_line(HEVC), "hevc.m3u8"), (_line(AVC, bandwidth=5192000), "avc.m3u8"))

    entries = list_streams(master, [_track(original=True)])

    assert [is_original(entry) for entry in entries] == [False]


def test_original_is_kept_on_avc_when_the_bandwidth_tells() -> None:
    """원본 트랙과 짝인 변형이 AVC면 HEVC를 접은 뒤에도 원본 표시가 남아야 한다.

    변형 1920x1080 60fps HEVC 5192000 · AVC 8192000, 원본 트랙 8000000 + 192000
    -> 항목 하나, 원본
    """
    master = _text((_line(HEVC, bandwidth=5192000), "hevc.m3u8"), (_line(AVC), "avc.m3u8"))

    entries = list_streams(master, [_track(original=True)])

    assert [is_original(entry) for entry in entries] == [True]
