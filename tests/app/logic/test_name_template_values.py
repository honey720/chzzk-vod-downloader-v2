"""카드에서 꺼내는 파일명 템플릿 값 · 등록 때 채우는 파일 이름 · 해상도 따라가기 · 설정 값 · 헤드리스 (#648)."""

import os
from datetime import date
from pathlib import Path

import pytest

import app.system.settings as settings_module
import scripts.headless_download as headless
from app.viewmodels.data import ContentItem
from app.viewmodels.name_template import (
    begin_file_name,
    ensure_file_name,
    fill_file_name,
    name_fields,
    preview_name,
)
from core.media.representations import StreamEntry
from core.utils.paths import NameFields, build_section_output_paths, release_output_paths
from tests.support.settings_db import write_settings

DEFAULT = "{video_id} {channel} {title} {resolution}"  # 기본 템플릿(오너 2026-12-02)
REGISTERED = date(2026, 12, 1)  # 카드를 등록한 날
STARTED = date(2026, 12, 3)  # 받기를 시작한 날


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
    """그 템플릿으로 REGISTERED에 등록한 카드."""
    item = _item(**values)
    fill_file_name(item, template, REGISTERED)
    return item


def _pick(item: ContentItem, resolution: int) -> None:
    """카드의 해상도를 고른다 — 카드 위젯 · 편집 창이 쓰는 고르기다."""
    item.select_rep(next(rep for rep in item.unique_reps if rep[0] == resolution))


def test_fields_come_from_the_card() -> None:
    """카드의 날짜 · URL 번호 · 채널명과 넘긴 날이 토큰 값이어야 한다.

    2026-11-30 18:00:00 · video/1234567 · 「채널」 · 2026-12-01
    -> 2026-11-30 · 2026-12-01 · 1234567 · 채널
    """
    assert name_fields(_item(), REGISTERED) == NameFields(
        live_date="2026-11-30",
        download_date="2026-12-01",
        video_id="1234567",
        channel="채널",
    )


def test_clip_id_is_the_video_id() -> None:
    """클립 URL이면 클립 id가 영상 id여야 한다.

    www.chzzk.naver.com/clips/AbC12?x=1 -> "AbC12"
    """
    item = _item(url="https://www.chzzk.naver.com/clips/AbC12?x=1")
    assert name_fields(item).video_id == "AbC12"


@pytest.mark.parametrize("date", ["Unknown Date", "", None, "30.11.2026"])
def test_unknown_date_is_empty(date: object) -> None:
    """카드 날짜를 모르면 업로드 시간이 빈 글이어야 한다.

    "Unknown Date" · "" · None · 다른 꼴 -> ""
    """
    assert name_fields(_item(date=date)).live_date == ""


@pytest.mark.parametrize("channel", ["Unknown Channel", "", None])
def test_unknown_channel_is_empty(channel: object) -> None:
    """채널명을 모르면 채널이 빈 글이어야 한다.

    조회 기본값 "Unknown Channel" · "" · None -> ""
    """
    assert name_fields(_item(channel=channel)).channel == ""


def test_unrecognised_url_has_no_video_id() -> None:
    """치지직 영상 주소가 아니면 영상 id가 빈 글이어야 한다.

    "https://example.com/1" -> ""
    """
    assert name_fields(_item(url="https://example.com/1")).video_id == ""


