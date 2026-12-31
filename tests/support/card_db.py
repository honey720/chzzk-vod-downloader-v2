"""카드 테이블을 제품 함수 없이 직접 읽고 쓴다 (#228) — 씨앗과 기대값이 제품과 출처를 나누게.

칸 이름을 여기서 따로 적는다. 제품이 만든 테이블과 이름이 다르면 씨앗 쓰기가 실패한다. 경로만 제품의
`database_path()`를 쓴다.
"""

import json
import sqlite3
from pathlib import Path

import app.system.settings as settings_module

CARD = {
    "url": "https://chzzk.naver.com/video/100",
    "kind": "video",
    "video_no": "100",
    "content_type": "video",
    "title": "저장된 제목",
    "channel": "저장된 채널",
    "channel_image_url": "",
    "thumbnail_url": "",
    "live_date": "2026-08-01 10:00:00",
    "duration": 3600.0,
    "download_path": "",
    "name_template": "{title}",
    "added_date": "2026-08-02",
    "added_at": "2026-08-02T10:00:00+09:00",
}
TARGET = {
    "position": 0,
    "resolution": 720,
    "resolution_tag": "",
    "frame_rate": None,
    "stream": None,
    "size_text": "",
    "sections": None,
    "file_name": "저장된 이름",
    "state": "waiting",
    "failure_key": None,
    "output_path": "",
    "section_paths": "[]",
    "sections_done": 0,
    "sections_failed": 0,
    "output_bytes": None,
    "download_time": "",
    "resume": None,
}


def _connect(path: str | Path | None = None) -> sqlite3.Connection:
    return sqlite3.connect(path or settings_module.database_path())


def _insert(conn: sqlite3.Connection, table: str, values: dict) -> None:
    marks = ", ".join("?" * len(values))
    conn.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks})", list(values.values())
    )


def seed_card(number: int, path: str | Path | None = None, **changes: object) -> None:
    """카드 한 장을 쓴다. 테이블은 이미 있어야 한다. 자리(`position`)를 주지 않으면 번호와 같다."""
    seed_cards([{"id": number, **changes}], path)


def seed_cards(cards: list[dict], path: str | Path | None = None) -> None:
    """카드 여러 장을 한 번에 쓴다. 값마다 `cards` · `targets` 가운데 그 칸이 있는 곳에 들어간다."""
    conn = _connect(path)
    try:
        for changes in cards:
            number = changes["id"]
            known = {"id", "position", *CARD, *TARGET}
            assert set(changes) <= known, f"없는 칸: {set(changes) - known}"
            card = {**CARD, **{k: v for k, v in changes.items() if k in CARD}}
            target = {**TARGET, **{k: v for k, v in changes.items() if k in TARGET}}
            target["position"] = 0
            place = changes.get("position", number)
            _insert(conn, "cards", {"id": number, "position": place, **card})
            _insert(conn, "targets", {"card_id": number, **target})
        conn.commit()
    finally:
        conn.close()


def saved_cards(path: str | Path | None = None) -> list[dict]:
    """저장된 카드를 차례대로 — 카드 칸과 받을 것 칸을 한 사전에 담는다(`position`은 카드의 것)."""
    conn = _connect(path)
    conn.row_factory = sqlite3.Row
    try:
        cards = [
            dict(row) for row in conn.execute("SELECT * FROM cards ORDER BY position").fetchall()
        ]
        targets = {
            row["card_id"]: dict(row) for row in conn.execute("SELECT * FROM targets").fetchall()
        }
    finally:
        conn.close()
    return [{**targets[card["id"]], **card} for card in cards]


def saved_history(path: str | Path | None = None) -> list[dict]:
    """다운로드 이력을 적은 차례대로."""
    conn = _connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM history ORDER BY id").fetchall()]
    finally:
        conn.close()


def sections_json(*pairs: tuple[float, float], check: str = "") -> str:
    """구간 칸의 글 — 60fps로 맞춘 구간."""
    ranges = [list(pair) for pair in pairs]
    return json.dumps(
        {
            "ranges": ranges,
            "fps": "60",
            "verified": [ranges, "60", 3600.0],
            "check": check,
            "refit_fps": None,
            "end_pulled": False,
            "end_extended": False,
            "unfit": [],
            "bytes": None,
        }
    )
