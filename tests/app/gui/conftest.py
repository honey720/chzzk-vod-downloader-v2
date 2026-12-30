"""GUI 테스트 공통 픽스처."""

import gc
import os
import threading
from collections.abc import Generator, Iterator

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from app.download.child_transport import ENGINE_PROCESS_ENV
from app.viewmodels import download_viewmodel
from app.widgets import tip_bubble
from app.widgets import card_list as view_module
from tests.app.gui.mouse_buttons import release_left_by
from tests.app.gui.pointer_moves import PointerMoves
from tests.app.gui.window_off_cursor import (
    WindowOffCursor,
    covering_windows,
    pointer_outside_filtered,
    window_off_cursor_wanted,
)
from tests.support.engine_transports import PipeEngineTransport, child_round, shut_open_pipes

# 프로세스 하나에 하나 — 마지막 자리를 테스트 사이에도 기억한다
_POINTER_MOVES = PointerMoves(QTest.mouseMove)
# native 실행에서 창을 띄우기 전과 키우기 전에 자리를 정하는 도우미 — 프로세스에 하나(센 것은 테스트마다 비운다)
_WINDOW_OFF_CURSOR = WindowOffCursor()


class _NewTopLevelHold:
    """gc가 돌기 직전에 이번 테스트가 만든 최상위 창을 붙잡고, teardown이 모두 끝나면 놓는다 (#853).

    테스트 함수가 끝나면 창 헬퍼가 만든 메인 창(부모 없음 — Python 소유)과 앱 위젯이 순환 참조
    쓰레기가 된다. teardown 정리(`drop_new_top_levels` · 루트 `_destroy_top_level_widgets`)보다 먼저
    gc가 이 쓰레기를 거두면 창 · 레이아웃 · 자식의 C++ 객체가 Qt 소유 차례를 따르지 않고 하나씩
    지워진다. 레이아웃이 지워진 `QWidgetItem`을 들고 있다가 다음 자식이 지워질 때 그 항목을 불러
    프로세스가 끝난다. 정리가 C++를 먼저 지운 뒤에 Python 참조를 놓으면 안전하다.

    창 헬퍼마다 붙잡지 않고 gc 콜백 한 곳에서 붙잡는다 — 창을 만드는 헬퍼가 여러 파일에 흩어져 있어
    새 헬퍼가 빠지지 않게 한다. 부모 없는 QObject에 자식을 단 트리처럼 최상위 창이 아닌 것은 막지
    못한다. gc가 메인 스레드가 아닌 스레드에서 돌면 건너뛴다 — 그 gc는 `_worker_gc_collects_nothing`이
    아무것도 거두지 않게 한다 (#932).

    테스트 함수 본문이 도는 동안은 붙잡지 않는다 — 본문이 객체를 놓고 `gc.collect()`로 지워졌는지
    재는 수명 테스트(`test_thread_handoff.py` 등)에서 붙잡기가 그 객체를 살려 둔다(#854 리뷰).
    본문 안에서 놓은 창을 본문 안의 메인 스레드 gc가 거두는 경우는 이 장치로 막지 않는다.
    """

    def __init__(self) -> None:
        self._before: set[int] = set()  # 테스트 setup 직전에 이미 있던 최상위 창의 id
        self._held: list[QWidget] = []  # 이번 테스트에서 붙잡은 최상위 창
        self._active = False  # setup 훅 시작부터 teardown 훅 끝까지 True
        self._paused = False  # 테스트 함수 본문이 도는 동안 True

    def start(self) -> None:
        """지금 있는 최상위 창을 기준으로 삼고 gc 콜백을 건다."""
        self._before = {id(w) for w in QApplication.topLevelWidgets()}
        self._held.clear()
        self._active = True
        self._paused = False
        if self._on_gc not in gc.callbacks:
            gc.callbacks.append(self._on_gc)

    def stop(self) -> None:
        """gc 콜백을 떼고 붙잡은 창을 놓는다."""
        self._active = False
        if self._on_gc in gc.callbacks:
            gc.callbacks.remove(self._on_gc)
        self._held.clear()

    def pause(self) -> None:
        """테스트 함수 본문 동안 붙잡기를 멈춘다."""
        self._paused = True

    def resume(self) -> None:
        """테스트 함수가 끝나면 붙잡기를 다시 켠다."""
        self._paused = False

    def _on_gc(self, phase: str, info: dict[str, int]) -> None:
        if phase != "start" or not self._active or self._paused:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        for widget in QApplication.topLevelWidgets():
            if id(widget) not in self._before and not any(widget is h for h in self._held):
                self._held.append(widget)


