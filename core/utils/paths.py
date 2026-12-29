"""산출물 경로 유틸 — 파일명 조립·중복 회피·임시 폴더 명명 (#105).

산출물 파일명(기본 템플릿이면 `{제목} {해상도}p.mp4`) 조립이 GUI(app/viewmodels/content_viewmodel.py)와
헤드리스 스크립트(scripts/headless_download.py)에 같은 식으로 중복돼
있었고, 어느 쪽도 기존 파일 존재를 확인하지 않아 같은 제목의 VOD를
받으면 이전 파일이 경고 없이 덮어써졌다. 이 모듈이 조립·중복 회피의
단일 지점이다 — 호출부는 build_output_path 하나만 부른다.

파일명 템플릿(#648)도 여기서 푼다. 템플릿 글과 토큰 값은 호출부가 인자로 넘긴다 — core는 설정을
읽지 않는다. 인자를 넘기지 않으면 기본 템플릿(`DEFAULT_NAME_TEMPLATE`)이고, 그 이름은 템플릿이
생기기 전과 바이트 단위로 같다.

중복 회피 시점: 경로는 다운로드 시작 직전(output_path 배정 시점)에
확정된다. 앱은 다운로드를 한 건씩 순차 실행하므로(동시 실행 기본 1)
배정 시점의 존재 확인으로 충분하다. 같은 폴더에 같은 제목을 동시에
받는 별도 프로세스(GUI+헤드리스 병행 등)까지는 보장하지 않는다 —
존재 확인과 파일 생성 사이의 원자성이 없기 때문이며, 알려진 한계로
문서화한다.

구간 다운로드(#309)는 카드 하나가 파일을 여럿 만든다. 구간 파일명은 다운로드가
시작할 때 한꺼번에 배정하고(build_section_output_paths), 배정한 이름은 다운로드가
끝날 때까지 프로세스 안에서 예약해 둔다 — 파일은 후처리 끝에야 생기므로, 디스크만
보면 동시에 도는 다른 다운로드가 같은 이름을 배정받는다.
"""

import hashlib
import os
import re
import shutil
import tempfile
import threading
import uuid
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from core.utils.disk_speed import measure_write_speed
from core.models.plan import MAX_SELECTIONS

# Windows에서 파일명에 쓸 수 없는 문자 + ASCII 제어 문자 전체(0x00–0x1F, 개행 포함).
# Windows는 제어 문자가 든 파일명 생성을 거부한다(EINVAL). 조회 단계
# (app/network.py)의 제목 정제도 이 함수를 쓰지만, core를 직접 쓰는 경로
# (헤드리스·다른 UI)가 정제를 빠뜨려도 안전하도록 여기서도 방어한다.
_INVALID_FILENAME_CHARS = re.compile(r'[\\/:\*\?"<>|\x00-\x1f]')

# Windows 예약 장치명 — 이름 시작이 예약어이고 바로 뒤가 끝·점·공백이면 방어한다.
# 이 앱의 파일명은 항상 " {해상도}p.mp4"가 뒤에 붙어 이름 전체가 예약어와 일치할 수는
# 없지만, 레거시 장치명 판정(RtlIsDosDeviceName)은 "CON."처럼 예약어+점 시작도 장치로
# 볼 수 있다. Windows 11 실측으로는 CON.mp4도 생성되지만(예약 완화) 지원 대상인
# Windows 10이 여전히 예약하므로 보수적으로 막는다.
_RESERVED_DEVICE_NAMES = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?=$|[. ])")

# 산출물 전체 경로 길이 상한 — Windows 기본 MAX_PATH(260)에서 중복 회피
# 접미사 " (n)"과 임시 폴더 접두사("CVDv2_temp_") 여유분을 뺀 값
_MAX_FULLPATH = 240

# 파일명(구성요소 하나)의 UTF-8 바이트 길이 상한 — POSIX 파일시스템(ext4 등)의
# 구성요소 제한 255바이트에서 " (n)"·임시 폴더 접두사(11바이트) 여유분을 뺀 값.
# 한글은 UTF-8로 3바이트라 문자 수 상한(_MAX_FULLPATH)만으로는 리눅스에서
# ENAMETOOLONG이 날 수 있다 (헤드리스 스크립트·CI가 리눅스에서 돈다)
_MAX_FILENAME_BYTES = 240

# POSIX 파일시스템이 파일명 구성요소 하나에 허용하는 UTF-8 바이트 수.
# _MAX_FILENAME_BYTES의 여유는 " (9)"까지만 덮는다 — 그보다 긴 중복 접미사가 붙은
# 이름에서 파생하는 임시 원본 이름은 이 값으로 다시 맞춘다
_MAX_COMPONENT_BYTES = 255

# 경로 하나에 쓸 수 있는 글자 수 — Windows 기본 MAX_PATH(260)에서 끝의 NUL을 뺀 값. 긴 경로
# 설정을 켜지 않은 PC에서는 이보다 긴 경로의 파일을 만들지 못하고, 설정과 무관하게 이보다 긴
# 폴더를 작업 폴더로 ffmpeg를 띄우지 못한다(WinError 267). 임시 폴더 · 임시 파일의 이름은 그
# 안에 만들 가장 깊은 파일까지 이 안에 들게 줄인다 (#323). 글자는 Windows가 세는 UTF-16 단위로
# 센다 — 이모지 같은 보조 평면 문자는 둘이다. 다른 OS도 같은 식으로 센다(그쪽 한도는 훨씬 길다)
_MAX_PATH_CHARS = 259

