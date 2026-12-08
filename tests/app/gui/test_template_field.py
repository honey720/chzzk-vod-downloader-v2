"""파일명 템플릿 입력 칸 `TemplateField` — 토큰 색 · 테마 바꿈 · atomic token · 붙여넣기 · 입력기 조합 · 실행 취소.

실제 전역 QSS · 앱 스타일로 잰다. 토큰 색은 그 토큰 글자 범위의 가운데 세로 한 줄 픽셀에 그 면 색이 있는지로
본다(글자 획은 면 색과 다르다). 위아래 테두리 줄은 보지 않는다. 키는 칸에 직접 보내는 합성 이벤트다.
면 색의 기대값은 테스트가 테마의 강조색 · 오류색 · 칸 면에서 직접 섞어 만든다(`_face`).
"""

from collections.abc import Iterator

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QInputMethodEvent, QTextCharFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
from pytestqt.qtbot import QtBot

import app.theme as theme
import CVDv2 as main_module
from app.widgets.template_field import TemplateField
from tests.app.gui.card_helpers import hold_style
from tests.app.gui.active_wait import activate_and_wait

KNOWN = (
    "title",
    "resolution",
    "live_date",
    "added_date",
    "video_id",
    "channel",
)  # 아는 토큰 이름
WAIT_MS = 2000  # 미룬 칠하기를 기다리는 한도(ms)
EDGE = 2  # 픽셀을 보지 않는 위아래 줄 수 — 테두리 1px + 여유 1px


def _apply(qapp: QApplication, scheme: str) -> None:
    theme.set_color_scheme(scheme)
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))


@pytest.fixture(autouse=True)
def _production_style(qapp: QApplication) -> Iterator[None]:
    """실제 전역 QSS · 다크 테마로 잰다. 끝에 빈 QSS · 다크로 되돌린다."""
    _apply(qapp, "dark")
    yield
    theme.set_color_scheme("dark")
    qapp.setStyleSheet("")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


def _field(qtbot: QtBot, text: str = "") -> TemplateField:
    field = TemplateField(KNOWN)
    qtbot.addWidget(field)
    field.resize(400, field.sizeHint().height())
    field.show()
    qtbot.waitExposed(field)
    field.setText(text)
    return field


def _edge_x(field: TemplateField, position: int) -> int:
    """글자 자리 하나의 x — 커서를 잠깐 옮겨 잰다(선택 · 조합 글이 없을 때만 부른다)."""
    keep = field.cursorPosition()
    field.setCursorPosition(position)
    x = field.cursorRect().center().x()
    field.setCursorPosition(keep)
    return x


def _x_has(field: TemplateField, x: int, color: str) -> bool:
    """칸 그림의 x(위젯 좌표) 세로 줄에 그 색 픽셀이 있는지 — 위아래 테두리(초점이면 accent)는 뺀다.

    그림은 기기 픽셀이라 위젯 좌표 · 테두리 폭을 배율만큼 늘려 읽는다(Retina 배율 2).
    """
    image = field.grab().toImage()
    ratio = image.devicePixelRatio()
    edge = round(EDGE * ratio)
    target = QColor(color)
    column = int(x * ratio)
    return any(image.pixelColor(column, y) == target for y in range(edge, image.height() - edge))


