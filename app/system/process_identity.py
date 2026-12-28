"""다른 프로세스를 pid와 시작 시각으로 가려 알아보고 끝낸다 (#917).

pid는 프로세스가 끝나면 다른 프로세스가 다시 받는다. 시작 시각까지 같아야 같은 프로세스로 본다 — 적어 둔
pid만 믿고 끝내면 상관없는 프로그램을 끝낼 수 있다. 의존성을 쓰지 않고 OS마다 표준 경로로 읽는다.

- Windows: ``GetProcessTimes``. 끝낼 때는 시작 시각을 확인한 그 핸들로 끝낸다
- Linux: ``/proc/<pid>/stat``의 starttime
- macOS: ``proc_pidinfo``의 시작 시각
"""

import ctypes
import errno
import functools
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.05  # 프로세스가 끝났는지 되풀이해 보는 간격(초)

# Windows OpenProcess 권한 — 끝내기 · 제한된 정보 읽기 · 끝나기를 기다리기
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x102  # WaitForSingleObject — 아직 도는 프로세스


@dataclass(frozen=True)
class ProcessMark:
    """프로세스 하나를 가리키는 값 — pid와 시작 시각."""

    pid: int
    started: int  # OS가 적은 시작 시각 — 단위는 OS마다 다르다. 같은 기기에서 같은지만 비교한다


def mark_of(pid: int) -> ProcessMark | None:
    """지금 도는 프로세스의 표시를 만든다. 없거나 끝났거나 읽을 수 없으면 None."""
    started = _started(pid)
    return None if started is None else ProcessMark(pid, started)


def is_running(mark: ProcessMark) -> bool:
    """표시한 그 프로세스가 아직 도는지 — pid를 다른 프로세스가 다시 받았으면 False."""
    return _started(mark.pid) == mark.started


def end_process(mark: ProcessMark) -> bool:
    """표시한 프로세스를 강제로 끝낸다. 그 프로세스가 아니거나 권한이 없으면 건드리지 않고 False.

    끝나기를 기다리지 않는다.
    """
    if sys.platform == "win32":
        return _end_windows(mark)
    if not is_running(mark):
        return False
    try:
        os.kill(mark.pid, signal.SIGKILL)
    except OSError:
        logger.warning("Could not end process %d", mark.pid, exc_info=True)
        return False
    return True


def end_group_after(leader: ProcessMark, wait: float) -> None:
    """스스로 끝나는 프로세스를 ``wait``초까지 기다린 뒤, 그 프로세스와 그룹에 남은 것을 끝낸다.

    엔진 프로세스에 쓴다. 앱이 끝나면 엔진은 명령 파이프 EOF를 받고 임시 파일을 치운 뒤 스스로 끝난다.
    macOS · Linux의 엔진은 자기 그룹의 맨 앞이라 ffmpeg까지 그룹째 끝낸다. Windows는 앱의 잡 객체가 함께
    끝내므로 남아 있을 때만 그 프로세스를 끝낸다.
    """
    deadline = time.monotonic() + wait
    while is_running(leader) and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
    if sys.platform == "win32":
        if is_running(leader):
            end_process(leader)
        return
    current = _started(leader.pid)
    if current is not None and current != leader.started:
        return  # 그 pid를 다른 프로세스가 받았다 — 같은 번호의 그룹은 엔진의 것이 아니다
    # 그룹에 프로세스가 남아 있는 동안 그 번호는 다시 쓰이지 않는다. 그룹이 이미 비었으면 위의 확인과 아래
    # 호출 사이에 번호가 다시 쓰일 수 있다 — 그룹을 확인과 함께 끝내는 API가 macOS에는 없어 이 틈은 남는다
    try:
        os.killpg(leader.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # 남은 것이 없다
    except OSError as e:
        if e.errno != errno.EPERM:  # macOS는 좀비만 남은 그룹에 EPERM을 낸다
            logger.warning("Could not end process group %d", leader.pid, exc_info=True)


def _started(pid: int) -> int | None:
    """프로세스의 시작 시각. 없거나 끝났거나 읽을 수 없으면 None."""
    if pid <= 0:
        return None
    if sys.platform == "win32":
        return _started_windows(pid)
    if sys.platform == "darwin":
        return _started_macos(pid)
    return _started_linux(pid)


def _started_linux(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            text = f.read()
    except OSError:
        return None
    # 둘째 칸(이름)에 공백 · 괄호가 들 수 있어 마지막 괄호 뒤부터 센다 — 0번이 셋째 칸(상태)이다
    fields = text[text.rfind(b")") + 1 :].split()
    if len(fields) < 20 or fields[0] in (b"Z", b"X"):  # 좀비는 끝난 프로세스다
        return None
    return int(fields[19])  # 22번째 칸 starttime — 부팅 뒤 지난 클럭 틱


class _ProcBsdInfo(ctypes.Structure):
    """macOS proc_bsdinfo — 시작 시각만 읽는다. 앞 칸은 자리만 맞춘다."""

    _fields_ = [
        ("head", ctypes.c_uint32 * 12),  # flags · status · pid · uid 등
        ("names", ctypes.c_char * 48),  # comm 16 · name 32
        ("middle", ctypes.c_uint32 * 6),  # nfiles · pgid · pjobc · tdev · tpgid · nice
        ("start_seconds", ctypes.c_uint64),
        ("start_microseconds", ctypes.c_uint64),
    ]


@functools.cache
def _macos_library() -> ctypes.CDLL:
    """libproc의 함수가 든 libSystem — 한 번만 연다."""
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    library.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    library.proc_pidinfo.restype = ctypes.c_int
    return library


def _started_macos(pid: int) -> int | None:
    flavor = 3  # PROC_PIDTBSDINFO
    info = _ProcBsdInfo()
    size = ctypes.sizeof(info)
    if _macos_library().proc_pidinfo(pid, flavor, 0, ctypes.byref(info), size) != size:
        return None
    return info.start_seconds * 1_000_000 + info.start_microseconds


@functools.cache
def _windows_library() -> "ctypes.CDLL":
    """kernel32 — 쓰는 함수의 형을 맞춰 한 번만 연다."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    return kernel32


def _handle_started(handle: int) -> int | None:
    """연 프로세스 핸들의 시작 시각(100ns). 이미 끝난 프로세스면 None."""
    kernel32 = _windows_library()
    if kernel32.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
        return None  # 끝났지만 누가 핸들을 쥐어 pid가 남아 있다
    times = (ctypes.c_uint64 * 4)()  # 시작 · 끝 · 커널 · 사용자 시간(FILETIME 넷)
    places = [ctypes.byref(times, 8 * index) for index in range(4)]
    return times[0] if kernel32.GetProcessTimes(handle, *places) else None


def _started_windows(pid: int) -> int | None:
    kernel32 = _windows_library()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not handle:
        return None
    try:
        return _handle_started(handle)
    finally:
        kernel32.CloseHandle(handle)


def _end_windows(mark: ProcessMark) -> bool:
    kernel32 = _windows_library()
    access = _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE
    handle = kernel32.OpenProcess(access, False, mark.pid)
    if not handle:
        return False
    try:
        # 핸들을 쥔 동안 pid는 다시 쓰이지 않는다 — 확인한 프로세스와 끝내는 프로세스가 같다
        if _handle_started(handle) != mark.started:
            return False
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)
