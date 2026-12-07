"""파일명 바이트 동일 계약 테스트 — 지금 산출물 이름을 표로 박는다 (#647).

``build_output_path`` · ``build_section_output_paths``가 내는 이름을 UTF-8 바이트로 비교한다.
기대값은 문자열로 적는다. 제품 함수 · 제품 상수를 읽지 않고, 해시 6자리는 정제한 제목의 SHA-1을
외부 도구로 구한 값이다.

길이 행의 폴더는 임시 폴더를 기준으로 한 상대 경로다. 전체 경로 길이가 머신마다 달라지지 않는다.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from core.utils.paths import (
    build_output_path,
    build_section_output_paths,
    release_output_paths,
)

FOLDER = "out"  # 3글자 — 경로에서 구분자까지 4글자를 쓴다
EMOJI = "\U0001f600"  # UTF-16 2단위 · UTF-8 4바이트
NFD_GA = "가"  # 자모로 풀린 "가" — UTF-8 6바이트


@pytest.fixture(autouse=True)
def _relative_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """상대 경로 폴더가 임시 폴더 아래를 가리키게 한다."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def reserved() -> Iterator[list[str]]:
    """테스트가 예약한 구간 경로를 끝나면 푼다."""
    paths: list[str] = []
    yield paths
    release_output_paths(paths)


def _assert_same_bytes(path: str, folder: str, name: str) -> None:
    """path가 folder 바로 아래의 name과 바이트 단위로 같은지 단언한다."""
    assert path.encode("utf-8") == f"{folder}{os.sep}{name}".encode("utf-8")


