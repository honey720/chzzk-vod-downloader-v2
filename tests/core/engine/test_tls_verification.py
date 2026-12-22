"""다운로드 전송의 서버 인증서 확인 — 해지 조회 끔 · 체인 · 호스트 이름 (#847).

스레드별 전송(``CurlTransport``)과 HTTP/2 풀(``CurlMultiplexPool``)을 루프백 HTTPS 서버에 붙여 잰다.
해지 조회의 동작은 Windows(Schannel)에서만 달라지므로, 옵션 값은 모든 OS에서 따로 잰다.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import pycurl
import pytest
import requests

from core.engine.multiplex import CurlMultiplexPool
from core.engine.transport import CurlTransport, TransportResponse, configure_easy
from tests.support.h2_server import H2TestServer
from tests.support.scripted_server import isolate_loopback
from tests.support.tls_segment_server import make_issued_certificate

SIZE = 1000  # 서버 본문 크기(바이트)

Get = Callable[..., TransportResponse]


class _OptionLog:
    """easy handle 자리에 넣어 정한 옵션을 정한 차례대로 적는다."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, object]] = []

    def setopt(self, option: int, value: object) -> None:
        self.calls.append((option, value))

    def values(self, option: int) -> list[object]:
        """option에 정한 값 전부."""
        return [value for name, value in self.calls if name == option]


@pytest.fixture(scope="module")
def issued(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    """테스트 CA 인증서 · 그 CA가 서명한 서버 인증서 · 서버 키."""
    return make_issued_certificate(tmp_path_factory.mktemp("issued"))


@pytest.fixture(autouse=True)
def _trust_test_ca(monkeypatch: pytest.MonkeyPatch, issued: tuple[Path, Path, Path]) -> None:
    """프록시 없이 루프백에 닿고, 테스트 CA를 믿게 한다."""
    isolate_loopback(monkeypatch)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(issued[0]))


@pytest.fixture(params=["thread", "pool"])
def get(request: pytest.FixtureRequest) -> Iterator[Get]:
    """스레드별 전송과 HTTP/2 풀의 GET을 차례로 준다."""
    if request.param == "thread":
        yield CurlTransport().get
        return
    pool = CurlMultiplexPool()
    yield pool.get
    pool.close()


@pytest.fixture
def server(issued: tuple[Path, Path, Path]) -> Iterator[H2TestServer]:
    """테스트 CA가 서명한 인증서를 쓰는 HTTP/1.1 HTTPS 서버."""
    with H2TestServer(issued[1], issued[2], h2=False, size=SIZE) as running:
        yield running


@pytest.mark.parametrize("option", ["SSL_OPTIONS", "PROXY_SSL_OPTIONS"])
def test_revocation_lookup_is_off_for_the_server_and_the_proxy(option: str) -> None:
    """요청 옵션을 정하면 서버 · 프록시 TLS 모두 해지 조회 끔 비트가 켜져야 한다.

    configure_easy(https 주소)
    -> SSL_OPTIONS · PROXY_SSL_OPTIONS를 한 번씩 정함, 값에 SSLOPT_NO_REVOKE 있음
    """
    easy = _OptionLog()

    configure_easy(easy, "https://127.0.0.1/", None, 5, head=False, encoding="")  # type: ignore[arg-type]

    values = easy.values(getattr(pycurl, option))
    assert len(values) == 1
    assert values[0] & pycurl.SSLOPT_NO_REVOKE  # type: ignore[operator]


def test_a_certificate_without_revocation_information_is_accepted(
    get: Get, server: H2TestServer
) -> None:
    """체인 · 호스트 이름이 맞고 해지 상태만 알 수 없는 인증서면 연결돼야 한다.

    해지 목록 주소가 없는 CA 서명 인증서, CA를 믿음
    -> 200, 본문 1000바이트(Windows에서 해지를 조회하면 SSLError)
    """
    response = get(server.url(), timeout=5)

    assert response.status_code == 200
    assert len(response.content) == SIZE


def test_a_certificate_from_an_unknown_issuer_is_rejected(
    get: Get, server: H2TestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """서버 인증서를 서명한 CA를 믿지 않으면 SSLError여야 한다.

    REQUESTS_CA_BUNDLE · CURL_CA_BUNDLE 없음(certifi), 테스트 CA가 서명한 인증서
    -> requests.exceptions.SSLError
    """
    monkeypatch.delenv("REQUESTS_CA_BUNDLE")
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)

    with pytest.raises(requests.exceptions.SSLError):
        get(server.url(), timeout=5)


def test_a_certificate_for_another_host_is_rejected(get: Get, server: H2TestServer) -> None:
    """체인은 맞고 인증서의 호스트 이름이 주소와 다르면 SSLError여야 한다.

    인증서 이름 127.0.0.1, 주소 https://localhost:<포트>
    -> requests.exceptions.SSLError
    """
    with pytest.raises(requests.exceptions.SSLError):
        get(f"https://localhost:{server.port}/blob", timeout=5)
