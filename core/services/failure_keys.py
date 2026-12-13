"""다운로드 실패 예외를 안내 키로 고른다 — 엔진 쪽(서비스 핸들)이 고르고 화면 쪽은 키만 받는다 (#484).

#134에서 뷰모델에 두었던 판정을 옮겼다. 예외 객체가 화면 쪽으로 넘어가지 않게 —
화면 쪽은 키를 번역 문구로 바꾸기만 한다.

키는 예외를 만든 모듈이 예외 클래스의 ``failure_key``로 정한다(#802). 이 모듈은 그 속성을
``getattr``로만 읽어 chzzk · sections 같은 다른 core 패키지를 import하지 않는다 — 엔진을
다른 프로세스로 나누면 실패는 이 키 문자열로 경계를 넘는다.
"""

import requests


def failure_message_key(exc: BaseException) -> str | None:
    """다운로드 실패 예외를 안내 키로 매핑한다 (#134, #127의 조회 경로 방식).

    원시 예외 문자열은 유저에게 보내지 않는다 — PostprocessError는 ffmpeg
    stderr·실행 경로를, OSError는 전체 파일 경로를 품는다. 상세는 다운로드
    로그가 이미 담당한다. 매핑에 없는 예외는 None(사유 생략)으로 둔다.

    ① 엔진이 적어 둔 ``space_key`` ② 예외 클래스의 ``failure_key`` ③ 제3자 · 내장 예외
    (``requests`` · ``OSError``) 차례로 본다. ``failure_key``를 든 예외 가운데
    ``requests.ConnectionError``(``NetworkLostError``) · ``OSError``(``DiskSpaceError`` ·
    ``FileSizeLimitError``)의 하위가 있으므로 ②가 ③보다 먼저여야 한다 (#802).
    """
    space_key = getattr(exc, "space_key", None)
    if space_key:
        # 쓰다가 공간이 없어 난 실패 (#309) — 엔진이 적어 둔 키를 다른 판정보다 먼저 쓴다.
        # 자르다 난 실패여도 원인이 공간 부족(또는 FAT의 파일 크기 한계)이면 그것으로 알린다
        return space_key
    failure_key = getattr(exc, "failure_key", None)
    if failure_key:
        return failure_key
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        if status in (401, 403):
            return "Viewing permission required"
        if status == 404:
            return "Video not found"
        return "Network connection error"
    if isinstance(exc, requests.RequestException):
        return "Network connection error"
    if isinstance(exc, OSError):
        return "Failed to save file"
    return None
