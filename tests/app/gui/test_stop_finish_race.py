"""정지와 완료 통지가 겹칠 때 카드 상태 · 이어받기 기록 · moov 파일이 서로 맞는지 (#823).

배선은 ``test_section_name_reserve``와 같다 — 제품의 엔진 대리와 엔진 호스트를 그대로 쓰고, 호스트 아래
``DownloadService``만 대역이다. 테스트가 엔진처럼 콜백을 불러 정지와 완료의 순서를 고정한다.
"""

import os
import time
from collections.abc import Callable

import pytest
from pytestqt.qtbot import QtBot

import app.viewmodels.download_viewmodel as download_viewmodel
from app.viewmodels.content_item import ContentItem
from core.models.download_state import DownloadState
from core.models.events import DownloadCounters
from core.models.plan import TimeRange
from core.utils.paths import release_output_paths
from tests.app.gui.test_section_name_reserve import (  # noqa: F401 — 같은 환경 · 배선
    SELECTIONS,
    WAIT_MS,
    _Cards,
    _environment,
    _fail_keeping_moov,
    _record_moov_path,
    _resume_moov_path,
    cards,
)

SHORT_WAIT_S = 0.05  # 엔진이 상한 안에 끝나지 않는 순서에서 쓰는 정리 대기 상한(초)


def _retry(qtbot: QtBot, cards: _Cards, item: ContentItem, count: int = 2) -> tuple[object, dict]:  # noqa: F811
    """↻ → 다시 시작. count번째 제출의 (content, 콜백)을 돌려준다."""
    cards.harness.retryCard(item)
    cards.manager.downloadItem()
    return cards.submitted(qtbot, count)


def _finish(content: object, calls: dict, *, done: bool = True) -> None:
    """엔진처럼 완료를 알린다 — 완료 전이 · 완료 통지, done이면 워커 끝까지."""
    calls["on_state_change"](DownloadState.FINISHED)
    calls["on_finished_counters"](DownloadCounters())
    if done:
        calls["on_done"]()
        release_output_paths(content.selection_paths)


def _stop(cards: _Cards) -> None:  # noqa: F811
    """main_window.stopDownload와 같은 차례로 정지하고 큐를 비운다."""
    cards.viewmodel.stop()
    cards.viewmodel.removeThreads()
    cards.qapp.processEvents()


def _finish_queued(qtbot: QtBot, cards: _Cards, content: object, calls: dict) -> None:  # noqa: F811
    """완료 통지가 메인 스레드 큐에 있는 채로 정지한다."""
    handle = cards.viewmodel.handle
    _finish(content, calls)
    assert handle.wait(WAIT_MS / 1000)  # 이벤트 루프를 돌리지 않는다
    _stop(cards)


def _finish_on_stop(qtbot: QtBot, cards: _Cards, content: object, calls: dict) -> None:  # noqa: F811
    """엔진이 정지 명령을 받는 자리에서 완료로 끝난다."""
    cards.service.handles[-1].on_stop = lambda: _finish(content, calls)
    _stop(cards)


def _finish_queued_worker_running(
    qtbot: QtBot,
    cards: _Cards,  # noqa: F811
    content: object,
    calls: dict,
) -> None:
    """완료 통지는 큐에 있고 워커는 완료 뒤 정리를 하느라 상한 안에 끝나지 않는다."""
    job = cards.viewmodel.handle
    _finish(content, calls, done=False)
    deadline = time.monotonic() + WAIT_MS / 1000
    while not job.concluded and time.monotonic() < deadline:
        time.sleep(0.005)  # 이벤트 루프를 돌리지 않는다 — 완료가 정지보다 먼저 처리되지 않게
    assert job.concluded
    # concluded는 통지를 넘기기 전에 켜진다 — 넘기는 잠금이 풀리면 완료가 큐에 들어가 있다
    with job.delivery:
        pass
    _stop(cards)


ORDERS = pytest.mark.parametrize(
    "stop_while_finishing",
    [_finish_queued, _finish_on_stop, _finish_queued_worker_running],
    ids=["queued", "on-stop", "queued-worker-running"],
)


