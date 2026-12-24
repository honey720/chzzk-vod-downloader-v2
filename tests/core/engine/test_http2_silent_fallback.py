"""HTTP/2 연결이 바이트를 주지 않을 때 HTTP/1.1로 넘기기 (#869).

HTTP/2를 제안한 연결만 막고 HTTP/1.1에는 정상으로 답하는 루프백 서버(``h2_block``)에서 받는다. 판정
시간은 테스트마다 줄인다. 전환 판정(``SegmentRoute.settle_failure``)은 가짜 시계로 따로 잰다.
"""

import ssl
import time
from pathlib import Path

import pycurl
import pytest
import requests

import core.engine.base as base_module
import core.engine.http2_route as route_module
from core.engine.base import NetworkLostError
from core.engine.http2_route import HTTP2_ENV, SegmentRoute
from core.engine.multiplex import VERDICT_H1, CurlMultiplexPool, MultiplexResponse
from core.engine.transport import (
    CANCEL_STALL,
    CurlResponse,
    LinkDownError,
    TransferCancelled,
    TransferWatch,
    TransportResponse,
)
from core.models.download_state import DownloadState
from tests.core.engine.test_http2_route import (
    CONTENT,
    LATE_ANSWER,
    STALL_AFTER,
    RouteRig,
    _download,
    _io_threads,
    _serve,
)
from tests.core.engine.test_stall_cancel import _idle_engine
from tests.support.h2_server import BLOCK_HELLO, BLOCK_RESET, BLOCK_TLS, H2TestServer
from tests.support.scripted_server import isolate_loopback
from tests.support.tls_segment_server import make_certificate

pytest.importorskip("h2")

STALL = 0.5  # 줄인 멎음 판정(초) — 풀과 엔진이 같은 값을 쓴다
LOST = 1.5  # 줄인 회선 끊김 판정(초) — 실제 값(10 · 30초)처럼 멎음 판정의 세 배
NO_ANSWER = "Switched to HTTP/1.1: no answer over HTTP/2"
WAIT = 20.0  # 조건을 기다리는 한도(초)
LIMITS = (10.0, 30.0, 10.0)  # 엔진의 시간(초) — 모두 연결 오류 · 멎음이 섞임 · 멎은 요청 취소


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """루프백 서버용 자기 서명 인증서 · 키."""
    return make_certificate(tmp_path_factory.mktemp("silentcert"))


@pytest.fixture(autouse=True)
def _http2_on(monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]) -> None:
    """HTTP/2를 켜고 루프백 서버 인증서를 믿게 한다. 판정 시간은 STALL · LOST초로 줄인다."""
    isolate_loopback(monkeypatch)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(certificate[0]))
    monkeypatch.setenv(HTTP2_ENV, "1")
    monkeypatch.setattr(route_module, "STALL_SECONDS", STALL)
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", STALL)
    monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", LOST)


def _wait_until_blocked(server: H2TestServer) -> None:
    deadline = time.monotonic() + WAIT
    while not server.blocked:
        assert time.monotonic() < deadline, "HTTP/2 연결이 서버에 닿지 않음"
        time.sleep(0.005)


def _wait_until_http1_get(server: H2TestServer) -> None:
    deadline = time.monotonic() + WAIT
    while not server.h1_at:
        assert time.monotonic() < deadline, "HTTP/1.1 GET이 서버에 닿지 않음"
        time.sleep(0.005)


# ================================================================ HTTP/2만 막는 네트워크


@pytest.mark.parametrize("block", [BLOCK_HELLO, BLOCK_TLS])
def test_a_silent_http2_connection_moves_the_download_to_http1(
    tmp_path: Path, certificate: tuple[Path, Path], block: str
) -> None:
    """HTTP/2 연결이 바이트를 주지 않으면 첫 멎음 뒤 HTTP/1.1로 끝까지 받아야 한다.

    ClientHello 뒤 침묵 · TLS를 맺은 뒤 침묵, HTTP/1.1에는 정상, 멎음 판정 0.5초
    -> 산출물 = 원본, 실패 수 0, 막힌 HTTP/2 연결 1개, 첫 HTTP/1.1 GET은 막힌 지 0.4초 이상 뒤
    """
    with _serve(certificate, h2_block=block) as server:
        rig = _download(tmp_path, server)
        blocked, first_get = list(server.blocked), server.h1_at[0]

    assert len(blocked) == 1
    assert first_get - blocked[0] >= STALL - 0.1  # 서버가 ClientHello를 보는 시각은 요청보다 늦다
    assert rig.data.failed_threads == 0
    assert rig.summaries()[0].endswith(NO_ANSWER)


