"""파일명 템플릿 입력 칸 — 토큰을 색으로 보이고 한 덩어리로 다룬다 (#648).

공용 입력 칸 `TextField`를 잇고 두 가지만 더한다. 저장되는 글(`text()`)은 바꾸지 않는다.

- 색: 아는 토큰(`{title}` 등)은 강조색(`accent`) 면, 모르는 토큰(`{titl}` 등)은 오류색(`stateFailed`) 면이다.
  글은 두 면 모두 `onAccent`다. 색은 테마 토큰에서 그릴 때마다 읽는다 — 테마가 바뀌면(스타일 · 팔레트 바뀜)
  다시 칠한다. 칸 테두리 · 초점은 오류가 있어도 평소 모양이다(`setErrorEdge(False)`) — 오류 자리는 모르는
  토큰의 면으로 보인다
- atomic token: 커서는 토큰 안에 서지 않는다 — 화살표 · 클릭 · 실행 취소로 안에 들어가면 가까운 끝(화살표는
  가던 쪽 끝)으로 옮긴다. 선택이 토큰에 걸치면 그 토큰 전체로 넓힌다. 토큰 바로 뒤의 Backspace · 바로 앞의
  Delete는 토큰 전체를 지운다

색은 `QLineEdit`의 범위 서식으로 넣는다 — 입력기 이벤트의 `TextFormat` 속성이다(Qt가 입력기 조합 글을 칠할 때
쓰는 길). 빈 조합 글과 함께 보내므로 글 · 커서 · 선택 · 실행 취소 기록은 바뀌지 않는다. 한글 입력기가 조합
중일 때는 그 조합 글의 서식이 칸 서식을 대신하므로 칠하지 않고, 조합이 끝나면 다시 칠한다.
"""

import re
from collections.abc import Iterable

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QColor, QInputMethodEvent, QKeyEvent, QTextCharFormat
from PySide6.QtWidgets import QWidget

import app.theme as theme
from app.widgets.text_field import TextField

# 템플릿 안의 `{이름}` 하나 — core/utils/paths.py의 토큰 꼴과 같다. 짝이 없는 중괄호는 토큰이 아니다
_TOKEN = re.compile(r"\{([^{}]*)\}")
# 아는 토큰 면 · 글의 테마 토큰
KNOWN_FACE, KNOWN_TEXT = "accent", "onAccent"
# 모르는 토큰 면 · 글의 테마 토큰
UNKNOWN_FACE, UNKNOWN_TEXT = "stateFailed", "onAccent"


def _units(text: str) -> int:
    """글의 UTF-16 단위 수 — Qt의 커서 · 선택 · 서식 자리는 이 단위다(이모지 하나가 2)."""
    return len(text.encode("utf-16-le")) // 2


def token_spans(text: str, known: Iterable[str]) -> list[tuple[int, int, bool]]:
    """글 안 토큰의 (시작, 끝, 아는 토큰인지) — 끝은 닫는 중괄호 바로 뒤다. 자리는 UTF-16 단위다."""
    names = set(known)
    return [
        (_units(text[: m.start()]), _units(text[: m.end()]), m.group(1) in names)
        for m in _TOKEN.finditer(text)
    ]


