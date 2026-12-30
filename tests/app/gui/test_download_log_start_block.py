"""다운로드 로그 파일의 시작 정보 블록 줄이 정해진 꼴 그대로인지.

제품 배선(ContentViewModel ↔ ContentListView ↔ DownloadViewModel)과 뷰모델의 기본 엔진 대리 ·
같은 프로세스 엔진 호스트를 그대로 쓴다. 호스트 아래의 ``DownloadService``만 대역이다
(``_engine_service``를 바꾼다). 대역은 받은 로거를 닫지 않고 두며, 테스트가 끝에 닫는다.
줄은 시각 · 스레드 이름 칸을 떼고 레벨 · 글만 비교한다. 실제 다운로드 · 네트워크는 없다.
"""

import glob
import os
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Never

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

import CVDv2 as main_module
import app.theme as theme
from app.system import settings
from app.viewmodels import download_viewmodel as download_viewmodel_module
from app.viewmodels.content_viewmodel import ContentViewModel
from app.viewmodels.content_item import ContentItem
from app.viewmodels.download_viewmodel import DownloadViewModel
from app.viewmodels.name_template import fill_file_name
from app.widgets.card_list import ContentListView
from core.models.content_convert import stream_spec
from core.models.download_state import DownloadState
from core.models.events import DownloadCounters
from core.models.plan import TimeRange
from core.models.section_resume import SectionResume
from core.utils import logging_setup
from core.utils.paths import release_output_paths
from tests.app.gui.test_section_card import WindowHarness

WAIT_MS = 3000  # 제출이 서비스 대역에 오기를 기다리는 한도
APP_VERSION = "0.0.0-test"  # 시작 블록 첫 줄에 적힐 앱 버전
NO_HOME = "/no-such-home/cvdv2-start-block"  # 로그 포매터가 "~"로 바꿀 홈 — 테스트 경로에 없다
SELECTIONS = (TimeRange(605.0, 611.0), TimeRange(2520.0, 2531.0), TimeRange(3600.0, 3629.0))
# 다운로드 로그 한 줄 — "시각 - 레벨 - [스레드] - 글"에서 레벨과 글을 꺼낸다
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} - (\w+) - \[[^\]]*\] - (.*)$")


@pytest.fixture(autouse=True)
def _environment(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """실제 QSS · 위젯의 네트워크 조회 차단 · 앱 버전 · standalone 판정 · 홈 폴더 고정."""
    theme.set_color_scheme("dark")
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))

    class _FailingSession:
        def head(self, *args, **kwargs) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *args, **kwargs) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr("config.config.get_app_version", lambda: APP_VERSION)
    monkeypatch.setattr(settings, "is_portable", lambda: False)
    # 로그 포매터는 홈 폴더 경로를 "~"로 바꾼다. 임시 폴더가 홈 아래인 기기에서도 경로 줄이 그대로
    # 적히게, 테스트 경로에 나오지 않는 홈으로 둔다(홈 바꾸기는 test_log_redaction이 잰다)
    monkeypatch.setattr(logging_setup, "_home_dir", lambda: NO_HOME)


class _Handle:
    """서비스 핸들 대역."""

    suspended = False  # 받은 것을 남기고 멈추지 않는다 (#190)

    def __init__(self) -> None:
        self.state = DownloadState.RUNNING
        self.engine: object | None = object()

    def stop(self) -> bool:
        return True

    pause = resume = stop


class _Service:
    """호스트 아래의 DownloadService 대역 — 받은 content와 인자를 적어 둔다."""

    def __init__(self) -> None:
        self.submissions: list[tuple[object, dict]] = []
        self.closed: set[int] = set()  # 이미 끝낸 제출의 차례
        self._lock = threading.Lock()

    def submit(self, content: object, **kwargs: object) -> _Handle:
        with self._lock:
            self.submissions.append((content, kwargs))
        return _Handle()

    def abandon(self, handle: object) -> bool:
        return False

    def end(self, number: int) -> None:
        """number번째(1부터) 제출을 엔진처럼 끝낸다 — 로거를 닫고 워커 끝을 알린다."""
        if number in self.closed:
            return
        self.closed.add(number)
        content, kwargs = self.submissions[number - 1]
        logger = kwargs.get("task_logger")
        if logger is not None:
            logger.save_and_close()
        kwargs["on_done"]()
        release_output_paths(content.selection_paths)


