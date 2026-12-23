"""받은 양을 셀 때 더하는 칸 수와 동시 갱신 (#877).

받은 양은 조각마다 다시 센다. 더하는 칸이 세그먼트 수에 비례하면 긴 영상에서 최고 속도가 낮아진다.
시간이 아니라 한 번에 더한 칸 수를 잰다.
"""

import builtins
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import pytest
import requests

import core.engine.base as base_module
import core.sources.file_downloader as fd_module
import core.sources.m3u8_downloader as m3u8_module
from core.engine.thread_control import TARGET_CAP
from core.models.download_data import DownloadData
from core.sources.file_downloader import FileDownloader
from core.sources.m3u8_downloader import M3U8Downloader
from tests.core.engine.fmp4_samples import init_segment, media_segment, split

CHUNK = 8192
SEGMENTS = 5 * TARGET_CAP  # 동시 작업 상한보다 훨씬 많은 세그먼트
BODY = media_segment(3 * CHUNK)
PLAYLIST = "\n".join(
    ["#EXTM3U", "#EXT-X-VERSION:7", '#EXT-X-MAP:URI="init.m4s"']
    + [line for n in range(SEGMENTS) for line in ("#EXTINF:2.000,", f"seg_{n}.m4v")]
    + ["#EXT-X-ENDLIST"]
)


class _Logger:
    """전송 줄의 Bytes만 적는 로거."""

    def __init__(self) -> None:
        self.transfer_bytes: list[int] = []

    def log_transfer_complete(
        self, elapsed: float, downloaded: int, retries: int, peak: int, paused: float = 0.0
    ) -> None:
        self.transfer_bytes.append(downloaded)

    def __getattr__(self, name: str) -> Callable[..., None]:
        return lambda *args, **kwargs: None


class _Body:
    """청크를 흘리는 응답 — fail_after개 뒤에 연결이 끊긴다(None이면 끝까지)."""

    def __init__(
        self, content: bytes, status_code: int = 200, fail_after: int | None = None
    ) -> None:
        self.content, self.text = content, content.decode("latin-1")
        self.status_code = status_code
        self._fail_after = fail_after

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int = CHUNK) -> Iterator[bytes]:
        for number, chunk in enumerate(split(self.content, chunk_size)):
            if number == self._fail_after:
                raise requests.ConnectionError("연결 끊김")
            yield chunk

    def close(self) -> None:
        pass


class _Session:
    """플레이리스트 · 세그먼트를 주는 세션 — 40의 배수 번째 세그먼트의 첫 요청만 중간에 끊는다."""

    def __init__(self) -> None:
        self._cut = {f"seg_{n}.m4v" for n in range(0, SEGMENTS, 40)}
        self._lock = threading.Lock()

    def get(self, url: str, **_options: object) -> _Body:
        name = url.rsplit("/", 1)[-1]
        if name.endswith(".m3u8"):
            return _Body(PLAYLIST.encode())
        if name.endswith(".m4s"):
            return _Body(init_segment(CHUNK, b"\xf0"))
        assert re.fullmatch(r"seg_\d+\.m4v", name)
        with self._lock:
            cut = name in self._cut
            self._cut.discard(name)
        return _Body(BODY, fail_after=1 if cut else None)


def _data(tmp_path: Path, content_type: str) -> DownloadData:
    return DownloadData(
        base_url="https://example.invalid/hls/video.m3u8",
        vod_url="https://example.invalid/video/1",
        output_path=str(tmp_path / "out.mp4"),
        resolution=1080,
        content_type=content_type,
    )


def test_a_recount_adds_no_more_cells_than_concurrent_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """세그먼트가 동시 작업 상한보다 많으면 받은 양을 셀 때마다 상한 이하의 칸만 더해야 한다.

    세그먼트 240개(상한 48의 5배), 6개는 첫 요청이 중간에 끊겨 다시 받음
    -> 한 번에 더한 칸이 1 ~ 48, 전송 줄의 Bytes == 세그먼트 크기의 합, 끝난 뒤 모든 칸이 0
    """
    cells: list[int] = []

    def counting_sum(values: Iterable[float], *args: float) -> float:
        taken = list(values)
        if threading.current_thread().name.startswith(M3U8Downloader.worker_pool_prefix):
            cells.append(len(taken))  # 작업자가 더하는 것은 받은 양뿐이다
        return builtins.sum(taken, *args)

    monkeypatch.setattr(base_module, "sum", counting_sum, raising=False)
    session = _Session()
    monkeypatch.setattr(m3u8_module, "get_thread_session", lambda: session)
    monkeypatch.setattr(
        base_module,
        "remux_stream",
        lambda chunks, path, **_: Path(path).write_bytes(b"".join(chunks)),
    )
    monkeypatch.setattr(base_module, "retry_delay", lambda *args, **kwargs: 0.0)
    data, logger = _data(tmp_path, "m3u8"), _Logger()
    failures: list[BaseException] = []
    engine = M3U8Downloader(data, logger, on_failed=failures.append)
    data.model.start()

    engine.run()

    assert failures == []
    assert data.failed_threads == 6  # 전제: 다시 요청한 것이 있다
    assert len(cells) >= SEGMENTS, "전제: 작업자가 받은 양을 셌다"
    assert 1 <= min(cells) <= max(cells) <= TARGET_CAP
    assert logger.transfer_bytes == [SEGMENTS * len(BODY)]
    assert set(data.threads_progress) == {0}


