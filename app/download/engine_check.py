"""빌드한 실행 파일의 엔진 점검 — ``CVDv2.py --engine-check``가 부른다 (#825 · #923).

실행 파일이 스스로 엔진 자식을 띄워 ``hello``/``ready``를 주고받고 결과를 JSON 한 줄로 찍는다. 앱은
이 모듈을 쓰지 않는다. PySide6를 불러오기 전에 불리므로 여기서 닿는 모듈은 Qt를 import하지 않는다 —
``tests/meta/test_engine_process_no_qt.py``가 잰다.
"""

import os
import subprocess
import sys
import threading
import time
from collections.abc import Sequence

from app.download.child_transport import (
    KILL_WAIT_SECONDS,
    ChildProcessTransport,
    engine_command,
)

# Nuitka로 컴파일한 실행 파일인지 — Nuitka는 컴파일한 모듈마다 __compiled__를 둔다. 전송의 private
# 이름을 가져다 쓰지 않으려고 이 모듈의 것을 본다 (#923)
_COMPILED = "__compiled__" in globals()

ENGINE_CHECK_FLAG = (
    "--engine-check"  # 실행 파일이 엔진 자식을 띄워 hello/ready를 보고 결과를 찍는다
)
ENGINE_CHECK_SECONDS = 30.0  # 점검에서 ready를 기다리는 한도(초) — 실행 파일 시작 · 풀기 포함
# 점검의 끝내기 길을 고르는 인자 앞부분. 값은 close(기본 — 명령 파이프를 닫는 정상 끝내기) ·
# kill(■과 같은 ``kill``)
ENGINE_CHECK_END_PREFIX = "--end="
ENGINE_CHECK_ENDS = ("close", "kill")  # 점검이 받는 끝내기 길
# kill 뒤 남은 엔진 쪽 프로세스가 사라지기를 기다리는 한도(초) — kill이 부트스트랩만 기다리므로
# 그 자식(실제 엔진)이 뒤따라 끝날 틈을 준다
ENGINE_CHECK_LEFT_WAIT_SECONDS = KILL_WAIT_SECONDS
_STILL_ACTIVE = 259  # Windows GetExitCodeProcess가 아직 도는 프로세스에 돌려주는 값
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000  # Windows OpenProcess 권한 — 종료 코드만 읽는다


def run_engine_check(argv: Sequence[str] = ()) -> int:
    """엔진 자식을 띄워 ``hello``/``ready``를 주고받고 결과를 표준 출력에 JSON 한 줄로 찍는다.

    ``CVDv2.py --engine-check``가 부른다. 실행 파일에서만 확인되는 것(자식 실행 명령 · 파이프
    핸들)을 runner ``build-run``으로 보는 점검이다 — build-run은 빈 표준 입력으로 띄우므로 실행 파일이
    스스로 엔진을 띄운다. 데이터 폴더는 새 임시 폴더다(사용자 데이터 폴더에 쓰지 않는다). 로그 파일
    끝을 결과에 옮긴 뒤 지운다.

    ``--end=kill``이면 ready 뒤 ■과 같은 ``kill``로 끝내고, 그 뒤 엔진 쪽 프로세스(띄운 프로세스와
    ``ready.pid`` — Linux onefile에서는 부트스트랩과 실제 엔진)가 남았는지 결과에 싣는다(#825).
    남은 것은 결과를 적은 뒤 끝낸다 — 점검이 기기에 프로세스를 남기지 않게.

    Args:
        argv: 실행 인자(``sys.argv[1:]``). ``--end=close|kill``만 읽는다

    Returns:
        종료 코드 — 정상 끝내기는 ``ready``를 받고 엔진이 0으로 끝났으면 0. kill은 ``ready``를 받고
        kill이 끝을 확인했고 남은 엔진 쪽 프로세스가 없고 macOS · Linux에서 엔진 쪽 프로세스가 모두
        띄운 프로세스의 그룹에 들었으면 0(그룹은 결과 ``groups``). 아니면 1
    """
    import json
    import shutil
    import tempfile

    end = "close"
    for arg in argv:
        if arg.startswith(ENGINE_CHECK_END_PREFIX):
            end = arg[len(ENGINE_CHECK_END_PREFIX) :]
    data_dir = tempfile.mkdtemp(prefix="cvdv2-engine-check-")
    result: dict[str, object] = {
        "compiled": _COMPILED,
        "executable": sys.executable,
        "argv0": sys.argv[0],
        "command": engine_command(data_dir),
        "end": end,
    }
    ok = False
    if end not in ENGINE_CHECK_ENDS:
        result["error"] = f"end: {end}"
    else:
        try:
            transport = ChildProcessTransport.launch(data_dir)
        except OSError as e:
            result["error"] = f"launch: {e}"
        else:
            first: list[str | None] = []
            reader = threading.Thread(target=lambda: first.append(transport.receive()), daemon=True)
            reader.start()
            reader.join(ENGINE_CHECK_SECONDS)
            ready = transport.ready
            result["ready"] = (
                None if ready is None else {"protocol": ready.protocol, "pid": ready.pid}
            )
            result["engine_pid"] = transport.process.pid
            result["first_line_after_ready"] = first[0] if first else None
            if end == "kill":
                ok = _check_kill(transport, data_dir, result)
            else:
                transport.close(timeout=ENGINE_CHECK_SECONDS)
                # close가 회수한 값만 읽는다 — 여기서 poll로 회수하면 끝내기 잠금 밖의 회수가 된다 (#836)
                result["engine_exit"] = transport.process.returncode
                ok = bool(result.get("ready")) and result.get("engine_exit") == 0
            files, unread = _check_files(os.path.join(data_dir, "logs"))
            result["files"] = files
            result["files_unread"] = unread
    shutil.rmtree(data_dir, ignore_errors=True)
    result["ok"] = ok
    # ASCII로만 쓴다 — 표준 출력 인코딩은 OS 로케일을 따르므로(Windows cp1252 등) 한글을 그대로 쓰면 깨진다
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return 0 if ok else 1