# 세그먼트 임시 폴더(temp_dir_for) 안에서 가장 긴 상대 경로 — 구간 컷의 작업 폴더
# section_<구간 번호>(0 … MAX_SELECTIONS − 1, m3u8 · 암호화 엔진)와 그 안의 경계 원본
# (head_source.mp4 · tail_source.mp4, core/sections/fmp4_cut.py). 세그먼트 파일(<번호>.m4v ·
# .ts)은 이보다 짧다 (#323)
_TEMP_DIR_DEEPEST = os.path.join(f"section_{MAX_SELECTIONS - 1}", "head_source.mp4")

# 구간 컷 임시 폴더(cut_temp_dir_for) 안에서 가장 긴 이름 — 다시 인코딩한 조각
# <조각 번호>_<종류>.mp4(core/sections/hybrid_cut.py — 조각은 셋까지, 가장 긴 종류는 whole) (#323)
_CUT_DIR_DEEPEST = "0_whole.mp4"

# 기본 파일명 템플릿 — 템플릿이 생기기 전의 이름과 같다 (#648)
DEFAULT_NAME_TEMPLATE = "{title} {resolution}"

# 템플릿에 쓸 수 있는 토큰 이름 — 저장 글은 화면 언어와 상관없이 이 이름이다 (#648)
NAME_TOKENS = ("title", "resolution", "live_date", "added_date", "video_id", "channel")

# 템플릿 글자 수 상한 — 설정 창 입력 칸과 설정 검증이 함께 쓴다 (#648)
MAX_NAME_TEMPLATE = 100

# 템플릿 안의 `{이름}` 하나. 짝이 없는 중괄호는 토큰이 아니라 그냥 글자다
_NAME_TOKEN = re.compile(r"\{([^{}]*)\}")

# name_template_problem이 돌려주는 까닭 — 쓸 수 없는 글자 · 모르는 토큰 · 너무 긴 템플릿
TEMPLATE_BAD_CHARACTERS = "characters"
TEMPLATE_UNKNOWN_TOKEN = "token"
TEMPLATE_TOO_LONG = "length"

# 배정했지만 아직 디스크에 없을 수 있는 구간 파일 경로 — 프로세스 안의 예약 (#309).
# 값은 비교용으로 정규화한 절대 경로다
_reserved_paths: set[str] = set()
_reserved_lock = threading.Lock()
# 구간 파일 이름(확장자 앞)에서 앞서 붙인 " (k)" — `_N` 뒤에만 온다 (#818)
_SECTION_SUFFIX = re.compile(r"(.*_\d+) \((\d+)\)")


def sanitize_filename(name: str) -> str:
    """파일명에 쓸 수 없는 문자를 제거하고 양끝 공백을 정리한다."""
    return _INVALID_FILENAME_CHARS.sub("", name).strip()


@dataclass(frozen=True)
class NameFields:
    """파일명 템플릿의 토큰 가운데 제목 · 해상도를 뺀 값 — 모르면 빈 글이다 (#648)."""

    live_date: str = ""  # {live_date} — 라이브 시작 날짜 YYYY-MM-DD
    added_date: str = ""  # {added_date} — 영상을 목록에 추가한 날짜 YYYY-MM-DD
    video_id: str = ""  # {video_id}
    channel: str = ""  # {channel}


def name_template_problem(template: str) -> tuple[str, str] | None:
    """템플릿을 쓸 수 없는 까닭을 돌려준다 — 쓸 수 있으면 None (#648).

    토큰 밖의 글자에 파일명에 쓸 수 없는 글자(제어 문자 포함)가 있거나, 모르는 ``{이름}``이 있거나,
    ``MAX_NAME_TEMPLATE``글자를 넘으면 쓸 수 없다. ``{title}``이 없는 템플릿 · 빈 템플릿 · 짝이 없는
    중괄호는 막지 않는다. 화면을 모르므로 문구는 부르는 쪽이 만든다.

    Returns:
        (까닭, 걸린 글) — 까닭은 ``TEMPLATE_*`` 가운데 하나. 걸린 글은 첫 글자 또는 ``{이름}``이고,
        너무 긴 템플릿이면 빈 글이다
    """
    for match in _NAME_TOKEN.finditer(template):
        if match.group(1) not in NAME_TOKENS:
            return TEMPLATE_UNKNOWN_TOKEN, match.group(0)
    bad = _INVALID_FILENAME_CHARS.search(_NAME_TOKEN.sub("", template))
    if bad:
        return TEMPLATE_BAD_CHARACTERS, bad.group(0)
    if len(template) > MAX_NAME_TEMPLATE:
        return TEMPLATE_TOO_LONG, ""
    return None


