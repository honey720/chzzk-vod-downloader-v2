"""받는 세그먼트의 본문을 쓰는 자리 — 세그먼트마다의 파일과 번호순 자리 (#190).

받기 루프(``M3U8Downloader._download_segment``)는 응답마다 자리 하나를 열어 조각을 넘기고, 다 받으면
``finish``를 부른다. 구조 확인(#321)은 ``finish``가 끝난 것으로 적기 전에 한다.

- ``FileTarget``: 임시 폴더의 파일 하나
- ``SlotTarget``: 파일 하나 방식의 번호순 자리(core/engine/segment_slots.py). 앞 번호의 자리가 아직
  없으면 본문을 메모리에 받으며 기다린다. 메모리의 상한(``SlotBoard``)을 넘으면 읽기를 멈춘다
"""

import os
import threading
from collections.abc import Callable
from typing import BinaryIO, Protocol, Self

import core.engine.integrity as integrity
from core.engine.segment_slots import SegmentFile, SlotTooSmallError, SlotWriter
from core.utils.ffmpeg import read_in_chunks

# 32MB — 앞 번호를 기다리는 본문을 메모리에 두는 상한. 다운로드 하나의 모든 작업자가 나눠 쓴다
WAITING_BYTES = 32 * 1024 * 1024
_PLACE_WAIT_SECONDS = 0.1  # 앞 번호를 기다리며 정지를 확인하는 간격(초)


class SegmentTarget(Protocol):
    """받기 루프가 본문을 넘기는 자리. ``with``로 쓴다."""

    def __enter__(self) -> Self: ...

    def __exit__(self, *_exc: object) -> None: ...

    def write(self, chunk: bytes) -> float:
        """조각을 이어 쓰고, 앞 번호를 기다린 시간(초)을 돌려준다."""
        ...

    def finish(self, size: int) -> bool:
        """본문의 구조를 확인하고 받은 것으로 적는다. 정지해서 끝내지 못했으면 거짓이다."""
        ...


