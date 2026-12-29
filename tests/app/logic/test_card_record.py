"""카드와 저장 값의 변환 게이트 (#228) — 되살린 값 · 저장하지 않는 값 · 깨진 값."""

import dataclasses
from fractions import Fraction

import pytest

from app.section_input.basis import SectionBasis
from app.viewmodels.card_record import BROKEN_ROW, item_of, row_of, without_query
from app.viewmodels.content_item import ContentItem
from app.viewmodels.item_state import ItemState
from app.viewmodels.name_template import fill_file_name
from core.media.representations import StreamEntry
from core.models.content import StreamKey
from core.models.download_state import DownloadState
from core.models.plan import TimeRange

SECRET = "dummy-signature"  # 주소에 붙은 서명 자리 — 실제 값이 아니다


def _item() -> ContentItem:
    stream = StreamKey(1920, 1080, 60.0, 8_000_000, 7_000_000)
    entry = StreamEntry(
        1080, f"https://cdn.invalid/1080.mp4?sign={SECRET}", frame_rate=60.0, stream=stream
    )
    item = ContentItem(
        f"https://chzzk.naver.com/video/100?token={SECRET}",
        {
            "title": "제목",
            "channelName": "채널",
            "channelImageUrl": f"https://img.invalid/c.png?type=f120&sign={SECRET}",
            "thumbnailImageUrl": f"https://img.invalid/t.jpg?sign={SECRET}",
            "createdDate": "2026-08-01 10:00:00",
            "duration": 3600,
        },
        [entry],
        1080,
        entry[1],
        "saved",
        "video",
        f'{{"path": "https://cdn.invalid/live?sign={SECRET}"}}',
    )
    fill_file_name(item, "{title} {resolution}")
    item.card_id, item.position, item.added_at = 7, 3.5, "2026-08-02T10:00:00+09:00"
    return item


def test_restored_card_has_the_values_it_was_saved_with() -> None:
    """저장했다가 되살린 카드는 보이는 값 · 편집한 값 · 구간이 같고 다시 조회할 카드여야 한다.

    1080p 60fps · 이름을 고침 · 구간 둘 -> 같은 값, 받기 주소 없음, needs_lookup 켜짐
    """
    item = _item()
    item.file_name = "고친 이름"
    item.total_size = "1.5 GB"
    item.selections = (TimeRange(1.0, 2.5), TimeRange(10.0, 20.0))
    item.section_frame_rate = Fraction(60000, 1001)
    item.section_verified = (item.selections, SectionBasis(Fraction(60000, 1001), 3600.0))

    back = item_of(row_of(item))

    for name in (
        "title",
        "channel_name",
        "live_open_date",
        "duration",
        "download_path",
        "content_type",
        "resolution",
        "resolution_tag",
        "selected_frame_rate",
        "stream",
        "file_name",
        "name_template",
        "name_fields",
        "total_size",
        "selections",
        "section_frame_rate",
        "section_verified",
        "downloadState",
        "card_id",
        "position",
        "added_at",
    ):
        assert getattr(back, name) == getattr(item, name), name
    assert not back.is_auto_name()
    assert back.needs_lookup and back.base_url == "" and back.unique_reps == []


def test_addresses_with_signatures_are_not_saved() -> None:
    """저장 값에는 받기 주소 · 재생 정보 · 주소의 서명이 없어야 한다.

    영상 · 이미지 · 받기 주소와 재생 정보에 서명 -> 저장 값 어디에도 서명과 받기 주소 없음, 이미지 크기 값은 남음
    """
    row = row_of(_item())

    assert SECRET not in repr(row) and "cdn.invalid" not in repr(row)
    assert row.url == "https://chzzk.naver.com/video/100"
    assert row.channel_image_url == "https://img.invalid/c.png?type=f120"


def test_without_query_drops_the_fragment() -> None:
    """주소의 조각(#)도 빠져야 한다. `…/a#token=x` -> `…/a`"""
    assert without_query("https://img.invalid/a#token=x") == "https://img.invalid/a"


@pytest.mark.parametrize(
    ("state", "saved", "restored"),
    [
        (DownloadState.WAITING, "waiting", DownloadState.WAITING),
        (ItemState.LOADING, "waiting", DownloadState.WAITING),
        (DownloadState.RUNNING, "paused", DownloadState.WAITING),
        (DownloadState.PAUSED, "paused", DownloadState.WAITING),
        (DownloadState.FINISHED, "finished", DownloadState.FINISHED),
        (DownloadState.FAILED, "failed", DownloadState.FAILED),
    ],
)
def test_state_after_restart(state: object, saved: str, restored: object) -> None:
    """상태마다 정한 글로 저장되고 정한 상태로 되살아나야 한다. 받던 카드는 대기다."""
    item = _item()
    item.downloadState = state

    row = row_of(item)

    assert row.state == saved
    assert item_of(row).downloadState is restored


def test_failed_card_shows_its_reason_again() -> None:
    """실패 카드는 까닭의 키로 저장되고 되살리면 까닭 문구가 있어야 한다.

    키 Video not found -> 문구 첫 줄 「Video not found · check the URL」
    """
    item = _item()
    item.downloadState = DownloadState.FAILED
    item.failure_key = "Video not found"

    back = item_of(row_of(item))

    assert back.stateMessage.splitlines()[0] == "Video not found · check the URL"


def test_finished_card_keeps_its_file_and_size() -> None:
    """완료 카드는 파일 경로 · 크기 · 걸린 시간이 남아야 한다."""
    item = _item()
    item.downloadState = DownloadState.FINISHED
    item.output_path, item.output_bytes, item.download_time = "saved/a.mp4", 1234, "00:01:02"

    back = item_of(row_of(item))

    assert (back.output_path, back.output_bytes, back.download_time) == (
        "saved/a.mp4",
        1234,
        "00:01:02",
    )


@pytest.mark.parametrize(
    "broken",
    [
        {"state": "?"},
        {"state": None},
        {"url": "not a url"},
        {"video_no": "999"},
        {"title": None},
        {"failure_key": b"\x80"},
        {"added_date": "어제"},
        {"resolution": "높음"},
        {"sections": "{"},
        {"sections": '{"ranges": [[2, 1]]}'},
        {"section_paths": "x"},
        {"stream": '{"width": 1}'},
        {"stream": '{"width": 1, "height": 1, "frame_rate": null, "bandwidth": "x"}'},
        {"position": float("inf")},
        {"frame_rate": float("inf")},
        {"frame_rate": 0},
        {"duration": "길다"},
    ],
    ids=lambda broken: "-".join(f"{key}={value}" for key, value in broken.items()),
)
def test_broken_value_raises_a_known_error(broken: dict) -> None:
    """칸 하나가 깨진 행은 `BROKEN_ROW`의 예외를 내야 한다."""
    row = dataclasses.replace(row_of(_item()), **broken)

    with pytest.raises(BROKEN_ROW):
        item_of(row)
