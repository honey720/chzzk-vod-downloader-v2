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
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.meta.import_scan import core_source_files
from tests.support.layers import ROOT_DIR

_ADDING_METHODS = {"append", "add", "insert"}
_READING_METHODS = {"get", "setdefault", "items", "values", "copy", "pop"}
_COPYING_CALLS = {"list", "tuple", "set", "sorted", "reversed", "enumerate"}

type _Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class _Container:
    """컨테이너 하나 — 이름과 주인. 주인이 다르면 이름이 같아도 다른 컨테이너다."""

    name: str
    owner: str | None  # 클래스 · 함수 이름, 모듈 전역이면 빈 문자열, 모르면 None(``다른객체.이름``)

    def same_as(self, other: "_Container") -> bool:
        """같은 컨테이너일 수 있는가 — 주인을 모르는 쪽이 있으면 이름만 본다."""
        return self.name == other.name and (
            None in (self.owner, other.owner) or self.owner == other.owner
        )


class _Scope:
    """함수 하나와 그 함수가 든 클래스 — 지역 변수를 따라가 컨테이너를 찾는다."""

    def __init__(self, function: _Function, class_name: str) -> None:
        self.function = function
        self._class_name = class_name
        # 이름이 같은 함수의 지역 변수를 가르려고 줄 번호를 붙인다
        self._local_owner = f"{function.name}:{function.lineno}"
        spec = function.args
        every = {arg.arg for arg in [*spec.posonlyargs, *spec.args, *spec.kwonlyargs]}
        self.parameters = every - {"self", "cls"}
        # 지역 변수 → 대입한 식(``subs = self._subs.get(k)``) · 도는 식(``for subs in …``)
        self._aliases: dict[str, ast.AST] = {}
        for node in ast.walk(function):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                pairs = [(node.targets[0], node.value)]
            elif isinstance(node, ast.For | ast.comprehension):
                pairs = [(name, node.iter) for name in _name_nodes(node.target)]
            else:
                continue
            for target, value in pairs:
                if isinstance(target, ast.Name):
                    self._aliases[target.id] = value

    def container(self, node: ast.AST, depth: int = 0) -> _Container | None:
        """식이 가리키는 컨테이너 — ``list(self._subs.get(k, ()))`` → ``_subs``. 모르면 None."""
        if depth > 10:  # 서로를 가리키는 지역 변수에서 끝없이 돌지 않는다
            return None
        if isinstance(node, ast.Subscript):
            return self.container(node.value, depth + 1)
        if isinstance(node, ast.Attribute):
            own = isinstance(node.value, ast.Name) and node.value.id in ("self", "cls")
            return _Container(node.attr, self._class_name if own else None)
        if isinstance(node, ast.Name):
            if node.id in self._aliases:
                found = self.container(self._aliases[node.id], depth + 1)
                return found or _Container(node.id, self._local_owner)
            local = node.id in self.parameters
            return _Container(node.id, self._local_owner if local else "")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in _READING_METHODS:
                return self.container(node.func.value, depth + 1)
            if isinstance(node.func, ast.Name) and node.func.id in _COPYING_CALLS and node.args:
                return self.container(node.args[0], depth + 1)
        return None

    def alias_of(self, node: ast.AST) -> ast.AST:
        """변수면 대입한 식, 아니면 그 식 그대로."""
        return self._aliases.get(node.id, node) if isinstance(node, ast.Name) else node

    def holds_parameter(self, node: ast.AST) -> bool:
        """식에 인자가 들어 있는가 — 인자를 옮겨 담은 지역 변수(``saved = handler``)도 센다."""
        for name in _name_nodes(node):
            current: ast.AST = name
            for _ in range(10):  # 서로를 가리키는 지역 변수에서 끝없이 돌지 않는다
                if not isinstance(current, ast.Name):
                    break
                if current.id in self.parameters:
                    return True
                current = self._aliases.get(current.id, ast.Constant(None))
        return False


def _name_nodes(node: ast.AST) -> list[ast.Name]:
    """식 안의 변수 전부."""
    return [n for n in ast.walk(node) if isinstance(n, ast.Name)]


