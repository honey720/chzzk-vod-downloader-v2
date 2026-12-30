"""엔진이 예약한 구간 파일 이름이 카드에 오는지 (#818).

main_window와 같은 배선(ContentViewModel ↔ ContentListView ↔ DownloadViewModel)을 세우고, 뷰모델은
제품의 엔진 대리(``EngineClient``)와 같은 프로세스 엔진 호스트를 그대로 쓴다. 호스트 아래의
``DownloadService``만 대역이다 — 테스트가 엔진처럼 콜백을 부른다. 대역은 이름의 예약을 풀지 않는다
(다운로더 ``run``이 아직 돌고 있는 것과 같다). 실제 다운로드 · 네트워크는 없다.
"""

import os
import threading
from collections.abc import Callable, Iterator
from functools import partial

import pytest
from PySide6.QtWidgets import QApplication

import CVDv2 as main_module
import app.theme as theme
from app.download.engine_client import EngineClient
from app.download.logger import DownloadLogger
from app.viewmodels.content_viewmodel import ContentViewModel
from app.viewmodels.content_item import ContentItem
from app.viewmodels.download_viewmodel import DownloadViewModel
from app.viewmodels.name_template import fill_file_name
from app.widgets.card_list import ContentListView
from core.models.content_convert import stream_spec
from core.models.download_state import DownloadState
from core.models.engine_wire import FileRef
from core.models.events import DownloadCounters
from core.models.plan import TimeRange
from tests.support.engine_transports import engine_transport
from core.models.section_resume import SectionResume
from core.utils.paths import release_output_paths
from tests.app.gui.test_section_card import WindowHarness
from typing import Never

WAIT_MS = 3000  # 통지가 메인 스레드에 오기를 기다리는 한도
SELECTIONS = (TimeRange(605.0, 611.0), TimeRange(2520.0, 2531.0), TimeRange(3600.0, 3629.0))


@pytest.fixture(autouse=True)
def _environment(qapp, monkeypatch) -> None:
    """실제 QSS · 위젯의 네트워크 조회 차단 · 다운로드 로그 파일 차단."""
    theme.set_color_scheme("dark")
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))

    class _FailingSession:
        def head(self, *args, **kwargs) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *args, **kwargs) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr(DownloadLogger, "_setup_logging", lambda self: None)


class _Handle:
    """서비스 핸들 대역 — 엔진을 만들었는지는 서비스 대역이 정한다."""

    suspended = False  # 받은 것을 남기고 멈추지 않는다 (#190)

    def __init__(self, engine_started: bool = True) -> None:
        self.state = DownloadState.RUNNING
        self.engine: object | None = object() if engine_started else None
        # 정지 명령을 받을 때 엔진처럼 부를 함수 — 정지하는 사이에 오는 통지 (#819)
        self.on_stop: Callable[[], None] | None = None

    def stop(self) -> bool:
        if self.on_stop is not None:
            self.on_stop()
        return True

    def pause(self) -> bool:
        return True

    resume = pause


class _Service:
    """호스트 아래의 DownloadService 대역 — 받은 content와 콜백을 적어 둔다."""

    def __init__(self) -> None:
        self.submissions: list[tuple[object, dict]] = []
        self.handles: list[_Handle] = []
        self.engine_started = True  # False면 엔진을 만들기 전(대기 큐)에 있는 시도다
        self._lock = threading.Lock()

    def submit(self, content, **kwargs) -> _Handle:
        handle = _Handle(self.engine_started)
        with self._lock:
            self.handles.append(handle)
            self.submissions.append((content, kwargs))
        return handle

    def abandon(self, handle) -> bool:
        return False