# (제목, 해상도, 태그, 파일명)
WHOLE_NAMES = {
    # 보통 제목 — VOD · 클립이 같은 함수를 쓴다
    "plain": ("즐거운 방송", 1080, "", "즐거운 방송 1080p.mp4"),
    "ascii": ("Clip title", 720, "", "Clip title 720p.mp4"),
    "144p": ("방송", 144, "", "방송 144p.mp4"),
    "360p": ("방송", 360, "", "방송 360p.mp4"),
    "480p": ("방송", 480, "", "방송 480p.mp4"),
    "1440p": ("방송", 1440, "", "방송 1440p.mp4"),
    "2160p": ("방송", 2160, "", "방송 2160p.mp4"),
    # 해상도 태그
    "tag": ("방송", 1080, "(원본)", "방송 1080p(원본).mp4"),
    "tag_forbidden": ("방송", 1080, "(a/b:c)", "방송 1080p(abc).mp4"),
    "tag_outer_space": ("방송", 1080, " (원본) ", "방송 1080p(원본).mp4"),
    # 빈 제목
    "empty": ("", 1080, "", "video 1080p.mp4"),
    "spaces_only": ("   ", 1080, "", "video 1080p.mp4"),
    "forbidden_only": ('\\/:*?"<>|', 1080, "", "video 1080p.mp4"),
    "control_only": ("\x00\t\n\x1f", 1080, "", "video 1080p.mp4"),
    "empty_tag": ("", 1080, "(원본)", "video 1080p(원본).mp4"),
    # 금지 문자 · 제어 문자 · 공백
    "forbidden": ('a\\b/c:d*e?f"g<h>i|j', 1080, "", "abcdefghij 1080p.mp4"),
    "control": ("a\x00b\x01c\td\ne\rf\x1fg", 1080, "", "abcdefg 1080p.mp4"),
    "del_kept": ("a\x7fb", 1080, "", "a\x7fb 1080p.mp4"),
    "fullwidth_kept": ("공지：뭐？", 1080, "", "공지：뭐？ 1080p.mp4"),
    "outer_space": ("  제목  ", 1080, "", "제목 1080p.mp4"),
    "outer_space_after_forbidden": ("? 제목 ?", 1080, "", "제목 1080p.mp4"),
    "outer_unicode_space": ("　제목 ", 1080, "", "제목 1080p.mp4"),
    "inner_spaces_kept": ("a  b   c", 1080, "", "a  b   c 1080p.mp4"),
    "gap_left_by_forbidden": ("a : b", 1080, "", "a  b 1080p.mp4"),
    "zero_width_kept": ("a​b", 1080, "", "a​b 1080p.mp4"),
    # 점 · 템플릿 글자처럼 보이는 제목
    "dots_end": ("방송합니다...", 1080, "", "방송합니다... 1080p.mp4"),
    "dots_only": ("...", 1080, "", "... 1080p.mp4"),
    "dot_inside": ("v1.2.mp4", 1080, "", "v1.2.mp4 1080p.mp4"),
    "braces": ("{title} {resolution}", 1080, "", "{title} {resolution} 1080p.mp4"),
    "braces_unbalanced": ("{0} }{ {{x}}", 1080, "", "{0} }{ {{x}} 1080p.mp4"),
    "percent_dollar": ("100% %s $title", 1080, "", "100% %s $title 1080p.mp4"),
    "backslash_group": ("\\1 \\g<0>", 1080, "", "1 g0 1080p.mp4"),
    "underscore_number": ("방송_1", 1080, "", "방송_1 1080p.mp4"),
    "looks_like_copy": ("방송 (1)", 1080, "", "방송 (1) 1080p.mp4"),
    # 유니코드
    "emoji": (f"생일{EMOJI}방송", 1080, "", f"생일{EMOJI}방송 1080p.mp4"),
    "nfc": ("가", 1080, "", "가 1080p.mp4"),
    "nfd": (NFD_GA, 1080, "", f"{NFD_GA} 1080p.mp4"),
    # Windows 예약어
    "con": ("CON", 1080, "", "_CON 1080p.mp4"),
    "prn_lower": ("prn", 1080, "", "_prn 1080p.mp4"),
    "aux_mixed": ("Aux", 1080, "", "_Aux 1080p.mp4"),
    "nul_dot": ("NUL.", 1080, "", "_NUL. 1080p.mp4"),
    "com1_words": ("COM1 리뷰", 1080, "", "_COM1 리뷰 1080p.mp4"),
    "lpt9": ("lpt9", 1080, "", "_lpt9 1080p.mp4"),
    "con_after_forbidden": ("C:O?N", 1080, "", "_CON 1080p.mp4"),
    "con_prefix_only": ("CONCERT", 1080, "", "CONCERT 1080p.mp4"),
    "com10": ("COM10", 1080, "", "COM10 1080p.mp4"),
    "com0": ("COM0", 1080, "", "COM0 1080p.mp4"),
    "con_inside": ("the CON", 1080, "", "the CON 1080p.mp4"),
    # 전체 경로 240 UTF-16 단위: 폴더 4 + 제목 + " 1080p.mp4" 10
    "units_at_limit": ("a" * 226, 1080, "", "a" * 226 + " 1080p.mp4"),
    "units_over": ("a" * 227, 1080, "", "a" * 218 + " ~fd4b65 1080p.mp4"),
    "cut_drops_trailing_space": (
        "a" * 217 + " " + "b" * 100,
        1080,
        "",
        "a" * 217 + " ~6396ec 1080p.mp4",
    ),
    # 파일명 240바이트: 제목 + " 1080p.mp4" 10
    "bytes_at_limit": ("가" * 76 + "aa", 1080, "", "가" * 76 + "aa 1080p.mp4"),
    "bytes_over": ("가" * 76 + "aaa", 1080, "", "가" * 74 + " ~4100de 1080p.mp4"),
    "long_korean": ("가" * 300, 1080, "", "가" * 74 + " ~3abc8d 1080p.mp4"),
    "long_korean_other_end": ("가" * 300 + "나", 1080, "", "가" * 74 + " ~0c9a60 1080p.mp4"),
    "long_korean_tag": ("가" * 300, 1080, "(원본)", "가" * 71 + " ~3abc8d 1080p(원본).mp4"),
    "long_emoji": (EMOJI * 100, 1080, "", EMOJI * 55 + " ~5d2335 1080p.mp4"),
    # 해시 입력은 정제한 제목이다 — 정제 전 글자는 해시를 바꾸지 않는다
    "hash_after_sanitize": (" ?" + "가" * 300 + ": ", 1080, "", "가" * 74 + " ~3abc8d 1080p.mp4"),
    # 예약어 접두사까지 붙은 제목이 해시 입력이다
    "hash_after_reserved": (
        "CON " + "a" * 300,
        1080,
        "",
        "_CON " + "a" * 213 + " ~6bb40d 1080p.mp4",
    ),
    # 해시 입력에 해상도는 들지 않는다 — " 720p.mp4"는 9바이트라 "가"가 74개까지 든다
    "hash_without_resolution": ("가" * 300, 720, "", "가" * 74 + " ~3abc8d 720p.mp4"),
}


@pytest.mark.parametrize(
    ("title", "resolution", "tag", "name"), WHOLE_NAMES.values(), ids=WHOLE_NAMES.keys()
)
def test_whole_name_is_byte_identical(title: str, resolution: int, tag: str, name: str) -> None:
    """build_output_path가 표의 제목 · 해상도 · 태그를 받으면 표의 이름과 바이트가 같아야 한다."""
    _assert_same_bytes(build_output_path(FOLDER, title, resolution, tag), FOLDER, name)


