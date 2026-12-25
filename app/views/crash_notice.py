"""비정상 종료를 알리는 창 — 충돌 기록과 로그 폴더 · 오류 내용 복사 · 버그 신고 버튼.

앞 실행의 앱 충돌은 다음 시작 때(#882), 다운로드 엔진의 충돌은 그 자리에서 바로 알린다(#885).
"""

from PySide6.QtCore import QEvent, QObject, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFontDatabase
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.system import settings
from app.system.crash_diagnostics import crash_report_text
from app.system.diagnostics import DiagnosticsReader
from app.widgets.copy_button import CopyButton
from app.widgets.focus_ring import watch_dialog_buttons

# 이 저장소의 버그 리포트 양식 — 양식 이름 말고는 주소에 아무 값도 싣지 않는다
BUG_REPORT_URL = "https://github.com/honey720/chzzk-vod-downloader-v2/issues/new?template=bug.yml"
OPENING_SIZE = (
    640,
    400,
)  # 처음 여는 크기(px) — 충돌 기록의 한 줄(경로 · 줄 번호 · 함수)이 읽히는 폭


class CrashNotice(QDialog):
    """비정상 종료 알림 창 — 메인 창의 조작과 키보드 초점을 막지 않는다.

    로그 폴더 · 복사 · 신고 버튼을 눌러도 창이 닫히지 않는다. 복사한 글을 신고에 붙이려면 버튼을 차례로 눌러야
    한다. 닫기 버튼 · Esc · 창의 ✕로 닫는다. 메인 창이 닫히면 함께 닫힌다.
    """

    def __init__(self, parent: QWidget, record: str, *, engine: bool = False) -> None:
        """
        Args:
            parent: 메인 창
            record: 가려진 충돌 기록(`read_crash_record`) — 이 창은 다시 가리지 않는다
            engine: 앱이 아니라 다운로드 엔진의 충돌이다 (#885)
        """
        super().__init__(parent)
        self._record = record
        self.setObjectName("engineCrashNotice" if engine else "crashNotice")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        if engine:
            title = self.tr("Download engine crash")
            message = self.tr("The download engine closed unexpectedly.")
            # 엔진 기록 파일은 홈 폴더를 가리지 않은 원본이다 — 가린 기록이 app.log에, 충돌 전 과정이 engine.log에 있다
            guide = self.tr(
                "If it keeps happening, report the bug and attach app.log and engine.log "
                "from the logs folder."
            )
        else:
            title = self.tr("Unexpected exit")
            message = self.tr("The app closed unexpectedly.")
            guide = self.tr(
                "If it keeps happening, report the bug and attach app.log from the logs folder."
            )
        self.setWindowTitle(title)

        self.messageLabel = QLabel(message, self)
        self.recordView = QPlainTextEdit(record, self)
        self.recordView.setReadOnly(True)
        self.recordView.setTabChangesFocus(True)
        self.recordView.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.recordView.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.guideLabel = QLabel(guide, self)
        self.guideLabel.setWordWrap(True)

        # 진단 정보는 ffmpeg 버전을 워커 스레드에서 읽은 뒤 온다 — 설정 창의 진단 정보 복사와 같은 길이다
        self._diagnostics = DiagnosticsReader(self)
        self.logsButton = QPushButton(self.tr("Open Logs Folder"), self)
        self.copyButton = CopyButton(self, "crashCopy", self._diagnostics.request)
        self.copyButton.setTexts(self.tr("Copy Error Details"), self.tr("Copied"))
        self.reportButton = QPushButton(self.tr("Report a Bug"), self)
        self.closeButton = QPushButton(self.tr("Close"), self)
        self._diagnostics.ready.connect(self._copyReport)
        self.logsButton.clicked.connect(self._openLogsFolder)
        self.reportButton.clicked.connect(self._openReportPage)
        self.closeButton.clicked.connect(self.close)

        # 버튼 차례는 모든 OS에서 같다(소유자 결정) — OS마다 차례를 바꾸는 QDialogButtonBox를 쓰지 않는다
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        for button in (self.logsButton, self.copyButton, self.reportButton, self.closeButton):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        root = QVBoxLayout(self)
        root.addWidget(self.messageLabel)
        root.addWidget(self.recordView, 1)
        root.addWidget(self.guideLabel)
        root.addLayout(buttons)
        self.closeButton.setDefault(True)
        self.closeButton.setFocus(Qt.FocusReason.OtherFocusReason)
        self.resize(*OPENING_SIZE)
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
        """창을 닫는다 — 읽는 중인 진단 정보는 버린다. 닫은 뒤 클립보드가 바뀌지 않게 한다."""
        self._diagnostics.cancel()
        super().done(result)

    def _copyReport(self, diagnostics: str) -> None:
        self.copyButton.put(crash_report_text(diagnostics, self._record))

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


def show_crash_notice(window: QWidget, record: str) -> CrashNotice:
    """메인 창 위에 비정상 종료 알림을 띄우고 바로 돌아온다 — 메인 창이 뜬 뒤에 부른다."""
    notice = CrashNotice(window, record)
    notice.show()
    return notice


def show_engine_crash_notice(window: QWidget, record: str) -> CrashNotice | None:
    """다운로드 엔진이 충돌로 죽었음을 메인 창 위에 바로 알린다 (#885). 메인 스레드에서 부른다.

    엔진 알림이 이미 떠 있으면 그 창을 그대로 둔다 — 읽거나 복사하는 중인 기록이 바뀌지 않게 한다. 새
    기록은 앱 로그에 있다. 메인 창이 닫혔으면 띄우지 않는다.
    """
    shown = window.findChildren(CrashNotice, "engineCrashNotice")
    if not window.isVisible() or any(notice.isVisible() for notice in shown):
        return None
    notice = CrashNotice(window, record, engine=True)
    notice.show()
    return notice
