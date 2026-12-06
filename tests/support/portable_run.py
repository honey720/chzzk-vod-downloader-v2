"""standalone 판정과 앱 버전을 테스트 안에서만 바꾼다 (#752).

판정은 모듈을 불러올 때 `settings._data_dir_choice`에 한 번 정해진다. 이 도구는 그 값을 바꿔
끼우고, 데이터 폴더 경로는 격리가 돌린 지금 값 그대로 둔다 — 설정 · 로그가 실제 폴더로 가지 않게.
"""

import pytest

import app.system.settings as settings_module
import config.config as config_module


def set_portable(monkeypatch: pytest.MonkeyPatch, portable: bool) -> None:
    """이 실행의 standalone 판정을 `portable`로 바꾼다 — 테스트가 끝나면 monkeypatch가 되돌린다."""
    choice = settings_module.DataDirChoice(
        settings_module.DATA_DIR, portable=portable, writable=True
    )
    monkeypatch.setattr(settings_module, "_data_dir_choice", choice)


def pose_as_release_build(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """`config.get_app_version()`이 정식 빌드처럼 `version`을 내게 한다 — 함수 본문은 그대로 탄다.

    함수를 통째로 바꿔 끼우면 본문에 무엇이 덧붙어도 테스트가 보지 못한다. pyproject를 못 찾게 하고
    정식 빌드 상수를 넣은 뒤, 캐시 없는 원래 함수(`__wrapped__`)를 쓰게 한다 — 캐시에 이 값이 남아
    뒤 테스트로 새지 않는다.
    """
    monkeypatch.setattr(config_module, "__file__", "/no/such/dir/config.py")
    monkeypatch.setattr(config_module, "IS_RELEASE_BUILD", True)
    monkeypatch.setattr(config_module, "APP_VERSION", version)
    monkeypatch.setattr(config_module, "get_app_version", config_module.get_app_version.__wrapped__)
