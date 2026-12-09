"""설정 창 레이아웃 게이트 — QFormLayout을 걷어낸 뒤(v2.9.7 S2) 살려낸 것과 행 규칙(#673)을 고정한다.

QFormLayout이 암묵적으로 해주던 것 가운데 이 화면이 실제로 쓰고 있던 것은 둘이었다
(1단계 실측 — buddy·니모닉(`&`)·행 줄바꿈은 쓰이지 않았고, 탭 순서는 생성 순서라
레이아웃과 무관하다):

  ① 필드 성장 — 남는 가로 공간은 칸 열이 전부 흡수하고 라벨 열은 넓어지지 않는다. 행 규칙(#673)부터
     넓은 칸(경로 줄 · 즐겨찾기 · 입력 칸)은 늘어나고 작은 컨트롤(선택 칸 · 버튼 하나)은 칸 열 오른쪽 끝을 따라간다.
     창 폭은 560 + 바깥 여백 12 × 2 = 584에서 멈춘다(그보다 넓게 요청해도 행 칸은 560)
  ② 라벨 정렬 — 라벨은 셀을 채우지 않고 자기 sizeHint 폭으로 왼쪽 여백 12(창 바깥 여백)에 붙는다. 세로는 행 규칙(#673)부터
     옵션명 글자 가운데 = 한 줄 컨트롤 가운데다(구 폼의 ×7/4 높이 규칙은 걷었다). 라벨 열의 도움말 버튼도
     가로 규칙은 같다

여기에 레이아웃 교체가 건드리기 쉬운 것 둘을 더 잰다:

  ③ 탭 순서 — 탭 다섯 → 고른 탭 쪽의 위젯 → 저장/취소
  ④ 창 최소 크기 — 상수가 아니라 레이아웃에서 유도된다(탭 줄과 탭 쪽 다섯 중 가장 넓은 것)

#644에서 그룹 상자 셋(쿠키 · 다운로드 · 일반)이 탭 쪽(일반 · 계정 · 고급)으로 바뀌었다. 재는 성질
①~⑤는 그대로이고, 상자 대신 탭 쪽마다 그 쪽을 보인 채 잰다(숨은 쪽은 기하가 없다).

전부 **폰트에 의존하지 않는 기하 관계**로 잰다(sizeHint·상대 위치·폭 차이만 본다). 행 높이 · 오른쪽 끝 ·
구분선 · 머리글은 tests/app/gui/test_setting_row_rules.py가 잰다.
"""

import os
import tempfile
from collections.abc import Iterator

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLayout,
    QWidget,
)

import app.theme as theme
import app.system.settings as settings
import CVDv2 as main_module
from app.views.dialog import TAB_KEYS, SettingDialog
from tests.app.gui.card_helpers import hold_style
from tests.support.settings_db import write_settings
from tests.app.gui.window_resize import resize_synced