def split_name_template(
    template: str, resolution: int | str, tag: str = "", fields: NameFields = NameFields()
) -> tuple[str, ...]:
    """템플릿에서 제목을 뺀 토큰을 풀어 ``{title}`` 앞뒤 글로 나눈다 (#648).

    ``{title}``이 k개면 k + 1개다 — 앞뒤 글을 제목으로 이으면 이름이 된다(``{title}``이 없으면 이름
    전체 하나). 토큰 값은 정제하고, 템플릿 글자는 쓸 수 없는 글자만 지운다. 모르는 토큰은 글자
    그대로 둔다. 이름의 양끝이 될 공백은 지운다 — 빈 토큰 옆의 안쪽 공백은 합치지 않는다.

    토큰은 한 번만 푼다 — 값(채널 이름 등)에 든 ``{title}`` 글자는 토큰이 아니다.
    """
    values = {
        "resolution": f"{resolution}p{tag}",
        "live_date": fields.live_date,
        "added_date": fields.added_date,
        "video_id": fields.video_id,
        "channel": fields.channel,
    }
    pieces = [""]
    end = 0
    for match in _NAME_TOKEN.finditer(template):
        pieces[-1] += _INVALID_FILENAME_CHARS.sub("", template[end : match.start()])
        end = match.end()
        name = match.group(1)
        if name == "title":
            pieces.append("")
        elif name in values:
            pieces[-1] += sanitize_filename(values[name])
        else:
            pieces[-1] += _INVALID_FILENAME_CHARS.sub("", match.group(0))
    pieces[-1] += _INVALID_FILENAME_CHARS.sub("", template[end:])
    pieces[0] = pieces[0].lstrip()
    pieces[-1] = pieces[-1].rstrip()
    return tuple(pieces)


def output_name(
    title: str,
    resolution: int | str,
    tag: str = "",
    template: str = DEFAULT_NAME_TEMPLATE,
    fields: NameFields = NameFields(),
) -> str:
    """템플릿을 푼 이름 — 확장자 · 구간 번호 · 중복 표시가 붙기 전, 길이를 맞추기 전이다 (#648).

    설정 창 미리 보기가 쓴다. 산출물 경로는 ``build_output_path`` · ``build_section_output_paths``가
    같은 규칙으로 만든다.
    """
    safe_title, pieces = _named_parts(title, resolution, tag, template, fields)
    return safe_title.join(pieces)


def ensure_unique_path(path: str) -> str:
    """같은 경로가 이미 있으면 확장자 앞에 " (n)"을 붙인 새 경로를 반환한다.

    기존 파일을 절대 덮어쓰지 않기 위한 장치다 (#105 필수 조건).
    비어 있는 이름이 나올 때까지 n을 1부터 올린다.
    """
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 1
    while True:
        candidate = f"{stem} ({n}){ext}"
        if not os.path.exists(candidate):
            return candidate
        n += 1


def build_output_path(
    directory: str,
    title: str,
    resolution: int,
    tag: str = "",
    template: str = DEFAULT_NAME_TEMPLATE,
    fields: NameFields = NameFields(),
) -> str:
    """전체 다운로드의 산출물 경로를 조립한다 — 템플릿 풀기·정제·길이 제한·중복 회피 포함.

    파일명은 템플릿(#648)을 푼 이름 + `.mp4`다. 기본 템플릿이면 `{제목} {해상도}p.mp4`이고, 같은 이름이
    이미 있을 때만 " (n)"이 붙는다. tag는 `{해상도}p` 바로 뒤에 붙는다 — 해상도가 같은
    두 스트림을 가르는 표시(`720p(원본)`)이고, 대부분은 빈 문자열이다(#318). 전체 경로 문자 수 또는 파일명 바이트
    수가 상한을 넘으면 제목 부분만 잘라 맞추되(해상도 접미사·확장자 보존),
    원제목의 해시 6자리를 함께 붙인다 — 앞부분이 같은 긴 제목들이 절단 후
    동일해져 " (n)"만으로 구분되는(식별성 저하) 사태를 막기 위함이다.
    끝 점·공백 문제는 이름 끝에 항상 접미사가 붙는 구조라 발생하지
    않는다(제목의 점은 이름 중간에 놓인다).

    제목을 다 잘라도 넘거나 템플릿에 제목이 없으면 이름 전체의 앞부분을 자르고 그 이름의 해시를
    붙인다(기본 템플릿은 제외).
    """
    return ensure_unique_path(
        _candidate_path(directory, title, resolution, sanitize_filename(tag), "", template, fields)
    )


def build_section_output_paths(
    directory: str,
    title: str,
    resolution: int,
    count: int,
    template: str = DEFAULT_NAME_TEMPLATE,
    fields: NameFields = NameFields(),
) -> tuple[str, ...]:
    """구간 다운로드의 산출물 경로 count개를 한꺼번에 배정하고 예약한다 (#309).

    파일명은 템플릿을 푼 이름 + `_N.mp4`다 — 기본 템플릿이면 `{제목} {해상도}p_N.mp4`. N은 구간 목록의 순서이고 1부터 시작한다.
    구간이 하나여도 `_1`을 붙인다 — 접미사가 없으면 전체, `_N`이면 구간이다. 정제·길이
    제한은 ``build_output_path``와 같다.

    같은 이름이 디스크에 있거나 이 프로세스의 다른 다운로드가 예약해 두었으면 그
    구간에만 " (n)"을 붙인다 — `{제목} 1080p_1 (1).mp4`. 다운로드를 시작할 때 부르고,
    그 다운로드가 끝나면(성공·실패·중단) ``release_output_paths``로 예약을 푼다 —
    file 다운로더는 run()이 끝날 때 스스로 푼다.

    그 이름에서 파생한 임시 파일(``section_body_path_for`` · ``partial_source_path_for``)이 디스크에
    있어도 " (n)"을 붙인다. 일부 구간이 실패한 다운로드는 예약을 푼 뒤에도 그 파일을 재시도에 쓰려고
    남긴다 — 그 이름을 다른 카드가 받으면 같은 임시 파일을 열어 덮어쓰고, 그 카드의 재시도가 남의
    파일을 옮기거나 지운다 (#392). 이름이 같은 자리의 기록을 쓰는 재시도는
    ``reserve_section_output_paths``를 거치므로 자기 임시 파일 때문에 이름이 바뀌지 않는다.
    """
    paths = []
    with _reserved_lock:
        for number in range(1, count + 1):
            candidate = _candidate_path(
                directory, title, resolution, "", f"_{number}", template, fields
            )
            path = _first_free(
                candidate, lambda p: _path_key(p) in _reserved_paths or _has_kept_files(p)
            )
            _reserved_paths.add(_path_key(path))
            paths.append(path)
    return tuple(paths)


