"""엔진 프로세스 진입 · 자식 프로세스 전송 테스트 (#825).

실제 자식 프로세스(``CVDv2.py --engine``)를 띄우는 테스트는 데이터 폴더를 임시 폴더로 넘긴다. 엔진이
받는 일은 지원하지 않는 컨텐츠 종류(``live``)로 바로 실패시킨다 — 네트워크에 닿지 않는다.
"""

import json
import os
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import pytest

from app.download import child_transport, engine_check, engine_process
from app.download.child_transport import ChildProcessTransport
from app.download.engine_client import ENGINE_STOPPED_KEY, EngineClient
from app.system import platform_adapter, settings
from core.models.content import Content, ContentType
from core.models.download_data import DownloadData
from core.models.engine_wire import PROTOCOL, HelloCommand, decode
from tests.support.layers import ROOT_DIR

# Windows venv의 python.exe는 실제 인터프리터를 자식으로 다시 띄우는 런처다 — 그때는 띄운 프로세스 pid와
# 엔진(인터프리터) pid가 다르다. 실행 파일 · 런처 없는 인터프리터는 같다
VENV_LAUNCHER = sys.platform == "win32" and sys.executable != getattr(
    sys, "_base_executable", sys.executable
)
WAIT = 15.0  # 자식 프로세스가 뜨고 답하기를 기다리는 한도(초) — 파이썬 시작 · import 포함
GONE_WAIT = 10.0  # 앱이 죽은 뒤 엔진이 끝나기를 기다리는 한도(초)

# 엔진을 띄우고 엔진 pid를 한 줄 찍은 뒤 기다리는 앱 대역. 인자: 데이터 폴더 · "engine" | "sleeper"
_APP_STAND_IN = r"""
import sys, time
from app.download.child_transport import ChildProcessTransport

data_dir, mode = sys.argv[1], sys.argv[2]
# sleeper: 명령 파이프를 읽지 않는 자식 — EOF로는 끝나지 않는다. 잡 객체만 끝낼 수 있다
command = None if mode == "engine" else [sys.executable, "-c", "import time; time.sleep(120)"]
transport = ChildProcessTransport.launch(data_dir, command=command)
if mode == "engine":
    transport.receive()  # ready를 받고 첫 heartbeat까지 — 엔진이 다 떴다
# engine: ready가 실은 엔진 pid(Windows venv 런처를 거쳐도 실제 엔진) · sleeper: 띄운 프로세스 pid
print(transport.ready.pid if mode == "engine" else transport.process.pid, flush=True)
time.sleep(120)
"""

# 표준 입출력을 잡은 뒤 다른 글을 쓰고 통지 한 줄을 쓴다
_STRAY_WRITER = r"""
import os
from app.download.engine_process import claim_stdio, write_line

commands, notices = claim_stdio()
print("stray print")
os.write(1, b"stray fd write\n")
write_line(notices, '{"t":"heartbeat","rss":1}')
"""

# HTTP/2를 켰는지를 엔진이 읽는 함수로 읽어 한 줄 찍는다
_HTTP2_ECHO = (
    "import sys; from core.engine.http2_route import http2_enabled;"
    " sys.stdout.buffer.write(repr(http2_enabled()).encode() + b'\\n'); sys.stdout.flush()"
)

# 명령 한 줄을 바이트 그대로 받아 repr로 돌려준다
_RAW_ECHO = (
    "import sys; sys.stdout.buffer.write(repr(sys.stdin.buffer.readline()).encode() + b'\\n');"
    " sys.stdout.flush()"
)


