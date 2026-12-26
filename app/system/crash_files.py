"""프로세스마다 따로 두는 충돌 기록 파일 — 이름 예약 · 끝난 뒤 이름 정하기 · 남은 파일 정리 (#885 · #902).

기록은 충돌하는 프로세스가 직접 쓴다(``faulthandler``). 엔진의 파일은 앱이 이름을 예약해 넘기고 엔진이
끝난 뒤 정리한다. 앱의 파일은 앱이 스스로 예약하고, 다음에 켠 앱이 정리한다 — 충돌한 프로세스는 제 파일의
이름을 바꿀 수 없다. ``kind``는 프로세스 종류(``app`` · ``engine``)이고 파일 이름의 앞부분이 된다.

- ``<kind>_<날짜>_<시각>.tmp`` — 도는 프로세스가 연 파일. 충돌하지 않으면 비어 있다
- ``<kind>-crash_<날짜>_<시각>.log`` — 충돌로 끝난 프로세스의 기록
- ``<kind>_<날짜>_<시각>.log`` — 내용은 있으나 충돌로 끝나지 않은 프로세스의 기록. Windows의
  ``faulthandler``는 처리된 예외에도 스택을 쓴다. 충돌로 잘못 판정했을 때를 위해 지우지 않고, 이름에 crash를
  넣지 않는다

빈 파일은 지운다. 내용이 있는 파일은 지우지 않고, 개수도 제한하지 않는다 — 다운로드 로그와 같다.

다른 실행이 쓰는 파일은 잠금으로 안다. macOS · Linux는 띄운 쪽과 쓰는 쪽이 공유 잠금(``flock``)을 쥐고,
남은 파일을 정리하는 쪽은 배타 잠금을 얻은 파일만 건드린다. Windows는 열려 있는 파일의 이름을 바꾸거나
지우지 못한다.
"""

import itertools
import logging
import os
import re
import sys
import time
from datetime import datetime
from typing import TextIO

from app.system.crash_diagnostics import (
    attach_crash_file,
    install_exception_hooks,
    read_crash_record,
    record_ends_in_crash,
)

if sys.platform != "win32":
    import fcntl

logger = logging.getLogger(__name__)

APP_KIND = "app"  # 앱의 충돌 기록 파일 이름 앞부분
# 앞 버전의 앱이 실행마다 비우고 다시 쓰던 충돌 기록 파일 — 이제 쓰지 않는다
_OLD_APP_CRASH_NAME = "crash.log"

# Windows에서 아직 열려 있는 파일의 정리를 다시 해 보는 한도 · 간격(초). 띄운 프로세스가 끝나도 그 자식인
# 실제 엔진(onefile 실행 파일 · venv의 python.exe)은 명령 파이프 EOF를 받고 제 정리 한도(12초) 안에 끝난다
BUSY_SECONDS = 15.0
_BUSY_STEP_SECONDS = 0.1


class CrashFile:
    """띄운 쪽이 쥐는 충돌 기록 파일 하나 — ``reserve``로 만들고 ``settle``이나 ``release``로 놓는다."""

    def __init__(self, path: str, descriptor: int) -> None:
        """
        Args:
            path: 예약한 ``.tmp`` 파일
            descriptor: 그 파일을 연 디스크립터 — 놓을 때까지 다른 실행의 정리를 막는다
        """
        self.path = path
        self._descriptor: int | None = descriptor

    @classmethod
    def reserve(cls, log_dir: str, kind: str) -> "CrashFile":
        """지금 시각의 이름으로 빈 파일을 만들어 쥔다.

        같은 초의 이름이 이미 쓰였으면 ``_2`` · ``_3``을 붙인다(다운로드 로그와 같다). 없을 때만 만들어지는
        방식(``O_EXCL``)이라 앱 둘이 동시에 예약해도 이름이 겹치지 않는다. 이름을 바꾼 뒤의 파일이 있는
        이름도 쓰지 않는다 — 나중에 이름을 바꿀 때 앞 기록을 덮어쓰지 않게 한다.

        Raises:
            OSError: 폴더에 파일을 만들지 못했을 때
        """
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        for number in itertools.count(1):
            suffix = stamp if number == 1 else f"{stamp}_{number}"
            path = os.path.join(log_dir, f"{kind}_{suffix}.tmp")
            try:
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
            except FileExistsError:
                continue
            made = cls(path, descriptor)
            # .tmp를 만든 뒤에 본다 — 다른 실행이 .tmp의 이름을 막 바꿨어도 바뀐 이름이 보인다
            if any(os.path.exists(_final_path(path, crashed=crashed)) for crashed in (True, False)):
                made.settle(crashed=False)
                continue
            if _share(descriptor) and _is_at(descriptor, path):
                return made
            made.release()  # 만들자마자 다른 실행의 정리가 가져갔다
        raise AssertionError("unreachable")

    def crash_record(self) -> str | None:
        """프로세스가 끝난 뒤 가려진 충돌 기록을 읽는다. 비었거나 정상 종료 표식으로 끝나면 None.

        Raises:
            OSError: 파일을 읽지 못했을 때
        """
        if not record_ends_in_crash(self.path):
            return None
        return read_crash_record(self.path)

    def settle(self, *, crashed: bool, wait: float = 0.0) -> None:
        """끝난 프로세스의 파일을 정리하고 놓는다 — 비었으면 지우고, 아니면 이름을 바꾼다.

        예외를 내지 않는다. 정리하지 못한 파일은 다음 시작의 ``settle_leftovers``가 정리한다.

        Args:
            crashed: 충돌로 끝났는지
            wait: Windows에서 파일이 아직 열려 있을 때 다시 해 보는 한도(초). 메인 스레드에서는 0으로 부른다
        """
        if sys.platform == "win32":
            self.release()  # Windows는 이 디스크립터가 열려 있으면 이름을 바꾸지 못한다
        deadline = time.monotonic() + (wait if sys.platform == "win32" else 0.0)
        try:
            while True:
                try:
                    _settle(self.path, crashed=crashed)
                    return
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(_BUSY_STEP_SECONDS)
        except FileNotFoundError:
            pass  # 다른 실행이 먼저 정리했다
        except OSError:
            logger.warning("Could not settle the crash record file", exc_info=True)
        finally:
            self.release()

    def release(self) -> None:
        """파일을 그대로 두고 놓는다. 다시 불러도 된다."""
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            os.close(descriptor)


