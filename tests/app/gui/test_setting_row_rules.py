"""설정 창 행 규칙 — 작은 컨트롤 오른쪽 끝 · 행 48 · 구분선 · 같은 폭 · 경로 버튼 반씩 · 묶음 머리글 (#673).

실제 전역 QSS · 앱 스타일로 설정 창을 띄우고 탭 쪽 좌표로 잰다. 기대값은 제품 상수를 읽지 않고 이 파일의 숫자
(행 여백 8 · 컨트롤 32 · 덩어리 간격 4 · 머리글 16)와 위젯 기하 · pixel로 낸다.
"""

from collections.abc import Callable, Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QPoint, QRect, QTranslator
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QStyle,
    QStyleOptionComboBox,
    QWidget,
)

import app.system.settings as settings
import app.theme as theme
import CVDv2 as main_module
from app.views.dialog import TAB_KEYS, SettingDialog
from tests.app.gui.card_helpers import hold_style
from tests.support.settings_db import write_settings

CONTROL = 32  # 컨트롤 높이(px) — 오너 결정(#673)
PAD = 8  # 행 위아래 여백(px)
ROW = PAD + CONTROL + PAD  # 한 줄 행 높이(px)
ATTACHED = 4  # 넓은 칸 ↔ 딸린 버튼 줄(px)
HEADER_PX = 16  # 묶음 머리글 글 크기(px)
INK_SLACK = 2  # 글자 시작 x 차 허용(px) — 테두리 있는 굵은 머리글이 대조 라벨보다 1 ~ 2 왼쪽(offscreen 실측)
WIDE = 480  # 넓은 폭 — 창 최소폭에 더하는 값(px)
SLACK = 24  # 색이 같다고 보는 한도 — 세 채널 차의 합
CODES = ("ko_KR", "en_US")  # 재는 언어
RULE_TABS = ("general", "download", "display")  # 작은 컨트롤이 있는 탭
#: 묶음 머리글 글 — 탭마다 위에서 아래(`translations/*.ts`)
HEADERS = {
    "ko_KR": {
        "general": ["앱", "다운로드가 끝나면"],
        "download": ["저장 위치", "새 카드 기본값"],
        "display": [],
        "account": [],
        "advanced": [],
    },
    "en_US": {
        "general": ["App", "When downloads finish"],
        "download": ["Save location", "Defaults for new cards"],
        "display": [],
        "account": [],
        "advanced": [],
    },
}


def _pump() -> None:
    for _ in range(3):
        QApplication.processEvents()


@pytest.fixture
def styled(qapp: QApplication) -> Iterator[None]:
    """앱 스타일 · 실제 QSS(다크)를 건다. 끝에 빈 QSS로 되돌린다."""
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield
    qapp.setStyleSheet("")
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())


@pytest.fixture
def language(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[str], None]]:
    """그 언어의 번역기를 거는 함수(`CVDv2.set_language`) — 끝나면 건 번역기를 전부 뗀다."""
    monkeypatch.setattr(main_module, "app", qapp, raising=False)
    installed: list[QTranslator] = []

    def use(code: str) -> None:
        for translator in installed:
            qapp.removeTranslator(translator)
        installed.clear()
        main_module._qt_translators.clear()
        cfg = settings.default_settings() | {"language": code}
        installed.extend(main_module.set_language(cfg, QTranslator()))
        _pump()

    yield use
    for translator in installed:
        qapp.removeTranslator(translator)
    main_module._qt_translators.clear()
    _pump()


@pytest.fixture
def opened(
    qtbot: QtBot, styled: None, language: Callable[[str], None]
) -> Callable[[str, int], SettingDialog]:
    """그 언어로 설정 창을 만드는 함수 — 최소폭 + `extra`, 보인다. 정리 때 닫기 전에 숨긴다."""

    def open_(code: str, extra: int = 0) -> SettingDialog:
        language(code)
        write_settings(settings.default_settings())
        dialog = SettingDialog()
        qtbot.addWidget(dialog, before_close_func=lambda widget: widget.hide())
        dialog.show()
        qtbot.waitExposed(dialog)
        dialog.resize(dialog.minimumSizeHint().width() + extra, dialog.minimumSizeHint().height())
        _pump()
        assert dialog.width() == dialog.minimumSizeHint().width() + extra, "전제: 요청한 폭"
        return dialog

    return open_


