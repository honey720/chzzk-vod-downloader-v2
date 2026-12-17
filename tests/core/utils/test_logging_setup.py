"""core.utils.logging_setup 공통 로깅 설정 단위 테스트 (#62, 원본 #30).

tests/app/logic/test_log_setup.py에서 이주했다. 핸들러 구성·기대 동작 무변경.
로그 위치 주입(앱 데이터 폴더의 logs/)은 app/system/log_setup.py 진입점 테스트에서 검증한다.
"""

import logging
import logging.handlers
from collections.abc import Iterator
from pathlib import Path

import pytest

import core.utils.logging_setup as logging_setup


@pytest.fixture
def isolated_logging(monkeypatch, tmp_path) -> Iterator[Path]:
    """임시 로그 디렉토리를 제공하고, 테스트 후 루트 로거 상태를 복원한다."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level

    monkeypatch.setattr(logging_setup, "_configured", False)
    for handler in root.handlers[:]:
        root.removeHandler(handler)

    yield tmp_path

    # setup_logging이 추가한 핸들러를 닫고 원래 핸들러·레벨을 복원한다
    for handler in root.handlers[:]:
        handler.close()
        root.removeHandler(handler)
    for handler in saved_handlers:
        root.addHandler(handler)
    root.setLevel(saved_level)


def test_setup_adds_console_and_rotating_file_handlers(isolated_logging) -> None:
    """루트 로거에 콘솔 핸들러와 회전 파일 핸들러가 각각 1개씩 연결된다."""
    # pytest 로깅 플러그인이 끼워 넣는 캡처 핸들러를 제외하기 위해 전후 차집합으로 비교한다
    before = set(logging.getLogger().handlers)

    logging_setup.setup_logging(str(isolated_logging / "logs"))

    added = [h for h in logging.getLogger().handlers if h not in before]
    rotating = [h for h in added if isinstance(h, logging.handlers.RotatingFileHandler)]
    consoles = [
        h
        for h in added
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    ]
    assert len(rotating) == 1
    assert len(consoles) == 1


def test_log_message_is_written_to_logs_file(isolated_logging) -> None:
    """모듈 로거로 남긴 메시지가 log_dir의 app.log 파일에 기록된다."""
    logging_setup.setup_logging(str(isolated_logging / "logs"))

    logging.getLogger("smoke.test").info("hello log file")

    log_file = isolated_logging / "logs" / logging_setup.LOG_FILE_NAME
    assert log_file.exists()
    assert "hello log file" in log_file.read_text(encoding="utf-8")


def test_setup_logging_is_idempotent(isolated_logging) -> None:
    """setup_logging을 여러 번 호출해도 핸들러가 중복 추가되지 않는다."""
    logging_setup.setup_logging(str(isolated_logging / "logs"))
    handler_count = len(logging.getLogger().handlers)

    logging_setup.setup_logging(str(isolated_logging / "logs"))

    assert len(logging.getLogger().handlers) == handler_count


def test_file_name_picks_the_rotating_file(isolated_logging) -> None:
    """file_name을 주면 회전 파일이 log_dir 안의 그 이름이어야 하고 app.log는 생기지 않아야 한다.

    setup_logging(log_dir, file_name="engine.log") → 메시지 하나
    -> log_dir/engine.log에 메시지 · log_dir/app.log 없음
    """
    logging_setup.setup_logging(str(isolated_logging / "logs"), file_name="engine.log")

    logging.getLogger("smoke.engine").info("hello engine log")

    engine_log = isolated_logging / "logs" / "engine.log"
    assert "hello engine log" in engine_log.read_text(encoding="utf-8")
    assert not (isolated_logging / "logs" / logging_setup.LOG_FILE_NAME).exists()


def test_console_off_adds_only_the_rotating_file(isolated_logging) -> None:
    """console=False면 루트 로거에 회전 파일 핸들러만 더해야 한다(콘솔 핸들러 없음).

    setup_logging(log_dir, console=False)
    -> 더해진 핸들러 1개 · RotatingFileHandler
    """
    before = set(logging.getLogger().handlers)

    logging_setup.setup_logging(str(isolated_logging / "logs"), console=False)

    added = [h for h in logging.getLogger().handlers if h not in before]
    assert len(added) == 1
    assert isinstance(added[0], logging.handlers.RotatingFileHandler)