def test_http2_connections_that_are_reset_move_the_download_to_http1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """HTTP/2 연결이 리셋되기만 하면 회선 끊김으로 끝내지 않고 HTTP/1.1로 받아야 한다.

    HTTP/2를 제안한 연결은 모두 RST, HTTP/1.1에는 정상, 두 회선 끊김 판정 시간 3초
    -> 산출물 = 원본, 막힌 HTTP/2 연결 2개 이상, 첫 HTTP/1.1 GET은 막힌 지 1초 이상 뒤
    """
    monkeypatch.setattr(base_module, "_ALL_FAILED_QUIET_SECONDS", 3.0)
    monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", 3.0)
    with _serve(certificate, h2_block=BLOCK_RESET) as server:
        rig = _download(tmp_path, server)
        blocked, first_get = list(server.blocked), server.h1_at[0]

    assert len(blocked) >= 2
    assert first_get - blocked[0] >= 1.0
    assert rig.summaries()[0].endswith(NO_ANSWER)


def _judge_only_silent_connections(monkeypatch: pytest.MonkeyPatch, server: H2TestServer) -> None:
    """서버가 침묵시킨 연결만 풀이 멎음으로 판정하게 한다. 늦게 답하는 연결은 판정하지 않는다."""
    judge = CurlMultiplexPool._watch_stall

    def silent_only(pool: CurlMultiplexPool) -> None:
        if len(server.stalled) + len(server.blocked) > pool.replacements:
            judge(pool)

    monkeypatch.setattr(CurlMultiplexPool, "_watch_stall", silent_only)
    # 엔진의 멎음 취소 · 회선 끊김 판정은 서버를 보지 않는다 — 제품 값으로 두어 풀이 먼저 판정한다
    monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", LIMITS[1])
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", LIMITS[2])


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_http2_going_silent_mid_download_resumes_the_parts_over_http1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """받던 연결이 멎고 새 HTTP/2 연결이 침묵하면 받은 곳부터 HTTP/1.1로 이어받아야 한다.

    첫 HTTP/2 연결이 0초 · 0.7초 뒤 답하고 600KB 뒤 멎음, 그 뒤 HTTP/2 연결은 침묵, HTTP/1.1에는
    정상, 풀의 멎음 판정 0.5초 (#887)
    -> 산출물 = 원본, 버린 바이트 0, 실패 수 0, 막힌 HTTP/2 연결 1개, 연결 바꿈 2
    """
    with _serve(
        certificate,
        stall_after=STALL_AFTER,
        mute_stalled=True,
        h2_block=BLOCK_HELLO,
        h2_open=1,
        h2_delay=first_answer,
    ) as server:
        _judge_only_silent_connections(monkeypatch, server)
        rig = _download(tmp_path, server)
        blocked = len(server.blocked)

    assert blocked == 1
    assert rig.data.discarded_bytes == 0
    assert rig.data.failed_threads == 0
    (summary,) = rig.summaries()
    assert "Reconnects: 2 " in summary
    assert summary.endswith(NO_ANSWER)


def test_a_request_caught_by_a_silent_stall_goes_to_http1(
    certificate: tuple[Path, Path],
) -> None:
    """전환 여부를 확인한 직후 답이 없다고 정해지면 그 요청은 HTTP/2로 나가지 않아야 한다.

    HTTP/2로 200을 받은 뒤, 전환 확인과 풀 요청 사이에 unanswered를 켬
    -> 응답이 CurlResponse, 서버가 본 연결 ["h2", "http/1.1"], 까닭 "no answer over HTTP/2"
    """
    pool = CurlMultiplexPool()
    route = SegmentRoute(pool)
    send = pool.get

    def silent_first(url: str, **options: object) -> TransportResponse:
        pool.unanswered = True
        return send(url, **options)  # type: ignore[arg-type]

    try:
        with _serve(certificate) as server:
            first = route.get(server.url("/status/200"), timeout=5)
            pool.get = silent_first  # type: ignore[method-assign]
            response = route.get(server.url(), timeout=5)
            connections = list(server.log.connections)
    finally:
        route.close()

    assert isinstance(first, MultiplexResponse)
    assert type(response) is CurlResponse
    assert response.content == CONTENT
    assert connections == ["h2", "http/1.1"]
    assert route.switch_reason() == "no answer over HTTP/2"


