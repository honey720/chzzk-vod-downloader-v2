"""HTTP/2 전송 풀의 계약 — 다중화 · 배압 · 판정 · 연결 멎음 · 취소 · 오류 (#852).

``CurlMultiplexPool``을 루프백 HTTPS 서버(``tests/support/h2_server.py``)에 붙여 돌린다. HTTP/2 서버가
필요한 테스트는 ``h2`` 패키지(dev 의존성)가 없으면 건너뛴다. HTTP/1.1 판정 · 오류 ·
프록시 테스트와 3-OS 게이트는 ``h2`` 없이 돈다.
"""

import queue
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pycurl
import pytest
import requests

import core.engine.transport as transport_module
from core.engine.multiplex import (
    VERDICT_H1,
    VERDICT_H2,
    CurlMultiplexPool,
    MultiplexResponse,
    http2_supported,
)
from core.engine.transport import (
    CANCEL_STALL,
    CANCEL_STOP,
    CurlResponse,
    CurlTransport,
    LinkDownError,
    TransferCancelled,
)
from tests.support.h2_server import H2TestServer, pattern_bytes
from tests.support.scripted_server import Reply, isolate_loopback, scripted_server
from tests.support.tls_segment_server import make_certificate

CHUNK = 8192  # 받기 루프가 쓰는 조각 크기(바이트)
FINISH = 15.0  # 받기 스레드가 끝나기를 기다리는 한도(초) — 루프백에서 몇 MB를 받는 데 넉넉하다
LATE_ANSWER = 0.7  # 줄인 멎음 판정(0.5초)보다 늦은 첫 답(초)
POOL_STALL = 1.0  # 연결을 바꾸는 테스트의 줄인 멎음 판정(초)
POOL_LATE_ANSWER = POOL_STALL + 0.3  # 그 판정보다 늦은 첫 답(초)
CANCEL_RETURN = (
    1.0  # 취소를 건 뒤 작업자가 돌아와야 하는 한도(초) — 기다림 한 번(0.1초)보다 넉넉하다
)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """루프백 서버용 자기 서명 인증서 · 키."""
    return make_certificate(tmp_path_factory.mktemp("h2cert"))


@pytest.fixture(autouse=True)
def _trust_loopback(monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]) -> None:
    """프록시 없이 루프백에 닿고, 루프백 서버 인증서를 믿게 한다."""
    isolate_loopback(monkeypatch)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(certificate[0]))


@pytest.fixture
def needs_h2() -> None:
    """HTTP/2 서버가 필요한 테스트 — ``h2`` 패키지가 없으면 건너뛴다."""
    pytest.importorskip("h2")


@pytest.fixture
def pools() -> Iterator[Callable[..., CurlMultiplexPool]]:
    """풀을 만드는 함수 — 테스트가 끝나면 만든 풀을 모두 닫는다."""
    made: list[CurlMultiplexPool] = []

    def make(**options: object) -> CurlMultiplexPool:
        pool = CurlMultiplexPool(**options)  # type: ignore[arg-type]
        made.append(pool)
        return pool

    yield make
    for pool in made:
        pool.close()


def _serve(certificate: tuple[Path, Path], **options: object) -> H2TestServer:
    return H2TestServer(*certificate, **options)  # type: ignore[arg-type]


def _read(response: object) -> bytes:
    return b"".join(response.iter_content(CHUNK))  # type: ignore[attr-defined]


def _in_threads(count: int, work: Callable[[int], None]) -> list[threading.Thread]:
    """work(n)을 스레드 count개에서 함께 시작하고 끝나기를 기다린다. 안 끝난 스레드를 돌려준다.

    작업자가 예외로 끝나면 모두 기다린 뒤 첫 예외를 다시 던진다 — 일부 작업자가 실패해도
    나머지 결과만으로 테스트가 통과하지 않게 한다.
    """
    start = threading.Barrier(count)
    errors: list[BaseException] = []

    def run(index: int) -> None:
        start.wait()
        try:
            work(index)
        except BaseException as exc:  # noqa: BLE001 — 테스트 스레드로 넘긴다
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n,), daemon=True) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(FINISH)
    if errors:
        raise errors[0]
    return [thread for thread in threads if thread.is_alive()]


# ================================================================ 3-OS 게이트


