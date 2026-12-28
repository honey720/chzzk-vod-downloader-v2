"""번호순 자리 테스트의 합성 세그먼트와 파일 확인 도구 (#190).

제품 코드를 쓰지 않는다. 세그먼트는 실제 다시보기와 같은 상자 차례이고, 상자의 본문은 번호로 정한
의사 난수다. 재생할 수 있는 영상은 아니다.
"""

import random
import struct
from pathlib import Path

EVENT = b"broadcast-server-time"  # emsg 본문에 넣는 표식 — 파일에 남으면 안 된다
TIMES = 0xE1234567  # 초기화 세그먼트의 만든 시각 · 고친 시각


def box(kind: bytes, payload: bytes, *, wide: bool = False) -> bytes:
    """상자 하나. wide면 크기를 8바이트 칸에 적는다."""
    if wide:
        return struct.pack(">I4sQ", 1, kind, 16 + len(payload)) + payload
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def init_segment(seed: int = 0, version: int = 0) -> bytes:
    """ftyp · moov로 된 초기화 세그먼트. 시각 칸 셋(mvhd · tkhd · mdhd)이 ``TIMES``다."""
    times = struct.pack(">II" if version == 0 else ">QQ", TIMES, TIMES)
    timed = bytes([version, 0, 0, 0]) + times + bytes([seed + 1]) * 24
    mdia = box(b"mdia", box(b"mdhd", timed) + box(b"hdlr", bytes([seed]) * 16))
    trak = box(b"trak", box(b"tkhd", timed) + mdia)
    return box(b"ftyp", b"iso6") + box(b"moov", box(b"mvhd", timed) + trak)


def segment(index: int, *, event: bytes = EVENT) -> bytes:
    """styp · (moof · mdat · emsg) 둘. 길이는 번호마다 다르다."""
    rng = random.Random(index)
    out = box(b"styp", b"msdh")
    for _ in range(2):
        out += box(b"moof", rng.randbytes(120))
        out += box(b"mdat", rng.randbytes(rng.randrange(3_000, 9_000)))
        out += box(b"emsg", event)
    return out


def erased(index: int) -> bytes:
    """파일에 놓여야 하는 세그먼트 — emsg의 본문만 0이다."""
    return segment(index, event=bytes(len(EVENT)))


def moov_box(size: int) -> bytes:
    """크기가 size인 moov 상자. 본문은 의사 난수다."""
    return box(b"moov", random.Random(size).randbytes(size - 8))


def top_level(path: Path) -> list[tuple[bytes, int, int]]:
    """파일의 최상위 상자를 (종류, 시작, 끝)으로 읽는다. 크기가 맞지 않는 상자에서 멈춘다."""
    data = path.read_bytes()
    found, at = [], 0
    while at + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, at)
        if size == 1:
            if at + 16 > len(data):
                break
            size = struct.unpack_from(">Q", data, at + 8)[0]
        if size < 8 or at + size > len(data):
            break
        found.append((kind, at, at + size))
        at += size
    return found
