"""세그먼트를 파일 하나에 받아 옮기지 않고 mp4로 완성하는 하위 엔진 (#190).

일반 다시보기(fMP4 HLS)의 전체 받기가 쓴다. 받는 동안 산출물과 같은 폴더에 전용 확장자의 파일 하나를
두고(core/engine/segment_slots.py), 다 받으면 moov를 써서(core/media/moov_builder.py) 산출물의
이름으로 바꾼다. 산출물의 이름은 완성한 뒤에만 보인다.

쓸 수 없는 영상은 임시 폴더에 세그먼트마다 받는 방식으로 받는다. 까닭은 다운로드 로그에 한 줄로 남긴다:

- 재생 목록에 끊긴 자리 · 암호화 · 둘 이상의 초기화 세그먼트가 있거나, 재생 목록을 해석하지 못한다
- 초기화 세그먼트를 해석하지 못하거나 영상 트랙이 없다

**앞 번호가 실패하면 그 작업자가 바로 다시 받는다.** 뒤 번호는 앞 번호의 자리가 정해지기를 기다리므로,
실패한 번호를 대기열 맨 뒤로 보내면 모든 작업자가 기다리기만 하고 아무도 그 번호를 받지 않을 수 있다.
다시 받는 횟수 · 대기 · 실패 판정은 공통 엔진의 것을 그대로 쓴다. 자리가 정해진 번호는 뒤 번호를 막지
않으므로 대기열로 보낸다.

다시 받은 세그먼트가 정한 자리보다 길거나 moov를 만들지 못하면, 받아 둔 세그먼트를 번호순으로 ffmpeg에
넘겨 산출물을 만든다. 다시 받지 않는다. 그동안 디스크를 약 2배 쓰므로 여유 공간을 먼저 확인한다.

실패하거나 중단하면 받던 파일을 지운다. 다음 실행은 처음부터 받으므로 남겨도 쓰지 않는다.
"""

import os
import shutil
import time as tm
from collections.abc import Callable, Iterator

from core.engine.base import (
    DISK_SPACE_SHORT_WHOLE,
    BaseDownloader,
    DiskSpaceError,
    PostprocessError,
    _PostprocessAborted,
    _Requeue,
)
from core.engine.segment_slots import SegmentFile, moov_room
from core.engine.segment_space import SpaceNeed, check_space
from core.engine.thread_control import EVAL_SECONDS
from core.media.fmp4 import parse_init_segment, read_sample_runs
from core.media.hls import parse_media_playlist
from core.media.moov_builder import PlacedSegment, build_moov
from core.media.mp4 import Mp4Error
from core.models.events import ProgressEvent
from core.sources.segment_target import FileTarget, SegmentTarget, SlotBoard, SlotTarget
from core.utils.ffmpeg import read_in_chunks
from core.utils.paths import segment_file_path_for, temp_dir_for

_READ_BYTES = 1024 * 1024  # 1MB — 옮겨 담을 때 읽는 단위
_FRAME_RATE = 60.0  # 재생 목록이 프레임률을 알리지 않을 때 moov 자리의 어림에 쓰는 값
_RETRY_POLL_SECONDS = 0.05  # 다시 받기 전 대기에서 정지를 확인하는 간격(초)
# 이름 바꾸기를 다시 해 보는 시간(초) — Windows는 백신 · 색인이 파일을 잠깐 열고 있으면 거부한다
_RENAME_SECONDS = 2.0


def _playlist_refusal(text: str) -> tuple[str | None, tuple[float, ...]]:
    """(파일 하나에 받을 수 없는 까닭, 세그먼트마다의 길이[초]). 받을 수 있으면 까닭이 None이다."""
    try:
        playlist = parse_media_playlist(text)
    except ValueError:
        return "playlist not parsed", ()
    reason = None
    if any(line.strip() == "#EXT-X-DISCONTINUITY" for line in text.splitlines()):
        reason = "discontinuity in the playlist"
    elif playlist.key is not None:
        reason = "encrypted playlist"
    elif text.count("#EXT-X-MAP:") != 1:
        reason = "not exactly one init segment"
    return reason, playlist.durations


def _init_refusal(init: bytes) -> str | None:
    """이 초기화 세그먼트로 moov를 만들 수 없는 까닭. 만들 수 있으면 None이다."""
    try:
        parsed = parse_init_segment(init)
    except Mp4Error:
        return "init segment not parsed"
    return "no video track" if parsed.video is None else None


