"""입력 칸이 있는 앱 대화상자의 공용 규칙 — 빈 곳 누름 · 입력 칸 Enter (#648).

설정 창 · 카드 편집 창 · 구간 창이 같이 쓴다. 창마다 따로 두면 한 창만 고쳐지고 나머지가 옛 규칙으로 남는다.

- 빈 곳 누름: 창 바탕 · 띠 · 글의 빈 곳을 왼쪽으로 누르면 초점을 비운다(`clear_focus_on_blank`). 설정 창에만 있던
  규칙(#673)을 옮겼다
- 입력 칸 Enter: 초점이 버튼이면 그 버튼을, 입력 칸(`QLineEdit`)이면 그 창의 기본 버튼(저장 · 확인)을 누른다
  (`press_for_enter`). 그 밖(선택 칸 등)의 Enter는 아무것도 하지 않는다. 버튼 쪽은 #697 규칙 그대로다 — 초점이
  「구간 편집…」에 있으면 그 버튼을 누르고 기본 버튼을 누르지 않는다. 입력 칸이 Enter를 스스로 받으면(구간 창의
  시각 칸 — 다음 칸으로 감) 창까지 오지 않으므로 그 칸의 규칙이 먼저다. 설정 창은 Qt 기본 버튼 규칙(창 어디서든
  Enter = 저장)을 그대로 쓰므로 이 함수를 부르지 않는다
"""

from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QAbstractButton, QLineEdit, QScrollArea, QWidget


class BlankPressFocus(QObject):
    """대화상자의 빈 곳을 왼쪽으로 누르면 초점을 비우는 이벤트 필터 — 대화상자의 자식이라 창과 함께 사라진다.

    컨트롤이 받지 않고 넘긴 누름(꺼진 버튼 · 체크박스)도 대화상자로 올라오므로, 누른 자리가 컨트롤이면 그대로 둔다.
    초점을 비운 뒤 Tab은 창의 첫 컨트롤에서 시작하고 Enter · Esc는 창이 그대로 받는다.
    """

    def __init__(self, dialog: QWidget, controls: tuple[type[QWidget], ...] = ()) -> None:
        """
        Args:
            controls: 초점을 받지 않아도 누름에 반응하는 위젯 종류(설정 창의 옵션명 등) — 빈 곳으로 치지 않는다
        """
        super().__init__(dialog)
        self._dialog = dialog
        self._controls = controls
        dialog.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self._dialog
            and event.type() == QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and event.button() == Qt.MouseButton.LeftButton
        ):
            focused = self._dialog.focusWidget()
            if focused is not None and self.blank_at(event.position().toPoint()):
                focused.clearFocus()
        return False

    def blank_at(self, spot: QPoint) -> bool:
        """창 좌표 한 점이 빈 곳인지 — 초점을 받는 컨트롤도, `controls` 종류도 아니다.

        머리글 · 옵션명이 아닌 글 · 경로 글은 누름에 아무 일도 하지 않으므로 빈 곳이다. 행을 담는 `QScrollArea`는
        Qt 기본 초점 정책(`StrongFocus`)이라 초점을 받지만 컨트롤이 아니다 — 목록 안의 글 · 빈 곳도 빈 곳이다
        (구간 창 행 목록, #719). 목록을 직접 그리는 `QAbstractScrollArea`(`QTextEdit` 등)는 컨트롤로 친다.
        """
        widget = self._dialog.childAt(spot)
        while widget is not None and widget is not self._dialog:
            if isinstance(widget, self._controls):
                return False
            if (
                not isinstance(widget, QScrollArea)
                and widget.focusPolicy() != Qt.FocusPolicy.NoFocus
            ):
                return False
            widget = widget.parentWidget()
        return True


def clear_focus_on_blank(
    dialog: QWidget, controls: tuple[type[QWidget], ...] = ()
) -> BlankPressFocus:
    """대화상자의 빈 곳 누름이 초점을 비우게 한다 — 만든 필터를 돌려준다(창이 들고 있지 않아도 된다)."""
    return BlankPressFocus(dialog, controls)


def press_for_enter(dialog: QWidget, default: QAbstractButton) -> None:
    """대화상자가 받은 Enter로 누를 버튼을 누른다 — 초점 버튼이면 그 버튼, 입력 칸이면 `default`.

    대화상자의 `keyPressEvent`가 Enter · 숫자 키패드 Enter에 부르고 이벤트를 받는다(QDialog 기본 버튼 규칙 대신).
    꺼진 버튼은 누르지 않는다.
    """
    focused = dialog.focusWidget()
    if isinstance(focused, QAbstractButton):
        target = focused
    elif isinstance(focused, QLineEdit):
        target = default
    else:
        return
    if target.isEnabled():
        target.click()
