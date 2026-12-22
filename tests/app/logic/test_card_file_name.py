"""카드 둘째 줄에 보일 저장 파일 이름 — 대기 카드의 파일 이름 · 받기를 시작한 카드의 실제 이름 (#703)."""

import pytest

from app.viewmodels.content_item import ContentItem
from app.viewmodels.item_state import ItemState
from app.viewmodels.name_template import card_file_name
from core.models.download_state import DownloadState
from core.models.plan import TimeRange

STARTED = [
    DownloadState.RUNNING,
    DownloadState.PAUSED,
    DownloadState.FINISHED,
    DownloadState.FAILED,
]


def _item(name: str = "내 이름 1080p", sections: int = 0) -> ContentItem:
    """1080p 대기 카드 하나 — 제목 「제목」 · 채널 「채널」 · 영상 1234567 · 파일 이름 ``name``."""
    metadata = {"title": "제목", "channelName": "채널", "createdDate": "2026-11-30 18:00:00"}
    item = ContentItem(
        "https://chzzk.naver.com/video/1234567",
        metadata,
        [[1080, "u1"]],
        1080,
        "u1",
        "",
        "video",
        None,
    )
    item.file_name = name
    item.selections = tuple(TimeRange(i * 10.0, i * 10.0 + 5.0) for i in range(sections))
    return item


def test_waiting_card_shows_its_file_name() -> None:
    """대기 카드는 카드에 든 파일 이름과 확장자 붙은 전체 이름이어야 한다.

    file_name "내 이름 1080p" -> ("내 이름 1080p", "내 이름 1080p.mp4")
    """
    assert card_file_name(_item()) == ("내 이름 1080p", "내 이름 1080p.mp4")


def test_card_without_a_name_shows_the_default_template_name() -> None:
    """파일 이름이 빈 대기 카드는 기본 템플릿으로 푼 이름이어야 하고 카드는 그대로여야 한다.

    file_name "" -> ("1234567 채널 제목 1080p", "….mp4"), 카드 file_name ""
    """
    item = _item("")
    expected = ("1234567 채널 제목 1080p", "1234567 채널 제목 1080p.mp4")
    assert card_file_name(item) == expected
    assert item.file_name == ""


def test_one_section_card_shows_the_numbered_name() -> None:
    """구간 하나인 대기 카드는 _1이 붙은 이름이어야 한다.

    구간 1개 -> ("내 이름 1080p_1", "내 이름 1080p_1.mp4")
    """
    assert card_file_name(_item(sections=1)) == ("내 이름 1080p_1", "내 이름 1080p_1.mp4")


def test_many_section_card_shows_the_first_name_and_more() -> None:
    """구간이 둘 이상인 대기 카드는 첫 구간 이름 뒤에 「…」가 붙어야 한다.

    구간 3개 -> ("내 이름 1080p_1 …", "내 이름 1080p_1.mp4 …")
    """
    expected = ("내 이름 1080p_1 …", "내 이름 1080p_1.mp4 …")
    assert card_file_name(_item(sections=3)) == expected


@pytest.mark.parametrize("state", STARTED)
def test_started_card_shows_the_output_file_name(state: DownloadState) -> None:
    """받기를 시작한 카드는 카드의 파일 이름이 아니라 산출물 경로의 이름이어야 한다.

    file_name "내 이름 1080p" · output_path ".../내 이름 1080p (1).mp4" -> ("내 이름 1080p (1)", "….mp4")
    """
    item = _item()
    item.downloadState = state
    item.output_path = "/save/내 이름 1080p (1).mp4"
    assert card_file_name(item) == ("내 이름 1080p (1)", "내 이름 1080p (1).mp4")


@pytest.mark.parametrize("state", STARTED)
def test_started_section_card_shows_the_first_section_file(state: DownloadState) -> None:
    """받기를 시작한 구간 카드는 첫 구간 파일 이름 뒤에 「…」가 붙어야 한다.

    section_paths 「내 이름_2.mp4」 · 「내 이름_3.mp4」 -> ("내 이름_2 …", "내 이름_2.mp4 …")
    """
    item = _item(sections=3)
    item.downloadState = state
    item.section_paths = ("/save/내 이름_2.mp4", "/save/내 이름_3.mp4")
    assert card_file_name(item) == ("내 이름_2 …", "내 이름_2.mp4 …")


def test_started_single_section_card_has_no_more_mark() -> None:
    """받기를 시작한 구간 카드의 구간 파일이 하나면 「…」가 없어야 한다.

    section_paths 「내 이름_1.mp4」 하나 -> ("내 이름_1", "내 이름_1.mp4")
    """
    item = _item(sections=1)
    item.downloadState = DownloadState.FINISHED
    item.section_paths = ("/save/내 이름_1.mp4",)
    assert card_file_name(item) == ("내 이름_1", "내 이름_1.mp4")


def test_whole_download_after_sections_shows_the_new_output_name() -> None:
    """구간을 모두 뺀 뒤 전체로 다시 받은 카드는 앞 실행의 구간 이름이 아니라 새 산출물 이름이어야 한다.

    FINISHED · 구간 없음 · section_paths 「옛 이름_1.mp4」 · output_path 「새 이름.mp4」
    -> ("새 이름", "새 이름.mp4")
    """
    item = _item()
    item.downloadState = DownloadState.FINISHED
    item.section_paths = ("/save/옛 이름_1.mp4",)
    item.output_path = "/save/새 이름.mp4"
    assert card_file_name(item) == ("새 이름", "새 이름.mp4")


def test_waiting_card_ignores_an_old_output_path() -> None:
    """다시 시도해 대기로 돌아온 카드는 앞 실행의 산출물 이름이 아니라 카드의 파일 이름이어야 한다.

    WAITING · output_path ".../옛 이름.mp4" -> ("내 이름 1080p", "내 이름 1080p.mp4")
    """
    item = _item()
    item.output_path = "/save/옛 이름.mp4"
    assert card_file_name(item) == ("내 이름 1080p", "내 이름 1080p.mp4")


def test_loading_card_shows_its_title() -> None:
    """조회 중 카드(해상도 모름)는 카드 제목 그대로여야 한다.

    LOADING · resolution None · 제목 "https://chzzk.naver.com/video/1"
    -> ("https://chzzk.naver.com/video/1", 같은 글)
    """
    url = "https://chzzk.naver.com/video/1"
    item = ContentItem(url, {"title": url}, [], None, "", "", "", None)
    item.downloadState = ItemState.LOADING
    assert card_file_name(item) == (url, url)