# 프로세스 하나에 하나 — 테스트마다 setup 훅에서 시작하고 teardown 훅 끝에서 멈춘다
_NEW_TOP_LEVEL_HOLD = _NewTopLevelHold()


def _skip_worker_gc(phase: str, info: dict[str, int]) -> None:
    """워커 스레드에서 도는 gc 동안 모든 객체를 수집 대상에서 뺐다가 되돌리는 gc 콜백이다 (#932)."""
    if threading.current_thread() is threading.main_thread():
        return
    if phase == "start":
        gc.freeze()
    else:
        gc.unfreeze()


@pytest.fixture(scope="session", autouse=True)
def _worker_gc_collects_nothing() -> Iterator[None]:
    """워커 스레드에서 도는 gc가 아무것도 거두지 않게 한다 (#932).

    gc는 객체를 할당한 스레드에서 돈다. 테스트가 놓은 메인 창을 워커 스레드의 gc가 거두면 창의 C++
    객체가 그 스레드에서 지워지고, 그동안 메인 스레드의 정리가 같은 창을 닫다가 프로세스가 끝난다.
    남은 쓰레기는 다음 메인 스레드 gc가 거둔다 — Qt를 쓰는 테스트는 정리 끝에 `gc.collect()`를 부른다.

    창을 붙잡지 않고 `gc.freeze()`를 쓴다 — 워커 스레드에서 Qt를 부르지 않고, 참조를 더하지 않아 본문의
    수명 테스트에 영향이 없다. 그래서 테스트 본문이 도는 동안에도 쉬지 않는다. 콜백은 세션 동안 걸어
    둔다 — 테스트마다 떼면 워커의 gc 도중에 떼어져 `gc.unfreeze()`가 빠질 수 있다.
    """
    gc.callbacks.append(_skip_worker_gc)
    yield
    gc.callbacks.remove(_skip_worker_gc)
    gc.unfreeze()  # 워커의 gc 도중에 떼었으면 끝 콜백이 불리지 않는다


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, object, object]:
    """픽스처를 세우기 전에 최상위 창 붙잡기를 시작한다 (#853)."""
    _NEW_TOP_LEVEL_HOLD.start()
    return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> Generator[None, object, object]:
    """테스트 함수 본문 동안 최상위 창 붙잡기를 멈추고, 함수가 끝나면 다시 켠다 (#853)."""
    _NEW_TOP_LEVEL_HOLD.pause()
    try:
        return (yield)
    finally:
        _NEW_TOP_LEVEL_HOLD.resume()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, object, object]:
    """모든 픽스처 정리가 끝난 뒤 붙잡은 최상위 창을 놓는다 (#853).

    픽스처 teardown이 아니라 훅에서 놓는다 — 루트 conftest의 `_destroy_top_level_widgets`는 이
    폴더의 픽스처보다 늦게 걷히므로, 픽스처에서 놓으면 그 정리보다 앞선다.
    """
    try:
        return (yield)
    finally:
        _NEW_TOP_LEVEL_HOLD.stop()


