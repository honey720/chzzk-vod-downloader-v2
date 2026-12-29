"""engine_wire — 엔진 프로세스와 앱이 주고받는 JSON 줄의 꼴 (#810).

- 메시지 종류마다 to_wire → JSON 한 줄 → from_wire가 같은 객체로 돌아온다
- JSON이 아닌 값 · 모르는 키 · 빠진 키 · 꼴이 다른 값은 거절된다
- 다른 모델과 값을 나눠 쓰는 표(ContentType 값 · StreamKey 필드 · DownloadCounters 필드)가 그 모델과 같다
"""

import dataclasses
import hashlib
import json
import math

import pytest

from core.models.content import ContentType, StreamKey
from core.models.download_state import DownloadState
from core.models.engine_wire import (
    COMMAND_TYPES,
    CONTENT_TYPES,
    NOTICE_TYPES,
    PROTOCOL,
    RECORD_VERSION,
    AcceptedNotice,
    ContentSpec,
    EndedNotice,
    FailedNotice,
    FileRef,
    FinishedNotice,
    HeartbeatNotice,
    HelloCommand,
    MergeStartNotice,
    PauseCommand,
    PlaylistFingerprint,
    ProgressNotice,
    ReadyNotice,
    RejectedNotice,
    ResumeCommand,
    ResumeIdentity,
    ResumePointNotice,
    ResumeRecord,
    ShutdownCommand,
    SourceRef,
    StateNotice,
    StopCommand,
    StreamSpec,
    SubmitCommand,
    SuspendCommand,
    WireError,
    counters_to_wire,
    decode,
    encode,
)
from core.models.events import DownloadCounters
from core.models.plan import TimeRange

SELECTIONS = (TimeRange(1.5, 2.0), TimeRange(3.0, 4.25))
PATHS = ("out/방송 1080p_1.mp4", "out/방송 1080p_2.mp4")
STREAM = StreamSpec(
    width=1920, height=1080, frame_rate=59.94, bandwidth=8_000_000, average_bandwidth=None
)
# 모든 필드가 기본값과 다른 값 묶음 — 필드 하나가 빠지거나 바뀌면 비교가 달라진다
COUNTERS = DownloadCounters(
    total_size=1_000,
    max_threads=2,
    completed_threads=3,
    merged_segments=4,
    reused_threads=5,
    reusable_threads=6,
    sections_total=7,
    sections_done=8,
    sections_failed=9,
    sections_resumed=10,
    cut_progress=0.5,
    cut_preparing=True,
    sections_output_size=11,
    output_size=12,
    paused_seconds=1.25,
    merging=True,
)
CONTENT = ContentSpec(
    content_type="hls_aes",
    url="https://chzzk.test/video/1",
    output_path="out/방송 1080p.mp4",
    download_path="out",
    resolution=1080,
    base_url=None,
    stream=STREAM,
    selections=SELECTIONS,
    selection_paths=PATHS,
)
RECORD = ResumeRecord(
    version=RECORD_VERSION,
    kind="sections",
    identity=ResumeIdentity(
        url="https://chzzk.test/video/1",
        resolution=1080,
        stream=STREAM,
        output_path="out/방송 1080p.mp4",
        selections=SELECTIONS,
    ),
    temp_dir="out/CVDv2_temp",
    paths=PATHS,
    done=(0,),
    done_sizes=((0, 4096),),
    stored=(0, 1, 5),
    parts=((0, 99),),
    source=SourceRef(path="out/source.mp4", size=2048, sections=(0, 1)),
    moov_file=FileRef(path="out/CVDv2_temp/moov.bin", size=512),
    playlist_fingerprint=PlaylistFingerprint(6, 12.5, "ab" * 32),
    playlist_ref="https://cdn.test/v/1080p/playlist.m3u8",
    frame_rate="30000/1001",
    written_at="2026-12-13T09:00:00+00:00",
)