def _column_has(field: TemplateField, start: int, end: int, color: str) -> bool:
    """글자 start ~ end 범위의 가운데 x 세로 줄에 그 색 픽셀이 있는지."""
    return _x_has(field, (_edge_x(field, start) + _edge_x(field, end)) // 2, color)


def _token(name: str) -> str:
    return theme.current_tokens()[name]


def _face(name: str) -> str:
    """강조색 · 오류색을 칸 면 위에 불투명도 0.2로 얹은 색 — 테마 함수를 부르지 않고 테스트가 섞는다."""
    color, ground = _token(name), _token("fieldBg")
    mixed = (
        round(int(ground[i : i + 2], 16) * 0.8 + int(color[i : i + 2], 16) * 0.2) for i in (1, 3, 5)
    )
    return "#" + "".join(f"{value:02x}" for value in mixed)


def _face_pixels(field: TemplateField, color: str) -> int:
    """칸 그림 안에서 그 색 픽셀 수 — 위아래 테두리 줄은 뺀다(기기 픽셀, 배율만큼 늘림)."""
    image = field.grab().toImage()
    edge = round(EDGE * image.devicePixelRatio())
    target = QColor(color)
    return sum(
        image.pixelColor(x, y) == target
        for x in range(image.width())
        for y in range(edge, image.height() - edge)
    )


def _compose(field: TemplateField, preedit: str, commit: str = "") -> None:
    """입력기 조합 이벤트 하나를 보낸다 — 조합 글 밑줄 서식과 조합 끝 커서를 함께 단다(입력기가 보내는 꼴)."""
    underline = QTextCharFormat()
    underline.setFontUnderline(True)
    length = len(preedit)
    attributes = [
        QInputMethodEvent.Attribute(
            QInputMethodEvent.AttributeType.TextFormat, 0, length, underline
        ),
        QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.Cursor, length, 1, None),
    ]
    event = QInputMethodEvent(preedit, attributes if preedit else [])
    if commit:
        event.setCommitString(commit)
    QApplication.sendEvent(field, event)


def _key(field: TemplateField, key: Qt.Key, modifier=Qt.KeyboardModifier.NoModifier) -> None:
    QTest.keyClick(field, key, modifier)


# ================================================================ 색


def test_known_token_has_the_light_accent_face(qtbot: QtBot) -> None:
    """아는 토큰이면 그 글자 범위에 연한 강조 면이 있고 진한 강조 면 · 오류 면은 없어야 한다.

    "a {title} b" -> 「{title}」 범위에 accent 0.2 면, accent · 오류 면 없음 · 「a」 범위에 면 없음
    """
    field = _field(qtbot, "a {title} b")
    qtbot.waitUntil(lambda: _column_has(field, 2, 9, _face("accent")), timeout=WAIT_MS)
    assert not _column_has(field, 2, 9, _token("accent"))
    assert not _column_has(field, 2, 9, _face("stateFailed"))
    assert not _column_has(field, 0, 1, _face("accent"))


def test_unknown_token_has_the_light_failed_face(qtbot: QtBot) -> None:
    """모르는 토큰이면 그 글자 범위에 연한 오류 면이 있고 진한 오류 면 · 강조 면은 없어야 한다.

    "a {titl} b" -> 「{titl}」 범위에 stateFailed 0.2 면, stateFailed · 강조 면 없음
    """
    field = _field(qtbot, "a {titl} b")
    qtbot.waitUntil(lambda: _column_has(field, 2, 8, _face("stateFailed")), timeout=WAIT_MS)
    assert not _column_has(field, 2, 8, _token("stateFailed"))
    assert not _column_has(field, 2, 8, _face("accent"))


def test_token_text_has_the_plain_text_color(qtbot: QtBot) -> None:
    """토큰 글자는 보통 글색이어야 하고 onAccent 글색이 아니어야 한다.

    "{title}" -> 칸 그림에 text 색 픽셀 있음, onAccent 색 픽셀 없음
    """
    field = _field(qtbot, "{title}")
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _face("accent")), timeout=WAIT_MS)
    assert _face_pixels(field, _token("text")) > 0
    assert _face_pixels(field, _token("onAccent")) == 0


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_token_faces_keep_text_contrast(qapp: QApplication, scheme: str) -> None:
    """두 토큰 면 위 글(text) 대비가 4.5 이상이어야 한다.

    다크 · 라이트, 면 = accent · stateFailed를 fieldBg 위 0.2 -> text 대비 ≥ 4.5
    """
    _apply(qapp, scheme)
    for name in ("accent", "stateFailed"):
        assert theme.contrast_ratio(_token("text"), _face(name)) >= 4.5, name


