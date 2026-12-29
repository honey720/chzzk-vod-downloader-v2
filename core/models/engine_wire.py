"""엔진 프로세스와 앱이 주고받는 메시지와 이어받기 기록의 꼴을 정한다 (#810).

엔진을 별도 프로세스로 나누면 두 쪽은 객체를 넘기지 못하고 JSON 줄만 주고받는다. 이 모듈은
그 줄의 꼴을 정한다 — 앱 → 엔진 명령(``*Command``), 엔진 → 앱 통지(``*Notice``), 엔진에 넘기는
컨텐츠(``ContentSpec``), 이어받기 기록(``ResumeRecord``).

규칙:

- 메시지 하나는 JSON 객체 한 줄이다(``encode`` · ``decode``). 값은 ``str`` · ``int`` · ``float`` ·
  ``bool`` · ``None`` · 리스트 · 문자열 키 객체만 싣는다. ``json.dumps``에 ``default``를 주지
  않으므로 ``bytes`` · 예외 · dataclass 객체는 인코더가 거절한다. NaN · 무한대도 JSON이 아니라
  거절한다
- 모든 메시지에 종류 ``t``를 싣는다. 다운로드 한 건에 딸린 메시지는 ``job`` · ``attempt``를 싣는다
- dataclass ↔ 사전 변환은 손으로 쓴 ``to_wire`` · ``from_wire``로만 한다. 모르는 키 · 빠진 키 ·
  꼴이 다른 값은 버리거나 고치지 않고 ``WireError``로 실패시킨다 — 앱과 엔진은 같은 실행
  파일이라 버전이 어긋날 일이 없고, 어긋나면 그것이 결함이다. null일 수 있는 필드도 키는
  늘 싣는다
- 첫 메시지(``hello`` · ``ready``)에 ``PROTOCOL``을 싣는다. 다르면 앱은 엔진을 쓰지 않는다

이어받기 기록은 경로와 확인 값만 든다. 받아 둔 데이터와 해석 결과(색인 · 플레이리스트 객체)는
임시 폴더의 파일로 두고 싣지 않는다. 복호화 키 · 쿠키 · 세그먼트 주소(서명 값)도 싣지 않는다.

이 모듈은 표준 라이브러리와, 표준 라이브러리만 쓰는 ``core.models`` 모듈만 import한다 —
엔진 프로세스의 명령 루프가 색인 해석 모듈 없이 줄을 읽을 수 있게. ``SectionResume``과의
변환은 ``core.models.section_resume``에 둔다.
"""

import hashlib
import json
import math
import re
import struct
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Self

from core.models.download_state import DownloadState
from core.models.events import DownloadCounters
from core.models.plan import TimeRange

PROTOCOL = 1  # 메시지 꼴 번호 — 꼴이 바뀌면 올린다
RECORD_VERSION = 1  # 이어받기 기록 꼴 번호 — 저장한 옛 기록을 이 값으로 가린다

# ContentType 값 — content.py는 색인 모듈을 import해 여기서 가져오지 않는다. 테스트가 같은지 잰다
CONTENT_TYPES = frozenset({"video", "m3u8", "hls_aes", "clip", "live"})
# 기록 종류: mp4 · 클립 전체 / m3u8 · hls_aes 전체 / 구간 다운로드
RECORD_KINDS = frozenset({"whole_file", "whole_segments", "sections"})
# ended 통지의 끝난 까닭
ENDED_HOWS = frozenset({"finished", "failed", "stopped", "skipped", "suspended"})
# 다운로드 한 건에 보내는 상태 명령 — rejected 통지가 되돌려 주는 command 값
JOB_COMMANDS = frozenset({"pause", "resume", "stop", "suspend"})

_FRAME_RATE_RE = re.compile(r"[1-9][0-9]*/[1-9][0-9]*")  # "30000/1001" — 분자/분모, 0 없음


class WireError(ValueError):
    """줄이 이 모듈의 꼴이 아니다 — JSON이 아니거나, 키가 모르는 것 · 빠진 것이거나, 값의 꼴이 다르다."""


# ── 사전 읽기 도움 ─────────────────────────────────────────────────────────────


def _exact(data: object, keys: frozenset[str], where: str) -> dict[str, Any]:
    """data가 문자열 키 객체이고 키가 keys와 꼭 같은지 확인해 돌려준다."""
    if not isinstance(data, dict):
        raise WireError(f"{where}: 객체가 아니다 — {type(data).__name__}")
    unknown = sorted(set(data) - keys)
    missing = sorted(keys - set(data))
    if unknown:
        raise WireError(f"{where}: 모르는 키 {unknown}")
    if missing:
        raise WireError(f"{where}: 빠진 키 {missing}")
    return data