class _Cards:
    """카드 목록 · 다운로드 뷰모델 · 엔진 대리 · 호스트 아래 서비스 대역."""

    def __init__(self, qapp, folder) -> None:
        self.qapp = qapp
        self.folder = folder
        self.view = ContentListView()
        self.manager = ContentViewModel()
        self.view.bind(self.manager)
        self.service = _Service()
        self.viewmodel = DownloadViewModel(
            self.manager, service=EngineClient(partial(engine_transport(), self.service))
        )
        self.harness = WindowHarness(self.manager, self.viewmodel)

    def add(self, selections=SELECTIONS) -> ContentItem:
        """제목 "구간 시험" · 1080p · mp4 카드를 더한다 — 파일 이름 "구간 시험 1080p"."""
        item = ContentItem(
            "https://chzzk.naver.com/video/1",
            {"title": "구간 시험", "category": "게임", "channelName": "채널", "duration": 7200},
            [[1080, "http://example.invalid/1080"]],
            1080,
            "http://example.invalid/1080",
            str(self.folder),
            "video",
            None,
        )
        item.total_size = "595.34 MB"
        item.selections = tuple(selections)
        fill_file_name(item, "{title} {resolution}")
        self.manager.model.addItem(item)
        self.qapp.processEvents()
        return item

    def submitted(self, qtbot, count: int) -> tuple[object, dict]:
        """count번째 제출이 서비스 대역에 오기를 기다린다."""
        qtbot.waitUntil(lambda: len(self.service.submissions) >= count, timeout=WAIT_MS)
        return self.service.submissions[count - 1]

    def close(self) -> None:
        for content, kwargs in self.service.submissions:
            kwargs["on_done"]()  # 끝내지 않은 시도를 끝낸다 — 두 번 불려도 ended는 하나다
            release_output_paths(content.selection_paths)  # 대역은 엔진처럼 예약을 풀지 않는다
        self.view.deleteLater()
        self.qapp.processEvents()


@pytest.fixture
def cards(qapp, tmp_path) -> Iterator[_Cards]:
    made = _Cards(qapp, tmp_path)
    yield made
    made.close()


def _names(paths) -> list[str]:
    return [os.path.basename(path) for path in paths]


def test_second_card_with_the_same_name_gets_the_engine_reserved_name(qtbot, cards) -> None:
    """같은 이름의 둘째 카드는 엔진이 " (1)"을 붙여 예약한 경로를 카드 section_paths로 가져야 한다.

    제목 · 해상도 · 저장 폴더가 같은 카드 둘(구간 셋). 전역 다운로드 → 첫째의 상태 FINISHED ·
    완료 통지 · 워커 끝(엔진 대역은 예약을 쥔 채) → 둘째가 이어서 시작
    -> 첫째 카드 section_paths == 첫째 제출의 경로 == "구간 시험 1080p_1.mp4" ~ "_3.mp4",
       둘째 제출(엔진이 받은 content)의 경로 == "_1 (1).mp4" ~ "_3 (1).mp4",
       둘째 카드 section_paths == 둘째 제출의 경로
    """
    first, second = cards.add(), cards.add()
    cards.manager.downloadItem()
    first_content, first_calls = cards.submitted(qtbot, 1)
    first_calls["on_state_change"](DownloadState.FINISHED)
    first_calls["on_finished_counters"](DownloadCounters())
    first_calls["on_done"]()  # 실행 스레드 끝 — 대역은 예약을 풀지 않는다
    second_content, _second_calls = cards.submitted(qtbot, 2)
    qtbot.waitUntil(
        lambda: tuple(second.section_paths) == tuple(second_content.selection_paths),
        timeout=WAIT_MS,
    )

    assert tuple(first.section_paths) == tuple(first_content.selection_paths)
    assert _names(first_content.selection_paths) == [f"구간 시험 1080p_{n}.mp4" for n in (1, 2, 3)]
    assert _names(second_content.selection_paths) == [
        f"구간 시험 1080p_{n} (1).mp4" for n in (1, 2, 3)
    ]
    assert tuple(second.section_paths) == tuple(second_content.selection_paths)


