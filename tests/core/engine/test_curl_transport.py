"""pycurl 전송의 계약 — 응답 모양 · 예외 · 리다이렉트 · 프록시 · 취소 (#396).

``CurlTransport``를 루프백 서버(``tests/support/scripted_server.py``)에 붙여 돌린다. requests 구현과
같은 모양 · 같은 예외 위계를 내는지, 엔진이 바깥에서 건 취소로 기다리던 전송이 바로 돌아오는지 잰다.
"""

import math
import socket
import threading
import time
from collections.abc import Callable, Iterator

import pytest
import requests

import core.engine.base as base_module
import core.engine.session as session_module
import core.engine.transport as transport_module
from core.engine.transport import CurlTransport, TransferCancelled
from tests.support.scripted_server import (
    Reply,
    SeenRequest,
    isolate_loopback,
    range_reply,
    scripted_server,
)

CHUNK = 8192  # 받기 루프가 쓰는 조각 크기(바이트)
BODY = bytes(range(256)) * 80  # 20480바이트 — CHUNK로 나누어떨어지지 않는다
CANCEL_RETURN = (
    1.0  # 취소를 건 뒤 전송이 돌아와야 하는 한도(초) — 소켓 대기 한 번(0.1초)보다 넉넉하다
)


def _range_script(request: SeenRequest) -> Reply:
    return range_reply(BODY, request.headers.get("range"))


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """기본 전송(pycurl)으로 프록시 없이 루프백에 닿게 한다 — 바깥 환경 변수를 지운다."""
    isolate_loopback(monkeypatch)


@pytest.fixture
def transport() -> Iterator[CurlTransport]:
    yield CurlTransport()


