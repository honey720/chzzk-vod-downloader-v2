"""세그먼트용 moov(core/media/moov_builder.py)로 만든 mp4를 실물 ffmpeg로 푼다 (#190).

세그먼트를 옮기지 않고 파일에 놓은 뒤 mdat 하나로 덮고 moov를 붙인다. 그 파일을 푼 결과를 원본
세그먼트를 이어 그대로 푼 결과와 비교한다.

입력은 320x240 · 30fps · 1초 조각의 HLS fMP4다. 키프레임 간격이 2초라 조각 둘 중 하나에는 키프레임이
없다. 조각을 1 · 2 · 3개씩 한 세그먼트로 묶고 사이에 emsg를 넣어 실제 다시보기의 구조로 만든다.
"""

import struct
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path

import pytest

from core.media.fmp4 import parse_init_segment, read_sample_runs
from core.media.moov_builder import PlacedSegment, build_moov
from core.utils.ffmpeg import run_ffmpeg
from tests.support.mp4_builder import box, full_box
from tests.support.placed_vod import boxes

FPS = 30
RATE = {1: 15_360, 2: 48_000}  # 트랙 번호 → timescale. 영상 1 · 오디오 2
MS = Fraction(1, 1000)  # 초

Rows = dict[str, list[tuple[Fraction, str]]]  # 스트림("0" 영상 · "1" 오디오)마다 (PTS 초, 해시)


def _ffmpeg(*args: str) -> str:
    done = run_ffmpeg(["-v", "error", "-y", *args], timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _encode(folder: Path, seconds: int, *video: str) -> tuple[bytes, list[bytes]]:
    """(초기화 세그먼트, 1초 조각들)."""
    folder.mkdir()
    _ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=s=320x240:r={FPS}:d={seconds}",
        "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={seconds}",
        "-c:v", "libx264", "-preset", "ultrafast", *video, "-g", str(2 * FPS), "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", "-f", "hls", "-hls_time", "1",
        "-hls_flags", "split_by_time", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
        "-hls_segment_options", f"video_track_timescale={RATE[1]}",
        "-hls_fmp4_init_filename", "init.mp4",
        "-hls_segment_filename", (folder / "%03d.m4s").as_posix(), (folder / "list.m3u8").as_posix(),
    )  # fmt: skip
    pieces = [path.read_bytes() for path in sorted(folder.glob("*.m4s"))]
    assert len(pieces) >= seconds
    return (folder / "init.mp4").read_bytes(), pieces


def _grouped(pieces: list[bytes]) -> list[bytes]:
    """조각을 1 · 2 · 3개씩 묶고 조각마다 뒤에 emsg를 놓는다."""
    emsg = full_box(b"emsg", b'{"serverTime":1}')
    segments, count = [], 1
    while pieces:
        segments.append(b"".join(piece + emsg for piece in pieces[:count]))
        pieces, count = pieces[count:], count % 3 + 1
    return segments


def _shifted(segment: bytes, seconds: Fraction) -> bytes:
    """세그먼트의 시작 시각을 민다."""
    out = bytearray(segment)
    for kind, body, end in boxes(segment, 0, len(segment)):
        for name, traf, stop in boxes(segment, body, end) if kind == b"moof" else ():
            if name != b"traf":
                continue
            at = {leaf: start for leaf, start, _ in boxes(segment, traf, stop)}
            track = struct.unpack_from(">I", segment, at[b"tfhd"] + 4)[0]
            layout = ">Q" if segment[at[b"tfdt"]] else ">I"
            now = struct.unpack_from(layout, segment, at[b"tfdt"] + 4)[0]
            struct.pack_into(layout, out, at[b"tfdt"] + 4, now + round(seconds * RATE[track]))
    return bytes(out)


