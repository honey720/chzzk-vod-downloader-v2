"""moov 나머지를 조각으로 나눠 동시에 받기 (#820) — 범위 요청을 세는 가짜 서버.

스레드 순서는 시간이 아니라 ``threading.Event`` · ``threading.Barrier``로 정한다.
"""

import random
import struct
import threading
from collections.abc import Callable, Iterator
from typing import Self

import pytest
import requests

import core.media.mp4 as mp4_module
from core.media.mp4 import MP4_RANGE_MISMATCH, Mp4Error, fetch_mp4_raw, read_mp4_raw
from core.utils.stop import StopRequested, stoppable

URL = "https://example.invalid/video.mp4"

# 11.5시간 1080p 원본의 moov 크기(바이트) — 이슈 #820 바탕
LONG_MOOV_BYTES = 37_579_437

# 최상위 상자 차례: ftyp(32B) → moov → mdat(16B)
FTYP_BYTES = 32

# 대기 상한(초) — 순서 제어가 어긋나 멈추면 테스트를 실패로 끝낸다
WAIT_SECONDS = 10


def _mp4(moov_bytes: int, seed: int = 820) -> bytes:
    """ftyp · moov · mdat 세 상자로 된 파일 바이트 — moov 본문은 되풀이 없는 난수다."""
    ftyp = struct.pack(">I4s", FTYP_BYTES, b"ftyp") + bytes(FTYP_BYTES - 8)
    body = random.Random(seed).randbytes(moov_bytes - 8)
    moov = struct.pack(">I4s", moov_bytes, b"moov") + body
    mdat = struct.pack(">I4s", 16, b"mdat") + bytes(8)
    return ftyp + moov + mdat


class _Response:
    """범위 응답 흉내 — 닫힐 때 서버에 알린다."""

    def __init__(
        self,
        server: "_RangeServer",
        first: int,
        status_code: int,
        body: bytes,
        headers: dict[str, str],
    ) -> None:
        self._server = server
        self.first = first
        self.status_code = status_code
        self.headers = headers
        self._body = body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.finished(self.first)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"status {self.status_code}")

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]


class _RangeServer:
    """범위 요청에 파일 조각으로 답하는 가짜 세션 — 여러 스레드가 함께 부른다.

    Args:
        data: 파일 바이트
        fail_at: 이 위치를 덮는 요청에 고장을 낸다. None이면 고장 없음
        fault: "status" — 500으로 답한다 · "short" — 본문 마지막 3바이트를 빼고 보낸다
        before_reply: 요청 시작 위치를 받아 답하기 전에 부른다(순서 제어)
    """

    def __init__(
        self,
        data: bytes,
        fail_at: int | None = None,
        fault: str = "status",
        before_reply: Callable[[int], None] | None = None,
    ) -> None:
        self.data = data
        self.fail_at = fail_at
        self.fault = fault
        self.before_reply = before_reply
        self.ranges: list[tuple[int, int]] = []  # 받은 요청의 (시작, 끝)
        self.finish_order: list[int] = []  # 응답이 닫힌 차례의 요청 시작 위치
        self.in_flight = 0
        self.most_in_flight = 0
        self._lock = threading.Lock()

    def get(self, url: str, **kwargs: object) -> _Response:
        headers = kwargs["headers"]
        assert isinstance(headers, dict)
        first, last = (int(x) for x in headers["Range"].removeprefix("bytes=").split("-"))
        with self._lock:
            self.ranges.append((first, last))
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        if self.before_reply is not None:
            self.before_reply(first)
        piece = self.data[first : last + 1]
        value = {"Content-Range": f"bytes {first}-{first + len(piece) - 1}/{len(self.data)}"}
        broken = self.fail_at is not None and first <= self.fail_at <= last
        if broken and self.fault == "status":
            return _Response(self, first, 500, b"", {})
        if broken and self.fault == "short":
            return _Response(self, first, 206, piece[:-3], value)
        return _Response(self, first, 206, piece, value)

    def finished(self, first: int) -> None:
        with self._lock:
            self.in_flight -= 1
            self.finish_order.append(first)

    def piece_ranges(self) -> list[tuple[int, int]]:
        """첫 읽기(0부터)를 뺀 요청 범위 — 시작 위치 차례."""
        return sorted(r for r in self.ranges if r[0] != 0)


