"""앱 프로세스의 메모리를 읽어 로그로 남기는 것 (#309) — ``app/system/process_memory.py``."""

import json
import logging
import subprocess
import sys
from pathlib import Path

import app.system.process_memory as process_memory
from app.system.process_memory import log_process_memory, read_process_memory
from typing import Never

import pytest

MB = 1024 * 1024
HELD = 128 * MB  # 새 프로세스가 쥐는 양(바이트) — 파이썬만 띄운 프로세스의 메모리보다 훨씬 크다
CHILD_TIMEOUT = 60  # 자식 프로세스가 끝나기를 기다리는 한도(초)
REPO_ROOT = Path(__file__).resolve().parents[3]

# 자식 프로세스 — 쥐기 전과 쥔 채로 읽은 값을 JSON으로 낸다. 0이 아닌 값으로 채워야 페이지가 상주한다
_HOLDER = """
import json
import sys

from app.system.process_memory import read_process_memory

before = read_process_memory()
held = bytearray(b"\\x01") * int(sys.argv[1])
after = read_process_memory()
print(json.dumps([before, after]))
"""


def test_reading_returns_positive_sizes_on_this_platform() -> None:
    """지금 도는 OS에서 프로세스 메모리를 읽으면 이름마다 양수 바이트가 나와야 한다.

    Windows는 "커밋"과 ("개인 작업 집합" 또는 "작업 집합"), Linux는 "RSS".
    macOS의 읽기는 로컬에서 돌려 보지 못했다 — 읽히면 "RSS"가 양수이고, 안 읽히면 빈 dict다
    """
    values = read_process_memory()

    if sys.platform == "win32":
        assert "커밋" in values
        assert {"개인 작업 집합", "작업 집합"} & set(values)
    elif sys.platform == "darwin":
        assert set(values) <= {"RSS"}
    else:
        assert set(values) == {"RSS"}
    assert all(isinstance(size, int) and size > 0 for size in values.values())


def _read_around_holding(size: int) -> tuple[dict[str, int], dict[str, int]]:
    """새 프로세스가 size 바이트를 쥐기 전과 쥔 채로 읽은 값을 돌려준다.

    pytest 프로세스에서 재면 재는 사이에 다른 테스트가 쓰던 메모리가 빠지거나, malloc이 풀어 둔
    블록을 다시 내줘 쥔 양보다 적게 늘어난다(#796). 새 프로세스에는 그런 메모리가 없다
    """
    result = subprocess.run(
        [sys.executable, "-c", _HOLDER, str(size)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CHILD_TIMEOUT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    before, after = json.loads(result.stdout)
    return before, after


def test_reading_follows_memory_the_process_takes() -> None:
    """프로세스가 128 MiB를 쥐면 읽은 값이 64 MiB 미만에서 128 MiB 이상으로 늘어야 한다.

    새 프로세스가 0이 아닌 값으로 채운 128 MiB를 쥠, 읽은 값 가운데 가장 큰 것
    -> 쥐기 전 < 64 MiB, 쥔 뒤 >= 128 MiB. 읽지 못하면 건너뛴다 (#887)
    """
    before, after = _read_around_holding(HELD)
    if not before:
        pytest.skip("이 OS에서 프로세스 메모리를 읽지 못했다")

    assert max(before.values()) < HELD // 2
    # 다른 메모리가 얼마나 빠져도 쥔 양보다 작을 수 없다 — 증가량은 그렇지 않다. Windows에서 가장 큰
    # 값은 커밋이라 할당한 양을 잰다. 작업 집합은 메모리가 모자라면 OS가 줄이므로 단언하지 않는다
    assert max(after.values()) >= HELD


def test_log_line_names_the_point_and_each_size_in_megabytes(monkeypatch, caplog) -> None:
    """메모리 줄은 "프로세스 메모리 [시점] 이름 값MB · …" 형식이고 로거 이름은 app.system.process_memory여야 한다.

    읽기를 {개인 작업 집합: 812.4 MiB, 커밋: 1536 MiB}로 고정, 시점 "조회 끝"
    -> "프로세스 메모리 [조회 끝] 개인 작업 집합 812.4MB · 커밋 1,536.0MB"
    """
    monkeypatch.setattr(
        process_memory,
        "read_process_memory",
        lambda: {"개인 작업 집합": int(812.4 * MB), "커밋": 1536 * MB},
    )
    caplog.set_level(logging.INFO)

    log_process_memory("조회 끝")

    (record,) = caplog.records
    assert record.name == "app.system.process_memory"
    assert (
        record.getMessage() == "프로세스 메모리 [조회 끝] 개인 작업 집합 812.4MB · 커밋 1,536.0MB"
    )


def test_nothing_is_logged_when_memory_cannot_be_read(monkeypatch, caplog) -> None:
    """메모리를 읽지 못하면 줄을 남기지 않고 예외도 내지 않아야 한다.

    읽기가 빈 dict를 돌려줄 때와 예외를 낼 때 -> 메모리 줄 0건, 표식 줄은 잡힌다
    """

    def broken() -> Never:
        raise OSError("읽기 실패(대역)")

    caplog.set_level(logging.INFO)
    logging.getLogger("app.system.process_memory").info("표식")  # 캡처가 살아 있음을 먼저 본다

    monkeypatch.setattr(process_memory, "read_process_memory", lambda: {})
    log_process_memory("다운로드 시작")
    monkeypatch.setattr(process_memory, "read_process_memory", broken)
    log_process_memory("다운로드 시작")

    assert [record.getMessage() for record in caplog.records] == ["표식"]


def test_a_failing_platform_reader_yields_nothing(monkeypatch) -> None:
    """OS별 읽기가 예외를 내면 read_process_memory는 빈 dict를 돌려줘야 한다.

    세 OS의 읽기를 모두 예외를 내게 바꿈 -> {}
    """

    def broken() -> Never:
        raise OSError("읽기 실패(대역)")

    for name in ("_read_windows", "_read_linux", "_read_macos"):
        monkeypatch.setattr(process_memory, name, broken)

    assert read_process_memory() == {}
