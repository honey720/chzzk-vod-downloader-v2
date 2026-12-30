"""카드 테이블의 DB 단계와 읽기 · 쓰기 게이트 (#228).

씨앗과 기대값은 제품 함수 없이 만든다(`tests/support/card_db.py` · `tests/support/settings_db.py`).
"""

import dataclasses
import sqlite3
from pathlib import Path

import pytest

import app.system.settings as settings_module
from app.system import card_store
from app.system.card_store import CardRow
from tests.support import settings_db
from tests.support.card_db import saved_cards, saved_history, seed_card

pytestmark = pytest.mark.usefixtures("restores_cards")


def _row(number: int, **changes: object) -> CardRow:
    row = CardRow(
        id=number,
        position=float(number),
        url="https://chzzk.naver.com/video/1",
        kind="video",
        video_no="1",
        content_type="video",
        title=f"제목 {number}",
        channel="채널",
        channel_image_url="",
        thumbnail_url="",
        live_date="",
        duration=10.0,
        download_path="",
        name_template="{title}",
        added_date="2026-08-02",
        added_at="2026-08-02T10:00:00+09:00",
        resolution=1080,
        resolution_tag="",
        frame_rate=None,
        stream=None,
        size_text="",
        sections=None,
        file_name="이름",
        state="waiting",
        failure_key=None,
        output_path="",
        section_paths="[]",
        sections_done=0,
        sections_failed=0,
        output_bytes=None,
        download_time="",
    )
    return dataclasses.replace(row, **changes)


