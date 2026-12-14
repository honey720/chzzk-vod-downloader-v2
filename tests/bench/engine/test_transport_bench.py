"""전송 벤치마크 — m3u8 경로 모양으로 세그먼트를 받아 requests 판과 pycurl 판을 나란히 잰다 (#396).

`CVDV2_BENCH=1`일 때만 돈다(`tests/conftest.py`). 루프백 HTTPS 서버(`tests.support.tls_segment_server`)와
받는 쪽(`tests.support.transport_bench_client`)을 각각 별 프로세스로 띄운다 — 받는 쪽 CPU 시간에 서버
몫이 섞이지 않고, 테스트 네트워크 가드를 건드리지 않는다.

판(variant, `transport_bench_client.VARIANTS`):

- `requests` — `CVDV2_HTTP_TRANSPORT=requests`
- `curl` — 제품 그대로
- `curl+<옵션>` — 제품에 libcurl 옵션 하나를 더 건다. 옵션마다 전후를 보려는 판이다
- `curl+busywait` — 고침 전 대기 루프(libcurl이 정한 다음 호출 시각을 보지 않고 소켓만 0.1초까지
  기다림)를 흉내 낸 대조군

링크(link):

- `open` — 속도 제한 없음 · 머리 전 쉼 없음(요청마다 드는 CPU · 대기 루프 비용이 드러난다)
- `cdn` — 연결 하나 8MB/s · 머리 전 30ms(CDN 한 연결 흉내)
- `part` — 10MB 본문 · `cdn`과 같은 속도(mp4 파트 흉내 — 요청 수가 적은 경로)

측정값(처리량 MB/s · 요청당 머리까지 · 끝까지 중앙값 ms · libcurl 시간 칸 중앙값 · 새 연결 수 · 받는 쪽
CPU 초)은 junit 속성 `bench`(JSON)로만 내보낸다. 단언은 받는 쪽이 성공(본문 전체를 받음)하고 새 연결
수가 작업자 수를 넘지 않는다는 불변 조건뿐이다. 판 사이 비교는 저장소 밖에서 한다.
"""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.support.tls_segment_server import make_certificate
from tests.support.transport_bench_client import VARIANTS

pytestmark = pytest.mark.filterwarnings(
    "ignore:record_property is incompatible:pytest.PytestWarning"
)

ROOT = Path(__file__).resolve().parents[3]  # 저장소 뿌리 — 서버 · 받는 쪽 모듈을 -m으로 띄우는 자리
REPS = int(os.environ.get("CVDV2_BENCH_REPS", "3"))  # 링크 · 판 · 작업자 수마다 반복 수
SEGMENT = 1_300_000  # m3u8 세그먼트 크기(바이트) — 1080p 세그먼트 실측 크기에 가깝다
PART = 10 * 1024 * 1024  # mp4 파트 크기(바이트)
LINKS = {  # 링크 → (본문 바이트, 연결 하나 속도 B/s(0은 제한 없음), 머리 전 쉼 초, 요청 수)
    "open": (SEGMENT, 0.0, 0.0, 240),
    "cdn": (SEGMENT, 8_000_000.0, 0.03, 160),
    "part": (PART, 8_000_000.0, 0.03, 32),
}
WORKERS = (4, 8, 12, 16)  # 고정 작업자 수
CLIENT_TIMEOUT = 300  # 받는 쪽 한 번의 시간 제한(초)


@contextmanager
def _server(directory: Path, size: int, pace: float, ttfb: float) -> Iterator[str]:
    cert, key = make_certificate(directory)
    args = [str(cert), str(key), str(size), str(pace), str(ttfb)]
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.support.tls_segment_server", *args],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        port = int(process.stdout.readline())
        yield f"https://127.0.0.1:{port}/seg.m4v"
    finally:
        process.kill()
        process.wait()


def _client(url: str, cert: Path, variant: str, workers: int, count: int, size: int) -> dict:
    env = {**os.environ, "REQUESTS_CA_BUNDLE": str(cert), "PYTHONIOENCODING": "utf-8"}
    env.pop("CVDV2_HTTP_TRANSPORT", None)
    args = [url, variant, str(workers), str(count), str(size)]
    done = subprocess.run(
        [sys.executable, "-m", "tests.support.transport_bench_client", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CLIENT_TIMEOUT,
        check=False,
    )
    assert done.returncode == 0, f"작업자 {workers}: {done.stderr[-2000:]}"
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("link", tuple(LINKS))
def test_bench_transport(
    record_property: Callable[[str, object], None],
    tmp_path: Path,
    link: str,
    variant: str,
) -> None:
    """작업자 4 · 8 · 12 · 16으로 받으면 모두 본문 전체를 받고 새 연결 수가 작업자 수 이하여야 한다.

    link=open · cdn · part, variant=requests · curl · curl+옵션
    -> 측정값 JSON(작업자 수마다 반복 REPS번)
    """
    size, pace, ttfb, count = LINKS[link]
    results: dict[str, list[dict]] = {}
    with _server(tmp_path, size, pace, ttfb) as url:
        cert = tmp_path / "segment-cert.pem"
        for workers in WORKERS:
            runs = [_client(url, cert, variant, workers, count, size) for _ in range(REPS)]
            for run in runs:
                assert run["new_connections"] <= workers
            results[str(workers)] = runs
    import pycurl

    record_property(
        "bench",
        json.dumps(
            {"link": link, "variant": variant, "libcurl": pycurl.version, "results": results},
            ensure_ascii=False,
            sort_keys=True,
        ),
    )