def _serve(monkeypatch: pytest.MonkeyPatch, server: _RangeServer) -> None:
    """모든 스레드의 전송을 그 가짜 서버로 바꾼다."""
    monkeypatch.setattr(mp4_module, "get_thread_session", lambda: server)


def _one_request_raw(data: bytes) -> bytes:
    """조각으로 나누지 않고 한 번에 읽은 moov 바이트."""
    return read_mp4_raw(lambda offset, size: data[offset : offset + size]).moov


def test_long_moov_comes_in_five_piece_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """37.6MB moov는 첫 1MB 요청 뒤 8MB 조각 요청 5개로 와야 한다.

    moov 37,579,437B · ftyp 뒤(32B)
    -> 첫 요청 bytes=0-1048575, 조각 = 1048576부터 8MiB씩 5개, 마지막 끝 = moov 끝
    """
    data = _mp4(LONG_MOOV_BYTES)
    server = _RangeServer(data)
    _serve(monkeypatch, server)

    raw = fetch_mp4_raw(URL)

    first_read = 1024 * 1024
    piece = 8 * 1024 * 1024
    moov_end = FTYP_BYTES + LONG_MOOV_BYTES - 1
    expected = [
        (start, min(start + piece - 1, moov_end))
        for start in range(first_read, moov_end + 1, piece)
    ]
    assert (0, first_read - 1) in server.ranges
    assert server.piece_ranges() == expected
    assert len(expected) == 5
    assert raw.moov_range == (FTYP_BYTES, moov_end)


def test_long_moov_bytes_match_one_request_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """조각으로 받은 37.6MB moov의 바이트는 한 번에 읽은 것과 같아야 한다.

    moov 37,579,437B (본문 난수)
    -> raw.moov == 한 번에 읽은 moov, raw.prefix == ftyp 32B
    """
    data = _mp4(LONG_MOOV_BYTES)
    _serve(monkeypatch, _RangeServer(data))

    raw = fetch_mp4_raw(URL)

    assert raw.moov == _one_request_raw(data)
    assert raw.prefix == data[:FTYP_BYTES]


def test_moov_inside_first_read_takes_one_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """moov가 첫 1MB 안에 다 들어오면 요청은 한 번이어야 한다.

    moov 300,000B
    -> 요청 = [(0, 1048575)], moov 바이트 = 한 번에 읽은 것
    """
    data = _mp4(300_000)
    server = _RangeServer(data)
    _serve(monkeypatch, server)

    raw = fetch_mp4_raw(URL)

    assert server.ranges == [(0, 1024 * 1024 - 1)]
    assert raw.moov == _one_request_raw(data)


@pytest.mark.parametrize(
    ("fault", "error_type", "message_key"),
    [
        ("status", requests.HTTPError, None),
        ("short", Mp4Error, MP4_RANGE_MISMATCH),
    ],
    ids=["status-500", "short-body"],
)
def test_failed_piece_raises_same_error_as_one_request(
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    error_type: type[Exception],
    message_key: str | None,
) -> None:
    """조각 하나가 실패하면 한 번에 받다 실패할 때와 같은 예외 · 실패 키로 끝나야 한다.

    moov 37,579,437B, 셋째 조각 안의 위치(20MB)를 덮는 요청에 고장(500 · 짧은 본문)
    -> 조각 받기 · 한 요청 받기 모두 같은 예외 종류, Mp4Error면 같은 message_key
    """
    data = _mp4(LONG_MOOV_BYTES)
    fail_at = 20 * 1024 * 1024  # 셋째 조각(17MiB ~ 25MiB) 안
    _serve(monkeypatch, _RangeServer(data, fail_at=fail_at, fault=fault))
    with pytest.raises(Exception) as pieces_error:
        fetch_mp4_raw(URL)

    _serve(monkeypatch, _RangeServer(data, fail_at=fail_at, fault=fault))
    with pytest.raises(Exception) as single_error:
        read_mp4_raw(mp4_module._range_reader(URL))

    assert type(pieces_error.value) is type(single_error.value) is error_type
    if message_key is not None:
        assert pieces_error.value.message_key == single_error.value.message_key == message_key


