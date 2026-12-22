"""함수 복잡도 ratchet — 한도를 넘는 함수가 새로 생기는 것을 막는다 (#859).

ratchet은 지금 값을 상한으로 두고 더 나빠지는 것만 막는 검사다. 예외가 없는 파일은 `ruff check`가
막는다. 이미 넘은 함수가 있는 파일은 `pyproject.toml`의 `per-file-ignores`로 규칙을 꺼 두어서 ruff가
그 파일의 새 함수를 보지 못한다. 그래서 여기서 예외 없이 ruff를 다시 돌려 함수 이름을
`complexity_baseline.toml`과 비교한다. 이름에는 클래스 · 바깥 함수까지 넣어(`Class.method`) 같은
파일의 동명 메서드를 구분한다. 묶어 둔 함수가 더 복잡해지는 것은 재지 않는다.
"""

import ast
import json
import subprocess
import tomllib
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from ruff import find_ruff_bin

from tests.support.layers import ROOT_DIR

BASELINE_FILE = Path(__file__).with_name("complexity_baseline.toml")

RULES = ("C901", "PLR0912")  # McCabe 복잡도 · 분기 수

#: (파일, 규칙, 클래스 · 바깥 함수까지 넣은 함수 이름)
Entry = tuple[str, str, str]


def _baseline() -> dict[str, dict[str, list[str]]]:
    """파일 → 규칙 → 묶어 둔 함수 이름."""
    return tomllib.loads(BASELINE_FILE.read_text(encoding="utf-8"))


def _scoped_names(source: str) -> dict[int, str]:
    """`def` 줄 번호 → 클래스 · 바깥 함수까지 점으로 이은 함수 이름."""
    names: dict[int, str] = {}

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                name = f"{scope}{child.name}"
                if not isinstance(child, ast.ClassDef):
                    names[child.lineno] = name
                visit(child, f"{name}.")
            else:
                visit(child, scope)

    visit(ast.parse(source), "")
    return names


def _functions_over_limit(root: Path = ROOT_DIR) -> Counter[Entry]:
    """저장소 설정의 예외와 `noqa` 없이 ruff 기본 한도를 넘는 함수. 같은 이름은 개수로 센다."""
    result = subprocess.run(
        [
            find_ruff_bin(),
            "check",
            "--isolated",
            "--ignore-noqa",
            "--no-cache",
            f"--select={','.join(RULES)}",
            "--output-format=json",
            ".",
        ],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    # 0은 위반 없음, 1은 위반 있음이다. 그 밖은 ruff가 검사하지 못한 것이다
    assert result.returncode in (0, 1), result.stderr
    found: Counter[Entry] = Counter()
    for item in json.loads(result.stdout):
        path = Path(item["filename"])
        relative = path.relative_to(root).as_posix()
        assert item["code"] in RULES, f"{relative}: ruff가 읽지 못했다 — {item['message']}"
        # 위반 위치는 `def` 줄의 함수 이름이다(PLR0912 메시지에는 이름이 없다)
        names = _scoped_names(path.read_text(encoding="utf-8"))
        found[relative, item["code"], names[item["location"]["row"]]] += 1
    return found


def _listing(entries: Iterable[Entry]) -> str:
    return "\n".join(f"{path}: {name} ({rule})" for path, rule, name in sorted(entries))


def test_no_new_function_exceeds_the_complexity_limit() -> None:
    """한도를 넘는 함수가 기준 목록과 다르면 그 함수와 고치는 법이 실패 글에 찍혀야 한다.

    저장소의 `.py` 전부 · ruff C901 · PLR0912 기본 한도 · complexity_baseline.toml
    -> 목록에 없는 함수 0 · 목록에 있는데 한도 안인 함수 0
    """
    known = Counter(
        (path, rule, name)
        for path, rules in _baseline().items()
        for rule, names in rules.items()
        for name in names
    )
    found = _functions_over_limit()

    new, resolved = found - known, known - found

    assert not new, (
        "복잡도 한도를 새로 넘은 함수 — 함수를 나눈다. "
        f"꼭 넘어야 하면 {BASELINE_FILE.name}과 per-file-ignores에 더하고 PR에 까닭을 적는다:\n"
        + _listing(new.elements())
    )
    assert not resolved, (
        f"한도를 넘지 않거나 없어진 함수 — {BASELINE_FILE.name}에서 지운다:\n"
        + _listing(resolved.elements())
    )


def test_same_named_methods_are_counted_apart(tmp_path: Path) -> None:
    """한도를 넘는 메서드가 다른 클래스의 동명 메서드로 바뀌면 검사 결과가 달라야 한다 (#859).

    같은 파일의 Existing.run · Added.run 가운데 하나만 분기 13개
    -> Existing.run만 넘을 때와 Added.run만 넘을 때의 결과가 다르다
    """
    over = "".join(f"        if x == {n}:\n            x += 1\n" for n in range(13))
    within = "        return x\n"
    module = tmp_path / "sample.py"
    found: list[Counter[Entry]] = []
    for existing, added in ((over, within), (within, over)):
        module.write_text(
            f"class Existing:\n    def run(self, x):\n{existing}\n\n"
            f"class Added:\n    def run(self, x):\n{added}",
            encoding="utf-8",
        )
        found.append(_functions_over_limit(tmp_path))

    # C901 · PLR0912 한 건씩 — 둘 다 비어서 다르지 않은 경우와 구분한다
    assert [result.total() for result in found] == [2, 2]
    assert found[0] != found[1], f"동명 메서드를 구분하지 못했다: {found[0]}"


def test_per_file_ignores_match_the_baseline() -> None:
    """per-file-ignores의 복잡도 예외가 기준 목록의 파일 · 규칙과 다르면 실패해야 한다.

    pyproject.toml의 per-file-ignores 가운데 C901 · PLR0912 · complexity_baseline.toml
    -> 파일마다 꺼 둔 규칙이 같다
    """
    pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    ignores = pyproject["tool"]["ruff"]["lint"]["per-file-ignores"]
    ignored = {path: rules for path, codes in ignores.items() if (rules := set(codes) & set(RULES))}

    assert ignored == {path: set(rules) for path, rules in _baseline().items()}, (
        f"per-file-ignores와 {BASELINE_FILE.name}의 파일 · 규칙을 같게 맞춘다"
    )