@pytest.fixture(autouse=True)
def _engine_transport_round(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """자식 전송 회차면 제품 뷰모델의 같은 프로세스 전송을 자식 전송의 줄 통로로 바꾼다 (#825).

    경계 테스트를 두 전송으로 각각 돈다(``tests/support/engine_transports.py``). 제품 스위치
    ``CVDV2_ENGINE_PROCESS``는 ``0``으로 둔다 — 기본이면 뷰모델이 실제 엔진 프로세스를 띄워 서비스
    대역을 지나친다. 스위치를 재는 테스트는 스스로 다시 정한다. 끝나면 회차가 만든 파이프를 닫는다.
    """
    monkeypatch.setenv(ENGINE_PROCESS_ENV, "0")
    if child_round():
        monkeypatch.setattr(download_viewmodel, "InProcessTransport", PipeEngineTransport)
    yield
    shut_open_pipes()


@pytest.fixture(autouse=True)
def _no_tip_fade(monkeypatch: pytest.MonkeyPatch) -> None:
    """말풍선 페이드 시간을 0으로 둔다 — 바로 뜨고 바로 닫힌다(#610).

    말풍선이 뜨고 닫히는 자리 · 글을 재는 테스트는 페이드를 기다리지 않는다. 페이드를 재는 테스트는 스스로
    시간을 다시 건다(`tests/app/gui/test_tip_fade.py`).
    """
    monkeypatch.setattr(tip_bubble, "TIP_FADE_IN_MS", 0)
    monkeypatch.setattr(tip_bubble, "TIP_FADE_OUT_MS", 0)


@pytest.fixture(autouse=True)
def _release_held_mouse_buttons(request: pytest.FixtureRequest) -> Iterator[None]:
    """테스트가 마우스 버튼을 눌린 채 남기면 풀고, 그 테스트를 실패시킨다(#590).

    남은 버튼은 같은 워커에서 뒤에 도는 호버 테스트의 합성 포인터 이동을 끌기로 만든다 — 실패는 그
    뒤 테스트에서 나서 원인을 찾기 어렵다. 그래서 버튼을 남긴 테스트를 그 자리에서 실패시키고, 버튼은
    먼저 풀어 뒤 테스트가 「버튼 없음」에서 시작하게 한다.
    """
    yield
    message = release_left_by(request.node.nodeid)
    if message is not None:
        pytest.fail(message, pytrace=False)


@pytest.fixture(autouse=True)
def _pointer_moves_hover(monkeypatch: pytest.MonkeyPatch) -> None:
    """창 경로 `QTest.mouseMove`가 필요하면 1px 옆 이동을 먼저 하게 한다(#667).

    창의 첫 이동이거나 바로 앞 이동과 화면 좌표가 같으면 hover가 서지 않는다 — 까닭은
    `tests/app/gui/pointer_moves.py`. 테스트 본문은 그대로 `QTest.mouseMove`를 부른다.
    """
    monkeypatch.setattr(QTest, "mouseMove", _POINTER_MOVES)


@pytest.fixture(autouse=True)
def _window_off_cursor(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """native 실행에서 테스트 창을 처음 띄우기 전과 키우기 전에 실제 커서를 덮지 않는 자리로 옮긴다(#667).

    실제 커서 아래에 창이 뜨면 OS가 보내는 Enter로 hover가 커서 아래 위젯으로 옮겨 간다. 커서는 옮기지
    않는다 — 까닭 · 방법과 옮기지 않는 창은 `tests/app/gui/window_off_cursor.py`. `QWidget.show` ·
    `QDialog.open` · `QWidget.resize`를 감싼다. 키울 때 자리가 없던 창은 OS Enter · Leave를 버린다(#681). 테스트가
    정한 자리를 가르려고 `QWidget.move` · `QWidget.setGeometry`도 감싼다. 그 테스트가 옮긴 창 수 · 자리가 없어 못 옮긴 창 수는 junit 속성
    `window_off_cursor_<moved|no_room|grow_moved|grow_no_room>`으로, 커지지만 보지 않은 창 수는
    `window_off_cursor_grow_skipped_<까닭>`으로 남긴다. 키울 때 자리가 없던 창에서는 앱이 포인터 밑 위젯으로 호버를
    다시 맞추지 않게 `widget_under_pointer`도 감싼다 — 테스트가 스스로 갈아 끼운 것이 나중이라 그것이 쓰인다.

    offscreen · CI에서는 아무것도 하지 않는다 — 감싸지도 않고 다른 픽스처도 청하지 않는다.
    """
    if not window_off_cursor_wanted(os.environ):
        yield
        return
    record = request.getfixturevalue("record_property")
    monkeypatch.setattr(QWidget, "show", _WINDOW_OFF_CURSOR.wrap(QWidget.show))
    monkeypatch.setattr(QDialog, "open", _WINDOW_OFF_CURSOR.wrap(QDialog.open))
    monkeypatch.setattr(QWidget, "resize", _WINDOW_OFF_CURSOR.wrap_resize(QWidget.resize))
    monkeypatch.setattr(QWidget, "move", _WINDOW_OFF_CURSOR.wrap_place(QWidget.move))
    monkeypatch.setattr(QWidget, "setGeometry", _WINDOW_OFF_CURSOR.wrap_place(QWidget.setGeometry))
    monkeypatch.setattr(
        view_module,
        "widget_under_pointer",
        pointer_outside_filtered(view_module.widget_under_pointer),
    )
    _WINDOW_OFF_CURSOR.take()
    _WINDOW_OFF_CURSOR.take_skipped()
    yield
    for kind, count in sorted(_WINDOW_OFF_CURSOR.take().items()):
        record(f"window_off_cursor_{kind}", count)
    for why, count in sorted(_WINDOW_OFF_CURSOR.take_skipped().items()):
        record(f"window_off_cursor_grow_skipped_{why}", count)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, object, object]:
    """native 실행에서 본문이 끝난 때(실패 포함) 실제 커서를 덮은 창 수를 junit 속성으로 남긴다.

    픽스처 정리가 창을 닫기 전이어야 해서 픽스처가 아니라 훅에서 센다. 0이면 남기지 않는다.
    """
    try:
        return (yield)
    finally:
        count = covering_windows() if window_off_cursor_wanted(os.environ) else 0
        if count:
            item.user_properties.append(("window_off_cursor_covering_at_end", count))
