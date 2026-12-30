"""엔진 호스트(EngineHost)의 다운로드 로거 공장 · 시작 정보 블록 · heartbeat 테스트 (#825).

서비스는 받은 인자를 적어 두는 대역, 로거 공장은 부른 메서드를 적는 로거 대역을 돌려준다. 명령은
큐로 넣고 통지 줄은 풀어서 적는다.
"""

import queue
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from core.models.content_convert import spec_of
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.download_task import InvalidStateTransitionError
from core.models.engine_wire import (
    AcceptedNotice,
    EndedNotice,
    FailedNotice,
    HeartbeatNotice,
    PauseCommand,
    ResumeCommand,
    StateNotice,
    SubmitCommand,
    decode,
    encode,
)
from core.models.plan import TimeRange
from core.services.engine_host import EngineHost
from core.utils.paths import release_output_paths, reserve_new_section_output_paths

JOB = "job-1"
WAIT = 5.0  # 통지 · 제출을 기다리는 한도(초)
LOG_INFO = {"app_version": "0.0.0-test", "title": "제목", "output_path": "'a.mp4'"}


class _Logger:
    """다운로드 로거 대역 — 부른 메서드와 인자를 차례대로 적는다."""

    def __init__(self, fail_on: frozenset[str] = frozenset()) -> None:
        self.calls: list[tuple] = []
        self.fail_on = fail_on  # 적은 뒤 OSError를 낼 메서드 이름

    def _fail_if(self, name: str) -> None:
        if name in self.fail_on:
            raise OSError(f"{name} 실패")

    def log_start_info(self, info: dict[str, str]) -> None:
        self.calls.append(("log_start_info", list(info.items())))
        self._fail_if("log_start_info")

    def log_section_paths_changed(
        self, candidates: tuple[str, ...], reserved: tuple[str, ...]
    ) -> None:
        self.calls.append(("log_section_paths_changed", candidates, reserved))

    def info(self, message: str) -> None:
        self.calls.append(("info", message))

    def save_and_close(self) -> None:
        self.calls.append(("save_and_close",))
        self._fail_if("save_and_close")


class _Handle:
    """서비스 핸들 대역 — 상태 명령이 받아들여질지를 테스트가 정한다."""

    suspended = False  # 받은 것을 남기고 멈추지 않는다 (#190)

    def __init__(self) -> None:
        self.state = DownloadState.RUNNING
        self.engine: object | None = object()
        self.refuse = False  # True면 상태 명령이 허용되지 않는 전이다
        self.stopped = threading.Event()  # stop을 불렀다

    def _move(self) -> bool:
        if self.refuse:
            raise InvalidStateTransitionError("허용되지 않는 전이")
        return True

    pause = resume = _move

    def stop(self) -> bool:
        self.stopped.set()
        return self._move()


class _Service:
    """submit이 받은 인자를 적어 두는 서비스 대역."""

    def __init__(self) -> None:
        self.calls: dict = {}
        self.handle = _Handle()
        self.fail_submit: Exception | None = None
        self.submitted = threading.Event()

    def submit(self, content: object, **kwargs: object) -> _Handle:
        self.calls = kwargs
        if self.fail_submit is not None:
            raise self.fail_submit
        self.submitted.set()
        return self.handle


class _Lines:
    """쓴 통지 줄을 풀어서 적는다."""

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


class _Host:
    """서비스 대역 · 줄 기록 · 명령 큐 · 만든 로거를 묶는다."""

    def __init__(self, *, with_factory: bool = False, **host_args: object) -> None:
        self.service = _Service()
        self.lines = _Lines()
        self.commands: queue.Queue[str | None] = queue.Queue()
        self.loggers: list[_Logger] = []
        self.logger_fail_on: frozenset[str] = frozenset()  # 만들 로거가 실패할 메서드
        if with_factory:
            host_args["logger_factory"] = self.make_logger
        self.engine_host = EngineHost(
            self.service,
            read_command=self.commands.get,
            write_line=self.lines.write,
            **host_args,
        )
        self.engine_host.start()

    def make_logger(self) -> _Logger:
        """로거 공장 — 만든 로거를 적어 둔다."""
        made = _Logger(self.logger_fail_on)
        self.loggers.append(made)
        return made

    def submit(self, data: DownloadData, log_info: dict[str, str]) -> dict:
        """제출 명령을 넣고 서비스 대역이 받은 인자를 돌려준다."""
        self.commands.put(
            encode(
                SubmitCommand(
                    job=JOB,
                    attempt=1,
                    content=spec_of(data.content),
                    resume=None,
                    moov=None,
                    log_info=log_info,
                )
            )
        )
        assert self.service.submitted.wait(WAIT)
        return self.service.calls

    def close(self) -> None:
        self.commands.put(None)
        if "on_done" in self.service.calls:
            self.service.calls["on_done"]()
        assert self.engine_host.join(WAIT), "호스트 쓰기 스레드가 끝나지 않았다"
        for notice in self.lines.notices:
            if isinstance(notice, AcceptedNotice):
                release_output_paths(notice.section_paths)  # 대역은 엔진처럼 예약을 풀지 않는다