def _free_port() -> int:
    """지금 아무도 듣지 않는 루프백 포트."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


# ================================================================ 기본 전송 고르기


def test_thread_transport_is_curl_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """환경 변수가 없으면 이음매가 pycurl 전송을 돌려줘야 한다.

    CVDV2_HTTP_TRANSPORT 없음
    -> CurlTransport, 같은 스레드에서 다시 부르면 같은 객체
    """
    monkeypatch.delenv(transport_module.TRANSPORT_ENV, raising=False)

    first = transport_module.get_thread_session()

    assert isinstance(first, CurlTransport)
    assert transport_module.get_thread_session() is first


def test_thread_transport_is_requests_when_the_switch_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """환경 변수가 requests면 이음매가 requests 전송을 돌려줘야 한다.

    CVDV2_HTTP_TRANSPORT=" Requests " (대소문자 · 앞뒤 공백 무시)
    -> RequestsTransport
    """
    monkeypatch.setenv(transport_module.TRANSPORT_ENV, " Requests ")

    assert isinstance(transport_module.get_thread_session(), transport_module.RequestsTransport)


# ================================================================ 응답 모양


def test_range_get_gives_206_with_content_range_and_the_range_body(
    transport: CurlTransport,
) -> None:
    """범위 GET이면 206 · Content-Range · 그 범위의 본문이어야 한다.

    Range: bytes=100-299
    -> 206, Content-Range "bytes 100-299/20480", 본문 BODY[100:300]
    """
    with scripted_server(_range_script) as server:
        response = transport.get(
            server.url(), headers={"Range": "bytes=100-299"}, stream=True, timeout=5
        )
        body = b"".join(response.iter_content(CHUNK))

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 100-299/20480"
    assert body == BODY[100:300]


def test_range_ignored_by_the_server_gives_200_and_the_whole_body(
    transport: CurlTransport,
) -> None:
    """서버가 Range를 무시하면 200 · 전체 본문이어야 한다 — 엔진의 200 거부가 이 상태를 본다.

    Range: bytes=100-299, 서버는 Range 무시
    -> 200, 본문 BODY 전체
    """
    with scripted_server(lambda request: range_reply(BODY, None)) as server:
        response = transport.get(
            server.url(), headers={"Range": "bytes=100-299"}, stream=True, timeout=5
        )
        body = b"".join(response.iter_content(CHUNK))

    assert response.status_code == 200
    assert body == BODY


def test_iter_content_yields_chunks_of_the_requested_size(transport: CurlTransport) -> None:
    """iter_content가 요청한 크기로 나누고 마지막만 짧아야 한다.

    본문 20480바이트, chunk_size=8192
    -> 8192 · 8192 · 4096
    """
    with scripted_server(_range_script) as server:
        response = transport.get(server.url(), stream=True, timeout=5)
        sizes = [len(chunk) for chunk in response.iter_content(CHUNK)]

    assert sizes == [8192, 8192, 4096]


def test_get_without_stream_gives_content_and_text(transport: CurlTransport) -> None:
    """stream 없이 GET하면 content · text로 본문 전체를 읽을 수 있어야 한다.

    text/plain; charset=utf-8, 본문 "#EXTM3U\\n가"
    -> content는 그 바이트, text는 그 문자열
    """
    payload = "#EXTM3U\n가".encode()

    def script(request: SeenRequest) -> Reply:
        return Reply(body=payload, headers={"Content-Type": "text/plain; charset=utf-8"})

    with scripted_server(script) as server:
        response = transport.get(server.url("/list.m3u8"), timeout=5)

    assert response.content == payload
    assert response.text == "#EXTM3U\n가"


def test_head_gives_status_and_length_without_body(transport: CurlTransport) -> None:
    """HEAD면 상태 · Content-Length만 오고 본문이 없어야 한다.

    HEAD video.mp4
    -> 200, Content-Length "20480", content b""
    """
    with scripted_server(_range_script) as server:
        response = transport.head(server.url(), timeout=5)

    assert response.status_code == 200
    assert response.headers["content-length"] == "20480"
    assert response.content == b""


def test_raise_for_status_raises_http_error_that_the_engine_counts_as_permanent(
    transport: CurlTransport,
) -> None:
    """404면 raise_for_status가 HTTPError를 던지고 엔진이 영구 오류로 세야 한다.

    서버 404
    -> HTTPError, response.status_code 404, _is_permanent_error 참, 연결 오류 아님
    """
    with scripted_server(lambda request: Reply(status=404, body=b"no")) as server:
        response = transport.get(server.url(), timeout=5)
        with pytest.raises(requests.HTTPError) as caught:
            response.raise_for_status()

    assert caught.value.response.status_code == 404
    assert base_module._is_permanent_error(caught.value)
    assert not base_module._is_network_error(caught.value)


def test_closing_a_half_read_response_lets_the_next_request_through(
    transport: CurlTransport,
) -> None:
    """반쯤 읽은 응답을 닫으면 같은 전송의 다음 요청이 온전히 받아야 한다.

    첫 GET은 8192바이트 보낸 뒤 멈춤 — 조각 하나만 읽고 close, 같은 전송으로 다시 GET
    -> close 전 전송 중 1개 · 뒤 0개, 둘째 본문이 BODY 전체
    """

    def script(request: SeenRequest) -> Reply:
        if request.index == 0:
            return Reply(body=BODY, stall_after=CHUNK)
        return Reply(body=BODY)

    with scripted_server(script) as server:
        first = transport.get(server.url(), stream=True, timeout=5)
        next(iter(first.iter_content(CHUNK)))
        active_before = len(transport._active)
        first.close()
        active_after = len(transport._active)
        second = transport.get(server.url(), timeout=5)

    assert (active_before, active_after) == (1, 0)
    assert second.content == BODY


def test_leaving_with_closes_the_response_and_drops_the_rest(transport: CurlTransport) -> None:
    """with를 나가면 응답이 닫혀 남은 본문을 더 내주지 않아야 한다.

    서버가 8192바이트 보낸 뒤 멈춤 — with 안에서 조각 하나만 읽고 나감
    -> 나간 뒤 전송 중 0개, iter_content가 아무것도 내주지 않음
    """
    with scripted_server(lambda request: Reply(body=BODY, stall_after=CHUNK)) as server:
        with transport.get(server.url(), stream=True, timeout=5) as response:
            next(iter(response.iter_content(CHUNK)))
        active_after = len(transport._active)

    assert active_after == 0
    assert list(response.iter_content(CHUNK)) == []


def test_a_failed_status_check_closes_the_transfer(transport: CurlTransport) -> None:
    """raise_for_status가 4xx · 5xx로 던질 때 본문이 남은 전송을 끊어야 한다.

    503 머리 뒤 본문 8192바이트 보내고 멈춤(stream=True)
    -> HTTPError, 그 뒤 전송 중 0개
    """
    reply = Reply(status=503, body=BODY, stall_after=CHUNK)
    with scripted_server(lambda request: reply) as server:
        response = transport.get(server.url(), stream=True, timeout=5)
        with pytest.raises(requests.HTTPError):
            response.raise_for_status()
        active_after = len(transport._active)

    assert active_after == 0


def test_a_non_ascii_path_is_sent_percent_encoded(transport: CurlTransport) -> None:
    """주소에 비ASCII 문자가 있으면 requests처럼 UTF-8 퍼센트 인코딩으로 보내야 한다.

    GET /가.m4s, /%EA%B0%80b.m4s(이미 인코딩된 것)
    -> 서버가 받은 대상 /%EA%B0%80.m4s · /%EA%B0%80b.m4s, 둘 다 200
    """
    with scripted_server(lambda request: Reply(body=b"ok")) as server:
        first = transport.get(server.url("/가.m4s"), timeout=5)
        second = transport.get(server.url("/%EA%B0%80b.m4s"), timeout=5)
        targets = [request.target for request in server.seen()]

    assert targets == ["/%EA%B0%80.m4s", "/%EA%B0%80b.m4s"]
    assert (first.status_code, second.status_code) == (200, 200)


def test_waiting_longer_than_the_timeout_between_reads_does_not_time_out(
    transport: CurlTransport,
) -> None:
    """읽는 쪽이 시간 제한보다 오래 쉬었다 읽어도 시간 초과가 나지 않아야 한다.

    timeout=1, 첫 조각 뒤 2.5초 쉼(일시정지처럼 읽지 않음), 서버는 그동안 보낼 것을 다 보냄
    -> 나머지를 끝까지 받음
    """
    with scripted_server(_range_script) as server:
        response = transport.get(server.url(), stream=True, timeout=1)
        chunks = iter(response.iter_content(CHUNK))
        head = next(chunks)
        time.sleep(2.5)
        rest = b"".join(chunks)

    assert head + rest == BODY


def test_requests_carry_requests_default_headers_and_no_cookie(
    transport: CurlTransport,
) -> None:
    """요청이 requests의 기본 헤더를 싣고 쿠키는 싣지 않아야 한다.

    GET 한 번
    -> User-Agent · Accept가 requests 기본값과 같고, Accept-Encoding은 requests 기본 목록 가운데
       gzip · deflate만(libcurl이 이 둘만 풀 수 있다 — br 등은 알리지 않는다), Cookie 없음
    """
    with scripted_server(_range_script) as server:
        transport.get(server.url(), timeout=5)
        seen = server.seen()[0]

    defaults = requests.utils.default_headers()
    assert seen.headers["user-agent"] == defaults["User-Agent"]
    assert seen.headers["accept"] == defaults["Accept"]
    wanted = [name.strip() for name in defaults["Accept-Encoding"].split(",")]
    expected = ", ".join(name for name in wanted if name in ("gzip", "deflate"))
    assert seen.headers["accept-encoding"] == expected
    assert "cookie" not in seen.headers


def test_a_request_header_replaces_the_default_of_the_same_name(transport: CurlTransport) -> None:
    """요청별 헤더는 같은 이름의 기본 헤더를 바꿔야 한다(이름의 대소문자 무시).

    GET headers={"accept": "application/octet-stream"}
    -> 서버가 받은 Accept 머리가 1줄, 값 "application/octet-stream"
    """
    with scripted_server(_range_script) as server:
        transport.get(server.url(), headers={"accept": "application/octet-stream"}, timeout=5)
        seen = server.seen()[0]

    assert seen.header_names.count("accept") == 1
    assert seen.headers["accept"] == "application/octet-stream"


def test_iter_content_after_content_gives_the_body_again(transport: CurlTransport) -> None:
    """stream=False로 다 받은 응답의 iter_content는 받아 둔 본문을 조각으로 줘야 한다.

    GET(stream=False) 뒤 iter_content(8192)
    -> 8192 · 8192 · 4096바이트, 이어 붙이면 BODY
    """
    with scripted_server(_range_script) as server:
        response = transport.get(server.url(), timeout=5)
        chunks = list(response.iter_content(CHUNK))

    assert [len(chunk) for chunk in chunks] == [8192, 8192, 4096]
    assert b"".join(chunks) == BODY


# ================================================================ 리다이렉트


def _redirect_to(location: str, final: bytes = BODY) -> Callable[[SeenRequest], Reply]:
    def script(request: SeenRequest) -> Reply:
        if request.target == "/moved":
            return Reply(status=302, headers={"Location": location})
        return Reply(body=final)

    return script


def test_get_follows_a_redirect_and_reports_the_final_address(transport: CurlTransport) -> None:
    """GET이면 리다이렉트를 따라가 옮긴 주소의 본문과 그 주소를 내야 한다.

    /moved → 302 Location /video.mp4
    -> 200, 본문 BODY, url이 /video.mp4
    """
    with scripted_server(_redirect_to("/video.mp4")) as server:
        response = transport.get(server.url("/moved"), timeout=5)
        final_url = server.url("/video.mp4")

    assert response.status_code == 200
    assert response.content == BODY
    assert response.url == final_url


def test_a_streamed_response_after_a_redirect_reports_the_final_address_before_the_body(
    transport: CurlTransport,
) -> None:
    """리다이렉트 뒤 응답은 본문을 받기 전에도 옮긴 주소를 url과 오류 문구에 내야 한다.

    /moved → 302 Location /gone, /gone → 403 머리를 보낸 뒤 본문 전에 멈춤, stream=True
    -> url이 /gone, raise_for_status의 HTTPError 문구에 /gone
    """

    def script(request: SeenRequest) -> Reply:
        if request.target == "/moved":
            return Reply(status=302, headers={"Location": "/gone"})
        return Reply(status=403, body=b"denied", stall_after=0)

    with scripted_server(script) as server:
        response = transport.get(server.url("/moved"), stream=True, timeout=5)
        final_url = server.url("/gone")
        with pytest.raises(requests.HTTPError) as caught:
            response.raise_for_status()
        response.close()

    assert response.url == final_url
    assert final_url in str(caught.value)


def test_head_does_not_follow_redirects(transport: CurlTransport) -> None:
    """HEAD면 리다이렉트를 따라가지 않고 302를 그대로 내야 한다.

    HEAD /moved → 302 Location /video.mp4
    -> 302, Location "/video.mp4", 서버가 받은 요청 1개
    """
    with scripted_server(_redirect_to("/video.mp4")) as server:
        response = transport.head(server.url("/moved"), timeout=5)
        seen = server.seen()

    assert response.status_code == 302
    assert response.headers["location"] == "/video.mp4"
    assert len(seen) == 1


def test_redirect_to_a_non_http_scheme_is_refused_without_connecting(
    transport: CurlTransport,
) -> None:
    """HTTP · HTTPS가 아닌 곳으로 옮기라는 리다이렉트는 따라가지 않고 InvalidSchema여야 한다.

    /moved → 302 Location ftp://127.0.0.1:<같은 서버>/x, timeout=2
    -> InvalidSchema, 서버가 받은 요청은 /moved 1개
    """
    with scripted_server(lambda request: Reply(status=500)) as server:
        server.script = _redirect_to(f"ftp://127.0.0.1:{server.port}/x")
        with pytest.raises(requests.exceptions.InvalidSchema):
            transport.get(server.url("/moved"), timeout=2)
        seen = server.seen()

    assert [request.target for request in seen] == ["/moved"]


def test_a_redirect_loop_ends_as_too_many_redirects(transport: CurlTransport) -> None:
    """리다이렉트가 끝없이 돌면 TooManyRedirects여야 한다.

    /moved → 302 Location /moved
    -> TooManyRedirects
    """
    with scripted_server(_redirect_to("/moved")) as server:
        with pytest.raises(requests.TooManyRedirects):
            transport.get(server.url("/moved"), timeout=5)


# ================================================================ 프록시


def test_requests_go_through_the_proxy_from_the_environment(
    transport: CurlTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP_PROXY가 있으면 요청이 그 프록시로 가야 한다.

    HTTP_PROXY=루프백 프록시, 대상은 아무도 듣지 않는 포트
    -> 본문을 받음, 프록시가 받은 요청 줄이 대상의 절대 주소
    """
    target = f"http://127.0.0.1:{_free_port()}/video.mp4"
    for name in ("NO_PROXY", "no_proxy", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    with scripted_server(lambda request: Reply(body=BODY)) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url(""))
        response = transport.get(target, timeout=5)
        seen = proxy.seen()

    assert response.content == BODY
    assert [request.target for request in seen] == [target]


