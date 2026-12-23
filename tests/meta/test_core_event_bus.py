"""core에 이벤트 버스를 두지 않는다는 규칙을 AST로 잰다 (#716).

app ↔ core 통신은 콜백 · 반환값으로만 한다. 이름(``EventBus`` · ``subscribe``)이 아니라 구조로
찾는다. 한 모듈 안에서 다음 둘을 모두 하는 컨테이너가 있으면 이벤트 버스로 본다.

- 등록: 함수가 인자로 받은 값을 컨테이너에 넣는다(``append`` · ``add`` · ``insert`` ·
  ``컨테이너[키] = 값``)
- 발행: 그 컨테이너에서 꺼낸 값을 부른다(``for f in 컨테이너: f(…)`` · ``컨테이너[키](…)``)

콜백 하나를 속성에 두고 부르는 것(``self.on_progress = on_progress``)은 컨테이너가 아니라 잡지
않는다. 등록과 발행이 서로 다른 모듈에 있으면 잡지 못한다.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.meta.import_scan import core_source_files
from tests.support.layers import ROOT_DIR

_ADDING_METHODS = {"append", "add", "insert"}
_READING_METHODS = {"get", "setdefault", "items", "values", "copy", "pop"}
_COPYING_CALLS = {"list", "tuple", "set", "sorted", "reversed", "enumerate"}

type _Function = ast.FunctionDef | ast.AsyncFunctionDef


def _container(node: ast.AST, aliases: dict[str, ast.AST], depth: int = 0) -> str | None:
    """식이 가리키는 컨테이너의 이름 — ``list(self._subs.get(k, ()))`` → ``_subs``. 모르면 None."""
    if depth > 10:  # 서로를 가리키는 지역 변수에서 끝없이 돌지 않는다
        return None
    if isinstance(node, ast.Subscript):
        return _container(node.value, aliases, depth + 1)
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        if node.id in aliases:
            return _container(aliases[node.id], aliases, depth + 1) or node.id
        return node.id
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in _READING_METHODS:
            return _container(node.func.value, aliases, depth + 1)
        if isinstance(node.func, ast.Name) and node.func.id in _COPYING_CALLS and node.args:
            return _container(node.args[0], aliases, depth + 1)
    return None


def _names(node: ast.AST) -> set[str]:
    """식 안의 변수 이름 전부."""
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _parameters(function: _Function) -> set[str]:
    """함수의 인자 이름 — ``self`` · ``cls``는 뺀다."""
    spec = function.args
    every = [*spec.posonlyargs, *spec.args, *spec.kwonlyargs]
    return {arg.arg for arg in every} - {"self", "cls"}


def _aliases(function: _Function) -> dict[str, ast.AST]:
    """지역 변수 → 대입한 식(``subs = self._subs.get(k)``)."""
    return {
        node.targets[0].id: node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    }


def _registered(function: _Function) -> Iterator[str | None]:
    """함수가 인자로 받은 값을 넣는 컨테이너들."""
    parameters = _parameters(function)
    aliases = _aliases(function)
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _ADDING_METHODS
            and any(_names(arg) & parameters for arg in node.args)
        ):
            yield _container(node.func.value, aliases)
        elif isinstance(node, ast.Assign) and _names(node.value) & parameters:
            for target in node.targets:
                if isinstance(target, ast.Subscript):
                    yield _container(target, aliases)


def _called(function: _Function) -> Iterator[tuple[str | None, int]]:
    """함수가 꺼내서 부르는 컨테이너들과 그 줄 번호."""
    aliases = _aliases(function)
    for node in ast.walk(function):
        if isinstance(node, ast.For):
            loops = [(node.target, node.iter)]
            body: list[ast.AST] = list(node.body)
        elif isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp):
            loops = [(g.target, g.iter) for g in node.generators]
            body = [node.elt]
        else:
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    func = aliases.get(func.id, func)
                if isinstance(func, ast.Subscript) or (
                    isinstance(func, ast.Call)
                    and isinstance(func.func, ast.Attribute)
                    and func.func.attr in _READING_METHODS
                ):
                    yield _container(func, aliases), node.lineno
            continue
        calls = [
            inner
            for statement in body
            for inner in ast.walk(statement)
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
        ]
        for target, source in loops:
            for call in calls:
                if call.func.id in _names(target):
                    yield _container(source, aliases), call.lineno


def find_buses(source: str) -> list[tuple[str, int]]:
    """모듈 소스에서 등록과 발행을 모두 하는 컨테이너 — (이름, 발행하는 줄 번호)."""
    functions = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    registered = {name for function in functions for name in _registered(function)} - {None}
    return sorted(
        {
            (name, lineno)
            for function in functions
            for name, lineno in _called(function)
            if name in registered
        }
    )


def _where(path: Path) -> str:
    """저장소 기준 경로."""
    return path.resolve().relative_to(ROOT_DIR).as_posix()


def test_core_has_no_event_bus() -> None:
    """core의 모든 모듈은 콜백을 컨테이너에 등록받아 꺼내 부르는 코드가 없어야 한다."""
    files = core_source_files()
    assert files, "core/에서 .py 파일을 찾지 못했다"

    found = [
        f"{_where(path)}:{lineno}: {name}"
        for path in files
        for name, lineno in find_buses(path.read_text(encoding="utf-8"))
    ]

    assert not found, "core에 이벤트 버스를 두지 않는다 — 콜백 인자로 받을 것:\n" + "\n".join(found)


_LIST_BUS = """
class Hub:
    def on(self, handler):
        self._all.append(handler)

    def tell(self, event):
        for handler in list(self._all):
            handler(event)
"""
_KEYED_BUS = """
class Hub:
    def on(self, kind, handler):
        self._by_kind.setdefault(kind, []).append(handler)

    def tell(self, kind, event):
        targets = self._by_kind.get(kind, ())
        [target(event) for target in targets]
"""
_TABLE_BUS = """
_table = {}

def on(kind, handler):
    _table[kind] = handler

def tell(kind, event):
    _table[kind](event)
"""
_SINGLE_CALLBACK = """
class Engine:
    def __init__(self, on_progress):
        self.on_progress = on_progress
        self._items = []

    def put(self, item):
        self._items.append(item)

    def run(self):
        for item in self._items:
            self.on_progress(item)
"""


@pytest.mark.parametrize(
    ("source", "names"),
    [
        pytest.param(_LIST_BUS, ["_all"], id="list"),
        pytest.param(_KEYED_BUS, ["_by_kind"], id="keyed"),
        pytest.param(_TABLE_BUS, ["_table"], id="table"),
        pytest.param(_SINGLE_CALLBACK, [], id="single-callback"),
    ],
)
def test_bus_scan_tells_a_bus_from_a_single_callback(source: str, names: list[str]) -> None:
    """스캔 대상이 버스 꼴 셋이면 그 컨테이너를, 콜백 하나를 부르는 꼴이면 빈 목록을 내야 한다."""
    assert [name for name, _lineno in find_buses(source)] == names