def _scopes(node: ast.AST, class_name: str = "") -> Iterator[_Scope]:
    """모듈 안의 함수 전부 — 메서드 · 중첩 함수까지, 가장 가까운 클래스 이름과 함께."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            yield from _scopes(child, child.name)
            continue
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            yield _Scope(child, class_name)
        yield from _scopes(child, class_name)


def _registered(scope: _Scope) -> Iterator[_Container | None]:
    """함수가 인자로 받은 값을 넣는 컨테이너들."""
    for node in ast.walk(scope.function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _ADDING_METHODS
            and any(scope.holds_parameter(arg) for arg in node.args)
        ):
            yield scope.container(node.func.value)
        elif isinstance(node, ast.Assign) and scope.holds_parameter(node.value):
            for target in node.targets:
                if isinstance(target, ast.Subscript):
                    yield scope.container(target)


def _called(scope: _Scope) -> Iterator[tuple[_Container | None, int]]:
    """함수가 꺼내서 부르는 컨테이너들과 그 줄 번호."""
    looped = {
        name.id
        for node in ast.walk(scope.function)
        if isinstance(node, ast.For | ast.comprehension)
        for name in _name_nodes(node.target)
    }
    for node in ast.walk(scope.function):
        if not isinstance(node, ast.Call):
            continue
        source = scope.alias_of(node.func)
        reads = isinstance(source, ast.Subscript) or (
            isinstance(source, ast.Call)
            and isinstance(source.func, ast.Attribute)
            and source.func.attr in _READING_METHODS
        )
        if reads or (isinstance(node.func, ast.Name) and node.func.id in looped):
            yield scope.container(source), node.lineno


def find_buses(source: str) -> list[tuple[str, int]]:
    """모듈 소스에서 등록과 발행을 모두 하는 컨테이너 — (이름, 발행하는 줄 번호)."""
    scopes = list(_scopes(ast.parse(source)))
    registered = {found for scope in scopes for found in _registered(scope) if found is not None}
    return sorted(
        {
            (called.name, lineno)
            for scope in scopes
            for called, lineno in _called(scope)
            if called is not None and any(called.same_as(entry) for entry in registered)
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
_ALIASED_BUS = """
class Hub:
    def on(self, handler):
        saved = handler
        self._all.append(saved)

    def tell(self, event):
        for handler in self._all:
            handler(event)
"""
_NESTED_LOOP_BUS = """
class Hub:
    def on(self, kind, handler):
        self._by_kind.setdefault(kind, []).append(handler)

    def tell(self, event):
        for targets in self._by_kind.values():
            for target in targets:
                target(event)
"""
_SAME_NAME_IN_TWO_CLASSES = """
class Buffer:
    def put(self, item):
        self._items.append(item)

class Worker:
    def run(self):
        for task in self._items:
            task()
"""
_LOCALS_IN_TWO_METHODS = """
class Buffer:
    def process(self, item):
        items = []
        items.append(item)

class Worker:
    def process(self):
        items = []
        for task in items:
            task()
"""
_ALIASED_TABLE_BUS = """
class Hub:
    def on(self, kind, handler):
        saved = handler
        self._table[kind] = saved

    def tell(self, kind, event):
        self._table[kind](event)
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
        pytest.param(_ALIASED_BUS, ["_all"], id="aliased"),
        pytest.param(_NESTED_LOOP_BUS, ["_by_kind"], id="nested-loop"),
        pytest.param(_SAME_NAME_IN_TWO_CLASSES, [], id="same-name-in-two-classes"),
        pytest.param(_ALIASED_TABLE_BUS, ["_table"], id="aliased-table"),
        pytest.param(_LOCALS_IN_TWO_METHODS, [], id="locals-in-two-methods"),
        pytest.param(_SINGLE_CALLBACK, [], id="single-callback"),
    ],
)
def test_bus_scan_tells_a_bus_from_a_single_callback(source: str, names: list[str]) -> None:
    """스캔 대상이 버스면 그 컨테이너를, 버스가 아니면 빈 목록을 내야 한다."""
    assert [name for name, _lineno in find_buses(source)] == names
