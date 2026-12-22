"""HTTP/2 연결이 바이트를 주지 않을 때 HTTP/1.1로 넘기기 (#869).

HTTP/2를 제안한 연결만 막고 HTTP/1.1에는 정상으로 답하는 루프백 서버(``h2_block``)에서 받는다. 판정
시간은 테스트마다 줄인다. 시각 계산(``SegmentRoute.settle_failure``)은 가짜 시계로 따로 잰다.
"""

import time
from pathlib import Path

import pytest
import requests

import core.engine.base as base_module
import core.engine.http2_route as route_module
from core.engine.http2_route import HTTP2_ENV, SegmentRoute
from core.engine.multiplex import VERDICT_H1, CurlMultiplexPool, MultiplexResponse
from core.engine.transport import (
    CANCEL_STALL,
    CurlResponse,
    LinkDownError,
    TransferCancelled,
    TransportResponse,
)
from core.models.download_state import DownloadState
from tests.core.engine.test_http2_route import (
    CONTENT,
    STALL_AFTER,
    RouteRig,
    _download,
    _io_threads,
    _serve,
)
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


def test_http2_going_silent_mid_download_resumes_the_parts_over_http1(
    tmp_path: Path, certificate: tuple[Path, Path]
) -> None:
    """받던 연결이 멎고 새 HTTP/2 연결이 침묵하면 받은 곳부터 HTTP/1.1로 이어받아야 한다.

    첫 HTTP/2 연결이 600KB 뒤 멎음, 그 뒤 HTTP/2 연결은 침묵, HTTP/1.1에는 정상
    -> 산출물 = 원본, 버린 바이트 0, 실패 수 0, 막힌 HTTP/2 연결 1개, 연결 바꿈 2
    """
    with _serve(
        certificate, stall_after=STALL_AFTER, mute_stalled=True, h2_block=BLOCK_HELLO, h2_open=1
    ) as server:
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


# ================================================================ 회선 끊김 판정을 셀 시각


STALLED = TransferCancelled(CANCEL_STALL, 10.0)


@pytest.mark.parametrize(
    ("exc", "now", "silent", "switched", "counted_from"),
    [
        pytest.param(STALLED, 10.0, True, True, 0.0, id="first-stall-keeps-the-clock"),
        pytest.param(STALLED, 20.0, True, True, 0.0, id="second-stall-keeps-the-clock"),
        pytest.param(STALLED, 30.0, True, True, 10.0, id="late-stall-leaves-one-try"),
        pytest.param(STALLED, 30.0, False, False, 0.0, id="stall-of-an-answering-connection"),
        pytest.param(requests.exceptions.SSLError(), 4.9, False, False, 0.0, id="error-early"),
        pytest.param(requests.exceptions.SSLError(), 5.0, False, True, 0.0, id="error-half"),
        pytest.param(requests.exceptions.SSLError(), 12.0, False, True, 2.5, id="error-late"),
        pytest.param(LinkDownError(), 14.9, False, False, 0.0, id="link-down-early"),
        pytest.param(LinkDownError(), 15.0, False, True, 0.0, id="link-down-half"),
        pytest.param(requests.HTTPError(), 29.0, False, False, 0.0, id="server-answered"),
    ],
)
def test_the_switch_leaves_only_the_time_of_one_http1_try(
    exc: Exception, now: float, silent: bool, switched: bool, counted_from: float
) -> None:
    """답이 없어 넘길 때 판정을 셀 시각은 HTTP/1.1로 한 번 요청할 시간만 남겨야 한다.

    마지막 수신 0초, 회선 끊김 판정 10 · 30초, 멎은 요청 취소 10초. 실패한 시각과 예외는 매개변수
    -> 전환 여부와 돌려준 시각이 표와 같음
    """
    pool = CurlMultiplexPool()
    route = SegmentRoute(pool)
    pool.unanswered = silent
    try:
        result = route.settle_failure(exc, now, 0.0, LIMITS)
        reason = route.switch_reason()
    finally:
        route.close()

    assert result == pytest.approx(counted_from)
    assert (reason is not None) is switched


def test_the_clock_is_moved_only_once_and_never_after_an_http1_answer() -> None:
    """판정을 셀 시각은 한 번만 늦추고, HTTP/1.1로 판정된 뒤에는 늦추지 않아야 한다.

    마지막 수신 0초 · 멎음 취소 30초와 40초, 판정이 h1인 풀의 멎음 취소 30초
    -> 10.0 · 0.0, 0.0
    """
    results = []
    for verdict in (None, VERDICT_H1):
        pool = CurlMultiplexPool()
        route = SegmentRoute(pool)
        pool.unanswered = True
        pool._verdict = verdict
        results.append([route.settle_failure(STALLED, now, 0.0, LIMITS) for now in (30.0, 40.0)])
        route.close()

    assert results == [[10.0, 0.0], [0.0, 0.0]]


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
