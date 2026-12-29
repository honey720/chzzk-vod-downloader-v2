"""파일 하나에 받는 전체 받기 — 준비 · 자리 · 다시 받기 · 마무리 · 정리 (#190).

네트워크와 ffmpeg 없이 가짜 세션으로 run() 전체를 돌린다. 세그먼트는 조립기가 샘플마다 다른 바이트로
만들고(tests/support/placed_vod.py), 산출물의 표가 가리키는 바이트 · 시각을 조립기의 기록과 비교한다.
"""

import errno
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import requests

import core.engine.base as base_module
import core.engine.segment_slots as slots_module
import core.engine.segment_space as space_module
import core.sources.m3u8_downloader as m3u8_module
import core.sources.single_file_downloader as single_module
from core.engine.base import DiskSpaceError, NetworkLostError, PostprocessError
from core.engine.transport import LinkDownError
from core.media.mp4 import MP4_INVALID, Mp4Error
from core.models.download_data import DownloadData
from core.sources.m3u8_downloader import M3U8Downloader
from core.utils.ffmpeg import FFmpegError
from core.utils.paths import segment_file_path_for, temp_dir_for
from tests.core.sources.test_m3u8_downloader_run import RunLogger, TextResponse
from tests.support.placed_vod import Vod, boxes, read_samples, read_tracks, seconds_of

COUNT = 8  # 세그먼트 수
JOIN_SECONDS = 20  # 엔진이 끝나기를 기다리는 상한 — 교착하면 여기서 실패한다
Reply = Callable[["Request"], "Response"]


class Request:
    """세그먼트 요청 하나."""

    def __init__(self, session: "Session", index: int, attempt: int, url: str) -> None:
        self.session = session
        self.index = index
        self.attempt = attempt  # 이 세그먼트의 몇 번째 요청인가(1부터)
        self.url = url
        self.body = session.vod.segments[index][1]


class Response:
    """본문을 조각으로 내는 가짜 응답."""

    def __init__(
        self,
        body: bytes,
        *,
        length: int | None = -1,
        chunk: int = 512,
        before: Callable[[], None] | None = None,
        error: BaseException | None = None,
        status: int = 200,
    ) -> None:
        """length는 알릴 길이다. -1이면 본문의 길이, None이면 알리지 않는다."""
        self.headers = {}
        if length is not None:
            self.headers["Content-Length"] = str(len(body) if length == -1 else length)
        self._body, self._chunk, self._before = body, chunk, before
        self._error, self.status_code = error, status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)

    def iter_content(self, chunk_size: int = 0) -> Iterator[bytes]:
        if self._before is not None:
            self._before()
        for at in range(0, len(self._body), self._chunk):
            yield self._body[at : at + self._chunk]
        if self._error is not None:
            raise self._error


class Session:
    """재생 목록 · 초기화 세그먼트 · 세그먼트를 답하고 요청을 적는 가짜 세션."""

    def __init__(self, vod: Vod, reply: Reply, playlist: str) -> None:
        self.vod, self.reply, self.playlist = vod, reply, playlist
        self.requests: list[int] = []
        self._lock = threading.Lock()

    def get(self, url: str, **_kwargs: object) -> TextResponse | Response:
        if url.endswith(".m3u8"):
            return TextResponse(text=self.playlist)
        if url.endswith("init.m4s"):
            return TextResponse(content=self.vod.inits[0])
        index = int(url.rsplit("seg_", 1)[1].removesuffix(".m4v"))
        with self._lock:
            self.requests.append(index)
            attempt = self.requests.count(index)
        return self.reply(Request(self, index, attempt, url))


