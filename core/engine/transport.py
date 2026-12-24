"""다운로드 경로의 HTTP 전송 계층 이음매 (#814).

다운로드 경로(받기 루프 · HEAD 크기 조회 · 플레이리스트 · 초기화 세그먼트)는 이 모듈의
``get_thread_session()``이 돌려주는 전송(``Transport``)만 거친다. 전송은 ``requests``
응답과 같은 모양의 응답(``TransportResponse``)을 돌려준다. 클라이언트를 바꿀 때는 이 모듈의
구현만 바꾸고 받기 루프는 그대로 둔다(#396 — 바깥에서 읽기를 끊을 수 있는 클라이언트로 바꾼다).

구현은 둘이다.

- ``CurlTransport``(기본, #396): pycurl(libcurl)로 받는다. 워커가 전송 안에서 기다리는 동안 엔진이
  ``TransferWatch``로 멎은 시간을 읽고 바깥에서 취소할 수 있다 — requests는 읽기 시간 제한 말고는
  기다리는 읽기를 끊을 수단이 없었다. 시간 제한 · 쿠키 · 리다이렉트 · 프록시 · CA는 requests와
  맞추고, 오류는 requests가 같은 상황에서 던지는 예외로 올린다 — 엔진의 연결 오류 판정
  (``NetworkLostError``)과 실패 키가 그대로 받는다
- ``RequestsTransport``: ``requests`` 그대로다. 환경 변수 ``CVDV2_HTTP_TRANSPORT=requests``로
  고른다(되돌리기 · 비교용). 기다리는 읽기를 끊지 못하므로 멎은 요청 취소가 듣지 않는다

테스트는 받기 모듈의 ``get_thread_session`` 자리에 가짜 세션을 꽂는다. 그 이름이 이 이음매다.
가짜 세션은 아래 두 Protocol의 모양만 맞추면 된다 — ``requests.Session``도 그 모양이다.
"""

import logging
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from types import TracebackType
from typing import TYPE_CHECKING, Protocol, Self

import requests
import requests.certs
import requests.utils
from requests.structures import CaseInsensitiveDict

from core.engine import session as requests_sessions
from core.engine.latency import RequestLatency

if TYPE_CHECKING:
    # pycurl은 CurlTransport를 처음 만들 때 불러온다 — 실행 파일에 빠져도 앱이 뜨고 환경 변수로
    # requests 전송을 고를 수 있게 한다(#396)
    import pycurl

logger = logging.getLogger(__name__)

# 이 환경 변수가 "requests"면 다운로드 경로가 pycurl 대신 requests 구현으로 받는다(#396) — 되돌리기 ·
# 비교용이다. 요청마다 읽으므로 실행 중에 바꾸면 그 뒤에 만드는 요청부터 따른다
TRANSPORT_ENV = "CVDV2_HTTP_TRANSPORT"
REQUESTS_TRANSPORT = "requests"  # TRANSPORT_ENV에 넣으면 requests 구현을 쓰는 값

CANCEL_STALL = "stall"  # 받은 바이트 없이 정한 시간이 지나 엔진이 취소했다(#396)
CANCEL_STOP = "stop"  # 다운로드를 중지해 엔진이 취소했다
CANCEL_BROKEN = "broken"  # HTTP/2 풀을 더 쓸 수 없다 — 다시 요청하면 스레드별 전송으로 간다(#814)

_PUMP_WAIT_SECONDS = 0.1  # 받을 것이 없을 때 소켓을 기다리는 한 번의 길이(초) — 취소를 보는 간격
_EARLY_WAIT_SECONDS = 0.1  # 조각이 다 차기를 기다리는 시간(초) — 넘으면 받은 만큼 먼저 준다 (#877)
_IDLE_SLEEP_SECONDS = 0.01  # libcurl이 기다릴 소켓을 주지 않을 때 쉬는 시간(초) — 헛돌기 막기
_MAX_REDIRECTS = 30  # GET이 따라가는 리다이렉트 수 한도 — requests 기본값과 같다
_SUPPRESS_CONNECT_HEADERS = 265  # CURLOPT_SUPPRESS_CONNECT_HEADERS — pycurl에 이름이 없다
# libcurl이 풀 수 있는 본문 압축만 알린다. requests가 알리는 목록(gzip · deflate)과 같다.
# 값은 그 압축을 풀 수 있다는 libcurl 기능 표시의 pycurl 이름이다
_DECODABLE = {"gzip": "VERSION_LIBZ", "deflate": "VERSION_LIBZ"}
_pycurl_missing_reported = False  # pycurl을 불러오지 못했다는 로그를 이미 남겼는가 — 한 번만 남긴다