def _check_kill(transport: ChildProcessTransport, data_dir: str, result: dict[str, object]) -> bool:
    """점검의 kill 길 — ■과 같은 ``kill``을 부르고 남은 엔진 쪽 프로세스를 결과에 싣는다.

    kill 바로 뒤와 ``ENGINE_CHECK_LEFT_WAIT_SECONDS`` 뒤에 두 번 본다. 바로 뒤에만 남은 것은 뒤따라
    끝난 것이고, 기다린 뒤에도 남은 것이 「kill 뒤 남은 프로세스」다. 남은 것은 적은 뒤 끝낸다.
    목록을 읽지 못하면 그때까지 아는 엔진 쪽 프로세스를 끝내고 실패로 둔다 (#930).

    Returns:
        ready를 받았고 kill이 끝을 확인했고 기다린 뒤 남은 엔진 쪽 프로세스가 없고, macOS · Linux에서는
        엔진 쪽 프로세스가 모두 띄운 프로세스의 그룹에 들었는지
    """
    ready = transport.ready
    pids = [transport.process.pid]
    if ready is not None and ready.pid not in pids:
        pids.append(ready.pid)
    # 끝내기 전 엔진 쪽 프로세스의 그룹 id — macOS · Linux에서는 모두 띄운 프로세스의 pid여야 그룹째
    # 끝내기가 실제 엔진(Linux onefile 부트스트랩의 자식)까지 닿는다 (#832)
    groups = _process_groups(pids)
    result["groups"] = groups
    in_group = all(group == transport.process.pid for group in groups.values())
    started = time.monotonic()
    ended = transport.kill()
    result["kill_returned"] = ended
    result["kill_seconds"] = round(time.monotonic() - started, 3)
    result["engine_exit"] = transport.process.returncode
    # 살아 있는지 볼 pid. 회수한 엔진의 pid는 다른 프로세스가 다시 쓸 수 있어 뺀다 (#930)
    targets = [
        pid for pid in pids if pid != transport.process.pid or transport.process.returncode is None
    ]
    known = targets  # 목록을 읽지 못했을 때 끝낼 pid — 목록을 읽을 때마다 바꾼다 (#930)
    try:
        left = _engine_processes(targets, data_dir)
        known = [int(row["pid"]) for row in left]
        result["left_after_kill"] = left
        deadline = time.monotonic() + ENGINE_CHECK_LEFT_WAIT_SECONDS
        while left and time.monotonic() < deadline:
            time.sleep(0.1)
            left = _engine_processes(targets, data_dir)
            known = [int(row["pid"]) for row in left]
    except OSError as e:
        # 남은 프로세스를 보지 못했다 — 「남은 것 없음」으로 치지 않고 점검을 실패로 둔다
        result["error"] = f"processes: {e}"
        for pid in known:
            _end_left(pid)
        return False
    result["left_after_wait"] = left
    for row in left:
        _end_left(int(row["pid"]))
    return ready is not None and ended and not left and in_group


