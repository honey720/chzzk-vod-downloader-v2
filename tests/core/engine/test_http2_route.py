"""엔진에 연결한 HTTP/2 전송 — 켜고 끄기 · 이어받기 · HTTP/1.1 전환 · 요약 줄 (#867).

``FileDownloader``를 루프백 HTTPS 서버(``tests/support/h2_server.py``)에 붙여 ``run()``으로 받는다. 연결
멎음 판정(``STALL_SECONDS``)은 테스트마다 줄인다. 준비 단계의 HEAD는 스레드별 전송으로 가므로 서버가
본 첫 연결은 늘 HTTP/1.1이다.
"""

import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pycurl
import pytest
import requests

import core.engine.base as base_module
import core.engine.http2_route as route_module
import core.engine.multiplex_response as response_module
from core.engine.base import NetworkLostError
from core.engine.http2_route import (
    HTTP2_ENV,
    MAX_ANSWERED_STALLS,
    SegmentRoute,
    segment_route,
)
from core.engine.multiplex import (
    STALL_SECONDS,
    VERDICT_H1,
    VERDICT_H2,
    CurlMultiplexPool,
    MultiplexResponse,
)
from core.engine.transport import (
    CANCEL_STALL,
    CANCEL_STOP,
    TRANSPORT_ENV,
    CurlResponse,
    CurlTransport,
    TransferCancelled,
    TransferWatch,
    TransportResponse,
    get_thread_session,
    watching,
)
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from tests.core.engine.test_stall_cancel import FINISH_TIMEOUT, Rig
from tests.support.h2_server import BLOCK_HELLO, H2TestServer, pattern_bytes
from tests.support.scripted_server import isolate_loopback
from tests.support.tls_segment_server import make_certificate

pytest.importorskip("h2")

SIZE = 4 << 20  # 해상도 144 → 파트 1MB → 4파트
PARTS = 4  # SIZE를 나눈 파트 수
CONTENT = pattern_bytes(0, SIZE - 1)
STALL = 0.5  # 줄인 연결 멎음 판정(초)
LATE_ANSWER = STALL + 0.2  # 줄인 멎음 판정보다 늦은 첫 답(초)
POOL_STALL = 1.0  # 풀을 바로 만드는 테스트의 줄인 연결 멎음 판정(초)
POOL_LATE_ANSWER = POOL_STALL + 0.3  # 그 판정보다 늦은 첫 답(초)
STALL_AFTER = 600 * 1024  # 연결이 멎기 전에 보내는 본문(바이트) — 네 파트 모두 받다 만다
LOST = 1.3  # 줄인 회선 끊김 판정(초) — 멎음 세 번(1.5초)보다 짧다
IO_THREAD = "cvdv2-http2-io"  # 풀의 I/O 스레드 이름


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """루프백 서버용 자기 서명 인증서 · 키."""
    return make_certificate(tmp_path_factory.mktemp("routecert"))


@pytest.fixture(autouse=True)
def _http2_on(monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]) -> None:
    """HTTP/2를 켜고 루프백 서버 인증서를 믿게 한다. 연결 멎음 판정은 STALL초로 줄인다."""
    isolate_loopback(monkeypatch)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(certificate[0]))
    monkeypatch.setenv(HTTP2_ENV, "1")
    monkeypatch.setattr(route_module, "STALL_SECONDS", STALL)


def _serve(certificate: tuple[Path, Path], **options: object) -> H2TestServer:
    return H2TestServer(*certificate, **{"size": SIZE, **options})  # type: ignore[arg-type]


class RouteRig(Rig):
    """``Rig``에 다운로드 로그의 정보 줄(``info``)을 모으는 자리를 더한 것."""

    def __init__(self, tmp_path: Path, server: H2TestServer) -> None:
        super().__init__(tmp_path, server, CONTENT)  # type: ignore[arg-type]
        self.infos: list[str] = []
        self.logger.info = self.infos.append  # type: ignore[attr-defined]

    def summaries(self) -> list[str]:
        """다운로드 로그의 HTTP/2 요약 줄."""
        return [line for line in self.infos if line.startswith("HTTP/2 - ")]


def _download(tmp_path: Path, server: H2TestServer) -> RouteRig:
    """받기를 끝까지 돌리고 산출물이 원본과 같은지 본다."""
    rig = RouteRig(tmp_path, server)
    rig.start()
    rig.finish()
    assert rig.failures == []
    assert rig.output.read_bytes() == CONTENT[: server.size]
    return rig


def _judge_only_after_an_answer(
    monkeypatch: pytest.MonkeyPatch, *, lost_at_third_stall: bool = False
) -> None:
    """풀과 엔진이 답을 받은 HTTP/2 연결에서만 멎음을 판정하게 한다. 판정 시간은 바꾸지 않는다.

    첫 답을 기다린 시간을 세면 답이 늦은 연결이 멎은 연결로 판정돼 HTTP/1.1로 넘어간다 (#893).

    Args:
        lost_at_third_stall: 참이면 세 번째 연결이 답한 뒤에 엔진의 회선 끊김 판정을 LOST초로 줄인다.
            첫 답이 늦어도 두 번째 멎음까지는 판정에 걸리지 않고, 세 번째 멎음 때는 이미 지나 있다
    """
    judge = CurlMultiplexPool._watch_stall
    cancel = TransferWatch.cancel_if_stalled
    current: list[CurlMultiplexPool] = []  # 지금 다운로드의 풀 하나

    def judge_answered(pool: CurlMultiplexPool) -> None:
        current[:] = [pool]
        if not pool._answered:
            return
        if lost_at_third_stall and pool.answered_stalls == MAX_ANSWERED_STALLS - 1:
            monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", LOST)
        judge(pool)

    def cancel_answered(watch: TransferWatch, limit: float) -> bool:
        if not any(p._answered and time.monotonic() - p._heard >= limit for p in current):
            return False
        return cancel(watch, limit)

    monkeypatch.setattr(CurlMultiplexPool, "_watch_stall", judge_answered)
    monkeypatch.setattr(TransferWatch, "cancel_if_stalled", cancel_answered)


def _io_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == IO_THREAD]


# ================================================================ 켜고 끄기


