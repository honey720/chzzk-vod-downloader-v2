"""다운로드 경로의 Qt Signal emit이 한 모듈에만 있는지 AST로 잰다 (#716).

모듈 이름을 적지 않고 import 관계로 정한다.

- 엔진 입구: ``core/services/`` 전부와, ``app/download/`` 가운데 엔진 입구를 직접 import하는 모듈
- 다운로드 경로: ``core/`` 전부 · ``app/download/`` 전부 · 엔진 입구를 직접 import하는 모듈 전부.
  엔진의 콜백을 받을 수 있는 자리다

뷰모델이 메인 스레드에서 받은 뒤 화면에 알리는 emit(카드 목록 · 버튼 등)은 엔진 입구를 import하지
않으므로 대상이 아니다. ``emit``을 부르지 않고 넘기는 것(``partial(signal.emit, …)``)도 센다.
"""

import ast
from functools import lru_cache

import pytest

from tests.meta.test_app_layer_imports import _imported_names, project_modules

_SERVICES = "core.services"
_DOWNLOAD = "app.download"


def _inside(module: str, package: str) -> bool:
    """모듈이 그 패키지이거나 패키지 아래에 있는가."""
    return module == package or module.startswith(f"{package}.")


def _imports(module: str) -> set[str]:
    """모듈이 직접 import하는 이름(함수 안 지연 import 포함)."""
    return {name for _lineno, name in _imported_names(project_modules()[module])}


def engine_entries() -> set[str]:
    """엔진 입구 모듈 — ``app/download/`` 안에서 더 늘지 않을 때까지 import를 따라간다."""
    modules = project_modules()
    entries = {module for module in modules if _inside(module, _SERVICES)}
    while True:
        added = {
            module
            for module in modules
            if module not in entries and _inside(module, _DOWNLOAD) and _imports(module) & entries
        }
        if not added:
            return entries
        entries |= added


def download_path() -> set[str]:
    """다운로드 경로의 모듈."""
    entries = engine_entries()
    return {
        module
        for module in project_modules()
        if _inside(module, "core") or _inside(module, _DOWNLOAD) or _imports(module) & entries
    }


@lru_cache(maxsize=None)
def _tree(module: str) -> ast.Module:
    """모듈의 AST."""
    path = project_modules()[module]
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _emits(tree: ast.Module) -> list[ast.Attribute]:
    """소스 안의 ``….emit`` 자리 전부."""
    return [
        node for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "emit"
    ]


def _signals(tree: ast.Module) -> set[str]:
    """소스의 클래스가 선언한 Signal 이름(``이름 = Signal(…)``)."""
    return {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "Signal"
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _emitters() -> dict[str, list[int]]:
    """다운로드 경로에서 emit이 있는 모듈 → 줄 번호."""
    found = {module: [node.lineno for node in _emits(_tree(module))] for module in download_path()}
    return {module: lines for module, lines in sorted(found.items()) if lines}


def test_download_path_emits_from_exactly_one_module() -> None:
    """다운로드 경로에서 emit이 있는 모듈은 정확히 하나여야 한다."""
    emitters = _emitters()

    assert len(emitters) == 1, f"다운로드 경로의 emit은 한 모듈에만 둔다: {emitters}"


def _foreign_emits(tree: ast.Module, signals: set[str]) -> list[ast.Attribute]:
    """소스에서 ``signals``의 Signal을 emit하는 자리.

    ``self.<이름>.emit``은 그 소스가 같은 이름의 Signal을 선언했을 때만 자기 것으로 보고 뺀다.
    선언하지 않았으면 상속받은 Signal이다.
    """
    declared = _signals(tree)
    return [
        node
        for node in _emits(tree)
        if isinstance(node.value, ast.Attribute)
        and node.value.attr in signals
        and not (
            isinstance(node.value.value, ast.Name)
            and node.value.value.id == "self"
            and node.value.attr in declared
        )
    ]


def test_no_other_module_emits_the_signals_of_the_download_emitter() -> None:
    """emit 모듈이 아닌 모듈은 emit 모듈이 선언한 Signal을 emit하지 않아야 한다."""
    (emitter,) = _emitters()
    signals = _signals(_tree(emitter))
    assert signals, f"{emitter}에서 Signal 선언을 찾지 못했다"

    found = [
        f"{module}:{node.lineno}: {ast.unparse(node)}"
        for module in sorted(set(project_modules()) - {emitter})
        for node in _foreign_emits(_tree(module), signals)
    ]

    assert not found, f"{emitter}의 Signal을 다른 모듈이 emit한다:\n" + "\n".join(found)


_OTHER_OBJECT = """
def tell(download, item):
    download.finished.emit(item)
"""
_SUBCLASS = """
class Child(DownloadViewModel):
    def tell(self):
        self.finished.emit(None)
"""
_OWN_SIGNAL = """
class Job(QObject):
    finished = Signal(object)

    def tell(self):
        self.finished.emit(None)
"""


@pytest.mark.parametrize(
    ("source", "count"),
    [
        pytest.param(_OTHER_OBJECT, 1, id="other-object"),
        pytest.param(_SUBCLASS, 1, id="subclass"),
        pytest.param(_OWN_SIGNAL, 0, id="own-signal"),
    ],
)
def test_foreign_emit_scan_tells_inherited_signals_from_own(source: str, count: int) -> None:
    """다른 객체나 상속받은 Signal을 emit하면 1건, 스스로 선언한 Signal을 emit하면 0건이어야 한다."""
    assert len(_foreign_emits(ast.parse(source), {"finished"})) == count
