"""카드 목록 열 배치 재진입 — 카드가 많아도 배치가 겹치지 않고 예외가 없다 (#791).

목록 열(`_CardColumn`)이 카드를 새 폭으로 놓는 동안 카드가 3줄 접는 단계를 바꿔 라벨을 보이게 하면 Qt가 보이는
조상 레이아웃을 그 자리에서 `activate()`한다. 배치는 앱 계층 크기 변경(`win.resize`)과 카드를 넣은 뒤 창을
띄우는 실제 배선으로 탄다.
"""

import sys
from collections.abc import Callable, Iterator
from types import FrameType
from typing import Never

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

import CVDv2 as main_module
import app.theme as theme
import app.widgets.view as view_module
from app.views.mainWindow import VodDownloader
from app.viewmodels.data import ContentItem
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import (
    drop_new_top_levels,
    hover_from_tests_only,
    snapshot_top_levels,
)

HEIGHT = 700  # 창 높이(px)
START_WIDTH = 800  # 크기 변경 전 창 폭(px)
# 창 폭 6단계(px) — 좁혀 경로를 접었다가 넓혀 다시 보이게 하는 단계(500 → 1100 · 400 → 800)를 지난다(#232 조건)
STEPS = [700, 900, 500, 1100, 400, 800]
MANY_CARDS = 300  # 재귀 한도를 낮춘 테스트의 카드 수 — 고치기 전 중첩 깊이 151 ~ 241(#791)
# 재귀 한도를 테스트 시작 자리의 프레임 깊이에서 이만큼만 더 둔다 — 겹치지 않는 배치 한 번은 그 안에 들고,
# 고치기 전 300장의 중첩(겹마다 Python 프레임 여럿)은 넘는다
RECURSION_MARGIN = 300
# 크기 변경 한 번에 허용하는 목록 열 배치 수 — 크기 변경 자체 1 + 놓는 중 미룬 무효화 1
PLACEMENTS_PER_STEP = 2
# 저장 위치 — 폴더 이름이 길어 좁은 폭에서 3줄의 경로가 접힌다
LONG_FOLDER = "C:/dl/아주 길고 긴 저장 폴더 이름입니다_Downloads_Archive"


@pytest.fixture(autouse=True)
def _apply_production_qss(qapp) -> Iterator[None]:
    """실제 전역 QSS · 다크 테마로 잰다."""
    theme.set_color_scheme("dark")
    qapp.setStyle(theme.build_style())
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))
    yield


@pytest.fixture(autouse=True)
def _drop_windows(qapp) -> Iterator[None]:
    """이 파일의 테스트가 띄운 창을 테스트 끝에 파괴한다."""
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

    monkeypatch.setattr("app.widgets.widget.get_thread_session", lambda: _FailingSession())


@pytest.fixture(autouse=True)
def _hover_from_tests_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """카드 hover는 테스트가 정한다 — 실제 포인터 자리에 기대지 않는다 (#587)."""
    hover_from_tests_only(monkeypatch)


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


@pytest.fixture
def placements(monkeypatch: pytest.MonkeyPatch) -> _PlacementCounter:
    """목록 열 배치를 세는 도구 — 클래스의 `setGeometry`를 갈아 끼운다."""
    counter = _PlacementCounter()
    original = view_module._CardColumn.setGeometry
    monkeypatch.setattr(view_module._CardColumn, "setGeometry", counter.wrap(original))
    return counter


def _item(index: int) -> ContentItem:
    item = ContentItem(
        f"https://chzzk.naver.com/video/{index + 1}",
        {
            "title": f"제목 {index}",
            "category": "",
            "channelName": "채널",
            "createdDate": "2026-10-26 10:00:00",
            "duration": 3600,
        },
        [[1080, "u1080"]],
        None,
        "",
        LONG_FOLDER,
        "video",
        None,
    )
    item.downloadState = DownloadState.FINISHED if index % 2 else DownloadState.WAITING
    return item


def _settle() -> None:
    QApplication.processEvents()
    QApplication.processEvents()


