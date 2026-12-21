"""conftest의 autorelease pool 훅(`pytest_runtest_protocol`)이 테스트마다 창을 해제하는지 잰다(#674).

훅은 macOS에서만 동작한다. 앞 테스트가 창을 만들고 그 창의 window number(macOS 창 번호)를 적어 두면
(정리는 conftest 정리 픽스처가 한다) 뒤 테스트가 그 번호가 NSWindow 목록 · WindowServer 목록에서
사라졌는지 본다 — 두 테스트는 이 파일 안의 차례대로 돈다. cocoa에서는 프로세스의 창 수를 판정에 쓰지
않는다 — AppKit이 Qt와 상관없이 만드는 창이 측정 사이에 생길 수 있다(#848).
macOS가 아니면 훅이 libobjc를 열지 않고, 두 목록은 늘 비어 있다. macOS offscreen에서는 창을 만들어도
두 목록이 그대로다. cocoa가 아니면 창 번호를 적지 않고 전처럼 두 목록의 창 수를 앞 테스트 전과 비교한다.
"""

import ctypes
import os
import sys
from collections.abc import Callable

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
# NSWindow가 해제된 뒤 macOS 창이 사라지기를 기다리는 상한(ms). 테스트 창 20개는 0.1초 안에
# 사라졌다(#848)
CG_SETTLE_MS = 5000

_before: dict[str, int] = {}  # 앞 테스트가 창을 만들기 전에 잰 창 수 — 뒤 테스트가 쓰는지 확인한다
_created: set[int] = set()  # 앞 테스트가 만든 창의 window number — 뒤 테스트가 사라졌는지 본다


def _on_cocoa() -> bool:
    """이 Qt 앱이 macOS 실제 화면 플랫폼(cocoa)으로 도는지 돌려준다."""
    return sys.platform == "darwin" and QApplication.platformName() == "cocoa"


def _objc_senders() -> tuple[
    ctypes.CDLL,
    Callable[[str], int],
    Callable[..., int],
    Callable[..., int],
    Callable[..., int],
]:
    """libobjc와 selector 함수, 반환형별 `objc_msgSend`(객체 · 정수 · 인덱스 인자)를 돌려준다."""
    objc = ctypes.CDLL(LIBOBJC_PATH)
    objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
    objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    send_object = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(address)
    send_long = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(address)
    send_index = ctypes.CFUNCTYPE(
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong
    )(address)

    def selector(name: str) -> int:
        return objc.sel_registerName(name.encode("ascii"))

    return objc, selector, send_object, send_long, send_index


def _ns_window_numbers() -> set[int]:
    """`[NSApp windows]`에 든 NSWindow의 window number를 돌려준다. macOS가 아니거나 NSApp이 없으면 빈 집합이다."""
    if sys.platform != "darwin":
        return set()
    nsapp = ctypes.c_void_p.in_dll(ctypes.CDLL(APPKIT_PATH), "NSApp").value
    if not nsapp:
        return set()
    objc, selector, send_object, send_long, send_index = _objc_senders()
    # windows가 돌려주는 배열은 autorelease된다 — 세는 동안 만든 것은 여기서 비운다
    pool = objc.objc_autoreleasePoolPush()
    try:
        windows = send_object(nsapp, selector("windows"))
        count = send_long(windows, selector("count"))
        return {
            send_long(
                send_index(windows, selector("objectAtIndex:"), index), selector("windowNumber")
            )
            for index in range(count)
        }
    finally:
        objc.objc_autoreleasePoolPop(pool)


