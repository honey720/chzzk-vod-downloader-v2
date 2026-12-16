"""엔진 대리가 시작 정보 블록을 싣고 heartbeat를 버리는지 · 앱 쪽 시작 정보 기록 테스트 (#825).

전송은 보낸 명령 줄을 적고 테스트가 넣은 통지 줄을 돌려주는 대역으로 바꾼다.
"""

import logging
import queue
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from app.download.engine_client import EngineClient
from app.download.logger import StartInfoRecorder
from app.download.task import DownloadTask
from app.system import settings
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.engine_wire import (
    EndedNotice,
    HeartbeatNotice,
    Notice,
    SubmitCommand,
    decode,
    encode,
)

WAIT = 5.0  # 통지를 기다리는 한도(초)
CLIENT_LOGGER = "app.download.engine_client"  # 엔진 대리 모듈의 로거 이름


class _Transport:
    """명령 줄을 적고, 넣어 둔 통지 줄을 차례로 돌려주는 전송 대역."""

    handover = None

    def __init__(self) -> None:
        self.sent: list = []
        self.lines: queue.Queue[str | None] = queue.Queue()

    def send(self, line: str) -> None:
        self.sent.append(decode(line))

    def receive(self) -> str | None:
        try:
            return self.lines.get(timeout=WAIT)
        except queue.Empty:
            return None

    def push(self, notice: Notice) -> None:
        self.lines.put(encode(notice))


class _Item:
    """ContentItem 대역 — 받은 상태만 적는다."""

    def __init__(self) -> None:
        self.downloadState = DownloadState.WAITING

    def setDownloadState(self, state: DownloadState) -> None:
        self.downloadState = state


def _data() -> DownloadData:
    return DownloadData(
        base_url="https://example.invalid/a.m3u8",
        vod_url="https://chzzk.naver.com/video/1",
        output_path="unused.mp4",
        resolution=144,
        content_type="m3u8",
    )


def _stub_item() -> SimpleNamespace:
    """시작 정보 블록이 읽는 속성만 가진 아이템 스텁."""
    return SimpleNamespace(
        content_type="m3u8",
        title="제목",
        channel_name="채널",
        live_open_date="2026-07-28",
        duration=90,
        resolution=1080,
        total_size=0,
        output_path="out.mp4",
        download_path="downloads",
    )


def test_client_carries_log_info_in_the_submit_command() -> None:
    """log_info를 주고 제출하면 제출 명령의 log_info가 같은 이름 · 값 · 차례여야 한다.

    log_info = {"b": "2", "a": "1"} (그 차례)
    -> 보낸 SubmitCommand.log_info 항목 == [("b", "2"), ("a", "1")]
    """
    transport = _Transport()
    client = EngineClient(lambda: transport)
    data = _data()

    client.submit(data.content, data=data, log_info={"b": "2", "a": "1"})

    assert isinstance(transport.sent[0], SubmitCommand)
    assert list(transport.sent[0].log_info.items()) == [("b", "2"), ("a", "1")]


def test_client_sends_an_empty_log_info_without_one() -> None:
    """log_info 없이 제출하면 제출 명령의 log_info가 빈 사전이어야 한다.

    log_info 생략
    -> 보낸 SubmitCommand.log_info == {}
    """
    transport = _Transport()
    client = EngineClient(lambda: transport)
    data = _data()

    client.submit(data.content, data=data)

    assert transport.sent[0].log_info == {}


