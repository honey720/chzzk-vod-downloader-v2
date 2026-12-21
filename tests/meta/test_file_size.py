"""파일 크기 ratchet — app/ · core/ 파일이 기준보다 커지는 것을 막는다 (#859).

ratchet은 지금 값을 상한으로 두고 더 나빠지는 것만 막는 검사다. 상한은 800줄이고, 이미 넘은 파일의
상한은 `file_size_baseline.toml`에 적힌 줄 수다. 파일이 줄었는데 상한이 그대로면 줄인 만큼 다시
커질 수 있으므로 그때도 실패한다. 기준을 고치면 그 수정이 PR diff에 보인다.
"""

import tomllib
from pathlib import Path

import pytest

from tests.support.layers import APP_DIR, CORE_DIR, ROOT_DIR, is_skipped_dir

BASELINE_FILE = Path(__file__).with_name("file_size_baseline.toml")

MAX_LINES = 800  # 줄 — 기준 파일에 없는 파일의 상한


def _count_lines(directory: Path) -> dict[str, int]:
    """디렉토리 아래 `.py`마다 저장소 기준 경로와 줄 수(`wc -l`과 같은 LF 개수)."""
    counts: dict[str, int] = {}
    for entry in sorted(directory.iterdir()):
        if entry.is_dir():
            if not is_skipped_dir(entry.name):
                counts |= _count_lines(entry)
        elif entry.suffix == ".py":
            counts[entry.relative_to(ROOT_DIR).as_posix()] = entry.read_bytes().count(b"\n")
    return counts


def _problems(counts: dict[str, int], baseline: dict[str, int]) -> list[str]:
    """줄 수와 기준이 어긋난 파일마다 지금 줄 수 · 상한 · 고치는 법을 적은 한 줄."""
    name = BASELINE_FILE.name
    problems = []
    for path in sorted(counts.keys() | baseline.keys()):
        limit = baseline.get(path, MAX_LINES)
        lines = counts.get(path)
        if lines is None:
            problems.append(f"{path}: 파일이 없다 — {name}에서 그 줄을 지운다")
        elif lines > limit:
            problems.append(
                f"{path}: 지금 {lines}줄 · 상한 {limit}줄 — 역할이 다른 부분을 다른 모듈로 떼어 낸다. "
                f"꼭 늘려야 하면 {name}의 상한을 {lines}로 고치고 PR에 까닭을 적는다"
            )
        elif path in baseline and lines <= MAX_LINES:
            problems.append(
                f"{path}: 지금 {lines}줄 · 상한 {limit}줄 — 기준을 내려라. "
                f"{MAX_LINES}줄 이하이므로 {name}에서 그 줄을 지운다"
            )
        elif path in baseline and lines < limit:
            problems.append(
                f"{path}: 지금 {lines}줄 · 상한 {limit}줄 — 기준을 내려라. "
                f"{name}의 상한을 {lines}로 고친다"
            )
    return problems


def test_no_file_grows_past_its_line_limit() -> None:
    """app/ · core/ 파일의 줄 수가 기준과 다르면 그 파일과 고치는 법이 실패 글에 찍혀야 한다.

    app/ · core/의 `.py` 전부 · file_size_baseline.toml
    -> 상한을 넘은 파일 0 · 상한보다 줄어든 파일 0 · 기준에만 있는 파일 0
    """
    baseline = tomllib.loads(BASELINE_FILE.read_text(encoding="utf-8"))["max_lines"]
    counts = _count_lines(APP_DIR) | _count_lines(CORE_DIR)
    for top in ("app/", "core/"):
        found = sum(path.startswith(top) for path in counts)
        assert found > 20, f"{top}에서 .py를 {found}개만 찾았다 — 순회 범위를 확인할 것"

    problems = _problems(counts, baseline)

    assert not problems, "파일 크기가 기준과 다르다:\n" + "\n".join(problems)


@pytest.mark.parametrize(
    ("counts", "baseline", "expected"),
    [
        ({"app/a.py": 800}, {}, None),
        ({"app/a.py": 801}, {}, "지금 801줄 · 상한 800줄"),
        ({"app/a.py": 900}, {"app/a.py": 900}, None),
        ({"app/a.py": 901}, {"app/a.py": 900}, "상한을 901로 고치고 PR에 까닭"),
        ({"app/a.py": 899}, {"app/a.py": 900}, "상한을 899로 고친다"),
        ({"app/a.py": 800}, {"app/a.py": 900}, "그 줄을 지운다"),
        ({}, {"app/a.py": 900}, "파일이 없다"),
    ],
    ids=["at-max", "over-max", "at-limit", "over-limit", "shrunk", "shrunk-under-max", "gone"],
)
def test_line_count_against_limit(
    counts: dict[str, int], baseline: dict[str, int], expected: str | None
) -> None:
    """줄 수가 상한과 다르면 파일 이름과 고치는 법이 든 한 줄이 나와야 한다.

    기준에 없는 파일은 800줄까지, 기준에 있는 파일은 적힌 줄 수와 같을 때만 문제 0
    """
    problems = _problems(counts, baseline)

    if expected is None:
        assert problems == []
    else:
        assert len(problems) == 1
        assert problems[0].startswith("app/a.py: ")
        assert expected in problems[0]