def test_pieces_finishing_in_reverse_order_keep_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """조각이 거꾸로 도착해도 이은 바이트는 한 번에 읽은 것과 같아야 한다.

    moov 37,579,437B, 각 조각은 뒤 조각의 응답이 닫힌 뒤에 답함
    -> 닫힌 차례 = 조각 시작 위치의 역순, raw.moov == 한 번에 읽은 moov
    """
    data = _mp4(LONG_MOOV_BYTES)
    done: dict[int, threading.Event] = {}
    starts: list[int] = []

    def wait_for_later(first: int) -> None:
        if first == 0:
            return
        later = [start for start in starts if start > first]
        if later:
            assert done[min(later)].wait(WAIT_SECONDS), "뒤 조각이 끝나지 않았다"

    server = _RangeServer(data, before_reply=wait_for_later)
    piece = 8 * 1024 * 1024
    starts.extend(range(1024 * 1024, FTYP_BYTES + LONG_MOOV_BYTES, piece))
    done.update({start: threading.Event() for start in starts})
    finished = server.finished

    def finished_and_signal(first: int) -> None:
        finished(first)
        if first in done:
            done[first].set()

    server.finished = finished_and_signal  # type: ignore[method-assign]
    _serve(monkeypatch, server)

    raw = fetch_mp4_raw(URL)

    assert [start for start in server.finish_order if start != 0] == sorted(starts, reverse=True)
    assert raw.moov == _one_request_raw(data)


def test_piece_requests_in_flight_never_exceed_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """동시에 나가는 조각 요청 수는 상한을 넘지 않고 상한까지 차야 한다.

    상한 3, 조각 1,000B, 첫 읽기 1,024B, 조각 9개 · 요청마다 3자 Barrier에서 만남
    -> 동시 요청 최대 == 3, 조각 요청 9개
    """
    monkeypatch.setattr(mp4_module, "_MOOV_PIECE_WORKERS", 3)
    monkeypatch.setattr(mp4_module, "_MOOV_PIECE_BYTES", 1_000)
    monkeypatch.setattr(mp4_module, "_FIRST_READ_BYTES", 1_024)
    moov_in_first_read = 1_024 - FTYP_BYTES  # 992B
    data = _mp4(moov_in_first_read + 9 * 1_000)
    barrier = threading.Barrier(3, timeout=WAIT_SECONDS)

    def meet(first: int) -> None:
        if first != 0:
            barrier.wait()

    server = _RangeServer(data, before_reply=meet)
    _serve(monkeypatch, server)

    raw = fetch_mp4_raw(URL)

    assert server.most_in_flight == 3
    assert len(server.piece_ranges()) == 9
    assert raw.moov == _one_request_raw(data)


def test_stop_on_calling_thread_stops_piece_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """부른 스레드에 그만두라는 답이 걸리면 조각을 받는 스레드도 그만둬야 한다.

    moov 37,579,437B, 요청이 2건 이상 나가면 그만두라고 답하는 값
    -> StopRequested
    """
    data = _mp4(LONG_MOOV_BYTES)
    server = _RangeServer(data)
    _serve(monkeypatch, server)

    with stoppable(lambda: len(server.ranges) >= 2):
        with pytest.raises(StopRequested):
            fetch_mp4_raw(URL)
