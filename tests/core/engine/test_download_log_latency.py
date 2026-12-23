"""다운로드 로그의 연결 · 첫 응답 시간 줄 — 표본에 넣는 것 · 메모리 한도 · 끝나는 길마다 한 줄 (#889).

전송은 루프백 서버(``tests/support``)에 실제로 붙인다. 엔진 테스트는 ``FileDownloader``를 ``run()``으로
돌린다. 프록시를 쓰지 않는 루프백이라 새 연결은 모두 서버가 받은 TCP 연결이다.
"""

import re
import statistics
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import requests

import core.engine.transport as transport_module
from core.engine.latency import MAX_SAMPLES, LatencyRecord, recording
from core.engine.multiplex import VERDICT_H2, CurlMultiplexPool
from core.engine.transport import CANCEL_STOP, CurlTransport, TransferCancelled
from tests.core.engine.test_stall_cancel import CONTENT, PART, Rig, _part_start, _script
from tests.support.h2_server import H2TestServer
from tests.support.scripted_server import (
    Reply,
    ScriptedServer,
    SeenRequest,
    isolate_loopback,
    scripted_server,
)
from tests.support.tls_segment_server import make_certificate

BODY = b"x" * 1000
_TIMES = r"(?:none|median \d+\.\dms, max \d+\.\dms, samples (\d+))"
LINE = re.compile(rf"Latency - Connect: {_TIMES} - First response: {_TIMES}")


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """프록시 없이 루프백에 닿게 한다."""
    isolate_loopback(monkeypatch)


def _samples(line: str) -> tuple[int, int]:
    """줄의 꼴이 정확히 맞는지 보고 (연결 표본 수, 첫 응답 표본 수)를 돌려준다. none은 0이다."""
    match = LINE.fullmatch(line)
    assert match is not None, line
    return int(match[1] or 0), int(match[2] or 0)


# ================================================================ 줄의 값 · 메모리 한도


def test_the_line_has_median_max_and_count_of_each_time() -> None:
    """적은 시간이 있으면 줄에 항목마다 중앙값 · 최댓값 · 표본 수가 밀리초로 있어야 한다.

    연결 10 · 20 · 90ms, 첫 응답 5 · 7ms -> 중앙값 20 · 6, 최댓값 90 · 7, 표본 3 · 2
    """
    record = LatencyRecord()
    for seconds in (0.090, 0.010, 0.020):
        record.add_connect(seconds)
    for seconds in (0.005, 0.007):
        record.add_answer(seconds)

    assert record.summary() == (
        "Latency - Connect: median 20.0ms, max 90.0ms, samples 3"
        " - First response: median 6.0ms, max 7.0ms, samples 2"
    )


def test_a_record_without_times_says_none() -> None:
    """적은 시간이 없으면 두 항목이 모두 none이어야 한다."""
    assert LatencyRecord().summary() == "Latency - Connect: none - First response: none"


def test_kept_values_stay_within_the_limit_while_count_and_max_cover_all() -> None:
    """값이 한도보다 많이 와도 들고 있는 값은 한도 이하, 표본 수 · 최댓값은 전체의 것이어야 한다.

    0부터 커지는 값 20,000개 -> 들고 있는 값 MAX_SAMPLES개, 표본 20000, 최댓값 19999,
    중앙값은 전체의 35 ~ 65% 사이(앞이나 뒤만 남기면 벗어남)
    """
    record = LatencyRecord()
    total = 20_000
    for value in range(total):
        record.add_connect(float(value))
        record.add_answer(float(value))

    for samples in (record._connects, record._answers):
        assert len(samples.kept) == MAX_SAMPLES
        assert samples.count == total
        assert samples.largest == total - 1
        assert 0.35 * total < statistics.median(samples.kept) < 0.65 * total


# ================================================================ 표본에 넣는 것 (HTTP/1.1)


def _measure(
    script: Callable[[SeenRequest], Reply], send: Callable[[CurlTransport, ScriptedServer], None]
) -> LatencyRecord:
    record = LatencyRecord()
    with scripted_server(script) as server, recording(record):
        send(CurlTransport(), server)
    return record


def test_a_reused_connection_is_not_counted_as_a_connect() -> None:
    """연결 하나로 세 번 받으면 연결 표본은 1개, 첫 응답 표본은 3개여야 한다."""

    def send(transport: CurlTransport, server: ScriptedServer) -> None:
        for _ in range(3):
            assert transport.get(server.url(), timeout=10).content == BODY
        assert server.accepted == 1

    record = _measure(lambda request: Reply(body=BODY), send)

    assert _samples(record.summary()) == (1, 3)