def _str(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise WireError(f"{where}: 문자열이 아니다 — {value!r}")
    return value


def _int(value: object, where: str) -> int:
    # bool은 int의 하위 클래스라 따로 막는다
    if not isinstance(value, int) or isinstance(value, bool):
        raise WireError(f"{where}: 정수가 아니다 — {value!r}")
    return value


def _float(value: object, where: str) -> float:
    # JSON은 정수와 실수를 가리지 않으므로(3.0을 3으로 쓰는 쪽도 있다) 정수도 받는다
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise WireError(f"{where}: 수가 아니다 — {value!r}")
    # 1e400 같은 표기는 parse_constant를 거치지 않고 inf로 읽히고, 아주 큰 정수는 float로
    # 바꾸지 못한다 — 둘 다 JSON 수로 다시 쓸 수 없으니 거절한다
    try:
        number = float(value)
    except OverflowError:
        raise WireError(f"{where}: 실수로 바꿀 수 없는 수 — {value!r}") from None
    if not math.isfinite(number):
        raise WireError(f"{where}: 유한한 수가 아니다 — {value!r}")
    return number


def _bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise WireError(f"{where}: 참거짓이 아니다 — {value!r}")
    return value


def _optional[T](read: Callable[[object, str], T]) -> Callable[[object, str], T | None]:
    """null이면 None, 아니면 read로 읽는 함수를 만든다."""

    def read_optional(value: object, where: str) -> T | None:
        return None if value is None else read(value, where)

    return read_optional


def _list(value: object, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise WireError(f"{where}: 리스트가 아니다 — {value!r}")
    return value


def _strs(value: object, where: str) -> tuple[str, ...]:
    return tuple(_str(item, f"{where}[{i}]") for i, item in enumerate(_list(value, where)))


def _ints(value: object, where: str) -> tuple[int, ...]:
    return tuple(_int(item, f"{where}[{i}]") for i, item in enumerate(_list(value, where)))


def _int_pairs(value: object, where: str) -> tuple[tuple[int, int], ...]:
    pairs = []
    for i, item in enumerate(_list(value, where)):
        pair = _list(item, f"{where}[{i}]")
        if len(pair) != 2:
            raise WireError(f"{where}[{i}]: 두 값이 아니다 — {pair!r}")
        pairs.append((_int(pair[0], f"{where}[{i}][0]"), _int(pair[1], f"{where}[{i}][1]")))
    return tuple(pairs)


def _selections(value: object, where: str) -> tuple[TimeRange, ...]:
    ranges = []
    for i, item in enumerate(_list(value, where)):
        pair = _list(item, f"{where}[{i}]")
        if len(pair) != 2:
            raise WireError(f"{where}[{i}]: [시작, 끝]이 아니다 — {pair!r}")
        try:
            ranges.append(
                TimeRange(_float(pair[0], f"{where}[{i}][0]"), _float(pair[1], f"{where}[{i}][1]"))
            )
        except ValueError as exc:
            if isinstance(exc, WireError):
                raise
            raise WireError(f"{where}[{i}]: {exc}") from exc
    return tuple(ranges)


def _selections_wire(selections: tuple[TimeRange, ...]) -> list[list[float]]:
    return [[selection.start, selection.end] for selection in selections]


def _member(allowed: frozenset[str]) -> Callable[[object, str], str]:
    """allowed 가운데 하나인 문자열을 읽는 함수를 만든다."""

    def read_member(value: object, where: str) -> str:
        text = _str(value, where)
        if text not in allowed:
            raise WireError(f"{where}: {sorted(allowed)} 가운데 하나가 아니다 — {text!r}")
        return text

    return read_member


def _state(value: object, where: str) -> DownloadState:
    # enum 값은 정수라 이름으로 싣는다 — 값이 바뀌어도 줄의 뜻이 그대로다
    name = _str(value, where)
    try:
        return DownloadState[name]
    except KeyError:
        raise WireError(f"{where}: DownloadState 이름이 아니다 — {name!r}") from None


def _frame_rate(value: object, where: str) -> str:
    text = _str(value, where)
    if not _FRAME_RATE_RE.fullmatch(text):
        raise WireError(f"{where}: '분자/분모' 꼴이 아니다 — {text!r}")
    return text


def _playlist_ref(value: object, where: str) -> str:
    """쿼리 · 프래그먼트가 없는 플레이리스트 주소인지 확인한다 (#810).

    쿼리는 서명 값이 실리는 자리라 기록에 싣지 않는다. 만드는 쪽(``hls_ts.playlist_ref``)이
    이미 빼지만 디코더도 같은 꼴만 받는다. ``?`` · ``#``은 빈 쿼리 · 프래그먼트도 거절한다.
    """
    text = _str(value, where)
    if "?" in text or "#" in text:
        raise WireError(f"{where}: 쿼리 · 프래그먼트가 붙은 주소다")
    return text


def _text_map(value: object, where: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise WireError(f"{where}: 객체가 아니다 — {value!r}")
    return {key: _str(item, f"{where}.{key}") for key, item in value.items()}


# ── 값 묶음 ───────────────────────────────────────────────────────────────────

# DownloadCounters 필드 → 읽는 함수. 필드가 늘면 테스트가 이 표와 다르다고 실패한다
_COUNTER_READERS: dict[str, Callable[[object, str], Any]] = {
    "total_size": _optional(_int),
    "max_threads": _int,
    "completed_threads": _int,
    "merged_segments": _int,
    "reused_threads": _int,
    "reusable_threads": _int,
    "sections_total": _int,
    "sections_done": _int,
    "sections_failed": _int,
    "sections_resumed": _int,
    "cut_progress": _optional(_float),
    "cut_preparing": _bool,
    "sections_output_size": _optional(_int),
    "output_size": _optional(_int),
    "paused_seconds": _float,
    "merging": _bool,
}


def counters_to_wire(counters: DownloadCounters) -> dict[str, Any]:
    """``DownloadCounters``를 JSON 객체로 바꾼다 — 읽는 함수 표에 있는 필드만 싣는다."""
    return {name: getattr(counters, name) for name in _COUNTER_READERS}


def counters_from_wire(data: object, where: str = "counters") -> DownloadCounters:
    """JSON 객체를 ``DownloadCounters``로 바꾼다.

    Raises:
        WireError: 키가 표와 다르거나 값의 꼴이 다를 때
    """
    data = _exact(data, frozenset(_COUNTER_READERS), where)
    return DownloadCounters(
        **{name: read(data[name], f"{where}.{name}") for name, read in _COUNTER_READERS.items()}
    )


def _counters(value: object, where: str) -> DownloadCounters:
    return counters_from_wire(value, where)


@dataclass(frozen=True)
class StreamSpec:
    """마스터 플레이리스트의 변형 하나를 다시 찾는 값 — ``StreamKey``의 다섯 값과 같다."""

    width: int  # RESOLUTION의 가로 픽셀
    height: int  # RESOLUTION의 세로 픽셀
    frame_rate: float | None  # FRAME-RATE. 선언이 없으면 None
    bandwidth: int | None  # BANDWIDTH(bps). 선언이 없으면 None
    average_bandwidth: int | None  # AVERAGE-BANDWIDTH(bps). 선언이 없으면 None

    _KEYS: ClassVar = frozenset({"width", "height", "frame_rate", "bandwidth", "average_bandwidth"})

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "width": self.width,
            "height": self.height,
            "frame_rate": self.frame_rate,
            "bandwidth": self.bandwidth,
            "average_bandwidth": self.average_bandwidth,
        }

    @classmethod
    def from_wire(cls, data: object, where: str = "stream") -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, cls._KEYS, where)
        return cls(
            width=_int(data["width"], f"{where}.width"),
            height=_int(data["height"], f"{where}.height"),
            frame_rate=_optional(_float)(data["frame_rate"], f"{where}.frame_rate"),
            bandwidth=_optional(_int)(data["bandwidth"], f"{where}.bandwidth"),
            average_bandwidth=_optional(_int)(
                data["average_bandwidth"], f"{where}.average_bandwidth"
            ),
        )


def _stream(value: object, where: str) -> StreamSpec:
    return StreamSpec.from_wire(value, where)


@dataclass(frozen=True)
class ContentSpec:
    """엔진에 넘기는 컨텐츠 — ``Content``에서 엔진이 읽는 필드만 담는다.

    ``Content``의 ``video_id`` · ``in_key`` · ``encryption_type`` · ``live_rewind_playback_json``은
    core · app 어디에서도 읽거나 채우지 않아 싣지 않는다. 해석된 객체(``mp4_head`` ·
    ``mp4_pending`` · ``fmp4_head`` · ``ts_head``)도 싣지 않는다 — JSON으로 보낼 수 없다.
    """

    content_type: str  # ContentType 값("video" 등)
    url: str
    output_path: str
    download_path: str
    resolution: int | None
    base_url: str | None  # None이면 엔진이 해석한다
    stream: StreamSpec | None  # 인코딩 전 다시보기에서 고른 변형. 없으면 해상도로 찾는다
    selections: tuple[TimeRange, ...]  # 받을 구간 목록. 빈 튜플 = 전체 다운로드
    selection_paths: tuple[str, ...]  # 구간마다의 산출물 경로 후보 — selections와 같은 순서

    _KEYS: ClassVar = frozenset(
        {
            "content_type",
            "url",
            "output_path",
            "download_path",
            "resolution",
            "base_url",
            "stream",
            "selections",
            "selection_paths",
        }
    )

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "content_type": self.content_type,
            "url": self.url,
            "output_path": self.output_path,
            "download_path": self.download_path,
            "resolution": self.resolution,
            "base_url": self.base_url,
            "stream": None if self.stream is None else self.stream.to_wire(),
            "selections": _selections_wire(self.selections),
            "selection_paths": list(self.selection_paths),
        }

    @classmethod
    def from_wire(cls, data: object, where: str = "content") -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, cls._KEYS, where)
        return cls(
            content_type=_member(CONTENT_TYPES)(data["content_type"], f"{where}.content_type"),
            url=_str(data["url"], f"{where}.url"),
            output_path=_str(data["output_path"], f"{where}.output_path"),
            download_path=_str(data["download_path"], f"{where}.download_path"),
            resolution=_optional(_int)(data["resolution"], f"{where}.resolution"),
            base_url=_optional(_str)(data["base_url"], f"{where}.base_url"),
            stream=_optional(_stream)(data["stream"], f"{where}.stream"),
            selections=_selections(data["selections"], f"{where}.selections"),
            selection_paths=_strs(data["selection_paths"], f"{where}.selection_paths"),
        )


