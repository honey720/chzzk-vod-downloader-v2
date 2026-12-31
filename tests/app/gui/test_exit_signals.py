"""앱이 끝나는 동안 워커 스레드의 시그널 — 이벤트 루프가 끝나면 막는다 (#928).

`QApplication`과 함께 Qt 객체가 지워지는 동안 워커 스레드가 시그널을 내면 프로세스가 죽는다.
"""

import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Qt, QThreadPool, Signal
from PySide6.QtWidgets import QApplication

import app.viewmodels.section_edit as section_edit
from app.download.engine_client import EngineClient
from app.system import thread_handoff
from app.system.thread_handoff import (
    MainCall,
    close_worker_signals,
    emit_from_worker,
    held_job_count,
    start_job,
)
from app.viewmodels import content_viewmodel
from app.viewmodels.content_viewmodel import FetchJob
from app.viewmodels.download_viewmodel import DownloadViewModel
from core.models.download_state import DownloadState
from core.models.events import DownloadCounters, ProgressEvent
from tests.app.gui.test_download_viewmodel_contract import FakeHandle, RecordingContent, _make_item

ROOT = Path(__file__).resolve().parents[3]
WAIT = 5  # 스레드 하나를 기다리는 한도(초)
SHORT = 0.05  # 기다리고 있는지 볼 때 쓰는 시간(초)


class _Receiver(QObject):
    """메인 스레드에서 받은 값을 적는다."""

    told = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.got: list[int] = []
        self.told.connect(self.got.append)

    def take(self, value: int) -> None:
        self.got.append(value)


