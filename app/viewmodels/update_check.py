"""새 버전 확인의 상태 — 켤 때 한 번과 설정 창의 「지금 확인」이 같은 확인을 쓴다 (#919).

요청은 워커 스레드가 보내고 결과는 `MainCall`(큐 연결 Signal)로 메인 스레드에 온다.
"""

import logging
import threading
from enum import StrEnum

from PySide6.QtCore import QObject, Signal

import config.config as config
from app.system import release_check, settings
from app.system.release_check import CheckFailure, Release, ReleaseCheckError
from app.system.thread_handoff import MainCall

logger = logging.getLogger(__name__)

CHECK_KEY = "checkUpdates"  # 설정 키 — 켤 때 확인하기
DISMISSED_KEY = "dismissedUpdate"  # 설정 키 — 사용자가 알림을 닫은 버전


class CheckState(StrEnum):
    """확인이 어디까지 왔는지."""

    UNKNOWN = "unknown"  # 이번 실행에서 확인한 결과가 없다
    CHECKING = "checking"  # 답을 기다린다
    DONE = "done"  # 최신 릴리즈를 읽었다
    FAILED = "failed"  # 「지금 확인」이 실패했다


def _read_release(reply: MainCall) -> None:
    """워커 스레드 — 최신 릴리즈를 읽어 넘긴다. 예상 못 한 예외에도 답한다."""
    try:
        release = release_check.fetch_latest_release()
    except ReleaseCheckError as error:
        logger.info("새 버전을 확인하지 못했다: %s (%s)", error.failure, error)
        reply("_onFailed", error.failure)
    except Exception:
        logger.exception("새 버전을 확인하는 중 예외")
        reply("_onFailed", CheckFailure.BAD_ANSWER)
    else:
        reply("_onRelease", release)


class UpdateCheck(QObject):
    """최신 정식 릴리즈를 확인하고 결과를 든다 — 메인 스레드에서 쓴다 (#919).

    켤 때의 확인이 실패하면 로그에만 남고 상태는 확인 전으로 돌아간다. 「지금 확인」이 실패하면 상태가 `FAILED`가
    되고 `failure`에 까닭이 남는다. 도는 동안 다시 부르면 요청을 더 보내지 않는다.
    """

    changed = Signal()  # 상태 · 최신 릴리즈 · 닫은 버전 가운데 하나가 바뀌었다

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.state = CheckState.UNKNOWN
        self.failure: CheckFailure | None = None  # `FAILED`일 때만 있다
        self.release: Release | None = (
            None  # 마지막으로 읽은 최신 릴리즈 — 뒤의 실패로 지워지지 않는다
        )
        self._asked = False  # 도는 확인을 사용자가 눌렀는지 — 참이면 실패를 보인다

    def checkAtStart(self) -> None:
        """앱을 켤 때 한 번 부른다 — 「켤 때 확인하기」를 껐으면 요청을 보내지 않는다."""
        if settings.load_setting(CHECK_KEY):
            self._check()

    def checkNow(self) -> None:
        """사용자가 「지금 확인」을 눌렀다 — 켤 때의 확인이 아직 돌면 그 결과를 기다린다."""
        self._asked = True
        self._check()

    def hasNewer(self) -> bool:
        """읽은 최신 릴리즈가 지금 버전보다 새것인지."""
        return self.release is not None and release_check.is_newer(
            self.release.version, config.get_app_version()
        )

    def notice(self) -> Release | None:
        """메인 창에 알릴 릴리즈 — 새것이 없거나 사용자가 그 버전의 알림을 닫았으면 None."""
        if not self.hasNewer() or self.release.version == settings.load_setting(DISMISSED_KEY):
            return None
        return self.release

    def dismiss(self) -> None:
        """지금 알림을 닫는다 — 같은 버전은 다음 실행에서도 다시 알리지 않는다."""
        if self.release is not None:
            settings.update_settings({DISMISSED_KEY: self.release.version})
            self.changed.emit()

    def onSettingsReset(self) -> None:
        """설정을 초기화한 뒤 부른다 — 닫은 버전이 지워져 알림이 다시 보일 수 있다."""
        self.changed.emit()

    def _check(self) -> None:
        if self.state is CheckState.CHECKING:
            return
        self.state = CheckState.CHECKING
        self.failure = None
        worker = threading.Thread(
            target=_read_release, args=(MainCall(self),), name="ReleaseCheck", daemon=True
        )
        try:
            worker.start()
        except RuntimeError:  # 스레드를 더 만들 수 없다 — 답할 워커가 없으니 여기서 끝낸다
            logger.exception("새 버전을 확인할 스레드를 시작하지 못했다")
            self._onFailed(CheckFailure.BAD_ANSWER)
            return
        self.changed.emit()

    def _onRelease(self, release: Release) -> None:
        """메인 스레드 — 최신 릴리즈가 왔다."""
        self._asked = False
        self.release = release
        self.state = CheckState.DONE
        logger.info("최신 정식 릴리즈: %s (새 버전: %s)", release.version, self.hasNewer())
        self.changed.emit()

    def _onFailed(self, failure: CheckFailure) -> None:
        """메인 스레드 — 확인하지 못했다. 사용자가 누른 확인일 때만 실패를 상태로 남긴다."""
        if self._asked:
            self.state, self.failure = CheckState.FAILED, failure
        else:
            self.state = CheckState.UNKNOWN
        self._asked = False
        self.changed.emit()
