"""기존 엔진 · 소스 테스트를 HTTP/2를 켠 채로도 돌리는 계약 게이트 (#867).

끈 상태는 평소 실행이 잰다. 켠 상태는 여기서 파일마다 pytest를 따로 띄워 잰다 — 원래 테스트의 이름 ·
단언 · 픽스처를 건드리지 않는다. ``run()``으로 받기를 끝까지 도는 파일만 넣는다. CI의 실행 명령을 바꾸지
않고 OS 셋에서 두 상태가 모두 돈다. HTTP/2로 실제로 받는 동작은 ``test_http2_route.py``가 잰다.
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


def _run_with_http2(
    path: str, basetemp: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """HTTP/2를 켜고 그 파일만 도는 pytest를 따로 띄운다.

    기본 임시 폴더에 접근하지 못하는 환경에서도 돌도록 바깥 테스트의 폴더를 넘긴다 (#852).

    Args:
        basetemp: 안쪽 pytest의 임시 폴더. 안쪽 pytest가 비우고 새로 만든다
        extra_env: 안쪽 pytest에만 더할 환경 변수
    """
    # 바깥 pytest(xdist 워커)의 표시를 넘기지 않는다 — 안쪽 실행은 혼자 도는 실행이다
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", TRANSPORT_ENV))}
    env |= {HTTP2_ENV: "1", "PYTHONUTF8": "1"} | (extra_env or {})
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    command += ["-p", http2_routes.__name__, f"--basetemp={basetemp}", path]
    return subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=LIMIT
    )


@pytest.mark.parametrize(
    ("path", "answers"),
    [
        # 가짜 세션을 꽂거나 서버에 닿지 못하는 파일 — 풀을 연 채 엔진의 실행 루프 · 정리를 잰다
        ("tests/core/engine/test_link_down_wait.py", 0),
        ("tests/core/engine/test_pause_accounting.py", 0),
        ("tests/core/engine/test_received_bytes.py", 0),
        ("tests/core/engine/test_retry_backoff.py", 0),
        ("tests/core/sources/test_file_downloader_run.py", 0),
        ("tests/core/sources/test_hls_aes_downloader.py", 0),
        ("tests/core/sources/test_m3u8_downloader_run.py", 0),
        # 루프백 서버(HTTP/1.1)에서 받는 파일 — 첫 요청을 풀이 받고 나머지는 HTTP/1.1로 넘어간다
        ("tests/core/engine/test_stall_cancel.py", 1),
    ],
)
def test_existing_engine_tests_pass_with_http2_switched_on(
    path: str, answers: int, tmp_path: Path
) -> None:
    """HTTP/2를 켜고 기존 테스트 파일을 그대로 돌리면 모두 통과하고 풀이 실제로 열려야 한다.

    CVDV2_HTTP2=1로 그 파일만 도는 pytest
    -> 종료 코드 0, 통과 1개 이상, 연 풀 1개 이상, 풀이 응답한 GET이 answers개 이상
    """
    done = _run_with_http2(path, tmp_path / "in")

    tail = done.stdout[-6000:] + done.stderr[-2000:]
    assert done.returncode == 0, tail
    assert re.search(r"\b[1-9]\d* passed", done.stdout), tail
    counts = re.search(rf"{http2_routes.LINE} (\d+) (\d+)", done.stdout)
    assert counts is not None, tail
    assert int(counts[1]) >= 1, tail
    assert int(counts[2]) >= answers, tail


def test_the_inner_pytest_passes_when_the_default_temp_folder_is_unusable(tmp_path: Path) -> None:
    """기본 임시 폴더를 만들 수 없어도 안쪽 pytest가 통과해야 한다.

    PYTEST_DEBUG_TEMPROOT = 폴더가 아닌 파일, tmp_path를 쓰는 test_hls_aes_downloader.py
    -> 종료 코드 0, 통과 1개 이상
    """
    blocked = tmp_path / "blocked"
    blocked.write_text("", encoding="utf-8")

    done = _run_with_http2(
        "tests/core/sources/test_hls_aes_downloader.py",
        tmp_path / "in",
        {"PYTEST_DEBUG_TEMPROOT": str(blocked)},
    )

    tail = done.stdout[-6000:] + done.stderr[-2000:]
    assert done.returncode == 0, tail
    assert re.search(r"\b[1-9]\d* passed", done.stdout), tail
