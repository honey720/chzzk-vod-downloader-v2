"""pycurl 전송의 회선 끊김 실패 — 분류 · 함께 쓰는 대기 · 30초 판정 · 이름 풀이 캐시 (#396).

pycurl 전송은 서버에 닿지 못한 실패(연결 거부 · 이름 풀이 실패 · 연결 시간 초과 · 응답 머리 전
리셋)를 ``LinkDownError``로 올린다. 엔진은 이 실패를 재큐 상한에 세지 않고 모든 작업자가 함께
기다린 뒤 다시 요청하며, 30초 늦은 판정으로만 끝낸다. requests 전송의 연결 오류는 지금처럼 10초
전체 실패 판정(#329)을 탄다.

엔진 테스트는 ``test_retry_backoff``의 가짜 세션 · 테스트 시계를 그대로 쓴다.
"""

import socket
from collections.abc import Callable

import pycurl
import pytest
import requests

import core.engine.base as base_module
import core.engine.transport as transport_module
from core.engine.base import NetworkLostError
from core.engine.retry import retry_delay
from core.engine.transport import (
    CurlTransport,
    LinkDownError,
    LinkDownTimeout,
    RequestsTransport,
)
from tests.core.engine import test_retry_backoff as backoff
from tests.support.scripted_server import Reply, isolate_loopback, scripted_server

RECOVERED_OUTAGE = 20.0  # 회복해야 하는 끊김 길이(초)
LOST_OUTAGE = 35.0  # 실패로 끝나야 하는 끊김 길이(초) — 늦은 판정 30초보다 길다
LATE_LOST = 30.0  # 늦은 회선 끊김 판정의 무수신 시간(초) — base._STALLED_LOST_SECONDS와 같아야 한다
SHARED_WAITS = (0.5, 1.0, 2.0, 4.0, 4.0)  # 흔들기 전 함께 쓰는 대기(초)
OUTAGE_KINDS = ("m3u8", "file")  # 세그먼트(m3u8) · 파일(mp4) 다운로더


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """전송 테스트가 프록시 없이 루프백에 닿게 한다 — 바깥 환경 변수를 지운다."""
    isolate_loopback(monkeypatch)


