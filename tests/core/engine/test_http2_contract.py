"""기존 엔진 · 소스 테스트를 HTTP/2를 켠 채로도 돌리는 계약 게이트 (#867).

끈 상태는 평소 실행이 잰다. 켠 상태는 여기서 파일마다 pytest를 따로 띄워 잰다 — 원래 테스트의 이름 ·
단언 · 픽스처를 건드리지 않는다. ``run()``으로 받기를 끝까지 도는 파일만 넣는다. CI의 실행 명령을 바꾸지
않고 OS 셋에서 두 상태가 모두 돈다.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from core.engine.http2_route import HTTP2_ENV
from core.engine.transport import TRANSPORT_ENV
from tests.support import http2_routes

ROOT = Path(__file__).resolve().parents[3]
LIMIT = 300  # 파일 하나의 한도(초) — 멈춘 실행이 CI 작업 시간을 다 쓰지 않게 한다


@pytest.mark.parametrize(
    "path",
    [
        "tests/core/engine/test_link_down_wait.py",
        "tests/core/engine/test_pause_accounting.py",
        "tests/core/engine/test_received_bytes.py",
        "tests/core/engine/test_retry_backoff.py",
        "tests/core/engine/test_stall_cancel.py",
        "tests/core/sources/test_file_downloader_run.py",
        "tests/core/sources/test_hls_aes_downloader.py",
        "tests/core/sources/test_m3u8_downloader_run.py",
    ],
)
def test_existing_engine_tests_pass_with_http2_switched_on(path: str) -> None:
    """HTTP/2를 켜고 기존 테스트 파일을 그대로 돌리면 모두 통과하고 풀이 실제로 열려야 한다.

    CVDV2_HTTP2=1로 그 파일만 도는 pytest
    -> 종료 코드 0, 통과 1개 이상, 연 HTTP/2 전송 1개 이상
    """
    # 바깥 pytest(xdist 워커)의 표시를 넘기지 않는다 — 안쪽 실행은 혼자 도는 실행이다
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", TRANSPORT_ENV))}
    env |= {HTTP2_ENV: "1", "PYTHONUTF8": "1"}
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    command += ["-p", http2_routes.__name__, path]

    done = subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=LIMIT
    )

    tail = done.stdout[-6000:] + done.stderr[-2000:]
    assert done.returncode == 0, tail
    assert re.search(r"\b[1-9]\d* passed", done.stdout), tail
    opened = re.search(rf"{http2_routes.LINE} (\d+)", done.stdout)
    assert opened is not None, tail
    assert int(opened[1]) >= 1, tail
