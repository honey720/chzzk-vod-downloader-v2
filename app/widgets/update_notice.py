"""새 버전 표시 — 메뉴바의 알림과 설정 창 고급 탭의 「최신 버전」 칸 (#919).

둘 다 `UpdateCheck`(app/viewmodels/update_check.py)의 상태를 보이기만 한다. 누르면 릴리즈 페이지를 브라우저로 연다.
"""

from PySide6.QtCore import QCoreApplication, QRect, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QResizeEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

import app.theme as theme
from app.system.release_check import CheckFailure, Release
from app.viewmodels.update_check import CheckState, UpdateCheck
from app.widgets.icons import IconButton

NOTICE_GAP = 0  # 메뉴바 알림 버튼 ↔ 닫기 버튼(px) — 한 덩어리로 읽히게 붙인다
NOTICE_EDGE = 1  # 알림을 두르는 테두리 굵기(px) — style.qss의 updateNotice 테두리와 같다
RESULT_GAP = 4  # 결과 글 ↔ 버튼 줄 · 버튼 사이(px) — 설정 창의 다른 두 줄 칸과 같은 간격(#919)
_NO_LIMIT = 1 << 20  # 글 높이를 잴 때 주는 상자 높이(px) — 줄 수를 막지 않는 값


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

    새 버전이 있고 이번 실행에서 알림을 닫지 않았을 때만 보인다. 초점을 가져가지 않는다. 메뉴바가 좁으면 버전만 보인다.
    버튼 둘을 테두리 하나가 감싸 버튼 하나처럼 보인다(오너 결정). 전체 높이는 바 컨트롤 높이이고, 버튼은 테두리
    안쪽에 놓여 호버 면이 테두리를 덮지 않는다.
    """

    closing = Signal()  # 닫기 버튼을 눌렀다 — 숨기 전에 낸다(숨으면 초점이 옆 버튼으로 넘어간다)

    def __init__(self, parent: QWidget, updates: UpdateCheck) -> None:
        super().__init__(parent)
        self.setObjectName("updateNotice")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)  # QSS 테두리를 그린다
        self._updates = updates
        self.openButton = _TwoTextButton(self)
        self.openButton.setObjectName("updateNoticeOpen")
        self.closeButton = IconButton(self)
        self.closeButton.setObjectName("updateNoticeClose")
        self.closeButton.setIconName("delete")
        self.closeButton.setGlyphMetric("menuIcon")
        self.closeButton.setIdleToken("text")
        height = theme.METRICS["barControl"]
        inner = height - 2 * NOTICE_EDGE
        self.setFixedHeight(height)
        self.openButton.setFixedHeight(inner)
        self.closeButton.setFixedSize(inner, inner)
        row = QHBoxLayout(self)
        row.setContentsMargins(NOTICE_EDGE, NOTICE_EDGE, NOTICE_EDGE, NOTICE_EDGE)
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
        # 「닫기」만 적으면 앱을 끄는 버튼으로 읽힌다(오너 실기, #919)
        text = self.tr("Dismiss new version notice")
        self.closeButton.setToolTip(text)
        self.closeButton.setAccessibleName(text)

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


class _ResultLabel(QLabel):
    """자르지 않고 줄 바꿈하는 결과 글 — 높이는 보일 수 있는 글 가운데 가장 높은 것을 따른다 (#919).

    결과가 바뀌어도 줄 높이와 창 최소폭이 바뀌지 않게, 크기를 지금 글이 아니라 글 후보 전부로 잰다.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._candidates: tuple[str, ...] = ()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.setWordWrap(True)

    def setTexts(self, shown: str, candidates: tuple[str, ...]) -> None:
        """보일 글과 이 자리에 올 수 있는 글 전부를 넣는다."""
        self._candidates = (shown, *candidates)
        self.setText(shown)
        self.updateGeometry()

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        """그 폭에서 가장 높은 후보의 높이 — 컨트롤 높이보다 낮지 않다(옵션명과 가운데가 맞는다)."""
        self.ensurePolished()
        box = QRect(0, 0, width, _NO_LIMIT)
        metrics = self.fontMetrics()
        heights = [
            metrics.boundingRect(box, Qt.TextFlag.TextWordWrap.value, text).height()
            for text in self._candidates
        ]
        return max(theme.METRICS["barControl"], *heights)

    def _widest(self, texts: list[str]) -> int:
        self.ensurePolished()
        metrics = self.fontMetrics()
        return max((metrics.size(0, text).width() for text in texts), default=0)

    def sizeHint(self) -> QSize:
        return QSize(self._widest(list(self._candidates)), theme.METRICS["barControl"])

    def minimumSizeHint(self) -> QSize:
        """가장 긴 낱말이 들어가는 폭 — 이보다 좁으면 줄을 바꿔도 잘린다."""
        words = [word for text in self._candidates for word in text.split()]
        return QSize(self._widest(words), theme.METRICS["barControl"])


class LatestVersionBox(QWidget):
    """설정 창 「최신 버전」 칸 — 윗줄은 확인 결과 글, 아랫줄은 릴리즈 페이지 열기 · 「지금 확인」 (#919).

    열기 버튼은 최신 릴리즈를 읽기 전에는 꺼져 있다. 숨기지 않는 것은 확인이 끝날 때 창 최소폭이 바뀌지 않게 하기
    위해서다.
    """

    def __init__(self, parent: QWidget, updates: UpdateCheck) -> None:
        super().__init__(parent)
        self.setObjectName("latestVersionBox")
        self._updates = updates
        self.result = _ResultLabel(self)
        self.result.setObjectName("latestVersionText")
        self.openButton = QPushButton(self)
        self.openButton.setObjectName("latestVersionOpen")
        self.checkButton = QPushButton(self)
        self.checkButton.setObjectName("latestVersionCheck")
        lines = QVBoxLayout(self)
        lines.setContentsMargins(0, 0, 0, 0)
        lines.setSpacing(RESULT_GAP)
        lines.addWidget(self.result)
        buttons = QHBoxLayout()
        buttons.setSpacing(RESULT_GAP)
        buttons.addStretch(1)
        buttons.addWidget(self.openButton)
        buttons.addWidget(self.checkButton)
        lines.addLayout(buttons)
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
        self.result.setTexts(self._resultText(), self._otherTexts())
        self.openButton.setEnabled(self._updates.release is not None)
        self.checkButton.setEnabled(self._updates.state is not CheckState.CHECKING)

    def _failureTexts(self) -> dict[CheckFailure, str]:
        """확인이 실패한 까닭마다의 글."""
        return {
            CheckFailure.OFFLINE: self.tr("Could not connect"),
            CheckFailure.TIMEOUT: self.tr("The server did not respond in time"),
            CheckFailure.RATE_LIMIT: self.tr("Too many requests. Try again later"),
            CheckFailure.BAD_ANSWER: self.tr("Could not read the response"),
        }

    def _otherTexts(self) -> tuple[str, ...]:
        """결과와 무관하게 이 자리에 올 수 있는 글 — 버전이 든 글은 실패 글보다 짧아 넣지 않는다."""
        return (*self._failureTexts().values(), self.tr("Checking…"), self.tr("Not checked yet"))

    def _resultText(self) -> str:
        """지금 상태를 알리는 글."""
        updates = self._updates
        if updates.state is CheckState.CHECKING:
            return self.tr("Checking…")
        if updates.state is CheckState.FAILED:
            return self._failureTexts()[updates.failure]
        if updates.release is None:
            return self.tr("Not checked yet")
        if updates.hasNewer():
            return self.tr("{0} · New version").format(updates.release.version)
        return self.tr("{0} · No new version").format(updates.release.version)

    def _open(self) -> None:
        if self._updates.release is not None:
            open_release_page(self.window(), self._updates.release)