def test_retry_after_editing_a_finished_section_gets_the_engine_reserved_names(
    qtbot, cards
) -> None:
    """끝낸 첫째 구간을 고쳐 이어받으면 엔진이 예약한 경로(`_1 (1)`)가 카드 section_paths여야 한다.

    구간 셋, 둘째만 실패한 기록과 함께 실패(`_1` · `_3` 파일이 디스크에 있다) → ↻ → 첫째 구간을
    00:05:00~00:20:00으로 고침 → 다시 시작
    -> 다시 받기 제출(엔진이 받은 content)의 이어받기 끝낸 구간 == {2},
       경로 이름 == "_1 (1).mp4" · "_2.mp4" · "_3.mp4", 카드 section_paths == 그 경로,
       옛 `_1` 파일 내용 그대로
    """
    item = cards.add()
    cards.manager.downloadItem()
    content, calls = cards.submitted(qtbot, 1)
    paths = tuple(content.selection_paths)
    for number in (0, 2):
        with open(paths[number], "wb") as f:
            f.write(b"made by the first run")
    record = SectionResume(
        selections=tuple(content.selections), paths=paths, done=frozenset({0, 2})
    ).to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at="2026-12-15T00:00:00+00:00",
    )
    calls["on_state_change"](DownloadState.WAITING)  # 엔진은 실패를 WAITING으로 끝낸다
    calls["on_failed_record"]("cut_failed", DownloadCounters(), record)
    calls["on_done"]()
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    release_output_paths(paths)  # 엔진은 실행이 끝날 때 이름의 예약을 푼다
    cards.harness.retryCard(item)
    item.selections = (TimeRange(300.0, 1200.0), *SELECTIONS[1:])

    cards.manager.downloadItem()
    again, _again_calls = cards.submitted(qtbot, 2)
    qtbot.waitUntil(
        lambda: tuple(item.section_paths) == tuple(again.selection_paths), timeout=WAIT_MS
    )

    assert again.section_resume.done == frozenset({2})
    assert _names(again.selection_paths) == [
        "구간 시험 1080p_1 (1).mp4",
        "구간 시험 1080p_2.mp4",
        "구간 시험 1080p_3.mp4",
    ]
    assert tuple(item.section_paths) == tuple(again.selection_paths)
    with open(paths[0], "rb") as f:
        assert f.read() == b"made by the first run"
    QApplication.processEvents()


def test_whole_download_after_dropping_every_section_removes_the_old_records_moov_file(
    qtbot, cards
) -> None:
    """구간을 모두 지우고 전체를 받아 끝내면 옛 이어받기 기록의 moov 파일을 지워야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 구간을 모두 지움 → 다시 시작 →
    엔진 대역이 상태 FINISHED · 완료 통지 · 워커 끝
    -> 다시 받기 제출의 구간 수 0, 카드가 완료, moov 파일이 없다
    """
    item = cards.add()
    cards.manager.downloadItem()
    content, calls = cards.submitted(qtbot, 1)
    moov_path = str(cards.folder / "kept-moov.mp4")
    with open(moov_path, "wb") as f:
        f.write(b"moov bytes")
    record = SectionResume(
        selections=tuple(content.selections),
        paths=tuple(content.selection_paths),
        done=frozenset({0, 2}),
        moov_file=FileRef(path=moov_path, size=10),
    ).to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at="2026-12-15T00:00:00+00:00",
    )
    calls["on_state_change"](DownloadState.WAITING)
    calls["on_failed_record"]("cut_failed", DownloadCounters(), record)
    calls["on_done"]()
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    assert os.path.exists(moov_path), "전제: 실패 기록이 가리키는 moov 파일은 남는다"
    cards.harness.retryCard(item)
    item.selections = ()

    cards.manager.downloadItem()
    again, again_calls = cards.submitted(qtbot, 2)
    again_calls["on_state_change"](DownloadState.FINISHED)
    again_calls["on_finished_counters"](DownloadCounters())
    again_calls["on_done"]()
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FINISHED, timeout=WAIT_MS)

    assert again.selections == ()
    assert not os.path.exists(moov_path)


def _fail_keeping_moov(qtbot, cards, item: ContentItem) -> str:
    """첫 다운로드를 둘째 구간만 실패로 끝낸다 — 기록은 moov 파일을 가리킨다. 그 파일 경로를 돌려준다.

    끝낸 첫째 · 셋째 구간의 파일을 디스크에 둔다 — 없으면 앱이 그 기록을 쓰지 않고 버린다.
    """
    cards.manager.downloadItem()
    content, calls = cards.submitted(qtbot, 1)
    paths = tuple(content.selection_paths)
    for number in (0, 2):
        with open(paths[number], "wb") as f:
            f.write(b"made by the first run")
    moov_path = str(cards.folder / "kept-moov.mp4")
    with open(moov_path, "wb") as f:
        f.write(b"moov bytes")
    record = SectionResume(
        selections=tuple(content.selections),
        paths=paths,
        done=frozenset({0, 2}),
        moov_file=FileRef(path=moov_path, size=10),
    ).to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at="2026-12-15T00:00:00+00:00",
    )
    calls["on_state_change"](DownloadState.WAITING)
    calls["on_failed_record"]("cut_failed", DownloadCounters(), record)
    calls["on_done"]()
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    release_output_paths(paths)  # 엔진은 실행이 끝날 때 이름의 예약을 푼다
    return moov_path


