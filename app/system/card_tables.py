"""카드 · 받을 것 · 다운로드 이력 테이블을 만드는 DB 단계(버전 1 → 2) (#228).

`app/system/settings.py`의 `STEPS`가 부른다. 읽기와 쓰기는 `app/system/card_store.py`에 있다. 두 모듈을
나눈 까닭은 import 방향이다 — `settings`가 이 모듈을, `card_store`가 `settings`를 import한다.
"""

import sqlite3

# 카드 한 장 = 한 행. 영상 하나의 정보와 저장 위치다.
# 쿠키 · 복호화 키 · 서명이 든 주소 · 해상도마다의 받기 주소는 어느 테이블에도 칸이 없다
_CARDS = """
CREATE TABLE cards (
    id INTEGER PRIMARY KEY,            -- 카드 번호. 앱이 정해 넣는다
    position REAL NOT NULL,            -- 추가된 차례. 사이에 끼워 넣을 수 있게 실수다
    url TEXT NOT NULL,                 -- 영상 페이지 주소. 물음표 뒤는 뺀다
    kind TEXT NOT NULL,                -- 'video' · 'clips'
    video_no TEXT NOT NULL,            -- 주소에 든 영상 번호
    content_type TEXT NOT NULL,        -- 받는 방식 'video' · 'm3u8' · 'hls_aes' · 'clip'
    title TEXT NOT NULL,
    channel TEXT NOT NULL,             -- 채널 이름. 모르면 빈 글
    channel_image_url TEXT NOT NULL,   -- 모르면 빈 글
    thumbnail_url TEXT NOT NULL,       -- 모르면 빈 글
    live_date TEXT NOT NULL,           -- 카드에 적는 날짜. 모르면 빈 글
    duration REAL NOT NULL,            -- 영상 길이(초). 모르면 0
    download_path TEXT NOT NULL,       -- 저장 폴더
    name_template TEXT NOT NULL,       -- 추가한 때의 파일명 템플릿. 해상도를 바꾸면 이것으로 다시 푼다
    added_date TEXT NOT NULL,          -- 템플릿 {added_date}에 넣는 날(YYYY-MM-DD)
    added_at TEXT NOT NULL             -- 추가한 시각(ISO 8601, 시간대 포함)
)
"""

# 카드가 받을 것 — 지금은 카드마다 한 행이다. 한 카드에서 해상도를 여러 개 받을 때 행이 늘어난다
_TARGETS = """
CREATE TABLE targets (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL,          -- cards.id
    position INTEGER NOT NULL,         -- 카드 안의 차례(0부터)
    resolution INTEGER,                -- 고른 해상도(짧은 변 px). 해상도를 모르면 NULL
    resolution_tag TEXT NOT NULL,      -- 해상도 뒤에 붙는 원본 표시. 없으면 빈 글
    frame_rate REAL,                   -- 고른 항목의 선언 프레임률. 선언이 없으면 NULL
    stream TEXT,                       -- 고른 스트림을 다시 찾는 값(JSON). 스트림 정보가 없으면 NULL
    size_text TEXT NOT NULL,           -- 카드에 적힌 파일 크기 글. 모르면 빈 글
    sections TEXT,                     -- 구간 목록과 맞춘 기준(JSON). 전체 받기면 NULL
    file_name TEXT NOT NULL,           -- 저장할 파일 이름(확장자 앞까지)
    state TEXT NOT NULL,               -- 'waiting' · 'paused' · 'finished' · 'failed'
    failure_key TEXT,                  -- 실패 까닭의 키. 실패가 아니거나 까닭을 모르면 NULL
    output_path TEXT NOT NULL,         -- 만든 파일 경로. 받은 적이 없으면 빈 글
    section_paths TEXT NOT NULL,       -- 만든 구간 파일 경로 목록(JSON)
    sections_done INTEGER NOT NULL,    -- 만든 구간 수
    sections_failed INTEGER NOT NULL,  -- 만들지 못한 구간 수
    output_bytes INTEGER,              -- 만든 파일의 크기(바이트). 모르면 NULL
    download_time TEXT NOT NULL,       -- 완료까지 걸린 시간 글. 완료가 아니면 빈 글
    resume TEXT                        -- 이어받기 기록(JSON). 아직 쓰지 않아 늘 NULL (#190)
)
"""

# 다운로드 한 번 = 한 행. 카드를 지워도 남으므로 카드 번호를 두지 않고 필요한 값을 옮겨 적는다
_HISTORY = """
CREATE TABLE history (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,          -- 시작 시각(ISO 8601, 시간대 포함)
    ended_at TEXT,                     -- 끝난 시각. 받는 중이거나 앱이 비정상 종료했으면 NULL
    result TEXT,                       -- 'finished' · 'failed' · 'stopped'. 끝나지 않았으면 NULL
    failure_key TEXT,                  -- 실패 까닭의 키
    bytes INTEGER,                     -- 만든 파일의 크기(바이트). 모르면 NULL
    title TEXT NOT NULL,
    channel TEXT NOT NULL,
    url TEXT NOT NULL,                 -- 영상 페이지 주소. 물음표 뒤는 뺀다
    resolution INTEGER,
    output_path TEXT NOT NULL,         -- 만든 파일 경로. 구간 받기는 첫 구간 파일
    log_path TEXT                      -- 다운로드 로그 파일 경로. 엔진이 알려 주지 않으면 NULL
)
"""


def create(conn: sqlite3.Connection) -> list[str]:
    """1 → 2: 테이블 셋을 만든다. 트랜잭션은 부르는 쪽(`settings`)이 연다.

    Returns:
        커밋한 뒤 지울 파일 — 이 단계에는 없다
    """
    for statement in (_CARDS, _TARGETS, _HISTORY):
        conn.execute(statement)
    conn.execute(
        "CREATE INDEX targets_card ON targets (card_id)"
    )  # 카드 한 장을 지우고 쓸 때 찾는다
    return []
