"""전체 받기의 두 방식이 만든 mp4를 실물 ffmpeg로 비교한다 (#190).

같은 세그먼트를 파일 하나에 받아 완성한 산출물과, 세그먼트마다 받아 ffmpeg로 옮겨 담은 산출물의
패킷 · 푼 프레임 · 소리를 비교한다. 세그먼트는 실제 다시보기의 구조로 만든다(test_moov_playback).
"""

from fractions import Fraction
from pathlib import Path

import pytest

from tests.core.sources.test_single_file_downloader import (
    Request,
    Response,
    Run,
    playlist_of,
    quick_retries,
)
from tests.ffmpeg.media.test_moov_playback import (
    _assert_same,
    _encode,
    _grouped,
    _rows,
    _shifted,
)
from tests.support.placed_vod import Vod

SECONDS = 6


@pytest.fixture(scope="module")
def vod(tmp_path_factory: pytest.TempPathFactory) -> Vod:
    """6초 · B프레임 2 · 3초에서 시작하는 다시보기."""
    init, pieces = _encode(tmp_path_factory.mktemp("made") / "hls", SECONDS, "-bf", "2")
    made = Vod(inits=[init])
    made.segments = [(0, _shifted(data, Fraction(3))) for data in _grouped(pieces)]
    return made


def _received(folder: Path, monkeypatch, vod: Vod, reply, *, old: bool = False) -> Run:
    """받아서 완성한 실행. old면 끊긴 자리 표시로 세그먼트마다 받는 방식을 고른다."""
    folder.mkdir()
    before = {0: "#EXT-X-DISCONTINUITY"} if old else None
    playlist = playlist_of(len(vod.segments), before=before)
    run = Run(folder, monkeypatch, reply, vod=vod, playlist=playlist).run()
    assert run.failures == []
    assert run.left() == ["out.mp4"]
    assert run.logger.way[0].startswith(f"Single file: {'not used' if old else 'used'}")
    return run


def _assert_equal_outputs(new: Run, old: Run) -> None:
    for args in (("-c", "copy"), ()):  # 패킷, 푼 프레임 · 소리
        _assert_same(_rows(new.output, *args), _rows(old.output, *args))


def _plain(request: Request) -> Response:
    return Response(request.body, chunk=8192)


def _longer(request: Request) -> Response:
    """1번이 처음에는 앞부분만 온다 — 다시 받으면 정한 자리보다 길다."""
    cut = request.index == 1 and request.attempt == 1
    return Response(request.body[:1000] if cut else request.body, chunk=8192)


def test_renamed_file_matches_the_remuxed_one(tmp_path: Path, monkeypatch, vod: Vod) -> None:
    """파일 하나에 받아 완성한 mp4는 옮겨 담은 mp4와 패킷 · 프레임 · 소리 · 시각이 같아야 한다."""
    new = _received(tmp_path / "new", monkeypatch, vod, _plain)
    old = _received(tmp_path / "old", monkeypatch, vod, _plain, old=True)

    assert len(new.logger.way) == 1
    _assert_equal_outputs(new, old)


def test_remuxed_slots_match_the_remuxed_files(tmp_path: Path, monkeypatch, vod: Vod) -> None:
    """자리보다 긴 세그먼트가 있어 받은 파일에서 옮겨 담아도 패킷 · 프레임 · 시각이 같아야 한다."""
    quick_retries(monkeypatch)
    new = _received(tmp_path / "new", monkeypatch, vod, _longer)
    old = _received(tmp_path / "old", monkeypatch, vod, _plain, old=True)

    assert len(new.logger.way) == 2
    _assert_equal_outputs(new, old)