@pytest.fixture
def made() -> Iterator[_Host]:
    """로거 공장을 넣은 호스트 — 끝에 명령 읽기를 끝낸다."""
    host = _Host(with_factory=True)
    yield host
    host.close()


def _data(folder: Path | None = None) -> DownloadData:
    """m3u8 전체 다운로드. folder를 주면 구간 하나(`제목_1.mp4`)를 받는 mp4 다운로드."""
    data = DownloadData(
        base_url="https://example.invalid/a.m3u8",
        vod_url="https://chzzk.naver.com/video/1",
        output_path="unused.mp4",
        resolution=144,
        content_type="m3u8" if folder is None else "video",
    )
    if folder is not None:
        data.content.selections = (TimeRange(1.0, 2.0),)
        data.content.selection_paths = (str(folder / "제목_1.mp4"),)
    return data


def _ended(notices: list) -> bool:
    return any(isinstance(notice, EndedNotice) for notice in notices)


def test_host_hands_the_factory_logger_with_the_start_block_to_the_service(made: _Host) -> None:
    """로거 공장을 넣은 호스트에 제출하면 공장이 만든 로거가 log_info를 받은 차례대로 적은 채 서비스에 가야 한다.

    log_info = {app_version, title, output_path} (그 차례)
    -> 로거 1개, 서비스가 받은 task_logger가 그 로거,
       로거 호출 == [("log_start_info", [app_version, title, output_path 차례의 (이름, 값)])]
    """
    calls = made.submit(_data(), LOG_INFO)

    assert len(made.loggers) == 1
    assert calls["task_logger"] is made.loggers[0]
    assert made.loggers[0].calls == [("log_start_info", list(LOG_INFO.items()))]


def test_host_without_a_factory_hands_no_logger() -> None:
    """로거 공장 없이 만든 호스트에 제출하면 서비스가 받은 task_logger가 None이어야 한다.

    EngineHost(logger_factory 생략), log_info 있음
    -> 서비스 submit 인자 task_logger is None
    """
    host = _Host()
    try:
        calls = host.submit(_data(), LOG_INFO)
        assert calls["task_logger"] is None
    finally:
        host.close()


def test_host_logs_the_section_names_it_changed_after_the_start_block(
    made: _Host, tmp_path: Path
) -> None:
    """다른 다운로드가 쥔 구간 이름이면 호스트가 시작 블록 바로 뒤에 바뀐 이름 줄을 적어야 한다.

    후보 `제목_1.mp4`를 다른 다운로드가 예약해 둠 → 같은 후보로 제출
    -> 로거 호출 == [log_start_info, log_section_paths_changed(후보, 예약한 경로)],
       예약한 경로 이름 == "제목_1 (1).mp4" == accepted 통지의 경로
    """
    data = _data(tmp_path)
    candidates = tuple(data.content.selection_paths)
    held = reserve_new_section_output_paths(candidates)
    try:
        made.submit(data, LOG_INFO)
        accepted = next(
            notice
            for notice in made.lines.wait_for(
                lambda notices: any(isinstance(n, AcceptedNotice) for n in notices)
            )
            if isinstance(notice, AcceptedNotice)
        )
    finally:
        release_output_paths(held)

    reserved = tuple(accepted.section_paths)
    assert reserved == (str(tmp_path / "제목_1 (1).mp4"),)
    assert made.loggers[0].calls == [
        ("log_start_info", list(LOG_INFO.items())),
        ("log_section_paths_changed", candidates, reserved),
    ]


def test_host_does_not_log_section_names_it_kept(made: _Host, tmp_path: Path) -> None:
    """후보 구간 이름을 그대로 예약하면 호스트가 바뀐 이름 줄을 적지 않아야 한다.

    후보 `제목_1.mp4`, 아무도 예약하지 않음
    -> 로거 호출 == [log_start_info]
    """
    made.submit(_data(tmp_path), LOG_INFO)

    assert made.loggers[0].calls == [("log_start_info", list(LOG_INFO.items()))]


