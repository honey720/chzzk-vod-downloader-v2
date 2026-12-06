"""앱 데이터 폴더 고르기 — standalone 표지 · `data/`만 씀 · 쓸 수 없으면 안내 뒤 종료 (#721).

단위 테스트는 실행 파일 폴더를 임시 폴더로 넣어 `_choose_data_dir`를 부른다. 끝에서 끝까지 재는
테스트는 자식 프로세스에서 `sys.executable`을 표지가 있는 임시 폴더로 바꾸고 사용자 데이터 위치
환경 변수(`APPDATA` · `XDG_CONFIG_HOME` · `HOME`)를 임시 폴더로 돌린 뒤 앱 모듈을 처음부터
불러온다 — 감사 hook(`sys.addaudithook`)으로 `open` · `os.mkdir` · `sqlite3.connect` 경로를 센다.
"""

import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import app.system.log_setup as log_setup
import app.system.platform_adapter as platform_adapter
import app.system.settings as settings_module
import core.utils.logging_setup as core_logging_setup
from tests.support.settings_db import write_config_json, write_settings

MARKER_TEXT = "Chzzk VOD Downloader portable build\n"  # 표지 내용 — 판별에 쓰지 않는 설명글
REPO_ROOT = Path(__file__).resolve().parents[3]
CHILD_TIMEOUT = 120  # 초 — 자식 프로세스가 앱 모듈과 PySide6를 불러오는 시간보다 넉넉하게
SEEDED_PATH = "seeded-download-path"  # 사용자 데이터 폴더 씨앗 값 — 옛 config.json이 가져오는 키

# 자식 프로세스 머리 — 사용자 데이터 폴더 아래 경로를 여는 · 만드는 · DB로 여는 일을 모두 적는다
CHILD_PRELUDE = r"""
import json, os, sys
executable_dir, user_dir = sys.argv[1], os.path.abspath(sys.argv[2])
touched = []
def _audit(event, args):
    if event not in ("open", "os.mkdir", "sqlite3.connect", "os.rename", "os.remove"):
        return
    if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    path = os.path.abspath(os.fsdecode(args[0]))
    if path == user_dir or path.startswith(user_dir + os.sep):
        touched.append(event + " " + path)
sys.addaudithook(_audit)
sys.executable = os.path.join(executable_dir, "CVDv2.exe")
"""

# 쓸 수 있는 standalone 실행 — 로그 설정 · 설정 열기 · 저장 · 로그 한 줄
CHILD_PORTABLE_RUN = (
    CHILD_PRELUDE
    + r"""
import logging
from app.system import log_setup, settings
settings.stop_if_data_dir_unwritable()
log_setup.setup_logging()
config = settings.open_settings()
settings.update_settings({"verboseLog": True})
logging.getLogger("child").info("portable run")
for handler in logging.getLogger().handlers:
    handler.flush()
print(json.dumps({
    "data_dir": settings.data_dir(),
    "download_path": config["downloadPath"],
    "touched": touched,
}))
"""
)

# 쓸 수 없는 standalone 실행 — 진입점(CVDv2.py)을 __main__으로 돌린다. 임시 파일 만들기를 실패로 바꾸고,
# 안내 창은 기록으로 바꾸고, QApplication은 종료 코드 99로 바꿔 창이 뜨기 전에 끝낸다
CHILD_ENTRY_UNWRITABLE = (
    CHILD_PRELUDE
    + r"""
import runpy, tempfile
def _no_temp_file(*args, **kwargs):
    raise PermissionError(13, "Permission denied")
tempfile.TemporaryFile = _no_temp_file
from app.system import platform_adapter
shown = []
platform_adapter.show_startup_error = lambda title, text: shown.append([title, text])
import PySide6.QtWidgets
def _no_app(*args, **kwargs):
    raise SystemExit(99)
PySide6.QtWidgets.QApplication = _no_app
code = None
try:
    runpy.run_path(sys.argv[3], run_name="__main__")
except SystemExit as stop:
    code = stop.code
print(json.dumps({"code": code, "shown": shown, "touched": touched}))
"""
)


# 버전 줄 두 개를 읽는 실행 — 진단 글 첫 줄과 다운로드 로그 app_version 줄 (#752)
CHILD_VERSION_LINES = (
    CHILD_PRELUDE
    + r"""
from types import SimpleNamespace
import config.config as config
from app.download.logger import DownloadLogger
from app.system import diagnostics, settings
item = SimpleNamespace(
    content_type="m3u8", title="t", channel_name="c", live_open_date="d", duration=1,
    resolution=1080, total_size=0, output_path="out.mp4", download_path="downloads",
)
logger = DownloadLogger()
logger.log_download_info(item)
log_file = logger.log_file
logger.save_and_close()
with open(log_file, encoding="utf-8") as f:
    log_lines = [line.rstrip("\n") for line in f if "app_version:" in line]
print(json.dumps({
    "version": config.get_app_version(),
    "app_line": diagnostics.diagnostics_text(None).split("\n")[0],
    "log_lines": log_lines,
}))
"""
)


