"""파일 하나에 받는 전체 받기의 suspend · 이어받기 기록 · 이어받기 (#190).

네트워크와 ffmpeg 없이 가짜 세션으로 run() 전체를 돌린다. 이어받아 완성한 파일은 한 번에 받은 파일과
바이트로 비교한다.
"""

import dataclasses
import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import core.engine.base as base_module
import core.engine.segment_slots as slots_module
import core.engine.segment_space as space_module
import core.sources.single_file_downloader as single_module
from core.engine.base import DiskSpaceError
from core.models.content import StreamKey
from core.models.download_state import DownloadState
from core.models.engine_wire import ResumeRecord
from core.sources.m3u8_downloader import M3U8Downloader
from tests.core.sources.test_single_file_downloader import (
    COUNT,
    JOIN_SECONDS,
    Request,
    Response,
    Run,
    assert_complete,
    erased,
    longer,
    make_vod,
    passthrough,
    playlist_of,
    plain,
    quick_retries,
)
from tests.support.placed_vod import Vod

HELD = 3  # 이 번호부터 응답을 붙잡는다 — 그 앞은 다 받는다


class Resumable(Run):
    """이어받기 기록을 적는 실행. record를 주면 그 기록으로 이어받는다."""

    def __init__(
        self, folder: Path, monkeypatch, reply=plain, *, record: ResumeRecord | None = None, **kw
    ) -> None:
        super().__init__(folder, monkeypatch, reply, **kw)
        self.points: list[ResumeRecord] = []
        self.got_point = threading.Event()
        self.engine.set_on_resume_point(self._on_point)
        if record is not None:
            self.data.content.whole_resume = record
            self.engine = self._rebuilt()

    def _rebuilt(self) -> M3U8Downloader:
        engine = type(self.engine)(
            self.data,
            self.logger,
            on_finished=self._on_finished,
            on_failed=self.failures.append,
        )
        engine._slow_speed_threshold_kb_s = 0
        engine.set_on_resume_point(self._on_point)
        return engine

    def _on_point(self, record: ResumeRecord) -> None:
        self.points.append(record)
        self.got_point.set()

    @property
    def resume_lines(self) -> list[str]:
        """이어받기에 대해 적은 줄 — 걸린 시간은 뺀다."""
        lines = [line for line in self.logger.lines if line.startswith("Resume:")]
        return [line.split(", reopened")[0] for line in lines]


