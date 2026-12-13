"""대역 scenario 벤치마크 — 대역을 제한한 메모리 세션으로 파일 범위 받기 · m3u8를 끝까지 받는다 (#793).

`CVDV2_BENCH=1`일 때만 돈다(`tests/conftest.py`). 소켓을 열지 않는다 — 엔진의 `get_thread_session` 자리에
메모리의 bytes를 내주는 가짜 세션을 넣고, 응답이 청크를 내줄 때 sleep으로 대역을 흉내 낸다. scenario(대역 ·
연결 조건 한 벌)는 셋이다: 연결당 상한만 · 연결당 상한 + 전체 상한 · 중간에 연결당 몫이 줄어듦.

측정값(요청 수 · 재시도 · 저속 재시작 수 · 목표 연결 수 요약 · 전송 시간)은 junit 속성 `bench`(JSON)로만
내보낸다. 단언은 받은 파일이 원본과 바이트 단위로 같다는 불변 조건뿐이다 — 전송 시간 · 연결 수는 sleep 정밀도와
기기 부하에 따라 흔들려 기록만 한다.
"""

import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Self

import pytest

import core.engine.base as base_module
import core.sources.file_downloader as file_module
import core.sources.m3u8_downloader as m3u8_module
from core.models.download_data import DownloadData
from core.sources.file_downloader import FileDownloader
from core.sources.m3u8_downloader import M3U8Downloader
from tests.core.engine.fmp4_samples import init_segment, media_segment

pytestmark = pytest.mark.filterwarnings(
    "ignore:record_property is incompatible:pytest.PytestWarning"
)

MB = 1024 * 1024
FILE_SIZE = 48 * MB  # 파일 범위 받기 크기 — 해상도 144면 1MB 파트 48개
SEGMENT_SIZE = MB // 2  # m3u8 세그먼트 하나의 크기
SEGMENT_COUNT = 96  # m3u8 세그먼트 수 — 합쳐 48MB
INIT_SIZE = 8192  # m3u8 초기화 세그먼트 크기
BASE_FILE_URL = "https://example.invalid/bench/video.mp4"
BASE_M3U8_URL = "https://example.invalid/bench/video.m3u8"
FINISH_TIMEOUT = 240  # 한 scenario가 끝나기를 기다리는 한도(초)
SAMPLE_SECONDS = 0.25  # 목표 연결 수를 읽는 간격(초)
LOW_THREADS = 4  # 이 수 아래인 시간을 따로 센다 — 시작 목표


@dataclass(frozen=True)
class Scenario:
    """대역 조건 한 벌."""

    name: str  # junit 속성 · 테스트 id에 쓰는 이름
    per_connection: float  # 연결 하나의 상한(B/s)
    total: float  # 모든 연결을 합친 상한(B/s)
    drop_after: float | None = None  # 이 시각(초)부터 연결당 상한을 줄인다 — None이면 줄이지 않는다
    dropped_per_connection: float = 0.0  # 줄인 뒤 연결 하나의 상한(B/s)


# 조정기가 몇 번 결정할 만큼(십수 초) 걸리게 연결당 상한을 낮게 둔다 — 결정 간격이 4초 남짓이다
SCENARIOS = [
    Scenario("per_connection", per_connection=0.5 * MB, total=1000 * MB),
    Scenario("total_cap", per_connection=0.5 * MB, total=3 * MB),
    Scenario(
        "per_connection_drop",
        per_connection=0.5 * MB,
        total=1000 * MB,
        drop_after=5.0,
        dropped_per_connection=0.2 * MB,
    ),
]


class _Link:
    """연결당 상한과 전체 상한을 함께 거는 대역 — 청크를 내주기 전에 기다릴 시간을 정한다."""

    def __init__(self, scenario: Scenario) -> None:
        self._scenario = scenario
        self._started = time.monotonic()
        self._next = self._started  # 전체 상한에서 다음 청크가 시작할 수 있는 시각
        self._lock = threading.Lock()

    def _per_connection(self, now: float) -> float:
        scenario = self._scenario
        if scenario.drop_after is not None and now - self._started >= scenario.drop_after:
            return scenario.dropped_per_connection
        return scenario.per_connection

    def pace(self, size: int) -> None:
        """`size` 바이트를 내주는 데 드는 시간만큼 기다린다."""
        now = time.monotonic()
        with self._lock:
            slot = max(self._next, now)
            self._next = slot + size / self._scenario.total
        done = max(now + size / self._per_connection(now), slot + size / self._scenario.total)
        time.sleep(max(0.0, done - now))


class _Response:
    """본문을 청크로 내주며 대역만큼 기다리는 응답."""

    def __init__(self, body: bytes, link: _Link) -> None:
        self._body = body
        self._link = link
        self.text = ""
        self.content = body
        self.headers = {"content-length": str(len(body))}

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int = 8192) -> Iterator[bytes]:
        for start in range(0, len(self._body), chunk_size):
            chunk = self._body[start : start + chunk_size]
            self._link.pace(len(chunk))
            yield chunk