@pytest.mark.parametrize(
    ("http2", "transport"), [(None, None), ("", None), ("0", None), ("1", "requests")]
)
def test_no_pool_is_made_unless_switched_on(
    monkeypatch: pytest.MonkeyPatch, http2: str | None, transport: str | None
) -> None:
    """켜지 않았거나 requests 전송을 골랐으면 풀을 만들지 않고 요약 줄도 남기지 않아야 한다.

    CVDV2_HTTP2 없음 · "" · "0", "1"과 CVDV2_HTTP_TRANSPORT=requests
    -> segment_route가 None을 넘김, CurlMultiplexPool 생성 0번, 로그 0줄
    """
    for name, value in ((HTTP2_ENV, http2), (TRANSPORT_ENV, transport)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    made: list[object] = []
    monkeypatch.setattr(route_module, "CurlMultiplexPool", lambda **options: made.append(options))
    logged: list[tuple[str, str]] = []
    model = DownloadData("", "", "", 144, "video").model

    with segment_route(model, lambda name, text: logged.append((name, text))) as route:
        assert route is None

    assert made == []
    assert logged == []


def test_a_download_switched_off_uses_only_thread_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """켜지 않으면 HTTP/2를 하는 서버에서도 HTTP/1.1 연결로만 받아야 한다.

    CVDV2_HTTP2 없음, ALPN h2 · http/1.1 서버
    -> 서버가 본 연결이 모두 http/1.1, 요약 줄 0
    """
    monkeypatch.delenv(HTTP2_ENV)
    with _serve(certificate) as server:
        rig = _download(tmp_path, server)
        connections = set(server.log.connections)

    assert connections == {"http/1.1"}
    assert rig.summaries() == []


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_a_download_switched_on_receives_every_part_on_one_http2_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """켜면 준비 요청은 HTTP/1.1, 파트는 모두 HTTP/2 연결 하나로 받고 끝에 풀을 닫아야 한다.

    CVDV2_HTTP2=1, 4파트, 멎음 판정은 제품 값, HTTP/2 서버의 첫 답이 0초 · 0.7초 뒤 (#887)
    -> 서버가 본 연결 ["http/1.1", "h2"], 요약 줄 1개(h2 · 연결 바꿈 0 · 전환 no), I/O 스레드 0개
    """
    # 멎음을 재지 않는다 — 줄인 판정을 쓰면 첫 답이 늦은 실행이 HTTP/1.1로 넘어간다
    monkeypatch.setattr(route_module, "STALL_SECONDS", STALL_SECONDS)
    with _serve(certificate, h2_delay=first_answer) as server:
        rig = _download(tmp_path, server)
        connections = list(server.log.connections)

    assert connections == ["http/1.1", "h2"]
    (summary,) = rig.summaries()
    assert summary.startswith("HTTP/2 - Protocol: h2 - Reconnects: 0 - Longest stall: ")
    assert summary.endswith(" - Switched to HTTP/1.1: no")
    assert "127.0.0.1" not in summary
    assert _io_threads() == []


def test_the_route_is_seen_only_inside_the_block_that_watches_it() -> None:
    """전송을 걸고 지켜보는 블록 안에서만 get_thread_session()이 그 전송을 돌려줘야 한다.

    watching(route) 안 · 나간 뒤 · 다시 건 안쪽 watching() · 안쪽을 나간 뒤
    -> route · CurlTransport · CurlTransport · route
    """
    with segment_route(DownloadData("", "", "", 144, "video").model, lambda *_: None) as route:
        with watching(route):
            assert get_thread_session() is route
        assert isinstance(get_thread_session(), CurlTransport)
        with watching(route):
            with watching():
                assert isinstance(get_thread_session(), CurlTransport)
            assert get_thread_session() is route


# ================================================================ HTTP/1.1로 넘기기


def test_a_server_without_http2_is_received_over_thread_connections(
    tmp_path: Path, certificate: tuple[Path, Path]
) -> None:
    """서버가 HTTP/1.1만 하면 스레드별 연결로 끝까지 받고 까닭을 요약 줄에 남겨야 한다.

    CVDV2_HTTP2=1, ALPN http/1.1만 내는 서버
    -> 산출물 = 원본, 요약 줄의 프로토콜 h1 · 까닭 "server answered HTTP/1.1"
    """
    with _serve(certificate, h2=False) as server:
        rig = _download(tmp_path, server)

    (summary,) = rig.summaries()
    assert "Protocol: h1 " in summary
    assert summary.endswith("Switched to HTTP/1.1: server answered HTTP/1.1")


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_one_stalled_connection_is_replaced_and_the_download_stays_on_http2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """연결이 한 번 멎으면 새 HTTP/2 연결로 바꿔 받은 곳부터 이어받아야 한다.

    첫 HTTP/2 연결이 600KB 뒤 멎음, STALL_SECONDS=0.5, HTTP/2 서버의 첫 답이 0초 · 0.7초 뒤
    -> 서버가 본 연결 ["http/1.1", "h2", "h2"], 연결 바꿈 1 · 전환 no, 버린 바이트 0, 실패 수 0,
       가장 긴 멎음 0.5초 이상
    """
    _judge_only_after_an_answer(monkeypatch)
    with _serve(
        certificate, stall_after=STALL_AFTER, mute_stalled=True, h2_delay=first_answer
    ) as server:
        rig = _download(tmp_path, server)
        connections = list(server.log.connections)

    assert connections == ["http/1.1", "h2", "h2"]
    (summary,) = rig.summaries()
    assert "Reconnects: 1 " in summary
    assert summary.endswith("Switched to HTTP/1.1: no")
    assert float(summary.split("Longest stall: ")[1].split("s")[0]) >= STALL
    assert rig.data.discarded_bytes == 0
    assert rig.data.failed_threads == 0
    assert rig.stall_warnings()


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_three_stalled_connections_move_the_rest_to_http1_and_the_next_download_starts_on_http2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """받던 연결이 세 번 멎으면 남은 요청을 HTTP/1.1로 받고, 다음 다운로드는 HTTP/2로 시작해야 한다.

    모든 HTTP/2 연결이 600KB 뒤 멎음, STALL_SECONDS=0.5, HTTP/2 서버의 첫 답이 0초 · 0.7초 뒤
    -> HTTP/2 연결 3개 뒤로는 http/1.1만, 산출물 = 원본, 실패 0, 버린 바이트 0, 까닭 "connection
       stalled 3 times". 같은 서버의 다음 다운로드가 HTTP/2 연결을 다시 맺음
    """
    _judge_only_after_an_answer(monkeypatch)
    with _serve(
        certificate,
        stall_after=STALL_AFTER,
        mute_stalled=True,
        stall_connections=99,
        h2_delay=first_answer,
    ) as server:
        rig = _download(tmp_path, server)
        first = list(server.log.connections)
        again = _download(tmp_path, server)
        second = server.log.connections[len(first) :]

    assert first[:4] == ["http/1.1", "h2", "h2", "h2"]
    assert len(first) > 4
    assert set(first[4:]) == {"http/1.1"}
    assert rig.summaries()[0].endswith("Switched to HTTP/1.1: connection stalled 3 times")
    assert rig.data.discarded_bytes == 0
    assert rig.data.failed_threads == 0
    assert second[:2] == ["http/1.1", "h2"]
    assert len(again.summaries()) == 1


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_connections_that_stall_after_the_headers_still_get_an_http1_try(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """응답 머리만 주고 세 번 멎으면 회선 끊김으로 끝내지 않고 HTTP/1.1로 받아야 한다.

    4파트, 모든 HTTP/2 연결이 머리만 보내고 멎음, STALL_SECONDS · _STALL_CANCEL_SECONDS=0.5,
    _STALLED_LOST_SECONDS는 세 번째 연결이 답한 뒤 1.3(세 번째 멎음보다 먼저 지난다),
    HTTP/2 서버의 첫 답이 0초 · 0.7초 뒤
    -> 산출물 = 원본, 실패 0, HTTP/2 연결 3개, 까닭 "connection stalled 3 times"
    """
    _judge_only_after_an_answer(monkeypatch, lost_at_third_stall=True)
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", STALL)
    with _serve(certificate, stall_after=0, stall_connections=99, h2_delay=first_answer) as server:
        rig = _download(tmp_path, server)
        connections = list(server.log.connections)

    assert connections.count("h2") == 3
    assert rig.summaries()[0].endswith("Switched to HTTP/1.1: connection stalled 3 times")


def _break_when_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """받던 연결이 0.1초 조용하면 I/O 스레드가 예외로 끝나게 한다."""

    def broken(pool: CurlMultiplexPool) -> None:
        if pool._answered and pool._active and time.monotonic() - pool._heard > 0.1:
            raise RuntimeError("injected")

    monkeypatch.setattr(CurlMultiplexPool, "_watch_stall", broken)


def test_a_pool_that_breaks_mid_download_hands_its_parts_to_http1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """받는 중에 풀이 예외로 끝나면 받다 만 파트를 HTTP/1.1로 이어받아 완료해야 한다.

    HTTP/2 연결이 600KB 뒤 멎고 0.1초 뒤 I/O 스레드가 RuntimeError
    -> 산출물 = 원본, 실패 0, 버린 바이트 0, "lost the HTTP/2 pool" 경고, 까닭 "pool failed",
       HTTP/2 연결 1개
    """
    _break_when_quiet(monkeypatch)
    with _serve(certificate, stall_after=STALL_AFTER, mute_stalled=True) as server:
        rig = _download(tmp_path, server)
        connections = list(server.log.connections)

    assert connections.count("h2") == 1
    assert any("lost the HTTP/2 pool" in line for line in rig.logger.warnings)
    assert rig.summaries()[0].endswith("Switched to HTTP/1.1: pool failed")
    assert rig.data.discarded_bytes == 0
    assert _io_threads() == []


def test_a_request_sent_as_the_pool_breaks_is_answered_over_http1(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """응답 머리를 받기 전에 풀이 예외로 끝나면 그 요청이 곧바로 HTTP/1.1로 다시 가야 한다.

    명령을 꺼내는 자리에서 I/O 스레드가 RuntimeError
    -> 200, 응답이 CurlResponse(풀 응답 아님), 까닭 "pool failed"
    """

    def broken(pool: CurlMultiplexPool) -> None:
        if not pool._commands.empty():
            raise RuntimeError("injected")

    monkeypatch.setattr(CurlMultiplexPool, "_apply_commands", broken)
    with _serve(certificate) as server:
        route = SegmentRoute(CurlMultiplexPool())
        response = route.get(server.url(), timeout=5)
        route.close()

    assert response.status_code == 200
    assert type(response) is CurlResponse
    assert response.content == CONTENT
    assert route.switch_reason() == "pool failed"


def test_a_pool_that_cannot_start_leaves_the_download_on_thread_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """풀을 만들지 못하면 다운로드가 실패하지 않고 스레드별 연결로 받아야 한다.

    CurlMultiplexPool 생성이 RuntimeError
    -> 산출물 = 원본, 서버가 본 연결이 모두 http/1.1
    """

    def refuse(**_options: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(route_module, "CurlMultiplexPool", refuse)
    with _serve(certificate) as server:
        _download(tmp_path, server)
        connections = set(server.log.connections)

    assert connections == {"http/1.1"}


def test_a_dead_link_ends_as_network_lost_after_an_http1_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """회선이 끊겨 HTTP/2도 HTTP/1.1도 답하지 않으면 회선 끊김으로 끝나야 한다 (#869).

    HEAD 뒤의 연결은 TCP만 맺고 답하지 않음, STALL_SECONDS=0.3, _STALLED_LOST_SECONDS=2.0
    -> 실패 1개 NetworkLostError, 연결 바꿈 1번, 까닭 "no answer over HTTP/2", 연결 3개 이상
       (HEAD · HTTP/2 · HTTP/1.1)
    """
    monkeypatch.setattr(route_module, "STALL_SECONDS", 0.3)
    monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", 2.0)
    with _serve(certificate, dead_after=1) as server:
        rig = RouteRig(tmp_path, server)
        rig.start()
        assert rig.thread is not None
        rig.thread.join(FINISH_TIMEOUT)
        accepted = server.accepted

    assert [type(failure) for failure in rig.failures] == [NetworkLostError]
    (summary,) = rig.summaries()
    assert "Reconnects: 1 " in summary
    assert summary.endswith("Switched to HTTP/1.1: no answer over HTTP/2")
    assert accepted >= 3


# ================================================================ 다시 판정 · 멎음 시계


def _get_until_cut(get: Callable[..., object], url: str) -> requests.RequestException | None:
    """본문을 끝까지 읽는다 — 끊기면 그 예외를, 다 받으면 None을 돌려준다."""
    try:
        response = get(url, stream=True, timeout=10)
        for _chunk in response.iter_content(8192):  # type: ignore[attr-defined]
            pass
    except requests.RequestException as exc:
        return exc
    return None


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_a_replacement_connection_that_speaks_http1_changes_the_verdict(
    certificate: tuple[Path, Path], first_answer: float
) -> None:
    """바꾼 연결이 HTTP/1.1로 협상되면 판정이 h1로 바뀌고 그 뒤 요청은 스레드별 전송으로 가야 한다.

    첫 연결은 HTTP/2로 첫 답이 0초 · 0.7초 뒤, 200 응답을 받은 뒤부터 stall_seconds=0.5,
    본문 600KB 뒤 멎음. 그 뒤 연결은 http/1.1만 (#895)
    -> 멎은 연결은 답을 받은 첫 연결 하나, 첫 GET은 TransferCancelled(stall)이고 판정이 없어짐,
       둘째 GET은 풀 응답 200, 셋째 GET은 CurlResponse
    """
    pool = CurlMultiplexPool()
    try:
        with _serve(
            certificate,
            stall_after=STALL_AFTER,
            mute_stalled=True,
            h2_connections=1,
            h2_delay=first_answer,
        ) as server:
            pool.get(server.url("/status/200"), timeout=10)
            pool.stall_seconds = STALL  # 첫 답을 기다린 시간은 멎음으로 세지 않는다
            cut = _get_until_cut(pool.get, server.url())
            after_cut = pool.verdict
            second = pool.get(server.url(), timeout=10)
            third = pool.get(server.url(), timeout=10)
    finally:
        pool.close()

    assert server.stalled == [1]  # 서버가 본문을 보내다 멎었다
    assert pool.answered_stalls == 1  # 풀이 끊은 연결은 답을 받은 연결이다
    assert isinstance(cut, TransferCancelled)
    assert cut.reason == CANCEL_STALL
    assert after_cut is None
    assert isinstance(second, MultiplexResponse)
    assert type(third) is CurlResponse
    assert second.content == third.content == CONTENT


def test_an_http1_answer_ends_the_http2_verdict_for_good() -> None:
    """HTTP/2로 판정한 뒤 HTTP/1.1 응답이 오면 h1로 바뀌고 다시 h2로 돌아가지 않아야 한다.

    응답 버전 HTTP/2 -> HTTP/1.1 -> HTTP/2(libcurl이 끊긴 연결을 스스로 다시 맺은 경우)
    -> 판정 h2 · h1 · h1
    """
    pool = CurlMultiplexPool()
    seen: list[str | None] = []
    try:
        for version in (
            pycurl.CURL_HTTP_VERSION_2_0,
            pycurl.CURL_HTTP_VERSION_1_1,
            pycurl.CURL_HTTP_VERSION_2_0,
        ):
            pool._judge(version)
            seen.append(pool.verdict)
    finally:
        pool.close()

    assert seen == [VERDICT_H2, VERDICT_H1, VERDICT_H1]


@pytest.mark.parametrize("first_answer", [0.0, POOL_LATE_ANSWER])
def test_new_requests_on_a_stalled_connection_do_not_restart_the_stall_clock(
    certificate: tuple[Path, Path], first_answer: float
) -> None:
    """멎은 연결에 새 요청이 계속 붙어도 멎음 판정 시간에 연결을 바꿔야 한다.

    첫 답이 0초 · 1.3초 뒤, 200 응답을 받은 뒤부터 stall_seconds=1.0, 연결이 본문 600KB 뒤 멎음,
    그 뒤 0.3초마다 새 GET (#895)
    -> 멎은 연결은 답을 받은 첫 연결 하나, 멎은 뒤 2초 안에 연결 바꿈 1번
    """
    pool = CurlMultiplexPool()
    threads: list[threading.Thread] = []
    try:
        with _serve(
            certificate, stall_after=STALL_AFTER, mute_stalled=True, h2_delay=first_answer
        ) as server:
            pool.get(server.url("/status/200"), timeout=10)
            pool.stall_seconds = POOL_STALL  # 첫 답을 기다린 시간은 멎음으로 세지 않는다
            deadline = time.monotonic() + 3.0
            while pool.replacements == 0 and time.monotonic() < deadline:
                thread = threading.Thread(
                    target=_get_until_cut, args=(pool.get, server.url()), daemon=True
                )
                thread.start()
                threads.append(thread)
                time.sleep(0.3)
            replaced = pool.replacements
            answered_stalls = pool.answered_stalls
            stalled = list(server.stalled)
            pool.close()
            for thread in threads:
                thread.join(FINISH_TIMEOUT)
    finally:
        pool.close()

    assert stalled == [1]  # 서버가 본문을 보내다 멎었다
    assert answered_stalls == 1  # 풀이 바꾼 연결은 답을 받은 연결이다
    assert replaced == 1


@pytest.mark.parametrize("first_answer", [0.0, POOL_LATE_ANSWER])
def test_a_connection_that_never_answers_is_not_counted_as_an_answered_stall(
    certificate: tuple[Path, Path], first_answer: float
) -> None:
    """한 바이트도 받지 못한 연결이 멎으면 연결만 바꾸고 answered_stalls는 늘지 않아야 한다.

    첫 연결은 첫 답이 0초 · 1.3초 뒤, 200 응답을 받은 뒤부터 stall_seconds=1.0, /silent로 멎음.
    둘째 연결은 ClientHello만 받고 아무것도 보내지 않음 (#900)
    -> 첫 멎음 뒤 (연결 바꿈, answered_stalls) = (1, 1), 둘째 멎음 뒤 (2, 1)
    """
    pool = CurlMultiplexPool()
    try:
        with _serve(certificate, h2_block=BLOCK_HELLO, h2_open=1, h2_delay=first_answer) as server:
            pool.get(server.url("/status/200"), timeout=10)
            pool.stall_seconds = POOL_STALL  # 첫 답을 기다린 시간은 멎음으로 세지 않는다
            answered_cut = _get_until_cut(pool.get, server.url("/silent"))
            after_answered = pool.replacements, pool.answered_stalls
            unanswered_before = len(server.blocked)
            unanswered_cut = _get_until_cut(pool.get, server.url())
            after_unanswered = pool.replacements, pool.answered_stalls
            unanswered = len(server.blocked)
            connections = list(server.log.connections)
    finally:
        pool.close()

    assert unanswered_before == 0
    assert unanswered == 1  # 둘째 요청의 연결은 서버에 닿았지만 답을 받지 못했다
    assert connections == ["h2"]  # TLS를 맺은 연결은 답한 첫 연결뿐이다
    for cut in (answered_cut, unanswered_cut):
        assert isinstance(cut, TransferCancelled)
        assert cut.reason == CANCEL_STALL
    assert after_answered == (1, 1)
    assert after_unanswered == (2, 1)


# ================================================================ 엔진이 풀보다 먼저 취소한 멎음


class _StalledGet:
    """감시를 건 스레드에서 GET 하나를 읽는다 — 엔진의 관측 루프 대신 테스트가 멎음 취소를 건다."""

    def __init__(self, pool: CurlMultiplexPool, url: str) -> None:
        self._pool = pool
        self._url = url
        self._watching = threading.Event()
        self._watch: TransferWatch | None = None
        self.cut: requests.RequestException | None = None
        self.stalls_when_cut = -1  # 취소가 작업자에게 올라온 순간 풀이 센 멎음 수
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        with watching() as self._watch:
            self._watching.set()
            self.cut = _get_until_cut(self._pool.get, self._url)
            self.stalls_when_cut = self._pool.answered_stalls

    def cancel_when_stalled(self, limit: float, *, join: bool = True) -> None:
        """멎은 시간이 limit초가 되면 엔진처럼 취소한다. join이면 작업자가 돌아오기를 기다린다."""
        assert self._watching.wait(FINISH_TIMEOUT)
        assert self._watch is not None
        deadline = time.monotonic() + FINISH_TIMEOUT
        while not self._watch.cancel_if_stalled(limit):
            assert time.monotonic() < deadline, "요청이 멎지 않음"
            time.sleep(0.005)
        if not join:
            return
        self.join()
        assert isinstance(self.cut, TransferCancelled)
        assert self.cut.reason == CANCEL_STALL

    def join(self) -> None:
        self._thread.join(FINISH_TIMEOUT)
        assert not self._thread.is_alive()


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_stalls_the_engine_cancels_first_still_move_the_rest_to_http1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """멎을 때마다 엔진이 풀보다 먼저 취소해도 세 번째 멎음 뒤 HTTP/1.1로 받아야 한다.

    1파트, 모든 HTTP/2 연결이 머리만 보내고 멎음, STALL_SECONDS · _STALL_CANCEL_SECONDS=0.5,
    풀의 판정만 0.5초 늦춤, _STALLED_LOST_SECONDS는 세 번째 연결이 답한 뒤 1.3(세 번째 취소보다 먼저
    지난다), HTTP/2 서버의 첫 답이 0초 · 0.7초 뒤
    -> 산출물 = 원본, 실패 0, HTTP/2 연결 3개, 까닭 "connection stalled 3 times"
    """
    judge = CurlMultiplexPool._watch_stall

    def late(pool: CurlMultiplexPool) -> None:
        if pool._active and time.monotonic() - pool._heard < STALL + 0.5:
            return
        judge(pool)

    monkeypatch.setattr(CurlMultiplexPool, "_watch_stall", late)
    _judge_only_after_an_answer(monkeypatch, lost_at_third_stall=True)
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", STALL)
    with _serve(
        certificate, size=1 << 20, stall_after=0, stall_connections=99, h2_delay=first_answer
    ) as server:
        rig = _download(tmp_path, server)
        connections = list(server.log.connections)

    assert connections.count("h2") == 3
    assert rig.summaries()[0].endswith("Switched to HTTP/1.1: connection stalled 3 times")


def test_a_stall_the_engine_cancels_is_counted_before_the_worker_returns(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """엔진이 마지막 스트림을 멎음으로 취소하면 작업자가 돌아오기 전에 풀이 한 번 세야 한다.

    답한 적 있는 연결, stall_seconds=5, /silent를 0.3초 멎음에 취소, 명령 처리를 0.05초 늦춤
    -> 작업자에게 취소가 올라온 순간 멎음 1 · 연결 바꿈 1, 0.3초 뒤에도 그대로
    """
    apply = CurlMultiplexPool._apply_commands

    def slow(pool: CurlMultiplexPool) -> None:
        if not pool._commands.empty():
            time.sleep(0.05)
        apply(pool)

    monkeypatch.setattr(CurlMultiplexPool, "_apply_commands", slow)
    pool = CurlMultiplexPool(stall_seconds=5.0)
    try:
        with _serve(certificate) as server:
            pool.get(server.url("/status/200"), timeout=10)
            stalled = _StalledGet(pool, server.url("/silent"))
            stalled.cancel_when_stalled(0.3)
            time.sleep(0.3)
            counted = pool.answered_stalls, pool.replacements
    finally:
        pool.close()

    assert stalled.stalls_when_cut == 1
    assert counted == (1, 1)


def test_a_stall_is_counted_even_when_the_worker_stops_waiting_for_the_count(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """작업자가 기다리는 한도보다 I/O 스레드가 늦게 처리해도 멎음을 한 번 세야 한다.

    기다리는 한도 0초, 명령 처리를 0.2초 늦춤, stall_seconds=5, /silent를 0.3초 멎음에 취소
    -> 작업자가 돌아온 순간 멎음 0, 0.6초 뒤 1
    """
    apply = CurlMultiplexPool._apply_commands

    def slow(pool: CurlMultiplexPool) -> None:
        if not pool._commands.empty():
            time.sleep(0.2)
        apply(pool)

    monkeypatch.setattr(CurlMultiplexPool, "_apply_commands", slow)
    pool = CurlMultiplexPool(stall_seconds=5.0)
    try:
        with _serve(certificate) as server:
            pool.get(server.url("/status/200"), timeout=10)
            monkeypatch.setattr(response_module, "_JOIN_SECONDS", 0.0)
            stalled = _StalledGet(pool, server.url("/silent"))
            stalled.cancel_when_stalled(0.3)
            time.sleep(0.6)
            counted = pool.answered_stalls
    finally:
        pool.close()

    assert stalled.stalls_when_cut == 0
    assert counted == 1


class _LateIoAtThirdStall:
    """세 번째 연결이 멎음 시간을 넘기기 직전에 풀의 I/O 스레드를 멈춰 엔진이 먼저 취소하게 한다.

    취소된 작업자 넷이 모두 떼기 명령을 넣을 때까지 멈춘다. 그 뒤 스트림을 하나 뗄 때마다 잠깐 쉬어,
    먼저 깨어난 작업자가 I/O 스레드의 다음 처리보다 먼저 판정하게 한다 (#904).
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.queued = 0  # I/O 스레드가 돌아왔을 때 기다리던 떼기 명령 수 — 0이면 멈춘 적이 없다
        self.counted = -1  # 그 순간 풀이 센 멎음 수
        apply = CurlMultiplexPool._apply_commands
        detach = MultiplexResponse._detach

        def late_apply(pool: CurlMultiplexPool) -> None:
            if (
                not self.queued
                and pool.answered_stalls == MAX_ANSWERED_STALLS - 1
                and pool._answered
                and len(pool._active) == PARTS
                and time.monotonic() - pool._heard >= STALL - 0.1
            ):
                deadline = time.monotonic() + FINISH_TIMEOUT
                while pool._commands.qsize() < PARTS and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.queued, self.counted = pool._commands.qsize(), pool.answered_stalls
            apply(pool)

        def slow_detach(response: MultiplexResponse) -> None:
            detach(response)
            if self.queued:
                time.sleep(0.05)

        monkeypatch.setattr(CurlMultiplexPool, "_apply_commands", late_apply)
        monkeypatch.setattr(MultiplexResponse, "_detach", slow_detach)


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_a_third_stall_the_engine_cancels_on_every_part_moves_the_rest_to_http1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """세 번째 멎음 때 I/O 스레드가 늦어 엔진이 네 파트를 먼저 취소해도 HTTP/1.1로 받아야 한다.

    4파트, 모든 HTTP/2 연결이 머리만 보내고 멎음, STALL_SECONDS · _STALL_CANCEL_SECONDS=0.5,
    _STALLED_LOST_SECONDS는 세 번째 연결이 답한 뒤 1.3, HTTP/2 서버의 첫 답이 0초 · 0.7초 뒤 (#904)
    -> I/O 스레드가 돌아왔을 때 떼기 명령 4개 · 센 멎음 2, 산출물 = 원본, 실패 0, HTTP/2 연결 3개,
       연결 바꿈 3, 까닭 "connection stalled 3 times"
    """
    _judge_only_after_an_answer(monkeypatch, lost_at_third_stall=True)
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", STALL)
    late = _LateIoAtThirdStall(monkeypatch)
    with _serve(certificate, stall_after=0, stall_connections=99, h2_delay=first_answer) as server:
        rig = RouteRig(tmp_path, server)
        rig.start()
        assert rig.thread is not None
        rig.thread.join(FINISH_TIMEOUT)
        connections = list(server.log.connections)

    assert (late.queued, late.counted) == (PARTS, MAX_ANSWERED_STALLS - 1)  # 늦은 상황이 생겼다
    assert rig.failures == []
    assert rig.output.read_bytes() == CONTENT
    assert connections.count("h2") == 3
    (summary,) = rig.summaries()
    assert "Reconnects: 3 " in summary
    assert summary.endswith("Switched to HTTP/1.1: connection stalled 3 times")


class _HeldIo:
    """풀의 I/O 스레드가 명령을 처리하기 직전에 세워 두고, 놓을 때까지 연결 멎음도 판정하지 않게 한다.

    스트림을 하나 뗄 때마다 잠깐 쉬어, 깨어난 작업자가 I/O 스레드의 다음 처리보다 먼저 멎음 수를 읽는다.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._free = threading.Event()
        self._free.set()
        apply = CurlMultiplexPool._apply_commands

        def held_apply(pool: CurlMultiplexPool) -> None:
            self._free.wait(FINISH_TIMEOUT)
            apply(pool)

        detach = MultiplexResponse._detach

        def slow_detach(response: MultiplexResponse) -> None:
            detach(response)
            time.sleep(0.05)

        monkeypatch.setattr(CurlMultiplexPool, "_apply_commands", held_apply)
        monkeypatch.setattr(MultiplexResponse, "_detach", slow_detach)

    def hold(self) -> None:
        self._free.clear()

    def release(self) -> None:
        self._free.set()


def _wait_until(ready: Callable[[], bool]) -> None:
    deadline = time.monotonic() + FINISH_TIMEOUT
    while not ready():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_a_stall_is_counted_once_before_any_of_its_cancelled_workers_returns(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """멎음 시간을 넘긴 연결의 두 스트림을 엔진이 취소하면 첫 작업자가 깨기 전에 한 번만 세야 한다.

    답한 적 있는 연결, stall_seconds=1.0, /silent 둘이 붙은 뒤 I/O 스레드를 세우고 1.0초 멎음에
    둘 다 취소, 떼기 명령 2개가 쌓인 뒤 I/O 스레드를 놓음 (#904)
    -> 두 작업자에게 취소가 올라온 순간 멎음 1, 0.3초 뒤에도 멎음 1 · 연결 바꿈 1
    """
    io = _HeldIo(monkeypatch)
    pool = CurlMultiplexPool(stall_seconds=1.0)
    try:
        with _serve(certificate) as server:
            pool.get(server.url("/status/200"), timeout=10)
            stalled = [_StalledGet(pool, server.url("/silent")) for _ in range(2)]
            _wait_until(lambda: len(pool._active) == 2)
            io.hold()
            for get in stalled:
                get.cancel_when_stalled(1.0, join=False)
            _wait_until(lambda: pool._commands.qsize() == 2)
            _wait_until(lambda: time.monotonic() - pool._heard >= pool.stall_seconds)
            before = pool.answered_stalls
            io.release()
            for get in stalled:
                get.join()
            time.sleep(0.3)
            counted = pool.answered_stalls, pool.replacements
    finally:
        io.release()
        pool.close()

    assert before == 0
    assert [get.stalls_when_cut for get in stalled] == [1, 1]
    assert counted == (1, 1)


def test_a_replaced_connection_does_not_inherit_the_carried_quiet_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """이어 세던 조용한 시간이 남은 채 연결을 바꾸면 새 연결의 멎음 시계는 0부터 시작해야 한다.

    받을 스트림이 없는 풀, 이어 세던 시간 1.5초, I/O 스레드가 연결을 바꾼 뒤 0.2초 쉼 (#904)
    -> 연결 바꿈 1, 새 연결이 조용했던 시간 1.0초 미만
    """
    apply = CurlMultiplexPool._apply_commands
    replaced = threading.Event()

    def replace_once(pool: CurlMultiplexPool) -> None:
        if not replaced.is_set():
            pool._carried = 1.5
            pool._replace(1.5)
            replaced.set()
        apply(pool)

    monkeypatch.setattr(CurlMultiplexPool, "_apply_commands", replace_once)
    pool = CurlMultiplexPool(stall_seconds=2.0)
    try:
        assert replaced.wait(FINISH_TIMEOUT)
        time.sleep(0.2)
        quiet = time.monotonic() - pool._heard
        replacements = pool.replacements
    finally:
        pool.close()

    assert replacements == 1
    assert quiet < 1.0


def test_a_stalled_stream_is_not_counted_while_its_connection_is_within_the_stall_time(
    certificate: tuple[Path, Path],
) -> None:
    """연결이 멎음 시간을 넘기지 않았고 다른 스트림이 남았으면 취소된 스트림을 세지 않아야 한다.

    답한 적 있는 연결, stall_seconds=5, /silent 둘 가운데 하나를 0.3초 멎음에 취소 (#904)
    -> 취소 뒤 멎음 0 · 연결 바꿈 0, 남은 스트림은 그대로 붙어 있음
    """
    pool = CurlMultiplexPool(stall_seconds=5.0)
    try:
        with _serve(certificate) as server:
            pool.get(server.url("/status/200"), timeout=10)
            first, second = (_StalledGet(pool, server.url("/silent")) for _ in range(2))
            _wait_until(lambda: len(pool._active) == 2)
            first.cancel_when_stalled(0.3)
            counted = pool.answered_stalls, pool.replacements
            attached = len(pool._active)
            pool.close()
            second.join()
    finally:
        pool.close()

    assert first.stalls_when_cut == 0
    assert counted == (0, 0)
    assert attached == 1


@pytest.mark.parametrize("cut", ["stop", "slow restart"])
def test_a_stream_cut_for_another_reason_is_not_counted_as_a_stall(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path], cut: str
) -> None:
    """연결이 멎음 시간을 넘겼어도 중지나 저속 재시작으로 끊은 스트림은 멎음으로 세지 않아야 한다.

    답한 적 있는 연결, stall_seconds=0.5, /hold(본문 앞부분만 줌) 둘, 풀의 멎음 판정은 끔, 0.7초 뒤
    하나를 중지 취소(stop) · 응답 닫기(slow restart)로 끊음 (#904)
    -> 끊은 스트림이 떼인 뒤 연결은 0.5초 이상 조용했고 멎음 0 · 연결 바꿈 0, 남은 스트림 1개
    """
    monkeypatch.setattr(CurlMultiplexPool, "_watch_stall", lambda _pool: None)
    pool = CurlMultiplexPool(stall_seconds=STALL)
    try:
        with _serve(certificate) as server, watching() as watch:
            pool.get(server.url("/status/200"), timeout=10)
            first, second = (
                pool.get(server.url("/hold"), stream=True, timeout=10) for _ in range(2)
            )
            _wait_until(lambda: len(pool._active) == 2)
            time.sleep(STALL + 0.2)
            if cut == "stop":
                watch.cancel(CANCEL_STOP)
                with pytest.raises(TransferCancelled) as stopped:
                    for _chunk in first.iter_content(SIZE):
                        pass
                assert stopped.value.reason == CANCEL_STOP
            else:
                first.close()
            _wait_until(lambda: len(pool._active) == 1)
            quiet = time.monotonic() - pool._heard
            _wait_until(lambda: first._detached)  # type: ignore[attr-defined]
            counted = pool.answered_stalls, pool.replacements
            attached = len(pool._active)
            second.close()
    finally:
        pool.close()

    assert quiet >= STALL
    assert counted == (0, 0)
    assert attached == 1


@pytest.mark.parametrize("first_answer", [0.0, POOL_LATE_ANSWER])
def test_an_idle_connection_gives_a_new_request_the_whole_stall_time(
    certificate: tuple[Path, Path], first_answer: float
) -> None:
    """요청을 다 받고 쉬던 연결에 새 요청이 붙으면 그때부터 멎음 시간을 세야 한다.

    첫 답이 0초 · 1.3초 뒤, 200 응답을 받은 뒤부터 stall_seconds=1.0, 1.5초 쉼, 그 뒤 /silent (#895)
    -> 붙은 뒤 0.5초까지 연결 바꿈 0, 멎음 취소까지 1.0초 이상
    """
    pool = CurlMultiplexPool()
    try:
        with _serve(certificate, h2_delay=first_answer) as server:
            pool.get(server.url("/status/200"), timeout=10)
            pool.stall_seconds = POOL_STALL  # 첫 답을 기다린 시간은 멎음으로 세지 않는다
            time.sleep(1.5)
            sent = time.monotonic()
            silent = _StalledGet(pool, server.url("/silent"))
            time.sleep(0.5)
            early = pool.replacements
            silent.join()
            took = time.monotonic() - sent
    finally:
        pool.close()

    assert early == 0
    assert isinstance(silent.cut, TransferCancelled)
    assert took >= 1.0
    assert pool.answered_stalls == 1


def test_a_cancelled_stream_on_an_answering_connection_carries_only_the_quiet_time(
    certificate: tuple[Path, Path],
) -> None:
    """다른 스트림이 받던 연결에서 하나만 멎어 취소되면 세지 않고, 조용했던 시간만 이어 세야 한다.

    stall_seconds=2.0, /silent가 붙고 0.3초 뒤 200 응답, 1.6초 멎음에 취소(연결은 약 1.3초 조용),
    2.5초 쉰 뒤 새 /silent
    -> 취소 뒤와 쉰 뒤 연결 바꿈 0, 새 요청은 0.3초 이상 1.5초 미만에 멎음으로 끝남
    """
    pool = CurlMultiplexPool(stall_seconds=2.0)
    try:
        with _serve(certificate) as server:
            pool.get(server.url("/status/200"), timeout=10)
            first = _StalledGet(pool, server.url("/silent"))
            time.sleep(0.3)
            pool.get(server.url("/status/200"), timeout=10)
            first.cancel_when_stalled(1.6)
            time.sleep(2.5)
            while_idle = pool.replacements
            sent = time.monotonic()
            _StalledGet(pool, server.url("/silent")).join()
            took = time.monotonic() - sent
    finally:
        pool.close()

    assert while_idle == 0
    assert 0.3 <= took < 1.5
    assert pool.answered_stalls == 1


def test_bytes_received_after_a_carried_quiet_time_clear_it(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """이어 세던 조용한 시간이 있어도 그 뒤 바이트를 받았으면 다음 요청은 처음부터 세야 한다.

    stall_seconds=2.0, 약 1.3초 조용한 연결에서 멎음 취소, I/O 루프 한 번 안에 다 온 200 응답,
    그 뒤 새 /silent
    -> 새 요청은 1.8초 이상 지나 멎음으로 끝남, 멎음 1
    """
    drive = CurlMultiplexPool._drive
    at_once = threading.Event()  # 켜면 붙은 스트림이 모두 끝날 때까지 I/O 루프 한 번에서 받는다

    def whole(pool: CurlMultiplexPool) -> None:
        drive(pool)
        deadline = time.monotonic() + 1.0
        while at_once.is_set() and pool._active and time.monotonic() < deadline:
            pool._multi.select(0.005)
            drive(pool)

    monkeypatch.setattr(CurlMultiplexPool, "_drive", whole)
    pool = CurlMultiplexPool(stall_seconds=2.0)
    try:
        with _serve(certificate) as server:
            pool.get(server.url("/status/200"), timeout=10)
            first = _StalledGet(pool, server.url("/silent"))
            time.sleep(0.3)
            pool.get(server.url("/status/200"), timeout=10)
            first.cancel_when_stalled(1.6)
            carried = pool._carried
            at_once.set()
            pool.get(server.url("/status/200"), timeout=10)
            at_once.clear()
            sent = time.monotonic()
            _StalledGet(pool, server.url("/silent")).join()
            took = time.monotonic() - sent
    finally:
        pool.close()

    assert carried > 0.5
    assert took >= 1.8
    assert pool.answered_stalls == 1


# ================================================================ 전환한 순간의 요청


def test_an_http1_answer_after_the_pool_breaks_leaves_no_retry_grant(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """풀이 깨진 요청을 HTTP/1.1로 다시 보내 받았으면 회선 끊김 판정을 늦출 허가가 남지 않아야 한다.

    명령을 꺼내는 자리에서 I/O 스레드가 RuntimeError, 전송 둘로 각각 서버 · 닫힌 포트에 GET
    -> 200을 받은 전송의 허가 False, 연결에 실패한 전송의 허가 True
    """

    def broken(pool: CurlMultiplexPool) -> None:
        if not pool._commands.empty():
            raise RuntimeError("injected")

    monkeypatch.setattr(CurlMultiplexPool, "_apply_commands", broken)
    with _serve(certificate) as server:
        answered = SegmentRoute(CurlMultiplexPool())
        status = answered.get(server.url(), timeout=5).status_code
        answered.close()
        url = server.url()
    refused = SegmentRoute(CurlMultiplexPool())
    with pytest.raises(requests.ConnectionError):
        refused.get(url, timeout=5)
    refused.close()

    assert status == 200
    assert answered.switch_reason() == refused.switch_reason() == "pool failed"
    assert answered.grants_retry() is False
    assert refused.grants_retry() is True


def test_a_request_caught_by_the_third_stall_goes_to_http1(
    certificate: tuple[Path, Path],
) -> None:
    """전환 여부를 확인한 직후 세 번째 멎음이 기록되면 그 요청은 HTTP/2로 나가지 않아야 한다.

    HTTP/2로 200을 받은 뒤, 전환 확인과 풀 요청 사이에 멎음 3번을 기록
    -> 응답이 CurlResponse, HTTP/2 연결이 받은 경로에 /blob 없음, 까닭 "connection stalled 3 times"
    """
    pool = CurlMultiplexPool()
    route = SegmentRoute(pool)
    send = pool.get
    reasons: list[str | None] = []

    def third_stall_first(url: str, **options: object) -> TransportResponse:
        reasons.append(route.switch_reason())
        pool.answered_stalls = MAX_ANSWERED_STALLS
        return send(url, **options)  # type: ignore[arg-type]

    with _serve(certificate) as server:
        first = route.get(server.url("/status/200"), timeout=5)
        pool.get = third_stall_first  # type: ignore[method-assign]
        response = route.get(server.url(), timeout=5)
        connections = list(server.log.connections)
        route.close()

    assert isinstance(first, MultiplexResponse)
    assert reasons == [None]
    assert type(response) is CurlResponse
    assert response.content == CONTENT
    assert connections == ["h2", "http/1.1"]
    assert route.switch_reason() == "connection stalled 3 times"


@pytest.mark.parametrize("answered_by", [MultiplexResponse, CurlResponse])
def test_an_http1_answer_through_the_pool_leaves_no_retry_grant(
    certificate: tuple[Path, Path], answered_by: type
) -> None:
    """풀을 거쳐 HTTP/1.1로 받은 뒤 풀이 깨지면 회선 끊김 판정을 늦출 허가가 남지 않아야 한다.

    HTTP/1.1만 하는 서버, 첫 요청(풀이 직접 받음) 또는 전환 확인 직후 판정이 h1이 된 요청(풀이
    스레드별 전송으로 넘김), 그 뒤 풀이 깨짐
    -> 응답 종류가 MultiplexResponse · CurlResponse, 허가 False
    """
    pool = CurlMultiplexPool()
    route = SegmentRoute(pool)
    send = pool.get

    def judged_first(url: str, **options: object) -> TransportResponse:
        pool._judge(pycurl.CURL_HTTP_VERSION_1_1)
        return send(url, **options)  # type: ignore[arg-type]

    if answered_by is CurlResponse:
        pool.get = judged_first  # type: ignore[method-assign]
    try:
        with _serve(certificate, h2=False) as server:
            response = route.get(server.url(), timeout=5)
    finally:
        route.close()
    pool.broken = True

    assert type(response) is answered_by
    assert response.content == CONTENT
    assert route.grants_retry() is False


def test_a_request_caught_by_an_http1_verdict_goes_to_a_thread_connection(
    certificate: tuple[Path, Path],
) -> None:
    """판정 확인을 통과한 직후 판정이 h1로 바뀌면 그 요청은 풀에 붙지 않아야 한다.

    HTTP/2로 200을 받은 뒤, 풀의 판정 확인과 넣기 명령 사이에 h1 판정을 기록
    -> 응답이 CurlResponse, 서버가 본 연결 ["h2", "http/1.1"], /blob 요청 1번, 까닭 "server answered HTTP/1.1"
    """
    pool = CurlMultiplexPool()
    route = SegmentRoute(pool)
    send = pool._send

    def judged_first(command: tuple[str, object], quiet: bool = False) -> bool:
        if command[0] == "add":
            pool._judge(pycurl.CURL_HTTP_VERSION_1_1)
        return send(command, quiet)

    try:
        with _serve(certificate) as server:
            first = route.get(server.url("/status/200"), timeout=5)
            pool._send = judged_first  # type: ignore[method-assign]
            response = route.get(server.url(), timeout=5)
            connections = list(server.log.connections)
            paths = list(server.log.paths)
    finally:
        route.close()

    assert isinstance(first, MultiplexResponse)
    assert type(response) is CurlResponse
    assert response.content == CONTENT
    assert connections == ["h2", "http/1.1"]
    assert paths.count("/blob") == 1
    assert route.switch_reason() == "server answered HTTP/1.1"


def test_an_unanswered_request_leaves_the_pool_when_the_verdict_turns_http1(
    certificate: tuple[Path, Path],
) -> None:
    """풀에 붙어 응답을 기다리던 요청은 판정이 h1로 바뀌면 스레드별 전송으로 다시 가야 한다.

    /hold 응답을 받은 스트림 하나와 답이 없는 /silent 하나가 붙은 연결, stall_seconds=5, h1 판정
    -> /silent 요청이 2초 안에 CurlResponse로 끝남, 응답을 받은 /hold 스트림은 그대로 붙어 있음
    """
    pool = CurlMultiplexPool(stall_seconds=5.0)
    route = SegmentRoute(pool)
    got: list[TransportResponse] = []
    waiting: threading.Thread | None = None
    try:
        with _serve(certificate) as server:
            held = route.get(server.url("/hold"), stream=True, timeout=10)
            url = server.url("/silent")
            waiting = threading.Thread(
                target=lambda: got.append(route.get(url, timeout=10)), daemon=True
            )
            waiting.start()
            deadline = time.monotonic() + FINISH_TIMEOUT
            while "/silent" not in server.log.paths:
                assert time.monotonic() < deadline, "요청이 서버에 닿지 않음"
                time.sleep(0.005)
            pool._judge(pycurl.CURL_HTTP_VERSION_1_1)
            waiting.join(2.0)
            in_time = not waiting.is_alive()
            attached = [response for _easy, response in pool._active.values()]
    finally:
        route.close()
        if waiting is not None:
            waiting.join(FINISH_TIMEOUT)

    assert in_time
    assert attached == [held]
    assert [type(response) for response in got] == [CurlResponse]


# ================================================================ 일시정지 · 중지


def test_a_paused_download_is_not_counted_as_a_stalled_connection(
    certificate: tuple[Path, Path],
) -> None:
    """다운로드가 일시정지 중이면 멎음 판정 시간이 지나도 연결을 바꾸지 않고, 재개하면 새로 세야 한다.

    /hold(16KB 뒤 멈춘 스트림)를 읽는 중 일시정지 2초, STALL_SECONDS=0.5, 그 뒤 재개
    -> 일시정지 동안 연결 바꿈 0 · 가장 긴 멎음 0.5초 미만, 재개 뒤 TransferCancelled(stall)
    """
    model = DownloadData("", "", "", 144, "video").model
    model.start()
    cuts: list[BaseException | None] = []
    with _serve(certificate) as server, segment_route(model, lambda *_: None) as route:
        assert route is not None
        assert model.pause() is True
        reader = threading.Thread(
            target=lambda: cuts.append(_get_until_cut(route.get, server.url("/hold"))),
            daemon=True,
        )
        reader.start()
        time.sleep(2.0)
        while_paused = route._pool.replacements, route._pool.longest_stall
        assert model.resume() is True
        reader.join(FINISH_TIMEOUT)

    assert while_paused[0] == 0
    assert while_paused[1] < STALL
    (cut,) = cuts
    assert isinstance(cut, TransferCancelled)
    assert cut.reason == CANCEL_STALL


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_a_download_paused_longer_than_the_stall_limit_finishes_on_the_same_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    first_answer: float,
) -> None:
    """멎음 판정보다 오래 일시정지했다가 재개해도 같은 HTTP/2 연결로 끝까지 받아야 한다.

    본문을 조각마다 0.03초 쉬며 보냄, 스트림 버퍼 64KB, 받는 중 1.5초 일시정지, STALL_SECONDS=0.5,
    HTTP/2 서버의 첫 답이 0초 · 0.7초 뒤
    -> 산출물 = 원본, HTTP/2 연결 1개, 멎음 취소 줄 0, 상태 FINISHED
    """
    # 제품의 버퍼(1MB)에는 파트가 다 들어가 일시정지 동안에도 연결이 조용해지지 않는다
    small = partial(CurlMultiplexPool, high_water=64 * 1024, low_water=16 * 1024)
    monkeypatch.setattr(route_module, "CurlMultiplexPool", small)
    _judge_only_after_an_answer(monkeypatch)
    with _serve(certificate, pace=0.03, h2_delay=first_answer) as server:
        rig = RouteRig(tmp_path, server)
        rig.start()
        rig.wait_for_progress()
        assert rig.data.model.pause() is True
        time.sleep(1.5)
        assert rig.data.model.resume() is True
        rig.finish()
        connections = list(server.log.connections)

    assert rig.output.read_bytes() == CONTENT
    assert connections == ["http/1.1", "h2"]
    assert rig.stall_warnings() == []
    assert rig.data.model.state is DownloadState.FINISHED


def test_stopping_while_the_connection_is_stalled_returns_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """HTTP/2 연결이 멎어 있을 때 중지하면 곧바로 끝나고 I/O 스레드가 남지 않아야 한다.

    STALL_SECONDS=30, 연결이 600KB 뒤 멎음, 받기 시작 1초 뒤 중지
    -> 2초 안에 실행 끝남, 실패 0 · 실패 줄 0, 산출물 지움, I/O 스레드 0개
    """
    monkeypatch.setattr(route_module, "STALL_SECONDS", 30.0)
    with _serve(certificate, stall_after=STALL_AFTER, mute_stalled=True) as server:
        rig = RouteRig(tmp_path, server)
        rig.start()
        rig.wait_for_progress()
        time.sleep(1.0)
        stopped = time.monotonic()
        rig.data.model.stop()
        assert rig.thread is not None
        rig.thread.join(10)
        took = time.monotonic() - stopped

    assert not rig.thread.is_alive()
    assert took < 2.0
    assert rig.failures == []
    assert rig.logger.errors == []
    assert not rig.output.exists()
    assert _io_threads() == []