#: 각 탭 쪽의 (라벨, 필드) 짝 — objectName. 도움말 버튼은 라벨 열에 홀로 있다.
ROWS = {
    "generalPage": [  # 체크박스 행은 test_setting_check_rows가 잰다
        ("languageLabel", "languageBox"),  # 안내 글 + 선택 칸 — 칸 열 전체(#649)
        ("themeLabel", "theme"),
        ("afterDownloadLabel", "afterDownload"),
    ],
    "downloadPage": [  # 경로 줄 · 즐겨찾기는 칸 묶음 위젯이 필드다(#646)
        ("downloadPathLabel", "downloadPathRow"),
        ("favoritesLabel", "favoritesBox"),
        ("defaultResolutionLabel", "defaultResolution"),
        ("fileNameTemplateLabel", "fileNameTemplateBox"),  # 입력 칸 · 칩 · 미리 보기(#648)
    ],
    "accountPage": [("nidautLabel", "nidaut"), ("nidsesLabel", "nidses")],
    "advancedPage": [  # #649
        ("logsFolderLabel", "logsFolder"),
        ("settingsFolderLabel", "settingsFolder"),
        ("resetSettingsLabel", "resetSettings"),
        ("versionLabel", "versionBox"),
        ("diagnosticsLabel", "diagnosticsCopy"),
    ],
}
#: 목록 첫 줄 글자에 맞추는 라벨 — `test_favorites_label_text_sits_on_the_first_row`가 잰다(#646)
LIST_LABELS = {"favoritesLabel"}
#: 칸 열 오른쪽 끝에 자기 폭으로 서는 작은 컨트롤 — 나머지 칸은 칸 열 전체(#673)
SMALL_FIELDS = {
    "afterDownload",
    "defaultResolution",
    "theme",
    "logsFolder",
    "settingsFolder",
    "resetSettings",
    "diagnosticsCopy",
}
#: 두 줄 칸 — 옵션명은 첫 줄(경로 글 · 목록 첫 줄)에 맞춘다
TWO_LINE_FIELDS = {"downloadPathRow", "favoritesBox", "fileNameTemplateBox"}
#: 탭 쪽마다 키보드 순서 — 위에서 아래로, 라벨 열 항목(도움말)은 자기 행 차례에
TAB_ORDER = {
    "general": [
        "language",
        "theme",
        "animations",
        "afterDownload",
        "finishNotice",
    ],  # 「앱」 셋(#649) → 다운로드 후 동작 · 알림
    "download": [  # 경로 줄 버튼 둘 → 즐겨찾기 목록 → 즐겨찾기 버튼 다섯 → 기본 해상도(#646)
        "downloadPathBrowse",
        "downloadPathDefault",
        "favoriteList",
        "favoriteAdd",
        "favoriteRename",
        "favoriteUp",
        "favoriteDown",
        "favoriteRemove",
        "defaultResolution",
        "fileNameTemplate",  # 입력 칸 → 넣기 칩 여섯(#648)
        "fileNameChip_title",
        "fileNameChip_resolution",
        "fileNameChip_live_date",
        "fileNameChip_added_date",
        "fileNameChip_video_id",
        "fileNameChip_channel",
    ],
    "display": ["cardCompactThumbnail", "cardStateTint"],  # 「카드」 체크박스 둘(#649)
    "account": ["nidaut", "nidses", "helpButton"],
    "advanced": [
        "verboseLog",
        "logsFolder",
        "settingsFolder",
        "resetSettings",
        "versionCopy",
        "diagnosticsCopy",
    ],
}
TAB_BUTTONS = [f"settingsTab_{key}" for key in TAB_KEYS]  # 탭 줄 — 쪽 위젯보다 앞
CAP = 560  # 행 칸 최대 폭(px) — 오너 결정(#673)
OUTER = 12  # 창 바깥 여백(px) — 본 창 바 안쪽 여백과 같다
WINDOW_CAP = CAP + OUTER * 2  # 창 최대 폭(px) — 오너 결정(#673)
WIDEN = 240  # 넓히는 폭(px)


def _seed_config() -> None:
    write_settings(settings.default_settings())


@pytest.fixture(autouse=True)
def _apply_production_qss(qapp) -> None:
    """실제 전역 QSS·스타일을 태운다 — 라벨 높이·창 최소폭은 QSS에 좌우된다(#369).

    앞서 돈 파일이 남긴 전역 스타일에 기대지 않는다. ⚠️ function scope 유지.
    """
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))  # 참조 보관 — 이중 해제 우회 (#243)
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))


@pytest.fixture
def dialog(qapp) -> Iterator[SettingDialog]:
    _seed_config()
    dlg = SettingDialog()
    dlg.show()
    QApplication.processEvents()
    yield dlg
    dlg.close()
    dlg.deleteLater()
    QApplication.processEvents()


def _at_width(dlg: SettingDialog, extra: int) -> None:
    """창을 최소폭 + extra 로 놓고 레이아웃을 정착시킨다."""
    resize_synced(dlg, dlg.minimumSizeHint().width() + extra, dlg.height())
    QApplication.processEvents()
    assert dlg.width() == dlg.minimumSizeHint().width() + extra, "폭이 요청대로 안 잡혔다 — 전제"


def _cap_extra(dlg: SettingDialog) -> int:
    """최소폭에 더해 창 최대 폭(584)이 되는 값 — 가장 넓은 창."""
    extra = WINDOW_CAP - dlg.minimumSizeHint().width()
    assert extra > 0, f"전제 — 최소폭 {dlg.minimumSizeHint().width()} < {WINDOW_CAP}"
    return extra