class _TextResponse:
    """플레이리스트 응답."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.content = text.encode()

    def raise_for_status(self) -> None:
        pass


class _Session:
    """파일 범위 요청 · m3u8 요청을 메모리의 bytes로 답하는 세션 — 받은 요청 수를 센다."""

    def __init__(self, link: _Link, file_body: bytes = b"", segments: list[bytes] = ()) -> None:
        self._link = link
        self._file = file_body
        self._segments = list(segments)
        self.headers = {"content-length": str(len(file_body))}
        self.requests = 0
        self._lock = threading.Lock()

    def head(self, url: str, **kwargs: object) -> Self:
        return self

    def raise_for_status(self) -> None:
        pass

    def get(self, url: str, headers: dict | None = None, **kwargs: object) -> object:
        with self._lock:
            self.requests += 1
        if url.endswith(".m3u8"):
            return _TextResponse(_playlist())
        if url.endswith("init.m4s"):
            return _Response(INIT, self._link)
        if "seg_" in url:
            index = int(url.rsplit("seg_", 1)[1].removesuffix(".m4v"))
            return _Response(self._segments[index], self._link)
        range_header = (headers or {}).get("Range")
        if range_header is None:
            return _Response(self._file, self._link)
        start, end = map(int, range_header.removeprefix("bytes=").split("-"))
        return _Response(self._file[start : end + 1], self._link)


class _Logger:
    """엔진 로거 자리 — 재시도 수 · 경고만 모으고 나머지는 버린다."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []
        self.transfers: list[tuple] = []

    def __getattr__(self, name: str) -> Callable[..., None]:
        return lambda *args, **kwargs: None

    def log_transfer_complete(
        self, elapsed, downloaded_bytes, retries, peak_threads, paused=0.0
    ) -> None:
        self.transfers.append((elapsed, downloaded_bytes, retries, peak_threads))

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def log_error(self, message: str, exception: BaseException | None = None) -> None:
        self.errors.append(message)

    def log_exception(self, message: str, exception: BaseException | None = None) -> None:
        self.errors.append(message)


INIT = init_segment(INIT_SIZE, b"\xf0")