@pytest.mark.parametrize(
    ("command", "line"),
    [(PauseCommand, "Download paused"), (ResumeCommand, "Download resumed")],
)
def test_host_logs_a_transition_it_made(
    made: _Host, command: type[PauseCommand | ResumeCommand], line: str
) -> None:
    """일시정지 · 재개 명령으로 전이하면 호스트가 그 시도의 로거에 전이 줄을 적어야 한다.

    pause 명령 → "Download paused", resume 명령 → "Download resumed"
    -> 로거 호출의 끝 == ("info", 그 줄)
    """
    made.submit(_data(), LOG_INFO)
    calls = made.service.calls
    made.commands.put(encode(command(job=JOB, attempt=1)))
    calls["on_state_change"](DownloadState.PAUSED)  # 전이 콜백 — 명령 처리가 끝난 뒤 온다
    made.lines.wait_for(lambda notices: any(isinstance(n, StateNotice) for n in notices))
    deadline = time.monotonic() + WAIT
    while ("info", line) not in made.loggers[0].calls and time.monotonic() < deadline:
        time.sleep(0.01)

    assert made.loggers[0].calls[-1] == ("info", line)


def test_host_does_not_log_a_refused_transition(made: _Host) -> None:
    """허용되지 않는 일시정지 명령이면 호스트가 전이 줄을 적지 않아야 한다.

    핸들이 전이를 거절 → pause 명령 → rejected · state 통지
    -> 로거 호출 == [log_start_info]
    """
    made.submit(_data(), LOG_INFO)
    made.service.handle.refuse = True
    made.commands.put(encode(PauseCommand(job=JOB, attempt=1)))
    made.lines.wait_for(lambda notices: any(isinstance(n, StateNotice) for n in notices))

    assert made.loggers[0].calls == [("log_start_info", list(LOG_INFO.items()))]


def test_host_closes_the_logger_when_the_service_refuses_the_job(made: _Host) -> None:
    """서비스가 제출을 받지 않으면 호스트가 만든 로거를 닫고 실패 · ended를 보내야 한다.

    서비스 submit이 ValueError
    -> 로거 호출의 끝 == ("save_and_close",), 통지에 failed · ended
    """
    made.service.fail_submit = ValueError("지원하지 않는 컨텐츠")
    made.commands.put(
        encode(
            SubmitCommand(
                job=JOB,
                attempt=1,
                content=spec_of(_data().content),
                resume=None,
                moov=None,
                log_info=LOG_INFO,
            )
        )
    )
    notices = made.lines.wait_for(_ended)

    assert made.loggers[0].calls[-1] == ("save_and_close",)
    assert any(isinstance(notice, FailedNotice) for notice in notices)


def _submit_command(log_info: dict[str, str]) -> str:
    return encode(
        SubmitCommand(
            job=JOB,
            attempt=1,
            content=spec_of(_data().content),
            resume=None,
            moov=None,
            log_info=log_info,
        )
    )


def test_host_closes_the_logger_when_the_start_block_fails(made: _Host) -> None:
    """시작 블록을 적다가 로거가 실패하면 호스트가 그 로거를 닫고 서비스에 넘기지 않은 채 실패 · ended를 보내야 한다.

    로거 log_start_info가 OSError
    -> 로거 호출 == [log_start_info, save_and_close], 서비스 submit 안 불림, 통지에 failed · ended
    """
    made.logger_fail_on = frozenset({"log_start_info"})
    made.commands.put(_submit_command(LOG_INFO))
    notices = made.lines.wait_for(_ended)

    assert made.loggers[0].calls == [
        ("log_start_info", list(LOG_INFO.items())),
        ("save_and_close",),
    ]
    assert not made.service.submitted.is_set()
    assert any(isinstance(notice, FailedNotice) for notice in notices)


def test_host_ends_the_job_even_when_closing_the_logger_fails(made: _Host) -> None:
    """서비스가 제출을 받지 않고 로거 닫기도 실패하면 호스트가 그래도 실패 · ended를 보내야 한다.

    서비스 submit이 ValueError, 로거 save_and_close가 OSError
    -> 통지에 failed · ended(how="failed")
    """
    made.logger_fail_on = frozenset({"save_and_close"})
    made.service.fail_submit = ValueError("지원하지 않는 컨텐츠")
    made.commands.put(_submit_command(LOG_INFO))
    notices = made.lines.wait_for(_ended)

    assert any(isinstance(notice, FailedNotice) for notice in notices)
    assert notices[-1].how == "failed"


def test_host_sends_heartbeats_with_the_resident_bytes() -> None:
    """heartbeat 간격을 준 호스트는 제출 없이도 그 간격마다 상주 메모리를 실은 heartbeat를 보내야 한다.

    heartbeat_seconds=0.02, resident_bytes → 4096
    -> heartbeat 통지 3개 이상, 모두 rss == 4096
    """
    host = _Host(heartbeat_seconds=0.02, resident_bytes=lambda: 4096)
    try:
        notices = host.lines.wait_for(
            lambda found: sum(isinstance(n, HeartbeatNotice) for n in found) >= 3
        )
    finally:
        host.close()

    beats = [notice for notice in notices if isinstance(notice, HeartbeatNotice)]
    assert all(beat.rss == 4096 for beat in beats)


