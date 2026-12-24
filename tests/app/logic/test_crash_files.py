"""충돌 기록 파일의 이름 예약 · 정리 (#885) — 엔진 없이 파일만으로 잰다."""

import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.download.engine_process import settle_engine_leftovers
from app.system import crash_files
from app.system.crash_files import CrashFile, settle_leftovers

STACK = "Fatal Python error: Aborted\n\nThread 0x1 (most recent call first):\n  stale\n"
CLEAN = f"{STACK}\n-- clean exit --\n"
ROOT = Path(__file__).resolve().parents[3]


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def _freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    """예약하는 시각을 2026-01-02 03:04:05로 고정한다."""

    class _Clock:
        @staticmethod
        def now() -> "_Clock":
            return _Clock()

        def strftime(self, _form: str) -> str:
            return "20260102_030405"

    monkeypatch.setattr(crash_files, "datetime", _Clock)


def test_the_name_has_the_kind_and_the_time(tmp_path: Path) -> None:
    """예약한 파일은 빈 <종류>_<날짜>_<시각>.tmp여야 한다.

    reserve("engine") -> engine_########_######.tmp, 0바이트
    """
    made = CrashFile.reserve(str(tmp_path), "engine")

    [name] = _names(tmp_path)
    assert re.fullmatch(r"engine_\d{8}_\d{6}\.tmp", name)
    assert Path(made.path).read_bytes() == b""
    made.release()


def test_the_same_second_gets_another_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """같은 초에 또 예약하면 이미 정리된 파일의 이름까지 피해 _2 · _3이 붙어야 한다.

    시각 고정 → 첫 파일을 충돌로 정리 → 둘 예약
    -> engine-crash_….log · engine_…_2.tmp · engine_…_3.tmp
    """
    _freeze(monkeypatch)
    first = CrashFile.reserve(str(tmp_path), "engine")
    Path(first.path).write_text(STACK, encoding="ascii")
    first.settle(crashed=True)

    made = [CrashFile.reserve(str(tmp_path), "engine") for _ in range(2)]

    assert _names(tmp_path) == [
        "engine-crash_20260102_030405.log",
        "engine_20260102_030405_2.tmp",
        "engine_20260102_030405_3.tmp",
    ]
    for crash_file in made:
        crash_file.release()


@pytest.mark.parametrize(
    ("text", "crashed", "left"),
    [
        ("", True, []),
        ("", False, []),
        (STACK, True, ["engine-crash_20260102_030405.log"]),
        (STACK, False, ["engine_20260102_030405.log"]),
    ],
)
def test_settling_names_the_file_by_how_the_process_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, crashed: bool, left: list[str]
) -> None:
    """빈 파일은 지우고, 내용이 있으면 충돌일 때만 crash 이름으로 남겨야 한다.

    내용 · 충돌 여부 -> 남는 파일 이름은 매개변수, 내용은 그대로
    """
    _freeze(monkeypatch)
    crash_file = CrashFile.reserve(str(tmp_path), "engine")
    Path(crash_file.path).write_text(text, encoding="ascii")

    crash_file.settle(crashed=crashed)

    assert _names(tmp_path) == left
    assert [path.read_text(encoding="ascii") for path in tmp_path.iterdir()] == [text] * len(left)


def test_leftovers_are_settled_by_their_content(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """쓰는 프로세스가 없는 .tmp는 빈 것은 지우고, 충돌만 crash 이름으로 바꾸고 앱 로그에 적어야 한다.

    빈 것 · 스택 · 정상 종료 표식으로 끝난 것 · 이미 정리된 기록 · 다른 종류의 .tmp
    -> 빈 것만 없어짐 · 스택은 engine-crash_….log · 표식이 있는 것은 engine_….log · ERROR 레코드 1개
    """
    for name, text in {
        "engine_20260101_000001.tmp": "",
        "engine_20260101_000002_2.tmp": STACK,
        "engine_20260101_000003.tmp": CLEAN,
        "engine-crash_20251231_000000.log": STACK,
        "app_20260101_000001.tmp": "",
    }.items():
        (tmp_path / name).write_text(text, encoding="ascii")

    with caplog.at_level(logging.ERROR):
        settle_leftovers(str(tmp_path), "engine")

    assert _names(tmp_path) == [
        "app_20260101_000001.tmp",
        "engine-crash_20251231_000000.log",
        "engine-crash_20260101_000002_2.log",
        "engine_20260101_000003.log",
    ]
    errors = [r for r in caplog.records if r.name == "app.system.crash_files"]
    assert len(errors) == 1
    assert "stale" in errors[0].getMessage()


def test_a_file_another_process_reserved_is_left(tmp_path: Path) -> None:
    """다른 프로세스가 예약만 하고 아직 쓰지 않은 빈 파일은 정리하지 않아야 한다.

    다른 프로세스가 reserve → 정리 -> 그대로. 그 프로세스가 끝난 뒤 정리 -> 지워짐
    """
    script = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from app.system.crash_files import CrashFile\n"
        "held = CrashFile.reserve(sys.argv[2], 'engine')\n"
        "print('held', flush=True); sys.stdin.read()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(ROOT), str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert process.stdout.readline().strip() == b"held"
        settle_leftovers(str(tmp_path), "engine")
        kept = _names(tmp_path)
    finally:
        process.communicate(timeout=30)

    assert len(kept) == 1
    settle_leftovers(str(tmp_path), "engine")
    assert _names(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="flock은 macOS · Linux에만 있다")
def test_a_new_file_under_the_same_name_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """잠금을 얻는 사이 같은 이름의 새 파일이 생기면 그 파일을 정리하지 않아야 한다.

    빈 .tmp → 정리가 잠그기 직전에 지우고 같은 이름의 빈 파일을 새로 만듦 -> 새 파일 그대로
    """
    path = tmp_path / "engine_20260101_000001.tmp"
    path.touch()
    lock = crash_files.fcntl.flock

    def replaced_first(descriptor: int, operation: int) -> None:
        path.unlink()
        path.touch()
        lock(descriptor, operation)

    monkeypatch.setattr(crash_files.fcntl, "flock", replaced_first)
    settle_leftovers(str(tmp_path), "engine")

    assert _names(tmp_path) == [path.name]


@pytest.mark.parametrize(("text", "left"), [("", []), (STACK, ["engine-crash.log"])])
def test_the_shared_record_of_an_older_version(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, text: str, left: list[str]
) -> None:
    """앞 버전의 engine-crash.log는 비었으면 지우고, 내용이 있으면 그대로 두고 충돌로 적지 않아야 한다.

    engine-crash.log = 빈 글 또는 스택 → 앱 시작의 정리
    -> 매개변수의 파일 · 내용 그대로 · ERROR 레코드 0개
    """
    (tmp_path / "engine-crash.log").write_text(text, encoding="ascii")

    with caplog.at_level(logging.INFO):
        logging.getLogger("marker").info("alive")
        settle_engine_leftovers(str(tmp_path))

    assert _names(tmp_path) == left
    assert all((tmp_path / name).read_text(encoding="ascii") == text for name in left)
    assert "alive" in caplog.text  # 캡처가 살아 있다
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_a_missing_folder_is_not_an_error(tmp_path: Path) -> None:
    """로그 폴더가 없으면 정리가 예외 없이 돌아와야 한다.

    없는 폴더 → 앱 시작의 정리 -> 예외 없음
    """
    settle_engine_leftovers(str(tmp_path / "missing"))