def test_the_pycurl_wheel_speaks_http2() -> None:
    """설치된 pycurl이 HTTP/2(nghttp2)를 품고 다중화에 쓰는 이름을 모두 가져야 한다.

    pycurl.version_info()의 기능 표시, http2_supported()
    -> VERSION_HTTP2 켜짐, http2_supported() 참
    """
    assert pycurl.version_info()[4] & pycurl.VERSION_HTTP2
    assert http2_supported()


# ================================================================ 다중화


def test_twelve_concurrent_streams_share_one_http2_connection(
    needs_h2: None, certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """작업자 12개가 함께 받으면 연결 1개 · 모두 HTTP/2 · 바이트 일치여야 한다.

    본문 6MB를 512KB 범위 12개로, 작업자 12개가 동시에 범위 GET
    -> 서버가 본 연결 ["h2"], 판정 h2, 모든 응답 INFO_HTTP_VERSION = HTTP/2, 범위마다 바이트 일치
    """
    part = 512 * 1024
    pool = pools()
    results: dict[int, tuple[bool, int]] = {}
    with _serve(certificate, size=12 * part) as server:

        def fetch(n: int) -> None:
            first, last = n * part, (n + 1) * part - 1
            response = pool.get(
                server.url(), headers={"Range": f"bytes={first}-{last}"}, stream=True, timeout=5
            )
            assert isinstance(response, MultiplexResponse)
            body = _read(response)
            results[n] = (body == pattern_bytes(first, last), response.http_version)

        stuck = _in_threads(12, fetch)

    assert stuck == []
    assert server.log.connections == ["h2"]
    assert pool.verdict == VERDICT_H2
    assert sorted(results) == list(range(12))
    assert all(same for same, _version in results.values())
    assert {version for _same, version in results.values()} == {pycurl.CURL_HTTP_VERSION_2_0}


# ================================================================ 배압


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_a_stream_nobody_reads_pauses_alone_and_resumes_when_read(
    needs_h2: None,
    certificate: tuple[Path, Path],
    pools: Callable[..., CurlMultiplexPool],
    first_answer: float,
) -> None:
    """한 스트림을 안 읽으면 그 스트림만 멈추고 다른 스트림은 끝나며, 읽으면 이어 받아야 한다.

    high_water=256KB, low_water=64KB, stall_seconds=0.5, timeout=1, 본문 2MB 스트림 4개.
    스트림 0은 2초 동안 읽지 않음, 1 ~ 3은 바로 읽음. 서버의 첫 답이 0초 · 0.7초 뒤이고, 그 답을 받은
    연결에서 잼
    -> 1 ~ 3 끝남, 스트림 0 버퍼 최고치 ≤ 512KB, 연결 바꿈 0번, 스트림 0을 읽으면 바이트 일치
    """
    high = 256 * 1024
    pool = pools(high_water=high, low_water=64 * 1024)
    size = 2 << 20
    with _serve(certificate, size=size, h2_delay=first_answer) as server:
        pool.get(server.url("/status/200"), timeout=FINISH)
        pool.stall_seconds = 0.5  # 첫 답을 기다린 시간은 멎음으로 세지 않는다
        idle = pool.get(server.url(), stream=True, timeout=1)
        assert isinstance(idle, MultiplexResponse)
        others: dict[int, bool] = {}

        def fetch(n: int) -> None:
            others[n] = _read(pool.get(server.url(), stream=True, timeout=1)) == pattern_bytes(
                0, size - 1
            )

        stuck = _in_threads(3, fetch)
        time.sleep(2.0)  # 일시정지 스트림이 멎음 판정(0.5초) · 읽기 시간 제한(1초)을 넘게 둔다
        peak = idle.peak_buffered
        late: list[bytes] = []
        reader = threading.Thread(target=lambda: late.append(_read(idle)), daemon=True)
        reader.start()
        reader.join(FINISH)

    assert stuck == []
    assert others == {0: True, 1: True, 2: True}
    assert peak <= 2 * high
    assert pool.replacements == 0
    assert not reader.is_alive()
    assert late == [pattern_bytes(0, size - 1)]


def test_reading_chunks_larger_than_the_high_water_mark_does_not_stall(
    needs_h2: None, certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """높은 수위보다 큰 조각으로 읽어도 스트림이 멈추지 않고 끝나야 한다.

    high_water=256KB, low_water=64KB, 본문 2MB를 iter_content(1MB)로 읽음
    -> 15초 안에 끝남, 조각 [1MB, 1MB], 바이트 일치
    """
    pool = pools(high_water=256 * 1024, low_water=64 * 1024)
    size = 2 << 20
    pieces: list[bytes] = []
    with _serve(certificate, size=size) as server:
        response = pool.get(server.url(), stream=True, timeout=5)
        reader = threading.Thread(
            target=lambda: pieces.extend(response.iter_content(1 << 20)), daemon=True
        )
        reader.start()
        reader.join(FINISH)
        finished = not reader.is_alive()
        pool.close()  # 멈춘 채면 읽기 스레드를 풀어 준다

    assert finished
    assert [len(piece) for piece in pieces] == [1 << 20, 1 << 20]
    assert b"".join(pieces) == pattern_bytes(0, size - 1)


PIECE = 16384  # libcurl이 쓰기 콜백 한 번에 넘기는 조각 크기(바이트) — CURL_MAX_WRITE_SIZE 기본값


def _feed_before_the_reader_wakes(
    pool: CurlMultiplexPool, chunk_size: int, limit: int
) -> tuple[int | None, int, bool]:
    """작업자가 iter_content(chunk_size)로 기다릴 때, 작업자가 깨기 전에 조각을 limit바이트까지 넣는다.

    I/O 스레드 대신 테스트가 쓰기 콜백(``_on_body``)을 부른다. 콜백 내내 응답의 ``_cond``를 쥐어
    작업자가 알림을 받고도 깨지 못한 사이를 만든다. 일시정지를 돌려받으면 멈춘다.

    Returns:
        (일시정지를 돌려받기 전까지 넣은 바이트 · 못 받았으면 None, 그때 버퍼 바이트, 작업자가 조각을 받음)
    """
    response = MultiplexResponse(pool, pycurl.Curl(), "https://127.0.0.1/blob", probe=False)
    pieces: list[bytes] = []
    reader = threading.Thread(
        target=lambda: pieces.append(next(response.iter_content(chunk_size))), daemon=True
    )
    reader.start()
    deadline = time.monotonic() + FINISH
    while response._want != chunk_size and time.monotonic() < deadline:
        time.sleep(0.01)
    assert response._want == chunk_size
    paused_after: int | None = None
    fed = 0
    with response._cond:
        while fed < limit:
            if response._on_body(b"x" * PIECE) is not None:
                paused_after = fed
                break
            fed += PIECE
        buffered = response._buffered
    reader.join(FINISH)
    response.close()
    return paused_after, buffered, pieces == [b"x" * chunk_size]


def test_pieces_arriving_before_the_reader_wakes_stop_at_the_high_water_mark(
    pools: Callable[..., CurlMultiplexPool],
) -> None:
    """작업자가 알림을 받고 깨기 전에 조각이 계속 오면 버퍼가 높은 수위에서 멈춰야 한다.

    high_water=256KB, 작업자는 iter_content(8KB)로 기다림. 작업자가 깨기 전에 16KB 조각을 2MB까지 넣음
    -> 256KB를 넣은 뒤 일시정지, 버퍼 256KB, 작업자는 8KB를 받음
    """
    high = 256 * 1024
    pool = pools(high_water=high, low_water=64 * 1024)

    paused_after, buffered, delivered = _feed_before_the_reader_wakes(pool, CHUNK, 2 << 20)

    assert paused_after == high
    assert buffered == high
    assert delivered


def test_pieces_for_a_reader_wanting_more_than_the_high_water_mark_stop_at_its_chunk(
    pools: Callable[..., CurlMultiplexPool],
) -> None:
    """작업자가 높은 수위보다 큰 조각을 기다리면 버퍼가 그 조각만큼 찬 뒤에 멈춰야 한다.

    high_water=256KB, 작업자는 iter_content(1MB)로 기다림. 작업자가 깨기 전에 16KB 조각을 2MB까지 넣음
    -> 1MB를 넣은 뒤 일시정지, 버퍼 1MB, 작업자는 1MB를 받음
    """
    pool = pools(high_water=256 * 1024, low_water=64 * 1024)

    paused_after, buffered, delivered = _feed_before_the_reader_wakes(pool, 1 << 20, 2 << 20)

    assert paused_after == 1 << 20
    assert buffered == 1 << 20
    assert delivered


# ================================================================ HTTP/1.1 판정


def test_an_http1_only_server_sends_later_requests_through_thread_transports(
    certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """서버가 HTTP/1.1만 하면 판정이 h1이고 그 뒤 요청은 스레드마다 연결로 가야 한다.

    ALPN http/1.1만 내는 서버. 첫 GET 1번 뒤 작업자 4개가 동시에 범위 GET
    -> 판정 h1, 뒤 4개 응답은 CurlResponse(풀 응답 아님), 서버가 본 연결 1 + 4개, 바이트 일치
    """
    pool = pools()
    size = 4 * 65536
    with _serve(certificate, h2=False, size=size) as server:
        first = pool.get(server.url(), timeout=5)
        kinds: dict[int, tuple[type, bool]] = {}

        def fetch(n: int) -> None:
            lo, hi = n * 65536, (n + 1) * 65536 - 1
            response = pool.get(
                server.url(), headers={"Range": f"bytes={lo}-{hi}"}, stream=True, timeout=5
            )
            kinds[n] = (type(response), _read(response) == pattern_bytes(lo, hi))

        stuck = _in_threads(4, fetch)
        connections = list(server.log.connections)

    assert first.content == pattern_bytes(0, size - 1)
    assert pool.verdict == VERDICT_H1
    assert stuck == []
    assert sorted(kinds) == list(range(4))
    assert {kind for kind, _same in kinds.values()} == {CurlResponse}
    assert all(same for _kind, same in kinds.values())
    assert connections == ["http/1.1"] * 5


class _GatedCommands:
    """I/O 스레드가 gate가 열리기 전에는 명령을 못 꺼내게 하는 명령 큐."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self._queue: queue.SimpleQueue[tuple[str, object]] = queue.SimpleQueue()

    def put(self, command: tuple[str, object]) -> None:
        self._queue.put(command)

    def get_nowait(self) -> tuple[str, object]:
        if not self.gate.is_set():
            raise queue.Empty
        return self._queue.get_nowait()


def test_a_first_request_cancelled_before_it_is_sent_lets_the_next_request_judge(
    certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """판정할 첫 요청이 I/O 스레드에 넘어가기 전에 취소되면 다음 요청이 판정을 맡아야 한다.

    I/O 스레드의 명령 꺼내기를 막은 채 첫 GET을 중지 취소, 그 뒤 막음을 풀고 두 번째 GET
    (ALPN http/1.1만 내는 서버)
    -> 첫 GET은 TransferCancelled(stop), 두 번째 GET은 15초 안에 200, 판정 h1
    """
    pool = pools()
    commands = _GatedCommands()
    pool._commands = commands  # type: ignore[assignment]
    first: list[BaseException] = []
    second: list[int] = []
    watches: list[transport_module.TransferWatch] = []
    with _serve(certificate, h2=False, size=65536) as server:

        def first_get() -> None:
            with transport_module.watching() as watch:
                watches.append(watch)
                try:
                    pool.get(server.url(), timeout=5)
                except BaseException as exc:  # noqa: BLE001 — 테스트가 예외를 본다
                    first.append(exc)

        cancelled = threading.Thread(target=first_get, daemon=True)
        cancelled.start()
        time.sleep(0.3)  # 첫 GET이 명령을 넣고 응답 머리를 기다리게 둔다
        watches[0].cancel(CANCEL_STOP)
        cancelled.join(FINISH)
        commands.gate.set()
        later = threading.Thread(
            target=lambda: second.append(pool.get(server.url(), timeout=5).status_code),
            daemon=True,
        )
        later.start()
        later.join(FINISH)
        judged = not later.is_alive()

    assert len(first) == 1
    assert isinstance(first[0], TransferCancelled)
    assert first[0].reason == CANCEL_STOP
    assert judged
    assert second == [200]
    assert pool.verdict == VERDICT_H1


# ================================================================ 연결 멎음


@pytest.mark.parametrize("first_answer", [0.0, POOL_LATE_ANSWER])
def test_a_stalled_connection_is_replaced_and_streams_resume_on_the_new_one(
    needs_h2: None,
    monkeypatch: pytest.MonkeyPatch,
    certificate: tuple[Path, Path],
    pools: Callable[..., CurlMultiplexPool],
    first_answer: float,
) -> None:
    """연결 전체가 멎으면 새 연결로 바꾸고 스트림이 멎음 취소로 끝나 이어 받아야 한다.

    stall_seconds=1, 본문 4MB를 1MB 범위 4개로. 서버의 첫 연결이 1MB 보낸 뒤 멈춤.
    작업자는 TransferCancelled면 받은 곳부터 Range로 다시 요청. 연결마다 첫 답이 0초 · 1.3초 뒤이고,
    답을 받은 연결에서만 멎음을 판정함 (#895)
    -> 연결 바꿈 1번, 서버가 본 연결 ["h2", "h2"], 끊긴 예외는 모두 TransferCancelled(stall),
       범위마다 바이트 일치
    """
    judge = CurlMultiplexPool._watch_stall

    def judge_answered(pool: CurlMultiplexPool) -> None:
        if pool._answered:  # 첫 답을 기다린 시간은 멎음으로 세지 않는다 — 바꾼 연결도 늦게 답한다
            judge(pool)

    monkeypatch.setattr(CurlMultiplexPool, "_watch_stall", judge_answered)
    part = 1 << 20
    pool = pools(stall_seconds=POOL_STALL)
    cuts: list[BaseException] = []
    results: dict[int, bool] = {}
    with _serve(certificate, size=4 * part, stall_after=part, h2_delay=first_answer) as server:

        def fetch(n: int) -> None:
            first, last = n * part, (n + 1) * part - 1
            received = bytearray()
            while len(received) < part:
                offset = first + len(received)
                response = pool.get(
                    server.url(),
                    headers={"Range": f"bytes={offset}-{last}"},
                    stream=True,
                    timeout=5,
                )
                try:
                    for chunk in response.iter_content(CHUNK):
                        received.extend(chunk)
                except requests.RequestException as exc:
                    cuts.append(exc)
                    if len(cuts) > 20:
                        return
            results[n] = bytes(received) == pattern_bytes(first, last)

        stuck = _in_threads(4, fetch)
        connections = list(server.log.connections)

    assert stuck == []
    assert pool.replacements == 1
    assert connections == ["h2", "h2"]
    assert cuts
    assert all(isinstance(cut, TransferCancelled) and cut.reason == CANCEL_STALL for cut in cuts)
    assert results == {0: True, 1: True, 2: True, 3: True}


# ================================================================ 취소 · 닫기 · 멎은 시간


def _hold_in_thread(
    pool: CurlMultiplexPool, url: str
) -> tuple[threading.Thread, list[BaseException], list[transport_module.TransferWatch]]:
    """감시를 건 스레드에서 멈춘 스트림(/hold)을 읽기 시작한다."""
    errors: list[BaseException] = []
    watches: list[transport_module.TransferWatch] = []
    started = threading.Event()

    def run() -> None:
        with transport_module.watching() as watch:
            watches.append(watch)
            try:
                response = pool.get(url, stream=True, timeout=30)
                started.set()
                _read(response)
            except BaseException as exc:  # noqa: BLE001 — 테스트가 예외를 본다
                errors.append(exc)
            finally:
                started.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert started.wait(FINISH)
    time.sleep(0.3)  # 작업자가 본문 대기에 들어가게 둔다
    return thread, errors, watches


def test_a_stop_cancel_returns_the_waiting_worker_at_once(
    needs_h2: None, certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """본문을 기다리는 중에 중지 취소를 걸면 작업자가 1초 안에 TransferCancelled로 돌아와야 한다.

    /hold(머리와 16KB 뒤 멈춤)를 읽는 중 watch.cancel(CANCEL_STOP), 뒤이어 pool.close()
    -> 1초 안에 TransferCancelled(stop), 닫은 뒤 I/O 스레드 끝남
    """
    pool = pools()
    with _serve(certificate) as server:
        thread, errors, watches = _hold_in_thread(pool, server.url("/hold"))
        watches[0].cancel(CANCEL_STOP)
        thread.join(CANCEL_RETURN)
        returned = not thread.is_alive()
        pool.close()

    assert returned
    assert len(errors) == 1
    assert isinstance(errors[0], TransferCancelled)
    assert errors[0].reason == CANCEL_STOP
    assert not pool.running


def test_closing_the_pool_ends_a_waiting_stream_as_a_stop_cancel(
    needs_h2: None, certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """본문을 기다리는 중에 풀을 닫으면 그 스트림이 중지 취소로 끝나야 한다.

    /hold를 읽는 중 pool.close()
    -> 작업자가 1초 안에 TransferCancelled(stop), I/O 스레드 끝남, 그 뒤 GET은 ConnectionError
    """
    pool = pools()
    with _serve(certificate) as server:
        thread, errors, _watches = _hold_in_thread(pool, server.url("/hold"))
        pool.close()
        thread.join(CANCEL_RETURN)
        returned = not thread.is_alive()
        with pytest.raises(requests.ConnectionError):
            pool.get(server.url(), timeout=5)

    assert returned
    assert len(errors) == 1
    assert isinstance(errors[0], TransferCancelled)
    assert errors[0].reason == CANCEL_STOP
    assert not pool.running


def test_draining_a_paused_stream_after_close_ends_as_a_stop_cancel(
    needs_h2: None, certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """배압으로 멈춘 스트림을 풀을 닫은 뒤 읽으면 남은 버퍼를 내주고 중지 취소로 끝나야 한다.

    high_water=256KB, low_water=64KB, 본문 2MB 스트림을 읽지 않아 멈춤 → pool.close() →
    iter_content(8KB)로 끝까지 읽음
    -> 닫기 전 스트림 일시정지 · 버퍼 ≥ 256KB, 받은 바이트는 본문 앞부분과 일치,
       끝은 TransferCancelled(stop) (ConnectionError 아님)
    """
    high = 256 * 1024
    pool = pools(high_water=high, low_water=64 * 1024)
    size = 2 << 20
    with _serve(certificate, size=size) as server:
        paused = pool.get(server.url(), stream=True, timeout=5)
        assert isinstance(paused, MultiplexResponse)
        deadline = time.monotonic() + FINISH
        while not paused._paused and time.monotonic() < deadline:
            time.sleep(0.05)
        assert paused._paused
        assert paused.peak_buffered >= high
        pool.close()
        received: list[bytes] = []
        with pytest.raises(TransferCancelled) as raised:
            for piece in paused.iter_content(CHUNK):
                received.append(piece)

    assert raised.value.reason == CANCEL_STOP
    body = b"".join(received)
    assert len(body) >= high
    assert body == pattern_bytes(0, len(body) - 1)


@pytest.mark.parametrize("first_answer", [0.0, LATE_ANSWER])
def test_a_trickling_stream_is_never_seen_as_stalled(
    needs_h2: None,
    certificate: tuple[Path, Path],
    pools: Callable[..., CurlMultiplexPool],
    first_answer: float,
) -> None:
    """바이트가 느리게라도 오면 엔진의 멎음 판정이 그 스트림을 취소하지 않아야 한다.

    /trickle: 1KB씩 0.2초마다, 본문 16KB(조각 8KB를 채우는 데 1.6초).
    감시 스레드가 0.05초마다 cancel_if_stalled(0.5). 서버의 첫 답이 0초 · 0.7초 뒤이고, 그 답을 받은
    연결에서 잼
    -> 취소 0번, 본문 16KB 바이트 일치
    """
    pool = pools()
    size = 16 * 1024
    cancelled: list[bool] = []
    body: list[bytes] = []
    with _serve(
        certificate, size=size, trickle_bytes=1024, trickle_gap=0.2, h2_delay=first_answer
    ) as server:
        # 감시를 걸기 전에 받는다 — 첫 답을 기다린 시간은 멎음으로 세지 않는다
        pool.get(server.url("/status/200"), timeout=FINISH)
        with transport_module.watching() as watch:
            done = threading.Event()

            def monitor() -> None:
                while not done.is_set():
                    if watch.cancel_if_stalled(0.5):
                        cancelled.append(True)
                    time.sleep(0.05)

            watcher = threading.Thread(target=monitor, daemon=True)
            watcher.start()
            try:
                body.append(_read(pool.get(server.url("/trickle"), stream=True, timeout=5)))
            finally:
                done.set()
                watcher.join(FINISH)

    assert cancelled == []
    assert body == [pattern_bytes(0, size - 1)]


# ================================================================ 오류 · 리다이렉트 · 프록시


@pytest.mark.parametrize("code", [404, 503])
def test_an_error_status_raises_the_same_http_error_as_the_thread_transport(
    needs_h2: None,
    certificate: tuple[Path, Path],
    pools: Callable[..., CurlMultiplexPool],
    code: int,
) -> None:
    """HTTP/2 응답이 4xx · 5xx면 raise_for_status가 그 상태의 HTTPError를 던져야 한다.

    /status/404 · /status/503
    -> requests.HTTPError, response.status_code가 그 코드
    """
    pool = pools()
    with _serve(certificate) as server:
        response = pool.get(server.url(f"/status/{code}"), stream=True, timeout=5)
        with pytest.raises(requests.HTTPError) as caught:
            response.raise_for_status()

    assert caught.value.response.status_code == code


def test_a_refused_connection_raises_link_down_like_the_thread_transport(
    pools: Callable[..., CurlMultiplexPool],
) -> None:
    """연결이 거부되면 풀도 스레드 전송과 같은 LinkDownError를 던지고, 다음 요청도 그래야 한다.

    아무도 듣지 않는 루프백 포트로 풀 GET 2번 · CurlTransport GET 1번
    -> 셋 모두 LinkDownError, 판정은 아직 없음
    """
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    url = f"https://127.0.0.1:{probe.getsockname()[1]}/blob"
    probe.close()
    pool = pools()
    errors = []
    for get in (pool.get, pool.get, CurlTransport().get):
        with pytest.raises(requests.ConnectionError) as caught:
            get(url, timeout=5)
        errors.append(type(caught.value))

    assert errors == [LinkDownError] * 3
    assert pool.verdict is None


def test_an_untrusted_certificate_raises_the_same_ssl_error_as_the_thread_transport(
    certificate: tuple[Path, Path],
    pools: Callable[..., CurlMultiplexPool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """서버 인증서를 믿을 수 없으면 풀도 스레드 전송과 같은 SSLError를 던져야 한다.

    REQUESTS_CA_BUNDLE · CURL_CA_BUNDLE 없음(certifi) · 자기 서명 인증서 서버
    -> 풀 · CurlTransport 모두 requests.exceptions.SSLError
    """
    monkeypatch.delenv("REQUESTS_CA_BUNDLE")
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    pool = pools()
    errors = []
    with _serve(certificate, h2=False) as server:
        for get in (pool.get, CurlTransport().get):
            with pytest.raises(requests.RequestException) as caught:
                get(server.url(), timeout=5)
            errors.append(type(caught.value))

    assert errors == [requests.exceptions.SSLError] * 2


def test_a_redirect_is_followed_and_reports_the_final_address(
    needs_h2: None, certificate: tuple[Path, Path], pools: Callable[..., CurlMultiplexPool]
) -> None:
    """HTTP/2 응답이 302면 따라가서 최종 주소와 본문을 내야 한다.

    /redirect -> 302 Location /blob (본문 64KB)
    -> 200, url이 /blob, 본문 일치
    """
    pool = pools()
    size = 65536
    with _serve(certificate, size=size) as server:
        response = pool.get(server.url("/redirect"), timeout=5)

    assert response.status_code == 200
    assert response.url == server.url("/blob")  # type: ignore[attr-defined]
    assert response.content == pattern_bytes(0, size - 1)


def test_requests_go_through_the_proxy_from_the_environment(
    pools: Callable[..., CurlMultiplexPool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP_PROXY가 있으면 풀의 요청도 그 프록시로 가야 한다.

    HTTP_PROXY=루프백 프록시, 대상은 아무도 듣지 않는 포트의 http 주소
    -> 본문을 받음, 프록시가 받은 요청 줄이 대상의 절대 주소
    """
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    target = f"http://127.0.0.1:{probe.getsockname()[1]}/video.mp4"
    probe.close()
    for name in ("NO_PROXY", "no_proxy", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    body = b"proxied body"
    pool = pools()
    with scripted_server(lambda request: Reply(body=body)) as proxy:
        monkeypatch.setenv("HTTP_PROXY", proxy.url(""))
        response = pool.get(target, timeout=5)
        seen = proxy.seen()

    assert response.content == body
    assert [request.target for request in seen] == [target]
