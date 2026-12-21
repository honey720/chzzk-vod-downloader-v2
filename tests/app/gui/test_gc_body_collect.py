"""테스트 본문의 gc가 본문에서 놓은 최상위 창을 거두는지 잰다 (#853)."""

import gc
import weakref

from PySide6.QtWidgets import QWidget


def test_body_gc_collects_a_cyclic_top_level_window_the_body_dropped(qtbot) -> None:
    """본문이 순환 참조를 가진 부모 없는 창을 놓고 gc.collect()를 부르면 그 창이 지워져야 한다.

    부모 없는 QWidget · 자기 자신을 가리키는 속성 -> 약한 참조만 남기고 지역 참조 삭제
    -> gc.collect() -> 약한 참조가 None
    """
    window = QWidget()
    window.cycle = window  # 참조 횟수로는 지워지지 않고 gc로만 지워지게 한다
    ref = weakref.ref(window)
    del window

    gc.collect()

    assert ref() is None