def _free_port() -> int:
    """지금 아무도 듣지 않는 루프백 포트."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _curl_refused() -> requests.RequestException:
    """pycurl 전송이 아무도 듣지 않는 루프백 포트에서 실제로 내는 예외."""
    with pytest.raises(requests.RequestException) as caught:
        CurlTransport().get(f"http://127.0.0.1:{_free_port()}/seg.m4v", stream=True, timeout=5)
    return caught.value


class _RefusingSession:
    """연결 거부를 requests 세션처럼 올리는 세션 — requests가 거부된 연결에 내는 예외를 던진다.

    테스트 네트워크 가드가 requests 어댑터 전송을 루프백까지 막으므로 실제 소켓을 열지 않는다.
    """

    def get(self, url: str, **kwargs: object) -> None:
        raise requests.ConnectionError(f"Connection refused: {url}")


def _requests_refused() -> requests.RequestException:
    """requests 전송(``RequestsTransport``)이 연결 거부에 올리는 예외."""
    with pytest.raises(requests.RequestException) as caught:
        RequestsTransport(_RefusingSession()).get("http://127.0.0.1:9/seg.m4v", stream=True)
    return caught.value


def _resolve_failed() -> LinkDownError:
    """pycurl 전송이 이름 풀이 실패(``E_COULDNT_RESOLVE_HOST``)에 내는 예외."""
    return LinkDownError("Could not resolve host: cvdv2-test-host")


CAUSES: dict[str, Callable[[], requests.RequestException]] = {
    "refused": _curl_refused,
    "resolve": _resolve_failed,
}


def test_late_lost_constant_matches_the_engine() -> None:
    """이 파일이 쓰는 늦은 판정 시간은 엔진의 값과 같아야 한다.

    base._STALLED_LOST_SECONDS -> 30.0
    """
    assert base_module._STALLED_LOST_SECONDS == LATE_LOST


# ================================================================ 분류 — pycurl 전송


def test_a_refused_connection_on_the_curl_transport_is_link_down() -> None:
    """pycurl 전송에서 연결이 거부되면 LinkDownError여야 한다.

    아무도 듣지 않는 루프백 포트로 GET
    -> LinkDownError(requests.ConnectionError의 하위)
    """
    error = _curl_refused()

    assert isinstance(error, LinkDownError)
    assert isinstance(error, requests.ConnectionError)


@pytest.mark.parametrize(
    ("code", "headers_ready", "connected", "expected"),
    [
        (pycurl.E_COULDNT_CONNECT, False, False, LinkDownError),
        (pycurl.E_COULDNT_RESOLVE_HOST, False, False, LinkDownError),
        (pycurl.E_OPERATION_TIMEDOUT, False, False, LinkDownTimeout),
        (pycurl.E_RECV_ERROR, False, True, LinkDownError),
        (pycurl.E_GOT_NOTHING, False, True, LinkDownError),
    ],
    ids=["refused", "resolve", "connect-timeout", "reset-before-headers", "nothing-before-headers"],
)
def test_libcurl_errors_before_reaching_the_server_are_link_down(
    code: int, headers_ready: bool, connected: bool, expected: type
) -> None:
    """서버에 닿지 못했거나 응답 머리 전에 끊긴 libcurl 오류는 LinkDownError로 올라와야 한다.

    오류 번호 · 응답 머리 받음 여부 · 연결 여부
    -> 표의 예외 클래스(연결 시간 초과는 requests.ConnectTimeout이기도 함)
    """
    error = transport_module._request_error(code, "message", headers_ready, connected)

    assert type(error) is expected
    if expected is LinkDownTimeout:
        assert isinstance(error, requests.exceptions.ConnectTimeout)


@pytest.mark.parametrize(
    ("code", "headers_ready", "connected"),
    [
        (pycurl.E_RECV_ERROR, True, True),
        (pycurl.E_OPERATION_TIMEDOUT, False, True),
        (pycurl.E_OPERATION_TIMEDOUT, True, True),
    ],
    ids=["cut-in-body", "read-timeout", "timeout-in-body"],
)
def test_libcurl_errors_after_the_server_answered_are_not_link_down(
    code: int, headers_ready: bool, connected: bool
) -> None:
    """연결된 뒤의 읽기 시간 초과와 본문을 받다 끊긴 것은 LinkDownError가 아니어야 한다.

    오류 번호 · 응답 머리 받음 여부 · 연결 여부
    -> LinkDownError가 아닌 requests 예외
    """
    error = transport_module._request_error(code, "message", headers_ready, connected)

    assert not isinstance(error, LinkDownError)


@pytest.mark.parametrize("status", [403, 404, 503])
def test_a_server_error_status_is_not_link_down(status: int) -> None:
    """서버가 답한 오류 상태(403 · 404 · 503)는 LinkDownError가 아니어야 한다.

    루프백 서버가 그 상태로 답함, pycurl 전송으로 GET 뒤 raise_for_status
    -> requests.HTTPError, LinkDownError 아님
    """
    with scripted_server(lambda request: Reply(status=status, body=b"x")) as server:
        response = CurlTransport().get(server.url(), timeout=5)
        with pytest.raises(requests.HTTPError) as caught:
            response.raise_for_status()

    assert not isinstance(caught.value, LinkDownError)


def test_a_refused_connection_on_the_requests_transport_is_not_link_down() -> None:
    """requests 전송에서 연결이 거부되면 LinkDownError가 아닌 연결 오류여야 한다.

    세션이 연결 거부(requests.ConnectionError)를 올림, requests 전송으로 GET
    -> requests.ConnectionError, LinkDownError 아님
    """
    error = _requests_refused()

    assert isinstance(error, requests.ConnectionError)
    assert not isinstance(error, LinkDownError)


def test_every_curl_request_turns_off_the_name_lookup_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pycurl 전송은 요청마다(다시 쓰는 handle 포함) 이름 풀이 캐시를 꺼야 한다.

    한 전송으로 루프백 서버에 GET 두 번(둘째는 첫 handle을 reset 뒤 다시 씀)
    -> 요청마다 reset 뒤에 DNS_CACHE_TIMEOUT=0이 걸림
    """
    calls: list[list[tuple[int, object]]] = []
    base_curl = pycurl.Curl

    class RecordingCurl(base_curl):
        def reset(self) -> None:
            super().reset()
            calls.append([])

        def setopt(self, option: int, value: object) -> None:
            if calls:
                calls[-1].append((option, value))
            super().setopt(option, value)

    monkeypatch.setattr(pycurl, "Curl", RecordingCurl)
    transport = CurlTransport()
    with scripted_server(lambda request: Reply(body=b"x")) as server:
        for _ in range(2):
            transport.get(server.url(), timeout=5).close()

    assert len(calls) == 2
    for options in calls:
        assert (pycurl.DNS_CACHE_TIMEOUT, 0) in options