def install_crash_diagnostics(log_dir: str) -> str | None:
    """앱의 충돌 진단을 켠다 — 앞 실행이 남긴 파일을 정리하고, 이 실행의 새 파일과 예외 훅을 건다 (#902).

    앱 시작 때 앱 로그 설정(``setup_logging``) 뒤에 한 번만 부른다 — 다시 부르면 예외 훅이 겹쳐 같은 예외가
    두 번 남는다. 예외를 내지 않는다. 로그 폴더에 쓸 수 없으면 충돌 기록만 남지 않는다.

    앞 버전의 ``crash.log``로는 알리지 않는다 — 정상 종료 표식이 없어 충돌이었는지 알 수 없다.

    Args:
        log_dir: 충돌 기록 파일을 둘 로그 폴더 (없으면 만든다)

    Returns:
        충돌로 끝난 앞 실행이 있으면 그 가려진 기록, 여럿이면 가장 새 것. 없으면 None. 이름을 바꾸지 못한 기록은
        돌려주지 않는다 — 다음 시작에도 남아 같은 충돌을 또 알리게 된다
    """
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        logger.warning("Could not make the logs folder", exc_info=True)
    records = settle_leftovers(log_dir, APP_KIND)
    remove_if_empty(os.path.join(log_dir, _OLD_APP_CRASH_NAME))
    install_own_crash_record(log_dir, APP_KIND)
    return records[-1] if records else None


def remove_if_empty(path: str) -> None:
    """앞 버전이 쓰던 충돌 기록 파일이 비었으면 지운다 — 충돌하지 않았는데 crash라는 이름이 남지 않게 한다.

    내용이 있으면 그대로 둔다. 파일이 없어도, 지우지 못해도 예외를 내지 않는다.
    """
    try:
        if os.path.getsize(path) == 0:
            os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Could not remove the empty %s", os.path.basename(path), exc_info=True)


def install_own_crash_record(log_dir: str, kind: str, path: str | None = None) -> None:
    """이 프로세스의 충돌 스택을 자기 파일에 쓰게 하고 예외 훅을 건다. 시작 때 한 번 부른다.

    파일을 열지 못해도 예외를 내지 않는다 — 충돌 기록만 남지 않는다.

    Args:
        log_dir: 로그 폴더 — 이미 있어야 한다
        kind: 프로세스 종류. ``path``가 없을 때 이름을 만드는 데 쓴다
        path: 띄운 쪽이 예약한 파일. None이면 여기서 예약한다
    """
    reserved = None
    try:
        reserved = CrashFile.reserve(log_dir, kind) if path is None else None
        crash_file = _open_shared(path if reserved is None else reserved.path)
    except OSError:
        logger.warning("Could not open the crash record — crash stacks are not kept", exc_info=True)
    else:
        attach_crash_file(crash_file)
    finally:
        if reserved is not None:
            reserved.release()  # 열었으면 이제 crash_file이 잠금을 쥔다
    install_exception_hooks()


