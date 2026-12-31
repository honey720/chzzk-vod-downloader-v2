"""카드 저장과 되살리기 게이트 (#228) — 실제 메인 창에서 목록 조작이 DB에 남는지, 다시 켜면 그대로인지.

카드는 모델에 넣고 지운다(`model.addItem` · `contentManager.removeItems`). 저장된 값은 제품 함수 없이 읽는다
(`tests/support/card_db.py`). 앱 프로세스를 강제로 끝내는 테스트는 `test_card_restart.py`에 있다.
"""

import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Never

import pytest
from PySide6.QtWidgets import QApplication

import app.system.settings as settings_module
from app.system import card_store
from app.viewmodels import card_keeper
from app.viewmodels.content_item import ContentItem
from app.viewmodels.item_state import ItemState
from app.views.main_window import VodDownloader
from core.chzzk import metadata_service
from core.models.download_state import DownloadState
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels
from tests.support.card_db import saved_cards, saved_history, sections_json, seed_card, seed_cards

pytestmark = pytest.mark.usefixtures("restores_cards")


@pytest.fixture(autouse=True)
def _drop_windows(qapp: QApplication) -> Iterator[None]:
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture(autouse=True)
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """영상 정보 조회와 이미지 · 크기 요청을 막고, 조회한 주소를 적는다."""

    class _FailingSession:
        def head(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

        get = head

    asked: list[str] = []

    def fetch(vod_url: str, *_args: object, **_kwargs: object) -> Never:
        asked.append(vod_url)
        raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr(metadata_service, "fetch_content", fetch)
    return asked


@pytest.fixture
def seed() -> Callable[..., None]:
    """카드 테이블이 있는 DB를 만든 뒤 카드를 쓰는 함수."""
    settings_module.open_settings()
    return seed_cards


def _item(title: str, state: DownloadState | ItemState = DownloadState.WAITING) -> ContentItem:
    item = ContentItem(
        "https://chzzk.naver.com/video/1",
        {"title": title, "channelName": "채널", "createdDate": "", "duration": 60},
        [["1080", "u1"], ["720", "u2"]],
        None,
        "",
        "",
        "video",
        None,
    )
    item.downloadState = state
    return item


def _titles(win: VodDownloader) -> list[str]:
    return [item.title for item in win.contentManager.model.items]


def _screen_titles(win: VodDownloader) -> list[str]:
    layout = win.listView._layout
    widgets = [layout.itemAt(n).widget() for n in range(layout.count())]
    return [w.item.title for w in widgets if w is not None]


def _open(qtbot, wait: bool = True) -> VodDownloader:
    win = VodDownloader()
    if wait:
        qtbot.waitUntil(lambda: not win.cardKeeper.isRestoring(), timeout=20_000)
        QApplication.processEvents()
    return win


def _add(win: VodDownloader, *titles: str) -> list[ContentItem]:
    items = [_item(title) for title in titles]
    for item in items:
        win.contentManager.model.addItem(item)
    QApplication.processEvents()
    return items


# ---- 바뀔 때마다 저장 ----


def test_added_and_edited_and_removed_cards_are_saved_at_once(qtbot) -> None:
    """카드를 추가 · 편집 · 삭제하면 저장된 카드가 바로 목록과 같아야 한다.

    A · B · C 추가 -> 셋. B의 구간 · 이름 바꿈 -> 그 값. A 지움 -> B · C. 되돌리기 -> A · B · C
    """
    win = _open(qtbot)
    first, second, _third = _add(win, "A", "B", "C")
    assert [card["title"] for card in saved_cards()] == ["A", "B", "C"]
    assert [card["resolution"] for card in saved_cards()] == [1080] * 3

    second.file_name = "고친 이름"
    win.contentManager.model.notifyChanged(second)
    assert saved_cards()[1]["file_name"] == "고친 이름"

    win.contentManager.removeItems([first])
    assert [card["title"] for card in saved_cards()] == ["B", "C"]

    win.contentManager.undoRemove()
    assert [card["title"] for card in saved_cards()] == ["A", "B", "C"]
    assert _titles(win) == ["A", "B", "C"]


def test_order_survives_when_a_card_comes_back_to_the_middle(qtbot) -> None:
    """가운데 카드를 지웠다가 되돌리면 저장된 차례도 가운데여야 한다.

    A · B · C에서 B를 지우고 D를 추가한 뒤 되돌림 -> 저장 · 다시 켠 목록 모두 A · B · C · D
    """
    win = _open(qtbot)
    _first, second, _third = _add(win, "A", "B", "C")
    win.contentManager.removeItems([second])
    _add(win, "D")
    win.contentManager.undoRemove()

    assert [card["title"] for card in saved_cards()] == ["A", "B", "C", "D"]
    assert _titles(_open(qtbot)) == ["A", "B", "C", "D"]


def test_state_changes_are_saved_and_progress_is_not(qtbot, monkeypatch) -> None:
    """상태가 바뀔 때는 저장하고 진행 값만 바뀐 통지로는 쓰지 않아야 한다.

    받는 중 -> paused. 진행 통지 5번 -> 쓰기 0번. 완료 -> finished
    """
    win = _open(qtbot)
    [item] = _add(win, "A")
    item.downloadState = DownloadState.RUNNING
    win.contentManager.start(item)
    assert saved_cards()[0]["state"] == "paused"

    writes: list[object] = []
    real = card_store.write_cards
    monkeypatch.setattr(
        card_store, "write_cards", lambda changes: (writes.append(changes), real(changes))[1]
    )
    for step in range(5):
        item.download_progress = step * 10
        win.contentManager.model.notifyChanged(item)
    assert writes == []

    item.downloadState = DownloadState.FINISHED
    win.contentManager.model.notifyChanged(item)
    assert saved_cards()[0]["state"] == "finished"


def test_size_that_arrives_later_is_saved(qtbot, monkeypatch: pytest.MonkeyPatch) -> None:
    """추가한 카드의 파일 크기가 뒤에 도착하면 저장된 카드에도 그 크기가 있어야 한다.

    응답을 막고 A 추가 -> 크기 글 빈 글. 응답 3GB를 보냄 -> 크기 글 「3.00 GB」
    """
    arrived = threading.Event()

    class _Response:
        headers = {"content-length": str(3 * 1024**3)}

        def raise_for_status(self) -> None:
            """성공 응답이라 아무것도 하지 않는다."""

    class _Session:
        def head(self, *_args: object, **_kwargs: object) -> _Response:
            assert arrived.wait(10)
            return _Response()

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _Session())
    win = _open(qtbot)
    try:
        _add(win, "A")
        assert [card["size_text"] for card in saved_cards()] == [""]
    finally:
        arrived.set()

    qtbot.waitUntil(lambda: saved_cards()[0]["size_text"] == "3.00 GB", timeout=5000)