def test_no_proxy_sends_the_request_directly(
    transport: CurlTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """대상이 NO_PROXY에 들면 프록시를 거치지 않고 바로 가야 한다.

    HTTP_PROXY=루프백 프록시, NO_PROXY=127.0.0.1
    -> 서버가 받음, 프록시가 받은 요청 0개
    """
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with scripted_server(lambda request: Reply(body=b"proxy")) as proxy:
        with scripted_server(lambda request: Reply(body=BODY)) as server:
            monkeypatch.setenv("HTTP_PROXY", proxy.url(""))
            monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            response = transport.get(server.url(), timeout=5)
        proxied = proxy.seen()

    assert response.content == BODY
    assert proxied == []


# ================================================================ 예외 — requests와 같은 위계


def test_a_refused_connection_comes_up_as_connection_error_counted_as_network(
    transport: CurlTransport,
) -> None:
    """연결이 거부되면 ConnectionError이고 엔진이 회선 오류로 세야 한다.

    아무도 듣지 않는 루프백 포트로 GET
    -> requests.ConnectionError, _is_network_error 참
    """
    with pytest.raises(requests.ConnectionError) as caught:
        transport.get(f"http://127.0.0.1:{_free_port()}/", timeout=5)

    assert base_module._is_network_error(caught.value)


def test_no_response_within_the_timeout_comes_up_as_read_timeout(
    transport: CurlTransport,
) -> None:
    """연결 뒤 응답 머리가 시간 제한 안에 안 오면 ReadTimeout이고 회선 오류로 세야 한다.

    서버가 연결만 받고 답하지 않음, timeout=1
    -> requests.ReadTimeout, _is_network_error 참
    """
    with scripted_server(lambda request: Reply(silent=True, stall_for=5.0)) as server:
        with pytest.raises(requests.exceptions.ReadTimeout) as caught:
            transport.get(server.url(), stream=True, timeout=1)

    assert base_module._is_network_error(caught.value)


def test_a_body_cut_mid_way_comes_up_as_chunked_encoding_error(transport: CurlTransport) -> None:
    """본문을 받다 연결이 끊기면 ChunkedEncodingError이고 회선 오류로 세야 한다.

    Content-Length 20480, 8192바이트 보낸 뒤 서버가 연결을 끊음
    -> 그때까지 받은 조각 뒤 ChunkedEncodingError, _is_network_error 참
    """
    received = bytearray()
    with scripted_server(lambda request: Reply(body=BODY, cut_after=CHUNK)) as server:
        response = transport.get(server.url(), stream=True, timeout=5)
        with pytest.raises(requests.exceptions.ChunkedEncodingError) as caught:
            for chunk in response.iter_content(CHUNK):
                received.extend(chunk)

    assert bytes(received) == BODY[:CHUNK]
    assert base_module._is_network_error(caught.value)


# ================================================================ 구간 입력 조회 시간 재기와의 호환


def test_a_hook_error_before_the_response_is_returned_closes_the_transfer() -> None:
    """응답을 돌려주기 전에 응답 hook이 예외를 내면 전송을 끊고 다음 요청이 지나가야 한다.

    새 스레드에서: 그 스레드 세션에 예외를 내는 hook, 본문이 멈춘 GET(stream=True)
    -> hook의 예외가 올라옴, 전송 중인 요청 0개, hook을 뗀 뒤 같은 전송의 GET이 200 · BODY
    """
    results: list[object] = []

    def script(request: SeenRequest) -> Reply:
        if request.target == "/stall":
            return Reply(body=BODY, stall_after=CHUNK)
        return Reply(body=BODY)

    def failing_hook(response: object, **kwargs: object) -> None:
        raise RuntimeError("hook")

    with scripted_server(script) as server:

        def worker() -> None:
            hooks = session_module.get_thread_session().hooks["response"]
            transport = CurlTransport()
            hooks.append(failing_hook)
            try:
                transport.get(server.url("/stall"), stream=True, timeout=5)
            except RuntimeError as error:
                results.append(error)
            results.append(len(transport._active))
            hooks.remove(failing_hook)
            response = transport.get(server.url(), timeout=5)
            results.append((response.status_code, response.content))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=20)

    assert isinstance(results[0], RuntimeError)
    assert results[1:] == [0, (200, BODY)]