# ================================================================ 전환 판정과 HTTP/1.1을 기다리는 기한


STALLED = TransferCancelled(CANCEL_STALL, 10.0)


@pytest.mark.parametrize(
    ("exc", "now", "silent", "switched"),
    [
        pytest.param(STALLED, 10.0, True, True, id="first-stall"),
        pytest.param(STALLED, 30.0, True, True, id="late-stall"),
        pytest.param(STALLED, 30.0, False, False, id="stall-of-an-answering-connection"),
        pytest.param(requests.exceptions.SSLError(), 4.9, False, False, id="error-early"),
        pytest.param(requests.exceptions.SSLError(), 5.0, False, True, id="error-half"),
        pytest.param(requests.exceptions.SSLError(), 12.0, False, True, id="error-late"),
        pytest.param(LinkDownError(), 14.9, False, False, id="link-down-early"),
        pytest.param(LinkDownError(), 15.0, False, True, id="link-down-half"),
        pytest.param(requests.HTTPError(), 29.0, False, False, id="server-answered"),
    ],
)
def test_the_switch_waits_for_one_http1_try_without_moving_the_clock(
    exc: Exception, now: float, silent: bool, switched: bool
) -> None:
    """답이 없어 넘기면 판정을 셀 시각은 그대로 두고 HTTP/1.1 요청 한 번을 10초까지 기다려야 한다.

    마지막 수신 0초, 회선 끊김 판정 10 · 30초, 멎은 요청 취소 10초. 실패한 시각과 예외는 매개변수
    -> 전환 여부가 표와 같음, 돌려준 시각 0.0, 전환했으면 9.9초 뒤까지 기다리고 10초 뒤에는 기다리지 않음
    """
    pool = CurlMultiplexPool()
    route = SegmentRoute(pool)
    pool.unanswered = silent
    try:
        result = route.settle_failure(exc, now, 0.0, LIMITS)
        reason = route.switch_reason()
        waits = [route.awaits_http1(now + later) for later in (0.0, 9.9, 10.0)]
    finally:
        route.close()

    assert result == 0.0
    assert (reason is not None) is switched
    assert waits == [switched, switched, False]


def test_the_http1_wait_is_set_only_once_and_never_after_an_http1_answer() -> None:
    """HTTP/1.1을 기다리는 기한은 한 번만 정하고, HTTP/1.1로 판정된 뒤에는 정하지 않아야 한다.

    마지막 수신 0초 · 멎음 취소 30초와 35초, 판정이 h1인 풀의 멎음 취소 30초와 35초
    -> 39초에 기다림 · 41초에 기다리지 않음, 둘 다 기다리지 않음
    """
    results = []
    for verdict in (None, VERDICT_H1):
        pool = CurlMultiplexPool()
        route = SegmentRoute(pool)
        pool.unanswered = True
        pool._verdict = verdict
        for now in (30.0, 35.0):
            route.settle_failure(STALLED, now, 0.0, LIMITS)
        results.append([route.awaits_http1(at) for at in (39.0, 41.0)])
        route.close()

    assert results == [[True, False], [False, False]]


# ================================================================ 다시 요청하기를 기다리는 동안의 회선 끊김 판정

ITEM_A, ITEM_B = (0, 99), (100, 199)  # 마지막 두 파트 — 대기열에 새로 꺼낼 항목이 없다


class _RefusedTransport:
    """HTTP/1.1 요청이 모두 연결 거부로 끝나는 전송."""

    def get(self, url: str, **options: object) -> TransportResponse:
        raise LinkDownError