class WatchedLock:
    """다른 스레드가 쥐고 있어 기다리기 시작한 스레드가 생기면 waited로 알리는 잠금."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.waited = threading.Event()

    def __enter__(self) -> None:
        if not self._lock.acquire(blocking=False):
            self.waited.set()
            self._lock.acquire()

    def __exit__(self, *_error: object) -> None:
        self._lock.release()


def suspended(
    folder: Path, monkeypatch, vod: Vod | None = None, playlist: str | None = None
) -> Resumable:
    """HELD개를 받은 뒤 suspend로 멈춘 실행."""
    release, held = threading.Event(), threading.Semaphore(0)
    received = threading.Event()

    def reply(request: Request) -> Response:
        if request.index < HELD:
            return Response(request.body)

        def hold() -> None:
            held.release()
            assert release.wait(JOIN_SECONDS)

        return Response(request.body, before=hold)

    run = Resumable(folder, monkeypatch, reply, vod=vod, playlist=playlist)
    note = run.engine._note_received

    def noted(index: int, size: int) -> None:
        note(index, size)
        if len(run.engine._board.file.received()) == HELD:
            received.set()

    monkeypatch.setattr(run.engine, "_note_received", noted)
    thread = run.start()
    assert received.wait(JOIN_SECONDS)
    assert held.acquire(timeout=JOIN_SECONDS)
    assert run.engine.suspend()
    release.set()
    run.join(thread)
    assert run.failures == [] and run.finished == 0
    return run


def whole(folder: Path, monkeypatch) -> bytes:
    """한 번에 받아 완성한 파일의 바이트."""
    folder.mkdir()
    run = Run(folder, monkeypatch).run()
    assert_complete(run)
    return run.output.read_bytes()


# ================================================================ 멈추고 남기기


def test_suspend_keeps_only_the_partial_file_and_reports_it(tmp_path: Path, monkeypatch) -> None:
    """suspend로 멈추면 받던 파일만 남고 마지막 기록에 받은 번호가 있어야 한다.

    세그먼트 8개 중 0 ~ 2번을 받은 뒤 suspend -> out.cvdpart, stored == (0, 1, 2)
    """
    run = suspended(tmp_path, monkeypatch)

    assert run.left() == ["out.cvdpart"]
    last = run.points[-1]
    assert (last.kind, last.stored) == ("whole_segments", (0, 1, 2))
    assert last.playlist_fingerprint.segments == COUNT
    assert run.points[0].stored == ()  # 받기를 시작할 때


def test_record_has_no_playlist_address(tmp_path: Path, monkeypatch) -> None:
    """기록의 JSON에 재생 목록 · 세그먼트의 주소가 없어야 한다."""
    text = json.dumps(suspended(tmp_path, monkeypatch).points[-1].to_wire())

    assert "https://example.invalid/video/1" in text  # 영상 쪽의 주소 — 표식
    assert ".m3u8" not in text
    assert "/hls/" not in text


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
def test_stop_removes_the_partial_file(tmp_path: Path, monkeypatch, paused: bool) -> None:
    """suspend가 아닌 정지면 받던 파일이 남지 않아야 한다."""
    release, held = threading.Event(), threading.Event()

    def hold() -> None:
        held.set()
        assert release.wait(JOIN_SECONDS)

    run = Resumable(tmp_path, monkeypatch, lambda r: Response(r.body, before=hold))
    thread = run.start()
    assert held.wait(JOIN_SECONDS)
    if paused:
        run.data.model.pause()
    run.data.model.stop()
    release.set()
    run.join(thread)

    assert run.left() == []


def test_suspend_while_paused_keeps_the_file(tmp_path: Path, monkeypatch) -> None:
    """일시정지한 채 suspend해도 받던 파일이 남고 이어받아 완성돼야 한다."""
    release, held = threading.Event(), threading.Event()

    def hold() -> None:
        held.set()
        assert release.wait(JOIN_SECONDS)

    run = Resumable(tmp_path, monkeypatch, lambda r: Response(r.body, before=hold))
    thread = run.start()
    assert held.wait(JOIN_SECONDS)
    run.data.model.pause()
    release.set()
    assert run.engine.suspend()
    run.join(thread)

    assert run.left() == ["out.cvdpart"]
    assert_complete(Resumable(tmp_path, monkeypatch, record=run.points[-1]).run())


def test_suspend_is_refused_when_nothing_can_be_kept(tmp_path: Path, monkeypatch) -> None:
    """세그먼트마다의 파일로 받는 중이면 suspend를 거절하고 받기가 이어져야 한다."""
    monkeypatch.setattr(base_module, "remux_stream", passthrough)
    answers: list[bool] = []
    playlist = playlist_of(before={3: "#EXT-X-DISCONTINUITY"})
    run = Resumable(tmp_path, monkeypatch, playlist=playlist)
    run.session.reply = lambda request: Response(
        request.body, before=lambda: answers.append(run.engine.suspend())
    )
    run.run()

    assert answers == [False] * COUNT
    assert run.finished == 1
    assert run.points == []


def test_failure_after_suspend_removes_the_file(tmp_path: Path, monkeypatch) -> None:
    """suspend를 받아들인 뒤 쓰기가 실패하면 실패로 끝나고 받던 파일이 남지 않아야 한다."""
    run = Resumable(tmp_path, monkeypatch, threads=1)
    write = slots_module.SlotWriter.finish

    def failing(writer) -> None:
        if writer._index == 1:
            assert run.engine.suspend()
            raise OSError("쓰기 실패")
        write(writer)

    monkeypatch.setattr(slots_module.SlotWriter, "finish", failing)
    run.run()

    assert len(run.failures) == 1
    assert run.left() == []


def _suspend_in_finish(run: Resumable, monkeypatch, name: str) -> list[bool]:
    """마무리의 name을 부르는 순간 suspend한다. 답을 적은 목록을 돌려준다."""
    answers: list[bool] = []
    called = getattr(run.engine, name)

    def wrapped(*args: object) -> object:
        answers.append(run.engine.suspend())
        return called(*args)

    monkeypatch.setattr(run.engine, name, wrapped)
    return answers


def test_suspend_while_finishing_is_finished_by_the_next_run(tmp_path: Path, monkeypatch) -> None:
    """완성하는 중에 suspend하면 멈추고, 다음 실행이 세그먼트를 받지 않고 완성해야 한다."""
    expected = whole(tmp_path / "whole", monkeypatch)
    folder = tmp_path / "resumed"
    folder.mkdir()
    first = Resumable(folder, monkeypatch)
    answers = _suspend_in_finish(first, monkeypatch, "_begin_publish")
    first.run()

    assert answers == [True]
    assert first.left() == ["out.cvdpart"]
    assert first.points[-1].stored == tuple(range(COUNT))
    second = Resumable(folder, monkeypatch, record=first.points[-1]).run()
    assert_complete(second)
    assert second.session.requests == []
    assert second.output.read_bytes() == expected


def test_suspend_is_refused_once_the_file_gets_its_name(tmp_path: Path, monkeypatch) -> None:
    """산출물의 이름으로 바꾸기 시작했으면 suspend를 거절하고 완성해야 한다."""
    run = Resumable(tmp_path, monkeypatch)
    answers = _suspend_in_finish(run, monkeypatch, "_publish")
    run.run()

    assert answers == [False]
    assert_complete(run)


def test_finishing_waits_until_suspend_has_stopped_the_run(tmp_path: Path, monkeypatch) -> None:
    """suspend가 상태를 바꾸는 사이에 완성이 끝까지 와도 실패하지 않고 받던 파일을 남겨야 한다.

    suspend는 완성 쪽이 잠금을 기다리기 시작하거나 실행이 끝난 뒤에 상태를 바꾼다
    """
    run = Resumable(tmp_path, monkeypatch)
    lock = run.engine._suspend_lock = WatchedLock()
    stop, begin = run.data.model.stop, run.engine._begin_publish
    entered = threading.Event()
    suspending = threading.Thread(target=run.engine.suspend, daemon=True)

    def late_stop() -> bool:
        entered.set()
        assert lock.waited.wait(JOIN_SECONDS)
        return stop()

    def begin_publish() -> None:
        monkeypatch.setattr(run.data.model, "stop", late_stop)
        suspending.start()
        assert entered.wait(JOIN_SECONDS)
        begin()

    monkeypatch.setattr(run.engine, "_begin_publish", begin_publish)
    run.run()
    in_time = lock.waited.is_set()
    lock.waited.set()  # 완성 쪽이 기다리지 않고 끝났으면 suspend를 여기서 푼다
    suspending.join(JOIN_SECONDS)

    assert in_time, "완성이 suspend를 기다리지 않았다"
    assert run.failures == []
    assert run.left() == ["out.cvdpart"]


def test_stop_that_beats_a_suspend_removes_the_file(tmp_path: Path, monkeypatch) -> None:
    """suspend가 상태를 확인한 뒤 정지가 먼저 되면 suspend는 거짓이고 받던 파일이 없어야 한다."""
    run = Resumable(tmp_path, monkeypatch)
    stop, begin = run.data.model.stop, run.engine._begin_publish
    lock = run.engine._suspend_lock = WatchedLock()
    stopped = threading.Event()
    answers: list[bool] = []
    suspending = threading.Thread(target=lambda: answers.append(run.engine.suspend()), daemon=True)

    def late_stop() -> bool:
        stop()  # 다른 스레드의 정지가 먼저 상태를 바꿨다
        stopped.set()
        assert lock.waited.wait(JOIN_SECONDS)  # 정리가 suspend의 답을 기다리기 시작했다
        return stop()

    def begin_publish() -> None:
        monkeypatch.setattr(run.data.model, "stop", late_stop)
        suspending.start()
        assert stopped.wait(JOIN_SECONDS)
        begin()

    monkeypatch.setattr(run.engine, "_begin_publish", begin_publish)
    run.run()
    in_time = lock.waited.is_set()
    lock.waited.set()  # 정리가 기다리지 않고 끝났으면 suspend를 여기서 푼다
    suspending.join(JOIN_SECONDS)

    assert in_time, "정리가 suspend의 답을 기다리지 않았다"
    assert answers == [False]
    assert run.left() == []


def test_suspend_while_remuxing_leaves_the_long_segment_to_the_next_run(
    tmp_path: Path, monkeypatch
) -> None:
    """ffmpeg로 옮겨 담는 중에 suspend하면 받던 파일만 남고, 다음 실행이 따로 둔 번호만 다시 받아야 한다."""
    quick_retries(monkeypatch)
    first = Resumable(tmp_path, monkeypatch, longer)

    def remux(chunks: Iterator[bytes], dst_path: str, **wait: object) -> None:
        passthrough(chunks, dst_path, **wait)
        assert first.engine.suspend()

    monkeypatch.setattr(base_module, "remux_stream", remux)
    first.run()

    assert first.left() == ["out.cvdpart"]
    assert first.points[-1].stored == tuple(n for n in range(COUNT) if n != 3)
    monkeypatch.setattr(base_module, "remux_stream", passthrough)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1]).run()
    assert second.failures == []
    assert second.session.requests == [3]
    assert second.left() == ["out.mp4"]
    assert second.output.stat().st_size == len(first.vod.inits[0]) + len(erased(first.vod))


# ================================================================ 기록 보내기


def test_resume_point_is_reported_on_its_interval(tmp_path: Path, monkeypatch) -> None:
    """받는 중에는 진행 통지 가운데 간격이 지난 것에서만 기록을 알려야 한다.

    시각 0에서 시작, 1초마다 진행 통지 11번 -> 5초와 10초에 한 번씩
    """
    run = suspended(tmp_path, monkeypatch)
    engine = Resumable(tmp_path, monkeypatch, record=run.points[-1]).engine
    engine._board = type("Board", (), {"file": slots_module.SegmentFile.reopen(str(run.part))})()
    now = 0.0
    monkeypatch.setattr(engine, "_now", lambda: now)
    at: list[float] = []
    engine.set_on_resume_point(lambda record: at.append(now))
    engine.model.start()

    for second in range(1, 12):
        now = float(second)
        engine.emit_progress()

    assert at == [5.0, 10.0]


# ================================================================ 이어받기


def test_resumed_file_equals_a_file_received_at_once(tmp_path: Path, monkeypatch) -> None:
    """이어받아 완성한 파일은 한 번에 받은 파일과 바이트가 같고, 받은 세그먼트를 다시 받지 않아야 한다."""
    expected = whole(tmp_path / "whole", monkeypatch)
    folder = tmp_path / "resumed"
    folder.mkdir()
    first = suspended(folder, monkeypatch)
    second = Resumable(folder, monkeypatch, record=first.points[-1]).run()

    assert_complete(second)
    assert second.output.read_bytes() == expected
    assert sorted(second.session.requests) == list(range(HELD, COUNT))
    assert second.resume_lines == [f"Resume: kept {HELD} of {COUNT} segments"]


def test_kept_segments_count_as_progress_but_not_as_received_bytes(
    tmp_path: Path, monkeypatch
) -> None:
    """이어받은 세그먼트는 끝낸 수에 있고, 속도를 재는 받은 바이트에는 없어야 한다."""
    first = suspended(tmp_path, monkeypatch)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1])
    seen: list[tuple[int, int, int]] = []
    second.engine.set_on_progress(
        lambda event: seen.append(
            (second.data.completed_threads, second.data.reused_threads, event.downloaded_size)
        )
    )
    second.run()

    assert_complete(second)
    assert seen[0] == (HELD, HELD, 0)  # 받기를 시작하기 전의 통지
    sizes = [len(data) for _, data in second.vod.segments]
    assert second.data.completed_threads == COUNT
    assert second.data.total_downloaded_size == sum(sizes[HELD:])
    assert second.data.reused_bytes == sum(sizes[:HELD])


def test_damaged_segment_is_received_again(tmp_path: Path, monkeypatch) -> None:
    """받은 세그먼트의 본문이 바뀌었으면 그 번호를 다시 받아 같은 파일로 완성해야 한다."""
    expected = whole(tmp_path / "whole", monkeypatch)
    folder = tmp_path / "resumed"
    folder.mkdir()
    first = suspended(folder, monkeypatch)
    at = slots_module.SegmentFile.reopen(str(first.part)).offset(1) + 100
    with open(first.part, "r+b") as f:
        f.seek(at)
        byte = f.read(1)[0]
        f.seek(at)
        f.write(bytes([byte ^ 0xFF]))
    second = Resumable(folder, monkeypatch, record=first.points[-1]).run()

    assert_complete(second)
    assert 1 in second.session.requests
    assert second.output.read_bytes() == expected


def _missing(run: Resumable) -> None:
    run.part.unlink()


def _damaged(run: Resumable) -> None:
    run.part.write_bytes(b"\0" * 100)


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [(_missing, "partial file missing"), (_damaged, "partial file damaged")],
    ids=["missing", "damaged"],
)
def test_unusable_file_is_received_from_the_start(
    tmp_path: Path, monkeypatch, spoil: Callable[[Resumable], None], reason: str
) -> None:
    """받던 파일이 없거나 열 수 없으면 까닭을 남기고 처음부터 받아야 한다."""
    first = suspended(tmp_path, monkeypatch)
    spoil(first)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1]).run()

    assert_complete(second)
    assert sorted(second.session.requests) == list(range(COUNT))
    assert second.resume_lines == [f"Resume: starting over - {reason}"]


def test_changed_playlist_is_received_from_the_start(tmp_path: Path, monkeypatch) -> None:
    """세그먼트 수가 같아도 재생 목록의 길이가 다르면 처음부터 받아야 한다."""
    first = suspended(tmp_path, monkeypatch)
    playlist = playlist_of().replace("#EXTINF:1.000,", "#EXTINF:1.001,", 1)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1], playlist=playlist).run()

    assert_complete(second)
    assert sorted(second.session.requests) == list(range(COUNT))
    assert second.resume_lines == ["Resume: starting over - playlist changed"]


def _with_first_durations(first: str, second: str) -> str:
    """앞의 두 세그먼트의 길이(초)만 바꾼 재생 목록."""
    text = playlist_of()
    for seconds in (first, second):
        text = text.replace("#EXTINF:1.000,", f"#EXTINF:{seconds},", 1)
    return text


@pytest.mark.parametrize("changed", [("3.0", "3.0"), ("4.0", "2.0")], ids=["boundary", "order"])
def test_playlist_with_other_boundaries_is_received_from_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: tuple[str, str]
) -> None:
    """세그먼트 수와 길이의 합이 같아도 경계나 차례가 다르면 처음부터 받아야 한다.

    첫 두 세그먼트 2초 · 4초 -> 3초 · 3초, 4초 · 2초
    """
    first = suspended(tmp_path, monkeypatch, playlist=_with_first_durations("2.0", "4.0"))
    playlist = _with_first_durations(*changed)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1], playlist=playlist).run()

    assert_complete(second)
    assert sorted(second.session.requests) == list(range(COUNT))
    assert second.resume_lines == ["Resume: starting over - playlist changed"]


def test_file_of_another_video_is_not_used(tmp_path: Path, monkeypatch) -> None:
    """같은 경로의 파일이 초기화 세그먼트가 다른 영상의 것이면 처음부터 받아야 한다."""
    other = Vod()
    other.add_init(b"main")
    other.segments = make_vod().segments
    first = suspended(tmp_path, monkeypatch, vod=other)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1]).run()

    assert_complete(second)
    assert second.resume_lines == ["Resume: starting over - init segment changed"]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"resolution": 720}, "resolution changed"),
        ({"stream": StreamKey(1280, 720, 30.0, 1)}, "resolution changed"),
        ({"url": "https://example.invalid/video/2"}, "record of another download"),
    ],
    ids=["resolution", "stream", "url"],
)
def test_record_of_other_content_is_not_used(
    tmp_path: Path, monkeypatch, changes: dict[str, object], reason: str
) -> None:
    """기록과 컨텐츠의 해상도 · 변형 · 영상이 다르면 처음부터 받아야 한다."""
    first = suspended(tmp_path, monkeypatch)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1])
    for name, value in changes.items():
        setattr(second.data.content, name, value)
    second.run()

    assert_complete(second)
    assert second.resume_lines == [f"Resume: starting over - {reason}"]


def test_record_of_another_path_leaves_that_file(tmp_path: Path, monkeypatch) -> None:
    """기록이 다른 산출물의 것이면 그 산출물의 받던 파일을 건드리지 않아야 한다."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = suspended(tmp_path / "a", monkeypatch)
    before = first.part.read_bytes()
    second = Resumable(tmp_path / "b", monkeypatch, record=first.points[-1]).run()

    assert_complete(second)
    assert first.part.read_bytes() == before