# 메시지 종류마다 하나 — null일 수 있는 필드는 값이 든 쪽으로 채운다
MESSAGES = (
    HelloCommand(protocol=PROTOCOL, app_version="2.13.0", parent_pid=4321),
    SubmitCommand(
        job="card-1",
        attempt=2,
        content=CONTENT,
        resume=RECORD,
        moov=FileRef(path="out/CVDv2_temp/moov.bin", size=512),
        log_info={"제목": "방송", "채널": "채널 이름"},
    ),
    PauseCommand(job="card-1", attempt=2),
    ResumeCommand(job="card-1", attempt=2),
    StopCommand(job="card-1", attempt=2),
    SuspendCommand(job="card-1", attempt=2),
    ShutdownCommand(),
    ReadyNotice(protocol=PROTOCOL, pid=8765),
    AcceptedNotice(job="card-1", attempt=2, section_paths=PATHS),
    StateNotice(job="card-1", attempt=2, seq=1, state=DownloadState.RUNNING),
    ProgressNotice(
        job="card-1",
        attempt=2,
        seq=2,
        downloaded=500,
        total=1_000,
        speed=125.5,
        active=4,
        counters=COUNTERS,
    ),
    MergeStartNotice(job="card-1", attempt=2, seq=3),
    ResumePointNotice(job="card-1", attempt=2, seq=4, record=RECORD),
    FinishedNotice(job="card-1", attempt=2, seq=5, counters=COUNTERS, elapsed=12.75),
    FailedNotice(
        job="card-1",
        attempt=2,
        seq=5,
        key="Section cut failed",
        counters=COUNTERS,
        record=RECORD,
    ),
    RejectedNotice(job="card-1", attempt=2, command="stop", state=DownloadState.FINISHED),
    EndedNotice(job="card-1", attempt=2, seq=6, how="suspended"),
    HeartbeatNotice(rss=123_456_789),
)


def _wire(message) -> dict:
    """메시지의 JSON 객체 — 한 번 줄로 바꿨다 읽은 것이라 제품 객체와 나눠 쓰지 않는다."""
    return json.loads(encode(message))


# ================================================================ 왕복


@pytest.mark.parametrize("message", MESSAGES, ids=lambda message: message.T)
def test_message_round_trips_through_one_json_line(message) -> None:
    """메시지는 encode → decode를 거치면 같은 객체여야 하고, 줄은 줄 바꿈 문자 없는 JSON 객체여야 한다.

    MESSAGES의 메시지 하나
    -> 줄에 "\\n"이 없고, json.loads(줄)["t"] == 메시지 종류, decode(줄) == 메시지
    """
    line = encode(message)

    assert "\n" not in line
    assert json.loads(line)["t"] == message.T
    assert decode(line) == message


@pytest.mark.parametrize(
    "message",
    (
        SubmitCommand(
            job="card-1", attempt=1, content=CONTENT, resume=None, moov=None, log_info={}
        ),
        ProgressNotice(
            job="card-1",
            attempt=1,
            seq=1,
            downloaded=0,
            total=None,
            speed=None,
            active=None,
            counters=DownloadCounters(),
        ),
        FailedNotice(
            job="card-1", attempt=1, seq=1, key=None, counters=DownloadCounters(), record=None
        ),
    ),
    ids=("submit", "progress", "failed"),
)
def test_message_with_null_fields_round_trips(message) -> None:
    """null일 수 있는 필드가 모두 None인 메시지는 encode → decode를 거치면 같은 객체여야 한다.

    null일 수 있는 필드를 모두 None으로 둔 submit · progress · failed 메시지
    -> decode(encode(메시지)) == 메시지
    """
    assert decode(encode(message)) == message


