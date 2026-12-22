"""단계 하나의 ffmpeg를 붙잡아 둔 채 띄우고, 앱이 멈춘 뒤에 놓아주는 도우미 (#865).

짧은 단계의 ffmpeg는 10ms 안팎에 끝난다. 앱의 멈추기가 그보다 늦으면 이미 끝난 프로세스를 멈추려
하므로, "도는 도중에 멈춘다"가 단계 길이와 스레드 경합에 달려 있다. 붙잡아 두면 앱이 언제
멈추든 ffmpeg가 아직 일을 시작하지 않았다.
"""

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import core.utils.ffmpeg as ffmpeg_module

_CREATE_SUSPENDED = 0x00000004  # Windows 프로세스 생성 플래그 — subprocess에는 이 상수가 없다

# $1.ready 파일을 만들고, $1 파일이 생길 때까지 0.01초마다 확인하다가 같은 PID로 나머지 인자의 명령이 된다
_WAIT_THEN_EXEC = (
    'gate=$1; shift; : > "$gate.ready"; while [ ! -e "$gate" ]; do sleep 0.01; done; exec "$@"'
)
_READY_LIMIT_SECONDS = 10.0  # 셸이 기다리기 시작할 때까지의 한도 — 보통 수 ms다


def _wait_until_holding(process: subprocess.Popen, gate: Path) -> None:
    """셸이 신호 파일을 기다리기 시작할 때까지 기다린다 — 그 전에는 앱에 프로세스를 넘기지 않는다.

    macOS의 ``/bin/sh``는 뜬 직후 받은 SIGSTOP을 잃는다. 신호는 보내지지만 프로세스가 서지
    않는다. ``/bin/bash``나 ffmpeg를 바로 띄우면 잃지 않는다(#865 측정).

    Raises:
        RuntimeError: 한도 안에 기다리기 시작하지 않은 경우. 프로세스는 끝낸다
    """
    ready = gate.with_name(gate.name + ".ready")
    end = time.monotonic() + _READY_LIMIT_SECONDS
    while not ready.exists():
        if time.monotonic() >= end or process.poll() is not None:
            process.kill()
            process.wait()
            raise RuntimeError("붙잡아 둘 셸이 신호 파일을 기다리기 시작하지 않았다")
        time.sleep(0.001)


def hold_until_suspended(
    monkeypatch: Any, marker: str, gate: Path, on_suspended: Callable[[], None]
) -> None:
    """marker가 든 명령의 첫 ffmpeg를 붙잡아 둔 채 띄우고, 앱의 멈추기가 성공하면 놓아준다.

    놓아준 프로세스는 앱이 건 멈춤 때문에 그대로 서 있다가, 앱이 다시 돌리면 일을 시작한다.
    앱이 멈추지 않은 채 됐다고만 답하면 놓아준 때부터 돌아 끝난다. 앱의 멈추기가 끝내 성공하지
    않으면 계속 붙잡혀 있다 — 부르는 쪽이 제한 시간을 걸어 프로세스를 끝낸다.

    ``record_processes``와 함께 쓰면 이 함수를 먼저 부른다. 그래야 그쪽이 원래 명령을 받는다.

    Args:
        marker: 붙잡을 단계의 명령에만 있는 글
        gate: Windows가 아닌 OS에서 놓아줄 때 만드는 신호 파일의 자리(아직 없어야 한다). 셸은
            기다리기 시작하면 옆에 ``.ready``를 붙인 파일을 만든다
        on_suspended: 놓아준 직후 한 번 부른다. 앱의 멈추기를 부른 스레드에서 돈다
    """
    held: list[subprocess.Popen] = []
    released: list[subprocess.Popen] = []
    real_popen = subprocess.Popen
    real_switch = ffmpeg_module._set_suspended

    class Holding(real_popen):
        def __init__(self, args: Any, **kwargs: Any) -> None:
            mine = not held and any(marker in str(part) for part in args)
            if mine and sys.platform == "win32":
                kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_SUSPENDED
            elif mine:
                args = ["/bin/sh", "-c", _WAIT_THEN_EXEC, "sh", str(gate), *args]
            super().__init__(args, **kwargs)
            if mine:
                if sys.platform != "win32":
                    _wait_until_holding(self, gate)
                held.append(self)

    def switch(process: subprocess.Popen, suspended: bool) -> bool:
        done = real_switch(process, suspended)
        if suspended and done and process in held and not released:
            released.append(process)
            if sys.platform == "win32":
                # 멈춤은 횟수로 센다 — 띄울 때 건 한 번만 풀고 앱이 건 한 번은 남긴다
                real_switch(process, False)
            else:
                gate.touch()
            on_suspended()
        return done

    monkeypatch.setattr(ffmpeg_module.subprocess, "Popen", Holding)
    monkeypatch.setattr(ffmpeg_module, "_set_suspended", switch)
