"""컨텐츠 메타데이터 조회 서비스 (#72, SPEC §5 MetadataService).

ContentWorker(Qt 워커)에 있던 URL 파싱 → API 조회 → 에러 분기 로직을
식 그대로 옮긴 순수 함수들이다. GUI 없이(CLI·헤드리스·테스트) 재사용할 수 있다.

실패는 MetadataError로 던진다. message_key는 번역하지 않은 i18n 키 원문이며,
번역(tr)은 앱 계층 어댑터(ContentWorker)가 담당한다 — core는 Qt 번역기를 모른다.

api 매개변수: HTTP 호출 묶음(NetworkManager 호환 객체)을 주입받는다.
네트워크 계층이 아직 앱 영역(app/network.py)에 있어 core에서 직접
import할 수 없기 때문이다(core→app 의존 금지). 네트워크 계층이 core로
이주하면 기본 구현을 붙일 수 있다.
"""

import logging
from typing import Protocol

import requests

from core.chzzk.url_parser import extract_content_no
from core.media.protection import DRM_PROTECTED, DrmProtectedError
from core.models.content import VideoInfo

logger = logging.getLogger(__name__)

# HTTP 상태 코드 → 안내 키. 404는 삭제·비공개·오타를 구분할 수 없으므로
# 단정하지 않는 중립 문구를 쓴다 (#126). 멤버십 전용의 401은 매니페스트 요청
# 전에 inKey 검사(#55)가 먼저 걸러 "Channel membership required"로 안내된다.
_TRANSPORT_STATUS_KEYS = {
    404: "Video not found",
    401: "Viewing permission required",
    403: "Viewing permission required",
}


# 오류 응답 본문의 code — 서버가 DRM 적용 콘텐츠라 영상 정보를 주지 않는다 (#912)
_DRM_REJECTED_CODE = "9004"


class MetadataApi(Protocol):
    """메타데이터 조회에 필요한 HTTP 호출 묶음 (app.network.NetworkManager 호환).

    매니페스트 조회는 지원하지 않는 보호 표시가 있으면 ``DrmProtectedError``를 낸다 (#912).
    """

    def get_video_info(self, video_no: str, cookies: dict) -> VideoInfo: ...

    def get_video_m3u8_manifest(self, json_str: str) -> tuple: ...

    # get_video_m3u8_streams(json_str, cookies) -> tuple 은 있으면 쓴다 (#318) —
    # 마스터 플레이리스트를 받아 실제 변형으로 목록을 만든다. 없는 구현은 위 메서드로 간다.

    def get_video_dash_manifest(
        self, video_id: str, in_key: str, cookies: dict | None = None
    ) -> tuple: ...

    def get_video_sea_manifest(
        self, video_id: str, in_key: str, cookies: dict | None = None
    ) -> tuple: ...

    def get_clip_info(self, clip_no: str, cookies: dict) -> tuple: ...

    def get_clip_manifest(self, clip_id: str, cookies: dict) -> tuple: ...


class MetadataError(Exception):
    """메타데이터 조회 실패.

    message_key는 번역하지 않은 i18n 키 원문이다(예: "Channel membership required").
    str()은 기존 ContentWorker의 ValueError와 같은 "<url>\\n<메시지>" 구조를 유지한다.
    """

    def __init__(self, message_key: str, url: str) -> None:
        super().__init__(f"{url}\n{message_key}")
        self.message_key = message_key
        self.url = url


