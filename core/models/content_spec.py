"""컨텐츠(``Content``)와 엔진에 넘기는 컨텐츠 꼴(``ContentSpec``)을 서로 바꾼다 (#812).

앱 대리(``app/download/engine_client.py``)는 제출할 ``Content``를 ``ContentSpec``으로 바꿔 JSON 줄로
보내고, 엔진 호스트(``core/services/engine_host.py``)는 받은 ``ContentSpec``에서 엔진이 쓸 ``Content``를
다시 만든다. 서비스 핸들은 실패 기록의 ``identity``에 넣을 스트림 값을 여기서 바꾼다.

``engine_wire``는 색인 해석 모듈 없이 줄을 읽어야 해서 ``Content``를 import하지 않는다 — 두 꼴을
잇는 함수를 이 모듈에 둔다. 해석된 객체(``mp4_head`` 등) · 이어받기 모델은 바꾸지 않는다. 그것은
부르는 쪽이 따로 넘긴다.
"""

from core.models.content import Content, ContentType, StreamKey
from core.models.engine_wire import ContentSpec, StreamSpec


def stream_spec(stream: StreamKey | None) -> StreamSpec | None:
    """``StreamKey``를 메시지에 싣는 ``StreamSpec``으로 바꾼다. None은 None이다."""
    if stream is None:
        return None
    return StreamSpec(
        width=stream.width,
        height=stream.height,
        frame_rate=stream.frame_rate,
        bandwidth=stream.bandwidth,
        average_bandwidth=stream.average_bandwidth,
    )


def stream_key(spec: StreamSpec | None) -> StreamKey | None:
    """``StreamSpec``을 엔진이 쓰는 ``StreamKey``로 바꾼다. None은 None이다."""
    if spec is None:
        return None
    return StreamKey(
        width=spec.width,
        height=spec.height,
        frame_rate=spec.frame_rate,
        bandwidth=spec.bandwidth,
        average_bandwidth=spec.average_bandwidth,
    )


def spec_of(content: Content) -> ContentSpec:
    """``Content``에서 엔진이 읽는 필드만 담은 ``ContentSpec``을 만든다."""
    return ContentSpec(
        content_type=content.content_type.value,
        url=content.url,
        output_path=content.output_path,
        download_path=content.download_path,
        resolution=content.resolution,
        base_url=content.base_url,
        stream=stream_spec(content.stream),
        selections=tuple(content.selections),
        selection_paths=tuple(content.selection_paths),
    )


def content_of(spec: ContentSpec, job: str) -> Content:
    """``ContentSpec``에서 엔진에 넘길 ``Content``를 만든다. ``id``는 그 건의 ``job``이다."""
    return Content(
        content_type=ContentType(spec.content_type),
        url=spec.url,
        id=job,
        download_path=spec.download_path,
        output_path=spec.output_path,
        resolution=spec.resolution,
        base_url=spec.base_url,
        selections=spec.selections,
        selection_paths=spec.selection_paths,
        stream=stream_key(spec.stream),
    )
