"""다운로드 경로의 HTTP 전송 계층 이음매 (#814).

다운로드 경로(받기 루프 · HEAD 크기 조회 · 플레이리스트 · 초기화 세그먼트)는 이 모듈의
``get_thread_session()``이 돌려주는 전송(``Transport``)만 거친다. 전송은 ``requests``
응답과 같은 모양의 응답(``TransportResponse``)을 돌려준다. 클라이언트를 바꿀 때는 이 모듈의
구현만 바꾸고 받기 루프는 그대로 둔다(#396 — 바깥에서 읽기를 끊을 수 있는 클라이언트로 바꾼다).

지금 구현(``RequestsTransport``)은 ``requests`` 그대로다. 시간 제한 · 쿠키 · 리다이렉트 ·
프록시 · CA · 예외는 전에 ``requests.Session``을 직접 부를 때와 같다. 전송 계층은 예외를
감싸지 않는다 — ``requests`` 예외가 그대로 올라와 엔진의 연결 오류 판정(``NetworkLostError``)과
실패 키가 그대로 받는다.

테스트는 받기 모듈의 ``get_thread_session`` 자리에 가짜 세션을 꽂는다. 그 이름이 이 이음매다.
가짜 세션은 아래 두 Protocol의 모양만 맞추면 된다 — ``requests.Session``도 그 모양이다.
"""

from collections.abc import Iterator, Mapping
from types import TracebackType
from typing import Protocol, Self

import requests

from core.engine import session as requests_sessions


class TransportResponse(Protocol):
    """다운로드 경로가 읽는 응답 모양 — ``requests.Response``와 같은 이름 · 뜻이다.

    ``with``로 열면 나갈 때 닫는다. 스트리밍 요청의 본문은 ``iter_content``로,
    스트리밍하지 않은 요청의 본문은 ``content`` · ``text``로 읽는다.
    """

    @property
    def status_code(self) -> int:
        """HTTP 상태 코드."""
        ...

    @property
    def headers(self) -> Mapping[str, str]:
        """응답 헤더 — 이름의 대소문자를 가리지 않는다."""
        ...

    @property
    def content(self) -> bytes:
        """본문 전체."""
        ...

    @property
    def text(self) -> str:
        """본문 전체를 응답의 문자 인코딩으로 푼 문자열."""
        ...

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        """본문을 ``chunk_size``바이트씩 읽는다(마지막 조각은 짧을 수 있다)."""
        ...

    def raise_for_status(self) -> None:
        """4xx · 5xx면 ``requests.HTTPError``를 던진다."""
        ...

    def close(self) -> None:
        """응답을 닫고 연결을 놓는다. 다 읽지 않은 본문은 버린다."""
        ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


class Transport(Protocol):
    """다운로드 경로가 요청을 보내는 자리 — 워커 스레드 하나가 하나를 쓴다."""

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        timeout: float | None = None,
    ) -> TransportResponse:
        """GET을 보낸다. 리다이렉트는 따라간다.

        Args:
            headers: 이 요청에만 더할 헤더(범위 요청의 ``Range`` 등)
            stream: 참이면 본문을 ``iter_content``로 나눠 읽는다. 거짓이면 다 받아 둔다
            timeout: 연결 · 읽기 한 번의 한도(초)
        """
        ...

    def head(self, url: str, *, timeout: float | None = None) -> TransportResponse:
        """HEAD를 보낸다. 리다이렉트는 따라가지 않는다."""
        ...


class RequestsResponse:
    """``requests.Response``를 ``TransportResponse`` 모양으로 내놓는다 — 모든 일을 그대로 맡긴다.

    ``raise_for_status``가 던지는 ``requests.HTTPError``의 ``response``는 감싼 응답이다.
    """

    __slots__ = ("_response",)

    def __init__(self, response: requests.Response) -> None:
        self._response = response

    @property
    def status_code(self) -> int:
        """HTTP 상태 코드."""
        return self._response.status_code

    @property
    def headers(self) -> Mapping[str, str]:
        """응답 헤더 — ``requests``의 대소문자 무시 사전 그대로다."""
        return self._response.headers

    @property
    def content(self) -> bytes:
        """본문 전체."""
        return self._response.content

    @property
    def text(self) -> str:
        """본문 전체를 ``requests``가 고른 문자 인코딩으로 푼 문자열."""
        return self._response.text

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        """본문을 ``chunk_size``바이트씩 읽는다 — 끊김은 ``requests`` 예외로 올라온다."""
        return self._response.iter_content(chunk_size=chunk_size)

    def raise_for_status(self) -> None:
        """4xx · 5xx면 ``requests.HTTPError``를 던진다."""
        self._response.raise_for_status()

    def close(self) -> None:
        """응답을 닫고 연결을 놓는다."""
        self._response.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class RequestsTransport:
    """``requests.Session`` 하나로 요청을 보내는 전송.

    인자의 기본값(``headers=None`` · ``stream=False``)은 ``requests``가 인자를 빼고 불렀을 때와
    같은 결과를 낸다. ``allow_redirects`` · 프록시 · CA는 넘기지 않아 세션을 직접 부를 때와 같은
    기본값(GET은 리다이렉트를 따라감 · HEAD는 따라가지 않음)을 쓴다.
    """

    __slots__ = ("_session",)

    def __init__(self, session: requests.Session) -> None:
        self._session = session

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        timeout: float | None = None,
    ) -> RequestsResponse:
        """GET을 보낸다 — ``requests.Session.get``과 같다."""
        response = self._session.get(url, headers=headers, stream=stream, timeout=timeout)
        return RequestsResponse(response)

    def head(self, url: str, *, timeout: float | None = None) -> RequestsResponse:
        """HEAD를 보낸다 — ``requests.Session.head``와 같다."""
        return RequestsResponse(self._session.head(url, timeout=timeout))


def get_thread_session() -> Transport:
    """호출한 스레드의 전송을 돌려준다 — 다운로드 경로의 이음매다.

    전송은 그 스레드 전용 ``requests.Session``(``core.engine.session.get_thread_session``)을
    부를 때마다 찾아 감싼다. 그래서 같은 스레드의 세션에 단 응답 hook(구간 입력의 조회 시간
    재기)이 이 전송으로 보낸 요청에도 그대로 불린다.

    받기 모듈은 이 함수를 같은 이름으로 가져와 부른다. 테스트가 그 이름에 가짜 세션을 꽂으므로
    이름을 바꾸지 않는다.
    """
    return RequestsTransport(requests_sessions.get_thread_session())
