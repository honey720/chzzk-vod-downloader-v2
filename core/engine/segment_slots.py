"""fMP4 세그먼트를 파일 하나에 번호순 자리로 받고, 옮기지 않고 mp4로 완성한다 (#190).

파일의 모양은 받는 동안에도 완성한 뒤에도 같다::

    [ftyp][free: moov 자리][mdat 머리][자리][자리]…    자리 = [자리 머리][세그먼트]

- **자리는 번호순이다.** 도착한 순서로 놓으면 Windows와 macOS의 OS 디코더가 프레임을 빠뜨리거나
  소리를 풀지 못한다. 그래서 앞 번호의 자리가 정해진 뒤에 뒤 번호의 자리를 정한다. 본문은 여러
  스레드가 동시에 쓴다
- **자리 머리**는 ``free`` 상자 모양이다. 번호 · 자리의 크기는 한 번만 쓰고, 받은 상태(길이 · 본문의
  crc32)는 따로 고쳐 쓴다. 파일만 다시 읽어도 온전히 받은 세그먼트를 가려낼 수 있고, 상태를 쓰다
  끝나도 뒤 번호를 찾을 수 있다. 영상을 알아볼 수 있는 값은 적지 않는다
- **완성**은 세그먼트 전체를 mdat 상자 하나로 덮고 앞자리에 moov를 쓴다. moov의 머리 8바이트를
  맨 나중에 쓴다. 그 전에 프로세스가 끝나면 앞자리는 ``free``로 남는다
- **방송 시각**은 남기지 않는다. 세그먼트의 ``emsg`` 본문과 초기화 세그먼트의 만든 시각 · 고친
  시각은 0으로 바꿔 쓴다. ffmpeg로 옮겨 담은 파일에도 없는 값이다

fsync는 하지 않는다. 전원이 끊겨 본문이 디스크에 닿지 못한 세그먼트는 다시 열 때 crc32로 찾는다.

moov의 bytes는 부르는 쪽이 만든다. 이 모듈은 요청 · 재시도 · 이름 바꾸기도 하지 않는다.
"""

import io
import os
import struct
import sys
import threading
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import BinaryIO, NamedTuple, Self

from core.engine.integrity import TruncatedSegmentError
from core.utils.stop import check_stop

_FTYP = struct.pack(">I4s4sI", 32, b"ftyp", b"isom", 0x200) + b"isomiso2avc1mp41"

_BOX = struct.Struct(">I4s")  # 상자의 크기 · 종류
_WIDE_BOX = struct.Struct(">I4sQ")  # 크기 칸이 1이면 뒤의 8바이트가 실제 크기다

_MAGIC = b"CVDSLOT1"
# 자리 머리 = _SLOT · 그 crc32(4바이트) · _STATE · 그 crc32(4바이트)
# _SLOT: 상자 크기 · "free" · _MAGIC · 종류 · 번호 · 초기화 세그먼트 수 · 세그먼트 수 · 자리의 크기
_SLOT = struct.Struct(">I4s8s4sIIIQ")
_STATE = struct.Struct(">IQI")  # 끝났는지 · 본문 길이 · 본문 crc32. 받기 전에는 모두 0이다
_STATE_AT = _SLOT.size + 4  # 자리 머리 안에서 _STATE가 시작하는 위치
_SLOT_BYTES = _STATE_AT + _STATE.size + 4

_INIT, _MEDIA = b"init", b"medi"  # 자리의 종류

_SCAN_BYTES = 1024 * 1024  # 1MB — 다시 열 때 본문을 읽는 단위
_ERASE_BYTES = 1024 * 1024  # 1MB — 남은 옛 본문을 0으로 덮는 단위