@pytest.fixture(autouse=True)
def gate(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """테스트마다 새 문과 새 중계 객체를 쓴다 — 닫은 문이 다른 테스트에 남지 않게 한다."""
    monkeypatch.setattr(thread_handoff, "_gate", thread_handoff._SignalGate())
    monkeypatch.setattr(thread_handoff, "_relay", None)
    yield
    QApplication.processEvents()


def _on_worker(run: Callable[[], object]) -> None:
    """워커 스레드에서 `run`을 부르고 끝나기를 기다린다. 워커의 예외는 부른 쪽에서 다시 낸다."""
    errors: list[BaseException] = []

    def guarded() -> None:
        try:
            run()
        except BaseException as error:  # pytest의 실패(BaseException)도 넘긴다
            errors.append(error)

    worker = threading.Thread(target=guarded, daemon=True)
    worker.start()
    worker.join(WAIT)
    assert not worker.is_alive(), "워커 스레드가 끝나지 않았다"
    if errors:
        raise errors[0]


def test_main_call_after_closing_is_dropped() -> None:
    """닫은 뒤 워커가 `MainCall`을 부르면 메인 스레드의 대상에 닿지 않아야 한다.

    닫기 전 1 · 닫은 뒤 2 -> 받은 값 [1]
    """
    receiver = _Receiver()
    call = MainCall(receiver)

    _on_worker(lambda: call("take", 1))
    close_worker_signals()
    _on_worker(lambda: call("take", 2))
    QApplication.processEvents()

    assert receiver.got == [1]


def test_job_release_after_closing_is_dropped() -> None:
    """풀의 일이 도는 사이 닫으면 일을 놓으라는 `released`가 나지 않아야 한다.

    일이 도는 중에 닫음 → 일이 끝남 -> 붙잡은 일의 수 1 그대로
    """
    started, go = threading.Event(), threading.Event()

    def run() -> None:
        started.set()
        go.wait(WAIT)

    pool = QThreadPool()
    start_job(pool, SimpleNamespace(run=run))
    assert started.wait(WAIT)

    close_worker_signals()
    go.set()
    assert pool.waitForDone(WAIT * 1000)
    QApplication.processEvents()

    assert held_job_count() == 1


def test_closing_waits_for_a_signal_being_emitted() -> None:
    """워커가 시그널을 내는 도중에 닫으면 그 시그널이 끝난 뒤에 닫기가 돌아와야 한다.

    emit이 멈춰 있음 -> 닫기가 돌아오지 않음, emit을 풀어 줌 -> 닫기가 돌아옴
    """
    emitting, go, closed = threading.Event(), threading.Event(), threading.Event()

    def emit() -> None:
        emitting.set()
        go.wait(WAIT)

    def close() -> None:
        close_worker_signals()
        closed.set()

    threading.Thread(target=emit_from_worker, args=(emit,), daemon=True).start()
    assert emitting.wait(WAIT)
    threading.Thread(target=close, daemon=True).start()

    assert not closed.wait(SHORT), "내고 있는 시그널을 기다리지 않았다"
    go.set()
    assert closed.wait(WAIT)


def test_closing_gives_up_on_a_signal_that_does_not_finish(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """내고 있는 시그널이 한도 안에 끝나지 않으면 닫기가 경고를 남기고 돌아와야 한다.

    emit이 계속 멈춰 있음 · 한도 0.05초 -> 닫기가 돌아옴, thread_handoff의 경고 1건
    """
    monkeypatch.setattr(thread_handoff, "CLOSE_WAIT_SECONDS", SHORT)
    emitting, go = threading.Event(), threading.Event()

    def emit() -> None:
        emitting.set()
        go.wait(WAIT)

    worker = threading.Thread(target=emit_from_worker, args=(emit,), daemon=True)
    worker.start()
    assert emitting.wait(WAIT)

    _on_worker(close_worker_signals)

    assert [r.name for r in caplog.records if r.levelname == "WARNING"] == [thread_handoff.__name__]
    go.set()
    worker.join(WAIT)


def test_slot_on_the_main_thread_may_emit_again_and_wait_for_a_worker() -> None:
    """메인 스레드에서 낸 시그널의 슬롯이 다시 시그널을 내고 워커의 시그널을 기다려도 멈추지 않아야 한다.

    메인 emit → 슬롯 안에서 메인 emit 1번 · 워커 emit 1번을 기다림 -> 받은 값 [1, 2]
    """
    receiver = _Receiver()
    got: list[int] = []

    def slot() -> None:
        emit_from_worker(receiver.told.emit, 1)
        _on_worker(lambda: emit_from_worker(got.append, 2))

    emit_from_worker(slot)

    assert receiver.got + got == [1, 2]


def test_emit_error_does_not_keep_closing_waiting(caplog: pytest.LogCaptureFixture) -> None:
    """emit이 예외를 내면 그 예외가 그대로 나가고 닫기는 기다리지 않아야 한다.

    RuntimeError를 내는 emit -> RuntimeError, 이어서 닫기에 경고 없음
    """

    def broken() -> None:
        raise RuntimeError("deleted")

    def run() -> None:
        with pytest.raises(RuntimeError, match="deleted"):
            emit_from_worker(broken)

    _on_worker(run)
    close_worker_signals()
    thread_handoff.logger.warning("marker")

    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == ["marker"]


# ================================================================ MainCall을 거치지 않는 워커 시그널


def _fetch(monkeypatch: pytest.MonkeyPatch, fails: bool) -> tuple[Callable[[], None], list]:
    def fetch(*_args: object, **_kwargs: object) -> tuple[tuple, str]:
        if fails:
            raise ValueError("no video")
        return (), "video"

    monkeypatch.setattr(content_viewmodel.metadata_service, "fetch_content", fetch)
    job = FetchJob("https://v.invalid/1", {}, "")
    return job.run, [job, job.finished, job.error]


def _basis(monkeypatch: pytest.MonkeyPatch, fails: bool) -> tuple[Callable[[], None], list]:
    def probe(_item: object) -> None:
        if fails:
            raise ValueError("no video")

    monkeypatch.setattr(section_edit.section_basis, "probe_section_basis", probe)
    job = section_edit.SectionBasisJob(SimpleNamespace(vod_url="https://v.invalid/1"))
    return job.run, [job, job.finished, job.failed]


def _refit(monkeypatch: pytest.MonkeyPatch) -> tuple[Callable[[], None], list]:
    monkeypatch.setattr(section_edit.section_basis, "probe_section_basis", lambda _item: None)
    job = section_edit.SectionRefitJob(SimpleNamespace(vod_url="https://v.invalid/1"), 1)
    return job.run, [job, job.done]


def _size(monkeypatch: pytest.MonkeyPatch) -> tuple[Callable[[], None], list]:
    monkeypatch.setattr(section_edit, "section_file_bytes_of", lambda *_args: 1)
    job = section_edit.SectionSizeJob(object(), (), 1)
    return job.run, [job, job.done]


def _index(_monkeypatch: pytest.MonkeyPatch) -> tuple[Callable[[], None], list]:
    reporter = section_edit._IndexReleaseReporter()
    reporter._released.disconnect()  # 메모리 로그를 적는 타이머를 띄우지 않는다
    return lambda: reporter._onDying(0), [reporter, reporter._released]


JOBS = {
    "fetch": lambda m: _fetch(m, fails=False),
    "fetch-failed": lambda m: _fetch(m, fails=True),
    "basis": lambda m: _basis(m, fails=False),
    "basis-failed": lambda m: _basis(m, fails=True),
    "refit": _refit,
    "size": _size,
    "index-released": _index,
}


@pytest.mark.parametrize("name", JOBS)
def test_job_result_after_closing_is_dropped(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """닫은 뒤 끝난 백그라운드 일은 결과 시그널을 내지 않아야 한다.

    같은 일을 워커에서 두 번 돌림, 사이에 닫음 -> 시그널 1번
    """
    run, (_job, *signals) = JOBS[name](monkeypatch)
    emitted: list[int] = []
    for signal in signals:
        signal.connect(lambda *_: emitted.append(1), Qt.ConnectionType.DirectConnection)

    _on_worker(run)
    assert emitted == [1], "전제: 닫기 전에는 시그널이 난다"
    close_worker_signals()
    _on_worker(run)

    assert emitted == [1]


class _Engine(EngineClient):
    """엔진 대리 대역 — 엔진을 띄우지 않고 뷰모델이 건 콜백만 모은다."""

    def __init__(self) -> None:
        super().__init__(lambda: pytest.fail("엔진을 띄웠다"))
        self.callbacks: dict[str, Callable[..., None]] = {}

    def watch(self, on_died: Callable, on_responsive: Callable, on_crashed: Callable) -> None:
        self.callbacks.update(died=on_died, responsive=on_responsive, crashed=on_crashed)

    def submit(self, content: object, **kwargs: object) -> FakeHandle:
        callbacks = {name: value for name, value in kwargs.items() if name.startswith("on_")}
        self.callbacks.update(callbacks)
        return FakeHandle(kwargs["data"])


# 엔진 콜백의 이름 → (뷰모델이 내는 시그널, 콜백의 인자)
ENGINE_CALLBACKS = {
    "died": ("_engineDied", ()),
    "responsive": ("_engineResponsive", (False,)),
    "crashed": ("engineCrashed", ("stack",)),
    "on_progress": ("_engineProgress", (ProgressEvent(1, 2, 1.0),)),
    "on_merge_start": ("_engineMerge", ()),
    "on_accepted": ("_engineAccepted", (("a.mp4",),)),
    "on_finished_counters": ("_engineFinished", (DownloadCounters(),)),
    "on_failed_key": ("_engineFailed", ("key",)),
    "on_failed_record": ("_engineFailed", ("key", DownloadCounters(), None)),
    "state": ("_engineState", (DownloadState.FINISHED,)),
}


def test_engine_callbacks_after_closing_are_dropped() -> None:
    """닫은 뒤 엔진 스레드가 부른 콜백은 뷰모델의 시그널을 내지 않아야 한다.

    엔진에 건 콜백 전부를 워커에서 두 번씩 부름, 사이에 닫음 -> 콜백마다 시그널 1번
    """
    engine = _Engine()
    view = DownloadViewModel(RecordingContent(), service=engine)
    item = _make_item()
    view.start(item)
    view._prepareTimer.stop()
    engine.callbacks["state"] = view._make_state_relay(item, 1)
    assert set(engine.callbacks) == set(ENGINE_CALLBACKS), "전제: 콜백을 빠짐없이 부른다"
    emitted: list[str] = []
    for name in {signal for signal, _args in ENGINE_CALLBACKS.values()}:
        signal = getattr(view, name)
        if name != "engineCrashed":  # 메인 창이 잇는 시그널이라 여기서는 이은 것이 없다
            signal.disconnect()
        signal.connect(lambda *_, n=name: emitted.append(n), Qt.ConnectionType.DirectConnection)

    def call_all() -> None:
        for name, (_signal, args) in ENGINE_CALLBACKS.items():
            engine.callbacks[name](*args)

    expected = [signal for signal, _args in ENGINE_CALLBACKS.values()]
    _on_worker(call_all)
    assert emitted == expected, "전제: 닫기 전에는 시그널이 난다"
    close_worker_signals()
    _on_worker(call_all)

    assert emitted == expected


# ================================================================ 앱 진입점

# 앱을 켰다 닫고, 이벤트 루프가 끝난 뒤의 시그널이 버려지는지 적는다
_CLOSE_APP = """
import runpy
import sys

sys.path.insert(0, sys.argv[1])
from app import network
from app.system import crash_diagnostics, thread_handoff

mark = crash_diagnostics.mark_clean_exit


def mark_and_tell():
    late = []
    thread_handoff.emit_from_worker(late.append, 1)
    print("late", len(late), flush=True)
    print("retries stopped", network._closing.is_set(), flush=True)
    mark()


crash_diagnostics.mark_clean_exit = mark_and_tell
runpy.run_path(sys.argv[1] + "/tests/support/instance_app.py", run_name="__main__")
"""


def _open_and_close_app(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """진입점을 별도 프로세스로 켜고 창을 닫는다. 앱 데이터 폴더는 임시 폴더다."""
    names = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")
    env = {**os.environ, **dict.fromkeys(names, str(tmp_path)), "PYTHONIOENCODING": "utf-8"}
    env["QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"] = "1"  # 띄운 앱이 활성을 가져가지 않게
    command = tmp_path / "command"
    command.write_text("close", encoding="ascii")

    return subprocess.run(
        [sys.executable, "-c", _CLOSE_APP, str(ROOT), str(command)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        cwd=ROOT,
        env=env,
    )


def test_app_drops_worker_signals_after_the_event_loop_ends(tmp_path: Path) -> None:
    """앱의 이벤트 루프가 끝나면 그 뒤에 낸 시그널은 버려져야 한다.

    진입점을 별도 프로세스로 켜고 창을 닫음, 루프가 끝난 뒤 시그널 1번 -> 닿은 수 0, 종료 코드 0
    """
    done = _open_and_close_app(tmp_path)

    assert done.returncode == 0, done.stderr
    assert "late 0" in done.stdout.splitlines()


def test_app_stops_waiting_for_retries_after_the_event_loop_ends(tmp_path: Path) -> None:
    """앱의 이벤트 루프가 끝나면 429 뒤 다시 보내기를 기다리는 조회가 풀려 있어야 한다 (#934).

    진입점을 별도 프로세스로 켜고 창을 닫음 -> 기다림을 끝내는 표시가 켜짐, 종료 코드 0
    """
    done = _open_and_close_app(tmp_path)

    assert done.returncode == 0, done.stderr
    assert "retries stopped True" in done.stdout.splitlines()