def _call_with_timeout(call: Callable[[], object], seconds: float = WAIT) -> object:
    """다른 스레드에서 부르고 한도 안에 끝난 결과를 돌려준다 — 막히면 테스트를 실패시킨다."""
    result: list[object] = []
    thread = threading.Thread(target=lambda: result.append(call()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert result, f"{seconds}초 안에 돌아오지 않았다"
    return result[0]


def _alive(pid: int) -> bool:
    """그 pid의 프로세스가 아직 도는지(좀비는 끝난 것으로 본다)."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel32.OpenProcess(0x00100000, 0, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _gone_within(pid: int, seconds: float) -> bool:
    """한도 안에 그 프로세스가 끝나는지."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


def _reaped_within(process: subprocess.Popen, seconds: float) -> bool:
    """한도 안에 제품이 그 프로세스를 회수하는지.

    returncode만 읽는다 — poll은 테스트가 대신 회수해 제품이 회수하지 않은 결함을 가린다.
    """
    deadline = time.monotonic() + seconds
    while process.returncode is None and time.monotonic() < deadline:
        time.sleep(0.01)
    return process.returncode is not None


def _force_end(pid: int) -> None:
    """테스트가 남긴 프로세스를 끝낸다 — 실패한 테스트가 자식을 남기지 않게."""
    if not _alive(pid):
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, 9)


def _child_left_after_app_dies(data_dir: Path, mode: str) -> bool:
    """앱 대역이 엔진(또는 sleeper)을 띄운 뒤 강제로 죽으면, 그 자식이 한도 안에 끝나는지."""
    app = subprocess.Popen(
        [sys.executable, "-c", _APP_STAND_IN, str(data_dir), mode],
        stdout=subprocess.PIPE,
        cwd=ROOT_DIR,
    )
    try:
        line = _call_with_timeout(app.stdout.readline)
        child = int(line)
    finally:
        app.kill()
        app.wait()
    try:
        return not _gone_within(child, GONE_WAIT)
    finally:
        _force_end(child)


@pytest.fixture
def child(tmp_path: Path) -> Iterator[ChildProcessTransport]:
    """실제 엔진 프로세스를 띄운 전송. 끝에 명령 파이프를 닫아 끝낸다."""
    transport = ChildProcessTransport.launch(str(tmp_path))
    yield transport
    transport.close()
    if transport.process.poll() is None:
        transport.process.kill()
    transport.process.wait()


def test_engine_answers_hello_with_ready_and_its_pid(child: ChildProcessTransport) -> None:
    """엔진 프로세스는 hello에 프로토콜 번호와 자기 pid를 실은 ready로 답해야 한다.

    ChildProcessTransport.launch(임시 폴더) → 첫 통지를 읽음(ready 뒤 heartbeat)
    -> ready.protocol == PROTOCOL · ready.pid == 띄운 프로세스 pid(Windows venv 런처면 0보다 큼) ·
    돌려준 줄은 heartbeat
    """
    line = _call_with_timeout(child.receive)

    assert child.ready is not None
    assert child.ready.protocol == PROTOCOL
    if VENV_LAUNCHER:
        assert child.ready.pid > 0
    else:
        assert child.ready.pid == child.process.pid
    assert json.loads(line)["t"] == "heartbeat"


def test_engine_ends_with_code_zero_when_the_command_pipe_closes(
    child: ChildProcessTransport,
) -> None:
    """엔진 프로세스는 명령 파이프가 닫히면(EOF) 종료 코드 0으로 끝나야 한다.

    엔진을 띄워 ready를 받음 → 명령 파이프를 닫음
    -> 프로세스가 한도 안에 끝남 · 종료 코드 0
    """
    _call_with_timeout(child.receive)

    child.close(timeout=WAIT)

    assert child.process.poll() == 0


def _pipe_transport() -> tuple[ChildProcessTransport, Callable[[], bytes], Callable[[bytes], None]]:
    """파이프 둘에 이은 전송 — (전송, 명령 한 줄 읽기, 통지 바이트 쓰기)."""
    command_read, command_write = os.pipe()
    notice_read, notice_write = os.pipe()
    commands = os.fdopen(command_read, "rb")
    notices = os.fdopen(notice_write, "wb")

    def write_notice(raw: bytes) -> None:
        notices.write(raw)
        notices.flush()

    transport = ChildProcessTransport(os.fdopen(command_write, "wb"), os.fdopen(notice_read, "rb"))
    return transport, commands.readline, write_notice


def test_transport_sends_hello_first() -> None:
    """전송은 만들자마자 프로토콜 번호와 앱 pid를 실은 hello를 첫 명령으로 보내야 한다.

    파이프에 이은 전송을 만듦 → 명령 쪽 첫 줄을 읽음
    -> HelloCommand · protocol == PROTOCOL · parent_pid == 이 프로세스 pid
    """
    _transport, read_command, _write = _pipe_transport()

    hello = decode(_call_with_timeout(read_command).decode("utf-8"))

    assert isinstance(hello, HelloCommand)
    assert (hello.protocol, hello.parent_pid) == (PROTOCOL, os.getpid())


def test_transport_stops_reading_when_the_engine_protocol_differs() -> None:
    """엔진이 다른 프로토콜 번호로 ready를 보내면 전송은 읽기를 끝내고(None) 그 엔진을 받지 않아야 한다.

    엔진 쪽이 protocol=PROTOCOL+1인 ready → heartbeat를 씀 → 전송이 통지를 읽음
    -> receive() is None · ready is None
    """
    transport, _read, write_notice = _pipe_transport()
    write_notice(b'{"t":"ready","protocol":%d,"pid":1}\n' % (PROTOCOL + 1))
    write_notice(b'{"t":"heartbeat","rss":1}\n')

    assert _call_with_timeout(transport.receive) is None
    assert transport.ready is None


def test_transport_skips_lines_before_ready() -> None:
    """ready 전에 온 줄(JSON이 아닌 글 · ready가 아닌 통지)은 버리고 ready 뒤의 줄부터 돌려줘야 한다.

    엔진 쪽이 "noise" → ended 통지 → ready → heartbeat를 차례로 씀 → 전송이 통지를 읽음
    -> 돌려준 첫 줄이 heartbeat · ready가 받아짐
    """
    transport, _read, write_notice = _pipe_transport()
    write_notice(b"noise\n")
    write_notice(b'{"t":"ended","job":"j","attempt":1,"seq":1,"how":"stopped"}\n')
    write_notice(b'{"t":"ready","protocol":%d,"pid":7}\n' % PROTOCOL)
    write_notice(b'{"t":"heartbeat","rss":2}\n')

    line = _call_with_timeout(transport.receive)

    assert json.loads(line) == {"t": "heartbeat", "rss": 2}
    assert transport.ready is not None and transport.ready.pid == 7


def test_stray_output_goes_to_stderr_not_the_notice_stream() -> None:
    """표준 입출력을 잡은 뒤 print · 1번 디스크립터에 쓴 글은 표준 오류로 가고 표준 출력에는 통지만 있어야 한다.

    claim_stdio() → print("stray print") · os.write(1, "stray fd write") · 통지 한 줄 쓰기
    -> 표준 출력 == 통지 한 줄 · 표준 오류에 두 글
    """
    result = subprocess.run(
        [sys.executable, "-c", _STRAY_WRITER],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=WAIT,
        cwd=ROOT_DIR,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b'{"t":"heartbeat","rss":1}\n'
    assert b"stray print" in result.stderr
    assert b"stray fd write" in result.stderr


def test_command_lines_end_with_lf_only(tmp_path: Path) -> None:
    """앱이 자식에 쓰는 명령 줄은 OS와 상관없이 "\\n" 하나로 끝나야 한다("\\r\\n"이 아니다).

    명령 한 줄을 바이트 그대로 돌려주는 자식을 launch → hello가 쓰임 → 자식이 받은 바이트를 읽음
    -> 받은 줄이 b"...}\\n"으로 끝남
    """
    transport = ChildProcessTransport.launch(
        str(tmp_path), command=[sys.executable, "-c", _RAW_ECHO]
    )
    try:
        echoed = _call_with_timeout(transport.process.stdout.readline).decode("ascii")
    finally:
        transport.close(timeout=WAIT)

    assert echoed.rstrip("\n").endswith("}\\n'"), echoed


@pytest.mark.parametrize(("value", "enabled"), [("1", "True"), (None, "False")])
def test_the_http2_switch_reaches_the_engine_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None, enabled: str
) -> None:
    """앱 프로세스의 CVDV2_HTTP2 값이 띄운 엔진 프로세스에도 그대로 보여야 한다 (#867).

    앱에 CVDV2_HTTP2=1 · 없음, 자식이 http2_enabled()를 찍음
    -> True · False
    """
    monkeypatch.delenv("CVDV2_HTTP_TRANSPORT", raising=False)
    if value is None:
        monkeypatch.delenv("CVDV2_HTTP2", raising=False)
    else:
        monkeypatch.setenv("CVDV2_HTTP2", value)
    transport = ChildProcessTransport.launch(
        str(tmp_path), command=[sys.executable, "-c", _HTTP2_ECHO]
    )
    try:
        echoed = _call_with_timeout(transport.process.stdout.readline).decode("ascii")
    finally:
        transport.close(timeout=WAIT)

    assert echoed.strip() == enabled


def test_engine_does_not_outlive_the_app(tmp_path: Path) -> None:
    """앱이 강제로 끝나면 엔진 프로세스도 한도 안에 끝나야 한다.

    앱 대역이 엔진을 띄워 ready · heartbeat를 받음 → 앱 대역을 kill
    -> 엔진 pid가 10초 안에 사라짐
    """
    assert not _child_left_after_app_dies(tmp_path, "engine")


@pytest.mark.skipif(sys.platform != "win32", reason="잡 객체는 Windows에만 있다")
def test_job_object_ends_a_child_that_ignores_the_command_pipe(tmp_path: Path) -> None:
    """Windows에서는 명령 파이프를 읽지 않는 자식도 앱이 강제로 끝나면 함께 끝나야 한다(잡 객체).

    앱 대역이 120초 자는 자식을 launch → 앱 대역을 kill
    -> 자식 pid가 10초 안에 사라짐
    """
    assert not _child_left_after_app_dies(tmp_path, "sleeper")


def test_engine_uses_the_data_dir_the_app_passes(tmp_path: Path) -> None:
    """엔진은 앱이 넘긴 데이터 폴더의 logs/에 다운로드 로그 · engine.log를 쓰고 다른 데이터 폴더에는 쓰지 않아야 한다.

    엔진 대리 + 실제 엔진 프로세스(--data-dir 임시 폴더)에 live 컨텐츠 제출(지원하지 않아 바로 실패)
    -> ended 도착 · 넘긴 폴더 logs/에 download_*.log(시작 블록 줄) · engine.log · 이 프로세스의
    데이터 폴더 logs/에는 download_*.log 없음
    """
    data_dir = tmp_path / "engine-data"
    client = EngineClient(partial(ChildProcessTransport.launch, str(data_dir)))
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_LIVE,
        output_path=str(tmp_path / "out.mp4"),
        download_path=str(tmp_path),
    )
    data = DownloadData.from_content(content)
    data.model.start()
    failures: list[object] = []

    job = client.submit(
        content,
        data=data,
        log_info={"app_version": "engine-data-dir-test"},
        on_failed_record=lambda key, counters, record: failures.append(key),
    )
    try:
        assert job.wait(WAIT), "ended가 오지 않았다"
    finally:
        client._transport.close(timeout=WAIT)

    logs = data_dir / "logs"
    [download_log] = logs.glob("download_*.log")
    assert "app_version: engine-data-dir-test" in download_log.read_text(encoding="utf-8")
    assert (logs / "engine.log").is_file()
    assert len(failures) == 1  # 대조군: 엔진이 실제로 받아 실패를 알렸다
    assert not list(Path(settings.logs_dir()).glob("download_*.log"))


class _Service:
    """제출을 적는 서비스 대역 — on_done을 테스트가 부른다."""

    def __init__(self, *, fail: bool = False, removed: bool = False) -> None:
        self.fail = fail
        self.removed = removed
        self.on_done: Callable[[], None] | None = None

    def submit(self, content: object, *, on_done: Callable[[], None], **options: object) -> object:
        if self.fail:
            raise ValueError("지원하지 않는 컨텐츠")
        self.on_done = on_done
        return object()

    def abandon(self, handle: object) -> bool:
        return self.removed


@pytest.fixture
def timer_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """타이머 청 · 풂을 적는다 — 화면 반응 설정을 켠 것으로 두고 OS 호출은 대역으로."""
    calls: list[str] = []
    monkeypatch.setattr(platform_adapter, "_timing_enabled", True)
    monkeypatch.setattr(platform_adapter, "_work_count", 0)
    monkeypatch.setattr(platform_adapter, "_timer_requested", False)
    monkeypatch.setattr(
        platform_adapter, "_request_timer_resolution", lambda ms: calls.append(f"청 {ms}") or True
    )
    monkeypatch.setattr(
        platform_adapter, "_release_timer_resolution", lambda ms: calls.append(f"풂 {ms}")
    )
    return calls


