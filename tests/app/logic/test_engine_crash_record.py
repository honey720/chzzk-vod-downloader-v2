"""엔진 프로세스의 충돌 기록 (#885) — 엔진마다 자기 파일에 쓰고, 앱은 자기가 띄운 엔진의 파일만 본다.

엔진은 실제 자식 프로세스다. 제품의 엔진 본체(``engine_process.main``)를 돌리면서, 데이터 폴더에 놓인 파일
이름을 보고 충돌 · 기록만 남기기 · 바로 끝나기를 한다.
"""

import logging
import re
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import pytest

from app.download.child_transport import ChildProcessTransport
from app.download.engine_client import ENGINE_STOPPED_KEY, EngineClient, EngineJob
from app.system import crash_files
from app.system.crash_files import CrashFile, settle_leftovers
from core.models.content import Content, ContentType
from core.models.download_data import DownloadData

ROOT = Path(__file__).resolve().parents[3]
WAIT = 30.0  # 엔진 프로세스의 답을 기다리는 한도(초)

# 인자: 저장소 루트 · 시킬 일을 적는 폴더 · 엔진 인자. 폴더에 생긴 파일 이름대로 한다
_ENGINE = textwrap.dedent(
    """
    import faulthandler
    import os
    import sys
    import threading
    import time

    root, orders = sys.argv[1:3]
    sys.path.insert(0, root)
    if sys.platform == "win32":
        import ctypes
        # 이 프로세스만의 오류 모드 — 충돌해도 오류 보고 창을 띄우지 않는다
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)

    from app.download import engine_process
    from app.system import crash_diagnostics

    def crash_for_the_test():
        # 실제 접근 위반 — Windows에서 _sigsegv는 메인 스레드에서 불러야 기록이 남는다
        faulthandler._read_null()

    def obey():
        while True:
            time.sleep(0.02)
            for order in os.listdir(orders):
                if order not in ("crash", "record", "exit"):
                    continue
                os.remove(os.path.join(orders, order))
                if order == "crash":
                    crash_for_the_test()
                elif order == "exit":
                    os._exit(1)
                else:
                    faulthandler.dump_traceback(crash_diagnostics._crash_file)
                    open(os.path.join(orders, "recorded"), "w").close()

    threading.Thread(target=obey, daemon=True).start()
    os._exit(engine_process.main(sys.argv[3:]))
    """
)


_STAMP = re.compile(r"_\d{8}_\d{6}(_\d+)?")  # 파일 이름의 날짜 · 시각


def _until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, "조건이 한도 안에 서지 않았다"
        time.sleep(0.02)