class Logger(RunLogger):
    """info 줄도 적는 로거."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def info(self, message: str) -> None:
        self.lines.append(message)

    @property
    def way(self) -> list[str]:
        """어느 방식으로 받았는지 적은 줄."""
        return [line for line in self.lines if line.startswith("Single file:")]


def plain(request: Request) -> Response:
    """본문을 그대로 준다."""
    return Response(request.body)


def make_vod(audio_only: bool = False) -> Vod:
    vod = Vod()
    vod.add_init()
    for second in range(COUNT):
        video, audio = seconds_of(second)
        vod.add_segment([(None if audio_only else video, audio)])
    return vod


def playlist_of(count: int = COUNT, *, head: str = "", before: dict[int, str] | None = None) -> str:
    """세그먼트 count개의 재생 목록. before는 그 번호의 세그먼트 앞에 넣을 줄이다."""
    lines = ["#EXTM3U", *([head] if head else []), '#EXT-X-MAP:URI="init.m4s"']
    for index in range(count):
        if before and index in before:
            lines.append(before[index])
        lines += ["#EXTINF:1.000,", f"seg_{index}.m4v"]
    return "\n".join([*lines, "#EXT-X-ENDLIST"])


class Run:
    """엔진 한 번의 실행."""

    def __init__(
        self,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        reply: Reply = plain,
        *,
        vod: Vod | None = None,
        playlist: str | None = None,
        threads: int = 4,
    ) -> None:
        self.vod = vod or make_vod()
        self.output = folder / "out.mp4"
        self.part = Path(segment_file_path_for(str(self.output)))
        self.temp = Path(temp_dir_for(str(self.output)))
        self.data = DownloadData(
            base_url="https://example.invalid/hls/video.m3u8",
            vod_url="https://example.invalid/video/1",
            output_path=str(self.output),
            resolution=1080,
            content_type="m3u8",
        )
        self.data.adjust_threads = threads
        self.logger = Logger()
        self.session = Session(self.vod, reply, playlist or playlist_of())
        monkeypatch.setattr(m3u8_module, "get_thread_session", lambda: self.session)
        self.finished = 0
        self.failures: list[BaseException] = []
        self.merges: list[int] = []  # 마무리의 진행 통지마다 merged_segments
        self.engine = M3U8Downloader(
            self.data,
            self.logger,
            on_finished=self._on_finished,
            on_failed=self.failures.append,
            on_progress=lambda _event: self.merges.append(self.data.merged_segments),
        )
        self.engine._slow_speed_threshold_kb_s = 0  # 러너 속도와 무관하게 — 저속 재큐를 끈다

    def _on_finished(self) -> None:
        self.finished += 1
        self.data.model.finish()

    def start(self) -> threading.Thread:
        self.data.model.start()
        thread = threading.Thread(target=self.engine.run, daemon=True)
        thread.start()
        return thread

    def join(self, thread: threading.Thread) -> "Run":
        thread.join(timeout=JOIN_SECONDS)
        stuck = thread.is_alive()
        if stuck:
            self.data.model.stop()  # 남은 스레드가 다른 테스트에 걸리지 않게 푼다
            thread.join(timeout=JOIN_SECONDS)
        assert not stuck, "엔진이 끝나지 않았다"
        return self

    def run(self) -> "Run":
        return self.join(self.start())

    def left(self) -> list[str]:
        """산출물 폴더에 남은 이름."""
        return sorted(os.listdir(self.output.parent))


def assert_complete(run: Run) -> None:
    """산출물이 조각나지 않은 mp4이고 샘플이 조립기의 기록과 모두 같다."""
    assert run.failures == []
    assert run.finished == 1
    assert run.left() == ["out.mp4"]
    data = run.output.read_bytes()
    kinds = [kind for kind, _, _ in _top(data)]
    assert kinds[:2] == [b"ftyp", b"moov"]
    assert kinds[-1] == b"mdat"
    ((start, end),) = [(body - 8, stop) for kind, body, stop in _top(data) if kind == b"moov"]
    _, tracks = read_tracks(data[start:end])
    for kind, wanted in run.vod.wanted.items():
        read = read_samples(data, tracks[kind], wanted[0].dts)
        assert [(s.dts, s.pts, s.data) for s in read] == [(s.dts, s.pts, s.data) for s in wanted]


def _top(data: bytes) -> list[tuple[bytes, int, int]]:
    """최상위 상자 — mdat는 크기를 8바이트 칸에 적으므로 끝까지로 본다."""
    found, at = [], 0
    while at < len(data):
        if data[at + 4 : at + 8] == b"mdat":
            return [*found, (b"mdat", at + 16, len(data))]
        size = int.from_bytes(data[at : at + 4], "big")
        assert 8 <= size <= len(data) - at
        found += list(boxes(data, at, at + size))
        at += size
    return found


def passthrough(chunks: Iterator[bytes], dst_path: str, **_wait: object) -> None:
    """받은 스트림을 그대로 쓰는 remux_stream 대역."""
    with open(dst_path, "wb") as f:
        for chunk in chunks:
            f.write(chunk)


def quick_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """다시 받기 전 대기를 짧게 한다."""
    monkeypatch.setattr(base_module, "retry_delay", lambda attempt: 0.01 * attempt)


# ================================================================ 방식 고르기


def test_whole_download_becomes_a_plain_mp4(tmp_path: Path, monkeypatch) -> None:
    """쓸 수 있는 재생 목록이면 샘플이 모두 맞는 mp4 하나만 남아야 한다."""
    run = Run(tmp_path, monkeypatch).run()

    assert_complete(run)
    assert run.logger.way == [f"Single file: used - {COUNT} segments"]
    assert run.logger.postprocess_starts == ["single_file"]
    assert run.data.output_size == run.output.stat().st_size


@pytest.mark.parametrize(
    ("playlist", "reason"),
    [
        (playlist_of(before={3: "#EXT-X-DISCONTINUITY"}), "discontinuity in the playlist"),
        (playlist_of(before={0: "#EXT-X-DISCONTINUITY"}), "discontinuity in the playlist"),
        (
            playlist_of(before={3: '#EXT-X-MAP:URI="init.m4s"'}),
            "not exactly one init segment",
        ),
        (playlist_of(head="#EXT-X-MEDIA-SEQUENCE:x"), "playlist not parsed"),
    ],
    ids=["discontinuity", "discontinuity-first", "two-maps", "unparsed"],
)
def test_playlist_that_cannot_use_a_single_file_is_received_the_old_way(
    tmp_path: Path, monkeypatch, playlist: str, reason: str
) -> None:
    """재생 목록에 쓸 수 없는 까닭이 있으면 세그먼트마다의 파일로 받아 ffmpeg에 넘겨야 한다."""
    monkeypatch.setattr(base_module, "remux_stream", passthrough)
    run = Run(tmp_path, monkeypatch, playlist=playlist).run()

    assert run.logger.way == [f"Single file: not used - {reason}"]
    joined = run.vod.inits[0] + b"".join(data for _, data in run.vod.segments)
    assert run.output.read_bytes() == joined
    assert run.left() == ["out.mp4"]


def test_init_segment_that_does_not_parse_is_received_the_old_way(tmp_path, monkeypatch) -> None:
    """초기화 세그먼트를 해석하지 못하면 세그먼트마다의 파일로 받아야 한다."""
    monkeypatch.setattr(base_module, "remux_stream", passthrough)
    vod = make_vod()
    vod.inits[0] = b"\0\0\0\x08ftyp" + b"\0\0\0\x10moov" + bytes(8)
    run = Run(tmp_path, monkeypatch, vod=vod).run()

    assert run.logger.way == ["Single file: not used - init segment not parsed"]
    assert run.finished == 1


def test_output_name_appears_only_when_complete(tmp_path: Path, monkeypatch) -> None:
    """받는 동안에는 전용 확장자의 파일 하나만 있고 산출물의 이름은 없어야 한다."""
    seen: list[list[str]] = []
    run = Run(tmp_path, monkeypatch)
    run.session.reply = lambda request: Response(
        request.body, before=lambda: seen.append(run.left())
    )
    run.run()

    assert_complete(run)
    assert len(seen) == COUNT
    assert {tuple(names) for names in seen} == {("out.cvdpart",)}


# ================================================================ 자리 · 다시 받기


def test_segments_are_placed_in_order_when_the_first_answers_last(tmp_path, monkeypatch) -> None:
    """0번의 응답이 다른 번호보다 늦어도 산출물의 샘플이 번호순으로 놓여야 한다."""
    others = threading.Semaphore(0)

    def reply(request: Request) -> Response:
        if request.index == 0:
            for _ in range(3):  # 작업자 넷 가운데 나머지 셋의 요청이 온 뒤 답한다
                assert others.acquire(timeout=JOIN_SECONDS)
        else:
            others.release()
        return Response(request.body)

    assert_complete(Run(tmp_path, monkeypatch, reply).run())


def test_failed_front_segment_is_fetched_again_by_the_same_worker(
    tmp_path: Path, monkeypatch
) -> None:
    """앞 번호가 응답 전에 세 번 실패해도 뒤 번호만으로 작업자가 다 차지 않고 끝나야 한다.

    작업자 4 · 0번이 503 세 번
    """
    quick_retries(monkeypatch)

    def reply(request: Request) -> Response:
        failed = request.index == 0 and request.attempt <= 3
        return Response(b"" if failed else request.body, status=503 if failed else 200)

    run = Run(tmp_path, monkeypatch, reply)
    run.run()

    assert_complete(run)
    assert run.session.requests.count(0) == 4
    assert sorted(run.session.requests) == sorted([0, 0, 0, *range(COUNT)])
    assert run.data.failed_threads == 3


def test_time_spent_on_a_front_retry_is_not_judged(tmp_path: Path, monkeypatch) -> None:
    """앞 번호가 다시 받기를 기다린 표본은 스레드 수의 판단에 들어가지 않아야 한다."""
    run = Run(tmp_path, monkeypatch)
    engine = run.engine
    engine.s.max_threads = 40
    engine.s.speed_mb, engine._sample_seconds = 10.0, 1.0
    engine._adjust_threads()
    judged: list[float] = []
    monkeypatch.setattr(engine._threads, "step", lambda _now, speed: judged.append(speed))

    engine._front_waits.add(0)
    engine._front_held = True
    engine.s.speed_mb = 0.0
    engine._adjust_threads()  # 기다리는 중
    engine._front_waits.discard(0)
    engine._adjust_threads()  # 표본의 앞부분에서 기다렸다
    assert judged == []

    engine.s.speed_mb = 12.0
    engine._adjust_threads()
    assert judged == [12.0]


def test_retry_waits_as_long_as_the_queue_would(tmp_path: Path, monkeypatch) -> None:
    """이 작업자가 다시 받을 때도 공통 엔진이 정한 대기가 지난 뒤 요청해야 한다."""
    times: list[float] = []
    monkeypatch.setattr(base_module, "retry_delay", lambda attempt: 0.3)

    def reply(request: Request) -> Response:
        if request.index == 0:
            times.append(time.monotonic())
        failed = request.index == 0 and request.attempt == 1
        return Response(b"" if failed else request.body, status=503 if failed else 200)

    assert_complete(Run(tmp_path, monkeypatch, reply).run())
    assert times[1] - times[0] >= 0.3


def test_front_segment_that_keeps_failing_ends_every_worker(tmp_path: Path, monkeypatch) -> None:
    """앞 번호가 계속 404면 세 번 요청한 뒤 그 오류로 끝나고 기다리던 작업자도 끝나야 한다."""
    quick_retries(monkeypatch)

    def reply(request: Request) -> Response:
        return Response(request.body, status=404 if request.index == 0 else 200)

    run = Run(tmp_path, monkeypatch, reply)
    run.run()

    assert [type(e) for e in run.failures] == [requests.HTTPError]
    assert run.session.requests.count(0) == 3
    assert run.finished == 0
    assert run.left() == []


@pytest.mark.parametrize("error", [requests.ConnectionError, LinkDownError])
def test_waiting_workers_do_not_hide_a_lost_connection(tmp_path, monkeypatch, error) -> None:
    """앞 번호만 연결 오류로 실패하고 나머지가 기다리기만 하면 회선 끊김으로 끝나야 한다."""
    quick_retries(monkeypatch)
    monkeypatch.setattr(base_module, "_ALL_FAILED_QUIET_SECONDS", 0.4)
    monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", 0.4)
    monkeypatch.setattr(base_module, "_TRANSIENT_ERROR_REQUEUE_LIMIT", 10_000)

    def reply(request: Request) -> Response:
        if request.index == 0:
            raise error("down")
        return Response(request.body)

    run = Run(tmp_path, monkeypatch, reply)
    run.run()

    assert [type(e) for e in run.failures] == [NetworkLostError]
    assert run.left() == []


def test_truncated_segment_is_found_by_its_structure(tmp_path: Path, monkeypatch) -> None:
    """길이가 맞게 온 잘린 본문이면 구조로 찾아 다시 받아야 한다 (#321)."""
    quick_retries(monkeypatch)

    def reply(request: Request) -> Response:
        cut = request.index == 2 and request.attempt == 1
        # 같은 길이로 다시 오게 상자 하나의 크기만 틀리게 한다
        body = b"\0\0\xff\xff" + request.body[4:] if cut else request.body
        return Response(body)

    run = Run(tmp_path, monkeypatch, reply).run()

    assert_complete(run)
    assert run.session.requests.count(2) == 2
    assert any("Segment 3: corrupt response" in line for line in run.logger.warnings)


@pytest.mark.parametrize("sent", [-40, 40])
def test_body_that_differs_from_its_declared_length_is_fetched_again(
    tmp_path: Path, monkeypatch, sent: int
) -> None:
    """본문이 알린 길이보다 짧거나 길면 받은 것으로 적지 않고 다시 받아야 한다."""
    quick_retries(monkeypatch)

    def reply(request: Request) -> Response:
        if request.index != 1 or request.attempt > 1:
            return Response(request.body)
        body = request.body[:sent] if sent < 0 else request.body + bytes(sent)
        return Response(body, length=len(request.body))

    run = Run(tmp_path, monkeypatch, reply).run()

    assert_complete(run)
    assert run.session.requests.count(1) == 2


def test_responses_without_a_length_are_placed_after_the_body(tmp_path, monkeypatch) -> None:
    """응답이 길이를 알리지 않아도 산출물이 완전하고 임시 폴더가 남지 않아야 한다."""
    run = Run(tmp_path, monkeypatch, lambda request: Response(request.body, length=None)).run()

    assert_complete(run)


def test_segment_kept_apart_stays_in_the_output_folder(tmp_path, monkeypatch) -> None:
    """임시 폴더가 다른 곳이어도 자리에 못 쓴 세그먼트는 여유 공간을 확인한 산출물 폴더에 두어야 한다."""
    save, scratch = tmp_path / "save", tmp_path / "scratch"
    save.mkdir()
    monkeypatch.setattr(m3u8_module, "choose_temp_dir", lambda _path: str(scratch / "temp"))
    run = Run(save, monkeypatch, lambda request: Response(request.body, length=None))
    seen: list[str] = []
    check = single_module.SlotTarget.finish

    def finish(self: object, size: int) -> bool:
        seen.append(os.path.dirname(self._board.spill_path(self._index)))
        return check(self, size)

    monkeypatch.setattr(single_module.SlotTarget, "finish", finish)
    run.run()

    assert_complete(run)
    assert set(seen) == {str(run.temp)}
    assert not (scratch / "temp").exists()


def test_bodies_are_not_read_while_waiting_for_the_front(tmp_path: Path, monkeypatch) -> None:
    """앞 번호의 자리가 없는 동안에는 본문을 첫 조각까지만 읽어야 한다.

    0번은 나머지 작업자 셋이 기다리기 시작한 뒤 답한다
    """
    run = Run(tmp_path, monkeypatch)
    read: list[int] = []

    class Counted(Response):
        def iter_content(self, chunk_size: int = 0) -> Iterator[bytes]:
            for chunk in super().iter_content(chunk_size):
                read.append(len(chunk))
                yield chunk

    def reply(request: Request) -> Response:
        if request.index:
            return Counted(request.body)
        deadline = time.monotonic() + JOIN_SECONDS
        while len(run.engine._board.waiting) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(run.engine._board.waiting) == 3
        assert read == [512] * 3
        return Response(request.body)

    run.session.reply = reply
    assert_complete(run.run())


# ================================================================ 옮겨 담기


def longer(request: Request) -> Response:
    """3번이 처음에는 앞부분만 온다 — 다시 받으면 정한 자리보다 길다."""
    if request.index == 3 and request.attempt == 1:
        return Response(request.body[:200])
    return Response(request.body)


def erased(vod: Vod) -> bytes:
    """옮겨 담을 때 넘어가야 하는 세그먼트들 — emsg의 본문이 0일 수 있어 mdat까지의 길이로 센다."""
    return b"".join(data for _, data in vod.segments)


def test_longer_retry_is_remuxed_from_what_was_received(tmp_path: Path, monkeypatch) -> None:
    """다시 받은 세그먼트가 자리보다 길면 다시 받지 않고 번호순으로 ffmpeg에 넘겨야 한다."""
    quick_retries(monkeypatch)
    monkeypatch.setattr(base_module, "remux_stream", passthrough)
    run = Run(tmp_path, monkeypatch, longer).run()

    assert run.failures == []
    assert run.finished == 1
    assert sorted(run.session.requests) == sorted([3, *range(COUNT)])
    made = run.output.read_bytes()
    assert len(made) == len(run.vod.inits[0]) + len(erased(run.vod))
    at = len(run.vod.inits[0])
    for _, data in run.vod.segments:
        body = made[at : at + len(data)]
        event = data.rindex(b"emsg") + 4  # emsg의 본문은 방송 시각이라 지워질 수 있다
        assert body[:event] == data[:event]
        at += len(data)
    assert run.left() == ["out.mp4"]
    assert run.logger.way[1:] == [
        "Single file: remuxing with ffmpeg - a segment is longer than its slot"
    ]


@pytest.mark.parametrize("stopped", [False, True])
def test_output_name_is_hidden_until_the_remux_ends(tmp_path, monkeypatch, stopped: bool) -> None:
    """옮겨 담는 동안 산출물의 이름이 없어야 하고, 그때 정지하면 파일이 남지 않아야 한다."""
    quick_retries(monkeypatch)
    run = Run(tmp_path, monkeypatch, longer)
    seen: list[list[str]] = []

    def remux(chunks: Iterator[bytes], dst_path: str, **wait: object) -> None:
        passthrough(chunks, dst_path, **wait)
        seen.append(run.left())
        if stopped:
            run.data.model.stop()

    monkeypatch.setattr(base_module, "remux_stream", remux)
    run.run()

    assert seen == [sorted([run.temp.name, run.part.name])]
    assert run.failures == []
    assert run.left() == ([] if stopped else ["out.mp4"])


def test_cleanup_leaves_a_new_file_at_the_same_path(tmp_path: Path, monkeypatch) -> None:
    """완료를 알린 뒤의 정리는 같은 경로에 새로 생긴 받는 중 파일을 지우지 않아야 한다."""
    run = Run(tmp_path, monkeypatch)
    finished = run.engine._on_finished

    def finish() -> None:
        run.part.write_bytes(b"next")
        finished()

    run.engine._on_finished = finish
    run.run()

    assert run.finished == 1
    assert run.part.read_bytes() == b"next"


def test_moov_that_cannot_be_built_is_remuxed(tmp_path: Path, monkeypatch) -> None:
    """moov를 만들지 못하면 실패하지 않고 받아 둔 세그먼트를 ffmpeg에 넘겨야 한다."""
    monkeypatch.setattr(base_module, "remux_stream", passthrough)

    def broken(_inits: object, segments: Iterator[object]) -> bytes:
        list(segments)
        raise Mp4Error(MP4_INVALID, "x")

    monkeypatch.setattr(single_module, "build_moov", broken)
    run = Run(tmp_path, monkeypatch).run()

    assert run.failures == []
    assert run.finished == 1
    assert run.session.requests.count(0) == 1
    assert run.output.stat().st_size == len(run.vod.inits[0]) + len(erased(run.vod))
    assert run.data.merged_segments == COUNT + 1
    assert run.left() == ["out.mp4"]


def test_remux_needs_room_for_a_second_copy(tmp_path: Path, monkeypatch) -> None:
    """옮겨 담을 여유 공간이 없으면 ffmpeg를 부르지 않고 공간 부족으로 끝나야 한다."""
    quick_retries(monkeypatch)
    called = []
    monkeypatch.setattr(base_module, "remux_stream", lambda *a, **k: called.append(a))
    monkeypatch.setattr(space_module, "free_bytes", lambda _folder: 1_000)
    run = Run(tmp_path, monkeypatch, longer).run()

    assert [type(e) for e in run.failures] == [DiskSpaceError]
    assert called == []
    assert run.left() == []


def test_failed_remux_leaves_nothing(tmp_path: Path, monkeypatch) -> None:
    """옮겨 담기가 실패하면 후처리 실패로 끝나고 받던 파일이 남지 않아야 한다."""
    quick_retries(monkeypatch)

    def fails(chunks: Iterator[bytes], _dst: str, **_wait: object) -> None:
        next(iter(chunks))
        raise FFmpegError("x")

    monkeypatch.setattr(base_module, "remux_stream", fails)
    run = Run(tmp_path, monkeypatch, longer).run()

    assert [type(e) for e in run.failures] == [PostprocessError]
    assert run.left() == []


# ================================================================ 정지 · 일시정지 · 쓰기 실패


def test_stop_ends_the_waiting_workers_and_removes_the_file(tmp_path: Path, monkeypatch) -> None:
    """앞 번호를 기다리는 동안 정지하면 모든 작업자가 끝나고 파일이 남지 않아야 한다."""
    run = Run(tmp_path, monkeypatch)

    def reply(request: Request) -> Response:
        if request.index == 0:
            deadline = time.monotonic() + JOIN_SECONDS
            while len(run.engine._board.waiting) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert run.part.exists()
            run.data.model.stop()
        return Response(request.body)

    run.session.reply = reply
    run.run()

    assert run.failures == []
    assert run.finished == 0
    assert run.left() == []


def test_pause_and_resume_while_waiting_completes(tmp_path: Path, monkeypatch) -> None:
    """앞 번호를 기다리는 동안 일시정지했다가 재개하면 끝까지 받아야 한다."""
    asked, release = threading.Event(), threading.Event()

    def reply(request: Request) -> Response:
        if request.index == 0:
            asked.set()
            assert release.wait(JOIN_SECONDS)
        return Response(request.body)

    run = Run(tmp_path, monkeypatch, reply)
    thread = run.start()
    try:
        assert asked.wait(JOIN_SECONDS)
        run.data.model.pause()
        release.set()
        time.sleep(0.3)  # 일시정지한 동안 진행하지 않는지 볼 시간
        assert run.finished == 0
        assert run.part.exists()
        run.data.model.resume()
    except AssertionError:
        run.data.model.stop()  # 엔진이 테스트보다 오래 남지 않게 끝낸다
        raise
    finally:
        release.set()
        run.join(thread)

    assert_complete(run)


def test_stop_during_the_finish_removes_the_file(tmp_path: Path, monkeypatch) -> None:
    """마무리하는 동안 정지하면 받던 파일만 지우고 산출물 자리의 파일은 그대로여야 한다."""
    run = Run(tmp_path, monkeypatch)
    run.output.write_bytes(b"mine")
    read = single_module.read_sample_runs

    def stops(*args: object) -> object:
        run.data.model.stop()
        return read(*args)

    monkeypatch.setattr(single_module, "read_sample_runs", stops)
    run.run()

    assert run.failures == []
    assert run.finished == 0
    assert run.left() == ["out.mp4"]
    assert run.output.read_bytes() == b"mine"


@pytest.mark.parametrize(
    ("code", "key"),
    [
        (errno.ENOSPC, base_module.DISK_SPACE_SHORT_WHOLE),
        (errno.EFBIG, base_module.FILE_TOO_LARGE_FOR_FAT),
    ],
    ids=["disk-full", "file-too-large"],
)
def test_failed_write_fails_once_and_removes_the_file(
    tmp_path: Path, monkeypatch, code: int, key: str
) -> None:
    """쓰다가 공간이 없거나 파일 크기의 한계에 닿으면 그 안내로 한 번 실패하고 파일이 남지 않아야 한다."""
    monkeypatch.setattr(
        base_module, "filesystem_name", lambda _folder: "msdos" if code == errno.EFBIG else "ext4"
    )
    write = slots_module.SlotWriter.write

    def full(self: object, chunk: bytes) -> None:
        if self._index == 2:
            raise OSError(code, "full")
        write(self, chunk)

    monkeypatch.setattr(slots_module.SlotWriter, "write", full)
    run = Run(tmp_path, monkeypatch).run()

    assert [e.errno for e in run.failures] == [code]
    assert run.failures[0].space_key == key
    assert run.left() == []


def test_file_already_at_the_output_path_survives_a_stop(tmp_path: Path, monkeypatch) -> None:
    """이름을 바꾸기 전에 정지하면 산출물 자리에 있던 파일이 그대로여야 한다 (#412)."""
    run = Run(tmp_path, monkeypatch)
    run.output.write_bytes(b"mine")

    def reply(request: Request) -> Response:
        run.data.model.stop()
        return Response(request.body)

    run.session.reply = reply
    run.run()

    assert run.output.read_bytes() == b"mine"
    assert run.left() == ["out.mp4"]


def test_locked_file_is_renamed_when_it_is_released(tmp_path: Path, monkeypatch) -> None:
    """이름 바꾸기가 잠깐 거부되면 다시 해 보고 완성해야 한다."""
    replace, calls = os.replace, []

    def locked(src: str, dst: str) -> None:
        calls.append(dst)
        if len(calls) < 3:
            raise PermissionError(errno.EACCES, "locked")
        replace(src, dst)

    monkeypatch.setattr(single_module.os, "replace", locked)
    run = Run(tmp_path, monkeypatch).run()

    assert len(calls) == 3
    assert_complete(run)


def test_finish_reports_progress_up_to_the_last_step(tmp_path: Path, monkeypatch) -> None:
    """마무리는 세그먼트마다 진행을 올리고 초기화 세그먼트를 더한 수에서 끝나야 한다."""
    run = Run(tmp_path, monkeypatch).run()

    steps = [count for count in run.merges if count]
    assert steps == list(range(1, COUNT + 2))


def test_same_engine_runs_again(tmp_path: Path, monkeypatch) -> None:
    """실패한 엔진을 다시 돌리면 앞 실행의 자리가 남지 않고 완성돼야 한다."""
    quick_retries(monkeypatch)
    run = Run(tmp_path, monkeypatch)
    run.session.reply = lambda request: Response(request.body, status=404)
    run.run()
    assert len(run.failures) == 1
    run.failures.clear()
    run.data.completed_threads = 0
    run.session.reply = plain
    run.run()

    assert_complete(run)
