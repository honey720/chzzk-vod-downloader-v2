"""워커 스레드에서 도는 gc가 테스트가 놓은 최상위 창을 거두지 않는지 잰다 (#932)."""

import gc
import threading
import weakref
from collections.abc import Iterator

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QWidget

from app.views.main_window import VodDownloader
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels

WORKER_GC_TIMEOUT = 30  # 워커 스레드의 gc를 기다리는 한도(초)


def _collect_in_worker() -> None:
    """워커 스레드에서 gc.collect()를 부르고 끝날 때까지 기다린다."""
    ran: list[bool] = []

    def collect() -> None:
        gc.collect()
        ran.append(True)

    worker = threading.Thread(target=collect, daemon=True)
    worker.start()
    worker.join(WORKER_GC_TIMEOUT)
    assert ran, "전제: 워커 스레드의 gc가 끝났다"


def _dropped_cyclic_window() -> weakref.ref[QWidget]:
    """순환 참조를 가진 부모 없는 창을 만들어 놓고 약한 참조만 돌려준다."""
    window = QWidget()
    window.cycle = window  # 참조 횟수로는 지워지지 않고 gc로만 지워지게 한다
    return weakref.ref(window)


def _alive(ref: weakref.ref[QWidget]) -> bool:
    """약한 참조가 가리키는 창의 Python 객체와 C++ 객체가 모두 남아 있는지 돌려준다."""
    window = ref()
    return window is not None and shiboken6.isValid(window)


@pytest.fixture
def dropped_in_body(qtbot) -> Iterator[list[weakref.ref[QWidget]]]:
    """본문이 놓은 창의 약한 참조를 받아, 본문이 끝난 뒤 워커 스레드의 gc가 돌아도 남는지 단언한다."""
    refs: list[weakref.ref[QWidget]] = []
    yield refs
    assert refs, "전제: 본문이 창을 놓았다"
    _collect_in_worker()
    assert all(_alive(ref) for ref in refs)


def test_worker_gc_in_the_body_leaves_the_window_to_the_main_thread_gc(qtbot) -> None:
    """본문에서 놓은 창은 워커 스레드의 gc 뒤에 남고 메인 스레드의 gc 뒤에 지워져야 한다.

    부모 없는 QWidget · 자기 자신을 가리키는 속성 -> 지역 참조 삭제
    -> 워커에서 gc.collect() -> 창 있음 -> 메인에서 gc.collect() -> 약한 참조가 None
    """
    ref = _dropped_cyclic_window()

    _collect_in_worker()
    alive_after_worker = _alive(ref)
    gc.collect()

    assert alive_after_worker
    assert ref() is None


def test_worker_gc_after_the_body_leaves_the_window(
    dropped_in_body: list[weakref.ref[QWidget]],
) -> None:
    """본문이 놓은 창은 픽스처 정리 중 워커 스레드의 gc가 돌아도 남아야 한다.

    부모 없는 QWidget · 자기 자신을 가리키는 속성 -> 본문 끝
    -> 픽스처 정리에서 워커의 gc.collect() -> 창 있음(`dropped_in_body`가 단언)
    """
    dropped_in_body.append(_dropped_cyclic_window())


def test_worker_gc_leaves_a_dropped_main_window_for_the_cleanup(qtbot) -> None:
    """놓은 메인 창은 워커 스레드의 gc 뒤에 남고, 정리가 닫고 지울 수 있어야 한다.

    VodDownloader 생성 · 표시 -> 지역 참조 삭제 -> 워커에서 gc.collect()
    -> 창 있음 -> drop_new_top_levels · DeferredDelete 처리 -> C++ 객체 없음
    """
    before = snapshot_top_levels()
    window = VodDownloader()
    window.show()
    ref = weakref.ref(window)
    del window

    _collect_in_worker()
    alive_after_worker = _alive(ref)
    drop_new_top_levels(before)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)  # 루트 정리와 같은 단계

    assert alive_after_worker
    assert not _alive(ref)


def test_worker_gc_returns_every_object_to_the_collector(qtbot) -> None:
    """워커 스레드의 gc가 끝나면 수집 대상에서 빠진 객체가 없어야 한다.

    워커에서 gc.collect() -> gc.get_freeze_count() == 0
    """
    _collect_in_worker()

    assert gc.get_freeze_count() == 0