# ── 이어받기 기록 ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FileRef:
    """임시 폴더에 쓴 파일 하나의 경로와 크기 — moov 원본 바이트 파일 등."""

    path: str
    size: int  # 바이트

    _KEYS: ClassVar = frozenset({"path", "size"})

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {"path": self.path, "size": self.size}

    @classmethod
    def from_wire(cls, data: object, where: str = "file") -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, cls._KEYS, where)
        return cls(
            path=_str(data["path"], f"{where}.path"), size=_int(data["size"], f"{where}.size")
        )


def _file_ref(value: object, where: str) -> FileRef:
    return FileRef.from_wire(value, where)


@dataclass(frozen=True)
class ResumeIdentity:
    """기록이 같은 것을 받는 실행의 것인지 가리는 값이다."""

    url: str
    resolution: int | None
    stream: StreamSpec | None
    output_path: str
    selections: tuple[TimeRange, ...]  # 그 실행의 구간 목록. 빈 튜플 = 전체 다운로드

    _KEYS: ClassVar = frozenset({"url", "resolution", "stream", "output_path", "selections"})

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "url": self.url,
            "resolution": self.resolution,
            "stream": None if self.stream is None else self.stream.to_wire(),
            "output_path": self.output_path,
            "selections": _selections_wire(self.selections),
        }

    @classmethod
    def from_wire(cls, data: object, where: str = "identity") -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, cls._KEYS, where)
        return cls(
            url=_str(data["url"], f"{where}.url"),
            resolution=_optional(_int)(data["resolution"], f"{where}.resolution"),
            stream=_optional(_stream)(data["stream"], f"{where}.stream"),
            output_path=_str(data["output_path"], f"{where}.output_path"),
            selections=_selections(data["selections"], f"{where}.selections"),
        )