class TransferCancelled(requests.ConnectionError):
    """엔진이 전송을 취소했다 — 받기 루프의 요청 예외 처리가 그대로 받는다 (#396).

    연결 오류의 하위다. 엔진은 사유(``reason``)를 보고 실패와 따로 센다 — 멎어서 취소한 요청은
    다시 요청하고, 중지로 취소한 요청은 다시 넣지 않는다.
    """

    def __init__(self, reason: str, stalled_seconds: float = 0.0) -> None:
        super().__init__(f"전송 취소 — {reason}")
        self.reason = reason  # CANCEL_STALL · CANCEL_STOP · CANCEL_BROKEN
        self.stalled_seconds = stalled_seconds  # 취소할 때까지 받은 바이트 없이 지난 시간(초)


class LinkDownError(requests.ConnectionError):
    """pycurl 전송이 회선 끊김으로 본 실패 — 서버에 닿지 못했거나 응답 머리 전에 끊겼다 (#396).

    연결 거부(``E_COULDNT_CONNECT``) · 이름 풀이 실패(``E_COULDNT_RESOLVE_HOST``) · 연결 시간 초과 ·
    응답 머리 전 리셋이다. 엔진은 이 실패를 멎은 요청 취소처럼 센다 — 재큐 상한에 넣지 않고, 모든
    작업자가 함께 기다리는 대기 뒤에 다시 요청하며, 늦은 회선 끊김 판정(30초)으로 끝낸다. 서버가 답한
    오류(404 · 403 · 5xx)와 본문을 받다 끊긴 것은 넣지 않는다. requests 전송은 이 예외를 내지 않는다 —
    requests 경로는 지금처럼 10초 전체 실패 판정(#329)을 탄다.
    """


class LinkDownTimeout(LinkDownError, requests.exceptions.ConnectTimeout):
    """연결을 맺지 못한 채 시간 제한이 다했다 — requests의 ``ConnectTimeout``이기도 하다 (#396)."""