def _retry_and_stop_while_waiting(qtbot, cards, item: ContentItem, count: int) -> str | None:
    """↻ → 다시 시작 → 엔진이 돌기 전에 정지한다. 그 다시 받기가 엔진에 넘긴 기록의 moov 파일 경로를 돌려준다.

    호스트는 시도가 끝나면 content의 이어받기 모델을 놓는다 — 경로는 끝내기 전에 읽는다.
    """
    cards.service.engine_started = False
    cards.harness.retryCard(item)
    cards.manager.downloadItem()
    again, again_calls = cards.submitted(qtbot, count)
    handed = _resume_moov_path(again)
    cards.viewmodel.stop()
    cards.manager.stop(item)
    again_calls["on_done"]()  # 대기 큐에서 빠진 시도 — 엔진 없이 끝난다
    release_output_paths(again.selection_paths)
    cards.qapp.processEvents()
    cards.service.engine_started = True
    return handed


def _resume_moov_path(content) -> str | None:
    """엔진이 받은 content의 이어받기 기록이 가리키는 moov 파일 경로. 없으면 None."""
    resume = content.section_resume
    if resume is None or resume.moov_file is None:
        return None
    return resume.moov_file.path


def test_retry_after_stopping_a_waiting_retry_still_reads_the_records_moov_file(
    qtbot, cards
) -> None:
    """다시 받기를 대기 중에 정지한 뒤 또 다시 받으면 엔진이 받은 기록의 moov 파일이 있어야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패(`_1` · `_3` 파일이 디스크에 있다) → ↻ →
    다시 시작 → 엔진이 돌기 전에 정지(ended skipped) → ↻ → 다시 시작 (#819)
    -> 둘째 · 셋째 제출의 이어받기 기록 moov_file 경로 == 그 파일, 셋째 제출 때 그 파일이 있다
    """
    item = cards.add()
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    second = _retry_and_stop_while_waiting(qtbot, cards, item, 2)

    cards.harness.retryCard(item)
    cards.manager.downloadItem()
    third, _third_calls = cards.submitted(qtbot, 3)

    assert second == moov_path
    assert _resume_moov_path(third) == moov_path
    assert os.path.exists(moov_path)


def test_released_card_removes_the_moov_file_kept_after_a_stopped_retry(qtbot, cards) -> None:
    """다시 받기를 대기 중에 정지한 카드를 목록이 놓으면 기록의 moov 파일을 지워야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패(`_1` · `_3` 파일이 디스크에 있다) → ↻ →
    다시 시작 → 엔진이 돌기 전에 정지 → 카드 지우기 → 목록이 카드를 놓음 (#819)
    -> 정지 뒤 moov 파일이 있다, 놓은 뒤 moov 파일이 없다
    """
    item = cards.add()
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    _retry_and_stop_while_waiting(qtbot, cards, item, 2)
    kept = os.path.exists(moov_path)

    cards.manager.removeItem(item)
    cards.manager.model.release([item])

    assert kept
    assert not os.path.exists(moov_path)


def _new_record(cards, content, name: str) -> tuple[object, str]:
    """다시 받기가 둘째 구간만 실패하며 남기는 새 기록 — 새 moov 파일 ``name``을 가리킨다."""
    path = str(cards.folder / name)
    with open(path, "wb") as f:
        f.write(b"new moov!!")
    record = SectionResume(
        selections=tuple(content.selections),
        paths=tuple(content.selection_paths),
        done=frozenset({0, 2}),
        moov_file=FileRef(path=path, size=10),
    ).to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at="2026-12-16T01:00:00+00:00",
    )
    return record, path


