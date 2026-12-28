"""새로 켠 앱이 켜져 있는 앱을 끝내고 이어받는 사이 상대가 바뀌는 경우 (#917).

잠금은 실제 파일로 잰다. 켜져 있는 앱의 답(``_Exchange``)만 대역이다 — 답한 앱이 끝나고 다른 앱이 잠금을 얻는
순간을 정해진 차례로 만든다.
"""

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from app.system import instance_channel, instance_lock
from app.system.instance_channel import InstanceServer, meet_running_app
from app.system.instance_lock import Holder, InstanceLock
from app.system.process_identity import ProcessMark, mark_of
from app.views.main_window import VodDownloader
from app.views.running_instance import MainWindowDoor
from app.views.settings_dialog import SettingDialog

WAIT = 30  # 프로세스가 끝나기를 기다리는 한도(초)
OLD, NEW = "2.13.0", "2.14.0"  # 켜져 있는 앱 · 새로 켠 앱의 버전
A, C = ProcessMark(900_001, 1), ProcessMark(900_003, 3)  # 켜져 있던 앱 · 끼어든 앱의 표시
IGNORES_EOF = "import time; time.sleep(600)"  # 명령 파이프가 닫혀도 스스로 끝나지 않는 엔진


class Stage:
    """한 데이터 폴더의 잠금을 번갈아 쥐는 앱들과, 새로 켠 앱의 질문에 답하는 사용자."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder = str(folder)
        self.asked: list[tuple[str, str]] = []  # (서버 이름, 요청) — 보낸 차례
        self.answers: dict[tuple[str, str], Callable[[], dict | None]] = {}
        self.notices: list[tuple[str, Holder | None]] = []  # (안내 이름, 안내한 앱)
        self.during_notice: Callable[[], None] = lambda: None  # 안내가 떠 있는 동안 일어나는 일
        self.agrees = True
        self.lock: InstanceLock | None = None  # 지금 잠금을 쥔 앱
        self._monkeypatch = monkeypatch

    def hold(self, mark: ProcessMark, version: str, server: str) -> None:
        """잠금을 쥔 앱을 ``mark``로 바꾼다."""
        if self.lock is not None:
            self.lock.release()
        lock = InstanceLock(self.folder)
        with self._monkeypatch.context() as patch:
            patch.setattr(instance_lock, "mark_of", lambda _pid: mark)
            assert lock.claim(version)
        lock.announce(server, "system", "system")
        self.lock = lock

    def meet(self) -> bool:
        """새 버전을 켠다."""
        return meet_running_app(InstanceLock(self.folder), NEW, self)

    def _notice(self, name: str, running: Holder | None) -> bool:
        self.notices.append((name, running))
        assert len(self.notices) <= 3, "안내가 되풀이된다"
        self.during_notice()
        return self.agrees

    def replace_version(self, running: Holder, _version: str, _downloading: bool) -> bool:
        return self._notice("version", running)

    def end_silent(self, running: Holder | None) -> bool:
        return self._notice("silent", running)

    def cannot_end(self, running: Holder | None) -> None:
        self._notice("cannot", running)


@pytest.fixture
def stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stage]:
    """대기 한도를 줄이고 답을 대역으로 바꾼 무대 — 답을 정하지 않은 요청에는 답하지 않는다."""
    made = Stage(tmp_path, monkeypatch)

    class Exchange:
        def __init__(self, server: str, request: dict) -> None:
            key = (server, request["request"])
            made.asked.append(key)
            self.ended = threading.Event()
            self.answer = made.answers[key]() if key in made.answers else None
            if self.answer is not None:
                self.ended.set()

    real = instance_channel.end_process

    def end(mark: ProcessMark) -> bool:
        assert mark.pid != os.getpid(), "새 실행이 자기 자신을 끝내려 한다"
        return real(mark)

    monkeypatch.setattr(instance_channel, "end_process", end)
    monkeypatch.setattr(instance_channel, "_Exchange", Exchange)
    monkeypatch.setattr(instance_channel, "STARTING_SECONDS", 0.5)
    monkeypatch.setattr(instance_channel, "ANSWER_SECONDS", 0.2)
    monkeypatch.setattr(instance_channel, "QUIT_SECONDS", 0.5)
    monkeypatch.setattr(instance_channel, "ENGINE_SECONDS", 0.1)
    yield made
    if made.lock is not None:
        made.lock.release()


@pytest.fixture
def spawn() -> Iterator[Callable[[], subprocess.Popen]]:
    """스스로 끝나지 않는 프로세스를 띄우는 함수 — 엔진처럼 자기 그룹의 맨 앞이다."""
    made: list[subprocess.Popen] = []

    def launch() -> subprocess.Popen:
        made.append(
            subprocess.Popen(
                [sys.executable, "-c", IGNORES_EOF], start_new_session=sys.platform != "win32"
            )
        )
        return made[-1]

    yield launch
    for process in made:
        process.kill()
        process.wait(timeout=WAIT)


def _mark(process: subprocess.Popen) -> ProcessMark:
    mark = mark_of(process.pid)
    assert mark is not None, "전제: 프로세스가 돌고 있다"
    return mark


def _ends(process: subprocess.Popen) -> bool:
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return False
    return True


def _while_waiting(monkeypatch: pytest.MonkeyPatch, happens: Callable[[float], None]) -> None:
    """새 실행이 되풀이해 보는 사이의 쉬는 자리에서 ``happens``를 부른다."""
    clock = SimpleNamespace(monotonic=time.monotonic, sleep=happens)
    monkeypatch.setattr(instance_channel, "time", clock)


def _after_the_app_ends(
    monkeypatch: pytest.MonkeyPatch, app: subprocess.Popen, then: Callable[[], None]
) -> None:
    """강제로 끝낸 앱의 잠금이 풀리는 것을 흉내 낸다 — 끝낸 직후 ``then``을 부른다."""
    real = instance_channel.end_process

    def end(mark: ProcessMark) -> bool:
        ended = real(mark)
        if ended:
            app.wait(timeout=WAIT)
            then()
        return ended

    monkeypatch.setattr(instance_channel, "end_process", end)


def test_quit_is_not_sent_to_an_app_the_user_did_not_agree_to_end(stage: Stage) -> None:
    """안내가 떠 있는 동안 다른 앱이 잠금을 얻으면 그 앱에는 종료가 아니라 open을 요청해야 한다.

    A(2.13.0)를 끝내기로 고르는 사이 C(2.14.0)로 바뀜 -> 요청 (a, open) · (c, open), 새 실행은 끝남
    """
    stage.hold(A, OLD, "a")
    stage.answers["a", "open"] = lambda: {"answer": "different"}
    stage.answers["c", "open"] = lambda: {"answer": "shown"}
    stage.during_notice = lambda: stage.hold(C, NEW, "c")

    assert stage.meet() is False

    assert stage.asked == [("a", "open"), ("c", "open")]
    assert [name for name, _ in stage.notices] == ["version"]


def test_another_app_that_starts_while_the_old_one_quits_is_asked_to_open(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """종료를 시작한 앱 대신 다른 앱이 잠금을 얻으면 응답하지 않는다고 묻지 않고 그 앱에 연결해야 한다.

    A가 quitting으로 답하고 C가 잠금을 얻음 -> 마지막 요청 (c, open), 안내는 버전 안내 1번
    """
    stage.hold(A, OLD, "a")
    stage.answers["a", "open"] = lambda: {"answer": "different"}
    stage.answers["a", "quit"] = lambda: {"answer": "quitting"}
    stage.answers["c", "open"] = lambda: {"answer": "shown"}

    def replaced(_seconds: float) -> None:
        if stage.asked[-1] == ("a", "quit"):
            stage.hold(C, NEW, "c")

    _while_waiting(monkeypatch, replaced)

    assert stage.meet() is False

    assert stage.asked == [("a", "open"), ("a", "quit"), ("c", "open")]
    assert [name for name, _ in stage.notices] == ["version"]


def test_notice_describes_the_app_that_answered(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """답한 앱이 바로 끝나고 다른 앱이 잠금을 얻어도 안내에는 답한 앱의 정보가 있어야 한다.

    A가 답하고, 새 실행이 답을 보기 전에 C로 바뀜 -> 버전 안내의 앱은 A
    """
    stage.hold(A, OLD, "a")
    stage.answers["a", "open"] = lambda: None  # 답은 아래 sleep에서 도착한다
    stage.agrees = False
    exchanges: list = []
    made = instance_channel._Exchange

    def exchange(server: str, request: dict) -> object:
        exchanges.append(made(server, request))
        return exchanges[-1]

    def answered_then_replaced(_seconds: float) -> None:
        if len(exchanges) == 1 and not exchanges[0].ended.is_set():
            exchanges[0].answer = {"answer": "different"}
            exchanges[0].ended.set()
            stage.hold(C, "2.12.9", "c")

    monkeypatch.setattr(instance_channel, "_Exchange", exchange)
    _while_waiting(monkeypatch, answered_then_replaced)

    assert stage.meet() is False

    [(name, running)] = stage.notices
    assert (name, running.process, running.version) == ("version", A, OLD)


def test_engine_ends_even_if_another_app_takes_the_lock_first(
    stage: Stage, spawn: Callable[[], subprocess.Popen], monkeypatch: pytest.MonkeyPatch
) -> None:
    """강제로 끝낸 앱의 잠금을 다른 앱이 먼저 얻어도 끝낸 앱의 엔진은 끝나야 한다.

    응답 없는 앱과 엔진 · 끝내기 직후 C가 잠금을 얻음 -> 엔진 끝남, 마지막 요청 (c, open), 못 끝냈다는 안내 없음
    """
    app, engine = spawn(), spawn()
    stage.hold(_mark(app), NEW, "a")
    stage.lock.add_engine(engine.pid)
    stage.answers["c", "open"] = lambda: {"answer": "shown"}
    _after_the_app_ends(monkeypatch, app, lambda: stage.hold(C, NEW, "c"))

    assert stage.meet() is False

    assert _ends(engine)
    assert stage.asked[-1] == ("c", "open")
    assert [name for name, _ in stage.notices] == ["silent"]


def test_engine_started_during_the_notice_ends_before_the_lock_is_taken(
    stage: Stage, spawn: Callable[[], subprocess.Popen], monkeypatch: pytest.MonkeyPatch
) -> None:
    """안내가 떠 있는 동안 띄운 엔진도 끝나야 하고, 정리하는 동안 엔진 기록이 잠금 파일에 남아 있어야 한다.

    응답 없는 앱이 안내 중 엔진을 적음 -> 엔진 끝남 · 정리를 시작할 때 파일에 그 엔진 · 새 실행이 이어서 켜짐
    """
    app, engine = spawn(), spawn()
    app_mark, engine_mark = _mark(app), _mark(engine)
    stage.hold(app_mark, NEW, "a")
    stage.during_notice = lambda: stage.lock.add_engine(engine.pid)
    _after_the_app_ends(monkeypatch, app, lambda: stage.lock.release())
    recorded: list[Holder | None] = []
    real = instance_channel.end_group_after

    def end_group(leader: ProcessMark, wait: float) -> None:
        recorded.append(InstanceLock(stage.folder).holder())
        real(leader, wait)

    monkeypatch.setattr(instance_channel, "end_group_after", end_group)

    assert stage.meet() is True

    assert _ends(engine)
    [record] = recorded
    assert (record.process, record.engines) == (app_mark, (engine_mark,))


def test_app_that_ended_during_the_notice_is_not_reported_as_stuck(stage: Stage) -> None:
    """안내가 떠 있는 동안 앱이 스스로 끝났으면 못 끝냈다고 알리지 않고 이어서 켜져야 한다.

    A(도는 프로세스가 아님)가 안내 중 잠금을 놓음 -> True · 안내는 응답 없음 1번
    """
    stage.hold(A, NEW, "a")
    stage.during_notice = lambda: stage.lock.release()

    assert stage.meet() is True

    assert [name for name, _ in stage.notices] == ["silent"]


def test_engine_of_an_app_that_ended_by_itself_ends(
    stage: Stage, spawn: Callable[[], subprocess.Popen], monkeypatch: pytest.MonkeyPatch
) -> None:
    """끝내기 직전에 앱이 엔진을 띄우고 스스로 끝났어도 그 엔진은 끝나야 한다.

    안내 뒤 A가 엔진을 적고 잠금을 놓음 · end_process는 False -> True · 엔진 끝남
    """
    engine = spawn()
    stage.hold(A, NEW, "a")

    def already_ended(_mark: ProcessMark) -> bool:
        stage.lock.add_engine(engine.pid)
        stage.lock.release()
        return False

    monkeypatch.setattr(instance_channel, "end_process", already_ended)

    assert stage.meet() is True

    assert _ends(engine)


def test_app_that_cannot_be_ended_is_reported(stage: Stage) -> None:
    """끝내지 못한 앱이 잠금을 계속 쥐고 있으면 못 끝냈다고 알리고 새 실행은 끝나야 한다.

    A를 끝내지 못함 · 잠금은 A -> False · 안내 응답 없음 · 못 끝냄
    """
    stage.hold(A, NEW, "a")

    assert stage.meet() is False

    assert [name for name, _ in stage.notices] == ["silent", "cannot"]


def test_running_engines_stay_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """엔진을 여럿 띄워도 도는 엔진의 기록은 모두 남고 끝난 엔진만 빠져야 한다.

    pid 1 ~ 6을 차례로 적음 · 2번만 끝남 -> 1 · 3 · 4 · 5 · 6
    """
    lock = InstanceLock(str(tmp_path))
    assert lock.claim(NEW)
    monkeypatch.setattr(instance_lock, "mark_of", lambda pid: ProcessMark(pid, 1))
    monkeypatch.setattr(instance_lock, "is_running", lambda mark: mark.pid != 2)

    for pid in range(1, 7):
        lock.add_engine(pid)

    assert [engine.pid for engine in lock.holder().engines] == [1, 3, 4, 5, 6]
    lock.release()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows는 소켓 파일이 아니라 named pipe다")
def test_other_accounts_cannot_reach_the_server_socket(qapp: QApplication) -> None:
    """요청을 받는 소켓에는 다른 계정이 연결할 수 없어야 한다.

    listen() -> 소켓 파일을 소유자만 쓸 수 있거나(Linux), 위 폴더 하나를 소유자만 지날 수 있음
    """
    server = InstanceServer(SimpleNamespace(), NEW)
    path = Path(server.listen())
    try:
        assert path.is_socket(), "전제: 소켓이 열렸다"
        # macOS는 소켓 파일의 권한을 보지 않을 수 있어 폴더로만 판정한다
        file_blocks = sys.platform != "darwin" and not path.stat().st_mode & 0o077
        folder_blocks = any(not folder.stat().st_mode & 0o011 for folder in path.parents)
        assert file_blocks or folder_blocks, [oct(f.stat().st_mode) for f in (path, *path.parents)]
    finally:
        server.close()


def test_quit_request_does_not_wait_for_the_unsaved_settings_prompt(qtbot) -> None:
    """바뀐 값이 있는 설정 창이 떠 있어도 종료 요청은 저장할지 묻지 않고 메인 창을 닫아야 한다.

    설정 창 exec 중 값을 바꾸고 quit() -> 닫기 확인 창 없음 · 설정 창과 메인 창 닫힘
    """
    window = VodDownloader()
    window.monitorTimer.stop()
    window.show()
    door = MainWindowDoor(window)
    dialog = SettingDialog(window)
    prompts: list[int] = []
    dirty: list[bool] = []

    def prompted() -> str:
        prompts.append(1)
        return "back"

    dialog.askClose = prompted

    def change_and_quit() -> None:
        dialog.nidaut.setText("changed")
        dirty.append(dialog.isDirty())
        assert QApplication.activeModalWidget() is dialog
        door.quit()
        if dialog.isVisible():
            dialog.reject()  # 실패했을 때 exec에 갇히지 않게 한다

    QTimer.singleShot(50, change_and_quit)
    dialog.exec()

    qtbot.waitUntil(lambda: not window.isVisible())
    assert dirty == [True], "전제: 바뀐 값이 있다"
    assert prompts == []