def test_old_record_version_is_not_used(tmp_path: Path, monkeypatch) -> None:
    """기록의 꼴 번호가 다르면 처음부터 받아야 한다."""
    record = suspended(tmp_path, monkeypatch).points[-1]
    old = dataclasses.replace(record, version=record.version - 1)
    second = Resumable(tmp_path, monkeypatch, record=old).run()

    assert_complete(second)
    assert second.resume_lines == ["Resume: starting over - record version changed"]


def test_partial_file_without_a_record_is_not_used(tmp_path: Path, monkeypatch) -> None:
    """기록 없이 시작하면 같은 이름의 받던 파일이 있어도 모두 새로 받아야 한다."""
    suspended(tmp_path, monkeypatch)
    second = Resumable(tmp_path, monkeypatch).run()

    assert_complete(second)
    assert sorted(second.session.requests) == list(range(COUNT))


def test_playlist_that_now_needs_the_old_way_drops_the_file(tmp_path: Path, monkeypatch) -> None:
    """재생 목록에 끊긴 자리가 생겼으면 받던 파일을 지우고 세그먼트마다의 파일로 받아야 한다."""
    first = suspended(tmp_path, monkeypatch)
    monkeypatch.setattr(base_module, "remux_stream", passthrough)
    playlist = playlist_of(before={3: "#EXT-X-DISCONTINUITY"})
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1], playlist=playlist).run()

    assert second.finished == 1
    assert second.left() == ["out.mp4"]
    assert second.logger.way == ["Single file: not used - discontinuity in the playlist"]


