"""번호순 자리 파일(core.engine.segment_slots)이 받기 · 다시 열기 · 완성의 계약을 지키는지 본다 (#190).

기대하는 파일의 모양은 tests/support/slot_media.py가 제품 코드 없이 만들고 읽는다.
"""

import io
import struct
import threading
from pathlib import Path

import pytest

import core.engine.segment_slots as slots
from core.engine.integrity import TruncatedSegmentError, check_fmp4_media_segment
from core.engine.segment_slots import (
    SegmentFile,
    SegmentFileError,
    SlotTooSmallError,
    moov_room,
)
from tests.support.slot_media import (
    EVENT,
    TIMES,
    box,
    erased,
    init_segment,
    moov_box,
    segment,
    top_level,
)
from tests.support.slot_process import ROOM, SEGMENTS, killed

LIMIT = 30  # 초 — 스레드가 서로를 기다리는 최대 시간


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """받는 파일의 경로."""
    return tmp_path / "video.part"


def create(path: Path, segments: int = 3, room: int = ROOM) -> SegmentFile:
    """초기화 세그먼트 하나를 담은 새 파일."""
    return SegmentFile.create(str(path), [init_segment()], segments, room)


def receive(file: SegmentFile, index: int, body: bytes | None = None) -> None:
    """세그먼트 하나를 조각으로 나눠 끝까지 받는다."""
    body = segment(index) if body is None else body
    writer = file.place(index, len(body), 0)
    assert writer is not None
    with writer:
        for at in range(0, len(body), 1_000):
            writer.write(body[at : at + 1_000])
        writer.finish()


def body_of(file: SegmentFile, index: int) -> bytes:
    """파일에 놓인 세그먼트의 본문."""
    with file.open_segment(index) as f:
        return f.read()


def whole_file(path: Path, moov: bytes, segments: int = SEGMENTS) -> bytes:
    """한 번에 끝까지 받아 완성한 파일의 바이트."""
    file = create(path, segments)
    for index in range(segments):
        receive(file, index)
    file.complete(moov)
    return path.read_bytes()


# ================================================================ 자리


def test_later_segment_waits_until_earlier_one_is_placed(path: Path) -> None:
    """앞 번호의 자리가 없으면 뒤 번호는 자리를 받지 못해야 한다.

    0번 없이 1번 place(timeout=0) -> None, 0번 place 뒤의 1번 -> 0번의 바로 뒤
    """
    file = create(path)
    assert file.place(1, len(segment(1)), 0) is None
    receive(file, 0)
    receive(file, 1)
    assert file.offset(1) > file.offset(0) + len(segment(0))


def test_segments_arriving_backwards_are_placed_in_order(path: Path) -> None:
    """뒤 번호부터 동시에 받으면 파일 안의 위치는 번호순이어야 한다.

    스레드 8개가 7번부터 0번까지 차례로 시작 -> 위치 오름차순 · 본문 8개가 원본과 같음
    """
    file = create(path, 8)
    threads = []
    for index in reversed(range(8)):

        def work(index: int = index) -> None:
            body = segment(index)
            writer = file.place(index, len(body), LIMIT)
            assert writer is not None
            with writer:
                writer.write(body)
                writer.finish()

        threads.append(threading.Thread(target=work))
        threads[-1].start()
    for thread in threads:
        thread.join(LIMIT)
    offsets = [file.offset(index) for index in range(8)]
    assert offsets == sorted(offsets)
    assert [body_of(file, index) for index in range(8)] == [erased(index) for index in range(8)]


