"""파일명 템플릿 풀기 · 정제 · 길이 · 쓸 수 있는지 (core/utils/paths.py, #648).

기대값은 문자열로 적는다. 길이를 재는 테스트의 폴더는 임시 폴더를 기준으로 한 상대 경로 「out」(구분자까지
4글자)이라 전체 경로 길이가 머신마다 달라지지 않는다.
"""

import hashlib
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from core.utils.paths import (
    NameFields,
    build_output_path,
    build_section_output_paths,
    name_template_problem,
    output_name,
    release_output_paths,
    split_name_template,
)

FOLDER = "out"
MAX_PATH_UNITS = 240  # 산출물 전체 경로 상한(UTF-16 단위) — SPEC §9.1
MAX_NAME_BYTES = 240  # 파일명 상한(UTF-8 바이트) — SPEC §9.1
FIELDS = NameFields(
    live_date="2026-11-30",
    added_date="2026-12-01",
    video_id="1234567",
    channel="채널",
)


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


def _name(title: str, template: str, fields: NameFields = FIELDS, tag: str = "") -> str:
    """그 템플릿으로 받는 전체 다운로드의 파일 이름(1080p)."""
    return os.path.basename(build_output_path(FOLDER, title, 1080, tag, template, fields))


def _digest(text: str) -> str:
    """절단 표식의 해시 6자리 — UTF-8 SHA-1의 앞."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _assert_within_limits(name: str) -> None:
    """파일 이름이 두 상한 안인지 단언한다."""
    assert _units(os.path.join(FOLDER, name)) <= MAX_PATH_UNITS
    assert len(name.encode("utf-8")) <= MAX_NAME_BYTES


# ================================================================ 토큰


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{title}", "제목.mp4"),
        ("{resolution}", "1080p(원본).mp4"),
        ("{live_date}", "2026-11-30.mp4"),
        ("{added_date}", "2026-12-01.mp4"),
        ("{video_id}", "1234567.mp4"),
        ("{channel}", "채널.mp4"),
        ("[{live_date}] {channel} - {title}", "[2026-11-30] 채널 - 제목.mp4"),
        ("{title}_{title}", "제목_제목.mp4"),
        ("녹화", "녹화.mp4"),
    ],
)
def test_each_token_becomes_its_value(template: str, expected: str) -> None:
    """토큰이 있으면 그 값으로 바뀌고 나머지 글자는 그대로여야 한다.

    제목 "제목" · 1080p(원본) · FIELDS, 템플릿 아홉 -> 위 표
    """
    assert _name("제목", template, tag="(원본)") == expected


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{channel} {title}", "제목.mp4"),
        ("{title} {video_id}", "제목.mp4"),
        ("{title} {channel} {resolution}", "제목  1080p.mp4"),
        ("{title}[{live_date}]", "제목[].mp4"),
    ],
)
def test_empty_token_leaves_the_inner_spaces(template: str, expected: str) -> None:
    """값이 빈 토큰이면 안쪽 공백은 남고 이름 양끝 공백만 지워져야 한다.

    NameFields() 기본값(모두 빈 글) -> 위 표
    """
    assert _name("제목", template, NameFields()) == expected


@pytest.mark.parametrize("template", ["", "   ", "{channel}", " {video_id} {live_date} "])
def test_empty_result_becomes_video(template: str) -> None:
    """푼 이름이 비면 video여야 한다.

    빈 템플릿 · 공백 · 빈 토큰만 -> "video.mp4"
    """
    assert _name("제목", template, NameFields()) == "video.mp4"


def test_empty_title_becomes_video_in_its_place() -> None:
    """제목이 비면 {title} 자리에 video가 들어가야 한다.

    제목 "?" · "{channel} {title}" -> "채널 video.mp4"
    """
    assert _name("?", "{channel} {title}") == "채널 video.mp4"


def test_token_values_are_sanitized() -> None:
    """토큰 값에 쓸 수 없는 글자가 있으면 지워져야 한다.

    채널 ' a/b:c\\n ' · 제목 "x?y" -> "abc xy.mp4"
    """
    fields = NameFields(channel=" a/b:c\n ")
    assert _name("x?y", "{channel} {title}", fields) == "abc xy.mp4"


def test_token_text_inside_a_value_is_not_expanded() -> None:
    """값 안의 토큰 글자는 풀리지 않아야 한다.

    채널 "{title}" · 제목 "{resolution}" -> "{title} {resolution}.mp4"
    """
    fields = NameFields(channel="{title}")
    assert _name("{resolution}", "{channel} {title}", fields) == "{title} {resolution}.mp4"


def test_forbidden_characters_in_the_template_are_dropped() -> None:
    """검사를 거치지 않은 템플릿이면 쓸 수 없는 글자를 지우고 모르는 토큰은 글자로 두어야 한다.

    "../{title}:{foo/bar}" -> "..제목{foobar}.mp4", 폴더 out 바로 아래
    """
    path = build_output_path(FOLDER, "제목", 1080, "", "../{title}:{foo/bar}", FIELDS)
    assert os.path.split(path) == (FOLDER, "..제목{foobar}.mp4")


@pytest.mark.parametrize(
    ("title", "template", "expected"),
    [
        ("CON", "{title}", "_CON.mp4"),
        ("N", "CO{title}", "_CON.mp4"),
        ("제목", "NUL {title}", "_NUL 제목.mp4"),
        ("제목", "AUX", "_AUX.mp4"),
        ("CONS", "{title}", "CONS.mp4"),
    ],
)
def test_reserved_device_names_get_a_prefix(title: str, template: str, expected: str) -> None:
    """푼 이름이 Windows 예약어로 시작하면 앞에 _가 붙어야 한다.

    위 표
    """
    assert _name(title, template) == expected


def test_default_arguments_keep_the_old_name() -> None:
    """템플릿을 넘기지 않으면 「제목 해상도」 이름이어야 한다.

    build_output_path(폴더, "제목", 1080, "(원본)") -> "제목 1080p(원본).mp4"
    """
    path = build_output_path(FOLDER, "제목", 1080, "(원본)")
    assert path == os.path.join(FOLDER, "제목 1080p(원본).mp4")


def test_section_number_follows_the_whole_name(reserved: list[str]) -> None:
    """구간 이름은 템플릿을 푼 이름 끝에 _N이 붙어야 한다.

    "{resolution} {title} " · 구간 2 -> "1080p 제목_1.mp4" · "1080p 제목_2.mp4"
    """
    reserved += build_section_output_paths(FOLDER, "제목", 1080, 2, "{resolution} {title} ", FIELDS)
    assert [os.path.basename(p) for p in reserved] == ["1080p 제목_1.mp4", "1080p 제목_2.mp4"]


def test_taken_name_gets_a_counter(tmp_path: Path) -> None:
    """{title}이 없는 템플릿의 이름이 이미 있으면 (1)이 붙어야 한다.

    out/채널.mp4 있음 · "{channel}" -> "채널 (1).mp4"
    """
    (tmp_path / FOLDER).mkdir()
    (tmp_path / FOLDER / "채널.mp4").touch()
    assert _name("제목", "{channel}") == "채널 (1).mp4"


def test_output_name_has_no_extension_or_counter(tmp_path: Path) -> None:
    """output_name은 같은 규칙의 이름에서 확장자 · 중복 표시를 뺀 것이어야 한다.

    out/채널 제목.mp4 있음 · "{channel} {title}" -> "채널 제목"
    """
    (tmp_path / FOLDER).mkdir()
    (tmp_path / FOLDER / "채널 제목.mp4").touch()
    assert output_name("제목", 1080, "", "{channel} {title}", FIELDS) == "채널 제목"


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{title} {resolution}", ("", " 1080p")),
        (" [{channel}] {title} - {title}", ("[채널] ", " - ", "")),
        ("{channel}", ("채널",)),
    ],
)
def test_split_gives_the_text_around_the_title(template: str, expected: tuple[str, ...]) -> None:
    """split_name_template은 {title} 앞뒤 글을 차례로 내야 한다.

    {title} 하나 · 둘 · 없음 -> 글 둘 · 셋 · 하나
    """
    assert split_name_template(template, 1080, "", FIELDS) == expected


# ================================================================ 길이


def test_only_the_title_is_cut_when_the_path_is_too_long() -> None:
    """경로가 상한을 넘으면 제목만 잘리고 제목의 해시가 붙어야 한다.

    제목 "a" × 300 · "{channel} {title} {video_id}" -> "채널 a… ~해시 1234567.mp4", 경로 240 UTF-16 단위
    """
    title = "a" * 300
    name = _name(title, "{channel} {title} {video_id}")
    ending = f" ~{_digest(title)} 1234567.mp4"
    assert name.startswith("채널 a") and name.endswith(ending)
    assert _units(os.path.join(FOLDER, name)) == MAX_PATH_UNITS
    assert set(name[len("채널 ") : -len(ending)]) == {"a"}


def test_only_the_title_is_cut_when_the_bytes_are_too_many() -> None:
    """파일명 바이트가 상한을 넘으면 제목만 글자 경계에서 잘려야 한다.

    제목 "가" × 100(300바이트) · "{title} {channel}" -> "가… ~해시 채널.mp4", 240바이트 이하
    """
    title = "가" * 100
    name = _name(title, "{title} {channel}")
    ending = f" ~{_digest(title)} 채널.mp4"
    assert name.endswith(ending)
    _assert_within_limits(name)
    assert set(name[: -len(ending)]) == {"가"}
    # 한 글자(3바이트) 더 남길 자리는 없다
    assert len(name.encode("utf-8")) + 3 > MAX_NAME_BYTES


@pytest.mark.parametrize(
    ("title", "room"),
    [
        ("a" * 300, 1),
        ("가" * 100, 5),
    ],  # 둘로 나눈 나머지 · 자리마다 한 글자(3바이트)에 못 미치는 몫
    ids=["units", "bytes"],
)
def test_every_title_is_cut_the_same_and_fills_the_limit(title: str, room: int) -> None:
    """{title}이 둘이면 두 자리가 같은 글로 잘리고 상한을 다 써야 한다.

    "a" × 300(경로 글자) · "가" × 100(바이트), "{title}-{title}" -> 앞 = 뒤, 해시 표식 둘, 상한까지 남은 자리 ≤ room
    """
    name = _name(title, "{title}-{title}")
    first, second = name.removesuffix(".mp4").split("-")
    assert first == second and first.endswith(f" ~{_digest(title)}")
    _assert_within_limits(name)
    left_units = MAX_PATH_UNITS - _units(os.path.join(FOLDER, name))
    left_bytes = MAX_NAME_BYTES - len(name.encode("utf-8"))
    assert min(left_units, left_bytes) <= room


@pytest.mark.parametrize(
    "template", ["{channel}", "{title} {channel}", "{channel} {title}", "{channel}{title}{channel}"]
)
def test_whole_name_is_cut_when_cutting_the_title_is_not_enough(template: str) -> None:
    """제목을 다 잘라도 넘거나 제목이 없으면 이름 전체의 앞이 남고 이름의 해시가 붙어야 한다.

    채널 "나" × 100 · 제목 "제목" -> 이름 앞부분 + " ~해시.mp4", 상한 안
    """
    channel = "나" * 100
    fields = NameFields(channel=channel)
    full = template.replace("{channel}", channel).replace("{title}", "제목")
    name = _name("제목", template, fields)
    ending = f" ~{_digest(full)}.mp4"
    assert name.endswith(ending)
    assert full.startswith(name[: -len(ending)]) and len(name) > len(ending)
    _assert_within_limits(name)


def test_cut_whole_names_of_different_videos_differ() -> None:
    """앞부분이 같은 긴 이름 둘이면 잘린 뒤에도 달라야 한다.

    채널 "나" × 100, 영상 1 · 2, "{channel} {video_id}" -> 서로 다른 이름
    """
    names = {
        _name("제목", "{channel} {video_id}", NameFields(channel="나" * 100, video_id=number))
        for number in ("1", "2")
    }
    assert len(names) == 2


def test_cut_section_names_keep_their_numbers(reserved: list[str]) -> None:
    """이름 전체를 자른 구간 이름도 _N으로 끝나고 상한 안이어야 한다.

    채널 "나" × 100 · "{channel}" · 구간 2 -> "…_1.mp4" · "…_2.mp4"
    """
    reserved += build_section_output_paths(
        FOLDER, "제목", 1080, 2, "{channel}", NameFields(channel="나" * 100)
    )
    names = [os.path.basename(p) for p in reserved]
    assert [name[-6:] for name in names] == ["_1.mp4", "_2.mp4"]
    for name in names:
        _assert_within_limits(name)


# ================================================================ 쓸 수 있는지


@pytest.mark.parametrize(
    "template",
    [
        "{title} {resolution}",
        "{title}{resolution}{live_date}{added_date}{video_id}{channel}",
        "",
        "녹화",
        "{title",
        "title}",
        "{{title}}",
        "a" * 100,
    ],
)
def test_usable_templates_have_no_problem(template: str) -> None:
    """아는 토큰과 쓸 수 있는 글자만 있고 100글자 이하면 까닭이 없어야 한다.

    위 목록 -> None
    """
    assert name_template_problem(template) is None


@pytest.mark.parametrize("character", list('\\/:*?"<>|') + ["\x00", "\t", "\n", "\x1f"])
def test_forbidden_character_is_a_problem(character: str) -> None:
    """토큰 밖에 쓸 수 없는 글자 · 제어 문자가 있으면 그 글자가 까닭이어야 한다.

    "{title}" + 글자 -> ("characters", 글자)
    """
    assert name_template_problem("{title}" + character) == ("characters", character)


@pytest.mark.parametrize(
    "token",
    [
        "{foo}",
        "{}",
        "{Title}",
        "{ title }",
        "{title:>3}",
        "{a/b}",
        "{upload_date}",
        "{download_date}",
    ],
)
def test_unknown_token_is_a_problem(token: str) -> None:
    """모르는 {이름}이 있으면 그 글이 까닭이어야 한다.

    "{title} " + 토큰 -> ("token", 토큰)
    """
    assert name_template_problem("{title} " + token) == ("token", token)


def test_template_over_the_limit_is_a_problem() -> None:
    """100글자를 넘으면 길이가 까닭이어야 한다.

    "a" × 101 -> ("length", "")
    """
    assert name_template_problem("a" * 101) == ("length", "")
