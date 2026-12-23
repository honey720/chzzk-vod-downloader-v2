"""앞 실행이 충돌로 끝났음을 알리는 창 — 로그 폴더 열기 · 문제 신고 버튼 (#882)."""

from PySide6.QtCore import QEvent, QObject, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox, QPushButton, QWidget

from app.system import settings
from app.widgets.focus_ring import watch_dialog_buttons

# 이 저장소의 버그 리포트 양식 — 양식 이름 말고는 주소에 아무 값도 싣지 않는다
BUG_REPORT_URL = "https://github.com/honey720/chzzk-vod-downloader-v2/issues/new?template=bug.yml"


class CrashNotice(QMessageBox):
    """비정상 종료 알림 창 — 메인 창의 조작과 키보드 초점을 막지 않는다.

    「로그 폴더 열기」 · 「문제 신고」를 눌러도 창이 닫히지 않는다. 로그를 찾아 신고에 붙이려면 두 버튼을
    차례로 눌러야 한다. 닫기 버튼 · Esc · 창의 ✕로 닫는다. 메인 창이 닫히면 함께 닫힌다.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("crashNotice")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setIcon(QMessageBox.Icon.Warning)
        self.setWindowTitle(self.tr("Unexpected exit"))
        self.setText(self.tr("The app closed unexpectedly last time."))
        self.setInformativeText(
            self.tr(
                "If it keeps happening, report the problem and attach app.log from the logs folder."
            )
        )
        self.logsButton: QPushButton = self.addButton(
            self.tr("Open Logs Folder"), QMessageBox.ButtonRole.ActionRole
        )
        self.reportButton: QPushButton = self.addButton(
            self.tr("Report a Problem"), QMessageBox.ButtonRole.ActionRole
        )
        self.closeButton: QPushButton = self.addButton(QMessageBox.StandardButton.Close)
        self.setDefaultButton(self.closeButton)
        self.setEscapeButton(self.closeButton)
        self.logsButton.clicked.connect(self._openLogsFolder)
        self.reportButton.clicked.connect(self._openReportPage)
        watch_dialog_buttons(self)  # 키보드 초점에만 버튼 테두리(#622)
        parent.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """메인 창이 닫혀 숨으면 알림도 닫는다 — 보이는 채로 메인 창과 함께 파괴되지 않게 한다.

        창 최소화의 숨김은 OS가 보낸 것(spontaneous)이라 닫지 않는다.
        """
        if (
            event.type() == QEvent.Type.Hide
            and watched is self.parent()
            and not event.spontaneous()
        ):
            self.close()
        return super().eventFilter(watched, event)

    def done(self, result: int) -> None:
        """창을 닫는다 — 로그 폴더 · 신고 버튼을 누른 것이면 닫지 않는다.

        `QMessageBox`는 어느 버튼이든 누르면 이 함수로 창을 닫는다.
        """
        if self.clickedButton() in (self.logsButton, self.reportButton):
            return
        super().done(result)

    def reject(self) -> None:
        """창의 ✕로 닫는다 — 앞서 누른 버튼과 상관없이 닫는다.

        Qt는 ✕로 닫을 때 `clickedButton`을 바꾸기 전에 이 함수를 부른다. `done`을 거치면 앞서 누른 로그 폴더 ·
        신고 버튼이 남아 있어 닫히지 않는다.
        """
        super().done(QMessageBox.DialogCode.Rejected.value)

    def _openLogsFolder(self) -> None:
        path = settings.logs_dir()
        self._open(QUrl.fromLocalFile(path), path)

    def _openReportPage(self) -> None:
        self._open(QUrl(BUG_REPORT_URL), BUG_REPORT_URL)

    def _open(self, url: QUrl, shown: str) -> None:
        """OS의 기본 앱으로 연다 — 열지 못하면 경로 · 주소를 적어 알린다."""
        if not QDesktopServices.openUrl(url):
            QMessageBox.warning(
                self, self.tr("Warning"), self.tr("Could not open '{0}'.").format(shown)
            )


def show_crash_notice(window: QWidget) -> CrashNotice:
    """메인 창 위에 비정상 종료 알림을 띄우고 바로 돌아온다 — 메인 창이 뜬 뒤에 부른다."""
    notice = CrashNotice(window)
    notice.show()
    return notice