@pytest.fixture
def executable_dir(tmp_path: Path) -> Path:
    """비어 있는 실행 파일 폴더."""
    folder = tmp_path / "CVDv2"
    folder.mkdir()
    return folder


def _mark_portable(folder: Path) -> None:
    """실행 파일 옆에 표지 파일을 둔다."""
    (folder / "portable.txt").write_text(MARKER_TEXT, encoding="utf-8")


def _no_user_data_dir() -> str:
    """사용자 데이터 폴더를 구하면 실패한다 — standalone에서 불리면 안 되는 자리에 넣는다."""
    raise AssertionError("the user data folder was looked up")


def _deny_temp_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """임시 파일 만들기를 권한 오류로 바꾼다 — 3-OS 모두 같은 「쓸 수 없는 폴더」가 된다."""

    def denied(*args: object, **kwargs: object) -> None:
        """늘 권한 오류."""
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(tempfile, "TemporaryFile", denied)


def _user_dir(user_root: Path) -> Path:
    """사용자 데이터 위치를 `user_root`로 돌렸을 때 제품이 쓰는 앱 폴더 — 제품과 따로 센다.

    Windows는 `APPDATA`, Linux는 `XDG_CONFIG_HOME`, macOS는 `HOME` 아래 `Library/Application Support`다.
    """
    if sys.platform == "darwin":
        return user_root / "Library" / "Application Support" / "chzzk-vod-downloader-v2"
    return user_root / "chzzk-vod-downloader-v2"