# moov 자리의 어림에 쓰는 값
_AUDIO_SAMPLES_PER_SECOND = 48_000 / 1_024  # 48kHz AAC
_VIDEO_SAMPLE_BYTES = 4 + 8 + 8  # stsz · stts · ctts — 샘플마다 줄이 새로 생길 때
_AUDIO_SAMPLE_BYTES = 4 + 8  # stsz · stts
_CHUNK_BYTES = 12 + 8  # stsc · co64
_SYNC_BYTES = 4  # stss
_RUNS_PER_SEGMENT = 3  # 세그먼트 하나의 moof 수 — 실제 다시보기에서 본 최댓값(#190)
_FIXED_BYTES = 64 * 1024  # 64KB — 표가 아닌 상자와 어림의 여유


class SegmentFileError(Exception):
    """파일을 이어 쓸 수 없을 때 — 이 모듈이 만든 파일이 아니거나 앞부분이 손상됐다."""


class SlotTooSmallError(Exception):
    """다시 받은 세그먼트가 이미 정한 자리보다 길 때.

    자리는 옮기지 않는다. 뒤 번호가 바로 뒤에 놓여 있어, 옮기면 번호순이 깨진다.
    """

    def __init__(self, index: int, length: int, capacity: int) -> None:
        super().__init__(f"세그먼트 {index}: {length}바이트인데 자리는 {capacity}바이트다")
        self.index = index
        self.length = length
        self.capacity = capacity


def moov_room(seconds: float, segments: int, frame_rate: float) -> int:
    """moov를 쓰려고 파일 앞에 비워 둘 크기(바이트)를 어림한다.

    표의 줄이 샘플마다 새로 생기는 경우로 센다. 그래도 모자라면 ``SegmentFile.complete``가 moov를
    파일 끝에 쓰므로, 넘친다고 실패하지는 않는다.

    Args:
        seconds: 재생 목록의 길이 — #EXTINF의 합(초)
        segments: 재생 목록의 세그먼트 수
        frame_rate: 영상의 초당 프레임 수
    """
    video = seconds * frame_rate
    audio = seconds * _AUDIO_SAMPLES_PER_SECOND
    chunks = 2 * (seconds + _RUNS_PER_SEGMENT * segments)  # 두 트랙, 1초에 하나 + moof마다 하나
    return _FIXED_BYTES + int(
        video * _VIDEO_SAMPLE_BYTES
        + audio * _AUDIO_SAMPLE_BYTES
        + chunks * _CHUNK_BYTES
        + (seconds + segments) * _SYNC_BYTES
    )


@dataclass
class _Slot:
    """파일 안의 자리 하나."""

    offset: int  # 본문이 시작하는 위치
    capacity: int  # 처음 정한 크기(바이트). 바뀌지 않는다
    size: int  # 지금 담는 본문의 길이(바이트)
    crc: int = 0
    done: bool = False  # 본문을 다 쓰고 crc32까지 적었는지

    @property
    def end(self) -> int:
        """다음 자리 머리가 시작하는 위치."""
        return self.offset + self.capacity


class _Totals(NamedTuple):
    """파일이 담을 초기화 세그먼트와 세그먼트의 수 — 자리 머리마다 적는다."""

    inits: int
    segments: int


