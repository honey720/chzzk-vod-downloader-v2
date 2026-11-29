"""설정 창 — 다섯 탭(일반 · 다운로드 · 화면 · 계정 · 고급) · 바뀐 값 저장 · 취소 · 닫기 확인 (#644)."""

import sys

import app.theme as theme
from app.system import settings
from app.viewmodels import card_display
from app.viewmodels.path_gates import normalize_path
from app.viewmodels.save_location import favorite_problem, folder_name, system_download_path
from app.widgets.choice_combo import ChoiceCombo
from app.widgets.eliding_label import PathLabel
from app.widgets.favorite_list import NO_SELECTION, FavoriteList
from app.widgets.focus_ring import watch_dialog_buttons
from app.widgets.header_controls import CHIP_GAP, FilterChip
from app.widgets.tip_bubble import close_floats_if_left, install_tips
from app.widgets.widget import path_display_parts
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import (
    QCloseEvent,
    QDesktopServices,
    QGuiApplication,
    QKeySequence,
    QMouseEvent,
    QShortcut,
)
from PySide6.QtCore import (
    QEvent,
    QKeyCombination,
    QMetaObject,
    QObject,
    QPoint,
    QRect,
    QSize,
    Qt,
    QUrl,
)


# 라벨 열 / 필드 열 — 구 QFormLayout의 LabelRole / FieldRole 자리
_LABEL_COLUMN = 0
_FIELD_COLUMN = 1
# 구 QFormLayout이 라벨에 적용하던 정렬 — 가로는 왼쪽(Fusion의 SH_FormLayoutLabelAlignment),
# 세로는 **행 상단**. 정렬을 주면 라벨 위젯은 셀을 채우지 않고 자기 sizeHint 크기로 줄어
# 왼쪽 위에 붙는다. 세로 위치가 구 폼과 같아지려면 sizeHint **높이**도 구 폼 규칙이어야
# 한다 — 그것은 `_FormLabel`이 낸다.
_LABEL_ALIGNMENT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop

TAB_KEYS = (
    "general",
    "download",
    "display",
    "account",
    "advanced",
)  # 탭 차례 — 탭 버튼 · 쪽 이름의 머리
# 화면 탭 체크박스의 설정 키 — 위에서 아래 차례(설계 §14.3). 체크박스 objectName도 이 키다
DISPLAY_KEYS = (
    card_display.STATE_TINT_KEY,
    card_display.COMPACT_THUMBNAIL_KEY,
    card_display.ANIMATIONS_KEY,
)
CLOSE_SAVE = "save"  # 닫기 확인 — 저장하고 닫는다
CLOSE_DISCARD = "discard"  # 닫기 확인 — 저장하지 않고 닫는다
CLOSE_BACK = "back"  # 닫기 확인 — 닫지 않고 설정 창으로 돌아간다(기본 · Esc)


def _physical_ctrl() -> Qt.KeyboardModifier:
    """키보드의 Control 키가 Qt에서 내는 수정자 — macOS는 Meta다(Qt Ctrl은 Command 키)."""
    if sys.platform == "darwin" and not QApplication.testAttribute(
        Qt.ApplicationAttribute.AA_MacDontSwapCtrlAndMeta
    ):
        return Qt.KeyboardModifier.MetaModifier
    return Qt.KeyboardModifier.ControlModifier


def _tab_switch_keys(standard: QKeySequence.StandardKey) -> list[QKeySequence]:
    """탭 넘기기 키 — 표준 키의 OS 키 전부 + Control+Tab(다음) · Control+Shift+Tab(앞)을 돌려준다.

    `standard`는 NextChild 또는 PreviousChild다. 두 가지를 더한다(오너 실기 2026-11-27, #644):

    - 실제 키보드로 Ctrl+Shift+Tab을 누르면 단축키 후보는 OS 키 매퍼가 물리 키 Tab으로 만든
      `Ctrl+Shift+Tab`이다. 표준 키 PreviousChild는 `Ctrl+Shift+Backtab`이라 맞지 않아 앞 탭 키가 듣지 않았다
    - macOS 표준 키는 Command 기준(Cmd+Shift+[ · ] · Cmd+Tab)이고 Cmd+Tab은 OS가 앱 전환에 쓴다. macOS
      탭 창이 쓰는 Control+Tab · Control+Shift+Tab은 Qt에서 Meta라 표준 키에 없다

    `QKeySequence(표준 키)`는 첫 키만 담으므로 `keyBindings`로 전부 받는다.
    """
    ctrl = _physical_ctrl()
    keys = QKeySequence.keyBindings(standard)
    if standard == QKeySequence.StandardKey.PreviousChild:
        extra = [
            (ctrl | Qt.KeyboardModifier.ShiftModifier, key)
            for key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)
        ]
    else:
        extra = [(ctrl, Qt.Key.Key_Tab)]
    for modifiers, key in extra:
        sequence = QKeySequence(QKeyCombination(modifiers, key))
        if sequence not in keys:
            keys.append(sequence)
    return keys


def _first_tab_stop(page: QWidget) -> QWidget | None:
    """그 쪽 안에서 Tab 순서가 가장 앞인 위젯 — Tab 키가 멈출 수 있는 보이고 켜진 것만, 없으면 None.

    창의 포커스 사슬(`nextInFocusChain`)을 쪽에서부터 한 바퀴 돈다. Tab이 멈추는 조건은 Qt와 같다 —
    OS 설정이 모든 컨트롤 Tab이 아니면(macOS 「키보드 탐색」 꺼짐) `StrongFocus`인 위젯만 멈춘다(#659).
    """
    allControls = (
        QGuiApplication.styleHints().tabFocusBehavior() == Qt.TabFocusBehavior.TabFocusAllControls
    )
    flag = Qt.FocusPolicy.TabFocus if allControls else Qt.FocusPolicy.StrongFocus
    widget = page.nextInFocusChain()
    while widget is not page:
        if (
            page.isAncestorOf(widget)
            and widget.isVisible()
            and widget.isEnabled()
            and (widget.focusPolicy() & flag) == flag
        ):
            return widget
        widget = widget.nextInFocusChain()
    return None


