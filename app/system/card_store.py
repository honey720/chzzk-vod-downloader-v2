"""카드와 다운로드 이력을 앱 DB에 읽고 쓴다 (#228).

DB를 열고 버전을 올리고 손상된 파일을 비켜 두는 일은 `app/system/settings.py`가 한다. 이 모듈은
`settings.use_database`로 그 연결을 받아 카드 테이블만 다룬다. 설정이 메모리 모드(코드가 모르는 DB 버전 등)면
아무것도 읽지도 쓰지도 않는다.

이 모듈은 Qt와 카드 객체(`ContentItem`)를 모른다. 행 하나를 `CardRow`로 주고받고, 카드로 바꾸는 일은
`app/viewmodels/card_record.py`가 한다. 쓰기는 메인 스레드에서만 부른다(설정과 같은 규칙).
"""

import dataclasses
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from app.system import settings

# 카드 상태로 저장하는 글 — 조회 중 · 받는 중은 저장하지 않는다
WAITING = "waiting"
PAUSED = "paused"  # 받는 중이거나 일시정지한 카드
FINISHED = "finished"
FAILED = "failed"
STATES = (WAITING, PAUSED, FINISHED, FAILED)

STOPPED = "stopped"  # 이력에만 쓰는 결과 — 사용자가 멈췄다


@dataclass(frozen=True)
class CardRow:
    """카드 한 장의 저장 값 — `cards` 한 행과 `targets` 한 행이다. 칸의 뜻은 `card_tables`에 있다."""

    id: int
    position: float
    url: str
    kind: str
    video_no: str
    content_type: str
    title: str
    channel: str
    channel_image_url: str
    thumbnail_url: str
    live_date: str
    duration: float
    download_path: str
    name_template: str
    added_date: str
    added_at: str
    # ---- 여기부터 targets ----
    resolution: int | None
    resolution_tag: str
    frame_rate: float | None
    stream: str | None
    size_text: str
    sections: str | None
    file_name: str
    state: str
    failure_key: str | None
    output_path: str
    section_paths: str
    sections_done: int
    sections_failed: int
    output_bytes: int | None
    download_time: str


_COLUMNS = tuple(field.name for field in dataclasses.fields(CardRow))
_CARD_COLUMNS = _COLUMNS[: _COLUMNS.index("resolution")]
_TARGET_COLUMNS = _COLUMNS[_COLUMNS.index("resolution") :]

_INSERT_CARD = (
    f"INSERT OR REPLACE INTO cards ({', '.join(_CARD_COLUMNS)}) "
    f"VALUES ({', '.join('?' * len(_CARD_COLUMNS))})"
)
_INSERT_TARGET = (
    f"INSERT INTO targets (card_id, position, {', '.join(_TARGET_COLUMNS)}) "
    f"VALUES (?, 0, {', '.join('?' * len(_TARGET_COLUMNS))})"
)
# targets가 없는 카드도 읽는다 — 부르는 쪽이 깨진 카드로 세고 건너뛴다
_SELECT = (
    f"SELECT {', '.join(f'cards.{name}' for name in _CARD_COLUMNS)}, "
    f"{', '.join(f'targets.{name}' for name in _TARGET_COLUMNS)} "
    "FROM cards LEFT JOIN targets ON targets.card_id = cards.id AND targets.position = 0 "
    "ORDER BY cards.position, cards.id"
)


def available() -> bool:
    """이번 실행이 카드를 DB에 저장하는지 — 설정이 메모리 모드면 저장하지 않는다."""
    return not settings.in_memory_mode()


def load_cards() -> list[CardRow]:
    """저장된 카드를 추가된 차례대로 모두 읽는다. 값은 검증하지 않는다.

    UTF-8이 아닌 글은 바이트 그대로 둔다 — 예외로 두면 깨진 카드 하나 때문에 한 장도 읽지 못한다.

    Raises:
        sqlite3.Error: DB를 읽지 못했다
        OSError: 데이터 폴더를 만들지 못했다
    """

    def read(conn: sqlite3.Connection) -> list[tuple]:
        conn.text_factory = _text_or_bytes
        return conn.execute(_SELECT).fetchall()

    rows = settings.use_database(read)
    return [] if rows is settings.IN_MEMORY else [CardRow(*row) for row in rows]


def _text_or_bytes(value: bytes) -> str | bytes:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value