class SegmentFile:
    """세그먼트를 번호순 자리로 받는 파일 하나.

    ``create``나 ``reopen``으로 만든다. ``place``와 거기서 받은 ``SlotWriter``는 여러 스레드에서
    동시에 쓴다. 락은 자리 목록을 읽고 바꿀 때만 쥐고, 파일을 읽고 쓰는 동안에는 쥐지 않는다.

    한 파일을 쓰는 객체는 하나여야 한다. 같은 경로에 새로 만들거나 다시 열기 전에, 부르는 쪽이 앞
    객체를 더 쓰지 않게 한다.
    """

    def __init__(self, path: str, room: int, totals: _Totals) -> None:
        """직접 부르지 않는다 — ``create`` · ``reopen``이 부른다."""
        self.path = path
        self.inits: tuple[bytes, ...] = ()  # 만든 시각을 지운 초기화 세그먼트들
        self._room = room  # moov 자리의 크기(바이트)
        self._totals = totals
        self._slots: list[_Slot] = []  # 자리가 정해진 세그먼트 — 0번부터 빈 번호 없이
        self._end = room + len(_FTYP) + _WIDE_BOX.size  # 다음 자리 머리가 놓일 위치
        self._writing: set[int] = set()  # 지금 쓰고 있는 번호
        self._completing = False  # 완성하는 중인지 — 그동안에는 자리를 내주지 않는다
        self._changed = threading.Condition()

    # ---------------------------------------------------------------- 만들기 · 다시 열기

    @classmethod
    def create(cls, path: str, inits: Sequence[bytes], segments: int, room: int) -> Self:
        """새 파일을 만들고 초기화 세그먼트를 적는다. 같은 이름의 파일은 덮어쓴다.

        파일의 맨 앞(``ftyp``)을 마지막에 쓴다. 만드는 도중에 끝난 파일은 ``reopen``이 거부한다.

        Args:
            path: 파일의 경로
            inits: 초기화 세그먼트들. 하나 이상이다
            segments: 받을 세그먼트의 수. 번호는 0부터다
            room: moov 자리의 크기(바이트) — ``moov_room``의 결과

        Raises:
            OSError: 파일을 쓰지 못한 경우
        """
        if not inits or segments < 1 or room < _BOX.size:
            raise ValueError("초기화 세그먼트 · 세그먼트 수 · moov 자리가 있어야 한다")
        file = cls(path, room, _Totals(len(inits), segments))
        file.inits = tuple(_without_times(init) for init in inits)
        with open(path, "wb", buffering=0) as f:
            _write_at(f, len(_FTYP), _BOX.pack(room, b"free"))
            _write_at(f, file._mdat_at, _WIDE_BOX.pack(1, b"mdat", 0))
            for number, init in enumerate(file.inits):
                slot = _Slot(file._end + _SLOT_BYTES, len(init), len(init), zlib.crc32(init), True)
                head = _slot_head(_INIT, number, file._totals, slot.capacity)
                _write_at(f, file._end, head + _slot_state(slot) + init)
                file._end = slot.end
            _write_at(f, 0, _FTYP)
        return file

    @classmethod
    def reopen(cls, path: str) -> Self:
        """있는 파일을 읽어 온전히 받은 세그먼트를 가려낸다. 파일을 바꾸지 않는다.

        본문을 모두 읽어 crc32를 확인하므로 파일 크기만큼 시간이 든다. 잘렸거나 0으로 바뀐 것,
        쓰다 만 것은 받지 않은 것이 된다. 그 자리는 남아 있어 ``place``로 다시 받는다. 완성하는
        도중에 끝난 파일도, 완성한 파일도 열 수 있다.

        Raises:
            SegmentFileError: 이 모듈이 만든 파일이 아니거나 초기화 세그먼트가 손상된 경우.
                처음부터 다시 받아야 한다
            StopRequested: 읽는 동안 이 스레드에 걸어 둔 값이 그만두라고 답한 경우
            OSError: 파일을 읽지 못한 경우
        """
        with open(path, "rb") as f:
            at, first = _find_first_slot(f)
            file = cls(path, at - _WIDE_BOX.size - len(_FTYP), first.totals)
            inits = []
            for number in range(file._totals.inits):
                slot = file._scan_slot(f, _INIT, number)
                if slot is None or not slot.done:
                    raise SegmentFileError(f"초기화 세그먼트 {number}번이 손상됐다")
                f.seek(slot.offset)
                inits.append(f.read(slot.size))
            file.inits = tuple(inits)
            while len(file._slots) < file.segments:
                slot = file._scan_slot(f, _MEDIA, len(file._slots))
                if slot is None:
                    break
                file._slots.append(slot)
        return file

    def _scan_slot(self, f: BinaryIO, kind: bytes, index: int) -> _Slot | None:
        """다음 자리를 읽고 그 끝으로 나아간다. 기다리는 번호의 자리가 아니면 None이다."""
        head = _read_slot(f, self._end)
        if head is None or (head.kind, head.index, head.totals) != (kind, index, self._totals):
            return None
        slot = head.slot
        slot.done = slot.done and _body_crc(f, slot) == slot.crc
        self._end = slot.end
        return slot

    # ---------------------------------------------------------------- 받기

    @property
    def segments(self) -> int:
        """이 파일이 담을 세그먼트의 수."""
        return self._totals.segments

    def received(self) -> frozenset[int]:
        """온전히 받은 세그먼트의 번호."""
        return frozenset(self.received_sizes())

    def received_sizes(self) -> dict[int, int]:
        """온전히 받은 세그먼트의 번호 → 본문의 길이(바이트)."""
        with self._changed:
            return {index: slot.size for index, slot in enumerate(self._slots) if slot.done}

    @property
    def placed(self) -> int:
        """자리가 정해진 세그먼트의 수 — 0번부터 이 수 앞까지 빈 번호 없이 정해져 있다."""
        with self._changed:
            return len(self._slots)

    def has_inits(self, inits: Sequence[bytes]) -> bool:
        """받은 초기화 세그먼트들이 이 파일에 적힌 것과 같은지. 지운 시각은 비교하지 않는다."""
        return self.inits == tuple(_without_times(init) for init in inits)

    def place(self, index: int, length: int, timeout: float) -> "SlotWriter | None":
        """세그먼트의 자리를 정하고 쓸 준비를 한다. 응답이 본문의 길이를 알린 뒤에 부른다.

        앞 번호의 자리가 아직 없으면 기다린다. timeout 안에 정해지지 않으면 None이다 — 부르는
        쪽이 정지를 확인하고 다시 부른다. 이미 자리가 있는 번호는 기다리지 않고 같은 자리를 다시
        쓴다. 전에 받은 것은 이때 받지 않은 것이 된다.

        Args:
            index: 세그먼트의 번호(0부터)
            length: 본문의 길이(바이트). 응답이 길이를 알리지 않으면 본문을 다 받은 뒤의 길이
            timeout: 앞 번호를 기다리는 최대 시간(초)

        Raises:
            SlotTooSmallError: 이미 정한 자리보다 긴 경우. 파일은 바뀌지 않는다
            OSError: 파일을 쓰지 못한 경우. 자리가 새로 정해지지 않으므로 다시 부를 수 있다
        """
        if not 0 <= index < self.segments or length < 1:
            raise ValueError(f"세그먼트 {index}번, {length}바이트")
        with self._changed:
            if not self._changed.wait_for(lambda: len(self._slots) >= index, timeout):
                return None
            if self._completing:
                raise ValueError("파일을 완성하고 있다")
            if index in self._writing:
                raise ValueError(f"세그먼트 {index}번을 이미 쓰고 있다")
            new = index == len(self._slots)
            if not new:
                slot = self._slots[index]
                if length > slot.capacity:
                    raise SlotTooSmallError(index, length, slot.capacity)
                slot.size, slot.crc, slot.done = length, 0, False
            else:
                slot = _Slot(self._end + _SLOT_BYTES, length, length)
            self._writing.add(index)
        try:
            writer = SlotWriter(self, index, slot, new=new)
        except BaseException:
            self._release(index)
            raise
        # 자리 머리가 파일에 놓인 뒤에 다음 번호를 보낸다. 다시 열 때 앞에서부터 머리를 따라가므로,
        # 중간에 머리가 없는 자리가 있으면 그 뒤를 찾지 못한다
        with self._changed:
            if new:
                self._slots.append(slot)
                self._end = slot.end
                self._changed.notify_all()
        return writer

    def _release(self, index: int) -> None:
        with self._changed:
            self._writing.discard(index)

    def _finished(self, slot: _Slot) -> None:
        with self._changed:
            slot.done = True

    # ---------------------------------------------------------------- 읽기

    def offset(self, index: int) -> int:
        """세그먼트의 본문이 파일 안에서 시작하는 위치. 자리가 정해진 번호만 묻는다."""
        with self._changed:
            return self._slots[index].offset

    def open_segment(self, index: int) -> io.RawIOBase:
        """세그먼트 하나를 읽기 전용 파일처럼 연다. 위치 0이 본문의 처음이다. 쓴 쪽이 닫는다.

        자리가 정해진 번호면 다 받기 전에도 열 수 있다 — 끝난 것으로 적기 전의 구조 확인에 쓴다.
        """
        with self._changed:
            slot = self._slots[index]
            offset, size = slot.offset, slot.size
        return _SegmentReader(open(self.path, "rb", buffering=0), offset, size)

    # ---------------------------------------------------------------- 완성

    @property
    def _mdat_at(self) -> int:
        """mdat 머리의 위치 — moov 자리의 바로 뒤."""
        return len(_FTYP) + self._room

    def complete(self, moov: bytes) -> None:
        """세그먼트 전체를 mdat로 덮고 moov를 써서 일반 mp4로 만든다. 모두 받은 뒤에 부른다.

        세그먼트는 옮기지 않는다. moov가 앞자리에 들어가지 않으면 파일 끝에 쓴다. 어느 곳에서
        끝나도 ``reopen``한 뒤 다시 부르면 같은 파일이 된다. moov의 머리는 다른 것을 모두 쓴
        뒤에 쓰므로, 앞자리에 moov가 보이면 나머지도 다 쓴 것이다.

        완성하는 동안에는 ``place``가 ValueError를 낸다. moov를 만든 뒤 이것을 부를 때까지 세그먼트를
        다시 받지 않게 하는 것은 부르는 쪽의 몫이다.

        Args:
            moov: moov 상자 하나. 샘플의 위치는 이 파일 안의 위치(``offset``)로 적혀 있어야 한다

        Raises:
            ValueError: 받지 않았거나 쓰고 있는 세그먼트가 있는 경우, moov가 상자 하나가 아닌 경우
            OSError: 파일을 쓰지 못한 경우. 다시 부를 수 있다
        """
        if len(moov) < _BOX.size or _BOX.unpack_from(moov) != (len(moov), b"moov"):
            raise ValueError("moov 상자 하나가 아니다")
        with self._changed:
            missing = self.segments - sum(slot.done for slot in self._slots)
            if missing or self._writing or self._completing:
                raise ValueError(
                    f"받지 않은 세그먼트가 {missing}개, 쓰고 있는 것이 {len(self._writing)}개 있다"
                )
            self._completing = True
        try:
            self._cover(moov)
        finally:
            with self._changed:
                self._completing = False

    def _cover(self, moov: bytes) -> None:
        """mdat와 moov를 쓴다 — ``complete``의 파일 쓰기."""
        front = len(_FTYP)
        left = self._room - len(moov)
        # 남는 자리는 free 상자로 채운다 — 상자 머리보다 작게 남으면 채울 수 없다
        fits = left == 0 or left >= _BOX.size
        with open(self.path, "r+b", buffering=0) as f:
            # 전에 쓴 moov가 있으면 먼저 가린다. 그대로 두고 본문을 바꾸면 섞인 moov가 보인다.
            # 종류를 크기보다 먼저 쓴다 — 크기만 바뀌고 끝나면 크기가 틀린 moov가 남는다
            hidden = _BOX.pack(self._room, b"free")
            _write_at(f, front + 4, hidden[4:])
            _write_at(f, front, hidden[:4])
            f.truncate(self._end)  # 전에 끝에 쓰다 만 moov를 버린다
            _write_at(f, self._mdat_at, _WIDE_BOX.pack(1, b"mdat", self._end - self._mdat_at))
            if not fits:
                _write_at(f, self._end, moov)
                return
            rest = _BOX.pack(left, b"free") if left else b""
            _write_at(f, front + _BOX.size, moov[_BOX.size :] + rest)
            _write_at(f, front, moov[: _BOX.size])