@pytest.mark.parametrize("suspend", [True, False], ids=["suspend", "stop"])
def test_suspend_while_reopening_keeps_the_file(tmp_path: Path, monkeypatch, suspend: bool) -> None:
    """다시 여는 동안 suspend하면 파일과 기록이 그대로고, 정지하면 파일이 없어야 한다."""
    first = suspended(tmp_path, monkeypatch)
    before = first.part.read_bytes()
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1])
    reopen = slots_module.SegmentFile.reopen

    def reopened(path: str) -> slots_module.SegmentFile:
        assert second.engine.suspend() if suspend else second.data.model.stop()
        return reopen(path)

    monkeypatch.setattr(slots_module.SegmentFile, "reopen", reopened)
    second.run()

    assert second.session.requests == []
    if suspend:
        assert first.part.read_bytes() == before
        assert second.points[-1].stored == first.points[-1].stored
    else:
        assert second.left() == []


def test_suspend_before_the_run_starts_keeps_the_record(tmp_path: Path, monkeypatch) -> None:
    """준비하기 전에 suspend하면 요청 없이 끝나고 넘겨받은 기록을 그대로 알려야 한다."""
    record = suspended(tmp_path, monkeypatch).points[-1]
    second = Resumable(tmp_path, monkeypatch, record=record)
    second.data.model.start()
    assert second.engine.suspend()
    monkeypatch.setattr(second.session, "get", None)  # 요청하면 실패로 끝난다
    second.engine.run()

    assert second.failures == []
    assert second.points == [record]
    assert second.left() == ["out.cvdpart"]


