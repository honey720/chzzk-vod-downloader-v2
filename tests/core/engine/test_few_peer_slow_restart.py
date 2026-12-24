"""비교할 연결이 3개보다 적을 때의 저속 재시작 규칙 (#891) — 재시작 이득 · 항목마다 한 번.

시계는 엔진의 단조 시계(`_now`)를 가짜로 바꿔 끼운다. 응답이 청크를 줄 때마다 연결 속도에 맞춰
시계를 옮기므로 실제 시간은 쓰지 않는다.
"""

from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest
from Crypto.Cipher import AES

import core.sources.file_downloader as file_module
import core.sources.hls_aes_downloader as hls_module
import core.sources.m3u8_downloader as m3u8_module
from core.media.hls import HlsKey, HlsPlaylist
from core.models.download_data import DownloadData
from core.sources.file_downloader import FileDownloader
from core.sources.hls_aes_downloader import HlsAesDownloader
from core.sources.m3u8_downloader import M3U8Downloader
from tests.core.engine.fmp4_samples import media_segment, split, ts_segment
from tests.core.sources import test_m3u8_downloader_run as m3u8_run

KB = 1024
MB = 1024 * KB
CHUNK = 8 * KB
KEY = bytes(range(16))  # 테스트용 더미 키
IV = bytes(16)
MAX_REQUESTS = 8  # 항목 둘을 받아 보는 최대 요청 수 — 넘으면 끝나지 않는 것으로 본다

FEW_PEERS = [(), (400.0, 400.0)]  # 비교할 연결 0개 · 2개의 속도(KB/s)
FEW_PEER_IDS = ["비교할 연결 없음", "비교할 연결 둘"]