# ================================================================ 엔진 — 함께 쓰는 대기


def test_after_link_down_no_item_is_handed_out_until_the_shared_wait_passes(
    tmp_path, monkeypatch
) -> None:
    """회선 끊김 실패 뒤에는 실패한 항목도 새 항목도 0.5 · 1 · 2 · 4 · 4초 대기 전에 꺼내지 않아야 한다.

    흔들림 0. seg_2가 LinkDownError로 다섯 번 실패, 대기열에 seg_3도 있음. 실패할 때마다 꺼낼 수
    있게 되는 시각을 찾아 그때 seg_2를 꺼냄
    -> 기다린 시간이 차례로 0.5 · 1 · 2 · 4 · 4초, 기다리는 동안 seg_3도 꺼내지 않음
    """
    monkeypatch.setattr(base_module, "retry_delay", lambda attempt: retry_delay(attempt, lambda: 0))
    rig = backoff._segment_engine(tmp_path, monkeypatch, lambda key, attempt: _resolve_failed())
    waits = []
    held_back = []
    for _ in SHARED_WAITS:
        backoff._fetch(rig, 2)
        rig.data.remaining_ranges.insert(0, (3, "seg_3.m4v"))
        failed_at = rig.clock.now
        held_back.append(not rig.engine._has_ready_item())
        waits.append(backoff._earliest_ready(rig.engine, rig.clock, failed_at))
        with rig.engine.lock:
            rig.data.remaining_ranges.remove((3, "seg_3.m4v"))
            assert rig.engine._take_ready_item() == (2, "seg_2.m4v")

    assert held_back == [True] * len(SHARED_WAITS)
    assert waits == pytest.approx(SHARED_WAITS, abs=backoff.EPSILON)


# ================================================================ 엔진 — 끊김 길이별 결과


def _outage(
    rig_box: list, length: float, cause: requests.RequestException
) -> Callable[[int, int], requests.RequestException | None]:
    """시작부터 length초(테스트 시계) 동안 모든 항목 요청이 cause로 실패하는 fail 함수."""

    def fail(key: int, attempt: int) -> requests.RequestException | None:
        return cause if rig_box[0].clock.now < backoff.START + length else None

    return fail


def _outage_rig(kind: str, tmp_path, monkeypatch, length: float, cause) -> backoff._Rig:
    rig_box: list = []
    rig = backoff._rig(kind, tmp_path, monkeypatch, _outage(rig_box, length, cause))
    rig_box.append(rig)
    return rig


def _drive_until_transferred(rig: backoff._Rig, limit: float = 60.0) -> None:
    """모든 항목을 받거나 실패할 때까지 테스트 시계를 돌리고, 완료 · 실패 통지는 실제 시간으로 기다린다.

    받은 뒤의 후처리(병합)는 테스트 시계와 상관없이 실제 시간이 든다 — 그동안 시계를 돌리지 않는다.
    """
    backoff._drive_settled(
        rig,
        lambda: rig.data.completed_threads >= len(rig.keys) or bool(rig.failures),
        limit=limit,
    )
    backoff._wait(lambda: rig.finished.is_set() or bool(rig.failures), timeout=30.0)


@pytest.mark.parametrize("cause_name", list(CAUSES))
@pytest.mark.parametrize("kind", OUTAGE_KINDS)
def test_a_20_second_link_down_on_the_curl_path_recovers_and_completes(
    kind, cause_name, tmp_path, monkeypatch
) -> None:
    """pycurl 경로에서 20초 회선 끊김(연결 거부 · 이름 풀이 실패)은 회복해 완료해야 한다.

    시작부터 테스트 시계 20초 동안 모든 항목 요청이 pycurl 전송의 끊김 예외로 실패, 그 뒤로는 성공.
    시계를 1초씩 돌리고, 돌릴 때마다 엔진이 그 시각의 일을 다 할 때까지 기다림
    -> 실패 통지 없음, 완료, 산출물은 모든 항목을 받은 것과 같음, 끊긴 동안 항목마다 요청이 여러 번
    """
    rig = _outage_rig(kind, tmp_path, monkeypatch, RECOVERED_OUTAGE, CAUSES[cause_name]())
    thread = backoff._start(rig)
    _drive_until_transferred(rig)
    thread.join(timeout=10)

    assert rig.failures == []
    assert rig.finished.is_set()
    assert rig.output.read_bytes() == rig.expected
    assert min(len(times) for times in rig.faults.requests.values()) >= 3