def test_loading_placeholder_is_not_saved(qtbot) -> None:
    """영상 정보를 조회하는 중인 자리표시 카드는 저장하지 않아야 한다. -> 저장된 카드 0장"""
    win = _open(qtbot)
    win.contentManager.model.addItem(_item("조회 중", ItemState.LOADING))

    assert saved_cards() == []


def test_history_has_one_row_for_each_download(qtbot) -> None:
    """다운로드마다 이력이 한 행 생기고 결과가 적혀야 한다.

    완료 · 실패 · 멈춤 -> finished · failed · stopped, 카드를 지워도 세 행
    """
    win = _open(qtbot)
    items = _add(win, "A", "B", "C")
    manager = win.contentManager
    ends = (DownloadState.FINISHED, DownloadState.FAILED, DownloadState.WAITING)
    for item, end in zip(items, ends, strict=True):
        item.downloadState = DownloadState.RUNNING
        manager.itemStarted.emit(item)
        item.downloadState = end
        if end is DownloadState.WAITING:
            manager.itemStopped.emit(item)
        else:
            manager.itemFinished.emit(item, end is DownloadState.FINISHED)
    manager.removeItems(items)

    assert [(row["title"], row["result"]) for row in saved_history()] == [
        ("A", "finished"),
        ("B", "failed"),
        ("C", "stopped"),
    ]


# ---- 되살리기 ----