def test_the_first_response_time_covers_the_servers_delay_but_the_connect_time_does_not() -> None:
    """서버가 답을 늦추면 그 시간이 첫 응답 시간에만 들어가야 한다.

    답을 0.3초 늦춤 -> 첫 응답 0.25초 이상, 연결 시간은 0초 초과 · 첫 응답보다 짧음
    """

    def late(request: SeenRequest) -> Reply:
        time.sleep(0.3)
        return Reply(body=BODY)

    record = _measure(late, lambda transport, server: transport.get(server.url(), timeout=10))

    assert record._answers.largest >= 0.25
    assert 0 < record._connects.largest < record._answers.largest


def test_an_error_status_is_counted_as_an_answer() -> None:
    """서버가 404로 답해도 첫 응답 표본에 들어가야 한다."""

    def send(transport: CurlTransport, server: ScriptedServer) -> None:
        with pytest.raises(requests.HTTPError):
            transport.get(server.url(), stream=True, timeout=10).raise_for_status()

    record = _measure(lambda request: Reply(status=404, body=BODY), send)

    assert _samples(record.summary()) == (1, 1)


def test_a_request_cancelled_before_the_answer_counts_only_its_connect() -> None:
    """답이 오기 전에 취소한 요청은 연결 표본에만 들어가야 한다.

    서버가 요청을 받고 답하지 않음, 요청이 서버에 닿은 뒤 취소 -> 연결 1, 첫 응답 0
    """
    arrived = threading.Event()

    def silent(request: SeenRequest) -> Reply:
        arrived.set()
        return Reply(silent=True)

    def send(transport: CurlTransport, server: ScriptedServer) -> None:
        with transport_module.watching() as watch:
            canceller = threading.Thread(
                target=lambda: arrived.wait(10) and watch.cancel(CANCEL_STOP)
            )
            canceller.start()
            with pytest.raises(TransferCancelled):
                transport.get(server.url(), timeout=30)
            canceller.join()

    assert _samples(_measure(silent, send).summary()) == (1, 0)


def test_a_refused_connection_leaves_no_sample() -> None:
    """연결을 거절당한 요청은 어느 표본에도 들어가지 않아야 한다."""
    record = LatencyRecord()
    with scripted_server(lambda request: Reply()) as server:
        url = server.url()

    with recording(record), pytest.raises(requests.ConnectionError):
        CurlTransport().get(url, timeout=5)

    assert _samples(record.summary()) == (0, 0)


def test_a_redirected_request_leaves_no_sample() -> None:
    """리다이렉트를 따라간 요청은 어느 표본에도 들어가지 않아야 한다."""

    def redirect(request: SeenRequest) -> Reply:
        if request.target == "/start":
            return Reply(status=302, headers={"Location": "/end"})
        return Reply(body=BODY)

    def send(transport: CurlTransport, server: ScriptedServer) -> None:
        assert transport.get(server.url("/start"), timeout=10).content == BODY

    assert _samples(_measure(redirect, send).summary()) == (0, 0)


# ================================================================ HTTP/2


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """루프백 서버용 자기 서명 인증서 · 키."""
    return make_certificate(tmp_path_factory.mktemp("latencycert"))


def test_streams_on_one_http2_connection_count_one_connect(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    """HTTP/2 연결 하나로 네 번 받으면 연결 표본은 1개, 첫 응답 표본은 4개여야 한다."""
    pytest.importorskip("h2")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(certificate[0]))
    record = LatencyRecord()
    with H2TestServer(*certificate, size=len(BODY)) as server:
        pool = CurlMultiplexPool()
        try:
            with recording(record):
                for _ in range(4):
                    assert len(pool.get(server.url(), timeout=10).content) == len(BODY)
            assert pool.verdict == VERDICT_H2
        finally:
            pool.close()

    assert _samples(record.summary()) == (1, 4)


