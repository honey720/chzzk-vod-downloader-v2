"""파일명 템플릿 입력 칸 `TemplateField` — 토큰 색 · 테마 바꿈 · atomic token · 붙여넣기 · 입력기 조합 · 실행 취소.

실제 전역 QSS · 앱 스타일로 잰다. 토큰 색은 그 토큰 글자 범위의 가운데 세로 한 줄 픽셀에 그 면 색이 있는지로
본다(글자 획은 면 색과 다르다). 위아래 테두리 줄은 보지 않는다. 키는 칸에 직접 보내는 합성 이벤트다.
"""

from collections.abc import Iterator

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

import app.theme as theme
import CVDv2 as main_module
from app.widgets.template_field import TemplateField
from tests.app.gui.card_helpers import hold_style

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


def _column_has(field: TemplateField, start: int, end: int, color: str) -> bool:
    """글자 start ~ end 범위의 가운데 x 세로 줄에 그 색 픽셀이 있는지."""
    keep = field.cursorPosition()
    field.setCursorPosition(start)
    left = field.cursorRect().center().x()
    field.setCursorPosition(end)
    right = field.cursorRect().center().x()
    field.setCursorPosition(keep)
    image = field.grab().toImage()
    x = (left + right) // 2
    target = QColor(color)
    # 위아래 테두리(초점이면 accent)는 뺀다
    return any(image.pixelColor(x, y) == target for y in range(EDGE, image.height() - EDGE))


def _token(name: str) -> str:
    return theme.current_tokens()[name]


def _key(field: TemplateField, key: Qt.Key, modifier=Qt.KeyboardModifier.NoModifier) -> None:
    QTest.keyClick(field, key, modifier)


# ================================================================ 색


def test_known_token_has_the_accent_face(qtbot: QtBot) -> None:
    """아는 토큰이면 그 글자 범위에 accent 면이 있고 stateFailed 면은 없어야 한다.

    "a {title} b" -> 「{title}」 범위에 accent, stateFailed 없음 · 「a」 범위에 accent 없음
    """
    field = _field(qtbot, "a {title} b")
    qtbot.waitUntil(lambda: _column_has(field, 2, 9, _token("accent")), timeout=WAIT_MS)
    assert not _column_has(field, 2, 9, _token("stateFailed"))
    assert not _column_has(field, 0, 1, _token("accent"))


def test_unknown_token_has_the_failed_face(qtbot: QtBot) -> None:
    """모르는 토큰이면 그 글자 범위에 stateFailed 면이 있고 accent 면은 없어야 한다.

    "a {titl} b" -> 「{titl}」 범위에 stateFailed, accent 없음
    """
    field = _field(qtbot, "a {titl} b")
    qtbot.waitUntil(lambda: _column_has(field, 2, 8, _token("stateFailed")), timeout=WAIT_MS)
    assert not _column_has(field, 2, 8, _token("accent"))


def test_text_is_unchanged_by_painting(qtbot: QtBot) -> None:
    """칠한 뒤에도 칸의 글 · 커서가 넣은 그대로여야 한다.

    "{title} {foo}" · 커서 3 -> text 그대로, 커서 그대로(토큰 안이라 끝 0 또는 7)
    """
    field = _field(qtbot, "{title} {foo}")
    field.setCursorPosition(0)
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _token("accent")), timeout=WAIT_MS)
    assert field.text() == "{title} {foo}"
    assert field.cursorPosition() == 0


def test_theme_change_repaints_with_the_new_colors(qtbot: QtBot, qapp: QApplication) -> None:
    """테마를 라이트로 바꾸면 토큰 면이 라이트 accent여야 한다.

    다크 accent 확인 → 라이트 적용 -> 「{title}」 범위에 라이트 accent, 다크 accent 없음
    """
    field = _field(qtbot, "{title}")
    dark = _token("accent")
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, dark), timeout=WAIT_MS)
    _apply(qapp, "light")
    light = _token("accent")
    assert light != dark, "전제 — 두 테마의 accent가 다르다"
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, light), timeout=WAIT_MS)
    assert not _column_has(field, 0, 7, dark)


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
    qtbot.waitUntil(lambda: _column_has(field, 0, 9, _token("accent")), timeout=WAIT_MS)
    qtbot.waitUntil(lambda: _column_has(field, 9, 14, _token("stateFailed")), timeout=WAIT_MS)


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
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _token("accent")), timeout=WAIT_MS)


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
    qtbot.waitUntil(lambda: _column_has(field, 0, 7, _token("accent")), timeout=WAIT_MS)
