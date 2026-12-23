"""받기 루프가 본문을 읽는 조각의 크기 (#877).

빠른 연결은 큰 조각으로, 느린 연결은 조각이 차기를 기다리지 않고 받은 만큼 읽어야 한다. 루프백
서버에 두 pycurl 전송(HTTP/1.1 · HTTP/2 풀)을 붙이고 시간이 아니라 조각 크기로 잰다.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from core.engine.body_reader import CHUNK_BYTES, read_body
from core.engine.multiplex import CurlMultiplexPool
from core.engine.transport import CurlResponse, CurlTransport, TransportResponse
from tests.support.h2_server import H2TestServer, pattern_bytes
from tests.support.scripted_server import Reply, isolate_loopback, scripted_server
from tests.support.tls_segment_server import make_certificate

PROTOCOLS = ["http1", "http2"]
KB = 1024
LARGE = 64 * KB  # 빠른 연결에서 가장 큰 조각이 이보다 작으면 조각이 다시 작아진 것이다
SMALL = 8 * KB  # 조각을 키우기 전의 크기 — 느린 연결은 이 단위로 받는다


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """루프백 서버용 자기 서명 인증서 · 키."""
    return make_certificate(tmp_path_factory.mktemp("bodycert"))


@pytest.fixture(autouse=True)
def _trust_loopback(monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]) -> None:
    """프록시 없이 루프백에 닿고, 루프백 서버 인증서를 믿게 한다."""
    isolate_loopback(monkeypatch)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(certificate[0]))


@contextmanager
def _body(
    certificate: tuple[Path, Path], protocol: str, size: int, step: int, gap: float
) -> Iterator[TransportResponse]:
    """무늬 본문 size바이트의 응답을 연다. gap이 있으면 step바이트씩 그 간격(초)으로 온다."""
    if protocol == "http1":
        reply = Reply(body=pattern_bytes(0, size - 1), chunk=step, gap=gap)
        with scripted_server(lambda request: reply) as server:
            transport = CurlTransport()
            with transport.get(server.url(), stream=True, timeout=10) as response:
                yield response
        return
    pytest.importorskip("h2")
    options = {"size": size, "trickle_bytes": step, "trickle_gap": gap}
    with H2TestServer(*certificate, **options) as server:  # type: ignore[arg-type]
        pool = CurlMultiplexPool()
        try:
            path = "/trickle" if gap else "/blob"
            with pool.get(server.url(path), stream=True, timeout=10) as response:
                yield response
        finally:
            pool.close()


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_fast_body_is_read_in_large_pieces(certificate: tuple[Path, Path], protocol: str) -> None:
    """본문이 곧바로 오면 조각이 최대 크기로 와야 한다.

    본문 4MB + 100바이트를 쉬지 않고 보냄
    -> 바이트 일치, 가장 큰 조각 == CHUNK_BYTES(64KB 이상), 조각의 절반 넘게가 CHUNK_BYTES
    """
    size = (4 << 20) + 100
    with _body(certificate, protocol, size, 64 * KB, 0.0) as response:
        pieces = list(read_body(response))

    assert b"".join(pieces) == pattern_bytes(0, size - 1)
    sizes = [len(piece) for piece in pieces]
    assert max(sizes) == CHUNK_BYTES >= LARGE
    assert sizes.count(CHUNK_BYTES) > len(sizes) / 2


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_slow_body_is_handed_over_before_a_piece_fills(
    certificate: tuple[Path, Path], protocol: str
) -> None:
    """본문이 느리게 오면 조각이 차기 전에 받은 만큼 먼저 와야 한다.

    본문 48KB를 8KB씩 0.15초마다 보냄(약 53KB/s) — 조각이 차기를 기다리기만 하면 조각 1개다
    -> 바이트 일치, 조각 4개 이상
    """
    size = 48 * KB
    with _body(certificate, protocol, size, SMALL, 0.15) as response:
        pieces = list(read_body(response))

    assert b"".join(pieces) == pattern_bytes(0, size - 1)
    assert len(pieces) >= 4


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_trickle_is_not_split_below_the_early_size(
    certificate: tuple[Path, Path], protocol: str
) -> None:
    """본문이 아주 조금씩 오면 먼저 주는 조각도 최소 크기 이상이어야 한다.

    본문 20KB를 1KB씩 0.05초마다 보냄 — 8KB가 차는 데 약 0.4초
    -> 바이트 일치, 마지막을 뺀 조각이 모두 8KB 이상, 조각 2개 이상
    """
    size = 20 * KB
    with _body(certificate, protocol, size, KB, 0.05) as response:
        pieces = list(read_body(response))

    assert b"".join(pieces) == pattern_bytes(0, size - 1)
    assert len(pieces) >= 2
    assert min(len(piece) for piece in pieces[:-1]) >= SMALL


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_an_early_size_above_the_piece_size_loses_nothing(
    certificate: tuple[Path, Path], protocol: str
) -> None:
    """먼저 주는 크기를 조각보다 크게 정해도 조각이 차는 대로 본문이 끝까지 와야 한다.

    본문 20KB를 1KB씩 0.05초마다 보냄(약 1초), chunk_size=8KB, early=64KB
    -> 첫 조각은 전송이 끝나기 전에 옴, 바이트 일치, 조각 크기 [8192, 8192, 4096]
    """
    size = 20 * KB
    with _body(certificate, protocol, size, KB, 0.05) as response:
        assert isinstance(response, CurlResponse)
        body = response.iter_content(SMALL, early=LARGE)
        pieces = [next(body)]
        finished_early = response._done
        pieces += body

    assert b"".join(pieces) == pattern_bytes(0, size - 1)
    assert not finished_early
    assert [len(piece) for piece in pieces] == [SMALL, SMALL, size - 2 * SMALL]


def test_other_responses_are_read_in_the_early_size() -> None:
    """pycurl 응답이 아니면 조각이 다 차야 주므로 8KB씩 읽어야 한다.

    iter_content가 요청받은 크기를 적는 응답
    -> 적힌 크기 [8192]
    """
    asked: list[int] = []

    class Plain:
        def iter_content(self, chunk_size: int) -> Iterator[bytes]:
            asked.append(chunk_size)
            return iter([b"x"])

    assert list(read_body(Plain())) == [b"x"]  # type: ignore[arg-type]
    assert asked == [SMALL]