def _past_cap(dlg: SettingDialog, extra: int) -> None:
    """창을 최소폭 + extra(창 최대 폭보다 넓게)로 요청하고 창 폭이 최대 폭에서 멈췄는지 본다."""
    requested = dlg.minimumSizeHint().width() + extra
    assert requested > WINDOW_CAP, f"전제 — 요청 폭 {requested} > {WINDOW_CAP}"
    resize_synced(dlg, requested, dlg.height())
    QApplication.processEvents()
    assert dlg.width() == WINDOW_CAP, f"창 폭 {dlg.width()} ≠ {WINDOW_CAP}"


def _widget(dlg: SettingDialog, name: str) -> QWidget:
    """objectName으로 찾은 위젯 — 하나뿐이어야 한다."""
    found = [w for w in dlg.findChildren(QWidget, name) if w.objectName() == name]
    assert len(found) == 1, f"{name}: {len(found)}개"
    return found[0]


def _show_page(dlg: SettingDialog, page_name: str) -> QWidget:
    """그 탭 쪽을 보이고 레이아웃을 정착시킨다 — 숨은 쪽 위젯은 기하가 없다."""
    dlg.showTab(TAB_KEYS.index(page_name.removesuffix("Page")))
    QApplication.processEvents()
    page = _widget(dlg, page_name)
    assert page.isVisible(), f"{page_name}: 전제 — 보인다"
    return page


def _right(w) -> int:
    return w.geometry().x() + w.geometry().width()


def _box_inner_right(box: QWidget) -> int:
    """탭 쪽 안에서 필드가 닿을 수 있는 오른쪽 끝 — 쪽(= 창) 폭에서 창 바깥 여백 12를 뺀 값."""
    return box.contentsRect().right() + 1 - OUTER


# ================================================================ 교체 자체


def test_no_form_layout_remains(dialog) -> None:
    """설정 창 어디에도 QFormLayout이 없다 — S2의 목적."""
    forms = [layout for layout in dialog.findChildren(QLayout) if isinstance(layout, QFormLayout)]
    assert forms == [], f"QFormLayout이 남아 있다: {[f.objectName() for f in forms]}"
    assert not isinstance(dialog.layout(), QFormLayout)


# ================================================================ ① 필드 성장


def _cap_room(dlg: SettingDialog) -> int:
    """최소폭에서 탭 쪽 폭(= 창 폭)이 상한 584까지 남긴 폭 — 이만큼 넓혀도 상한에 닿을 뿐 넘지 않는다."""
    _at_width(dlg, 0)
    page = _show_page(dlg, "generalPage")
    room = WINDOW_CAP - page.width()
    assert room > 0, f"전제 — 최소폭 탭 쪽 {page.width()} < {WINDOW_CAP}"
    return room


def test_fields_reach_the_inner_right_edge(dialog) -> None:
    """탭 쪽 폭이 584 이하면 필드 오른쪽 끝이 탭 쪽 오른쪽 끝 - 12여야 한다.

    최소폭 · 최소폭 + (584 - 최소폭 탭 쪽 폭) -> 필드 오른쪽 끝 = 탭 쪽 오른쪽 끝 - 12
    """
    room = _cap_room(dialog)
    for extra in (0, room):
        _at_width(dialog, extra)
        for box_name, rows in ROWS.items():
            box = _show_page(dialog, box_name)
            for _, field_name in rows:
                field = _widget(dialog, field_name)
                assert _right(field) == _box_inner_right(box), (
                    f"{field_name}: 오른쪽 끝 {_right(field)} ≠ 상자 안쪽 끝 {_box_inner_right(box)} (extra={extra})"
                )


def test_fields_end_at_the_cap_when_resized_past_the_window_cap(dialog) -> None:
    """창을 최대 폭보다 넓게 요청하면 탭 쪽 폭이 584, 필드 오른쪽 끝이 572여야 한다.

    최소폭 + (584 - 최소폭 탭 쪽 폭) + 240 요청 -> 창 폭 = 탭 쪽 폭 = 584, 필드 오른쪽 끝(탭 쪽 좌표) = 572
    """
    room = _cap_room(dialog)
    _past_cap(dialog, room + WIDEN)
    for box_name, rows in ROWS.items():
        box = _show_page(dialog, box_name)
        assert box.width() == WINDOW_CAP, f"{box_name}: 탭 쪽 폭 {box.width()}"
        for _, field_name in rows:
            field = _widget(dialog, field_name)
            right = field.mapTo(box, field.rect().topRight()).x() + 1
            assert right == WINDOW_CAP - OUTER, f"{field_name}: 오른쪽 끝 {right}"