def test_cards_come_back_without_any_request(qtbot, seed, lookups) -> None:
    """저장된 카드는 켤 때 차례 · 상태 그대로 되살아나고 영상 정보를 조회하지 않아야 한다.

    대기 · 받던 중 · 완료 · 실패(까닭 있음) -> 대기 · 대기 · 완료 · 실패, 조회 0번, 저장 값 그대로
    """
    seed(
        [
            {"id": 4, "position": 1.0, "title": "대기"},
            {"id": 3, "position": 2.0, "title": "받던 중", "state": "paused"},
            {"id": 2, "position": 3.0, "title": "완료", "state": "finished", "output_bytes": 5},
            {
                "id": 1,
                "position": 4.0,
                "title": "실패",
                "state": "failed",
                "failure_key": "Video not found",
            },
        ]
    )
    before = saved_cards()

    win = _open(qtbot)
    win.contentManager.threadpool.waitForDone(5000)

    items = win.contentManager.model.items
    assert [(item.title, item.downloadState) for item in items] == [
        ("대기", DownloadState.WAITING),
        ("받던 중", DownloadState.WAITING),
        ("완료", DownloadState.FINISHED),
        ("실패", DownloadState.FAILED),
    ]
    assert _screen_titles(win) == ["대기", "받던 중", "완료", "실패"]
    assert items[3].stateMessage.startswith("Video not found")
    assert lookups == []
    assert saved_cards() == before
    assert not win.runResult.isShown()


def test_card_added_after_restore_gets_a_new_number(qtbot, seed) -> None:
    """되살린 뒤 추가한 카드는 저장된 카드를 덮지 않아야 한다.

    번호 1 · 9(9는 깨짐) -> 새 카드 번호 10, 저장된 카드 3장
    """
    seed([{"id": 1, "title": "A"}, {"id": 9, "title": "깨짐", "state": "?"}])
    win = _open(qtbot)

    [item] = _add(win, "새 카드")

    assert item.card_id == 10
    assert [card["title"] for card in saved_cards()] == ["A", "깨짐", "새 카드"]


def test_broken_card_is_skipped_alone(qtbot, seed, caplog: pytest.LogCaptureFixture) -> None:
    """값이 깨진 카드는 그 카드만 빠지고 번호만 로그에 남아야 한다.

    셋 가운데 둘째의 구간이 깨짐 -> 목록 A · C, 로그에 번호 2, 제목 · 주소 없음, DB에는 세 장
    """
    seed([{"id": 1, "title": "A"}, {"id": 2, "title": "비밀 제목", "sections": "{"}])
    seed_card(3, title="C")

    with caplog.at_level(logging.INFO):
        win = _open(qtbot)

    assert _titles(win) == ["A", "C"]
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING and "건너뜀" in r.message]
    assert "번호 2" in record.message
    assert "비밀 제목" not in caplog.text and "chzzk.naver.com" not in record.message
    assert len(saved_cards()) == 3


@pytest.mark.parametrize("paths", ['"/a/b"', "null", '{"a": 1}', "3"])
def test_section_paths_that_are_not_a_list_break_only_their_card(qtbot, seed, paths: str) -> None:
    """구간 파일 경로가 배열이 아닌 카드는 그 카드만 빠지고 저장된 행은 그대로여야 한다.

    셋 가운데 둘째의 경로가 글 · null · 사전 · 숫자 -> 목록 A · C, DB의 세 행은 켜기 전과 같음
    """
    seed([{"id": 1, "title": "A"}, {"id": 2, "title": "B", "section_paths": paths}])
    seed_card(3, title="C", section_paths='["/a/1", "/a/2"]')
    before = saved_cards()

    win = _open(qtbot)

    assert _titles(win) == ["A", "C"]
    assert win.contentManager.model.items[1].section_paths == ("/a/1", "/a/2")
    assert saved_cards() == before


def test_text_that_is_not_utf8_breaks_only_its_card(qtbot, seed) -> None:
    """제목이 UTF-8이 아닌 카드는 그 카드만 빠지고 저장은 계속되어야 한다.

    A · 제목이 0x80인 카드 -> 목록 A, 새 카드를 더하면 DB에 세 장
    """
    seed([{"id": 1, "title": "A"}, {"id": 2}])
    conn = sqlite3.connect(settings_module.database_path())
    conn.execute("UPDATE cards SET title = CAST(X'80' AS TEXT) WHERE id = 2")
    conn.commit()
    conn.close()

    win = _open(qtbot)
    assert _titles(win) == ["A"]
    _add(win, "새 카드")

    conn = sqlite3.connect(settings_module.database_path())
    saved = conn.execute("SELECT id, CAST(title AS BLOB) FROM cards ORDER BY id").fetchall()
    conn.close()
    assert saved == [(1, b"A"), (2, b"\x80"), (3, "새 카드".encode())]


def test_section_check_in_progress_comes_back_as_unverified(qtbot, seed) -> None:
    """길이를 확인하던 구간 카드는 확인하지 못한 것으로 되살아나야 한다. pending -> unverified"""
    seed([{"id": 1, "sections": sections_json((1.0, 2.0), check="pending")}])

    [item] = _open(qtbot).contentManager.model.items

    assert item.section_check == "unverified"
    assert [(part.start, part.end) for part in item.selections] == [(1.0, 2.0)]


