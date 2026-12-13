"""앱 스타일 객체의 파이썬 참조가 프로세스 수명 동안 남는지 잰다 (#243)."""

import gc
import weakref
from collections.abc import Iterator

import pytest
from PySide6.QtWidgets import QApplication, QStyleFactory

import app.theme as theme
from tests.app.gui.card_helpers import hold_style


@pytest.fixture
def restore_app_style(qapp: QApplication) -> Iterator[None]:
    """테스트가 바꾼 앱 스타일을 끝나면 원래 스타일 종류로 되돌린다."""
    before = qapp.style().name()
    yield
    qapp.setStyle(hold_style(QStyleFactory.create(before)))


def test_built_style_survives_gc_without_caller_reference(qapp) -> None:
    """build_style() 결과는 부른 쪽이 참조를 버리고 gc.collect()를 돌려도 살아 있어야 한다.

    build_style() -> 약한 참조만 남기고 지역 참조 삭제 -> gc.collect()
    -> 약한 참조가 같은 객체를 가리킨다
    """
    ref = weakref.ref(theme.build_style())
    gc.collect()

    assert ref() is not None


def test_replaced_app_style_survives_gc(qapp, restore_app_style) -> None:
    """앱 스타일로 건 build_style() 결과는 다른 스타일로 바뀐 뒤 gc.collect()를 돌려도 살아 있어야 한다.

    qapp.setStyle(build_style()) -> 지역 참조 삭제 -> qapp.setStyle(build_style())
    -> gc.collect() -> 앞 객체의 약한 참조가 같은 객체를 가리킨다
    """
    first = theme.build_style()
    qapp.setStyle(first)
    ref = weakref.ref(first)
    del first
    qapp.setStyle(theme.build_style())  # Qt가 앞 스타일의 C++ 객체를 지운다
    gc.collect()

    assert ref() is not None