# (폴더, 제목, 파일명) — 해상도 1080
DEEP_NAMES = {
    # 폴더 200 + 구분자 1 + 이름 10 → 제목에 29단위가 남는다
    "fits": ("d" * 200, "a" + EMOJI * 14, "a" + EMOJI * 14 + " 1080p.mp4"),
    # 제목 50단위 · 26글자: 글자로 세면 들고 UTF-16 단위로 세면 21 넘는다
    "utf16_units": ("d" * 200, "aa" + EMOJI * 24, "aa" + EMOJI * 9 + " ~a3c957 1080p.mp4"),
    # 1단위만 남아 이모지가 들지 않으면 표식의 앞 공백도 뺀다
    "marker_only": ("d" * 220, EMOJI * 5, "~8bd01f 1080p.mp4"),
    # 남는 단위가 없으면 한 글자를 남긴다
    "one_character": ("d" * 240, "방송 제목", "방 ~cca33d 1080p.mp4"),
    # 상한은 하위 폴더 구분자까지 센 전체 경로에 걸린다
    "nested": (
        os.path.join("d" * 99, "e" * 100),
        "aa" + EMOJI * 24,
        "aa" + EMOJI * 9 + " ~a3c957 1080p.mp4",
    ),
}


@pytest.mark.parametrize(("folder", "title", "name"), DEEP_NAMES.values(), ids=DEEP_NAMES.keys())
def test_deep_folder_name_is_byte_identical(folder: str, title: str, name: str) -> None:
    """build_output_path가 깊은 폴더를 받으면 표의 줄인 이름과 바이트가 같아야 한다."""
    _assert_same_bytes(build_output_path(folder, title, 1080), folder, name)


# (폴더, 제목, 해상도, 구간 수만큼의 파일명)
SECTION_NAMES = {
    "one": (FOLDER, "방송", 1080, ["방송 1080p_1.mp4"]),
    "two": (FOLDER, "방송", 720, ["방송 720p_1.mp4", "방송 720p_2.mp4"]),
    "three": (
        FOLDER,
        "방송",
        1080,
        ["방송 1080p_1.mp4", "방송 1080p_2.mp4", "방송 1080p_3.mp4"],
    ),
    "ten": (FOLDER, "방송", 1080, [f"방송 1080p_{n}.mp4" for n in range(1, 11)]),
    "empty": (FOLDER, "", 1080, ["video 1080p_1.mp4"]),
    "forbidden": (FOLDER, ' a:b? "c" ', 1080, ["ab c 1080p_1.mp4"]),
    "reserved": (FOLDER, "con", 1080, ["_con 1080p_1.mp4"]),
    "braces": (FOLDER, "{title}", 1080, ["{title} 1080p_1.mp4"]),
    "emoji": (FOLDER, EMOJI, 1080, [f"{EMOJI} 1080p_1.mp4"]),
    # " 1080p_1.mp4"는 12바이트
    "units_at_limit": (FOLDER, "a" * 224, 1080, ["a" * 224 + " 1080p_1.mp4"]),
    "long_korean": (
        FOLDER,
        "가" * 300,
        1080,
        [
            "가" * 73 + " ~3abc8d 1080p_1.mp4",
            "가" * 73 + " ~3abc8d 1080p_2.mp4",
            "가" * 73 + " ~3abc8d 1080p_3.mp4",
        ],
    ),
    # 폴더 201 + 이름 12 → 제목에 표식 8을 빼고 19단위가 남는다
    "deep": ("d" * 200, "aa" + EMOJI * 24, 1080, ["aa" + EMOJI * 8 + " ~a3c957 1080p_1.mp4"]),
}


@pytest.mark.parametrize(
    ("folder", "title", "resolution", "names"), SECTION_NAMES.values(), ids=SECTION_NAMES.keys()
)
def test_section_names_are_byte_identical(
    folder: str, title: str, resolution: int, names: list[str], reserved: list[str]
) -> None:
    """build_section_output_paths가 표의 제목을 받으면 구간마다 표의 이름과 바이트가 같아야 한다."""
    paths = build_section_output_paths(folder, title, resolution, len(names))
    reserved.extend(paths)

    assert len(paths) == len(names)
    for path, name in zip(paths, names, strict=True):
        _assert_same_bytes(path, folder, name)


