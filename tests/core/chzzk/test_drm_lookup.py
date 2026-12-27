"""DRM이 적용된 영상의 조회 — 카드를 만들지 않고 DRM 안내 키로 끝나는지 (#912).

``NetworkManager``까지 실제 경로를 타고 HTTP 응답만 만든 것으로 바꾼다. 기대 키는 제품 상수가
아니라 번역 원문을 그대로 적는다.
"""

import json
from collections.abc import Callable

import pytest
import requests

import app.network as network
from app.network import NetworkManager
from core.chzzk.metadata_service import MetadataError, fetch_content

VOD_URL = "https://chzzk.naver.com/video/1"
CLIP_URL = "https://chzzk.naver.com/clips/clipUID"
DRM = "Content is protected by DRM"
NOT_SUPPORTED = "Encrypted content is not supported"
NO_MANIFEST = "Failed to get DASH manifest"

WIDEVINE = '<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>'
PLAYREADY = '<ContentProtection schemeIdUri="urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95"/>'
CENC = '<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>'
SEA = (
    '<ContentProtection schemeIdUri="urn:mpeg:dash:sea:2012">'
    '<sea:SegmentEncryption encryptionSystemUrn="urn:mpeg:dash:sea:aes128-cbc:2013"/>'
    '<sea:KeySystem keySystemUrn="urn:mpeg:dash:sea:keysys:http:2013"/></ContentProtection>'
)
# HTTP로 키를 내주지 않는 SEA — 앱이 지원하지 않는 키 시스템이다
SEA_OTHER_KEYSYS = SEA.replace("keysys:http:2013", "keysys:other:2013")
BASE_URL = "<BaseURL>https://example.invalid/1080.mp4</BaseURL>"


def _mpd(protection: str = "", base_url: str = "", audio_protection: str = "") -> str:
    """1080p 비디오 하나와 오디오 하나를 담은 매니페스트. 보호 표시는 AdaptationSet 바로 아래에도 둔다."""
    return (
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:nvod="urn:naver:vod:2020" '
        'xmlns:sea="urn:mpeg:dash:schema:sea:2012"><Period>'
        '<AdaptationSet><Representation width="1920" height="1080" bandwidth="1" '
        f'nvod:m3u="https://example.invalid/media.m3u8">{protection}{base_url}</Representation>'
        f'</AdaptationSet><AdaptationSet mimeType="audio/mp4">{audio_protection}'
        '<Representation bandwidth="1"/></AdaptationSet></Period></MPD>'
    )


def _response(body: str, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = body.encode("utf-8")
    response.encoding = "utf-8"
    response.url = "https://api.chzzk.naver.com/service/v2/videos/1"
    return response


def _info(encryption_type: str | None) -> str:
    return json.dumps(
        {"content": {"videoId": "vid", "inKey": "key", "encryptionType": encryption_type}}
    )


@pytest.fixture
def serve(monkeypatch) -> Callable[..., list[str]]:
    """응답을 차례로 내준다. 돌려주는 목록에 보낸 요청의 주소가 쌓인다."""

    def install(*responses: requests.Response) -> list[str]:
        queue = list(responses)
        urls: list[str] = []

        def get(url: str, **_kwargs: object) -> requests.Response:
            urls.append(url)
            return queue.pop(0)

        monkeypatch.setattr(network._session, "get", get)
        return urls

    return install


def _lookup_key(url: str = VOD_URL) -> str:
    """조회가 끝난 안내 키를 돌려준다. 카드를 만들 결과가 나오면 실패다."""
    with pytest.raises(MetadataError) as info:
        fetch_content(url, {}, "downloads", api=NetworkManager)
    assert info.value.url == url
    return info.value.message_key


@pytest.mark.parametrize("url", [VOD_URL, CLIP_URL], ids=["video", "clip"])
@pytest.mark.parametrize("code", [9004, "9004"], ids=["number", "text"])
def test_drm_rejection_code_becomes_the_drm_notice(serve, code: int | str, url: str) -> None:
    """정보 조회의 오류 응답에 code 9004가 있으면 DRM 안내 키여야 한다.

    HTTP 500 · {"code": 9004}
    -> DRM 키, 요청 1건
    """
    urls = serve(_response(json.dumps({"code": code, "message": "m"}), 500))

    assert _lookup_key(url) == DRM
    assert len(urls) == 1


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (500, '{"code": 500}', "Failed to fetch video information"),
        (500, "{}", "Failed to fetch video information"),
        (500, "[9004]", "Failed to fetch video information"),
        (500, "<html>9004</html>", "Failed to fetch video information"),
        (500, "", "Failed to fetch video information"),
        (401, '{"code": 401}', "Viewing permission required"),
        (404, '{"code": 404}', "Video not found"),
    ],
    ids=["other-code", "no-code", "not-object", "not-json", "empty", "401", "404"],
)
def test_other_error_responses_keep_their_notice(
    serve, status: int, body: str, expected: str
) -> None:
    """오류 응답에 code 9004가 없으면 HTTP 상태로 고른 안내 키여야 한다.

    상태 · 본문은 주석의 표
    -> 표의 키
    """
    serve(_response(body, status))

    assert _lookup_key() == expected


