"""설정 창 — 다섯 탭(일반 · 다운로드 · 화면 · 계정 · 고급) · 바뀐 값 저장 · 취소 · 닫기 확인 (#644)."""

import sys
from collections.abc import Callable
from datetime import date, timedelta

import app.theme as theme
import config.config as config
from app.system import settings
from app.system.diagnostics import DiagnosticsReader
from app.system.ui_language import resolve_language
from app.viewmodels import card_display
from app.viewmodels.data import ContentItem
from app.viewmodels.name_template import (
    DEFAULT_FILE_NAME_TEMPLATE,
    MAX_NAME_TEMPLATE,
    NAME_TOKENS,
    TEMPLATE_TOO_LONG,
    TEMPLATE_UNKNOWN_TOKEN,
    name_template_problem,
    preview_name,
)
from app.viewmodels.path_gates import normalize_path
from app.viewmodels.save_location import favorite_problem, folder_name, system_download_path
from app.widgets.choice_combo import ChoiceCombo
from app.widgets.eliding_label import ElidingLabel, PathLabel
from app.widgets.favorite_list import NO_SELECTION, FavoriteList
from app.widgets.dialog_rules import clear_focus_on_blank
from app.widgets.focus_ring import watch_dialog_buttons
from app.widgets.header_controls import CHIP_GAP, FilterChip
from app.widgets.overlay_scrollbar import OverlayScrollBar
from app.widgets.step_scroll import StepScroller
from app.widgets.template_field import TemplateField
from app.widgets.text_field import TextField
from app.widgets.tip_bubble import ErrorTip, close_floats_if_left, install_tips
from app.widgets.widget import path_display_parts
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpacerItem,
    QStackedWidget,
    QStyle,
    QStyleOptionButton,
    QStyleOptionComboBox,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import (
    QCloseEvent,
    QEnterEvent,
    QDesktopServices,
    QFocusEvent,
    QGuiApplication,
    QHideEvent,
    QKeySequence,
    QMouseEvent,
    QShortcut,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtCore import (
    QEvent,
    QKeyCombination,
    QMargins,
    QMetaObject,
    QObject,
    QPoint,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)


# 행 규칙(설계 §11.2 값, #673) — 탭 쪽 안의 배치 간격이라 QSS 토큰이 아니다
ROW_PAD = 8  # 행 위아래 안쪽 여백(px) — 한 줄 행 높이 48 = 8 + 컨트롤 32 + 8
COLUMN_GAP = 16  # 라벨 열 ↔ 칸 열(px)
GROUP_TOP = 24  # 둘째 묶음부터 머리글 위 여백(px) — 구분선 없이 묶음 경계가 보이는 거리
ROWS_MAX_WIDTH = 560  # 행 칸 최대 폭(px, 띠 좌우 여백 제외) — 창 최대 폭 = 이 값 + 24(#673)
# 560 안에 가장 넓을 칸 줄(템플릿 칩, en 542 추정)이 든다
PREVIEW_MAX_LINES = 3  # 파일명 미리 보기 최대 줄 수 — 넘으면 마지막 줄 끝을 줄인다(#648)
ATTACHED_GAP = 4  # 넓은 칸 ↔ 딸린 버튼 줄 · 딸린 버튼 사이(px) — 한 덩어리로 읽히는 간격
MIN_ROWS = 3  # 창 최소 높이에서 탭 쪽이 보이는 한 줄 행 수(#676)
# 화면 탭이 스크롤 없이 다 보인다
# 키보드 초점이 온 위젯을 보이게 굴릴 때 위아래 여유(px, QScrollArea 기본값). 컨트롤 32 + 여유 둘 = 132는 MIN_ROWS
# 행(144) 안에 든다
FOCUS_MARGIN = 50
_LABEL_COLUMN = 0  # 행 격자의 옵션명 열
_FIELD_COLUMN = 1  # 행 격자의 칸 열
_UNLIMITED = 16777215  # 위젯 최대 크기의 기본값(Qt QWIDGETSIZE_MAX — PySide6에 이름이 없다)

TAB_KEYS = (
    "general",
    "download",
    "display",
    "account",
    "advanced",
)  # 탭 차례 — 탭 버튼 · 쪽 이름의 머리
# 화면 탭 「카드」 체크박스의 설정 키 — 위에서 아래 차례. 체크박스 objectName도 이 키다(#649)
DISPLAY_KEYS = (
    card_display.COMPACT_THUMBNAIL_KEY,
    card_display.STATE_TINT_KEY,
)
CHIP_COLUMNS = 3  # 파일명 템플릿 넣기 칩의 열 수(#648)
# 파일명 템플릿 미리 보기의 견본 값 — 제목 · 채널명은 화면 언어를 따라 `_fixedSample`이 넣는다. 목록의 카드는
# 쓰지 않는다(오너 실기, #648). 실제 채널 · 사람 이름은 쓰지 않는다(오너 2026-12-03)
SAMPLE_URL = "https://chzzk.naver.com/video/10482937"  # {video_id} 10482937
SAMPLE_RESOLUTION = 1080  # {resolution} 1080p
SAMPLE_LIVE_DAYS_AGO = 2  # {live_date} — 오늘에서 이만큼 앞 날(일)
SAMPLE_LIVE_TIME = "20:00:00"  # 라이브 시작 시각 — 카드 날짜 꼴만 맞춘다({live_date}는 날짜만)
COPIED_MS = 1500  # 복사 버튼이 「복사됨」을 보이는 시간(ms)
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


def _hint_width(widget: QWidget) -> int:
    """위젯이 바라는 폭 — sizeHint 폭."""
    return widget.sizeHint().width()


def _combo_width(combo: QComboBox) -> int:
    """가장 긴 선택지가 잘리지 않는 선택 칸 폭 — sizeHint와 「선택지 글 폭 + 글 칸 밖 폭」 가운데 큰 값 (#673).

    전역 QSS가 꺾쇠 칸(`::drop-down`)을 안쪽 여백 안(content)에 두어 QComboBox sizeHint가 꺾쇠 칸 폭을 빼먹는다 —
    sizeHint 폭이면 글 칸이 가장 긴 선택지보다 좁다(offscreen 실측). 글 칸 밖 폭(테두리 · 여백 · 꺾쇠 칸)은 폭과
    상관없는 값이라 지금 폭에서 잰다.
    """
    option = QStyleOptionComboBox()
    combo.initStyleOption(option)
    field = combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, combo
    )
    metrics = combo.fontMetrics()
    widest = max(
        (metrics.horizontalAdvance(combo.itemText(row)) for row in range(combo.count())), default=0
    )
    return max(combo.sizeHint().width(), widest + option.rect.width() - field.width())


def _option_label(parent: QWidget) -> QLabel:
    """옵션명 라벨 — 컨트롤 높이(32) 안 세로 가운데, 왼쪽 정렬(#673)."""
    label = QLabel(parent)
    label.setProperty("role", "optionName")
    label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    label.setFixedHeight(theme.METRICS["barControl"])
    return label