class SlotWriter:
    """자리 하나에 본문을 앞에서부터 쓴다. ``SegmentFile.place``가 만들고, 한 스레드가 쓴다.

    ``with``로 쓴다. ``finish`` 없이 끝나면 받지 않은 세그먼트로 남고, 자리는 다시 쓸 수 있다.
    """

    def __init__(self, file: SegmentFile, index: int, slot: _Slot, *, new: bool) -> None:
        """직접 부르지 않는다. new면 자리 머리를 새로 쓰고, 아니면 받은 상태만 지운다."""
        self._file = file
        self._index = index
        self._slot = slot
        self._crc = 0
        self._written = 0
        self._events = _EventEraser()
        self._handle = open(file.path, "r+b", buffering=0)  # 스레드끼리 위치를 나눠 쓰지 않게 따로
        try:
            if new:
                head = _slot_head(_MEDIA, index, file._totals, slot.capacity)
                _write_at(self._handle, slot.offset - _SLOT_BYTES, head + _NOT_RECEIVED)
            else:
                self._write_state(_NOT_RECEIVED)
        except BaseException:
            self._handle.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def write(self, chunk: bytes) -> None:
        """본문을 이어 쓴다. ``emsg``의 본문은 0으로 바꿔 쓴다.

        파일을 쓰지 못하면 닫힌다. 다시 받으려면 ``place``부터 부른다.

        Raises:
            SlotTooSmallError: 본문이 자리를 넘는 경우. 넘는 조각은 쓰지 않는다
            OSError: 파일을 쓰지 못한 경우
        """
        slot, end = self._slot, self._written + len(chunk)
        if end > slot.capacity:
            raise SlotTooSmallError(self._index, end, slot.capacity)
        chunk = self._events.erase(chunk)
        try:
            _write_at(self._handle, slot.offset + self._written, chunk)
        except BaseException:
            self.close()  # 지울 emsg를 이미 지나쳤다 — 같은 조각을 다시 쓰면 지우지 못한다
            raise
        self._crc = zlib.crc32(chunk, self._crc)
        self._written = end

    def finish(self) -> None:
        """본문의 crc32를 적고 받은 세그먼트로 표시한다. 본문을 모두 쓴 뒤에 부른다.

        Raises:
            TruncatedSegmentError: 쓴 양이 ``place``에 알린 길이와 다른 경우
            OSError: 파일을 쓰지 못한 경우
        """
        slot = self._slot
        if self._written != slot.size:
            raise TruncatedSegmentError(
                f"세그먼트 {self._index}: {slot.size}바이트인데 받은 본문은 {self._written}바이트다"
            )
        # 전에 쓰다 만 더 긴 본문의 끝이 산출물에 남지 않게 한다. 자리의 크기는 앞 응답이 알린 값이라
        # 한꺼번에 메모리에 만들지 않는다
        for at in range(slot.size, slot.capacity, _ERASE_BYTES):
            size = min(_ERASE_BYTES, slot.capacity - at)
            _write_at(self._handle, slot.offset + at, bytes(size))
        slot.crc = self._crc
        self._write_state(_slot_state(slot))
        self._file._finished(slot)

    def close(self) -> None:
        """파일을 닫고 자리를 놓는다. 여러 번 불러도 된다."""
        if not self._handle.closed:
            self._handle.close()
            self._file._release(self._index)

    def _write_state(self, data: bytes) -> None:
        """자리 머리의 받은 상태만 고쳐 쓴다."""
        _write_at(self._handle, self._slot.offset - _SLOT_BYTES + _STATE_AT, data)