def test_slow_disk_write_does_not_block_other_segments(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """한 세그먼트의 쓰기가 멈춰 있으면 다른 세그먼트는 그동안 끝까지 받아져야 한다.

    0번의 본문 쓰기를 멈춤 -> 1번 받기 완료, received() == {1}
    """
    file = create(path)
    first = file.place(0, len(segment(0)), 0)
    assert first is not None
    write, held, blocked = slots._write_at, threading.Event(), threading.Event()

    def slow(f: io.FileIO, at: int, data: bytes) -> None:
        if threading.current_thread().name == "slow":
            blocked.set()
            assert held.wait(LIMIT)
        write(f, at, data)

    monkeypatch.setattr(slots, "_write_at", slow)
    thread = threading.Thread(target=first.write, args=(segment(0),), name="slow")
    thread.start()
    assert blocked.wait(LIMIT)
    other = threading.Thread(target=receive, args=(file, 1), daemon=True)
    other.start()
    other.join(LIMIT)
    try:
        assert not other.is_alive()
        assert file.received() == {1}
    finally:
        held.set()
        thread.join(LIMIT)
        first.close()


def test_received_again_segment_uses_the_same_slot(path: Path) -> None:
    """쓰다 만 세그먼트를 다시 받으면 같은 위치에 놓이고 뒤 번호는 바뀌지 않아야 한다.

    1번을 100바이트만 쓰고 닫음 · 2번 받음 · 1번을 더 짧은 본문으로 다시 받음
    """
    file = create(path)
    receive(file, 0)
    with file.place(1, len(segment(1)), 0) as writer:
        writer.write(segment(1)[:100])
    receive(file, 2)
    before = file.offset(1)
    assert file.received() == {0, 2}
    shorter = box(b"mdat", b"short")
    receive(file, 1, shorter)
    assert file.offset(1) == before
    assert body_of(file, 1) == shorter
    assert body_of(file, 2) == erased(2)
    assert SegmentFile.reopen(str(path)).received() == {0, 1, 2}


def test_longer_segment_is_refused_without_changing_the_file(path: Path) -> None:
    """다시 받은 세그먼트가 자리보다 길면 SlotTooSmallError가 나고 파일은 그대로여야 한다.

    0번의 자리 = len(segment(0)), 다시 받은 길이 = 그보다 1바이트 김
    """
    file = create(path)
    receive(file, 0)
    receive(file, 1)
    before = path.read_bytes()
    length = len(segment(0))
    with pytest.raises(SlotTooSmallError) as caught:
        file.place(0, length + 1, 0)
    assert (caught.value.index, caught.value.length, caught.value.capacity) == (
        0,
        length + 1,
        length,
    )
    assert path.read_bytes() == before
    assert file.received() == {0, 1}


def test_body_longer_than_announced_does_not_reach_the_next_slot(path: Path) -> None:
    """본문이 알린 길이를 넘으면 SlotTooSmallError가 나고 다음 자리는 그대로여야 한다.

    0번을 10바이트 적게 알림 -> 넘는 조각에서 예외, 1번의 본문은 원본과 같음
    """
    file = create(path)
    body = segment(0)
    with file.place(0, len(body) - 10, 0) as writer:
        receive(file, 1)
        with pytest.raises(SlotTooSmallError):
            writer.write(body)
    assert file.received() == {1}
    assert body_of(file, 1) == erased(1)


def test_short_body_is_not_received(path: Path) -> None:
    """알린 길이보다 적게 쓰고 finish를 부르면 TruncatedSegmentError가 나고 받지 않은 것이어야 한다."""
    file = create(path)
    with file.place(0, len(segment(0)), 0) as writer:
        writer.write(segment(0)[:-1])
        with pytest.raises(TruncatedSegmentError):
            writer.finish()
    assert file.received() == frozenset()


def test_segment_being_written_cannot_be_placed_again(path: Path) -> None:
    """쓰고 있는 번호를 다시 place하면 ValueError가 나야 한다."""
    file = create(path)
    with file.place(0, 100, 0), pytest.raises(ValueError, match="이미"):
        file.place(0, 100, 0)


def test_failed_slot_head_can_be_placed_again(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """자리 머리를 쓰다 OSError가 나면 자리는 정해지지 않고, 다시 부르면 받아져야 한다."""
    file = create(path)

    def full(*_args: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(slots, "_write_at", full)
        with pytest.raises(OSError, match="No space"):
            file.place(0, len(segment(0)), 0)
    assert file.place(1, len(segment(1)), 0) is None
    receive(file, 0)
    assert file.received() == {0}


@pytest.mark.parametrize("unit", [7, 1024 * 1024])  # 덮는 단위(바이트) — 나눠 덮기 · 한 번에 덮기
def test_shorter_segment_leaves_no_old_bytes(path: Path, monkeypatch, unit: int) -> None:
    """더 짧은 본문으로 다시 받으면 자리의 남은 부분은 0이어야 한다.

    1번을 전부 쓰고 끝내지 않음 -> 앞의 100바이트 길이 상자로 다시 받음
    """
    monkeypatch.setattr(slots, "_ERASE_BYTES", unit)
    file = create(path)
    receive(file, 0)
    body = segment(1)
    with file.place(1, len(body), 0) as writer:
        writer.write(body)
    shorter = box(b"mdat", b"s" * 92)
    receive(file, 1, shorter)
    at = file.offset(1)
    assert path.read_bytes()[at : at + len(body)] == shorter.ljust(len(body), b"\0")


def test_writer_cannot_be_used_after_a_failed_write(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """본문을 쓰다 OSError가 나면 그 writer는 닫히고, place부터 다시 하면 받아져야 한다.

    실패 뒤 같은 writer의 write -> ValueError, 다시 받은 본문의 emsg -> 0
    """
    file = create(path)
    body = segment(0)

    def full(*_args: object) -> None:
        raise OSError(28, "No space left on device")

    with file.place(0, len(body), 0) as writer:
        with monkeypatch.context() as patch:
            patch.setattr(slots, "_write_at", full)
            with pytest.raises(OSError, match="No space"):
                writer.write(body)
        with pytest.raises(ValueError, match="closed"):
            writer.write(body)
    receive(file, 0)
    assert body_of(file, 0) == erased(0)


# ================================================================ 지우는 시각


@pytest.mark.parametrize("step", [1, 7, 100_000])
def test_emsg_body_is_zeroed_in_place(path: Path, step: int) -> None:
    """emsg가 든 세그먼트를 받으면 emsg의 본문만 0이고 나머지 바이트는 같아야 한다.

    조각 크기 1 · 7 · 100,000바이트. 긴 크기 칸을 쓴 emsg, mdat 안의 "emsg" 글자를 함께 넣음
    """
    decoy = box(b"mdat", box(b"emsg", EVENT))
    body = segment(0) + box(b"emsg", EVENT, wide=True) + decoy
    expected = erased(0) + box(b"emsg", bytes(len(EVENT)), wide=True) + decoy
    file = create(path, 1)
    with file.place(0, len(body), 0) as writer:
        for at in range(0, len(body), step):
            writer.write(body[at : at + step])
        writer.finish()
    assert body_of(file, 0) == expected


def test_last_box_without_size_is_kept(path: Path) -> None:
    """마지막 mdat의 크기 칸이 0("끝까지")이면 그 뒤의 바이트는 그대로여야 한다."""
    body = box(b"moof", bytes(8)) + struct.pack(">I4s", 0, b"mdat") + box(b"emsg", EVENT)
    file = create(path, 1)
    receive(file, 0, body)
    assert body_of(file, 0) == body


@pytest.mark.parametrize("version", [0, 1])
def test_init_segment_times_are_zeroed(path: Path, version: int) -> None:
    """초기화 세그먼트를 적으면 만든 시각 · 고친 시각만 0이어야 한다.

    mvhd · tkhd · mdhd의 버전 0(4바이트씩) · 1(8바이트씩)
    """
    layout = ">II" if version == 0 else ">QQ"
    init = init_segment(version=version)
    file = SegmentFile.create(str(path), [init], 1, ROOM)
    times = struct.pack(layout, TIMES, TIMES)
    assert init.count(times) == 3
    assert file.inits == (init.replace(times, bytes(len(times))),)
    assert times[-4:] not in path.read_bytes()


@pytest.mark.parametrize("wide", [True, False], ids=["wide", "to_end"])
def test_init_segment_times_are_zeroed_in_other_box_sizes(path: Path, wide: bool) -> None:
    """moov의 크기를 8바이트 칸이나 0("끝까지")으로 적은 초기화 세그먼트도 시각이 0이어야 한다."""
    plain = init_segment()
    front = len(box(b"ftyp", b"iso6"))
    content = plain[front + 8 :]
    moov = box(b"moov", content, wide=True) if wide else struct.pack(">I4s", 0, b"moov") + content
    init = plain[:front] + moov
    times = struct.pack(">II", TIMES, TIMES)
    file = SegmentFile.create(str(path), [init], 1, ROOM)
    assert file.inits == (init.replace(times, bytes(8)),)


# ================================================================ 다시 열기


def test_reopened_file_keeps_inits_and_segments(path: Path) -> None:
    """받은 파일을 다시 열면 초기화 세그먼트 · 세그먼트 수 · 위치 · 받은 번호가 같아야 한다.

    초기화 세그먼트 2개, 세그먼트 4개 가운데 0 · 1 · 2번 받음
    """
    file = SegmentFile.create(str(path), [init_segment(1), init_segment(2)], 4, ROOM)
    for index in range(3):
        receive(file, index)
    again = SegmentFile.reopen(str(path))
    assert again.inits == file.inits
    assert again.segments == 4
    assert again.received() == {0, 1, 2}
    assert [again.offset(n) for n in range(3)] == [file.offset(n) for n in range(3)]


@pytest.mark.parametrize("damage", ["zeros", "one_byte", "cut"])
def test_damaged_segment_is_not_received_after_reopen(path: Path, damage: str) -> None:
    """본문이 손상된 파일을 다시 열면 그 세그먼트만 받지 않은 것이고 같은 위치에 다시 받아져야 한다.

    zeros: 1번의 본문 전체가 0 · one_byte: 1번의 1바이트가 다름 · cut: 파일이 2번의 중간에서 끝남
    """
    file = create(path)
    for index in range(3):
        receive(file, index)
    whole = path.read_bytes()
    broken = 2 if damage == "cut" else 1
    at = file.offset(broken)
    with open(path, "r+b") as f:
        if damage == "cut":
            f.truncate(at + 50)
        else:
            f.seek(at)
            size = len(segment(1))
            f.write(bytes(size) if damage == "zeros" else bytes([whole[at] ^ 1]))
    again = SegmentFile.reopen(str(path))
    assert again.received() == {0, 1, 2} - {broken}
    receive(again, broken)
    assert path.read_bytes() == whole


@pytest.mark.parametrize("damage", ["empty", "foreign", "creating", "init"])
def test_unusable_file_is_refused(path: Path, damage: str) -> None:
    """이어 쓸 수 없는 파일을 다시 열면 SegmentFileError가 나야 한다.

    empty: 0바이트 · foreign: 다른 mp4 · creating: 맨 앞 32바이트가 아직 0 · init: 초기화 세그먼트 손상
    """
    create(path)
    data = bytearray(path.read_bytes())
    if damage == "empty":
        data = bytearray()
    elif damage == "foreign":
        data = bytearray(box(b"ftyp", b"iso6" * 6) + box(b"mdat", bytes(100)))
    elif damage == "creating":
        data[:32] = bytes(32)
    else:
        data[-1] ^= 1
    path.write_bytes(data)
    with pytest.raises(SegmentFileError):
        SegmentFile.reopen(str(path))


def test_open_segment_reads_like_a_file(path: Path) -> None:
    """자리의 본문을 열면 다 받기 전에도 구조 확인 함수가 읽을 수 있어야 한다.

    본문을 모두 쓰고 finish 전 -> check_fmp4_media_segment 통과 · 끝을 넘는 읽기는 빈 bytes
    """
    file = create(path)
    body = segment(0)
    with file.place(0, len(body), 0) as writer:
        writer.write(body)
        receive(file, 1)
        with file.open_segment(0) as f:
            check_fmp4_media_segment(f, len(body))
            f.seek(len(body) - 4)
            assert f.read(100) == erased(0)[-4:]
            assert f.read(1) == b""


# ================================================================ 완성


@pytest.mark.parametrize("left", [ROOM - 500, 8, 0])
def test_completed_file_has_moov_in_front_and_one_mdat(path: Path, left: int) -> None:
    """moov가 앞자리에 들어가면 ftyp · moov · (free) · mdat이고 세그먼트의 위치는 그대로여야 한다.

    left는 moov를 쓰고 남는 앞자리(바이트). 0이면 free 상자가 없다
    """
    file = create(path)
    for index in range(3):
        receive(file, index)
    offsets = [file.offset(index) for index in range(3)]
    moov = moov_box(ROOM - left)
    file.complete(moov)
    found = top_level(path)
    kinds = [b"ftyp", b"moov", b"free", b"mdat"] if left else [b"ftyp", b"moov", b"mdat"]
    assert [kind for kind, _, _ in found] == kinds
    data = path.read_bytes()
    assert data[found[1][1] : found[1][2]] == moov
    assert found[-1][2] == len(data)
    for index, offset in enumerate(offsets):
        assert found[-1][1] < offset
        assert data[offset : offset + len(segment(index))] == erased(index)


@pytest.mark.parametrize("over", [-7, -1, 1, 5_000])
def test_moov_goes_to_the_end_when_room_is_short(path: Path, over: int) -> None:
    """moov가 앞자리에 들어가지 않으면 mdat 뒤, 파일의 끝에 있어야 한다.

    over는 moov가 앞자리보다 큰 바이트 수. -7 · -1은 free 상자를 쓸 자리가 남지 않는 크기다
    """
    file = create(path)
    for index in range(3):
        receive(file, index)
    moov = moov_box(ROOM + over)
    file.complete(moov)
    found = top_level(path)
    assert [kind for kind, _, _ in found] == [b"ftyp", b"free", b"mdat", b"moov"]
    assert path.read_bytes()[found[-1][1] :] == moov


def test_completing_again_replaces_the_moov(path: Path) -> None:
    """완성한 파일을 다시 열어 다른 크기의 moov로 완성하면 그 moov 하나만 있어야 한다.

    끝에 쓴 moov -> 앞자리의 moov -> 더 작은 moov
    """
    file = create(path)
    for index in range(3):
        receive(file, index)
    file.complete(moov_box(ROOM + 100))
    for size in (2_000, 900):
        again = SegmentFile.reopen(str(path))
        assert again.received() == {0, 1, 2}
        again.complete(moov_box(size))
        found = top_level(path)
        assert [kind for kind, _, _ in found] == [b"ftyp", b"moov", b"free", b"mdat"]
        assert path.read_bytes()[found[1][1] : found[1][2]] == moov_box(size)


def test_incomplete_file_cannot_be_completed(path: Path) -> None:
    """쓰다 만 세그먼트가 있거나 moov가 상자 하나가 아니면 ValueError가 나고 파일은 그대로여야 한다."""
    file = create(path, 2)
    receive(file, 0)
    with file.place(1, len(segment(1)), 0) as writer:
        writer.write(segment(1))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="1개"):
        file.complete(moov_box(100))
    receive(file, 1)
    whole = path.read_bytes()
    assert whole != before
    for wrong in (b"", moov_box(100) + b"x", box(b"free", b"")):
        with pytest.raises(ValueError, match="moov"):
            file.complete(wrong)
    assert path.read_bytes() == whole


def test_segment_cannot_be_placed_while_completing(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """완성하는 동안 place를 부르면 ValueError가 나고, 완성한 뒤에는 다시 받을 수 있어야 한다.

    쓰고 있는 세그먼트가 있을 때의 complete -> ValueError
    """
    file = create(path, 1)
    body = segment(0)
    with file.place(0, len(body), 0) as writer:
        writer.write(body)
        writer.finish()
        with pytest.raises(ValueError, match="쓰고 있는 것이 1개"):
            file.complete(moov_box(100))
    write, refused = slots._write_at, []

    def during(f: io.FileIO, at: int, data: bytes) -> None:
        with pytest.raises(ValueError, match="완성하고"):
            file.place(0, len(body), 0)
        refused.append(at)
        write(f, at, data)

    with monkeypatch.context() as patch:
        patch.setattr(slots, "_write_at", during)
        file.complete(moov_box(100))
    assert refused
    assert file.received() == {0}
    receive(file, 0)
    assert file.received() == {0}


def test_moov_room_holds_a_table_row_per_sample() -> None:
    """앞자리는 샘플마다 표의 줄이 새로 생기는 moov보다 커야 한다.

    2초 세그먼트 1,000개 · 60fps · 48kHz AAC, 세그먼트마다 트랙별 청크 3개
    """
    video, audio, chunks = 2_000 * 60, 2_000 * 48_000 // 1_024, 2 * 3 * 1_000
    # 영상 stsz · stts · ctts 20바이트, 오디오 stsz · stts 12바이트, 청크 stsc · co64 20바이트
    assert moov_room(2_000, 1_000, 60) > video * 20 + audio * 12 + chunks * 20


# ================================================================ 일부만 써진 머리


class _Stopped(Exception):
    """쓰기를 끊은 자리."""


def stop_write(monkeypatch: pytest.MonkeyPatch, nth: int, kept: int) -> list[int]:
    """nth번째 쓰기를 앞의 kept바이트만 하고 끊는다. 쓰기마다의 길이를 담는 목록을 돌려준다."""
    write, lengths = slots._write_at, []

    def cut(f: io.FileIO, at: int, data: bytes) -> None:
        lengths.append(len(data))
        if len(lengths) == nth:
            write(f, at, data[:kept])
            raise _Stopped
        write(f, at, data)

    monkeypatch.setattr(slots, "_write_at", cut)
    return lengths


@pytest.mark.parametrize("nth", [1, 2, 3, 5], ids=["hide_kind", "hide_size", "mdat", "moov_head"])
@pytest.mark.parametrize("completed", [False, True], ids=["first", "again"])
def test_partly_written_box_head_can_be_completed(
    path: Path, monkeypatch: pytest.MonkeyPatch, nth: int, completed: bool
) -> None:
    """완성하다 상자 머리가 몇 바이트만 써졌어도 다시 열어 완성할 수 있어야 한다.

    앞자리 가리기(종류 · 크기) · mdat 머리 · moov 머리를 0 ~ 16바이트만 쓰고 끊음. 처음 완성할 때와,
    다른 크기의 moov로 완성한 파일을 다시 완성할 때 -> moov가 보이면 mdat도 온전함
    """
    file = create(path)
    for index in range(3):
        receive(file, index)
    if completed:
        file.complete(moov_box(2_000))
    before = path.read_bytes()
    for kept in range(17):
        path.write_bytes(before)
        with monkeypatch.context() as patch:
            lengths = stop_write(patch, nth, kept)
            with pytest.raises(_Stopped):
                SegmentFile.reopen(str(path)).complete(moov_box(1_500))
        assert lengths[-1] in (4, 8, 16)
        torn = [kind for kind, _, _ in top_level(path)]
        assert b"moov" not in torn or torn == [b"ftyp", b"moov", b"free", b"mdat"]
        again = SegmentFile.reopen(str(path))
        assert again.received() == {0, 1, 2}
        again.complete(moov_box(1_500))
        assert [kind for kind, _, _ in top_level(path)] == [b"ftyp", b"moov", b"free", b"mdat"]


def test_partly_written_state_loses_only_that_segment(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """받은 상태를 쓰다 끊기면 그 세그먼트만 받지 않은 것이고 뒤 번호는 받은 것이어야 한다.

    1번을 다시 받으며 끝난 상태를 0 ~ 19바이트만 쓰고 끊음 -> {0, 2}
    """
    file = create(path)
    for index in range(3):
        receive(file, index)
    before = path.read_bytes()
    body = segment(1)
    for kept in range(20):
        path.write_bytes(before)
        file = SegmentFile.reopen(str(path))
        with file.place(1, len(body), 0) as writer:
            writer.write(body)
            with monkeypatch.context() as patch:
                stop_write(patch, 1, kept)
                with pytest.raises(_Stopped):
                    writer.finish()
        assert SegmentFile.reopen(str(path)).received() == {0, 2}


def test_first_slot_is_found_across_read_pieces(path: Path) -> None:
    """첫 자리의 표식이 읽는 단위(1MB)의 경계에 걸쳐도 다시 열려야 한다.

    moov 자리의 크기를 1바이트씩 바꿔 표식 8바이트가 경계를 지나가게 함
    """
    for room in range(1024 * 1024 - 40, 1024 * 1024 - 8):
        file = create(path, 1, room)
        assert SegmentFile.reopen(str(path)).inits == file.inits


# ================================================================ 강제 종료


def test_killed_while_receiving_resumes_in_the_same_slots(path: Path, tmp_path: Path) -> None:
    """받는 도중 프로세스를 강제로 끝내면 끝난 세그먼트만 받은 것이고, 이어 받은 파일이 같아야 한다.

    12개 가운데 0 · 1 · 3 · 4 · 6번은 끝남, 2 · 5 · 7번은 반만 씀
    -> 이어 받아 완성한 파일 == 한 번에 받아 완성한 파일
    """
    whole, partial = (0, 1, 3, 4, 6), (2, 5, 7)
    line = killed("receive", path, ",".join(map(str, whole)), ",".join(map(str, partial)))
    assert line == "stopped"
    file = SegmentFile.reopen(str(path))
    assert file.received() == set(whole)
    placed = [file.offset(index) for index in range(8)]
    for index in range(SEGMENTS):
        if index not in whole:
            receive(file, index)
    assert [file.offset(index) for index in range(8)] == placed
    moov = moov_box(1_500)
    file.complete(moov)
    assert path.read_bytes() == whole_file(tmp_path / "whole.part", moov)


@pytest.mark.parametrize("moov_size", [1_500, ROOM + 500], ids=["front", "end"])
@pytest.mark.parametrize("how", ["before", "half"])
def test_killed_while_completing_can_be_completed(
    path: Path, tmp_path: Path, moov_size: int, how: str
) -> None:
    """완성하는 도중 어느 쓰기에서 강제로 끝내도, 다시 열어 완성한 파일이 같아야 한다.

    쓰기마다 하기 전(before) · 반만 한 뒤(half)에 끝냄. 마지막은 모두 쓴 뒤에 끝냄
    -> 온전한 moov가 보이면 이미 완성한 파일과 같음, 세그먼트는 모두 받은 것
    """
    moov = moov_box(moov_size)
    expected = whole_file(tmp_path / "whole.part", moov)
    file = create(path, SEGMENTS)
    for index in range(SEGMENTS):
        receive(file, index)
    before = path.read_bytes()
    stops = 0
    while True:
        path.write_bytes(before)
        line = killed("complete", path, moov_size, stops + 1, how)
        assert line in ("stopped", "completed")
        if any(kind == b"moov" for kind, _, _ in top_level(path)):
            assert path.read_bytes() == expected
        file = SegmentFile.reopen(str(path))
        assert file.received() == set(range(SEGMENTS))
        file.complete(moov)
        assert path.read_bytes() == expected
        if line == "completed":
            break
        stops += 1
    assert stops >= 3  # 적어도 mdat · moov의 본문 · 머리에서 멈췄다