@pytest.mark.parametrize("cancelled", [False, True])
def test_an_http2_request_ended_before_the_answer_counts_only_its_connect(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path], cancelled: bool
) -> None:
    """HTTP/2에서 답이 오기 전에 끝난 요청은 연결 표본에만 들어가야 한다.

    서버가 스트림에 답하지 않음, 풀의 연결 멎음 판정(0.5초) · 요청이 서버에 닿은 뒤의 취소
    -> 연결 1, 첫 응답 0
    """
    pytest.importorskip("h2")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(certificate[0]))
    record = LatencyRecord()
    with H2TestServer(*certificate, size=len(BODY)) as server:
        pool = CurlMultiplexPool(stall_seconds=30.0 if cancelled else 0.5)

        def cancel(watch: transport_module.TransferWatch) -> None:
            deadline = time.monotonic() + 10
            while not server.log.paths and time.monotonic() < deadline:
                time.sleep(0.01)
            watch.cancel(CANCEL_STOP)

        try:
            with recording(record), transport_module.watching() as watch:
                if cancelled:
                    threading.Thread(target=cancel, args=(watch,), daemon=True).start()
                with pytest.raises(TransferCancelled):
                    pool.get(server.url("/silent"), timeout=20)
            # 풀을 닫기 전에 떼기가 끝나야 한다 — 닫기가 먼저면 남은 스트림을 끝내는 길로 읽는다
            deadline = time.monotonic() + 10
            while pool._active and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not pool._active
        finally:
            pool.close()

    assert _samples(record.summary()) == (1, 0)


# ================================================================ 엔진 — 끝나는 길마다 한 줄


class LatencyRig(Rig):
    """다운로드 로그의 정보 줄을 로거가 닫히기 전까지만 모으는 ``Rig`` — 닫힌 로거의 줄은 버려진다."""

    def __init__(self, tmp_path: Path, server: ScriptedServer) -> None:
        super().__init__(tmp_path, server, CONTENT)
        self.infos: list[str] = []
        self.closed = False
        self.logger.info = self._info  # type: ignore[attr-defined]
        self.logger.save_and_close = self._close  # type: ignore[method-assign]

    def _info(self, message: str) -> None:
        if not self.closed:
            self.infos.append(message)

    def _close(self) -> None:
        self.closed = True

    def end(self) -> tuple[int, int]:
        """받기 스레드가 끝나기를 기다려 하나뿐인 지연 줄의 표본 수를 돌려준다."""
        assert self.thread is not None
        self.thread.join(60)
        assert not self.thread.is_alive()
        lines = [line for line in self.infos if line.startswith("Latency")]
        assert len(lines) == 1, self.infos
        return _samples(lines[0])


def test_a_finished_download_leaves_one_line_counting_every_answered_request(
    tmp_path: Path,
) -> None:
    """완료하면 한 줄이 남고, 첫 응답 표본은 다시 보낸 것까지 서버가 답한 요청 수여야 한다.

    4파트, 파트 1의 첫 GET을 64KB 뒤에 끊음 -> 첫 응답 = 서버가 받은 요청 수(6 이상),
    연결 = 서버가 받은 연결 수
    """

    def cut_part_one(request: SeenRequest, reply: Reply) -> Reply:
        if _part_start(request) == PART:
            reply.cut_after = 64 * 1024
        return reply

    with scripted_server(_script(CONTENT, cut_part_one)) as server:
        rig = LatencyRig(tmp_path, server)
        rig.start()
        connects, answers = rig.end()
        requests_seen, accepted = len(server.seen()), server.accepted

    assert rig.finished.is_set()
    assert answers == requests_seen >= 6
    assert connects == accepted


@pytest.mark.parametrize("method", ["HEAD", "GET"])
def test_a_failed_download_leaves_one_line_before_the_log_closes(
    tmp_path: Path, method: str
) -> None:
    """준비(HEAD)나 받기(GET)에서 404로 실패해도 로거가 닫히기 전에 한 줄이 남아야 한다."""
    serve = _script(CONTENT)

    def refuse(request: SeenRequest) -> Reply:
        # HEAD가 실패하면 엔진이 GET으로 크기를 다시 묻는다 — 준비 실패는 둘 다 막는다
        if request.method == method or method == "HEAD":
            return Reply(status=404)
        return serve(request)

    with scripted_server(refuse) as server:
        rig = LatencyRig(tmp_path, server)
        rig.start()
        connects, answers = rig.end()

    assert len(rig.failures) == 1
    assert connects >= 1
    assert answers >= 1


def test_a_stopped_download_leaves_one_line(tmp_path: Path) -> None:
    """받는 중에 중지해도 한 줄이 남아야 한다.

    파트마다 64KB를 보내고 멈춤, 받은 바이트가 기록된 뒤 중지 -> 한 줄, 첫 응답 1 이상
    """

    def stall(request: SeenRequest, reply: Reply) -> Reply:
        reply.stall_after = 64 * 1024
        return reply

    with scripted_server(_script(CONTENT, stall)) as server:
        rig = LatencyRig(tmp_path, server)
        rig.start()
        rig.wait_for_progress()
        rig.data.model.stop()
        _connects, answers = rig.end()

    assert not rig.finished.is_set()
    assert answers >= 1
