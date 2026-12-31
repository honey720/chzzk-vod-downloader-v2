"""되살린 카드의 첫 화면과 이어 넣기 게이트 — 실제 메인 창을 띄워 목록이 처음 그려진 때와 넣는 동안을 잰다."""

import math
from collections.abc import Iterator

import pytest
from PySide6.QtCore import QEvent, QObject
from PySide6.QtGui import QPaintEvent
from PySide6.QtWidgets import QApplication, QWidget
from pytestqt.qtbot import QtBot

import app.system.settings as settings_module
import app.widgets.card_list as view_module
from app.viewmodels import card_keeper
from app.views.main_window import VodDownloader
from app.widgets.card import ContentItemWidget
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels
from tests.support.card_db import seed_cards

pytestmark = pytest.mark.usefixtures("restores_cards")

CARDS = 60  # 최대화한 창에도 한 번에 다 들어가지 않는 장수


@pytest.fixture(autouse=True)
def _drop_windows(qapp: QApplication) -> Iterator[None]:
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture
def one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """첫 화면 뒤의 카드를 이벤트 루프 한 바퀴에 한 장씩 넣는다 — 넣는 중의 자리를 바퀴마다 잰다."""
    monkeypatch.setattr(card_keeper, "SLICE_SECONDS", 0.0)


def _seed(count: int = CARDS, channel: str = "채널", **values: object) -> None:
    """설정 `values`를 쓰고 제목이 00부터인 카드 `count`장을 저장한다."""
    settings_module.open_settings()
    if values:
        settings_module.update_settings(values)
    seed_cards([{"id": n + 1, "title": f"{n:02}", "channel": channel} for n in range(count)])


def _window(width: int, height: int, maximized: bool = False) -> dict:
    return {"x": 0, "y": 0, "width": width, "height": height, "maximized": maximized}


def _shown(view: view_module.ContentListView) -> list[tuple[str, int]]:
    """뷰포트에 걸친 카드의 (제목, 뷰포트 안 세로 자리)를 위에서부터."""
    offset, height = view.verticalScrollBar().value(), view.viewport().height()
    cards = [
        (card.item.title, card.y() - offset, card.height())
        for card in view.findChildren(ContentItemWidget)
        if card.isVisible()
    ]
    return sorted(
        ((title, y) for title, y, tall in cards if y + tall > 0 and y < height),
        key=lambda shown: shown[1],
    )


def _finish(qtbot: QtBot, win: VodDownloader) -> None:
    qtbot.waitUntil(lambda: not win.cardKeeper.isRestoring(), timeout=20_000)
    QApplication.processEvents()