class SingleFileDownloader(BaseDownloader):
    """파일 하나에 받는 방식의 준비 · 자리 · 다시 받기 · 마무리.

    하위 다운로더는 ``temp_dir`` · ``_segment_path``를 갖고, 전체 받기의 준비에서
    ``_plan_single_file``과 ``_start_single_file``을 차례로 부른다. 부르지 않은 실행(구간 받기)과 쓸 수
    없는 영상에서는 공통 엔진의 동작이 그대로다.
    """

    temp_dir: str
    _segment_path: Callable[[int], str]

    def __init__(self, data, logger, **callbacks) -> None:
        super().__init__(data, logger, **callbacks)
        self._refusal: str | None = "not planned"  # 파일 하나에 받지 않는 까닭
        self._used = False  # 이 실행이 파일 하나에 받는가
        self._board: SlotBoard | None = None  # 파일 하나에 받는 실행이면 있다
        self._part_path: str | None = None  # 받는 동안의 파일 — 이름을 바꾸면 비운다
        # 대기열로 보내지 않고 이 작업자가 다시 받을 항목 → 다시 받을 수 있는 시각(_retry_now 기준)
        self._own_retries: dict[object, float] = {}
        self._front_held = False  # 직전 표본 뒤로 앞 번호가 다시 받기를 기다렸는가
        self._front_waits: set[int] = set()  # 다시 받기를 기다리는 작업자의 슬롯

    # ============ 준비 ============

    def _reset_single_file(self) -> None:
        """앞 실행의 상태를 지운다 — 준비를 시작할 때 부른다."""
        self._refusal = "not planned"
        self._board = self._part_path = None
        self._used = False
        self._own_retries = {}
        self._front_held = False
        self._front_waits = set()
        self.postprocess_kind = type(self).postprocess_kind

    def _plan_single_file(self, playlist_text: str) -> tuple[float, ...]:
        """재생 목록을 보고 파일 하나에 받을 수 있는지 정한다. 세그먼트마다의 길이(초)를 돌려준다.

        길이는 크기 어림에만 쓴다. 재생 목록을 해석하지 못하면 빈 것이고, 다운로드는 그대로 간다.
        """
        self._refusal, self._durations = _playlist_refusal(playlist_text)
        return self._durations

    def _start_single_file(self, init: bytes, segments: int) -> None:
        """초기화 세그먼트를 받은 뒤, 쓸 수 있으면 파일을 만든다. 어느 방식인지 로그에 남긴다.

        Raises:
            DiskSpaceError: 임시 폴더에 받아야 하는데 그 볼륨의 여유 공간이 모자란 경우
            OSError: 파일을 만들지 못한 경우
        """
        if self._refusal is None:
            self._refusal = _init_refusal(init)
            if (
                self._refusal is not None
                and os.path.dirname(self.temp_dir) != self._output_folder()
            ):
                self._require_space("start")  # 앞의 확인은 산출물 폴더만 봤다
        if self._refusal is not None:
            self._log_if_supported("info", f"Single file: not used - {self._refusal}")
            return
        stream = self.s.content.stream
        rate = (stream.frame_rate if stream is not None else None) or _FRAME_RATE
        room = moov_room(sum(self._durations), segments, rate)
        self._used = True
        self._part_path = segment_file_path_for(self.s.output_path)
        file = SegmentFile.create(self._part_path, (init,), segments, room)
        self._board = SlotBoard(file, self._segment_path, self._stop_requested, self._now)
        shutil.rmtree(self.temp_dir)  # 초기화 세그먼트는 파일 안에 있다
        # 따로 두는 세그먼트는 여유 공간을 확인한 산출물 폴더에 둔다
        self.temp_dir = temp_dir_for(self.s.output_path)
        self.postprocess_kind = "single_file"
        self._log_if_supported("info", f"Single file: used - {segments} segments")

    def _space_folders(self) -> tuple[str, str]:
        """파일 하나에 받으면 세그먼트도 산출물 폴더에 놓인다."""
        temp, output = super()._space_folders()
        return (output, output) if self._refusal is None else (temp, output)

    # ============ 받기 ============

    def _segment_target(self, index: int, length: int | None, part_num: int) -> SegmentTarget:
        """세그먼트 하나를 받을 자리. length는 응답이 알린 본문의 길이(바이트)다."""
        if self._board is None:
            return FileTarget(self._segment_path(index))
        return SlotTarget(self._board, index, length, part_num)

    def _watched_item(self, item, part_num: int) -> int:
        """항목을 받는다. 자리가 없는 번호가 실패하면 대기한 뒤 이 작업자가 다시 받는다.

        요청마다 전송 감시를 새로 건다 — 멎어 취소한 감시로는 다시 요청할 수 없다.
        """
        done = super()._watched_item(item, part_num)
        while self._board is not None and self._await_own_retry(item, part_num):
            done = super()._watched_item(item, part_num)
        return done

    def _await_own_retry(self, item, part_num: int) -> bool:
        """이 작업자가 다시 받을 항목이면 대기가 끝난 뒤 참을 돌려준다. 정지했으면 거짓이다."""
        with self.lock:
            ready_at = self._own_retries.pop(item, None)
        if ready_at is None:
            return False
        self._front_waits.add(part_num)
        self._front_held = True
        try:
            while not self._stop_requested() and not self._fatal_claimed:
                if self._retry_now() >= max(ready_at, self._link_down_until):
                    with self.lock:
                        # 새 요청은 아직 실패하지 않았다 (#329)
                        self._failing_slots.discard(part_num)
                    self._log_item_start(part_num, item)
                    return True
                tm.sleep(_RETRY_POLL_SECONDS)
            return False
        finally:
            self._front_waits.discard(part_num)

    def _adjust_threads(self) -> None:
        """앞 번호가 다시 받기를 기다린 표본은 스레드 수의 판단에서 뺀다.

        그동안 다른 작업자도 멈춰 처리량이 떨어진다. 스레드를 늘린 효과가 없는 것으로 읽으면 처음
        수로 되돌리고 10초를 다시 잰다. 일시정지한 시간과 같은 방법으로 뺀다.
        """
        held, self._front_held = self._front_held, bool(self._front_waits)
        if not held or self._threads is None:
            super()._adjust_threads()
            return
        self._threads.shift(self._sample_seconds)
        self._binner.clear()
        self._threads.skip(self._now(), EVAL_SECONDS)

    def _requeue_failed(self, item, part_num: int, exc: BaseException) -> _Requeue:
        """공통 엔진의 결정을 따르되, 자리가 없는 번호는 대기열에서 빼 이 작업자가 다시 받는다.

        앞 번호를 기다리는 작업자는 회선이 살아 있다는 증거가 아니다. 회선 끊김 판정이 그 작업자
        때문에 미뤄지지 않게 실패한 쪽으로 센다. 바이트가 오면 공통 엔진이 지운다.
        """
        if self._board is not None:
            self._failing_slots |= self._board.waiting
        requeue = super()._requeue_failed(item, part_num, exc)
        if requeue.retry_in is not None or requeue.stalled_for is not None:
            self._keep_unplaced(item)
        return requeue

    def _requeue_slow(self, item, part_num: int, diagnostic: str = "") -> None:
        """저속으로 끊은 항목도 자리가 없으면 이 작업자가 바로 다시 받는다."""
        super()._requeue_slow(item, part_num, diagnostic)
        self._keep_unplaced(item)

    def _keep_unplaced(self, item) -> None:
        """방금 대기열 끝에 넣은 항목의 자리가 없으면 도로 꺼낸다 — self.lock 안에서 부른다."""
        if self._board is None or item[0] in self._board.placed:
            return
        self.s.remaining_ranges.pop()
        self._own_retries[item] = self._retry_at.pop(item, 0.0)

    # ============ 마무리 ============

    def _finish_single_file(self) -> None:
        """받은 파일을 산출물로 만든다. 받기가 끝난 뒤 실행 스레드에서 부른다.

        중단하면 그대로 돌아온다 — 정리는 run()의 중단 경로가 한다.

        Raises:
            PostprocessError: 옮겨 담지 못한 경우. 받던 파일은 지운다
            DiskSpaceError: 옮겨 담을 여유 공간이 모자란 경우
            OSError: 파일을 쓰거나 이름을 바꾸지 못한 경우
        """
        try:
            if self._board.moved:
                self._remux_slots("a segment is longer than its slot")
                return
            try:
                moov = build_moov(self._board.file.inits, self._placed_segments())
            except Mp4Error as e:
                self.logger.log_error("Single file: moov not built", e)
                self._remux_slots("moov not built")
                return
            self._board.file.complete(moov)
            self._hold_postprocess()
            self._publish(self._part_path)
            self._part_path = None
            self._advance_merge()
        except _PostprocessAborted:
            return
        except PostprocessError:
            try:
                self._discard_single_file()
            except OSError as e:
                self.logger.log_error("Cleanup after failure failed — partial files may remain", e)
            raise

    def _placed_segments(self) -> Iterator[PlacedSegment]:
        """세그먼트마다 샘플 표를 읽어 번호순으로 낸다. 진행을 알리고 정지 · 일시정지를 따른다."""
        file = self._board.file
        init = parse_init_segment(file.inits[0])
        for index in range(file.segments):
            self._hold_postprocess()
            with file.open_segment(index) as f:

                def read(offset: int, size: int, f=f) -> bytes:
                    f.seek(offset)
                    return f.read(size)

                runs = read_sample_runs(read, init)
            yield PlacedSegment(0, file.offset(index), runs)
            self._advance_merge()

    def _hold_postprocess(self) -> None:
        """일시정지면 기다리고, 중단했으면 마무리를 그만둔다."""
        self._wait_while_paused()
        if self._stop_requested():
            raise _PostprocessAborted

    def _advance_merge(self) -> None:
        """마무리의 진행을 하나 올리고, 정수 %가 바뀔 때만 알린다 — 분모는 초기화 세그먼트를 더한 수다."""
        total = self._board.file.segments + 1
        before = self.s.merged_segments * 100 // total
        self.s.merged_segments += 1
        if self.s.merged_segments * 100 // total != before:
            self._on_progress(
                ProgressEvent(
                    downloaded_size=self.s.total_downloaded_size,
                    total_size=self._progress_total_size(),
                    speed=0.0,
                    active_threads=0,
                )
            )

    def _publish(self, path: str) -> None:
        """완성한 파일을 산출물의 이름으로 바꾼다."""
        deadline = tm.monotonic() + _RENAME_SECONDS
        while True:
            try:
                os.replace(path, self.s.output_path)
                break
            except PermissionError:
                if tm.monotonic() >= deadline:
                    raise
                tm.sleep(_RETRY_POLL_SECONDS)
        self._remux_started = True  # 이제 output_path는 이 실행의 파일이다 (#412)

    def _remux_slots(self, reason: str) -> None:
        """받아 둔 세그먼트를 번호순으로 ffmpeg에 넘겨 산출물을 만든다.

        받던 파일은 ffmpeg가 끝날 때까지 남는다 — 가운데의 세그먼트만 지울 수 없다. ffmpeg는 임시
        폴더의 파일에 쓰고, 다 쓴 뒤 산출물의 이름으로 바꾼다.
        """
        self._log_if_supported("info", f"Single file: remuxing with ffmpeg - {reason}")
        self.s.merged_segments = 0
        board = self._board
        size = os.path.getsize(self._part_path)
        size += sum(os.path.getsize(board.spill_path(index)) for index in board.moved)
        folder = self._output_folder()
        need = SpaceNeed(temp=size, output=size, together=size, largest=size, on_disk=0)
        for check in check_space(need, folder, folder):
            if check.short:
                raise DiskSpaceError(check.needed, check.free, DISK_SPACE_SHORT_WHOLE)
        os.makedirs(self.temp_dir, exist_ok=True)
        made = os.path.join(self.temp_dir, "remux.cvdpart")
        segments = range(-1, board.file.segments)
        self._remux_streamed(segments, "mov", self._read_slot, lambda _index: None, made)
        self._hold_postprocess()
        self._publish(made)

    def _read_slot(self, index: int) -> Iterator[bytes]:
        """세그먼트의 본문을 조각으로 낸다. -1은 초기화 세그먼트다."""
        board = self._board
        if index < 0:
            yield board.file.inits[0]
        elif index in board.moved:
            yield from read_in_chunks(board.spill_path(index))
        else:
            with board.file.open_segment(index) as f:
                while chunk := f.read(_READ_BYTES):
                    yield chunk

    # ============ 정리 ============

    def _discard_single_file(self) -> bool:
        """받던 파일과 따로 둔 세그먼트를 지운다. 파일 하나에 받은 실행이 아니면 거짓이다.

        이름을 바꾼 뒤에는 받던 파일의 경로를 보지 않는다 — 같은 경로로 새로 시작한 다운로드의 파일일
        수 있다. 여러 번 불러도 된다.
        """
        if not self._used:
            return False
        if self._part_path is not None and os.path.exists(self._part_path):
            os.remove(self._part_path)
        self._part_path = None
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)
        return True

    def _release_after_run(self) -> None:
        """자리 목록을 놓는다."""
        super()._release_after_run()
        self._board = None
