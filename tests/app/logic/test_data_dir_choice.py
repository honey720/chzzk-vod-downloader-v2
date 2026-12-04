"""앱 데이터 폴더 고르기 — standalone 표지 · 쓰기 불가 대체 · 기존 설정 복사 (#721).

실행 파일 폴더와 사용자 데이터 폴더를 둘 다 임시 폴더로 넣어 `_choose_data_dir`를 부른다.
기존 설정 씨앗은 제품 함수 없이 쓴다(tests/support/settings_db.py).
"""

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

import app.system.log_setup as log_setup
import app.system.settings as settings_module
import core.utils.logging_setup as core_logging_setup
from tests.support.settings_db import (
    read_rows,
    read_settings,
    user_version,
    write_config_json,
    write_rows,
    write_settings,
)

MARKER_TEXT = "Chzzk VOD Downloader portable build\n"  # 표지 내용 — 판별에 쓰지 않는 설명글

# 원본 DB의 모든 행을 바꾸다 커밋 전에 끝나는 프로세스 — 페이지 캐시를 1로 줄여 커밋 전에
# DB 파일 본체가 바뀌게 하고, 정리 없이 끝나 되돌려야 할 journal을 남긴다
CRASHING_WRITER = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN")
conn.execute("UPDATE settings SET value = 'x' || value")
os._exit(0)
"""
FILLER_ROWS = 100  # 행이 한 페이지에 다 들지 않게 — 적으면 바뀐 페이지가 캐시에만 남는다


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    """(실행 파일 폴더, 사용자 데이터 폴더) — 둘 다 비어 있다."""
    executable_dir = tmp_path / "CVDv2"
    user_dir = tmp_path / "AppData" / "chzzk-vod-downloader-v2"
    executable_dir.mkdir()
    return executable_dir, user_dir


def _mark_portable(executable_dir: Path) -> None:
    """실행 파일 옆에 표지 파일을 둔다."""
    (executable_dir / "portable.txt").write_text(MARKER_TEXT, encoding="utf-8")


def _seed_user_settings(
    monkeypatch: pytest.MonkeyPatch, user_dir: Path, values: dict[str, object]
) -> None:
    """사용자 데이터 폴더에 기존 설정 DB를 쓴다."""
    monkeypatch.setattr(settings_module, "DATA_DIR", str(user_dir))
    write_settings(values)


def _choose(folders: tuple[Path, Path]) -> tuple[Path, list[tuple[int, str]]]:
    """두 폴더로 데이터 폴더를 고른다."""
    executable_dir, user_dir = folders
    chosen, notes = settings_module._choose_data_dir(str(executable_dir), str(user_dir))
    return Path(chosen), notes


# ============ 표지 ============


def test_without_marker_the_user_data_folder_is_used_and_nothing_is_created(
    folders: tuple[Path, Path],
) -> None:
    """표지가 없으면 데이터 폴더가 사용자 데이터 폴더이고 실행 파일 폴더에 아무것도 생기지 않아야 한다.

    표지 없음 -> 사용자 데이터 폴더 · 남길 글 없음 · 실행 파일 폴더 비어 있음
    """
    chosen, notes = _choose(folders)
    assert chosen == folders[1]
    assert notes == []
    assert list(folders[0].iterdir()) == []


def test_with_marker_the_app_folder_data_is_used(folders: tuple[Path, Path]) -> None:
    """표지가 있으면 데이터 폴더가 실행 파일 폴더 아래 data/이고 그 폴더가 만들어져야 한다.

    표지 있음 · 기존 설정 없음 -> <실행 파일 폴더>/data · 폴더 있음 · INFO 한 줄
    """
    _mark_portable(folders[0])
    chosen, notes = _choose(folders)
    assert chosen == folders[0] / "data"
    assert chosen.is_dir()
    assert [level for level, _ in notes] == [logging.INFO]


def test_an_unwritable_app_folder_falls_back_to_the_user_data_folder(
    folders: tuple[Path, Path],
) -> None:
    """data/를 만들 수 없으면 사용자 데이터 폴더를 쓰고 경고 한 줄을 남겨야 한다.

    표지 있음 · data 자리에 파일(폴더를 못 만듦) -> 사용자 데이터 폴더 · WARNING 한 줄
    """
    _mark_portable(folders[0])
    (folders[0] / "data").write_text(
        "", encoding="utf-8"
    )  # 같은 이름의 파일 — 3-OS 모두 makedirs 실패
    chosen, notes = _choose(folders)
    assert chosen == folders[1]
    assert [level for level, _ in notes] == [logging.WARNING]
    assert "not writable" in notes[0][1]


# ============ 기존 설정 복사 ============


def test_an_existing_database_is_copied_and_the_original_is_kept(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """data/가 비어 있고 사용자 데이터 폴더에 DB가 있으면 같은 행으로 복사되고 원본이 남아야 한다.

    사용자 DB {language: ko_KR} -> data/cvdv2.db 행 == 원본 행 · user_version 1 · 원본 있음 · INFO 둘
    """
    _seed_user_settings(monkeypatch, folders[1], {"language": "ko_KR"})
    original_rows = read_rows()
    _mark_portable(folders[0])
    chosen, notes = _choose(folders)
    monkeypatch.setattr(settings_module, "DATA_DIR", str(chosen))
    assert read_rows() == original_rows
    assert user_version() == 1
    assert (folders[1] / "cvdv2.db").exists()
    assert [level for level, _ in notes] == [logging.INFO, logging.INFO]


def test_a_database_left_mid_write_is_copied_as_last_committed(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """원본 DB가 쓰는 중에 끝난 프로세스의 journal을 남겼으면 마지막으로 커밋된 행이 복사돼야 한다.

    원본 language + filler 100행 커밋 · 다른 프로세스가 모든 값 앞에 x를 붙이다 커밋 전에 끝남(journal 남음)
    -> data/ DB 행 == 커밋된 행 · INFO 둘
    """
    monkeypatch.setattr(settings_module, "DATA_DIR", str(folders[1]))
    filler = {f"filler{n:03}": json.dumps("y" * 3000) for n in range(FILLER_ROWS)}
    write_rows({"language": json.dumps("ko_KR"), **filler})
    committed = read_rows()
    subprocess.run(
        [sys.executable, "-c", CRASHING_WRITER, settings_module.database_path()], check=True
    )
    assert (folders[1] / "cvdv2.db-journal").exists()  # 전제: 되돌려야 할 journal이 남았다
    _mark_portable(folders[0])
    chosen, notes = _choose(folders)
    monkeypatch.setattr(settings_module, "DATA_DIR", str(chosen))
    assert read_rows() == committed
    assert [level for level, _ in notes] == [logging.INFO, logging.INFO]


def test_a_source_that_is_not_a_database_is_not_copied(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """사용자 데이터 폴더의 cvdv2.db가 DB가 아니면 복사하지 않고 경고를 남겨야 한다.

    사용자 cvdv2.db = 글자 파일 -> data/ 비어 있음 · 마지막 글 WARNING
    """
    folders[1].mkdir(parents=True)
    (folders[1] / "cvdv2.db").write_bytes(b"not a database" * 100)  # SQLite 머리가 없는 파일
    _mark_portable(folders[0])
    chosen, notes = _choose(folders)
    assert list(chosen.iterdir()) == []
    assert notes[-1][0] == logging.WARNING


def test_the_copied_database_opens_with_the_old_settings(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """복사한 DB로 설정을 열면 사용자가 정한 값이 그대로 읽혀야 한다.

    사용자 DB {language: ko_KR, downloadPath: <폴더>} -> data/로 연 설정의 두 값이 같음
    """
    saved = {"language": "ko_KR", "downloadPath": str(folders[1].parent / "Videos")}
    _seed_user_settings(monkeypatch, folders[1], saved)
    _mark_portable(folders[0])
    chosen, _ = _choose(folders)
    monkeypatch.setattr(settings_module, "DATA_DIR", str(chosen))
    opened = settings_module.open_settings()
    assert {key: opened[key] for key in saved} == saved


def test_an_old_config_json_is_copied_and_imported_when_there_is_no_database(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """사용자 데이터 폴더에 DB 없이 옛 config.json만 있으면 복사돼 data/의 DB로 들어가고 원본이 남아야 한다.

    사용자 config.json {language: ko_KR} -> data/에서 연 설정 language ko_KR · DB 행 있음 · 원본 있음
    """
    monkeypatch.setattr(settings_module, "DATA_DIR", str(folders[1]))
    original = Path(write_config_json({"language": "ko_KR"}))
    _mark_portable(folders[0])
    chosen, _ = _choose(folders)
    monkeypatch.setattr(settings_module, "DATA_DIR", str(chosen))
    assert settings_module.open_settings()["language"] == "ko_KR"
    assert read_settings() == {"language": "ko_KR"}
    assert original.exists()


def test_only_the_database_is_copied_when_both_files_exist(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """사용자 데이터 폴더에 DB와 config.json이 함께 있으면 DB만 복사돼야 한다.

    사용자 DB · config.json -> data/에 cvdv2.db만
    """
    _seed_user_settings(monkeypatch, folders[1], {"language": "ko_KR"})
    write_config_json({"language": "en_US"})
    _mark_portable(folders[0])
    chosen, _ = _choose(folders)
    assert sorted(path.name for path in chosen.iterdir()) == ["cvdv2.db"]


def test_settings_already_in_data_are_not_overwritten(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """data/에 이미 DB가 있으면 사용자 데이터 폴더의 DB를 복사하지 않아야 한다.

    data/ DB {language: en_US} · 사용자 DB {language: ko_KR} -> data/ DB 바이트 그대로 · 남길 글 INFO 하나
    """
    _mark_portable(folders[0])
    data = folders[0] / "data"
    _seed_user_settings(monkeypatch, data, {"language": "en_US"})
    before = (data / "cvdv2.db").read_bytes()
    _seed_user_settings(monkeypatch, folders[1], {"language": "ko_KR"})
    _, notes = _choose(folders)
    assert (data / "cvdv2.db").read_bytes() == before
    assert [level for level, _ in notes] == [logging.INFO]


@pytest.mark.parametrize("source", ["cvdv2.db", "config.json"])
def test_a_failed_copy_leaves_no_file_and_starts_empty(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """복사가 중간에 실패하면 data/에 파일 조각이 남지 않고 경고가 남고 설정은 기본값으로 열려야 한다.

    DB · config.json 복사가 조각을 쓴 뒤 실패 -> data/ 비어 있음 · 마지막 글 WARNING · 연 뒤 data/ DB에 행 없음
    """
    if source == "cvdv2.db":
        _seed_user_settings(monkeypatch, folders[1], {"language": "ko_KR"})
    else:
        monkeypatch.setattr(settings_module, "DATA_DIR", str(folders[1]))
        write_config_json({"language": "ko_KR"})
    _mark_portable(folders[0])

    def broken_copy(source: str, target: str) -> None:
        Path(target).write_bytes(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(settings_module, "_copy_database", broken_copy)
    monkeypatch.setattr(settings_module.shutil, "copyfile", broken_copy)
    chosen, notes = _choose(folders)
    assert list(chosen.iterdir()) == []
    assert notes[-1][0] == logging.WARNING
    assert "No space left on device" in notes[-1][1]
    monkeypatch.setattr(settings_module, "DATA_DIR", str(chosen))
    settings_module.open_settings()
    assert read_settings() == {}


# ============ 로그 ============


def test_notes_are_logged_once_after_logging_is_set_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """로그 설정이 데이터 폴더를 정한 글을 app.log에 settings 로거로 한 번 남기고, 다시 설정해도 되풀이하지 않아야 한다.

    남길 글 [WARNING "fallback"] -> setup_logging 두 번 -> app.log의 fallback 줄 하나 · 그 줄에 WARNING · app.system.settings
    """
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    monkeypatch.setattr(settings_module, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings_module, "_data_dir_notes", [(logging.WARNING, "fallback")])
    monkeypatch.setattr(core_logging_setup, "_configured", False)
    for handler in root.handlers[:]:
        root.removeHandler(handler)
    try:
        log_setup.setup_logging()
        monkeypatch.setattr(core_logging_setup, "_configured", False)
        log_setup.setup_logging()
        for handler in root.handlers:
            handler.flush()
        app_log = tmp_path / "logs" / core_logging_setup.LOG_FILE_NAME
        lines = app_log.read_text(encoding="utf-8").splitlines()
    finally:
        for handler in root.handlers[:]:
            handler.close()
            root.removeHandler(handler)
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)
    noted = [line for line in lines if line.endswith(" - fallback")]
    assert len(noted) == 1
    assert "WARNING" in noted[0]
    assert "[app.system.settings]" in noted[0]