def section_output_candidates(
    directory: str,
    title: str,
    resolution: int,
    count: int,
    template: str = DEFAULT_NAME_TEMPLATE,
    fields: NameFields = NameFields(),
) -> tuple[str, ...]:
    """구간 다운로드의 산출물 경로 후보 count개를 만든다 — 예약하지 않는다 (#818).

    이름은 ``build_section_output_paths``와 같다. 디스크에 있는 이름과 남긴 임시 파일이 있는 이름만
    피해 " (n)"을 붙이고, 프로세스의 예약 표는 보지 않는다. 다운로드를 시작하는 앱이 부르고, 예약은
    엔진이 받은 뒤 ``reserve_new_section_output_paths``로 한다 — 예약 표가 엔진 쪽에 있다.
    """
    return tuple(
        _first_free(
            _candidate_path(directory, title, resolution, "", f"_{number}", template, fields),
            _has_kept_files,
        )
        for number in range(1, count + 1)
    )


def resumed_section_candidates(paths: Iterable[str], kept: Collection[int]) -> tuple[str, ...]:
    """이전 실행의 구간 파일 경로로 이어받을 때의 후보 경로를 만든다 — 예약하지 않는다 (#818).

    ``reserve_section_output_paths``에서 예약 표만 뺀 것이다. ``kept``(끝낸 구간 번호, 0부터)의 경로는
    그대로 두고, 나머지는 디스크에 파일이 있을 때만 " (n)"을 붙인다. 예약은 엔진이 기록의 경로로
    ``reserve_section_output_paths``를 불러 한다.
    """
    return tuple(
        path if number in kept else _first_free(path, lambda p: False)
        for number, path in enumerate(paths)
    )


def reserve_new_section_output_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """새로 받는 구간 다운로드의 후보 경로를 예약 표로 다시 검사해 예약한다 (#818).

    후보(``section_output_candidates``)가 다른 다운로드가 예약한 이름이면 그 구간에만 다음 번호
    " (n)"을 붙인다 — 후보가 이미 " (k)"를 달았으면 k 다음부터 찾는다. 결과는 같은 때에
    ``build_section_output_paths``를 부른 것과 같다. 끝나면 ``release_output_paths``로 푼다.
    """
    reserved = []
    with _reserved_lock:
        for path in paths:
            path = _next_free(path, lambda p: _path_key(p) in _reserved_paths or _has_kept_files(p))
            _reserved_paths.add(_path_key(path))
            reserved.append(path)
    return tuple(reserved)


def reserve_section_output_paths(paths: Iterable[str], kept: Collection[int]) -> tuple[str, ...]:
    """이전 실행이 배정한 구간 파일 경로를 그대로 다시 예약한다 (#309).

    일부 구간만 다시 처리할 때 쓴다. ``kept``(구간 번호, 0부터)의 경로는 이전 실행이 만든
    파일이 있는 자리다 — 디스크에 있어도 이름을 바꾸지 않고 그대로 돌려준다.
    ``build_section_output_paths``로 다시 배정하면 그 파일 때문에 모든 구간이 새 이름
    (" (n)")을 받는다. 그 밖의 경로도 비어 있으면 그대로 쓰고, 그 사이 다른 것이 차지했을
    때만 " (n)"을 붙인다. 끝나면 ``release_output_paths``로 예약을 푼다.
    """
    reserved = []
    with _reserved_lock:
        for number, path in enumerate(paths):
            if number not in kept:
                path = _first_free(path, lambda p: _path_key(p) in _reserved_paths)
            _reserved_paths.add(_path_key(path))
            reserved.append(path)
    return tuple(reserved)


def release_output_paths(paths: Iterable[str]) -> None:
    """``build_section_output_paths``가 예약한 경로를 푼다. 예약에 없는 경로는 무시한다."""
    with _reserved_lock:
        for path in paths:
            _reserved_paths.discard(_path_key(path))


@contextmanager
def hold_output_paths(paths: Iterable[str]) -> Iterator[bool]:
    """그 산출물 경로들이 모두 비어 있으면 함께 예약하고 참을 낸다 — 블록을 나가면 푼다 (#392).

    하나라도 다른 다운로드가 예약하고 있으면 아무것도 예약하지 않고 거짓을 낸다. 검사와 예약이 한
    잠금 안에서 끝나므로, 참을 받은 블록 안에서는 그 이름을 다른 다운로드가 배정받지 못한다 — 그
    이름에서 파생한 임시 파일을 옮기거나 지우는 동안 쓴다.
    """
    keys = {_path_key(path) for path in paths}
    with _reserved_lock:
        held = not keys & _reserved_paths
        if held:
            _reserved_paths.update(keys)
    try:
        yield held
    finally:
        if held:
            with _reserved_lock:
                _reserved_paths.difference_update(keys)