class _ListOptionLabel(QLabel):
    """글자 가운데를 목록 첫 줄 글자 가운데에 맞추는 옵션명 — 즐겨찾기 행 (#646 · #673).

    다른 행의 옵션명은 컨트롤 높이(32) 안 가운데다. 목록은 테두리 · 안쪽 여백 · 줄 위 여백만큼 첫 줄 글자가 그보다
    아래에 와서, 그대로 두면 옵션명이 첫 줄 글자보다 위에 뜬다(오너 실기, #646). 모자란 만큼을 위 여백으로 둔다 —
    여백은 글자가 그려지는 자리(contentsRect) 밖이라 높이 32 안 가운데 정렬은 그대로다. 레이아웃이 크기를 물을 때마다
    목록에 다시 묻는다 — 글꼴 · QSS가 바뀌어도 따라간다.
    """

    def __init__(self, parent: QWidget, anchor: FavoriteList) -> None:
        super().__init__(parent)
        self._anchor = anchor
        self.setProperty("role", "optionName")
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def _topInset(self) -> int:
        """목록 첫 줄 글자 가운데까지 모자란 높이 — 컨트롤 높이 반을 뺀 값, 음수면 0."""
        return max(self._anchor.firstLineCenter() - theme.METRICS["barControl"] // 2, 0)

    def sizeHint(self) -> QSize:
        inset = self._topInset()
        if self.contentsMargins().top() != inset:
            self.setContentsMargins(0, inset, 0, 0)
        return QSize(QLabel.sizeHint(self).width(), theme.METRICS["barControl"] + inset)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()


class _CheckText(QLabel):
    """체크박스 옵션명 — 글자 위 누름 · 호버를 상자로 옮긴다 (#673).

    누르는 곳은 옵션명 글자와 상자뿐이다(오너 결정) — 이 라벨은 행 격자에서 왼쪽 정렬이라 폭이 글자 폭이고, 글자 오른쪽
    빈 곳 · 행 빈 곳은 위젯이 없어 누름 · 호버를 받지 않는다. 글자에 포인터가 오면 상자가 호버 모양(체크박스 속성 `optionHover`),
    누르면 상자가 눌린 모양(`setDown`)이고 글자 안에서 놓으면 `click()`한다 — 상자를 직접 누른 것과 같은 길이다.
    글자 밖에서 놓으면 눌림만 푼다 — 앞선 이동 이벤트가 없어도 놓은 자리로 정한다(QAbstractButton과 같음, #673).
    상자가 꺼지면 이 라벨도 꺼져 글자가 textDisabled다. buddy는 상자다.
    """

    def __init__(self, parent: QWidget, check: QCheckBox) -> None:
        super().__init__(parent)
        self.setProperty("role", "optionName")
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setFixedHeight(theme.METRICS["barControl"])
        self._check = check
        self.setBuddy(check)
        check.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._check and event.type() == QEvent.Type.EnabledChange:
            self.setEnabled(self._check.isEnabled())
            self._hover(self.underMouse())
        return False

    def _hover(self, on: bool) -> None:
        on = on and self._check.isEnabled()
        if (self._check.property("optionHover") is True) is not on:
            self._check.setProperty("optionHover", on)
            self._check.update()

    def enterEvent(self, event: QEnterEvent) -> None:
        self._hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hover(False)
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self._check.isEnabled():
            event.ignore()
            return
        self._check.setFocus(Qt.FocusReason.MouseFocusReason)
        self._check.setDown(True)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton and self._check.isEnabled():
            self._check.setDown(self.rect().contains(event.position().toPoint()))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self._check.isDown():
            event.ignore()
            return
        self._check.setDown(False)
        if self.rect().contains(event.position().toPoint()):
            self._check.click()
        else:
            event.ignore()


class _CheckRow:
    """설정 창 체크박스 한 행의 짝 — 옵션명 글자(`_CheckText`)와 글 없는 체크박스(상자 16 · 높이 32) (#673)."""

    def __init__(self, page: QWidget, key: str) -> None:
        self.check = QCheckBox(page)
        self.check.setObjectName(key)
        self.check.setFixedSize(theme.METRICS["selectCheckBox"], theme.METRICS["barControl"])
        self.label = _CheckText(page, self.check)
        self.label.setObjectName(f"{key}Label")

    def setText(self, text: str) -> None:
        """옵션명 — 라벨 글과 체크박스 accessibleName(글 없는 체크박스의 이름)."""
        self.label.setText(text)
        self.check.setAccessibleName(text)


class _CopyButton(QPushButton):
    """누르면 글을 클립보드에 넣고 잠시 「복사됨」을 보이는 버튼 — 버전 · 진단 정보 (#649).

    폭은 두 글 가운데 넓은 쪽이라 글이 바뀌어도 옆 글이 움직이지 않는다. 누르면 `request`를 부르고, 글이 준비되면
    부르는 쪽이 `put`에 넘긴다 — 진단 정보는 나중에 온다.
    """

    def __init__(self, parent: QWidget, object_name: str, request: Callable[[], None]) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        self._idle = ""
        self._done = ""
        self._back = QTimer(self)
        self._back.setSingleShot(True)
        self._back.setInterval(COPIED_MS)
        self._back.timeout.connect(self._showIdle)
        self.clicked.connect(lambda: request())

    def setTexts(self, idle: str, done: str) -> None:
        """평소 글과 복사한 뒤의 글을 넣는다."""
        self._idle, self._done = idle, done
        self._showIdle()

    def put(self, text: str) -> None:
        """글을 클립보드에 넣고 「복사됨」을 보인다."""
        QGuiApplication.clipboard().setText(text)
        self.setText(self._done)
        self._back.start()

    def _showIdle(self) -> None:
        self.setText(self._idle)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        option = QStyleOptionButton()
        self.initStyleOption(option)
        for text in (self._idle, self._done):
            option.text = text
            contents = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic.value, text)
            hint = hint.expandedTo(
                self.style().sizeFromContents(
                    QStyle.ContentsType.CT_PushButton, option, contents, self
                )
            )
        return hint

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()


class _SameWidth(QObject):
    """위젯 여럿의 폭을 그 가운데 가장 큰 바라는 폭(`measure`, 기본 sizeHint 폭)으로 맞춘다 (#673).

    `fixed`면 폭을 고정하고(탭 안 선택 칸 — 칸 열 오른쪽 끝에 같은 폭으로 선다), 아니면 최소폭만 맞춘다(경로 버튼
    둘 — 늘어나는 폭은 레이아웃이 반씩 나눈다). 글 · 선택지를 바꾼 뒤 `fit()`을 부른다. 위젯의 polish · 스타일 · 글꼴이
    바뀌면 저절로 다시 맞춘다 — QSS를 받아 sizeHint가 바뀌어도 따라간다. 글꼴 변경만 이벤트 처리 뒤에 잰다.
    """

    _EVENTS = (QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.FontChange)

    def __init__(
        self,
        parent: QObject,
        widgets: list[QWidget],
        *,
        fixed: bool,
        measure: Callable[[QWidget], int] = _hint_width,
    ) -> None:
        super().__init__(parent)
        self._widgets = widgets
        self._fixed = fixed
        self._measure = measure  # 위젯 하나가 바라는 폭
        self._fitting = False
        for widget in widgets:
            widget.installEventFilter(self)

    def fit(self) -> None:
        """폭 제한을 풀고 sizeHint를 다시 물어 가장 큰 값으로 맞춘다."""
        if self._fitting:
            return
        self._fitting = True
        try:
            for widget in self._widgets:
                widget.setMinimumWidth(0)
                widget.setMaximumWidth(_UNLIMITED)
            width = max(self._measure(widget) for widget in self._widgets)
            for widget in self._widgets:
                if self._fixed:
                    widget.setFixedWidth(width)
                else:
                    widget.setMinimumWidth(width)
        finally:
            self._fitting = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.FontChange:
            # 필터가 받을 때는 글꼴만 바뀌고 sizeHint 캐시는 옛 글꼴 폭이다 — 위젯이 처리한 뒤로 미룬다(#673)
            QTimer.singleShot(0, self, self.fit)
        elif event.type() in self._EVENTS:
            self.fit()
        return False