def test_engine_requests_the_timer_while_a_download_runs(timer_calls: list[str]) -> None:
    """엔진 서비스는 제출할 때 타이머 1ms를 청하고 그 시도가 끝나면(on_done) 풀어야 한다.

    TimedService.submit(on_done=기록) → 청 기록 확인 → 서비스가 on_done 부름
    -> 제출 뒤 ["청 1"] · 끝난 뒤 ["청 1", "풂 1"] · 원래 on_done 불림
    """
    service = _Service()
    done: list[int] = []

    engine_process.TimedService(service).submit(object(), on_done=lambda: done.append(1))
    after_submit = list(timer_calls)
    service.on_done()

    assert after_submit == ["청 1"]
    assert timer_calls == ["청 1", "풂 1"]
    assert done == [1]


def test_engine_releases_the_timer_when_submit_fails(timer_calls: list[str]) -> None:
    """서비스가 제출을 받지 않으면(예외) 청한 타이머를 바로 풀어야 한다.

    제출이 ValueError를 던지는 서비스 대역으로 TimedService.submit
    -> ValueError가 그대로 올라옴 · ["청 1", "풂 1"]
    """
    with pytest.raises(ValueError):
        engine_process.TimedService(_Service(fail=True)).submit(object(), on_done=lambda: None)

    assert timer_calls == ["청 1", "풂 1"]


def test_engine_releases_the_timer_when_a_queued_download_is_abandoned(
    timer_calls: list[str],
) -> None:
    """대기 큐에서 뺀 시도(abandon이 참)는 on_done이 오지 않아도 타이머를 풀어야 한다.

    TimedService.submit → abandon(대기 큐에서 뺐다고 답하는 서비스) → 같은 핸들을 다시 abandon
    -> ["청 1", "풂 1"](한 번만 풂)
    """
    timed = engine_process.TimedService(_Service(removed=True))
    handle = timed.submit(object(), on_done=lambda: None)

    timed.abandon(handle)
    timed.abandon(handle)

    assert timer_calls == ["청 1", "풂 1"]