def test_record_with_null_fields_round_trips() -> None:
    """null일 수 있는 필드가 모두 None인 기록은 to_wire → JSON → from_wire를 거치면 같은 객체여야 한다.

    temp_dir · source · moov_file · playlist_fingerprint · playlist_ref · frame_rate ·
    identity.resolution · identity.stream이 None인 기록
    -> 그 키가 JSON에 null로 있고, from_wire 결과 == 기록
    """
    record = dataclasses.replace(
        RECORD,
        temp_dir=None,
        source=None,
        moov_file=None,
        playlist_fingerprint=None,
        playlist_ref=None,
        frame_rate=None,
        identity=dataclasses.replace(RECORD.identity, resolution=None, stream=None),
    )

    wire = json.loads(json.dumps(record.to_wire()))

    assert [wire[key] for key in ("temp_dir", "source", "moov_file", "frame_rate")] == [None] * 4
    assert ResumeRecord.from_wire(wire) == record


def test_playlist_fingerprint_is_the_same_on_every_run_and_os() -> None:
    """재생 목록 확인 값은 세그먼트 수 · 길이의 합 · 길이를 차례대로 넣은 고정된 해시여야 한다.

    길이 (2.0, 4.0) -> 2 · 6.0 · 리틀 엔디언 배정밀도 두 개(16바이트)의 SHA-256
    """
    packed = bytes(7) + b"\x40" + bytes(6) + b"\x10\x40"

    fingerprint = PlaylistFingerprint.of((2.0, 4.0))

    assert (fingerprint.segments, fingerprint.duration) == (2, 6.0)
    assert fingerprint.durations_sha256 == hashlib.sha256(packed).hexdigest()


@pytest.mark.parametrize("other", [(3.0, 3.0), (4.0, 2.0)], ids=["boundary", "order"])
def test_playlist_fingerprint_tells_apart_boundaries_with_the_same_sum(
    other: tuple[float, ...],
) -> None:
    """세그먼트 수와 길이의 합이 같아도 경계나 차례가 다르면 확인 값이 달라야 한다."""
    kept, changed = PlaylistFingerprint.of((2.0, 4.0)), PlaylistFingerprint.of(other)

    assert (kept.segments, kept.duration) == (changed.segments, changed.duration)
    assert kept != changed


def test_every_command_and_notice_of_the_design_has_a_message_type() -> None:
    """명령 · 통지의 종류 이름은 설계의 명령 7개 · 통지 11개와 같아야 하고 MESSAGES가 그것을 모두 덮어야 한다.

    COMMAND_TYPES · NOTICE_TYPES의 T, MESSAGES의 종류
    -> 명령 {hello, submit, pause, resume, stop, suspend, shutdown},
       통지 {ready, accepted, state, progress, merge_start, resume_point, finished, failed,
       rejected, ended, heartbeat}, MESSAGES의 종류 == 둘의 합
    """
    commands = {cls.T for cls in COMMAND_TYPES}
    notices = {cls.T for cls in NOTICE_TYPES}

    assert commands == {"hello", "submit", "pause", "resume", "stop", "suspend", "shutdown"}
    assert notices == {
        "ready",
        "accepted",
        "state",
        "progress",
        "merge_start",
        "resume_point",
        "finished",
        "failed",
        "rejected",
        "ended",
        "heartbeat",
    }
    assert {type(message) for message in MESSAGES} == {*COMMAND_TYPES, *NOTICE_TYPES}


def test_state_is_carried_as_the_enum_name() -> None:
    """state 통지의 상태는 DownloadState의 이름 문자열로 실려야 한다.

    StateNotice(state=DownloadState.RUNNING)
    -> 줄의 "state" == "RUNNING"
    """
    notice = StateNotice(job="card-1", attempt=1, seq=1, state=DownloadState.RUNNING)

    assert _wire(notice)["state"] == "RUNNING"


# ================================================================ 다른 모델과 나눠 쓰는 표


def test_content_types_are_the_values_of_content_type() -> None:
    """CONTENT_TYPES는 ContentType 값 전부와 같아야 한다.

    -> CONTENT_TYPES == {ContentType의 value}
    """
    assert CONTENT_TYPES == {content_type.value for content_type in ContentType}