@pytest.mark.parametrize("encryption_type", [None, "AES"], ids=["type-null", "type-aes"])
@pytest.mark.parametrize("base_url", ["", BASE_URL], ids=["no-base-url", "base-url"])
@pytest.mark.parametrize(
    "protection",
    [WIDEVINE + PLAYREADY, CENC, SEA + WIDEVINE, WIDEVINE + SEA, SEA_OTHER_KEYSYS],
    ids=["widevine-playready", "cenc", "aes-then-drm", "drm-then-aes", "sea-other-keysys"],
)
def test_manifest_with_unsupported_protection_becomes_the_drm_notice(
    serve, encryption_type: str | None, base_url: str, protection: str
) -> None:
    """매니페스트에 지원하지 않는 ContentProtection이 있으면 DRM 안내 키여야 한다.

    encryptionType null · "AES", BaseURL 있음 · 없음, 보호 표시 다섯 가지
    -> 모두 DRM 키, 요청 2건(영상 정보 · 매니페스트)
    """
    urls = serve(_response(_info(encryption_type)), _response(_mpd(protection, base_url)))

    assert _lookup_key() == DRM
    assert len(urls) == 2


def test_protection_on_another_adaptation_set_becomes_the_drm_notice(serve) -> None:
    """보호 표시가 오디오 AdaptationSet에만 있어도 DRM 안내 키여야 한다.

    비디오는 표시 없음 + BaseURL, 오디오 AdaptationSet에 Widevine
    -> DRM 키
    """
    serve(_response(_info(None)), _response(_mpd(base_url=BASE_URL, audio_protection=WIDEVINE)))

    assert _lookup_key() == DRM


@pytest.mark.parametrize(
    ("encryption_type", "manifest", "content_type", "base_url"),
    [
        (None, _mpd(base_url=BASE_URL), "video", "https://example.invalid/1080.mp4"),
        ("AES", _mpd(SEA), "hls_aes", "https://example.invalid/media.m3u8"),
    ],
    ids=["plain", "aes"],
)
def test_supported_videos_are_still_found(
    serve, encryption_type: str | None, manifest: str, content_type: str, base_url: str
) -> None:
    """평문 영상과 지원하는 AES(SEA) 영상은 받을 주소와 종류가 나와야 한다.

    보호 표시 없음 · 지원하는 SEA 하나
    -> 종류와 주소가 표의 값, 요청 2건
    """
    urls = serve(_response(_info(encryption_type)), _response(manifest))

    result, found = fetch_content(VOD_URL, {}, "downloads", api=NetworkManager)

    assert (found, result[4]) == (content_type, base_url)
    assert len(urls) == 2


@pytest.mark.parametrize(
    ("encryption_type", "protection", "expected"),
    [("AES", "", NOT_SUPPORTED), (None, SEA, NO_MANIFEST)],
    ids=["type-without-mark", "aes-mark-without-type"],
)
def test_manifests_without_a_drm_mark_keep_their_notice(
    serve, encryption_type: str | None, protection: str, expected: str
) -> None:
    """DRM 표시가 없는 매니페스트의 조회 실패는 전과 같은 안내 키여야 한다.

    encryptionType "AES" + 표시 없음 · null + 지원하는 SEA(BaseURL 없음)
    -> 암호화 미지원 키 · 매니페스트 실패 키
    """
    serve(_response(_info(encryption_type)), _response(_mpd(protection)))

    assert _lookup_key() == expected
