"""엔진 프로세스의 충돌 기록 넘기기 (#885) — 스스로 충돌한 엔진의 기록만, 다음 엔진이 뜨기 전에 넘긴다.

엔진은 실제 자식 프로세스다. 제품의 엔진 본체(``engine_process.main``)를 돌리면서, 데이터 폴더에 놓인 파일
이름을 보고 충돌 · 기록만 남기기 · 바로 끝나기를 한다.
"""

import logging
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from functools import partial
from pathlib import Path

import pytest

from app.download import child_transport
from app.download.child_transport import ChildProcessTransport
from app.download.engine_client import ENGINE_STOPPED_KEY, EngineClient, EngineJob
from core.models.content import Content, ContentType
from core.models.download_data import DownloadData

ROOT = Path(__file__).resolve().parents[3]
WAIT = 30.0  # 엔진 프로세스의 답을 기다리는 한도(초)
STALE = "Fatal Python error: Aborted\n\nThread 0x1 (most recent call first):\n  stale\n"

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


class _Engine:
    """실제 엔진을 띄우는 대리와, 그 엔진에 시키는 일 · 불린 콜백의 기록."""

    def __init__(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path
        self.data_dir = tmp_path / "engine-data"
        self.record_file = self.data_dir / "logs" / "engine-crash.log"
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

    def leave_a_record(self) -> None:
        """엔진이 죽지 않고 충돌 기록만 남기게 한다 — Windows에서 처리된 예외가 남기는 것과 같은 상태."""
        self.order("record")
        done = self.orders / "recorded"
        deadline = time.monotonic() + WAIT
        while not done.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert done.exists(), "전제: 기록을 남겼다"
        assert self.record_file.stat().st_size > 0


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


def test_a_crashed_engine_hands_over_its_record_before_the_next_engine_starts(
    engine: _Engine,
) -> None:
    """엔진이 충돌하면 그 기록이 죽음 콜백보다, 다음 엔진이 뜨는 것보다 먼저 와야 한다.

    제출(엔진 뜸) → 엔진 충돌 → 다시 제출
    -> launched · failed · crashed · died · launched · failed, 기록 1개에 충돌한 함수 이름,
       새 엔진이 뜬 뒤 engine-crash.log는 빈 파일
    """
    engine.start()
    engine.order("crash")
    engine.wait_for("died")
    engine.start()

    first_failure = next(call for call in engine.calls if call.startswith("failed:"))
    assert engine.calls == [
        *("launched", first_failure, "crashed", "died"),
        *("launched", first_failure),
    ]
    assert len(engine.records) == 1
    assert "crash_for_the_test" in engine.records[0]
    assert engine.record_file.read_bytes() == b""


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
        engine.wait_for("died")

    [record] = engine.records
    logged = [r for r in caplog.records if record in r.getMessage()]
    assert [(r.name, r.levelno) for r in logged] == [
        ("app.download.child_transport", logging.ERROR)
    ]
    assert "engine.py" in record
    assert home not in record


@pytest.mark.parametrize("end", ["abandon", "shutdown"])
def test_an_engine_the_app_ended_is_not_reported_as_a_crash(engine: _Engine, end: str) -> None:
    """앱이 끝낸 엔진은 충돌 기록이 비어 있지 않아도 충돌로 넘기지 않아야 한다.

    제출 → 엔진이 죽지 않고 기록만 남김 → abandon(정지 뒤 강제 종료) 또는 shutdown(앱 종료)
    -> 엔진 끝남 · 기록 파일은 비어 있지 않음 · crashed · died 없음
    """
    job = engine.start()
    engine.leave_a_record()

    getattr(engine.client, end)(*([job] if end == "abandon" else []))

    [transport] = engine.made
    assert transport.process.wait(WAIT) is not None
    readers = [t for t in threading.enumerate() if t.name == "EngineClient-reader"]
    for reader in readers:
        reader.join(WAIT)
    assert engine.record_file.stat().st_size > 0
    assert "crashed" not in engine.calls
    assert "died" not in engine.calls


def test_an_engine_that_died_without_a_record_is_not_reported_as_a_crash(engine: _Engine) -> None:
    """충돌 기록 없이 죽은 엔진은 죽음만 알리고 충돌로 넘기지 않아야 한다.

    제출 → 엔진이 기록 없이 종료 코드 1로 끝남 -> died 있음 · crashed 없음
    """
    engine.start()
    engine.order("exit")
    engine.wait_for("died")

    assert "crashed" not in engine.calls


def test_a_record_left_by_an_earlier_engine_is_not_reported_again(engine: _Engine) -> None:
    """엔진이 기록 파일을 열기 전에 끝나면 앞 엔진이 남긴 기록을 넘기지 않아야 한다.

    engine-crash.log = 앞 엔진의 스택, 바로 끝나는 명령으로 엔진을 띄움 → 제출
    -> died · 멈춤 실패 있음 · crashed 없음 · 파일 그대로
    """
    engine.record_file.parent.mkdir(parents=True)
    engine.record_file.write_text(STALE, encoding="ascii")
    engine.command = [sys.executable, "-c", "raise SystemExit(3)"]

    engine.start()
    engine.wait_for("died")

    assert f"failed:{ENGINE_STOPPED_KEY}" in engine.calls
    assert "crashed" not in engine.calls
    assert engine.record_file.read_text(encoding="ascii") == STALE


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

    assert engine.calls.count("crashed") == 1


def test_the_other_end_watcher_waits_until_the_crash_was_handed_over(engine: _Engine) -> None:
    """충돌 콜백이 도는 동안 프로세스 끝을 본 다른 스레드는 콜백이 끝난 뒤에 돌아와야 한다.

    충돌 콜백을 붙잡음 → 제출 → 엔진 충돌 → 다른 스레드가 exited() → 콜백을 풂
    -> 풀기 전에는 exited()가 0.3초 동안 돌아오지 않음 · 푼 뒤 돌아옴
    """
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    def held(_record: str) -> None:
        entered.set()
        release.wait(WAIT)

    def ask() -> None:
        engine.made[0].exited()
        returned.set()

    engine.client.watch(partial(engine.add, "died"), lambda _responsive: None, held)
    engine.start()
    engine.order("crash")
    assert entered.wait(WAIT)
    deadline = time.monotonic() + WAIT
    while not engine.made[0]._ended() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert engine.made[0]._ended(), "전제: 엔진이 끝났다"
    threading.Thread(target=ask, daemon=True).start()

    early = returned.wait(0.3)
    release.set()

    assert not early
    assert returned.wait(WAIT)


def test_stopping_waits_for_the_record_being_read(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """충돌 기록을 읽는 중에 그 엔진을 강제 종료하면 다 읽은 뒤에 돌아와야 한다.

    기록 읽기를 붙잡음 → 제출 → 엔진 충돌 → 다른 스레드가 kill() → 읽기를 풂
    -> 풀기 전에는 kill()이 0.3초 동안 돌아오지 않음 · 푼 뒤 돌아옴 · 기록에 충돌한 함수 이름
    """
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    read = child_transport.read_crash_record

    def held(path: str) -> str:
        entered.set()
        release.wait(WAIT)
        return read(path)

    def stop() -> None:
        engine.made[0].kill()
        returned.set()

    monkeypatch.setattr(child_transport, "read_crash_record", held)
    monkeypatch.setattr(child_transport, "KILL_WAIT_SECONDS", WAIT)
    engine.start()
    engine.order("crash")
    assert entered.wait(WAIT)
    threading.Thread(target=stop, daemon=True).start()

    early = returned.wait(0.3)
    release.set()

    assert not early
    assert returned.wait(WAIT)
    engine.wait_for("crashed")
    assert "crash_for_the_test" in engine.records[0]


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
    assert "crashed" in engine.calls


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
        engine.wait_for("died")
        assert "crash_if_requested" in engine.records[0]
    else:
        assert "crashed" not in engine.calls
        assert "died" not in engine.calls
