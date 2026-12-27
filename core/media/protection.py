"""받을 수 없는 콘텐츠 보호(DRM)를 매니페스트 · 플레이리스트에서 찾아 막는다 (#912).

앱이 받을 수 있는 암호화는 인증된 세션에 키를 내주는 AES-128 세그먼트 암호화뿐이다(#57).
그 밖의 보호 표시가 하나라도 있으면 받지 않는다. 보호를 풀거나 라이선스 서버에 요청하지
않는다. 표시를 보지 않고 받으면 재생되지 않는 파일이 완료로 남는다.

표시를 읽는 일은 형식마다의 모듈(``core/media/dash.py`` · ``core/media/hls.py``)이 하고,
여기서는 예외로 바꾼다. 요청은 하지 않는다 — 부르는 쪽이 이미 받은 본문을 넘긴다.
"""

from core.engine.decrypt import DecryptionError
from core.media.dash import has_unsupported_protection
from core.media.hls import unsupported_key_method

# 안내 키(번역하지 않은 원문) — 조회(MetadataError)와 다운로드 실패가 같은 키를 쓴다
DRM_PROTECTED = "Content is protected by DRM"


class DrmProtectedError(DecryptionError):
    """지원하지 않는 콘텐츠 보호가 적용된 영상일 때.

    지원하지 않는 방식을 ``DecryptionError``로 거부하던 자리가 있어 그 하위로 둔다. 안내는
    다르다 — 쿠키를 확인해도 받을 수 없다.
    """

    failure_key = DRM_PROTECTED


def check_manifest_protection(xml_text: str) -> None:
    """DASH 매니페스트에 지원하지 않는 보호 표시가 있으면 막는다.

    Raises:
        DrmProtectedError: 지원하지 않는 ``ContentProtection``이 하나라도 있는 경우
    """
    if has_unsupported_protection(xml_text):
        raise DrmProtectedError("매니페스트에 지원하지 않는 ContentProtection이 있다")


def check_playlist_keys(text: str) -> None:
    """HLS 미디어 플레이리스트에 지원하지 않는 키 방식이 있으면 막는다.

    세그먼트 · 초기화 세그먼트 · 키를 요청하기 전에 부른다.

    Raises:
        DrmProtectedError: 지원하지 않는 ``#EXT-X-KEY``가 하나라도 있는 경우
    """
    method = unsupported_key_method(text)
    if method is not None:
        raise DrmProtectedError(f"지원하지 않는 암호화 방식: {method}")