def _row_geometry(dlg: SettingDialog) -> dict[str, tuple[int, int]]:
    """ROWS 라벨 · 필드의 (x, 폭)."""
    found = {}
    for box_name, rows in ROWS.items():
        _show_page(dlg, box_name)
        for pair in rows:
            for name in pair:
                geometry = _widget(dlg, name).geometry()
                found[name] = (geometry.x(), geometry.width())
    return found


def test_extra_width_goes_to_wide_fields_and_moves_small_ones(dialog) -> None:
    """상한 아래로 넓히면 넓은 칸은 늘어난 만큼 넓어지고 작은 컨트롤은 그만큼 오른쪽으로 옮겨져야 한다.

    창 폭 최소 → 최소 + (584 - 최소폭 탭 쪽 폭) = room -> 라벨 x · 폭 그대로, 넓은 칸 x 그대로 · 폭 +room,
    작은 컨트롤 폭 그대로 · x +room
    """
    room = _cap_room(dialog)
    narrow = _row_geometry(dialog)
    _at_width(dialog, room)
    _assert_shifted(dialog, narrow, room)


def test_width_past_the_cap_leaves_the_rows_alone(dialog) -> None:
    """창 최대 폭을 넘겨 요청하면 라벨 · 넓은 칸 · 작은 컨트롤 기하가 상한에서 멈춰야 한다.

    창 폭 최소 → 최소 + room + 240 요청(창 폭 584) -> 라벨 그대로, 넓은 칸 폭 +room,
    작은 컨트롤 x +room(+240만큼은 늘지 않음)
    """
    room = _cap_room(dialog)
    narrow = _row_geometry(dialog)
    _past_cap(dialog, room + WIDEN)
    _assert_shifted(dialog, narrow, room)


def _assert_shifted(dlg: SettingDialog, narrow: dict[str, tuple[int, int]], shift: int) -> None:
    """라벨은 최소폭 기하 그대로, 넓은 칸은 폭 +shift, 작은 컨트롤은 x +shift인지 단언한다."""
    for box_name, rows in ROWS.items():
        _show_page(dlg, box_name)
        for label_name, field_name in rows:
            label, field = _widget(dlg, label_name), _widget(dlg, field_name)
            assert (label.geometry().x(), label.geometry().width()) == narrow[label_name], (
                f"{label_name}: 창을 넓혔더니 라벨이 움직였다/넓어졌다"
            )
            x, width = narrow[field_name]
            expected = (x + shift, width) if field_name in SMALL_FIELDS else (x, width + shift)
            actual = (field.geometry().x(), field.geometry().width())
            assert actual == expected, f"{field_name}: (x, 폭) {actual} ≠ {expected}"


# ================================================================ ② 라벨 정렬


def test_labels_hug_their_size_hint_on_the_left(dialog) -> None:
    """라벨은 열 폭이 아니라 자기 sizeHint 폭이고, 상자 왼쪽 끝 + 12에 붙는다."""
    _at_width(dialog, _cap_extra(dialog))
    for box_name, rows in ROWS.items():
        box = _show_page(dialog, box_name)
        left = box.contentsRect().left() + OUTER
        for label_name, _ in rows:
            label = _widget(dialog, label_name)
            assert label.geometry().x() == left, f"{label_name}: 왼쪽 끝이 상자 안쪽 끝과 다르다"
            assert label.geometry().width() == label.sizeHint().width(), (
                f"{label_name}: 폭 {label.geometry().width()} ≠ sizeHint {label.sizeHint().width()} — 셀 폭으로 늘어났다"
            )


