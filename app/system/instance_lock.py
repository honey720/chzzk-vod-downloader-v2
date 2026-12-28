"""데이터 폴더마다 앱을 하나만 켜는 잠금 — 폴더 안 ``instance.lock`` 파일 하나 (#917).

파일이 있는지가 아니라 **파일의 OS 잠금**으로 판정한다. macOS · Linux는 ``flock``, Windows는
``msvcrt.locking``이고, 프로세스가 끝나면(강제 종료 · 충돌 포함) OS가 푼다. 그래서 파일이 남아 있어도 다음
실행이 막히지 않는다. 파일은 지우지 않는다 — 지우면 두 실행이 서로 다른 파일을 잠글 수 있다.

잠근 앱은 같은 파일에 자기 정보(``Holder``)를 적는다. 새로 켠 앱이 그것으로 켜져 있는 앱에 연결하고, 응답하지
않으면 끝낼 프로세스를 찾는다. 내용은 잠금을 얻을 때마다 새로 쓴다.

잠글 수 없는 저장 위치(잠금을 지원하지 않는 네트워크 드라이브 등)에서는 판정하지 않고 앱을 켠다.

이 모듈은 Qt를 모른다 — 켜져 있는 앱과 주고받는 일은 ``app/system/instance_channel.py``에 있다.
"""

import json
import logging
import os
import stat
import sys
import threading
from dataclasses import dataclass, field, replace

from app.system.process_identity import ProcessMark, is_running, mark_of

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

LOCK_NAME = "instance.lock"  # 데이터 폴더 안 잠금 파일 이름
# Windows에서 잠그는 바이트의 자리 — 잠근 바이트는 다른 프로세스가 읽지 못하므로 내용보다 훨씬 뒤에 둔다
_LOCK_OFFSET = 1 << 20
_READ_LIMIT = 64 * 1024  # 읽을 내용의 상한(바이트) — 실제 내용은 1KB가 안 된다


@dataclass(frozen=True)
class Holder:
    """잠금을 쥔 앱이 적어 둔 정보."""

    process: ProcessMark  # 그 앱의 프로세스
    version: str  # 그 앱의 버전
    server: str = ""  # 연결할 로컬 서버의 전체 이름 — 창이 뜨기 전이면 빈 글
    language: str = "system"  # 그 앱의 언어 설정 — 새로 켠 쪽의 안내 창이 따른다
    theme: str = "system"  # 그 앱의 테마 설정
    engines: tuple[ProcessMark, ...] = field(default=())  # 그 앱이 띄운 엔진 프로세스


def _encode(holder: Holder) -> bytes:
    return json.dumps(
        {
            "pid": holder.process.pid,
            "started": holder.process.started,
            "version": holder.version,
            "server": holder.server,
            "language": holder.language,
            "theme": holder.theme,
            "engines": [[engine.pid, engine.started] for engine in holder.engines],
        }
    ).encode("utf-8")