def test_the_threads_requests_session_hooks_see_curl_responses() -> None:
    """pycurl 전송의 응답도 그 스레드 requests 세션의 응답 hook에 와야 한다.

    새 스레드에서: 그 스레드 세션에 응답 hook을 단 뒤 이음매로 GET
    -> hook 1회, 상태 200 · Content-Length "20480" · elapsed 0 이상
    """
    seen: list[tuple[int, str, float]] = []
    kinds: list[type] = []

    with scripted_server(_range_script) as server:

        def worker() -> None:
            session_module.get_thread_session().hooks["response"].append(
                lambda response, **kwargs: seen.append(
                    (
                        response.status_code,
                        response.headers.get("Content-Length"),
                        response.elapsed.total_seconds(),
                    )
                )
            )
            thread_transport = transport_module.get_thread_session()
            kinds.append(type(thread_transport))
            thread_transport.get(server.url(), timeout=5).close()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=10)

    assert kinds == [CurlTransport]
    assert len(seen) == 1
    status, length, elapsed = seen[0]
    assert (status, length) == (200, "20480")
    assert elapsed >= 0


# ================================================================ 바깥에서 취소 (TransferWatch)


def _cancel_when_stalled(watch: transport_module.TransferWatch, after: float) -> list[float]:
    """다른 스레드에서 멎은 시간이 after초를 넘으면 취소를 걸고, 건 시각을 적는다.

    10초 안에 after초에 닿지 않으면 시각 대신 nan을 적고 취소한다 — 테스트의 시각 단언이 실패한다.
    """
    marks: list[float] = []

    def run() -> None:
        deadline = time.monotonic() + 10
        while watch.stalled_seconds() < after and time.monotonic() < deadline:
            time.sleep(0.02)
        reached = watch.stalled_seconds() >= after
        marks.append(time.monotonic() if reached else math.nan)
        watch.cancel(transport_module.CANCEL_STALL, watch.stalled_seconds())

    threading.Thread(target=run, daemon=True).start()
    return marks


