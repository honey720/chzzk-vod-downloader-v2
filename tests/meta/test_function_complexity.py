"""함수 복잡도 ratchet — 한도를 넘는 함수가 새로 생기는 것을 막는다 (#859).

ratchet은 지금 값을 상한으로 두고 더 나빠지는 것만 막는 검사다. 예외가 없는 파일은 `ruff check`가
막는다. 이미 넘은 함수가 있는 파일은 `pyproject.toml`의 `per-file-ignores`로 규칙을 꺼 두어서 ruff가
그 파일의 새 함수를 보지 못한다. 그래서 여기서 예외 없이 ruff를 다시 돌려 함수 이름을
`complexity_baseline.toml`과 비교한다. 묶어 둔 함수가 더 복잡해지는 것은 재지 않는다.
"""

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

#: (파일, 규칙, 함수 이름)
Entry = tuple[str, str, str]


def _baseline() -> dict[str, dict[str, list[str]]]:
    """파일 → 규칙 → 묶어 둔 함수 이름."""
    return tomllib.loads(BASELINE_FILE.read_text(encoding="utf-8"))


def _functions_over_limit() -> Counter[Entry]:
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
        cwd=ROOT_DIR,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    # 0은 위반 없음, 1은 위반 있음이다. 그 밖은 ruff가 검사하지 못한 것이다
    assert result.returncode in (0, 1), result.stderr
    found: Counter[Entry] = Counter()
    for item in json.loads(result.stdout):
        path = Path(item["filename"])
        relative = path.relative_to(ROOT_DIR).as_posix()
        assert item["code"] in RULES, f"{relative}: ruff가 읽지 못했다 — {item['message']}"
        # 위반 위치는 함수 이름의 범위다(PLR0912 메시지에는 이름이 없다)
        start, end = item["location"], item["end_location"]
        line = path.read_text(encoding="utf-8").split("\n")[start["row"] - 1]
        found[relative, item["code"], line[start["column"] - 1 : end["column"] - 1]] += 1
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
