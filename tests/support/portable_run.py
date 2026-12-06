"""standalone 판정을 테스트 안에서만 바꾼다 (#752).

판정은 모듈을 불러올 때 `settings._data_dir_choice`에 한 번 정해진다. 이 도구는 그 값을 바꿔
끼우고, 데이터 폴더 경로는 격리가 돌린 지금 값 그대로 둔다 — 설정 · 로그가 실제 폴더로 가지 않게.
"""

import pytest

import app.system.settings as settings_module


def set_portable(monkeypatch: pytest.MonkeyPatch, portable: bool) -> None:
    """이 실행의 standalone 판정을 `portable`로 바꾼다 — 테스트가 끝나면 monkeypatch가 되돌린다."""
    choice = settings_module.DataDirChoice(
        settings_module.DATA_DIR, portable=portable, writable=True
    )
    monkeypatch.setattr(settings_module, "_data_dir_choice", choice)