def test_option_names_sit_on_their_control_line(dialog) -> None:
    """한 줄 행의 옵션명 세로 가운데가 같은 행 컨트롤 세로 가운데와 같아야 한다.

    창 폭 584(최대), 탭 쪽마다 한 줄 행(두 줄 칸 · 즐겨찾기 제외)
    -> 라벨 가운데 y(탭 쪽 좌표) = 칸 가운데 y, 라벨 · 칸 위끝이 같은 행 안
    """
    _at_width(dialog, _cap_extra(dialog))
    for box_name, rows in ROWS.items():
        page = _show_page(dialog, box_name)
        for label_name, field_name in rows:
            if label_name in LIST_LABELS or field_name in TWO_LINE_FIELDS:
                continue
            label, field = _widget(dialog, label_name), _widget(dialog, field_name)
            label_y = label.mapTo(page, label.rect().topLeft()).y() + label.height() / 2
            field_y = field.mapTo(page, field.rect().topLeft()).y() + field.height() / 2
            assert label_y == field_y, f"{label_name}: 가운데 {label_y} ≠ {field_name} {field_y}"


def test_help_button_sits_in_the_label_column_at_hint_width(dialog) -> None:
    """도움말 버튼은 라벨 열에 있고, 열이 더 넓어도 자기 sizeHint 폭을 지킨다."""
    _at_width(dialog, 0)
    _show_page(dialog, "accountPage")
    help_button = _widget(dialog, "helpButton")
    assert help_button.geometry().x() == _widget(dialog, "nidautLabel").geometry().x()
    assert help_button.geometry().width() == help_button.sizeHint().width()


def test_rows_in_a_box_share_columns(dialog) -> None:
    """같은 탭 쪽의 행은 라벨 왼쪽 x와 칸 오른쪽 끝 x를 공유해야 한다.

    창 폭 584(최대), 행이 둘 이상인 탭 쪽 -> 라벨 x 한 값 · 칸 오른쪽 끝(탭 쪽 좌표) 한 값
    """
    _at_width(dialog, _cap_extra(dialog))
    for box_name, rows in ROWS.items():
        if len(rows) < 2:
            continue
        page = _show_page(dialog, box_name)
        label_x = {
            _widget(dialog, label).mapTo(page, _widget(dialog, label).rect().topLeft()).x()
            for label, _ in rows
        }
        field_right = {
            _widget(dialog, field).mapTo(page, _widget(dialog, field).rect().topRight()).x()
            for _, field in rows
        }
        assert len(label_x) == 1 and len(field_right) == 1, (label_x, field_right)


# ================================================================ ③ 탭 순서


@pytest.mark.parametrize("key", TAB_KEYS)
def test_tab_order_runs_tabs_then_the_page_then_save_cancel(dialog, key: str) -> None:
    """Tab 은 탭 다섯 → 고른 탭 쪽의 칸(위에서 아래로) → 저장/취소 순이다.

    일반: 언어 → 테마 → 애니메이션 → 다운로드 후 동작, 화면: 썸네일 줄이기 → 색조, 계정: 쿠키 두 칸 → 도움말,
    고급: 로그 폴더, 다운로드: 찾기… → 기본 위치 → 즐겨찾기 목록 → 버튼 다섯 → 기본 해상도 →
    파일명 템플릿 → 넣기 칩 여섯
    """
    dialog.showTab(TAB_KEYS.index(key))
    QApplication.processEvents()
    chain = []
    cursor = dialog
    # 초점 차례는 창 안 위젯 전부를 한 번씩 돈다(초점을 받지 않는 것도) — 위젯 수 + 1이면 처음으로 돌아온다
    for _ in range(len(dialog.findChildren(QWidget)) + 1):
        cursor = cursor.nextInFocusChain()
        if cursor is dialog:
            break
        if cursor.focusPolicy() != Qt.FocusPolicy.NoFocus and cursor.isVisibleTo(dialog):
            chain.append(cursor)
    assert cursor is dialog, "전제 — 초점 차례를 한 바퀴 돌았다"
    expected = TAB_BUTTONS + TAB_ORDER[key]
    names = [w.objectName() for w in chain[: len(expected)]]
    assert names == expected, f"탭 순서: {names}"
    button_box = _widget(dialog, "dialogButtonBox")
    assert isinstance(button_box, QDialogButtonBox)
    tail = chain[len(expected) :]
    assert tail and all(w.parent() is button_box for w in tail), "저장/취소가 맨 뒤여야 한다"
    assert {w.text() for w in tail} == {b.text() for b in button_box.buttons()}