def settle_leftovers(log_dir: str, kind: str) -> list[str]:
    """앞 실행이 정리하지 못하고 남긴 ``.tmp``를 정리한다. 앱 시작 때 부른다.

    충돌 기록이 든 것은 가려서 앱 로그에 적고 이름을 바꾼다. 빈 것은 지운다. 도는 프로세스의 파일은
    건드리지 않는다. 예외를 내지 않는다.

    Returns:
        정리한 파일 가운데 충돌로 끝난 것의 가려진 기록 — 기록이 적힌 때가 이른 것부터
    """
    pattern = re.compile(rf"{re.escape(kind)}_\d{{8}}_\d{{6}}(_\d+)?\.tmp")
    try:
        names = sorted(name for name in os.listdir(log_dir) if pattern.fullmatch(name))
    except OSError:
        logger.warning("Could not list the crash record files", exc_info=True)
        return []
    crashes: list[tuple[float, str]] = []
    for name in names:
        try:
            crash = _settle_leftover(os.path.join(log_dir, name))
        except OSError as e:
            # 다른 실행이 쓰고 있거나 먼저 정리했다
            logger.info("Left the crash record file %s as it is: %s", name, type(e).__name__)
            continue
        if crash is not None:
            logger.error("Previous %s process crashed — crash record:\n%s", kind, crash[1])
            crashes.append(crash)
    # 이름의 시각은 프로세스가 뜬 때다 — 앱을 둘 켰으면 먼저 뜬 쪽이 나중에 충돌할 수 있다
    return [record for _written, record in sorted(crashes, key=lambda crash: crash[0])]


def _settle_leftover(path: str) -> tuple[float, str] | None:
    """쓰는 프로세스가 없는 ``.tmp`` 하나를 정리한다. 충돌 기록이었으면 (적힌 때, 가려진 글)을 돌려준다.

    Raises:
        OSError: 다른 실행이 쓰고 있거나, 읽거나 이름을 바꾸지 못했을 때
    """
    if sys.platform == "win32":
        # 도는 프로세스가 열어 두었으면 PermissionError다. 읽기 전에 본다 — 읽은 뒤에 그 프로세스가 기록이나
        # 정상 종료 표식을 쓰고 끝나면 낡은 판정으로 정리하게 된다
        os.rename(path, path)
    descriptor = os.open(path, os.O_RDWR)
    try:
        if sys.platform != "win32":
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not _is_at(descriptor, path):
                raise FileNotFoundError(path)  # 잠금을 얻는 사이 같은 이름의 새 파일로 바뀌었다
        crashed = record_ends_in_crash(path)
        crash = (os.fstat(descriptor).st_mtime, read_crash_record(path)) if crashed else None
        if sys.platform != "win32":
            _settle(path, crashed=crashed)
    finally:
        os.close(descriptor)
    if sys.platform == "win32":
        _settle(path, crashed=crashed)  # Windows는 디스크립터를 닫아야 이름을 바꿀 수 있다
    return crash


def _settle(path: str, *, crashed: bool) -> None:
    """빈 파일은 지우고, 내용이 있으면 ``crashed``에 맞는 이름으로 바꾼다."""
    if os.path.getsize(path) == 0:
        os.remove(path)
    else:
        os.rename(path, _final_path(path, crashed=crashed))


def _final_path(path: str, *, crashed: bool) -> str:
    """``.tmp`` 파일이 정리된 뒤의 경로."""
    folder, name = os.path.split(path)
    kind, stamp = name.removesuffix(".tmp").split("_", 1)
    return os.path.join(folder, f"{kind}{'-crash' if crashed else ''}_{stamp}.log")


def _open_shared(path: str) -> TextIO:
    """충돌 기록을 쓸 파일을 열고 공유 잠금을 쥔다 — 프로세스가 끝나면 잠금이 풀린다."""
    crash_file = open(path, "w", encoding="ascii", errors="replace")
    _share(crash_file.fileno())
    return crash_file


def _share(descriptor: int) -> bool:
    """공유 잠금을 쥔다. 다른 실행이 배타 잠금을 쥐고 있을 때만 False.

    잠금을 지원하지 않는 파일 시스템이면 잠금 없이 쓴다 — 그런 곳에서는 정리하는 쪽도 배타 잠금을 얻지
    못해 파일을 건드리지 않는다.
    """
    if sys.platform == "win32":
        return True
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError:
        logger.warning("Could not lock the crash record file", exc_info=True)
    return True


def _is_at(descriptor: int, path: str) -> bool:
    """연 파일이 아직 그 경로에 있는지 본다."""
    try:
        return os.path.samestat(os.fstat(descriptor), os.stat(path))
    except FileNotFoundError:
        return False
