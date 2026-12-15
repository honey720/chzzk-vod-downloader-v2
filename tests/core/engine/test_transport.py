"""전송 계층 이음매의 계약 — 응답 모양 다섯과 예외 (#814).

``RequestsTransport``를 소켓 없이 돌린다. ``requests.Session``에 테스트 어댑터를 달아,
엔진이 보내는 요청이 ``requests``의 실제 응답 · 예외 경로를 지나게 한다.
"""

import io
import threading
from collections.abc import Callable

import pytest
import requests
import urllib3
from requests.adapters import BaseAdapter
from urllib3.response import HTTPResponse

import core.engine.base as base_module
import core.engine.session as session_module
import core.engine.transport as transport_module
import core.media.mp4 as mp4_module
import core.sections.hls_fmp4 as hls_fmp4_module
import core.sections.hls_ts as hls_ts_module
import core.sources.file_downloader as fd_module
import core.sources.hls_aes_downloader as aes_module
import core.sources.m3u8_downloader as m3u8_module
from core.engine.base import NETWORK_LOST, NetworkLostError
from core.engine.transport import RequestsResponse, RequestsTransport
from tests.core.engine import test_retry_backoff as retry_run
from tests.core.sources import test_file_downloader_run as file_run
from tests.support.range_host import RangeHost

CHUNK = 8192  # 받기 루프가 쓰는 조각 크기(바이트)
BODY = bytes(range(256)) * 80  # 20480바이트 — CHUNK로 나누어떨어지지 않는다
FILE_URL = "https://example.invalid/"  # retry_run의 파일 rig가 받는 주소의 앞부분


class _BrokenBody(io.RawIOBase):
    """첫 읽기는 ``head``를 주고 그다음 읽기에서 연결이 끊긴다."""

    def __init__(self, head: bytes) -> None:
        self._head = head

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if not self._head:
            raise ConnectionResetError("받다 끊김")
        size = min(len(buffer), len(self._head))
        buffer[:size] = self._head[:size]
        self._head = self._head[size:]
        return size


class _ScriptedAdapter(BaseAdapter):
    """요청마다 ``answer(request)``를 불러 그 결과로 답하는 어댑터 — 예외를 돌려주면 던진다."""

    def __init__(self, answer: Callable[[requests.PreparedRequest], object]) -> None:
        super().__init__()
        self._answer = answer

    def send(
        self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None
    ) -> requests.Response:
        result = self._answer(request)
        if isinstance(result, BaseException):
            raise result
        return result

    def close(self) -> None:
        pass


def _response(request, status: int, body, headers: dict[str, str]) -> requests.Response:
    """``body``(bytes 또는 파일 객체)를 본문으로 하는 ``requests`` 응답."""
    raw_body = io.BytesIO(body) if isinstance(body, bytes) else body
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response.url = request.url
    response.request = request
    response.raw = HTTPResponse(
        body=raw_body,
        headers=headers,
        status=status,
        preload_content=False,
        request_method=request.method,
    )
    return response


def _scripted(answer: Callable[[requests.PreparedRequest], object]) -> RequestsTransport:
    session = requests.Session()
    session.mount("http://", _ScriptedAdapter(answer))
    session.mount("https://", _ScriptedAdapter(answer))
    return RequestsTransport(session)


@pytest.fixture
def host() -> RangeHost:
    return RangeHost({"video.mp4": BODY, "list.m3u8": b"#EXTM3U\n#EXT-X-VERSION:3\n"})


# ================================================================ 응답 모양


def test_range_get_gives_status_headers_and_body_of_the_range(host: RangeHost) -> None:
    """범위 GET의 응답이 206 · Content-Range 헤더 · 그 범위의 본문이어야 한다.

    Range bytes=100-9999, stream=True
    -> status_code 206, headers["content-range"] == "bytes 100-9999/20480", 본문 BODY[100:10000]
    """
    transport = RequestsTransport(host.session())

    with transport.get(
        host.url("video.mp4"), headers={"Range": "bytes=100-9999"}, stream=True, timeout=30
    ) as response:
        body = b"".join(response.iter_content(chunk_size=CHUNK))

    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 100-9999/{len(BODY)}"
    assert body == BODY[100:10000]
    assert host.requests == [("GET", "video.mp4", "bytes=100-9999")]


def test_iter_content_yields_chunks_of_the_requested_size(host: RangeHost) -> None:
    """iter_content가 chunk_size마다 조각을 내고 마지막 조각만 짧아야 한다.

    본문 20480바이트, chunk_size=8192
    -> 조각 길이 [8192, 8192, 4096]
    """
    transport = RequestsTransport(host.session())

    with transport.get(host.url("video.mp4"), stream=True, timeout=30) as response:
        sizes = [len(chunk) for chunk in response.iter_content(chunk_size=CHUNK)]

    assert sizes == [CHUNK, CHUNK, len(BODY) - 2 * CHUNK]