def _page(dialog: SettingDialog, key: str) -> QWidget:
    """그 탭 쪽을 보이고 돌려준다."""
    dialog.showTab(TAB_KEYS.index(key))
    _pump()
    page = dialog.page[key]
    assert page.isVisible(), f"{key}: 전제 — 보인다"
    return page


def _rect(widget: QWidget, page: QWidget) -> QRect:
    """위젯 사각형(탭 쪽 좌표)."""
    return QRect(widget.mapTo(page, QPoint(0, 0)), widget.size())


def _visible(page: QWidget, kind: type) -> list:
    return [w for w in page.findChildren(kind) if w.isVisible()]


def _small_controls(page: QWidget) -> list[QWidget]:
    """칸 열의 작은 컨트롤 — 선택 칸 · 체크박스."""
    return _visible(page, QComboBox) + _visible(page, QCheckBox)


def _lines(page: QWidget) -> list[QRect]:
    """보이는 구분선(높이 1 QFrame) 사각형 — 위에서 아래."""
    found = [_rect(f, page) for f in _visible(page, QFrame) if f.height() == 1]
    return sorted(found, key=QRect.top)


def _headers(page: QWidget) -> list[QLabel]:
    """보이는 묶음 머리글(QLabel#settingsGroupHeader) — 위에서 아래."""
    found = [w for w in _visible(page, QLabel) if w.objectName() == "settingsGroupHeader"]
    return sorted(found, key=QWidget.y)


def _pixel(image: QImage, x: int, y: int) -> QColor:
    ratio = image.devicePixelRatio()
    return image.pixelColor(int(x * ratio), int(y * ratio))


def _gap(colour: QColor, token: str) -> int:
    want = QColor(theme.current_tokens()[token])
    return (
        abs(colour.red() - want.red())
        + abs(colour.green() - want.green())
        + abs(colour.blue() - want.blue())
    )


# ================================================================ 작은 컨트롤 · 행


@pytest.mark.parametrize("extra", [0, WIDE])
@pytest.mark.parametrize("code", CODES)
def test_small_controls_share_one_right_edge_on_every_tab(
    opened: Callable[[str, int], SettingDialog], code: str, extra: int
) -> None:
    """일반 · 다운로드 · 화면 탭의 선택 칸 · 체크박스 오른쪽 끝이 모두 탭 쪽 오른쪽 끝 한 값이어야 한다.

    ko · en, 최소폭 · +480, 탭 셋 -> 작은 컨트롤 오른쪽 끝 x 집합 = {탭 쪽 폭}
    """
    dialog = opened(code, extra)
    edges = set()
    for key in RULE_TABS:
        page = _page(dialog, key)
        controls = _small_controls(page)
        assert controls, f"{key}: 전제 — 작은 컨트롤이 있다"
        edges |= {_rect(w, page).right() + 1 for w in controls}
        edges.add(page.width())
    assert len(edges) == 1, f"오른쪽 끝이 여럿: {sorted(edges)}"


