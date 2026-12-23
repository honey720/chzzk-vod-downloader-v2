"""뷰가 core의 동작을 직접 부르지 않는 규칙 검증 — import 허용 목록 (#716).

계층은 `views → viewmodels → core`다. 뷰 계층(`app/views/` · `app/widgets/` · `app/theme` —
tests/support/layers.py의 정의)이 core에서 가져올 수 있는 것은 `ALLOWED`에 적은 이름뿐이다.

`ALLOWED`에 이름을 더하는 기준 — 둘 중 하나여야 한다:

- **타입**: 열거형 · 값 묶음처럼 값을 담거나 비교하는 데만 쓰는 클래스
- **순수 함수**: 인자만으로 결과가 정해지고 네트워크 · 파일 · 스레드 · 전역 상태를 쓰지 않는 함수

그 밖의 것(HTTP 세션 · 서비스 · 받기 엔진 · 파일 접근)은 뷰모델 계층으로 옮기고 뷰는 그것을 부른다.
더하는 PR은 어느 기준에 맞는지 본문에 적는다. 쓰지 않게 된 이름은 목록에서 지운다.

모듈째 가져오기(`import core.x` · `from core.x import 모듈` · `import *`)는 무엇을 쓰는지 드러나지
않으므로 모두 막는다. 뷰모델 모듈을 거친 접근과 문자열로 부르는 import(`importlib`)는 재지 않는다.
"""

import ast
from pathlib import Path

import pytest

from tests.support.layers import APP_DIR, ROOT_DIR, is_view_layer

# 뷰가 core에서 가져와도 되는 이름(모듈.이름) — 더하는 기준은 모듈 docstring
ALLOWED = frozenset(
    {
        "core.models.download_state.DownloadState",  # 타입 — 카드 상태 열거형
        "core.models.plan.TimeRange",  # 타입 — 구간의 시작 · 끝 값 묶음
        "core.media.representations.pick_preferred",  # 순수 함수 — 해상도 목록에서 기본 번호를 고른다
    }
)


def _core_names(source: str) -> list[tuple[int, str]]:
    """소스가 core에서 가져오는 것(줄 번호, 점 구분 이름) — 함수 안 지연 import도 센다."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        found.extend((node.lineno, name) for name in names if name.split(".")[0] == "core")
    return found


def _view_files() -> list[Path]:
    """뷰 계층의 `.py` 전부."""
    return sorted(path for path in APP_DIR.rglob("*.py") if is_view_layer(path))


def _view_core_imports() -> list[tuple[str, str]]:
    """뷰 계층이 core에서 가져오는 것 전부(파일:줄, 이름)."""
    return [
        (f"{path.relative_to(ROOT_DIR).as_posix()}:{line}", name)
        for path in _view_files()
        for line, name in _core_names(path.read_text(encoding="utf-8"))
    ]


def test_view_files_cover_every_view_location() -> None:
    """검사 대상이 뷰 계층의 세 위치를 모두 포함해야 한다.

    app/views/ · app/widgets/ · app/theme
    -> 위치마다 파일 1개 이상
    """
    places = {path.relative_to(APP_DIR).with_suffix("").parts[0] for path in _view_files()}
    assert places == {"views", "widgets", "theme"}


def test_views_import_only_allowed_core_names() -> None:
    """뷰 계층이 core에서 가져오는 이름은 모두 허용 목록에 있어야 한다."""
    outside = [f"{place}: {name}" for place, name in _view_core_imports() if name not in ALLOWED]
    assert not outside, "뷰가 허용 목록 밖의 core 이름을 가져온다:\n" + "\n".join(outside)


def test_allowed_names_are_all_in_use() -> None:
    """허용 목록의 이름은 모두 뷰 계층이 실제로 가져오는 이름이어야 한다."""
    assert ALLOWED <= {name for _, name in _view_core_imports()}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "from core.engine.session import get_thread_session",
            "core.engine.session.get_thread_session",
        ),
        ("from core.models.plan import DownloadPlan as P", "core.models.plan.DownloadPlan"),
        ("import core.engine.session as s", "core.engine.session"),
        ("from core.models import plan", "core.models.plan"),
        ("from core.models.plan import *", "core.models.plan.*"),
        ("def f():\n    from core import engine", "core.engine"),
    ],
)
def test_import_forms_outside_the_list_are_found(source: str, expected: str) -> None:
    """core를 가져오는 구문은 꼴과 상관없이 허용 목록 밖의 이름으로 잡혀야 한다."""
    assert [name for _, name in _core_names(source)] == [expected]
    assert expected not in ALLOWED


def test_non_core_imports_are_not_counted() -> None:
    """core가 아닌 import는 세지 않아야 한다.

    import corelib / from app.viewmodels import card_text / from . import core
    -> []
    """
    source = "import corelib\nfrom app.viewmodels import card_text\nfrom . import core\n"
    assert _core_names(source) == []