def test_stream_spec_has_the_fields_of_stream_key() -> None:
    """StreamSpec의 필드는 StreamKey의 필드와 같은 이름 · 같은 차례여야 한다.

    -> [StreamSpec 필드 이름] == [StreamKey 필드 이름]
    """
    assert [f.name for f in dataclasses.fields(StreamSpec)] == [
        f.name for f in dataclasses.fields(StreamKey)
    ]


def test_counters_carry_every_field_of_download_counters() -> None:
    """counters_to_wire는 DownloadCounters의 필드를 모두 실어야 한다.

    DownloadCounters()
    -> 키 집합 == DownloadCounters 필드 이름 집합
    """
    assert set(counters_to_wire(DownloadCounters())) == {
        f.name for f in dataclasses.fields(DownloadCounters)
    }


# ================================================================ JSON이 아닌 값


@pytest.mark.parametrize(
    "value",
    (b"bytes", ValueError("예외"), TimeRange(1.0, 2.0)),
    ids=("bytes", "exception", "dataclass"),
)
def test_encoder_rejects_a_value_that_is_not_json(value) -> None:
    """encode는 JSON이 아닌 값(bytes · 예외 · dataclass 객체)이 실린 메시지를 TypeError로 거절해야 한다.

    log_info의 값 하나에 그 값을 넣은 submit 메시지
    -> encode가 TypeError
    """
    message = SubmitCommand(
        job="card-1",
        attempt=1,
        content=CONTENT,
        resume=None,
        moov=None,
        log_info={"제목": value},
    )

    with pytest.raises(TypeError):
        encode(message)


@pytest.mark.parametrize("value", (math.nan, math.inf), ids=("nan", "inf"))
def test_encoder_rejects_a_number_that_is_not_json(value) -> None:
    """encode는 NaN · 무한대가 실린 메시지를 ValueError로 거절해야 한다.

    speed에 그 값을 넣은 progress 메시지
    -> encode가 ValueError
    """
    message = dataclasses.replace(MESSAGES[10], speed=value)

    with pytest.raises(ValueError):
        encode(message)


@pytest.mark.parametrize("text", ("NaN", "Infinity", "-Infinity"))
def test_decoder_rejects_a_number_that_is_not_json(text) -> None:
    """decode는 NaN · 무한대 표기가 든 줄을 WireError로 거절해야 한다.

    progress 줄의 "speed" 값을 그 표기로 바꾼 줄
    -> decode가 WireError
    """
    line = encode(MESSAGES[10]).replace('"speed":125.5', f'"speed":{text}')
    assert text in line  # 바꾼 것이 실제로 들어갔다

    with pytest.raises(WireError):
        decode(line)


@pytest.mark.parametrize(
    ("key", "text"),
    (("speed", "1e400"), ("speed", "-1e400"), ("downloaded", "1e400")),
)
def test_decoder_rejects_a_number_that_overflows_to_infinity(key, text) -> None:
    """decode는 실수로 읽으면 무한대가 되는 수 표기가 든 줄을 WireError로 거절해야 한다.

    progress 줄의 key 값을 text로 바꾼 줄
    -> decode가 WireError
    """
    wire = _wire(MESSAGES[10])
    line = json.dumps(wire | {key: "MARK"}).replace('"MARK"', text)
    assert text in line  # 바꾼 것이 실제로 들어갔다

    with pytest.raises(WireError):
        decode(line)


def test_decoder_rejects_an_integer_too_large_for_a_float_field() -> None:
    """decode는 실수 필드에 float로 바꿀 수 없을 만큼 큰 정수가 실린 줄을 WireError로 거절해야 한다.

    finished 줄의 "elapsed"를 10**400으로 바꾼 줄
    -> decode가 WireError
    """
    wire = _wire(MESSAGES[13]) | {"elapsed": 10**400}

    with pytest.raises(WireError):
        decode(json.dumps(wire))