def fetch_content(
    vod_url: str, cookies: dict, download_path: str, api: MetadataApi
) -> tuple[tuple, str]:
    """URL 파싱부터 매니페스트 조회까지 수행해 (result, content_type)을 반환한다.

    result는 기존 ContentWorker.finished 시그널 페이로드와 동일한 tuple이다:
    (vod_url, metadata, unique_reps, resolution, base_url, download_path,
    live_rewind_playback_json). content_type은 "video" / "m3u8" / "hls_aes" /
    "clip"이며, "hls_aes"는 AES(SEA) 암호화 VOD다 (#57).

    Raises:
        MetadataError: URL 형식 오류·권한 부족·암호화·매니페스트 실패 등 조회 실패
    """
    content_type, content_no = extract_content_no(vod_url)
    if not content_type or not content_no:
        raise MetadataError("Invalid VOD URL", vod_url)

    # 전송 계층 예외(HTTP 상태·연결 실패)를 MetadataError로 감싼다.
    # NetworkManager가 raise_for_status()로 던지는 원시 requests 예외에는
    # 내부 API URL이 포함되어 있어 그대로 유저에게 노출되면 안 된다 (#126).
    # 원인 예외는 `from e`로 연결해 어댑터의 logger.exception이 상세를 남긴다.
    try:
        if content_type == "video":
            result, encrypted = fetch_video(vod_url, content_no, cookies, download_path, api)
            if result[6]:
                content_type = "m3u8"
            elif encrypted:
                # AES(SEA) 암호화 VOD — HLS(TS) 세그먼트 + 복호화 경로 (#57)
                content_type = "hls_aes"
        elif content_type == "clips":
            content_type = "clip"
            result = fetch_clip(vod_url, content_no, cookies, download_path, api)
    except (requests.HTTPError, DrmProtectedError) as e:
        raise MetadataError(_rejection_key(e), vod_url) from e
    except requests.Timeout as e:
        # 제한 시간에 걸렸다 — 영상 정보 요청은 한 번 더 보낸 뒤다(app/network.py). 연결 실패와
        # 다른 문구로 알린다 (#331). 연결 제한 시간(ConnectTimeout)은 ConnectionError이기도 해
        # 아래 분기보다 먼저 본다
        raise MetadataError("Server response is slow", vod_url) from e
    except requests.ConnectionError as e:
        raise MetadataError("Network connection error", vod_url) from e
    except requests.RequestException as e:
        raise MetadataError("Failed to fetch video information", vod_url) from e

    return result, content_type


def _rejection_key(error: requests.HTTPError | DrmProtectedError) -> str:
    """서버가 거절했거나 DRM이 적용된 영상의 안내 키를 고른다 (#912).

    HTTP 오류는 본문의 code가 DRM 거절이면 DRM 키, 아니면 상태 코드로 고른다.
    """
    if isinstance(error, DrmProtectedError):
        return DRM_PROTECTED
    response = error.response
    if response is None:
        return "Failed to fetch video information"
    try:
        body = response.json()
    except ValueError:  # 본문이 JSON이 아니다
        body = None
    if isinstance(body, dict) and str(body.get("code")) == _DRM_REJECTED_CODE:
        return DRM_PROTECTED
    return _TRANSPORT_STATUS_KEYS.get(response.status_code, "Failed to fetch video information")