def _decode(content: bytes) -> Holder | None:
    """적힌 내용을 읽는다. 비었거나 쓰는 중이거나 모르는 꼴이면 None."""
    try:
        values = json.loads(content.decode("utf-8"))
        return Holder(
            process=ProcessMark(int(values["pid"]), int(values["started"])),
            version=str(values["version"]),
            server=str(values.get("server", "")),
            language=str(values.get("language", "system")),
            theme=str(values.get("theme", "system")),
            engines=tuple(
                ProcessMark(int(pid), int(started)) for pid, started in values.get("engines", ())
            ),
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


class InstanceLock:
    """데이터 폴더 하나의 잠금 — ``claim``으로 얻고, 프로세스가 끝날 때까지 쥔다."""

    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(data_dir, LOCK_NAME)
        self._descriptor: int | None = None
        self._holder: Holder | None = None  # 이 앱이 적은 정보
        self._guard = threading.Lock()  # 엔진은 다른 스레드에서도 띄운다 — 정보 고치기를 하나씩

    def claim(self, version: str) -> bool:
        """잠금을 얻어 본다. 기다리지 않는다. 이미 쥐고 있으면 그대로 True다.

        Args:
            version: 잠금을 얻으면 적을 이 앱의 버전

        Returns:
            앱을 켜도 되는지. 다른 앱이 쥐고 있을 때만 False다. 판정할 수 없으면 까닭을 로그에 남기고 True
        """
        if self._descriptor is not None:
            return True
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            logger.warning(
                "Could not open %s — starting without the single-instance check",
                LOCK_NAME,
                exc_info=True,
            )
            return True
        try:
            taken = _try_lock(descriptor)
        except OSError:
            os.close(descriptor)
            logger.warning(
                "Could not lock %s — starting without the single-instance check",
                LOCK_NAME,
                exc_info=True,
            )
            return True
        if not taken:
            os.close(descriptor)
            return False
        self._descriptor = descriptor
        _remove_left_socket(self.holder())
        own = mark_of(os.getpid()) or ProcessMark(os.getpid(), 0)
        self._write(Holder(own, version))
        return True

    def holder(self) -> Holder | None:
        """잠금을 쥔 앱이 적어 둔 정보를 읽는다. 아직 적지 않았거나 읽지 못하면 None."""
        try:
            with open(self.path, "rb") as f:
                return _decode(f.read(_READ_LIMIT))
        except OSError:
            return None

    def announce(self, server: str, language: str, theme: str) -> None:
        """연결할 서버 · 언어 · 테마를 적는다 — 창이 뜬 뒤에 부른다. 잠금이 없으면 아무것도 하지 않는다."""
        with self._guard:
            if self._holder is not None:
                self._write(replace(self._holder, server=server, language=language, theme=theme))

    def add_engine(self, pid: int) -> None:
        """이 앱이 띄운 엔진 프로세스를 적는다. 잠금이 없거나 이미 끝난 프로세스면 적지 않는다.

        앞서 적은 엔진은 끝난 것만 뺀다 — 멈춘 엔진이 남아 있으면 새로 켠 앱이 함께 끝내야 한다.
        """
        engine = mark_of(pid)
        with self._guard:
            if engine is None or self._holder is None:
                return
            running = [kept for kept in self._holder.engines if is_running(kept)]
            self._write(replace(self._holder, engines=(*running, engine)))

    def release(self) -> None:
        """잠금을 놓는다. 앱은 부르지 않는다 — 프로세스가 끝날 때 OS가 푼다."""
        with self._guard:
            descriptor, self._descriptor, self._holder = self._descriptor, None, None
        if descriptor is not None:
            os.close(descriptor)

    def _write(self, holder: Holder) -> None:
        """정보를 파일에 쓴다 — 실패해도 잠금은 유지되고 앱은 계속 돈다."""
        self._holder = holder
        if self._descriptor is None:
            return
        try:
            os.ftruncate(self._descriptor, 0)
            os.lseek(self._descriptor, 0, os.SEEK_SET)
            os.write(self._descriptor, _encode(holder))
        except OSError:
            logger.warning("Could not write %s", LOCK_NAME, exc_info=True)


def _try_lock(descriptor: int) -> bool:
    """파일을 배타로 잠근다. 다른 프로세스가 잠갔으면 False.

    Raises:
        OSError: 이 저장 위치가 잠금을 지원하지 않을 때
    """
    if sys.platform == "win32":
        os.lseek(descriptor, _LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except PermissionError:  # 다른 프로세스가 잠근 바이트다(EACCES)
            return False
        return True
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _remove_left_socket(previous: Holder | None) -> None:
    """앞 실행이 비정상 종료하며 남긴 Unix 소켓 파일을 지운다 — 잠금을 얻은 뒤라 그 앱은 끝났다."""
    if sys.platform == "win32" or previous is None:
        return
    path = previous.server
    try:
        if os.path.basename(path).startswith("cvdv2-") and stat.S_ISSOCK(os.lstat(path).st_mode):
            os.remove(path)
    except OSError:
        pass  # 정상 종료했으면 이미 없다


_own_lock: InstanceLock | None = None  # 이 앱이 쥔 잠금 — 엔진을 띄우는 자리가 쓴다


def adopt(lock: InstanceLock) -> None:
    """이 앱의 잠금을 기억한다 — 그 뒤 띄우는 엔진을 ``note_engine``이 여기에 적는다."""
    global _own_lock
    _own_lock = lock


def note_engine(pid: int) -> None:
    """띄운 엔진 프로세스를 이 앱의 잠금 파일에 적는다. 잠금이 없으면(테스트 등) 아무것도 하지 않는다."""
    if _own_lock is not None:
        _own_lock.add_engine(pid)