@pytest.mark.parametrize("code", CODES)
def test_controls_in_a_page_are_32_high(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """탭 쪽의 선택 칸 · 입력 칸 · 버튼과 저장 · 취소 높이가 32여야 한다.

    ko · en, 다섯 탭 -> 보이는 QComboBox · QLineEdit · QPushButton 높이 = 32, 체크박스 높이 = 32
    """
    dialog = opened(code)
    heights = {}
    for key in TAB_KEYS:
        page = _page(dialog, key)
        for kind in (QComboBox, QLineEdit, QPushButton, QCheckBox):
            for widget in _visible(page, kind):
                heights[f"{key}/{widget.objectName()}"] = widget.height()
    for button in dialog.dialogButtonBox.buttons():
        heights[f"dialog/{button.text()}"] = button.height()
    assert {name: h for name, h in heights.items() if h != CONTROL} == {}


@pytest.mark.parametrize("code", CODES)
def test_single_line_rows_between_lines_are_48_high(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """구분선 사이 한 줄 행의 높이가 48이고 컨트롤이 위아래 8씩 떨어져야 한다.

    ko · en, 화면 · 계정 탭: 구분선(또는 탭 쪽 위끝) ~ 다음 구분선 = 48, 그 안 컨트롤 위 · 아래 여백 = 8
    """
    dialog = opened(code)
    for key, kinds in (("display", (QCheckBox,)), ("account", (QLineEdit,))):
        page = _page(dialog, key)
        lines = _lines(page)
        assert len(lines) == 2, f"{key}: 전제 — 구분선 둘"
        tops = [0] + [line.bottom() + 1 for line in lines[:-1]]
        controls = sorted(
            (_rect(w, page) for kind in kinds for w in _visible(page, kind)), key=QRect.top
        )
        assert len(controls) == {"display": 3, "account": 2}[key], f"{key}: 전제 — 컨트롤 수"
        for top, line, control in zip(tops, lines, controls[: len(lines)], strict=True):
            assert line.top() - top == ROW, f"{key}: 행 {top} ~ {line.top()}"
            assert control.top() - top == PAD and line.top() - (control.bottom() + 1) == PAD


@pytest.mark.parametrize("code", CODES)
def test_controls_keep_eight_from_every_rule_line(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """초점을 받는 컨트롤 사각형과 구분선 · 머리글 아랫줄 사이가 8 이상이어야 한다.

    ko · en, 다섯 탭 -> 컨트롤(선택 칸 · 입력 칸 · 버튼 · 체크박스 · 목록) 위아래 끝 ↔ 가로로 겹치는 구분선 ≥ 8
    """
    dialog = opened(code)
    near = []
    for key in TAB_KEYS:
        page = _page(dialog, key)
        rules = _lines(page) + [
            QRect(h.mapTo(page, QPoint(0, h.height() - 1)), h.size().__class__(h.width(), 1))
            for h in _headers(page)
        ]
        controls = [
            w
            for kind in (QComboBox, QLineEdit, QPushButton, QCheckBox)
            for w in _visible(page, kind)
        ] + [dialog.favoriteList] * (key == "download")
        for control in controls:
            box = _rect(control, page)
            for rule in rules:
                if rule.right() < box.left() or rule.left() > box.right():
                    continue
                gap = (
                    rule.top() - (box.bottom() + 1)
                    if rule.top() > box.bottom()
                    else box.top() - (rule.bottom() + 1)
                )
                if gap < PAD:
                    near.append((key, control.objectName(), gap))
    assert near == []


def test_rule_lines_are_drawn_in_the_border_colour(
    opened: Callable[[str, int], SettingDialog],
) -> None:
    """화면 탭 행 사이 구분선 pixel이 border여야 한다.

    ko, 화면 탭 구분선 둘 -> 가로 가운데 pixel = border
    """
    dialog = opened("ko_KR")
    page = _page(dialog, "display")
    lines = _lines(page)
    assert len(lines) == 2, "전제 — 구분선 둘"
    image = page.grab().toImage()
    for line in lines:
        assert _gap(_pixel(image, line.center().x(), line.top()), "border") <= SLACK


# ================================================================ 같은 폭 · 넓은 칸


@pytest.mark.parametrize("code", CODES)
def test_choice_fields_in_a_tab_share_one_width(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """일반 탭의 선택 칸 둘(언어 · 다운로드 후 동작) 폭이 같아야 한다.

    ko · en, 최소폭 -> language.width = afterDownload.width
    """
    dialog = opened(code)
    _page(dialog, "general")
    assert dialog.language.width() == dialog.afterDownload.width()


@pytest.mark.parametrize("code", CODES)
def test_choice_fields_fit_their_longest_choice(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """선택 칸의 글 칸이 가장 긴 선택지 글 폭보다 좁지 않아야 한다.

    ko · en, 선택 칸 셋 -> 스타일 글 칸(SC_ComboBoxEditField) 폭 ≥ 선택지 글 폭 최대
    """
    dialog = opened(code)
    for key, combos in (
        ("general", (dialog.language, dialog.afterDownload)),
        ("download", (dialog.defaultResolution,)),
    ):
        _page(dialog, key)
        for combo in combos:
            option = QStyleOptionComboBox()
            combo.initStyleOption(option)
            field = combo.style().subControlRect(
                QStyle.ComplexControl.CC_ComboBox,
                option,
                QStyle.SubControl.SC_ComboBoxEditField,
                combo,
            )
            texts = [combo.itemText(row) for row in range(combo.count())]
            widest = max(combo.fontMetrics().horizontalAdvance(text) for text in texts)
            assert field.width() >= widest, f"{combo.objectName()}: {field.width()} < {widest}"


@pytest.mark.parametrize("extra", [0, WIDE])
@pytest.mark.parametrize("code", CODES)
def test_path_buttons_split_the_path_width(
    opened: Callable[[str, int], SettingDialog], code: str, extra: int
) -> None:
    """경로 버튼 줄의 두 끝이 경로 칸 두 끝과 같고 두 버튼이 반씩이어야 한다.

    ko · en, 최소폭 · +480 -> 찾기….x = 경로.x, 기본 위치 오른쪽 = 경로 오른쪽,
    |두 버튼 폭 차| ≤ 1, 버튼 위 - 경로 아래 = 4
    """
    dialog = opened(code, extra)
    page = _page(dialog, "download")
    path = _rect(dialog.downloadPath, page)
    browse = _rect(dialog.downloadPathBrowse, page)
    default = _rect(dialog.downloadPathDefault, page)
    assert browse.left() == path.left()
    assert default.right() == path.right()
    assert abs(browse.width() - default.width()) <= 1
    assert browse.top() - (path.bottom() + 1) == ATTACHED


# ================================================================ 묶음 머리글


@pytest.mark.parametrize("code", CODES)
def test_group_headers_show_their_names(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """탭마다 묶음 머리글 글이 위에서 아래 차례로 정한 문구여야 한다.

    ko -> 일반 [앱, 다운로드가 끝나면] · 다운로드 [저장 위치, 새 카드 기본값] · 나머지 없음, en -> 영어 문구
    """
    dialog = opened(code)
    shown = {key: [h.text() for h in _headers(_page(dialog, key))] for key in TAB_KEYS}
    assert shown == HEADERS[code]


@pytest.mark.parametrize("code", CODES)
def test_group_headers_are_16_px_bold(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """묶음 머리글 글꼴이 16px 굵게여야 한다.

    ko · en, 일반 · 다운로드 탭 머리글 넷 -> font pixelSize 16 · bold
    """
    dialog = opened(code)
    for key in ("general", "download"):
        for header in _headers(_page(dialog, key)):
            assert header.font().pixelSize() == HEADER_PX, header.text()
            assert header.font().bold(), header.text()


def _ink_left(widget: QLabel) -> int:
    """위젯 그림에서 text 색 글자가 처음 나오는 x(위젯 좌표)."""
    image = widget.grab().toImage()
    for x in range(widget.width()):
        if any(_gap(_pixel(image, x, y), "text") <= SLACK for y in range(widget.height())):
            return x
    raise AssertionError(f"{widget.text()}: 글자가 없다")


def _text_origin(label: QLabel, page: QWidget) -> int:
    """라벨 글자가 시작하는 x(탭 쪽 좌표) — 첫 글자 왼쪽 여백(side bearing)을 뺀 값.

    같은 글 크기 · 굵기 · 글로 테두리 · 들여쓰기 없는 대조 라벨을 그려 글자 시작 ↔ 첫 pixel 거리를 따로 잰다.
    """
    font = label.font()
    weight = "bold" if font.bold() else "normal"
    reference = QLabel(label.text())
    # 전역 QSS가 QLabel 글 크기를 정하므로 setFont가 아니라 같은 QSS로 글꼴을 맞춘다
    reference.setStyleSheet(
        f"QLabel {{ font-size: {font.pixelSize()}px; font-weight: {weight};"
        " padding: 0px; border: none; }"
    )
    reference.adjustSize()
    bearing = _ink_left(reference)
    reference.deleteLater()
    return label.mapTo(page, QPoint(_ink_left(label), 0)).x() - bearing


@pytest.mark.parametrize("code", CODES)
def test_group_header_text_starts_on_the_option_name_line(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """묶음 머리글 글자 시작 x가 옵션명 글자 시작 x와 2px 안이어야 한다.

    ko · en, 일반 · 다운로드 탭 -> |머리글 글자 시작 x - 바로 아래 옵션명 글자 시작 x| ≤ 2(첫 글자 side bearing 뺌)
    """
    dialog = opened(code)
    for key, label in (
        ("general", dialog.languageLabel),
        ("download", dialog.downloadPathLabel),
    ):
        page = _page(dialog, key)
        header = _headers(page)[0]
        assert abs(_text_origin(header, page) - _text_origin(label, page)) <= INK_SLACK, key


def test_second_group_header_sits_sixteen_below_the_first_group(
    opened: Callable[[str, int], SettingDialog],
) -> None:
    """둘째 묶음 머리글 위끝이 첫 묶음 마지막 행 아래끝보다 16 아래여야 한다.

    ko, 일반 탭 -> 둘째 머리글 위 - (언어 칸 아래 + 8) = 16
    """
    dialog = opened("ko_KR")
    page = _page(dialog, "general")
    second = _rect(_headers(page)[1], page)
    language = _rect(dialog.language, page)
    assert second.top() - (language.bottom() + 1 + PAD) == 16