class _FormLabel(QLabel):
    """구 QFormLayout이 라벨에 주던 높이를 sizeHint로 내는 라벨 (v2.9.7 S2 후속).

    QFormLayout은 라벨을 행 상단에 놓되 높이를 `min(행 높이, 라벨 sizeHint 높이 × 7/4)`로
    준다(qformlayout.cpp `arrangeWidgets` — 세로로 안 늘어나는 라벨의 `qMin(height,
    qMin(label->sizeHint.height() * 7 / 4, label->maxSize.height()))`). 글자는 그 높이
    안에서 가운데 그려지므로, 격자에서 라벨을 sizeHint 그대로(15px) 상단에 붙이면
    글자가 5px 위로, AlignVCenter로 두면 2px 아래로 어긋난다(실측·오너 실기 확인).
    sizeHint 높이를 같은 규칙(×7/4)으로 내면 `_LABEL_ALIGNMENT`(왼쪽·상단)와 합쳐
    구 폼과 같은 자리에 같은 높이로 놓인다. 행 높이 상한은 두지 않는다 — 이 화면의
    필드(29px)는 전부 그보다 높아 상한이 걸리지 않고, 폰트가 바뀌어도 비율이라 같이 간다.
    """

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(hint.width(), hint.height() * 7 // 4)


class _ListFormLabel(_FormLabel):
    """글자 가운데를 목록 첫 줄 글자 가운데에 맞추는 폼 라벨 — 즐겨찾기 행 (#646).

    목록은 테두리 · 안쪽 여백 · 줄 위 여백만큼 첫 줄 글자가 칸 위쪽 끝보다 아래에 온다. 다른 행처럼
    칸 위쪽 끝에 붙이면 라벨 글자가 첫 줄 글자보다 위에 뜬다(오너 실기). 모자란 만큼을 위 여백으로 둔다 —
    여백은 글자가 그려지는 자리(contentsRect) 밖이라 폼 규칙(×7/4) 높이 안의 가운데 정렬은 그대로다.
    여백은 레이아웃이 sizeHint를 물을 때마다 목록에 다시 묻는다 — 글꼴 · QSS가 바뀌어도 따라간다.
    """

    def __init__(self, parent: QWidget, anchor: FavoriteList) -> None:
        super().__init__(parent)
        self._anchor = anchor

    def _topInset(self) -> int:
        """목록 첫 줄 글자 가운데까지 모자란 높이 — 지금 위 여백과 상관없이 같은 값이다.

        `QLabel.sizeHint`의 높이에는 지금 위 여백이 들어 있다. 그 여백을 빼고 글자 높이로 가운데를 내야
        부를 때마다 여백이 바뀌지 않는다 — 빼지 않으면 여백이 레이아웃이 크기를 묻는 횟수에 따라 오간다.
        """
        text_height = QLabel.sizeHint(self).height() - self.contentsMargins().top()
        own_center = text_height * 7 // 8  # 폼 규칙 높이(×7/4)의 가운데
        return max(self._anchor.firstLineCenter() - own_center, 0)

    def sizeHint(self) -> QSize:
        inset = self._topInset()
        if self.contentsMargins().top() != inset:
            self.setContentsMargins(0, inset, 0, 0)
        hint = QLabel.sizeHint(self)
        text_height = hint.height() - inset
        return QSize(hint.width(), text_height * 7 // 4 + inset)


class _RowHeightPathLabel(PathLabel):
    """높이를 같은 행 폼 라벨의 높이와 같게 내는 경로 라벨 — 기본 저장 위치 줄 (#646).

    경로는 두 줄(경로 · 버튼)의 위 줄이다. 글자 높이 그대로면 경로 글자가 행 위쪽에 붙고, 폼 라벨 글자는
    ×7/4 높이의 가운데에 와서 둘의 글자 줄이 어긋난다(오너 실기). 높이를 라벨과 같게 두면 둘 다 행 위쪽
    끝에서 같은 높이 안의 가운데에 그려져 기준선이 같다.
    """

    def __init__(self, parent: QWidget, match: QLabel) -> None:
        super().__init__(parent)
        self._match = match

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(hint.width(), max(hint.height(), self._match.sizeHint().height()))

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(hint.width(), max(hint.height(), self._match.sizeHint().height()))


class _RowCheck(QCheckBox):
    """높이를 같은 행 폼 라벨 · 선택 칸 가운데 높은 쪽과 같게 내는 글 없는 체크박스 — 설정 창 체크박스 행 (#673).

    옵션명은 라벨 열의 폼 라벨이고 이 체크박스는 칸 열에 상자만 있다. 높이를 라벨과 같게 두면 상자(위젯 세로
    가운데)가 옵션명 글자(폼 규칙 높이의 가운데)와 같은 줄에 선다. 선택 칸보다 낮으면 행이 다른 탭 행보다 촘촘하다.

    선택 칸은 다른 탭에 있어 QSS를 받아 높이가 바뀌어도 이 격자는 모른다 — 선택 칸의 polish · 스타일 · 글꼴이
    바뀌면 크기를 다시 묻게 한다(빼면 영어 행이 선택 칸보다 2px 낮게 남는다 — offscreen 실측).
    """

    _FIELD_EVENTS = (QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.FontChange)

    def __init__(self, parent: QWidget, label: QLabel, field: QWidget) -> None:
        super().__init__(parent)
        self._label = label
        self._field = field
        field.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._field and event.type() in self._FIELD_EVENTS:
            self.updateGeometry()
        return False

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        height = max(
            hint.height(), self._label.sizeHint().height(), self._field.sizeHint().height()
        )
        return QSize(hint.width(), height)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()


class _CheckRow(QWidget):
    """설정 창 체크박스 한 행 — 옵션명 라벨 · 체크박스 · 행 띠를 맡는다 (#673).

    배치: 옵션명은 라벨 열의 폼 라벨, 체크박스는 칸 열 왼쪽 끝(상자 왼쪽 = 선택 칸 왼쪽 끝과 같은 세로선)이다.
    이 위젯은 두 열에 걸쳐 그 위에 놓이는 투명한 누름 자리다 — 크기 힌트가 0이라 열 폭 · 행 높이에 보태지 않는다.

    마우스: 행 어디를 눌러도(라벨 · 상자 · 둘 사이) 체크가 바뀐다. 누름 자리가 위에 있어 체크박스는 마우스를 직접
    받지 않는다 — 호버(`WA_UnderMouse`) · 눌림(`setDown`)을 이 위젯이 체크박스에 옮기고, 놓으면 `click()`한다.
    라벨에서 상자로 포인터가 옮겨 가도 이 위젯 하나 안이라 들어옴 · 나감이 생기지 않는다(띠가 깜빡이지 않는다).

    띠: 라벨 왼쪽 선 · 칸 오른쪽 선 바깥으로 `BAND_PAD`씩 나간다 — 탭 쪽 밖이라 쪽의 자식이면 잘린다. 그래서 띠는
    대화상자의 자식(`QFrame#settingsCheckBand`)이고 탭 쪽 아래에 깔리며, 이 위젯이 움직이거나 보일 때 자리를 따라간다.
    호버 = 면 `rowHoverBg`, 키보드 초점(`keyFocus`) = 가장자리 강조색 1px(탭 칩 초점 규칙). 모양은 전역 QSS가 칠한다.

    체크박스가 꺼지면 라벨도 꺼져 글자가 textDisabled가 된다. 체크박스 `accessibleName`은 옵션명이다(`setText`).
    """

    BAND_PAD = 6  # 띠가 라벨 왼쪽 · 칸 오른쪽 선 바깥으로 나가는 폭(px) — 창 바깥 여백(12) 안

    def __init__(self, page: QWidget, dialog: QWidget, field: QWidget, key: str) -> None:
        super().__init__(page)
        self.setObjectName(f"{key}Row")
        self._dialog = dialog
        self.label = _FormLabel(page)
        self.label.setObjectName(f"{key}Label")
        self.label.setProperty("role", "checkLabel")
        self.check = _RowCheck(page, self.label, field)
        self.check.setObjectName(key)
        self.label.setBuddy(self.check)
        self.raise_()  # 라벨 · 체크박스 위 — 마우스는 이 위젯이 받는다
        self.band = QFrame(dialog)
        self.band.setObjectName("settingsCheckBand")
        self.band.setProperty("hover", False)
        self.band.setProperty("keyFocus", False)
        self.band.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.band.hide()
        self.check.installEventFilter(self)
        self._pages = page.parentWidget()
        if self._pages is not None:
            self._pages.installEventFilter(self)

    def place(self, grid: QGridLayout, row: int) -> None:
        """격자의 그 행에 라벨 · 체크박스 · 누름 자리를 넣는다."""
        grid.addWidget(self.label, row, _LABEL_COLUMN, _LABEL_ALIGNMENT)
        grid.addWidget(self.check, row, _FIELD_COLUMN, Qt.AlignmentFlag.AlignLeft)
        grid.addWidget(self, row, _LABEL_COLUMN, 1, 2)

    def setText(self, text: str) -> None:
        """옵션명 — 라벨 글과 체크박스 accessibleName(글 없는 체크박스의 이름)."""
        self.label.setText(text)
        self.check.setAccessibleName(text)

    def sizeHint(self) -> QSize:
        return QSize(0, 0)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)

    # ---- 띠 ----

    def _setBand(self, name: str, on: bool) -> None:
        if self.band.property(name) is not on:
            self.band.setProperty(name, on)
            theme.repolish(self.band)

    def _placeBand(self) -> None:
        """띠를 이 위젯 사각형 + 좌우 BAND_PAD 자리(대화상자 좌표)에 둔다 — 숨은 쪽이면 숨긴다."""
        if not self.isVisible():
            self.band.hide()
            return
        top_left = self.mapTo(self._dialog, QPoint(-self.BAND_PAD, 0))
        self.band.setGeometry(
            QRect(top_left, QSize(self.width() + 2 * self.BAND_PAD, self.height()))
        )
        self.band.lower()
        self.band.show()

    def _refreshFocus(self) -> None:
        self._setBand("keyFocus", self.check.hasFocus() and self.check.property("keyFocus") is True)

    def _setHover(self, on: bool) -> None:
        on = on and self.check.isEnabled()
        self._setBand("hover", on)
        if self.check.testAttribute(Qt.WidgetAttribute.WA_UnderMouse) is not on:
            self.check.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, on)
            self.check.update()

    def event(self, event: QEvent) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide):
            self._placeBand()
        elif kind == QEvent.Type.Enter:
            self._setHover(True)
        elif kind == QEvent.Type.Leave:
            self._setHover(False)
        return super().event(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if watched is self.check:
            if kind in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
                self._refreshFocus()
            elif kind == QEvent.Type.DynamicPropertyChange:
                if event.propertyName().data() == b"keyFocus":
                    self._refreshFocus()
            elif kind == QEvent.Type.EnabledChange:
                self.label.setEnabled(self.check.isEnabled())
                self._setHover(self.underMouse())
        elif watched is self._pages and kind in (QEvent.Type.Move, QEvent.Type.Resize):
            self._placeBand()
        return False

    # ---- 마우스 ----

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self.check.isEnabled():
            event.ignore()
            return
        self.check.setFocus(Qt.FocusReason.MouseFocusReason)
        self.check.setDown(True)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton and self.check.isEnabled():
            self.check.setDown(self.rect().contains(event.position().toPoint()))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self.check.isDown():
            event.ignore()
            return
        self.check.setDown(False)
        self.check.click()


def _label_field_grid(page: QWidget, object_name: str) -> QGridLayout:
    """탭 쪽 안의 「라벨 열 + 필드 열」 격자를 만든다 (v2.9.7 S2 — QFormLayout 대체).

    QFormLayout이 암묵적으로 해주던 것 가운데 이 화면이 실제로 쓰고 있던 둘을
    명시적으로 재현한다(1단계 실측 — 그 밖의 buddy·니모닉·행 줄바꿈은 쓰이지
    않았다):

    - **필드 성장**(FieldGrowthPolicy.AllNonFixedFieldsGrow): 남는 가로 공간은
      필드 열이 전부 흡수하고 라벨 열은 가장 넓은 라벨의 sizeHint 폭에 머문다
      → 열 stretch 0/1.
    - **라벨 정렬**(가로 왼쪽 + 세로 상단): 각 addWidget에 `_LABEL_ALIGNMENT`를
      준다 — 격자는 정렬을 주지 않으면 라벨을 셀 폭으로 늘리고, 세로 정렬을
      가운데로 주면 구 폼보다 라벨이 내려앉는다.

    간격은 주지 않는다 — QFormLayout과 QGridLayout 모두 스타일의 PM_Layout* 기본값을 쓰므로
    그대로 두어야 같은 값(Fusion 6/9)이 나온다. 여백은 0이다 — 탭 쪽의 바깥 여백은 창 레이아웃이
    맡는다(#644 — 탭 줄 왼쪽 끝과 칸 왼쪽 끝이 같은 선).

    행을 다 넣은 뒤 `_pin_rows_to_top()`을 불러야 한다 — 세 번째로 살려야 했던
    암묵 동작(남는 세로 공간의 행선지)은 그쪽이 맡는다.
    """
    grid = QGridLayout(page)
    grid.setObjectName(object_name)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setColumnStretch(_LABEL_COLUMN, 0)
    grid.setColumnStretch(_FIELD_COLUMN, 1)
    return grid


def _pin_rows_to_top(grid: QGridLayout) -> None:
    """남는 세로 공간을 행 아래 빈 행 하나에 몰아, 행들이 구 QFormLayout처럼 상단에 붙게 한다.

    창을 최소 높이보다 키우면 탭 쪽이 세로로 늘어나는데, QGridLayout은 늘어날 수 있는 행이
    없으면 남는 공간을 **행 앞·사이·뒤에 나눠 뿌린다**(qlayoutengine.cpp `qGeomCalc` — 모든
    항목이 최대 크기에 닿으면 남는 공간을 `count + 2` 등분해 첫 행 앞에 한 몫, 행 사이마다 한
    몫, 끝에 두 몫). 행 하나짜리 쪽은 행이 가운데로 내려오고, 행 둘은 벌어진다. 구 QFormLayout은
    남는 공간을 전부 마지막 행 뒤에 두어 행들이 상단에 머물렀다(실측·오너 실기 확인).

    빈 꼬리 행에 stretch 1을 주면 남는 공간은 그 행이 전부 가져가고 실제 행들은
    자기 sizeHint 높이로 위에서부터 쌓인다. 빈 행은 sizeHint·최소 크기에 아무것도
    보태지 않으므로(빈 행에는 행 간격도 붙지 않는다) 창 최소 크기와 최소 높이에서의
    배치는 이 호출 전과 같다.
    """
    grid.setRowStretch(grid.rowCount(), 1)


class SettingDialog(QDialog):
    """설정 창 — 탭 다섯 · 바뀐 값이 있을 때만 켜지는 저장 · 늘 켜진 취소 · 닫기 확인 (#644).

    탭 줄은 헤더바 상태 필터 칩과 같은 부품(`FilterChip`, `role="filter"`)이고 모양은 전역 QSS
    `QFrame#settingsTabs`가 칠한다. 탭을 누르면 아래 쪽(`QStackedWidget`)이 바뀐다. 항목 자리:
    일반 = 언어 · 다운로드 후 동작, 다운로드 = 기본 저장 위치 · 즐겨찾기 · 기본 해상도(#646), 화면 = 완료 ·
    실패 색조 · 썸네일 줄이기 · 부드러운 애니메이션(#645), 계정 = 쿠키 두 칸 · 도움말, 고급 = 로그 폴더.

    다운로드 탭의 즐겨찾기는 헤더 저장 위치 메뉴와 같은 설정 `favoritePaths`이고 검증도 같은 함수
    (`favorite_problem`)다. 더하기 · 별칭 · 위 · 아래 · 지우기는 창이 든 사본만 바꾸고 저장할 때 쓴다.

    저장 · 취소: 창을 열 때 칸 값을 키마다 적어 두고(`_initial`), 지금 칸 값과 다른 키가 있을 때만 저장을
    켠다. 취소는 늘 켜져 있다 — 바뀐 값이 없으면 그냥 닫고, 있으면 버리고 닫는다(오너 2026-11-27).
    저장(버튼 · Ctrl+S · `accept`)은 바뀐 키만 `update_settings`로 한 번에 쓰고 닫는다 — 창을 연 뒤
    다른 곳이 바꾼 키를 되돌리지 않는다(#519). 취소(버튼 · Esc · `reject`)는 아무것도 쓰지
    않고 닫는다. 바뀐 값이 있는 채로 창을 닫으면(제목 줄 ✕ · `close`) 확인 대화상자를 띄운다 — 저장 /
    저장 안 함 / 돌아가기, 기본은 돌아가기.

    ⚠️ objectName 넷(`nidaut`·`nidses`·`afterDownload`·`language`)은 계약 게이트
    (tests/app/gui/test_setting_dialog_contract.py)의 일부다. 번역 컨텍스트는 클래스 이름
    (`SettingDialog`)이라 클래스 이름 · 원문을 바꾸면 `.ts` 항목이 바뀐다(`.qm` 재컴파일 = rc 대상).
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        self.worker = None
        self.closePrompt: QMessageBox | None = (
            None  # 열린 닫기 확인 대화상자(테스트가 버튼을 누른다)
        )

        self.setupUi(self)
        self.setupDynamicUi()
        self._initial = self.values()  # 창을 열 때의 칸 값 — 바뀐 키는 이것과 비교한다
        self._connectChanges()
        self._refreshButtons()
        self._keyFocus = watch_dialog_buttons(self)  # 키보드 초점에만 버튼 테두리(#622)
        # 툴팁은 모두 말풍선으로 뜬다 — 카드 편집 창과 같다(#629). 지금은 버튼 툴팁만 있어 바로 뜬다
        install_tips(self)

    def setupUi(self, dialog: QDialog) -> None:
        """위젯·레이아웃 조립 — 탭 줄 · 탭 쪽 다섯 · 버튼 상자 차례(키보드 초점 차례도 같다)."""
        if not dialog.objectName():
            dialog.setObjectName("SettingDialog")
        dialog.resize(400, 350)
        self.settingLayout = QVBoxLayout(dialog)
        self.settingLayout.setObjectName("settingLayout")
        margin = theme.METRICS["outerMargin"]  # 창 바깥 여백 — 본 창 바 안쪽 여백과 같다
        self.settingLayout.setContentsMargins(margin, margin, margin, margin)

        # ---- 탭 줄 ----
        self.tabBar = QFrame(dialog)
        self.tabBar.setObjectName("settingsTabs")
        tabLayout = QHBoxLayout(self.tabBar)
        tabLayout.setContentsMargins(0, 0, 0, 0)
        tabLayout.setSpacing(CHIP_GAP)
        self.tabGroup = QButtonGroup(dialog)
        self.tabGroup.setExclusive(True)
        self.tabs: dict[str, FilterChip] = {}
        for index, key in enumerate(TAB_KEYS):
            tab = FilterChip(self.tabBar)
            tab.setObjectName(f"settingsTab_{key}")
            tab.setProperty("role", "filter")
            tab.setCheckable(True)
            tab.setCursor(Qt.CursorShape.PointingHandCursor)
            tab.setFixedHeight(theme.METRICS["barControl"])
            # 초점을 받아도 기본 버튼이 되지 않는다 — 탭에서 친 Enter는 저장(기본 버튼)이다(Windows 속성 창과 같다)
            tab.setAutoDefault(False)
            self.tabGroup.addButton(tab, index)
            tabLayout.addWidget(tab)
            self.tabs[key] = tab
        tabLayout.addStretch(1)
        self.settingLayout.addWidget(self.tabBar)

        self.pages = QStackedWidget(dialog)
        self.pages.setObjectName("settingsPages")
        self.page: dict[str, QWidget] = {}
        for key in TAB_KEYS:
            page = QWidget(self.pages)
            page.setObjectName(f"{key}Page")
            self.pages.addWidget(page)
            self.page[key] = page

        # ---- 일반 ----
        general = self.page["general"]
        self.generalGridLayout = _label_field_grid(general, "generalGridLayout")
        self.languageLabel = _FormLabel(general)
        self.languageLabel.setObjectName("languageLabel")
        self.generalGridLayout.addWidget(self.languageLabel, 0, _LABEL_COLUMN, _LABEL_ALIGNMENT)
        self.language = ChoiceCombo(general)
        self.language.setObjectName("language")
        self.generalGridLayout.addWidget(self.language, 0, _FIELD_COLUMN)
        self.afterDownloadLabel = _FormLabel(general)
        self.afterDownloadLabel.setObjectName("afterDownloadLabel")
        self.generalGridLayout.addWidget(
            self.afterDownloadLabel, 1, _LABEL_COLUMN, _LABEL_ALIGNMENT
        )
        self.afterDownload = ChoiceCombo(general)
        self.afterDownload.setObjectName("afterDownload")
        self.generalGridLayout.addWidget(self.afterDownload, 1, _FIELD_COLUMN)
        _pin_rows_to_top(self.generalGridLayout)

        # ---- 다운로드 — 기본 저장 위치 · 즐겨찾기 · 기본 해상도(#646, 설계 §14.3) ----
        download = self.page["download"]
        self.downloadGridLayout = _label_field_grid(download, "downloadGridLayout")
        self.downloadPathLabel = _FormLabel(download)
        self.downloadPathLabel.setObjectName("downloadPathLabel")
        self.downloadGridLayout.addWidget(
            self.downloadPathLabel, 0, _LABEL_COLUMN, _LABEL_ALIGNMENT
        )
        # 경로 줄 — 카드 편집 창의 저장 위치 줄과 같은 부품(경로 · 찾기… · 기본 위치). 경로가 위 줄 전체를
        # 쓰고 버튼은 아래 줄이다 — 한 줄이면 창 최소폭에서 경로가 「/…」만 남는다(offscreen 스크린샷).
        # 경로 줄은 라벨과 같은 높이라 글자 기준선이 라벨과 같고, 버튼 줄 왼쪽 끝은 경로 글자 왼쪽 끝이다.
        # 두 줄 사이 간격은 레이아웃 기본 세로 간격 — 격자의 행 사이 간격과 같은 스타일 값이다
        self.downloadPathRow = QWidget(download)
        self.downloadPathRow.setObjectName("downloadPathRow")
        pathRow = QVBoxLayout(self.downloadPathRow)
        pathRow.setContentsMargins(0, 0, 0, 0)
        self.downloadPath = _RowHeightPathLabel(self.downloadPathRow, self.downloadPathLabel)
        self.downloadPath.setObjectName("downloadPath")
        self.downloadPathBrowse = QPushButton(self.downloadPathRow)
        self.downloadPathBrowse.setObjectName("downloadPathBrowse")
        self.downloadPathDefault = QPushButton(self.downloadPathRow)
        self.downloadPathDefault.setObjectName("downloadPathDefault")
        pathButtons = QHBoxLayout()
        pathButtons.setContentsMargins(0, 0, 0, 0)
        pathButtons.addWidget(self.downloadPathBrowse)
        pathButtons.addWidget(self.downloadPathDefault)
        pathButtons.addStretch(1)
        pathRow.addWidget(self.downloadPath)
        pathRow.addLayout(pathButtons)
        self.downloadGridLayout.addWidget(self.downloadPathRow, 0, _FIELD_COLUMN)
        # 즐겨찾기 — 목록 | 버튼 다섯(더하기 · 별칭 · 위 · 아래 · 지우기). 끌기 없음(설계 §14.6)
        self.favoritesBox = QWidget(download)
        self.favoritesBox.setObjectName("favoritesBox")
        favoritesRow = QHBoxLayout(self.favoritesBox)
        favoritesRow.setContentsMargins(0, 0, 0, 0)
        self.favoriteList = FavoriteList(self.favoritesBox)
        # 라벨 글자는 목록 첫 줄 글자 높이에 맞춘다
        self.favoritesLabel = _ListFormLabel(download, self.favoriteList)
        self.favoritesLabel.setObjectName("favoritesLabel")
        self.downloadGridLayout.addWidget(self.favoritesLabel, 1, _LABEL_COLUMN, _LABEL_ALIGNMENT)
        favoritesRow.addWidget(self.favoriteList, 1)
        favoriteButtons = QVBoxLayout()
        favoriteButtons.setContentsMargins(0, 0, 0, 0)
        self.favoriteButtons: dict[str, QPushButton] = {}
        for name in (
            "favoriteAdd",
            "favoriteRename",
            "favoriteUp",
            "favoriteDown",
            "favoriteRemove",
        ):
            button = QPushButton(self.favoritesBox)
            button.setObjectName(name)
            favoriteButtons.addWidget(button)
            self.favoriteButtons[name] = button
        favoriteButtons.addStretch(1)
        favoritesRow.addLayout(favoriteButtons)
        self.downloadGridLayout.addWidget(self.favoritesBox, 1, _FIELD_COLUMN)
        self.defaultResolutionLabel = _FormLabel(download)
        self.defaultResolutionLabel.setObjectName("defaultResolutionLabel")
        self.downloadGridLayout.addWidget(
            self.defaultResolutionLabel, 2, _LABEL_COLUMN, _LABEL_ALIGNMENT
        )
        self.defaultResolution = ChoiceCombo(download)
        self.defaultResolution.setObjectName("defaultResolution")
        self.downloadGridLayout.addWidget(self.defaultResolution, 2, _FIELD_COLUMN)
        _pin_rows_to_top(self.downloadGridLayout)

        # ---- 화면 — 체크박스 셋(#645, 설계 §14.3). 옵션명은 라벨 열, 상자는 칸 열 왼쪽 끝(#673) ----
        # 행 높이는 일반 탭 선택 칸(언어)보다 낮지 않다 — 탭을 오가도 행 간격이 같다
        display = self.page["display"]
        self.displayGridLayout = _label_field_grid(display, "displayGridLayout")
        self.displayRows: dict[str, _CheckRow] = {}
        self.displayChecks: dict[str, QCheckBox] = {}
        for row, key in enumerate(DISPLAY_KEYS):
            check_row = _CheckRow(display, dialog, self.language, key)
            check_row.place(self.displayGridLayout, row)
            self.displayRows[key] = check_row
            self.displayChecks[key] = check_row.check
        _pin_rows_to_top(self.displayGridLayout)

        # ---- 계정 ----
        account = self.page["account"]
        self.accountGridLayout = _label_field_grid(account, "accountGridLayout")
        self.nidautLabel = _FormLabel(account)
        self.nidautLabel.setObjectName("nidautLabel")
        self.accountGridLayout.addWidget(self.nidautLabel, 0, _LABEL_COLUMN, _LABEL_ALIGNMENT)
        self.nidaut = QLineEdit(account)
        self.nidaut.setObjectName("nidaut")
        self.nidaut.setClearButtonEnabled(True)
        self.accountGridLayout.addWidget(self.nidaut, 0, _FIELD_COLUMN)
        self.nidsesLabel = _FormLabel(account)
        self.nidsesLabel.setObjectName("nidsesLabel")
        self.accountGridLayout.addWidget(self.nidsesLabel, 1, _LABEL_COLUMN, _LABEL_ALIGNMENT)
        self.nidses = QLineEdit(account)
        self.nidses.setObjectName("nidses")
        self.nidses.setClearButtonEnabled(True)
        self.accountGridLayout.addWidget(self.nidses, 1, _FIELD_COLUMN)
        self.helpButton = QPushButton(account)
        self.helpButton.setObjectName("helpButton")
        # 도움말 버튼은 구 폼의 라벨 자리(라벨 열)에 있었다 — 자리와 정렬을 그대로 둔다
        self.accountGridLayout.addWidget(self.helpButton, 2, _LABEL_COLUMN, _LABEL_ALIGNMENT)
        self.cookieSpacer = QSpacerItem(
            0, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        self.accountGridLayout.addItem(self.cookieSpacer, 2, _FIELD_COLUMN)
        _pin_rows_to_top(self.accountGridLayout)

        # ---- 고급 ----
        advanced = self.page["advanced"]
        self.advancedGridLayout = _label_field_grid(advanced, "advancedGridLayout")
        self.logsFolderLabel = _FormLabel(advanced)
        self.logsFolderLabel.setObjectName("logsFolderLabel")
        self.advancedGridLayout.addWidget(self.logsFolderLabel, 0, _LABEL_COLUMN, _LABEL_ALIGNMENT)
        self.logsFolder = QPushButton(advanced)
        self.logsFolder.setObjectName("logsFolder")
        self.advancedGridLayout.addWidget(self.logsFolder, 0, _FIELD_COLUMN)
        _pin_rows_to_top(self.advancedGridLayout)

        self.settingLayout.addWidget(self.pages, 1)

        # ---- 저장 / 취소 ----
        # 버튼 차례는 Qt 버튼 상자가 OS 관례로 정한다(설계 §12.1). 저장이 주 동작(채움 색 규칙)
        self.dialogButtonBox = QDialogButtonBox(dialog)
        self.dialogButtonBox.setObjectName("dialogButtonBox")
        self.dialogButtonBox.setStandardButtons(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Save
        )
        self.saveButton = self.dialogButtonBox.button(QDialogButtonBox.StandardButton.Save)
        self.cancelButton = self.dialogButtonBox.button(QDialogButtonBox.StandardButton.Cancel)
        # 버튼 상자가 만들며 이미 스타일을 입혔다 — 속성을 바꾼 뒤 다시 입힌다
        self.saveButton.setProperty("role", "primary")
        theme.repolish(self.saveButton)
        # Enter는 저장(옛 OK와 같다). 꺼져 있으면 버튼 상자가 기본 버튼으로 고르지 않으므로 직접 건다 —
        # 꺼진 기본 버튼은 Enter에 눌리지 않는다
        self.saveButton.setDefault(True)
        self.settingLayout.addWidget(self.dialogButtonBox)

        self.retranslateUi(dialog)
        self.dialogButtonBox.accepted.connect(dialog.accept)
        self.dialogButtonBox.rejected.connect(dialog.reject)
        self.tabGroup.idClicked.connect(self.showTab)
        # Ctrl+S 저장(macOS Cmd+S). 바뀐 값이 없으면 저장 버튼처럼 아무 일도 하지 않는다
        self.saveShortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Save), dialog)
        self.saveShortcut.activated.connect(self._onSaveShortcut)
        # 탭 넘기기 — Control+Tab · Control+Shift+Tab과 OS 표준 키 전부
        self.nextTabShortcut = QShortcut(dialog)
        self.nextTabShortcut.setKeys(_tab_switch_keys(QKeySequence.StandardKey.NextChild))
        self.nextTabShortcut.activated.connect(self._nextTab)
        self.prevTabShortcut = QShortcut(dialog)
        self.prevTabShortcut.setKeys(_tab_switch_keys(QKeySequence.StandardKey.PreviousChild))
        self.prevTabShortcut.activated.connect(self._previousTab)
        QMetaObject.connectSlotsByName(dialog)
        self.showTab(0)
        self._fitTabs()
        # 창을 열 때 초점은 고른 탭이다. 정하지 않으면 QDialog가 첫 초점 위젯이 버튼(탭)인 것을 보고 초점을
        # 기본 버튼(저장)으로 옮긴다(QDialog::setVisible) — 그러면 Tab 차례가 저장에서 시작한다
        self.tabs[TAB_KEYS[0]].setFocus()

    def retranslateUi(self, dialog: QDialog) -> None:
        """표시 문자열 — 탭 이름 다섯 · 칸 라벨 · 버튼(번역 컨텍스트 SettingDialog)."""
        dialog.setWindowTitle(self.tr("Settings"))
        names = self.tabNames()
        for key, tab in self.tabs.items():
            tab.setText(names[key])
        self.nidautLabel.setText(self.tr("NID_AUT"))
        self.nidsesLabel.setText(self.tr("NID_SES"))
        self.helpButton.setText(self.tr("Help"))
        self.afterDownloadLabel.setText(self.tr("After Download"))
        self.languageLabel.setText(self.tr("Language"))
        self.logsFolderLabel.setText(self.tr("Logs Folder"))
        self.downloadPathLabel.setText(self.tr("Default save location"))
        self.downloadPathBrowse.setText(self.tr("Browse…"))
        self.downloadPathDefault.setText(self.tr("Default location"))
        self.downloadPathDefault.setToolTip(self.tr("Use the system Downloads folder"))
        self.favoritesLabel.setText(self.tr("Favorites"))
        self.favoriteList.setEmptyText(self.tr("No favorites"))
        favorite_texts = {
            "favoriteAdd": self.tr("Add…"),
            "favoriteRename": self.tr("Rename…"),
            "favoriteUp": self.tr("Move up"),
            "favoriteDown": self.tr("Move down"),
            "favoriteRemove": self.tr("Remove"),
        }
        for name, button in self.favoriteButtons.items():
            button.setText(favorite_texts[name])
        self.defaultResolutionLabel.setText(self.tr("Default resolution"))
        display_texts = {
            card_display.STATE_TINT_KEY: self.tr("Tint finished and failed cards"),
            card_display.COMPACT_THUMBNAIL_KEY: self.tr("Smaller thumbnails"),
            card_display.ANIMATIONS_KEY: self.tr("Smooth animations"),
        }
        for key, check_row in self.displayRows.items():
            check_row.setText(display_texts[key])
        self.logsFolder.setText(self.tr("Open"))

    def tabNames(self) -> dict[str, str]:
        """탭 키 → 보이는 탭 이름(번역). 영어 이름은 짧은 쪽(Download · Display)이다(#644)."""
        return {
            "general": self.tr("General"),
            "download": self.tr("Download"),
            "display": self.tr("Display"),
            "account": self.tr("Account"),
            "advanced": self.tr("Advanced"),
        }

    def _fitTabs(self) -> None:
        """탭마다 이름이 들어가는 폭을 고정한다 — 탭 줄 폭이 창 최소폭을 정하고 창이 넓어도 탭은 늘지 않는다.

        고른 탭 · 고르지 않은 탭의 글 굵기가 같아 sizeHint가 고름에 따라 바뀌지 않는다. 글꼴 · 번역이
        바뀌면 다시 부른다(헤더바 `FilterChips.applyWidth`와 같은 방식).
        """
        for tab in self.tabs.values():
            tab.ensurePolished()
            tab.setFixedWidth(tab.sizeHint().width())

    def showTab(self, index: int) -> None:
        """그 차례의 탭을 고르고 아래 쪽을 바꾼다 — 탭 누름 · Ctrl+Tab이 부른다."""
        self.tabs[TAB_KEYS[index]].setChecked(True)
        self.pages.setCurrentIndex(index)

    def currentTab(self) -> str:
        """지금 고른 탭의 키."""
        return TAB_KEYS[self.pages.currentIndex()]

    def _nextTab(self) -> None:
        """다음 탭으로 — 끝에서 처음으로 돈다(Ctrl+Tab)."""
        self._switchTab(1)

    def _previousTab(self) -> None:
        """앞 탭으로 — 처음에서 끝으로 돈다(Ctrl+Shift+Tab)."""
        self._switchTab(-1)

    def _switchTab(self, step: int) -> None:
        """탭 넘기기 키로 탭을 `step`만큼 넘기고 키보드 포커스를 새 탭으로 옮긴다(#659).

        포커스가 탭 버튼에 있었으면 새 탭 버튼으로, 옛 탭 쪽 칸에 있었으면 새 탭 쪽의 첫 Tab 순서
        위젯으로 옮긴다. 새 탭 쪽에 그런 위젯이 없으면 새 탭 버튼으로 옮긴다. 옮기지 않으면 탭 버튼
        포커스는 옛 탭에 남고, 칸 포커스는 `QStackedWidget`이 넘긴 자리(칸이 없는 탭이면 탭 쪽 위젯
        자체 — 보이는 표시가 없다)로 간다. 키로 옮긴 포커스라 까닭은 단축키다 — focus ring이 그려진다.
        포커스가 그 밖(저장 · 취소 버튼)에 있으면 옮기지 않는다. 마우스 누름(`showTab`)은 이 함수를
        거치지 않는다.

        쪽을 바꾸기 전에 포커스를 새 탭 버튼에 먼저 둔다 — 칸 포커스를 쥔 채 쪽을 바꾸면
        `QStackedWidget`이 새 쪽 첫 위젯에 다른 까닭으로 포커스를 먼저 주고, 이미 포커스를 쥔 위젯에
        `setFocus`를 다시 불러도 까닭이 바뀌지 않아 focus ring이 그려지지 않는다.
        """
        focused = QApplication.focusWidget()
        onTab = focused in self.tabs.values()
        inPage = focused is not None and self.pages.currentWidget().isAncestorOf(focused)
        index = (self.pages.currentIndex() + step) % len(TAB_KEYS)
        tab = self.tabs[TAB_KEYS[index]]
        if onTab or inPage:
            tab.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.showTab(index)
        if inPage:
            target = _first_tab_stop(self.pages.currentWidget())
            if target is not None:
                target.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def setupDynamicUi(self) -> None:
        """칸에 선택지를 채우고 저장된 값으로 맞춘다 — 창을 열 때 한 번."""
        cookies = settings.load_cookies()
        self.nidaut.setText(cookies["NID_AUT"])
        self.nidses.setText(cookies["NID_SES"])

        self.helpButton.clicked.connect(self.showHelp)

        self.afterDownload.addItem(self.tr("none"), "none")
        self.afterDownload.addItem(self.tr("sleep"), "sleep")
        self.afterDownload.addItem(self.tr("shutdown"), "shutdown")
        index = self.afterDownload.findData(settings.load_setting("afterDownload"))
        if index != -1:
            self.afterDownload.setCurrentIndex(index)

        # 언어 이름은 그 언어로 쓴다 — 번역하지 않는다
        self.language.addItem("English", "en_US")
        self.language.addItem("한국어", "ko_KR")
        index = self.language.findData(settings.load_setting("language"))
        if index != -1:
            self.language.setCurrentIndex(index)

        self.logsFolder.clicked.connect(self.openLogsFolder)

        # 다운로드 탭(#646) — 칸 값은 창이 들고 있다가 저장 때 쓴다
        self._downloadPath: str = settings.load_setting("downloadPath")
        self._favorites: list[dict] = [
            dict(entry) for entry in settings.load_setting("favoritePaths")
        ]
        self.downloadPathBrowse.clicked.connect(self.browseDownloadPath)
        self.downloadPathDefault.clicked.connect(lambda: self._setDownloadPath(""))
        self._refreshDownloadPath()
        buttons = self.favoriteButtons
        buttons["favoriteAdd"].clicked.connect(self.addFavorite)
        buttons["favoriteRename"].clicked.connect(self.renameFavorite)
        buttons["favoriteUp"].clicked.connect(lambda: self.moveFavorite(-1))
        buttons["favoriteDown"].clicked.connect(lambda: self.moveFavorite(1))
        buttons["favoriteRemove"].clicked.connect(self.removeFavorite)
        self.favoriteList.selectionChanged.connect(self._refreshFavoriteButtons)
        # 바뀐 값 비교(_initial)는 이 뒤에 생긴다 — 저장 켜짐은 맞추지 않고 목록 · 버튼만 그린다
        self.favoriteList.setEntries(self._favorites, 0)
        self._refreshFavoriteButtons()
        self.defaultResolution.addItem(self.tr("Highest"), "best")
        for resolution in settings.RESOLUTION_CHOICES[1:]:
            self.defaultResolution.addItem(f"{resolution}p", resolution)
        index = self.defaultResolution.findData(settings.load_setting("defaultResolution"))
        if index != -1:
            self.defaultResolution.setCurrentIndex(index)

        # 화면 탭 — 지금 쓰는 값. 애니메이션을 고르지 않았으면 OS 값이다(설계 §14.4) — 손대지 않고 저장하면
        # 바뀐 키가 아니라 행을 쓰지 않는다. 바꿔 저장하면 그 뒤로는 OS를 보지 않는다
        checks = self.displayChecks
        checks[card_display.STATE_TINT_KEY].setChecked(
            bool(settings.load_setting(card_display.STATE_TINT_KEY))
        )
        checks[card_display.COMPACT_THUMBNAIL_KEY].setChecked(
            bool(settings.load_setting(card_display.COMPACT_THUMBNAIL_KEY))
        )
        checks[card_display.ANIMATIONS_KEY].setChecked(card_display.animations_setting())

    # ---- 바뀐 값 ----

    def values(self) -> dict:
        """지금 칸 값 — 설정 키 → 저장할 값. 이 창이 보이는 키만 담는다."""
        return {
            "cookies": {"NID_AUT": self.nidaut.text(), "NID_SES": self.nidses.text()},
            "afterDownload": self.afterDownload.currentData(),
            "language": self.language.currentData(),
            "downloadPath": self._downloadPath,
            "favoritePaths": [dict(entry) for entry in self._favorites],
            "defaultResolution": self.defaultResolution.currentData(),
            **{key: check.isChecked() for key, check in self.displayChecks.items()},
        }

    def changes(self) -> dict:
        """창을 열 때와 값이 다른 키만 — 저장이 쓰는 것."""
        return {key: value for key, value in self.values().items() if value != self._initial[key]}

    def isDirty(self) -> bool:
        """바뀐 키가 하나라도 있는지."""
        return bool(self.changes())

    def _connectChanges(self) -> None:
        """칸 값이 바뀔 때마다 저장 켜짐을 다시 맞춘다."""
        self.nidaut.textChanged.connect(self._refreshButtons)
        self.nidses.textChanged.connect(self._refreshButtons)
        self.afterDownload.currentIndexChanged.connect(self._refreshButtons)
        self.language.currentIndexChanged.connect(self._refreshButtons)
        self.defaultResolution.currentIndexChanged.connect(self._refreshButtons)
        for check in self.displayChecks.values():
            check.toggled.connect(self._refreshButtons)

    def _refreshButtons(self) -> None:
        """바뀐 값이 있을 때만 저장을 켠다 — 취소는 늘 켜져 있다(오너 2026-11-27, #644)."""
        self.saveButton.setEnabled(self.isDirty())

    def _onSaveShortcut(self) -> None:
        """Ctrl+S — 바뀐 값이 있으면 저장하고 닫는다."""
        if self.isDirty():
            self.accept()

    # ---- 닫기 ----

    def accept(self) -> None:
        """바뀐 키만 한 번에 쓰고 닫는다 — 창을 연 뒤 다른 곳이 바꾼 키를 되돌리지 않는다 (#519)."""
        changes = self.changes()
        if changes:
            settings.update_settings(changes)
        return super().accept()

    def reject(self) -> None:
        """아무것도 쓰지 않고 닫는다 — 취소 버튼 · Esc."""
        return super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        """바뀐 값이 있는 채로 닫으면 확인 대화상자를 띄운다 — 저장 / 저장 안 함 / 돌아가기."""
        if not self.isVisible() or not self.isDirty():
            super().closeEvent(event)
            return
        choice = self.askClose()
        if choice == CLOSE_BACK:
            event.ignore()
            return
        # 닫기는 accept · reject가 한다 — 저장이 예외로 실패하면 창이 바꾼 값 그대로 남는다(#644)
        event.ignore()
        if choice == CLOSE_SAVE:
            self.accept()
        else:
            self.reject()

    def askClose(self) -> str:
        """닫기 확인 대화상자를 띄워 고른 갈래(`CLOSE_SAVE` · `CLOSE_DISCARD` · `CLOSE_BACK`)를 돌려준다.

        버튼 차례는 Qt 메시지 상자가 역할로 OS 관례에 맞춘다. 기본 버튼(Enter)과 Esc는 돌아가기다 —
        잘못 눌러 바꾼 값을 잃지 않는다. 열린 동안 `closePrompt`에 둔다(테스트가 버튼을 누른다).
        """
        box = QMessageBox(self)
        box.setObjectName("settingsClosePrompt")
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(self.tr("Settings"))
        box.setText(self.tr("Save the changed settings?"))
        save = box.addButton(self.tr("Save"), QMessageBox.ButtonRole.AcceptRole)
        discard = box.addButton(self.tr("Don't Save"), QMessageBox.ButtonRole.DestructiveRole)
        back = box.addButton(self.tr("Go back"), QMessageBox.ButtonRole.RejectRole)
        save.setObjectName("closeSave")
        discard.setObjectName("closeDiscard")
        back.setObjectName("closeBack")
        box.setDefaultButton(back)
        box.setEscapeButton(back)
        watch_dialog_buttons(box)  # 키보드 초점에만 버튼 테두리(#622)
        self.closePrompt = box
        try:
            box.exec()
        finally:
            self.closePrompt = None
        clicked = box.clickedButton()
        box.deleteLater()
        if clicked is save:
            return CLOSE_SAVE
        if clicked is discard:
            return CLOSE_DISCARD
        return CLOSE_BACK

    def changeEvent(self, event: QEvent) -> None:
        """창을 떠나면(다른 창이 활성 · 최소화) 툴팁과 기다리던 툴팁을 그만둔다 — 편집 창과 같다(#629)."""
        super().changeEvent(event)
        if event.type() in (QEvent.Type.ActivationChange, QEvent.Type.WindowStateChange):
            close_floats_if_left(self)

    # ---- 다운로드 탭 (#646) ----

    @staticmethod
    def systemDownloadPath() -> str:
        """기본 저장 위치가 빈 값일 때 쓰는 곳 — 본 창 시작 위치와 같은 함수다(없으면 작업 폴더)."""
        return system_download_path()

    def _refreshDownloadPath(self) -> None:
        """경로 줄을 칸 값으로 다시 그린다 — 빈 값이면 시스템 다운로드 폴더를 보이고 「기본 위치」를 끈다."""
        shown = self._downloadPath or self.systemDownloadPath()
        self.downloadPath.setPathParts(*path_display_parts(shown))
        self.downloadPath.setToolTip(shown)
        self.downloadPathDefault.setEnabled(bool(self._downloadPath))

    def _setDownloadPath(self, path: str) -> None:
        """기본 저장 위치 칸 값을 바꾼다 — 빈 값은 시스템 다운로드 폴더(기본 위치)다."""
        self._downloadPath = normalize_path(path) if path else ""
        self._refreshDownloadPath()
        self._refreshButtons()

    def browseDownloadPath(self) -> None:
        """폴더 선택 대화상자로 기본 저장 위치를 고른다 — 고르지 않고 닫으면 그대로다."""
        chosen = QFileDialog.getExistingDirectory(
            self,
            self.tr("Select download folder"),
            self._downloadPath or self.systemDownloadPath(),
        )
        if chosen:
            self._setDownloadPath(chosen)

    def _showFavorites(self, selected: int) -> None:
        """즐겨찾기 목록을 칸 값으로 다시 그리고 `selected` 줄을 고른다 — 바뀐 값 · 버튼도 맞춘다."""
        self.favoriteList.setEntries(self._favorites, selected)
        # 새로 만든 줄에도 툴팁 필터를 건다 — 창을 열 때 건 필터는 그때 있던 줄에만 있다
        install_tips(self.favoriteList)
        self._refreshFavoriteButtons()
        self._refreshButtons()

    def _refreshFavoriteButtons(self) -> None:
        """고른 줄 · 줄 수에 따라 버튼을 켜고 끈다 — 가득 차면 더하기, 끝 줄이면 위 · 아래를 끈다."""
        index = self.favoriteList.selected()
        chosen = index != NO_SELECTION
        buttons = self.favoriteButtons
        buttons["favoriteAdd"].setEnabled(len(self._favorites) < settings.FAVORITES_MAX)
        buttons["favoriteRename"].setEnabled(chosen)
        buttons["favoriteRemove"].setEnabled(chosen)
        buttons["favoriteUp"].setEnabled(chosen and index > 0)
        buttons["favoriteDown"].setEnabled(chosen and index < len(self._favorites) - 1)

    def _askFavoriteName(self, title: str, path: str, name: str) -> str | None:
        """작은 창에서 별칭을 받는다(헤더 메뉴의 즐겨찾기 더하기와 같은 꼴). 취소면 None."""
        text, ok = QInputDialog.getText(self, title, self.tr("Name") + "\n" + path, text=name)
        return text.strip() if ok else None

    def addFavorite(self) -> None:
        """폴더를 고르고 별칭을 받아 목록 끝에 더한다 — 막히면 까닭을 알리고 더하지 않는다."""
        if len(self._favorites) >= settings.FAVORITES_MAX:
            return
        chosen = QFileDialog.getExistingDirectory(
            self, self.tr("Select download folder"), self._downloadPath or self.systemDownloadPath()
        )
        if not chosen:
            return
        path = normalize_path(chosen)
        name = self._askFavoriteName(self.tr("Add to favorites"), path, folder_name(path))
        if name is None:
            return
        problem = favorite_problem(self._favorites, name, path)
        if problem:
            QMessageBox.warning(self, self.tr("Favorites"), problem)
            return
        self._favorites.append({"name": name, "path": path})
        self._showFavorites(len(self._favorites) - 1)

    def renameFavorite(self) -> None:
        """고른 줄의 별칭을 고친다 — 막히면 까닭을 알리고 그대로 둔다."""
        index = self.favoriteList.selected()
        if index == NO_SELECTION:
            return
        entry = self._favorites[index]
        name = self._askFavoriteName(self.tr("Rename favorite"), entry["path"], entry["name"])
        if name is None:
            return
        problem = favorite_problem(self._favorites, name, entry["path"], editing=index)
        if problem:
            QMessageBox.warning(self, self.tr("Favorites"), problem)
            return
        self._favorites[index] = {"name": name, "path": entry["path"]}
        self._showFavorites(index)

    def moveFavorite(self, step: int) -> None:
        """고른 줄을 `step`(-1 위 · 1 아래)만큼 옮긴다 — 끝을 넘으면 그대로다. 고른 줄이 따라간다."""
        index = self.favoriteList.selected()
        target = index + step
        if index == NO_SELECTION or not 0 <= target < len(self._favorites):
            return
        favorites = self._favorites
        favorites[index], favorites[target] = favorites[target], favorites[index]
        self._showFavorites(target)

    def removeFavorite(self) -> None:
        """고른 줄을 지운다 — 다음 줄(끝이었으면 앞 줄)을 고른다. 지우기는 저장할 때 들어간다."""
        index = self.favoriteList.selected()
        if index == NO_SELECTION:
            return
        del self._favorites[index]
        self._showFavorites(index)

    # ---- 버튼 ----

    def showHelp(self) -> None:
        """쿠키를 얻는 방법 안내 메시지."""
        link = "https://chzzk.naver.com"
        msg = self.tr(
            "How to get a Chzzk cookie<br>"
            "1. Log in to <a href='{}'>Chzzk</a>.<br>"
            "2. Press F12 to open the developer tool. <br>"
            "3. Click Cookies > https://chzzk.naver.com on the Application tab. <br>"
            "4. Add the values of 'NID_AUT' and 'NID_SES'."
        ).format(link, link)
        QMessageBox.information(self, self.tr("Helper"), msg)

    def openLogsFolder(self) -> None:
        """로그 폴더를 연다 — 3-OS 공통으로 `QDesktopServices`를 쓴다 (#181)."""
        path = settings.logs_dir()
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            QMessageBox.warning(self, self.tr("Warning"), f"'{path}'을(를) 열 수 없습니다.")
