"""손상된 세그먼트 응답의 로그 줄과, 손상 캐시를 피하는 복구 경로를 만든다 (#375).

받기와 다시 받기의 판정은 다운로더(core/sources/m3u8_downloader.py)가 한다.
"""

import dataclasses
from urllib.parse import urlsplit

# 손상 응답의 로그에 적는 캐시 상태 헤더 — CDN마다 이름이 다르다. 온 것만 적는다 (#375)
_CACHE_STATUS_HEADERS = ("X-Cache", "X-Cache-Status", "Cache-Status", "CF-Cache-Status")
# 헤더 값을 로그에 적을 때의 최대 글자 수 — 긴 값이 줄을 채우지 않게 자른다
_LOGGED_HEADER_CHARS = 80


@dataclasses.dataclass
class _CorruptTrail:
    """세그먼트 하나가 이 실행에서 받은 손상 응답 — 로그 줄을 묶는 데 쓴다 (#375)."""

    count: int = 0  # 받은 손상 응답 수
    unlogged: int = 0  # 자세한 줄 없이 센 손상 응답 수
    logged_on_alternate: bool = False  # 복구 경로에서 받은 손상을 자세히 남겼는가


def _header_for_log(headers, name: str) -> str:
    """로그에 적을 응답 헤더 값 — 없으면 "-". 제어 문자는 빼고 길면 자른다 (#375)."""
    value = headers.get(name) if headers is not None else None
    text = "".join(character for character in str(value) if character.isprintable())
    return text[:_LOGGED_HEADER_CHARS] if value is not None and text else "-"


def _corrupt_response_line(
    number: int, received: int, headers, attempt: int, path: str, recovery: str
) -> str:
    """손상 응답 한 번의 판단 근거 한 줄 (#375).

    받은 길이 · 선언한 길이 · 캐시 판단 근거(ETag · Age · 캐시 상태 헤더)와, 이 세그먼트의 몇 번째
    요청인지 · 어느 경로로 받았는지 · 복구 경로로 바꾸는지를 적는다. 주소는 적지 않는다 — 헤더
    값에 섞인 주소의 토큰은 로그 포매터가 가린다(``RedactingFormatter``).

    Args:
        number: 세그먼트 번호(1부터 — 기존 줄과 같다)
        path: ``original``(원래 경로) · ``alternate``(복구 경로)
        recovery: ``switching``(이 응답으로 복구 경로로 바꾼다) · ``already``(이미 복구 경로다) ·
            ``unavailable``(복구 경로가 없는 서버다) · ``not retried``(이 세그먼트를 다시 받지 않는다)
    """
    cache = [
        f"{name}={_header_for_log(headers, name)}"
        for name in _CACHE_STATUS_HEADERS
        if _header_for_log(headers, name) != "-"
    ]
    return (
        f"Segment {number}: corrupt response - received {received} bytes, "
        f"Content-Length {_header_for_log(headers, 'Content-Length')}, "
        f"ETag {_header_for_log(headers, 'ETag')}, Age {_header_for_log(headers, 'Age')}, "
        f"cache {'; '.join(cache) or '-'}, attempt {attempt}, path {path}, recovery {recovery}"
    )


def _cache_recovery_url(url: str) -> str:
    """실측된 네이버 CDN에서 손상 캐시를 피하도록 파일 앞 구분자를 중복한다.

    2026-10-12 실측: 일반 요청·Range·no-cache·쿼리 변경 모두 같은 손상 본문을
    반환했지만 이 경로는 정상 본문을 반환했다. 호스트·파일·인증 정보는 유지한다.
    다른 서버의 경로 의미는 알 수 없으므로 이 CDN에만 적용한다. 수신 후 구조 검사는
    그대로 수행하며 반복 실패해도 구분자를 계속 늘리지 않는다.
    """
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "ex-nlive-slitvod-streaming.navercdn.com":
        return url
    directory, separator, filename = parsed.path.rpartition("/")
    if not separator or not filename or directory.endswith("/"):
        return url
    return parsed._replace(path=directory + "//" + filename).geturl()