def test_a_body_stalled_mid_way_returns_at_once_when_cancelled(transport: CurlTransport) -> None:
    """본문이 멎은 요청에 취소를 걸면 기다리던 읽기가 곧바로 TransferCancelled로 돌아와야 한다.

    서버가 8192바이트 보낸 뒤 멈춤(timeout=30), 멎은 지 0.5초에 다른 스레드가 취소
    -> TransferCancelled(stall), 멎은 시간 0.5초 이상, 취소 뒤 CANCEL_RETURN초 안에 돌아옴
    """
    with scripted_server(lambda request: Reply(body=BODY, stall_after=CHUNK)) as server:
        with transport_module.watching() as watch:
            marks = _cancel_when_stalled(watch, 0.5)
            response = transport.get(server.url(), stream=True, timeout=30)
            with pytest.raises(TransferCancelled) as caught:
                for _chunk in response.iter_content(CHUNK):
                    pass
            returned = time.monotonic()

    assert caught.value.reason == transport_module.CANCEL_STALL
    assert caught.value.stalled_seconds >= 0.5
    assert returned - marks[0] < CANCEL_RETURN


def test_waiting_for_response_headers_returns_at_once_when_cancelled(
    transport: CurlTransport,
) -> None:
    """응답 머리를 기다리는 요청도 취소를 걸면 곧바로 TransferCancelled로 돌아와야 한다.

    서버가 연결만 받고 답하지 않음(timeout=30), 멎은 지 0.5초에 취소
    -> get이 TransferCancelled, 멎은 시간 0.5초 이상, 취소 뒤 CANCEL_RETURN초 안에 돌아옴
    """
    with scripted_server(lambda request: Reply(silent=True)) as server:
        with transport_module.watching() as watch:
            marks = _cancel_when_stalled(watch, 0.5)
            with pytest.raises(TransferCancelled) as caught:
                transport.get(server.url(), stream=True, timeout=30)
            returned = time.monotonic()

    assert caught.value.stalled_seconds >= 0.5
    assert returned - marks[0] < CANCEL_RETURN