@dataclass(frozen=True)
class SourceRef:
    """mp4 구간 다운로드의 임시 원본 — ``SectionResume.source_*``와 같은 세 값이다."""

    path: str | None  # 전송을 끝낸 임시 원본의 경로
    size: int | None  # 그 파일의 크기(바이트)
    sections: tuple[int, ...] | None  # 임시 원본이 범위를 담고 있는 구간 번호(오름차순)

    _KEYS: ClassVar = frozenset({"path", "size", "sections"})

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "path": self.path,
            "size": self.size,
            "sections": None if self.sections is None else list(self.sections),
        }

    @classmethod
    def from_wire(cls, data: object, where: str = "source") -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, cls._KEYS, where)
        return cls(
            path=_optional(_str)(data["path"], f"{where}.path"),
            size=_optional(_int)(data["size"], f"{where}.size"),
            sections=_optional(_ints)(data["sections"], f"{where}.sections"),
        )


def _source_ref(value: object, where: str) -> SourceRef:
    return SourceRef.from_wire(value, where)


@dataclass(frozen=True)
class PlaylistFingerprint:
    """다시 받은 HLS 플레이리스트가 같은 것인지 보는 값 — 세그먼트 주소는 서명이 만료되어 싣지 않는다.

    ``of``로만 만들고 객체째 비교한다. 칸을 골라 비교하면 경계만 바뀐 플레이리스트를 놓친다 (#190).
    """

    segments: int  # 세그먼트 수
    duration: float  # #EXTINF의 합(초)
    durations_sha256: str  # 세그먼트마다의 #EXTINF를 차례대로 넣은 SHA-256(16진수 64자)

    _KEYS: ClassVar = frozenset({"segments", "duration", "durations_sha256"})

    @classmethod
    def of(cls, durations: Sequence[float]) -> Self:
        """세그먼트마다의 길이(초, 플레이리스트의 차례)로 만든다. OS · 실행마다 값이 같다."""
        packed = struct.pack(f"<{len(durations)}d", *durations)  # 리틀 엔디언 배정밀도로 고정한다
        return cls(len(durations), math.fsum(durations), hashlib.sha256(packed).hexdigest())

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "segments": self.segments,
            "duration": self.duration,
            "durations_sha256": self.durations_sha256,
        }

    @classmethod
    def from_wire(cls, data: object, where: str = "playlist_fingerprint") -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, cls._KEYS, where)
        return cls(
            segments=_int(data["segments"], f"{where}.segments"),
            duration=_float(data["duration"], f"{where}.duration"),
            durations_sha256=_str(data["durations_sha256"], f"{where}.durations_sha256"),
        )


def _fingerprint(value: object, where: str) -> PlaylistFingerprint:
    return PlaylistFingerprint.from_wire(value, where)