def test_text_is_unchanged_by_painting(qtbot: QtBot) -> None:
    """칠한 뒤에도 칸의 글 · 커서가 넣은 그대로여야 한다.

    "{title} {foo}" · 커서 3 -> text 그대로, 커서 그대로(토큰 안이라 끝 0 또는 7)
    """
    field = _field(qtbot, "{title} {foo}")
    field.setCursorPosition(0)
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _face("accent")), timeout=WAIT_MS)
    assert field.text() == "{title} {foo}"
    assert field.cursorPosition() == 0


def test_theme_change_repaints_with_the_new_colors(qtbot: QtBot, qapp: QApplication) -> None:
    """테마를 라이트로 바꾸면 토큰 면이 라이트 연한 강조 면이어야 한다.

    다크 면 확인 → 라이트 적용 -> 「{title}」 범위에 라이트 면, 다크 면 없음
    """
    field = _field(qtbot, "{title}")
    dark = _face("accent")
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, dark), timeout=WAIT_MS)
    _apply(qapp, "light")
    light = _face("accent")
    assert light != dark, "전제 — 두 테마의 면이 다르다"
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, light), timeout=WAIT_MS)
    assert not _column_has(field, 0, 7, dark)


def test_selection_is_drawn_over_the_token_face(qtbot: QtBot) -> None:
    """토큰 면이 선택 면과 다르고, 토큰을 고르면 그 범위에 선택 면(Highlight)만 보여야 한다.

    "a {title} b" -> 「{title}」 범위에 Highlight 없음, 선택 0 ~ 11 -> Highlight 있음 · accent 0.2 면 없음
    """
    field = _field(qtbot, "a {title} b")
    field.setFocus()
    qtbot.waitUntil(lambda: _column_has(field, 2, 9, _face("accent")), timeout=WAIT_MS)
    x = (_edge_x(field, 2) + _edge_x(field, 9)) // 2
    highlight = field.palette().color(field.palette().ColorRole.Highlight).name()
    assert not _x_has(field, x, highlight), "고르기 전 토큰 면은 선택 면 색이 아니다"
    field.setSelection(0, 11)
    assert _x_has(field, x, highlight)
    assert not _x_has(field, x, _face("accent"))


# ================================================================ atomic token


def test_arrow_keys_jump_over_a_token(qtbot: QtBot) -> None:
    """화살표로 토큰을 지나면 커서가 토큰 안에 서지 않고 반대쪽 끝으로 가야 한다.

    "a{title}b" · 커서 1 · → -> 8, ← -> 1
    """
    field = _field(qtbot, "a{title}b")
    field.setCursorPosition(1)
    _key(field, Qt.Key.Key_Right)
    assert field.cursorPosition() == 8
    _key(field, Qt.Key.Key_Left)
    assert field.cursorPosition() == 1


def test_cursor_put_inside_a_token_goes_to_the_nearer_end(qtbot: QtBot) -> None:
    """커서를 토큰 안으로 옮기면(클릭 등) 가까운 끝으로 가야 한다.

    "a{title}b" · 커서 9 → 3 -> 1, 커서 0 → 6 -> 8
    """
    field = _field(qtbot, "a{title}b")
    field.setCursorPosition(9)
    field.setCursorPosition(3)
    assert field.cursorPosition() == 1
    field.setCursorPosition(0)
    field.setCursorPosition(6)
    assert field.cursorPosition() == 8


