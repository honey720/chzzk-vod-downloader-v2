"""엔진이 예약한 구간 파일 이름이 카드에 오는지 (#818).

mainWindow와 같은 배선(ContentViewModel ↔ ContentListView ↔ DownloadViewModel)을 세우고, 뷰모델은
제품의 엔진 대리(``EngineClient``)와 같은 프로세스 엔진 호스트를 그대로 쓴다. 호스트 아래의
``DownloadService``만 대역이다 — 테스트가 엔진처럼 콜백을 부른다. 대역은 이름의 예약을 풀지 않는다
(다운로더 ``run``이 아직 돌고 있는 것과 같다). 실제 다운로드 · 네트워크는 없다.
"""

import os
import threading
from collections.abc import Iterator

import pytest
from PySide6.QtWidgets import QApplication

import CVDv2 as main_module
import app.theme as theme
from app.download.engine_client import EngineClient
from app.download.logger import DownloadLogger
from app.viewmodels.content_viewmodel import ContentViewModel
from app.viewmodels.data import ContentItem
from app.viewmodels.download_viewmodel import DownloadViewModel
from app.viewmodels.name_template import fill_file_name
from app.widgets.view import ContentListView
from core.models.content_spec import stream_spec
from core.models.download_state import DownloadState
from core.models.engine_wire import FileRef
from core.models.events import DownloadCounters
from core.models.plan import TimeRange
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

    monkeypatch.setattr("app.widgets.widget.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr(DownloadLogger, "_setup_logging", lambda self: None)


class _Handle:
    """서비스 핸들 대역 — 엔진을 만든 뒤의 핸들이다."""

    def __init__(self) -> None:
        self.state = DownloadState.RUNNING
        self.engine: object | None = object()

    def stop(self) -> bool:
        return True

    pause = resume = stop


class _Service:
    """호스트 아래의 DownloadService 대역 — 받은 content와 콜백을 적어 둔다."""

    def __init__(self) -> None:
        self.submissions: list[tuple[object, dict]] = []
        self._lock = threading.Lock()

    def submit(self, content, **kwargs) -> _Handle:
        with self._lock:
            self.submissions.append((content, kwargs))
        return _Handle()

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
        self.viewmodel = DownloadViewModel(self.manager, service=EngineClient(self.service))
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