@dataclass(frozen=True)
class ResumeRecord:
    """이어받기 기록 — 받아 둔 것이 있는 곳과 그것이 맞는지 볼 확인 값만 담는다.

    엔진이 ``failed`` · ``resume_point`` 통지로 보내고, 앱(카드)이 마지막 하나를 들고 있다가
    ``submit``으로 되돌려 준다. 받아 둔 데이터 · 해석된 색인은 ``temp_dir``의 파일로 두고 여기에
    싣지 않는다. 복호화 키 · 쿠키 · 세그먼트 주소(서명 값)도 싣지 않는다 — 이 객체의 repr과
    JSON은 로그 · 저장소로 나가도 된다.

    ``done``은 산출물 파일을 끝까지 쓴 구간만 넣는다. 이어받는 엔진은 기록에 있는 것도 다시
    확인한다(``SectionResume.with_files_checked`` · 세그먼트 검사).
    """

    version: int  # 기록 꼴 번호 — RECORD_VERSION
    kind: str  # RECORD_KINDS 가운데 하나
    identity: ResumeIdentity
    temp_dir: str | None  # 받아 둔 것이 있는 폴더
    paths: tuple[str, ...]  # 구간 파일 경로 — identity.selections와 같은 순서
    done: tuple[int, ...]  # 끝낸 구간 번호(0부터, 오름차순)
    done_sizes: tuple[tuple[int, int], ...]  # (끝낸 구간 번호, 그 파일 크기(바이트))
    stored: tuple[int, ...]  # temp_dir에 온전하게 받아 둔 세그먼트 번호(오름차순) — HLS
    parts: tuple[tuple[int, int], ...]  # 끝낸 파트의 바이트 범위(양 끝 포함) — whole_file
    source: SourceRef | None  # mp4 구간: 임시 원본
    moov_file: FileRef | None  # mp4: moov 원본 바이트를 쓴 파일
    playlist_fingerprint: PlaylistFingerprint | None  # HLS: 플레이리스트 확인 값
    playlist_ref: str | None  # HLS: 플레이리스트 주소에서 쿼리 · 프래그먼트를 뺀 값
    frame_rate: str | None  # 구간을 정한 쪽이 고른 프레임률 — "30000/1001" 꼴
    written_at: str  # 기록을 쓴 시각(UTC ISO 8601)

    _KEYS: ClassVar = frozenset(
        {
            "version",
            "kind",
            "identity",
            "temp_dir",
            "paths",
            "done",
            "done_sizes",
            "stored",
            "parts",
            "source",
            "moov_file",
            "playlist_fingerprint",
            "playlist_ref",
            "frame_rate",
            "written_at",
        }
    )

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "version": self.version,
            "kind": self.kind,
            "identity": self.identity.to_wire(),
            "temp_dir": self.temp_dir,
            "paths": list(self.paths),
            "done": list(self.done),
            "done_sizes": [list(pair) for pair in self.done_sizes],
            "stored": list(self.stored),
            "parts": [list(pair) for pair in self.parts],
            "source": None if self.source is None else self.source.to_wire(),
            "moov_file": None if self.moov_file is None else self.moov_file.to_wire(),
            "playlist_fingerprint": (
                None if self.playlist_fingerprint is None else self.playlist_fingerprint.to_wire()
            ),
            "playlist_ref": self.playlist_ref,
            "frame_rate": self.frame_rate,
            "written_at": self.written_at,
        }

    @classmethod
    def from_wire(cls, data: object, where: str = "record") -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``.

        ``version``이 지금 꼴 번호와 다른지는 보지 않는다 — 옛 기록을 어떻게 할지는 기록을
        저장하는 쪽이 정한다.
        """
        data = _exact(data, cls._KEYS, where)
        return cls(
            version=_int(data["version"], f"{where}.version"),
            kind=_member(RECORD_KINDS)(data["kind"], f"{where}.kind"),
            identity=ResumeIdentity.from_wire(data["identity"], f"{where}.identity"),
            temp_dir=_optional(_str)(data["temp_dir"], f"{where}.temp_dir"),
            paths=_strs(data["paths"], f"{where}.paths"),
            done=_ints(data["done"], f"{where}.done"),
            done_sizes=_int_pairs(data["done_sizes"], f"{where}.done_sizes"),
            stored=_ints(data["stored"], f"{where}.stored"),
            parts=_int_pairs(data["parts"], f"{where}.parts"),
            source=_optional(_source_ref)(data["source"], f"{where}.source"),
            moov_file=_optional(_file_ref)(data["moov_file"], f"{where}.moov_file"),
            playlist_fingerprint=_optional(_fingerprint)(
                data["playlist_fingerprint"], f"{where}.playlist_fingerprint"
            ),
            playlist_ref=_optional(_playlist_ref)(data["playlist_ref"], f"{where}.playlist_ref"),
            frame_rate=_optional(_frame_rate)(data["frame_rate"], f"{where}.frame_rate"),
            written_at=_str(data["written_at"], f"{where}.written_at"),
        )


def _record(value: object, where: str) -> ResumeRecord:
    return ResumeRecord.from_wire(value, where)


# ── 메시지 ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class HelloCommand:
    """앱이 엔진을 띄운 직후 한 번 보낸다. 엔진은 ``ReadyNotice``로 답한다."""

    T: ClassVar = "hello"
    protocol: int  # PROTOCOL
    app_version: str
    parent_pid: int  # 앱 프로세스 id

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "protocol": self.protocol,
            "app_version": self.app_version,
            "parent_pid": self.parent_pid,
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "protocol", "app_version", "parent_pid"}), cls.T)
        return cls(
            protocol=_int(data["protocol"], "hello.protocol"),
            app_version=_str(data["app_version"], "hello.app_version"),
            parent_pid=_int(data["parent_pid"], "hello.parent_pid"),
        )


@dataclass(frozen=True)
class SubmitCommand:
    """다운로드 한 건을 시작한다. 엔진은 구간 파일 이름을 예약하고 ``AcceptedNotice``로 답한다."""

    T: ClassVar = "submit"
    job: str  # 카드가 정하는 다운로드 한 건의 id
    attempt: int  # 뷰모델의 시도 번호(#410)
    content: ContentSpec
    resume: ResumeRecord | None  # 이어받을 기록. None이면 처음부터 받는다
    moov: FileRef | None  # 구간을 정할 때 받은 moov 원본 바이트 파일. None이면 엔진이 받는다
    log_info: Mapping[str, str] = field(default_factory=dict)  # 시작 정보 블록에 적을 문자열

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "content": self.content.to_wire(),
            "resume": None if self.resume is None else self.resume.to_wire(),
            "moov": None if self.moov is None else self.moov.to_wire(),
            "log_info": dict(self.log_info),
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(
            data,
            frozenset({"t", "job", "attempt", "content", "resume", "moov", "log_info"}),
            cls.T,
        )
        return cls(
            job=_str(data["job"], "submit.job"),
            attempt=_int(data["attempt"], "submit.attempt"),
            content=ContentSpec.from_wire(data["content"], "submit.content"),
            resume=_optional(_record)(data["resume"], "submit.resume"),
            moov=_optional(_file_ref)(data["moov"], "submit.moov"),
            log_info=_text_map(data["log_info"], "submit.log_info"),
        )


@dataclass(frozen=True)
class _JobCommand:
    """다운로드 한 건의 상태를 바꾸는 명령 — 허용되지 않는 전이면 엔진이 ``RejectedNotice``로 답한다."""

    T: ClassVar[str]
    job: str
    attempt: int

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {"t": self.T, "job": self.job, "attempt": self.attempt}

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt"}), cls.T)
        return cls(
            job=_str(data["job"], f"{cls.T}.job"),
            attempt=_int(data["attempt"], f"{cls.T}.attempt"),
        )


@dataclass(frozen=True)
class PauseCommand(_JobCommand):
    """일시정지한다."""

    T: ClassVar = "pause"


@dataclass(frozen=True)
class ResumeCommand(_JobCommand):
    """일시정지한 다운로드를 다시 받는다."""

    T: ClassVar = "resume"


@dataclass(frozen=True)
class StopCommand(_JobCommand):
    """중지한다. 같은 건에 두 번 보내면 두 번째는 ``RejectedNotice``다."""

    T: ClassVar = "stop"


@dataclass(frozen=True)
class SuspendCommand(_JobCommand):
    """앱을 닫을 때 받기를 멈추되 임시 폴더 · 받은 파트를 남긴다 — 마지막 ``ResumePointNotice`` 뒤 ``ended``."""

    T: ClassVar = "suspend"


@dataclass(frozen=True)
class ShutdownCommand:
    """엔진을 끝낸다. 도는 일이 있으면 중지처럼 정리한다."""

    T: ClassVar = "shutdown"

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {"t": self.T}

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        _exact(data, frozenset({"t"}), cls.T)
        return cls()


@dataclass(frozen=True)
class ReadyNotice:
    """``HelloCommand``에 답한다."""

    T: ClassVar = "ready"
    protocol: int  # PROTOCOL
    pid: int  # 엔진 프로세스 id

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {"t": self.T, "protocol": self.protocol, "pid": self.pid}

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "protocol", "pid"}), cls.T)
        return cls(
            protocol=_int(data["protocol"], "ready.protocol"),
            pid=_int(data["pid"], "ready.pid"),
        )


@dataclass(frozen=True)
class AcceptedNotice:
    """``SubmitCommand``를 받고 구간 파일 이름 예약을 마쳤다 — 정한 경로를 알린다."""

    T: ClassVar = "accepted"
    job: str
    attempt: int
    section_paths: tuple[str, ...]  # 예약한 구간 파일 경로. 전체 다운로드면 빈 튜플

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "section_paths": list(self.section_paths),
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt", "section_paths"}), cls.T)
        return cls(
            job=_str(data["job"], "accepted.job"),
            attempt=_int(data["attempt"], "accepted.attempt"),
            section_paths=_strs(data["section_paths"], "accepted.section_paths"),
        )


@dataclass(frozen=True)
class StateNotice:
    """상태 기계가 전이했다 — 상태는 ``DownloadState`` 이름 문자열로 싣는다."""

    T: ClassVar = "state"
    job: str
    attempt: int
    seq: int  # 한 건 안에서 1씩 오르는 차례 번호
    state: DownloadState

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "seq": self.seq,
            "state": self.state.name,
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt", "seq", "state"}), cls.T)
        return cls(
            job=_str(data["job"], "state.job"),
            attempt=_int(data["attempt"], "state.attempt"),
            seq=_int(data["seq"], "state.seq"),
            state=_state(data["state"], "state.state"),
        )


@dataclass(frozen=True)
class ProgressNotice:
    """진행 상황 — 0.25초마다(#557). ``ProgressEvent``의 값과 그때의 값 묶음을 싣는다."""

    T: ClassVar = "progress"
    job: str
    attempt: int
    seq: int
    downloaded: int  # 받은 바이트
    total: int | None  # 받을 바이트. 모르면 None
    speed: float | None  # 바이트/초. 표본이 모이기 전이면 None
    active: int | None  # 받는 중인 스레드 수
    counters: DownloadCounters

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "seq": self.seq,
            "downloaded": self.downloaded,
            "total": self.total,
            "speed": self.speed,
            "active": self.active,
            "counters": counters_to_wire(self.counters),
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(
            data,
            frozenset(
                {"t", "job", "attempt", "seq", "downloaded", "total", "speed", "active", "counters"}
            ),
            cls.T,
        )
        return cls(
            job=_str(data["job"], "progress.job"),
            attempt=_int(data["attempt"], "progress.attempt"),
            seq=_int(data["seq"], "progress.seq"),
            downloaded=_int(data["downloaded"], "progress.downloaded"),
            total=_optional(_int)(data["total"], "progress.total"),
            speed=_optional(_float)(data["speed"], "progress.speed"),
            active=_optional(_int)(data["active"], "progress.active"),
            counters=_counters(data["counters"], "progress.counters"),
        )


@dataclass(frozen=True)
class MergeStartNotice:
    """병합 · 컷을 시작했다."""

    T: ClassVar = "merge_start"
    job: str
    attempt: int
    seq: int

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {"t": self.T, "job": self.job, "attempt": self.attempt, "seq": self.seq}

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt", "seq"}), cls.T)
        return cls(
            job=_str(data["job"], "merge_start.job"),
            attempt=_int(data["attempt"], "merge_start.attempt"),
            seq=_int(data["seq"], "merge_start.seq"),
        )


@dataclass(frozen=True)
class ResumePointNotice:
    """지금까지 받은 것의 이어받기 기록 — 카드가 마지막 하나를 든다."""

    T: ClassVar = "resume_point"
    job: str
    attempt: int
    seq: int
    record: ResumeRecord

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "seq": self.seq,
            "record": self.record.to_wire(),
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt", "seq", "record"}), cls.T)
        return cls(
            job=_str(data["job"], "resume_point.job"),
            attempt=_int(data["attempt"], "resume_point.attempt"),
            seq=_int(data["seq"], "resume_point.seq"),
            record=_record(data["record"], "resume_point.record"),
        )


@dataclass(frozen=True)
class FinishedNotice:
    """다운로드를 마쳤다."""

    T: ClassVar = "finished"
    job: str
    attempt: int
    seq: int
    counters: DownloadCounters
    elapsed: float  # 걸린 시간(초)

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "seq": self.seq,
            "counters": counters_to_wire(self.counters),
            "elapsed": self.elapsed,
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt", "seq", "counters", "elapsed"}), cls.T)
        return cls(
            job=_str(data["job"], "finished.job"),
            attempt=_int(data["attempt"], "finished.attempt"),
            seq=_int(data["seq"], "finished.seq"),
            counters=_counters(data["counters"], "finished.counters"),
            elapsed=_float(data["elapsed"], "finished.elapsed"),
        )


@dataclass(frozen=True)
class FailedNotice:
    """다운로드가 실패했다 — 엔진이 예외에서 고른 안내 키와, 이어받을 수 있으면 기록을 싣는다."""

    T: ClassVar = "failed"
    job: str
    attempt: int
    seq: int
    key: str | None  # 실패 안내 키(예외 클래스의 failure_key 등). 고르지 못했으면 None
    counters: DownloadCounters
    record: ResumeRecord | None  # 이어받을 기록. 없으면 None

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "seq": self.seq,
            "key": self.key,
            "counters": counters_to_wire(self.counters),
            "record": None if self.record is None else self.record.to_wire(),
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(
            data,
            frozenset({"t", "job", "attempt", "seq", "key", "counters", "record"}),
            cls.T,
        )
        return cls(
            job=_str(data["job"], "failed.job"),
            attempt=_int(data["attempt"], "failed.attempt"),
            seq=_int(data["seq"], "failed.seq"),
            key=_optional(_str)(data["key"], "failed.key"),
            counters=_counters(data["counters"], "failed.counters"),
            record=_optional(_record)(data["record"], "failed.record"),
        )


@dataclass(frozen=True)
class RejectedNotice:
    """허용되지 않는 전이의 명령을 받았다 — 그 명령과 그때 상태를 알린다."""

    T: ClassVar = "rejected"
    job: str
    attempt: int
    command: str  # JOB_COMMANDS 가운데 하나
    state: DownloadState

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "command": self.command,
            "state": self.state.name,
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt", "command", "state"}), cls.T)
        return cls(
            job=_str(data["job"], "rejected.job"),
            attempt=_int(data["attempt"], "rejected.attempt"),
            command=_member(JOB_COMMANDS)(data["command"], "rejected.command"),
            state=_state(data["state"], "rejected.state"),
        )


@dataclass(frozen=True)
class EndedNotice:
    """그 건의 마지막 메시지 — 이 뒤로 그 건의 통지는 없다."""

    T: ClassVar = "ended"
    job: str
    attempt: int
    seq: int
    how: str  # ENDED_HOWS 가운데 하나

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {
            "t": self.T,
            "job": self.job,
            "attempt": self.attempt,
            "seq": self.seq,
            "how": self.how,
        }

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "job", "attempt", "seq", "how"}), cls.T)
        return cls(
            job=_str(data["job"], "ended.job"),
            attempt=_int(data["attempt"], "ended.attempt"),
            seq=_int(data["seq"], "ended.seq"),
            how=_member(ENDED_HOWS)(data["how"], "ended.how"),
        )


