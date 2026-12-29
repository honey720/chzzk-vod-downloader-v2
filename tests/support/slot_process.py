"""강제로 끝낼 자식 프로세스 — 번호순 자리 파일을 받거나 완성하다가 정한 곳에서 멈춘다 (#190).

실행: ``python -m tests.support.slot_process receive <파일> <받을 번호> <쓰다 말 번호>`` 또는
``complete <파일> <moov 크기> <멈출 쓰기> <half|before>``. 멈춘 곳에서 한 줄을 출력하고 기다린다.
부모(``killed``)가 그 줄을 읽고 프로세스를 강제로 끝낸다.
"""

import io
import subprocess
import sys
import threading
import time
from pathlib import Path

import core.engine.segment_slots as slots
from tests.support.slot_media import init_segment, moov_box, segment

ROOT = Path(__file__).resolve().parents[2]
SEGMENTS = 12
ROOM = 4_096  # moov 자리의 크기(바이트)
LIMIT = 60  # 초 — 자식 프로세스가 멈출 곳에 이르기까지 기다리는 최대 시간


def killed(*args: object) -> str:
    """자식 프로세스를 띄우고, 멈춘 곳에 이르면 강제로 끝낸다. 출력한 줄을 돌려준다.

    ``LIMIT`` 안에 이르지 못하면 그때 끝내고 빈 글을 돌려준다.
    """
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.support.slot_process", *map(str, args)],
        cwd=ROOT, stdout=subprocess.PIPE,
    )  # fmt: skip
    timer = threading.Timer(LIMIT, process.kill)  # 끝나면 readline이 빈 줄을 돌려준다
    timer.start()
    try:
        assert process.stdout is not None
        return process.stdout.readline().decode().strip()
    finally:
        timer.cancel()
        process.kill()
        process.communicate()


def _stop(line: str) -> None:
    print(line, flush=True)
    time.sleep(600)  # 부모가 끝낸다


def _receive(path: str, whole: str, partial: str) -> None:
    """번호마다 스레드 하나로, 뒤 번호부터 받기 시작한다. partial은 본문의 반만 쓰고 멈춘다."""
    file = slots.SegmentFile.create(path, [init_segment()], SEGMENTS, ROOM)
    halves = {int(n) for n in partial.split(",")}
    reached = threading.Barrier(len(whole.split(",")) + len(halves) + 1)

    def work(index: int) -> None:
        body = segment(index)
        writer = file.place(index, len(body), 60)
        assert writer is not None
        if index in halves:
            writer.write(body[: len(body) // 2])
        else:
            with writer:
                writer.write(body)
                writer.finish()
        reached.wait()
        time.sleep(600)

    for index in sorted({int(n) for n in whole.split(",")} | halves, reverse=True):
        threading.Thread(target=work, args=(index,), daemon=True).start()
    reached.wait()
    _stop("stopped")


def _complete(path: str, moov_size: str, stop_at: str, how: str) -> None:
    """stop_at번째 쓰기에서 멈춘다. half는 그 쓰기를 반만 한 뒤, before는 하기 전이다."""
    file = slots.SegmentFile.reopen(path)
    write, count = slots._write_at, 0

    def counted(f: io.FileIO, at: int, data: bytes) -> None:
        nonlocal count
        count += 1
        if count == int(stop_at):
            if how == "half":
                write(f, at, data[: len(data) // 2])
            _stop("stopped")
        write(f, at, data)

    slots._write_at = counted
    file.complete(moov_box(int(moov_size)))
    _stop("completed")


if __name__ == "__main__":
    {"receive": _receive, "complete": _complete}[sys.argv[1]](*sys.argv[2:])