class _Engine:
    """실제 엔진을 띄우는 대리와, 그 엔진에 시키는 일 · 불린 콜백의 기록."""

    def __init__(self, tmp_path: Path, shared: Path | None = None) -> None:
        self._tmp_path = tmp_path
        self.data_dir = tmp_path / "engine-data" if shared is None else shared
        self.logs = self.data_dir / "logs"
        self.orders = tmp_path / "orders"
        self.orders.mkdir()
        script = tmp_path / "engine.py"
        script.write_text(_ENGINE, encoding="utf-8")
        self.command: list[str] | None = [
            *(sys.executable, str(script), str(ROOT), str(self.orders)),
            *("--engine", "--data-dir", str(self.data_dir)),
        ]
        self.made: list[ChildProcessTransport] = []
        self.calls: list[str] = []
        self.records: list[str] = []
        self._changed = threading.Condition()
        self._threads_before = set(threading.enumerate())  # 앞 테스트가 남긴 스레드
        self.client = EngineClient(self._launch)
        self.client.watch(partial(self.add, "died"), lambda _responsive: None, self._crashed)

    def _launch(self) -> ChildProcessTransport:
        self.add("launched")
        transport = ChildProcessTransport.launch(str(self.data_dir), command=self.command)
        self.made.append(transport)
        return transport

    def _crashed(self, record: str) -> None:
        self.records.append(record)
        self.add("crashed")

    def add(self, call: str) -> None:
        with self._changed:
            self.calls.append(call)
            self._changed.notify_all()

    def wait_for(self, call: str) -> None:
        with self._changed:
            assert self._changed.wait_for(lambda: call in self.calls, WAIT), self.calls

    def submit(self) -> EngineJob:
        """지원하지 않는 live 컨텐츠를 제출한다 — 네트워크 없이 바로 실패로 끝난다."""
        content = Content(
            url="https://example.invalid/video/1",
            content_type=ContentType.CHZZK_LIVE,
            output_path=str(self._tmp_path / "out.mp4"),
            download_path=str(self._tmp_path),
        )
        data = DownloadData.from_content(content)
        data.model.start()
        return self.client.submit(
            content, data=data, on_failed_key=lambda key, _counters: self.add(f"failed:{key}")
        )

    def start(self) -> EngineJob:
        """제출해 엔진을 띄우고 그 시도가 끝날 때까지 기다린다 — 엔진은 떠 있다."""
        job = self.submit()
        assert job.wait(WAIT), "ended가 오지 않았다"
        return job

    def order(self, name: str) -> None:
        (self.orders / name).touch()

    def names(self) -> list[str]:
        """로그 폴더의 충돌 기록 파일 이름 — 날짜 · 시각은 뺀다."""
        found = [path.name for path in self.logs.iterdir() if path.name.startswith("engine")]
        return sorted(_STAMP.sub("", name) for name in found if _STAMP.search(name))

    def pending(self) -> list[Path]:
        return sorted(self.logs.glob("engine_*.tmp"))

    def crashed(self) -> list[Path]:
        return sorted(self.logs.glob("engine-crash_*.log"))

    def wait_settled(self) -> None:
        """지금까지 띄운 엔진들의 파일 정리가 끝나기를 기다린다."""
        for transport in self.made:
            _until(lambda transport=transport: transport._settler is not None)
            transport._settler.join(WAIT)
            assert not transport._settler.is_alive()

    def readers(self) -> list[threading.Thread]:
        """이 대리의 통지 읽기 스레드 가운데 살아 있는 것.

        앞 테스트가 남긴 같은 이름의 스레드는 뺀다 — 같은 프로세스 전송의 읽기 스레드는 EOF가 없어 프로세스가
        끝날 때까지 남는다 (#898).
        """
        return [
            thread
            for thread in threading.enumerate()
            if thread.name == "EngineClient-reader" and thread not in self._threads_before
        ]

    def wait_readers_ended(self, readers: list[threading.Thread]) -> None:
        """받은 읽기 스레드가 모두 끝나기를 기다린다. 한도 안에 끝나지 않으면 실패한다."""
        for reader in readers:
            reader.join(WAIT)
            assert not reader.is_alive(), "통지 읽기 스레드가 끝나지 않았다"

    def leave_a_record(self) -> None:
        """엔진이 죽지 않고 충돌 기록만 남기게 한다 — Windows에서 처리된 예외가 남기는 것과 같은 상태."""
        self.order("record")
        done = self.orders / "recorded"
        deadline = time.monotonic() + WAIT
        while not done.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert done.exists(), "전제: 기록을 남겼다"
        assert [path for path in self.pending() if path.stat().st_size > 0]


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Engine]:
    """임시 데이터 폴더의 실제 엔진. 끝에 남은 프로세스를 끝낸다."""
    monkeypatch.delenv("CVDV2_DEBUG_CRASH", raising=False)
    made = _Engine(tmp_path)
    yield made
    for transport in made.made:
        transport.kill()


@pytest.fixture
def quiet_crashes() -> Iterator[None]:
    """Windows에서 자식이 충돌해도 오류 보고 창을 띄우지 않는다 — 자식은 이 프로세스의 오류 모드를 물려받는다."""
    if sys.platform != "win32":
        yield
        return
    import ctypes

    kernel = ctypes.windll.kernel32
    before = kernel.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    yield
    kernel.SetErrorMode(before)


def test_a_crash_is_kept_in_a_file_only_that_engine_wrote(engine: _Engine) -> None:
    """엔진이 충돌하면 그 엔진의 파일만 crash 이름이 되고 다음 엔진은 다른 파일을 열어야 한다.

    제출(엔진 뜸) → 엔진 충돌 → 다시 제출
    -> 기록 1개에 충돌한 함수 이름 · engine-crash_<시각>.log에 같은 함수 이름 · 새 엔진의 빈 .tmp
    """
    engine.start()
    engine.order("crash")
    engine.wait_for("died")
    engine.wait_for("crashed")
    engine.wait_settled()
    engine.start()

    assert engine.names() == ["engine-crash.log", "engine.tmp"]
    [kept], [opened] = engine.crashed(), engine.pending()
    assert "crash_for_the_test" in kept.read_text(encoding="ascii")
    assert opened.read_bytes() == b""
    assert len(engine.records) == 1
    assert "crash_for_the_test" in engine.records[0]


