"""엔진 호스트(EngineHost)의 구간 파일 이름 예약 · moov 파일 정리 테스트 (#818).

서비스는 받은 콜백을 적어 두는 대역으로 바꾸고, 테스트가 그 콜백을 불러 엔진이 낸 일을 흉내 낸다.
대역은 예약을 풀지 않는다 — 엔진(다운로더 ``run``)이 아직 돌고 있는 것과 같다.
"""

import os
import queue
import threading
from collections.abc import Callable, Iterator

import pytest

from core.models.content_convert import spec_of, stream_spec
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.engine_wire import (
    AcceptedNotice,
    EndedNotice,
    FileRef,
    ResumeRecord,
    SubmitCommand,
    decode,
    encode,
)
from core.models.events import DownloadCounters
from core.models.plan import TimeRange
from core.models.section_resume import SectionResume
from core.services.engine_host import EngineHost
from core.utils.paths import release_output_paths

WAIT = 5.0  # 통지를 기다리는 한도(초)
SELECTION = TimeRange(1.0, 2.0)  # 구간 하나 — 값은 쓰지 않는다


class _Handle:
    """서비스 핸들 대역 — 엔진을 만들었는지만 테스트가 정한다."""

    suspended = False  # 받은 것을 남기고 멈추지 않는다 (#190)

    def __init__(self, engine_started: bool) -> None:
        self.state = DownloadState.RUNNING
        self.engine: object | None = object() if engine_started else None

    def stop(self) -> bool:
        return True


