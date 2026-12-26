"""창을 닫을 때 카드 이어받기 기록의 moov 파일을 지우는지 (#818).

실제 메인 창에 닫기 이벤트를 보낸다(창을 실제로 닫지 않는다 — 크기 기억이 다음 창에 남지 않게).
다운로드 서비스만 대역이다 — 테스트가 엔진처럼 실패 기록을 넘기고, 핸들의 ``wait``가 엔진이 멈추는
때를 정한다. 실제 다운로드 · 네트워크는 없다.
"""

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from app.download import moov_handoff
from app.viewmodels.content_item import ContentItem
from app.viewmodels.name_template import fill_file_name
from app.views.main_window import VodDownloader
from core.models.content_convert import stream_spec
from core.models.download_state import DownloadState
from core.models.engine_wire import FileRef
from core.models.events import DownloadCounters
from core.models.plan import TimeRange
from core.models.section_resume import SectionResume
from tests.app.gui import test_footer_bar as footer
from tests.app.gui.test_footer_bar import _environment, answers  # noqa: F401 — 같은 환경 · 확인 창 대역

SELECTIONS = (TimeRange(605.0, 611.0), TimeRange(2520.0, 2531.0), TimeRange(3600.0, 3629.0))


class _Handle:
    """서비스 핸들 대역 — ``wait``가 불린 때 moov 파일이 있었는지 적고 ``ends``를 돌려준다."""

    def __init__(self, service: "_Service") -> None:
        self._service = service
        self.ends = True  # False면 엔진이 상한 안에 멈추지 않는다
        self.moov_at_wait: list[bool] = []
        # wait 안에서 엔진처럼 부를 함수 — 멈추기를 기다리는 사이에 오는 통지 (#819)
        self.while_waiting: Callable[[], None] | None = None

    def wait(self, timeout: float | None = None) -> bool:
        if self._service.moov_path is not None:
            self.moov_at_wait.append(os.path.exists(self._service.moov_path))
        if self.while_waiting is not None:
            self.while_waiting()
        return self.ends

    def elapsed_seconds(self) -> float:
        return 1.0


class _Service:
    """DownloadService 대역 — 제출과 핸들을 적어 둔다."""

    def __init__(self) -> None:
        self.submissions: list[dict] = []
        self.handles: list[_Handle] = []
        self.moov_path: str | None = None  # 핸들이 wait 때 있는지 볼 파일

    def submit(self, content: object, **kwargs: object) -> _Handle:
        self.submissions.append({"content": content, **kwargs})
        handle = _Handle(self)
        self.handles.append(handle)
        return handle

    def abandon(self, handle: _Handle) -> bool:
        return True


def _window(tmp_path: Path) -> tuple[VodDownloader, _Service]:
    """실제 메인 창 · 서비스 대역 · 카드 없음."""
    win, _items, _engine = footer._window(tmp_path, cards=0)
    service = _Service()
    win.downloadViewModel._service = service
    return win, service


def _card(win: VodDownloader, folder: Path, n: int = 1) -> ContentItem:
    """구간 셋인 대기 카드를 목록에 더한다."""
    item = ContentItem(
        f"https://chzzk.naver.com/video/{n}",
        {"title": f"구간 시험 {n}", "category": "게임", "channelName": "채널", "duration": 7200},
        [[1080, "http://example.invalid/1080"]],
        1080,
        "http://example.invalid/1080",
        str(folder),
        "video",
        None,
    )
    item.total_size = "595.34 MB"
    item.selections = SELECTIONS
    fill_file_name(item, "{title} {resolution}")
    win.contentManager.model.addItem(item)
    footer._pump()
    return item


def _fail_keeping_moov(win: VodDownloader, service: _Service, item: ContentItem) -> str:
    """카드를 받아 둘째 구간만 실패로 끝낸다 — 기록은 moov 파일을 가리킨다. 그 파일 경로를 돌려준다.

    끝낸 첫째 · 셋째 구간의 파일을 디스크에 둔다 — 없으면 다음 다운로드가 그 기록을 쓰지 않는다.
    """
    win.downloadButton.click()
    footer._pump()
    submission = service.submissions[-1]
    content = submission["content"]
    paths = tuple(content.selection_paths)
    for number in (0, 2):
        with open(paths[number], "wb") as f:
            f.write(b"made by the first run")
    moov_path = os.path.join(os.path.dirname(paths[0]), f"{os.path.basename(paths[0])}.moov")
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
        written_at="2026-12-16T00:00:00+00:00",
    )
    submission["data"].model.fail()
    submission["on_failed_record"]("cut_failed", DownloadCounters(), record)
    footer._pump()
    return moov_path


