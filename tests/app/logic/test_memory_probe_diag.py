"""진단용 임시 테스트 (#796) — macOS에서 RSS와 phys_footprint를 128 MiB 쥐기 전후로 잰다. 머지 전에 지운다."""

import ctypes
import sys

import pytest

MB = 1024 * 1024
ROUNDS = 10  # 128 MiB 쥐기를 되풀이하는 횟수


class _TaskVmInfo(ctypes.Structure):
    """task_vm_info_data_t 앞부분(phys_footprint까지)."""

    _fields_ = [
        ("virtual_size", ctypes.c_uint64),
        ("region_count", ctypes.c_int32),
        ("page_size", ctypes.c_int32),
        ("resident_size", ctypes.c_uint64),
        ("resident_size_peak", ctypes.c_uint64),
        ("device", ctypes.c_uint64),
        ("device_peak", ctypes.c_uint64),
        ("internal", ctypes.c_uint64),
        ("internal_peak", ctypes.c_uint64),
        ("external", ctypes.c_uint64),
        ("external_peak", ctypes.c_uint64),
        ("reusable", ctypes.c_uint64),
        ("reusable_peak", ctypes.c_uint64),
        ("purgeable_volatile_pmap", ctypes.c_uint64),
        ("purgeable_volatile_resident", ctypes.c_uint64),
        ("purgeable_volatile_virtual", ctypes.c_uint64),
        ("compressed", ctypes.c_uint64),
        ("compressed_peak", ctypes.c_uint64),
        ("compressed_lifetime", ctypes.c_uint64),
        ("phys_footprint", ctypes.c_uint64),
    ]


def _vm_info() -> dict[str, int]:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    libc.mach_task_self.restype = ctypes.c_uint32
    libc.task_info.argtypes = [
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    libc.task_info.restype = ctypes.c_int
    info = _TaskVmInfo()
    count = ctypes.c_uint32(ctypes.sizeof(_TaskVmInfo) // 4)
    kr = libc.task_info(libc.mach_task_self(), 22, ctypes.byref(info), ctypes.byref(count))
    assert kr == 0
    assert count.value * 4 >= ctypes.sizeof(_TaskVmInfo)
    try:
        from app.system.process_memory import read_process_memory

        app_rss = read_process_memory().get("RSS", 0)
    except ImportError:
        app_rss = 0
    return {
        "app_rss": app_rss,
        "rss": info.resident_size,
        "phys": info.phys_footprint,
        "internal": info.internal,
        "compressed": info.compressed,
        "reusable": info.reusable,
    }


def _relief() -> None:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    libc.malloc_zone_pressure_relief.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.malloc_zone_pressure_relief.restype = ctypes.c_size_t
    libc.malloc_zone_pressure_relief(None, 0)


def _row(before: dict[str, int], after: dict[str, int]) -> str:
    return " ".join(
        f"{k}={before[k] / MB:.1f}->{after[k] / MB:.1f}(+{(after[k] - before[k]) / MB:.1f})"
        for k in before
    )


def _probe(accumulate: bool, rounds: int) -> list[str]:
    """128 MiB를 rounds번 쥐며 전후 값을 잰다 — accumulate면 놓지 않고 쌓는다."""
    rows = []
    kept = []
    for _ in range(rounds):
        _relief()
        before = _vm_info()
        held = bytearray(b"\x01") * (128 * MB)
        after = _vm_info()
        rows.append(_row(before, after))
        if accumulate:
            kept.append(held)
        del held
    return rows


def test_probe_in_worker_accumulating() -> None:
    """진단 — 같은 worker에서 128 MiB를 놓지 않고 다섯 번 쌓아 쥔다. 값을 내려고 일부러 실패한다."""
    if sys.platform != "darwin":
        return
    pytest.fail("PROBE worker-accumulate\n" + "\n".join(_probe(True, 5)))


@pytest.mark.parametrize("accumulate", [False, True])
def test_probe_in_fresh_process(accumulate: bool) -> None:
    """진단 — 새 파이썬 프로세스에서 128 MiB 쥐기를 다섯 번 잰다. 값을 내려고 일부러 실패한다."""
    if sys.platform != "darwin":
        return
    import subprocess

    out = subprocess.run(
        [sys.executable, __file__, "1" if accumulate else "0"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    pytest.fail(f"PROBE fresh-process accumulate={accumulate}\n{out}")


if __name__ == "__main__":
    print("\n".join(_probe(sys.argv[1] == "1", 5)))


def test_probe_mmap_after_freeing_a_bytearray() -> None:
    """진단 — 128 MiB bytearray를 놓은 직후 익명 mmap 128 MiB를 다섯 번 쥔다. 일부러 실패한다."""
    if sys.platform != "darwin":
        return
    import mmap

    freed = bytearray(b"\x01") * (128 * MB)
    del freed
    rows = []
    for _ in range(5):
        before = _vm_info()
        pages = mmap.mmap(-1, 128 * MB, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
        for offset in range(0, 128 * MB, mmap.PAGESIZE):
            pages[offset] = 1
        after = _vm_info()
        rows.append(_row(before, after))
        pages.close()
    before = _vm_info()
    reused = bytearray(b"\x01") * (128 * MB)
    after = _vm_info()
    rows.append("bytearray " + _row(before, after))
    del reused
    pytest.fail("PROBE mmap-after-free\n" + "\n".join(rows))