class _Service:
    """submit마다 받은 콜백을 적어 두는 서비스 대역."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.engine_started = True  # False면 엔진을 만들기 전에 끝난 시도다
        self.fail_submit: Exception | None = None  # 있으면 submit이 이 예외를 낸다
        self._submitted = threading.Condition()

    def submit(self, content, **kwargs) -> _Handle:
        if self.fail_submit is not None:
            raise self.fail_submit
        with self._submitted:
            self.calls.append(kwargs)
            self._submitted.notify_all()
        return _Handle(self.engine_started)

    def wait_for(self, count: int) -> dict:
        with self._submitted:
            assert self._submitted.wait_for(lambda: len(self.calls) >= count, WAIT)
            return self.calls[count - 1]


class _Lines:
    """쓴 통지 줄을 적는다."""

    def __init__(self) -> None:
        self.notices: list = []
        self._changed = threading.Condition()

    def write(self, line: str) -> None:
        with self._changed:
            self.notices.append(decode(line))
            self._changed.notify_all()

    def wait_for(self, ready: Callable[[list], bool]) -> list:
        with self._changed:
            assert self._changed.wait_for(lambda: ready(self.notices), WAIT), self.notices
            return list(self.notices)


@pytest.fixture
def host() -> Iterator[tuple[_Service, _Lines, queue.Queue]]:
    """서비스 대역 · 줄 기록 · 명령 큐를 묶은 호스트를 띄운다. 끝에 남은 시도를 끝내고 예약을 푼다."""
    service = _Service()
    lines = _Lines()
    commands: queue.Queue[str | None] = queue.Queue()
    engine_host = EngineHost(service, read_command=commands.get, write_line=lines.write)
    engine_host.start()
    yield service, lines, commands
    commands.put(None)
    for calls in service.calls:
        calls["on_done"]()  # 끝내지 않은 시도를 끝낸다 — 두 번 불려도 ended는 하나다
    assert engine_host.join(WAIT), "호스트 쓰기 스레드가 끝나지 않았다"
    for notice in lines.notices:
        if isinstance(notice, AcceptedNotice):
            release_output_paths(notice.section_paths)  # 대역은 엔진처럼 예약을 풀지 않는다


def _data(folder) -> DownloadData:
    """구간 하나를 `제목_1.mp4`로 받는 mp4 다운로드."""
    data = DownloadData(
        base_url="https://example.invalid/a.mp4",
        vod_url="https://chzzk.naver.com/video/1",
        output_path=str(folder / "unused.mp4"),
        resolution=144,
        content_type="video",
    )
    data.content.selections = (SELECTION,)
    data.content.selection_paths = (str(folder / "제목_1.mp4"),)
    return data


def _submit(
    commands: queue.Queue,
    data: DownloadData,
    job: str,
    attempt: int = 1,
    *,
    moov: FileRef | None = None,
    resume: ResumeRecord | None = None,
) -> None:
    commands.put(
        encode(
            SubmitCommand(
                job=job, attempt=attempt, content=spec_of(data.content), resume=resume, moov=moov
            )
        )
    )


def _accepted(lines: _Lines, job: str, attempt: int = 1) -> tuple[str, ...]:
    def found(notices: list) -> AcceptedNotice | None:
        return next(
            (
                notice
                for notice in notices
                if isinstance(notice, AcceptedNotice)
                and (notice.job, notice.attempt) == (job, attempt)
            ),
            None,
        )

    return tuple(found(lines.wait_for(lambda notices: found(notices) is not None)).section_paths)


def _ended(lines: _Lines, job: str, attempt: int = 1) -> EndedNotice:
    def found(notices: list) -> EndedNotice | None:
        return next(
            (
                notice
                for notice in notices
                if isinstance(notice, EndedNotice)
                and (notice.job, notice.attempt) == (job, attempt)
            ),
            None,
        )

    return found(lines.wait_for(lambda notices: found(notices) is not None))


def _moov_file(folder, name: str = "moov.mp4") -> FileRef:
    path = str(folder / name)
    with open(path, "wb") as f:
        f.write(b"moov bytes")
    return FileRef(path=path, size=10)


def _record(data: DownloadData, moov: FileRef | None) -> ResumeRecord:
    """구간 하나를 끝내지 못한 이어받기 기록 — moov 파일로 ``moov``를 가리킨다."""
    content = data.content
    return SectionResume(
        selections=content.selections,
        paths=content.selection_paths,
        done=frozenset(),
        moov_file=moov,
    ).to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at="2026-12-15T00:00:00+00:00",
    )


def test_host_gives_the_second_job_with_a_reserved_name_the_next_number(host, tmp_path) -> None:
    """다른 시도가 예약한 후보 이름으로 제출하면 accepted가 " (1)"을 붙인 경로를 알려야 한다.

    같은 후보(`제목_1.mp4`)로 job-1 제출 → 끝내지 않은 채 job-2 제출
    -> job-1의 accepted 경로 == 후보, job-2의 accepted 경로 == `제목_1 (1).mp4`
    """
    service, lines, commands = host
    data = _data(tmp_path)

    _submit(commands, data, "job-1")
    first = _accepted(lines, "job-1")
    _submit(commands, data, "job-2")
    second = _accepted(lines, "job-2")
    service.wait_for(2)  # accepted는 submit보다 먼저 온다 — 정리가 두 시도를 끝내게

    assert first == data.content.selection_paths
    assert second == (str(tmp_path / "제목_1 (1).mp4"),)


def test_host_releases_the_names_of_a_job_that_ended_before_its_engine_ran(host, tmp_path) -> None:
    """엔진이 돌기 전에 끝난 시도의 이름은 호스트가 풀어, 다시 받기가 같은 이름을 받아야 한다.

    엔진을 만들지 않는 서비스 대역, 후보 `제목_1.mp4`로 제출 → 워커 끝(ended skipped) → 같은 후보로 다시 제출
    -> 첫 ended.how == "skipped", 다시 받기의 accepted 경로 == 후보(" (1)" 없음)
    """
    service, lines, commands = host
    service.engine_started = False
    data = _data(tmp_path)
    _submit(commands, data, "job-1", attempt=1)
    service.wait_for(1)["on_done"]()
    assert _ended(lines, "job-1", attempt=1).how == "skipped"

    _submit(commands, data, "job-1", attempt=2)
    again = _accepted(lines, "job-1", attempt=2)
    service.wait_for(2)  # accepted는 submit보다 먼저 온다 — 정리가 다시 받기를 끝내게

    assert again == data.content.selection_paths


def test_host_releases_the_names_of_a_job_whose_submit_failed(host, tmp_path) -> None:
    """서비스가 제출을 받지 않은 시도의 이름은 호스트가 풀어, 다시 받기가 같은 이름을 받아야 한다.

    submit이 ValueError를 내는 서비스 대역, 후보 `제목_1.mp4`로 제출 → 대역을 고침 → 같은 후보로 다시 제출
    -> 첫 ended.how == "failed", 다시 받기의 accepted 경로 == 후보(" (1)" 없음)
    """
    service, lines, commands = host
    service.fail_submit = ValueError("지원하지 않는 컨텐츠")
    data = _data(tmp_path)
    _submit(commands, data, "job-1", attempt=1)
    assert _ended(lines, "job-1", attempt=1).how == "failed"
    service.fail_submit = None

    _submit(commands, data, "job-1", attempt=2)
    again = _accepted(lines, "job-1", attempt=2)
    service.wait_for(1)  # accepted는 submit보다 먼저 온다 — 정리가 다시 받기를 끝내게

    assert again == data.content.selection_paths


def test_host_removes_the_handed_moov_file_when_the_job_ends(host, tmp_path) -> None:
    """넘겨받은 moov 파일은 시도가 끝나면 지워야 한다.

    moov 파일을 실은 제출 → finished → 워커 끝
    -> ended.how == "finished", moov 파일이 없다
    """
    service, lines, commands = host
    moov = _moov_file(tmp_path)
    _submit(commands, _data(tmp_path), "job-1", moov=moov)
    calls = service.wait_for(1)

    calls["on_finished_counters"](DownloadCounters())
    calls["on_done"]()

    assert _ended(lines, "job-1").how == "finished"
    assert not os.path.exists(moov.path)


def test_host_keeps_the_moov_file_that_the_failed_record_points_to(host, tmp_path) -> None:
    """실패 기록이 가리키는 moov 파일은 시도가 끝나도 남겨야 한다.

    moov 파일을 실은 제출 → 그 파일을 moov_file로 든 기록과 함께 실패 → 워커 끝
    -> ended.how == "failed", moov 파일이 그대로 있다
    """
    service, lines, commands = host
    moov = _moov_file(tmp_path)
    data = _data(tmp_path)
    content = data.content
    _submit(commands, data, "job-1", moov=moov)
    calls = service.wait_for(1)
    record = SectionResume(
        selections=content.selections,
        paths=content.selection_paths,
        done=frozenset(),
        moov_file=moov,
    ).to_record(
        url=content.url,
        resolution=content.resolution,
        stream=stream_spec(content.stream),
        output_path=content.output_path,
        written_at="2026-12-15T00:00:00+00:00",
    )

    calls["on_failed_record"]("download_failed", DownloadCounters(), record)
    calls["on_done"]()

    assert _ended(lines, "job-1").how == "failed"
    assert os.path.exists(moov.path)


def test_host_keeps_the_resume_records_moov_file_when_the_job_ends_before_its_engine_ran(
    host, tmp_path
) -> None:
    """이어받기 기록의 moov 파일은 엔진이 돌기 전에 끝난 시도(대기 중 정지)가 지우지 않아야 한다.

    엔진을 만들지 않는 서비스 대역, moov 파일을 가리키는 기록으로 다시 받기 제출 → 워커 끝 (#819)
    -> ended.how == "skipped", moov 파일이 그대로 있다
    """
    service, lines, commands = host
    service.engine_started = False
    data = _data(tmp_path)
    moov = _moov_file(tmp_path)
    _submit(commands, data, "job-1", attempt=2, resume=_record(data, moov))
    service.wait_for(1)["on_done"]()

    assert _ended(lines, "job-1", attempt=2).how == "skipped"
    assert os.path.exists(moov.path)


def test_host_keeps_the_resume_records_moov_file_when_the_job_is_stopped(host, tmp_path) -> None:
    """이어받기 기록의 moov 파일은 엔진이 돌다 정지한 시도가 지우지 않아야 한다.

    moov 파일을 가리키는 기록으로 다시 받기 제출 → 끝 통지 없이 워커 끝 (#819)
    -> ended.how == "stopped", moov 파일이 그대로 있다
    """
    service, lines, commands = host
    data = _data(tmp_path)
    moov = _moov_file(tmp_path)
    _submit(commands, data, "job-1", attempt=2, resume=_record(data, moov))
    service.wait_for(1)["on_done"]()

    assert _ended(lines, "job-1", attempt=2).how == "stopped"
    assert os.path.exists(moov.path)


def test_host_keeps_the_resume_records_moov_file_when_the_job_fails_without_a_record(
    host, tmp_path
) -> None:
    """이어받기 기록의 moov 파일은 새 기록 없이 실패한 시도가 지우지 않아야 한다.

    moov 파일을 가리키는 기록으로 다시 받기 제출 → 기록 없이 실패 → 워커 끝 (#819)
    -> ended.how == "failed", moov 파일이 그대로 있다
    """
    service, lines, commands = host
    data = _data(tmp_path)
    moov = _moov_file(tmp_path)
    _submit(commands, data, "job-1", attempt=2, resume=_record(data, moov))
    calls = service.wait_for(1)

    calls["on_failed_record"]("download_failed", DownloadCounters(), None)
    calls["on_done"]()

    assert _ended(lines, "job-1", attempt=2).how == "failed"
    assert os.path.exists(moov.path)


def test_host_keeps_the_resume_records_moov_file_when_the_job_finishes(host, tmp_path) -> None:
    """이어받기 기록의 moov 파일은 다시 받기가 완료돼도 호스트가 지우지 않아야 한다.

    moov 파일을 가리키는 기록으로 다시 받기 제출 → finished → 워커 끝 (#823)
    -> ended.how == "finished", moov 파일이 그대로 있다
    """
    service, lines, commands = host
    data = _data(tmp_path)
    moov = _moov_file(tmp_path)
    _submit(commands, data, "job-1", attempt=2, resume=_record(data, moov))
    calls = service.wait_for(1)

    calls["on_finished_counters"](DownloadCounters())
    calls["on_done"]()

    assert _ended(lines, "job-1", attempt=2).how == "finished"
    assert os.path.exists(moov.path)


def test_host_keeps_the_resume_records_moov_file_when_the_job_fails_with_a_new_record(
    host, tmp_path
) -> None:
    """이어받기 기록의 moov 파일은 다른 파일을 가리키는 새 기록과 함께 실패해도 남겨야 한다.

    `old.mp4`를 가리키는 기록 · moov 파일 `new.mp4`로 다시 받기 제출 → `new.mp4`를 가리키는 새
    기록과 함께 실패 → 워커 끝 (#819)
    -> ended.how == "failed", `old.mp4` · `new.mp4` 둘 다 있다
    """
    service, lines, commands = host
    data = _data(tmp_path)
    old = _moov_file(tmp_path, "old.mp4")
    new = _moov_file(tmp_path, "new.mp4")
    _submit(commands, data, "job-1", attempt=2, moov=new, resume=_record(data, old))
    calls = service.wait_for(1)

    calls["on_failed_record"]("download_failed", DownloadCounters(), _record(data, new))
    calls["on_done"]()

    assert _ended(lines, "job-1", attempt=2).how == "failed"
    assert os.path.exists(old.path)
    assert os.path.exists(new.path)