@pytest.fixture
def one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """되살릴 때 이벤트 루프 한 바퀴에 한 장씩만 넣는다 — 넣는 중의 조작을 끼울 자리를 만든다."""
    monkeypatch.setattr(card_keeper, "SLICE_SECONDS", 0.0)


def _restore_some(win: VodDownloader, count: int) -> None:
    for _ in range(500):
        if win.contentManager.model.rowCount() >= count:
            break
        QApplication.processEvents()
    assert win.contentManager.model.rowCount() >= count
    assert win.cardKeeper.isRestoring(), "전제: 아직 넣을 카드가 남아 있다"


def test_changes_during_restore_keep_the_list_and_the_database_together(
    qtbot, seed, one_at_a_time
) -> None:
    """넣는 중에 추가 · 삭제 · 되돌리기를 해도 목록 · 화면 · 저장 값의 차례가 같아야 한다.

    40장 가운데 5장이 들어왔을 때 새 카드 추가 · 0번과 2번 지움 · 2번만 되돌림 -> 1 ~ 39번 + 새 카드
    """
    seed([{"id": n + 1, "title": f"{n:02}"} for n in range(40)])
    win = _open(qtbot, wait=False)
    _restore_some(win, 5)
    model = win.contentManager.model

    model.addItem(_item("새 카드"))
    win.contentManager.removeItems([model.items[0]])
    win.contentManager.removeItems([model.items[1]])
    QApplication.processEvents()
    win.contentManager.undoRemove()
    qtbot.waitUntil(lambda: not win.cardKeeper.isRestoring(), timeout=20_000)
    QApplication.processEvents()

    expected = [f"{n:02}" for n in range(1, 40)] + ["새 카드"]
    assert _titles(win) == expected
    assert _screen_titles(win) == expected
    assert [card["title"] for card in saved_cards()] == expected
    numbers = [win.listView.widgetFor(item).index for item in model.items]
    assert numbers == list(range(len(expected)))


def test_sort_and_filter_during_restore_apply_to_later_cards(qtbot, seed, one_at_a_time) -> None:
    """넣는 중에 정렬 · 필터를 바꾸면 뒤에 들어온 카드도 그 정렬 · 필터를 따라야 한다.

    20장(짝수 번 완료), 5장이 들어왔을 때 제목 내림차순 · 완료만 -> 화면 차례 19 ~ 00, 보이는 카드 = 완료
    """
    seed(
        [
            {"id": n + 1, "title": f"{n:02}", "state": "waiting" if n % 2 else "finished"}
            for n in range(20)
        ]
    )
    win = _open(qtbot, wait=False)
    _restore_some(win, 5)

    win.contentManager.order.setSort("title", descending=True)
    win.contentManager.order.setFilter("finished")
    qtbot.waitUntil(lambda: not win.cardKeeper.isRestoring(), timeout=20_000)
    QApplication.processEvents()

    assert _screen_titles(win) == [f"{n:02}" for n in reversed(range(20))]
    assert _titles(win) == [f"{n:02}" for n in range(20)]
    shown = [
        item.title
        for item in win.contentManager.model.items
        if win.listView.widgetFor(item).isVisibleTo(win.listView)
    ]
    assert shown == [f"{n:02}" for n in range(0, 20, 2)]


def test_closing_during_restore_loses_no_card(qtbot, seed, one_at_a_time) -> None:
    """넣는 중에 창을 닫아도 아직 넣지 않은 카드가 저장된 채 남아야 한다.

    40장 가운데 5장이 들어왔을 때 닫음 -> 저장된 카드 40장, 다시 켠 목록 40장
    """
    seed([{"id": n + 1, "title": f"{n:02}"} for n in range(40)])
    win = _open(qtbot, wait=False)
    _restore_some(win, 5)
    win.close()
    win.deleteLater()
    QApplication.sendPostedEvents(None, 52)  # DeferredDelete — 창과 함께 남은 예약도 사라진다

    assert len(saved_cards()) == 40
    assert _titles(_open(qtbot)) == [f"{n:02}" for n in range(40)]