def test_get_without_stream_gives_content_and_text(host: RangeHost) -> None:
    """stream 없는 GET의 응답이 content · text로 본문 전체를 내야 한다.

    GET list.m3u8(ASCII 본문)
    -> content는 원본 bytes, text는 원본을 ASCII로 푼 문자열
    """
    transport = RequestsTransport(host.session())
    response = transport.get(host.url("list.m3u8"), timeout=30)

    assert response.status_code == 200
    assert response.content == host.files["list.m3u8"]
    assert response.text == host.files["list.m3u8"].decode("ascii")


def test_head_gives_status_and_length_without_body(host: RangeHost) -> None:
    """HEAD의 응답이 200 · Content-Length 헤더 · 빈 본문이어야 한다.

    HEAD video.mp4
    -> status_code 200, headers["content-length"] == "20480", content == b"", 요청 메서드 HEAD
    """
    transport = RequestsTransport(host.session())

    response = transport.head(host.url("video.mp4"), timeout=30)

    assert response.status_code == 200
    assert response.headers["content-length"] == str(len(BODY))
    assert response.content == b""
    assert host.requests == [("HEAD", "video.mp4", None)]


def test_head_does_not_follow_redirects() -> None:
    """HEAD가 3xx를 받으면 따라가지 않고 그 응답을 돌려줘야 한다.

    HEAD → 302 Location: /moved
    -> status_code 302, 보낸 요청 1개
    """
    sent: list[str] = []

    def answer(request) -> requests.Response:
        sent.append(request.url)
        return _response(request, 302, b"", {"Location": "/moved", "Content-Length": "0"})

    response = _scripted(answer).head("https://example.invalid/a.mp4", timeout=30)

    assert response.status_code == 302
    assert sent == ["https://example.invalid/a.mp4"]


def test_get_follows_redirects() -> None:
    """GET이 3xx를 받으면 Location으로 따라가 그 응답을 돌려줘야 한다.

    GET a.mp4 → 302 Location: /b.mp4 → 200 "ok"
    -> status_code 200, content b"ok", 보낸 요청 a.mp4 · b.mp4
    """
    sent: list[str] = []

    def answer(request) -> requests.Response:
        sent.append(request.url)
        if request.url.endswith("/a.mp4"):
            return _response(request, 302, b"", {"Location": "/b.mp4", "Content-Length": "0"})
        return _response(request, 200, b"ok", {"Content-Length": "2"})

    response = _scripted(answer).get("https://example.invalid/a.mp4", timeout=30)

    assert response.status_code == 200
    assert response.content == b"ok"
    assert sent == ["https://example.invalid/a.mp4", "https://example.invalid/b.mp4"]


def test_raise_for_status_raises_http_error_that_the_engine_counts_as_permanent(
    host: RangeHost,
) -> None:
    """없는 파일의 응답에서 raise_for_status가 requests.HTTPError를 던지고 엔진이 영구 오류로 세야 한다.

    GET 없는 이름 → 404
    -> requests.HTTPError, error.response.status_code == 404, _is_permanent_error 참
    """
    transport = RequestsTransport(host.session())
    response = transport.get(host.url("missing.mp4"), stream=True, timeout=30)

    with pytest.raises(requests.HTTPError) as caught:
        response.raise_for_status()

    assert caught.value.response.status_code == 404
    assert base_module._is_permanent_error(caught.value)


def test_close_releases_the_underlying_response(host: RangeHost) -> None:
    """close를 부르면 감싼 requests 응답의 본문 스트림이 닫혀야 한다.

    stream=True로 연 응답에서 조각 하나만 읽고 close
    -> 감싼 응답의 raw.closed 참
    """
    transport = RequestsTransport(host.session())
    response = transport.get(host.url("video.mp4"), stream=True, timeout=30)
    next(response.iter_content(chunk_size=CHUNK))

    response.close()

    assert response._response.raw.closed


def test_leaving_with_closes_the_response(host: RangeHost) -> None:
    """with를 나가면 응답이 닫혀야 한다.

    with 안에서 조각 하나만 읽고 나감
    -> 감싼 응답의 raw.closed 참
    """
    transport = RequestsTransport(host.session())

    with transport.get(host.url("video.mp4"), stream=True, timeout=30) as response:
        next(response.iter_content(chunk_size=CHUNK))

    assert isinstance(response, RequestsResponse)
    assert response._response.raw.closed


# ================================================================ 예외


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("연결 실패"),
        requests.ConnectTimeout("연결 시간 초과"),
        requests.ReadTimeout("읽기 시간 초과"),
    ],
    ids=["connection", "connect-timeout", "read-timeout"],
)
def test_request_errors_come_up_unchanged_and_count_as_network_errors(error) -> None:
    """요청 단계의 연결 오류 · 시간 초과가 같은 예외 객체로 올라오고 엔진이 회선 오류로 세야 한다.

    어댑터가 error를 던짐
    -> transport.get이 같은 객체를 던짐, _is_network_error 참
    """
    transport = _scripted(lambda request: error)

    with pytest.raises(type(error)) as caught:
        transport.get("https://example.invalid/seg-1.ts", stream=True, timeout=30)

    assert caught.value is error
    assert base_module._is_network_error(caught.value)


