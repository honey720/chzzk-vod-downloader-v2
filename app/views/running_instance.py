"""앱을 또 켰을 때의 화면 — 켜져 있는 창 앞으로 가져오기 · 끝낼지 묻는 창 (#917).

켜져 있는 앱은 ``answer_other_starts``로 요청에 답하기 시작한다. 새로 켠 앱은 ``RunningAppChoices``로 묻는다.
판정과 주고받기는 ``app/system/instance_channel.py``가 한다.
"""

import logging
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.system.instance_channel import InstanceServer
from app.system.instance_lock import Holder, InstanceLock
from app.views.main_window import APP_DISPLAY_NAME, VodDownloader
from app.widgets.focus_ring import watch_dialog_buttons
from config.config import get_app_version

logger = logging.getLogger(__name__)

# 창을 앞으로 가져온 뒤 정말 앞에 왔는지 보기까지의 시간(ms) — 활성은 OS가 나중에 알려 준다
_FRONT_CHECK_MS = 500


# ============ 켜져 있는 앱 ============


class MainWindowDoor(QObject):
    """새로 켠 앱의 요청을 메인 창에 전한다(``RunningWindow``) — 메인 창의 자식이다."""

    def __init__(self, window: VodDownloader) -> None:
        super().__init__(window)
        self._window = window

    def show(self) -> bool:
        """메인 창을 앞으로 가져온다. 이미 닫힌 창이면 False — 앱이 끝나는 중이다.

        설정 창처럼 메인 창을 막는 창이 떠 있으면 그 창도 앞으로 가져온다. OS가 막아 앞에 오지 못했으면
        작업 표시줄 단추를 깜빡이거나(Windows · Linux) Dock 아이콘을 튀게 한다(macOS).
        """
        if not self._window.isVisible():
            return False
        self._window._bringToFront()
        self._raiseBlocking()
        QTimer.singleShot(_FRONT_CHECK_MS, self, lambda: self._retryIfBehind())
        return True

    def _raiseBlocking(self) -> None:
        blocking = QApplication.activeModalWidget()
        if blocking is not None:
            blocking.raise_()
            blocking.activateWindow()

    def _isBehind(self) -> bool:
        return self._window.isVisible() and not self._window._inFront()

    def _retryIfBehind(self) -> None:
        """앞에 오지 못했으면 한 번 더 부른다 — macOS는 최소화가 풀리는 동안의 활성 요청을 버린다."""
        if self._isBehind():
            self._window._bringToFront()
            self._raiseBlocking()
            QTimer.singleShot(_FRONT_CHECK_MS, self, lambda: self._alertIfBehind())

    def _alertIfBehind(self) -> None:
        if self._isBehind():
            logger.info("The OS kept the window behind — asking for attention instead")
            QApplication.alert(self._window)

    def downloading(self) -> bool:
        """받는 중인지."""
        return self._window.downloadViewModel.isDownloading()

    def quit(self) -> None:
        """묻지 않고 메인 창을 닫는다 — 사용자는 새로 켠 앱에서 이미 끝내기를 골랐다.

        떠 있는 대화상자는 취소로 닫는다. 메인 창은 그 대화상자의 이벤트 루프가 돌아간 뒤에 닫는다.
        """
        self._window.quitAgreed = True
        dialog = QApplication.activeModalWidget()
        while dialog is not None and _cancel(dialog):
            following = QApplication.activeModalWidget()
            if following is dialog:
                break
            dialog = following
        QTimer.singleShot(0, self, self._closeWindow)

    def _closeWindow(self) -> None:
        if self._window.isVisible():
            self._window.close()


def _cancel(dialog: QWidget) -> bool:
    """대화상자를 취소로 닫는다. 닫혔으면 True.

    ``close()``는 설정 창처럼 저장할지 되묻는 창에서 답을 기다리므로 ``reject()``를 부른다. 메시지 상자는
    ``close()``가 취소 버튼을 누른 것과 같고, ``reject()``는 누른 버튼을 남기지 않는다.
    """
    if isinstance(dialog, QDialog) and not isinstance(dialog, QMessageBox):
        dialog.reject()
        return not dialog.isVisible()
    return dialog.close()


def answer_other_starts(
    window: VodDownloader, lock: InstanceLock, language: str, theme: str
) -> InstanceServer | None:
    """또 켠 앱의 요청에 답하기 시작하고 연결할 이름을 잠금 파일에 적는다. 메인 창이 뜬 뒤에 부른다.

    ``QtNetwork``를 불러오지 못하면 답하지 않고 앱은 그대로 돈다 — 또 켠 쪽에는 응답하지 않는 앱으로 보인다.

    Args:
        language: 이 앱의 언어 설정 — 또 켠 쪽의 묻는 창이 따른다
        theme: 이 앱의 테마 설정
    """
    try:
        server = InstanceServer(MainWindowDoor(window), get_app_version(), window)
    except ImportError:
        logger.warning(
            "QtNetwork is not available — other starts cannot reach this app", exc_info=True
        )
        return None
    # 이벤트 루프가 끝나면 답할 수 없다 — 닫아 두면 또 켠 쪽이 기다리지 않고 잠금이 풀리는 것만 본다
    QApplication.instance().aboutToQuit.connect(server.close)
    lock.announce(server.listen(), language, theme)
    return server