def test_client_drops_heartbeats_without_a_job_lookup(caplog: pytest.LogCaptureFixture) -> None:
    """heartbeat 통지는 시도를 찾지 않고 버려 「지금 시도가 아닌 통지」 기록을 남기지 않아야 한다.

    제출 1번 → ended(없는 시도 attempt 9 — 표식) · heartbeat · ended(attempt 1)
    -> 시도 끝, 엔진 대리 로거의 「지금 시도가 아닌」 기록 == 1건(표식의 EndedNotice), HeartbeatNotice 기록 0건
    """
    transport = _Transport()
    client = EngineClient(lambda: transport)
    data = _data()
    job = client.submit(data.content, data=data)
    content_id = data.content.id

    with caplog.at_level(logging.DEBUG, logger=CLIENT_LOGGER):
        transport.push(EndedNotice(job=content_id, attempt=9, seq=1, how="finished"))
        transport.push(HeartbeatNotice(rss=1024))
        transport.push(EndedNotice(job=content_id, attempt=1, seq=1, how="finished"))
        assert job.wait(WAIT)

    dropped = [
        record.getMessage()
        for record in caplog.records
        if record.name == CLIENT_LOGGER and "지금 시도가 아닌" in record.getMessage()
    ]
    assert len(dropped) == 1
    assert "EndedNotice" in dropped[0]
    assert not any("HeartbeatNotice" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("section_paths", "paths"),
    [
        ((), [("output_path", "'out.mp4'")]),
        (
            ("a_1.mp4", "a_2.mp4"),
            [("output_path_1", "'a_1.mp4'"), ("output_path_2", "'a_2.mp4'")],
        ),
    ],
)
def test_recorder_builds_the_start_block_in_order(
    monkeypatch: pytest.MonkeyPatch,
    section_paths: tuple[str, ...],
    paths: list[tuple[str, str]],
) -> None:
    """앱 쪽 기록기에 시작 정보를 넘기면 시작 블록 이름 · 글이 정해진 차례의 사전이어야 한다.

    앱 버전 "0.0.0-test", standalone 아님, 아이템 스텁(m3u8 · 제목 · 채널 · 1080 · 크기 0)
    구간 없음 · 구간 둘
    -> start_info 항목 == app_version · content_type · title · channel_name · created_date ·
       duration · resolution · total_size · output_path(또는 output_path_N, repr) · download_path(repr)
    """
    monkeypatch.setattr("config.config.get_app_version", lambda: "0.0.0-test")
    monkeypatch.setattr(settings, "is_portable", lambda: False)
    recorder = StartInfoRecorder()

    recorder.log_download_info(_stub_item(), section_paths)

    assert list(recorder.start_info.items()) == [
        ("app_version", "0.0.0-test"),
        ("content_type", "m3u8"),
        ("title", "제목"),
        ("channel_name", "채널"),
        ("created_date", "2026-07-28"),
        ("duration", "90"),
        ("resolution", "1080"),
        ("total_size", "0"),
        *paths,
        ("download_path", "'downloads'"),
    ]


def test_recorder_sends_an_ignored_transition_to_the_app_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """엔진 대리에 붙은 어댑터가 허용되지 않는 전이를 받으면 그 경고가 앱 로그로 가야 한다.

    StartInfoRecorder를 로거로 쓴 DownloadTask(대기 상태) → resume()
    -> 로거 이름 "app.download.logger"의 WARNING 기록 1건, 글이 "상태 전이 무시: "로 시작
    """
    task = DownloadTask(_data(), _Item(), StartInfoRecorder())

    with caplog.at_level(logging.WARNING):
        task.resume()

    warnings = [record for record in caplog.records if record.name == "app.download.logger"]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].getMessage().startswith("상태 전이 무시: ")


class _LineLogger:
    """DownloadTask 로거 대역 — 정보 줄만 적는다."""

    def __init__(self) -> None:
        self.infos: list[str] = []

    def info(self, message: str) -> None:
        self.infos.append(message)

    def warning(self, message: str) -> None:
        pass

    def log_download_info(self, *args) -> None:
        pass


def test_task_attached_to_the_engine_leaves_transition_lines_to_the_engine() -> None:
    """엔진 대리 핸들을 붙인 어댑터는 일시정지 · 재개해도 전이 줄을 적지 않아야 한다.

    DownloadTask 시작 → run_command가 있는 핸들 attach → pause() · resume()
    -> 두 전이 모두 True, 로거 정보 줄 0개
    """
    logger = _LineLogger()
    task = DownloadTask(_data(), _Item(), logger)
    task.start()

    def run_command(name: str, move: Callable[[], bool], *, always: bool = False) -> bool:
        return move()

    task.attach(SimpleNamespace(run_command=run_command))

    assert task.pause() is True
    assert task.resume() is True
    assert logger.infos == []
