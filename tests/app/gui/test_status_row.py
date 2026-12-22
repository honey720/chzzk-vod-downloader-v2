"""카드 3줄 위젯 하나(`StatusRow`) — 레이아웃 요청 없음 · 자리별 툴팁 · 접근성 · 상태 색 (#232).

접는 차례와 경계 폭은 `test_card_c3.py::TestFoldOrder`가, 줄 안 배치는 `test_card_layout.py`가 잰다.
"""

from collections.abc import Iterator

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QAccessible, QMouseEvent
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

import CVDv2 as main_module
import app.theme as theme
from app.viewmodels.content_item import ContentItem
from app.widgets import tip_bubble
from app.widgets.status_row import RowPart
from app.widgets.card import ContentItemWidget
from core.models.download_state import DownloadState
from core.models.plan import TimeRange
from tests.app.gui.card_helpers import (
    ROOMY_WIDTH,
    bubble_text_for,
    enter,
    hover_from_tests_only,
    leave,
    resize_to,
    unfold,
)
from tests.app.gui.window_resize import resize_synced

OTHER_PATH = "D:/vod/lck"
REASON = "Failed to save file · Check the free space\nDetail line"
TIP_DELAY_MS = 40  # 글 툴팁 지연 대신 거는 값(ms)


@pytest.fixture(autouse=True)
def _card_world(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """제품 QSS · 다크 테마로 놓고 기본 저장 위치를 "C:/dl"로 둔다 — 끝나면 앱 상태를 되돌린다."""
    hover_from_tests_only(monkeypatch)  # 호버한 카드는 폭이 바뀔 때마다 버튼 상자를 다시 놓는다
    monkeypatch.setattr("app.widgets.card._global_download_path", "C:/dl")
    monkeypatch.setattr(tip_bubble, "TEXT_TIP_DELAY_MS", TIP_DELAY_MS)
    scheme = "light" if theme.current_tokens() is theme.LIGHT else "dark"
    before = qapp.palette(), qapp.styleSheet()
    theme.apply_color_scheme(qapp, "dark", main_module.resource_path(theme.QSS_RELATIVE_PATH))
    tip_bubble.hide_tip()
    yield
    tip_bubble.hide_tip()
    theme.set_color_scheme(scheme)
    qapp.setPalette(before[0])
    qapp.setStyleSheet(before[1])


def _item(state: DownloadState, path: str = OTHER_PATH) -> ContentItem:
    metadata = {
        "title": "제목",
        "category": "",
        "channelName": "채널",
        "createdDate": "",
        "duration": 3600,
    }
    item = ContentItem("", metadata, [], None, "", path, "video", None)
    item.resolution = 1080
    item.total_size = "200.00 MB"
    item.downloadState = state
    item.download_progress = 42
    item.download_size = 50 * 1024 * 1024
    item.download_speed = "18.4 MB/s"
    item.download_remain_time = "00:06:00"
    item.selections = (TimeRange(0, 600), TimeRange(1200, 1800))
    if state == DownloadState.FAILED:
        item.stateMessage = REASON
    return item


def _card(qtbot: QtBot, state: DownloadState, path: str = OTHER_PATH) -> ContentItemWidget:
    card = ContentItemWidget(_item(state, path), 0)
    qtbot.addWidget(card)
    card.setData(card.item, 0)
    resize_to(card, ROOMY_WIDTH)
    return card


def _hovered_card(qtbot: QtBot, state: DownloadState, path: str = OTHER_PATH) -> ContentItemWidget:
    """포인터가 들어간 카드 — 툴팁 필터는 카드에 처음 들어갈 때 걸린다."""
    card = _card(qtbot, state, path)
    enter(card)
    return card


def _move(
    part: RowPart, buttons: Qt.MouseButton = Qt.MouseButton.NoButton, at_end: bool = False
) -> None:
    """포인터가 줄 안에서 그 항목의 가운데(`at_end`면 오른쪽 끝)로 옮겨 간 이벤트를 줄 위젯에 보낸다(포인터는 옮기지 않는다)."""
    row = part.row()
    rect = part.geometry()
    pos = QPointF(rect.right() if at_end else rect.center().x(), rect.center().y())
    event = QMouseEvent(
        QEvent.Type.MouseMove,
        pos,
        row.mapToGlobal(pos),
        Qt.MouseButton.NoButton,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(row, event)


class _LayoutRequests(QObject):
    """받은 `LayoutRequest`를 받은 위젯 이름으로 적는 앱 이벤트 필터."""

    def __init__(self) -> None:
        super().__init__()
        self.names: list[str] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.LayoutRequest:
            self.names.append(watched.objectName() or type(watched).__name__)
        return False


class TestNoLayoutWork:
    """창 폭이 바뀌어 3줄이 접혀도 위젯을 보이고 숨기거나 레이아웃을 다시 부르지 않는다."""

    @pytest.mark.parametrize("state", [DownloadState.RUNNING, DownloadState.FAILED])
    def test_folding_the_row_asks_for_no_layout(
        self,
        qapp: QApplication,
        qtbot: QtBot,
        monkeypatch: pytest.MonkeyPatch,
        state: DownloadState,
    ) -> None:
        """카드 폭이 바뀌어 3줄 모양이 바뀌면 `setVisible` · `QLabel.setText` · 레이아웃 요청이 0이어야 한다.

        다른 저장 위치 · 구간 둘 카드, 2400px → 접히지 않는 가장 좁은 폭에서 40px씩 여덟 번 좁힘
        -> 3줄 모양(글 · 보이는 항목)이 둘 이상, 세 수 모두 0
        """
        host = QWidget()
        qtbot.addWidget(host)
        card = ContentItemWidget(_item(state), 0)
        card.setData(card.item, 0)
        column = QVBoxLayout(host)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(card)
        resize_synced(host, ROOMY_WIDTH, 200)
        host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        host.setFocus()  # 초점이 있는 카드는 폭이 바뀔 때마다 버튼 상자를 다시 놓는다
        host.show()
        for _ in range(3):  # 처음 보일 때의 레이아웃 요청을 다 흘려보낸다
            qapp.processEvents()
        assert not card.hoverBox.isVisible(), "전제: 카드 버튼 상자가 숨어 있다"
        chrome = card.width() - card.statusRow.width()
        need = sum(p.width() + 4 for p in card.statusRow.parts() if not p.isHidden())

        calls: list[str] = []
        real_visible, real_text = QWidget.setVisible, QLabel.setText
        monkeypatch.setattr(
            QWidget, "setVisible", lambda w, on: (calls.append("setVisible"), real_visible(w, on))
        )
        monkeypatch.setattr(
            QLabel, "setText", lambda w, text: (calls.append("setText"), real_text(w, text))
        )
        requests = _LayoutRequests()
        qapp.installEventFilter(requests)
        shapes = set()
        try:
            for step in range(9):
                resize_synced(
                    host, max(chrome + need - 40 * step, card.minimumSizeHint().width()), 200
                )
                qapp.processEvents()
                parts = card.statusRow.parts()
                shapes.add(
                    (card.statusLabel.text(), card.fileSizeLabel.text())
                    + tuple(p.isHidden() for p in parts)
                )
        finally:
            qapp.removeEventFilter(requests)

        assert len(shapes) >= 2, "전제: 줄이는 동안 3줄 모양이 바뀌었다"
        assert calls == []
        assert requests.names == []

    def test_row_size_does_not_follow_the_text(self, qtbot: QtBot) -> None:
        """3줄의 글이 길어져도 줄 위젯이 레이아웃에 청하는 크기가 같아야 한다.

        상태 글 "a" → "a" × 500 -> sizeHint · minimumSizeHint가 앞뒤로 같다
        """
        card = _card(qtbot, DownloadState.WAITING)
        row = card.statusRow
        row.status.setText("a")
        before = row.sizeHint(), row.minimumSizeHint()
        row.status.setText("a" * 500)
        assert (row.sizeHint(), row.minimumSizeHint()) == before


class TestTipPerPart:
    """툴팁은 포인터가 있는 항목의 것이다."""

    def test_tip_follows_the_pointer_from_part_to_part(self, qtbot: QtBot) -> None:
        """줄 안에서 포인터가 다른 항목으로 가면 옛 툴팁이 닫히고 지연 뒤 새 항목의 툴팁이 떠야 한다.

        실패 카드(사유 전문 REASON · 저장 위치 "D:/vod/lck"): 상태 글 들어감 → 폴더 아이콘 → 정보 글
        -> REASON, 옮긴 직후 없음, "D:/vod/lck", 정보 글에서는 지연의 세 배 뒤에도 없음
        """
        card = _hovered_card(qtbot, DownloadState.FAILED)
        enter(card.statusLabel)
        qtbot.waitUntil(lambda: bubble_text_for(card.statusLabel) == REASON, timeout=2000)
        _move(card.pathIcon)
        assert bubble_text_for(card.pathIcon) is None
        qtbot.waitUntil(lambda: bubble_text_for(card.pathIcon) == OTHER_PATH, timeout=2000)
        _move(card.fileSizeLabel)
        qtbot.wait(3 * TIP_DELAY_MS)
        assert card.statusRow.pointedPart() is card.fileSizeLabel
        bubble = tip_bubble.current_bubble()
        assert bubble is None or not bubble.isVisible()

    def test_moving_inside_one_part_keeps_the_tip(self, qtbot: QtBot) -> None:
        """같은 항목 안에서 포인터가 움직이면 떠 있는 툴팁이 그대로여야 한다.

        저장 위치 글 들어감 → 툴팁 뜸 → 같은 글 안 이동 -> 이동 직후에도 "D:/vod/lck"
        """
        card = _hovered_card(qtbot, DownloadState.WAITING)
        enter(card.directoryLabel)
        qtbot.waitUntil(lambda: bubble_text_for(card.directoryLabel) == OTHER_PATH, timeout=2000)
        _move(card.directoryLabel)
        assert bubble_text_for(card.directoryLabel) == OTHER_PATH

    def test_tip_sits_by_the_part_not_the_row(self, qtbot: QtBot) -> None:
        """툴팁의 대상 사각형이 줄 전체가 아니라 포인터가 있는 항목의 자리여야 한다.

        저장 위치 글 들어감 -> tipRect 왼쪽 위 = 그 글 왼쪽 위의 전역 좌표, 크기 = 그 글의 크기
        """
        card = _hovered_card(qtbot, DownloadState.WAITING)
        enter(card.directoryLabel)
        rect = card.statusRow.tipRect()
        spot = card.directoryLabel.geometry()
        assert spot.width() < card.statusRow.width()
        assert rect.topLeft() == card.statusRow.mapToGlobal(spot.topLeft())
        assert rect.size() == spot.size()

    def test_tip_closes_when_the_part_leaves_the_pointer(self, qtbot: QtBot) -> None:
        """카드가 좁아져 포인터 밑 항목이 숨으면 그 툴팁이 닫혀야 한다.

        저장 위치 글에 툴팁이 뜬 카드를 저장 위치 이름이 접히는 폭으로 -> 말풍선이 그 글에 없음 · 안 보임
        """
        card = _hovered_card(qtbot, DownloadState.WAITING)
        width = unfold(card)
        label = card.directoryLabel
        enter(label)
        qtbot.waitUntil(lambda: bubble_text_for(label) == OTHER_PATH, timeout=2000)
        resize_to(card, width - 1)
        assert label.isHidden(), "전제: 저장 위치 이름이 접혔다"
        assert card.statusRow.pointedPart() is not label
        assert bubble_text_for(label) is None

    def test_tip_closes_when_another_part_slides_under_the_pointer(self, qtbot: QtBot) -> None:
        """접는 단계는 그대로인 채 폭이 줄어 포인터 밑에 다른 항목이 오면 옛 항목의 툴팁이 닫혀야 한다 (#845).

        2400px 대기 카드, 저장 위치 글 가운데에서 툴팁이 뜸 → 두 글의 가운데 사이 거리만큼 좁힘
        -> 3줄 모양 그대로, 포인터 밑 항목 = 정보 글, 줄의 툴팁 "", 말풍선 안 보임
        """
        card = _hovered_card(qtbot, DownloadState.WAITING)
        row, folder, info = card.statusRow, card.directoryLabel, card.fileSizeLabel

        def shape() -> list[tuple[bool, int]]:
            return [(part.isHidden(), part.width()) for part in row.parts()]

        enter(folder)
        qtbot.waitUntil(lambda: bubble_text_for(folder) == OTHER_PATH, timeout=2000)
        before = shape()
        slide = info.geometry().center().x() - folder.geometry().center().x()
        resize_to(card, card.width() - slide)
        assert shape() == before, "전제: 접는 단계가 그대로다"
        assert row.pointedPart() is info
        assert row.toolTip() == ""
        bubble = tip_bubble.current_bubble()
        assert bubble is None or not bubble.isVisible()

    def test_tip_stays_while_the_card_takes_new_data(self, qtbot: QtBot) -> None:
        """저장 위치가 접힌 카드가 같은 값을 다시 받으면 떠 있는 툴팁이 닫히지 않아야 한다.

        실패 카드(저장 위치 다름)를 저장 위치가 다 접히는 폭에 놓고 상태 글 오른쪽 끝에서 툴팁을 띄움 → setData
        -> setData 직후에도 말풍선 == REASON, 기다리는 위젯 없음
        """
        card = _hovered_card(qtbot, DownloadState.FAILED)
        width = unfold(card)
        while not card.pathIcon.isHidden():
            width -= 8
            resize_to(card, width)
        enter(card.statusLabel)
        qtbot.waitUntil(lambda: bubble_text_for(card.statusLabel) == REASON, timeout=2000)
        _move(card.statusLabel, at_end=True)  # 글이 잠깐만 줄어도 벗어나는 자리
        card.setData(card.item, 0)
        assert bubble_text_for(card.statusLabel) == REASON
        assert tip_bubble.tip_filter().pending() is None

    @pytest.mark.parametrize("active", [True, False])
    def test_a_part_that_comes_under_the_pointer_waits_only_in_the_active_window(
        self, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, active: bool
    ) -> None:
        """멈춘 포인터 밑에 저장 위치가 새로 놓이면 활성 창에서만 그 툴팁을 기다려야 한다.

        기본 저장 위치 카드에서 정보 글 바로 왼쪽(빈 자리)에 포인터 → 저장 위치 "D:/vod/lck"로 setData
        -> 포인터 밑 항목 = 저장 위치 글, 활성 창이면 기다리는 위젯 = 줄, 아니면 없음
        """
        card = _hovered_card(qtbot, DownloadState.WAITING, path="C:/dl")
        row = card.statusRow
        monkeypatch.setattr(type(row), "isActiveWindow", lambda _row: active)
        spot = QPoint(
            row.info.geometry().x() - 10, row.height() // 2
        )  # 간격 4 왼쪽, 폴더 이름 자리
        row.pointTip(spot)
        assert row.pointedPart() is None, "전제: 빈 자리다"
        card.item.download_path = OTHER_PATH
        card.setData(card.item, 0)
        assert row.pointedPart() is card.directoryLabel
        assert tip_bubble.tip_filter().pending() is (row if active else None)

    def test_elided_status_text_shows_the_whole_text(self, qtbot: QtBot) -> None:
        """상태 글이 잘리면 툴팁이 전체 글이고, 다 보이면 툴팁이 없어야 한다.

        받는 중 카드 2400px -> "", 상태 글을 300자로 바꿈 · 카드 최소폭 -> 300자 전체
        """
        card = _hovered_card(qtbot, DownloadState.RUNNING)
        assert not card.statusLabel.isElided()
        assert card.statusLabel.toolTip() == ""
        card.statusRow.status.setText("가" * 300)
        resize_synced(card.statusRow, 200, card.statusRow.height())
        assert card.statusLabel.isElided()
        enter(card.statusLabel)
        assert card.statusRow.toolTip() == "가" * 300
        leave(card.statusLabel)
        assert card.statusRow.toolTip() == ""

    def test_press_and_drag_does_not_switch_the_tip(self, qtbot: QtBot) -> None:
        """버튼을 누른 채 다른 항목으로 옮기면 툴팁 항목이 바뀌지 않아야 한다 — 뗀 뒤 움직이면 바뀐다.

        상태 글 들어감 → 왼쪽 버튼을 누른 채 저장 위치 글로 -> 상태 글, 버튼 없이 이동 -> 저장 위치 글
        """
        card = _hovered_card(qtbot, DownloadState.FAILED)
        enter(card.statusLabel)
        _move(card.directoryLabel, Qt.MouseButton.LeftButton)
        assert card.statusRow.pointedPart() is card.statusLabel
        _move(card.directoryLabel)
        assert card.statusRow.pointedPart() is card.directoryLabel


class TestAccessible:
    """화면 낭독기는 3줄을 글 하나로 읽는다 — 항목마다 있던 이름 · 설명이 남는다."""

    def test_name_reads_every_visible_part(self, qtbot: QtBot) -> None:
        """다 보이는 받는 중 카드면 접근성 이름에 상태 이름 · 상태 글 · 폴더 이름 · 정보 글이 차례로 있어야 한다.

        2400px -> Role StaticText, Name == "Downloading, <상태 글>, lck, <정보 글>", Description == 전체 경로
        """
        card = _card(qtbot, DownloadState.RUNNING)
        face = QAccessible.queryAccessibleInterface(card.statusRow)
        assert face.role() == QAccessible.Role.StaticText
        texts = ["Downloading", card.statusLabel.text(), "lck", card.fileSizeLabel.text()]
        assert all(texts)
        assert face.text(QAccessible.Text.Name) == ", ".join(texts)
        assert face.text(QAccessible.Text.Description) == OTHER_PATH

    def test_description_keeps_the_whole_failure_reason(self, qtbot: QtBot) -> None:
        """실패 카드면 접근성 이름이 "Failed"로 시작하고 설명에 사유 전문이 있어야 한다.

        사유 REASON(둘째 줄 있음) · 기본 저장 위치 -> Name 첫 항목 "Failed", Description == REASON
        """
        card = _card(qtbot, DownloadState.FAILED, path="C:/dl")
        face = QAccessible.queryAccessibleInterface(card.statusRow)
        assert face.text(QAccessible.Text.Name).split(", ")[0] == "Failed"
        assert face.text(QAccessible.Text.Description) == REASON

    def test_name_drops_what_the_row_folds_away(self, qtbot: QtBot) -> None:
        """저장 위치 이름이 접히면 접근성 이름에서 빠지고, 전체 경로는 폴더 아이콘의 설명으로 남아야 한다.

        접히지 않는 가장 좁은 폭 − 1 -> Name에 "lck" 없음, Description == "D:/vod/lck"
        """
        card = _card(qtbot, DownloadState.WAITING)
        resize_to(card, unfold(card) - 1)
        assert card.directoryLabel.isHidden() and card.pathIcon.isVisible(), "전제: 이름만 접혔다"
        face = QAccessible.queryAccessibleInterface(card.statusRow)
        assert "lck" not in face.text(QAccessible.Text.Name).split(", ")
        assert face.text(QAccessible.Text.Description) == OTHER_PATH


class TestLook:
    """글꼴 · 색은 전역 QSS와 테마 토큰에서 온다."""

    @pytest.mark.parametrize(
        ("state", "name"),
        [
            (DownloadState.WAITING, "waiting"),
            (DownloadState.RUNNING, "running"),
            (DownloadState.PAUSED, "paused"),
            (DownloadState.FINISHED, "finished"),
            (DownloadState.FAILED, "failed"),
        ],
    )
    @pytest.mark.parametrize("scheme", ["dark", "light"])
    def test_status_colour_follows_state_and_theme(
        self, qapp: QApplication, qtbot: QtBot, state: DownloadState, name: str, scheme: str
    ) -> None:
        """카드 상태 · 테마가 정해지면 상태 글을 그리는 색이 그 테마의 상태 토큰이어야 한다.

        상태 다섯 × 다크 · 라이트(카드를 띄운 뒤 전환) -> 줄 팔레트의 글자색 == state<상태> 토큰, 글 크기 == fontSizeMeta
        완료 · 실패는 카드 면에 색조가 있어 「색조 위」 토큰(state<상태>OnTint)이다
        """
        card = _card(qtbot, state)
        row = card.statusRow
        theme.apply_color_scheme(qapp, scheme, main_module.resource_path(theme.QSS_RELATIVE_PATH))
        tokens = theme.current_tokens()
        on_tint = "OnTint" if name in ("finished", "failed") else ""
        colour = row.palette().color(row.foregroundRole())
        assert colour.name() == tokens[f"state{name.capitalize()}{on_tint}"].lower()
        assert f"{row.font().pixelSize()}px" == tokens["fontSizeMeta"]

    def test_bigger_font_measures_the_parts_again(self, qtbot: QtBot) -> None:
        """줄의 글꼴이 커지면 정보 글의 폭이 새 글꼴의 글 폭 + 4가 되어야 한다.

        대기 카드 2400px, 글꼴 12px → 24px -> 정보 글 폭 == 새 글 폭 + 4, 오른쪽 끝 == 줄 오른쪽 끝
        """
        card = _card(qtbot, DownloadState.WAITING)
        row = card.statusRow
        before = row.info.width()
        row.setStyleSheet("font-size: 24px")
        info = row.info
        assert info.width() == info.fontMetrics().horizontalAdvance(info.text()) + 4
        assert info.width() > before
        assert info.geometry().x() + info.width() == row.width()


def test_clicks_on_the_row_reach_the_card(qtbot: QtBot) -> None:
    """3줄을 누르면 누름이 카드까지 가야 한다 — 줄 위젯이 삼키지 않는다.

    저장 위치 글 자리에 왼쪽 누름 -> 이벤트가 받아들여지지 않은 채 남는다(부모로 넘어간다)
    """
    card = _card(qtbot, DownloadState.WAITING)
    pos = QPointF(card.directoryLabel.geometry().center())
    event = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        pos,
        card.statusRow.mapToGlobal(pos),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    card.statusRow.mousePressEvent(event)
    assert not event.isAccepted()
