"""전송 벤치마크의 받는 쪽 — 별 프로세스로 돌아 세그먼트를 받고 측정값을 JSON 한 줄로 낸다 (#396).

전송 벤치마크(``tests/bench/engine/test_transport_bench.py``)가 띄운다. pytest 프로세스 밖에서 도는
까닭: 테스트 네트워크 가드(``tests/conftest.py``)는 requests 전송을 루프백까지 막고 옵트아웃을 두지
않는다. 받는 쪽을 따로 띄우면 가드를 그대로 두고, 받는 쪽 CPU 시간도 pytest 몫과 섞이지 않는다.
이 프로세스는 받은 주소(루프백 서버) 말고는 아무 데도 요청하지 않고 파일도 쓰지 않는다.

작업자 N개가 받기 모듈과 같은 이음매(``get_thread_session``)로 ``get(stream=True)`` ·
``iter_content(8192)``를 부른다 — m3u8 받기 루프와 같은 호출이다.

실행: ``python -m tests.support.transport_bench_client <주소> <판> <작업자 수> <요청 수> <본문 바이트>``
— 인증서는 환경 변수 ``REQUESTS_CA_BUNDLE``로 받는다.
"""

import json
import os
import statistics
import sys
import threading
import time

from core.engine import session as requests_sessions
from core.engine import transport

CHUNK = 8192  # m3u8 받기 루프의 iter_content 조각(바이트)
REQUEST_TIMEOUT = 20  # 요청 한 번의 시간 제한(초) — 받기 모듈의 값과 같은 자리
# 옵션 판 → 더 거는 libcurl 옵션(pycurl 이름, 값)
OPTIONS: dict[str, tuple[str, int]] = {
    "buf64k": ("BUFFERSIZE", 64 * 1024),
    "buf512k": ("BUFFERSIZE", 512 * 1024),
    "nodelay": ("TCP_NODELAY", 1),
    "keepalive": ("TCP_KEEPALIVE", 1),
}
VARIANTS = ("requests", "curl", "curl+waitfix", *(f"curl+{name}" for name in OPTIONS))
_CURL_TIMES = ("namelookup", "connect", "appconnect", "starttransfer", "total")  # libcurl 시간 칸


class _MultiProxy:
    """multi handle을 감싸 easy handle을 붙일 때 옵션을 더 걸거나, 소켓 대기를 줄인다.

    ``waitfix``는 고침 후보를 흉내 낸다 — 전송의 대기 루프가 소켓을 기다리기 전에 libcurl이 정한
    다음 호출 시각(``timeout``)을 보고, 0이면 기다리지 않고 바로 돌아오며, 그보다 길게 기다리지
    않는다. 제품의 대기 루프는 소켓만 ``_PUMP_WAIT_SECONDS``까지 기다린다.
    """

    def __init__(self, multi: object, option: tuple[int, int] | None, waitfix: bool) -> None:
        self._multi = multi
        self._option = option
        self._waitfix = waitfix

    def __getattr__(self, name: str) -> object:
        return getattr(self._multi, name)

    def add_handle(self, easy: object) -> None:
        """옵션을 건 뒤 multi handle에 붙인다."""
        if self._option is not None:
            easy.setopt(*self._option)
        self._multi.add_handle(easy)

    def select(self, seconds: float) -> int:
        """소켓을 기다린다 — waitfix면 libcurl이 정한 다음 호출 시각을 넘기지 않는다."""
        if self._waitfix:
            remaining = self._multi.timeout()
            if remaining == 0:
                return 0
            if remaining > 0:
                seconds = min(seconds, remaining / 1000)
        return self._multi.select(seconds)


def install_variant(variant: str) -> None:
    """판대로 전송을 고른다 — requests는 환경 변수, curl+는 multi handle 감싸기."""
    if variant == "requests":
        os.environ[transport.TRANSPORT_ENV] = transport.REQUESTS_TRANSPORT
        return
    os.environ.pop(transport.TRANSPORT_ENV, None)
    if variant == "curl":
        return
    import pycurl

    name = variant.removeprefix("curl+")
    option = None
    if name in OPTIONS:
        option_name, value = OPTIONS[name]
        option = (getattr(pycurl, option_name), value)
    elif name != "waitfix":
        raise SystemExit(f"모르는 판: {variant}")
    waitfix = name == "waitfix"
    original = transport.CurlTransport.__init__

    def init(self: transport.CurlTransport) -> None:
        original(self)
        self._multi = _MultiProxy(self._multi, option, waitfix)

    transport.CurlTransport.__init__ = init


