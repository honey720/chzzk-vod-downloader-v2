"""설정 창 행 규칙 — 작은 컨트롤 오른쪽 끝 · 창 최대 폭 · 행 48 · 묶음 띠 · 같은 폭 · 경로 버튼 반씩 · 머리글 (#673).

실제 전역 QSS · 앱 스타일로 설정 창을 띄우고 탭 쪽 좌표로 잰다. 기대값은 제품 상수를 읽지 않고 이 파일의 숫자
(행 여백 8 · 컨트롤 32 · 덩어리 간격 4 · 머리글 16 · 묶음 여백 24 · 상한 560 · 창 바깥 여백 12)와
위젯 기하 · pixel로 낸다.
"""

from collections.abc import Callable, Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QPoint, QRect, Qt, QTranslator
from PySide6.QtGui import QColor, QFont, QImage
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStyle,
    QStyleOptionComboBox,
    QWidget,
)

import app.system.settings as settings
import app.theme as theme
import CVDv2 as main_module
from app.views.dialog import ATTACHED_GAP, TAB_KEYS, SettingDialog
from tests.app.gui.card_helpers import hold_style
from tests.support.settings_db import write_settings

CONTROL = 32  # 컨트롤 높이(px) — 오너 결정(#673)
PAD = 8  # 행 위아래 여백(px)
ROW = PAD + CONTROL + PAD  # 한 줄 행 높이(px)
ATTACHED = 4  # 넓은 칸 ↔ 딸린 버튼 줄(px)
HEADER_PX = 16  # 묶음 머리글 글 크기(px)
GROUP_GAP = 24  # 둘째 묶음 머리글 위 여백(px) — 오너 결정(#673)
CAP = 560  # 행 칸 최대 폭(px) — 오너 결정(#673)
OUTER = 12  # 창 바깥 여백(px) — 본 창 바 안쪽 여백과 같다
WINDOW_CAP = CAP + OUTER * 2  # 창 최대 폭(px) — 오너 결정(#673)
INK_SLACK = 2  # 글자 시작 x 차 허용(px) — 굵은 머리글이 대조 라벨보다 1 ~ 2 왼쪽(offscreen 실측)
TALLER = 40  # 창 최소 높이에 더해 요청하는 높이(px) — 작은 화면의 창 안에 드는 값
UNLIMITED = 16777215  # 높이를 막지 않은 위젯의 최대 높이(Qt QWIDGETSIZE_MAX)
WIDE = 480  # 창 최대 폭을 넘겨 요청하는 폭 — 창 최소폭에 더하는 값(px)
#: 설정 창 바탕 — 라이트는 메인 창 바 면, 다크는 창 배경과 같은 값 — 오너 결정(#673)
GROUND = {"dark": "#1b1c1f", "light": "#f2f3f6"}
WINDOW_GROUND = {"dark": "#1b1c1f", "light": "#f9fafd"}  # 메인 창 · 다른 대화상자 바탕
SLACK = 24  # 색이 같다고 보는 한도 — 세 채널 차의 합
CODES = ("ko_KR", "en_US")  # 재는 언어
RULE_TABS = ("general", "download", "display")  # 작은 컨트롤이 있는 탭
#: 탭마다 띠 수 — 묶음마다 하나
BANDS = {"general": 2, "download": 2, "display": 1, "account": 1, "advanced": 3}
#: 묶음 머리글 글 — 탭마다 위에서 아래(`translations/*.ts`)
HEADERS = {
    "ko_KR": {
        "general": ["앱", "다운로드가 끝나면"],
        "download": ["저장 위치", "새 카드 기본값"],
        "display": ["카드"],
        "account": ["쿠키"],
        "advanced": ["로그", "설정", "정보"],
    },
    "en_US": {
        "general": ["App", "When downloads finish"],
        "download": ["Save location", "Defaults for new cards"],
        "display": ["Cards"],
        "account": ["Cookies"],
        "advanced": ["Logs", "Settings", "About"],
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
    """그 언어로 설정 창을 만드는 함수 — 최소폭 + `extra`, 가장 높은 탭이 다 보이는 높이. 정리 때 닫기 전에 숨긴다."""

    def open_(code: str, extra: int = 0) -> SettingDialog:
        language(code)
        write_settings(settings.default_settings())
        dialog = SettingDialog()
        qtbot.addWidget(dialog, before_close_func=lambda widget: widget.hide())
        dialog.show()
        qtbot.waitExposed(dialog)
        dialog.resize(dialog.minimumSizeHint().width() + extra, dialog.sizeHint().height())
        _pump()
        assert dialog.width() == dialog.minimumSizeHint().width() + extra, "전제: 요청한 폭"
        return dialog

    return open_


def _resize_past_the_cap(dialog: SettingDialog) -> None:
    """창을 최소폭 + `WIDE`(창 최대 폭보다 넓게) · 다 보이는 높이로 요청한다."""
    hint = dialog.minimumSizeHint()
    assert hint.width() + WIDE > WINDOW_CAP, f"전제 — 요청 폭 {hint.width() + WIDE} > {WINDOW_CAP}"
    dialog.resize(hint.width() + WIDE, dialog.sizeHint().height())
    _pump()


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
    """보이는 가로 선 꼴 QFrame(높이 1 ~ 2 · 탭 쪽 폭 반 이상) 사각형 — 위에서 아래."""
    found = [
        _rect(f, page)
        for f in _visible(page, QFrame)
        if f.height() <= 2 and f.width() * 2 >= page.width()
    ]
    return sorted(found, key=QRect.top)


def _row_units(dialog: SettingDialog, key: str) -> list[QWidget]:
    """탭 쪽 행마다 초점을 받는 칸 덩어리(작은 컨트롤 · 넓은 칸 · 라벨 열 버튼) — 위에서 아래."""
    units = {
        "general": [
            dialog.language,
            dialog.theme,
            dialog.animations,
            dialog.afterDownload,
            dialog.finishNotice,
        ],
        "download": [
            dialog.downloadPathRow,
            dialog.favoritesBox,
            dialog.defaultResolution,
            dialog.nameTemplateBox,
        ],
        "display": list(dialog.displayChecks.values()),
        "account": [dialog.nidaut, dialog.nidses, dialog.helpButton],
        "advanced": [
            dialog.verboseLog,
            dialog.logsFolder,
            dialog.settingsFolder,
            dialog.resetButton,
            dialog.versionBox,
            dialog.diagnosticsCopy,
        ],
    }[key]
    return sorted(units, key=lambda w: w.mapTo(dialog.page[key], QPoint(0, 0)).y())


def _headers(page: QWidget) -> list[QLabel]:
    """보이는 묶음 머리글(QLabel#settingsGroupHeader) — 위에서 아래."""
    found = [w for w in _visible(page, QLabel) if w.objectName() == "settingsGroupHeader"]
    return sorted(found, key=QWidget.y)


def _pixel(image: QImage, x: int, y: int) -> QColor:
    ratio = image.devicePixelRatio()
    return image.pixelColor(int(x * ratio), int(y * ratio))


def _apart(one: QColor, other: QColor) -> int:
    """두 색의 세 채널 차의 합."""
    return (
        abs(one.red() - other.red())
        + abs(one.green() - other.green())
        + abs(one.blue() - other.blue())
    )


def _gap(colour: QColor, token: str) -> int:
    return _apart(colour, QColor(theme.current_tokens()[token]))


# ================================================================ 작은 컨트롤 · 행


def _small_control_edges(dialog: SettingDialog) -> tuple[set[int], set[int]]:
    """탭 셋의 (작은 컨트롤 오른쪽 끝 x 집합, 탭 쪽 폭 집합)."""
    edges: set[int] = set()
    widths: set[int] = set()
    for key in RULE_TABS:
        page = _page(dialog, key)
        controls = _small_controls(page)
        assert controls, f"{key}: 전제 — 작은 컨트롤이 있다"
        edges |= {_rect(w, page).right() + 1 for w in controls}
        widths.add(page.width())
    return edges, widths


@pytest.mark.parametrize("code", CODES)
def test_small_controls_share_the_page_right_edge_below_the_cap(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """탭 쪽 폭이 584 아래면 작은 컨트롤 오른쪽 끝이 모두 탭 쪽 오른쪽 끝 - 12 한 값이어야 한다.

    ko · en, 최소폭, 탭 셋 -> 작은 컨트롤 오른쪽 끝 x 집합 = {탭 쪽 폭 - 12}
    """
    edges, widths = _small_control_edges(opened(code))
    assert len(widths) == 1 and max(widths) < WINDOW_CAP, f"전제 — {sorted(widths)} < {WINDOW_CAP}"
    want = {width - OUTER for width in widths}
    assert edges == want, f"오른쪽 끝 {sorted(edges)} ≠ {sorted(want)}"


@pytest.mark.parametrize("code", CODES)
def test_small_controls_end_at_the_cap_when_resized_past_the_window_cap(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """창을 최대 폭보다 넓게 요청하면 탭 쪽 폭이 584, 작은 컨트롤 오른쪽 끝이 모두 572여야 한다.

    ko · en, 최소폭 + 480 요청, 탭 셋 -> 탭 쪽 폭 집합 = {584}, 작은 컨트롤 오른쪽 끝 x 집합 = {584 - 12}
    """
    dialog = opened(code)
    _resize_past_the_cap(dialog)
    edges, widths = _small_control_edges(dialog)
    assert widths == {WINDOW_CAP}, f"탭 쪽 폭 {sorted(widths)}"
    assert edges == {WINDOW_CAP - OUTER}, f"오른쪽 끝 {sorted(edges)}"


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
def test_single_line_rows_are_48_high(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """묶음의 한 줄 행이 48 간격으로 쌓이고 첫 컨트롤이 머리글 아래끝에서 8 아래여야 한다.

    ko · en, 일반 「앱」(언어 · 테마 · 애니메이션) · 화면 체크박스 둘 · 계정 입력 칸 둘
    -> 첫 위끝 - 머리글 아래끝 = 8, 이웃 위끝 차 = 48. 언어 행은 딸린 안내 줄이 있어
    언어 ↔ 테마 위끝 차 = 48 + 4 + 안내 줄 높이(#649)
    """
    dialog = opened(code)
    general = _page(dialog, "general")
    note = dialog.languageNote
    assert note.isVisible(), "전제: 언어 안내 줄이 보인다"
    tops = [_rect(w, general).top() for w in (dialog.language, dialog.theme, dialog.animations)]
    assert tops[1] - tops[0] == ROW + ATTACHED_GAP + note.height(), f"언어 ↔ 테마 {tops}"
    assert tops[2] - tops[1] == ROW, f"테마 ↔ 애니메이션 {tops}"
    first = tops[0] - (_rect(_headers(general)[0], general).bottom() + 1)
    assert first == PAD, f"general: 머리글 ↔ 첫 컨트롤 {first}"
    for key, widgets in (
        ("display", list(dialog.displayChecks.values())),
        ("account", [dialog.nidaut, dialog.nidses]),
    ):
        page = _page(dialog, key)
        count = len(widgets)
        tops = [_rect(w, page).top() for w in widgets]
        header = _rect(_headers(page)[0], page)
        first = tops[0] - (header.bottom() + 1)
        assert first == PAD, f"{key}: 머리글 ↔ 첫 컨트롤 {first}"
        assert [b - a for a, b in zip(tops, tops[1:])] == [ROW] * (count - 1), f"{key}: {tops}"


@pytest.mark.parametrize("code", CODES)
def test_controls_keep_eight_from_neighbour_rows_and_headers(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """행마다 초점을 받는 칸 덩어리와 가로로 겹치는 다른 행 덩어리 · 머리글 사이가 8 이상이어야 한다.

    ko · en, 다섯 탭 -> 칸 덩어리(선택 칸 · 체크박스 · 입력 칸 · 경로 줄 · 즐겨찾기 · 버튼) 위아래 끝 ↔
    다른 덩어리 · 머리글 위아래 끝 ≥ 8
    """
    dialog = opened(code)
    near = []
    for key in TAB_KEYS:
        page = _page(dialog, key)
        units = [(w.objectName(), _rect(w, page)) for w in _row_units(dialog, key)]
        others = units + [(h.text(), _rect(h, page)) for h in _headers(page)]
        for name, box in units:
            for other, rect in others:
                if other == name or rect.right() < box.left() or rect.left() > box.right():
                    continue
                gap = (
                    rect.top() - (box.bottom() + 1)
                    if rect.top() > box.bottom()
                    else box.top() - (rect.bottom() + 1)
                )
                if gap < PAD:
                    near.append((key, name, other, gap))
    assert near == []


@pytest.mark.parametrize("code", CODES)
def test_no_rule_lines_between_rows(opened: Callable[[str, int], SettingDialog], code: str) -> None:
    """다섯 탭 어디에도 행 사이 구분선 위젯이 없어야 한다.

    ko · en, 다섯 탭 -> 보이는 가로 선 꼴 QFrame 0개 · objectName settingsRowLine 위젯 0개
    """
    dialog = opened(code)
    found = {key: _lines(_page(dialog, key)) for key in TAB_KEYS}
    assert {key: rects for key, rects in found.items() if rects} == {}
    assert dialog.findChildren(QFrame, "settingsRowLine") == []


def test_group_headers_have_no_bottom_line(
    opened: Callable[[str, int], SettingDialog],
) -> None:
    """묶음 머리글의 네 변과 글자 없는 열이 모두 창 바탕색이어야 한다 — 어느 변에도 선이 없다.

    ko, 다크, 다섯 탭 머리글 일곱, 맨 위 · 맨 아래 줄 전체와 오른쪽 끝 두 열의 모든 줄
    -> #1b1c1f(정확히 같은 색. 왼쪽 선은 맨 위 · 맨 아래 줄의 왼쪽 끝에 걸린다)
    """
    dialog = opened("ko_KR")
    for key in TAB_KEYS:
        page = _page(dialog, key)
        image = dialog.grab().toImage()
        headers = _headers(page)
        assert headers, f"{key}: 전제 — 머리글이 있다"
        for header in headers:
            rect = _rect(header, dialog)
            rows = [
                (x, y)
                for y in (rect.top(), rect.bottom())
                for x in range(rect.left(), rect.right() + 1)
            ]
            columns = [
                (x, y)
                for x in (rect.right() - 1, rect.right())
                for y in range(rect.top(), rect.bottom() + 1)
            ]
            seen = {_pixel(image, x, y).name() for x, y in rows + columns}
            assert seen == {GROUND["dark"]}, f"{header.text()}: {seen}"


# ================================================================ 같은 폭 · 넓은 칸


@pytest.mark.parametrize("code", CODES)
def test_choice_fields_in_a_tab_share_one_width(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """일반 탭의 선택 칸 셋(언어 · 테마 · 다운로드 후 동작) 폭이 같아야 한다.

    ko · en, 최소폭 -> language.width = theme.width = afterDownload.width
    """
    dialog = opened(code)
    page = _page(dialog, "general")
    combos = (dialog.language, dialog.theme, dialog.afterDownload)
    assert all(page.isAncestorOf(combo) and combo.isVisible() for combo in combos), "전제"
    assert len({combo.width() for combo in combos}) == 1, [combo.width() for combo in combos]


@pytest.mark.parametrize("code", CODES)
def test_app_group_rows_run_language_theme_animations(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """일반 탭 「앱」 띠 안의 칸이 위에서 아래로 언어 · 테마 · 애니메이션이어야 한다.

    ko · en, 첫 띠 안의 보이는 선택 칸 · 체크박스 objectName -> [language, theme, animations]
    """
    page = _page(opened(code), "general")
    band = _rect(_bands(page)[0], page)
    inside = [w for w in _small_controls(page) if band.contains(_rect(w, page))]
    names = [w.objectName() for w in sorted(inside, key=lambda w: _rect(w, page).top())]
    assert names == ["language", "theme", "animations"]


@pytest.mark.parametrize("code", CODES)
def test_display_tab_holds_the_two_card_checks(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """화면 탭의 작은 컨트롤이 위에서 아래로 썸네일 줄이기 · 완료 · 실패 색조 둘뿐이어야 한다.

    ko · en, 보이는 선택 칸 · 체크박스 objectName -> [cardCompactThumbnail, cardStateTint]
    """
    page = _page(opened(code), "display")
    controls = sorted(_small_controls(page), key=lambda w: _rect(w, page).top())
    assert [w.objectName() for w in controls] == ["cardCompactThumbnail", "cardStateTint"]


@pytest.mark.parametrize("code", CODES)
def test_choice_fields_fit_their_longest_choice(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """선택 칸의 글 칸이 가장 긴 선택지 글 폭보다 좁지 않아야 한다.

    ko · en, 선택 칸 넷 -> 스타일 글 칸(SC_ComboBoxEditField) 폭 ≥ 선택지 글 폭 최대
    """
    dialog = opened(code)
    for key, combos in (
        ("general", (dialog.language, dialog.theme, dialog.afterDownload)),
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


@pytest.mark.parametrize("widest", [False, True])
@pytest.mark.parametrize("code", CODES)
def test_path_buttons_split_the_path_width(
    opened: Callable[[str, int], SettingDialog], code: str, widest: bool
) -> None:
    """경로 버튼 줄의 두 끝이 경로 칸 두 끝과 같고 두 버튼이 반씩이어야 한다.

    ko · en, 최소폭 · 창 최대 폭(584) -> 찾기….x = 경로.x, 기본 위치 오른쪽 = 경로 오른쪽,
    |두 버튼 폭 차| ≤ 1, 버튼 위 - 경로 아래 = 4
    """
    dialog = opened(code)
    if widest:
        _resize_past_the_cap(dialog)
        assert dialog.width() == WINDOW_CAP, f"전제 — 창 폭 {dialog.width()}"
    page = _page(dialog, "download")
    path = _rect(dialog.downloadPath, page)
    browse = _rect(dialog.downloadPathBrowse, page)
    default = _rect(dialog.downloadPathDefault, page)
    assert browse.left() == path.left()
    assert default.right() == path.right()
    assert abs(browse.width() - default.width()) <= 1
    assert browse.top() - (path.bottom() + 1) == ATTACHED


@pytest.mark.parametrize("code", CODES)
def test_path_buttons_follow_a_larger_button_font(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """「기본 위치」 버튼 글꼴만 키우면 두 경로 버튼 최소폭이 커진 버튼의 sizeHint 폭 이상이어야 한다.

    ko · en, 다운로드 탭, downloadPathDefault 글꼴 pixel 크기 × 2
    -> 찾기… · 기본 위치 minimumWidth ≥ 기본 위치 sizeHint 폭(전보다 넓음)
    """
    dialog = opened(code)
    dialog.showTab(TAB_KEYS.index("download"))
    _pump()
    default = dialog.downloadPathDefault
    before = default.sizeHint().width()
    font = QFont(default.font())
    assert font.pixelSize() > 0, "전제: 글꼴 크기가 pixel 단위"
    font.setPixelSize(font.pixelSize() * 2)
    default.setFont(font)
    _pump()
    after = default.sizeHint().width()
    assert after > before, f"전제: 글꼴을 키우면 sizeHint가 넓어짐 {before} -> {after}"
    assert dialog.downloadPathBrowse.minimumWidth() >= after
    assert default.minimumWidth() >= after


# ================================================================ 묶음 머리글


@pytest.mark.parametrize("code", CODES)
def test_group_headers_show_their_names(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """탭마다 묶음 머리글 글이 위에서 아래 차례로 정한 문구여야 한다.

    ko -> 일반 [앱, 다운로드가 끝나면] · 다운로드 [저장 위치, 새 카드 기본값] ·
    화면 [카드] · 계정 [쿠키] · 고급 [로그, 설정, 정보], en -> 영어 문구
    """
    dialog = opened(code)
    shown = {key: [h.text() for h in _headers(_page(dialog, key))] for key in TAB_KEYS}
    assert shown == HEADERS[code]


@pytest.mark.parametrize("code", CODES)
def test_group_headers_are_16_px_bold(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """묶음 머리글 글꼴이 16px 굵게여야 한다.

    ko · en, 다섯 탭 머리글 아홉 -> font pixelSize 16 · bold
    """
    dialog = opened(code)
    for key in TAB_KEYS:
        for header in _headers(_page(dialog, key)):
            assert header.font().pixelSize() == HEADER_PX, header.text()
            assert header.font().bold(), header.text()


def _ink_left(widget: QLabel) -> int:
    """위젯 그림에서 글자가 처음 나오는 x(위젯 좌표) — 왼쪽 위 pixel과 가장 먼 색의 반 이상 다른 첫 열.

    획이 얇거나 서브픽셀로 그리면 text 색 그대로인 pixel이 없을 수 있어 색 자체를 찾지 않는다.
    """
    image = widget.grab().toImage()
    ground = _pixel(image, 0, 0)
    columns = [
        max(_apart(_pixel(image, x, y), ground) for y in range(widget.height()))
        for x in range(widget.width())
    ]
    ink = max(columns)
    assert ink > SLACK, f"{widget.text()}: 글자가 없다"
    return next(x for x, gap in enumerate(columns) if gap * 2 >= ink)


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
def test_option_name_text_starts_on_the_header_text_line(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """머리글 아래 옵션명 글자 시작 x가 머리글 글자 시작 x와 2px 안이어야 한다.

    ko · en, 다섯 탭 -> |옵션명 글자 시작 x - 머리글 글자 시작 x| ≤ 2(첫 글자 side bearing 뺌)
    """
    dialog = opened(code)
    for key, label in (
        ("general", dialog.languageLabel),
        ("download", dialog.downloadPathLabel),
        ("display", next(iter(dialog.displayRows.values())).label),
        ("account", dialog.nidautLabel),
        ("advanced", dialog.logsFolderLabel),
    ):
        page = _page(dialog, key)
        header = _headers(page)[0]
        shift = _text_origin(label, page) - _text_origin(header, page)
        assert abs(shift) <= INK_SLACK, f"{key}: {shift}"


@pytest.mark.parametrize("code", CODES)
def test_option_names_under_a_header_start_on_the_header_left(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """옵션명 · 라벨 열 버튼 왼쪽 끝이 모두 머리글 왼쪽 끝(12)이어야 한다.

    ko · en, 다섯 탭 -> 머리글 왼쪽 끝 x(창 좌표) 집합 = 옵션명 왼쪽 끝 x 집합 = {12}
    """
    dialog = opened(code)
    labels = {
        "general": [
            dialog.languageLabel,
            dialog.themeLabel,
            dialog.animationsRow.label,
            dialog.afterDownloadLabel,
            dialog.finishNoticeRow.label,
        ],
        "download": [
            dialog.downloadPathLabel,
            dialog.favoritesLabel,
            dialog.defaultResolutionLabel,
            dialog.nameTemplateLabel,
        ],
        "display": [row.label for row in dialog.displayRows.values()],
        "account": [dialog.nidautLabel, dialog.nidsesLabel, dialog.helpButton],
        "advanced": [
            dialog.verboseLogRow.label,
            dialog.logsFolderLabel,
            dialog.settingsFolderLabel,
            dialog.resetLabel,
            dialog.versionLabel,
            dialog.diagnosticsLabel,
        ],
    }
    for key in TAB_KEYS:
        page = _page(dialog, key)
        heads = {_rect(h, dialog).left() for h in _headers(page)}
        assert heads == {OUTER}, f"{key}: 머리글 왼쪽 끝 {sorted(heads)}"
        lefts = {_rect(label, dialog).left() for label in labels[key]}
        assert lefts == {OUTER}, f"{key}: 옵션명 왼쪽 끝 {sorted(lefts)}"


@pytest.mark.parametrize("code", CODES)
def test_first_tab_starts_on_the_option_name_left(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """탭 줄 첫 탭 왼쪽 끝이 옵션명과 같은 창 왼쪽 끝 + 12여야 한다.

    ko · en, 화면 탭 -> 첫 탭 왼쪽 끝 x(창 좌표) = 첫 옵션명 왼쪽 끝 x = 12
    """
    dialog = opened(code)
    _page(dialog, "display")
    first = next(iter(dialog.displayRows.values())).label
    lefts = [_rect(w, dialog).left() for w in (dialog.tabs[TAB_KEYS[0]], first)]
    assert lefts == [OUTER, OUTER]


@pytest.mark.parametrize(
    "key, last",
    [("general", "animations"), ("download", "favoritesBox")],
)
def test_second_group_header_sits_twenty_four_below_the_first_group(
    opened: Callable[[str, int], SettingDialog], key: str, last: str
) -> None:
    """둘째 묶음 머리글 위끝이 첫 묶음 마지막 행 아래끝보다 24 아래여야 한다.

    ko, 일반 탭(마지막 행 = 애니메이션) · 다운로드 탭(마지막 행 = 즐겨찾기) -> 둘째 머리글 위 - (칸 아래 + 8) = 24
    """
    dialog = opened("ko_KR")
    page = _page(dialog, key)
    second = _rect(_headers(page)[1], page)
    field = _rect(getattr(dialog, last), page)
    assert second.top() - (field.bottom() + 1 + PAD) == GROUP_GAP


# ================================================================ 묶음 띠


def _bands(page: QWidget) -> list[QFrame]:
    """보이는 묶음 띠(QFrame#settingsBand) — 위에서 아래."""
    found = [w for w in _visible(page, QFrame) if w.objectName() == "settingsBand"]
    return sorted(found, key=QWidget.y)


def _apply_scheme(qapp: QApplication, name: str) -> None:
    """앱 스타일 · 팔레트 · 실제 QSS를 그 테마로 건다."""
    theme.set_color_scheme(name)
    qapp.setStyle(hold_style(theme.build_style()))
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))


@pytest.fixture
def schemed(qapp: QApplication, styled: None) -> Iterator[Callable[[str], None]]:
    """테마를 거는 함수 — 끝에 다크로 되돌린다(QSS는 `styled`가 비운다)."""
    yield lambda name: _apply_scheme(qapp, name)
    _apply_scheme(qapp, "dark")


@pytest.mark.parametrize("widest", [False, True])
@pytest.mark.parametrize("code", CODES)
def test_bands_run_from_window_edge_to_window_edge(
    opened: Callable[[str, int], SettingDialog], code: str, widest: bool
) -> None:
    """띠가 창 왼쪽 끝부터 오른쪽 끝까지여야 한다.

    ko · en, 최소폭 · 창 최대 폭(584), 다섯 탭 -> 띠 수 2 · 2 · 1 · 1 · 3, 띠마다 (왼쪽 끝, 폭) = (0, 창 폭)
    """
    dialog = opened(code)
    if widest:
        _resize_past_the_cap(dialog)
        assert dialog.width() == WINDOW_CAP, f"전제 — 창 폭 {dialog.width()}"
    for key in TAB_KEYS:
        bands = [_rect(band, dialog) for band in _bands(_page(dialog, key))]
        spans = [(rect.left(), rect.width()) for rect in bands]
        assert spans == [(0, dialog.width())] * BANDS[key], f"{key}: {spans}"


@pytest.mark.parametrize("code", CODES)
def test_bands_hold_their_rows_with_eight_around(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """띠 위끝 · 아래끝이 그 묶음 첫 칸 위 8 · 마지막 칸 아래 8이어야 한다.

    ko · en, 다섯 탭, 묶음마다 칸 덩어리 -> 띠 위 = 첫 칸 위 - 8, 띠 아래 = 마지막 칸 아래 + 8
    """
    dialog = opened(code)
    for key in TAB_KEYS:
        page = _page(dialog, key)
        units = [_rect(w, page) for w in _row_units(dialog, key)]
        # 머리글 사이로 묶음을 가른다
        starts = [_rect(h, page).top() for h in _headers(page)]
        groups = [
            [unit for unit in units if start < unit.top() < end]
            for start, end in zip(starts, [*starts[1:], page.height()], strict=True)
        ]
        want = [(group[0].top() - PAD, group[-1].bottom() + PAD) for group in groups]
        rects = [_rect(band, page) for band in _bands(page)]
        assert [(rect.top(), rect.bottom()) for rect in rects] == want, key


@pytest.mark.parametrize("code", CODES)
def test_group_headers_sit_outside_the_bands(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """머리글 아래끝이 그 묶음 띠 위끝과 맞닿고 어느 띠와도 겹치지 않아야 한다.

    ko · en, 다섯 탭 -> 머리글 아래 + 1 = 같은 차례 띠 위, 머리글 ∩ 띠 = 빈 사각형
    """
    dialog = opened(code)
    for key in TAB_KEYS:
        page = _page(dialog, key)
        heads = [_rect(h, page) for h in _headers(page)]
        bands = [_rect(band, page) for band in _bands(page)]
        assert [h.bottom() + 1 for h in heads] == [band.top() for band in bands], key
        assert not any(h.intersects(band) for h in heads for band in bands), key


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_band_face_and_lines_use_the_card_face_and_border(
    opened: Callable[[str, int], SettingDialog], schemed: Callable[[str], None], scheme: str
) -> None:
    """띠 면이 cardBg, 맨 위 · 맨 아래 1px 줄이 border, 띠 바로 밖이 settingsBg여야 한다.

    다크 · 라이트, ko, 다섯 탭, 왼쪽 끝(x = 0) · 행 좌우 여백 안(x = 6) · 오른쪽 끝 열
    -> 맨 위 · 맨 아래 줄 = border, 그 안쪽 줄 = cardBg, 위 1px 밖 · 아래 1px 밖 = settingsBg(정확히 같은 색)
    """
    schemed(scheme)
    dialog = opened("ko_KR")
    tokens = {name: QColor(value) for name, value in theme.current_tokens().items()}
    for key in TAB_KEYS:
        page = _page(dialog, key)
        image = dialog.grab().toImage()
        for band in _bands(page):
            rect = _rect(band, dialog)
            for x in (0, OUTER // 2, dialog.width() - 1):
                seen = [
                    _pixel(image, x, y).name()
                    for y in (
                        rect.top() - 1,
                        rect.top(),
                        rect.top() + 1,
                        rect.center().y(),
                        rect.bottom() - 1,
                        rect.bottom(),
                        rect.bottom() + 1,
                    )
                ]
                face = ("border", "cardBg", "cardBg", "cardBg", "border")
                names = ("settingsBg", *face, "settingsBg")
                assert seen == [tokens[name].name() for name in names], f"{key} x={x}: {seen}"


# ================================================================ 창 바탕


def _grounds(dialog: SettingDialog) -> dict[str, set[str]]:
    """탭마다 바탕이 보이는 자리의 색 — 왼쪽 위 귀퉁이 · 탭 줄 왼쪽 여백 · 마지막 띠 아래 · 왼쪽 아래 귀퉁이."""
    seen: dict[str, set[str]] = {}
    for key in TAB_KEYS:
        page = _page(dialog, key)
        image = dialog.grab().toImage()
        x = OUTER // 2
        spots = (
            (1, 1),
            (x, _rect(dialog.tabBar, dialog).center().y()),
            (x, _rect(_bands(page)[-1], dialog).bottom() + 2),
            (1, dialog.height() - 2),
        )
        seen[key] = {_pixel(image, *spot).name() for spot in spots}
    return seen


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_dialog_ground_is_the_bar_face_only_in_light(
    opened: Callable[[str, int], SettingDialog], schemed: Callable[[str], None], scheme: str
) -> None:
    """설정 창 바탕이 라이트면 메인 창 바 면, 다크면 창 배경과 같은 색이어야 한다.

    ko, 다섯 탭, 귀퉁이 둘 · 탭 줄 왼쪽 여백 · 마지막 띠 아래 -> 다크 #1b1c1f, 라이트 #f2f3f6(정확히 같은 색)
    """
    schemed(scheme)
    assert _grounds(opened("ko_KR")) == dict.fromkeys(TAB_KEYS, {GROUND[scheme]})


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_dialogs_over_the_settings_keep_the_window_ground(
    qtbot: QtBot,
    opened: Callable[[str, int], SettingDialog],
    schemed: Callable[[str], None],
    scheme: str,
) -> None:
    """설정 창의 자식 대화상자 바탕이 설정 창 바탕을 따르지 않고 창 배경이어야 한다.

    설정 창을 부모로 둔 QMessageBox · QInputDialog, (2, 2) pixel -> 다크 #1b1c1f, 라이트 #f9fafd
    """
    schemed(scheme)
    dialog = opened("ko_KR")
    for child in (QMessageBox(dialog), QInputDialog(dialog)):
        child.show()
        qtbot.waitExposed(child)
        _pump()
        assert child.isVisible(), "전제 — 보인다"
        seen = _pixel(child.grab().toImage(), 2, 2).name()
        child.hide()
        assert seen == WINDOW_GROUND[scheme], type(child).__name__


@pytest.mark.parametrize(("first", "then"), [("dark", "light"), ("light", "dark")])
def test_dialog_ground_follows_a_theme_switch_while_open(
    qapp: QApplication,
    opened: Callable[[str, int], SettingDialog],
    schemed: Callable[[str], None],
    first: str,
    then: str,
) -> None:
    """설정 창을 연 채 OS 테마가 바뀌면 바탕이 새 테마의 값이어야 한다.

    다크 → 라이트 · 라이트 → 다크, 같은 창, OS 신호(colorSchemeChanged) -> 바탕 = 새 테마 값,
    띠 맨 위 줄 · 면 = 새 테마의 border · cardBg
    """
    schemed(first)
    dialog = opened("ko_KR")
    assert _grounds(dialog) == dict.fromkeys(TAB_KEYS, {GROUND[first]}), "전제 — 전환 전 바탕"
    path = main_module.resource_path(theme.QSS_RELATIVE_PATH)
    slot = theme.follow_os_color_scheme(qapp, path)
    try:
        scheme = Qt.ColorScheme.Light if then == "light" else Qt.ColorScheme.Dark
        qapp.styleHints().colorSchemeChanged.emit(scheme)
        _pump()
        assert _grounds(dialog) == dict.fromkeys(TAB_KEYS, {GROUND[then]})
        tokens = {"dark": theme.DARK, "light": theme.LIGHT}[then]
        band = _rect(_bands(_page(dialog, "general"))[0], dialog)
        image = dialog.grab().toImage()
        seen = [_pixel(image, OUTER // 2, y).name() for y in (band.top(), band.top() + 1)]
        assert seen == [QColor(tokens[name]).name() for name in ("border", "cardBg")]
    finally:
        theme.unfollow_os_color_scheme(qapp, slot)


# ================================================================ 창 최대 폭


def _right_edges(dialog: SettingDialog) -> dict[str, set[int]]:
    """창 좌표의 오른쪽 끝 — 탭 셋 작은 컨트롤 · 저장 · 취소 · 탭 줄의 안쪽(좌우 여백 뺀 자리)."""
    controls: set[int] = set()
    for key in RULE_TABS:
        page = _page(dialog, key)
        controls |= {_rect(w, dialog).right() + 1 for w in _small_controls(page)}
    buttons = {_rect(b, dialog).right() for b in dialog.dialogButtonBox.buttons() if b.isVisible()}
    assert buttons, "전제 — 저장 · 취소가 보인다"
    return {
        "controls": controls,
        "buttons": {max(buttons) + 1},
        "tabs": {
            _rect(dialog.tabBar, dialog).right()
            + 1
            - dialog.tabBar.layout().contentsMargins().right()
        },
    }


def _widen_content(qtbot: QtBot, dialog: SettingDialog) -> None:
    """계정 탭 넓은 칸(NID_AUT)의 최소폭을 560 + 100으로 올려 창 최소폭이 창 최대 폭을 넘게 한다.

    계정 탭을 보인 채 올린다 — 숨은 위젯의 크기 변경은 창 레이아웃에 닿지 않는다(QWidget::updateGeometry).
    레이아웃 요청은 탭 쪽 → 쪽 묶음 → 창으로 한 단계씩 전해져 조건 대기로 기다린다.
    """
    _page(dialog, "account")
    dialog.nidaut.setMinimumWidth(CAP + 100)
    qtbot.waitUntil(lambda: dialog.minimumWidth() > WINDOW_CAP)
    _pump()


@pytest.mark.parametrize("code", CODES)
def test_window_stops_at_the_cap_width_when_resized_wider(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """창을 최대 폭보다 넓게 요청하면 창 폭이 560 + 12 × 2 = 584여야 한다.

    ko · en, 최소폭 + 480 요청 -> 창 폭 = 584, maximumWidth = 584
    """
    dialog = opened(code)
    _resize_past_the_cap(dialog)
    assert (dialog.width(), dialog.maximumWidth()) == (WINDOW_CAP, WINDOW_CAP)


@pytest.mark.parametrize("code", CODES)
def test_window_handle_carries_the_cap_width(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """창 핸들(QWindow)의 최대 폭이 584여야 한다.

    ko · en, 보인 창 -> windowHandle().maximumWidth() = 584
    """
    dialog = opened(code)
    assert dialog.windowHandle().maximumWidth() == WINDOW_CAP


@pytest.mark.parametrize("code", CODES)
def test_right_edges_line_up_at_the_cap_width(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """창이 최대 폭이면 작은 컨트롤 · 저장 · 취소 · 탭 줄 오른쪽 끝이 모두 584 - 12여야 한다.

    ko · en, 최소폭 + 480 요청, 탭 셋 -> 오른쪽 끝(창 좌표) 집합 셋 = {572}
    """
    dialog = opened(code)
    _resize_past_the_cap(dialog)
    want = {WINDOW_CAP - OUTER}
    assert _right_edges(dialog) == {"controls": want, "buttons": want, "tabs": want}


@pytest.mark.parametrize("code", CODES)
def test_minimum_width_wins_over_the_cap(
    qtbot: QtBot, opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """창 최소폭이 584보다 넓으면 창 최대 폭 · 창 핸들 최대 폭 · 넓게 요청한 창 폭이 최소폭이어야 한다.

    ko · en, NID_AUT 최소폭 660, 최소폭 + 480 요청 -> maximumWidth = 창 핸들 최대 폭 = 창 폭 = 최소폭
    """
    dialog = opened(code)
    _widen_content(qtbot, dialog)
    least = dialog.minimumWidth()
    _resize_past_the_cap(dialog)
    found = (dialog.maximumWidth(), dialog.windowHandle().maximumWidth(), dialog.width())
    assert found == (least, least, least)


@pytest.mark.parametrize("code", CODES)
def test_right_edges_line_up_when_the_minimum_wins(
    qtbot: QtBot, opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """창 최소폭이 584보다 넓어도 작은 컨트롤 · 저장 · 취소 · 탭 줄 오른쪽 끝이 창 폭 - 12여야 한다.

    ko · en, NID_AUT 최소폭 660, 최소폭 + 480 요청, 탭 셋 -> 오른쪽 끝(창 좌표) 집합 셋 = {창 폭 - 12}
    """
    dialog = opened(code)
    _widen_content(qtbot, dialog)
    _resize_past_the_cap(dialog)
    want = {dialog.width() - OUTER}
    assert _right_edges(dialog) == {"controls": want, "buttons": want, "tabs": want}


@pytest.mark.parametrize("code", CODES)
def test_height_still_grows_under_the_width_cap(
    opened: Callable[[str, int], SettingDialog], code: str
) -> None:
    """창 폭이 최대 폭에서 멈춰도 높이는 요청한 만큼 늘어나야 한다.

    ko · en, 최소폭 + 480 · 최소 높이 + 40 요청 -> 창 높이 = 최소 높이 + 40, 창 폭 = 584, 최대 높이 제한 없음
    """
    dialog = opened(code)
    least = dialog.minimumSizeHint()
    taller = least.height() + TALLER
    room = dialog.screen().availableGeometry().height()
    assert taller < room, f"전제 — 요청 높이 {taller} < 화면 높이 {room}"
    dialog.resize(least)
    _pump()
    assert dialog.height() == least.height(), "전제 — 최소 높이"
    dialog.resize(least.width() + WIDE, taller)
    _pump()
    assert (dialog.width(), dialog.height()) == (WINDOW_CAP, taller)
    assert dialog.maximumHeight() == UNLIMITED
