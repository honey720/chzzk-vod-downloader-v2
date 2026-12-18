"""엔진 멈춤 안내 · 「응답 없음」이 동봉된 번역 카탈로그에 있는지 (#825)."""

import pytest
from PySide6.QtCore import QTranslator

import CVDv2 as main_module

# 뷰모델 · 카드 글 · 메인 창이 tr()에 넘기는 원문
STOPPED = (
    "Download engine stopped · press retry\n"
    "The download engine stopped unexpectedly. It starts again when you retry."
)
STOPPED_AGAIN = (
    "Download engine stopped again · restart the app\n"
    "The download engine stopped again. Restart the app to download."
)
DISABLED_DIALOG = "The download engine stopped again. Restart the app to download."


def _translator(language: str) -> QTranslator:
    translator = QTranslator()
    assert translator.load(main_module.resource_path(f"translations/{language}.qm"))
    return translator


@pytest.mark.parametrize(
    ("source", "headline"),
    [
        (STOPPED, "다운로드 엔진이 멈췄습니다 · 다시 시도해 주세요"),
        (STOPPED_AGAIN, "다운로드 엔진이 또 멈췄습니다 · 앱을 다시 실행해 주세요"),
    ],
)
def test_engine_stopped_reasons_are_translated_in_korean(qapp, source, headline) -> None:
    """한국어 카탈로그는 엔진 멈춤 실패 사유를 두 줄 문구로 돌려줘야 한다.

    translations/ko_KR.qm, 컨텍스트 DownloadViewModel, 원문 STOPPED · STOPPED_AGAIN
    -> 첫 줄이 매개변수의 문구 · 둘째 줄이 비어 있지 않다
    """
    first_line, _, detail = (
        _translator("ko_KR").translate("DownloadViewModel", source).partition("\n")
    )

    assert first_line == headline
    assert detail.strip()


@pytest.mark.parametrize(
    ("context", "source", "korean"),
    [
        ("ContentItemWidget", "Not responding", "응답 없음"),
        (
            "VodDownloader",
            DISABLED_DIALOG,
            "다운로드 엔진이 또 멈췄습니다. 앱을 다시 실행해야 받을 수 있습니다.",
        ),
    ],
)
def test_engine_texts_are_translated_in_korean(qapp, context, source, korean) -> None:
    """한국어 카탈로그는 카드의 「응답 없음」과 엔진 비활성 대화상자 글을 번역해야 한다.

    translations/ko_KR.qm, 매개변수의 컨텍스트 · 원문
    -> 매개변수의 한국어
    """
    assert _translator("ko_KR").translate(context, source) == korean


@pytest.mark.parametrize("source", [STOPPED, STOPPED_AGAIN])
def test_engine_stopped_reasons_are_in_the_english_catalog(qapp, source) -> None:
    """영어 카탈로그는 엔진 멈춤 실패 사유를 원문 그대로 돌려줘야 한다.

    translations/en_US.qm, 컨텍스트 DownloadViewModel
    -> 원문과 같다
    """
    assert _translator("en_US").translate("DownloadViewModel", source) == source