def record_curl_times(rows: list[dict]) -> None:
    """끝난 pycurl 전송마다 libcurl 시간 칸과 새 연결 수를 rows에 남긴다."""
    import pycurl

    original = transport.CurlResponse._finish
    infos = {
        "namelookup": pycurl.NAMELOOKUP_TIME,
        "connect": pycurl.CONNECT_TIME,
        "appconnect": pycurl.APPCONNECT_TIME,
        "starttransfer": pycurl.STARTTRANSFER_TIME,
        "total": pycurl.TOTAL_TIME,
    }
    lock = threading.Lock()

    def finish(self: transport.CurlResponse, code: int, message: str) -> None:
        easy = self._easy
        if easy is not None and not code:
            row = {key: easy.getinfo(info) for key, info in infos.items()}
            row["new_connections"] = easy.getinfo(pycurl.NUM_CONNECTS)
            with lock:
                rows.append(row)
        original(self, code, message)

    transport.CurlResponse._finish = finish


def _requests_connections(url: str) -> int:
    """이 스레드 requests 세션이 그 주소로 맺은 연결 수."""
    adapter = requests_sessions.get_thread_session().get_adapter(url)
    pools = adapter.poolmanager.pools
    return sum(pools[key].num_connections for key in pools.keys())


def run(url: str, variant: str, workers: int, count: int, size: int) -> dict:
    """작업자 workers개가 count번 받고 측정값을 돌려준다. 받은 바이트가 size와 다르면 실패한다."""
    install_variant(variant)
    use_requests = variant == "requests"
    curl_rows: list[dict] = []
    if not use_requests:
        record_curl_times(curl_rows)
    lock = threading.Lock()
    left = [count]
    times: list[tuple[float, float]] = []
    received: list[int] = []
    connections: list[int] = []
    errors: list[BaseException] = []

    def work() -> None:
        try:
            while True:
                with lock:
                    if left[0] <= 0:
                        break
                    left[0] -= 1
                start = time.perf_counter()
                session = transport.get_thread_session()
                response = session.get(url, stream=True, timeout=REQUEST_TIMEOUT)
                headers_at = time.perf_counter()
                total = 0
                for chunk in response.iter_content(chunk_size=CHUNK):
                    total += len(chunk)
                done = time.perf_counter()
                with lock:
                    times.append((headers_at - start, done - start))
                    received.append(total)
            if use_requests:
                connections.append(_requests_connections(url))
        except BaseException as exc:  # noqa: BLE001 — 작업자의 예외를 본 스레드에서 알린다
            errors.append(exc)

    cpu = time.process_time()
    wall = time.perf_counter()
    threads = [threading.Thread(target=work) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = time.perf_counter() - wall
    cpu = time.process_time() - cpu
    if errors:
        raise SystemExit(f"받기 실패: {errors[0]!r}")
    if received != [size] * count:
        raise SystemExit(f"받은 바이트가 다름: {sorted(set(received))}")
    result: dict = {
        "mb_s": round(count * size / wall / 1e6, 2),
        "cpu_s": round(cpu, 3),
        "headers_ms": round(statistics.median(t[0] for t in times) * 1000, 2),
        "request_ms": round(statistics.median(t[1] for t in times) * 1000, 2),
    }
    if use_requests:
        result["new_connections"] = sum(connections)
    else:
        for key in _CURL_TIMES:
            middle = statistics.median(row[key] for row in curl_rows)
            result[f"curl_{key}_ms"] = round(middle * 1000, 2)
        result["new_connections"] = sum(row["new_connections"] for row in curl_rows)
    return result


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    url, variant = sys.argv[1], sys.argv[2]
    workers, count, size = (int(value) for value in sys.argv[3:6])
    print(json.dumps(run(url, variant, workers, count, size)))
