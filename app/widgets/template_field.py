"""파일명 템플릿 입력 칸 — 토큰을 색으로 보이고 한 덩어리로 다룬다 (#648).

공용 입력 칸 `TextField`를 잇고 세 가지를 더한다. 저장되는 글(`text()`)은 바꾸지 않는다.

- 색: 아는 토큰(`{title}` 등)은 강조색을, 모르는 토큰(`{titl}` 등)은 오류색을 연하게 얹은 면이다
  (`templateKnownFace` · `templateUnknownFace`). 글은 보통 글색이라 고른 글은 선택 글색이 된다. 색은 테마
  토큰에서 그릴 때마다 읽는다 — 테마가 바뀌면(스타일 · 팔레트 바뀜) 다시 칠한다. 칸이 오류 상태면 테두리는
  공용 칸과 같은 오류색이다(초점이 있어도 — 오너 실기). 오류 자리는 모르는 토큰의 면으로도 보인다
- atomic token: 커서는 토큰 안에 서지 않는다 — 화살표 · 클릭 · 실행 취소로 안에 들어가면 가까운 끝(화살표는
  가던 쪽 끝)으로 옮긴다. 선택이 토큰에 걸치면 그 토큰 전체로 넓힌다. 토큰 바로 뒤의 Backspace · 바로 앞의
  Delete는 토큰 전체를 지운다
- 실행 취소: 한 번이 바로 앞 행동 하나다. 토큰 통째 지우기 · 칩으로 넣기는 앞뒤 입력과 묶이지 않는 한 단계다.
  이어 친 글자는 Qt 기본대로 커서를 옮기기 전까지 한 단계다. 다시 실행은 Ctrl+Shift+Z · Ctrl+Y(macOS는 Cmd)다

색은 `QLineEdit`의 범위 서식으로 넣는다 — 입력기 이벤트의 `TextFormat` 속성이다(Qt가 입력기 조합 글을 칠할 때
쓰는 길). 글을 넣지 않는 이벤트라 글 · 커서 · 선택 · 실행 취소 기록은 바뀌지 않는다. 고른 영역은 Qt가 서식 면
위에 선택 면으로 덧그린다. 입력기 이벤트는 칸의 서식을 통째로 바꾸므로, 한글 입력기가 조합 중이면 그 조합 글과
입력기 서식을 그대로 다시 보내며 토큰 서식을 더한다 — 조합 글 자리만 칠하지 않고 다른 토큰은 그대로 보인다.
"""

import re
from collections.abc import Iterable

from PySide6.QtCore import QEvent, Qt, QTextBoundaryFinder, QTimer
from PySide6.QtGui import QColor, QFocusEvent, QInputMethodEvent, QKeyEvent, QTextCharFormat
from PySide6.QtWidgets import QWidget

import app.theme as theme
from app.widgets.text_field import TextField

