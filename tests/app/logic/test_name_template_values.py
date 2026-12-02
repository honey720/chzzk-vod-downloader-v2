"""카드에서 꺼내는 파일명 템플릿 값 · 등록 때 채우는 파일 이름 · 해상도 따라가기 · 설정 값 · 헤드리스 (#648)."""

import os
from datetime import datetime
from pathlib import Path

import pytest

import app.system.settings as settings_module
import scripts.headless_download as headless
from app.viewmodels.data import ContentItem, follow_resolution, locate_resolution
from app.viewmodels.name_template import (
    ensure_file_name,
    fill_file_name,
    name_fields,
    preview_name,
)
from core.utils.paths import NameFields
from tests.support.settings_db import write_settings

NOW = datetime(2026, 12, 1, 20, 15, 59)


DEFAULT = "{video_id} {channel} {title} {resolution}"  # 기본 템플릿(오너 2026-12-02)


def _item(
    url: str = "https://chzzk.naver.com/video/1234567",
    date: object = "2026-11-30 18:00:00",
    channel: object = "채널",
    title: str = "제목",
) -> ContentItem:
    """1080p · 720p 카드 하나 — 1080p를 고른 채다."""
    metadata = {"title": title, "channelName": channel, "createdDate": date}
    reps = [[720, "u7"], [1080, "u1"]]
    return ContentItem(url, metadata, reps, 1080, "u1", "", "video", None)


def _filled(template: str = DEFAULT, **values: object) -> ContentItem:
    """그 템플릿으로 등록한 카드."""
    item = _item(**values)
    fill_file_name(item, template, NOW)
    return item


def _pick(item: ContentItem, resolution: int) -> None:
    """카드의 해상도를 고른다 — 카드 위젯 · 편집 창이 쓰는 고르기다."""
    item.select_rep(next(rep for rep in item.unique_reps if rep[0] == resolution))


def test_fields_come_from_the_card() -> None:
    """카드의 날짜 · URL 번호 · 채널명과 시각이 토큰 값이어야 한다.

    2026-11-30 18:00:00 · video/1234567 · 「채널」 · 2026-12-01 20:15:59
    -> 2026-11-30 · 2026-12-01 20-15 · 1234567 · 채널
    """
    assert name_fields(_item(), NOW) == NameFields(
        upload_date="2026-11-30",
        download_date="2026-12-01 20-15",
        video_id="1234567",
        channel="채널",
    )


def test_clip_id_is_the_video_id() -> None:
    """클립 URL이면 클립 id가 영상 id여야 한다.

    www.chzzk.naver.com/clips/AbC12?x=1 -> "AbC12"
    """
    item = _item(url="https://www.chzzk.naver.com/clips/AbC12?x=1")
    assert name_fields(item, NOW).video_id == "AbC12"


@pytest.mark.parametrize("date", ["Unknown Date", "", None, "30.11.2026"])
def test_unknown_date_is_empty(date: object) -> None:
    """카드 날짜를 모르면 업로드 시간이 빈 글이어야 한다.

    "Unknown Date" · "" · None · 다른 꼴 -> ""
    """
    assert name_fields(_item(date=date), NOW).upload_date == ""


@pytest.mark.parametrize("channel", ["Unknown Channel", "", None])
def test_unknown_channel_is_empty(channel: object) -> None:
    """채널명을 모르면 채널이 빈 글이어야 한다.

    조회 기본값 "Unknown Channel" · "" · None -> ""
    """
    assert name_fields(_item(channel=channel), NOW).channel == ""


def test_unrecognised_url_has_no_video_id() -> None:
    """치지직 영상 주소가 아니면 영상 id가 빈 글이어야 한다.

    "https://example.com/1" -> ""
    """
    assert name_fields(_item(url="https://example.com/1"), NOW).video_id == ""


def test_preview_is_the_file_name_of_a_whole_download() -> None:
    """미리 보기는 그 카드를 받을 때의 파일 이름이어야 한다.

    "[{upload_date}] {channel} {title} {resolution}" -> "[2026-11-30] 채널 제목 1080p.mp4"
    """
    shown = preview_name("[{upload_date}] {channel} {title} {resolution}", _item(), NOW)
    assert shown == "[2026-11-30] 채널 제목 1080p.mp4"


# ================================================================ 등록 때 채우는 이름


