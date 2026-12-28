"""엔진 프로세스(``CVDv2.py --engine``)와 점검(``--engine-check``)이 Qt를 불러오지 않는지 잰다 (#825 · #923).

엔진 프로세스는 화면이 없다 — Qt를 불러오면 시작이 느려지고 메모리를 더 쓴다. 두 갈래로 잰다.

- 실행: ``CVDv2.py``를 ``--engine`` · ``--engine-check``로 실제로 띄우되 PySide6 · shiboken6 import를 막는다. 엔진
  갈래가 PySide6 import 뒤로 가면 막힌 import에서 실패한다
- 정적: ``app/download/engine_process.py``와 점검 모듈에서 닿는 저장소 모듈 전부(함수 안 지연 import 포함)를
  AST로 따라가 Qt import가 없는지 본다 — 실행 갈래가 타지 않은 지연 import까지 본다
"""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.layers import ROOT_DIR, owned_top_level_names

FORBIDDEN_PACKAGES = frozenset(
    {"PySide6", "shiboken6"}
)  # 엔진 프로세스가 불러오면 안 되는 Qt 바인딩
ENTRY = ROOT_DIR / "CVDv2.py"
ENGINE_MODULE = "app.download.engine_process"  # 엔진 프로세스 본체 모듈 — 정적 따라가기의 시작
CHECK_MODULE = "app.download.child_transport"  # 실행 파일 점검(run_engine_check)이 든 모듈
RUN_TIMEOUT_SECONDS = 60  # 엔진이 명령 EOF를 받고 끝나기까지의 한도

# Qt import를 막고 CVDv2.py를 __main__으로 돌린다. 인자: 진입 파일 · 실행 인자
_BLOCKED_RUN = r"""
import importlib.abc, runpy, sys

class _BlockQt(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {"PySide6", "shiboken6"}:
            raise ImportError("Qt import in engine process: " + name)
        return None

sys.meta_path.insert(0, _BlockQt())
entry = sys.argv[1]
sys.argv = sys.argv[1:]
runpy.run_path(entry, run_name="__main__")
"""


def test_engine_entry_runs_without_importing_qt(tmp_path: Path) -> None:
    """CVDv2.py가 --engine으로 뜨면 Qt import 없이 엔진 본체를 끝까지 돌아야 한다.

    PySide6 · shiboken6 import를 막고 CVDv2.py --engine --data-dir <임시> 실행, 표준 입력은 비움(EOF)
    -> 종료 코드 0 · 막힌 import 없음 · engine.log에 시작 · 끝 줄
    """
    result = subprocess.run(
        [sys.executable, "-c", _BLOCKED_RUN, str(ENTRY), "--engine", "--data-dir", str(tmp_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=RUN_TIMEOUT_SECONDS,
        cwd=ROOT_DIR,
    )

    stderr = result.stderr.decode("utf-8", errors="replace")
    assert "Qt import in engine process" not in stderr, stderr
    assert result.returncode == 0, stderr
    engine_log = (tmp_path / "logs" / "engine.log").read_text(encoding="utf-8")
    assert "엔진 프로세스 시작" in engine_log  # 대조군: 엔진 본체가 실제로 돌았다
    assert "엔진 프로세스 끝" in engine_log


def test_engine_check_entry_runs_without_importing_qt() -> None:
    """CVDv2.py가 --engine-check로 뜨면 Qt import 없이 점검을 끝까지 돌아야 한다 (#923).

    PySide6 · shiboken6 import를 막고 CVDv2.py --engine-check 실행, 표준 입력은 비움
    -> 종료 코드 0 · 막힌 import 없음 · 표준 출력 JSON 한 줄의 ok 참
    """
    result = subprocess.run(
        [sys.executable, "-c", _BLOCKED_RUN, str(ENTRY), "--engine-check"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=RUN_TIMEOUT_SECONDS,
        cwd=ROOT_DIR,
    )

    stderr = result.stderr.decode("utf-8", errors="replace")
    assert "Qt import in engine process" not in stderr, stderr
    assert result.returncode == 0, stderr
    [line] = result.stdout.decode("utf-8").splitlines()
    assert json.loads(line)["ok"] is True


def _module_file(name: str) -> Path | None:
    """점 이름을 저장소 안 파일로 — 모듈 파일 또는 패키지 ``__init__.py``. 없으면 None."""
    base = ROOT_DIR.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _imported_names(name: str, path: Path) -> set[str]:
    """모듈 하나의 import 이름 전부 — 함수 안 지연 import, ``from a import b``의 ``a.b``, 상대 import까지.

    상대 import(``from . import x`` · ``from .y import x``)는 그 모듈의 패키지를 기준으로 절대 이름으로 바꾼다.
    """
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    names: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - (node.level - 1)])
                module = f"{base}.{node.module}" if node.module else base
            else:
                module = node.module or ""
            if module:
                names.add(module)
                names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def _with_parents(name: str) -> list[str]:
    """``a.b.c`` → ``a`` · ``a.b`` · ``a.b.c`` — 모듈을 불러오면 상위 패키지도 불린다."""
    parts = name.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


@pytest.mark.parametrize("start", [ENGINE_MODULE, CHECK_MODULE])
def test_engine_module_reaches_no_qt_import(start: str) -> None:
    """엔진 본체 · 점검 모듈에서 닿는 저장소 모듈 어디에도 Qt import가 없어야 한다.

    시작 모듈(엔진 본체 · 점검)에서 시작해 저장소 소유 이름의 import를 따라감(지연 import 포함)
    -> 닿은 모듈 수 > 1 · PySide6 · shiboken6 import 0곳
    """
    owned = owned_top_level_names()
    seen: dict[str, Path] = {}
    pending = _with_parents(start)
    violations: list[str] = []
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        path = _module_file(name)
        if path is None:
            continue  # 패키지 안의 이름(함수 · 클래스)이다 — 모듈이 아니다
        seen[name] = path
        for imported in _imported_names(name, path):
            top = imported.split(".")[0]
            if top in FORBIDDEN_PACKAGES:
                violations.append(f"{path.relative_to(ROOT_DIR).as_posix()}: {imported}")
            elif top in owned:
                pending.extend(_with_parents(imported))

    assert start in seen and len(seen) > 1, sorted(seen)  # 대조군: 따라가기가 돌았다
    assert not violations, "엔진 프로세스가 닿는 모듈의 Qt import:\n" + "\n".join(violations)
