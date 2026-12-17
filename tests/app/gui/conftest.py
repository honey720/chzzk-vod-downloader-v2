"""GUI 테스트 공통 픽스처."""

import os
from collections.abc import Generator, Iterator

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QWidget

from app.download.child_transport import ENGINE_PROCESS_ENV
from app.viewmodels import download_viewmodel
from app.widgets import tip_bubble
from app.widgets import view as view_module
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


@pytest.fixture(autouse=True)
def _engine_transport_round(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """자식 전송 회차면 제품 뷰모델의 같은 프로세스 전송을 자식 전송의 줄 통로로 바꾼다 (#825).

    경계 테스트를 두 전송으로 각각 돈다(``tests/support/engine_transports.py``). 제품 스위치
    ``CVDV2_ENGINE_PROCESS``는 끈다 — 켜져 있으면 뷰모델이 실제 엔진 프로세스를 띄워 서비스 대역을
    지나친다. 스위치를 재는 테스트는 스스로 다시 켠다. 끝나면 회차가 만든 파이프를 닫는다.
    """
    monkeypatch.delenv(ENGINE_PROCESS_ENV, raising=False)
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
