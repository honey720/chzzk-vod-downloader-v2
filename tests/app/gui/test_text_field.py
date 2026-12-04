"""공용 입력 칸 `TextField` — 오류 속성 · 오류 테두리 속성 · 앱의 입력 칸 자리.

실제 전역 QSS · 앱 스타일 · 다크 테마로 잰다. 테두리 색은 칸 왼쪽 끝 가운데 픽셀로 본다.
"""

from collections.abc import Iterator

import pytest
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

import app.theme as theme
import CVDv2 as main_module
from app.widgets.text_field import TextField
from app.widgets.timecode_edit import TimecodeEdit
from tests.app.gui.card_helpers import hold_style


@pytest.fixture(autouse=True)
def _production_style(qapp: QApplication) -> Iterator[None]:
    """실제 전역 QSS · 다크 테마로 잰다. 끝에 빈 QSS로 되돌린다."""
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield
    qapp.setStyleSheet("")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


def _field(qtbot: QtBot) -> TextField:
    field = TextField("abc")
    qtbot.addWidget(field)
    field.resize(160, field.sizeHint().height())
    field.show()
    qtbot.waitExposed(field)
    return field


def _edge(field: TextField) -> QColor:
    image = field.grab().toImage()
    return image.pixelColor(0, image.height() // 2)


def _failed() -> QColor:
    return QColor(theme.current_tokens()["stateFailed"])


def test_new_field_starts_valid_with_the_error_edge_on(qtbot: QtBot) -> None:
    """새 칸이면 오류가 꺼지고 오류 테두리가 켜진 속성이 심겨 있어야 한다.

    TextField() -> property("invalid") is False, property("errorEdge") is True
    """
    field = _field(qtbot)
    assert field.property("invalid") is False
    assert field.property("errorEdge") is True
    assert not field.isInvalid() and field.errorEdge()


def test_invalid_field_has_the_failed_edge(qtbot: QtBot) -> None:
    """setInvalid(True)면 테두리가 stateFailed이고 setInvalid(False)면 아니어야 한다.

    setInvalid(True) -> 왼쪽 끝 = stateFailed / setInvalid(False) -> 왼쪽 끝 ≠ stateFailed
    """
    field = _field(qtbot)
    assert _edge(field) != _failed(), "전제 — 평소 테두리는 빨강이 아니다"
    field.setInvalid(True)
    assert field.property("invalid") is True
    assert _edge(field) == _failed()
    field.setInvalid(False)
    assert _edge(field) != _failed()


def test_error_edge_off_keeps_the_normal_edge(qtbot: QtBot) -> None:
    """setErrorEdge(False)인 칸은 오류여도 테두리가 평소 테두리와 같아야 한다.

    평소 테두리 색 기록 → setErrorEdge(False) · setInvalid(True) -> 왼쪽 끝 = 평소 색
    """
    field = _field(qtbot)
    normal = _edge(field)
    field.setErrorEdge(False)
    field.setInvalid(True)
    assert field.isInvalid()
    assert _edge(field) == normal


def test_timecode_field_is_a_text_field() -> None:
    """TimecodeEdit이면 TextField를 이어야 한다.

    TimecodeEdit -> issubclass(TimecodeEdit, TextField)
    """
    assert issubclass(TimecodeEdit, TextField)
