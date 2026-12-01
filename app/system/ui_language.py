"""UI 언어 설정을 실제 언어(translations/*.qm의 이름)로 푼다 (#649)."""

from PySide6.QtCore import QLocale

KOREAN = "ko_KR"
ENGLISH = "en_US"


def system_language() -> str:
    """OS 화면 언어가 한국어면 `ko_KR`, 아니면 `en_US`.

    날짜 · 숫자 형식의 지역(`QLocale.name`)이 아니라 사용자가 고른 화면 언어 목록의 첫 언어를 본다 — Windows는
    둘을 따로 고른다.
    """
    languages = QLocale.system().uiLanguages()
    first = languages[0] if languages else QLocale.system().name()
    return KOREAN if QLocale(first).language() == QLocale.Language.Korean else ENGLISH


def resolve_language(saved: str) -> str:
    """설정 `language`의 값을 실제 언어로 푼다 — `system`이면 시스템 언어, 아니면 그 값."""
    return system_language() if saved == "system" else saved
