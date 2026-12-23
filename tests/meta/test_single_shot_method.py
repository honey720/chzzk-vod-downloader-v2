"""app/이 0보다 큰 시간의 3인자 ``QTimer.singleShot``에 메서드를 바로 넘기지 않는지 잰다.

컴파일된 실행 파일에서만 앱이 죽는 꼴이라 소스로 도는 테스트는 충돌을 재현하지 못한다. 코드 모양을 AST로 잰다.
시간이 상수 0이 아니면(변수 · 계산식 포함) 0보다 클 수 있는 것으로 본다.
"""

import ast
from pathlib import Path

import pytest

from tests.support.layers import APP_DIR, ROOT_DIR


def _direct_method_lines(source: str) -> list[int]:
    """시간이 상수 0이 아니고 마지막 인자가 속성(`객체.메서드`) · 이름인 3인자 singleShot 호출의 줄 번호.

    이름에는 메서드가 담겼을 수 있어 내용을 따지지 않고 막는다 — 함수도 lambda로 감싸 넘긴다.
    """
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or len(node.args) != 3:
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        delay, _context, target = node.args
        zero = isinstance(delay, ast.Constant) and delay.value == 0
        if name == "singleShot" and not zero and isinstance(target, (ast.Attribute, ast.Name)):
            lines.append(node.lineno)
    return lines


def _app_files() -> list[Path]:
    """검사 대상 — `app/` 아래 `.py` 전부."""
    return sorted(p for p in APP_DIR.rglob("*.py") if "__pycache__" not in p.parts)


def test_app_never_passes_a_method_to_a_delayed_three_argument_single_shot() -> None:
    """app/의 3인자 singleShot은 시간이 상수 0이 아니면 메서드를 바로 받지 않아야 한다.

    app/ 아래 .py 전부, singleShot 호출이 있는 파일 1개 이상 -> 걸린 자리 0개
    """
    sources = {path: path.read_text(encoding="utf-8") for path in _app_files()}
    assert any("QTimer.singleShot(" in source for source in sources.values())
    found = [
        f"{path.relative_to(ROOT_DIR).as_posix()}:{line}"
        for path, source in sources.items()
        for line in _direct_method_lines(source)
    ]
    assert found == []


@pytest.mark.parametrize(
    "call",
    [
        "QTimer.singleShot(5, self, self._step)",
        "QTimer.singleShot(wait, self, self._step)",
        "QTimer.singleShot(max(1, wait), self, self._step)",
        "QTimer.singleShot(DELAY_MS, card, card.view.step)",
        "QTimer.singleShot(5, self, step)",
        "singleShot(5, self, self._step)",
    ],
)
def test_delayed_method_is_reported(call: str) -> None:
    """시간이 상수 · 변수 · 계산식인 3인자 singleShot이 메서드나 이름을 바로 받으면 그 줄이 걸려야 한다.

    둘째 줄에 호출 하나 -> [2]
    """
    assert _direct_method_lines(f"import x\n{call}\n") == [2]


@pytest.mark.parametrize(
    "call",
    [
        "QTimer.singleShot(0, self, self._step)",
        "QTimer.singleShot(5, self._step)",
        "QTimer.singleShot(wait, self, lambda: self._step())",
    ],
)
def test_safe_form_is_not_reported(call: str) -> None:
    """0ms · 2인자 · lambda 꼴의 singleShot은 걸리지 않아야 한다.

    둘째 줄에 호출 하나 -> []
    """
    assert _direct_method_lines(f"import x\n{call}\n") == []