def test_shift_arrow_selects_the_whole_token(qtbot: QtBot) -> None:
    """Shift+→로 토큰에 들어가면 선택이 토큰 전체여야 한다.

    "a{title}b" · 커서 1 · Shift+→ -> 선택 "{title}", 커서 8
    """
    field = _field(qtbot, "a{title}b")
    field.setCursorPosition(1)
    _key(field, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    assert field.selectedText() == "{title}"
    assert field.cursorPosition() == 8


def test_shift_arrow_back_releases_the_token(qtbot: QtBot) -> None:
    """토큰 전체를 Shift+→로 고른 뒤 Shift+←를 치면 선택이 풀려야 한다.

    "{title}" · 커서 0 · Shift+→ -> 선택 "{title}", Shift+← -> 선택 없음 · 커서 0
    """
    field = _field(qtbot, "{title}")
    field.setCursorPosition(0)
    _key(field, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    assert field.selectedText() == "{title}", "전제 — 토큰 전체를 골랐다"
    _key(field, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    assert (field.selectedText(), field.cursorPosition()) == ("", 0)


def test_shift_arrow_back_shrinks_by_the_whole_token(qtbot: QtBot) -> None:
    """글자와 토큰을 고른 뒤 Shift+←를 치면 토큰만 선택에서 빠져야 한다.

    "a{title}b" · 커서 0 · Shift+→ 두 번 -> "a{title}", Shift+← -> "a" · 커서 1
    """
    field = _field(qtbot, "a{title}b")
    field.setCursorPosition(0)
    _key(field, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    _key(field, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    assert field.selectedText() == "a{title}", "전제 — 글자와 토큰을 골랐다"
    _key(field, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    assert (field.selectedText(), field.cursorPosition()) == ("a", 1)


def test_shift_arrow_extends_over_a_whole_emoji(qtbot: QtBot) -> None:
    """선택을 Shift+→로 넓힐 때 이모지 하나를 통째로 넘어가야 한다.

    "a😀{title}" · 커서 0 · Shift+→ 두 번 -> 선택 "a😀", 커서 3(😀은 UTF-16 두 단위)
    """
    field = _field(qtbot, "a😀{title}")
    field.setCursorPosition(0)
    _key(field, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    assert field.selectedText() == "a", "전제 — 글자 하나를 골랐다"
    _key(field, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    assert (field.selectedText(), field.cursorPosition()) == ("a😀", 3)


def test_shift_arrow_back_shrinks_by_a_whole_emoji(qtbot: QtBot) -> None:
    """선택을 Shift+←로 줄일 때 이모지 하나가 통째로 빠져야 한다.

    "a😀{title}" · 선택 0 → 3("a😀") · Shift+← -> 선택 "a", 커서 1
    """
    field = _field(qtbot, "a😀{title}")
    field.setSelection(0, 3)
    _key(field, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    assert (field.selectedText(), field.cursorPosition()) == ("a", 1)


def test_double_click_word_inside_a_token_selects_the_token(qtbot: QtBot) -> None:
    """토큰 안 낱말을 선택하면 선택이 토큰 전체로 넓어져야 한다.

    "a {title} b" · 선택 3 ~ 8(「title」) -> 선택 "{title}"
    """
    field = _field(qtbot, "a {title} b")
    field.setSelection(3, 5)
    assert field.selectedText() == "{title}"


def test_backspace_after_a_token_removes_the_whole_token(qtbot: QtBot) -> None:
    """토큰 바로 뒤에서 Backspace를 치면 토큰 전체가 지워지고 실행 취소로 돌아와야 한다.

    "a{title}b" · 커서 8 · Backspace -> "ab" · 커서 1, Ctrl+Z -> "a{title}b"
    """
    field = _field(qtbot, "a{title}b")
    field.setCursorPosition(8)
    _key(field, Qt.Key.Key_Backspace)
    assert field.text() == "ab"
    assert field.cursorPosition() == 1
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "a{title}b"


def test_backspace_after_a_token_past_an_emoji_removes_the_whole_token(qtbot: QtBot) -> None:
    """이모지 뒤의 토큰도 바로 뒤 Backspace에 토큰 전체가 지워져야 한다 — 자리는 UTF-16 단위다.

    "😀{title}" · 커서 끝(UTF-16 9) · Backspace -> "😀"
    """
    field = _field(qtbot, "😀{title}")
    field.end(False)
    assert field.cursorPosition() == 9, "전제 — 이모지가 UTF-16 둘이다"
    _key(field, Qt.Key.Key_Backspace)
    assert field.text() == "😀"


def test_delete_before_a_token_removes_the_whole_token(qtbot: QtBot) -> None:
    """토큰 바로 앞에서 Delete를 치면 토큰 전체가 지워져야 한다.

    "a{foo}b" · 커서 1 · Delete -> "ab" · 커서 1
    """
    field = _field(qtbot, "a{foo}b")
    field.setCursorPosition(1)
    _key(field, Qt.Key.Key_Delete)
    assert field.text() == "ab"
    assert field.cursorPosition() == 1


def test_backspace_away_from_a_token_removes_one_character(qtbot: QtBot) -> None:
    """토큰 끝이 아닌 자리의 Backspace는 글자 하나만 지워야 한다.

    "a{title}bc" · 커서 10 · Backspace -> "a{title}b"
    """
    field = _field(qtbot, "a{title}bc")
    field.setCursorPosition(10)
    _key(field, Qt.Key.Key_Backspace)
    assert field.text() == "a{title}b"


# ================================================================ 붙여넣기 · 입력기 · 실행 취소


def test_pasted_tokens_are_painted(qtbot: QtBot) -> None:
    """토큰을 붙여넣으면 아는 토큰은 accent, 모르는 토큰은 stateFailed 면이어야 한다.

    빈 칸에 "{channel}{bad}" 붙여넣기 -> text 그 글, 0 ~ 9 accent · 9 ~ 14 stateFailed
    """
    field = _field(qtbot, "")
    field.setFocus()
    QGuiApplication.clipboard().setText("{channel}{bad}")
    _key(field, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "{channel}{bad}"
    qtbot.waitUntil(lambda: _column_has(field, 0, 9, _face("accent")), timeout=WAIT_MS)
    qtbot.waitUntil(lambda: _column_has(field, 9, 14, _face("stateFailed")), timeout=WAIT_MS)


def test_input_method_composition_commits_and_paints_after(qtbot: QtBot) -> None:
    """한글 입력기가 조합 중이어도 조합 글이 들어가고, 조합이 끝나면 토큰이 다시 칠해져야 한다.

    "{title}" 끝에서 조합 「ㄱ」 → 「가」 확정 · 「ㄴ」 조합 → 「나」 확정
    -> text "{title}가나", 「{title}」 범위에 accent
    """
    field = _field(qtbot, "{title}")
    field.setCursorPosition(7)
    QApplication.sendEvent(field, QInputMethodEvent("ㄱ", []))
    QApplication.processEvents()
    assert field.text() == "{title}", "조합 글은 아직 칸 글이 아니다"
    commit = QInputMethodEvent("ㄴ", [])
    commit.setCommitString("가")
    QApplication.sendEvent(field, commit)
    QApplication.processEvents()
    done = QInputMethodEvent("", [])
    done.setCommitString("나")
    QApplication.sendEvent(field, done)
    assert field.text() == "{title}가나"
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _face("accent")), timeout=WAIT_MS)


def test_undo_restores_the_text_and_the_colors(qtbot: QtBot) -> None:
    """글자를 쳤다가 실행 취소하면 글이 돌아오고 토큰이 칠해져 있어야 한다.

    "{title}" 끝에 「x」 → Ctrl+Z -> "{title}", 0 ~ 7 accent
    """
    field = _field(qtbot, "{title}")
    field.setCursorPosition(7)
    QTest.keyClicks(field, "x")
    assert field.text() == "{title}x"
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "{title}"
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _face("accent")), timeout=WAIT_MS)


def test_tokens_stay_painted_while_composing(qtbot: QtBot) -> None:
    """한글 입력기가 조합 중이어도 다른 토큰의 면이 남아 있어야 한다.

    "{title} " 끝에서 조합 「ㄱ」(확정 전) -> text "{title} ", 「{title}」 범위에 accent 0.2 면
    """
    field = _field(qtbot, "{title} ")
    field.setFocus()
    field.setCursorPosition(8)
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _face("accent")), timeout=WAIT_MS)
    x = (_edge_x(field, 0) + _edge_x(field, 7)) // 2
    _compose(field, "ㄱ")
    QApplication.processEvents()
    assert field.text() == "{title} ", "전제 — 조합 글은 아직 칸 글이 아니다"
    assert _x_has(field, x, _face("accent"))


def test_token_after_the_composition_moves_with_its_face(qtbot: QtBot) -> None:
    """조합 글 뒤의 토큰은 조합 중 조합 전 오른끝보다 오른쪽까지 면이 있어야 한다.

    "{titl}" 앞(커서 0)에서 조합 「가」 -> 조합 전 토큰 오른끝 + 3px 줄에 stateFailed 0.2 면
    """
    field = _field(qtbot, "{titl}")
    field.setFocus()
    field.setCursorPosition(0)
    qtbot.waitUntil(lambda: _column_has(field, 0, 6, _face("stateFailed")), timeout=WAIT_MS)
    right = _edge_x(field, 6)
    _compose(field, "가")
    QApplication.processEvents()
    assert _x_has(field, right + 3, _face("stateFailed"))  # 조합 글 폭은 3px보다 넓다


def test_composed_text_has_no_token_face(qtbot: QtBot) -> None:
    """조합 중인 글자 자리에는 토큰 면이 없어야 한다.

    "{title}" 앞(커서 0)에서 조합 「가」 -> 조합 글 가운데 줄에 accent 0.2 면 없음
    """
    field = _field(qtbot, "{title}")
    field.setFocus()
    field.setCursorPosition(0)
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _face("accent")), timeout=WAIT_MS)
    left = _edge_x(field, 0)
    _compose(field, "가")
    QApplication.processEvents()
    middle = left + field.fontMetrics().horizontalAdvance("가") // 2  # 조합 글 가운데
    assert not _x_has(field, middle, _face("accent"))


def test_composition_does_not_enter_the_undo_history(qtbot: QtBot) -> None:
    """조합 · 확정 뒤 실행 취소 한 번이면 조합 전 글로 돌아가고 더 돌릴 것이 없어야 한다.

    "{title}" · 커서 7 · 조합 「ㄱ」 → 「가」 → 확정 「가」 -> "{title}가", Ctrl+Z -> "{title}", 실행 취소 끝
    """
    field = _field(qtbot, "{title}")
    field.setFocus()
    field.setCursorPosition(7)
    _compose(field, "ㄱ")
    _compose(field, "가")
    _compose(field, "", commit="가")
    QApplication.processEvents()
    assert field.text() == "{title}가"
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "{title}"
    assert not field.isUndoAvailable()


def test_focus_out_while_composing_does_not_bring_back_the_composition(qtbot: QtBot) -> None:
    """조합 중 초점이 다른 칸으로 가면 다시 칠해도 옛 조합 글이 칸에 그려지지 않아야 한다.

    한 창에 칸 둘, 앞 칸 "{title}" 끝 조합 「ㄱ」 · 뒤 칸에 초점 -> 앞 칸 토큰 끝 + 3px 뒤 ~ 칸 끝에 text 색 픽셀 없음
    """
    window = QWidget()
    qtbot.addWidget(window)
    layout = QVBoxLayout(window)
    field = TemplateField(KNOWN, window)
    other = TemplateField(KNOWN, window)
    layout.addWidget(field)
    layout.addWidget(other)
    window.resize(400, window.sizeHint().height())
    window.show()
    qtbot.waitExposed(window)
    activate_and_wait(qtbot, window, WAIT_MS)
    field.setText("{title}")
    field.setFocus()
    qtbot.waitUntil(field.hasFocus, timeout=WAIT_MS)
    field.setCursorPosition(7)
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _face("accent")), timeout=WAIT_MS)
    right = _edge_x(field, 7)
    _compose(field, "ㄱ")
    other.setFocus()
    qtbot.waitUntil(other.hasFocus, timeout=WAIT_MS)
    for _ in range(4):
        QApplication.processEvents()
    ink = _token("text")
    assert not any(_x_has(field, x, ink) for x in range(right + 3, field.width() - 4))