def test_a_trickling_body_is_never_seen_as_stalled(transport: CurlTransport) -> None:
    """바이트가 조금씩이라도 오면 멎은 시간이 그 간격을 넘지 않아야 한다 (#347).

    서버가 512바이트를 0.2초마다(약 4초 동안 20번), 읽는 쪽은 8192바이트씩 요청
    -> 받는 동안 잰 멎은 시간의 최댓값이 0.6초 아래, 본문 끝까지 받음
    """
    body = BODY[: 512 * 20]
    peaks: list[float] = []
    with scripted_server(lambda request: Reply(body=body, chunk=512, gap=0.2)) as server:
        with transport_module.watching() as watch:
            done = threading.Event()

            def sample() -> None:
                while not done.is_set():
                    peaks.append(watch.stalled_seconds())
                    time.sleep(0.02)

            sampler = threading.Thread(target=sample, daemon=True)
            sampler.start()
            try:
                response = transport.get(server.url(), stream=True, timeout=30)
                received = b"".join(response.iter_content(CHUNK))
            finally:
                done.set()
                sampler.join(timeout=5)

    assert received == body
    assert max(peaks) < 0.6


def test_a_request_under_a_cancelled_watch_is_not_sent(transport: CurlTransport) -> None:
    """이미 취소가 걸린 감시 아래에서 보낸 요청은 서버에 가지 않고 TransferCancelled여야 한다.

    watch.cancel(stop) 뒤 GET
    -> TransferCancelled(stop), 서버가 받은 요청 0개
    """
    with scripted_server(_range_script) as server:
        with transport_module.watching() as watch:
            watch.cancel(transport_module.CANCEL_STOP)
            with pytest.raises(TransferCancelled) as caught:
                transport.get(server.url(), timeout=5)
        seen = server.seen()

    assert caught.value.reason == transport_module.CANCEL_STOP
    assert seen == []


