"""conftest의 autorelease pool 훅(`pytest_runtest_protocol`)이 테스트마다 창을 해제하는지 잰다(#674).

훅은 macOS에서만 동작한다. 앞 테스트가 창을 만들고(정리는 conftest 정리 픽스처가 한다) 뒤 테스트가
그 프로세스의 NSWindow 수 · macOS 창 수를 센다 — 두 테스트는 이 파일 안의 차례대로 돈다.
macOS가 아니면 훅이 libobjc를 열지 않고, 두 수는 늘 0이다. macOS offscreen에서는 창을 만들어도 두 수가 그대로다.
"""

import ctypes
import os
import sys

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

WINDOW_COUNT = 20  # 앞 테스트가 만드는 최상위 창 수
APPKIT_PATH = "/System/Library/Frameworks/AppKit.framework/AppKit"
COREGRAPHICS_PATH = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
COREFOUNDATION_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
LIBOBJC_PATH = "/usr/lib/libobjc.A.dylib"
CG_WINDOW_LIST_OPTION_ALL = 0  # kCGWindowListOptionAll — 화면 밖 창도 센다
CF_NUMBER_SINT64 = 4  # kCFNumberSInt64Type
# NSWindow가 해제된 뒤 macOS 창이 사라지기를 기다리는 상한(ms). 고친 맥 실행에서는 뒤 테스트가
# 끝날 때 이미 0이었다
CG_SETTLE_MS = 5000

_before: dict[str, int] = {}  # 앞 테스트가 창을 만들기 전에 잰 수 — 뒤 테스트가 비교한다


def _on_cocoa() -> bool:
    """이 Qt 앱이 macOS 실제 화면 플랫폼(cocoa)으로 도는지 돌려준다."""
    return sys.platform == "darwin" and QApplication.platformName() == "cocoa"


def _ns_window_count() -> int:
    """`[NSApp windows]`의 살아 있는 NSWindow 수를 돌려준다. macOS가 아니거나 NSApp이 없으면 0이다."""
    if sys.platform != "darwin":
        return 0
    appkit = ctypes.CDLL(APPKIT_PATH)
    objc = ctypes.CDLL(LIBOBJC_PATH)
    nsapp = ctypes.c_void_p.in_dll(appkit, "NSApp").value
    if not nsapp:
        return 0
    objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
    objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send_address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    send_object = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(send_address)
    send_count = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(send_address)
    # windows가 돌려주는 배열은 autorelease된다 — 세는 동안 만든 것은 여기서 비운다
    pool = objc.objc_autoreleasePoolPush()
    try:
        windows = send_object(nsapp, objc.sel_registerName(b"windows"))
        return int(send_count(windows, objc.sel_registerName(b"count")))
    finally:
        objc.objc_autoreleasePoolPop(pool)


def _cg_window_count() -> int:
    """WindowServer가 이 프로세스 몫으로 들고 있는 macOS 창 수를 돌려준다. macOS가 아니면 0이다."""
    if sys.platform != "darwin":
        return 0
    cg = ctypes.CDLL(COREGRAPHICS_PATH)
    cf = ctypes.CDLL(COREFOUNDATION_PATH)
    cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
    cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFDictionaryGetValue.restype = ctypes.c_void_p
    cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFNumberGetValue.restype = ctypes.c_bool
    cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    owner_key = ctypes.c_void_p.in_dll(cg, "kCGWindowOwnerPID").value
    listing = cg.CGWindowListCopyWindowInfo(CG_WINDOW_LIST_OPTION_ALL, 0)
    if not listing:
        return 0
    me = os.getpid()
    count = 0
    try:
        for index in range(cf.CFArrayGetCount(listing)):
            entry = cf.CFArrayGetValueAtIndex(listing, index)
            owner = cf.CFDictionaryGetValue(entry, owner_key)
            pid = ctypes.c_int64(0)
            if owner and cf.CFNumberGetValue(owner, CF_NUMBER_SINT64, ctypes.byref(pid)):
                count += pid.value == me
    finally:
        cf.CFRelease(listing)
    return count


def _conftest_module(config: pytest.Config) -> object:
    """이 세션이 읽은 `tests/conftest.py` 모듈 객체를 돌려준다(다시 import하지 않는다)."""
    for plugin in config.pluginmanager.get_plugins():
        path = getattr(plugin, "__file__", "") or ""
        if path.replace("\\", "/").endswith("tests/conftest.py"):
            return plugin
    raise AssertionError("tests/conftest.py 플러그인을 찾지 못했다")


def test_autorelease_pool_hook_opens_libobjc_only_on_macos(request: pytest.FixtureRequest) -> None:
    """훅이 이 테스트를 감싼 뒤 libobjc가 macOS에서만 열려 있어야 한다.

    macOS -> conftest `_OBJC`가 None이 아님
    그 밖의 OS -> `_OBJC`가 None, `_autorelease_pool()`이 None
    """
    conftest = _conftest_module(request.config)
    if sys.platform == "darwin":
        assert conftest._OBJC is not None
    else:
        assert conftest._OBJC is None
        assert conftest._autorelease_pool() is None


def test_autorelease_pool_windows_are_created(qapp: QApplication) -> None:
    """창 20개를 띄우면 macOS 실제 화면에서만 NSWindow · macOS 창이 20개 이상 늘어야 한다.

    `WA_DontShowOnScreen` 최상위 창 20개 show(정리는 conftest 정리 픽스처)
    -> cocoa: NSWindow · macOS 창이 각각 20개 이상 늘어남, 그 밖: 둘 다 그대로
    """
    _before["ns"] = _ns_window_count()
    _before["cg"] = _cg_window_count()
    windows = [QWidget() for _ in range(WINDOW_COUNT)]  # 세는 동안 Python이 창을 파괴하지 않게 쥔다
    for window in windows:
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.resize(200, 100)
        window.show()
    qapp.processEvents()

    if _on_cocoa():
        assert _ns_window_count() >= _before["ns"] + WINDOW_COUNT
        assert _cg_window_count() >= _before["cg"] + WINDOW_COUNT
    else:
        assert _ns_window_count() == _before["ns"]
        assert _cg_window_count() == _before["cg"]


def test_autorelease_pool_windows_are_released_after_test(qtbot: QtBot) -> None:
    """앞 테스트가 끝난 뒤 NSWindow · macOS 창 수가 앞 테스트 전보다 늘지 않아야 한다.

    앞 테스트(`test_autorelease_pool_windows_are_created`) 뒤
    -> NSWindow 수 <= 앞 테스트 전 수(바로), macOS 창 수 <= 앞 테스트 전 수(5초 안)
    """
    assert _before, "같은 파일의 앞 테스트(창 만들기)가 먼저 돌아야 한다"

    assert _ns_window_count() <= _before["ns"]
    # NSWindow가 해제된 뒤 WindowServer가 창을 치우기까지 이벤트 처리가 몇 번 더 필요하다
    qtbot.waitUntil(lambda: _cg_window_count() <= _before["cg"], timeout=CG_SETTLE_MS)