def partial_source_path_for(output_path: str) -> str:
    """구간 다운로드가 받은 바이트를 모아 둘 임시 원본 파일의 경로를 산출물 파일명에서 파생한다 (#309).

    산출물과 같은 디렉토리에 둔다 — 크기가 구간들의 합만큼이라 유저가 고른 저장 위치의
    공간을 쓴다. 첫 구간의 산출물 경로를 넘긴다 — 그 이름은 배정할 때 다른 다운로드의 예약 ·
    남긴 임시 파일과 겹치지 않게 정해졌으므로 임시 원본도 겹치지 않는다 (#392).

    접두사를 붙인 이름이 파일명 상한(255바이트)을 넘으면 산출물 이름을 잘라 맞추고
    자르기 전 이름의 해시 6자리를 붙인다 — 잘린 뒤 같아지는 이름끼리도 구분된다.
    """
    return _prefixed_sibling(output_path, "CVDv2_part_")


def section_body_path_for(output_path: str) -> str:
    """구간 파일을 다 쓰기 전까지 그 바이트를 둘 파일의 경로를 산출물 파일명에서 파생한다 (#309).

    구간 파일은 받으면서 채우고 머리(moov)를 마지막에 쓴다. 그 전의 파일은 mp4로 열리지
    않으므로 산출물의 이름으로 두지 않는다 — 다 쓰면 산출물의 이름으로 바꾼다. 같은
    디렉토리에 두어 이름 바꾸기가 같은 볼륨 안에서 끝난다.
    """
    return _prefixed_sibling(output_path, "CVDv2_body_")


def _has_kept_files(output_path: str) -> bool:
    """그 산출물 이름에서 파생한 본문 · 경계 원본 임시 파일이 디스크에 있는지 — 앞 실행이 남긴 것 (#392)."""
    return os.path.exists(section_body_path_for(output_path)) or os.path.exists(
        partial_source_path_for(output_path)
    )


def _prefixed_sibling(output_path: str, prefix: str) -> str:
    """산출물과 같은 폴더의, 산출물 이름 앞에 prefix를 붙인 mp4 경로 — 길이 상한을 넘기지 않는다."""
    stem = os.path.splitext(os.path.basename(output_path))[0]
    return _fitted_path(os.path.dirname(output_path), prefix, stem, ".mp4")


def _fitted_path(
    directory: str, prefix: str, stem: str, extension: str = "", deepest: str = ""
) -> str:
    """directory 안의 ``prefix + stem + extension`` 경로 — 상한을 넘으면 stem을 줄이고 해시를 붙인다.

    두 상한을 지킨다: 이 경로 아래 가장 깊이 만들 것(``deepest``, 없으면 이 경로 자체)의 전체
    경로가 ``_MAX_PATH_CHARS``자(UTF-16 단위) 안에 들고 (#323), 이 이름 하나가 ``_MAX_COMPONENT_BYTES``바이트
    안에 든다 (#309). 넘지 않으면 지금까지의 이름 그대로다.

    줄인 이름은 ``prefix + <stem의 앞부분> ~<stem의 해시 6자리> + extension``이다 — 같은 stem이면
    늘 같은 이름이고(재시도 · 이어받기가 이 이름으로 앞 실행의 것을 찾는다), 앞부분이 같은 다른
    stem과도 갈린다. 폴더가 너무 깊어 해시만 남겨도 넘으면 앞부분 한 글자와 해시로 둔다 — 그
    경로는 긴 경로 설정이 없으면 만들지 못한다.
    """
    name = prefix + stem + extension
    path = os.path.join(directory, name)
    measured = os.path.abspath(path)
    if deepest:
        measured = os.path.join(measured, deepest)
    over_chars = _utf16_units(measured) - _MAX_PATH_CHARS
    over_bytes = len(name.encode("utf-8")) - _MAX_COMPONENT_BYTES
    if over_chars <= 0 and over_bytes <= 0:
        return path
    marker = f" ~{hashlib.sha1(stem.encode('utf-8')).hexdigest()[:6]}"
    # 글자 수가 넘을 때만 글자로 자른다 — 바이트만 넘는 이름은 예전(#309)과 같은 이름이 나온다
    kept = stem
    if over_chars > 0:
        kept = _head_within_units(stem, _utf16_units(stem) - over_chars - len(marker))
    byte_budget = _MAX_COMPONENT_BYTES - len((prefix + marker + extension).encode("utf-8"))
    # 바이트열을 자른 뒤 깨진 꼬리 시퀀스를 버려 문자 경계를 지킨다
    kept = kept.encode("utf-8")[:byte_budget].decode("utf-8", "ignore")
    return os.path.join(directory, prefix + _joined_with_marker(kept, marker) + extension)


