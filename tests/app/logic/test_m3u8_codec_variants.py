"""같은 해상도에 HEVC · AVC 변형이 함께 있는 다시보기 — 다운로드와 구간 창이 받는 변형 (#693).

요청은 보내지 않는다 — 영상 정보와 마스터 플레이리스트 응답만 대역으로 바꾼다.
"""

import json
from types import SimpleNamespace

import pytest

import app.download.resolvers as resolvers
import app.network as network
import app.section_input.basis as section_basis
from app.network import NetworkManager
from app.viewmodels.content_item import ContentItem
from core.models.content import Content, ContentType, StreamKey, VideoInfo
from tests.mocks.mock_http import MockResponse

VOD_URL = "https://chzzk.naver.com/video/1"
BASE = "https://example.invalid/live/"
KEY = StreamKey(1920, 1080, 60.0, 8192000)

HEVC_LINES = (
    '#EXT-X-STREAM-INF:BANDWIDTH=8192000,CODECS="hvc1.1.2.L123.90,mp4a.40.2",'
    "RESOLUTION=1920x1080,FRAME-RATE=60.00\nhevc/chunklist.m3u8\n"
)
AVC_LINES = (
    '#EXT-X-STREAM-INF:BANDWIDTH=8192000,CODECS="avc1.64002A,mp4a.40.2",'
    "RESOLUTION=1920x1080,FRAME-RATE=60.00\navc/chunklist.m3u8\n"
)
MASTERS = {
    "hevc-first": "#EXTM3U\n" + HEVC_LINES + AVC_LINES,
    "avc-first": "#EXTM3U\n" + AVC_LINES + HEVC_LINES,
}

PLAYBACK = json.dumps(
    {
        "media": [
            {
                "path": BASE + "master.m3u8",
                "encodingTrack": [
                    {
                        "encodingTrackId": name,
                        "videoWidth": 1920,
                        "videoHeight": 1080,
                        "videoBitRate": 8000000,
                        "audioBitRate": 192000,
                        "videoFrameRate": "60.0",
                        "avoidReencoding": False,
                    }
                    for name in ("1080p-hevc", "1080p")
                ],
            }
        ]
    }
)
NO_TRACKS = json.dumps({"media": [{"path": BASE + "master.m3u8", "encodingTrack": []}]})


@pytest.fixture(params=MASTERS.values(), ids=MASTERS)
def serve(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """영상 정보와 마스터 플레이리스트 요청에 표본으로 답하게 한다."""
    info = VideoInfo(
        video_id=None,
        in_key=None,
        adult=False,
        vod_status=None,
        live_rewind_playback_json=PLAYBACK,
        membership_benefit_type=None,
        encryption_type=None,
        metadata={},
    )
    monkeypatch.setattr(resolvers, "_load_cookies", lambda: {})
    monkeypatch.setattr(NetworkManager, "get_video_info", lambda content_no, cookies: info)
    monkeypatch.setattr(
        network._session, "get", lambda url, **kwargs: MockResponse(text=request.param)
    )


def _content(stream: StreamKey | None) -> Content:
    return Content(
        content_type=ContentType.CHZZK_VIDEO_M3U8, url=VOD_URL, resolution=1080, stream=stream
    )


def test_loaded_list_has_one_entry_per_shown_text(serve: None) -> None:
    """불러온 해상도 목록에 해상도와 표시할 프레임률이 같은 항목이 둘 있으면 안 된다.

    1920x1080 60fps HEVC · AVC
    -> (1080, 60) 하나, 스트림 값 KEY, 자동 해상도 1080
    """
    entries, resolution, _base_url = NetworkManager.get_video_m3u8_streams(PLAYBACK, {})

    assert [(entry[0], ContentItem.rep_frame_rate(entry)) for entry in entries] == [(1080, 60)]
    assert (entries[0].stream, resolution) == (KEY, 1080)


@pytest.mark.parametrize("stream", [KEY, None], ids=["key", "no-key"])
def test_download_resolves_the_avc_variant(serve: None, stream: StreamKey | None) -> None:
    """다운로드 주소는 스트림 값이 있든 없든 AVC 변형의 것이어야 한다.

    stream = KEY · None, 해상도 1080
    -> avc/chunklist.m3u8
    """
    assert resolvers.resolve_m3u8_base_url(_content(stream)) == BASE + "avc/chunklist.m3u8"


def test_download_without_tracks_resolves_the_avc_variant(serve: None) -> None:
    """playback 정보에 트랙이 없어 세로값으로 찾을 때도 AVC 변형을 받아야 한다.

    트랙 없는 playback 정보, 스트림 값 없음, 해상도 1080
    -> avc/chunklist.m3u8
    """
    url = NetworkManager.get_video_m3u8_base_url(NO_TRACKS, 1080, {})

    assert url == BASE + "avc/chunklist.m3u8"


class _Reached(Exception):
    """구간 창이 플레이리스트를 받으려는 자리에 닿았다."""


@pytest.mark.parametrize("stream", [KEY, None], ids=["key", "no-key"])
def test_section_window_reads_the_avc_variant(
    serve: None, monkeypatch: pytest.MonkeyPatch, stream: StreamKey | None
) -> None:
    """구간 창은 다운로드와 같은 AVC 변형의 플레이리스트를 읽어야 한다.

    item(stream = KEY · None, 해상도 1080)으로 probe_fmp4
    -> 플레이리스트를 받는 주소가 avc/chunklist.m3u8
    """
    seen: list[str] = []

    def fetch_head(base_url: str, segment_dir: str | None) -> None:
        seen.append(base_url)
        raise _Reached

    monkeypatch.setattr(section_basis, "fetch_fmp4_head", fetch_head)
    item = SimpleNamespace(vod_url=VOD_URL, resolution=1080, stream=stream)

    with pytest.raises(_Reached):
        section_basis.probe_fmp4(item)

    assert seen == [BASE + "avc/chunklist.m3u8"]