# ((이미 있는 파일명들), 제목, 태그, 파일명) — 해상도 1080
TAKEN_WHOLE_NAMES = {
    "first_copy": (["방송 1080p.mp4"], "방송", "", "방송 1080p (1).mp4"),
    "second_copy": (
        ["방송 1080p.mp4", "방송 1080p (1).mp4"],
        "방송",
        "",
        "방송 1080p (2).mp4",
    ),
    "gap_is_filled": (
        ["방송 1080p.mp4", "방송 1080p (2).mp4"],
        "방송",
        "",
        "방송 1080p (1).mp4",
    ),
    "tag": (["방송 1080p(원본).mp4"], "방송", "(원본)", "방송 1080p(원본) (1).mp4"),
    "other_tag_is_free": (["방송 1080p.mp4"], "방송", "(원본)", "방송 1080p(원본).mp4"),
    "dotted_title": (["v1.2 1080p.mp4"], "v1.2", "", "v1.2 1080p (1).mp4"),
    "empty_title": (["video 1080p.mp4"], "", "", "video 1080p (1).mp4"),
    "cut_title": (
        ["가" * 74 + " ~3abc8d 1080p.mp4"],
        "가" * 300,
        "",
        "가" * 74 + " ~3abc8d 1080p (1).mp4",
    ),
}


@pytest.mark.parametrize(
    ("taken", "title", "tag", "name"), TAKEN_WHOLE_NAMES.values(), ids=TAKEN_WHOLE_NAMES.keys()
)
def test_taken_whole_name_is_byte_identical(
    taken: list[str], title: str, tag: str, name: str
) -> None:
    """build_output_path가 이미 있는 이름을 만나면 표의 " (n)" 이름과 바이트가 같아야 한다."""
    _create_files(taken)

    _assert_same_bytes(build_output_path(FOLDER, title, 1080, tag), FOLDER, name)


def test_taken_section_name_is_byte_identical(reserved: list[str]) -> None:
    """구간 하나의 이름만 디스크에 있으면 그 구간에만 " (1)"이 붙어야 한다.

    "방송 1080p_2.mp4"가 있음, 구간 3개
    -> 방송 1080p_1.mp4 · 방송 1080p_2 (1).mp4 · 방송 1080p_3.mp4
    """
    _create_files(["방송 1080p_2.mp4"])

    paths = build_section_output_paths(FOLDER, "방송", 1080, 3)
    reserved.extend(paths)

    names = ["방송 1080p_1.mp4", "방송 1080p_2 (1).mp4", "방송 1080p_3.mp4"]
    for path, name in zip(paths, names, strict=True):
        _assert_same_bytes(path, FOLDER, name)


def test_reserved_section_names_are_byte_identical(reserved: list[str]) -> None:
    """다른 다운로드가 구간 이름을 예약했으면 새 배정에 " (1)" · " (2)"가 붙어야 한다.

    같은 제목 · 해상도로 구간 2개를 세 번 배정
    -> _1 · _2, _1 (1) · _2 (1), _1 (2) · _2 (2)
    """
    expected = [
        ["방송 1080p_1.mp4", "방송 1080p_2.mp4"],
        ["방송 1080p_1 (1).mp4", "방송 1080p_2 (1).mp4"],
        ["방송 1080p_1 (2).mp4", "방송 1080p_2 (2).mp4"],
    ]
    for names in expected:
        paths = build_section_output_paths(FOLDER, "방송", 1080, 2)
        reserved.extend(paths)
        for path, name in zip(paths, names, strict=True):
            _assert_same_bytes(path, FOLDER, name)


def test_section_name_with_kept_body_is_byte_identical(reserved: list[str]) -> None:
    """앞 실행이 남긴 본문 임시 파일이 있으면 그 구간에 " (1)"이 붙어야 한다.

    "CVDv2_body_방송 1080p_1.mp4"가 있음, 구간 2개
    -> 방송 1080p_1 (1).mp4 · 방송 1080p_2.mp4
    """
    _create_files(["CVDv2_body_방송 1080p_1.mp4"])

    paths = build_section_output_paths(FOLDER, "방송", 1080, 2)
    reserved.extend(paths)

    names = ["방송 1080p_1 (1).mp4", "방송 1080p_2.mp4"]
    for path, name in zip(paths, names, strict=True):
        _assert_same_bytes(path, FOLDER, name)


def _create_files(names: list[str]) -> None:
    """FOLDER 아래에 빈 파일을 만든다."""
    os.makedirs(FOLDER, exist_ok=True)
    for name in names:
        Path(FOLDER, name).write_bytes(b"")