class TemplateField(TextField):
    """파일명 템플릿 입력 칸 — 토큰 색칠 · atomic token을 더한 `TextField`."""

    def __init__(self, known_tokens: Iterable[str], parent: QWidget | None = None) -> None:
        """
        Args:
            known_tokens: 아는 토큰 이름(중괄호 없이) — 그 밖의 `{이름}`은 모르는 토큰으로 칠한다
        """
        super().__init__(parent=parent)
        self._known = tuple(known_tokens)
        self._composing = False  # 입력기가 조합 글을 들고 있다 — 그동안은 칠하지 않는다
        self._painting = False  # 칠하는 입력기 이벤트를 보내는 중이다
        self._snapping = False  # 커서 · 선택을 토큰 끝으로 옮기는 중이다
        self._lastCursor = 0  # 마지막으로 본 커서 자리 — 화살표가 가던 쪽을 안다
        # 칠하기는 이벤트 루프로 미룬다 — 글을 바꾸는 처리(입력기 이벤트 포함) 도중에 입력기 이벤트를 보내지 않는다
        self._paintTimer = QTimer(self)
        self._paintTimer.setSingleShot(True)
        self._paintTimer.setInterval(0)
        self._paintTimer.timeout.connect(self._paintTokens)
        self.textChanged.connect(self._paintTimer.start)
        self.cursorPositionChanged.connect(self._snapCursor)
        self.selectionChanged.connect(self._snapSelection)
        # 스타일을 다시 입혀 changeEvent가 온다 — 칠하기 타이머를 만든 뒤에 부른다
        self.setErrorEdge(False)

    def tokenSpans(self) -> list[tuple[int, int, bool]]:
        """지금 글 안 토큰의 (시작, 끝, 아는 토큰인지)."""
        return token_spans(self.text(), self._known)

    # ---- 색 ----

    def _paintTokens(self) -> None:
        """토큰마다 면 · 글 색 서식을 넣는다 — 입력기가 조합 중이면 미룬다."""
        if self._composing:
            return
        tokens = theme.current_tokens()
        cursor = self.cursorPosition()
        attributes = []
        for start, end, known in self.tokenSpans():
            face, ink = (KNOWN_FACE, KNOWN_TEXT) if known else (UNKNOWN_FACE, UNKNOWN_TEXT)
            style = QTextCharFormat()
            style.setBackground(QColor(tokens[face]))
            style.setForeground(QColor(tokens[ink]))
            # 서식 자리는 커서에서 센다(입력기 조합 글의 서식 규칙)
            attributes.append(
                QInputMethodEvent.Attribute(
                    QInputMethodEvent.AttributeType.TextFormat, start - cursor, end - start, style
                )
            )
        self._painting = True
        try:
            super().inputMethodEvent(QInputMethodEvent("", attributes))
        finally:
            self._painting = False

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        """입력기 조합 상태를 기억한다 — 조합이 끝나면 다시 칠한다."""
        super().inputMethodEvent(event)
        if self._painting:
            return
        self._composing = bool(event.preeditString())
        if not self._composing:
            self._paintTimer.start()

    def changeEvent(self, event: QEvent) -> None:
        """테마가 바뀌면(스타일 · 팔레트) 새 색으로 다시 칠한다."""
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.PaletteChange):
            self._paintTimer.start()

    # ---- atomic token ----

    def _spanAround(self, position: int) -> tuple[int, int] | None:
        """그 자리가 안쪽에 있는 토큰의 (시작, 끝) — 끝자리(시작 · 끝)는 안쪽이 아니다."""
        for start, end, _known in self.tokenSpans():
            if start < position < end:
                return start, end
        return None

    def _snapCursor(self, old: int, new: int) -> None:
        """선택 없이 커서가 토큰 안에 들어가면 끝으로 옮긴다 — 한 칸 움직임은 가던 쪽, 그 밖은 가까운 쪽."""
        if self._snapping or self.hasSelectedText():
            self._lastCursor = self.cursorPosition()
            return
        span = self._spanAround(new)
        if span is not None:
            start, end = span
            if abs(new - old) == 1:
                target = end if new > old else start
            else:
                target = start if new - start <= end - new else end
            self._snapping = True
            try:
                self.setCursorPosition(target)
            finally:
                self._snapping = False
        self._lastCursor = self.cursorPosition()

    def _snapSelection(self) -> None:
        """선택의 두 끝이 토큰 안에 있으면 그 토큰 전체로 넓힌다 — 커서 쪽 끝은 그대로 커서 쪽이다."""
        if self._snapping or not self.hasSelectedText():
            return
        low = self.selectionStart()
        high = low + _units(self.selectedText())
        cursor_at_low = self.cursorPosition() == low
        for start, end, _known in self.tokenSpans():
            if start < low < end:
                low = start
            if start < high < end:
                high = end
        if (low, high) == (
            self.selectionStart(),
            self.selectionStart() + _units(self.selectedText()),
        ):
            return
        self._snapping = True
        try:
            if cursor_at_low:
                self.setSelection(high, low - high)
            else:
                self.setSelection(low, high - low)
        finally:
            self._snapping = False
        self._lastCursor = self.cursorPosition()

    def _extendSelection(self, step: int) -> None:
        """Shift+화살표로 선택의 커서 쪽 끝을 한 칸 옮긴다 — 토큰 안으로 들어가면 가던 쪽 끝까지 간다.

        선택 넓힘(`_snapSelection`)은 두 끝을 토큰 밖으로 넓히므로, 반대 방향 키로 줄인 선택이 다시 토큰 전체로
        돌아가 해제할 수 없었다. 커서 쪽 끝은 여기서 가던 쪽으로 맞춘다(#648).

        Args:
            step: -1(왼쪽) 또는 1(오른쪽)
        """
        start = self.selectionStart()
        end = start + _units(self.selectedText())
        cursor = self.cursorPosition()
        anchor = end if cursor == start else start
        target = min(max(cursor + step, 0), _units(self.text()))
        span = self._spanAround(target)
        if span is not None:
            target = span[1] if step > 0 else span[0]
        self._snapping = True
        try:
            self.setSelection(anchor, target - anchor)
        finally:
            self._snapping = False
        self._lastCursor = self.cursorPosition()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """토큰 바로 뒤 Backspace · 바로 앞 Delete는 토큰 전체를 지운다 — 실행 취소 한 번으로 돌아온다."""
        key = event.key()
        if (
            event.modifiers() == Qt.KeyboardModifier.ShiftModifier
            and key in (Qt.Key.Key_Left, Qt.Key.Key_Right)
            and self.hasSelectedText()
        ):
            self._extendSelection(-1 if key == Qt.Key.Key_Left else 1)
            event.accept()
            return
        plain = event.modifiers() in (
            Qt.KeyboardModifier.NoModifier,
            Qt.KeyboardModifier.KeypadModifier,
        )
        if (
            plain
            and not self.hasSelectedText()
            and key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete)
        ):
            cursor = self.cursorPosition()
            for start, end, _known in self.tokenSpans():
                if (key == Qt.Key.Key_Backspace and end == cursor) or (
                    key == Qt.Key.Key_Delete and start == cursor
                ):
                    self._snapping = True
                    try:
                        self.setSelection(start, end - start)
                    finally:
                        self._snapping = False
                    self.del_()
                    event.accept()
                    return
        super().keyPressEvent(event)