class TransferWatch:
    """워커 스레드 하나의 전송을 지켜보고 바깥에서 취소하는 자리 (#396).

    엔진의 관측 루프가 ``stalled_seconds``로 멎은 시간을 읽고 ``cancel``로 취소를 건다. 전송은
    받는 동안 이 객체에 진행을 적고, 취소가 걸려 있으면 그 자리에서 ``TransferCancelled``를 던진다.

    멎은 시간은 **워커가 전송 안에서 기다리는 동안**만 센다 — 연결 · 응답 머리 대기 · 본문 대기를
    모두 넣고, 바이트(머리 포함)가 올 때마다 다시 센다. 워커가 받은 조각을 쓰는 동안이나 일시정지로
    서 있는 동안은 세지 않는다. 그래서 느리게라도 흐르는 연결은 멎은 것으로 보지 않는다(#347).
    """

    __slots__ = ("_last", "_lock", "_reason", "_since", "_stalled")

    def __init__(self) -> None:
        self._lock = threading.Lock()  # 관측 스레드의 멎음 판정과 워커의 진행 기록을 한 줄로 세운다
        self._reason: str | None = None  # 걸린 취소의 사유 — 처음 건 것만 남긴다
        self._since: float | None = None  # 지금 기다림을 시작했거나 마지막으로 받은 시각
        self._last: float | None = None  # 이 감시에서 마지막으로 바이트(머리 포함)를 받은 시각
        self._stalled = 0.0  # 취소를 걸 때 읽은 멎은 시간(초)

    @property
    def reason(self) -> str | None:
        """걸린 취소의 사유. 취소가 없으면 None."""
        return self._reason

    def cancel(self, reason: str, stalled_seconds: float = 0.0) -> None:
        """취소를 건다 — 다른 스레드에서 불러도 된다. 이미 걸려 있으면 처음 것을 둔다."""
        with self._lock:
            if self._reason is None:
                self._stalled = stalled_seconds
                self._reason = reason

    def cancel_if_stalled(self, limit: float) -> bool:
        """멎은 시간이 limit초 이상이면 멎음 사유로 취소를 건다. 걸었으면 참.

        멎은 시간을 읽는 것과 취소를 거는 것을 진행 기록과 같은 락 안에서 한다 — 읽은 직후 바이트가
        와도 그 바이트를 받은 연결을 끊지 않는다.
        """
        with self._lock:
            stalled = self._stalled_unlocked()
            if self._reason is not None or stalled < limit:
                return False
            self._stalled = stalled
            self._reason = CANCEL_STALL
            return True

    def stalled_seconds(self) -> float:
        """워커가 전송 안에서 받은 바이트 없이 기다린 시간(초). 기다리고 있지 않으면 0."""
        with self._lock:
            return self._stalled_unlocked()

    def _stalled_unlocked(self) -> float:
        since = self._since
        return 0.0 if since is None else time.monotonic() - since

    def received_within(self, seconds: float) -> bool:
        """이 감시에서 최근 seconds초 안에 바이트(응답 머리 포함)를 받았는지."""
        last = self._last
        return last is not None and time.monotonic() - last < seconds

    def restart_clock(self) -> None:
        """멎은 시간을 지금부터 다시 센다 — 일시정지에서 재개한 뒤 엔진이 부른다."""
        with self._lock:
            if self._since is not None:
                self._since = time.monotonic()

    def raise_if_cancelled(self) -> None:
        """취소가 걸려 있으면 ``TransferCancelled``를 던진다."""
        if self._reason is not None:
            raise TransferCancelled(self._reason, self._stalled)

    def _enter(self) -> None:
        with self._lock:
            self._since = time.monotonic()

    def _progress(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._last = now
            if self._since is not None:
                self._since = now

    def _leave(self) -> None:
        with self._lock:
            self._since = None


_watch_local = threading.local()


@contextmanager
def watching(route: "Transport | None" = None) -> Iterator[TransferWatch]:
    """이 블록 안에서 호출한 스레드가 보내는 요청을 지켜볼 ``TransferWatch``를 건다 (#396).

    엔진이 워커의 항목 하나를 받는 동안 건다. 블록을 나가면 뗀다. 겹쳐 걸면 안쪽 것이 이긴다.
    route를 주면 블록 안의 ``get_thread_session()``이 그 전송을 돌려준다(HTTP/2 세그먼트 전송, #814).
    """
    previous = getattr(_watch_local, "watch", None), getattr(_watch_local, "route", None)
    watch = TransferWatch()
    _watch_local.watch, _watch_local.route = watch, route
    try:
        yield watch
    finally:
        _watch_local.watch, _watch_local.route = previous


def _current_watch() -> TransferWatch | None:
    return getattr(_watch_local, "watch", None)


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


def _request_headers(extra: Mapping[str, str] | None) -> list[str]:
    """요청에 실을 헤더 줄 — requests 기본 헤더에 요청별 헤더를 덮어쓴다(이름은 대소문자 무시).

    본문 압축 목록(Accept-Encoding)은 libcurl이 풀 수 있는 것만 따로 알린다(``_accept_encoding``).
    """
    headers = requests.utils.default_headers()
    del headers["Accept-Encoding"]
    headers.update(extra or {})
    return [f"{name}: {value}" for name, value in headers.items()]


def _accept_encoding() -> str:
    """알릴 본문 압축 목록 — requests가 알리는 것 가운데 libcurl이 풀 수 있는 것만."""
    import pycurl

    features = pycurl.version_info()[4]
    wanted = requests.utils.default_headers()["Accept-Encoding"].split(",")
    names = [name.strip() for name in wanted]
    return ", ".join(
        name
        for name in names
        if name in _DECODABLE and features & getattr(pycurl, _DECODABLE[name])
    )


def _ca_bundle() -> str:
    """서버 인증서를 확인할 CA 묶음 — requests와 같은 차례로 고른다(환경 변수 → certifi)."""
    return (
        os.environ.get("REQUESTS_CA_BUNDLE")
        or os.environ.get("CURL_CA_BUNDLE")
        or requests.certs.where()
    )


def _proxy_for(url: str) -> str:
    """url에 쓸 프록시 — requests와 같이 정한다. 없으면 빈 문자열(프록시 안 씀).

    환경 변수와 OS 설정(Windows 레지스트리 · macOS 시스템 설정)을 ``urllib.request.getproxies``로
    읽고 ``no_proxy``를 따른다. libcurl은 레지스트리를 읽지 않으므로 여기서 정해 넘긴다.
    """
    proxies = requests.utils.get_environ_proxies(url)
    return requests.utils.select_proxy(url, proxies) or ""


# 받다가 끊긴 오류(pycurl 이름) — 응답 머리 전이면 연결 오류, 본문을 받는 중이면 requests처럼
# ChunkedEncodingError
_CUT_ERRORS = ("E_PARTIAL_FILE", "E_RECV_ERROR", "E_GOT_NOTHING", "E_SEND_ERROR")
# 인증서 · TLS 오류(pycurl 이름) — requests의 SSLError로 올린다
_SSL_ERRORS = (
    "E_SSL_CONNECT_ERROR",
    "E_PEER_FAILED_VERIFICATION",
    "E_SSL_CACERT_BADFILE",
    "E_SSL_CERTPROBLEM",
    "E_SSL_CIPHER",
)


def _request_error(
    code: int, message: str, headers_ready: bool, connected: bool
) -> requests.RequestException:
    """libcurl 오류 번호를 requests가 같은 상황에서 던지는 예외로 바꾼다.

    엔진의 재요청 · 회선 끊김 판정(``_is_network_error``)과 실패 키가 requests 예외 위계를 보므로
    그 위계 그대로 올린다. 모르는 번호는 연결 오류로 본다 — 다시 요청할 여지를 남긴다.
    서버에 닿지 못한 실패와 응답 머리 전에 끊긴 실패는 그 하위인 ``LinkDownError``로 올린다(#396).
    """
    import pycurl

    if code in (pycurl.E_COULDNT_CONNECT, pycurl.E_COULDNT_RESOLVE_HOST):
        return LinkDownError(message)
    if code == pycurl.E_OPERATION_TIMEDOUT:
        if headers_ready:
            # requests도 본문을 받다가 읽기 시간이 다하면 연결 오류로 올린다
            return requests.ConnectionError(message)
        if not connected:
            return LinkDownTimeout(message)
        return requests.exceptions.ReadTimeout(message)
    if code in {getattr(pycurl, name) for name in _CUT_ERRORS}:
        if headers_ready:
            return requests.exceptions.ChunkedEncodingError(message)
        return LinkDownError(message)
    if code in {getattr(pycurl, name) for name in _SSL_ERRORS}:
        return requests.exceptions.SSLError(message)
    if code == pycurl.E_COULDNT_RESOLVE_PROXY:
        return requests.exceptions.ProxyError(message)
    if code == pycurl.E_TOO_MANY_REDIRECTS:
        return requests.TooManyRedirects(message)
    if code == pycurl.E_UNSUPPORTED_PROTOCOL:
        return requests.exceptions.InvalidSchema(message)
    if code == pycurl.E_URL_MALFORMAT:
        return requests.exceptions.InvalidURL(message)
    if code == pycurl.E_BAD_CONTENT_ENCODING:
        return requests.exceptions.ContentDecodingError(message)
    return requests.ConnectionError(message)


def configure_easy(
    easy: "pycurl.Curl",
    url: str,
    headers: Mapping[str, str] | None,
    timeout: float | None,
    *,
    head: bool,
    encoding: str,
    http_version: int | None = None,
) -> None:
    """easy handle에 요청 옵션을 정한다 — ``CurlTransport``와 HTTP/2 풀이 함께 쓴다 (#852).

    requests와 맞춘 옵션(주소 인코딩 · 리다이렉트 · 기본 헤더 · 본문 압축 · 시간 제한 · CA · 프록시)을
    한곳에서 정해 두 전송이 어긋나지 않게 한다. 콜백(머리 · 본문)은 부르는 쪽이 단다.

    Args:
        encoding: 알릴 본문 압축 목록(``_accept_encoding()``의 값)
        http_version: libcurl ``HTTP_VERSION`` 값. None이면 HTTP/1.1
    """
    import pycurl

    if http_version is None:
        http_version = pycurl.CURL_HTTP_VERSION_1_1
    # requests처럼 비ASCII 문자는 UTF-8 퍼센트 인코딩으로 보낸다(이미 %XX인 것은 그대로)
    easy.setopt(pycurl.URL, requests.utils.requote_uri(url))
    easy.setopt(pycurl.NOSIGNAL, 1)
    easy.setopt(pycurl.HTTP_VERSION, http_version)
    easy.setopt(pycurl.PROTOCOLS, pycurl.PROTO_HTTP | pycurl.PROTO_HTTPS)
    easy.setopt(pycurl.REDIR_PROTOCOLS, pycurl.PROTO_HTTP | pycurl.PROTO_HTTPS)
    if head:
        easy.setopt(pycurl.NOBODY, 1)
    else:
        easy.setopt(pycurl.HTTPGET, 1)
        easy.setopt(pycurl.FOLLOWLOCATION, 1)
        easy.setopt(pycurl.MAXREDIRS, _MAX_REDIRECTS)
    easy.setopt(pycurl.HTTPHEADER, _request_headers(headers))
    easy.setopt(pycurl.ACCEPT_ENCODING, encoding)
    # 이름 풀이 결과를 캐시하지 않는다 — libcurl은 풀이 실패도 캐시해 회선이 돌아온 뒤에도 30초쯤
    # 같은 실패를 낸다(#396). requests처럼 새 연결마다 OS에 묻는다. 다시 쓰는 연결은 풀이하지 않는다
    easy.setopt(pycurl.DNS_CACHE_TIMEOUT, 0)
    if timeout is not None:
        easy.setopt(pycurl.CONNECTTIMEOUT_MS, max(1, int(timeout * 1000)))
        # 받은 바이트가 timeout초 동안 없으면 끝낸다 — requests의 읽기 시간 제한과 같은 뜻
        easy.setopt(pycurl.LOW_SPEED_LIMIT, 1)
        easy.setopt(pycurl.LOW_SPEED_TIME, max(1, math.ceil(timeout)))
    bundle = _ca_bundle()
    easy.setopt(pycurl.CAPATH if os.path.isdir(bundle) else pycurl.CAINFO, bundle)
    easy.setopt(pycurl.PROXY, _proxy_for(url))
    # 인증서 해지 조회를 끈다(#847). Windows TLS(Schannel)는 해지 서버에 닿지 못하면 10초 넘게
    # 기다린 뒤 연결을 거절한다. 잃는 것: 해지된 인증서를 거절하지 못한다. 체인 · 호스트 이름 확인은
    # 그대로다. OpenSSL은 원래 해지를 조회하지 않아 이 옵션을 무시한다
    easy.setopt(pycurl.SSL_OPTIONS, pycurl.SSLOPT_NO_REVOKE)
    easy.setopt(pycurl.PROXY_SSL_OPTIONS, pycurl.SSLOPT_NO_REVOKE)  # https:// 프록시와 맺는 TLS
    easy.setopt(_SUPPRESS_CONNECT_HEADERS, 1)


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})  # libcurl이 GET에서 따라가는 상태