def _content_bytes(total: int) -> bytes:
    """결정적 내용의 파일 본문 — 주기 251 패턴이라 어긋난 자리에 쓰면 바이트가 달라진다."""
    pattern = bytes(range(251))
    return (pattern * (total // len(pattern) + 1))[:total]


def _segments() -> list[bytes]:
    return [media_segment(SEGMENT_SIZE, bytes([index % 250 + 1])) for index in range(SEGMENT_COUNT)]


def _playlist() -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", '#EXT-X-MAP:URI="init.m4s"']
    for index in range(SEGMENT_COUNT):
        lines += ["#EXTINF:2.000,", f"seg_{index}.m4v"]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines)


def _passthrough_remux_stream(chunks: Iterator[bytes], dst_path: str, **_wait: object) -> None:
    """받은 스트림을 그대로 파일에 쓴다 — 여기서 재는 것은 받기 · 공급 순서다."""
    with open(dst_path, "wb") as handle:
        for chunk in chunks:
            handle.write(chunk)


def _thread_summary(samples: list[tuple[float, int]], ended: float) -> dict:
    """목표 연결 수 시계열 요약 — 최고 · 최저 · 시간 가중 평균 · 4 아래 · 1인 시간.

    sample 하나의 목표는 다음 sample(마지막이면 `ended`)까지 이어진 것으로 본다 — sample 간격이 스케줄링으로
    늘어도 시간이 그대로 실린다.

    Args:
        samples: (시작부터 지난 초, 목표 연결 수) 열 — 첫 항목은 시작 시각(0초)
        ended: 받기가 끝난 시각(시작부터 지난 초)
    """
    targets = [target for _, target in samples]
    ends = [at for at, _ in samples[1:]] + [ended]
    spans = [end - at for (at, _), end in zip(samples, ends, strict=True)]
    held = list(zip(targets, spans, strict=True))
    return {
        "threads_max": max(targets),
        "threads_min": min(targets),
        "threads_avg": round(sum(t * s for t, s in held) / max(sum(spans), 1e-9), 2),
        "below_4_s": round(sum(s for t, s in held if t < LOW_THREADS), 2),
        "at_1_s": round(sum(s for t, s in held if t == 1), 2),
        "changes": sum(1 for a, b in zip(targets, targets[1:], strict=False) if a != b),
    }


def _run(
    engine: object, data: DownloadData, done: threading.Event
) -> tuple[list[tuple[float, int]], float]:
    """엔진을 워커 스레드로 끝까지(완료 · 실패) 돌리며 목표 연결 수를 읽는다.

    Returns:
        (시작부터 지난 초, 목표 연결 수) 열과 끝난 시각(시작부터 지난 초)
    """
    data.model.start()
    worker = threading.Thread(target=engine.run, daemon=True)
    started = time.monotonic()
    samples: list[tuple[float, int]] = [(0.0, data.adjust_threads)]
    worker.start()
    while not done.wait(SAMPLE_SECONDS):
        samples.append((time.monotonic() - started, data.adjust_threads))
        assert time.monotonic() - started < FINISH_TIMEOUT, "받기가 끝나지 않았다"
    ended = time.monotonic() - started
    worker.join(timeout=30)
    return samples, ended


def _engine_callbacks(data: DownloadData) -> tuple[threading.Event, list[BaseException], dict]:
    finished = threading.Event()
    failures: list[BaseException] = []

    def on_finished() -> None:
        data.model.finish()
        finished.set()

    def on_failed(error: BaseException) -> None:
        failures.append(error)
        finished.set()  # 실패도 대기를 끝낸다 — 시간 초과까지 기다리지 않고 실패 원인을 단언한다

    return finished, failures, {"on_finished": on_finished, "on_failed": on_failed}


def _record(
    record_property: Callable[[str, object], None],
    path: str,
    scenario: Scenario,
    session: _Session,
    logger: _Logger,
    samples: list[tuple[float, int]],
    elapsed: float,
    same: bool,
) -> None:
    transfer = logger.transfers[-1] if logger.transfers else (0.0, 0, 0, 0)
    record_property(
        "bench",
        json.dumps(
            {
                "bench": "E2",
                "path": path,
                "scenario": scenario.name,
                "bytes_match": same,
                "requests": session.requests,
                "retries": transfer[2],
                "peak_threads": transfer[3],
                "slow_restarts": sum(1 for w in logger.warnings if "slow speed" in w),
                "warnings": len(logger.warnings),
                "errors": len(logger.errors),
                "transfer_s": round(elapsed, 2),
                **_thread_summary(samples, elapsed),
            },
            sort_keys=True,
        ),
    )


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.name for s in SCENARIOS])
def test_bench_file_range_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    scenario: Scenario,
) -> None:
    """대역을 제한한 세션으로 파일 범위 받기를 끝까지 하면 받은 파일이 원본과 같아야 한다 (#793).

    48MB 파일, 해상도 144(1MB 파트), scenario 셋(연결당 0.5MB/s · + 전체 3MB/s · 5초 뒤 연결당 0.2MB/s)
    -> 실패 없이 끝남, 산출물 == 원본
    """
    content = _content_bytes(FILE_SIZE)
    session = _Session(_Link(scenario), file_body=content)
    monkeypatch.setattr(file_module, "get_thread_session", lambda: session)
    output = tmp_path / "out.mp4"
    data = DownloadData(
        base_url=BASE_FILE_URL,
        vod_url="https://example.invalid/video/1",
        output_path=str(output),
        resolution=144,  # 파트 1MB
        content_type="video",
    )
    logger = _Logger()
    finished, failures, callbacks = _engine_callbacks(data)
    engine = FileDownloader(data, logger, **callbacks)

    samples, elapsed = _run(engine, data, finished)
    same = output.read_bytes() == content
    _record(record_property, "file", scenario, session, logger, samples, elapsed, same)

    assert failures == []
    assert same


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.name for s in SCENARIOS])
def test_bench_m3u8_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    scenario: Scenario,
) -> None:
    """대역을 제한한 세션으로 m3u8를 끝까지 받으면 산출물이 초기화 + 세그먼트 순서 그대로여야 한다 (#793).

    세그먼트 96개 × 0.5MB, scenario 셋(연결당 0.5MB/s · + 전체 3MB/s · 5초 뒤 연결당 0.2MB/s)
    -> 실패 없이 끝남, 산출물 == 초기화 세그먼트 + 세그먼트를 차례로 이은 것
    """
    segments = _segments()
    session = _Session(_Link(scenario), segments=segments)
    monkeypatch.setattr(m3u8_module, "get_thread_session", lambda: session)
    monkeypatch.setattr(base_module, "remux_stream", _passthrough_remux_stream)
    output = tmp_path / "out.mp4"
    data = DownloadData(
        base_url=BASE_M3U8_URL,
        vod_url="https://example.invalid/video/1",
        output_path=str(output),
        resolution=1080,
        content_type="m3u8",
    )
    logger = _Logger()
    finished, failures, callbacks = _engine_callbacks(data)
    engine = M3U8Downloader(data, logger, **callbacks)

    samples, elapsed = _run(engine, data, finished)
    same = output.read_bytes() == INIT + b"".join(segments)
    _record(record_property, "m3u8", scenario, session, logger, samples, elapsed, same)

    assert failures == []
    assert same
