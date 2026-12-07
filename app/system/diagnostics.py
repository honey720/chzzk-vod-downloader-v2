"""제보에 붙일 진단 글 — 앱 · OS · Qt · ffmpeg 버전만 담는다 (#649).

쿠키 · 경로 · 영상 제목 · 컴퓨터 이름은 담지 않는다. 글은 어느 화면 언어에서나 같은 영어다 — 제보를 읽는 쪽이 값을
찾기 쉽게.

ffmpeg 버전은 ffmpeg를 실행해 읽으므로 워커 스레드가 읽는다 — 메인 스레드는 기다리지 않는다.
"""

import logging
import threading

import PySide6
from PySide6.QtCore import QCoreApplication, QObject, QSysInfo, QTimer, Signal, qVersion

import config.config as config
from app.system import settings
from app.system.thread_handoff import MainCall
from core.utils.ffmpeg import VERSION_TIMEOUT, ffmpeg_version

logger = logging.getLogger(__name__)

UNKNOWN = "unknown"  # 값을 얻지 못한 자리에 적는 글
READ_LIMIT_MS = int(VERSION_TIMEOUT * 1000)  # 버전 답을 기다리는 한도(ms)


def diagnostics_text(ffmpeg: str | None) -> str:
    """진단 글 네 줄을 돌려준다 — ffmpeg 버전이 None이면 그 줄은 `unknown`이다.

    standalone 실행이면 `App:` 줄의 버전 뒤에 ` Portable`을 붙인다 — 버전 문자열은 그대로다(#752).
    """
    portable = settings.PORTABLE_LABEL if settings.is_portable() else ""
    system = f"{QSysInfo.prettyProductName()} ({QSysInfo.currentCpuArchitecture()})"
    return "\n".join(
        (
            f"App: {config.get_app_version()}{portable}",
            f"OS: {system}",
            f"Qt: {qVersion()} (PySide6 {PySide6.__version__})",
            f"ffmpeg: {ffmpeg or UNKNOWN}",
        )
    )


def request_ffmpeg_version(reply: MainCall, name: str, number: int) -> None:
    """ffmpeg 버전을 묻는다 — 답은 나중에 메인 스레드에서 `reply`의 `name(number, 버전 또는 None)`으로 온다.

    엔진을 다른 프로세스로 나누면 이 함수만 엔진에 버전을 묻는 메시지로 바꾼다(#649).
    """
    threading.Thread(
        target=_read_version, args=(reply, name, number), name="FFmpegVersion", daemon=True
    ).start()


def _read_version(reply: MainCall, name: str, number: int) -> None:
    """워커 스레드 — 버전을 읽어 넘긴다. 예상 못 한 예외에도 답(None)한다."""
    version: str | None = None
    try:
        version = ffmpeg_version()
    except Exception:
        logger.exception("ffmpeg 버전을 읽는 중 예외")
    reply(name, number, version)


class DiagnosticsReader(QObject):
    """진단 글을 메인 스레드를 막지 않고 만든다 — `request`로 시작하면 `ready`로 온다 (#649).

    읽는 동안의 `request`는 아무것도 하지 않는다. `READ_LIMIT_MS`를 넘으면 ffmpeg 줄이 `unknown`인 글을
    내고 늦은 답은 버린다 — ffmpeg 실행의 제한 시간과 따로 두는 까닭은 실행 파일을 찾는 데 걸리는 시간이 그
    제한에 들지 않아서다. `cancel` 뒤나 앱이 끝나는 중에 온 답도 버린다.
    """

    ready = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._number = 0  # 마지막으로 시작한 읽기의 번호 — 다른 번호의 답은 버린다
        self._reading = False
        self._limit = QTimer(self)
        self._limit.setSingleShot(True)
        self._limit.setInterval(READ_LIMIT_MS)
        self._limit.timeout.connect(self._onLimit)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.cancel)

    def request(self) -> None:
        """진단 글 만들기를 시작한다 — 이미 읽는 중이면 아무것도 하지 않는다."""
        if self._reading:
            return
        self._reading = True
        self._number += 1
        self._limit.start()
        request_ffmpeg_version(MainCall(self), "_onVersion", self._number)

    def cancel(self) -> None:
        """읽는 중이면 그 결과를 버린다 — 창을 닫거나 앱이 끝날 때."""
        self._reading = False
        self._limit.stop()

    def _onVersion(self, number: int, version: str | None) -> None:
        """메인 스레드 — 기다리던 답이면 글을 낸다."""
        if self._reading and number == self._number:
            self._finish(version)

    def _onLimit(self) -> None:
        logger.warning("ffmpeg 버전 답이 %d초 안에 오지 않았다", READ_LIMIT_MS // 1000)
        self._finish(None)

    def _finish(self, version: str | None) -> None:
        self.cancel()
        self.ready.emit(diagnostics_text(version))