def test_text_set_while_composing_drops_the_composition(qtbot: QtBot) -> None:
    """조합 중 칸 글을 새로 넣으면(초점 나감 없음) 새 토큰이 칠해지고 옛 조합 글이 남지 않아야 한다.

    "{title}" 끝 조합 「ㄱ」 · setText("{channel}") -> text · displayText "{channel}", 0 ~ 9 accent 0.2 면,
    토큰 끝 + 3px 뒤 ~ 칸 끝에 text 색 픽셀 없음
    """
    field = _field(qtbot, "{title}")
    field.setCursorPosition(7)
    _compose(field, "ㄱ")
    field.setText("{channel}")
    for _ in range(4):
        QApplication.processEvents()
    assert field.text() == "{channel}" and field.displayText() == "{channel}"
    qtbot.waitUntil(lambda: _column_has(field, 0, 9, _face("accent")), timeout=WAIT_MS)
    right = _edge_x(field, 9)
    ink = _token("text")
    assert not any(_x_has(field, x, ink) for x in range(right + 3, field.width() - 4))


def test_chip_insert_is_one_undo_step(qtbot: QtBot) -> None:
    """글자를 친 뒤 칩으로 토큰을 넣고 글자를 치면, 실행 취소가 한 행동씩 돌아가야 한다.

    빈 칸 「a」 → insert("{title}") → 「b」 -> Ctrl+Z 세 번: "a{title}", "a", ""
    """
    field = _field(qtbot, "")
    field.setFocus()
    QTest.keyClicks(field, "a")
    field.insert("{title}")
    QTest.keyClicks(field, "b")
    seen = []
    for _ in range(3):
        _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        seen.append(field.text())
    assert seen == ["a{title}", "a", ""]


