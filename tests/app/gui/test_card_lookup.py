"""되살린 카드의 재조회 게이트 (#228) — 받을 차례가 된 카드와 편집 창을 여는 카드만 조회한다.

실제 메인 창에서 다운로드 버튼과 편집 요청으로 시작한다. 조회 함수(`metadata_service.fetch_content`)와
다운로드 시작(`DownloadViewModel.start`)만 대역이다.
"""

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Never

import pytest
from PySide6.QtWidgets import QApplication

import app.system.settings as settings_module
import app.views.main_window as main_window_module
from app.viewmodels.card_lookup import matching_rep
from app.viewmodels.content_item import ContentItem
from app.viewmodels.item_state import ItemState
from app.views.main_window import VodDownloader
from core.chzzk import metadata_service
from core.chzzk.metadata_service import MetadataError
from core.media.representations import StreamEntry
from core.models.content import StreamKey
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels
from tests.support.card_db import saved_cards, sections_json, seed_cards

pytestmark = pytest.mark.usefixtures("restores_cards")


class Site:
    """조회 대역 — 영상 번호마다 해상도 목록이나 예외를 정하고, 조회한 번호를 적는다."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.reps: dict[str, list[int]] = {}
        self.errors: dict[str, str] = {}
        self.gate = threading.Event()  # 내리면 조회가 끝나지 않고 기다린다
        self.gate.set()

    def fetch(self, vod_url: str, _cookies: dict, path: str, api: object) -> tuple[tuple, str]:
        """`fetch_content` 자리 — 풀 스레드에서 불린다."""
        number = vod_url.rsplit("/", 1)[1]
        self.asked.append(number)
        assert self.gate.wait(10)
        if number in self.errors:
            raise MetadataError(self.errors[number], vod_url)
        reps = [
            [res, f"https://cdn.invalid/{number}/{res}"]
            for res in self.reps.get(number, [720, 1080])
        ]
        metadata = {"title": "조회한 제목", "channelName": "", "createdDate": "", "duration": 3600}
        return (vod_url, metadata, reps, reps[-1][0], reps[-1][1], path, None), "video"


@pytest.fixture(autouse=True)
def _drop_windows(qapp: QApplication) -> Iterator[None]:
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    class _FailingSession:
        def head(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

        get = head

    fake = Site()
    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr(metadata_service, "fetch_content", fake.fetch)
    yield fake
    fake.gate.set()


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[ContentItem]:
    """다운로드 시작 대역 — 카드를 적기만 한다."""
    calls: list[ContentItem] = []
    monkeypatch.setattr(
        main_window_module.DownloadViewModel, "start", lambda _self, item: calls.append(item)
    )
    return calls


@pytest.fixture
def restored(qtbot, site, started, tmp_path: Path) -> Callable[..., VodDownloader]:
    """카드를 저장해 두고 창을 켜는 함수 — 영상 번호는 카드 번호의 100배다."""

    def launch(*cards: dict) -> VodDownloader:
        settings_module.open_settings()
        rows = []
        for number, card in enumerate(cards, start=1):
            video = str(number * 100)
            rows.append(
                {
                    "id": number,
                    "url": f"https://chzzk.naver.com/video/{video}",
                    "video_no": video,
                    "download_path": str(tmp_path),
                    **card,
                }
            )
        seed_cards(rows)
        win = VodDownloader()
        qtbot.waitUntil(lambda: not win.cardKeeper.isRestoring(), timeout=10_000)
        QApplication.processEvents()
        return win

    return launch


def _items(win: VodDownloader) -> list[ContentItem]:
    return win.contentManager.model.items


def test_download_looks_up_only_the_card_whose_turn_came(qtbot, restored, site, started) -> None:
    """다운로드 버튼은 차례가 된 카드만 조회하고 저장해 둔 해상도로 시작해야 한다.

    720p로 저장한 카드 셋 -> 100만 조회, 받기 주소 = 100의 720. 첫 카드가 끝나면 200을 조회
    """
    win = restored({}, {}, {})
    win.downloadButton.click()
    qtbot.waitUntil(lambda: len(started) == 1)

    first = _items(win)[0]
    assert started == [first] and site.asked == ["100"]
    assert first.base_url == "https://cdn.invalid/100/720" and int(first.resolution) == 720
    assert not first.needs_lookup

    first.downloadState = DownloadState.FINISHED
    win.contentManager.finish(first, "00:00:01")
    qtbot.waitUntil(lambda: len(started) == 2)
    assert site.asked == ["100", "200"]


def test_missing_resolution_fails_instead_of_picking_another(
    qtbot, restored, site, started
) -> None:
    """저장해 둔 해상도가 없으면 받지 않고 실패로 바꾼 뒤 다음 카드로 가야 한다.

    720p 카드 둘, 100에는 1080뿐 -> 첫 카드 실패(다른 해상도를 고르라는 문구) · 720 그대로, 둘째 카드 시작
    """
    site.reps["100"] = [1080]
    win = restored({}, {})
    win.downloadButton.click()
    qtbot.waitUntil(lambda: len(started) == 1)

    first, second = _items(win)
    assert started == [second]
    assert first.downloadState is DownloadState.FAILED
    assert first.stateMessage.startswith("Stream not found · pick another resolution")
    assert int(first.resolution) == 720
    assert saved_cards()[0]["failure_key"] == "Stream for the selected resolution not found"


def test_deleted_video_turns_into_a_failure_with_its_reason(qtbot, restored, site, started) -> None:
    """지워졌거나 볼 수 없는 영상은 실패로 바뀌고 까닭이 카드에 보여야 한다.

    100 「Video not found」 · 200 「Viewing permission required」 -> 둘 다 실패 · 저마다의 문구 · 시작 0번
    """
    site.errors = {"100": "Video not found", "200": "Viewing permission required"}
    win = restored({}, {})
    win.downloadButton.click()
    qtbot.waitUntil(lambda: all(i.downloadState is DownloadState.FAILED for i in _items(win)))

    assert [item.stateMessage.split(" · ")[0] for item in _items(win)] == [
        "Video not found",
        "Viewing permission required",
    ]
    assert started == []


def test_editing_looks_up_that_card_and_then_opens_the_window(
    qtbot, restored, site, started
) -> None:
    """편집을 누르면 그 카드만 조회한 뒤 편집 창이 열리고 받기는 시작하지 않아야 한다.

    카드 둘에서 둘째 편집 -> 200만 조회, 둘째 카드의 편집 창
    """
    win = restored({}, {})
    second = _items(win)[1]
    win.listView.editRequested.emit(second)
    assert second.downloadState is ItemState.LOADING
    qtbot.waitUntil(lambda: win._editDialog is not None)

    assert win._editItem is second
    assert site.asked == ["200"] and started == []


def test_editing_a_card_without_its_resolution_lets_the_user_pick(
    qtbot, restored, site, started
) -> None:
    """저장해 둔 해상도가 없는 카드를 편집하면 창이 열리고 카드는 대기 그대로여야 한다.

    720p 카드, 목록은 1080뿐 -> 편집 창 열림 · 대기 · 해상도 720 · 늦게 온 크기 조회가 1080을 고르지 않음
    """
    site.reps["100"] = [1080]
    win = restored({})
    [item] = _items(win)
    win.listView.editRequested.emit(item)
    qtbot.waitUntil(lambda: win._editDialog is not None)
    win.listView.widgetFor(item)._onRepSizeFetched(0, "1 GB", item.unique_reps[0][1])

    assert item.downloadState is DownloadState.WAITING
    assert int(item.resolution) == 720 and item.needs_lookup


def test_late_size_of_an_older_list_is_dropped(qtbot, restored, site) -> None:
    """다시 조회해 목록이 바뀐 뒤에 온 앞 목록의 크기는 버려야 한다.

    720 카드, 목록 1080 -> 다시 조회해 720 · 1080. 0번에 다른 주소의 크기 -> 그대로, 같은 주소의 크기 -> 반영
    """
    site.reps["100"] = [1080]
    win = restored({})
    [item] = _items(win)
    lookups = win.contentManager.lookups
    seen = []
    lookups.request(item, seen.append)
    qtbot.waitUntil(lambda: len(seen) == 1)
    site.reps["100"] = [720, 1080]
    lookups.request(item, seen.append)
    qtbot.waitUntil(lambda: len(seen) == 2)
    widget = win.listView.widgetFor(item)
    before = item.unique_reps[0][-1]

    widget._onRepSizeFetched(0, "1 GB", "https://cdn.invalid/older")
    assert item.unique_reps[0][-1] == before
    widget._onRepSizeFetched(0, "3 GB", item.unique_reps[0][1])
    assert item.unique_reps[0][-1] == "3 GB"


def test_removing_a_card_during_its_lookup_lets_the_next_one_start(
    qtbot, restored, site, started
) -> None:
    """조회 중인 카드를 지우면 다음 카드로 가고, 되돌리면 대기로 돌아와야 한다.

    100 조회 중 지움 -> 200을 조회해 시작. 되돌리기 -> 첫 카드 대기 · 재조회 필요
    """
    site.gate.clear()
    win = restored({}, {})
    first, second = _items(win)
    win.downloadButton.click()
    qtbot.waitUntil(lambda: site.asked == ["100"])
    win.contentManager.removeItems([first])
    site.gate.set()
    qtbot.waitUntil(lambda: started == [second])

    win.contentManager.undoRemove()
    assert _items(win) == [first, second]
    assert first.downloadState is DownloadState.WAITING and first.needs_lookup


def test_stop_during_a_lookup_does_not_start_the_card(qtbot, restored, site, started) -> None:
    """조회하는 동안 중지 버튼을 누르면 조회가 끝나도 받지 않아야 한다.

    시작하자마자 조회 중에 중지 -> 버튼이 켜져 있었고 누른 뒤 꺼짐 · 시작 0번 · 카드 대기
    """
    site.gate.clear()
    win = restored({})
    [item] = _items(win)
    win.downloadButton.click()
    qtbot.waitUntil(lambda: site.asked == ["100"])
    assert win.stopButton.isEnabled()
    win.stopButton.click()
    assert not win.stopButton.isEnabled()
    lookups = win.contentManager.lookups
    assert lookups._dropped, "전제: 그만둔 조회의 결과가 아직 오지 않았다"
    site.gate.set()
    qtbot.waitUntil(lambda: not lookups._dropped)
    QApplication.processEvents()

    assert item.downloadState is DownloadState.WAITING
    assert started == []


def test_stopped_lookup_does_not_fail_the_card(qtbot, restored, site, started) -> None:
    """중지한 뒤 조회가 실패로 끝나도 카드는 대기로 남아야 한다.

    조회 중에 중지 -> 바로 대기, 조회 실패가 도착한 뒤에도 대기 · 저장된 상태 waiting
    """
    site.gate.clear()
    site.errors["100"] = "Failed to get DASH manifest"
    win = restored({})
    [item] = _items(win)
    win.downloadButton.click()
    qtbot.waitUntil(lambda: site.asked == ["100"])
    win.stopButton.click()
    assert item.downloadState is DownloadState.WAITING
    site.gate.set()
    qtbot.waitUntil(lambda: not win.contentManager.lookups._dropped)

    assert item.downloadState is DownloadState.WAITING
    assert [card["state"] for card in saved_cards()] == ["waiting"]


def test_card_keeps_its_place_when_its_first_lookup_ends(qtbot, restored, site, tmp_path) -> None:
    """새 카드의 조회가 끝나는 사이에 지운 카드를 되돌리면 제자리로 돌아와야 한다.

    조회 중인 A · 카드 B -> B 지움 -> A 조회 끝남 -> 되돌리기 -> A · B 차례
    """
    site.gate.clear()
    win = restored()
    manager = win.contentManager
    manager.fetchContent("https://chzzk.naver.com/video/100", {}, str(tmp_path))
    qtbot.waitUntil(lambda: site.asked == ["100"])
    url = "https://chzzk.naver.com/video/200"
    metadata = {"title": "B", "channelName": "", "createdDate": "", "duration": 60}
    second = ContentItem(url, metadata, [["720", "u"]], None, "", str(tmp_path), "video", None)
    manager.model.addItem(second)
    [first, _] = _items(win)
    manager.removeItems([second])
    site.gate.set()
    qtbot.waitUntil(lambda: _items(win) != [first])
    [done] = _items(win)

    manager.undoRemove()
    assert _items(win) == [done, second]


def test_unverified_sections_are_checked_again(qtbot, restored, site, monkeypatch) -> None:
    """길이를 확인하지 못한 구간 카드는 재조회 뒤 구간을 다시 맞춰야 한다. -> 맞추기 요청 1번"""
    win = restored({"sections": sections_json((1.0, 2.0), check="unverified")})
    [item] = _items(win)
    asked: list[ContentItem] = []
    monkeypatch.setattr(win.contentManager._sectionRefitter, "request", asked.append)
    win.listView.editRequested.emit(item)
    qtbot.waitUntil(lambda: win._editDialog is not None)

    assert asked == [item]


def _entry(width: int, height: int, rate: float, bandwidth: int, original: bool) -> StreamEntry:
    return StreamEntry(
        min(width, height),
        "u",
        frame_rate=rate,
        original=original,
        stream=StreamKey(width, height, rate, bandwidth),
    )


@pytest.mark.parametrize("picked", range(4))
def test_same_resolution_is_told_apart_by_its_stream(picked: int) -> None:
    """짧은 변이 같은 항목이 여럿이면 저장해 둔 스트림과 같은 것을 찾아야 한다.

    1080 30fps · 60fps 낮은 대역폭 · 60fps 높은 대역폭(원본) · 세로 60fps -> 저마다 자기 자신
    """
    reps = [
        _entry(1920, 1080, 30.0, 4_000_000, False),
        _entry(1920, 1080, 60.0, 6_000_000, False),
        _entry(1920, 1080, 60.0, 9_000_000, True),
        _entry(1080, 1920, 60.0, 6_000_000, False),
    ]
    item = ContentItem("u", {}, reps, None, "", "", "m3u8", None)
    item.select_rep(reps[picked])

    assert matching_rep(item, list(reps)) is reps[picked]


def test_other_frame_rate_is_not_the_same_choice() -> None:
    """해상도가 같아도 표시 프레임률이 다르면 없는 것으로 봐야 한다. 1080 60fps, 목록 1080 30fps -> None"""
    item = ContentItem("u", {}, [], 1080, "", "", "m3u8", None)
    item.selected_frame_rate = 60.0

    assert matching_rep(item, [_entry(1920, 1080, 30.0, 1, False)]) is None