class FileTarget:
    """임시 폴더의 파일 하나에 받는다."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._file: BinaryIO | None = None

    def __enter__(self) -> Self:
        self._file = open(self._path, "wb")
        return self

    def __exit__(self, *_exc: object) -> None:
        self._file.close()

    def write(self, chunk: bytes) -> float:
        """조각을 이어 쓴다. 기다리지 않는다."""
        self._file.write(chunk)
        return 0.0

    def finish(self, size: int) -> bool:
        """파일을 닫고 구조를 확인한다.

        Raises:
            TruncatedSegmentError: 본문이 온전하지 않은 경우
        """
        self._file.close()
        with open(self._path, "rb") as f:
            integrity.check_fmp4_media_segment(f, size)
        return True


class SlotBoard:
    """다운로드 하나의 자리들이 함께 쓰는 상태 — 자리가 정해진 번호 · 기다리는 작업자 · 메모리."""

    def __init__(
        self,
        file: SegmentFile,
        spill_path: Callable[[int], str],
        stopped: Callable[[], bool],
        now: Callable[[], float],
        limit: int,
    ) -> None:
        """
        Args:
            file: 번호순 자리로 받는 파일
            spill_path: 자리에 바로 쓸 수 없는 세그먼트를 둘 파일의 경로. 폴더는 여기서 만든다
            stopped: 다운로드가 정지했는지
            now: 단조 시계(초)
            limit: 앞 번호를 기다리는 본문을 메모리에 두는 상한(바이트). 0이면 두지 않는다
        """
        self.file = file
        self.spill_path = spill_path
        self.stopped = stopped
        self.now = now
        self.placed: set[int] = set()  # 자리가 정해진 번호 — 다시 받아도 뒤 번호를 막지 않는다
        self.moved: set[int] = set()  # 자리보다 길어 따로 둔 번호
        self.waiting: set[int] = set()  # 앞 번호를 기다리느라 받지 않는 작업자의 슬롯
        self.peak = 0  # 메모리에 둔 본문의 최댓값(바이트)
        self._limit = limit
        self._held = 0
        self._lock = threading.Lock()

    def hold(self, size: int) -> bool:
        """본문 size바이트를 메모리에 둘 몫을 얻는다. 상한을 넘으면 거짓이다."""
        with self._lock:
            if self._held + size > self._limit:
                return False
            self._held += size
            self.peak = max(self.peak, self._held)
            return True

    def drop(self, size: int) -> None:
        """``hold``로 얻은 몫을 돌려준다."""
        with self._lock:
            self._held -= size


class SlotTarget:
    """번호순 자리 하나에 받는다.

    자리는 응답이 알린 길이로 정한다. 길이를 모르는 응답과 이미 정한 자리보다 긴 응답은 따로 둔
    파일에 받는다. 앞의 것은 다 받은 뒤 자리로 옮기고, 뒤의 것은 그대로 두었다가 완성할 때 읽는다.
    """

    def __init__(self, board: SlotBoard, index: int, length: int | None, part_num: int) -> None:
        """
        Args:
            index: 세그먼트의 번호(0부터)
            length: 응답이 알린 본문의 길이(바이트). 모르면 None
            part_num: 받는 작업자의 슬롯
        """
        self._board = board
        self._index = index
        self._length = length
        self._part_num = part_num
        self._writer: SlotWriter | None = None
        self._spill: BinaryIO | None = None
        self._chunks: list[bytes] = []  # 자리를 기다리며 메모리에 둔 본문
        self._held = 0  # _chunks의 크기(바이트)
        self._received = 0

    def __enter__(self) -> Self:
        if self._length == 0:
            raise integrity.TruncatedSegmentError(f"세그먼트 {self._index}: 본문이 비어 있다")
        if self._length is None:
            self._open_spill()
        else:
            self._place(0)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._release()
        for opened in (self._writer, self._spill):
            if opened is not None:
                opened.close()

    def write(self, chunk: bytes) -> float:
        """조각을 이어 쓴다. 앞 번호의 자리가 없으면 메모리에 두고, 상한을 넘으면 기다린다.

        정지했으면 쓰지 않고 돌아온다. 부르는 쪽이 다음 조각 전에 정지를 확인한다.

        Raises:
            TruncatedSegmentError: 본문이 응답이 알린 길이보다 긴 경우
            OSError: 파일을 쓰지 못한 경우
        """
        self._received += len(chunk)
        if self._length is not None and self._received > self._length:
            raise integrity.TruncatedSegmentError(
                f"세그먼트 {self._index}: Content-Length {self._length}보다 본문이 길다"
            )
        waited = 0.0
        if not self._settled and not self._place(0):
            if self._board.hold(len(chunk)):
                self._held += len(chunk)
                self._chunks.append(chunk)
                return 0.0
            waited = self._wait()
        if self._settled:
            self._sink.write(chunk)
        return waited

    def finish(self, size: int) -> bool:
        """구조를 확인하고 받은 세그먼트로 적는다. 자리가 없으면 정해질 때까지 기다린다.

        Raises:
            TruncatedSegmentError: 본문이 온전하지 않은 경우
            OSError: 파일을 쓰지 못한 경우
        """
        if not self._settled:
            self._wait()
            if not self._settled:
                return False
        if self._spill is not None:
            return self._finish_spill(size)
        with self._board.file.open_segment(self._index) as f:
            integrity.check_fmp4_media_segment(f, size)
        self._writer.finish()
        self._board.moved.discard(self._index)
        return True

    # ---------------------------------------------------------------- 내부

    @property
    def _settled(self) -> bool:
        """본문을 쓸 파일이 정해졌는지."""
        return self._writer is not None or self._spill is not None

    @property
    def _sink(self) -> SlotWriter | BinaryIO:
        return self._writer if self._writer is not None else self._spill

    def _place(self, timeout: float) -> bool:
        """자리를 정하고 메모리에 둔 본문을 쓴다. 앞 번호의 자리가 아직 없으면 거짓이다."""
        try:
            self._writer = self._board.file.place(self._index, self._length, timeout)
        except SlotTooSmallError:
            self._open_spill()
        if not self._settled:
            return False
        self._board.placed.add(self._index)
        for chunk in self._chunks:
            self._sink.write(chunk)
        self._release()
        return True

    def _wait(self) -> float:
        """자리가 정해지거나 정지할 때까지 기다리고, 기다린 시간(초)을 돌려준다."""
        board = self._board
        started = board.now()
        board.waiting.add(self._part_num)
        try:
            while not board.stopped() and not self._place(_PLACE_WAIT_SECONDS):
                pass
        finally:
            board.waiting.discard(self._part_num)
        return board.now() - started

    def _release(self) -> None:
        self._board.drop(self._held)
        self._chunks, self._held = [], 0

    def _open_spill(self) -> None:
        path = self._board.spill_path(self._index)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._spill = open(path, "wb")

    def _finish_spill(self, size: int) -> bool:
        """따로 둔 파일을 확인하고, 길이를 몰라 따로 받은 것이면 자리로 옮긴다."""
        self._spill.close()
        path = self._board.spill_path(self._index)
        with open(path, "rb") as f:
            integrity.check_fmp4_media_segment(f, size)
        if self._length is not None:
            self._board.moved.add(self._index)
            return True
        self._length = size
        board = self._board
        board.waiting.add(self._part_num)
        try:
            while self._writer is None:
                if board.stopped():
                    return False
                self._writer = board.file.place(self._index, size, _PLACE_WAIT_SECONDS)
        except SlotTooSmallError:
            board.moved.add(self._index)
            return True
        finally:
            board.waiting.discard(self._part_num)
        board.placed.add(self._index)
        for chunk in read_in_chunks(path):
            self._writer.write(chunk)
        self._writer.finish()
        board.moved.discard(self._index)
        os.remove(path)
        return True
