"""저장된 카드를 되살리는 시간 · 첫 화면의 카드 수 · 가장 길게 막힌 구간 · 상태 하나를 쓰는 시간 벤치마크 (#228).

`CVDV2_BENCH=1`일 때만 돈다. 막힌 구간은 창을 만든 뒤 메인 스레드 10ms 타이머의 틱 간격이다. 첫 화면은 목록이
처음 그려진 때다. 측정값은 junit 속성
`bench`(JSON)로만 내보낸다. 단언은 카드 수와 잡힌 예외뿐이다. `CVDV2_BENCH_REPS`(기본 3)로 회차 수를 바꾼다.
"""

import json
import math
import os
import statistics
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPaintEvent
from PySide6.QtWidgets import QApplication, QWidget

import app.system.settings as settings_module
import app.widgets.card_list as view_module
from app.views.main_window import VodDownloader
from core.models.download_state import DownloadState
from tests.bench.ui.test_card_list_stall_bench import (  # noqa: F401 — 픽스처를 함께 쓴다
    FOLDER,
    HEIGHT,
    START_WIDTH,
    TICK_MS,
    TITLE,
    _drop_windows,
    _hover_from_tests_only,
    _no_network,
    _production_qss,
)
from tests.support.card_db import seed_cards

pytestmark = [
    pytest.mark.usefixtures("restores_cards"),
    pytest.mark.filterwarnings("ignore:record_property is incompatible:pytest.PytestWarning"),
]

REPS = int(os.environ.get("CVDV2_BENCH_REPS", "3"))
RUN_LIMIT_S = 200.0  # 카드를 다 넣기를 기다리는 한도(초)
WRITES = 50  # 상태 하나를 쓰는 시간을 재는 횟수
STATES = ("waiting", "finished", "paused", "failed")


def _seed(cards: int) -> None:
    settings_module.open_settings()
    seed_cards(
        [
            {
                "id": number,
                "title": f"{TITLE} {number}",
                "channel": f"벤치마크 채널 {number % 17}",
                "download_path": FOLDER,
                "state": STATES[number % 4],
            }
            for number in range(1, cards + 1)
        ]
    )


def _write_times(win: VodDownloader) -> list[float]:
    """첫 카드의 상태를 번갈아 바꾸며 저장이 끝날 때까지의 시간(ms)을 잰다."""
    item = win.contentManager.model.items[0]
    times = []
    for turn in range(WRITES):
        item.downloadState = DownloadState.FINISHED if turn % 2 else DownloadState.RUNNING
        begin = time.perf_counter()
        win.cardKeeper.save(item)
        times.append((time.perf_counter() - begin) * 1000)
    return times


def _run(maximized: bool, monkeypatch: pytest.MonkeyPatch) -> dict:
    window = {"x": 60, "y": 60, "width": START_WIDTH, "height": HEIGHT, "maximized": maximized}
    settings_module.update_settings({"window": window})
    paints: list[tuple[float, int, int]] = []  # 목록을 그린 (시각, 카드 수, 뷰포트 높이)
    paint = view_module._Overlay.paintEvent

    def noted(overlay: QWidget, event: QPaintEvent) -> None:
        view = overlay.parentWidget()
        paints.append((time.perf_counter(), view._model.rowCount(), view.viewport().height()))
        paint(overlay, event)

    monkeypatch.setattr(view_module._Overlay, "paintEvent", noted)
    ticks: list[float] = []
    timer = QTimer()
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.setInterval(TICK_MS)
    timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
    begin = time.perf_counter()
    win = VodDownloader()
    shown = time.perf_counter()
    fills: list[tuple[bool, float]] = []  # 묶음 넣기의 (시작인지, 시각)
    win.contentManager.model.fillChanged.connect(lambda on: fills.append((on, time.perf_counter())))
    timer.start()
    ticks.append(shown)
    while win.cardKeeper.isRestoring() and time.perf_counter() - shown < RUN_LIMIT_S:
        QApplication.processEvents()
    filled = time.perf_counter()
    while time.perf_counter() - filled < 0.5:  # 마지막 카드 뒤의 배치 · 그리기까지 센다
        QApplication.processEvents()
        time.sleep(0.0005)
    timer.stop()
    monkeypatch.setattr(view_module._Overlay, "paintEvent", paint)
    painted, first_cards, height = paints[0]
    gaps = sorted(((b - a) * 1000 for a, b in zip(ticks, ticks[1:], strict=False)), reverse=True)
    writes = _write_times(win)
    count = win.contentManager.model.rowCount()
    win.hide()
    win.deleteLater()
    QApplication.processEvents()
    return {
        "count": count,
        "window_ms": round((shown - begin) * 1000, 1),
        "first_paint_ms": round((painted - begin) * 1000, 1),
        "first_paint_cards": first_cards,
        "first_paint_room": math.ceil(height / view_module.CARD_CELL),
        "paints": len(paints),
        "filled_ms": round((filled - shown) * 1000, 1),
        "batches": len(fills) // 2,
        "batch_max_ms": round(
            max((end - on for (_, on), (_, end) in zip(fills[::2], fills[1::2])), default=0) * 1000,
            1,
        ),
        "max_gap_ms": round(gaps[0], 1),
        "top_ms": [round(gap, 1) for gap in gaps[:5]],
        "over_50": sum(gap > 50 for gap in gaps),
        "over_100": sum(gap > 100 for gap in gaps),
        "write_median_ms": round(statistics.median(writes), 2),
        "write_max_ms": round(max(writes), 2),
    }


@pytest.mark.parametrize("maximized", [False, True], ids=["normal", "maximized"])
@pytest.mark.parametrize("cards", [10, 50, 100, 1000])
def test_bench_card_restore(
    qtbot: QtBot,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
    monkeypatch: pytest.MonkeyPatch,
    cards: int,
    maximized: bool,
) -> None:
    """저장된 카드를 되살리면 예외 없이 카드 수만큼 들어가야 한다 (#228).

    카드 10 · 50 · 100 · 1000장, 보통 창 · 최대화, 상태 넷을 섞음 -> 카드 수 == 저장한 수, 잡힌 예외 0
    """
    _seed(cards)
    with qtbot.capture_exceptions() as caught:
        runs = [_run(maximized, monkeypatch) for _ in range(REPS)]
    values = {
        "bench": "R228S",
        "cards": cards,
        "maximized": maximized,
        "platform": QApplication.platformName(),
    }
    record_property("bench", json.dumps({**values, "runs": runs}, ensure_ascii=False))
    assert [type(error).__name__ for _, error, _ in caught] == []
    assert [run["count"] for run in runs] == [cards] * REPS