class ManualClock:
    """엔진의 단조 시계 대체 — 응답이 직접 옮긴다."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class QuietLogger:
    """엔진이 부르는 로그 메서드를 모두 받아 버린다."""

    def __getattr__(self, name: str) -> Callable[..., None]:
        return lambda *args, **kwargs: None


class PacedResponse:
    """본문을 정한 속도로 주는 응답 — 청크마다 그만큼 시계를 옮긴다."""

    def __init__(
        self, body: bytes, status: int, speed_kb_s: float, clock: ManualClock, declares: bool
    ) -> None:
        self.status_code = status
        self.headers = {"Content-Length": str(len(body))} if declares else {}
        self._body, self._speed, self._clock = body, speed_kb_s, clock

    def raise_for_status(self) -> None:
        pass

    def close(self) -> None:
        pass

    def iter_content(self, chunk_size: int = CHUNK) -> Iterator[bytes]:
        for chunk in split(self._body, CHUNK):
            self._clock.now += len(chunk) / KB / self._speed
            yield chunk


class PacedSession:
    """요청마다 같은 속도로 답하는 서버 — 요청 수를 세고 Range를 지킨다."""

    def __init__(self, body: bytes, speed_kb_s: float, clock: ManualClock, declares: bool) -> None:
        self.requests = 0
        self._body, self._speed, self._clock = body, speed_kb_s, clock
        self._declares = declares

    def get(self, url: str, headers: dict | None = None, **kwargs: object) -> PacedResponse:
        self.requests += 1
        body, status = self._body, 200
        if headers and "Range" in headers:
            first, last = headers["Range"].removeprefix("bytes=").split("-")
            body, status = self._body[int(first) : int(last) + 1], 206
        return PacedResponse(body, status, self._speed, self._clock, self._declares)


class Rig:
    """엔진 하나로 항목 둘을 끝날 때까지 받는 틀 — 다시 넣은 항목을 꺼내 또 받는다."""

    def __init__(
        self,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        speed_kb_s: float,
        declares: bool = True,
    ) -> None:
        module, engine_class, content_type, body = PATHS[path]
        self.data = DownloadData(
            base_url="https://example.invalid/video",
            vod_url="https://example.invalid/video/1",
            output_path=str(folder / "out.mp4"),
            resolution=1080,
            content_type=content_type,
        )
        (folder / "out.mp4").write_bytes(b"")
        self.data.model.start()
        self.data.threads_progress = [0] * 4
        self.engine = engine_class(self.data, QuietLogger())
        clock = ManualClock()
        self.engine._now = clock
        if path == "mp4":
            size = len(body)
            items = [(0, size - 1), (size, 2 * size - 1)]
            body *= 2  # 파일 하나에 파트 둘
        else:
            items = [(0, "seg_0"), (1, "seg_1")]
            self.engine.temp_dir = str(folder)
            self.engine.width = 4
        if path == "hls_aes":
            key = HlsKey(method="AES-128", uri="key", iv=IV)
            self.engine._playlist = HlsPlaylist(segments=("seg_0", "seg_1"), key=key)
            self.engine._key = KEY
        self.data.remaining_ranges = items
        self._whole = len(body)
        self.session = PacedSession(body, speed_kb_s, clock, declares)
        monkeypatch.setattr(module, "get_thread_session", lambda: self.session)

    def receive(self) -> None:
        """항목이 모두 끝나거나 요청이 MAX_REQUESTS번이 될 때까지 받는다."""
        while self.data.remaining_ranges and self.session.requests < MAX_REQUESTS:
            first, second = self.data.remaining_ranges.pop()
            if isinstance(self.engine, FileDownloader):
                self.engine._download_part(first, second, 0, self._whole)
            else:
                self.engine._download_segment(first, second, 0, 2)


def _encrypted(plain: bytes) -> bytes:
    pad = 16 - len(plain) % 16
    return AES.new(KEY, AES.MODE_CBC, IV).encrypt(plain + bytes([pad]) * pad)


# 받기 경로 → (모듈, 엔진, 콘텐츠 종류, 항목 하나의 본문 — 모두 약 2MB)
PATHS: dict[str, tuple[ModuleType, type, str, bytes]] = {
    "m3u8": (m3u8_module, M3U8Downloader, "m3u8", media_segment(2 * MB)),
    "hls_aes": (hls_module, HlsAesDownloader, "hls_aes", _encrypted(ts_segment(2 * MB // 188))),
    "mp4": (file_module, FileDownloader, "video", bytes(2 * MB)),
}


# ================================================================ 세 받기 경로


@pytest.mark.parametrize("path", list(PATHS))
def test_lone_connection_a_little_below_the_threshold_finishes_in_one_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """혼자 받는 연결이 임계보다 조금 느리면 끊지 않고 한 번에 끝내야 한다.

    2MB 항목 둘을 차례로, 요청마다 80KB/s, 비교할 연결 없음 -> 요청 2번, 저속 재시작 0번, 완료 2개
    """
    rig = Rig(tmp_path, monkeypatch, path, speed_kb_s=80.0)

    rig.receive()

    assert rig.data.completed_threads == 2
    assert rig.session.requests == 2
    assert rig.data.restart_threads == 0


@pytest.mark.parametrize("path", list(PATHS))
def test_lone_very_slow_connection_is_replaced_once_and_then_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """혼자 받는 연결이 아주 느리면 한 번만 끊고, 새 연결도 느리면 그대로 끝까지 받아야 한다.

    2MB 항목 둘을 차례로, 요청마다 15KB/s, 비교할 연결 없음 -> 요청 4번, 저속 재시작 2번, 완료 2개
    """
    rig = Rig(tmp_path, monkeypatch, path, speed_kb_s=15.0)

    rig.receive()

    assert rig.data.completed_threads == 2
    assert rig.session.requests == 4
    assert rig.data.restart_threads == 2


@pytest.mark.parametrize("path", ["m3u8", "hls_aes"])
def test_lone_slow_segment_of_unknown_length_is_replaced_once_and_then_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """받을 양을 모르는 응답은 임계만으로 끊되 한 번만 끊고 끝까지 받아야 한다.

    Content-Length 없는 2MB 세그먼트 둘을 차례로, 요청마다 80KB/s, 비교할 연결 없음
    -> 요청 4번, 저속 재시작 2번, 완료 2개
    """
    rig = Rig(tmp_path, monkeypatch, path, speed_kb_s=80.0, declares=False)

    rig.receive()

    assert rig.data.completed_threads == 2
    assert rig.session.requests == 4
    assert rig.data.restart_threads == 2


# ================================================================ 판정


@pytest.fixture
def engine() -> FileDownloader:
    """가짜 시계를 끼운 엔진 — 판정만 따로 잰다."""
    data = DownloadData(
        base_url="https://example.invalid/video.mp4",
        vod_url="https://example.invalid/video/1",
        output_path="unused.part",
        resolution=1080,
        content_type="video",
    )
    made = FileDownloader(data, QuietLogger())
    made._now = ManualClock()
    return made


def _is_cut(
    engine: FileDownloader,
    item: object,
    peers: tuple[float, ...],
    speed_kb_s: float,
    received_mb: int = 1,
    resumes: bool = False,
) -> bool:
    """10MB 가운데 received_mb를 받았고 최근 3초가 speed_kb_s인 요청의 판정."""
    engine._peer_speeds = lambda part_num, now: list(peers)
    watch = engine._watch_slow(0, expected=10 * MB, resumes=resumes, item=item)
    received = received_mb * MB
    watch.is_slow(7.0, received - int(speed_kb_s * KB * 3))
    return watch.is_slow(10.0, received)


@pytest.mark.parametrize("peers", FEW_PEERS, ids=FEW_PEER_IDS)
@pytest.mark.parametrize(
    ("resumes", "received_mb", "speed_kb_s", "cut"),
    [
        # 처음부터 다시 받는 경로: 끊으면 (10240 ÷ 100 + 1) × 1.5 = 155.1초
        (False, 1, 62.0, False),  # 그대로 두면 9216 ÷ 62 = 148.6초
        (False, 1, 57.0, True),  # 그대로 두면 161.7초
        (False, 7, 21.0, False),  # 거의 다 받음 — 그대로 두면 3072 ÷ 21 = 146.3초
        # 이어받는 경로: 끊으면 (3072 ÷ 100 + 1) × 1.5 = 47.6초
        (True, 7, 67.0, False),  # 그대로 두면 45.9초
        (True, 7, 62.0, True),  # 그대로 두면 49.5초
    ],
)
def test_few_peers_cut_only_when_a_100_kb_s_connection_would_finish_clearly_sooner(
    engine: FileDownloader,
    peers: tuple[float, ...],
    resumes: bool,
    received_mb: int,
    speed_kb_s: float,
    cut: bool,
) -> None:
    """비교할 연결이 3개 미만이면 새 연결을 100KB/s로 보고 이득일 때만 저속이어야 한다.

    10MB 가운데 received_mb를 받았고 최근 3초는 speed_kb_s -> 판정 == cut (비교할 연결의 속도는 쓰지 않는다)
    """
    assert _is_cut(engine, "a", peers, speed_kb_s, received_mb, resumes) is cut


def test_each_item_has_its_own_single_cut_while_peers_are_few(engine: FileDownloader) -> None:
    """비교할 연결이 3개 미만일 때 한 항목을 끊은 것이 다른 항목의 판정을 바꾸지 않아야 한다.

    15KB/s로 항목 a, a, b를 차례로 받음 -> 저속, 아님, 저속
    """
    assert [_is_cut(engine, item, (), 15.0) for item in ("a", "a", "b")] == [True, False, True]


def test_enough_peers_cut_the_same_item_without_a_limit(engine: FileDownloader) -> None:
    """비교할 연결이 3개 이상이면 이미 끊은 항목도 다시 저속이어야 하고, 그 횟수를 한 번에 넣지 않아야 한다.

    같은 항목을 15KB/s로 받음, 비교할 연결은 3개 · 3개 · 0개 · 3개 · 0개(3개일 때 900KB/s)
    -> 저속, 저속, 저속, 저속, 아님
    """
    many = (900.0, 900.0, 900.0)

    verdicts = [_is_cut(engine, "a", peers, 15.0) for peers in (many, many, (), many, ())]

    assert verdicts == [True, True, True, True, False]


def test_enough_peers_judge_by_their_own_speed_not_the_assumed_one(engine: FileDownloader) -> None:
    """비교할 연결이 3개 이상이면 새 연결의 속도로 100KB/s가 아니라 그 연결들의 중앙 속도를 써야 한다.

    10MB 가운데 1MB를 받았고 최근 3초는 90KB/s, 비교할 연결 셋은 900KB/s
    -> 저속 (100KB/s로 셈하면 그대로 102.4초 < 끊고 155.1초라 저속이 아니다)
    """
    assert _is_cut(engine, "a", (900.0, 900.0, 900.0), 90.0) is True


# ================================================================ 실행의 시작


def test_starting_a_run_forgets_the_items_cut_in_an_earlier_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """엔진을 다시 실행하면 앞 실행에서 끊은 항목의 기록이 비어 있어야 한다.

    앞 실행이 항목 (0, "seg_0.m4v")을 끊었다고 적어 둠 → 실행해 끝까지 받음 -> 실패 0건, 기록 없음
    """
    engine, data, _logger, _output, finished, failures, _merge = m3u8_run._make_engine(
        tmp_path, monkeypatch
    )
    engine._slow_speed_threshold_kb_s = 0  # 러너 속도에 따른 저속 재큐를 끈다 (#160)
    engine._few_peer_cuts.add((0, "seg_0.m4v"))

    data.model.start()
    thread = m3u8_run._run_in_thread(engine)
    assert finished.wait(timeout=60), "완료 콜백이 호출되지 않았다"
    thread.join(timeout=10)

    assert failures == []
    assert engine._few_peer_cuts == set()