def _write_mp4(path: Path, inits: Sequence[bytes], parts: Sequence[tuple[int, bytes]]) -> None:
    """세그먼트를 그대로 놓고 mdat 하나로 덮은 뒤 moov를 붙인다."""
    ftyp = box(b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2avc1mp41")
    parsed = [parse_init_segment(init) for init in inits]
    placed, at = [], len(ftyp) + 16
    for number, data in parts:
        runs = read_sample_runs(lambda a, n, data=data: data[a : a + n], parsed[number])
        placed.append(PlacedSegment(number, at, runs))
        at += len(data)
    body = b"".join(data for _, data in parts)
    mdat = struct.pack(">I4sQ", 1, b"mdat", 16 + len(body))
    path.write_bytes(ftyp + mdat + body + build_moov(inits, placed))


def _rows(path: Path, *args: str) -> Rows:
    """ffmpeg가 낸 프레임(또는 패킷)의 시각과 해시."""
    text = _ffmpeg("-copyts", "-i", str(path), "-map", "0:v", "-map", "0:a", *args,
                   "-fps_mode", "passthrough", "-enc_time_base", "-1", "-f", "framemd5", "-")  # fmt: skip
    base, rows = {}, {"0": [], "1": []}
    for line in text.splitlines():
        if line.startswith("#tb"):
            stream, value = line.removeprefix("#tb ").split(":")
            base[stream] = Fraction(value.strip())
        elif not line.startswith("#"):
            cells = [cell.strip() for cell in line.split(",")]
            rows[cells[0]].append((int(cells[2]) * base[cells[0]], cells[5]))
    assert rows["0"]
    assert rows["1"]
    return rows


def _source(path: Path, init: bytes, segments: Sequence[bytes]) -> Path:
    path.write_bytes(init + b"".join(segments))
    return path


def _assert_same(found: Rows, wanted: Rows) -> None:
    """프레임 · 소리의 해시가 같고, 첫 프레임부터 센 시각의 차이가 1ms 이하인지 단언한다."""
    starts = [min(rows[0][0] for rows in side.values()) for side in (found, wanted)]
    for stream in wanted:
        assert [value for _, value in found[stream]] == [value for _, value in wanted[stream]]
        for (now, _), (then, _) in zip(found[stream], wanted[stream], strict=True):
            assert abs((now - starts[0]) - (then - starts[1])) <= MS


@pytest.mark.parametrize("b_frames", [0, 2])
def test_result_decodes_like_the_segments(tmp_path: Path, b_frames: int) -> None:
    """만든 mp4를 푼 프레임 · 소리와 시각이 원본 세그먼트를 그대로 푼 것과 같아야 한다.

    6초 · B프레임 0 또는 2 -> 영상 180프레임
    """
    init, pieces = _encode(tmp_path / "hls", 6, "-bf", str(b_frames))
    segments = [_shifted(data, Fraction(3)) for data in _grouped(pieces)]
    made = tmp_path / "made.mp4"
    _write_mp4(made, [init], [(0, data) for data in segments])
    wanted = _rows(_source(tmp_path / "source.mp4", init, segments))
    assert len(wanted["0"]) == 6 * FPS
    _assert_same(_rows(made), wanted)


def test_config_change_decodes_like_each_side(tmp_path: Path) -> None:
    """끊긴 자리에서 코덱 설정이 바뀌면 앞뒤를 따로 푼 프레임과 같고, 빈 시간이 남아야 한다.

    앞 2초 CABAC, 뒤 2초 CAVLC(PPS가 다름), 사이 77ms 빔
    -> 영상은 푼 프레임이, 오디오는 패킷이 앞뒤를 이은 것과 같다
    """
    first, early = _encode(tmp_path / "first", 2, "-bf", "0", "-x264-params", "cabac=1")
    second, late = _encode(tmp_path / "second", 2, "-bf", "0", "-x264-params", "cabac=0")
    assert first[first.index(b"avcC") :][:64] != second[second.index(b"avcC") :][:64]
    gap = 77 * MS
    early, late = _grouped(early), [_shifted(data, 2 + gap) for data in _grouped(late)]
    made = tmp_path / "made.mp4"
    _write_mp4(made, [first, second], [(0, d) for d in early] + [(1, d) for d in late])

    sides = [_source(tmp_path / "a.mp4", first, early), _source(tmp_path / "b.mp4", second, late)]
    frames = [_rows(side)["0"] for side in sides]
    found = _rows(made)["0"]
    assert [value for _, value in found] == [value for side in frames for _, value in side]
    jump = found[2 * FPS][0] - found[2 * FPS - 1][0]
    assert abs(jump - (Fraction(1, FPS) + gap)) <= MS
    sound = [value for side in sides for _, value in _rows(side, "-c", "copy")["1"]]
    assert [value for _, value in _rows(made, "-c", "copy")["1"]] == sound