def test_index_release_is_logged_without_qt(monkeypatch: pytest.MonkeyPatch) -> None:
    """엔진의 색인 감시는 색인 객체가 사라지면 프로세스 메모리 기록을 한 번 불러야 한다.

    틈 0초 · 기록 함수 대역 → watch_index_release(색인 대역) → 대역의 참조를 지움
    -> 기록 ["색인을 놓은 뒤"]
    """
    logged: list[str] = []
    monkeypatch.setattr(engine_process, "INDEX_RELEASE_LOG_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(engine_process, "log_process_memory", logged.append)

    class Index:
        pass

    index = Index()
    engine_process.watch_index_release(index)
    del index

    deadline = time.monotonic() + WAIT
    while not logged and time.monotonic() < deadline:
        time.sleep(0.01)
    assert logged == ["색인을 놓은 뒤"]


def _check_output(result: subprocess.CompletedProcess[bytes]) -> str:
    """점검 프로세스의 종료 코드 · stderr · stdout을 실패 메시지로 적는다 (#930)."""
    return (
        f"종료 코드 {result.returncode}\n"
        f"## stderr\n{result.stderr.decode('utf-8', 'replace')}\n"
        f"## stdout\n{result.stdout.decode('utf-8', 'replace')}"
    )


def test_engine_check_reports_ready_from_its_own_engine_child() -> None:
    """CVDv2.py --engine-check는 자기 엔진 자식의 ready를 받아 ok인 JSON 한 줄을 찍고 0으로 끝나야 한다.

    CVDv2.py --engine-check 실행(표준 입력 비움)
    -> 종료 코드 0 · 표준 출력 JSON 한 줄 · ok 참 · ready.pid == engine_pid(Windows venv 런처면 0보다
    큼) · engine_exit 0
    """
    result = subprocess.run(
        [sys.executable, str(ROOT_DIR / "CVDv2.py"), "--engine-check"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=WAIT * 4,
        cwd=ROOT_DIR,
    )

    assert result.returncode == 0, _check_output(result)
    [line] = result.stdout.decode("utf-8").splitlines()
    report = json.loads(line)
    assert report["ok"] is True
    if VENV_LAUNCHER:
        assert report["ready"]["pid"] > 0
    else:
        assert report["ready"]["pid"] == report["engine_pid"]
    assert report["engine_exit"] == 0


def test_engine_check_kill_leaves_no_engine_process() -> None:
    """CVDv2.py --engine-check --end=kill은 ■과 같은 kill 뒤 남은 엔진 쪽 프로세스가 없어야 한다(#825).

    CVDv2.py --engine-check --end=kill 실행(표준 입력 비움)
    -> 종료 코드 0 · ok 참 · end "kill" · kill_returned 참 · left_after_wait 빔 · macOS · Linux에서
    groups의 값이 모두 engine_pid

    실패하면 메시지에 종료 코드와 stderr가 나온다 (#930)
    """
    result = subprocess.run(
        [sys.executable, str(ROOT_DIR / "CVDv2.py"), "--engine-check", "--end=kill"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=WAIT * 4,
        cwd=ROOT_DIR,
    )

    assert result.returncode == 0, _check_output(result)
    [line] = result.stdout.decode("utf-8").splitlines()
    report = json.loads(line)
    assert report["end"] == "kill"
    assert report["kill_returned"] is True
    assert report["left_after_wait"] == []
    if sys.platform != "win32":
        assert report["groups"]
        assert set(report["groups"].values()) == {report["engine_pid"]}
    assert report["ok"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ps 경로")
def test_engine_check_kill_fails_when_the_process_listing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kill 점검은 ps가 0이 아닌 종료 코드로 끝나면 남은 것 없음으로 치지 않고 실패여야 한다(#825).

    ps 대역(종료 코드 1 · 빈 출력) · kill이 끝을 확인한 전송 대역 → _check_kill
    -> 반환 False · result["error"]에 "ps" · left_after_wait 없음
    """

    def failing_ps(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["ps"], returncode=1, stdout="", stderr="")

    class Process:
        pid = 101
        returncode = -15

    class Transport:
        process = Process()
        ready = types.SimpleNamespace(pid=102)

        def kill(self) -> bool:
            return True

    monkeypatch.setattr(engine_check.subprocess, "run", failing_ps)
    monkeypatch.setattr(engine_check, "_end_left", lambda pid: None)  # 실제 pid 102를 끝내지 않게
    result: dict[str, object] = {}

    ok = engine_check._check_kill(Transport(), "/no-such-engine-check-dir", result)

    assert ok is False
    assert "ps" in str(result["error"])
    assert "left_after_wait" not in result


def _run_check_kill(
    monkeypatch: pytest.MonkeyPatch,
    listings: list[list[dict[str, object]] | OSError],
    returncode: int | None = -15,
    looked_up: list[list[int]] | None = None,
) -> tuple[bool, dict[str, object], list[int], float]:
    """남은 프로세스 조회가 ``listings``를 차례로 내는 kill 점검을 시계 대역으로 돌린다 (#923).

    ready · 그룹은 모두 맞는 대역이다. 마지막 항목은 그 뒤 조회에서도 되풀이한다.

    Args:
        returncode: 띄운 프로세스의 종료 코드. None이면 kill이 끝을 확인하지 못한 대역이다
        looked_up: 주면 조회할 때마다 찾은 pid 목록을 넣는다

    Returns:
        ``_check_kill``의 반환값 · 결과 사전 · 끝낸 pid · 시계 대역에서 지난 시간(초)
    """

    class Transport:
        process = types.SimpleNamespace(pid=101, returncode=returncode)
        ready = types.SimpleNamespace(pid=102)

        def kill(self) -> bool:
            return returncode is not None

    now = 0.0
    remaining = list(listings)
    ended: list[int] = []
    result: dict[str, object] = {}

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def processes(pids: list[int], data_dir: str) -> list[dict[str, object]]:
        if looked_up is not None:
            looked_up.append(list(pids))
        listing = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(listing, OSError):
            raise listing
        return listing

    clock = types.SimpleNamespace(monotonic=lambda: now, sleep=sleep)
    monkeypatch.setattr(engine_check, "time", clock)
    monkeypatch.setattr(engine_check, "ENGINE_CHECK_LEFT_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(engine_check, "_process_groups", lambda pids: {"101": 101, "102": 101})
    monkeypatch.setattr(engine_check, "_engine_processes", processes)
    monkeypatch.setattr(engine_check, "_end_left", ended.append)

    ok = engine_check._check_kill(Transport(), "/no-such-engine-check-dir", result)
    return ok, result, ended, now


@pytest.mark.parametrize(
    ("listings", "passed", "left"),
    [
        ([[]], True, []),
        ([[{"pid": 102}], []], True, []),
        ([[{"pid": 102}]], False, [{"pid": 102}]),
    ],
    ids=["none-left", "gone-while-waiting", "engine-left"],
)
def test_engine_check_kill_passes_only_when_no_engine_process_is_left(
    monkeypatch: pytest.MonkeyPatch,
    listings: list[list[dict[str, object]] | OSError],
    passed: bool,
    left: list[dict[str, object]],
) -> None:
    """kill 점검은 대기 한도까지 다시 조회해도 엔진 쪽 프로세스가 남으면 실패여야 한다 (#923).

    대기 한도 1초 · 조회 결과: 처음부터 빔 / 처음에만 pid 102 / 계속 pid 102
    -> True / True / False · left_after_kill은 첫 조회, left_after_wait는 마지막 조회 · 남은 pid를 끝냄
    """
    ok, result, ended, _ = _run_check_kill(monkeypatch, listings)

    assert ok is passed
    assert result["left_after_kill"] == listings[0]
    assert result["left_after_wait"] == left
    assert ended == [row["pid"] for row in left]


def test_engine_check_kill_waits_up_to_the_limit_for_left_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kill 점검은 엔진 쪽 프로세스가 계속 남으면 대기 한도까지만 기다려야 한다 (#923).

    대기 한도 1초 · 조회할 때마다 pid 102
    -> 시계 대역에서 지난 시간 1초 이상 1.2초 미만(조회 간격 0.1초)
    """
    _, _, _, waited = _run_check_kill(monkeypatch, [[{"pid": 102}]])

    assert 1.0 <= waited < 1.2


def test_engine_check_kill_fails_when_listing_again_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """kill 점검은 기다리는 동안 다시 조회하다 실패하면 실패여야 한다 (#923).

    첫 조회 pid 102 · 두 번째 조회 OSError("ps")
    -> False · error "processes: ps" · left_after_wait 없음
    """
    ok, result, _, _ = _run_check_kill(monkeypatch, [[{"pid": 102}], OSError("ps")])

    assert ok is False
    assert result["error"] == "processes: ps"
    assert "left_after_wait" not in result


@pytest.mark.parametrize(
    ("listings", "returncode", "expected"),
    [
        ([OSError("ps")], -15, [102]),
        ([OSError("ps")], None, [101, 102]),
        ([[{"pid": 102}, {"pid": 103}], OSError("ps")], -15, [102, 103]),
        ([[{"pid": 102}, {"pid": 103}], [{"pid": 103}], OSError("ps")], -15, [103]),
    ],
    ids=["first-listing", "first-listing-unended", "second-listing", "third-listing"],
)
def test_engine_check_kill_ends_known_engines_when_listing_fails(
    monkeypatch: pytest.MonkeyPatch,
    listings: list[list[dict[str, object]] | OSError],
    returncode: int | None,
    expected: list[int],
) -> None:
    """kill 점검은 프로세스 목록을 읽지 못하면 그때까지 아는 엔진 쪽 프로세스를 끝내야 한다 (#930).

    띄운 프로세스 101 · ready.pid 102
    첫 조회 실패(101 회수됨) -> 102를 끝냄
    첫 조회 실패(101의 끝을 확인하지 못함) -> 101 · 102를 끝냄
    뒤 조회 실패 -> 마지막으로 읽은 목록의 pid를 끝냄
    """
    ok, _, ended, _ = _run_check_kill(monkeypatch, listings, returncode)

    assert ok is False
    assert ended == expected


@pytest.mark.parametrize(
    ("returncode", "expected"), [(-15, [102]), (None, [101, 102])], ids=["reaped", "unended"]
)
def test_engine_check_kill_does_not_look_up_a_reaped_pid(
    monkeypatch: pytest.MonkeyPatch, returncode: int | None, expected: list[int]
) -> None:
    """kill 점검은 띄운 프로세스를 회수했으면 그 pid를 남은 프로세스로 찾지 않아야 한다 (#930).

    띄운 프로세스 101 · ready.pid 102 · 조회 두 번(처음에만 pid 102)
    101을 회수함 -> 두 조회 모두 [102] / 101의 끝을 확인하지 못함 -> 두 조회 모두 [101, 102]
    """
    looked_up: list[list[int]] = []

    _run_check_kill(monkeypatch, [[{"pid": 102}], []], returncode, looked_up)

    assert looked_up == [expected, expected]


def test_engine_check_reports_files_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """점검은 읽지 못한 로그 파일이 있어도 결과를 찍고 그 파일과 까닭을 적어야 한다 (#930).

    로그 폴더의 engine.log · gone.tmp(열면 FileNotFoundError) · locked.tmp(열면 PermissionError)
    -> 종료 코드 0 · 표준 출력 JSON 한 줄 · files는 engine.log만 · files_unread는 나머지 둘과 예외 이름
    """
    errors = {
        "gone.tmp": FileNotFoundError(2, "no such file"),
        "locked.tmp": PermissionError(13, "denied"),
    }

    class Transport:
        process = types.SimpleNamespace(pid=101, returncode=0)
        ready = types.SimpleNamespace(protocol=PROTOCOL, pid=101)

        def receive(self) -> str | None:
            return None

        def close(self, timeout: float) -> None:
            return None

    def launch(data_dir: str) -> Transport:
        logs = Path(data_dir) / "logs"
        logs.mkdir()
        for name in ("engine.log", *errors):
            (logs / name).write_text("기록", encoding="utf-8")
        return Transport()

    def fake_open(path: str, **kwargs: str) -> object:
        error = errors.get(Path(path).name)
        if error is not None:
            raise error
        return open(path, **kwargs)

    monkeypatch.setattr(engine_check, "ChildProcessTransport", types.SimpleNamespace(launch=launch))
    monkeypatch.setattr(engine_check, "open", fake_open, raising=False)

    code = engine_check.run_engine_check()

    [line] = capsys.readouterr().out.splitlines()
    report = json.loads(line)
    assert code == 0
    assert report["files"] == {"engine.log": "기록"}
    assert report["files_unread"] == {
        "gone.tmp": "FileNotFoundError: no such file",
        "locked.tmp": "PermissionError: denied",
    }


def test_engine_check_exits_with_one_when_the_check_fails() -> None:
    """CVDv2.py --engine-check는 점검이 실패하면 ok가 거짓인 JSON 한 줄을 찍고 1로 끝나야 한다 (#923).

    CVDv2.py --engine-check --end=unknown 실행(받지 않는 끝내기 값 — 엔진을 띄우지 않음)
    -> 종료 코드 1 · 표준 출력 JSON 한 줄 · ok 거짓 · error "end: unknown"
    """
    result = subprocess.run(
        [sys.executable, str(ROOT_DIR / "CVDv2.py"), "--engine-check", "--end=unknown"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=WAIT * 4,
        cwd=ROOT_DIR,
    )

    assert result.returncode == 1, _check_output(result)
    [line] = result.stdout.decode("utf-8").splitlines()
    report = json.loads(line)
    assert report["ok"] is False
    assert report["error"] == "end: unknown"


def test_send_returns_while_the_engine_does_not_read_commands(tmp_path: Path) -> None:
    """명령을 읽지 않는 자식에 파이프를 채우는 명령 줄을 보내도 send는 바로 돌아와야 한다(#825).

    표준 입력을 읽지 않고 자는 자식을 launch → 다른 스레드에서 4MB 명령 줄 send 2번
    -> 두 send가 1초 안에 돌아옴
    """
    transport = ChildProcessTransport.launch(
        str(tmp_path), command=[sys.executable, "-c", "import time; time.sleep(120)"]
    )
    line = "x" * (4 * 1024 * 1024)  # 파이프 버퍼(수십 KB ~ 1MB)보다 크다
    sender = threading.Thread(
        target=lambda: (transport.send(line), transport.send(line)), daemon=True
    )
    try:
        sender.start()
        sender.join(1.0)
        assert not sender.is_alive()
    finally:
        _force_end(transport.process.pid)
        transport.process.wait()


def test_close_ends_an_engine_whose_command_write_is_stuck(tmp_path: Path) -> None:
    """명령을 읽지 않는 자식에 보내던 쓰기가 막혀 있어도 close는 한도 뒤 자식을 끝내고 돌아와야 한다.

    표준 입력을 읽지 않고 자는 자식을 launch → 4MB 명령 줄 send(쓰기 스레드가 파이프가 차서 막힘)
    → close(timeout=1)
    -> close가 10초 안에 돌아옴 · 자식이 끝남 · 막혔던 쓰기 스레드도 끝남
    """
    transport = ChildProcessTransport.launch(
        str(tmp_path), command=[sys.executable, "-c", "import time; time.sleep(120)"]
    )
    transport.send("x" * (4 * 1024 * 1024))
    try:
        # 대조군: 쓰기 스레드가 hello와 4MB 줄을 큐에서 꺼냈다(4MB는 어느 OS의 파이프 버퍼보다 크다)
        # · 그 쓰기에서 돌아오지 않았다 — 쓰기가 실제로 막혔다
        deadline = time.monotonic() + WAIT
        while not transport._outbox.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert transport._outbox.empty()
        transport._writer.join(0.5)
        assert transport._writer.is_alive()
        _call_with_timeout(lambda: transport.close(timeout=1.0), GONE_WAIT)
        assert _gone_within(transport.process.pid, GONE_WAIT)
        transport._writer.join(GONE_WAIT)
        assert not transport._writer.is_alive()
    finally:
        _force_end(transport.process.pid)
        transport.process.wait()


# 자식 하나를 띄우고 그 pid를 파일에 적은 뒤 명령 파이프를 읽지 않고 자는 엔진 대역 — 엔진이 띄운
# ffmpeg의 자리. 인자: pid를 적을 파일 · 자식 상태 "running" | "stopped"(SIGSTOP — 일시정지한 ffmpeg) |
# "ignores-term"(SIGTERM 무시) · 엔진 "stays" | "exits"(자식 pid를 적은 뒤 스스로 끝남) | "exits-on-go"
# (자식 pid를 적은 뒤 「파일.go」가 생기면 스스로 끝남) | "exits-on-eof"(명령 파이프의 EOF를 읽으면 0으로
# 끝남) | "closes-output"(통지 파이프만 닫고 잠) | "ready-N"(프로토콜 번호 N인 ready를 쓰고 잠) · 자식의 표준 출력 "holds"(엔진의 통지 파이프를
# 물려받음 — 엔진이 끝나도 EOF가 오지 않음) | "devnull"(엔진이 끝나면 EOF가 옴). 자식은 신호 처리를 세운 뒤
# 자기 pid를 「파일.child」에 적는다
_SPAWNING_ENGINE = r"""
import os, signal, subprocess, sys, time
pid_file, state, engine, output = sys.argv[1:5]
grandchild_code = (
    "import os, signal, sys, time\n"
    "if sys.argv[2] == 'ignores-term':\n"
    "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "open(sys.argv[1] + '.tmp', 'w').write(str(os.getpid()))\n"
    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
    "time.sleep(120)\n"
)
grandchild = subprocess.Popen(
    [sys.executable, "-c", grandchild_code, pid_file + ".child", state],
    stdout=subprocess.DEVNULL if output == "devnull" else None,
)
while not os.path.exists(pid_file + ".child"):
    time.sleep(0.01)
if state == "stopped":
    os.kill(grandchild.pid, signal.SIGSTOP)
os.replace(pid_file + ".child", pid_file)
if engine == "exits-on-go":
    while not os.path.exists(pid_file + ".go"):
        time.sleep(0.01)
if engine == "closes-output":
    os.close(1)
if engine == "exits-on-eof":
    sys.stdin.buffer.read()
if engine in ("exits", "exits-on-go", "exits-on-eof"):
    os._exit(0)
if engine.startswith("ready-"):
    print('{"t":"ready","protocol":%s,"pid":%d}' % (engine[6:], os.getpid()), flush=True)
time.sleep(120)
"""


def _launch_spawning_engine(
    tmp_path: Path, state: str = "running", engine: str = "stays", output: str = "holds"
) -> tuple[ChildProcessTransport, int]:
    """자식 하나를 띄운 엔진 대역을 launch하고 전송과 그 자식의 pid를 돌려준다."""
    pid_file = tmp_path / "grandchild.pid"
    transport = ChildProcessTransport.launch(
        str(tmp_path),
        command=[sys.executable, "-c", _SPAWNING_ENGINE, str(pid_file), state, engine, output],
    )
    deadline = time.monotonic() + WAIT
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not pid_file.exists():
        # 자식 pid를 모른다 — 엔진의 그룹째 끝내 자식도 남기지 않는다(POSIX 전용 테스트만 부른다)
        try:
            os.killpg(transport.process.pid, 9)
        except ProcessLookupError:
            pass  # 그룹이 이미 비었다
        transport.process.wait()
        pytest.fail("엔진 대역이 자식의 pid를 적지 않았다")
    return transport, int(pid_file.read_text(encoding="utf-8"))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows는 잡 객체로 함께 끝낸다")
@pytest.mark.parametrize("end", ["kill", "close"])
def test_forced_end_leaves_no_child_the_engine_spawned(tmp_path: Path, end: str) -> None:
    """macOS · Linux에서 엔진을 강제로 끝내면 엔진이 띄운 자식도 한도 안에 끝나야 한다(#832).

    자식 하나(120초 잠)를 띄우고 명령 파이프를 읽지 않는 엔진 대역을 launch
    → kill() 또는 close(timeout=0.5)(한도 안에 안 끝나 terminate로 넘어감)
    -> 끝내기가 엔진의 끝을 확인 · 엔진이 띄운 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(tmp_path)
    try:
        assert _alive(grandchild)  # 대조군: 끝내기 전에는 자식이 돈다

        if end == "kill":
            assert _call_with_timeout(transport.kill, GONE_WAIT) is True
        else:
            _call_with_timeout(lambda: transport.close(timeout=0.5), GONE_WAIT)
            assert transport.process.poll() is not None

        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="SIGSTOP은 POSIX에만 있다")
def test_kill_ends_a_stopped_child_the_engine_spawned(tmp_path: Path) -> None:
    """macOS · Linux에서 엔진이 띄운 자식이 SIGSTOP으로 멈춰 있어도 kill 뒤 한도 안에 끝나야 한다(#832).

    자식 하나(120초 잠)를 띄워 SIGSTOP하고 명령 파이프를 읽지 않는 엔진 대역을 launch → kill()
    -> kill이 엔진의 끝을 확인 · 멈춰 있던 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, "stopped")
    try:
        # 대조군: 자식이 멈춘 상태(T)다
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(grandchild)], capture_output=True, text=True
        ).stdout.strip()
        assert state.startswith("T")

        assert _call_with_timeout(transport.kill, GONE_WAIT) is True

        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 신호")
def test_kill_ends_a_child_that_ignores_sigterm(tmp_path: Path) -> None:
    """macOS · Linux에서 엔진이 띄운 자식이 SIGTERM을 무시해도 kill 뒤 한도 안에 끝나야 한다(#832).

    SIGTERM을 무시하는 자식 하나(120초 잠)를 띄우고 명령 파이프를 읽지 않는 엔진 대역을 launch
    → kill()(엔진은 SIGTERM으로 끝남)
    -> kill이 엔진의 끝을 확인 · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, "ignores-term")
    try:
        assert _alive(grandchild)  # 대조군: 끝내기 전에는 자식이 돈다

        assert _call_with_timeout(transport.kill, GONE_WAIT) is True

        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


def _wait_zombie(pid: int) -> None:
    """회수하지 않은 자식이 끝나 좀비(Z)가 되기를 기다린다 — 회수하지 않고 ps로 본다."""
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        if state.startswith("Z"):
            return
        time.sleep(0.05)
    pytest.fail(f"엔진 대역 {pid}가 끝나지 않았다")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_kill_ends_the_child_of_an_engine_that_already_ended(tmp_path: Path) -> None:
    """macOS · Linux에서 엔진이 kill 전에 스스로 끝나 있어도 kill 뒤 엔진이 띄운 자식이 끝나야 한다(#832).

    자식 하나(120초 잠)를 띄우고 스스로 끝나는 엔진 대역을 launch → 엔진이 좀비가 됨(회수 안 함)
    → kill()
    -> kill이 True · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, engine="exits")
    try:
        _wait_zombie(transport.process.pid)
        assert _alive(grandchild)  # 대조군: 엔진이 끝난 뒤에도 자식이 돈다

        assert _call_with_timeout(transport.kill, GONE_WAIT) is True

        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_kill_waiting_behind_close_still_ends_the_child(tmp_path: Path) -> None:
    """close가 끝내기를 쥔 동안 불린 kill은 close가 엔진을 회수한 뒤에도 엔진이 띄운 자식을 끝내야 한다(#832).

    자식 하나(120초 잠)를 띄우고 표지 파일이 생기면 스스로 끝나는 엔진 대역을 launch → 다른
    스레드에서 close(timeout=WAIT)(끝내기 잠금을 쥐고 기다림) → 또 다른 스레드에서 kill()(잠금을
    기다림) → 표지 파일을 만들어 엔진을 끝냄
    -> kill이 True · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, engine="exits-on-go")
    closer = threading.Thread(target=lambda: transport.close(timeout=WAIT), daemon=True)
    killed: list[bool] = []
    killer = threading.Thread(target=lambda: killed.append(transport.kill()), daemon=True)
    try:
        closer.start()
        deadline = time.monotonic() + WAIT
        while not transport._end_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert transport._end_lock.locked()  # 대조군: close가 끝내기 잠금을 쥐고 기다린다
        killer.start()
        while not transport._kill_requested and time.monotonic() < deadline:
            time.sleep(0.01)
        assert transport._kill_requested  # 대조군: kill이 불려 잠금을 기다린다
        assert killer.is_alive()

        (tmp_path / "grandchild.pid.go").write_text("", encoding="utf-8")
        killer.join(GONE_WAIT)

        assert killed == [True]
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        (tmp_path / "grandchild.pid.go").write_text("", encoding="utf-8")
        closer.join(GONE_WAIT)
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_kill_sends_no_group_signal_once_the_engine_was_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kill 전에 엔진 프로세스가 이미 회수됐으면 kill은 그룹에 신호를 보내지 않아야 한다(#832).

    자식 하나를 띄우고 스스로 끝나는 엔진 대역을 launch → 엔진을 회수(wait) → os.killpg 기록 대역
    → kill()
    -> kill이 True · os.killpg 호출 0번
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, engine="exits")
    signals: list[tuple[int, int]] = []
    try:
        transport.process.wait(WAIT)
        monkeypatch.setattr(
            child_transport.os, "killpg", lambda group, sig: signals.append((group, sig))
        )

        assert _call_with_timeout(transport.kill, GONE_WAIT) is True

        assert signals == []
    finally:
        monkeypatch.undo()
        _force_end(grandchild)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_kill_returns_when_the_group_signal_is_not_permitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """그룹 신호가 PermissionError로 끝나도 kill은 예외 없이 엔진의 끝을 돌려줘야 한다(#832).

    자식 하나를 띄우고 스스로 끝나는 엔진 대역을 launch → 엔진이 좀비가 됨 → os.killpg가
    PermissionError를 내는 대역 → kill()
    -> kill이 True(예외 없음) · os.killpg가 불림
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, engine="exits")
    calls: list[int] = []

    def refuse(group: int, sig: int) -> None:
        calls.append(sig)
        raise PermissionError(1, "Operation not permitted")

    try:
        _wait_zombie(transport.process.pid)
        monkeypatch.setattr(child_transport.os, "killpg", refuse)

        assert _call_with_timeout(transport.kill, GONE_WAIT) is True

        assert calls  # 대조군: 그룹 신호를 실제로 보내려 했다
    finally:
        monkeypatch.undo()
        _force_end(grandchild)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows는 잡 객체로 함께 끝낸다")
@pytest.mark.parametrize("output", ["devnull", "holds"])
def test_engine_that_dies_by_itself_leaves_no_child(tmp_path: Path, output: str) -> None:
    """macOS · Linux에서 받는 중 엔진이 스스로 끝나면 엔진이 띄운 자식도 한도 안에 끝나야 한다(#836).

    자식 하나(120초 잠)를 띄우고 표지 파일이 생기면 스스로 끝나는 엔진 대역을 launch → 제출
    → 표지 파일을 만들어 엔진을 끝냄
    (devnull: 통지 EOF가 옴 · holds: 자식이 통지 파이프를 쥐어 엔진이 끝나도 EOF가 오지 않음)
    -> 실패 키 "Engine stopped" 1번 · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, engine="exits-on-go", output=output)
    client = EngineClient(lambda: transport)
    keys: list[str | None] = []
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_LIVE,
        output_path="unused.mp4",
        download_path="unused",
    )
    try:
        job = client.submit(
            content,
            data=DownloadData.from_content(content),
            on_failed_key=lambda key, counters: keys.append(key),
        )
        assert _alive(grandchild)  # 대조군: 엔진이 끝나기 전에는 자식이 돈다

        (tmp_path / "grandchild.pid.go").write_text("", encoding="utf-8")

        assert job.wait(WAIT)
        assert keys == [ENGINE_STOPPED_KEY]
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
@pytest.mark.parametrize("path", ["exited", "eof", "kill-ended", "kill", "close"])
def test_group_is_signalled_before_the_engine_is_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """엔진의 그룹에 보내는 모든 신호는 엔진을 회수하기 전에 나가야 한다(#836).

    자식 하나(120초 잠)를 띄운 엔진 대역을 launch → os.killpg가 그때의 엔진 상태를 적은 뒤 실제로 보냄
    → 끝 처리(exited: 스스로 끝남 + exited() · eof: 스스로 끝남 + receive() · kill-ended: 스스로 끝남 +
    kill() · kill: 도는 엔진에 kill() · close: 명령 파이프를 읽지 않는 엔진에 close(timeout=0.5))
    -> 신호가 1번 이상 · 신호마다 엔진 pid가 ps에 있고 returncode가 None · 끝난 뒤 회수됨 · 자식이 10초 안에 사라짐
    """
    dies = path in ("exited", "eof", "kill-ended")
    transport, grandchild = _launch_spawning_engine(
        tmp_path,
        engine="exits" if dies else "stays",
        output="devnull" if path == "eof" else "holds",
    )
    process = transport.process
    unreaped: list[bool] = []
    real_killpg = os.killpg

    def record(group: int, sig: int) -> None:
        listed = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(group)], capture_output=True, text=True
        ).stdout.strip()
        unreaped.append(group == process.pid and process.returncode is None and bool(listed))
        real_killpg(group, sig)

    try:
        if dies:
            _wait_zombie(process.pid)
        monkeypatch.setattr(child_transport.os, "killpg", record)

        if path == "exited":
            assert transport.exited()
        elif path == "eof":
            assert _call_with_timeout(lambda: (transport.receive(),), GONE_WAIT) == (None,)
        elif path == "close":
            _call_with_timeout(lambda: (transport.close(timeout=0.5),), GONE_WAIT)
        else:
            assert _call_with_timeout(transport.kill, GONE_WAIT) is True

        assert unreaped and all(unreaped)
        assert process.returncode is not None
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        monkeypatch.undo()
        _force_end(grandchild)
        _force_end(process.pid)
        process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_engine_that_outlives_its_notice_eof_is_ended(tmp_path: Path) -> None:
    """앱이 끝내지 않은 엔진이 통지 EOF 뒤에도 끝나지 않으면 receive가 돌아오기 전에 엔진과 자식을 끝내야 한다(#836).

    자식 하나(120초 잠)를 띄우고 통지 파이프만 닫은 채 120초 자는 엔진 대역을 launch → receive
    -> receive가 None · 엔진이 회수됨 · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(
        tmp_path, engine="closes-output", output="devnull"
    )
    try:
        assert _call_with_timeout(lambda: (transport.receive(),), GONE_WAIT) == (None,)

        assert transport.process.returncode is not None
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_engine_left_after_its_notice_eof_is_ended_again_at_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """통지 EOF 뒤 강제로 끝내도 끝을 확인하지 못한 엔진은 실패만 알리고 앱을 닫을 때 다시 끝내야 한다(#836).

    통지 파이프만 닫은 채 자는 엔진 대역을 launch → 강제 끝내기가 확인 실패(False)를 돌려주는 대역
    → 제출 → 실패를 받은 뒤 대역을 풀고 shutdown
    -> shutdown 전: 실패 키 "Engine stopped" 1번 · 시도의 ended 없음 · 엔진이 아직 돎
    -> shutdown 뒤: ended가 옴 · 엔진이 회수됨 · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(
        tmp_path, engine="closes-output", output="devnull"
    )
    client = EngineClient(lambda: transport)
    keys: list[str | None] = []
    failed = threading.Event()

    def on_failed(key: str | None, counters: object) -> None:
        keys.append(key)
        failed.set()

    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_LIVE,
        output_path="unused.mp4",
        download_path="unused",
    )
    try:
        monkeypatch.setattr(transport, "_force_end", lambda grace: False)
        job = client.submit(
            content, data=DownloadData.from_content(content), on_failed_key=on_failed
        )
        assert failed.wait(WAIT)
        assert keys == [ENGINE_STOPPED_KEY]
        assert not job.wait(0.5)
        assert transport.process.returncode is None

        monkeypatch.undo()
        _call_with_timeout(lambda: (client.shutdown(),), WAIT)

        assert job.wait(WAIT)
        assert transport.process.returncode is not None
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        monkeypatch.undo()
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_shutdown_racing_an_unconfirmed_end_still_ends_the_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """통지 EOF 뒤 끝을 확인하지 못한 직후 shutdown이 엔진을 끝내도 그 시도의 ended가 와야 한다(#836).

    통지 파이프만 닫은 채 자는 엔진 대역을 launch → 첫 강제 끝내기만 확인 실패(False) → 제출
    → 읽기 스레드가 확인 실패를 기록한 직후 shutdown이 끼어듦
    -> 확인 실패가 기록됨 · shutdown이 엔진을 회수함 · ended가 옴 · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(
        tmp_path, engine="closes-output", output="devnull"
    )
    client = EngineClient(lambda: transport)
    force_end, end_dead = transport._force_end, transport._end_dead_engine
    seen: list[bool] = []

    def end_then_shutdown() -> None:
        transport._force_end = lambda grace: False
        end_dead()
        transport._force_end = force_end
        seen.append(transport.unended)
        client.shutdown()
        seen.append(transport.process.returncode is not None)

    monkeypatch.setattr(transport, "_end_dead_engine", end_then_shutdown)
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_LIVE,
        output_path="unused.mp4",
        download_path="unused",
    )
    try:
        job = client.submit(content, data=DownloadData.from_content(content))

        assert job.wait(WAIT)
        assert seen == [True, True]  # 대조군: 확인 실패 뒤 shutdown이 엔진을 회수했다
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_close_right_after_the_notice_eof_still_ends_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """스스로 끝난 엔진의 EOF를 처리하는 동안 close가 먼저 회수해도 엔진이 띄운 자식이 끝나야 한다(#836).

    자식 하나(120초 잠)를 띄우고 스스로 끝나는 엔진 대역을 launch → receive가 EOF에서 파이프를 정리한
    직후 close()가 끼어듦
    -> close가 엔진을 회수함 · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, engine="exits", output="devnull")
    release = transport._release
    reaped: list[bool] = []

    def release_then_close() -> None:
        release()
        transport.close()
        reaped.append(transport.process.returncode is not None)

    monkeypatch.setattr(transport, "_release", release_then_close)
    try:
        assert _call_with_timeout(lambda: (transport.receive(),), GONE_WAIT) == (None,)

        assert reaped == [True]  # 대조군: EOF 처리보다 close가 먼저 회수했다
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
@pytest.mark.parametrize("watched", [False, True], ids=["close", "exited-while-closing"])
def test_normal_end_sends_no_group_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watched: bool
) -> None:
    """close로 명령 파이프가 닫혀 엔진이 한도 안에 끝나면 그룹에 신호를 보내지 않아야 한다(#833, #836).

    자식 하나(120초 잠)를 띄우고 명령 EOF를 읽으면 0으로 끝나는 엔진 대역을 launch → os.killpg 기록 대역
    → close(timeout=WAIT) (exited-while-closing: closing을 세우고 명령 파이프를 닫아 엔진이 끝난 뒤
    exited()를 먼저 부름)
    -> os.killpg 호출 0번 · 엔진 종료 코드 0 · 자식은 그대로 돎
    """
    transport, grandchild = _launch_spawning_engine(tmp_path, engine="exits-on-eof")
    signals: list[tuple[int, int]] = []
    try:
        monkeypatch.setattr(
            child_transport.os, "killpg", lambda group, sig: signals.append((group, sig))
        )
        if watched:
            transport.closing = True  # close가 가장 먼저 세우는 표시
            transport._outbox.put(None)  # 명령 파이프를 닫는다
            _wait_zombie(transport.process.pid)
            assert transport.exited()

        _call_with_timeout(lambda: (transport.close(timeout=WAIT),), WAIT + GONE_WAIT)

        assert signals == []
        assert transport.process.returncode == 0
        assert _alive(grandchild)
    finally:
        monkeypatch.undo()
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 프로세스 그룹")
def test_engine_runs_in_its_own_process_group(tmp_path: Path) -> None:
    """macOS · Linux에서 엔진은 앱과 다른 새 프로세스 그룹의 맨 앞(그룹 id = 엔진 pid)이어야 한다(#832).

    120초 자는 엔진 대역을 launch
    -> 엔진의 프로세스 그룹 id == 엔진 pid · 테스트 프로세스의 그룹 id와 다름
    """
    transport = ChildProcessTransport.launch(
        str(tmp_path), command=[sys.executable, "-c", "import time; time.sleep(120)"]
    )
    try:
        group = os.getpgid(transport.process.pid)

        assert group == transport.process.pid
        assert group != os.getpgid(0)
    finally:
        _force_end(transport.process.pid)
        transport.process.wait()


# 로그 핸들러 잠금을 쥔 워커가 있는 엔진 대역. 인자: <idle | job> --engine --data-dir <폴더>
# idle: 호스트를 띄운 뒤 잠금을 쥔다 — 끝 로그가 막힌다
# job: 서비스가 제출을 받을 때 잠금을 쥐고, 그 시도는 끝내지 않는다 — 호스트의 남은 시도 경고가 막힌다
_LOCKED_LOG_ENGINE = r"""
import logging, os, sys, threading, time
from app.download import child_transport, engine_process
from core.services import engine_host

engine_process.SHUTDOWN_GRACE_SECONDS = 0.5
engine_host.SHUTDOWN_GRACE_SECONDS = 0.5
mode, data_dir = sys.argv[1], sys.argv[4]
held = threading.Event()


def hold_log_locks():
    for handler in logging.getLogger().handlers:
        handler.acquire()
    with open(os.path.join(data_dir, "locked"), "w") as marker:
        marker.write("1")
    held.set()
    time.sleep(120)


def grab():
    threading.Thread(target=hold_log_locks, daemon=True).start()
    held.wait()


class Handle:
    def stop(self):
        return True


class Service:
    def submit(self, content, **options):
        grab()
        return Handle()

    def abandon(self, handle):
        return False


real_serve = engine_process.serve


def serve(*args, **kwargs):
    host = real_serve(*args, **kwargs)
    if mode == "idle":
        grab()
    return host


engine_process.engine_service = Service
engine_process.serve = serve
os._exit(engine_process.main(sys.argv[2:]))
"""


@pytest.mark.parametrize("mode", ["idle", "job"])
def test_engine_ends_while_a_worker_holds_the_log_handler_lock(tmp_path: Path, mode: str) -> None:
    """다른 스레드가 로그 핸들러 잠금을 쥐고 있어도 명령 파이프가 닫히면 엔진은 스스로 끝나야 한다.

    잠금을 쥐는 엔진 대역(끝내지 않는 시도 한도 0.5초) — idle: 호스트를 띄운 뒤 잠금 ·
    job: 제출을 받을 때 잠금 → 잠금 표식 확인 → close(timeout=10)
    -> 종료 코드 0(terminate 아님) · engine.log에 끝 로그 없음
    """
    data_dir = tmp_path / "engine-data"
    command = [
        sys.executable,
        "-c",
        _LOCKED_LOG_ENGINE,
        mode,
        "--engine",
        "--data-dir",
        str(data_dir),
    ]
    client = EngineClient(partial(ChildProcessTransport.launch, str(data_dir), command=command))
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_VIDEO,
        output_path=str(tmp_path / "out.mp4"),
        download_path=str(tmp_path),
    )
    data = DownloadData.from_content(content)
    data.model.start()
    marker = data_dir / "locked"
    if mode == "job":
        client.submit(content, data=data)
    else:
        client._ensure_started()
    transport = client._transport
    try:
        deadline = time.monotonic() + WAIT
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert marker.exists()  # 대조군: 잠금을 실제로 쥐었다
        transport.close(timeout=GONE_WAIT)
        assert transport.process.returncode == 0
        assert "엔진 프로세스 끝" not in (data_dir / "logs" / "engine.log").read_text(
            encoding="utf-8"
        )
    finally:
        _force_end(transport.process.pid)
        transport.process.wait()


def _live_submit(client: EngineClient, tmp_path: Path) -> object:
    """지원하지 않는 live 컨텐츠를 제출한다 — 엔진이 떠서 바로 실패로 끝낸다."""
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_LIVE,
        output_path=str(tmp_path / "out.mp4"),
        download_path=str(tmp_path),
    )
    data = DownloadData.from_content(content)
    data.model.start()
    return client.submit(content, data=data, log_info={"app_version": "engine-death-test"})


def test_killed_engine_process_is_relaunched_every_time(tmp_path: Path) -> None:
    """실제 엔진 프로세스가 죽을 때마다 다음 제출이 새 엔진을 띄워야 한다.

    엔진 대리 + 실제 엔진 프로세스 → (제출(바로 실패) → 그 엔진 kill) 3번
    -> 죽음 콜백 3번 · 세 엔진의 pid가 모두 다름
    """
    data_dir = tmp_path / "engine-data"
    client = EngineClient(partial(ChildProcessTransport.launch, str(data_dir)))
    died: list[int] = []
    told = threading.Event()

    def on_died() -> None:
        died.append(1)
        told.set()

    client.watch(on_died, lambda responsive: None)
    pids: list[int] = []
    processes: list = []  # 띄운 엔진 프로세스 — 중간 단언이 실패해도 끝에 정리한다
    try:
        for _ in range(3):
            job = _live_submit(client, tmp_path)
            processes.append(client._transport.process)
            assert job.wait(WAIT), "ended가 오지 않았다"
            process = processes[-1]
            pids.append(process.pid)
            told.clear()
            process.kill()
            process.wait(WAIT)
            assert told.wait(WAIT), "죽음 콜백이 오지 않았다"

        assert len(died) == 3
        assert len(set(pids)) == 3
    finally:
        _end_all(processes)


def test_shutdown_ends_the_engine_process(tmp_path: Path) -> None:
    """앱을 닫을 때 shutdown을 부르면 실제 엔진 프로세스가 0으로 끝나야 한다.

    엔진 대리 + 실제 엔진 프로세스 → 제출(바로 실패) → shutdown
    -> shutdown이 돌아온 뒤 엔진 종료 코드 0
    """
    client = EngineClient(partial(ChildProcessTransport.launch, str(tmp_path / "engine-data")))
    job = _live_submit(client, tmp_path)
    process = client._transport.process
    try:
        assert job.wait(WAIT), "ended가 오지 않았다"

        _call_with_timeout(client.shutdown, WAIT)

        assert process.wait(WAIT) == 0
    finally:
        _end_all([process])


def test_notice_eof_releases_the_pipes_and_the_writer_thread(tmp_path: Path) -> None:
    """엔진의 통지 EOF를 읽으면 통지 파이프를 닫고 쓰기 스레드가 끝나야 한다(#825).

    바로 끝나는 자식을 launch → receive
    -> receive가 None · 통지 파이프 닫힘 · 쓰기 스레드 끝남
    """
    transport = ChildProcessTransport.launch(str(tmp_path), command=[sys.executable, "-c", "pass"])
    try:
        assert transport.receive() is None

        transport._writer.join(GONE_WAIT)
        assert transport._notices.closed
        assert not transport._writer.is_alive()
    finally:
        _end_all([transport.process])


def _end_all(processes: list) -> None:
    """테스트가 띄운 엔진 프로세스 가운데 아직 도는 것을 끝내고 회수한다."""
    for process in processes:
        if process.poll() is None:
            _force_end(process.pid)
        process.wait(GONE_WAIT)


def test_engine_with_another_protocol_fails_the_attempt_as_engine_stopped() -> None:
    """엔진이 다른 프로토콜 번호로 답하면 그 시도는 엔진 멈춤 실패로 끝나야 한다.

    파이프에 이은 전송 → 제출 → 엔진 쪽이 protocol=PROTOCOL+1인 ready를 씀
    -> 죽음 콜백 1번 · 실패 키 "Engine stopped" · 전송이 끝내기(closing)에 들어감
    """
    transport, _read, write_notice = _pipe_transport()
    client = EngineClient(lambda: transport)
    died: list[int] = []
    keys: list[str | None] = []
    client.watch(lambda: died.append(1), lambda responsive: None)
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_LIVE,
        output_path="unused.mp4",
        download_path="unused",
    )
    data = DownloadData.from_content(content)
    job = client.submit(content, data=data, on_failed_key=lambda key, counters: keys.append(key))

    write_notice(b'{"t":"ready","protocol":%d,"pid":1}\n' % (PROTOCOL + 1))

    assert job.wait(WAIT)
    assert (died, keys) == ([1], [ENGINE_STOPPED_KEY])
    assert transport.closing


@pytest.mark.skipif(sys.platform == "win32", reason="Windows는 잡 객체로 함께 끝낸다")
def test_engine_with_another_protocol_is_ended_with_the_child_it_spawned(tmp_path: Path) -> None:
    """macOS · Linux에서 프로토콜 번호가 다른 엔진을 끝내면 엔진이 띄운 자식도 끝나고 그 시도는 실패해야 한다(#832).

    SIGTERM을 무시하는 자식 하나를 띄우고 protocol=PROTOCOL+1인 ready를 쓰는 엔진 대역을 launch → 제출
    -> 실패 키 "Engine stopped" 1번 · 엔진이 10초 안에 회수됨 · 자식이 10초 안에 사라짐
    """
    transport, grandchild = _launch_spawning_engine(
        tmp_path, "ignores-term", f"ready-{PROTOCOL + 1}"
    )
    client = EngineClient(lambda: transport)
    keys: list[str | None] = []
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_LIVE,
        output_path="unused.mp4",
        download_path="unused",
    )
    try:
        assert _alive(grandchild)  # 대조군: 제출 전에는 자식이 돈다

        job = client.submit(
            content,
            data=DownloadData.from_content(content),
            on_failed_key=lambda key, counters: keys.append(key),
        )

        assert job.wait(WAIT)
        assert keys == [ENGINE_STOPPED_KEY]
        # 제출 등록 전에 엔진 끝내기가 시작되면 실패가 회수보다 먼저 온다 (#836)
        assert _reaped_within(transport.process, GONE_WAIT)
        assert _gone_within(grandchild, GONE_WAIT)
    finally:
        _force_end(grandchild)
        _force_end(transport.process.pid)
        transport.process.wait()