def test_concurrent_updates_add_up_to_what_every_worker_received(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """작업자 여럿이 동시에 진행을 적어도 받은 양이 줄지 않고 작업자가 적은 값의 합과 같아야 한다.

    작업자 12개가 함께 시작해 (번호 + 1)바이트씩 40번 적음, 이미 끝낸 것 1,000 · 대기열에 둔 것 500.
    더한 뒤 0.2ms를 쉬어 더하기와 적기 사이에 다른 작업자가 들어올 틈을 넓힌다
    -> 끝난 뒤 받은 양 == 1,500 + 40 × (1 + … + 12), 도중에 읽은 받은 양은 줄지 않음
    """
    count, steps = 12, 40

    def slow_sum(values: Iterable[float], *args: float) -> float:
        added = builtins.sum(values, *args)
        time.sleep(0.0002)
        return added

    monkeypatch.setattr(base_module, "sum", slow_sum, raising=False)
    data = _data(tmp_path, "m3u8")
    engine = M3U8Downloader(data, _Logger())
    data.model.start()
    data.threads_progress = [0] * TARGET_CAP
    data.completed_progress, data.parked_progress = 1_000, 500
    start = threading.Barrier(count)
    seen: list[int] = []

    def work(slot: int) -> None:
        start.wait(10)
        for step in range(1, steps + 1):
            engine._check_speed_and_update_progress(slot, step * (slot + 1), 1, 0.0)
            with engine.lock:
                seen.append(data.total_downloaded_size)

    workers = [threading.Thread(target=work, args=(n,), daemon=True) for n in range(count)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)

    assert not any(worker.is_alive() for worker in workers)
    assert data.total_downloaded_size == 1_500 + steps * sum(range(1, count + 1))
    assert len(seen) == count * steps and seen == sorted(seen)


def test_a_part_keeps_only_its_own_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """범위를 무시한 200 응답의 조각이 파트 끝을 넘으면 파트의 몫만 쓰고 넘은 것은 버린 바이트여야 한다.

    파일 5청크, 파트는 앞 2.5청크. 응답은 200으로 파일 전체(8KB씩)
    -> 산출물 == 파일의 앞 2.5청크, 받은 양 == 2.5청크, 버린 바이트 == 0.5청크
    """
    whole = bytes(range(256)) * (5 * CHUNK // 256)
    size = 5 * CHUNK // 2
    data = _data(tmp_path, "video")
    output = tmp_path / "out.mp4"
    output.write_bytes(b"")
    engine = FileDownloader(data, _Logger())
    data.model.start()
    data.threads_progress = [0] * 4
    session = type("Session", (), {"get": lambda self, url, **_: _Body(whole)})()
    monkeypatch.setattr(fd_module, "get_thread_session", lambda: session)

    engine._download_part(0, size - 1, 0, len(whole))
    engine.update_progress()

    assert data.completed_threads == 1
    assert output.read_bytes() == whole[:size]
    assert data.total_downloaded_size == size
    assert data.discarded_bytes == CHUNK // 2


def test_a_rejected_resume_leaves_no_kept_bytes_in_the_received_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """이어받기가 거부되면 남겨 둔 바이트가 곧바로 받은 양에서 빠지고 버린 바이트가 돼야 한다.

    파트 4청크 가운데 2청크를 받아 둠, 이어받기 요청에 200 → 파트를 처음부터 다시 요청
    -> 요청할 때의 (받은 양, 버린 바이트)가 (2청크, 0) · (0, 2청크), 끝난 뒤 받은 양 == 4청크
    """
    whole = bytes(range(256)) * (4 * CHUNK // 256)
    data = _data(tmp_path, "video")
    (tmp_path / "out.mp4").write_bytes(whole[: 2 * CHUNK])
    engine = FileDownloader(data, _Logger())
    data.model.start()
    data.threads_progress = [0] * 4
    part = (0, len(whole) - 1)
    engine._part_progress[part] = data.parked_progress = 2 * CHUNK
    asked: list[tuple[int, int]] = []

    class Session:
        def get(self, url: str, **_options: object) -> _Body:
            asked.append((data.total_downloaded_size, data.discarded_bytes))
            return _Body(whole)

    session = Session()
    monkeypatch.setattr(fd_module, "get_thread_session", lambda: session)

    engine._download_part(*part, 0, len(whole))
    engine.update_progress()

    assert asked == [(2 * CHUNK, 0), (0, 2 * CHUNK)]
    assert data.total_downloaded_size == len(whole)