@pytest.mark.parametrize("template", [DEFAULT, ""])
def test_default_template_fills_id_channel_title_resolution(template: str) -> None:
    """기본 템플릿이나 빈 템플릿으로 등록하면 파일 이름이 「id 채널 제목 해상도」여야 한다.

    기본 · "" -> "1234567 채널 제목 1080p"
    """
    assert _filled(template).file_name == "1234567 채널 제목 1080p"


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("[{upload_date}] {title}", "[2026-11-30] 제목"),
        ("{title} {download_date}", "제목 2026-12-01 20-15"),
        ("{channel}", "채널"),
        ("{resolution} {title} {resolution}", "1080p 제목 1080p"),
    ],
)
def test_user_template_fills_the_name(template: str, expected: str) -> None:
    """사용자 템플릿으로 등록하면 파일 이름이 그 템플릿을 등록한 때의 값으로 푼 것이어야 한다.

    등록 시각 2026-12-01 20:15:59 -> 위 표
    """
    assert _filled(template).file_name == expected


def test_forbidden_characters_are_taken_out_of_the_filled_name() -> None:
    """제목 · 채널의 금지 글자는 채운 이름에 들어가지 않아야 한다.

    제목 「a/b:c」 · 채널 「x?y」 -> "1234567 xy abc 1080p"
    """
    item = _filled(title="a/b:c", channel="x?y")
    assert item.file_name == "1234567 xy abc 1080p"


def test_unfilled_card_is_filled_with_the_default_template() -> None:
    """등록을 거치지 않은 카드의 파일 이름은 기본 템플릿으로 채워야 한다.

    ContentItem(...) 그대로 -> file_name "" -> ensure -> "1234567 채널 제목 1080p"
    """
    item = _item()
    assert item.file_name == ""
    assert ensure_file_name(item, NOW) == "1234567 채널 제목 1080p"


# ================================================================ 해상도 따라가기


def test_picking_a_resolution_changes_the_resolution_in_the_name() -> None:
    """해상도를 바꾸면 이름 안의 해상도 글이 새 값이어야 한다.

    "1234567 채널 제목 1080p" · 720 고름 -> "1234567 채널 제목 720p"
    """
    item = _filled()
    _pick(item, 720)
    assert item.file_name == "1234567 채널 제목 720p"


def test_resolution_follows_after_the_name_is_edited() -> None:
    """이름의 앞 · 뒤를 고친 뒤 해상도를 바꿔도 해상도 글만 새 값이어야 한다.

    "새 1080p 편집" 꼴로 고침 · 720 고름 -> "새 720p 편집"
    """
    item = _filled()
    item.file_name = "새 1080p 편집"
    _pick(item, 720)
    assert item.file_name == "새 720p 편집"


def test_name_without_the_resolution_stays_when_the_resolution_changes() -> None:
    """사용자가 해상도 글을 지웠으면 해상도를 바꿔도 이름이 그대로여야 한다.

    "1234567 채널 제목" · 720 고름 -> 그대로
    """
    item = _filled()
    item.file_name = "1234567 채널 제목"
    _pick(item, 720)
    assert item.file_name == "1234567 채널 제목"


def test_deleted_resolution_is_not_followed_again() -> None:
    """해상도 글을 지운 이름은 해상도를 두 번 바꿔도 제목 속 같은 글까지 그대로여야 한다.

    제목 「720p 리뷰」 · 이름 "720p 리뷰 1080p"에서 끝 "1080p"를 지움 · 720 고름 · 1080 고름
    -> "720p 리뷰" 그대로
    """
    item = _filled("{title} {resolution}", title="720p 리뷰")
    item.file_name = "720p 리뷰"
    _pick(item, 720)
    _pick(item, 1080)
    assert item.file_name == "720p 리뷰"


def test_same_text_in_the_title_is_not_changed() -> None:
    """제목에 해상도와 같은 글이 있어도 템플릿이 넣은 해상도 글만 바꿔야 한다.

    제목 「1080p 다시보기」 · 720 고름 -> "1234567 채널 1080p 다시보기 720p"
    """
    item = _filled(title="1080p 다시보기")
    _pick(item, 720)
    assert item.file_name == "1234567 채널 1080p 다시보기 720p"


def test_every_resolution_token_follows() -> None:
    """템플릿에 {resolution}이 둘이면 둘 다 새 값이어야 하고 되돌리면 처음 이름이어야 한다.

    "{resolution} {title} {resolution}" · 720 -> "720p 제목 720p" · 1080 -> "1080p 제목 1080p"
    """
    item = _filled("{resolution} {title} {resolution}")
    _pick(item, 720)
    assert item.file_name == "720p 제목 720p"
    _pick(item, 1080)
    assert item.file_name == "1080p 제목 1080p"