class _Cards:
    """카드 목록 · 기본 엔진 대리를 쓰는 다운로드 뷰모델 · 호스트 아래 서비스 대역."""

    def __init__(self, qapp: QApplication, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.qapp = qapp
        self.folder = folder
        self.service = _Service()
        monkeypatch.setattr(download_viewmodel_module, "_engine_service", lambda: self.service)
        self.view = ContentListView()
        self.manager = ContentViewModel()
        self.view.bind(self.manager)
        self.viewmodel = DownloadViewModel(self.manager)
        self.harness = WindowHarness(self.manager, self.viewmodel)

    def add(self, content_type: str, selections: tuple[TimeRange, ...] = ()) -> ContentItem:
        """제목 "로그 시험" · 1080p 카드를 더한다 — 파일 이름 "로그 시험 1080p"."""
        item = ContentItem(
            "https://chzzk.naver.com/video/1",
            {
                "title": "로그 시험",
                "category": "게임",
                "channelName": "채널",
                "createdDate": "2026-12-01 20:00:00",
                "duration": 7200,
            },
            [[1080, "http://example.invalid/1080"]],
            1080,
            "http://example.invalid/1080",
            str(self.folder),
            content_type,
            None,
        )
        item.selections = selections
        fill_file_name(item, "{title} {resolution}")
        self.manager.model.addItem(item)
        self.qapp.processEvents()
        # 카드 위젯이 mp4 크기 조회 자리 글("Checking...")을 넣은 뒤에 크기 글을 넣는다
        item.total_size = "595.34 MB"
        return item

    def submitted(self, qtbot: QtBot, count: int) -> tuple[object, dict]:
        """count번째 제출이 서비스 대역에 오기를 기다린다."""
        qtbot.waitUntil(lambda: len(self.service.submissions) >= count, timeout=WAIT_MS)
        return self.service.submissions[count - 1]

    def close(self) -> None:
        for number in range(1, len(self.service.submissions) + 1):
            self.service.end(number)
        self.view.deleteLater()
        self.qapp.processEvents()


@pytest.fixture
def cards(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Cards]:
    made = _Cards(qapp, tmp_path, monkeypatch)
    yield made
    made.close()


def _log_files() -> list[str]:
    """앱 데이터 폴더의 다운로드 로그 파일 — 만든 차례대로."""
    return sorted(glob.glob(os.path.join(settings.logs_dir(), "download_*.log")))


def _start_block(path: str) -> list[str]:
    """로그 파일 첫 줄부터 ``download_path`` 줄까지를 "레벨 - 글"로 돌려준다."""
    block: list[str] = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            match = LINE.match(raw.rstrip("\n"))
            assert match is not None, raw
            block.append(f"{match.group(1)} - {match.group(2)}")
            if match.group(2).startswith("download_path: "):
                return block
    raise AssertionError(f"download_path 줄이 없다: {block}")


def _head(content_type: str) -> list[str]:
    """시작 블록 앞 여덟 줄 — 카드 값에서 손으로 옮긴 것."""
    return [
        f"INFO - app_version: {APP_VERSION}",
        f"INFO - content_type: {content_type}",
        "INFO - title: 로그 시험",
        "INFO - channel_name: 채널",
        "INFO - created_date: 2026-12-01 20:00:00",
        "INFO - duration: 7200",
        "INFO - resolution: 1080",
        "INFO - total_size: 595.34 MB",
    ]


@pytest.mark.parametrize("content_type", ["video", "m3u8"])
def test_whole_download_start_block(qtbot: QtBot, cards: _Cards, content_type: str) -> None:
    """구간 없는 카드를 받으면 다운로드 로그 시작 블록이 열 줄 꼴 그대로여야 한다.

    content_type "video"(mp4) · "m3u8", 제목 "로그 시험" · 1080p · 저장 폴더 tmp
    -> 로그 파일 하나, 첫 줄부터 download_path 줄까지 ==
       앞 여덟 줄(_head) + output_path(repr) + download_path(repr)
    """
    item = cards.add(content_type)
    cards.manager.downloadItem()
    cards.submitted(qtbot, 1)

    files = _log_files()
    assert len(files) == 1
    assert _start_block(files[0]) == [
        *_head(content_type),
        f"INFO - output_path: {item.output_path!r}",
        f"INFO - download_path: {str(cards.folder)!r}",
    ]


def test_section_download_start_block(qtbot: QtBot, cards: _Cards) -> None:
    """구간 셋인 mp4 카드를 받으면 시작 블록에 output_path_1 ~ 3이 구간 파일 경로로 적혀야 한다.

    content_type "video", 구간 셋
    -> 첫 줄부터 download_path 줄까지 == 앞 여덟 줄 + output_path_N "로그 시험 1080p_N.mp4"(repr) 셋
       + download_path(repr)
    """
    cards.add("video", SELECTIONS)
    cards.manager.downloadItem()
    cards.submitted(qtbot, 1)

    files = _log_files()
    assert len(files) == 1
    assert _start_block(files[0]) == [
        *_head("video"),
        *(
            f"INFO - output_path_{n}: {os.path.join(str(cards.folder), f'로그 시험 1080p_{n}.mp4')!r}"
            for n in (1, 2, 3)
        ),
        f"INFO - download_path: {str(cards.folder)!r}",
    ]


def test_retry_start_block(qtbot: QtBot, cards: _Cards) -> None:
    """둘째 구간만 실패한 카드를 다시 받으면 새 로그 파일의 시작 블록이 첫 실행과 같은 줄이어야 한다.

    구간 셋 mp4, 첫째 · 셋째 파일이 디스크에 있는 기록(끝낸 구간 {0, 2})과 함께 실패 → ↻ → 다시 시작
    -> 로그 파일 둘, 둘째 파일의 첫 줄부터 download_path 줄까지 == 첫째 파일의 같은 줄 ==
       앞 여덟 줄 + output_path_1 ~ 3 "로그 시험 1080p_N.mp4"(repr) + download_path(repr)
    """
    item = cards.add("video", SELECTIONS)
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
    cards.service.end(1)
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    cards.harness.retryCard(item)
    cards.manager.downloadItem()
    cards.submitted(qtbot, 2)

    files = _log_files()
    expected = [
        *_head("video"),
        *(
            f"INFO - output_path_{n}: {os.path.join(str(cards.folder), f'로그 시험 1080p_{n}.mp4')!r}"
            for n in (1, 2, 3)
        ),
        f"INFO - download_path: {str(cards.folder)!r}",
    ]
    assert len(files) == 2
    assert _start_block(files[0]) == expected
    assert _start_block(files[1]) == expected