# ================================================================ ④ 창 최소 크기


def test_minimum_width_is_derived_from_the_tab_row_and_the_widest_page(dialog) -> None:
    """창 최소폭은 상수가 아니라 탭 줄 · 탭 쪽 다섯 중 가장 넓은 것이다.

    탭 줄 폭 = 탭 sizeHint 폭 합 + 탭 사이 간격(레이아웃 간격 × 4) + 좌우 여백 12 × 2 — 테스트가 따로 더한다.
    탭 쪽은 좌우 여백까지 담고 창 레이아웃 좌우 여백은 0이다(#673)
    """
    outer = dialog.layout().contentsMargins()
    tabs = [_widget(dialog, name) for name in TAB_BUTTONS]
    row = sum(tab.sizeHint().width() for tab in tabs)
    row += dialog.tabBar.layout().spacing() * (len(tabs) - 1) + 2 * OUTER
    pages = [_widget(dialog, f"{key}Page").minimumSizeHint().width() for key in TAB_KEYS]
    widest = max(row, *pages)
    assert dialog.minimumSizeHint().width() == widest + outer.left() + outer.right()
    assert dialog.minimumSize().width() == dialog.minimumSizeHint().width(), (
        "표시 직후 창은 최소 크기에서 시작한다"
    )


# ================================================================ ⑤ 남는 세로 공간


def _rows_top_left(dlg: SettingDialog) -> dict[str, int]:
    """탭 쪽마다 행에 놓인 위젯(라벨·필드·도움말)의 쪽 기준 y — 행이 어디 붙어 있는지."""
    result = {}
    for box_name, rows in ROWS.items():
        box = _show_page(dlg, box_name)
        names = [name for pair in rows for name in pair]
        if box_name == "accountPage":
            names.append("helpButton")
        for name in names:
            result[name] = _widget(dlg, name).mapTo(box, _widget(dlg, name).rect().topLeft()).y()
    return result


def test_extra_height_stays_below_the_rows(dialog) -> None:
    """창을 세로로 키우면 남는 공간은 각 상자의 행 **아래**에 남고 행은 움직이지 않는다.

    구 QFormLayout의 동작이다. 격자는 늘어날 수 있는 행이 없으면 남는 공간을 행 앞·사이·
    뒤에 나눠 뿌려서(qGeomCalc) 행 하나짜리 상자는 행이 가운데로 내려오고 행 둘은
    벌어진다 — 쿠키 상자만 3행째 스페이서가 공간을 흡수해 홀로 상단에 남아, 상자마다
    정렬이 달라 보였다(오너 실기 확인). 폰트 무의존 — sizeHint 높이 때의 y와 같은지만 본다.

    기준은 **최소 높이가 아니라 sizeHint 높이**다. 라벨 sizeHint(×7/4)가 필드보다 높은
    글꼴에서는 행의 sizeHint가 최소 높이보다 커서, 최소 높이에서는 행이 눌려 있다가
    창이 커지면 먼저 제 sizeHint까지 펴진다(구 폼의 `min(행 높이, ×7/4)` 규칙 그대로).
    그 몇 px은 이 게이트가 재려는 것이 아니다 — sizeHint에서 시작하면 그 단계가 없다.
    """
    resize_synced(dialog, dialog.sizeHint())
    QApplication.processEvents()
    at_hint = _rows_top_left(dialog)
    box_heights = {name: _show_page(dialog, name).height() for name in ROWS}

    resize_synced(dialog, dialog.sizeHint().width(), dialog.sizeHint().height() + 240)
    QApplication.processEvents()
    for name in ROWS:
        assert _show_page(dialog, name).height() > box_heights[name], (
            f"{name}: 탭 쪽이 같이 안 늘어났다 — 전제"
        )
    after = _rows_top_left(dialog)
    moved = {name: (y, after[name]) for name, y in at_hint.items() if after[name] != y}
    assert moved == {}, f"창을 키웠더니 행이 움직였다 (이름: sizeHint 높이 y → 키운 뒤 y): {moved}"


