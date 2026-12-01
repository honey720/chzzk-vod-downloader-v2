"""카드에서 꺼내는 파일명 템플릿 값 · 편집 창 앞뒤 글 · 설정 값 · 헤드리스의 기본 템플릿 (#648)."""

import os
from datetime import datetime
from pathlib import Path

import pytest

import app.system.settings as settings_module
import scripts.headless_download as headless
from app.viewmodels.data import ContentItem
from app.viewmodels.name_template import around_title, name_fields, preview_name
from core.utils.paths import NameFields
from tests.support.settings_db import write_settings

NOW = datetime(2026, 12, 1, 20, 15, 59)


def _item(
    url: str = "https://chzzk.naver.com/video/1234567",
    date: object = "2026-11-30 18:00:00",
    channel: object = "채널",
    template: str = "{title} {resolution}",
) -> ContentItem:
    """1080p 카드 하나 — 제목 「제목」."""
    metadata = {"title": "제목", "channelName": channel, "createdDate": date}
    item = ContentItem(url, metadata, [[1080, "u1"]], 1080, "u1", "", "video", None)
    item.name_template = template
    return item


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


# ================================================================ 편집 창 앞뒤 글


@pytest.mark.parametrize(
    ("resolution", "tag", "sections", "expected"),
    [
        (1080, "", 0, " 1080p.mp4"),
        (720, "(원본)", 0, " 720p(원본).mp4"),
        (1080, "(원본)", 1, " 1080p_1.mp4"),
        (480, "", 3, " 480p_1.mp4 …"),
    ],
)
def test_default_template_shows_only_the_tail(
    resolution: int, tag: str, sections: int, expected: str
) -> None:
    """기본 템플릿이면 앞 글이 비고 뒤 글이 파일 이름의 꼬리여야 한다(구간에는 원본 표시 없음, 둘 이상이면 「…」).

    1080 전체 · 720 원본 전체 · 1080 원본 구간 1 · 480 구간 3
    -> " 1080p.mp4" · " 720p(원본).mp4" · " 1080p_1.mp4" · " 480p_1.mp4 …"
    """
    assert around_title(_item(), "제목", resolution, tag, sections, NOW) == ("", expected)


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("[{channel}] {title} {video_id}", ("[채널] ", " 1234567.mp4")),
        ("{title}", ("", ".mp4")),
        ("{title}-{title}", ("", "-새 이름.mp4")),
        ("{channel} {upload_date}", ("", " → 채널 2026-11-30.mp4")),
        ("", ("", " → video.mp4")),
    ],
)
def test_text_around_the_title_follows_the_card_template(
    template: str, expected: tuple[str, str]
) -> None:
    """앞뒤 글이 카드의 템플릿에서 첫 {title} 앞과 뒤여야 한다.

    칸 글 「새 이름」, {title} 하나 · 둘 · 없음 -> 위 표
    """
    item = _item(template=template)
    assert around_title(item, "새 이름", 1080, "", 0, NOW) == expected


# ================================================================ 설정 · 헤드리스


def test_setting_defaults_to_the_old_name() -> None:
    """행이 없으면 fileNameTemplate이 기본 템플릿이어야 한다.

    빈 설정 DB -> "{title} {resolution}"
    """
    write_settings({})
    assert settings_module.load_setting("fileNameTemplate") == "{title} {resolution}"


@pytest.mark.parametrize("value", ["{channel} - {title}", "", "녹화", "a" * 100])
def test_usable_template_is_read_as_is(value: str) -> None:
    """쓸 수 있는 템플릿이면 저장된 글 그대로 읽혀야 한다.

    위 목록 -> 그대로
    """
    write_settings({"fileNameTemplate": value})
    assert settings_module.load_setting("fileNameTemplate") == value


def test_new_card_item_has_the_default_template() -> None:
    """ContentItem의 템플릿은 설정과 상관없이 기본 템플릿이어야 한다.

    설정 "{channel}" · ContentItem(...) -> "{title} {resolution}"
    """
    write_settings({"fileNameTemplate": "{channel}"})
    item = ContentItem("", {}, [], 1080, "", "", "video", None)
    assert item.name_template == "{title} {resolution}"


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