@dataclass(frozen=True)
class HeartbeatNotice:
    """엔진이 살아 있다 — 1초마다, 받는 일이 없어도 보낸다."""

    T: ClassVar = "heartbeat"
    rss: int  # 엔진 프로세스 상주 메모리(바이트)

    def to_wire(self) -> dict[str, Any]:
        """JSON 객체로 바꾼다."""
        return {"t": self.T, "rss": self.rss}

    @classmethod
    def from_wire(cls, data: object) -> Self:
        """JSON 객체에서 만든다. 꼴이 다르면 ``WireError``."""
        data = _exact(data, frozenset({"t", "rss"}), cls.T)
        return cls(rss=_int(data["rss"], "heartbeat.rss"))


type Command = (
    HelloCommand
    | SubmitCommand
    | PauseCommand
    | ResumeCommand
    | StopCommand
    | SuspendCommand
    | ShutdownCommand
)
type Notice = (
    ReadyNotice
    | AcceptedNotice
    | StateNotice
    | ProgressNotice
    | MergeStartNotice
    | ResumePointNotice
    | FinishedNotice
    | FailedNotice
    | RejectedNotice
    | EndedNotice
    | HeartbeatNotice
)
type Message = Command | Notice

# 앱 → 엔진 명령의 종류
COMMAND_TYPES: tuple[type, ...] = (
    HelloCommand,
    SubmitCommand,
    PauseCommand,
    ResumeCommand,
    StopCommand,
    SuspendCommand,
    ShutdownCommand,
)
# 엔진 → 앱 통지의 종류
NOTICE_TYPES: tuple[type, ...] = (
    ReadyNotice,
    AcceptedNotice,
    StateNotice,
    ProgressNotice,
    MergeStartNotice,
    ResumePointNotice,
    FinishedNotice,
    FailedNotice,
    RejectedNotice,
    EndedNotice,
    HeartbeatNotice,
)
_BY_T: dict[str, Any] = {cls.T: cls for cls in (*COMMAND_TYPES, *NOTICE_TYPES)}