def _process_groups(pids: Sequence[int]) -> dict[str, int | None]:
    """pid마다 프로세스 그룹 id — 읽지 못하면 None. Windows는 그룹이 없어 빈 사전이다."""
    if sys.platform == "win32":
        return {}
    groups: dict[str, int | None] = {}
    for pid in pids:
        try:
            groups[str(pid)] = os.getpgid(pid)
        except OSError:
            groups[str(pid)] = None
    return groups


def _engine_processes(pids: Sequence[int], data_dir: str) -> list[dict[str, object]]:
    """살아 있는 엔진 쪽 프로세스 — ``pids`` 가운데 살아 있는 것과, POSIX에서는 명령에 데이터 폴더가 든 것.

    부트스트랩이 kill로 먼저 끝나면 실제 엔진은 다른 부모 밑으로 옮겨 가 띄운 프로세스의 자손으로
    찾을 수 없다 — 그래서 pid와 명령(점검마다 새로 만드는 데이터 폴더)으로 찾는다. 좀비는 끝난
    것으로 본다.

    Raises:
        OSError: 프로세스 목록을 읽지 못했을 때(``ps`` 없음 · 시간 초과 · 0이 아닌 종료 코드)
    """
    if sys.platform == "win32":
        return [{"pid": pid} for pid in pids if _windows_alive(pid)]
    try:
        completed = subprocess.run(
            ["ps", "axww", "-o", "pid=,stat=,args="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except subprocess.SubprocessError as e:
        raise OSError(f"ps: {e}") from e
    if completed.returncode != 0:
        raise OSError(f"ps: 종료 코드 {completed.returncode}")
    listing = completed.stdout
    found: list[dict[str, object]] = []
    for row in listing.splitlines():
        parts = row.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or parts[1].startswith("Z"):
            continue
        pid = int(parts[0])
        args = parts[2] if len(parts) > 2 else ""
        if pid in pids or (data_dir in args and pid != os.getpid()):
            found.append({"pid": pid, "args": args})
    return found


def _windows_alive(pid: int) -> bool:
    """Windows에서 pid의 프로세스가 아직 도는지 — 종료 코드가 ``STILL_ACTIVE``인지로 본다."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _end_left(pid: int) -> None:
    """점검이 남긴 엔진 쪽 프로세스를 끝낸다. 이미 끝났으면 넘어간다.

    Windows는 엔진이 앱의 잡 객체에 들어 있어 점검이 끝날 때 함께 끝난다 — 따로 끝내지 않는다.
    """
    if sys.platform == "win32":
        return
    import signal

    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _check_files(logs_dir: str) -> tuple[dict[str, str], dict[str, str]]:
    """점검의 엔진 로그 폴더 파일을 읽는다. 읽지 못한 파일이 있어도 나머지를 읽는다 (#930).

    kill은 충돌 기록 파일을 정리하는 스레드를 기다리지 않는다. 목록을 읽은 뒤 그 파일이 없어지거나
    (``FileNotFoundError``), Windows에서는 지워지는 중이라 열리지 않을 수 있다(``PermissionError``).

    Returns:
        읽은 파일(이름 → 끝 2,000자)과 읽지 못한 파일(이름 → 예외 이름과 까닭)
    """
    files: dict[str, str] = {}
    unread: dict[str, str] = {}
    if not os.path.isdir(logs_dir):
        return files, unread
    for name in sorted(os.listdir(logs_dir)):
        path = os.path.join(logs_dir, name)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                files[name] = f.read()[-2000:]
        except OSError as e:
            unread[name] = f"{type(e).__name__}: {e.strerror}"
    return files, unread