class CurlResponse:
    """pycurl easy handle 하나의 응답 — ``TransportResponse`` 모양이다 (#396).

    본문은 워커가 읽을 때만 받는다(``iter_content``가 multi handle을 돌린다). 그래서 워커가 조각을
    쓰거나 일시정지로 서 있는 동안은 소켓에서 더 읽지 않는다 — requests의 스트리밍과 같다.
    전송이 끝나면(다 받음 · 오류 · 취소) easy handle을 전송에 돌려준다. 닫으면 남은 본문을 버리고
    연결을 끊는다.
    """

    def __init__(
        self,
        transport: "CurlTransport",
        easy: "pycurl.Curl",
        url: str,
        follow: bool,
    ) -> None:
        self._transport = transport
        self._easy: "pycurl.Curl | None" = easy
        self._watch = _current_watch()
        self._latency = RequestLatency()
        self._follow = follow
        self._chunks: deque[bytes] = deque()  # 받아 두었지만 아직 내주지 않은 본문 조각
        self._buffered = 0  # _chunks의 바이트 합
        self._block_status: int | None = None  # 지금 받는 머리 묶음의 상태 코드
        self._block_reason = ""
        self._block_headers: CaseInsensitiveDict = CaseInsensitiveDict()
        self._status = 0
        self._reason = ""
        self._headers: CaseInsensitiveDict = CaseInsensitiveDict()
        self._headers_ready = False  # 마지막(리다이렉트 · 1xx가 아닌) 응답의 머리를 다 받았다
        self._done = False  # 전송이 끝났다(다 받음 · 오류 · 취소)
        self._error: BaseException | None = None  # 전송이 오류로 끝났으면 그 예외
        self._started = time.monotonic()
        self._elapsed = timedelta(0)  # 요청부터 응답 머리를 다 받을 때까지 걸린 시간
        self._content: bytes | None = None  # content로 한 번 읽은 본문
        self.url = url  # 마지막으로 받은 주소 — 리다이렉트를 따라갔으면 옮겨 간 주소

    # ------------------------------------------------------------ libcurl 콜백

    def _on_header(self, line: bytes) -> None:
        if self._watch is not None:
            self._watch._progress()
        text = line.decode("iso-8859-1")
        if text.startswith("HTTP/"):
            parts = text.split(None, 2)
            self._block_status = int(parts[1]) if len(parts) > 1 else 0
            self._block_reason = parts[2].strip() if len(parts) > 2 else ""
            self._block_headers = CaseInsensitiveDict()
            return
        if text in ("\r\n", "\n"):
            self._end_header_block()
            return
        name, sep, value = text.partition(":")
        if not sep:
            return
        name, value = name.strip(), value.strip()
        if name in self._block_headers:
            value = f"{self._block_headers[name]}, {value}"  # requests처럼 같은 이름은 잇는다
        self._block_headers[name] = value

    def _end_header_block(self) -> None:
        status = self._block_status or 0
        if 100 <= status < 200:
            return  # 중간 응답 — 뒤에 진짜 응답이 온다
        if self._follow and status in _REDIRECT_STATUSES and "location" in self._block_headers:
            return  # libcurl이 따라간다
        self._status = status
        self._reason = self._block_reason
        self._headers = self._block_headers
        if not self._headers_ready:
            self._headers_ready = True
            self._elapsed = timedelta(seconds=time.monotonic() - self._started)

    def _on_body(self, data: bytes) -> None:
        if self._watch is not None:
            self._watch._progress()
        self._chunks.append(data)
        self._buffered += len(data)

    # ------------------------------------------------------------ 받기

    def _pump(self, ready: Callable[[], bool]) -> None:
        """``ready()``가 참이 되거나 전송이 끝날 때까지 multi handle을 돌린다.

        이 안에서 기다리는 시간이 멎은 시간이다(``TransferWatch``). 취소는 소켓을 기다리는 사이마다
        (``_PUMP_WAIT_SECONDS``) 본다 — 걸려 있으면 연결을 끊고 ``TransferCancelled``를 던진다.
        libcurl의 진행 콜백으로 보지 않는 까닭: libcurl 8.23은 연결을 맺는 동안 진행 콜백을 부르지
        않아, 연결 단계에서 건 취소가 연결 시간 제한까지 늦었다(#396 실측).
        """
        watch = self._watch
        if watch is not None:
            watch._enter()
        try:
            while not ready() and not self._done:
                if watch is not None and watch.reason is not None:
                    self._abort()
                    watch.raise_if_cancelled()
                self._transport._drive()
                if ready() or self._done:
                    break
                if self._transport._multi.select(_PUMP_WAIT_SECONDS) == -1:
                    time.sleep(_IDLE_SLEEP_SECONDS)
        finally:
            if watch is not None:
                watch._leave()

    def _finish(self, code: int, message: str) -> None:
        """전송이 끝났을 때 전송(``CurlTransport``)이 부른다 — 오류면 예외로 바꿔 둔다."""
        import pycurl

        easy = self._easy
        if easy is None:
            return
        if code:
            connected = bool(easy.getinfo(pycurl.PRIMARY_IP))
            error = _request_error(code, message, self._headers_ready, connected)
            error.__cause__ = pycurl.error(code, message)
            self._error = error
        else:
            self.url = easy.getinfo(pycurl.EFFECTIVE_URL) or self.url
            if not self._headers_ready:
                # 머리 끝 줄을 못 본 채 끝났다 — libcurl이 아는 상태 코드로 채운다
                self._status = easy.getinfo(pycurl.RESPONSE_CODE)
                self._headers = self._block_headers
                self._headers_ready = True
                self._elapsed = timedelta(seconds=time.monotonic() - self._started)
        self._latency.read(easy, self._headers_ready)
        self._done = True
        self._easy = None
        self._transport._release(easy)

    def _abort(self) -> None:
        """전송을 끊고 easy handle을 돌려준다 — 받지 않은 본문은 버린다."""
        easy = self._easy
        if easy is None:
            return
        self._latency.read(easy, self._headers_ready)
        self._done = True
        self._easy = None
        self._transport._release(easy, abort=True)

    def _wait_for_headers(self) -> None:
        import pycurl

        self._pump(lambda: self._headers_ready)
        if self._error is not None and not self._headers_ready:
            raise self._error
        if self._easy is not None:
            # 리다이렉트를 따라갔으면 옮긴 주소다 — hook · raise_for_status가 본다. libcurl 콜백
            # 안에서는 getinfo를 부를 수 없어 펌프가 돌아온 뒤에 읽는다
            self.url = self._easy.getinfo(pycurl.EFFECTIVE_URL) or self.url
            self._latency.read(self._easy, self._headers_ready)
        if self._headers_ready:
            self._call_session_hooks()

    def _call_session_hooks(self) -> None:
        """그 스레드 requests 세션의 응답 hook을 부른다 — requests 구현과 같은 자리에서 불린다.

        구간 입력의 조회 시간 재기가 이 hook으로 요청 수 · 크기를 센다. 세션이 아직 없으면 단
        hook도 없다.
        """
        session = requests_sessions.existing_thread_session()
        if session is None:
            return
        for hook in list(session.hooks.get("response", [])):
            hook(self)

    def _read_all(self) -> bytes:
        self._pump(lambda: False)
        if self._error is not None:
            raise self._error
        body = b"".join(self._chunks)
        self._chunks.clear()
        self._buffered = 0
        return body

    # ------------------------------------------------------------ TransportResponse

    @property
    def status_code(self) -> int:
        """HTTP 상태 코드."""
        return self._status

    @property
    def headers(self) -> Mapping[str, str]:
        """응답 헤더 — 이름의 대소문자를 가리지 않는다."""
        return self._headers

    @property
    def reason(self) -> str:
        """상태 줄의 사유 문구."""
        return self._reason

    @property
    def elapsed(self) -> timedelta:
        """요청부터 응답 머리를 다 받을 때까지 걸린 시간 — requests의 ``elapsed``와 같은 뜻."""
        return self._elapsed

    @property
    def content(self) -> bytes:
        """본문 전체 — 스트리밍 응답이면 남은 본문을 다 받는다. 처음 읽은 값을 둔다."""
        cached = self._content
        if cached is None:
            cached = self._read_all()
            self._content = cached
        return cached

    @property
    def text(self) -> str:
        """본문을 응답 헤더의 문자 인코딩으로 푼 문자열.

        헤더가 인코딩을 말하지 않으면 requests와 같이 ``text/*``는 ISO-8859-1이고, 그 밖은
        UTF-8로 푼다(requests는 내용으로 짐작한다 — 다운로드 경로의 플레이리스트는 ASCII다).
        """
        encoding = requests.utils.get_encoding_from_headers(self._headers) or "utf-8"
        try:
            return str(self.content, encoding, errors="replace")
        except LookupError:
            return str(self.content, "utf-8", errors="replace")

    def _filled(self, chunk_size: int, early: int | None) -> Callable[[], bool]:
        """버퍼에 조각 하나를 줄 만큼 찼는지 답하는 함수를 만든다 — 기다리기 시작할 때 부른다."""
        if early is None:
            return lambda: self._buffered >= chunk_size
        due = time.monotonic() + _EARLY_WAIT_SECONDS
        return lambda: (
            self._buffered >= chunk_size or (self._buffered >= early and time.monotonic() >= due)
        )

    def iter_content(self, chunk_size: int, early: int | None = None) -> Iterator[bytes]:
        """본문을 ``chunk_size``바이트씩 읽는다(마지막 조각은 짧을 수 있다).

        끊김 · 시간 초과는 requests 예외로, 엔진의 취소는 ``TransferCancelled``로 올라온다.
        ``content``로 이미 다 읽었으면 그 본문을 나눠 준다.

        Args:
            early: 정하면 ``_EARLY_WAIT_SECONDS``를 기다려도 조각이 차지 않을 때, 이만큼(바이트)
                이상 받은 것을 먼저 준다. None이면 조각이 다 찰 때까지 기다린다 (#877)
        """
        if self._content is not None:
            body = self._content
            for offset in range(0, len(body), chunk_size):
                yield body[offset : offset + chunk_size]
            return
        ready = min(early or chunk_size, chunk_size)  # 이만큼 있으면 줄 수 있다
        while True:
            if self._buffered < chunk_size and not self._done:
                self._pump(self._filled(chunk_size, early))
            if self._buffered >= ready or (self._done and self._buffered):
                yield self._take(chunk_size)
                continue
            if self._error is not None:
                raise self._error
            return

    def _take(self, size: int) -> bytes:
        pieces: list[bytes] = []
        wanted = size
        while wanted and self._chunks:
            head = self._chunks[0]
            if len(head) <= wanted:
                pieces.append(self._chunks.popleft())
                wanted -= len(head)
            else:
                pieces.append(head[:wanted])
                self._chunks[0] = head[wanted:]
                wanted = 0
        taken = pieces[0] if len(pieces) == 1 else b"".join(pieces)
        self._buffered -= len(taken)
        return taken

    def raise_for_status(self) -> None:
        """4xx · 5xx면 ``requests.HTTPError``를 던진다 — 문구와 ``response``는 requests와 같다.

        던지기 전에 남은 본문을 버리고 연결을 끊는다. 받기 루프는 오류 응답의 상태 코드만 보고
        본문을 읽지 않는다 — 닫지 않으면 같은 스레드의 다음 요청이 그 본문까지 받는다.
        """
        status = self._status
        if 400 <= status < 500:
            kind = "Client Error"
        elif 500 <= status < 600:
            kind = "Server Error"
        else:
            return
        self.close()
        raise requests.HTTPError(
            f"{status} {kind}: {self._reason} for url: {self.url}", response=self
        )

    def close(self) -> None:
        """응답을 닫는다 — 다 받지 않았으면 남은 본문을 버리고 연결을 끊는다."""
        self._abort()
        self._chunks.clear()
        self._buffered = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class CurlTransport:
    """pycurl로 요청을 보내는 전송 — 워커 스레드 하나가 하나를 쓴다 (#396).

    요청마다 easy handle 하나를 쓰고, 끝난 handle은 다음 요청에 다시 쓴다. handle들은 이 전송의
    multi handle 하나에 붙어 연결 캐시를 같이 쓴다 — 같은 서버로 가는 다음 요청이 연결을 다시
    쓴다(requests의 스레드별 세션과 같다). HTTP/1.1만 쓴다.

    requests와 맞춘 것: 시간 제한(연결 · 받은 바이트 없는 시간 각각 ``timeout``초), GET만
    리다이렉트를 따라감(HTTP · HTTPS로만, 30번까지), 기본 헤더, 본문 압축 풀기, 프록시(환경 변수 ·
    OS 설정 · ``no_proxy``), CA 묶음(certifi), 쿠키를 싣지도 저장하지도 않음, 예외 위계.
    """

    def __init__(self) -> None:
        """pycurl을 불러와 multi handle을 만든다.

        pycurl은 모듈을 불러올 때가 아니라 여기서 불러온다 — 실행 파일에서 pycurl이 빠져도 앱은
        뜨고 ``CVDV2_HTTP_TRANSPORT=requests``로 받을 수 있다(#396). requests 전송으로 저절로
        바꾸지는 않는다 — 다른 전송으로 받는 것을 사용자 모르게 하지 않는다.

        Raises:
            requests.ConnectionError: pycurl을 불러올 수 없을 때. 요청이 연결 오류와 같은 길로
                실패한다. 까닭은 프로세스에서 처음 한 번만 WARNING 로그로 남긴다
        """
        try:
            import pycurl
        except ImportError as exc:
            _report_missing_pycurl(exc)
            raise requests.ConnectionError(f"pycurl unavailable: {exc}") from exc
        self._multi = pycurl.CurlMulti()
        self._idle: list[pycurl.Curl] = []  # 다시 쓸 easy handle
        self._active: dict[int, CurlResponse] = {}  # id(easy) → 전송 중인 응답
        self._encoding = _accept_encoding()

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        timeout: float | None = None,
    ) -> CurlResponse:
        """GET을 보낸다. 리다이렉트는 따라간다.

        Args:
            headers: 이 요청에만 더할 헤더(범위 요청의 ``Range`` 등)
            stream: 참이면 본문을 ``iter_content``로 나눠 읽는다. 거짓이면 다 받아 둔다
            timeout: 연결 · 받은 바이트 없는 시간 각각의 한도(초)
        """
        response = self._start(url, headers, timeout, head=False)
        try:
            response._wait_for_headers()
            if not stream:
                response.content  # noqa: B018 — 본문을 다 받아 둔다(requests의 stream=False와 같다)
        except BaseException:
            # 호출자는 응답을 받지 못했다 — 전송을 여기서 끊어야 다음 요청이 끌고 가지 않는다
            response.close()
            raise
        return response

    def head(self, url: str, *, timeout: float | None = None) -> CurlResponse:
        """HEAD를 보낸다. 리다이렉트는 따라가지 않는다."""
        response = self._start(url, None, timeout, head=True)
        try:
            response._wait_for_headers()
            response._read_all()
        except BaseException:
            response.close()
            raise
        return response

    def _start(
        self,
        url: str,
        headers: Mapping[str, str] | None,
        timeout: float | None,
        head: bool,
    ) -> CurlResponse:
        import pycurl

        watch = _current_watch()
        if watch is not None:
            watch.raise_if_cancelled()
        easy = self._idle.pop() if self._idle else pycurl.Curl()
        easy.reset()
        response = CurlResponse(self, easy, url, follow=not head)
        configure_easy(easy, url, headers, timeout, head=head, encoding=self._encoding)
        easy.setopt(pycurl.HEADERFUNCTION, response._on_header)
        easy.setopt(pycurl.WRITEFUNCTION, response._on_body)
        self._active[id(easy)] = response
        self._multi.add_handle(easy)
        return response

    def _drive(self) -> None:
        """multi handle을 한 번 돌리고 끝난 전송을 그 응답에 알린다."""
        import pycurl

        while True:
            status, _running = self._multi.perform()
            if status != pycurl.E_CALL_MULTI_PERFORM:
                break
        while True:
            queued, finished, failed = self._multi.info_read()
            for easy in finished:
                self._finished(easy, 0, "")
            for easy, code, message in failed:
                self._finished(easy, code, message)
            if not queued:
                break

    def _finished(self, easy: "pycurl.Curl", code: int, message: str) -> None:
        response = self._active.get(id(easy))
        if response is not None:
            response._finish(code, message)

    def _release(self, easy: "pycurl.Curl", abort: bool = False) -> None:
        """easy handle을 multi handle에서 떼어 다시 쓸 목록에 둔다.

        끝나지 않은 전송을 떼면 libcurl이 그 연결을 닫는다 — 다음 요청이 반쯤 읽은 연결을 다시
        쓰지 않는다.
        """
        import pycurl

        self._active.pop(id(easy), None)
        try:
            self._multi.remove_handle(easy)
        except pycurl.error:
            pass
        if abort:
            # 반쯤 받은 handle은 버린다 — 다시 쓰면 libcurl이 남은 상태를 끌고 올 수 있다
            easy.close()
            return
        self._idle.append(easy)