@pytest.fixture(autouse=True)
def _short_wait(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """워커가 끝나지 않는 순서만 정리 대기 상한을 줄인다."""
    order = getattr(request.node, "callspec", None)
    if order is not None and order.params.get("stop_while_finishing") is (
        _finish_queued_worker_running
    ):
        monkeypatch.setattr(download_viewmodel, "_HANDLE_WAIT_TIMEOUT_S", SHORT_WAIT_S)


@ORDERS
def test_download_that_finished_while_stopping_shows_as_finished(
    qtbot: QtBot,
    cards: _Cards,  # noqa: F811
    stop_while_finishing: Callable[..., None],
) -> None:
    """정리가 끝나기 전에 완료 통지가 오면 카드가 완료로 보이고 기록과 moov 파일이 없어야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 정지와 완료가 겹침
    -> 카드 FINISHED, 걸린 시간 있음, 이어받기 기록 None, moov 파일 없음, 핸들 없음
    """
    item = cards.add()
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    content, calls = _retry(qtbot, cards, item)

    stop_while_finishing(qtbot, cards, content, calls)

    assert item.downloadState == DownloadState.FINISHED
    assert item.download_time
    assert item.section_retry is None
    assert not os.path.exists(moov_path)
    assert not cards.viewmodel.isDownloading()


@ORDERS
def test_finish_while_stopping_does_not_start_the_next_card(
    qtbot: QtBot,
    cards: _Cards,  # noqa: F811
    stop_while_finishing: Callable[..., None],
) -> None:
    """정지하는 사이 완료가 와도 다음 대기 카드를 시작하지 않아야 한다.

    카드 둘, 첫 카드 받는 중 → 정지와 완료가 겹침
    -> 첫 카드 FINISHED, 제출 1건, 둘째 카드 WAITING, 모두 끝남 알림 0건
    """
    first, second = cards.add(), cards.add()
    ended = []
    cards.manager.finishedAllRequested.connect(lambda: ended.append(True))
    cards.manager.downloadItem()
    content, calls = cards.submitted(qtbot, 1)

    stop_while_finishing(qtbot, cards, content, calls)

    assert first.downloadState == DownloadState.FINISHED
    assert len(cards.service.submissions) == 1
    assert second.downloadState == DownloadState.WAITING
    assert ended == []


def test_finish_after_cleanup_keeps_the_cards_record_and_its_moov_file(
    qtbot: QtBot,
    cards: _Cards,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """정리가 끝난 뒤에 온 완료는 카드를 바꾸지 않고, 카드 기록의 moov 파일이 남아야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 엔진이 상한 안에 끝나지
    않은 채 정지 → 그 뒤 완료 · 워커 끝
    -> 카드 WAITING, 기록의 moov 경로 == 그 파일, 그 파일이 있다. 카드를 목록에서 놓으면 없다
    """
    monkeypatch.setattr(download_viewmodel, "_HANDLE_WAIT_TIMEOUT_S", SHORT_WAIT_S)
    item = cards.add()
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    content, calls = _retry(qtbot, cards, item)
    handle = cards.viewmodel.handle
    _stop(cards)

    _finish(content, calls)
    assert handle.wait(WAIT_MS / 1000)
    cards.qapp.processEvents()
    kept = os.path.exists(moov_path)
    state, record_path = item.downloadState, _record_moov_path(item)
    cards.manager.removeItem(item)
    cards.manager.model.release([item])

    assert state == DownloadState.WAITING
    assert record_path == moov_path
    assert kept
    assert not os.path.exists(moov_path)


def test_card_removed_with_a_stop_that_met_the_finish_comes_back_as_finished(
    qtbot: QtBot,
    cards: _Cards,  # noqa: F811
) -> None:
    """멈추고 지우는 사이 완료된 카드는 되살리면 완료로 보여야 한다.

    구간 셋, 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 정지 명령 자리에서 완료 → 카드 지우기 → 되살리기
    -> 카드 FINISHED, moov 파일 없음
    """
    item = cards.add()
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    content, calls = _retry(qtbot, cards, item)
    _finish_on_stop(qtbot, cards, content, calls)
    cards.manager.removeItem(item)

    cards.manager.undoRemove()

    assert item.downloadState == DownloadState.FINISHED
    assert not os.path.exists(moov_path)


@pytest.mark.parametrize("stopping", [False, True], ids=["running", "stopping"])
def test_finish_with_an_excluded_section_removes_the_old_records_moov_file(
    qtbot: QtBot,
    cards: _Cards,  # noqa: F811
    stopping: bool,
) -> None:
    """받을 수 없는 구간을 뺀 다시 받기가 끝나면 카드가 실패로 보이고 옛 기록의 moov 파일이 없어야 한다.

    구간 넷 중 넷째는 받을 수 없음, 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 완료(받는 중 · 정지 중)
    -> 다시 받기 제출의 기록 moov 경로 == 그 파일, 카드 FAILED, 사유 있음, 새 기록의 moov 경로 None,
       옛 moov 파일 없음
    """
    item = cards.add((*SELECTIONS, TimeRange(7300.0, 7310.0)))
    item.section_unfit = frozenset({3})
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    content, calls = _retry(qtbot, cards, item)
    handed = _resume_moov_path(content)

    if stopping:
        _finish_on_stop(qtbot, cards, content, calls)
    else:
        _finish(content, calls)
        qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=WAIT_MS)

    assert handed == moov_path
    assert item.downloadState == DownloadState.FAILED
    assert item.stateMessage
    assert item.section_retry is not None
    assert _record_moov_path(item) is None
    assert not os.path.exists(moov_path)
