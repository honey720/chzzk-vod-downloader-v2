"""UI 언어 설정 풀이(app/system/ui_language.py)를 OS 화면 언어 갈래마다 잰다 (#649)."""

import pytest

import app.system.ui_language as ui_language


class _Locale:
    """`QLocale.system()` 대역 — 화면 언어 목록과 지역 이름을 정한다."""

    def __init__(self, languages: list[str], region: str) -> None:
        self._languages = languages
        self._region = region

    def uiLanguages(self) -> list[str]:
        """화면 언어 목록."""
        return self._languages

    def name(self) -> str:
        """지역 이름."""
        return self._region


# conftest가 테스트마다 고정하기 전의 실제 함수 — 모듈을 읽을 때 잡아 둔다
REAL_SYSTEM_LANGUAGE = ui_language.system_language


@pytest.mark.parametrize(
    ("languages", "region", "expected"),
    [
        (["ko-KR", "en-US"], "en_US", "ko_KR"),
        (["ko"], "ko_KR", "ko_KR"),
        (["en-US", "ko-KR"], "ko_KR", "en_US"),
        (["ja-JP"], "ko_KR", "en_US"),
        ([], "ko_KR", "ko_KR"),
        ([], "C", "en_US"),
    ],
)
def test_system_language_is_korean_only_when_the_first_ui_language_is(
    monkeypatch: pytest.MonkeyPatch,
    languages: list[str],
    region: str,
    expected: str,
) -> None:
    """화면 언어 목록의 첫 언어가 한국어면 ko_KR, 아니면 en_US여야 한다.

    화면 언어 목록 · 지역 -> 위 표(목록이 비면 지역 이름)
    """
    real_locale = ui_language.QLocale

    class _QLocale(real_locale):
        @staticmethod
        def system() -> _Locale:
            """정한 OS 로케일."""
            return _Locale(languages, region)

    monkeypatch.setattr(ui_language, "QLocale", _QLocale)
    assert REAL_SYSTEM_LANGUAGE() == expected


@pytest.mark.parametrize(
    ("saved", "expected"), [("system", "ko_KR"), ("en_US", "en_US"), ("ko_KR", "ko_KR")]
)
def test_only_system_is_resolved(
    monkeypatch: pytest.MonkeyPatch, saved: str, expected: str
) -> None:
    """설정 값이 system이면 시스템 언어, 아니면 그 값이어야 한다.

    시스템 언어 ko_KR, 값 system · en_US · ko_KR -> ko_KR · en_US · ko_KR
    """
    monkeypatch.setattr(ui_language, "system_language", lambda: "ko_KR")
    assert ui_language.resolve_language(saved) == expected