@pytest.mark.parametrize("cause_name", list(CAUSES))
@pytest.mark.parametrize("kind", OUTAGE_KINDS)
def test_a_35_second_link_down_on_the_curl_path_ends_as_network_lost_after_30_seconds(
    kind, cause_name, tmp_path, monkeypatch
) -> None:
    """pycurl 경로에서 35초 회선 끊김은 무수신 30초를 넘긴 뒤 회선 끊김으로 실패해야 한다.

    시작부터 테스트 시계 35초 동안 모든 항목 요청이 pycurl 전송의 끊김 예외로 실패. 시계를 1초씩
    돌리고, 돌릴 때마다 엔진이 그 시각의 일을 다 할 때까지 기다림
    -> 실패 통지 1회(NetworkLostError, 원인은 끊김 예외), 실패 시각은 시작 뒤 30~35초,
       상한 도달 줄 없음, 완료 없음
    """
    cause = CAUSES[cause_name]()
    rig = _outage_rig(kind, tmp_path, monkeypatch, LOST_OUTAGE, cause)
    thread = backoff._start(rig)
    backoff._drive_settled(rig, lambda: rig.finished.is_set() or bool(rig.failures))
    failed_after = rig.clock.now - backoff.START
    thread.join(timeout=10)

    assert len(rig.failures) == 1
    lost = rig.failures[0]
    assert isinstance(lost, NetworkLostError)
    assert lost.__cause__ is cause
    assert LATE_LOST <= lost.quiet_seconds <= failed_after < LOST_OUTAGE
    assert not any("requeue limit" in line for line in rig.logger.errors)
    assert not rig.finished.is_set()


@pytest.mark.parametrize("kind", OUTAGE_KINDS)
def test_a_refused_connection_on_the_requests_path_still_ends_as_network_lost_after_10_seconds(
    kind, tmp_path, monkeypatch
) -> None:
    """requests 경로의 연결 거부는 지금처럼 무수신 10초를 넘긴 뒤 곧 회선 끊김으로 실패해야 한다.

    시작부터 테스트 시계 20초 동안 모든 항목 요청이 requests 전송의 연결 거부 예외로 실패. 시계를
    1초씩 돌리고, 돌릴 때마다 엔진이 그 시각의 일을 다 할 때까지 기다림
    -> 실패 통지 1회(NetworkLostError), 실패 시각은 시작 뒤 10~15초
    """
    cause = _requests_refused()
    rig = _outage_rig(kind, tmp_path, monkeypatch, RECOVERED_OUTAGE, cause)
    thread = backoff._start(rig)
    backoff._drive_settled(rig, lambda: rig.finished.is_set() or bool(rig.failures))
    failed_after = rig.clock.now - backoff.START
    thread.join(timeout=10)

    assert len(rig.failures) == 1
    assert isinstance(rig.failures[0], NetworkLostError)
    assert backoff.QUIET <= failed_after <= backoff.QUIET + 4.0 + 1.0  # 대기 상한 + 한 걸음


@pytest.mark.parametrize("kind", OUTAGE_KINDS)
def test_link_down_failures_do_not_count_toward_the_requeue_limit(
    kind, tmp_path, monkeypatch
) -> None:
    """회선 끊김 실패는 재큐 상한(일시 오류 10회)에 세지 않아야 한다.

    시작부터 테스트 시계 20초 동안 모든 항목 요청이 LinkDownError로 실패. 그 뒤 첫 항목은 503으로
    9번 더 실패하고 성공
    -> 실패 통지 없음, 완료, 첫 항목은 끊긴 동안 두 번 넘게 실패(합치면 상한 10회를 넘음)
    """
    rig_box: list = []
    outage = _outage(rig_box, RECOVERED_OUTAGE, _resolve_failed())
    first = 0
    server_errors: list[int] = []

    def fail(key: int, attempt: int) -> requests.RequestException | None:
        cut = outage(key, attempt)
        if cut is not None or key != first or len(server_errors) >= 9:  # 9 + 끊김 > 상한 10
            return cut
        server_errors.append(attempt)
        return backoff._http_error(503)

    rig = backoff._rig(kind, tmp_path, monkeypatch, fail)
    rig_box.append(rig)
    thread = backoff._start(rig)
    _drive_until_transferred(rig, limit=90.0)  # 끊김 20초 + 503 대기 아홉 번(약 30초)
    thread.join(timeout=10)

    link_down_attempts = len(rig.faults.requests[first]) - len(server_errors) - 1
    assert rig.failures == []
    assert rig.finished.is_set()
    assert link_down_attempts >= 2