@pytest.fixture
def first_paint(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """목록이 처음 그려진 때의 보이는 카드 · 뷰포트 높이 · 카드 수를 적는다."""
    seen: list[dict] = []
    paint = view_module._Overlay.paintEvent

    def noted(overlay: QWidget, event: QPaintEvent) -> None:
        view = overlay.parentWidget()
        if not seen:
            seen.append(
                {
                    "shown": _shown(view),
                    "height": view.viewport().height(),
                    "count": view._model.rowCount(),
                }
            )
        paint(overlay, event)

    monkeypatch.setattr(view_module._Overlay, "paintEvent", noted)
    return seen


@pytest.mark.parametrize("sort", ["added:asc", "title:desc"])
@pytest.mark.parametrize("maximized", [False, True], ids=["normal", "maximized"])
def test_first_paint_is_already_full(
    qtbot: QtBot, first_paint: list[dict], maximized: bool, sort: str
) -> None:
    """창이 처음 그려질 때 첫 화면이 보이는 차례의 카드로 차 있어야 한다.

    60장, 낮은 보통 창 · 최대화, 추가된 순서 · 제목 내림차순 -> 뷰포트 끝까지 카드, 다 넣은 뒤와 같은 화면,
    모두 넣지는 않음
    """
    _seed(sortOrder=sort, window=_window(600, 300, maximized))
    win = VodDownloader()
    qtbot.waitUntil(lambda: bool(first_paint))
    [first] = first_paint
    cell = view_module.CARD_CELL

    room = math.ceil(first["height"] / cell)
    titles = [f"{n:02}" for n in range(CARDS)]
    expected = titles[::-1] if sort == "title:desc" else titles
    assert [title for title, _ in first["shown"]] == expected[:room]
    assert first["shown"][-1][1] + cell >= first["height"]
    assert first["count"] < CARDS
    _finish(qtbot, win)
    assert _shown(win.listView) == first["shown"]
    assert win.contentManager.model.rowCount() == CARDS


def test_year_is_decided_while_the_window_opens(qtbot: QtBot) -> None:
    """좁은 창에서 되살린 카드의 날짜 연도는 창을 띄우는 동안 이미 빠져 있어야 한다.

    긴 채널명 카드 5장, 창 최소 폭 -> 창을 만든 직후(이벤트 루프 전)와 다 넣은 뒤 모두 연도 없음
    """
    _seed(5, channel="가나다라마바사아자차카타파하" * 4, window=_window(1, 300))
    win = VodDownloader()
    at_open = win.listView.showsYear()
    _finish(qtbot, win)
    qtbot.wait(50)

    assert not win.listView.showsYear(), "전제: 이 폭에는 연도가 들어가지 않는다"
    assert not at_open


@pytest.mark.parametrize("place", ["middle", "end"])
@pytest.mark.parametrize("sort_again", [False, True], ids=["append", "above"])
def test_visible_cards_stay_while_the_rest_come_in(
    qtbot: QtBot, one_at_a_time: None, place: str, sort_again: bool
) -> None:
    """나머지 카드를 넣는 동안 보이는 카드와 그 자리가 바뀌지 않아야 한다.

    20장이 들어왔을 때 가운데 · 맨 끝으로 스크롤
    정렬 그대로(아래에 붙음) -> 바퀴마다 보이는 카드와 뷰포트 안 자리가 모두 같음
    상태순으로 바꿈(위와 보이는 카드 사이에도 끼움) -> 바퀴마다 맨 위 카드와 그 자리가 같음
    """
    settings_module.open_settings()
    states = ("failed", "waiting")
    seed_cards([{"id": n + 1, "title": f"{n:02}", "state": states[n % 2]} for n in range(CARDS)])
    settings_module.update_settings({"window": _window(600, 300)})
    win = VodDownloader()
    view, model = win.listView, win.contentManager.model
    qtbot.waitUntil(lambda: model.rowCount() >= 20)
    if sort_again:
        win.contentManager.order.setSort("state", descending=False)
        QApplication.processEvents()
    bar = view.verticalScrollBar()
    cell = view_module.CARD_CELL
    bar.setValue(bar.maximum() if place == "end" else bar.maximum() // cell // 2 * cell)
    before, count, height = _shown(view), model.rowCount(), bar.maximum()
    assert bar.value() > 0 and win.cardKeeper.isRestoring(), "전제: 스크롤했고 넣을 카드가 남았다"

    held = 1 if sort_again else len(before)
    seen = []
    while win.cardKeeper.isRestoring():
        QApplication.processEvents()
        seen.append(_shown(view))
    QApplication.processEvents()

    assert model.rowCount() == CARDS > count and bar.maximum() > height
    assert [shown for shown in [*seen, _shown(view)] if shown[:held] != before[:held]] == []


def test_new_sort_shows_its_first_cards_at_once(qtbot: QtBot, one_at_a_time: None) -> None:
    """넣는 중에 정렬을 바꾸면 맨 위 화면이 그 자리에서 새 정렬의 첫 카드로 차야 한다.

    60장을 넣는 중 제목 내림차순 -> 다음 바퀴 전에 59부터, 다 넣은 뒤에도 같은 화면
    """
    _seed(window=_window(600, 300))
    win = VodDownloader()
    QApplication.processEvents()
    assert win.cardKeeper.isRestoring(), "전제: 넣을 카드가 남아 있다"

    win.contentManager.order.setSort("title", descending=True)
    now = _shown(win.listView)

    room = math.ceil(win.listView.viewport().height() / view_module.CARD_CELL)
    assert [title for title, _ in now] == [f"{CARDS - 1 - n:02}" for n in range(room)]
    _finish(qtbot, win)
    assert _shown(win.listView) == now


@pytest.mark.parametrize("sort", [None, "title"], ids=["filter", "filter-and-sort"])
def test_new_filter_shows_its_first_cards_at_once(
    qtbot: QtBot, one_at_a_time: None, sort: str | None
) -> None:
    """넣는 중에 필터를 켜면 맨 위 화면이 그 자리에서 필터에 맞는 첫 카드로 차야 한다.

    60장 가운데 30~39만 완료, 완료 필터(· 제목 내림차순) -> 다음 바퀴 전에 30부터(39부터), 다 넣은 뒤에도 같은 화면
    """
    settings_module.open_settings()
    settings_module.update_settings({"window": _window(600, 300)})
    done = range(30, 40)
    seed_cards(
        [
            {"id": n + 1, "title": f"{n:02}", **({"state": "finished"} if n in done else {})}
            for n in range(CARDS)
        ]
    )
    win = VodDownloader()
    QApplication.processEvents()
    assert win.cardKeeper.isRestoring(), "전제: 넣을 카드가 남아 있다"

    win.contentManager.order.setFilter("finished")
    if sort:
        win.contentManager.order.setSort(sort, descending=True)
    now = _shown(win.listView)

    room = math.ceil(win.listView.viewport().height() / view_module.CARD_CELL)
    assert room < len(done), "전제: 완료 카드가 한 화면을 넘는다"
    expected = [f"{n:02}" for n in (reversed(done) if sort else done)]
    assert [title for title, _ in now] == expected[:room]
    _finish(qtbot, win)
    assert _shown(win.listView) == now


def test_new_sort_while_scrolled_keeps_the_scrolled_place(
    qtbot: QtBot, one_at_a_time: None
) -> None:
    """스크롤한 채 정렬을 바꾸면 그 자리에 온 카드가 새 첫 화면을 끼운 뒤에도 그 자리에 있어야 한다.

    20장 이상 들어왔을 때 세 칸 스크롤, 제목 내림차순 -> 들어온 카드의 내림차순 넷째가 뷰포트 맨 위
    """
    _seed(window=_window(600, 300))
    win = VodDownloader()
    view, model = win.listView, win.contentManager.model
    qtbot.waitUntil(lambda: model.rowCount() >= 20)
    first, second = (view.widgetFor(item) for item in model.items[:2])
    loaded = sorted((item.title for item in model.items), reverse=True)
    view.verticalScrollBar().setValue(3 * (second.y() - first.y()) + first.y())
    assert win.cardKeeper.isRestoring(), "전제: 넣을 카드가 남아 있다"

    win.contentManager.order.setSort("title", descending=True)

    assert loaded[0] != f"{CARDS - 1:02}" and model.rowCount() > len(loaded)
    tops = [title for title, y in _shown(view) if y >= -view_module.CARD_CELL // 2]
    assert tops[0] == loaded[3]


class _Hides(QObject):
    """지켜보는 위젯이 숨은 횟수를 센다."""

    count = 0

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        self.count += event.type() == QEvent.Type.Hide
        return False


@pytest.fixture
def placements(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """카드 열이 모든 카드를 배치할 때마다 그때의 항목 수를 적는다."""
    counts: list[int] = []
    place = view_module._CardColumn.setGeometry

    def noted(column: view_module._CardColumn, rect: object) -> None:
        counts.append(column.count())
        place(column, rect)

    monkeypatch.setattr(view_module._CardColumn, "setGeometry", noted)
    return counts


def test_the_rest_come_in_batches_without_hiding_the_list(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, placements: list[int]
) -> None:
    """나머지 카드는 묶음으로 들어오고, 배치는 카드마다가 아니라 묶음마다 하며, 목록을 숨기지 않아야 한다.

    60장, 묶음 시간 10초(시간이 장수를 줄이지 않음) -> 묶음마다 앞의 두 배, 넣는 동안 배치 0번, 숨김 0번
    """
    monkeypatch.setattr(card_keeper, "SLICE_SECONDS", 10.0)
    _seed(window=_window(600, 300))
    win = VodDownloader()
    model = win.contentManager.model
    hides = _Hides()
    win.listView._container.installEventFilter(hides)
    left = CARDS - model.rowCount()
    batches: list[int] = []
    during: list[int] = []  # 묶음을 넣는 동안의 배치 횟수
    began = [0]

    def on_inserted(_item: object) -> None:
        batches[-1] += 1
        during[-1] = len(placements) - began[0]

    def on_fill(on: bool) -> None:
        if on:
            batches.append(0)
            during.append(0)
            began[0] = len(placements)

    model.fillChanged.connect(on_fill)
    model.itemInserted.connect(on_inserted)
    _finish(qtbot, win)

    expected, size = [], 1
    while sum(expected) < left:
        expected.append(min(size, left - sum(expected)))
        size *= 2
    assert batches == expected
    assert during == [0] * len(expected)
    assert hides.count == 0


def test_slow_batch_makes_the_next_one_smaller(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """한 묶음이 정한 시간보다 오래 걸리면 다음 묶음의 장수가 줄어야 한다.

    한 장에 1초씩 가는 시계, 묶음 시간 4초 -> 장수 1 · 2 · 4 · 4 · …, 마지막은 남은 만큼
    """
    clock = [0.0]
    monkeypatch.setattr(card_keeper.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(card_keeper, "SLICE_SECONDS", 4.0)
    _seed(window=_window(600, 300))
    win = VodDownloader()
    model = win.contentManager.model
    left = CARDS - model.rowCount()
    batches: list[int] = []

    def on_inserted(_item: object) -> None:
        clock[0] += 1.0
        batches[-1] += 1

    model.fillChanged.connect(lambda on: batches.append(0) if on else None)
    model.itemInserted.connect(on_inserted)
    _finish(qtbot, win)

    full, rest = divmod(left - 3, 4)
    assert batches == [1, 2, *[4] * full, *([rest] if rest else [])]
    assert model.rowCount() == CARDS