# ============ 새로 켠 앱 ============


class RunningAppNotice(QDialog):
    """켜져 있는 앱을 어떻게 할지 묻는 창 — 끝내기를 고르면 ``Accepted``, 닫으면 ``Rejected``.

    기본 버튼과 Esc는 「닫기」다 — 켜져 있는 앱이 받는 중일 수 있어 Enter 한 번으로 끝내지 않는다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_DISPLAY_NAME)
        self.messageLabel = QLabel(self)
        self.messageLabel.setTextFormat(Qt.TextFormat.PlainText)
        self.endButton = QPushButton(self)
        self.closeButton = QPushButton(self.tr("Close"), self)
        self.endButton.clicked.connect(self.accept)
        self.closeButton.clicked.connect(self.reject)
        # 버튼 차례는 모든 OS에서 같다 — 비정상 종료 알림(CrashNotice)과 같은 규칙
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        for button in (self.endButton, self.closeButton):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        root = QVBoxLayout(self)
        root.addWidget(self.messageLabel)
        root.addLayout(buttons)
        self.closeButton.setDefault(True)
        self.closeButton.setFocus(Qt.FocusReason.OtherFocusReason)
        watch_dialog_buttons(self)  # 키보드 초점에만 버튼 테두리(#622)

    def showOtherVersion(self, running: str, version: str, downloading: bool) -> None:
        """버전이 다른 앱이 켜져 있다는 글을 넣는다."""
        lines = [
            self.tr("Another version of the app is running."),
            "",
            self.tr("Running version: {0}").format(running),
            self.tr("Version you opened: {0}").format(version),
        ]
        if downloading:
            lines += [
                "",
                self.tr("The running app is downloading. Quitting it stops the download."),
            ]
        self.messageLabel.setText("\n".join(lines))
        self.endButton.setText(self.tr("Quit It and Open This Version"))

    def showNotResponding(self) -> None:
        """켜져 있는 앱이 응답하지 않는다는 글을 넣는다."""
        lines = [
            self.tr("The app is already running but does not respond."),
            self.tr("If it is downloading, quitting it stops the download."),
        ]
        self.messageLabel.setText("\n".join(lines))
        self.endButton.setText(self.tr("Quit It and Open Again"))

    def showCannotEnd(self) -> None:
        """켜져 있는 앱을 끝내지 못했다는 글을 넣는다 — 고를 것이 없어 「닫기」만 남긴다."""
        lines = [
            self.tr("Could not quit the running app."),
            self.tr("Quit it yourself, then open the app again."),
        ]
        self.messageLabel.setText("\n".join(lines))
        self.endButton.hide()


class RunningAppChoices:
    """새로 켠 앱이 묻는 창을 띄운다(``Choices``) — 처음 물을 때만 Qt 앱을 만든다."""

    def __init__(
        self,
        prepare: Callable[[Holder | None], list],
        restore: Callable[[list], None],
    ) -> None:
        """
        Args:
            prepare: 창을 띄우기 전에 한 번 부른다 — Qt 앱을 만들고 켜져 있는 앱의 테마 · 언어를 건다
            restore: 이어서 켤 때 ``prepare``의 결과를 넘겨 부른다
        """
        self._prepare = prepare
        self._restore = restore
        self._prepared: list | None = None

    def replace_version(self, running: Holder, version: str, downloading: bool) -> bool:
        """켜져 있는 앱을 끝내고 이 버전으로 켤지 묻는다."""
        notice = self._notice(running)
        notice.showOtherVersion(running.version, version, downloading)
        return self._ask(notice)

    def end_silent(self, running: Holder | None) -> bool:
        """응답하지 않는 앱을 끝내고 새로 켤지 묻는다."""
        notice = self._notice(running)
        notice.showNotResponding()
        return self._ask(notice)

    def cannot_end(self, running: Holder | None) -> None:
        """켜져 있는 앱을 끝내지 못했다고 알린다."""
        notice = self._notice(running)
        notice.showCannotEnd()
        self._ask(notice)

    def finish(self) -> None:
        """이 실행이 이어서 켜진다 — 창을 띄웠으면 Qt 앱을 되돌린다."""
        if self._prepared is not None:
            self._restore(self._prepared)

    def _notice(self, running: Holder | None) -> RunningAppNotice:
        if self._prepared is None:
            self._prepared = self._prepare(running)
        return RunningAppNotice()

    def _ask(self, notice: RunningAppNotice) -> bool:
        accepted = notice.exec() == QDialog.DialogCode.Accepted
        notice.deleteLater()
        QApplication.processEvents()  # 닫힌 창을 화면에서 바로 지운다 — 이어서 이벤트 루프 없이 기다린다
        return accepted
