"""실제 엔진 프로세스를 멈추거나 강제로 끝낸 뒤 이어받는 테스트 (#190).

앱 쪽은 제품의 자식 전송으로 명령 줄을 보내고 통지 줄을 읽는다. 영상은 루프백 서버가 준다.
"""

import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from app.download.child_transport import ChildProcessTransport
from core.models.content_convert import spec_of
from core.models.download_data import DownloadData
from core.models.engine_wire import (
    EndedNotice,
    ResumePointNotice,
    ResumeRecord,
    StopCommand,
    SubmitCommand,
    SuspendCommand,
    decode,
    encode,
)
from tests.core.sources.test_single_file_downloader import COUNT, make_vod, playlist_of
from tests.support.scripted_server import (
    Reply,
    ScriptedServer,
    SeenRequest,
    isolate_loopback,
    scripted_server,
)

HELD = 3  # 이 번호부터 본문의 반만 보내고 멈춘다
LIMIT = 40.0  # 엔진 하나가 할 일을 끝내기까지의 한도(초) — 넘으면 끝내 읽기가 풀린다


class Engine:
    """엔진 프로세스 하나와 시도 하나."""

    def __init__(self, folder: Path, server: ScriptedServer, record: ResumeRecord | None) -> None:
        command = [sys.executable, "-m", "tests.support.resume_engine", server.url("/video.m3u8")]
        self.transport = ChildProcessTransport.launch(str(folder / "engine-data"), command=command)
        self.points: list[ResumeRecord] = []
        self._timer = threading.Timer(LIMIT, self.transport.kill)
        self._timer.start()
        data = DownloadData(
            base_url="",
            vod_url="https://example.invalid/video/1",
            output_path=str(folder / "out.mp4"),
            resolution=1080,
            content_type="m3u8",
        )
        self.transport.send(
            encode(
                SubmitCommand(
                    job="job", attempt=1, content=spec_of(data.content), resume=record, moov=None
                )
            )
        )

    def until(self, wanted: Callable[[object], bool]) -> object:
        """조건에 맞는 통지가 올 때까지 읽는다."""
        while (line := self.transport.receive()) is not None:
            notice = decode(line)
            if isinstance(notice, ResumePointNotice):
                self.points.append(notice.record)
            if wanted(notice):
                return notice
        raise AssertionError("엔진이 먼저 끝났다")

    def ended(self) -> str:
        """시도가 끝난 방식."""
        return self.until(lambda notice: isinstance(notice, EndedNotice)).how

    def received(self, count: int) -> None:
        """받은 세그먼트가 count개인 기록이 올 때까지 읽는다."""
        self.until(lambda _notice: bool(self.points) and len(self.points[-1].stored) == count)

    def crash(self) -> None:
        """엔진 프로세스를 정리할 틈 없이 끝낸다."""
        os.kill(self.transport.ready.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        self.transport.process.wait(LIMIT)

    def close(self) -> None:
        self._timer.cancel()
        self.transport.kill()


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Engine]]:
    """엔진을 띄우는 함수. 띄운 엔진은 끝에 모두 끝낸다."""
    isolate_loopback(monkeypatch)
    engines: list[Engine] = []

    def start(folder: Path, server: ScriptedServer, record: ResumeRecord | None = None) -> Engine:
        engines.append(Engine(folder, server, record))
        return engines[-1]

    yield start
    for engine in engines:
        engine.close()


def _script(held: bool) -> Callable[[SeenRequest], Reply]:
    """합성 다시보기를 준다. held면 HELD번부터 본문의 반에서 멈춘다."""
    vod = make_vod()

    def reply(request: SeenRequest) -> Reply:
        name = request.target.rsplit("/", 1)[1]
        if name == "video.m3u8":
            return Reply(body=playlist_of().encode())
        if name == "init.m4s":
            return Reply(body=vod.inits[0])
        index = _index(request)
        body = vod.segments[index][1]
        return Reply(body=body, stall_after=len(body) // 2 if held and index >= HELD else None)

    return reply


def _index(request: SeenRequest) -> int:
    return int(request.target.rsplit("seg_", 1)[1].removesuffix(".m4v"))


def _asked(server: ScriptedServer) -> list[int]:
    """요청이 온 세그먼트의 번호."""
    return sorted(_index(request) for request in server.seen(lambda r: "seg_" in r.target))


def _whole(folder: Path, launch: Callable[..., Engine]) -> bytes:
    """한 번에 받아 완성한 파일의 바이트."""
    folder.mkdir()
    with scripted_server(_script(held=False)) as server:
        assert launch(folder, server).ended() == "finished"
    return (folder / "out.mp4").read_bytes()


@pytest.mark.parametrize("how", ["killed", "suspended"])
def test_download_resumes_after_the_engine_process_ends(
    tmp_path: Path, launch: Callable[..., Engine], how: str
) -> None:
    """엔진이 받던 중에 끝나도 마지막 기록으로 이어받은 파일이 한 번에 받은 파일과 같아야 한다.

    세그먼트 8개 중 0 ~ 2번을 받은 기록이 온 뒤 엔진을 강제로 끝내거나 suspend -> 새 엔진에 그 기록을 제출
    -> 3 ~ 7번만 요청, 산출물의 바이트가 같음, 받던 파일 없음
    """
    expected = _whole(tmp_path / "whole", launch)
    folder = tmp_path / "resumed"
    folder.mkdir()
    with scripted_server(_script(held=True)) as server:
        first = launch(folder, server)
        first.received(HELD)
        if how == "killed":
            first.crash()
        else:
            first.transport.send(encode(SuspendCommand(job="job", attempt=1)))
            assert first.ended() == "suspended"
        record = first.points[-1]
    assert (folder / "out.cvdpart").exists()

    with scripted_server(_script(held=False)) as server:
        assert launch(folder, server, record).ended() == "finished"
        assert _asked(server) == list(range(HELD, COUNT))

    assert (folder / "out.mp4").read_bytes() == expected
    assert not (folder / "out.cvdpart").exists()


def test_stop_leaves_no_partial_file(tmp_path: Path, launch: Callable[..., Engine]) -> None:
    """정지로 끝난 시도는 ended(how="stopped")이고 받던 파일이 없어야 한다."""
    with scripted_server(_script(held=True)) as server:
        engine = launch(tmp_path, server)
        engine.received(HELD)
        engine.transport.send(encode(StopCommand(job="job", attempt=1)))

        assert engine.ended() == "stopped"
    assert [path.name for path in tmp_path.glob("out*")] == []