class _RowStack:
    """설정 창 탭 쪽 하나의 행 규칙 배치 — 묶음 머리글 · 행을 위에서 아래로 쌓는다 (#673).

    행은 격자 한 줄이다 — 라벨 열(옵션명, 가장 긴 옵션명 폭) | 칸 열(남는 폭 전부), 열 사이 `COLUMN_GAP`. 행 위아래
    안쪽 여백은 `ROW_PAD`라 한 줄 행은 48이다. 작은 컨트롤(선택 칸 · 체크박스 · 버튼 하나)은 칸 열 **오른쪽 끝**에 자기
    폭으로, 넓은 칸(`wide`)은 칸 열 전체를 쓴다. 옵션명은 행 위쪽(여백 안)에 붙는다 — 두 줄 칸이어도 첫 줄과 같은 높이다.

    묶음의 행은 띠(`QFrame#settingsBand`, 면 · 위아래 선은 QSS)가 감싼다 — 행 뒤에 깔리고 창 왼쪽 끝부터 오른쪽
    끝까지다(오너 결정, #673). 머리글(`QLabel#settingsGroupHeader`)은 띠 밖 위에 있고 옵션명과 같은 왼쪽 선(창 바깥
    여백 `outerMargin`)에서 시작한다 — 머리글 ↔ 옵션은 띠가 가르므로 들여 쓰지 않는다. 머리글이 없는 탭은 행 전체가 띠
    하나다. 행 사이 구분선은 없다. 둘째 묶음부터 머리글 위에 `GROUP_TOP`을 둔다.

    격자는 상자(`rows`)에 담기고 상자는 탭 쪽 폭 전체(= 창 폭)다. 좌우 여백은 띠가 창 끝에 닿도록 격자가 아니라 행 ·
    머리글 칸마다 둔다. 행 칸 폭 상한(`ROWS_MAX_WIDTH`)은 상자가 아니라 창 최대 폭이 건다
    (`SettingDialog._fitMaxWidth`) — 상자에 따로 걸면 최소폭이 상한을 넘는 창에서 행만 560에서 멈춰 탭 줄 · 저장 ·
    취소 오른쪽 끝과 어긋난다.

    다 쌓은 뒤 `end()`를 부른다 — 남는 세로 공간을 행 아래 빈 줄 하나에 몰아 행이 위에 붙는다. 격자는 늘어날 수 있는
    줄이 없으면 남는 공간을 줄 앞 · 사이 · 뒤에 나눠 뿌린다(qlayoutengine.cpp `qGeomCalc`).
    """

    def __init__(self, page: QWidget, object_name: str) -> None:
        self.page = page
        outer = QHBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.rows = QWidget(page)
        self.rows.setObjectName(object_name.removesuffix("GridLayout") + "Rows")
        outer.addWidget(self.rows, 1)
        self.grid = QGridLayout(self.rows)
        self.grid.setObjectName(object_name)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(COLUMN_GAP)
        self.grid.setVerticalSpacing(0)
        self.grid.setColumnStretch(_LABEL_COLUMN, 0)
        self.grid.setColumnStretch(_FIELD_COLUMN, 1)
        self.headers: list[QLabel] = []  # 머리글 — 위에서 아래 차례
        self._next = 0  # 다음에 쓸 격자 줄
        self._bandTop: int | None = None  # 아직 감싸지 않은 묶음의 첫 격자 줄(행이 없으면 None)
        self._side = theme.METRICS["outerMargin"]  # 머리글 · 행의 좌우 여백 = 창 바깥 여백

    def _take(self) -> int:
        row = self._next
        self._next += 1
        return row

    def header(self, object_name: str) -> QLabel:
        """앞 묶음을 띠로 감싸고 새 묶음 머리글을 놓아 돌려준다 — 글은 부르는 쪽이 번역해 넣는다."""
        self._closeBand()
        if self.headers:
            spacer = QSpacerItem(0, GROUP_TOP, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
            self.grid.addItem(spacer, self._take(), _LABEL_COLUMN, 1, 2)
        head = QLabel(self.rows)
        head.setObjectName("settingsGroupHeader")
        head.setProperty("group", object_name)
        # 기본 들여쓰기(-1)는 테두리가 생기면 x 반 폭을 띄운다 — 글 왼쪽 끝을 옵션명 왼쪽 끝에 맞춘다
        head.setIndent(0)
        head.setFixedHeight(theme.METRICS["barControl"])
        head.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        headCell = QHBoxLayout()
        headCell.setContentsMargins(self._side, 0, self._side, 0)
        headCell.addWidget(head)
        self.grid.addLayout(headCell, self._take(), _LABEL_COLUMN, 1, 2)
        self.headers.append(head)
        return head

    def row(
        self,
        label: QWidget,
        control: QWidget | None,
        *,
        wide: bool = False,
        label_room: bool = False,
    ) -> int:
        """행 하나를 놓고 그 격자 줄을 돌려준다 — `control`이 None이면 라벨 열만 쓴다(도움말 버튼).

        `label_room`이면 옵션명과 칸을 한 칸에 담아 두 열에 걸쳐 놓는다 — 칸은 옵션명 오른쪽 `COLUMN_GAP`부터
        칸 열 오른쪽 끝까지 쓴다(넓은 칸). 라벨 열 폭은 그 탭에서 가장 긴 옵션명이라, 짧은 옵션명 뒤에 남는 자리를
        칸 안의 안내 글이 쓰게 한다(#649 오너 실기 — 언어 안내 글이 빈 자리를 두고 잘림). 옵션명 왼쪽 끝 · 위끝과
        칸 오른쪽 끝은 다른 행과 같다.
        """
        row = self._take()
        if self._bandTop is None:
            self._bandTop = row
        if label_room and control is not None:
            cell = QHBoxLayout()
            cell.setContentsMargins(self._side, ROW_PAD, self._side, ROW_PAD)
            cell.setSpacing(COLUMN_GAP)
            cell.addWidget(label, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            cell.addWidget(control, 1)
            self.grid.addLayout(cell, row, _LABEL_COLUMN, 1, 2)
            return row
        labelCell = QVBoxLayout()
        labelCell.setContentsMargins(self._side, ROW_PAD, 0, ROW_PAD)
        labelCell.addWidget(label, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        labelCell.addStretch(1)
        self.grid.addLayout(labelCell, row, _LABEL_COLUMN)
        fieldCell = QHBoxLayout()
        fieldCell.setContentsMargins(0, ROW_PAD, self._side, ROW_PAD)
        if control is not None:
            if wide:
                fieldCell.addWidget(control, 1)
            else:
                fieldCell.addStretch(1)
                fieldCell.addWidget(control, 0, Qt.AlignmentFlag.AlignTop)
        self.grid.addLayout(fieldCell, row, _FIELD_COLUMN)
        return row

    def end(self) -> None:
        """마지막 묶음을 띠로 감싸고 남는 세로 공간을 받을 빈 줄을 맨 아래에 둔다 — 행을 다 쌓은 뒤 한 번."""
        self._closeBand()
        self.grid.setRowStretch(self._next, 1)

    def _closeBand(self) -> None:
        """지금 묶음의 첫 행부터 마지막 행까지 띠를 행 뒤에 깐다 — 행이 없으면 아무것도 하지 않는다."""
        if self._bandTop is None:
            return
        band = QFrame(self.rows)
        band.setObjectName("settingsBand")
        # 크기를 요구하지 않는다 — 행 높이 · 열 폭은 행이 정하고 띠는 그 칸을 채우기만 한다
        band.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.grid.addWidget(band, self._bandTop, _LABEL_COLUMN, self._next - self._bandTop, 2)
        band.lower()
        self._bandTop = None


class _PageScroll(QScrollArea):
    """탭 쪽 하나를 담는 세로 스크롤 영역 — 탭 줄 · 저장 · 취소는 이 밖에 있어 굴러가지 않는다 (#676).

    탭마다 하나라 쪽이 뷰포트보다 높은 탭만 굴러가고, 굴린 자리도 탭마다 남는다. 최소폭은 쪽의 최소폭이라 가로로
    굴러가지 않고, 최소 높이는 한 줄 행 `MIN_ROWS`개라 창 최소 높이가 가장 높은 탭을 따라가지 않는다. 바라는 크기는
    쪽 그대로다. 쪽의 레이아웃이 다시 잴 때마다 쪽 묶음(`QStackedWidget`)에 알린다 — 스크롤 영역은 쪽이 커져도 창
    레이아웃에 알리지 않는다.

    스크롤바는 카드 목록과 같은 오버레이다. 막대 자리(`zone`)는 창 바깥 여백 12라 칸 열 오른쪽 끝 컨트롤과 겹치지
    않고, 띠는 막대 아래로 창 오른쪽 끝까지 간다.

    휠은 한 칸에 옵션 한 행(48)만큼 부드럽게 굴린다 — 카드 목록과 같은 부품(`StepScroller`)이고, 묶음 머리글 · 묶음
    사이 여백이 48의 배수가 아니라 칸 경계에 맞추지 않는다(#711).

    키보드(Tab · 단축키)로 초점이 온 컨트롤이 가려져 있으면 보이게 굴린다. 마우스로 온 초점은 굴리지 않는다 — 누르는
    동안 자리가 움직이지 않게 한다. 영역 자신은 초점을 받지 않는다 — 빈 곳 누름이 초점을 비우고(#673) Tab이 영역에
    멈추지 않는다.
    """

    _KEY_REASONS = (
        Qt.FocusReason.TabFocusReason,
        Qt.FocusReason.BacktabFocusReason,
        Qt.FocusReason.ShortcutFocusReason,
    )

    def __init__(self, parent: QWidget, page: QWidget, object_name: str) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWidget(page)
        self.overlayBar = OverlayScrollBar(
            self,
            theme.METRICS["outerMargin"],
            theme.METRICS["overlayBarThin"],
            theme.METRICS["overlayBarThick"],
            lambda: card_display.current().animations,
        )
        self.scroller = StepScroller(
            self,
            theme.METRICS["barControl"] + 2 * ROW_PAD,
            animate=lambda: card_display.current().animations,
            snap=False,
        )

    def wheelEvent(self, event: QWheelEvent) -> None:
        """휠 한 칸에 옵션 한 행씩 굴린다 — 끝이면 받지 않는다(`StepScroller.wheel`)."""
        self.scroller.wheel(event)

    def watchFocus(self) -> None:
        """쪽 안 컨트롤에 초점 필터를 건다 — 컨트롤을 다 만든 뒤 한 번."""
        for widget in self.widget().findChildren(QWidget):
            if widget.focusPolicy() != Qt.FocusPolicy.NoFocus:
                widget.installEventFilter(self)

    def minimumSizeHint(self) -> QSize:
        row = theme.METRICS["barControl"] + 2 * ROW_PAD
        return QSize(self.widget().minimumSizeHint().width(), MIN_ROWS * row)

    def sizeHint(self) -> QSize:
        return self.widget().sizeHint()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        handled = super().eventFilter(watched, event)
        if event.type() == QEvent.Type.LayoutRequest and watched is self.widget():
            self.updateGeometry()
            self.parentWidget().updateGeometry()
        elif isinstance(event, QFocusEvent) and event.gotFocus():
            if event.reason() in self._KEY_REASONS:
                self.reveal(watched)
        return handled

    def focusNextPrevChild(self, forward: bool) -> bool:
        """Tab으로 초점을 옮긴 뒤 보일 자리를 다시 맞춘다 — Qt는 목록이 뷰포트보다 높으면 가운데만 보인다."""
        moved = super().focusNextPrevChild(forward)
        focused = QApplication.focusWidget()
        if moved and focused is not None and self.isAncestorOf(focused):
            self.reveal(focused)
        return moved

    def reveal(self, widget: QWidget) -> None:
        """그 위젯이 뷰포트 안에 다 들어오게 굴린다.

        즐겨찾기 목록은 뷰포트보다 높을 수 있어 고른 줄(빈 목록이면 안내 글)을 보인다.

        `ensureWidgetVisible`은 입력 칸이면 위젯이 아니라 커서 사각형(microfocus)을 본다 — 커서만 보이면 칸 위 끝이
        뷰포트 밖이어도 굴리지 않는다. 미리 보기 줄 바꿈으로 템플릿 행이 뷰포트보다 높아지면 그렇게 된다(#648). 그래서
        위젯 사각형으로 Qt와 같은 차례(아래 끝 → 위 끝, 여백까지 못 들면 가운데)로 직접 굴린다.
        """
        target = widget
        if isinstance(widget, FavoriteList):
            chosen = widget.selected()
            target = widget.emptyLabel if chosen == NO_SELECTION else widget.row(chosen)
        # 휠로 굴리던 중이면 멈춘다 — 그대로 두면 다음 애니메이션 걸음이 보인 자리를 덮는다(#711)
        self.scroller.stop()
        page = self.widget()
        top = target.mapTo(page, QPoint(0, 0)).y()
        bottom = top + target.height()
        bar = self.verticalScrollBar()
        view = self.viewport().height()
        if bar.value() <= top and bottom <= bar.value() + view:
            return  # 다 보인다
        want_top, want_bottom = top - FOCUS_MARGIN, bottom + FOCUS_MARGIN
        if want_bottom - want_top > view:
            bar.setValue((top + bottom) // 2 - view // 2)
        elif want_bottom > bar.value() + view:
            bar.setValue(want_bottom - view)
        elif want_top < bar.value():
            bar.setValue(want_top)


class SettingDialog(QDialog):
    """설정 창 — 탭 다섯 · 바뀐 값이 있을 때만 켜지는 저장 · 늘 켜진 취소 · 닫기 확인 (#644).

    탭 줄은 헤더바 상태 필터 칩과 같은 부품(`FilterChip`, `role="filter"`)이고 모양은 전역 QSS
    `QFrame#settingsTabs`가 칠한다. 탭을 누르면 아래 쪽(`QStackedWidget`)이 바뀐다. 항목 자리:
    일반 = 언어 · 테마(#649) · 부드러운 애니메이션(#645) · 다운로드 후 동작 · 다운로드 끝 알림(#649), 다운로드 = 기본 저장 위치 · 즐겨찾기 ·
    기본 해상도(#646) · 파일명 템플릿(#648), 화면 = 썸네일 줄이기 · 완료 · 실패 색조(#645), 계정 = 쿠키 두 칸 · 도움말,
    고급 = 상세 로그 · 로그 폴더 · 설정 폴더 · 설정 초기화 · 버전 · 진단 정보(#649).
    다섯 탭 모두 묶음 머리글이 있다(#649).

    다운로드 탭의 즐겨찾기는 헤더 저장 위치 메뉴와 같은 설정 `favoritePaths`이고 검증도 같은 함수
    (`favorite_problem`)다. 더하기 · 별칭 · 위 · 아래 · 지우기는 창이 든 사본만 바꾸고 저장할 때 쓴다.

    저장 · 취소: 창을 열 때 칸 값을 키마다 적어 두고(`_initial`), 지금 칸 값과 다른 키가 있을 때만 저장을
    켠다. 취소는 늘 켜져 있다 — 바뀐 값이 없으면 그냥 닫고, 있으면 버리고 닫는다(오너 2026-11-27).
    저장(버튼 · Ctrl+S · `accept`)은 바뀐 키만 `update_settings`로 한 번에 쓰고 닫는다 — 창을 연 뒤
    다른 곳이 바꾼 키를 되돌리지 않는다(#519). 취소(버튼 · Esc · `reject`)는 아무것도 쓰지
    않고 닫는다. 바뀐 값이 있는 채로 창을 닫으면(제목 줄 ✕ · `close`) 확인 대화상자를 띄운다 — 저장 /
    저장 안 함 / 돌아가기, 기본은 돌아가기.

    설정 초기화(`resetSettings`)는 저장 · 취소와 따로다 — 확인하면 바로 모든 키를 지우고 창을 닫은 뒤
    `settingsReset`을 낸다. 바꾸고 저장하지 않은 값은 버린다(#649).

    ⚠️ objectName 넷(`nidaut`·`nidses`·`afterDownload`·`language`)은 계약 게이트
    (tests/app/gui/test_setting_dialog_contract.py)의 일부다. 번역 컨텍스트는 클래스 이름
    (`SettingDialog`)이라 클래스 이름 · 원문을 바꾸면 `.ts` 항목이 바뀐다(`.qm` 재컴파일 = rc 대상).
    """

    settingsReset = Signal()  # 설정을 모두 초기화하고 창을 닫았다 — 본 창이 기본값을 건다(#649)
    languageChanged = Signal()  # 언어를 바꿔 저장하고 닫았다 — 본 창이 다시 시작 안내를 띄운다

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        self.worker = None
        self.closePrompt: QMessageBox | None = (
            None  # 열린 닫기 확인 대화상자(테스트가 버튼을 누른다)
        )

        self.resetPrompt: QMessageBox | None = (
            None  # 열린 초기화 확인 대화상자(테스트가 버튼을 누른다)
        )

        self._opened = False  # 한 번이라도 보였는지 — 여는 높이는 처음 한 번만 정한다(#676)

        self.setupUi(self)
        self.setupDynamicUi()
        self._fitWidths()  # 선택지를 채운 뒤 — 선택 칸 폭은 가장 넓은 선택지다
        self._initial = self.values()  # 창을 열 때의 칸 값 — 바뀐 키는 이것과 비교한다
        self._connectChanges()
        self._refreshButtons()
        self._keyFocus = watch_dialog_buttons(self)  # 키보드 초점에만 버튼 테두리(#622)
        # 빈 곳 누름이 초점을 비운다(#673) — 체크박스를 누르는 옵션명은 빈 곳이 아니다
        clear_focus_on_blank(self, (_CheckText,))
        # 툴팁은 모두 말풍선으로 뜬다 — 카드 편집 창과 같다(#629). 지금은 버튼 툴팁만 있어 바로 뜬다
        install_tips(self)
        # 잘린 미리 보기의 전체 이름은 카드 글처럼 머문 뒤에 뜬다(#610 · #648)
        install_tips(self.namePreview, delayed=True, text=True)
        self._fitMaxWidth()  # 창 최대 폭 — 보일 때 · 레이아웃 요청마다 다시 맞춘다

    def setupUi(self, dialog: QDialog) -> None:
        """위젯·레이아웃 조립 — 탭 줄 · 탭 쪽 다섯 · 버튼 상자 차례(키보드 초점 차례도 같다)."""
        if not dialog.objectName():
            dialog.setObjectName("SettingDialog")
        dialog.resize(400, 350)
        self.settingLayout = QVBoxLayout(dialog)
        self.settingLayout.setObjectName("settingLayout")
        margin = theme.METRICS["outerMargin"]  # 창 바깥 여백 — 본 창 바 안쪽 여백과 같다
        # 좌우는 0 — 탭 쪽의 묶음 띠가 창 끝에 닿는다(#673). 탭 줄 · 행 · 저장 · 취소가 저마다 좌우 margin을 둔다
        self.settingLayout.setContentsMargins(0, margin, 0, margin)

        # ---- 탭 줄 ----
        self.tabBar = QFrame(dialog)
        self.tabBar.setObjectName("settingsTabs")
        tabLayout = QHBoxLayout(self.tabBar)
        tabLayout.setContentsMargins(margin, 0, margin, 0)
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
        self.pageScroll: dict[str, _PageScroll] = {}  # 탭 키 → 그 쪽을 담은 스크롤 영역(#676)
        for key in TAB_KEYS:
            page = QWidget()
            page.setObjectName(f"{key}Page")
            scroll = _PageScroll(self.pages, page, f"{key}Scroll")
            self.pages.addWidget(scroll)
            self.page[key] = page
            self.pageScroll[key] = scroll

        # ---- 탭 쪽 — 행 규칙(#673): 묶음 머리글 · 띠 안의 행(옵션명 | 칸). 작은 컨트롤은 칸 열 오른쪽 끝 ----
        bar = theme.METRICS["barControl"]

        # ---- 일반 — 「앱」 언어 · 테마 · 애니메이션(앱 설정, #649) / 「다운로드가 끝나면」 다운로드 후 동작 · 알림 ----
        general = self.page["general"]
        self.generalRows = _RowStack(general, "generalGridLayout")
        self.appHeader = self.generalRows.header("app")
        self.languageLabel = _option_label(general)
        self.languageLabel.setObjectName("languageLabel")
        # 언어는 다음 실행부터 적용된다 — 같은 줄 선택 칸 바로 왼쪽에 흐린 안내 한 줄(#649 오너 실기). 행 높이는 48
        # 그대로다. 안내는 오른쪽 정렬로 칸에 붙고(ATTACHED_GAP), 옵션명 「언어」 오른쪽 빈 자리(라벨 열 남는 폭)까지
        # 쓴다(label_room). 그래도 옵션명과 부딪칠 만큼 좁으면 말줄임 · 잘렸을 때만 전체 글 툴팁
        self.languageBox = QWidget(general)
        self.languageBox.setObjectName("languageBox")
        languageLine = QHBoxLayout(self.languageBox)
        languageLine.setContentsMargins(0, 0, 0, 0)
        languageLine.setSpacing(ATTACHED_GAP)
        self.languageNote = ElidingLabel(self.languageBox, tip_when_elided=True)
        self.languageNote.setObjectName("languageNote")
        self.languageNote.setTextFormat(Qt.TextFormat.PlainText)
        self.languageNote.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.language = ChoiceCombo(self.languageBox)
        self.language.setObjectName("language")
        languageLine.addWidget(self.languageNote, 1)
        languageLine.addWidget(self.language, 0)
        self.generalRows.row(self.languageLabel, self.languageBox, label_room=True)
        self.themeLabel = _option_label(general)
        self.themeLabel.setObjectName("themeLabel")
        self.theme = ChoiceCombo(general)
        self.theme.setObjectName("theme")
        self.generalRows.row(self.themeLabel, self.theme)
        self.animationsRow = _CheckRow(general, card_display.ANIMATIONS_KEY)
        self.animations = self.animationsRow.check
        self.generalRows.row(self.animationsRow.label, self.animations)
        self.finishHeader = self.generalRows.header("finish")
        self.afterDownloadLabel = _option_label(general)
        self.afterDownloadLabel.setObjectName("afterDownloadLabel")
        self.afterDownload = ChoiceCombo(general)
        self.afterDownload.setObjectName("afterDownload")
        self.generalRows.row(self.afterDownloadLabel, self.afterDownload)
        self.finishNoticeRow = _CheckRow(general, "finishNotice")
        self.finishNotice = self.finishNoticeRow.check
        self.generalRows.row(self.finishNoticeRow.label, self.finishNotice)
        self.generalRows.end()

        # ---- 다운로드 — 「저장 위치」 기본 저장 위치 · 즐겨찾기 / 「새 카드 기본값」 기본 해상도(#646, 설계 §14.3) ·
        # 파일명 템플릿(#648) ----
        download = self.page["download"]
        self.downloadRows = _RowStack(download, "downloadGridLayout")
        self.saveHeader = self.downloadRows.header("save")
        self.downloadPathLabel = _option_label(download)
        self.downloadPathLabel.setObjectName("downloadPathLabel")
        # 경로 줄 — 카드 편집 창의 저장 위치 줄과 같은 부품(경로 · 찾기… · 기본 위치). 경로가 위 줄 전체를 쓰고 버튼은
        # 아래 줄이다 — 한 줄이면 창 최소폭에서 경로가 「/…」만 남는다. 버튼 줄은 두 끝이 경로 칸과 같고 둘이 반씩
        # 나눈다(오너 결정, #673). 경로 줄 ↔ 버튼 줄 · 버튼 사이는 ATTACHED_GAP — 한 덩어리로 읽힌다
        self.downloadPathRow = QWidget(download)
        self.downloadPathRow.setObjectName("downloadPathRow")
        pathRow = QVBoxLayout(self.downloadPathRow)
        pathRow.setContentsMargins(0, 0, 0, 0)
        pathRow.setSpacing(ATTACHED_GAP)
        self.downloadPath = PathLabel(self.downloadPathRow)
        self.downloadPath.setObjectName("downloadPath")
        self.downloadPath.setFixedHeight(bar)
        self.downloadPathBrowse = QPushButton(self.downloadPathRow)
        self.downloadPathBrowse.setObjectName("downloadPathBrowse")
        self.downloadPathDefault = QPushButton(self.downloadPathRow)
        self.downloadPathDefault.setObjectName("downloadPathDefault")
        pathButtons = QHBoxLayout()
        pathButtons.setContentsMargins(0, 0, 0, 0)
        pathButtons.setSpacing(ATTACHED_GAP)
        for button in (self.downloadPathBrowse, self.downloadPathDefault):
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            pathButtons.addWidget(button, 1)
        self._pathButtonWidth = _SameWidth(
            dialog, [self.downloadPathBrowse, self.downloadPathDefault], fixed=False
        )
        pathRow.addWidget(self.downloadPath)
        pathRow.addLayout(pathButtons)
        self.downloadRows.row(self.downloadPathLabel, self.downloadPathRow, wide=True)
        # 즐겨찾기 — 목록 | 버튼 다섯(더하기 · 별칭 · 위 · 아래 · 지우기). 끌기 없음(설계 §14.6)
        self.favoritesBox = QWidget(download)
        self.favoritesBox.setObjectName("favoritesBox")
        favoritesRow = QHBoxLayout(self.favoritesBox)
        favoritesRow.setContentsMargins(0, 0, 0, 0)
        self.favoriteList = FavoriteList(self.favoritesBox)
        # 옵션명 글자는 목록 첫 줄 글자 높이에 맞춘다
        self.favoritesLabel = _ListOptionLabel(download, self.favoriteList)
        self.favoritesLabel.setObjectName("favoritesLabel")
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
        self.downloadRows.row(self.favoritesLabel, self.favoritesBox, wide=True)
        self.newCardHeader = self.downloadRows.header("newCard")
        self.defaultResolutionLabel = _option_label(download)
        self.defaultResolutionLabel.setObjectName("defaultResolutionLabel")
        self.defaultResolution = ChoiceCombo(download)
        self.defaultResolution.setObjectName("defaultResolution")
        self.downloadRows.row(self.defaultResolutionLabel, self.defaultResolution)
        self._setupNameTemplate(download)
        self.downloadRows.end()

        # ---- 화면 — 「카드」 체크박스 둘(#645 · #649). 체크박스 행에서 누르는 곳은 옵션명 글자 + 상자(#673) ----
        display = self.page["display"]
        self.displayRowStack = _RowStack(display, "displayGridLayout")
        self.cardHeader = self.displayRowStack.header("card")
        self.displayRows: dict[str, _CheckRow] = {}
        self.displayChecks: dict[str, QCheckBox] = {}
        for key in DISPLAY_KEYS:
            check_row = _CheckRow(display, key)
            self.displayRowStack.row(check_row.label, check_row.check)
            self.displayRows[key] = check_row
            self.displayChecks[key] = check_row.check
        self.displayRowStack.end()

        # ---- 계정 — 「쿠키」 쿠키 두 칸 · 도움말(#649) ----
        account = self.page["account"]
        self.accountRows = _RowStack(account, "accountGridLayout")
        self.cookieHeader = self.accountRows.header("cookie")
        self.nidautLabel = _option_label(account)
        self.nidautLabel.setObjectName("nidautLabel")
        self.nidaut = TextField(parent=account)
        self.nidaut.setObjectName("nidaut")
        self.nidaut.setClearButtonEnabled(True)
        self.accountRows.row(self.nidautLabel, self.nidaut, wide=True)
        self.nidsesLabel = _option_label(account)
        self.nidsesLabel.setObjectName("nidsesLabel")
        self.nidses = TextField(parent=account)
        self.nidses.setObjectName("nidses")
        self.nidses.setClearButtonEnabled(True)
        self.accountRows.row(self.nidsesLabel, self.nidses, wide=True)
        self.helpButton = QPushButton(account)
        self.helpButton.setObjectName("helpButton")
        # 도움말 버튼은 구 폼의 라벨 자리(라벨 열)에 있었다 — 자리를 그대로 둔다
        self.accountRows.row(self.helpButton, None)
        self.accountRows.end()

        # ---- 고급 — 「로그」 상세 로그 · 로그 폴더 / 「설정」 설정 폴더 · 초기화 / 「정보」 버전 · 진단 정보(#649) ----
        advanced = self.page["advanced"]
        self.advancedRows = _RowStack(advanced, "advancedGridLayout")
        self.logHeader = self.advancedRows.header("log")
        self.verboseLogRow = _CheckRow(advanced, "verboseLog")
        self.verboseLog = self.verboseLogRow.check
        self.advancedRows.row(self.verboseLogRow.label, self.verboseLog)
        self.logsFolderLabel = _option_label(advanced)
        self.logsFolderLabel.setObjectName("logsFolderLabel")
        self.logsFolder = QPushButton(advanced)
        self.logsFolder.setObjectName("logsFolder")
        self.advancedRows.row(self.logsFolderLabel, self.logsFolder)
        self.settingsHeader = self.advancedRows.header("settings")
        self.settingsFolderLabel = _option_label(advanced)
        self.settingsFolderLabel.setObjectName("settingsFolderLabel")
        self.settingsFolder = QPushButton(advanced)
        self.settingsFolder.setObjectName("settingsFolder")
        self.advancedRows.row(self.settingsFolderLabel, self.settingsFolder)
        self.resetLabel = _option_label(advanced)
        self.resetLabel.setObjectName("resetSettingsLabel")
        self.resetButton = QPushButton(advanced)
        self.resetButton.setObjectName("resetSettings")
        self.advancedRows.row(self.resetLabel, self.resetButton)
        self.aboutHeader = self.advancedRows.header("about")
        self.versionLabel = _option_label(advanced)
        self.versionLabel.setObjectName("versionLabel")
        # 버전 글은 복사 버튼 왼쪽에 붙는다 — 개발 버전은 길어 좁은 창에서 줄인다(복사는 전체 글)
        self.versionBox = QWidget(advanced)
        self.versionBox.setObjectName("versionBox")
        versionRow = QHBoxLayout(self.versionBox)
        versionRow.setContentsMargins(0, 0, 0, 0)
        self.versionText = ElidingLabel(self.versionBox, tip_when_elided=True)
        self.versionText.setObjectName("versionText")
        self.versionText.setTextFormat(Qt.TextFormat.PlainText)
        self.versionText.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.versionCopy = _CopyButton(
            self.versionBox,
            "versionCopy",
            lambda: self.versionCopy.put(config.get_app_version()),
        )
        versionRow.addWidget(self.versionText, 1)
        versionRow.addWidget(self.versionCopy)
        self.advancedRows.row(self.versionLabel, self.versionBox, wide=True)
        self.diagnosticsLabel = _option_label(advanced)
        self.diagnosticsLabel.setObjectName("diagnosticsLabel")
        self.diagnostics = DiagnosticsReader(dialog)
        self.diagnosticsCopy = _CopyButton(advanced, "diagnosticsCopy", self.diagnostics.request)
        self.diagnostics.ready.connect(self.diagnosticsCopy.put)
        self.advancedRows.row(self.diagnosticsLabel, self.diagnosticsCopy)
        self.advancedRows.end()

        # 탭 안 선택 칸은 같은 폭 — 가장 넓은 선택지에 맞춘다(선택지를 채운 뒤 · 번역 뒤 다시 맞춘다). 기본 크기 규칙
        # (AdjustToContentsOnFirstShow)은 선택지를 채우기 전에 물은 sizeHint를 들고 있어 긴 선택지가 잘린다 — 선택지가
        # 바뀔 때마다 다시 재게 한다
        for combo in (self.language, self.afterDownload, self.defaultResolution, self.theme):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._comboWidths = [
            _SameWidth(
                dialog,
                [self.language, self.theme, self.afterDownload],
                fixed=True,
                measure=_combo_width,
            ),
            _SameWidth(dialog, [self.defaultResolution], fixed=True, measure=_combo_width),
        ]
        # 컨트롤 높이 32 — 선택 칸 · 입력 칸 · 경로 · 즐겨찾기 · 도움말 · 로그 폴더 버튼(대화상자 버튼은 아래)
        for widget in (
            self.language,
            self.afterDownload,
            self.defaultResolution,
            self.theme,
            self.nameTemplate,
            self.nidaut,
            self.nidses,
        ):
            widget.setFixedHeight(bar)
        for button in self.pages.findChildren(QPushButton):
            button.setFixedHeight(bar)

        for scroll in self.pageScroll.values():
            scroll.watchFocus()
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
        buttonLine = QHBoxLayout()
        buttonLine.setContentsMargins(margin, 0, margin, 0)
        buttonLine.addWidget(self.dialogButtonBox)
        self.settingLayout.addLayout(buttonLine)
        # 대화상자 버튼도 컨트롤 높이 32 · 모서리 6(#673) — 이 창 버튼에만 건다(편집 · 구간 · 확인 창은 그대로)
        for button in self.dialogButtonBox.buttons():
            button.setFixedHeight(bar)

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

    def _setupNameTemplate(self, page: QWidget) -> None:
        """파일명 템플릿 행 — 입력 칸 → 넣기 칩 3열 → 미리 보기 한 줄, 간격 `ATTACHED_GAP`(#648, 설계 §14.5).

        칩은 두 끝이 입력 칸과 같고 세 열 폭이 같다(가장 긴 칩이 최소폭). 칩은 마우스 초점을 받지 않는다 — 입력 칸의
        커서 자리가 남아 이어서 누르거나 칠 수 있다.
        """
        self.nameTemplateLabel = _option_label(page)
        self.nameTemplateLabel.setObjectName("fileNameTemplateLabel")
        self.nameTemplateBox = QWidget(page)
        self.nameTemplateBox.setObjectName("fileNameTemplateBox")
        box = QVBoxLayout(self.nameTemplateBox)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(ATTACHED_GAP)
        # 토큰을 색으로 보이고 한 덩어리로 다룬다 — 오류는 칸 테두리가 아니라 모르는 토큰의 면 · 아래 글로 보인다
        self.nameTemplate = TemplateField(NAME_TOKENS, self.nameTemplateBox)
        self.nameTemplate.setObjectName("fileNameTemplate")
        self.nameTemplate.setMaxLength(MAX_NAME_TEMPLATE)
        # 빈 칸은 기본 템플릿이다 — 비우면 흐린 글로 그 템플릿이 보인다(#648)
        self.nameTemplate.setPlaceholderText(DEFAULT_FILE_NAME_TEMPLATE)
        box.addWidget(self.nameTemplate)
        chips = QGridLayout()
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(ATTACHED_GAP)
        self.nameChips: dict[str, QPushButton] = {}  # 토큰 이름 → 넣기 칩
        for index, token in enumerate(NAME_TOKENS):
            chip = QPushButton(self.nameTemplateBox)
            chip.setObjectName(f"fileNameChip_{token}")
            chip.setProperty("role", "insert")
            chip.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            chip.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            chip.clicked.connect(lambda _checked=False, name=token: self.insertToken(name))
            chips.addWidget(chip, index // CHIP_COLUMNS, index % CHIP_COLUMNS)
            self.nameChips[token] = chip
        for column in range(CHIP_COLUMNS):
            chips.setColumnStretch(column, 1)
        self._chipWidth = _SameWidth(self, list(self.nameChips.values()), fixed=False)
        box.addLayout(chips)
        # 긴 이름은 띄어쓰기에서(없으면 글자 사이에서) 줄 바꿈해 다 보이고, 그래도 넘치면 마지막 줄 끝을 줄이고 툴팁에 전체 이름(#648)
        self.namePreview = ElidingLabel(
            self.nameTemplateBox, tip_when_elided=True, max_lines=PREVIEW_MAX_LINES
        )
        self.namePreview.setObjectName("fileNamePreview")
        self.namePreview.setTextFormat(Qt.TextFormat.PlainText)
        box.addWidget(self.namePreview)
        self.downloadRows.row(self.nameTemplateLabel, self.nameTemplateBox, wide=True)
        # Esc는 창을 닫는 키라 말풍선이 보이는 동안은 말풍선만 닫는다
        self.nameError = ErrorTip(self.nameTemplate, takes_escape=True)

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
        self.languageNote.setText(self.tr("Takes effect after restart"))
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
        self.nameTemplateLabel.setText(self.tr("File name template"))
        self.nameTemplate.setAccessibleName(self.tr("File name template"))
        # 토큰 → (칩 글, 툴팁) — 칩 글은 토큰 이름과 같은 말이다. 토큰 이름 · 칩 글 · 툴팁을 이 표 한 곳에서
        # 함께 정한다(오너 2026-12-03, #648)
        chip_texts = {
            "title": (self.tr("Title"), self.tr("The video's original title")),
            "resolution": (self.tr("Resolution"), self.tr("The chosen resolution, like 1080p")),
            "live_date": (self.tr("Live date"), self.tr("The day the stream went live")),
            "added_date": (
                self.tr("Date added"),
                self.tr("The day the video was added to the list"),
            ),
            "video_id": (
                self.tr("Video ID"),
                self.tr("The number at the end of the video address"),
            ),
            "channel": (self.tr("Channel"), self.tr("The channel name")),
        }
        for token, chip in self.nameChips.items():
            text, tip = chip_texts[token]
            chip.setText("+ " + text)
            chip.setToolTip(tip)
        self.themeLabel.setText(self.tr("Theme"))
        display_texts = {
            card_display.STATE_TINT_KEY: self.tr("Tint finished and failed cards"),
            card_display.COMPACT_THUMBNAIL_KEY: self.tr("Smaller thumbnails"),
        }
        for key, check_row in self.displayRows.items():
            check_row.setText(display_texts[key])
        self.animationsRow.setText(self.tr("Smooth animations"))
        self.finishNoticeRow.setText(self.tr("Show a notification"))
        self.verboseLogRow.setText(self.tr("Detailed logs"))
        self.logsFolder.setText(self.tr("Open"))
        self.settingsFolderLabel.setText(self.tr("Settings Folder"))
        self.settingsFolder.setText(self.tr("Open"))
        self.resetLabel.setText(self.tr("Reset all settings"))
        self.resetButton.setText(self.tr("Reset…"))
        self.versionLabel.setText(self.tr("Version"))
        self.versionText.setText(config.get_app_version())
        self.diagnosticsLabel.setText(self.tr("Diagnostic info"))
        # 같은 글의 버튼이 둘씩이라(열기 · 복사) 화면 낭독기가 어느 항목인지 읽게 한다
        for button, label in (
            (self.logsFolder, self.logsFolderLabel),
            (self.settingsFolder, self.settingsFolderLabel),
            (self.versionCopy, self.versionLabel),
            (self.diagnosticsCopy, self.diagnosticsLabel),
        ):
            button.setAccessibleDescription(label.text())
        for button in (self.versionCopy, self.diagnosticsCopy):
            button.setTexts(self.tr("Copy"), self.tr("Copied"))
        self.appHeader.setText(self.tr("App"))
        self.finishHeader.setText(self.tr("When downloads finish"))
        self.saveHeader.setText(self.tr("Save location"))
        self.newCardHeader.setText(self.tr("Defaults for new cards"))
        self.cardHeader.setText(self.tr("Cards"))
        self.cookieHeader.setText(self.tr("Cookies"))
        self.logHeader.setText(self.tr("Logs"))
        self.settingsHeader.setText(self.tr("Settings"))
        self.aboutHeader.setText(self.tr("About"))
        self._fitWidths()

    def _fitWidths(self) -> None:
        """탭 안 선택 칸 같은 폭 · 경로 버튼 반씩의 최소폭을 지금 글 · 선택지로 다시 맞춘다(#673)."""
        for same in (*self._comboWidths, self._pathButtonWidth, self._chipWidth):
            same.fit()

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

        self.finishNotice.setChecked(bool(settings.load_setting("finishNotice")))

        # 언어 이름은 그 언어로 쓴다 — 번역하지 않는다. 고르지 않았으면 시스템 언어를 보인다 — 손대지 않고 저장하면
        # 바뀐 키가 아니라 행을 쓰지 않는다(#649)
        self.language.addItem("English", "en_US")
        self.language.addItem("한국어", "ko_KR")
        index = self.language.findData(resolve_language(settings.load_setting("language")))
        if index != -1:
            self.language.setCurrentIndex(index)

        self.logsFolder.clicked.connect(self.openLogsFolder)
        self.verboseLog.setChecked(bool(settings.load_setting("verboseLog")))
        self.settingsFolder.clicked.connect(self.openSettingsFolder)
        self.resetButton.clicked.connect(self.resetSettings)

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
        self.favoriteList.selectionChanged.connect(self._revealFavorite)
        # 바뀐 값 비교(_initial)는 이 뒤에 생긴다 — 저장 켜짐은 맞추지 않고 목록 · 버튼만 그린다
        self.favoriteList.setEntries(self._favorites, 0)
        self._refreshFavoriteButtons()
        self.defaultResolution.addItem(self.tr("Highest"), "best")
        for resolution in settings.RESOLUTION_CHOICES[1:]:
            self.defaultResolution.addItem(f"{resolution}p", resolution)
        index = self.defaultResolution.findData(settings.load_setting("defaultResolution"))
        if index != -1:
            self.defaultResolution.setCurrentIndex(index)

        self.nameTemplate.setText(settings.load_setting("fileNameTemplate"))
        self.nameTemplate.end(False)  # 커서를 글 끝으로 — 자리는 UTF-16 단위라 len()이 아니다
        self._refreshNameTemplate()

        self.theme.addItem(self.tr("System"), "system")
        self.theme.addItem(self.tr("Dark"), "dark")
        self.theme.addItem(self.tr("Light"), "light")
        index = self.theme.findData(settings.load_setting("theme"))
        if index != -1:
            self.theme.setCurrentIndex(index)

        # 체크박스 — 지금 쓰는 값. 애니메이션을 고르지 않았으면 OS 값이다(설계 §14.4) — 손대지 않고 저장하면
        # 바뀐 키가 아니라 행을 쓰지 않는다. 바꿔 저장하면 그 뒤로는 OS를 보지 않는다
        checks = self.displayChecks
        checks[card_display.STATE_TINT_KEY].setChecked(
            bool(settings.load_setting(card_display.STATE_TINT_KEY))
        )
        checks[card_display.COMPACT_THUMBNAIL_KEY].setChecked(
            bool(settings.load_setting(card_display.COMPACT_THUMBNAIL_KEY))
        )
        self.animations.setChecked(card_display.animations_setting())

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
            # 빈 칸은 설정 검증(settings._name_template)이 기본 템플릿으로 바꿔 저장한다(#648)
            "fileNameTemplate": self.nameTemplate.text(),
            "theme": self.theme.currentData(),
            "finishNotice": self.finishNotice.isChecked(),
            "verboseLog": self.verboseLog.isChecked(),
            card_display.ANIMATIONS_KEY: self.animations.isChecked(),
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
        self.nameTemplate.textChanged.connect(self._onNameTemplateChanged)
        self.theme.currentIndexChanged.connect(self._refreshButtons)
        # 말풍선은 창의 자식이라 쪽이 굴러가거나 탭이 바뀌면 자리를 다시 맞춘다(#648)
        self.pageScroll["download"].verticalScrollBar().valueChanged.connect(self.nameError.follow)
        self.pages.currentChanged.connect(self.nameError.follow)
        for check in (
            self.animations,
            self.finishNotice,
            self.verboseLog,
            *self.displayChecks.values(),
        ):
            check.toggled.connect(self._refreshButtons)

    def _refreshButtons(self) -> None:
        """바뀐 값이 있고 파일명 템플릿이 쓸 수 있을 때만 저장을 켠다 — 취소는 늘 켜져 있다(오너 2026-11-27, #644 · #648)."""
        self.saveButton.setEnabled(self.canSave())

    def canSave(self) -> bool:
        """저장할 수 있는지 — 바뀐 값이 있고 파일명 템플릿에 오류가 없다(#648)."""
        return self.isDirty() and name_template_problem(self.nameTemplate.text()) is None

    def _onSaveShortcut(self) -> None:
        """Ctrl+S — 저장할 수 있으면 저장하고 닫는다."""
        if self.canSave():
            self.accept()

    # ---- 닫기 ----

    def accept(self) -> None:
        """바뀐 키만 한 번에 쓰고 닫는다 — 창을 연 뒤 다른 곳이 바꾼 키를 되돌리지 않는다 (#519).

        언어가 바뀐 키에 있으면 닫은 뒤 `languageChanged`를 낸다 — 언어는 다음 실행부터라 본 창이 한 번 알린다(#649).
        """
        if name_template_problem(self.nameTemplate.text()) is not None:
            return  # 저장 버튼 · Ctrl+S · 닫기 확인이 이미 막는다 — 부르는 길이 더 생겨도 쓰지 않는다(#648)
        changes = self.changes()
        if changes:
            settings.update_settings(changes)
        super().accept()
        if "language" in changes:
            self.languageChanged.emit()  # 창을 닫은 뒤 — 안내가 본 창 위에 뜬다(#649)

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
        save.setEnabled(self.canSave())  # 템플릿 오류가 있으면 저장 버튼처럼 꺼진다(#648)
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

    def _fitMaxWidth(self) -> None:
        """창 최대 폭을 행 칸 상한 + 창 바깥 여백 × 2로 묶는다 — 최소폭이 더 넓으면 최소폭이다(#673).

        넓은 창에서 탭 줄 · 저장 · 취소 오른쪽 끝이 행 칸 오른쪽 끝(창 폭 − 12)과 한 선에 서게 한다(오너 결정 — 설정 창을
        넓힐 까닭이 없다). 앞으로 넓은 칸이 늘어 최소폭이 상한을 넘으면 최소폭이 이긴다 — 최대 폭이 최소폭보다
        작으면 OS에 넘기는 최소 · 최대 크기가 서로 어긋나고 창이 내용을 자를 수 있다. 높이는 막지 않는다.

        최소폭은 레이아웃이 다시 잴 때마다 바뀐다(글꼴 · 번역 · QSS) — 보일 때와 레이아웃 요청마다 다시 부른다.
        """
        cap = ROWS_MAX_WIDTH + 2 * theme.METRICS["outerMargin"]
        least = max(self.minimumWidth(), self.settingLayout.totalMinimumSize().width())
        self.setMaximumWidth(max(cap, least))

    def _fitOpeningHeight(self) -> None:
        """처음 보일 때 창 높이를 가장 높은 탭이 다 보이는 높이로 — 화면 작업 영역을 넘으면 거기까지 (#676).

        창 최소 높이가 가장 높은 탭을 따라가지 않으므로 여는 높이는 따로 정한다. 제목 표시줄 · 테두리 높이는 OS가
        알려 준 값을 쓰고, 보이기 전에 알려 주지 않는 플랫폼이면 스타일의 제목 표시줄 높이로 대신한다.
        """
        for widget in self.pages.findChildren(QWidget):
            widget.ensurePolished()
            widget.updateGeometry()
        handle = self.windowHandle()
        margins = handle.frameMargins() if handle is not None else QMargins()
        frame = margins.top() + margins.bottom()
        if not frame:
            frame = self.style().pixelMetric(QStyle.PixelMetric.PM_TitleBarHeight)
        room = self._availableHeight() - frame
        self.resize(self.width(), min(self.sizeHint().height(), room))

    def sizeHint(self) -> QSize:
        """레이아웃이 바라는 크기 — 높이는 지금 창 폭에서 가장 높은 탭이 다 보이는 높이다.

        쪽의 sizeHint는 줄 바꿈 라벨(파일명 미리 보기)을 그 라벨이 바라는 폭, 곧 한 줄에 다 드는 폭에서 잰다. 지금 폭에서
        실제로 필요한 높이는 쪽의 heightForWidth다 — 쪽은 창 폭 전체를 쓴다(#648).
        """
        hint = super().sizeHint()
        if not hasattr(self, "page"):
            return hint  # setupUi 전
        width = self.width()
        hints = [page.sizeHint().height() for page in self.page.values()]
        needs = [
            page.heightForWidth(width) if page.hasHeightForWidth() else page_hint
            for page, page_hint in zip(self.page.values(), hints)
        ]
        return QSize(hint.width(), hint.height() - max(hints) + max(needs))

    def _availableHeight(self) -> int:
        """화면 작업 영역(작업 표시줄 · 독 제외) 높이 — 테스트가 화면을 주입하는 이음새다."""
        return self.screen().availableGeometry().height()

    def showEvent(self, event: QShowEvent) -> None:
        """보이기 직전에 창 최대 폭을 다시 맞춘다 — 레이아웃이 처음 최소폭을 정한 뒤다. 처음이면 여는 높이도 정한다."""
        self._fitMaxWidth()
        if not self._opened:
            self._opened = True
            self._fitOpeningHeight()
        super().showEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        """창이 닫히면 읽는 중인 진단 정보를 버린다 — 닫은 뒤 클립보드가 바뀌지 않게(#649). 최소화는 닫기가 아니다."""
        if not event.spontaneous():
            self.diagnostics.cancel()
        super().hideEvent(event)

    def event(self, event: QEvent) -> bool:
        """레이아웃 요청을 처리한 뒤 창 최대 폭을 다시 맞춘다 — 그때 최소폭이 바뀌었을 수 있다."""
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self._fitMaxWidth()
        return handled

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

    def _revealFavorite(self) -> None:
        """목록에 초점이 있을 때 고른 줄이 가려져 있으면 보이게 굴린다 — 화살표로 줄을 옮길 때 (#676)."""
        if self.favoriteList.hasFocus() and self.favoriteList.selected() != NO_SELECTION:
            row = self.favoriteList.row(self.favoriteList.selected())
            self.pageScroll["download"].ensureWidgetVisible(row, 0, 0)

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

    # ---- 파일명 템플릿 (#648) ----

    def insertToken(self, token: str) -> None:
        """입력 칸의 커서 자리(고른 글이 있으면 그 자리)에 `{토큰}`을 넣는다 — 길이 상한을 넘으면 넣지 않는다.

        입력 칸은 상한을 넘는 글의 앞부분만 넣으므로, 막지 않으면 토큰이 잘려 들어간다.
        """
        text = "{" + token + "}"
        # 입력 칸의 상한은 UTF-16 단위로 센다
        left = len((self.nameTemplate.text() + text).encode("utf-16-le")) // 2
        selected = len(self.nameTemplate.selectedText().encode("utf-16-le")) // 2
        if left - selected <= MAX_NAME_TEMPLATE:
            self.nameTemplate.insert(text)

    def _onNameTemplateChanged(self) -> None:
        self._refreshNameTemplate()
        self._refreshButtons()

    def _refreshNameTemplate(self) -> None:
        """입력 칸의 템플릿으로 미리 보기를 다시 쓰고 오류를 켜고 끈다.

        오류면 칸이 오류 상태이고(`setInvalid` — 공용 칸의 오류 테두리. 모르는 토큰은 오류색 면도 있다)
        등록 오류와 같은 툴팁이 뜨며 미리 보기는 빈 줄 하나다. 미리 보기 줄 수가 바뀌면 행 높이가 따라 바뀐다.
        """
        template = self.nameTemplate.text()
        problem = name_template_problem(template)
        invalid = problem is not None
        self.nameTemplate.setInvalid(invalid)
        if invalid:
            self.namePreview.setText("")
            self.nameError.show(self._nameProblemText(*problem))
            return
        self.nameError.hide()
        today = date.today()
        shown = preview_name(template, self._fixedSample(today), today)
        self.namePreview.setText(self.tr("Preview: {}").format(shown))

    def _nameProblemText(self, kind: str, found: str) -> str:
        """템플릿을 쓸 수 없는 까닭의 문구."""
        if kind == TEMPLATE_UNKNOWN_TOKEN:
            return self.tr("Unknown item: {}").format(found)
        if kind == TEMPLATE_TOO_LONG:
            return self.tr("The template is too long.")
        return self.tr("These characters can't be used in a file name: \\ / : * ? \" < > |")

    def _fixedSample(self, today: date) -> ContentItem:
        """미리 보기에 쓰는 견본 카드 — 제목 · 채널명은 화면 언어의 견본 글이다.

        나머지 견본 값은 모듈 머리의 `SAMPLE_*`다. 라이브 날짜는 `today`에서 `SAMPLE_LIVE_DAYS_AGO`일 앞이고,
        추가한 날짜는 미리 보기가 넘기는 `today`다(지금 추가하면 적힐 날 — 오너 2026-12-03).
        """
        live = today - timedelta(days=SAMPLE_LIVE_DAYS_AGO)
        metadata = {
            "title": self.tr("Weekend evening gaming stream"),
            "channelName": self.tr("DailyStream"),
            "createdDate": f"{live.isoformat()} {SAMPLE_LIVE_TIME}",
        }
        return ContentItem(SAMPLE_URL, metadata, [], SAMPLE_RESOLUTION, "", "", "video", None)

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
        """로그 폴더를 연다 (#181)."""
        self._openFolder(settings.logs_dir())

    def openSettingsFolder(self) -> None:
        """설정 폴더(앱 데이터 폴더)를 연다 (#649)."""
        self._openFolder(settings.data_dir())

    def _openFolder(self, path: str) -> None:
        """폴더를 연다 — 3-OS 공통으로 `QDesktopServices`를 쓴다. 못 열면 알린다 (#181)."""
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            message = self.tr("Could not open '{0}'.").format(path)
            QMessageBox.warning(self, self.tr("Warning"), message)

    def resetSettings(self) -> None:
        """확인을 받고 모든 설정 키를 지운 뒤 창을 닫는다 — 취소하면 아무 일도 없다 (#649).

        지우기가 예외로 실패하면 창이 그대로 남는다(저장과 같다). `settingsReset`은 창을 닫은 뒤에 낸다.
        """
        if not self.askReset():
            return
        settings.reset_settings()
        self.reject()
        self.settingsReset.emit()

    def askReset(self) -> bool:
        """초기화 확인 대화상자를 띄운다 — 초기화를 누르면 True. 기본 버튼(Enter)과 Esc는 취소다.

        열린 동안 `resetPrompt`에 둔다(테스트가 버튼을 누른다).
        """
        box = QMessageBox(self)
        box.setObjectName("settingsResetPrompt")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("Reset all settings"))
        box.setText(self.tr("Reset all settings to their defaults?"))
        box.setInformativeText(
            self.tr(
                "This also deletes your cookies and favorites.\n"
                "The language changes the next time you open the app."
            )
        )
        reset = box.addButton(self.tr("Reset"), QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        reset.setObjectName("resetConfirm")
        cancel.setObjectName("resetCancel")
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        watch_dialog_buttons(box)  # 키보드 초점에만 버튼 테두리(#622)
        self.resetPrompt = box
        try:
            box.exec()
        finally:
            self.resetPrompt = None
        clicked = box.clickedButton()
        box.deleteLater()
        return clicked is reset