# ================================================================ 내부


class _SegmentReader(io.RawIOBase):
    """파일의 한 구간을 처음부터 끝까지의 파일처럼 읽는다."""

    def __init__(self, handle: io.FileIO, offset: int, size: int) -> None:
        super().__init__()
        self._handle = handle  # 이 객체가 닫는다
        self._offset = offset
        self._size = size
        self._at = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self._at, os.SEEK_END: self._size}[whence]
        self._at = max(0, base + offset)
        return self._at

    def readinto(self, buffer: memoryview) -> int:
        view = memoryview(buffer)[: max(0, self._size - self._at)]
        self._handle.seek(self._offset + self._at)
        count = self._handle.readinto(view)
        self._at += count
        return count

    def close(self) -> None:
        if not self.closed:
            self._handle.close()
        super().close()


class _EventEraser:
    """차례로 오는 세그먼트의 조각에서 최상위 ``emsg`` 상자의 본문을 0으로 바꾼다.

    ``emsg``에는 방송 서버의 시각이 있다. 상자의 머리는 그대로 두어 크기와 자리가 바뀌지 않는다.
    조각의 경계는 상자의 경계와 상관없으므로 상자의 머리를 모아 가며 따라간다. 구조가 온전한지는
    보지 않는다.
    """

    def __init__(self) -> None:
        self._head = b""  # 모으고 있는 상자 머리
        self._left = 0  # 지금 상자의 남은 본문(바이트)
        self._erasing = False

    def erase(self, chunk: bytes) -> bytes:
        """조각을 돌려준다. 길이는 같다."""
        out = bytearray(chunk)
        at = 0
        while at < len(chunk):
            if self._left:
                step = min(self._left, len(chunk) - at)
                if self._erasing:
                    out[at : at + step] = bytes(step)
                self._left -= step
            else:
                wide = self._head[:4] == b"\0\0\0\1" and len(self._head) >= _BOX.size
                need = _WIDE_BOX.size if wide else _BOX.size
                step = min(need - len(self._head), len(chunk) - at)
                self._head += chunk[at : at + step]
                if len(self._head) == need:
                    self._enter_box()
            at += step
        return bytes(out)

    def _enter_box(self) -> None:
        """모은 머리로 다음 상자의 본문 길이를 정한다. 긴 크기 칸이 더 필요하면 계속 모은다."""
        size, kind = _BOX.unpack_from(self._head)
        if size == 1:
            if len(self._head) < _WIDE_BOX.size:
                return
            size = _WIDE_BOX.unpack(self._head)[2]
        # 크기 0은 "끝까지"다. 머리보다 작은 크기는 손상이다 — 다음 상자를 알 수 없어 끝까지 한
        # 상자로 본다
        self._left = size - len(self._head) if size >= len(self._head) else sys.maxsize
        self._erasing = kind == b"emsg"
        self._head = b""