def test_a_body_cut_mid_way_comes_up_as_chunked_encoding_error() -> None:
    """본문을 받다 연결이 끊기면 iter_content가 ChunkedEncodingError를 던지고 엔진이 회선 오류로 세야 한다.

    본문 앞 4096바이트를 준 뒤 ConnectionResetError
    -> requests.exceptions.ChunkedEncodingError(원인 urllib3 ProtocolError), _is_network_error 참
    """

    def answer(request) -> requests.Response:
        return _response(request, 200, _BrokenBody(BODY[:4096]), {"Content-Length": "20480"})

    transport = _scripted(answer)

    with transport.get("https://example.invalid/seg-1.ts", stream=True, timeout=30) as response:
        with pytest.raises(requests.exceptions.ChunkedEncodingError) as caught:
            for _chunk in response.iter_content(chunk_size=CHUNK):
                pass

    assert isinstance(caught.value.args[0], urllib3.exceptions.ProtocolError)
    assert base_module._is_network_error(caught.value)


def test_every_request_failing_to_connect_through_the_transport_ends_as_network_lost(
    tmp_path, monkeypatch
) -> None:
    """파일 다운로드의 모든 범위 요청이 전송에서 연결 오류면 회선 끊김(NetworkLostError)으로 끝나야 한다.

    RequestsTransport + 어댑터: HEAD는 200 · Content-Length, GET은 같은 ConnectionError 객체를 던짐.
    테스트 시계를 1초씩 돌림
    -> 실패 통지 1회, NetworkLostError · message_key NETWORK_LOST, 원인(__cause__)은 그 ConnectionError
    """
    cause = requests.ConnectionError("끊김")

    def answer(request) -> object:
        if request.method == "HEAD":
            return _response(request, 200, b"", {"Content-Length": str(file_run.TOTAL_SIZE)})
        return cause

    rig = retry_run._rig("file", tmp_path, monkeypatch)
    assert rig.data.base_url.startswith(FILE_URL)
    transport = _scripted(answer)
    monkeypatch.setattr(fd_module, "get_thread_session", lambda: transport)
    thread = retry_run._start(rig)
    retry_run._drive_settled(rig, lambda: bool(rig.failures))
    thread.join(timeout=10)

    assert len(rig.failures) == 1
    lost = rig.failures[0]
    assert isinstance(lost, NetworkLostError) and lost.message_key == NETWORK_LOST
    assert lost.__cause__ is cause
    assert not rig.finished.is_set()


# ================================================================ 이음매 자리


@pytest.mark.parametrize(
    "module",
    [fd_module, m3u8_module, aes_module, hls_fmp4_module, hls_ts_module, mp4_module],
    ids=["file", "m3u8", "hls_aes", "hls_fmp4", "hls_ts", "mp4"],
)
def test_download_modules_reach_requests_only_through_the_seam(module) -> None:
    """받기 모듈의 get_thread_session이 전송 계층 이음매의 함수여야 한다.

    받기 모듈 여섯
    -> module.get_thread_session is transport.get_thread_session
    """
    assert module.get_thread_session is transport_module.get_thread_session


def test_thread_transport_sends_through_the_threads_requests_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CVDV2_HTTP_TRANSPORT=requests이면 이음매 전송의 요청이 그 스레드 세션의 응답 hook을 불러야 한다.

    CVDV2_HTTP_TRANSPORT=requests (#396 — 기본은 pycurl)
    새 스레드에서: 그 스레드 세션에 RangeHost 어댑터 · 응답 hook을 단 뒤 이음매로 GET
    -> hook이 그 응답의 주소로 1회 불림, 전송은 RequestsTransport
    """
    monkeypatch.setenv(transport_module.TRANSPORT_ENV, transport_module.REQUESTS_TRANSPORT)
    host = RangeHost({"video.mp4": BODY})
    seen: list[str] = []
    kinds: list[type] = []

    def worker() -> None:
        thread_session = session_module.get_thread_session()
        thread_session.mount(RangeHost.BASE, host.session().get_adapter(RangeHost.BASE))
        thread_session.hooks["response"].append(
            lambda response, **kwargs: seen.append(response.url)
        )
        transport = transport_module.get_thread_session()
        kinds.append(type(transport))
        transport.get(host.url("video.mp4"), timeout=30).close()

    thread = threading.Thread(target=worker)  # 스레드 세션은 그 스레드가 끝나면 함께 사라진다
    thread.start()
    thread.join(timeout=10)

    assert kinds == [RequestsTransport]
    assert seen == [host.url("video.mp4")]