def write_cards(changes: Mapping[int, CardRow | None]) -> int | None:
    """카드 여러 장의 변경을 한 트랜잭션으로 쓴다.

    Args:
        changes: 카드 번호 → 새 값. None이면 그 카드를 지운다

    Returns:
        쓴 뒤 DB에 있는 카드 수 — 부르는 쪽이 아는 수보다 적으면 손상된 DB를 비켜 두고 새로 만든 것이다.
        메모리 모드면 None

    Raises:
        sqlite3.Error: 쓰지 못했다 — 아무 행도 바뀌지 않았다
        OSError: 데이터 폴더를 만들지 못했다
    """

    def write(conn: sqlite3.Connection) -> int:
        with settings.transaction(conn):
            conn.executemany("DELETE FROM targets WHERE card_id = ?", [(key,) for key in changes])
            gone = [(key,) for key, row in changes.items() if row is None]
            conn.executemany("DELETE FROM cards WHERE id = ?", gone)
            kept = [row for row in changes.values() if row is not None]
            conn.executemany(_INSERT_CARD, [_values(row, _CARD_COLUMNS) for row in kept])
            conn.executemany(
                _INSERT_TARGET, [(row.id, *_values(row, _TARGET_COLUMNS)) for row in kept]
            )
            return conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]

    count = settings.use_database(write)
    return None if count is settings.IN_MEMORY else count


def rewrite_cards(rows: Iterable[CardRow]) -> list[int]:
    """카드를 모두 한 트랜잭션으로 다시 쓰되, 값이 깨진 카드만 빼고 나머지는 쓴다.

    DB가 새로 만들어졌을 때 부른다. 카드 하나의 문제로 보는 것은 제약 위반(`IntegrityError` — 비우면 안 되는
    칸이 NULL)뿐이다. 그 카드의 쓰기만 되돌리므로 DB에 원래 행이 있으면 그대로 남는다. 잠금 · 디스크 오류처럼
    다른 카드에도 나는 예외는 그대로 올리고 아무 행도 바꾸지 않는다.

    Returns:
        쓰지 못한 카드의 번호

    Raises:
        sqlite3.Error: 쓰지 못했다 — 아무 행도 바뀌지 않았다
        OSError: 데이터 폴더를 만들지 못했다
    """
    rows = list(rows)  # 손상된 DB를 비켜 두면 `write`가 한 번 더 돈다

    def write(conn: sqlite3.Connection) -> list[int]:
        broken = []
        with settings.transaction(conn):
            for row in rows:
                conn.execute("SAVEPOINT one_card")
                try:
                    conn.execute("DELETE FROM targets WHERE card_id = ?", (row.id,))
                    conn.execute(_INSERT_CARD, _values(row, _CARD_COLUMNS))
                    conn.execute(_INSERT_TARGET, (row.id, *_values(row, _TARGET_COLUMNS)))
                except sqlite3.IntegrityError:
                    conn.execute("ROLLBACK TO one_card")
                    broken.append(row.id)
                conn.execute("RELEASE one_card")
        return broken

    broken = settings.use_database(write)
    return [] if broken is settings.IN_MEMORY else broken


def _values(row: CardRow, names: Iterable[str]) -> tuple:
    return tuple(getattr(row, name) for name in names)


def now_text() -> str:
    """지금 시각의 저장 글 — ISO 8601, 초 단위, 시간대 포함."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def start_history(row: CardRow) -> int | None:
    """다운로드를 시작했다고 이력에 적고 그 행 번호를 돌려준다. 메모리 모드면 None.

    Raises:
        sqlite3.Error: 쓰지 못했다
        OSError: 데이터 폴더를 만들지 못했다
    """

    def write(conn: sqlite3.Connection) -> int:
        with settings.transaction(conn):
            return conn.execute(
                "INSERT INTO history (started_at, title, channel, url, resolution, output_path) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (now_text(), row.title, row.channel, row.url, row.resolution, row.output_path),
            ).lastrowid

    number = settings.use_database(write)
    return None if number is settings.IN_MEMORY else number


def end_history(number: int, result: str, row: CardRow, output_path: str) -> None:
    """이력 한 행에 끝난 시각과 결과를 적는다. 같은 행에 다시 부르면 덮어쓴다.

    Args:
        number: `start_history`가 돌려준 행 번호
        result: `FINISHED` · `FAILED` · `STOPPED`
        output_path: 만든 파일 경로 — 구간 받기는 첫 구간 파일

    Raises:
        sqlite3.Error: 쓰지 못했다
        OSError: 데이터 폴더를 만들지 못했다
    """

    def write(conn: sqlite3.Connection) -> None:
        with settings.transaction(conn):
            conn.execute(
                "UPDATE history SET ended_at = ?, result = ?, failure_key = ?, bytes = ?, "
                "output_path = ? WHERE id = ?",
                (now_text(), result, row.failure_key, row.output_bytes, output_path, number),
            )

    settings.use_database(write)