def _without_times(init: bytes) -> bytes:
    """초기화 세그먼트의 만든 시각 · 고친 시각을 0으로 바꾼다 — 방송 시작 시각이 들어 있다."""
    data = bytearray(init)
    _clear_times(data, 0, len(data))
    return bytes(data)


def _clear_times(data: bytearray, start: int, end: int) -> None:
    for kind, body, stop in _boxes(data, start, end):
        if kind in (b"moov", b"trak", b"mdia"):
            _clear_times(data, body, stop)
        elif kind in (b"mvhd", b"tkhd", b"mdhd") and body < stop:
            times = 16 if data[body] == 1 else 8  # 버전 1은 시각이 8바이트씩이다
            stop = min(body + 4 + times, stop)
            data[body + 4 : stop] = bytes(max(0, stop - body - 4))


def _boxes(data: bytearray, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """상자들을 (종류, 본문 시작, 끝)으로 낸다. 구조가 맞지 않는 곳에서 멈춘다."""
    while start + _BOX.size <= end:
        size, kind = _BOX.unpack_from(data, start)
        body = start + _BOX.size
        if size == 1 and start + _WIDE_BOX.size <= end:
            size = _WIDE_BOX.unpack_from(data, start)[2]
            body = start + _WIDE_BOX.size
        elif size == 0:  # "끝까지"
            size = end - start
        if start + size < body or start + size > end:
            return
        yield kind, body, start + size
        start += size


class _SlotHead(NamedTuple):
    """파일에서 읽은 자리 머리."""

    kind: bytes
    index: int
    totals: _Totals
    slot: _Slot


def _sealed(data: bytes) -> bytes:
    """data의 뒤에 그 crc32를 붙인다."""
    return data + zlib.crc32(data).to_bytes(4, "big")


def _unsealed(data: bytes, layout: struct.Struct) -> tuple | None:
    """``_sealed``로 쓴 값을 푼다. 잘렸거나 crc32가 다르면 None이다."""
    body, crc = data[: layout.size], data[layout.size : layout.size + 4]
    if len(crc) < 4 or zlib.crc32(body) != int.from_bytes(crc, "big"):
        return None
    return layout.unpack(body)


def _slot_head(kind: bytes, index: int, totals: _Totals, capacity: int) -> bytes:
    """자리 머리에서 바뀌지 않는 부분."""
    return _sealed(_SLOT.pack(_SLOT_BYTES, b"free", _MAGIC, kind, index, *totals, capacity))


def _slot_state(slot: _Slot) -> bytes:
    """끝까지 받은 자리의 상태."""
    return _sealed(_STATE.pack(1, slot.size, slot.crc))


_NOT_RECEIVED = _sealed(_STATE.pack(0, 0, 0))  # 받는 중인 자리의 상태


def _read_slot(f: BinaryIO, at: int) -> _SlotHead | None:
    """at 위치의 자리 머리를 읽는다. 자리 머리가 아니거나 손상됐으면 None이다.

    상태만 손상됐으면 받지 않은 자리로 읽는다.
    """
    f.seek(at)
    data = f.read(_SLOT_BYTES)
    fixed = _unsealed(data, _SLOT)
    if fixed is None or fixed[2] != _MAGIC:
        return None
    _, _, _, kind, index, inits, segments, capacity = fixed
    done, size, crc = _unsealed(data[_STATE_AT:], _STATE) or (0, 0, 0)
    slot = _Slot(at + _SLOT_BYTES, capacity, size if done else capacity, crc, bool(done))
    return _SlotHead(kind, index, _Totals(inits, segments), slot)


def _body_crc(f: BinaryIO, slot: _Slot) -> int | None:
    """자리에 담긴 본문의 crc32. 파일이 본문보다 먼저 끝나면 None이다."""
    f.seek(slot.offset)
    crc, left = 0, slot.size
    while left:
        check_stop()  # 큰 파일은 다 읽는 데 오래 걸린다
        chunk = f.read(min(_SCAN_BYTES, left))
        if not chunk:
            return None
        crc = zlib.crc32(chunk, crc)
        left -= len(chunk)
    return crc


def _find_first_slot(f: BinaryIO) -> tuple[int, _SlotHead]:
    """첫 자리의 위치와 머리를 찾는다 — 0번 초기화 세그먼트의 자리다.

    앞자리의 상자를 따라가지 않고 ``_MAGIC``을 찾는다. 앞자리의 상자 머리를 쓰는 도중에 끝난
    파일은 그 크기와 종류를 믿을 수 없다.

    Raises:
        SegmentFileError: 이 모듈이 만든 파일이 아니거나 첫 자리의 머리가 손상된 경우
    """
    if f.read(len(_FTYP)) != _FTYP:
        raise SegmentFileError("파일의 맨 앞이 다르다")
    kept, start = b"", len(_FTYP)  # start는 kept가 시작하는 위치
    while chunk := f.read(_SCAN_BYTES):
        after = f.tell()
        kept += chunk
        found = kept.find(_MAGIC)
        while found >= 0:
            at = start + found - _BOX.size  # 표식은 상자 머리의 바로 뒤에 있다
            head = _read_slot(f, at)
            if head is not None and (head.kind, head.index) == (_INIT, 0):
                return at, head
            found = kept.find(_MAGIC, found + 1)
        kept = kept[-len(_MAGIC) + 1 :]  # 표식이 두 조각에 걸칠 수 있다
        start = after - len(kept)
        f.seek(after)
    raise SegmentFileError("첫 자리의 머리가 없다")


def _write_at(f: io.FileIO, at: int, data: bytes) -> None:
    """at 위치에 모두 쓴다 — 버퍼 없는 파일은 한 번에 다 쓰지 않을 수 있다."""
    f.seek(at)
    view = memoryview(data)
    while view:
        view = view[f.write(view) :]
