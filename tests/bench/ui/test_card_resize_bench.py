"""카드 목록 크기 변경 벤치마크 — 앱 리사이즈 · 끌기 · 끌기 끝 · 넣기 · 띄우기 (#793).

`CVDV2_BENCH=1`일 때만 돈다(`tests/conftest.py`). 측정값은 junit 속성 `bench`(JSON)로만 내보내고 파일을 쓰지
않는다. 단언은 기기와 상관없는 불변 조건만 한다 — 잡힌 예외 0, 목록 열 배치(`_CardColumn.setGeometry`)의 가장
깊은 겹 1, 앱 리사이즈의 배치 호출 수가 카드 수와 무관. 시간은 기록만 하고 단언하지 않는다.

시간 회차와 셈 회차를 나눈다 — 호출 수를 세는 래퍼가 시간을 늘리기 때문이다. 목록 열 배치 세기만은 창을
만들 때부터 끼운다(Qt가 부르는 가상 함수라 나중에 갈아 끼우면 옛 함수가 불린다). 회귀 테스트
`tests/app/gui/test_card_layout_reentry.py`(재귀 한도를 낮춘 300장)와 같은 불변 조건을 카드 1000장 · 기본 재귀
한도에서 다시 잰다.

U1(`mode=app`)은 끌기 알림을 목록에서 끊고 잰다. macOS 실제 화면(cocoa)에서는 앱이 부른 `resize()`도
spontaneous 크기 변경으로 돌아와 `WindowResizeWatch`가 끌기로 보기 때문이다. 끊지 않으면 U1이 「모든 카드 다시
놓기」가 아니라 끌기 미룸 경로를 잰다. 단계마다 목록이 끌기 중이 아닌지 단언해 경로가 바뀌면 바로 실패한다
(#803).

반복 수는 `CVDV2_BENCH_REPS`(기본 3)로 바꾼다. 카드 수 하나만 돌리려면 `-k n1000`처럼 id로 고른다.
"""

import json
import os
import time
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Never

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QEvent, QObject, QRect
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import QApplication, QBoxLayout, QLabel, QStyleFactory, QWidget

import CVDv2 as main_module
import app.theme as theme
import app.widgets.eliding_label as eliding_module
import app.widgets.card_list as view_module
from app.system import window_resize
from app.views.main_window import VodDownloader
from app.viewmodels.content_item import ContentItem
from app.widgets.card import ContentItemWidget
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import (
    drop_new_top_levels,
    hold_style,
    hover_from_tests_only,
    snapshot_top_levels,
    system_resize,
)

# 측정값은 junit 속성으로 내보낸다 — 저장소 junit 형식(xunit2)에서 경고가 나지만 속성은 그대로 남는다
pytestmark = pytest.mark.filterwarnings(
    "ignore:record_property is incompatible:pytest.PytestWarning"
)

HEIGHT = 700  # 창 높이(px)
START_WIDTH = 800  # 크기 변경 전 창 폭(px)
# 창 폭 6단계(px) — 좁혀 경로를 접었다가 넓혀 다시 보이게 하는 단계를 지난다(#232 조건)
STEPS = [700, 900, 500, 1100, 400, 800]
END_OTHER_WIDTH = 650  # 끌기 끝 폭이 시작 폭과 다른 경우의 마지막 폭(px)
CARD_COUNTS = [100, 300, 1000]  # 카드 수 — 첫 기준선(#232 · #791 측정)과 같은 값
REPS = int(os.environ.get("CVDV2_BENCH_REPS", "3"))  # 시간 회차 반복 수
INSERT_BATCH = 20  # 띄운 창에 한 번에 넣는 카드 수
# 앱 리사이즈 한 번에 허용하는 목록 열 배치 수 — 크기 변경 자체 1 + 놓는 중 미룬 무효화 1(#791)
PLACEMENTS_PER_STEP = 2
# 끄는 동안 일정 시간 크기 변경이 없으면 끌기 끝으로 본다 — 측정 중 타이머로 끝나지 않게 길게 둔다(ms)
QUIET_HOLD_MS = 600_000
# 만든 카드 글 — 좁은 폭에서 제목 · 경로가 말줄임된다. 실제 영상 제목 · 경로가 아니다
TITLE = "벤치마크 카드 제목 " + "가" * 60
FOLDER = "bench/아주 길고 긴 저장 폴더 이름/" + "나" * 30