def _utf16_units(text: str) -> int:
    """Windows가 경로 길이로 세는 UTF-16 단위의 수 — 보조 평면 문자(이모지 등)는 둘이다.

    POSIX에서 디코드하지 못한 바이트가 든 경로는 짝 없는 서로게이트로 온다 — 그 글자도
    하나로 센다(``surrogatepass``). 그대로 인코드하면 예외가 난다.
    """
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _head_within_units(text: str, units: int) -> str:
    """text의 앞부분 가운데 UTF-16 단위가 units를 넘지 않는 가장 긴 것.

    units가 1 이상인데 첫 글자부터 넘으면(2단위 글자) 빈 문자열이다. units가 0 이하면 한 글자는
    남긴다 — 줄여도 들지 않는 깊은 폴더에서 예전과 같은 이름이 나온다.
    """
    total = 0
    for end, character in enumerate(text):
        total += 2 if ord(character) > 0xFFFF else 1
        if total > units:
            return text[: max(end, 1)] if units < 1 else text[:end]
    return text


def _joined_with_marker(head: str, marker: str) -> str:
    """줄인 앞부분 + 해시 표식 — 앞부분이 비면 표식의 앞 공백도 뺀다."""
    head = head.rstrip()
    return head + marker if head else marker.lstrip()


def _path_key(path: str) -> str:
    """예약 집합에서 비교할 모양 — 대소문자를 가리지 않는 OS에서는 접어서 본다."""
    return os.path.normcase(os.path.abspath(path))


def _first_free(path: str, taken) -> str:
    """디스크에도 없고 taken(path)도 거짓인 첫 경로 — 있으면 확장자 앞에 " (n)"을 붙여 찾는다."""
    stem, ext = os.path.splitext(path)
    candidate = path
    n = 0
    while os.path.exists(candidate) or taken(candidate):
        n += 1
        candidate = f"{stem} ({n}){ext}"
    return candidate


def _next_free(path: str, taken) -> str:
    """``_first_free``와 같되, 구간 이름 끝의 " (k)"는 떼고 그 다음 번호부터 찾는다 (#818).

    구간 이름은 늘 ``_N``으로 끝나므로 그 뒤의 " (k)"만 앞서 붙인 번호로 본다. 번호 k 아래는
    후보를 만들 때 디스크 · 남긴 임시 파일로 이미 피한 이름이다.
    """
    if not (os.path.exists(path) or taken(path)):
        return path
    stem, ext = os.path.splitext(path)
    numbered = _SECTION_SUFFIX.fullmatch(stem)
    base, n = (numbered.group(1), int(numbered.group(2))) if numbered else (stem, 0)
    while True:
        n += 1
        candidate = f"{base} ({n}){ext}"
        if not (os.path.exists(candidate) or taken(candidate)):
            return candidate


def _named_parts(
    title: str, resolution: int | str, tag: str, template: str, fields: NameFields
) -> tuple[str, tuple[str, ...]]:
    """(정제한 제목, 제목 앞뒤 글) — 제목으로 이으면 이름이다. 빈 이름 · 예약어를 막은 뒤의 값이다 (#648)."""
    safe_title = sanitize_filename(str(title)) or "video"
    pieces = split_name_template(template, resolution, tag, fields)
    if len(pieces) == 1 and not pieces[0]:
        pieces = ("video",)
    if _RESERVED_DEVICE_NAMES.match(safe_title.join(pieces)):
        if pieces[0]:
            pieces = ("_" + pieces[0], *pieces[1:])
        else:
            safe_title = "_" + safe_title
    return safe_title, pieces


def _name_excess(directory: str, name: str) -> tuple[int, int]:
    """이름이 상한을 넘는 양 — (전체 경로 UTF-16 단위, 파일명 UTF-8 바이트). 0 이하면 넘지 않는다.

    상한 둘을 함께 지킨다: 전체 경로 문자 수(Windows MAX_PATH 대비 — Windows처럼 UTF-16
    단위로 센다, #323)와 파일명 구성요소의 UTF-8 바이트 수(POSIX 255바이트 대비).
    """
    over_chars = _utf16_units(os.path.join(directory, name)) - _MAX_FULLPATH
    return over_chars, len(name.encode("utf-8")) - _MAX_FILENAME_BYTES


def _clipped_with_marker(text: str, units: int, byte_budget: int, source: str) -> str:
    """text의 앞부분(UTF-16 units단위 · byte_budget바이트 안) + 절단 표식 " ~{source의 해시 6자리}".

    같은 source면 같은 이름(결정적), 다른 source면 절단 후에도 서로 다른 이름이 된다.
    문자·바이트 어느 쪽 절단이든 동일하게 붙는다. 두 한도는 표식을 포함한 길이다.
    """
    marker = f" ~{hashlib.sha1(source.encode('utf-8')).hexdigest()[:6]}"
    # 보조 평면 문자가 없으면 UTF-16 단위가 곧 글자 수라 예전과 같은 자리에서 자른다
    clipped = _head_within_units(text, units - len(marker))
    # 바이트 예산으로 한 번 더 자른다 — UTF-8 바이트열을 자른 뒤 디코드에서
    # 깨진 꼬리 시퀀스를 버리는 방식이라 문자 경계(한글 3바이트·이모지
    # 4바이트)가 깨지지 않는다. 문자 절단만 일어난 경우엔 no-op이다
    kept_bytes = max(byte_budget - len(marker), 0)
    clipped = clipped.encode("utf-8")[:kept_bytes].decode("utf-8", "ignore")
    return _joined_with_marker(clipped, marker)