@pytest.mark.parametrize("line", ("", "not json", "[1, 2]", '"text"', "{}", '{"t": "nope"}'))
def test_decoder_rejects_a_line_that_is_not_a_known_message(line) -> None:
    """decode는 JSON이 아니거나 객체가 아니거나 종류를 모르는 줄을 WireError로 거절해야 한다.

    빈 줄 · JSON 아닌 글 · 리스트 · 문자열 · t 없는 객체 · 모르는 t
    -> decode가 WireError
    """
    with pytest.raises(WireError):
        decode(line)


# ================================================================ 모르는 키 · 빠진 키 · 겹친 키


def test_unknown_top_level_key_is_rejected() -> None:
    """decode는 메시지에 모르는 키가 있으면 WireError로 거절해야 한다.

    pause 줄에 "extra": 1을 더한 줄
    -> decode가 WireError
    """
    wire = _wire(PauseCommand(job="card-1", attempt=1)) | {"extra": 1}

    with pytest.raises(WireError):
        decode(json.dumps(wire))


@pytest.mark.parametrize(
    "path",
    (
        ("content",),
        ("content", "stream"),
        ("resume",),
        ("resume", "identity"),
        ("resume", "source"),
        ("resume", "playlist_fingerprint"),
        ("moov",),
    ),
    ids=lambda path: ".".join(path),
)
def test_unknown_nested_key_is_rejected(path) -> None:
    """decode는 메시지 안 객체에 모르는 키가 있으면 WireError로 거절해야 한다.

    submit 줄에서 path가 가리키는 객체에 "extra": 1을 더한 줄
    -> decode가 WireError
    """
    wire = _wire(MESSAGES[1])
    target = wire
    for key in path:
        target = target[key]
    target["extra"] = 1

    with pytest.raises(WireError):
        decode(json.dumps(wire))


def test_unknown_counter_key_is_rejected() -> None:
    """decode는 counters에 모르는 키가 있으면 WireError로 거절해야 한다.

    progress 줄의 counters에 "extra": 1을 더한 줄
    -> decode가 WireError
    """
    wire = _wire(MESSAGES[10])
    wire["counters"]["extra"] = 1

    with pytest.raises(WireError):
        decode(json.dumps(wire))


@pytest.mark.parametrize("message", MESSAGES, ids=lambda message: message.T)
def test_missing_top_level_key_is_rejected(message) -> None:
    """decode는 메시지에서 t 밖의 키가 하나라도 빠지면 WireError로 거절해야 한다 — null일 수 있는 키도 빠지면 안 된다.

    MESSAGES의 메시지에서 키를 하나씩 뺀 줄
    -> 줄마다 decode가 WireError
    """
    wire = _wire(message)
    keys = [key for key in wire if key != "t"]

    for key in keys:
        reduced = {k: v for k, v in wire.items() if k != key}
        with pytest.raises(WireError):
            decode(json.dumps(reduced))


@pytest.mark.parametrize("key", sorted(_wire(MESSAGES[1])["resume"]))
def test_missing_record_key_is_rejected(key) -> None:
    """decode는 기록에서 키가 하나라도 빠지면 WireError로 거절해야 한다.

    submit 줄의 resume에서 그 키를 뺀 줄
    -> decode가 WireError
    """
    wire = _wire(MESSAGES[1])
    del wire["resume"][key]

    with pytest.raises(WireError):
        decode(json.dumps(wire))


def test_duplicated_key_is_rejected() -> None:
    """decode는 한 객체에 같은 키가 두 번 나오면 WireError로 거절해야 한다.

    '{"t":"heartbeat","rss":1,"rss":2}'
    -> decode가 WireError
    """
    with pytest.raises(WireError):
        decode('{"t":"heartbeat","rss":1,"rss":2}')


# ================================================================ 꼴이 다른 값


