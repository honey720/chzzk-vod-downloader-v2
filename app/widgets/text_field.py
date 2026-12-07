"""글을 쓰는 칸의 공용 부품 — 오류 표시를 위젯 속성 하나로 켜고 끈다.

모양은 전역 QSS 한 곳이 정한다: 면 · 테두리 · 초점은 `QLineEdit` 타입 규칙, 오류 테두리는
`QLineEdit[invalid="true"][errorEdge="true"]` 규칙이다. 칸마다 `setStyleSheet`이나 색 값을 넣지 않는다.
특별한 칸(타임코드 · 파일명 템플릿)은 이 클래스를 상속해 기능만 더한다.

오류를 칸 테두리로 보이지 않는 칸은 `setErrorEdge(False)`로 끈다 — 그 칸은 오류가 있어도 테두리 · 초점이
평소 모양 그대로이고, 오류는 그 칸이 따로 보인다.
"""

from PySide6.QtCore import Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QLineEdit, QWidget

import app.theme as theme

# 오류 상태 속성 — 전역 QSS가 이 값으로 오류 테두리를 칠한다
INVALID_PROPERTY = "invalid"
# 오류를 테두리로 보일지 정하는 속성 — 거짓이면 오류여도 테두리 규칙이 걸리지 않는다
ERROR_EDGE_PROPERTY = "errorEdge"


class TextField(QLineEdit):
    """앱의 한 줄 입력 칸. `QLineEdit` 그대로에 오류 상태 속성 둘과 누름 시그널을 더한다."""

    pressed = Signal()  # 칸을 마우스로 눌렀다 — URL 칸 오류 테두리를 끈다(#713)

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        """
        Args:
            text: 처음 넣을 글
        """
        super().__init__(text, parent)
        # 처음부터 값을 심는다 — 속성이 없으면 QSS 선택자가 「거짓」과 「없음」을 다르게 본다
        self.setProperty(INVALID_PROPERTY, False)
        self.setProperty(ERROR_EDGE_PROPERTY, True)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        """누름을 `QLineEdit`대로 처리한 뒤 `pressed`를 알린다."""
        super().mousePressEvent(event)
        self.pressed.emit()

    def isInvalid(self) -> bool:
        """오류 상태인지."""
        return self.property(INVALID_PROPERTY) is True

    def setInvalid(self, invalid: bool) -> None:
        """오류 상태를 켜고 끈다 — 값이 바뀔 때만 스타일을 다시 입힌다.

        속성만 바꾸면 이미 계산된 스타일이 갱신되지 않는다(`theme.repolish`). 이 두 일을 이 한 곳에서 한다.
        """
        if self.isInvalid() is bool(invalid):
            return
        self.setProperty(INVALID_PROPERTY, bool(invalid))
        theme.repolish(self)

    def errorEdge(self) -> bool:
        """오류를 칸 테두리로 보이는지."""
        return self.property(ERROR_EDGE_PROPERTY) is True

    def setErrorEdge(self, shown: bool) -> None:
        """오류를 칸 테두리로 보일지 정한다 — 끄면 오류여도 테두리 · 초점이 평소 모양이다."""
        if self.errorEdge() is bool(shown):
            return
        self.setProperty(ERROR_EDGE_PROPERTY, bool(shown))
        theme.repolish(self)