def test_images_are_asked_only_for_cards_in_view(qtbot, seed, monkeypatch) -> None:
    """되살린 카드의 이미지는 화면에 보이는 카드만 받아야 한다.

    60장 -> 이미지를 받은 카드 1장 이상 · 60장 미만, 맨 아래로 스크롤 -> 마지막 카드도 받음
    """
    asked: list[str] = []
    monkeypatch.setattr(
        "app.widgets.card.ContentItemWidget.loadImages",
        lambda card: asked.append(card.item.title),
    )
    seed([{"id": n + 1, "title": f"{n:02}"} for n in range(60)])
    win = _open(qtbot)
    qtbot.waitUntil(lambda: "00" in asked, timeout=5000)
    qtbot.wait(150)
    assert len(asked) < 60
    assert "59" not in asked

    bar = win.listView.verticalScrollBar()
    bar.setValue(bar.maximum())
    qtbot.waitUntil(lambda: "59" in asked, timeout=5000)


# ---- 완료 카드의 파일 ----


@pytest.mark.parametrize("present", [True, False], ids=["file", "gone"])
def test_finished_card_checks_its_file_when_the_folder_is_opened(
    qtbot, seed, tmp_path: Path, monkeypatch, present: bool
) -> None:
    """되살린 완료 카드의 폴더 버튼은 파일이 있으면 열고 없으면 경고해야 한다.

    파일 있음 -> 고를 파일 = 그 경로 · 경고 0번, 파일 없음 -> 경고 1번. 크기 글은 둘 다 저장한 값
    """
    video = tmp_path / "a.mp4"
    if present:
        video.write_bytes(b"x")
    seed(
        [
            {
                "id": 1,
                "state": "finished",
                "download_path": str(tmp_path),
                "output_path": str(video),
                "output_bytes": 3 * 1024**3,
            }
        ]
    )
    win = _open(qtbot)
    [item] = win.contentManager.model.items
    card = win.listView.widgetFor(item)

    assert bool(card._missingOutput()) is not present
    if present:
        assert os.path.normpath(card._openTarget()) == os.path.normpath(str(video))
    else:
        warned: list[str] = []
        monkeypatch.setattr(
            "app.widgets.card.QMessageBox.warning", lambda _p, _t, text, *a: warned.append(text)
        )
        card.openDirectoryButton.click()
        assert len(warned) == 1
    assert item.downloadState is DownloadState.FINISHED
    assert item.output_bytes == 3 * 1024**3


# ---- 저장하지 못할 때 ----


def test_failed_save_is_told_once_and_written_later(qtbot, monkeypatch, caplog) -> None:
    """저장이 실패하면 목록은 그대로 돌고 한 번만 알리며, 다시 쓸 수 있을 때 모두 저장돼야 한다.

    쓰기 실패 중 A · B 추가 · A 지움 -> 안내 1번 · 쓰기 시도 1번 · 목록 B, 풀린 뒤 다시 씀 -> 저장 B
    """
    monkeypatch.setattr(card_keeper, "RETRY_MS", 3_600_000)
    win = _open(qtbot)
    told: list[str] = []
    win.cardKeeper.troubled.connect(told.append)
    tries: list[int] = []

    def locked(_changes: object) -> Never:
        tries.append(1)
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(card_store, "write_cards", locked)
        first, _second = _add(win, "A", "B")
        win.contentManager.removeItems([first])
    assert _titles(win) == ["B"]
    assert len(told) == 1 and len(tries) == 1
    assert "카드를 저장하지 못함" in caplog.text
    assert saved_cards() == []

    win.cardKeeper._retry()
    assert [card["title"] for card in saved_cards()] == ["B"]


def test_unreadable_cards_are_not_overwritten(qtbot, seed, monkeypatch) -> None:
    """카드를 읽지 못한 실행은 새 카드를 저장하지 않아야 한다 — 저장된 카드가 덮이지 않는다.

    카드 1장, 읽기 예외 -> 안내 1번, 카드 추가 뒤 저장된 카드는 그대로 1장
    """
    seed([{"id": 1, "title": "A"}])

    def broken() -> Never:
        raise sqlite3.DatabaseError("cannot read")

    told: list[str] = []
    monkeypatch.setattr(VodDownloader, "_showRegisterError", lambda _win, text: told.append(text))
    with monkeypatch.context() as patch:
        patch.setattr(card_store, "load_cards", broken)
        win = _open(qtbot)
    _add(win, "B")

    assert len(told) == 1
    assert [card["title"] for card in saved_cards()] == ["A"]


