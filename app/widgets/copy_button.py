"""글을 클립보드에 넣는 버튼 — 설정 창(버전 · 진단 정보)과 비정상 종료 알림이 쓴다 (#649 · #882)."""

from collections.abc import Callable

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QPushButton, QStyle, QStyleOptionButton, QWidget

COPIED_MS = 1500  # 복사 버튼이 「복사됨」을 보이는 시간(ms)


class CopyButton(QPushButton):
    """누르면 글을 클립보드에 넣고 잠시 「복사됨」을 보이는 버튼 (#649).

    폭은 두 글 가운데 넓은 쪽이라 글이 바뀌어도 옆 글이 움직이지 않는다. 누르면 `request`를 부르고, 글이 준비되면
    부르는 쪽이 `put`에 넘긴다 — 진단 정보는 나중에 온다.
    """

    def __init__(self, parent: QWidget, object_name: str, request: Callable[[], None]) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        self._idle = ""
        self._done = ""
        self._back = QTimer(self)
        self._back.setSingleShot(True)
        self._back.setInterval(COPIED_MS)
        self._back.timeout.connect(self._showIdle)
        self.clicked.connect(lambda: request())

    def setTexts(self, idle: str, done: str) -> None:
        """평소 글과 복사한 뒤의 글을 넣는다."""
        self._idle, self._done = idle, done
        self._showIdle()

    def put(self, text: str) -> None:
        """글을 클립보드에 넣고 「복사됨」을 보인다."""
        QGuiApplication.clipboard().setText(text)
        self.setText(self._done)
        self._back.start()

    def _showIdle(self) -> None:
        self.setText(self._idle)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        option = QStyleOptionButton()
        self.initStyleOption(option)
        for text in (self._idle, self._done):
            option.text = text
            contents = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic.value, text)
            hint = hint.expandedTo(
                self.style().sizeFromContents(
                    QStyle.ContentsType.CT_PushButton, option, contents, self
                )
            )
        return hint

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()