# 템플릿 안의 `{이름}` 하나 — core/utils/paths.py의 토큰 꼴과 같다. 짝이 없는 중괄호는 토큰이 아니다
_TOKEN = re.compile(r"\{([^{}]*)\}")
KNOWN_FACE = "templateKnownFace"  # 아는 토큰 면의 테마 토큰 — 글색은 칸의 보통 글색 그대로다
UNKNOWN_FACE = "templateUnknownFace"  # 모르는 토큰 면의 테마 토큰
# 다시 보내는 입력기 서식 — 조합 글의 모양(TextFormat) · 조합 안 커서(Cursor)만. 선택 등은 글을 바꾼다
_KEPT_IME = (QInputMethodEvent.AttributeType.TextFormat, QInputMethodEvent.AttributeType.Cursor)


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
        self._preedit = ""  # 입력기가 들고 있는 조합 글 — 칠할 때 그대로 다시 보낸다
        self._preeditAttributes: list[QInputMethodEvent.Attribute] = []  # 그 조합 글의 입력기 서식
        self._painting = False  # 칠하는 입력기 이벤트를 보내는 중이다
        self._typing = False  # 입력기 이벤트를 넣는 중이다 — 그동안 바뀐 글은 입력기가 바꾼 것이다
        self._snapping = False  # 커서 · 선택을 토큰 끝으로 옮기는 중이다
        self._lastCursor = 0  # 마지막으로 본 커서 자리 — 화살표가 가던 쪽을 안다
        # 칠하기는 이벤트 루프로 미룬다 — 글을 바꾸는 처리(입력기 이벤트 포함) 도중에 입력기 이벤트를 보내지 않는다
        self._paintTimer = QTimer(self)
        self._paintTimer.setSingleShot(True)
        self._paintTimer.setInterval(0)
        self._paintTimer.timeout.connect(self._paintTokens)
        self.textChanged.connect(self._onTextChanged)
        self.cursorPositionChanged.connect(self._snapCursor)
        self.selectionChanged.connect(self._snapSelection)

    def tokenSpans(self) -> list[tuple[int, int, bool]]:
        """지금 글 안 토큰의 (시작, 끝, 아는 토큰인지)."""
        return token_spans(self.text(), self._known)

    # ---- 색 ----

    def _paintTokens(self) -> None:
        """토큰마다 면 서식을 넣는다 — 입력기 조합 글이 있으면 그 글 · 서식을 그대로 두고 더한다."""
        tokens = theme.current_tokens()
        cursor = self.cursorPosition()
        composing = _units(self._preedit)
        attributes = list(self._preeditAttributes)
        for start, end, known in self.tokenSpans():
            style = QTextCharFormat()
            style.setBackground(QColor(tokens[KNOWN_FACE if known else UNKNOWN_FACE]))
            # 서식 자리는 커서에서 센다(입력기 조합 글의 서식 규칙). 조합 글은 커서 자리에 끼므로 커서 뒤
            # 토큰은 조합 글 길이만큼 밀린다 — 토큰은 커서를 품지 않는다(atomic token)
            shift = composing if start >= cursor else 0
            attributes.append(
                QInputMethodEvent.Attribute(
                    QInputMethodEvent.AttributeType.TextFormat,
                    start - cursor + shift,
                    end - start,
                    style,
                )
            )
        self._painting = True
        try:
            super().inputMethodEvent(QInputMethodEvent(self._preedit, attributes))
        finally:
            self._painting = False

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        """입력기 이벤트를 넣고 곧바로 토큰을 다시 칠한다 — 입력기 이벤트가 칸 서식을 통째로 바꾸기 때문이다.

        조합 글 · 입력기 서식을 기억해 칠할 때 그대로 다시 보낸다. 같은 조합 글을 다시 보내는 것은 글을 넣는
        입력이 아니라서 글 · 실행 취소 기록이 바뀌지 않는다.
        """
        if self._painting:
            super().inputMethodEvent(event)
            return
        self._typing = True
        try:
            super().inputMethodEvent(event)
        finally:
            self._typing = False
        self._preedit = event.preeditString()
        self._preeditAttributes = [
            QInputMethodEvent.Attribute(item.type, item.start, item.length, item.value)
            for item in event.attributes()
            if item.type in _KEPT_IME
        ]
        self._paintTokens()

    def focusOutEvent(self, event: QFocusEvent) -> None:
        """초점을 잃으면 기억한 조합 글을 잊는다 — 입력기가 조합을 끝낸 뒤 옛 조합 글을 다시 보내지 않게."""
        super().focusOutEvent(event)
        if self._preedit:
            self._forgetPreedit()
            self._paintTimer.start()

    def _onTextChanged(self) -> None:
        """글이 바뀌면 다시 칠한다 — 입력기 밖에서 바뀌었으면(setText · 실행 취소 등) 기억한 조합 글을 잊는다.

        초점 나감이 오지 않는 채(창이 활성이 아님) 글이 바뀌어도 옛 조합 글을 다시 보내지 않는다.
        """
        if not self._typing and not self._painting:
            self._forgetPreedit()
        self._paintTimer.start()

    def _forgetPreedit(self) -> None:
        self._preedit, self._preeditAttributes = "", []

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
        돌아가 해제할 수 없었다. 커서 쪽 끝은 여기서 가던 쪽으로 맞춘다(#648). 한 칸은 글자 하나(grapheme)다 —
        UTF-16 한 단위씩 옮기면 이모지 같은 보조 평면 문자의 절반만 선택된다(#719).

        Args:
            step: -1(왼쪽) 또는 1(오른쪽)
        """
        start = self.selectionStart()
        end = start + _units(self.selectedText())
        cursor = self.cursorPosition()
        anchor = end if cursor == start else start
        target = self._nextBoundary(cursor, step)
        span = self._spanAround(target)
        if span is not None:
            target = span[1] if step > 0 else span[0]
        self._snapping = True
        try:
            self.setSelection(anchor, target - anchor)
        finally:
            self._snapping = False
        self._lastCursor = self.cursorPosition()

    def _nextBoundary(self, position: int, step: int) -> int:
        """그 자리에서 step 쪽으로 한 글자(grapheme) 옮긴 자리 — 끝이면 그 자리 그대로다."""
        finder = QTextBoundaryFinder(QTextBoundaryFinder.BoundaryType.Grapheme, self.text())
        finder.setPosition(position)
        found = finder.toNextBoundary() if step > 0 else finder.toPreviousBoundary()
        return position if found < 0 else found

    # ---- 실행 취소 ----

    def _separateUndo(self) -> None:
        """실행 취소 기록에 구분을 넣는다 — 앞의 입력과 다음 입력이 한 단계로 묶이지 않는다.

        `QLineEdit`은 커서를 옮기기 전까지 이어진 넣기 · 지우기를 한 단계로 묶고 구분을 넣는 공개 함수가 없다.
        커서가 실제로 움직이면 구분이 들어가므로 커서를 옆으로 옮겼다 되돌린다. 그동안 시그널은 막는다 — 커서
        자리는 결국 그대로이고, 토큰 끝 맞추기(`_snapCursor`)가 끼지 않는다. 선택은 그대로 둔다.
        """
        cursor = self.cursorPosition()
        aside = cursor - 1 if cursor > 0 else _units(self.text())
        if aside == cursor:
            return  # 빈 칸 — 앞에 묶일 입력이 없다
        anchor = None  # 선택이 있으면 커서 반대쪽 끝
        if self.hasSelectedText():
            start = self.selectionStart()
            end = start + _units(self.selectedText())
            anchor = end if cursor == start else start
        blocked = self.blockSignals(True)
        try:
            self.setCursorPosition(aside)
            if anchor is None:
                self.setCursorPosition(cursor)
            else:
                self.setSelection(anchor, cursor - anchor)
        finally:
            self.blockSignals(blocked)

    def insert(self, text: str) -> None:
        """커서 자리에 글을 넣는다 — 칩으로 넣기는 실행 취소 한 단계다(앞뒤 입력과 묶이지 않는다)."""
        self._separateUndo()
        super().insert(text)
        self._separateUndo()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """토큰 바로 뒤 Backspace · 바로 앞 Delete는 토큰 전체를 지운다 — 실행 취소 한 번으로 돌아온다.

        Ctrl+Y(macOS는 Cmd+Y)는 다시 실행이다 — Qt 기본 다시 실행 키는 OS마다 달라 macOS에는 없다.
        """
        key = event.key()
        if event.modifiers() == Qt.KeyboardModifier.ControlModifier and key == Qt.Key.Key_Y:
            self.redo()
            event.accept()
            return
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
                    self._separateUndo()
                    self._snapping = True
                    try:
                        self.setSelection(start, end - start)
                    finally:
                        self._snapping = False
                    self.del_()
                    self._separateUndo()
                    event.accept()
                    return
        super().keyPressEvent(event)