def test_the_handed_record_is_in_the_app_log_without_the_home_folder(
    engine: _Engine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """엔진이 충돌하면 앱 로그에 넘긴 것과 같은 기록이 남고, 둘 다 홈 폴더 경로가 없어야 한다.

    홈 폴더 = 엔진 스크립트가 있는 임시 폴더 → 제출 → 엔진 충돌
    -> child_transport의 ERROR 레코드 하나에 기록 전체, 기록에 "engine.py"는 있고 홈 폴더는 없다
    """
    engine.start()
    home = str(engine.orders.parent)
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)

    with caplog.at_level(logging.ERROR):
        engine.order("crash")
        engine.wait_for("crashed")

    [record] = engine.records
    logged = [r for r in caplog.records if record in r.getMessage()]
    assert [(r.name, r.levelno) for r in logged] == [
        ("app.download.child_transport", logging.ERROR)
    ]
    assert "engine.py" in record
    assert home not in record


@pytest.mark.parametrize("end", ["abandon", "shutdown"])
def test_an_engine_the_app_ended_is_not_reported_as_a_crash(engine: _Engine, end: str) -> None:
    """앱이 끝낸 엔진은 기록이 비어 있지 않아도 충돌로 넘기지 않고 파일 이름에 crash가 없어야 한다.

    제출 → 엔진이 죽지 않고 기록만 남김 → abandon(정지 뒤 강제 종료) 또는 shutdown(앱 종료)
    -> 엔진 끝남 · engine_<시각>.log에 기록 · crashed · died 없음
    """
    job = engine.start()
    engine.leave_a_record()

    getattr(engine.client, end)(*([job] if end == "abandon" else []))

    engine.wait_settled()
    engine.wait_readers_ended(engine.readers())
    assert engine.names() == ["engine.log"]
    assert "crashed" not in engine.calls
    assert "died" not in engine.calls


def test_an_engine_that_ended_normally_leaves_no_file(engine: _Engine) -> None:
    """충돌하지 않은 엔진이 앱 종료로 끝나면 충돌 기록 파일이 남지 않아야 한다.

    제출 → shutdown -> shutdown이 돌아온 뒤 충돌 기록 파일 0개
    """
    engine.start()
    assert engine.names() == ["engine.tmp"]

    engine.client.shutdown()

    assert engine.names() == []


def test_an_engine_that_died_without_a_record_is_not_reported_as_a_crash(engine: _Engine) -> None:
    """충돌 기록 없이 죽은 엔진은 죽음만 알리고 충돌로 넘기지 않아야 한다.

    제출 → 엔진이 기록 없이 종료 코드 1로 끝남 -> died 있음 · crashed 없음
    """
    engine.start()
    engine.order("exit")
    engine.wait_for("died")

    assert "crashed" not in engine.calls


def test_an_engine_that_never_opened_its_file_leaves_nothing(engine: _Engine) -> None:
    """엔진이 기록 파일을 열기 전에 끝나면 예약한 파일이 지워지고 충돌로 넘기지 않아야 한다.

    바로 끝나는 명령으로 엔진을 띄움 → 제출 -> died · 멈춤 실패 있음 · crashed 없음 · 파일 0개
    """
    engine.command = [sys.executable, "-c", "raise SystemExit(3)"]

    engine.start()
    engine.wait_for("died")
    engine.wait_settled()

    assert f"failed:{ENGINE_STOPPED_KEY}" in engine.calls
    assert "crashed" not in engine.calls
    assert engine.names() == []


def test_an_engine_that_could_not_be_launched_leaves_no_file(tmp_path: Path) -> None:
    """엔진을 띄우지 못하면 예약한 파일이 지워지고 OSError가 나야 한다.

    없는 실행 파일로 launch -> OSError · 충돌 기록 파일 0개
    """
    with pytest.raises(OSError):
        ChildProcessTransport.launch(str(tmp_path), command=[str(tmp_path / "missing")])

    assert list((tmp_path / "logs").glob("engine_*")) == []