@pytest.mark.parametrize(
    ("message", "key", "value"),
    (
        (PauseCommand(job="card-1", attempt=1), "attempt", True),  # bool은 정수가 아니다
        (PauseCommand(job="card-1", attempt=1), "attempt", 1.0),
        (PauseCommand(job="card-1", attempt=1), "job", 1),
        (MESSAGES[9], "state", "running"),  # 이름은 대문자다
        (MESSAGES[9], "state", 1),  # enum 값이 아니라 이름으로 싣는다
        (MESSAGES[15], "command", "submit"),
        (MESSAGES[16], "how", "done"),
        (MESSAGES[1], "log_info", {"제목": 1}),
        (MESSAGES[1], "resume", []),
    ),
    ids=(
        "attempt-bool",
        "attempt-float",
        "job-int",
        "state-lowercase",
        "state-int",
        "command",
        "how",
        "log_info-int",
        "resume-list",
    ),
)
def test_value_of_another_shape_is_rejected(message, key, value) -> None:
    """decode는 키의 값이 정한 꼴이 아니면 WireError로 거절해야 한다.

    메시지 줄에서 key의 값을 value로 바꾼 줄
    -> decode가 WireError
    """
    wire = _wire(message) | {key: value}

    with pytest.raises(WireError):
        decode(json.dumps(wire))


@pytest.mark.parametrize(
    ("key", "value"),
    (
        ("frame_rate", 29.97),
        ("frame_rate", "29.97"),
        ("frame_rate", "30000/0"),
        ("kind", "segments"),
        ("done", [0, "1"]),
        ("done_sizes", [[0]]),
    ),
)
def test_record_value_of_another_shape_is_rejected(key, value) -> None:
    """ResumeRecord.from_wire는 기록 필드의 값이 정한 꼴이 아니면 WireError로 거절해야 한다.

    기록 JSON에서 key의 값을 value로 바꾼 것
    -> from_wire가 WireError
    """
    wire = json.loads(json.dumps(RECORD.to_wire())) | {key: value}

    with pytest.raises(WireError):
        ResumeRecord.from_wire(wire)


@pytest.mark.parametrize(
    "value",
    (
        "https://cdn.test/v/1080p/playlist.m3u8?token=VALUE",
        "https://cdn.test/v/1080p/playlist.m3u8#frag",
        "https://cdn.test/v/1080p/playlist.m3u8?",  # 빈 쿼리
    ),
    ids=("query", "fragment", "empty-query"),
)
def test_record_playlist_ref_with_query_or_fragment_is_rejected(value) -> None:
    """ResumeRecord.from_wire는 playlist_ref에 쿼리 · 프래그먼트가 붙어 있으면 WireError로 거절해야 한다 (#810).

    기록 JSON에서 "playlist_ref"를 value로 바꾼 것
    -> from_wire가 WireError
    """
    wire = json.loads(json.dumps(RECORD.to_wire())) | {"playlist_ref": value}

    with pytest.raises(WireError):
        ResumeRecord.from_wire(wire)


@pytest.mark.parametrize("pair", ([2.0, 2.0], [3.0, 1.0], [1.0]), ids=("empty", "reversed", "one"))
def test_selection_that_is_not_a_time_range_is_rejected(pair) -> None:
    """decode는 구간이 [시작, 끝] 꼴이 아니거나 시작 < 끝이 아니면 WireError로 거절해야 한다.

    submit 줄의 content.selections 첫 구간을 pair로 바꾼 줄
    -> decode가 WireError
    """
    wire = _wire(MESSAGES[1])
    wire["content"]["selections"][0] = pair

    with pytest.raises(WireError):
        decode(json.dumps(wire))


def test_float_field_accepts_an_integer() -> None:
    """decode는 실수 필드에 정수가 실려도 받아 float로 읽어야 한다.

    finished 줄의 "elapsed"를 3으로 바꾼 줄
    -> elapsed == 3.0이고 float
    """
    wire = _wire(MESSAGES[13]) | {"elapsed": 3}

    notice = decode(json.dumps(wire))

    assert notice.elapsed == 3.0
    assert type(notice.elapsed) is float