def fetch_video(
    vod_url: str, video_no: str, cookies: dict, download_path: str, api: MetadataApi
) -> tuple[tuple, bool]:
    """VOD 메타데이터·매니페스트를 조회한다 (구 ContentWorker.fetchVideo와 동일 로직).

    Returns:
        tuple[tuple, bool]: (result 7-tuple, AES(SEA) 암호화 VOD 여부).
            result의 형식·항목은 기존과 동일하다 — 암호화 여부만 따로 알린다(#57).

    Raises:
        MetadataError: 쿠키 무효(성인)·미지원 암호화·멤버십 필요·매니페스트 실패
        DrmProtectedError: 매니페스트에 지원하지 않는 보호 표시가 있는 경우 — ``fetch_content``가
            MetadataError로 바꾼다 (#912)
    """
    info = api.get_video_info(video_no, cookies)
    encrypted = False
    if info.adult and not info.video_id:
        raise MetadataError("Invalid cookies value", vod_url)
    elif info.encryption_type:
        # AES(SEA) 암호화 VOD (#57). 세그먼트 암호화는 유저 본인 쿠키로 키를
        # 받아 복호화할 수 있으므로 지원한다 — 지원 대상 판정(AES-128-CBC +
        # HTTP 키 시스템)은 매니페스트를 보고 하며, 라이선스 서버형 DRM은
        # DrmProtectedError로 끝난다 (#912). 보호 표시가 없는 매니페스트는
        # 빈 결과로 떨어져 아래 "지원하지 않음" 안내로 간다.
        if not info.in_key and info.membership_benefit_type == "MEMBER_ONLY":
            raise MetadataError("Channel membership required", vod_url)
        encrypted = True
        unique_reps, resolution, base_url = api.get_video_sea_manifest(
            info.video_id, info.in_key, cookies
        )
        if not unique_reps:
            raise MetadataError("Encrypted content is not supported", vod_url)
    elif info.live_rewind_playback_json:
        unique_reps, resolution, base_url = _m3u8_streams(
            api, info.live_rewind_playback_json, cookies
        )
    else:
        # 멤버십 전용 VOD는 권한이 없으면 inKey가 null로 내려온다.
        # 이대로 매니페스트를 요청하면 원인을 알 수 없는 401이 노출되므로 먼저 안내한다 (#55)
        if not info.in_key and info.membership_benefit_type == "MEMBER_ONLY":
            raise MetadataError("Channel membership required", vod_url)
        unique_reps, resolution, base_url = api.get_video_dash_manifest(
            info.video_id, info.in_key, cookies
        )
    if not unique_reps:
        raise MetadataError("Failed to get DASH manifest", vod_url)

    # 네트워크 작업 결과를 tuple 형태로 묶어서 전달
    result = (
        vod_url,
        info.metadata,
        unique_reps,
        resolution,
        base_url,
        download_path,
        info.live_rewind_playback_json,
    )
    return result, encrypted


def _m3u8_streams(api: MetadataApi, playback_json: str, cookies: dict) -> tuple:
    """인코딩 전 다시보기의 해상도 목록 — 마스터 플레이리스트의 실제 변형으로 만든다 (#318).

    마스터 플레이리스트를 받지 못하거나 변형이 없으면 playback 정보의 트랙으로 만든
    목록으로 돌아가고 로그에 남긴다. 그 목록은 영상과 어긋날 수 있다.
    """
    list_streams = getattr(api, "get_video_m3u8_streams", None)
    if list_streams is not None:
        try:
            unique_reps, resolution, base_url = list_streams(playback_json, cookies)
        except (requests.RequestException, ValueError, LookupError) as e:
            logger.warning(
                "마스터 플레이리스트로 해상도 목록을 만들지 못해 playback 정보로 만든다: %s",
                type(e).__name__,
            )
        else:
            if unique_reps:
                return unique_reps, resolution, base_url
            logger.warning("마스터 플레이리스트에 변형이 없어 playback 정보로 목록을 만든다")
    return api.get_video_m3u8_manifest(playback_json)


def fetch_clip(
    vod_url: str, clip_no: str, cookies: dict, download_path: str, api: MetadataApi
) -> tuple:
    """클립 메타데이터·매니페스트를 조회한다 (구 ContentWorker.fetchClip과 동일 로직).

    Raises:
        MetadataError: 미인코딩(.m3u8)·성인 인증 필요·매니페스트 실패
    """
    video_id, vodStatus, metadata = api.get_clip_info(clip_no, cookies)
    if vodStatus == "NONE":
        raise MetadataError("Unencoded Video(.m3u8)", vod_url)

    unique_reps, resolution, base_url, error = api.get_clip_manifest(video_id, cookies)
    if error and error.get("errorCode") == "ADULT_AUTH_REQUIRED":
        raise MetadataError("Invalid cookies value", vod_url)

    if not unique_reps:
        raise MetadataError("Failed to get DASH manifest", vod_url)

    return (vod_url, metadata, unique_reps, resolution, base_url, download_path, None)