def test_preview_is_the_file_name_of_a_whole_download() -> None:
    """미리 보기는 그 카드를 받을 때의 파일 이름이어야 한다.

    "[{live_date}] {channel} {title} {resolution}" -> "[2026-11-30] 채널 제목 1080p.mp4"
    """
    shown = preview_name("[{live_date}] {channel} {title} {resolution}", _item())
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
        ("[{live_date}] {title}", "[2026-11-30] 제목"),
        ("{title} {download_date}", "제목 2026-12-01"),
        ("{channel}", "채널"),
        ("{resolution} {title} {resolution}", "1080p 제목 1080p"),
    ],
)
def test_user_template_fills_the_name(template: str, expected: str) -> None:
    """사용자 템플릿으로 등록하면 파일 이름이 그 템플릿을 카드 값으로 푼 것이어야 한다.

    위 표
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
    assert ensure_file_name(item) == "1234567 채널 제목 1080p"


# ================================================================ 자동 이름 · 고친 이름


def test_registered_name_is_automatic() -> None:
    """등록한 카드는 이름이 자동 이름이고 등록 때 템플릿을 들고 있어야 한다.

    템플릿 "[{live_date}] {title}" -> name_template 그 글, is_auto_name() 참
    """
    item = _filled("[{live_date}] {title}")
    assert item.name_template == "[{live_date}] {title}"
    assert item.file_name == item.auto_file_name() == "[2026-11-30] 제목"
    assert item.is_auto_name()


def test_automatic_name_is_rebuilt_when_the_resolution_changes() -> None:
    """자동 이름이면 해상도를 바꿀 때 이름 전체를 새로 만들어야 한다.

    "1234567 채널 제목 1080p" · 720 고름 -> "1234567 채널 제목 720p" · 1080 -> 처음 이름
    """
    item = _filled()
    _pick(item, 720)
    assert item.file_name == "1234567 채널 제목 720p"
    _pick(item, 1080)
    assert item.file_name == "1234567 채널 제목 1080p"


def test_edited_name_stays_when_the_resolution_changes() -> None:
    """고친 이름이면 해상도를 바꿔도 이름 안의 해상도 글까지 그대로여야 한다.

    "새 1080p 편집"으로 고침 · 720 고름 -> "새 1080p 편집"
    """
    item = _filled()
    item.file_name = "새 1080p 편집"
    assert not item.is_auto_name()
    _pick(item, 720)
    assert item.file_name == "새 1080p 편집"


def test_name_edited_back_to_the_automatic_name_is_automatic_again() -> None:
    """고쳤다가 자동 이름과 같게 되돌리면 다시 자동이어야 한다.

    "다른 이름" → "1234567 채널 제목 1080p" · 720 고름 -> "1234567 채널 제목 720p"
    """
    item = _filled()
    item.file_name = "다른 이름"
    item.file_name = "1234567 채널 제목 1080p"
    assert item.is_auto_name()
    _pick(item, 720)
    assert item.file_name == "1234567 채널 제목 720p"


def test_same_text_in_the_title_is_not_touched() -> None:
    """제목에 해상도와 같은 글이 있어도 자동 이름은 제목을 그대로 두고 템플릿 자리만 바뀌어야 한다.

    제목 「1080p 다시보기」 · 720 고름 -> "1234567 채널 1080p 다시보기 720p"
    """
    item = _filled(title="1080p 다시보기")
    _pick(item, 720)
    assert item.file_name == "1234567 채널 1080p 다시보기 720p"


def test_card_keeps_the_template_it_was_registered_with(tmp_path: Path) -> None:
    """등록한 뒤 설정 템플릿을 바꿔도 카드의 자동 이름은 등록 때 템플릿을 써야 한다.

    "{title} {resolution}"로 등록 → 설정 "{channel}" · 720 고름 -> "제목 720p"
    """
    item = _filled("{title} {resolution}")
    write_settings({"fileNameTemplate": "{channel}"})
    _pick(item, 720)
    assert item.file_name == "제목 720p"


def test_template_without_resolution_keeps_the_name() -> None:
    """템플릿에 {resolution}이 없으면 해상도를 바꿔도 이름이 그대로여야 한다.

    "{title}" · 제목 「1080p」 · 720 고름 -> "1080p"
    """
    item = _filled("{title}", title="1080p")
    _pick(item, 720)
    assert item.file_name == "1080p"


# ================================================================ 이름 안 해상도 글


def _streams_item() -> ContentItem:
    """1080p 둘(원본 60fps · 30fps)과 720p — 원본 60fps를 고른 채다."""
    metadata = {"title": "제목", "channelName": "채널", "createdDate": "2026-11-30 18:00:00"}
    reps = [
        StreamEntry(720, "u7", frame_rate=30.0),
        StreamEntry(1080, "u2", frame_rate=30.0),
        StreamEntry(1080, "u1", frame_rate=59.94, original=True),
    ]
    item = ContentItem(
        "https://chzzk.naver.com/video/1234567", metadata, reps, 1080, "u1", "", "video", None
    )
    item.select_rep(reps[2])
    return item


def test_resolution_in_the_name_has_no_source_or_frame_rate() -> None:
    """원본 · 60fps 항목을 골라도 이름의 {resolution}은 「1080p」만이어야 한다.

    1080p(원본) 60fps 고름 · "{title} {resolution}" -> "제목 1080p"
    """
    item = _streams_item()
    assert item.resolution_tag, "전제 — 원본 표시가 붙는 항목이다"
    fill_file_name(item, "{title} {resolution}")
    assert item.file_name == "제목 1080p"
    assert preview_name("{title} {resolution}", item) == "제목 1080p.mp4"


def test_section_files_of_a_source_stream_end_with_the_plain_resolution(tmp_path: Path) -> None:
    """원본 · 60fps 항목의 구간 파일 이름도 해상도 글이 「1080p」만이어야 한다.

    1080p(원본) 60fps · "{title} {resolution}" · 구간 둘 -> "제목 1080p_1.mp4" · "제목 1080p_2.mp4"
    """
    item = _streams_item()
    fill_file_name(item, "{title} {resolution}")
    paths = build_section_output_paths(str(tmp_path), item.file_name, item.resolution, 2, "{title}")
    release_output_paths(paths)
    assert [os.path.basename(path) for path in paths] == ["제목 1080p_1.mp4", "제목 1080p_2.mp4"]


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


# ================================================================ 받은 날짜 {download_date}


def test_download_date_is_the_day_the_download_starts() -> None:
    """자동 이름 카드는 받기를 처음 시작한 날로 {download_date}를 다시 적어야 한다.

    "{title} {download_date}"로 12-01 등록 -> "제목 2026-12-01", 12-03 시작 -> "제목 2026-12-03"
    """
    item = _filled("{title} {download_date}")
    assert item.file_name == "제목 2026-12-01", "전제 — 등록한 날로 미리 채운다"
    assert begin_file_name(item, STARTED) == "제목 2026-12-03"
    assert item.is_auto_name()


def test_edited_name_keeps_its_text_when_the_download_starts() -> None:
    """고친 이름 카드는 받기를 시작해도 이름이 그대로여야 한다.

    "{title} {download_date}"로 12-01 등록 · 이름 "내 이름" · 12-03 시작 -> "내 이름"
    """
    item = _filled("{title} {download_date}")
    item.file_name = "내 이름"
    assert begin_file_name(item, STARTED) == "내 이름"


def test_second_start_keeps_the_first_download_date() -> None:
    """다시 시작(다시 시도 · 이어받기)하면 처음 시작한 날이 그대로여야 한다.

    12-03 시작 -> "제목 2026-12-03", 12-05 다시 시작 -> "제목 2026-12-03"
    """
    item = _filled("{title} {download_date}")
    begin_file_name(item, STARTED)
    assert begin_file_name(item, date(2026, 12, 5)) == "제목 2026-12-03"


def test_name_without_download_date_is_the_same_after_the_start() -> None:
    """{download_date}가 없는 템플릿의 자동 이름은 받기를 시작해도 같아야 한다.

    기본 템플릿 등록 -> "1234567 채널 제목 1080p", 12-03 시작 -> 같은 이름
    """
    item = _filled()
    assert begin_file_name(item, STARTED) == "1234567 채널 제목 1080p"