def _close(win: VodDownloader) -> QCloseEvent:
    """창에 닫기 이벤트를 보낸다 — 창을 실제로 닫지 않는다."""
    event = QCloseEvent()
    QApplication.sendEvent(win, event)
    return event


def _retry_and_start(win: VodDownloader, service: _Service, item: ContentItem) -> dict:
    """↻ → 다시 시작. 그 다시 받기의 제출을 돌려준다."""
    win.onCardRetry(item)
    footer._pump()  # 대기로 돌아온 카드를 ▶가 고를 수 있게 된 뒤에 누른다
    win.downloadButton.click()
    footer._pump()
    return service.submissions[-1]


def test_closing_the_window_removes_the_moov_file_of_a_failed_cards_record(
    tmp_path: Path,
) -> None:
    """기록과 함께 실패한 카드를 둔 채 창을 닫으면 그 기록의 moov 파일이 지워져야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → 창 닫기(받는 중 아님)
    -> 닫기 전 moov 파일 있음, 닫기 받아들임, 닫은 뒤 moov 파일 없음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    assert os.path.exists(moov_path), "전제: 실패 기록이 가리키는 moov 파일은 남는다"

    event = _close(win)

    assert event.isAccepted()
    assert not os.path.exists(moov_path)


def test_closing_the_window_removes_the_moov_file_of_a_removed_card_kept_for_undo(
    tmp_path: Path,
) -> None:
    """기록과 함께 실패한 카드를 지운 뒤(되살릴 수 있음) 창을 닫으면 그 moov 파일이 지워져야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → 카드 지우기 → 창 닫기
    -> 지운 뒤 moov 파일 있음, 닫은 뒤 moov 파일 없음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    win.contentManager.removeItem(item)
    footer._pump()
    kept = os.path.exists(moov_path)

    _close(win)

    assert kept
    assert not os.path.exists(moov_path)


@pytest.mark.usefixtures("answers")
def test_closing_while_downloading_removes_the_moov_file_after_the_engine_stops(
    tmp_path: Path,
) -> None:
    """기록을 이어받는 중에 창을 닫으면 엔진이 멈춘 뒤에 그 기록의 moov 파일을 지워야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작(받는 중) → 창 닫기 → 확인 창 예
    -> 다시 받기 제출의 기록 moov_file 경로 == 그 파일, 엔진 멈춤을 기다릴 때(wait) 파일 있음,
       닫은 뒤 파일 없음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    again = _retry_and_start(win, service, item)
    handed = again["content"].section_resume.moov_file.path
    service.moov_path = moov_path

    _close(win)

    assert handed == moov_path
    assert service.handles[-1].moov_at_wait == [True]
    assert not os.path.exists(moov_path)


@pytest.mark.usefixtures("answers")
def test_closing_while_downloading_keeps_the_moov_file_when_the_engine_does_not_stop(
    tmp_path: Path,
) -> None:
    """기록을 이어받는 엔진이 상한 안에 멈추지 않으면 창을 닫아도 그 moov 파일이 남아야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작(받는 중) →
    핸들 wait가 False(끝나지 않음) → 창 닫기 → 확인 창 예
    -> 닫기 받아들임, 닫은 뒤 moov 파일 있음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    _retry_and_start(win, service, item)
    service.handles[-1].ends = False

    event = _close(win)

    assert event.isAccepted()
    assert os.path.exists(moov_path)


def _late_record(folder: Path, submission: dict) -> tuple[object, str]:
    """다시 받기가 둘째 구간만 실패하며 남기는 새 기록 — 새 moov 파일 `late-moov.mp4`를 가리킨다."""
    content = submission["content"]
    late_path = str(folder / "late-moov.mp4")
    with open(late_path, "wb") as f:
        f.write(b"late moov!")
    record = SectionResume(
        selections=tuple(content.selections),
        paths=tuple(content.selection_paths),
        done=frozenset({0, 2}),
        moov_file=FileRef(path=late_path, size=10),
    ).to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at="2026-12-16T01:00:00+00:00",
    )
    return record, late_path


