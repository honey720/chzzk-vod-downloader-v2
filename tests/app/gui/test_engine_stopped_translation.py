"""엔진 멈춤 안내 · 「응답 없음」이 동봉된 번역 카탈로그에 있는지 (#825)."""

from PySide6.QtCore import QTranslator

import CVDv2 as main_module

# 뷰모델이 tr()에 넘기는 엔진 멈춤 실패 사유 원문
STOPPED = (
    "Download engine stopped · press retry\n"
    "The download engine stopped unexpectedly. It starts again when you retry."
)


def _translator(language: str) -> QTranslator:
    translator = QTranslator()
    assert translator.load(main_module.resource_path(f"translations/{language}.qm"))
    return translator


def test_engine_stopped_reason_is_translated_in_korean(qapp) -> None:
    """한국어 카탈로그는 엔진 멈춤 실패 사유를 두 줄 문구로 돌려줘야 한다.

    translations/ko_KR.qm, 컨텍스트 DownloadViewModel, 원문 STOPPED
    -> 첫 줄 "다운로드 엔진이 멈췄습니다 · 다시 시도해 주세요" · 둘째 줄이 비어 있지 않다
    """
    first_line, _, detail = (
        _translator("ko_KR").translate("DownloadViewModel", STOPPED).partition("\n")
    )

    assert first_line == "다운로드 엔진이 멈췄습니다 · 다시 시도해 주세요"
    assert detail.strip()


def test_not_responding_is_translated_in_korean(qapp) -> None:
    """한국어 카탈로그는 카드의 「응답 없음」을 번역해야 한다.

    translations/ko_KR.qm, 컨텍스트 ContentItemWidget, 원문 "Not responding"
    -> "응답 없음"
    """
    assert _translator("ko_KR").translate("ContentItemWidget", "Not responding") == "응답 없음"


def test_engine_stopped_reason_is_in_the_english_catalog(qapp) -> None:
    """영어 카탈로그는 엔진 멈춤 실패 사유를 원문 그대로 돌려줘야 한다.

    translations/en_US.qm, 컨텍스트 DownloadViewModel, 원문 STOPPED
    -> 원문과 같다
    """
    assert _translator("en_US").translate("DownloadViewModel", STOPPED) == STOPPED