def _report_missing_pycurl(exc: ImportError) -> None:
    """pycurl을 불러오지 못했다는 WARNING을 프로세스에서 한 번만 남긴다 (#396).

    워커마다 · 요청마다 전송을 만들려다 실패하므로 매번 남기면 로그가 같은 줄로 덮인다.
    """
    global _pycurl_missing_reported
    if _pycurl_missing_reported:
        return
    _pycurl_missing_reported = True
    logger.warning(
        "pycurl is unavailable (%s) — downloads fail as connection errors. "
        "Set %s=%s to download with requests instead",
        exc,
        TRANSPORT_ENV,
        REQUESTS_TRANSPORT,
    )


_curl_local = threading.local()


def get_thread_session() -> Transport:
    """호출한 스레드가 요청을 보낼 전송을 돌려준다 — 다운로드 경로의 이음매다.

    엔진이 ``watching(route)``로 전송을 걸어 두었으면 그것이고, 아니면 ``own_transport()``다.
    받기 모듈은 이 함수를 같은 이름으로 가져와 부른다. 테스트가 그 이름에 가짜 세션을 꽂으므로
    이름을 바꾸지 않는다.
    """
    route = getattr(_watch_local, "route", None)
    return own_transport() if route is None else route


def own_transport() -> Transport:
    """호출한 스레드 전용 전송을 돌려준다 — 걸어 둔 전송을 보지 않는다.

    기본은 그 스레드 전용 ``CurlTransport``다(#396 — 바깥에서 전송을 끊을 수 있다). 환경 변수
    ``CVDV2_HTTP_TRANSPORT``가 ``requests``면 그 스레드 전용 ``requests.Session``
    (``core.engine.session.get_thread_session``)을 감싼 ``RequestsTransport``를 돌려준다 —
    되돌리기 · 비교용이다. 두 구현 모두 같은 스레드의 requests 세션에 단 응답 hook(구간 입력의
    조회 시간 재기)을 부른다.
    """
    if os.environ.get(TRANSPORT_ENV, "").strip().lower() == REQUESTS_TRANSPORT:
        return RequestsTransport(requests_sessions.get_thread_session())
    transport = getattr(_curl_local, "transport", None)
    if transport is None:
        transport = CurlTransport()
        _curl_local.transport = transport
    return transport