def test_newer_database_runs_without_saving(qtbot, seed) -> None:
    """코드가 모르는 DB 버전이면 카드 추가가 되고 DB는 바뀌지 않아야 한다.

    카드 1장이 든 user_version 3 -> 목록 = 새로 추가한 카드만, DB 바이트 같음
    """
    seed([{"id": 1, "title": "A"}])
    path = Path(settings_module.database_path())
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 3")
    conn.close()
    before = path.read_bytes()

    win = _open(qtbot)
    _add(win, "B")

    assert _titles(win) == ["B"]
    assert path.read_bytes() == before


def test_all_cards_are_written_again_to_a_replaced_database(qtbot) -> None:
    """DB 파일이 새로 만들어졌으면 다음 저장 때 목록의 카드를 모두 다시 써야 한다.

    A · B 저장 -> 카드 테이블을 비움 -> C 추가 -> 저장된 카드 A · B · C
    """
    win = _open(qtbot)
    _add(win, "A", "B")
    conn = sqlite3.connect(settings_module.database_path())
    conn.execute("DELETE FROM cards")
    conn.execute("DELETE FROM targets")
    conn.commit()
    conn.close()

    _add(win, "C")

    assert [card["title"] for card in saved_cards()] == ["A", "B", "C"]


def _seed_with_a_broken_card(seed: Callable[..., None]) -> None:
    """카드 A와, 받을 것(`targets`) 행이 없는 카드 B를 저장해 둔다."""
    seed([{"id": 1, "title": "A"}, {"id": 2, "title": "비밀 제목"}])
    conn = sqlite3.connect(settings_module.database_path())
    conn.execute("DELETE FROM targets WHERE card_id = 2")
    conn.commit()
    conn.close()


def test_broken_card_does_not_keep_others_out_of_a_replaced_database(
    qtbot, seed, caplog: pytest.LogCaptureFixture
) -> None:
    """깨진 카드가 있는 채로 DB가 새로 만들어지면 그 카드만 빠지고 나머지는 모두 저장돼야 한다.

    A · 받을 것이 없는 B -> DB 파일 손상 -> C 추가 -> 저장된 카드 A · C, 로그에 번호 2(제목 없음),
    손상된 파일은 .broken에 그대로. 이어서 D 추가 -> A · C · D, 전체 다시 쓰기는 모두 합쳐 1번
    """
    _seed_with_a_broken_card(seed)
    win = _open(qtbot)
    path = Path(settings_module.database_path())
    damaged = b"not a database!!" + path.read_bytes()[16:]  # SQLite 파일 머리 16바이트를 바꾼다
    path.write_bytes(damaged)

    _add(win, "C")

    assert [card["title"] for card in saved_cards()] == ["A", "C"]
    assert Path(settings_module.broken_database_path()).read_bytes() == damaged
    [record] = [r for r in caplog.records if "옮기지 못함" in r.message]
    assert "번호 2" in record.message
    assert "비밀 제목" not in caplog.text

    _add(win, "D")

    assert [card["title"] for card in saved_cards()] == ["A", "C", "D"]
    assert caplog.text.count("다시 씀") == 1


def test_whole_failure_while_writing_again_keeps_every_card_for_the_retry(
    qtbot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """전체를 다시 쓰다 카드 하나의 문제가 아닌 오류가 나면 모두 취소하고 다음에 모두 써야 한다.

    A · B 저장 -> 테이블을 비움 -> C를 쓴 직후 targets 테이블이 없음(OperationalError)
    -> 안내 1번 · 저장된 카드 C. 테이블이 돌아온 뒤 다시 씀 -> A · B · C
    """
    monkeypatch.setattr(card_keeper, "RETRY_MS", 3_600_000)
    win = _open(qtbot)
    _add(win, "A", "B")
    told: list[str] = []
    win.cardKeeper.troubled.connect(told.append)
    path = settings_module.database_path()

    def run(*statements: str) -> None:
        conn = sqlite3.connect(path)
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        conn.close()

    run("DELETE FROM cards", "DELETE FROM targets")
    real = card_store.write_cards

    def write_then_lose_the_table(changes: dict) -> int | None:
        count = real(changes)
        run("ALTER TABLE targets RENAME TO hidden")
        return count

    with monkeypatch.context() as patch:
        patch.setattr(card_store, "write_cards", write_then_lose_the_table)
        _add(win, "C")
    run("ALTER TABLE hidden RENAME TO targets")
    assert len(told) == 1
    assert [card["title"] for card in saved_cards()] == ["C"]

    win.cardKeeper._retry()
    assert [card["title"] for card in saved_cards()] == ["A", "B", "C"]