def test_host_sends_zero_rss_when_memory_is_unreadable() -> None:
    """상주 메모리를 읽지 못하면 heartbeat가 rss 0으로 가야 한다.

    heartbeat_seconds=0.02, resident_bytes → None
    -> 첫 heartbeat 통지 rss == 0
    """
    host = _Host(heartbeat_seconds=0.02, resident_bytes=lambda: None)
    try:
        notices = host.lines.wait_for(
            lambda found: any(isinstance(n, HeartbeatNotice) for n in found)
        )
    finally:
        host.close()

    assert next(n for n in notices if isinstance(n, HeartbeatNotice)).rss == 0


def test_host_stops_heartbeats_after_the_end_command() -> None:
    """끝 명령을 받은 호스트는 그 뒤 heartbeat를 쓰기 큐에 넣지 않아야 한다.

    heartbeat_seconds=0.02 → heartbeat 1개를 받은 뒤 명령 끝 · 쓰기 스레드 끝 → 0.1초 기다림
    -> 쓰기 큐가 비어 있다(쓰기 스레드가 끝난 뒤 넣은 줄 0개)
    """
    host = _Host(heartbeat_seconds=0.02, resident_bytes=lambda: 1)
    try:
        host.lines.wait_for(lambda found: any(isinstance(n, HeartbeatNotice) for n in found))
    finally:
        host.close()
    time.sleep(0.1)  # heartbeat 간격의 다섯 배

    assert host.engine_host._out.empty()


def test_host_stops_heartbeats_when_writing_fails() -> None:
    """통지 줄 쓰기가 실패하면 호스트가 그 뒤 heartbeat를 쓰기 큐에 넣지 않아야 한다.

    heartbeat_seconds=0.02, 쓰기 함수가 늘 OSError → 첫 heartbeat 쓰기 실패 → 0.1초 기다림
    -> 쓰기 스레드 끝, 그 뒤 0.1초 동안 쓰기 큐의 줄 수가 늘지 않는다
    """
    tried = threading.Event()

    def broken_write(line: str) -> None:
        tried.set()
        raise OSError("파이프가 닫혔다")

    commands: queue.Queue[str | None] = queue.Queue()
    engine_host = EngineHost(
        _Service(),
        read_command=commands.get,
        write_line=broken_write,
        heartbeat_seconds=0.02,
        resident_bytes=lambda: 1,
    )
    engine_host.start()
    try:
        assert tried.wait(WAIT)
        assert engine_host.join(WAIT)
        time.sleep(0.05)  # 쓰기 스레드가 그만둔 뒤 heartbeat 스레드가 멈출 틈
        queued = engine_host._out.qsize()
        time.sleep(0.1)  # heartbeat 간격의 다섯 배
        assert engine_host._out.qsize() == queued
    finally:
        commands.put(None)


def test_host_stops_heartbeats_while_waiting_for_jobs_after_the_end_command() -> None:
    """끝 명령을 받은 호스트는 도는 시도가 끝나기를 기다리는 동안에도 heartbeat를 보내지 않아야 한다.

    heartbeat_seconds=0.02, 끝나지 않는 시도 하나 → 명령 끝 → 호스트가 그 시도를 중지(ended 대기 중)
    -> 중지한 때의 heartbeat 통지 수 == 0.1초 뒤 heartbeat 통지 수
    """
    host = _Host(heartbeat_seconds=0.02, resident_bytes=lambda: 1)
    try:
        host.submit(_data(), LOG_INFO)
        host.commands.put(None)
        assert host.service.handle.stopped.wait(WAIT)
        time.sleep(0.02)  # 끝 표시 전에 깨어 있던 heartbeat 하나가 쓰일 틈
        beats = sum(isinstance(n, HeartbeatNotice) for n in host.lines.notices)
        time.sleep(0.1)  # heartbeat 간격의 다섯 배
        assert sum(isinstance(n, HeartbeatNotice) for n in host.lines.notices) == beats
    finally:
        host.close()


def test_host_without_an_interval_sends_no_heartbeat() -> None:
    """heartbeat 간격 없이 만든 호스트는 heartbeat를 보내지 않아야 한다.

    EngineHost(heartbeat_seconds 생략) → 제출 · 0.1초 기다림
    -> heartbeat 통지 0개, accepted 통지 1개
    """
    host = _Host()
    try:
        host.submit(_data(), LOG_INFO)
        time.sleep(0.1)
        notices = host.lines.wait_for(
            lambda found: any(isinstance(n, AcceptedNotice) for n in found)
        )
    finally:
        host.close()

    assert not any(isinstance(notice, HeartbeatNotice) for notice in notices)