def _run_child(script: str, executable_dir: Path, user_root: Path, *extra: str) -> dict:
    """자식 프로세스에서 스크립트를 돌려 마지막 줄의 JSON을 돌려준다.

    감사 hook은 `_user_dir(user_root)` 아래만 센다 — 다른 라이브러리가 `HOME` 아래 설정을 읽는 것은
    앱 데이터가 아니다.
    """
    env = dict(os.environ)
    env.update(
        {
            "APPDATA": str(user_root),
            "XDG_CONFIG_HOME": str(user_root),
            "HOME": str(user_root) if sys.platform == "darwin" else str(user_root.parent / "home"),
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(executable_dir), str(_user_dir(user_root)), *extra],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CHILD_TIMEOUT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# ============ 표지 ============


def test_without_marker_the_user_data_folder_is_used_and_nothing_is_created(
    executable_dir: Path, tmp_path: Path
) -> None:
    """표지가 없으면 데이터 폴더가 사용자 데이터 폴더이고 실행 파일 폴더에 아무것도 생기지 않아야 한다.

    표지 없음 -> 사용자 데이터 폴더 · standalone 아님 · 쓸 수 있음 · 실행 파일 폴더 비어 있음
    """
    user_dir = tmp_path / "AppData" / "chzzk-vod-downloader-v2"
    choice = settings_module._choose_data_dir(str(executable_dir), lambda: str(user_dir))
    assert choice == settings_module.DataDirChoice(str(user_dir), portable=False, writable=True)
    assert list(executable_dir.iterdir()) == []


def test_with_marker_only_the_app_folder_data_is_used(executable_dir: Path) -> None:
    """표지가 있으면 데이터 폴더가 실행 파일 폴더 아래 data/이고 사용자 데이터 폴더를 구하지 않아야 한다.

    표지 있음 -> <실행 파일 폴더>/data · 폴더 있음 · standalone · 쓸 수 있음 · 사용자 데이터 폴더 함수 안 부름
    """
    _mark_portable(executable_dir)
    choice = settings_module._choose_data_dir(str(executable_dir), _no_user_data_dir)
    data = executable_dir / "data"
    assert choice == settings_module.DataDirChoice(str(data), portable=True, writable=True)
    assert data.is_dir()


def test_an_unwritable_app_folder_is_not_replaced_and_leaves_no_data_folder(
    executable_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """data/에 쓸 수 없으면 사용자 데이터 폴더로 대신하지 않고 data/를 남기지 않아야 한다.

    표지 있음 · 임시 파일 만들기 권한 오류 -> <실행 파일 폴더>/data · 쓸 수 없음 · data/ 없음 ·
    사용자 데이터 폴더 함수 안 부름
    """
    _mark_portable(executable_dir)
    _deny_temp_files(monkeypatch)
    choice = settings_module._choose_data_dir(str(executable_dir), _no_user_data_dir)
    data = executable_dir / "data"
    assert choice == settings_module.DataDirChoice(str(data), portable=True, writable=False)
    assert not data.exists()


def test_an_unwritable_existing_data_folder_is_kept(
    executable_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """이미 있던 data/에 쓸 수 없으면 쓸 수 없음으로 보고 그 폴더와 안의 파일은 그대로 두어야 한다.

    표지 있음 · data/cvdv2.db 있음 · 임시 파일 만들기 권한 오류 -> 쓸 수 없음 · data/cvdv2.db 그대로
    """
    _mark_portable(executable_dir)
    data = executable_dir / "data"
    data.mkdir()
    (data / "cvdv2.db").write_bytes(b"kept")
    _deny_temp_files(monkeypatch)
    choice = settings_module._choose_data_dir(str(executable_dir), _no_user_data_dir)
    assert not choice.writable
    assert (data / "cvdv2.db").read_bytes() == b"kept"


# ============ 쓸 수 없을 때 안내 ============


def test_stop_does_nothing_when_the_folder_is_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """데이터 폴더에 쓸 수 있으면 안내 창을 띄우지 않고 돌아와야 한다.

    쓸 수 있음 -> 안내 0번 · 예외 없음
    """
    shown: list[tuple[str, str]] = []
    choice = settings_module.DataDirChoice(str(tmp_path / "data"), portable=True, writable=True)
    monkeypatch.setattr(settings_module, "_data_dir_choice", choice)
    monkeypatch.setattr(platform_adapter, "show_startup_error", lambda *args: shown.append(args))
    settings_module.stop_if_data_dir_unwritable()
    assert shown == []


def test_stop_shows_the_folder_and_exits_with_code_1_when_unwritable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """데이터 폴더에 쓸 수 없으면 앱 폴더 경로와 한 · 영 안내를 한 번 보이고 종료 코드 1로 끝내야 한다.

    쓸 수 없음 · <앱 폴더>/data -> 안내 1번(제목 CVDv2 · 앱 폴더 경로 · 한국어 · 영어) · SystemExit(1)
    """
    shown: list[tuple[str, str]] = []
    app_folder = tmp_path / "Program Files" / "CVDv2"
    choice = settings_module.DataDirChoice(str(app_folder / "data"), portable=True, writable=False)
    monkeypatch.setattr(settings_module, "_data_dir_choice", choice)
    monkeypatch.setattr(platform_adapter, "show_startup_error", lambda *args: shown.append(args))
    with pytest.raises(SystemExit) as stop:
        settings_module.stop_if_data_dir_unwritable()
    assert stop.value.code == 1
    assert len(shown) == 1
    title, text = shown[0]
    assert title == "CVDv2"
    assert str(app_folder) in text
    assert "이 폴더에 쓸 수 없습니다" in text
    assert "This folder is not writable" in text


def test_startup_error_uses_message_box_when_windows_api_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ctypes.WinDLL이 있으면 user32 MessageBoxW를 (None, 글, 제목, 오류 아이콘)으로 불러야 한다.

    가짜 WinDLL -> "user32"를 열고 MessageBoxW(None, "text", "title", 0x10) 한 번
    """
    import ctypes

    calls: list[tuple[str, tuple[object, ...]]] = []

    class FakeLibrary:
        """MessageBoxW 호출을 적는 가짜 DLL."""

        def __init__(self, name: str) -> None:
            self.name = name

        def MessageBoxW(self, *args: object) -> int:  # noqa: N802 — Windows API 이름 그대로
            """호출을 적는다."""
            calls.append((self.name, args))
            return 1

    monkeypatch.setattr(ctypes, "WinDLL", FakeLibrary, raising=False)
    platform_adapter.show_startup_error("title", "text")
    assert calls == [("user32", (None, "text", "title", 0x10))]


def test_startup_error_writes_to_stderr_without_windows_api(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ctypes.WinDLL이 없으면 제목과 글을 표준 오류에 써야 한다.

    WinDLL 없음 -> stderr "title: text"
    """
    import ctypes

    monkeypatch.delattr(ctypes, "WinDLL", raising=False)
    platform_adapter.show_startup_error("title", "text")
    assert capsys.readouterr().err.strip() == "title: text"


# ============ 끝에서 끝까지 — 자식 프로세스 ============


def test_a_portable_run_never_touches_a_missing_user_data_folder(
    executable_dir: Path, tmp_path: Path
) -> None:
    """standalone 실행이 로그 · 설정 열기 · 저장을 해도 사용자 데이터 위치를 열거나 만들지 않아야 한다.

    표지 있음 · 사용자 데이터 위치 없음 -> 데이터 폴더 <실행 파일 폴더>/data · data/cvdv2.db ·
    data/logs 생김 · 사용자 데이터 위치 아래 open · mkdir · sqlite3.connect 0건 · 그 위치 없음
    """
    _mark_portable(executable_dir)
    user_root = tmp_path / "user-root"
    report = _run_child(CHILD_PORTABLE_RUN, executable_dir, user_root)
    data = executable_dir / "data"
    assert report["data_dir"] == str(data)
    assert (data / "cvdv2.db").is_file()
    assert (data / "logs").is_dir()
    assert report["touched"] == []
    assert not _user_dir(user_root).exists()


def test_a_portable_run_does_not_read_or_copy_existing_user_settings(
    executable_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """사용자 데이터 폴더에 설정 DB · config.json이 있어도 standalone 실행은 열지도 가져오지도 않아야 한다.

    사용자 데이터 폴더에 저장 위치가 든 cvdv2.db · config.json -> 자식의 저장 위치 빈 값 · data/config.json 없음 ·
    사용자 데이터 위치 아래 open · mkdir · sqlite3.connect 0건 · 씨앗 두 파일 바이트 그대로
    """
    _mark_portable(executable_dir)
    user_root = tmp_path / "user-root"
    user_dir = _user_dir(user_root)
    monkeypatch.setattr(settings_module, "DATA_DIR", str(user_dir))
    write_settings({"downloadPath": SEEDED_PATH})
    write_config_json({"downloadPath": SEEDED_PATH})
    seeded = {path: path.read_bytes() for path in user_dir.iterdir()}
    assert sorted(path.name for path in seeded) == ["config.json", "cvdv2.db"]

    report = _run_child(CHILD_PORTABLE_RUN, executable_dir, user_root)

    assert report["download_path"] == ""
    assert not (executable_dir / "data" / "config.json").exists()
    assert report["touched"] == []
    assert {path: path.read_bytes() for path in user_dir.iterdir()} == seeded


def test_an_unwritable_portable_entry_shows_guidance_and_exits_before_logging(
    executable_dir: Path, tmp_path: Path
) -> None:
    """data/에 쓸 수 없는 standalone을 진입점으로 실행하면 안내 뒤 종료 코드 1로 끝나고 아무 폴더도 만들지 않아야 한다.

    표지 있음 · 임시 파일 만들기 권한 오류 · CVDv2.py를 __main__으로 -> 종료 코드 1 · 안내 1번(앱 폴더 경로) ·
    data/ 없음 · 사용자 데이터 위치 없음 · 그 아래 open · mkdir · sqlite3.connect 0건
    """
    _mark_portable(executable_dir)
    user_root = tmp_path / "user-root"
    report = _run_child(
        CHILD_ENTRY_UNWRITABLE, executable_dir, user_root, str(REPO_ROOT / "CVDv2.py")
    )
    assert report["code"] == 1
    assert len(report["shown"]) == 1
    assert str(executable_dir) in report["shown"][0][1]
    assert not (executable_dir / "data").exists()
    assert not _user_dir(user_root).exists()
    assert report["touched"] == []


@pytest.mark.parametrize(("marked", "suffix"), ((True, " Portable"), (False, "")))
def test_the_marker_beside_the_executable_adds_portable_to_both_version_lines(
    executable_dir: Path, tmp_path: Path, marked: bool, suffix: str
) -> None:
    """실행 파일 옆에 표지가 있을 때만 진단 글 App 줄과 다운로드 로그 app_version 줄 끝에 Portable이 붙어야 한다 (#752).

    표지 있음 / 없음 -> 진단 첫 줄 "App: <버전> Portable" / "App: <버전>" ·
    로그 app_version 줄 하나, 끝 "app_version: <버전> Portable" / "app_version: <버전>" · 버전에 Portable 없음
    """
    if marked:
        _mark_portable(executable_dir)
    report = _run_child(CHILD_VERSION_LINES, executable_dir, tmp_path / "user-root")
    version = report["version"]
    assert "Portable" not in version
    assert report["app_line"] == f"App: {version}{suffix}"
    assert len(report["log_lines"]) == 1
    assert report["log_lines"][0].endswith(f"app_version: {version}{suffix}")


# ============ 로그 ============


def test_the_portable_note_is_logged_once_after_logging_is_set_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """로그 설정이 standalone 데이터 폴더 글을 app.log에 settings 로거로 한 번 남기고, 다시 설정해도 되풀이하지 않아야 한다.

    남길 글 있음 -> setup_logging 두 번 -> app.log의 data/ 줄 하나 · 그 줄에 INFO · app.system.settings
    """
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    monkeypatch.setattr(settings_module, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings_module, "_data_dir_note_pending", True)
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
    note = " - Settings and logs are kept in the app folder's data/"
    noted = [line for line in lines if line.endswith(note)]
    assert len(noted) == 1
    assert "INFO" in noted[0]
    assert "[app.system.settings]" in noted[0]