def encode(message: Message) -> str:
    """메시지를 JSON 한 줄로 바꾼다 — 끝에 줄 바꿈 문자는 붙이지 않는다.

    Raises:
        TypeError: JSON이 아닌 값(``bytes`` · 예외 · dataclass 객체 등)이 실려 있을 때
        ValueError: NaN · 무한대가 실려 있을 때
    """
    return json.dumps(message.to_wire(), ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _no_constant(name: str) -> object:
    raise WireError(f"JSON이 아닌 수 {name}")


def _no_duplicate(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise WireError(f"겹친 키 {sorted(key for key, _ in pairs)}")
    return data


def decode(line: str) -> Message:
    """JSON 한 줄을 메시지로 바꾼다. 앞뒤 공백 · 줄 바꿈 문자는 무시한다.

    Raises:
        WireError: JSON이 아니거나, 모르는 종류 · 모르는 키 · 빠진 키 · 겹친 키 · 꼴이 다른 값이
            있을 때
    """
    try:
        data = json.loads(line, parse_constant=_no_constant, object_pairs_hook=_no_duplicate)
    except WireError:
        raise
    except ValueError as exc:
        raise WireError(f"JSON이 아니다 — {exc}") from exc
    if not isinstance(data, dict):
        raise WireError(f"객체가 아니다 — {type(data).__name__}")
    kind = data.get("t")
    cls = _BY_T.get(kind) if isinstance(kind, str) else None
    if cls is None:
        raise WireError(f"모르는 메시지 종류 — {kind!r}")
    return cls.from_wire(data)