def test_eof_and_process_end_report_one_crash_once(engine: _Engine) -> None:
    """통지 EOF와 프로세스 끝을 서로 다른 스레드가 보아도 한 충돌은 한 번만 넘겨야 한다.

    제출 → 엔진 충돌 → 죽음 콜백 뒤 다른 스레드 넷이 exited()를 부름 -> crashed 1번
    """
    engine.start()
    engine.order("crash")
    engine.wait_for("died")

    askers = [threading.Thread(target=engine.made[0].exited) for _ in range(4)]
    for asker in askers:
        asker.start()
    for asker in askers:
        asker.join(WAIT)
    engine.wait_settled()

    assert engine.calls.count("crashed") == 1


def test_a_restart_right_after_a_crash_keeps_the_first_record(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """충돌 기록을 읽는 중에 정지하고 다시 시작해도 첫 엔진의 기록이 온전히 넘어와야 한다.

    기록 읽기를 붙잡음 → 제출 → 엔진 충돌 → 정지(abandon · kill) → 다시 제출 → 읽기를 풂
    -> 풀기 전에 kill()이 돌아오고 둘째 엔진이 뜸 · 기록에 충돌한 함수 이름 · crash 파일 1개
    """
    entered, release = threading.Event(), threading.Event()
    read = CrashFile.crash_record

    def held(crash_file: CrashFile) -> str | None:
        entered.set()
        release.wait(WAIT)
        return read(crash_file)

    monkeypatch.setattr(CrashFile, "crash_record", held)
    job = engine.start()
    engine.order("crash")
    assert entered.wait(WAIT)

    engine.client.abandon(job)
    assert engine.made[0].kill()
    engine.start()

    assert engine.calls.count("launched") == 2
    assert "crashed" not in engine.calls
    release.set()
    engine.wait_for("crashed")
    _until(lambda: len(engine.crashed()) == 1)
    assert "crash_for_the_test" in engine.records[0]
    assert engine.names() == ["engine-crash.log", "engine.tmp"]


def test_a_stalled_record_does_not_hold_the_death_handling(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """충돌 기록 읽기가 돌아오지 않아도 죽음 콜백 · 프로세스 회수 · 읽기 스레드의 끝 · 다음 엔진이 이어져야 한다.

    기록 읽기를 붙잡음 → 제출 → 엔진 충돌
    -> 읽기를 풀기 전에 died · 통지 읽기 스레드 끝남 · 프로세스 회수 · 다시 제출한 시도가 끝남
    """
    release = threading.Event()

    def held(_crash_file: CrashFile) -> str | None:
        release.wait(WAIT)
        return None

    monkeypatch.setattr(CrashFile, "crash_record", held)
    engine.start()
    readers = engine.readers()
    assert readers, "전제: 통지를 읽는 스레드가 있다"
    engine.order("crash")
    try:
        engine.wait_for("died")
        engine.wait_readers_ended(readers)
        [transport] = engine.made
        _until(lambda: transport.exited() and transport.process.returncode is not None)
        engine.start()

        assert transport._settler.is_alive(), "전제: 읽기가 아직 붙잡혀 있다"
        assert engine.calls.count("launched") == 2
    finally:
        release.set()


@pytest.mark.parametrize("died_first", [True, False])
def test_the_first_end_mark_decides_the_verdict(engine: _Engine, died_first: bool) -> None:
    """엔진의 죽음과 앱의 끝내기 가운데 먼저 적힌 쪽이 충돌 판정을 정해야 한다.

    죽음 → 끝내기 -> _died True / 끝내기 → 죽음 -> _died False
    """
    engine.start()
    [transport] = engine.made
    marks = [transport._mark_died, transport._mark_closing]

    for mark in marks if died_first else reversed(marks):
        mark()

    assert transport._died is died_first
    assert transport.closing


def test_a_file_that_cannot_be_renamed_still_shows_the_crash(
    engine: _Engine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """이름을 바꾸지 못해도 충돌 콜백과 앱 로그의 기록은 그대로고, 다음 정리가 이름을 바꿔야 한다.

    os.rename이 PermissionError → 제출 → 엔진 충돌 -> crashed · ERROR 레코드 1개 · 내용이 든 .tmp
    → rename 복구 → settle_leftovers -> crash 파일 1개
    """

    def refuse(_source: str, _target: str) -> None:
        raise PermissionError("in use")

    with monkeypatch.context() as patched, caplog.at_level(logging.ERROR):
        patched.setattr(crash_files.os, "rename", refuse)
        engine.start()
        engine.order("crash")
        engine.wait_for("crashed")
        engine.wait_settled()

    assert len([r for r in caplog.records if engine.records[0] in r.getMessage()]) == 1
    [left] = engine.pending()
    assert left.stat().st_size > 0
    settle_leftovers(str(engine.logs), "engine")
    assert engine.names() == ["engine-crash.log"]


def test_two_apps_in_one_folder_only_see_their_own_engine(engine: _Engine, tmp_path: Path) -> None:
    """같은 데이터 폴더의 앱 둘 가운데 한쪽 엔진만 충돌하면 다른 앱은 그 기록을 넘기지 않아야 한다.

    앱 A · B가 엔진을 띄움 → B의 엔진 충돌 → A의 엔진이 기록 없이 종료 코드 1로 끝남
    -> B만 crashed · A는 died만 · crash 파일 1개 · .tmp 0개
    """
    folder = tmp_path / "other"
    folder.mkdir()
    other = _Engine(folder, shared=engine.data_dir)
    try:
        engine.start()
        other.start()
        assert len(engine.pending()) == 2

        other.order("crash")
        other.wait_for("crashed")
        engine.order("exit")
        engine.wait_for("died")
        engine.wait_settled()
        other.wait_settled()
    finally:
        for transport in other.made:
            transport.kill()

    assert "crashed" not in engine.calls
    assert engine.names() == ["engine-crash.log"]


def test_a_starting_app_leaves_the_running_engine_of_another_app(engine: _Engine) -> None:
    """다른 앱이 시작하며 남은 파일을 정리해도 도는 엔진의 파일은 그대로고 그 충돌이 기록되어야 한다.

    제출(엔진 뜸) → 정리 → 기록만 남김 → 정리 → 엔진 충돌
    -> 두 번의 정리 뒤 .tmp 그대로 · 충돌 뒤 crash 파일 1개에 충돌한 함수 이름
    """
    engine.start()
    before = engine.pending()
    assert len(before) == 1
    settle_leftovers(str(engine.logs), "engine")
    assert engine.pending() == before
    engine.leave_a_record()
    settle_leftovers(str(engine.logs), "engine")
    assert engine.pending() == before

    engine.order("crash")
    engine.wait_for("crashed")
    engine.wait_settled()

    [kept] = engine.crashed()
    assert "crash_for_the_test" in kept.read_text(encoding="ascii")


def test_a_failing_crash_callback_does_not_stop_the_death_handling(engine: _Engine) -> None:
    """충돌 콜백이 예외를 내도 엔진의 죽음 처리가 이어져야 한다.

    충돌 콜백이 RuntimeError → 제출 → 엔진 충돌 -> died가 온다
    """

    def broken(_record: str) -> None:
        engine.add("crashed")
        raise RuntimeError("broken")

    engine.client.watch(partial(engine.add, "died"), lambda _responsive: None, broken)
    engine.start()
    engine.order("crash")

    engine.wait_for("died")
    engine.wait_for("crashed")
    engine.wait_settled()
    assert engine.names() == ["engine-crash.log"]


@pytest.mark.parametrize(("value", "crashes"), [("engine", True), ("1", False)])
def test_the_debug_variable_crashes_only_the_engine(
    engine: _Engine, quiet_crashes: None, monkeypatch: pytest.MonkeyPatch, value: str, crashes: bool
) -> None:
    """CVDV2_DEBUG_CRASH=engine이면 제품 명령으로 띄운 엔진이 충돌하고, 앱용 값 1이면 충돌하지 않아야 한다.

    engine_command 그대로 → 제출 -> "engine": 기록에 crash_if_requested, "1": crashed · died 없음
    """
    monkeypatch.setenv("CVDV2_DEBUG_CRASH", value)
    engine.command = None

    engine.start()

    if crashes:
        engine.wait_for("crashed")
        assert "crash_if_requested" in engine.records[0]
    else:
        assert "crashed" not in engine.calls
        assert "died" not in engine.calls
