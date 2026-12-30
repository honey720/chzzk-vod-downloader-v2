"""앱을 데이터 폴더마다 하나만 켜는지 — 실제 앱 프로세스를 둘 띄워 잰다 (#917)."""

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from app.system import instance_lock
from app.system.instance_lock import LOCK_NAME, Holder, InstanceLock
from app.system.process_identity import ProcessMark, end_process, is_running, mark_of
from app.views.main_window import VodDownloader
from app.views.running_instance import MainWindowDoor
from core.utils.logging_setup import redact_home

ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = ROOT / "tests" / "support" / "instance_app.py"
WAIT = 60  # 앱 하나가 뜨거나 끝나기를 기다리는 한도(초) — 느린 CI 기준
HOMES = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")


class App:
    """별도 프로세스로 켠 앱 하나 — 출력 줄을 스레드가 모은다."""

    def __init__(self, home: Path, number: int, **env: str) -> None:
        self.home = home
        self.command_file = home / f"command-{number}"
        values = {**os.environ, **dict.fromkeys(HOMES, str(home)), "PYTHONIOENCODING": "utf-8"}
        # 띄운 앱이 pytest의 활성을 가져가지 않게 한다 — macOS의 Qt만 읽는다
        values["QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"] = "1"
        self._lines: queue.Queue[str] = queue.Queue()
        self.output: list[str] = []  # 지금까지 꺼낸 줄
        self.process = subprocess.Popen(
            [sys.executable, str(LAUNCHER), str(ROOT), str(self.command_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            cwd=ROOT,
            env={**values, **env},
        )
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self._lines.put(line.rstrip("\n"))

    def line(self, start: str) -> str:
        """``start``로 시작하는 줄이 나올 때까지 기다려 그 줄을 돌려준다."""
        deadline = time.monotonic() + WAIT
        while (left := deadline - time.monotonic()) > 0:
            try:
                self.output.append(self._lines.get(timeout=left))
            except queue.Empty:
                break
            if self.output[-1].startswith(start):
                return self.output[-1]
        raise AssertionError(f"「{start}」 줄이 없다:\n" + "\n".join(self.output))

    def tell(self, command: str) -> None:
        """명령 하나를 넘기고 앱이 받을 때까지 기다린다."""
        part = self.command_file.with_suffix(".part")
        part.write_text(command, encoding="ascii")
        part.replace(self.command_file)
        self.line(f"done {command}")

    def finish(self) -> int:
        """프로세스가 스스로 끝나기를 기다리고 남은 출력을 모은다 — 종료 코드."""
        code = self.process.wait(timeout=WAIT)
        self._reader.join(timeout=WAIT)
        while not self._lines.empty():
            self.output.append(self._lines.get())
        return code

    def ends_cleanly(self) -> None:
        """프로세스가 스스로 끝나기를 기다리고 종료 코드가 0인지 본다 — 아니면 출력과 충돌 기록을 보인다 (#928)."""
        code = self.finish()
        if code != 0:
            pytest.fail(f"종료 코드 {code}\n{self.evidence()}", pytrace=False)

    def evidence(self) -> str:
        """앱의 출력과 임시 홈에 남은 충돌 기록 — 임시 홈 · 저장소 · 사용자 홈의 경로를 가린다."""
        parts = ["-- 출력", *self.output]
        records = [p for kind in ("app_*.tmp", "app-crash_*.log") for p in self.home.rglob(kind)]
        for path in sorted(records):
            parts += [f"-- {path.name}", path.read_text(encoding="utf-8", errors="replace")]
        text = "\n".join(parts)
        for folder, shown in ((self.home, "<home>"), (ROOT, "<repo>")):
            text = redact_home(text, str(folder)).replace("~", shown)
        return redact_home(text)

    def said(self, start: str) -> list[str]:
        """꺼낸 줄 가운데 ``start``로 시작하는 것."""
        while not self._lines.empty():
            self.output.append(self._lines.get())
        return [line for line in self.output if line.startswith(start)]


def _holder(home: Path) -> Holder:
    """잠금을 쥔 앱이 적어 둔 정보 — 실제 앱의 pid다(Windows의 venv는 띄운 프로세스와 다르다)."""
    [path] = home.rglob(LOCK_NAME)
    holder = InstanceLock(str(path.parent)).holder()
    assert holder is not None
    return holder


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[..., App]]:
    """앱을 켜는 함수 — ``home``이 같으면 데이터 폴더가 같다. 남은 앱은 끝에 강제로 끝낸다."""
    apps: list[App] = []
    homes: set[Path] = set()

    def launch(home: str = "home", **env: str) -> App:
        folder = tmp_path / home
        folder.mkdir(exist_ok=True)
        homes.add(folder)
        apps.append(App(folder, len(apps), **env))
        return apps[-1]

    yield launch
    for folder in homes:
        for path in folder.rglob(LOCK_NAME):
            holder = InstanceLock(str(path.parent)).holder()
            for mark in (holder.process, *holder.engines) if holder is not None else ():
                end_process(mark)
    for app in apps:
        app.process.kill()
        app.process.wait(timeout=WAIT)


def test_second_start_brings_the_first_window_forward_and_ends(start, tmp_path: Path) -> None:
    """같은 데이터 폴더로 또 켜면 첫 창이 앞으로 오고 둘째는 창 없이 끝나야 한다.

    첫 앱이 뜬 뒤 둘째를 켬 -> 첫 앱 front 1번 · 둘째 종료 코드 0 · ready와 notice 없음 · 잠금은 첫 앱
    """
    first = start()
    first.line("ready")
    before = _holder(tmp_path / "home").process

    second = start()

    second.ends_cleanly()
    first.line("front")
    assert second.said("ready") == second.said("notice") == []
    assert _holder(tmp_path / "home").process == before
    assert is_running(before)


def test_only_the_app_that_stays_open_checks_for_updates(start) -> None:
    """같은 데이터 폴더로 또 켜면 새 버전 확인은 켜져 있는 앱만 한 번 해야 한다 (#919).

    첫 앱이 뜨고 확인한 뒤 둘째를 켬 -> 첫 앱 front 1번 · release-check 1번, 둘째 종료 코드 0 · release-check 0번
    """
    first = start()
    first.line("release-check")

    second = start()
    assert second.finish() == 0
    first.line("front")
    assert len(first.said("release-check")) == 1
    assert second.said("release-check") == []


def test_second_start_restores_a_minimized_window(start) -> None:
    """첫 창이 최소화돼 있으면 또 켰을 때 최소화가 풀려야 한다.

    minimize 뒤 둘째를 켬 -> front의 앞 True · 뒤 False
    """
    first = start()
    first.line("ready")
    first.tell("minimize")

    start().ends_cleanly()

    assert first.line("front") == "front True False"


def test_app_starts_again_after_the_first_was_killed(start, tmp_path: Path) -> None:
    """첫 앱이 강제로 끝났으면 다음 실행은 묻지 않고 켜져야 한다.

    첫 앱을 강제로 끝냄(잠금 파일은 남음) -> 둘째 ready · notice 없음
    """
    first = start()
    first.line("ready")
    assert end_process(_holder(tmp_path / "home").process)
    first.finish()
    assert list((tmp_path / "home").rglob(LOCK_NAME)), "전제: 잠금 파일이 남아 있다"

    second = start()

    second.line("ready")
    assert second.said("notice") == []


def test_app_with_another_data_folder_starts_beside_the_first(start, tmp_path: Path) -> None:
    """데이터 폴더가 다르면 첫 앱이 켜져 있어도 둘째가 켜져야 한다.

    home · other -> 둘 다 ready, 첫 앱의 front 없음
    """
    first = start("home")
    first.line("ready")

    second = start("other")

    second.line("ready")
    assert first.said("front") == []
    assert is_running(_holder(tmp_path / "home").process)


@pytest.mark.parametrize("flag", ["--engine", "--engine-check"])
def test_engine_runs_while_the_app_is_open(start, tmp_path: Path, flag: str) -> None:
    """앱이 켜져 있어도 엔진 실행은 막히지 않고 끝까지 돌아야 한다.

    같은 데이터 폴더로 CVDv2.py --engine(입력 EOF) · --engine-check
    -> 종료 코드 0, engine.log의 시작 줄(--engine) · 결과 "ok": true(--engine-check), 첫 앱의 front 없음
    """
    first = start()
    first.line("ready")
    [lock] = (tmp_path / "home").rglob(LOCK_NAME)
    arguments = [flag, "--data-dir", str(lock.parent)] if flag == "--engine" else [flag]

    done = subprocess.run(
        [sys.executable, str(ROOT / "CVDv2.py"), *arguments],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=WAIT,
        cwd=ROOT,
        env={**os.environ, **dict.fromkeys(HOMES, str(tmp_path / "home"))},
    )

    assert done.returncode == 0, done.stderr
    if flag == "--engine":
        log = (lock.parent / "logs" / "engine.log").read_text(encoding="utf-8")
        assert "엔진 프로세스 시작" in log
    else:
        assert '"ok": true' in done.stdout
    assert first.said("front") == []


def test_silent_app_is_left_alone_when_the_user_closes_the_notice(start, tmp_path: Path) -> None:
    """켜져 있는 앱이 답하지 않으면 한도 뒤에 묻고, 닫기를 고르면 그 앱을 두고 끝나야 한다.

    첫 앱 hang · 한도 1초 · 닫기 -> 둘째 notice(응답하지 않음) 1번 · 종료 코드 0 · 첫 앱은 돌고 있음
    """
    first = start()
    first.line("ready")
    first.tell("hang")

    second = start(TEST_ANSWER_SECONDS="1", TEST_CHOICE="close")

    second.ends_cleanly()
    [notice] = second.said("notice")
    assert "does not respond" in notice or "응답하지 않습니다" in notice
    assert second.said("ready") == []
    assert is_running(_holder(tmp_path / "home").process)


def test_silent_app_and_its_engine_end_when_the_user_chooses_so(start, tmp_path: Path) -> None:
    """응답하지 않는 앱을 끝내기로 고르면 그 앱과 엔진이 끝나고 새 앱이 켜져야 한다.

    첫 앱 engine(macOS · Linux는 엔진도 멈춰 둠) → hang · 한도 1초 · 끝내기
    -> 첫 앱 · 엔진 프로세스 없음, 둘째 ready
    """
    first = start()
    first.line("ready")
    first.tell("engine")
    holder = _holder(tmp_path / "home")
    [engine] = holder.engines
    assert is_running(engine), "전제: 엔진이 돌고 있다"
    if sys.platform != "win32":
        os.kill(engine.pid, signal.SIGSTOP)  # 명령 파이프 EOF를 받아도 스스로 끝나지 못한다
    first.tell("hang")

    try:
        second = start(TEST_ANSWER_SECONDS="1", TEST_CHOICE="end")

        second.line("ready")
        assert len(second.said("notice")) == 1
        assert not is_running(holder.process)
        assert not is_running(engine)
        assert _holder(tmp_path / "home").process != holder.process
    finally:
        end_process(engine)  # 실패했으면 멈춰 둔 엔진이 남는다


def test_other_version_asks_and_leaves_the_running_app_when_closed(start, tmp_path: Path) -> None:
    """버전이 다르면 두 버전을 알리며 묻고, 닫기를 고르면 켜져 있는 앱을 건드리지 않아야 한다.

    2.13.0이 켜진 채 2.14.0을 켬 · 닫기 -> notice에 두 버전 · 첫 앱 front 없음 · 돌고 있음
    """
    first = start(TEST_VERSION="2.13.0")
    first.line("ready")

    second = start(TEST_VERSION="2.14.0", TEST_CHOICE="close")

    second.ends_cleanly()
    [notice] = second.said("notice")
    assert "2.13.0" in notice and "2.14.0" in notice
    assert second.said("ready") == first.said("front") == []
    assert is_running(_holder(tmp_path / "home").process)


def test_other_version_replaces_the_running_app_after_it_quits(start, tmp_path: Path) -> None:
    """버전이 다를 때 끝내기를 고르면 켜져 있는 앱이 정상 종료하고 새 버전이 켜져 있어야 한다.

    2.13.0이 켜진 채 2.14.0을 켬 · 끝내기 -> 첫 앱 종료 코드 0(강제 종료 아님), 둘째 ready · 잠금의 버전 2.14.0
    """
    first = start(TEST_VERSION="2.13.0")
    first.line("ready")

    second = start(TEST_VERSION="2.14.0", TEST_CHOICE="end")

    first.ends_cleanly()
    second.line("ready")
    second.tell("minimize")  # 묻는 창이 닫힌 일로 앱이 끝나지 않고 이벤트 루프가 돈다
    assert len(second.said("notice")) == 1
    assert _holder(tmp_path / "home").version == "2.14.0"


def test_start_right_after_closing_waits_for_the_first_to_end(start) -> None:
    """닫은 앱이 아직 끝나는 중이면 또 켠 앱은 묻지 않고 기다렸다가 켜져야 한다.

    첫 앱 slow-close(닫힌 뒤 3초 동안 잠금을 쥠) -> 둘째 ready · notice 없음, 첫 앱 종료 코드 0
    """
    first = start()
    first.line("ready")
    first.tell("slow-close")

    second = start()

    second.line("ready")
    assert second.said("notice") == []
    first.ends_cleanly()


def test_failure_message_shows_the_crash_record_without_personal_paths(
    start, tmp_path: Path
) -> None:
    """앱이 충돌로 끝나면 실패 메시지에 출력과 충돌 기록이 나오고 개인 폴더 경로는 없어야 한다 (#928).

    CVDV2_DEBUG_CRASH=1로 켠 앱 -> 메시지에 종료 코드 · 충돌한 함수 crash_if_requested,
    임시 홈 · 저장소 · 사용자 홈의 경로 없음
    """
    app = start(CVDV2_DEBUG_CRASH="1")

    with pytest.raises(pytest.fail.Exception) as failure:
        app.ends_cleanly()

    message = str(failure.value)
    assert "종료 코드" in message
    assert "crash_if_requested" in message
    for folder in (tmp_path, ROOT, Path.home()):
        assert str(folder) not in message


def test_app_starts_when_the_folder_cannot_be_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """저장 위치가 잠금을 지원하지 않으면 켜도 된다고 답하고 까닭을 로그에 남겨야 한다.

    _try_lock이 OSError -> claim True, 경고에 OSError의 글
    """

    def unsupported(_descriptor: int) -> bool:
        raise OSError("locks are not supported here")

    monkeypatch.setattr(instance_lock, "_try_lock", unsupported)

    assert InstanceLock(str(tmp_path)).claim("2.13.0") is True
    assert "locks are not supported here" in caplog.text


def test_process_with_another_start_time_is_not_ended() -> None:
    """pid가 같아도 시작 시각이 다르면 그 프로세스를 끝내지 않아야 한다.

    도는 프로세스 · 시작 시각 + 1 -> end_process False · 계속 돎, 맞는 표시 -> True · 끝남
    """
    process = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    )
    try:
        mark = mark_of(process.pid)
        assert mark is not None

        assert end_process(ProcessMark(mark.pid, mark.started + 1)) is False
        assert is_running(mark)

        assert end_process(mark) is True
        process.wait(timeout=WAIT)
        assert not is_running(mark)
    finally:
        process.kill()
        process.communicate()


def test_quit_request_closes_the_window_while_it_asks_about_a_download(
    qtbot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """받는 중 확인 창이 떠 있을 때 종료 요청이 오면 다시 묻지 않고 메인 창이 닫혀야 한다.

    받는 중 · close()가 띄운 확인 창에서 quit() -> 확인 창 1번 · 받기 중지 1번 · 창 닫힘
    """
    window = VodDownloader()
    window.monitorTimer.stop()
    door = MainWindowDoor(window)
    state = {"downloading": True, "stopped": 0}
    monkeypatch.setattr(window.downloadViewModel, "isDownloading", lambda: state["downloading"])

    def stop() -> None:
        state["downloading"] = False
        state["stopped"] += 1

    monkeypatch.setattr(window, "stopDownload", stop)
    asked: list[int] = []
    ask = QMessageBox.warning

    def counted(*args: object) -> QMessageBox.StandardButton:
        asked.append(1)
        return ask(*args)

    monkeypatch.setattr(QMessageBox, "warning", counted)
    QTimer.singleShot(50, door.quit)

    window.close()

    qtbot.waitUntil(lambda: not window.isVisible())
    assert (len(asked), state["stopped"]) == (1, 1)
