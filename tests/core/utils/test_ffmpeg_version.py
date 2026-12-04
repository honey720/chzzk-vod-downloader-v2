"""ffmpeg 버전 읽기(core/utils/ffmpeg.py `ffmpeg_version`)를 ffmpeg 실행 없이 잰다 (#649)."""

import subprocess

import pytest

import core.utils.ffmpeg as ffmpeg


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("ffmpeg version 7.1 Copyright (c) 2000-2024\nbuilt with gcc\n", "7.1"),
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright\n", "6.1.1-3ubuntu5"),
        ("ffmpeg version N-1-gabc+2~x Copyright\n", "N-1-gabc+2~x"),
        ("ffmpeg version /home/user/build Copyright\n", None),
        ("ffmpeg version 7.1/home Copyright\n", None),
        ("ffmpeg version C:\\build Copyright\n", None),
        ("", None),
    ],
)
def test_version_is_the_first_line_token_without_path_separators(
    monkeypatch: pytest.MonkeyPatch, output: str, expected: str | None
) -> None:
    """첫 줄의 버전 글을 돌려주고 경로 구분자가 있으면 None이어야 한다.

    `ffmpeg -version` 출력 -> 위 표
    """
    calls: list[tuple[list[str], float]] = []

    def run(args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append((args, timeout))
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(ffmpeg, "run_ffmpeg", run)
    assert ffmpeg.ffmpeg_version() == expected
    assert calls == [(["-version"], ffmpeg.VERSION_TIMEOUT)]


@pytest.mark.parametrize(
    "error", [ffmpeg.FFmpegNotFoundError("없음"), ffmpeg.FFmpegTimeoutError("늦음")]
)
def test_version_is_none_when_ffmpeg_cannot_run(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """ffmpeg를 못 찾거나 제한 시간을 넘기면 예외 없이 None이어야 한다.

    run_ffmpeg -> FFmpegNotFoundError · FFmpegTimeoutError -> None
    """

    def run(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(ffmpeg, "run_ffmpeg", run)
    assert ffmpeg.ffmpeg_version() is None