def _tables() -> set[str]:
    conn = sqlite3.connect(settings_module.database_path())
    try:
        return {
            name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        conn.close()


def test_version_one_database_gains_the_card_tables_and_keeps_settings() -> None:
    """버전 1 DB를 열면 카드 테이블 셋이 생기고 설정은 그대로여야 한다.

    설정(언어 ko_KR)이 든 user_version 1 DB -> user_version 2 · 테이블 셋 추가 · 언어 ko_KR
    """
    settings_db.write_settings({"language": "ko_KR"})

    settings_module.open_settings()

    assert settings_db.user_version() == 2
    assert _tables() == {"settings", "cards", "targets", "history"}
    assert settings_db.read_settings() == {"language": "ko_KR"}


def test_older_app_leaves_the_newer_database_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """버전 1까지만 아는 앱이 카드가 든 DB를 열면 메모리 모드로 돌고 파일을 바꾸지 않아야 한다.

    카드 1장이 든 user_version 2 DB, 목표 버전 1 -> 설정 저장 · 카드 읽기 · 카드 쓰기 뒤 바이트 같음 · 카드 0장
    """
    settings_module.open_settings()
    seed_card(1)
    path = Path(settings_module.database_path())
    before = path.read_bytes()
    monkeypatch.setattr(settings_module, "DATABASE_VERSION", 1)

    settings_module.open_settings()
    settings_module.update_settings({"language": "ko_KR"})

    assert settings_module.load_setting("language") == "ko_KR"
    assert not card_store.available()
    assert card_store.load_cards() == []
    assert card_store.write_cards({2: _row(2)}) is None
    assert card_store.start_history(_row(2)) is None
    assert path.read_bytes() == before


def test_write_replaces_and_deletes_only_the_given_cards() -> None:
    """카드 변경을 쓰면 그 카드만 바뀌고 카드마다 받을 것이 한 행이어야 한다.

    카드 1 · 2 · 3을 쓴 뒤 1은 제목을 바꾸고 2는 지움 -> 1(새 제목) · 3, 남은 카드 수 2, 받을 것 2행
    """
    card_store.write_cards({n: _row(n) for n in (1, 2, 3)})

    left = card_store.write_cards({1: _row(1, title="새 제목"), 2: None})

    assert left == 2
    assert [(card["id"], card["title"]) for card in saved_cards()] == [
        (1, "새 제목"),
        (3, "제목 3"),
    ]
    conn = sqlite3.connect(settings_module.database_path())
    assert conn.execute("SELECT card_id FROM targets ORDER BY card_id").fetchall() == [(1,), (3,)]
    conn.close()


def test_cards_are_read_in_the_order_of_their_position() -> None:
    """카드는 번호가 아니라 자리 순서로 읽혀야 한다.

    자리 3.0 · 1.0 · 2.0인 카드 1 · 2 · 3 -> 2 · 3 · 1
    """
    rows = {1: _row(1, position=3.0), 2: _row(2, position=1.0), 3: _row(3, position=2.0)}
    card_store.write_cards(rows)

    assert card_store.load_cards() == [rows[2], rows[3], rows[1]]


def test_failed_write_changes_no_card() -> None:
    """여러 장을 쓰다 한 장이 실패하면 아무 카드도 바뀌지 않아야 한다.

    카드 1 저장 뒤 1(새 제목) · 2(제목 None — NOT NULL 위반)를 함께 씀 -> 예외 · 카드 1은 옛 제목
    """
    card_store.write_cards({1: _row(1)})

    with pytest.raises(sqlite3.Error):
        card_store.write_cards({1: _row(1, title="새 제목"), 2: _row(2, title=None)})

    assert [card["title"] for card in saved_cards()] == ["제목 1"]


def test_rewrite_leaves_out_only_the_broken_card() -> None:
    """전체를 다시 쓸 때 한 장이 제약을 어기면 그 카드만 빠지고 원래 행은 그대로여야 한다.

    카드 2 저장 뒤 1 · 2(상태 None — NOT NULL 위반) · 3을 다시 씀 -> [2] · 1과 3은 저장 · 2는 옛 제목과 받을 것
    """
    card_store.write_cards({2: _row(2, title="옛 제목")})

    broken = card_store.rewrite_cards([_row(1), _row(2, title="새 제목", state=None), _row(3)])

    assert broken == [2]
    assert [(card["title"], card["state"]) for card in saved_cards()] == [
        ("제목 1", "waiting"),
        ("옛 제목", "waiting"),
        ("제목 3", "waiting"),
    ]


def test_rewrite_changes_no_card_when_a_later_one_hits_another_error() -> None:
    """다시 쓰는 도중 제약 위반이 아닌 오류가 나면 앞서 쓴 카드도 바뀌지 않아야 한다.

    카드 1 저장 뒤 1(새 제목) · 2를 다시 쓰고 2에서 OperationalError -> 예외 · 카드 1은 옛 제목
    """
    card_store.write_cards({1: _row(1)})
    conn = sqlite3.connect(settings_module.database_path())
    conn.execute(
        "CREATE TRIGGER fail_second BEFORE INSERT ON targets WHEN NEW.card_id = 2 "
        "BEGIN SELECT abs(-9223372036854775808); END"  # 정수 넘침 — 제약 위반이 아닌 실행 오류
    )
    conn.close()

    with pytest.raises(sqlite3.OperationalError):
        card_store.rewrite_cards([_row(1, title="새 제목"), _row(2)])

    assert [card["title"] for card in saved_cards()] == ["제목 1"]


def test_history_keeps_the_start_when_it_never_ended() -> None:
    """이력은 시작할 때 한 행이 생기고 끝날 때 그 행이 채워져야 한다.

    두 번 시작하고 첫째만 완료 -> 첫째 result finished · bytes 10, 둘째 ended_at · result NULL
    """
    first = card_store.start_history(_row(1))
    card_store.start_history(_row(2))
    card_store.end_history(first, "finished", _row(1, output_bytes=10), "a.mp4")

    done, open_ = saved_history()
    assert (done["result"], done["bytes"], done["output_path"]) == ("finished", 10, "a.mp4")
    assert done["ended_at"] is not None
    assert (open_["title"], open_["ended_at"], open_["result"]) == ("제목 2", None, None)