@pytest.fixture(autouse=True)
def _production_qss(qapp) -> Iterator[None]:
    """실제 전역 QSS · 다크 테마로 재고, 끝나면 스타일 · 팔레트 · QSS를 되돌린다."""
    before_style = qapp.style().name()
    before_palette = qapp.palette()
    before_sheet = qapp.styleSheet()
    theme.set_color_scheme("dark")
    qapp.setStyle(theme.build_style())
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield
    qapp.setStyleSheet(before_sheet)
    qapp.setPalette(before_palette)
    qapp.setStyle(hold_style(QStyleFactory.create(before_style)))


@pytest.fixture(autouse=True)
def _drop_windows(qapp) -> Iterator[None]:
    """테스트가 띄운 창을 테스트 끝에 파괴한다."""
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """썸네일 요청이 네트워크로 나가지 않게 한다."""

    class _FailingSession:
        def head(self, *a: object, **k: object) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *a: object, **k: object) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())


@pytest.fixture(autouse=True)
def _hover_from_tests_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 hover는 테스트가 정한다 — 실제 포인터 자리에 기대지 않는다 (#587)."""
    hover_from_tests_only(monkeypatch)


@pytest.fixture(autouse=True)
def _hold_quiet_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    """끌기 끝 타이머가 측정 중에 울리지 않게 한다 — 끌기 끝은 테스트가 부른다."""
    monkeypatch.setattr(window_resize, "QUIET_MS", QUIET_HOLD_MS)


# ================================================================ 도우미


class _PlacementCounter:
    """목록 열 `setGeometry`의 호출 수와 가장 깊은 겹을 센다."""

    def __init__(self) -> None:
        self.calls = 0
        self.depth = 0
        self.maxDepth = 0

    def wrap(self, original: Callable[[view_module._CardColumn, QRect], None]) -> Callable:
        """`original`을 부르며 세는 함수를 돌려준다."""

        def counted(layout: view_module._CardColumn, rect: QRect) -> None:
            self.calls += 1
            self.depth += 1
            self.maxDepth = max(self.maxDepth, self.depth)
            try:
                original(layout, rect)
            finally:
                self.depth -= 1

        return counted

    def reset(self) -> None:
        """센 값을 비운다."""
        self.calls = 0
        self.maxDepth = 0


class _ResizeEvents(QObject):
    """카드 · 말줄임 라벨이 받은 크기 변경 이벤트와 모든 위젯이 받은 레이아웃 요청 이벤트 수를 센다."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: Counter = Counter()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        if event.type() == QEvent.Type.Resize:
            if isinstance(watched, ContentItemWidget):
                self.counts["card_resize"] += 1
            elif isinstance(watched, eliding_module.ElidingLabel):
                self.counts["label_resize"] += 1
        elif event.type() == QEvent.Type.LayoutRequest:
            self.counts["layout_request"] += 1
        return False


class _CallCounts:
    """클래스 메서드를 세는 래퍼로 갈아 끼우고 이름별 호출 수를 모은다."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.counts: Counter = Counter()
        self._monkeypatch = monkeypatch

    def wrap(self, owner: type, name: str, key: str) -> None:
        """`owner.name`을 부를 때마다 `key`를 하나 센다."""
        original = getattr(owner, name)
        counts = self.counts

        def counted(*args: object, **kwargs: object) -> object:
            counts[key] += 1
            return original(*args, **kwargs)

        self._monkeypatch.setattr(owner, name, counted)


def _item(index: int) -> ContentItem:
    item = ContentItem(
        f"https://example.invalid/video/{index + 1}",
        {
            "title": f"{TITLE} {index}",
            "category": "",
            "channelName": f"벤치마크 채널 {index % 17}",
            "createdDate": "2026-10-26 10:00:00",
            "duration": 3600,
        },
        [[1080, "u1080"]],
        None,
        "",
        FOLDER,
        "video",
        None,
    )
    item.downloadState = DownloadState.FINISHED if index % 2 else DownloadState.WAITING
    return item


def _settle() -> None:
    QApplication.processEvents()
    QApplication.processEvents()


def _new_hidden_window() -> VodDownloader:
    """빈 메인 창 — 만들 때 스스로 뜨므로 숨긴다."""
    win = VodDownloader()
    win.hide()
    win.resize(START_WIDTH, HEIGHT)
    return win


def _cards(win: VodDownloader) -> list[ContentItemWidget]:
    layout = win.listView.widget().layout()
    found = (layout.itemAt(index).widget() for index in range(layout.count()))
    return [card for card in found if isinstance(card, ContentItemWidget)]


def _cards_wrong_width(win: VodDownloader) -> int:
    """보이는 카드 가운데 폭이 목록 열의 카드 자리 폭과 다른 카드 수."""
    container = win.listView.widget()
    margins = container.layout().contentsMargins()
    width = container.width() - margins.left() - margins.right()
    return sum(1 for card in _cards(win) if not card.isHidden() and card.width() != width)


def _uses_window_messages(win: VodDownloader) -> bool:
    return win.resizeWatch.usesWindowMessages()


def _detach_resize_watch(win: VodDownloader) -> None:
    """창의 끌기 알림을 목록에서 끊는다 — 앱이 부른 `resize()`가 끌기 미룸 경로로 가지 않게 한다 (#803).

    macOS 실제 화면(cocoa)에서는 `win.resize()`도 spontaneous 크기 변경으로 돌아와 `WindowResizeWatch`가
    끌기로 본다. 창을 띄우기 전에 부른다.
    """
    win.resizeWatch.resizingChanged.disconnect(win.listView.setResizing)


def _step(win: VodDownloader, width: int, mode: str) -> None:
    if mode == "app":
        win.resize(width, HEIGHT)
    elif _uses_window_messages(win):
        win.windowHandle().resize(
            width, HEIGHT
        )  # Windows 창 메시지 갈래 — 끌기는 메시지로 시작했다
    else:
        system_resize(win, width)
    _settle()
    if mode == "app":
        assert not win.listView.isResizing()  # 모든 카드 다시 놓기를 잰다 — 끌기 미룸 경로가 아니다


def _begin_drag(win: VodDownloader) -> None:
    """끌기를 시작한다 — Windows 창 메시지 갈래면 시작 메시지, 아니면 잇단 창 시스템 크기 변경."""
    watch = win.resizeWatch
    if _uses_window_messages(win):
        watch.onSizeMoveMessage(int(win.winId()), window_resize.WM_ENTERSIZEMOVE)
    else:
        system_resize(win, win.width() - 1)
        system_resize(win, win.width() + 1)
    _settle()
    assert watch.isResizing()


def _end_drag(win: VodDownloader) -> None:
    """끌기를 끝낸다 — 미뤘던 카드가 모두 지금 폭으로 놓인다."""
    watch = win.resizeWatch
    if _uses_window_messages(win):
        watch.onSizeMoveMessage(int(win.winId()), window_resize.WM_EXITSIZEMOVE)
    else:
        watch._quiet.stop()
        watch._onQuiet()
    _settle()
    assert not watch.isResizing()


def _back_to_start(win: VodDownloader) -> None:
    win.resize(START_WIDTH, HEIGHT)
    _settle()


def _round(win: VodDownloader, mode: str, widths: list[int]) -> list[float]:
    """한 바퀴(끌기면 시작 · 끝 포함)를 돌고 단계별 시간(ms)을 돌려준다."""
    if mode == "drag":
        _begin_drag(win)
    times = []
    for width in widths:
        started = time.perf_counter()
        _step(win, width, mode)
        times.append((time.perf_counter() - started) * 1000)
    if mode == "drag":
        _end_drag(win)
    return times


def _ms(values: list[float]) -> list[float]:
    return [round(value, 1) for value in values]


def _record(record_property: Callable[[str, object], None], values: dict) -> None:
    values["platform"] = QApplication.platformName()
    values["reps"] = REPS
    record_property("bench", json.dumps(values, ensure_ascii=False, sort_keys=True))


def _exception_names(caught: list) -> list[str]:
    return [type(error).__name__ for _, error, _ in caught]


# ================================================================ U1 · U2 · U3 크기 변경


@pytest.mark.parametrize("mode", ["app", "drag"])
@pytest.mark.parametrize("cards", CARD_COUNTS, ids=[f"n{count:04d}" for count in CARD_COUNTS])
def test_bench_resize(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    cards: int,
    mode: str,
) -> None:
    """카드 목록 크기를 6단계 바꾸면 예외가 없고 목록 열 배치가 겹치지 않아야 한다 (#793 · #791).

    카드 100 · 300 · 1000장(대기 · 완료 번갈아), 다크 · 실제 전역 QSS, 기본 재귀 한도
    창 높이 700 · 폭 800에서 띄우고 → 폭 700 → 900 → 500 → 1100 → 400 → 800
    app: 끌기 알림을 목록에서 끊고 `win.resize()` · drag: 창 시스템 크기 변경(끌기 미루기 갈래) + 끌기 끝
    -> 잡힌 예외 0, app이면 단계마다 목록이 끌기 중 아님, `_CardColumn.setGeometry` 가장 깊은 겹 1, 끝난 뒤 폭이 다른 카드 0,
       app이면 6단계 배치 호출 수 ≤ 6 × 2(카드 수와 무관)
    """
    # 목록 열 배치 세기는 창을 만들기 전에 끼운다 — Qt가 부르는 가상 함수는 레이아웃이 생긴 뒤 갈아 끼우면
    # 옛 함수가 불린다. 한 바퀴에 십여 번이라 시간 회차에도 끼운 채 둔다
    placements = _PlacementCounter()
    monkeypatch.setattr(
        view_module._CardColumn, "setGeometry", placements.wrap(view_module._CardColumn.setGeometry)
    )
    with qtbot.capture_exceptions() as caught:
        win = _new_hidden_window()
        if mode == "app":
            _detach_resize_watch(win)
        started = time.perf_counter()
        for index in range(cards):
            win.contentManager.model.addItem(_item(index))
        win.show()
        _settle()
        build_s = time.perf_counter() - started
        assert win.isVisible()
        assert len(_cards(win)) == cards

        # 1) 시간 회차 — 래퍼 없이
        times = []
        end_same_ms = []
        for _ in range(REPS):
            times.append(_round(win, mode, STEPS))
            _back_to_start(win)
        end_other_ms = []
        if mode == "drag":
            for _ in range(REPS):
                _begin_drag(win)
                for width in STEPS:
                    _step(win, width, mode)
                started = time.perf_counter()
                _end_drag(win)
                end_same_ms.append((time.perf_counter() - started) * 1000)
                _back_to_start(win)
                _begin_drag(win)
                for width in [*STEPS, END_OTHER_WIDTH]:
                    _step(win, width, mode)
                started = time.perf_counter()
                _end_drag(win)
                end_other_ms.append((time.perf_counter() - started) * 1000)
                _back_to_start(win)

        # 2) 셈 회차 — 래퍼를 끼우고 한 바퀴
        calls = _CallCounts(monkeypatch)
        calls.wrap(QFontMetrics, "elidedText", "elidedText")
        calls.wrap(QFontMetrics, "horizontalAdvance", "horizontalAdvance")
        calls.wrap(QLabel, "setText", "label_set_text")
        calls.wrap(QWidget, "setVisible", "set_visible")
        calls.wrap(view_module._CardColumn, "_fitInPlace", "fitInPlace")
        calls.wrap(ContentItemWidget, "followWidth", "followWidth")
        calls.wrap(QBoxLayout, "itemAt", "itemAt")
        events = _ResizeEvents()
        QApplication.instance().installEventFilter(events)
        try:
            if mode == "drag":
                _begin_drag(win)
            placements.reset()
            calls.counts.clear()
            events.counts.clear()
            for width in STEPS:
                _step(win, width, mode)
            step_counts = Counter(calls.counts) + events.counts
            step_placements = placements.calls
            step_depth = placements.maxDepth
            end_same_counts: Counter = Counter()
            end_other_counts: Counter = Counter()
            deferred_other = 0
            if mode == "drag":
                before = Counter(calls.counts) + events.counts
                _end_drag(win)
                end_same_counts = Counter(calls.counts) + events.counts - before
                _back_to_start(win)
                _begin_drag(win)
                for width in [*STEPS, END_OTHER_WIDTH]:
                    _step(win, width, mode)
                deferred_other = _cards_wrong_width(win)  # 끄는 동안 옛 폭으로 남은 카드
                before = Counter(calls.counts) + events.counts
                _end_drag(win)
                end_other_counts = Counter(calls.counts) + events.counts - before
            round_depth = placements.maxDepth
        finally:
            QApplication.instance().removeEventFilter(events)
        wrong_width = _cards_wrong_width(win)

    flat = [value for rep in times for value in rep]
    _record(
        record_property,
        {
            "bench": "U1" if mode == "app" else "U2+U3",
            "cards": cards,
            "mode": mode,
            "build_s": round(build_s, 2),
            "times_ms": [_ms(rep) for rep in times],
            "max_ms": round(max(flat), 1),
            "avg_ms": round(sum(flat) / len(flat), 1),
            "end_same_ms": _ms(end_same_ms),
            "end_other_ms": _ms(end_other_ms),
            "deferred_cards_end_other": deferred_other,
            "set_geometry_calls": step_placements,
            "set_geometry_max_depth": step_depth,
            "counts_6steps": dict(step_counts),
            "counts_end_same": dict(end_same_counts),
            "counts_end_other": dict(end_other_counts),
            "cards_wrong_width": wrong_width,
            "exceptions": _exception_names(caught),
        },
    )

    assert _exception_names(caught) == []
    assert step_placements > 0  # 갈아 끼운 함수가 실제로 불렸다
    assert step_depth == 1
    assert round_depth == 1
    assert wrong_width == 0
    if mode == "app":
        assert step_placements <= len(STEPS) * PLACEMENTS_PER_STEP


# ================================================================ U4 넣기 · 띄우기


@pytest.mark.parametrize("cards", CARD_COUNTS, ids=[f"n{count:04d}" for count in CARD_COUNTS])
def test_bench_fill_hidden_then_show(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    cards: int,
) -> None:
    """숨긴 창에 카드를 넣고 띄우면 예외가 없고 목록 열 배치가 겹치지 않아야 한다 (#793 · #791).

    카드 100 · 300 · 1000장, 숨긴 창(높이 700 · 폭 800)에 모두 넣은 뒤 띄움
    -> 잡힌 예외 0, `_CardColumn.setGeometry` 가장 깊은 겹 1
    """
    placements = _PlacementCounter()
    monkeypatch.setattr(
        view_module._CardColumn, "setGeometry", placements.wrap(view_module._CardColumn.setGeometry)
    )
    with qtbot.capture_exceptions() as caught:
        win = _new_hidden_window()
        started = time.perf_counter()
        for index in range(cards):
            win.contentManager.model.addItem(_item(index))
        insert_s = time.perf_counter() - started
        assert win.isHidden()
        placements.reset()
        started = time.perf_counter()
        win.show()
        _settle()
        show_s = time.perf_counter() - started
    assert win.isVisible()

    _record(
        record_property,
        {
            "bench": "U4",
            "path": "fill_hidden_then_show",
            "cards": cards,
            "insert_s": round(insert_s, 2),
            "show_s": round(show_s, 2),
            "set_geometry_calls": placements.calls,
            "set_geometry_max_depth": placements.maxDepth,
            "exceptions": _exception_names(caught),
        },
    )

    assert _exception_names(caught) == []
    assert placements.calls > 0
    assert placements.maxDepth == 1


@pytest.mark.parametrize("cards", CARD_COUNTS, ids=[f"n{count:04d}" for count in CARD_COUNTS])
def test_bench_fill_shown_in_batches(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    cards: int,
) -> None:
    """띄운 창에 카드를 20장씩 넣으면 예외가 없고 목록 열 배치가 겹치지 않아야 한다 (#793 · #791).

    빈 창(높이 700 · 폭 800)을 띄운 뒤 카드 100 · 300 · 1000장을 20장씩 넣고 넣을 때마다 이벤트 처리
    -> 잡힌 예외 0, `_CardColumn.setGeometry` 가장 깊은 겹 1
    """
    placements = _PlacementCounter()
    monkeypatch.setattr(
        view_module._CardColumn, "setGeometry", placements.wrap(view_module._CardColumn.setGeometry)
    )
    batch_s = []
    with qtbot.capture_exceptions() as caught:
        win = _new_hidden_window()
        win.show()
        _settle()
        assert win.isVisible()
        placements.reset()
        for first in range(0, cards, INSERT_BATCH):
            started = time.perf_counter()
            for index in range(first, min(first + INSERT_BATCH, cards)):
                win.contentManager.model.addItem(_item(index))
            _settle()
            batch_s.append(time.perf_counter() - started)
    assert len(_cards(win)) == cards

    _record(
        record_property,
        {
            "bench": "U4",
            "path": "fill_shown_in_batches",
            "cards": cards,
            "insert_s": round(sum(batch_s), 2),
            "batch_max_ms": round(max(batch_s) * 1000, 1),
            "set_geometry_calls": placements.calls,
            "set_geometry_max_depth": placements.maxDepth,
            "exceptions": _exception_names(caught),
        },
    )

    assert _exception_names(caught) == []
    assert placements.calls > 0
    assert placements.maxDepth == 1