def test_two_chips_are_two_undo_steps(qtbot: QtBot) -> None:
    """칩 두 번으로 넣은 토큰은 실행 취소 두 번에 하나씩 빠져야 한다.

    빈 칸 insert("{title}") → insert("{resolution}") -> Ctrl+Z: "{title}", Ctrl+Z: ""
    """
    field = _field(qtbot, "")
    field.setFocus()
    field.insert("{title}")
    field.insert("{resolution}")
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "{title}"
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == ""


def test_token_delete_is_its_own_undo_step(qtbot: QtBot) -> None:
    """토큰 통째 지우기 뒤 글자 하나를 지우면, 실행 취소 한 번은 글자만 되돌려야 한다.

    "ab{title}" · 커서 9 · Backspace 두 번 -> "a", Ctrl+Z -> "ab", Ctrl+Z -> "ab{title}"
    """
    field = _field(qtbot, "ab{title}")
    field.setFocus()
    field.setCursorPosition(9)
    _key(field, Qt.Key.Key_Backspace)
    _key(field, Qt.Key.Key_Backspace)
    assert field.text() == "a"
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "ab"
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "ab{title}"


def test_typing_before_a_token_delete_is_its_own_undo_step(qtbot: QtBot) -> None:
    """글자를 친 뒤 토큰을 통째 지우면, 실행 취소 한 번은 토큰만 되돌려야 한다.

    "{title}" · 커서 0 · 「x」 → Delete -> "x", Ctrl+Z -> "x{title}"
    """
    field = _field(qtbot, "{title}")
    field.setFocus()
    field.setCursorPosition(0)
    QTest.keyClicks(field, "x")
    _key(field, Qt.Key.Key_Delete)
    assert field.text() == "x"
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == "x{title}"


@pytest.mark.parametrize(
    "modifiers",
    [
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,  # Ctrl+Shift+Z
        None,  # Ctrl+Y
    ],
    ids=["ctrl-shift-z", "ctrl-y"],
)
def test_redo_keys_redo(qtbot: QtBot, modifiers: Qt.KeyboardModifier | None) -> None:
    """실행 취소 뒤 Ctrl+Shift+Z · Ctrl+Y면 다시 실행되어야 한다.

    빈 칸 insert("{title}") → Ctrl+Z -> "", 다시 실행 키 -> "{title}"
    """
    field = _field(qtbot, "")
    field.setFocus()
    field.insert("{title}")
    _key(field, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert field.text() == ""
    if modifiers is None:
        _key(field, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    else:
        _key(field, Qt.Key.Key_Z, modifiers)
    assert field.text() == "{title}"