def _record_moov_path(item: ContentItem) -> str | None:
    """카드가 든 이어받기 기록이 가리키는 moov 파일 경로. 없으면 None."""
    retry = item.section_retry
    if retry is None or retry[1].moov_file is None:
        return None
    return retry[1].moov_file.path


def test_stopping_a_retry_that_fails_with_a_new_record_keeps_the_cards_record_and_its_moov_file(
    qtbot, cards
) -> None:
    """다시 받기를 정지하는 사이 새 기록과 함께 실패하면 카드의 기록과 그 moov 파일이 남아야 한다.

    구간 셋, `kept-moov.mp4`를 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 정지 → 엔진 대역이
    정지 명령을 받는 자리에서 `late-moov.mp4`를 가리키는 새 기록과 함께 실패 · 워커 끝 → 엔진 끝을
    기다리고 정리(main_window.stopDownload와 같은 차례) (#819)
    -> 카드 기록의 moov 경로 == `kept-moov.mp4`, `kept-moov.mp4`가 있다
    """
    item = cards.add()
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    cards.harness.retryCard(item)
    cards.manager.downloadItem()
    again, again_calls = cards.submitted(qtbot, 2)
    record, _late_path = _new_record(cards, again, "late-moov.mp4")

    def fail_on_stop() -> None:
        again_calls["on_failed_record"]("cut_failed", DownloadCounters(), record)
        again_calls["on_done"]()

    cards.service.handles[1].on_stop = fail_on_stop
    cards.viewmodel.stop()
    cards.viewmodel.removeThreads()
    cards.qapp.processEvents()

    assert _record_moov_path(item) == moov_path
    assert os.path.exists(moov_path)


def test_stopping_a_retry_that_fails_with_a_new_record_removes_the_new_records_moov_file(
    qtbot, cards
) -> None:
    """다시 받기를 정지하는 사이 새 기록과 함께 실패하면 카드가 받지 않은 그 기록의 moov 파일을 지워야 한다.

    구간 셋, `kept-moov.mp4`를 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 정지 → 엔진 대역이
    정지 명령을 받는 자리에서 `late-moov.mp4`를 가리키는 새 기록과 함께 실패 · 워커 끝 → 엔진 끝을
    기다리고 정리(main_window.stopDownload와 같은 차례) (#819)
    -> `late-moov.mp4`가 없다
    """
    item = cards.add()
    _fail_keeping_moov(qtbot, cards, item)
    cards.harness.retryCard(item)
    cards.manager.downloadItem()
    again, again_calls = cards.submitted(qtbot, 2)
    record, late_path = _new_record(cards, again, "late-moov.mp4")

    def fail_on_stop() -> None:
        again_calls["on_failed_record"]("cut_failed", DownloadCounters(), record)
        again_calls["on_done"]()

    cards.service.handles[1].on_stop = fail_on_stop
    cards.viewmodel.stop()
    cards.viewmodel.removeThreads()
    cards.qapp.processEvents()

    assert not os.path.exists(late_path)


def test_retry_that_fails_with_a_new_record_removes_the_old_records_moov_file(qtbot, cards) -> None:
    """다시 받기가 다른 파일을 가리키는 새 기록과 함께 실패하면 카드가 바꾼 옛 기록의 moov 파일을 지워야 한다.

    구간 셋, `kept-moov.mp4`를 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → `new-moov.mp4`를
    가리키는 새 기록과 함께 둘째만 실패 · 워커 끝 (#819)
    -> 카드 기록의 moov 경로 == `new-moov.mp4`, `kept-moov.mp4`가 없고 `new-moov.mp4`가 있다
    """
    item = cards.add()
    moov_path = _fail_keeping_moov(qtbot, cards, item)
    cards.harness.retryCard(item)
    cards.manager.downloadItem()
    again, again_calls = cards.submitted(qtbot, 2)
    record, new_path = _new_record(cards, again, "new-moov.mp4")

    again_calls["on_state_change"](DownloadState.WAITING)
    again_calls["on_failed_record"]("cut_failed", DownloadCounters(), record)
    again_calls["on_done"]()
    qtbot.waitUntil(lambda: _record_moov_path(item) == new_path, timeout=WAIT_MS)

    assert not os.path.exists(moov_path)
    assert os.path.exists(new_path)
