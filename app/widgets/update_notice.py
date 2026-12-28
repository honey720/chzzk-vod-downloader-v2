"""새 버전 표시 — 메뉴바의 알림과 설정 창 고급 탭의 「최신 버전」 칸 (#919).

둘 다 `UpdateCheck`(app/viewmodels/update_check.py)의 상태를 보이기만 한다. 누르면 릴리즈 페이지를 브라우저로 연다.
"""

from PySide6.QtCore import QCoreApplication, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QResizeEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QWidget,
)

from app.system.release_check import CheckFailure, Release
from app.viewmodels.update_check import CheckState, UpdateCheck
from app.widgets.eliding_label import ElidingLabel
from app.widgets.icons import IconButton

NOTICE_GAP = 0  # 메뉴바 알림 버튼 ↔ 닫기 버튼(px) — 한 덩어리로 읽히게 붙인다


def open_release_page(parent: QWidget, release: Release) -> None:
    """릴리즈 페이지를 브라우저로 연다 — 열지 못하면 주소를 적어 알린다."""
    if not QDesktopServices.openUrl(QUrl(release.page)):
        QMessageBox.warning(
            parent,
            QCoreApplication.translate("UpdateNotice", "Warning"),
            QCoreApplication.translate("UpdateNotice", "Could not open '{0}'.").format(
                release.page
            ),
        )


class _TwoTextButton(QPushButton):
    """폭이 모자라면 짧은 글을 보이는 버튼.

    크기 힌트는 긴 글, 최소 크기 힌트는 짧은 글로 잰다. 둘 다 지금 보이는 글과 무관해 글이 바뀌어도 폭이 다시
    바뀌지 않는다.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._full = ""
        self._short = ""
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

    def setTexts(self, full: str, short: str) -> None:
        """긴 글과 짧은 글을 넣는다."""
        self._full, self._short = full, short
        self.updateGeometry()
        self._fitText()

    def _fitText(self) -> None:
        self.setText(self._full if self.width() >= self.sizeHint().width() else self._short)

    def _hintFor(self, text: str) -> QSize:
        """그 글을 보일 때 바라는 크기."""
        self.ensurePolished()
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = text
        contents = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic.value, text)
        return self.style().sizeFromContents(
            QStyle.ContentsType.CT_PushButton, option, contents, self
        )

    def sizeHint(self) -> QSize:
        return self._hintFor(self._full)

    def minimumSizeHint(self) -> QSize:
        return self._hintFor(self._short)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fitText()


class UpdateNotice(QWidget):
    """메뉴바의 새 버전 알림 — 「새 버전 2.13.0」 버튼과 닫기 버튼 (#919).

    새 버전이 있고 그 버전의 알림을 닫지 않았을 때만 보인다. 초점을 가져가지 않는다. 메뉴바가 좁으면 버전만 보인다.
    """

    closing = Signal()  # 닫기 버튼을 눌렀다 — 숨기 전에 낸다(숨으면 초점이 옆 버튼으로 넘어간다)

    def __init__(self, parent: QWidget, updates: UpdateCheck) -> None:
        super().__init__(parent)
        self.setObjectName("updateNotice")
        self._updates = updates
        self.openButton = _TwoTextButton(self)
        self.openButton.setObjectName("updateNoticeOpen")
        self.closeButton = IconButton(self)
        self.closeButton.setObjectName("updateNoticeClose")
        self.closeButton.setIconName("delete")
        self.closeButton.setGlyphMetric("narrowIcon")
        self.closeButton.setIdleToken("text")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(NOTICE_GAP)
        row.addWidget(self.openButton)
        row.addWidget(self.closeButton)
        self.openButton.clicked.connect(self._open)
        self.closeButton.clicked.connect(self._close)
        self.retranslateUi()
        updates.changed.connect(self._refresh)
        self._refresh()

    def retranslateUi(self) -> None:
        """바뀌지 않는 글 — 툴팁 · 접근성 이름."""
        self.openButton.setToolTip(self.tr("Open the release page"))
        self.closeButton.setToolTip(self.tr("Dismiss this version"))
        self.closeButton.setAccessibleName(self.tr("Dismiss this version"))

    def _refresh(self) -> None:
        """알릴 릴리즈가 있으면 글을 넣고 보인다. 없으면 숨고 글을 비운다."""
        release = self._updates.notice()
        if release is None:
            self.hide()
            self.openButton.setTexts("", "")
            return
        text = self.tr("New version {0}").format(release.version)
        self.openButton.setTexts(text, release.version)
        self.openButton.setAccessibleName(text)
        self.show()

    def _open(self) -> None:
        release = self._updates.notice()
        if release is not None:
            open_release_page(self.window(), release)

    def _close(self) -> None:
        self.closing.emit()
        self._updates.dismiss()


class LatestVersionBox(QWidget):
    """설정 창 「최신 버전」 칸 — 확인 결과 글 · 릴리즈 페이지 열기 · 「지금 확인」 (#919).

    열기 버튼은 최신 릴리즈를 읽기 전에는 꺼져 있다. 숨기지 않는 것은 확인이 끝날 때 창 최소폭이 바뀌지 않게 하기
    위해서다.
    """

    def __init__(self, parent: QWidget, updates: UpdateCheck) -> None:
        super().__init__(parent)
        self.setObjectName("latestVersionBox")
        self._updates = updates
        self.result = ElidingLabel(self, tip_when_elided=True)
        self.result.setObjectName("latestVersionText")
        self.result.setTextFormat(Qt.TextFormat.PlainText)
        self.result.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.openButton = QPushButton(self)
        self.openButton.setObjectName("latestVersionOpen")
        self.checkButton = QPushButton(self)
        self.checkButton.setObjectName("latestVersionCheck")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.result, 1)
        row.addWidget(self.openButton)
        row.addWidget(self.checkButton)
        self.openButton.clicked.connect(self._open)
        self.checkButton.clicked.connect(updates.checkNow)
        updates.changed.connect(self._refresh)
        self.retranslateUi()

    def retranslateUi(self) -> None:
        """표시 문자열 — 버튼 글과 지금 상태의 결과 글."""
        self.openButton.setText(self.tr("Open"))
        self.openButton.setAccessibleDescription(self.tr("Open the release page"))
        self.checkButton.setText(self.tr("Check now"))
        self._refresh()

    def _refresh(self) -> None:
        self.result.setText(self._resultText())
        self.openButton.setEnabled(self._updates.release is not None)
        self.checkButton.setEnabled(self._updates.state is not CheckState.CHECKING)

    def _resultText(self) -> str:
        """지금 상태를 알리는 글."""
        updates = self._updates
        if updates.state is CheckState.CHECKING:
            return self.tr("Checking…")
        if updates.state is CheckState.FAILED:
            return {
                CheckFailure.OFFLINE: self.tr("Could not connect"),
                CheckFailure.TIMEOUT: self.tr("The server did not respond in time"),
                CheckFailure.RATE_LIMIT: self.tr("Too many requests. Try again later"),
                CheckFailure.BAD_ANSWER: self.tr("Could not read the response"),
            }[updates.failure]
        if updates.release is None:
            return self.tr("Not checked yet")
        if updates.hasNewer():
            return self.tr("{0} · New version").format(updates.release.version)
        return self.tr("{0} · No new version").format(updates.release.version)

    def _open(self) -> None:
        if self._updates.release is not None:
            open_release_page(self.window(), self._updates.release)