# ================================================================ 연결 재사용 · 대기 루프 비용

PUMP_OVERHEAD_LIMIT = 0.05  # 연속 요청 하나에 걸려도 되는 시간(초) — 소켓 대기 한 번(0.1초)의 절반


def test_same_host_requests_reuse_one_connection_per_worker() -> None:
    """작업자 여럿이 같은 호스트에서 거듭 받으면 서버가 받은 연결 수가 작업자 수 이하여야 한다.

    작업자 3개, 작업자마다 get(stream=True) · iter_content를 10번
    -> 서버가 받아들인 연결 3개 이하, 30번 모두 본문 전체를 받음
    """
    workers = 3
    received: list[bytes] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    with scripted_server(lambda request: Reply(body=BODY)) as server:

        def work() -> None:
            try:
                for _ in range(10):
                    response = transport_module.get_thread_session().get(
                        server.url(), stream=True, timeout=10
                    )
                    body = b"".join(response.iter_content(CHUNK))
                    with lock:
                        received.append(body)
            except BaseException as exc:  # noqa: BLE001 — 작업자 예외를 본 스레드에서 단언한다
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        accepted = server.accepted

    assert errors == []
    assert received == [BODY] * 30
    assert accepted <= workers


def test_back_to_back_requests_add_no_socket_wait(transport: CurlTransport) -> None:
    """같은 연결로 연달아 받으면 요청 하나가 소켓 대기 한 번(0.1초)만큼의 시간을 더하지 않아야 한다.

    본문 20480바이트를 같은 전송으로 20번 연달아 get(stream=True) · iter_content
    -> 요청당 걸린 시간의 중앙값이 PUMP_OVERHEAD_LIMIT(0.05초) 아래
    """
    spans: list[float] = []
    with scripted_server(lambda request: Reply(body=BODY)) as server:
        for _ in range(20):
            start = time.perf_counter()
            response = transport.get(server.url(), stream=True, timeout=10)
            assert b"".join(response.iter_content(CHUNK)) == BODY
            spans.append(time.perf_counter() - start)

    assert sorted(spans)[len(spans) // 2] < PUMP_OVERHEAD_LIMIT