# ================================================================ ⑥ 다운로드 탭 두 줄 행의 글자 줄(#646)

TEXT_LINE_TOLERANCE = 1  # 라벨 · 칸 글자 가운데의 세로 차이 허용(px) — 정수 기하의 반올림 몫


def _page_rect(widget: QWidget, page: QWidget) -> QRect:
    """위젯 사각형을 탭 쪽 좌표로 옮긴다."""
    return QRect(widget.mapTo(page, widget.rect().topLeft()), widget.size())


def _text_center_y(label: QLabel, page: QWidget) -> float:
    """세로 가운데 정렬 라벨의 글자 가운데 — 글자가 그려지는 자리(contentsRect)의 가운데, 쪽 좌표."""
    assert label.isVisible(), f"{label.objectName()}: 전제 — 보인다"
    assert label.alignment() & Qt.AlignmentFlag.AlignVCenter, (
        f"{label.objectName()}: 전제 — 세로 가운데"
    )
    area = label.contentsRect()
    top = label.mapTo(page, area.topLeft()).y()
    return top + area.height() / 2


def test_default_path_text_sits_on_the_label_line(dialog) -> None:
    """기본 저장 위치 경로 글자가 라벨 글자와 같은 높이여야 한다.

    다운로드 탭, 창 폭 최소 · 584(최대)
    -> |라벨 글자 가운데 y - 경로 글자 가운데 y| <= 1, 경로 높이 = 라벨 높이
    """
    for extra in (0, _cap_extra(dialog)):
        _at_width(dialog, extra)
        page = _show_page(dialog, "downloadPage")
        label, path = _widget(dialog, "downloadPathLabel"), _widget(dialog, "downloadPath")
        gap = abs(_text_center_y(label, page) - _text_center_y(path, page))
        assert gap <= TEXT_LINE_TOLERANCE, f"+{extra}: 라벨 · 경로 글자 가운데 차이 {gap}px"
        assert path.height() == label.height(), (
            f"+{extra}: 경로 높이 {path.height()} ≠ 라벨 높이 {label.height()}"
        )


@pytest.mark.parametrize("count", [0, 3])
def test_favorites_label_text_sits_on_the_first_row(qapp, count: int) -> None:
    """즐겨찾기 라벨 글자가 목록 첫 줄(빈 목록이면 안내 글) 글자와 같은 높이여야 한다.

    즐겨찾기 0개 · 3개, 창 폭 최소 · 584(최대)
    -> |라벨 글자 가운데 y - 첫 줄 별칭(안내 글) 글자 가운데 y| <= 1
    """
    values = settings.default_settings()
    values["favoritePaths"] = [
        {"name": f"폴더 {n}", "path": os.path.join(tempfile.gettempdir(), f"fav{n}")}
        for n in range(count)
    ]
    write_settings(values)
    dlg = SettingDialog()
    dlg.show()
    QApplication.processEvents()
    try:
        for extra in (0, _cap_extra(dlg)):
            _at_width(dlg, extra)
            page = _show_page(dlg, "downloadPage")
            favorites = dlg.favoriteList
            first = favorites.row(0).nameLabel if count else favorites.emptyLabel
            gap = abs(
                _text_center_y(_widget(dlg, "favoritesLabel"), page) - _text_center_y(first, page)
            )
            assert gap <= TEXT_LINE_TOLERANCE, f"+{extra}: 라벨 · 첫 줄 글자 가운데 차이 {gap}px"
    finally:
        dlg.hide()
        dlg.deleteLater()
        QApplication.processEvents()


def test_favorites_label_size_stays_the_same_when_asked_again(dialog) -> None:
    """즐겨찾기 라벨에 크기를 거듭 물어도 높이 · 위 여백이 처음 물은 값과 같아야 한다.

    다운로드 탭, sizeHint 5번 -> (높이, 위 여백) 5번 모두 같음
    """
    _show_page(dialog, "downloadPage")
    label = _widget(dialog, "favoritesLabel")
    seen = []
    for _ in range(5):
        height = label.sizeHint().height()
        seen.append((height, label.contentsMargins().top()))
    assert len(set(seen)) == 1, f"물을 때마다 바뀜: {seen}"