def _window_filled_before_show(cards: int) -> VodDownloader:
    """카드를 먼저 넣고 띄운 창 — 메인 창은 만들 때 스스로 뜨므로 숨긴 뒤 넣는다."""
    win = VodDownloader()
    win.hide()
    for index in range(cards):
        win.contentManager.model.addItem(_item(index))
    win.resize(START_WIDTH, HEIGHT)
    assert win.isHidden()
    win.show()
    _settle()
    return win


def _resize_steps(win: VodDownloader) -> None:
    for width in STEPS:
        win.resize(width, HEIGHT)
        _settle()


def _frame_depth() -> int:
    frame: FrameType | None = sys._getframe()
    depth = 0
    while frame is not None:
        depth += 1
        frame = frame.f_back
    return depth


@pytest.fixture
def low_recursion_limit() -> Iterator[None]:
    """재귀 한도를 지금 프레임 깊이 + `RECURSION_MARGIN`으로 낮췄다가 되돌린다."""
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(_frame_depth() + RECURSION_MARGIN)
    yield
    sys.setrecursionlimit(old)


def test_many_cards_show_and_resize_raise_nothing(qtbot: QtBot, low_recursion_limit: None) -> None:
    """카드를 넣고 띄운 뒤 앱 리사이즈를 하면 재귀 한도를 낮춰도 예외가 없어야 한다 (#791).

    카드 300장(경로 표시) · 재귀 한도 = 시작 깊이 + 300
    창 높이 700 · 폭 800에서 띄우고 → 폭 700 → 900 → 500 → 1100 → 400 → 800
    -> Qt 이벤트 루프에서 잡힌 예외 0
    """
    with qtbot.capture_exceptions() as caught:
        win = _window_filled_before_show(MANY_CARDS)
        _resize_steps(win)
    assert win.isVisible()
    assert [type(error).__name__ for _, error, _ in caught] == []


@pytest.mark.parametrize("cards", [40, 120])
def test_app_resize_places_column_without_nesting(
    placements: _PlacementCounter, cards: int
) -> None:
    """앱 리사이즈 한 번에 목록 열 배치가 겹치지 않고 카드 수와 무관하게 2번 안이어야 한다 (#791).

    카드 40장 · 120장(경로 표시), 창을 띄운 뒤
    폭 700 → 900 → 500 → 1100 → 400 → 800
    -> `_CardColumn.setGeometry` 가장 깊은 겹 1, 호출 수 ≤ 6단계 × 2
    """
    win = _window_filled_before_show(cards)
    assert win.isVisible()
    placements.reset()
    _resize_steps(win)
    assert placements.calls > 0  # 갈아 끼운 함수가 실제로 불렸다
    assert placements.maxDepth == 1
    assert placements.calls <= len(STEPS) * PLACEMENTS_PER_STEP


def test_show_after_fill_places_column_without_nesting(placements: _PlacementCounter) -> None:
    """카드를 넣은 뒤 창을 띄우면 목록 열 배치가 겹치지 않아야 한다 (#791).

    카드 120장(경로 표시)을 넣고 창 높이 700 · 폭 800으로 띄움
    -> `_CardColumn.setGeometry` 가장 깊은 겹 1
    """
    win = _window_filled_before_show(120)
    assert win.isVisible()
    assert placements.calls > 0  # 갈아 끼운 함수가 실제로 불렸다
    assert placements.maxDepth == 1


def test_adding_cards_to_shown_window_places_column_without_nesting(
    placements: _PlacementCounter,
) -> None:
    """띄운 창에 카드를 넣으면 목록 열 배치가 겹치지 않아야 한다 (#791).

    창 높이 700 · 폭 800으로 띄운 뒤 카드 120장(경로 표시)을 넣음
    -> `_CardColumn.setGeometry` 가장 깊은 겹 1
    """
    win = VodDownloader()
    win.resize(START_WIDTH, HEIGHT)
    _settle()
    assert win.isVisible()
    placements.reset()
    for index in range(120):
        win.contentManager.model.addItem(_item(index))
    _settle()
    assert placements.calls > 0  # 갈아 끼운 함수가 실제로 불렸다
    assert placements.maxDepth == 1
