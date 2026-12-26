"""컨텐츠 ↔ 메시지 꼴(ContentSpec) 변환 테스트 (#812)."""

from core.models.content import Content, ContentType, StreamKey
from core.models.content_convert import content_of, spec_of, stream_key, stream_spec
from core.models.engine_wire import ContentSpec, decode, encode, SubmitCommand
from core.models.plan import TimeRange

STREAM = StreamKey(
    width=1920, height=1080, frame_rate=59.94, bandwidth=8_000_000, average_bandwidth=None
)


def _content() -> Content:
    return Content(
        content_type=ContentType.CHZZK_VIDEO_M3U8,
        url="https://example.invalid/video/1",
        id="card-7",
        download_path="out",
        output_path="out/제목 1080p.mp4",
        resolution=1080,
        base_url="https://example.invalid/media.m3u8",
        selections=(TimeRange(1.0, 2.5), TimeRange(4.0, 5.0)),
        selection_paths=("out/제목 1080p_1.mp4", "out/제목 1080p_2.mp4"),
        stream=STREAM,
    )


def test_content_comes_back_from_its_spec_through_a_json_line() -> None:
    """컨텐츠를 ContentSpec으로 바꿔 JSON 줄을 지나 되돌리면 실을 수 있는 칸이 모두 같아야 한다.

    m3u8 · 구간 둘 · 스트림이 있는 Content → spec_of → 제출 명령 줄 → decode → content_of(job="card-7")
    -> 종류 · 주소 · id · 경로 · 해상도 · base_url · 구간 · 구간 경로 · 스트림이 원래와 같다
    """
    content = _content()
    line = encode(
        SubmitCommand(job="card-7", attempt=1, content=spec_of(content), resume=None, moov=None)
    )
    spec = decode(line).content

    back = content_of(spec, "card-7")

    names = (
        "content_type",
        "url",
        "id",
        "download_path",
        "output_path",
        "resolution",
        "base_url",
        "selections",
        "selection_paths",
        "stream",
    )
    assert [getattr(back, name) for name in names] == [getattr(content, name) for name in names]


def test_spec_carries_no_resolved_objects() -> None:
    """ContentSpec에는 해석된 객체(moov · 플레이리스트 · 이어받기 모델) 칸이 없어야 한다.

    ContentSpec의 필드 이름 -> mp4_head · mp4_pending · fmp4_head · ts_head · section_resume가 없다
    """
    fields = set(ContentSpec.__dataclass_fields__)

    assert fields.isdisjoint({"mp4_head", "mp4_pending", "fmp4_head", "ts_head", "section_resume"})


def test_missing_stream_stays_missing_both_ways() -> None:
    """스트림이 없으면 두 방향 변환 모두 None이어야 한다.

    stream_spec(None) · stream_key(None) -> None · None
    """
    assert (stream_spec(None), stream_key(None)) == (None, None)


def test_stream_comes_back_from_its_spec() -> None:
    """스트림을 StreamSpec으로 바꿨다 되돌리면 원래와 같아야 한다.

    1080p · 59.94fps · 8Mbps 스트림의 StreamKey -> stream_key(stream_spec(그것)) == 그것
    """
    assert stream_key(stream_spec(STREAM)) == STREAM