def test_failure_before_reopening_leaves_the_file(tmp_path: Path, monkeypatch) -> None:
    """재생 목록을 받지 못해 실패하면 기록이 가리키는 파일이 그대로여야 한다."""
    first = suspended(tmp_path, monkeypatch)
    before = first.part.read_bytes()
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1])
    monkeypatch.setattr(second.session, "get", None)
    second.run()

    assert len(second.failures) == 1
    assert first.part.read_bytes() == before


@pytest.mark.parametrize("enough", [True, False], ids=["enough", "short"])
def test_space_is_checked_for_what_is_left(tmp_path: Path, monkeypatch, enough: bool) -> None:
    """여유 공간이 남은 양에는 들고 전체에는 모자라면 이어받고, 남은 양에도 모자라면 실패해야 한다."""
    vod = make_vod()
    sizes = [len(data) for _, data in vod.segments]
    rate = max(sizes)  # 1초에 세그먼트 하나
    left = rate * (COUNT - HELD)
    needed = space_module.required_free(left)
    assert needed < space_module.required_free(rate * COUNT)
    first = suspended(tmp_path, monkeypatch)
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1])
    monkeypatch.setattr(second.engine, "_declared_bandwidth", lambda: rate * 8)
    free = needed if enough else needed - 1
    monkeypatch.setattr(space_module, "free_bytes", lambda folder: free)
    second.run()

    if enough:
        assert_complete(second)
    else:
        assert [type(error) for error in second.failures] == [DiskSpaceError]
        assert second.left() == []


def test_leftovers_of_a_killed_run_are_cleared(tmp_path: Path, monkeypatch) -> None:
    """강제로 끝난 실행이 따로 둔 세그먼트가 남아 있어도 완성한 파일만 남아야 한다."""
    first = suspended(tmp_path, monkeypatch)
    first.temp.mkdir()
    (first.temp / "4.m4v").write_bytes(b"left")
    second = Resumable(tmp_path, monkeypatch, record=first.points[-1]).run()

    assert_complete(second)


def test_state_after_suspend_is_waiting(tmp_path: Path, monkeypatch) -> None:
    """suspend로 멈춘 뒤의 상태는 WAITING이고, 다시 부르면 거절해야 한다."""
    run = suspended(tmp_path, monkeypatch)

    assert run.data.model.state is DownloadState.WAITING
    assert not run.engine.suspend()
    assert single_module.RESUME_POINT_SECONDS == 5.0
