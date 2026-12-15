"""requests.Session 관리 모듈 (#62, 원본 #31).

공유 세션과 스레드로컬 세션 헬퍼는 Qt와 무관한 인프라 코드이므로 core로 이주했다.
쿠키 저장 차단 정책과 스레드로컬 방식은 #35에서 검증된 동작을 그대로 유지한다.

다운로드 경로는 이 세션을 직접 부르지 않고 전송 계층 이음매(``core.engine.transport``)를
거친다(#814). 이음매의 ``requests`` 구현이 스레드로컬 세션을 이 모듈에서 가져간다.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.cookiejar import DefaultCookiePolicy

import requests


def _make_session() -> requests.Session:
    """연결 재사용용 Session을 만든다 (#31).

    기존에는 매 호출 requests.get()이 독립적이라 응답의 Set-Cookie가 다음 요청으로
    이어지지 않았다. 이 이슈는 연결 재사용만 도입하므로, 응답 쿠키 저장을 차단해
    쿠키 동작을 기존과 동일하게 유지한다. 요청별 cookies= 인자는 그대로 전송된다.
    """
    session = requests.Session()
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    return session


# API 호출용 모듈 수준 공유 세션.
# 응답 쿠키를 저장하지 않으므로 여러 스레드에서 호출해도 상태 공유 문제가 없다.
_session = _make_session()

# 다운로드 워커용 스레드로컬 세션 저장소
_thread_local = threading.local()


def existing_thread_session() -> requests.Session | None:
    """호출한 스레드 전용 Session이 이미 있으면 돌려준다 — 없으면 만들지 않고 None (#396).

    pycurl 전송이 이 세션에 단 응답 hook을 부를 때 쓴다. hook을 단 적이 없는 스레드에 세션을
    새로 만들지 않는다.
    """
    return getattr(_thread_local, "session", None)


def get_thread_session() -> requests.Session:
    """호출한 스레드 전용 Session을 반환한다 (없으면 생성).

    requests.Session은 스레드 간 완전한 안전이 보장되지 않으므로, 다운로드 워커처럼
    동시 요청이 많은 경로는 스레드마다 별도 Session을 사용해 연결 재사용만 취한다.
    """
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = _make_session()
        _thread_local.session = session
    return session


class ResponseRelay:
    """다른 스레드가 받은 응답을, 일을 맡긴 스레드의 세션 응답 hook으로 넘긴다 (#822).

    일을 여러 스레드에 나눠 맡기면(moov 조각 받기) 맡은 스레드의 응답은 그 스레드의 세션
    hook만 지난다. 맡긴 스레드의 세션에 단 hook(구간 입력의 조회 시간 재기)은 그 응답을 보지
    못한다. 맡은 스레드에서 응답을 모았다가(``collecting``) 맡긴 스레드가 일을 거둔 뒤 자기
    세션 hook으로 넘긴다(``relay``).

    모은 응답은 이 객체 하나에만 쌓인다 — 맡기는 일 한 번마다 새로 만들므로, 두 일이 동시에
    돌아도 서로의 응답이 섞이지 않는다. hook은 맡긴 스레드에서 불리므로, 스레드를 가려 세는
    hook도 그대로 센다.
    """

    def __init__(self) -> None:
        self._responses: list = []  # 맡은 스레드들이 받은 응답, 받은 차례
        self._lock = threading.Lock()

    @classmethod
    def for_current_thread(cls) -> "ResponseRelay | None":
        """지금 스레드의 세션에 응답 hook이 있으면 새 중계를 돌려준다. 없으면 None이다.

        넘길 곳이 없으면 맡은 스레드에 세션을 만들지도, 응답을 모으지도 않는다.
        """
        session = existing_thread_session()
        if session is None or not session.hooks.get("response"):
            return None
        return cls()

    @contextmanager
    def collecting(self) -> Iterator[None]:
        """이 안에서 이 스레드의 세션으로 받은 응답을 모은다. 나가면 단 hook을 뗀다."""
        hooks = get_thread_session().hooks["response"]
        hooks.append(self._collect)
        try:
            yield
        finally:
            hooks.remove(self._collect)

    def relay(self) -> None:
        """모은 응답을 지금 스레드의 세션 응답 hook에 받은 차례대로 넘긴다.

        맡긴 스레드가 맡은 일을 다 거둔 뒤에 부른다. 일이 실패했어도 부른다 — 받은 응답은
        받은 것이다. 넘긴 응답은 비운다(두 번 넘기지 않는다).
        """
        with self._lock:
            responses, self._responses = self._responses, []
        session = existing_thread_session()
        if session is None:
            return
        for response in responses:
            for hook in list(session.hooks.get("response", [])):
                hook(response)

    def _collect(self, response, *args, **kwargs) -> None:
        with self._lock:
            self._responses.append(response)