@pytest.mark.usefixtures("answers")
def test_closing_while_downloading_removes_the_moov_file_of_a_record_that_arrives_while_stopping(
    tmp_path: Path,
) -> None:
    """창을 닫으며 엔진 멈춤을 기다리는 사이 새 기록과 함께 실패하면 그 기록의 moov 파일도 지워야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작(받는 중) → 창 닫기 →
    확인 창 예 → 핸들 wait 안에서 다른 스레드가 `late-moov.mp4`를 가리키는 새 기록과 함께 실패 통지 (#819)
    -> 닫기 받아들임, 닫은 뒤 첫 기록의 moov 파일 · `late-moov.mp4` 둘 다 없음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    again = _retry_and_start(win, service, item)
    record, late_path = _late_record(tmp_path, again)

    def fail_from_the_engine_thread() -> None:
        engine = threading.Thread(
            target=again["on_failed_record"], args=("cut_failed", DownloadCounters(), record)
        )
        engine.start()
        engine.join()

    service.handles[-1].while_waiting = fail_from_the_engine_thread

    event = _close(win)

    assert event.isAccepted()
    assert not os.path.exists(moov_path)
    assert not os.path.exists(late_path)


def test_late_record_of_an_attempt_that_did_not_stop_in_time_removes_its_moov_file_after_a_later_stop(
    tmp_path: Path,
) -> None:
    """상한 안에 멈추지 않은 시도의 늦은 실패 기록은 다음 시도를 정리한 뒤에 와도 그 moov 파일을 지워야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 핸들 wait가 False → 정지 →
    ↻ → 다시 시작 → 정지(wait True) → 첫 다시 받기가 다른 스레드에서 `late-moov.mp4`를 가리키는 새
    기록과 함께 실패 (#819)
    -> `late-moov.mp4`가 없다, 첫 기록의 moov 파일이 있다
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    first = _retry_and_start(win, service, item)
    service.handles[-1].ends = False
    win.stopDownload()
    footer._pump()
    _retry_and_start(win, service, item)
    win.stopDownload()
    footer._pump()
    record, late_path = _late_record(tmp_path, first)

    engine = threading.Thread(
        target=first["on_failed_record"], args=("cut_failed", DownloadCounters(), record)
    )
    engine.start()
    engine.join()
    footer._pump()

    assert not os.path.exists(late_path)
    assert os.path.exists(moov_path)


def test_closing_removes_the_moov_file_of_a_queued_late_record_of_an_attempt_that_ended_after_the_limit(
    tmp_path: Path,
) -> None:
    """상한을 넘긴 시도가 늦은 실패 기록을 큐에 넣고 끝난 뒤 창을 닫으면 그 moov 파일을 지워야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작 → 핸들 wait가 False → 정지 →
    ↻ → 다시 시작 → 정지(wait True) → 첫 다시 받기가 다른 스레드에서 `late-moov.mp4`를 가리키는 새
    기록과 함께 실패 · 핸들 wait가 True(이벤트 루프를 돌리지 않음) → 창 닫기 (#819)
    -> 닫기 받아들임, `late-moov.mp4`가 없다
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    _fail_keeping_moov(win, service, item)
    first = _retry_and_start(win, service, item)
    first_handle = service.handles[-1]
    first_handle.ends = False
    win.stopDownload()
    footer._pump()
    _retry_and_start(win, service, item)
    win.stopDownload()
    footer._pump()
    record, late_path = _late_record(tmp_path, first)
    engine = threading.Thread(
        target=first["on_failed_record"], args=("cut_failed", DownloadCounters(), record)
    )
    engine.start()
    engine.join()
    first_handle.ends = True

    event = _close(win)

    assert event.isAccepted()
    assert not os.path.exists(late_path)


@pytest.mark.usefixtures("answers")
def test_closing_while_the_retry_finishes_removes_the_records_moov_file(tmp_path: Path) -> None:
    """창을 닫으며 엔진 멈춤을 기다리는 사이 완료되면 카드가 완료가 되고 기록의 moov 파일이 없어야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → ↻ → 다시 시작(받는 중) → 창 닫기 → 확인 창
    예 → 핸들 wait 안에서 다른 스레드가 완료 통지 (#823)
    -> 닫기 받아들임, 카드 FINISHED, moov 파일 없음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    again = _retry_and_start(win, service, item)

    def finish_from_the_engine_thread() -> None:
        engine = threading.Thread(target=again["on_finished_counters"], args=(DownloadCounters(),))
        engine.start()
        engine.join()

    service.handles[-1].while_waiting = finish_from_the_engine_thread

    event = _close(win)

    assert event.isAccepted()
    assert item.downloadState == DownloadState.FINISHED
    assert not os.path.exists(moov_path)


class _LockedFiles:
    """다른 프로그램이 잠근 파일 대역 — 잠근 경로의 ``os.remove``만 PermissionError를 낸다."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.paths: set[str] = set()
        self.refused: list[str] = []  # 잠겨 있어 거절한 삭제 — 부른 차례
        self._remove = os.remove
        monkeypatch.setattr(os, "remove", self._remove_unless_locked)

    def _remove_unless_locked(self, path: str, **kwargs: object) -> None:
        if path in self.paths:
            self.refused.append(path)
            raise PermissionError(13, "locked", path)
        self._remove(path, **kwargs)


@pytest.fixture
def locked(monkeypatch: pytest.MonkeyPatch) -> _LockedFiles:
    """잠근 파일 목록 — 비어 있으면 삭제는 평소와 같다. 앱이 기억한 경로는 테스트마다 비운다."""
    monkeypatch.setattr(moov_handoff, "_undeleted", set())
    return _LockedFiles(monkeypatch)


def _drop_by_finishing(
    win: VodDownloader, service: _Service, item: ContentItem, folder: Path
) -> None:
    """다시 받기가 완료되어 카드가 기록을 버린다."""
    again = _retry_and_start(win, service, item)
    again["data"].model.finish()
    again["on_finished_counters"](DownloadCounters())
    footer._pump()
    assert item.downloadState == DownloadState.FINISHED


def _drop_by_new_record(
    win: VodDownloader, service: _Service, item: ContentItem, folder: Path
) -> None:
    """다시 받기가 새 기록과 함께 실패해 카드가 옛 기록을 바꾼다."""
    again = _retry_and_start(win, service, item)
    record, _late_path = _late_record(folder, again)
    again["data"].model.fail()
    again["on_failed_record"]("cut_failed", DownloadCounters(), record)
    footer._pump()
    assert item.section_retry is not None


def _drop_by_release(
    win: VodDownloader, service: _Service, item: ContentItem, folder: Path
) -> None:
    """지운 카드를 되살릴 수 없게 되어 목록이 카드를 놓는다."""
    win.contentManager.removeItem(item)
    win.contentManager.model.release([item])
    footer._pump()
    assert item.section_retry is None


DROPS = pytest.mark.parametrize(
    "drop_record",
    [_drop_by_finishing, _drop_by_new_record, _drop_by_release],
    ids=["finished", "new-record", "released"],
)


@DROPS
def test_closing_removes_a_moov_file_that_was_locked_when_the_card_dropped_its_record(
    tmp_path: Path,
    locked: _LockedFiles,
    drop_record: Callable[[VodDownloader, _Service, ContentItem, Path], None],
) -> None:
    """카드가 기록을 버릴 때 잠겨 있던 moov 파일은 잠금이 풀린 뒤 창을 닫으면 지워져야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → 그 파일 잠금 → 카드가 기록을 버림
    (완료 · 새 기록 · 카드 놓음) → 잠금 풀림 → 창 닫기 (#823)
    -> 버릴 때 삭제 1회 거절 · 파일 있음, 닫기 받아들임, 닫은 뒤 moov 파일 없음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    locked.paths.add(moov_path)
    drop_record(win, service, item, tmp_path)
    assert locked.refused == [moov_path]
    assert os.path.exists(moov_path)
    locked.paths.clear()

    event = _close(win)

    assert event.isAccepted()
    assert not os.path.exists(moov_path)


def test_closing_with_a_moov_file_still_locked_warns_and_closes(
    tmp_path: Path, locked: _LockedFiles, caplog: pytest.LogCaptureFixture
) -> None:
    """닫을 때도 moov 파일이 잠겨 있으면 한 번만 다시 지워 보고 경고를 남긴 채 창이 닫혀야 한다.

    구간 셋, moov 파일을 가리키는 기록과 함께 둘째만 실패 → 그 파일 잠금 → 다시 받기 완료 → 창 닫기 (#823)
    -> 닫기 받아들임, 닫는 동안 삭제 거절 1회 · 그 경로의 WARNING 1건, 파일 있음
    """
    win, service = _window(tmp_path)
    item = _card(win, tmp_path)
    moov_path = _fail_keeping_moov(win, service, item)
    locked.paths.add(moov_path)
    _drop_by_finishing(win, service, item, tmp_path)
    locked.refused.clear()
    caplog.clear()

    event = _close(win)

    warned = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and moov_path in record.getMessage()
    ]
    assert event.isAccepted()
    assert locked.refused == [moov_path]
    assert [record.name for record in warned] == ["app.download.moov_handoff"]
    assert os.path.exists(moov_path)