def test_template_without_resolution_keeps_the_name() -> None:
    """템플릿에 {resolution}이 없으면 해상도를 바꿔도 이름이 그대로여야 한다.

    "{title}" · 제목 「1080p」 · 720 고름 -> "1080p"
    """
    item = _filled("{title}", title="1080p")
    _pick(item, 720)
    assert item.file_name == "1080p"


def test_source_mark_follows_with_the_resolution() -> None:
    """원본 표시가 붙은 해상도 글도 새 해상도 글로 바뀌어야 한다.

    "… 1080p(원본)" · 720 고름 -> "… 720p"
    """
    item = _filled()
    item.file_name, item.name_resolution = "제목 1080p(원본)", "1080p(원본)"
    item.name_resolution_spots = (0,)
    _pick(item, 720)
    assert item.file_name == "제목 720p"


@pytest.mark.parametrize(
    ("name", "spots", "expected"),
    [
        ("a 1080p", (0,), (0,)),  # 적어 둔 자리 그대로
        ("a 1080p b", (0,), (2,)),  # 자리를 잃음 · 하나뿐
        ("1080p a 1080p b", (0,), ()),  # 자리를 잃음 · 둘
        ("a b", (0,), ()),  # 지움
        ("1080p a 1080p", (0, 8), (0, 8)),  # 둘 다 자리 그대로
    ],
)
def test_resolution_spots_are_located(name: str, spots: tuple, expected: tuple) -> None:
    """해상도 글의 자리는 적어 둔 자리에 있으면 그것, 없으면 이름에 하나일 때만 그 자리여야 한다.

    해상도 글 "1080p" -> 위 표
    """
    assert locate_resolution(name, "1080p", spots) == expected


def test_following_shifts_the_spot_of_an_earlier_resolution() -> None:
    """두 해상도 글을 바꾸면 앞 글의 자리가 뒤 글이 늘어난 만큼 멀어져야 한다.

    "720p a 720p" · 자리 (0, 7) · 720p -> 1080p -> "1080p a 1080p" · 자리 (0, 8)
    """
    assert follow_resolution("720p a 720p", "720p", "1080p", (0, 7)) == ("1080p a 1080p", (0, 8))


# ================================================================ 설정 · 헤드리스


def test_setting_defaults_to_id_channel_title_resolution() -> None:
    """행이 없으면 fileNameTemplate이 기본 템플릿이어야 한다.

    빈 설정 DB -> "{video_id} {channel} {title} {resolution}"
    """
    write_settings({})
    assert settings_module.load_setting("fileNameTemplate") == DEFAULT


@pytest.mark.parametrize("value", ["{channel} - {title}", "녹화", "a" * 100])
def test_usable_template_is_read_as_is(value: str) -> None:
    """쓸 수 있는 템플릿이면 저장된 글 그대로 읽혀야 한다.

    위 목록 -> 그대로
    """
    write_settings({"fileNameTemplate": value})
    assert settings_module.load_setting("fileNameTemplate") == value


def test_empty_template_is_read_as_the_default() -> None:
    """빈 템플릿을 저장했으면 기본 템플릿으로 읽혀야 한다.

    "" -> "{video_id} {channel} {title} {resolution}"
    """
    write_settings({"fileNameTemplate": ""})
    assert settings_module.load_setting("fileNameTemplate") == DEFAULT


def test_new_card_item_has_no_file_name_yet() -> None:
    """ContentItem은 설정과 상관없이 파일 이름이 빈 채로 만들어져야 한다.

    설정 "{channel}" · ContentItem(...) -> file_name ""
    """
    write_settings({"fileNameTemplate": "{channel}"})
    item = ContentItem("", {}, [], 1080, "", "", "video", None)
    assert item.file_name == ""


def test_headless_ignores_the_template_setting(tmp_path: Path) -> None:
    """헤드리스는 설정의 템플릿을 따르지 않고 기본 템플릿 이름으로 받아야 한다.

    설정 "{channel}" · 헤드리스가 만든 아이템 -> 산출물 "제목 1080p.mp4"
    """
    write_settings({"fileNameTemplate": "{channel}"})
    metadata = {"title": "제목", "channelName": "채널", "createdDate": ""}
    result = (
        "https://chzzk.naver.com/video/1",
        metadata,
        [[1080, "u1"]],
        1080,
        "u1",
        str(tmp_path),
        None,
    )
    item = headless._build_item(result, "video", None)
    assert item is not None
    assert os.path.basename(item.output_path) == "제목 1080p.mp4"