def _candidate_path(
    directory: str,
    title: str,
    resolution: int,
    tag: str,
    number: str,
    template: str,
    fields: NameFields,
) -> str:
    """중복 회피 전의 산출물 경로 — 템플릿을 푼 이름 + number(구간 `_N`) + `.mp4`. 길이를 맞춘다."""
    safe_title, pieces = _named_parts(title, resolution, tag, template, fields)
    ending = f"{number}.mp4"
    name = safe_title.join(pieces)
    over_chars, over_bytes = _name_excess(directory, name + ending)
    if over_chars <= 0 and over_bytes <= 0:
        return os.path.join(directory, name + ending)
    titles = len(pieces) - 1
    if titles:
        # 제목만 잘라 맞춘다. 제목이 여럿이면 넘는 만큼을 똑같이 나눠 자른다
        units = _utf16_units(safe_title) - -(-over_chars // titles)
        fixed_bytes = len(("".join(pieces) + ending).encode("utf-8"))
        byte_budget = (_MAX_FILENAME_BYTES - fixed_bytes) // titles
        clipped = _clipped_with_marker(safe_title, units, byte_budget, safe_title)
        shortened = clipped.join(pieces) + ending
        fits = max(_name_excess(directory, shortened)) <= 0
        # 기본 템플릿은 제목을 다 잘라도 넘는 깊은 폴더에서 지금까지의 이름 그대로 둔다(#647 계약)
        if fits or template == DEFAULT_NAME_TEMPLATE:
            return os.path.join(directory, shortened)
    # 제목을 다 잘라도 넘거나 제목이 없다 — 이름 전체의 앞부분을 자른다
    whole = _clipped_with_marker(
        name,
        _utf16_units(name) - max(over_chars, 0),
        _MAX_FILENAME_BYTES - len(ending.encode("utf-8")),
        name,
    )
    return os.path.join(directory, whole + ending)


def temp_dir_for(output_path: str, base_dir: str | None = None) -> str:
    """세그먼트 임시 폴더 경로를 산출물 파일명에서 파생한다.

    구 코드는 고정 이름("CVDv2_temp") 하나를 모든 다운로드가 공유해,
    같은 폴더로 향하는 두 다운로드가 겹치면 서로의 세그먼트 폴더를
    삭제·재생성할 수 있었다 (#105 확인 항목 4). 산출물 파일명(중복
    회피 후)에서 파생하면 다운로드마다 폴더가 구분된다.

    base_dir을 주면 그 디렉토리 아래에 만든다(#192 — 임시 폴더를 산출물과
    다른 매체로 보낼 때). 기본은 산출물과 같은 디렉토리(기존 동작 무변경).

    폴더 안에 만들 가장 깊은 파일(``_TEMP_DIR_DEEPEST``)까지 경로 길이 상한에 들지 않으면
    이름을 줄이고 해시를 붙인다(``_fitted_path``) — 같은 산출물 경로면 늘 같은 폴더다 (#323).
    """
    directory = base_dir if base_dir is not None else os.path.dirname(output_path)
    stem = os.path.splitext(os.path.basename(output_path))[0]
    return _fitted_path(directory, "CVDv2_temp_", stem, deepest=_TEMP_DIR_DEEPEST)


def segment_file_path_for(output_path: str) -> str:
    """세그먼트를 모두 받는 파일 하나의 경로를 산출물 파일명에서 파생한다 (#190).

    산출물과 같은 디렉토리에 두어 완성한 뒤 이름만 바꾼다. 확장자가 달라 받는 동안 mp4로 보이지
    않는다. 같은 산출물 경로면 늘 같은 이름이다 — 비정상 종료로 남은 파일은 다음에 같은 이름으로
    받을 때 덮어쓴다.
    """
    stem = os.path.splitext(os.path.basename(output_path))[0]
    return _fitted_path(os.path.dirname(output_path), "", stem, ".cvdpart")


def cut_temp_dir_for(output_path: str) -> str:
    """구간 컷의 중간 파일을 둘 임시 폴더 경로를 산출물 파일명에서 파생한다 (#309).

    산출물과 같은 디렉토리에 둔다 — 가운데(복사) 조각은 구간 길이만큼 커질 수 있어
    시스템 임시 폴더가 아니라 유저가 고른 저장 위치의 공간을 쓴다. 세그먼트 임시
    폴더(``temp_dir_for``)와 이름이 겹치지 않는다.

    폴더 안의 가장 긴 조각 이름(``_CUT_DIR_DEEPEST``)까지 경로 길이 상한에 들지 않으면 이름을
    줄이고 해시를 붙인다(``_fitted_path``) — 같은 산출물 경로면 늘 같은 폴더다 (#323).
    """
    stem = os.path.splitext(os.path.basename(output_path))[0]
    return _fitted_path(os.path.dirname(output_path), "CVDv2_cut_", stem, deepest=_CUT_DIR_DEEPEST)


# 임시 폴더를 분리할 스크래치 볼륨에 요구하는 최소 여유 공간 (#192).
# m3u8·hls_aes는 산출물 크기를 미리 모른다(DownloadPlan.total_size=None) —
# 정확한 소요량을 계산할 방법이 없으므로, 대부분의 VOD보다 넉넉한 고정
# 임계로 보수적으로 게이트한다. 이 추정이 틀려도(아주 긴 고화질 VOD 등)
# 최악의 결과는 디스크 부족 실패이며, 이는 분리하지 않았을 때도 스크래치
# 볼륨이 아닌 산출물 볼륨에서 똑같이 날 수 있는 기존 실패 부류다(#146
# 감사의 OSError 최후 방어선이 이미 처리한다) — 분리 여부와 무관한 위험이다.
_MIN_SCRATCH_FREE_BYTES = 10 * 1024**3  # 10 GiB

# 스크래치 볼륨이 산출물 볼륨보다 "뚜렷이" 빠르다고 볼 배수. 애매하면
# 분리하지 않는다는 원칙(#192)이라 노이즈에 흔들리지 않을 만큼 크게 잡는다
# — exFAT SD 카드 vs 로컬 SSD 실측(후처리 36배 차이)에 비하면 여유롭게
# 낮은 문턱이지만, 절반 정도 차이 나는 애매한 경우까지 분리로 몰지 않는다
_SEPARATION_SPEED_MARGIN = 2.0

# 시스템 임시 폴더 아래 스크래치 전용 서브폴더 이름. app.system.settings.APP_NAME과
# 뜻은 같지만 core는 app을 import할 수 없어(SPEC §3.1) 문자열을
# 이 자리에서 그대로 쓴다 — 실제 폴더 구분은 이름이 아니라 위치(시스템
# 임시 폴더 vs 산출물 폴더)가 하므로 문제되지 않는다
_SCRATCH_SUBDIR = "CVDv2_scratch"
# 스크래치 폴더 아래 moov 파일을 두는 하위 폴더 (#818)
_MOOV_SUBDIR = "moov"


def _scratch_base_dir() -> str:
    """시스템 임시 폴더 아래 앱 전용 스크래치 디렉토리 경로."""
    return os.path.join(tempfile.gettempdir(), _SCRATCH_SUBDIR)


def moov_file_path() -> str:
    """구간을 정할 때 받은 moov를 엔진에 넘길 파일의 새 경로 — 부를 때마다 다른 이름이다 (#818).

    시스템 임시 폴더의 앱 전용 폴더 아래 ``moov/<고유 이름>.mp4``다. 사용자 폴더에 쓰지 않는다 —
    산출물 이름은 엔진이 예약한 뒤에야 정해져 그 이름에서 파생할 수 없다. 포터블 실행도 같은
    자리다. 폴더는 쓰는 쪽이 만든다.
    """
    return os.path.join(_scratch_base_dir(), _MOOV_SUBDIR, f"{uuid.uuid4().hex}.mp4")


def _same_volume(a: str, b: str) -> bool:
    """두 경로가 같은 볼륨(장치)에 있는지 — 실패하면 보수적으로 "같다"로 본다.

    확인할 수 없으면 분리할 근거도 없다("애매하면 분리하지 않는다").
    """
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return True


def same_volume(a: str, b: str) -> bool:
    """두 경로가 같은 볼륨(장치)에 있는지 — 확인할 수 없으면 "같다"로 본다.

    여유 공간을 볼륨마다 따로 볼지 정하는 쪽(core.engine.segment_space)이 쓴다. 임시
    폴더를 정할 때와 같은 판정이다.
    """
    return _same_volume(a, b)


def choose_temp_dir(output_path: str) -> str:
    """세그먼트 임시 폴더 위치를 정한다 (#192).

    기본은 산출물과 같은 폴더(기존 동작) — 아래 조건을 **모두** 만족할
    때만 시스템 임시 폴더(로컬 매체일 가능성이 높다)로 보낸다. 하나라도
    실패·불확실하면 분리하지 않는다("애매하면 분리하지 않는다" 원칙,
    #192 — 잘못 분리해 시스템 디스크를 채우는 것이 그냥 느린 것보다
    나쁘다):

    1. 스크래치 볼륨에 여유 공간이 넉넉한가(고정 임계 — 위 상수 참고)
    2. 산출물 폴더와 스크래치 폴더가 이미 같은 볼륨이면 분리할 이유가
       없다(비교할 것도 없이 그대로 둔다)
    3. 스크래치 폴더가 실제로 쓰기 가능하고, 산출물 폴더보다 뚜렷이
       (_SEPARATION_SPEED_MARGIN배 이상) 빠른가

    산출물 위치 자체는 절대 바꾸지 않는다 — ffmpeg가 세그먼트를 파이프로
    받아 산출물에 직접 쓰므로(core/utils/ffmpeg.py) 복사 단계가 없다.
    """
    default = temp_dir_for(output_path)
    output_dir = os.path.dirname(output_path) or "."
    scratch_base = _scratch_base_dir()

    try:
        os.makedirs(scratch_base, exist_ok=True)
    except OSError:
        return default

    try:
        usage = shutil.disk_usage(scratch_base)
    except OSError:
        return default
    if usage.free < _MIN_SCRATCH_FREE_BYTES:
        return default

    if _same_volume(scratch_base, output_dir):
        return default

    scratch_speed = measure_write_speed(scratch_base)
    if not scratch_speed:
        return default

    output_speed = measure_write_speed(output_dir)
    if not output_speed:
        # 산출물 폴더 속도를 못 재면 비교 기준이 없다 — 애매하니 분리하지 않는다
        return default

    if scratch_speed < output_speed * _SEPARATION_SPEED_MARGIN:
        return default

    return temp_dir_for(output_path, base_dir=scratch_base)
