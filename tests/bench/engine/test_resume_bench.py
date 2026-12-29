"""이어받기 벤치마크 — 받던 파일을 다시 여는 시간과 이어받기 기록 하나의 비용 (#190).

`CVDV2_BENCH=1`일 때만 돈다(`tests/conftest.py`). 네트워크를 쓰지 않는다. 합성 파일은 4MB 세그먼트로 채우고,
마지막 하나는 받지 않은 채 둔다. 다시 여는 시간은 두 번 잰다. 앞의 것은 OS의 파일 캐시를 비운 뒤, 뒤의 것은
바로 이어서 잰 값이다. 캐시를 비우지 못하는 OS에서는 앞의 것을 재지 않는다.

측정값은 junit 속성 `bench`(JSON)로만 내보낸다. 단언은 받은 세그먼트를 모두 찾는다는 조건뿐이다.
"""

import json
import os
import random
import shutil
import sys
import time
from pathlib import Path

import pytest

from core.engine.segment_slots import SegmentFile
from core.models.content import Content, ContentType
from core.models.engine_wire import ResumePointNotice, encode
from core.models.whole_resume import whole_record
from tests.support.slot_media import box, init_segment

pytestmark = pytest.mark.filterwarnings(
    "ignore:record_property is incompatible:pytest.PytestWarning"
)

GB = 1024**3
SEGMENT = 4 * 1024**2  # 세그먼트 하나의 크기(바이트)
ROOM = 1024**2  # moov 자리의 크기(바이트)
SPARE = 2 * GB  # 합성 파일 말고 남겨 둘 여유 공간(바이트)
ROUNDS = 200  # 기록을 만들어 보내는 횟수


def _uncached(path: Path) -> bool:
    """파일의 내용을 OS의 파일 캐시에서 비운다. 방법이 없는 OS면 거짓이다."""
    if sys.platform == "win32":
        import ctypes

        # 캐시를 거치지 않게 열면 Windows가 그 파일의 캐시를 비운다
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x20000000, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            return False
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return True
    if sys.platform == "darwin":
        import fcntl

        # 캐시를 거치지 않고 쓴 사본으로 바꾼다
        copy = path.with_suffix(".copy")
        with open(path, "rb") as source, open(copy, "wb", buffering=0) as target:
            fcntl.fcntl(source, fcntl.F_NOCACHE, 1)
            fcntl.fcntl(target, fcntl.F_NOCACHE, 1)
            shutil.copyfileobj(source, target, SEGMENT)
            os.fsync(target.fileno())
        os.replace(copy, path)
        return True
    with open(path, "rb") as f:
        os.fsync(f.fileno())
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return True


def _timed_reopen(path: Path, received: int) -> float:
    started = time.perf_counter()
    file = SegmentFile.reopen(str(path))
    seconds = time.perf_counter() - started
    assert len(file.received()) == received
    return round(seconds, 3)


@pytest.mark.parametrize("size_gb", [1, 10])
def test_reopen_time(tmp_path: Path, record_property, size_gb: int) -> None:
    """합성 파일을 다시 열면 받은 세그먼트를 모두 찾아야 한다. 걸린 시간을 기록한다."""
    needed = size_gb * GB * (2 if sys.platform == "darwin" else 1) + SPARE  # macOS는 사본을 만든다
    if shutil.disk_usage(tmp_path).free < needed:
        pytest.skip("여유 공간이 모자라다")
    path = tmp_path / "out.cvdpart"
    count = size_gb * GB // SEGMENT
    file = SegmentFile.create(str(path), (init_segment(),), count, ROOM)
    body = box(b"styp", b"msdh") + box(b"mdat", random.Random(0).randbytes(SEGMENT - 20))
    for index in range(count - 1):
        with file.place(index, len(body), 1.0) as writer:
            writer.write(body)
            writer.finish()
    cold = _timed_reopen(path, count - 1) if _uncached(path) else None
    warm = _timed_reopen(path, count - 1)
    path.unlink()
    record_property(
        "bench", json.dumps({"name": f"reopen_{size_gb}gb", "cold_s": cold, "warm_s": warm})
    )


@pytest.mark.parametrize("segments", [2_560, 20_000])
def test_resume_point_cost(tmp_path: Path, record_property, segments: int) -> None:
    """기록 하나를 만들어 통지 줄로 바꾸는 시간과 줄의 길이를 기록한다. 번호가 모두 들어 있어야 한다."""
    path = tmp_path / "out.cvdpart"
    file = SegmentFile.create(str(path), (init_segment(),), segments, ROOM)
    body = box(b"styp", b"msdh") + box(b"mdat", bytes(64))
    for index in range(segments):
        with file.place(index, len(body), 1.0) as writer:
            writer.write(body)
            writer.finish()
    content = Content(
        url="https://example.invalid/video/1",
        content_type=ContentType.CHZZK_VIDEO,
        output_path=str(tmp_path / "out.mp4"),
        download_path=str(tmp_path),
    )
    durations = (4.0,) * segments
    reading = 0.0  # received() 호출 전체의 시간 — 잠금을 놓은 뒤 frozenset을 만드는 시간도 든다
    started = time.perf_counter()
    for _ in range(ROUNDS):
        at = time.perf_counter()
        received = file.received()
        reading += time.perf_counter() - at
        record = whole_record(content, durations, received, str(tmp_path / "temp"))
        line = encode(ResumePointNotice(job="job", attempt=1, seq=1, record=record))
    total = time.perf_counter() - started
    assert len(record.stored) == segments
    record_property(
        "bench",
        json.dumps(
            {
                "name": f"resume_point_{segments}",
                "each_ms": round(total / ROUNDS * 1000, 3),
                "received_ms": round(reading / ROUNDS * 1000, 3),
                "line_bytes": len(line),
            }
        ),
    )
