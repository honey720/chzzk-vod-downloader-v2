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
    return {
        "rss": info.resident_size,
        "phys": info.phys_footprint,
        "internal": info.internal,
        "compressed": info.compressed,
    }


def _relief() -> None:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    libc.malloc_zone_pressure_relief.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.malloc_zone_pressure_relief.restype = ctypes.c_size_t
    libc.malloc_zone_pressure_relief(None, 0)


@pytest.mark.parametrize("relief", [True, False])
def test_probe_rss_and_phys_footprint(relief: bool) -> None:
    """진단 — macOS에서 늘어난 값을 표로 내려고 일부러 실패한다."""
    if sys.platform != "darwin":
        return
    rows = []
    for _ in range(ROUNDS):
        if relief:
            _relief()
        before = _vm_info()
        held = bytearray(b"\x01") * (128 * MB)
        after = _vm_info()
        rows.append(
            " ".join(
                f"{key}={before[key] / MB:.1f}->{after[key] / MB:.1f}(+{(after[key] - before[key]) / MB:.1f})"
                for key in before
            )
        )
        assert len(held) == 128 * MB
        del held
    pytest.fail("PROBE relief=%s\n" % relief + "\n".join(rows))