class _Clocked:
    """시각을 손으로 정하는 엔진 — 슬롯 0 · 1이 마지막 두 파트를 받는 중이다."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.engine = _idle_engine(tmp_path)
        self.now = 0.0
        monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 10.0)
        monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", 30.0)
        monkeypatch.setattr(self.engine, "_retry_now", lambda: self.now)
        self.engine.s.remaining_ranges = []
        self.engine._received_at = 0.0
        self.engine._watches = {0: TransferWatch(), 1: TransferWatch()}
        self.engine._route = self.route = SegmentRoute(CurlMultiplexPool())

    def fail(self, slot: int, item: tuple[int, int], now: float, exc: Exception) -> object:
        """slot의 요청이 now초에 실패하고 작업자가 끝난 것까지 옮긴다. 실패 통지를 돌려준다."""
        self.now = now
        failure = self.engine._requeue_failed(item, slot, exc).failure
        self.engine.future_dict.pop(slot, None)
        return failure


@pytest.mark.parametrize(
    ("error", "switched_at"),
    [
        pytest.param(requests.exceptions.SSLError, 12.0, id="tls-error"),
        pytest.param(LinkDownError, 32.0, id="link-down"),
    ],
)
def test_a_failure_before_the_http1_try_does_not_end_as_network_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception], switched_at: float
) -> None:
    """HTTP/1.1로 다시 요청하기를 기다리는 동안 다른 작업자가 실패해도 끝내지 않아야 한다.

    마지막 수신 0초, 슬롯 0이 판정 시간을 넘긴 12 · 32초에 연결 오류로 실패해 전환, 1초 뒤 슬롯 1도 실패
    -> 두 번 모두 failure None, HTTP/1.1 요청이 한 번 끝난 뒤의 실패는 NetworkLostError
    """
    rig = _Clocked(tmp_path, monkeypatch)
    try:
        first = rig.fail(0, ITEM_A, switched_at, error())
        second = rig.fail(1, ITEM_B, switched_at + 1.0, error())
        monkeypatch.setattr(route_module, "own_transport", _RefusedTransport)
        with pytest.raises(LinkDownError):
            rig.route.get("http://127.0.0.1:9/")
        third = rig.fail(0, ITEM_A, switched_at + 3.0, error())
    finally:
        rig.route.close()

    assert rig.route.switch_reason() == "no answer over HTTP/2"
    assert (first, second) == (None, None)
    assert isinstance(third, NetworkLostError)


@pytest.mark.parametrize(
    ("error", "switched_at"),
    [
        pytest.param(requests.exceptions.SSLError, 12.0, id="tls-error"),
        pytest.param(LinkDownError, 32.0, id="link-down"),
    ],
)
def test_the_wait_for_the_http1_try_ends_after_one_stall_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception], switched_at: float
) -> None:
    """HTTP/1.1 요청이 끝내 나가지 않아도 전환 뒤 10초가 지나면 회선 끊김으로 끝내야 한다.

    마지막 수신 0초, 12 · 32초에 전환, HTTP/1.1 요청 0번, 슬롯 1이 전환 뒤 5 · 9.9 · 10초에 실패
    -> failure가 None · None · NetworkLostError
    """
    rig = _Clocked(tmp_path, monkeypatch)
    try:
        rig.fail(0, ITEM_A, switched_at, error())
        results = [rig.fail(1, ITEM_B, switched_at + later, error()) for later in (5.0, 9.9, 10.0)]
    finally:
        rig.route.close()

    assert results[:2] == [None, None]
    assert isinstance(results[2], NetworkLostError)


# ================================================================ 막는 서버의 ClientHello 판정


def _answers(curl: pycurl.Curl) -> bool:
    """서버가 바이트를 보내면 True, 연결을 끊으면 False."""
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        try:
            return bool(curl.recv(1))
        except BlockingIOError:
            pass  # 아직 온 것이 없다
        except pycurl.error:
            return False
        time.sleep(0.005)
    raise AssertionError("서버가 답하지도 끊지도 않음")


@pytest.mark.parametrize(("offered", "blocked"), [(["h2", "http/1.1"], 1), (["http/1.1"], 0)])
@pytest.mark.parametrize("first_bytes", [3, 5, 60])
def test_the_blocking_server_reads_a_client_hello_that_arrives_in_pieces(
    certificate: tuple[Path, Path], offered: list[str], blocked: int, first_bytes: int
) -> None:
    """ClientHello가 둘로 나뉘어 와도 HTTP/2를 제안한 연결만 막아야 한다.

    앞 3 · 5 · 60바이트를 보내고 0.2초 뒤 나머지를 보냄, h2_block=BLOCK_RESET
    -> h2를 제안하면 막은 연결 1개, http/1.1만 제안하면 0개이고 서버가 TLS 답을 보냄
    """
    context = ssl.create_default_context(cafile=str(certificate[0]))
    context.set_alpn_protocols(offered)
    outgoing = ssl.MemoryBIO()
    tls = context.wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname="127.0.0.1")
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    hello = outgoing.read()
    curl = pycurl.Curl()  # 파이썬 소켓의 connect는 네트워크 가드가 막는다 — curl로 TCP만 맺는다
    try:
        with _serve(certificate, h2_block=BLOCK_RESET) as server:
            curl.setopt(pycurl.URL, f"http://127.0.0.1:{server.port}/")
            curl.setopt(pycurl.CONNECT_ONLY, 1)
            curl.setopt(pycurl.TCP_NODELAY, 1)
            curl.perform()
            curl.send(hello[:first_bytes])
            time.sleep(0.2)
            curl.send(hello[first_bytes:])
            answered = _answers(curl)
            seen = len(server.blocked)
    finally:
        curl.close()

    assert seen == blocked
    assert answered is (not blocked)


# ================================================================ 일시정지 · 중지


def test_pausing_a_silent_connection_does_not_switch_until_resumed(
    tmp_path: Path, certificate: tuple[Path, Path]
) -> None:
    """HTTP/2 연결이 침묵하는 동안 일시정지하면 전환하지 않고, 재개한 뒤 전환해 끝까지 받아야 한다.

    HTTP/2 침묵, 연결이 막힌 직후 1.0초 일시정지(멎음 판정 0.5초), 재개
    -> 일시정지 동안 HTTP/1.1 GET 0, 재개 뒤 산출물 = 원본, 상태 FINISHED
    """
    with _serve(certificate, h2_block=BLOCK_HELLO) as server:
        rig = RouteRig(tmp_path, server)
        rig.start()
        _wait_until_blocked(server)
        assert rig.data.model.pause() is True
        time.sleep(1.0)
        while_paused = len(server.h1_at)
        assert rig.data.model.resume() is True
        rig.finish()

    assert while_paused == 0
    assert rig.output.read_bytes() == CONTENT
    assert rig.summaries()[0].endswith(NO_ANSWER)
    assert rig.data.model.state is DownloadState.FINISHED


def test_pausing_during_the_http1_try_does_not_end_as_network_lost(
    tmp_path: Path, certificate: tuple[Path, Path]
) -> None:
    """HTTP/1.1로 물어보는 동안 회선 끊김 판정보다 오래 일시정지해도 재개하면 끝까지 받아야 한다.

    HTTP/2 침묵, HTTP/1.1은 0.3초 뒤 답함, 첫 HTTP/1.1 GET 직후 2.0초 일시정지(판정 1.5초)
    -> 실패 0, 산출물 = 원본
    """
    with _serve(certificate, h2_block=BLOCK_HELLO, h1_delay=0.3) as server:
        rig = RouteRig(tmp_path, server)
        rig.start()
        _wait_until_http1_get(server)
        assert rig.data.model.pause() is True
        time.sleep(LOST + 0.5)
        assert rig.data.model.resume() is True
        rig.finish()

    assert rig.failures == []
    assert rig.output.read_bytes() == CONTENT


@pytest.mark.parametrize("during_http1", [False, True])
def test_stopping_around_the_switch_returns_at_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    during_http1: bool,
) -> None:
    """HTTP/2가 침묵하는 동안이나 HTTP/1.1 답을 기다리는 동안 중지하면 곧바로 끝나야 한다.

    HTTP/2 침묵(멎음 판정 30초) 중 중지, HTTP/1.1이 30초 뒤 답하는 서버에서 첫 GET 직후 중지
    -> 2초 안에 실행 끝남, 실패 0, 산출물 지움, I/O 스레드 0개
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", STALL if during_http1 else 30.0)
    monkeypatch.setattr(route_module, "STALL_SECONDS", STALL if during_http1 else 30.0)
    with _serve(certificate, h2_block=BLOCK_HELLO, h1_delay=30.0) as server:
        rig = RouteRig(tmp_path, server)
        rig.start()
        (_wait_until_http1_get if during_http1 else _wait_until_blocked)(server)
        stopped = time.monotonic()
        rig.data.model.stop()
        assert rig.thread is not None
        rig.thread.join(10)
        took = time.monotonic() - stopped

    assert not rig.thread.is_alive()
    assert took < 2.0
    assert rig.failures == []
    assert not rig.output.exists()
    assert _io_threads() == []