def _cg_window_numbers() -> set[int]:
    """WindowServer가 이 프로세스 몫으로 들고 있는 macOS 창의 window number를 돌려준다. macOS가 아니면 빈 집합이다."""
    if sys.platform != "darwin":
        return set()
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
    number_key = ctypes.c_void_p.in_dll(cg, "kCGWindowNumber").value

    def read_int(entry: int, key: int) -> int | None:
        value = cf.CFDictionaryGetValue(entry, key)
        out = ctypes.c_int64(0)
        if value and cf.CFNumberGetValue(value, CF_NUMBER_SINT64, ctypes.byref(out)):
            return out.value
        return None

    listing = cg.CGWindowListCopyWindowInfo(CG_WINDOW_LIST_OPTION_ALL, 0)
    if not listing:
        return set()
    me = os.getpid()
    numbers: set[int] = set()
    try:
        for index in range(cf.CFArrayGetCount(listing)):
            entry = cf.CFArrayGetValueAtIndex(listing, index)
            number = read_int(entry, number_key)
            if read_int(entry, owner_key) == me and number is not None:
                numbers.add(number)
    finally:
        cf.CFRelease(listing)
    return numbers


def _window_number(widget: QWidget) -> int:
    """최상위 위젯의 NSWindow window number를 돌려준다. cocoa에서 창을 띄운 뒤에만 부른다.

    `winId()`는 cocoa에서 NSView 포인터다 — 그 view의 `window`에 `windowNumber`를 묻는다.
    """
    objc, selector, send_object, send_long, _ = _objc_senders()
    pool = objc.objc_autoreleasePoolPush()
    try:
        ns_window = send_object(int(widget.winId()), selector("window"))
        return send_long(ns_window, selector("windowNumber")) if ns_window else 0
    finally:
        objc.objc_autoreleasePoolPop(pool)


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
    """창 20개를 띄우면 macOS 실제 화면에서만 그 창 번호가 NSWindow · macOS 창 목록에 있어야 한다.

    `WA_DontShowOnScreen` 최상위 창 20개 show(정리는 conftest 정리 픽스처)
    -> cocoa: 서로 다른 window number 20개가 두 목록에 모두 있음
    -> 그 밖: 두 목록의 창 수가 그대로
    """
    _created.clear()
    _before["ns"] = len(_ns_window_numbers())
    _before["cg"] = len(_cg_window_numbers())
    windows = [QWidget() for _ in range(WINDOW_COUNT)]  # 세는 동안 Python이 창을 파괴하지 않게 쥔다
    for window in windows:
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.resize(200, 100)
        window.show()
    qapp.processEvents()

    if _on_cocoa():
        _created.update(_window_number(window) for window in windows)
        assert len(_created) == WINDOW_COUNT
        assert 0 not in _created
        assert _created <= _ns_window_numbers()
        assert _created <= _cg_window_numbers()
    else:
        assert len(_ns_window_numbers()) == _before["ns"]
        assert len(_cg_window_numbers()) == _before["cg"]


def test_autorelease_pool_windows_are_released_after_test(qtbot: QtBot) -> None:
    """앞 테스트가 끝난 뒤 그 테스트가 만든 창 번호가 NSWindow · macOS 창 목록에서 사라져야 한다.

    앞 테스트(`test_autorelease_pool_windows_are_created`) 뒤
    -> cocoa: NSWindow 목록에 그 번호 없음(바로), macOS 창 목록에 그 번호 없음(5초 안)
    -> 그 밖: 두 목록의 창 수 <= 앞 테스트 전 수
    """
    assert _before, "같은 파일의 앞 테스트(창 만들기)가 먼저 돌아야 한다"

    if not _on_cocoa():
        # 창 번호를 적지 않는 플랫폼 — AppKit이 따로 만드는 창이 없어 전처럼 수로 본다
        assert len(_ns_window_numbers()) <= _before["ns"]
        qtbot.waitUntil(lambda: len(_cg_window_numbers()) <= _before["cg"], timeout=CG_SETTLE_MS)
        return
    assert not _created & _ns_window_numbers()
    # NSWindow가 해제된 뒤 WindowServer가 창을 치우기까지 이벤트 처리가 몇 번 더 필요하다
    qtbot.waitUntil(lambda: not _created & _cg_window_numbers(), timeout=CG_SETTLE_MS)
