"""멎은 요청 취소 — 엔진이 0바이트로 멎은 요청을 끊고 다시 받는다 (#396).

``FileDownloader``를 가짜 세션 없이 실제 이음매(pycurl 전송)로 루프백 서버에 붙여 돌린다. 시간은
줄여 둔다 — 취소 시간(``_STALL_CANCEL_SECONDS``) · 전체 실패 판정(``_ALL_FAILED_QUIET_SECONDS``) ·
늦은 회선 끊김 판정(``_STALLED_LOST_SECONDS``)을 테스트마다 정한다.
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

import core.engine.base as base_module
import core.sources.file_downloader as fd_module
from core.engine.base import NETWORK_LOST, NetworkLostError
from core.engine.transport import CANCEL_STALL, TransferCancelled, TransferWatch
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.sources.file_downloader import FileDownloader
from tests.core.sources.test_file_downloader_run import RunLogger, _content_bytes
from tests.support.scripted_server import (
    Reply,
    ScriptedServer,
    SeenRequest,
    isolate_loopback,
    range_reply,
    scripted_server,
)

MB = 1024 * 1024
CONTENT = _content_bytes(4 * MB)  # 해상도 144 → 파트 1MB → 4파트
PART = MB  # 파트 하나의 크기(바이트)
FINISH_TIMEOUT = 60.0  # 완료를 기다리는 한도(초)
CANCEL_LATE = 1.5  # 취소가 정한 시간보다 늦어도 되는 여유(초) — 관측 주기 0.25초 · 소켓 대기 0.1초


class PauseWaitEvent(threading.Event):
    """일시정지 Event — 받는 작업자 스레드가 일시정지 대기에 들어가면 ``worker_waiting``을 켠다."""

    def __init__(self, worker_prefix: str) -> None:
        super().__init__()
        self.set()
        self.worker_prefix = worker_prefix  # 작업자 풀 스레드 이름의 머리
        self.worker_waiting = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        if not self.is_set() and threading.current_thread().name.startswith(self.worker_prefix):
            self.worker_waiting.set()
        return super().wait(timeout)


class Rig:
    """루프백 서버에서 받는 FileDownloader 한 벌."""

    def __init__(self, tmp_path: Path, server: ScriptedServer, content: bytes) -> None:
        self.output = tmp_path / "out.mp4"
        self.data = DownloadData(
            base_url=server.url(),
            vod_url="https://chzzk.naver.com/video/1",
            output_path=str(self.output),
            resolution=144,  # 파트 1MB
            content_type="video",
        )
        self.logger = RunLogger()
        self.finished = threading.Event()
        self.failures: list[BaseException] = []
        self.engine = FileDownloader(
            self.data, self.logger, on_finished=self._on_finished, on_failed=self.failures.append
        )
        # 저속 판정은 끈다 — 이 파일은 멎은 요청 취소만 잰다(저속 규칙은 test_slow_judgement.py)
        self.engine._slow_speed_threshold_kb_s = 0
        self.pause_event = PauseWaitEvent(self.engine.worker_pool_prefix)
        self.data.model.pause_event = self.pause_event
        self.content = content
        self.thread: threading.Thread | None = None

    def _on_finished(self) -> None:
        self.data.model.finish()
        self.finished.set()

    def start(self) -> None:
        self.data.model.start()
        self.thread = threading.Thread(target=self.engine.run, daemon=True)
        self.thread.start()

    def finish(self) -> None:
        assert self.thread is not None
        self.thread.join(timeout=FINISH_TIMEOUT)  # 실패로 끝나면 완료를 기다리지 않는다
        assert self.finished.is_set(), f"완료되지 않음: {self.failures}"

    def wait_for_progress(self) -> None:
        """받은 바이트가 진행으로 기록될 때까지 기다린다 — 전송이 실제로 시작된 뒤에 일시정지한다."""
        deadline = time.monotonic() + FINISH_TIMEOUT
        while sum(self.data.threads_progress or [0]) == 0:
            assert time.monotonic() < deadline, "받은 바이트가 기록되지 않음"
            time.sleep(0.02)

    def stall_warnings(self) -> list[str]:
        return [line for line in self.logger.warnings if "received no data" in line]


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """기본 전송(pycurl)으로 프록시 없이 루프백에 닿게 한다 — 바깥 환경 변수를 지운다."""
    isolate_loopback(monkeypatch)


def _part_start(request: SeenRequest) -> int | None:
    """범위 GET이 시작하는 바이트. 범위가 없으면 None."""
    value = request.headers.get("range")
    return int(value.removeprefix("bytes=").split("-")[0]) if value else None


def _gets(server: ScriptedServer, part_start: int) -> list[SeenRequest]:
    """그 파트(시작 바이트가 같은 파트 범위 안)로 온 GET들."""
    return server.seen(
        lambda request: (
            request.method == "GET"
            and (start := _part_start(request)) is not None
            and part_start <= start < part_start + PART
        )
    )


def _script(
    content: bytes, first_get: Callable[[SeenRequest, Reply], Reply] | None = None
) -> Callable[[SeenRequest], Reply]:
    """HEAD는 크기, GET은 범위대로 답한다. first_get이 있으면 파트마다 첫 GET의 답을 바꾼다."""
    answered: set[int] = set()
    lock = threading.Lock()

    def script(request: SeenRequest) -> Reply:
        reply = range_reply(content, request.headers.get("range"))
        if request.method != "GET" or first_get is None:
            return reply
        part = (_part_start(request) or 0) // PART
        with lock:
            first = part not in answered
            answered.add(part)
        return first_get(request, reply) if first else reply

    return script


# ================================================================ 멎은 요청 취소


def test_a_request_stalled_with_no_data_is_cancelled_and_received_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0바이트로 멎은 요청은 취소 시간이 지나면 끊고 다시 받아 산출물이 원본과 같아야 한다.

    _STALL_CANCEL_SECONDS=0.5, 파트 0의 첫 GET이 64KB 보낸 뒤 멈춤(풀리지 않음)
    -> 파트 0의 다음 GET이 첫 GET 뒤 0.5초 이상 · 0.5+CANCEL_LATE초 안에 옴, 산출물 = 원본,
       실패 0 · 실패 줄 0 · 취소 줄 1 이상, 다시 시작한 수 1 이상 · 실패 수 0
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.5)

    def stall_part_zero(request: SeenRequest, reply: Reply) -> Reply:
        if _part_start(request) == 0:
            reply.stall_after = 64 * 1024
        return reply

    with scripted_server(_script(CONTENT, stall_part_zero)) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        rig.finish()
        first, retry = _gets(server, 0)[:2]

    assert rig.output.read_bytes() == CONTENT
    assert rig.failures == []
    assert rig.logger.errors == []
    assert rig.stall_warnings()
    assert rig.data.restart_threads >= 1
    assert rig.data.failed_threads == 0
    waited = retry.at - first.at
    assert 0.5 <= waited < 0.5 + CANCEL_LATE


def test_a_trickling_request_is_not_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """바이트가 조금씩이라도 오는 요청은 취소 시간보다 오래 걸려도 끊지 않아야 한다 (#347).

    _STALL_CANCEL_SECONDS=0.5, 본문 24KB를 1KB씩 0.1초마다(약 2.4초 — 취소 시간의 4배 넘게)
    -> GET 1번으로 끝까지 받음, 취소 줄 0, 산출물 = 원본
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.5)
    content = CONTENT[: 24 * 1024]

    def trickle(request: SeenRequest) -> Reply:
        reply = range_reply(content, request.headers.get("range"))
        if request.method == "GET":
            reply.chunk, reply.gap = 1024, 0.1
        return reply

    with scripted_server(trickle) as server:
        rig = Rig(tmp_path, server, content)
        rig.start()
        rig.finish()
        gets = server.seen(lambda request: request.method == "GET")

    assert len(gets) == 1
    assert rig.stall_warnings() == []
    assert rig.output.read_bytes() == content


# ================================================================ 전체 실패 판정(#329)과의 관계


def test_cancelled_requests_do_not_count_as_failures_for_network_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """모든 요청이 멎어 취소돼도 전체 실패 판정 시간을 넘겨 회선 끊김으로 끝내지 않아야 한다.

    _STALL_CANCEL_SECONDS=0.3, _ALL_FAILED_QUIET_SECONDS=1.0, 첫 GET이 온 뒤 3초 동안 오는 GET은
    모두 머리 전에 멈췄다가 3초가 지나면 정상으로 답함(끊김이 끝나면 회선이 돌아온다)
    -> 실패 0(NetworkLostError 없음), 취소 줄 2 이상, 산출물 = 원본
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.3)
    monkeypatch.setattr(base_module, "_ALL_FAILED_QUIET_SECONDS", 1.0)
    outage_ends: list[float] = []  # 첫 GET이 온 뒤 3초 — 엔진 준비 시간을 끊김에 넣지 않는다
    lock = threading.Lock()

    def outage(request: SeenRequest) -> Reply:
        reply = range_reply(CONTENT, request.headers.get("range"))
        if request.method != "GET":
            return reply
        with lock:
            if not outage_ends:
                outage_ends.append(request.at + 3.0)
        remaining = outage_ends[0] - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)  # 이 연결은 끊김이 끝날 때까지 답하지 않는다
        return reply

    with scripted_server(outage) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        rig.finish()

    assert rig.failures == []
    assert len(rig.stall_warnings()) >= 2
    assert rig.output.read_bytes() == CONTENT


def test_requests_stalled_for_good_end_as_network_lost_after_the_late_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """요청이 계속 멎기만 하면 늦은 판정 시간 뒤 회선 끊김으로 끝내야 한다.

    _STALL_CANCEL_SECONDS=0.3, _STALLED_LOST_SECONDS=2.0, GET은 모두 머리 전에 멈춤(풀리지 않음)
    -> 실패 1개 NetworkLostError(키 NETWORK_LOST), 시작 뒤 2.0초 이상 · 2.0+CANCEL_LATE+0.5초 안
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.3)
    monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", 2.0)

    def dead(request: SeenRequest) -> Reply:
        if request.method == "GET":
            return Reply(silent=True)
        return range_reply(CONTENT, None)

    with scripted_server(dead) as server:
        rig = Rig(tmp_path, server, CONTENT)
        started = time.monotonic()
        rig.start()
        assert rig.thread is not None
        rig.thread.join(timeout=FINISH_TIMEOUT)
        ended = time.monotonic()

    assert [type(failure) for failure in rig.failures] == [NetworkLostError]
    assert rig.failures[0].failure_key == NETWORK_LOST
    assert 2.0 <= ended - started < 2.0 + CANCEL_LATE + 0.5


# ================================================================ 중지 · 일시정지


def test_stop_returns_at_once_while_every_request_is_stalled(tmp_path: Path) -> None:
    """요청이 모두 멎어 있을 때 중지하면 읽기 시간 제한을 기다리지 않고 곧바로 끝나야 한다.

    GET은 모두 64KB 보낸 뒤 멈춤(풀리지 않음, 요청 시간 제한 30초), 서버가 멈추기 시작한 뒤 0.5초
    지나 중지
    -> 실행이 중지 뒤 2초 안에 끝남, 산출물 지움, 실패 0 · 실패 줄 0 · 취소 줄 0
    """

    def stall_all(request: SeenRequest, reply: Reply) -> Reply:
        reply.stall_after = 64 * 1024
        return reply

    with scripted_server(_script(CONTENT, stall_all)) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        assert server.stalled.wait(FINISH_TIMEOUT)
        time.sleep(0.5)
        stopped = time.monotonic()
        rig.data.model.stop()
        assert rig.thread is not None
        rig.thread.join(timeout=10)
        ended = time.monotonic()

    assert not rig.thread.is_alive()
    assert ended - stopped < 2.0
    assert not rig.output.exists()
    assert rig.failures == []
    assert rig.logger.errors == []
    assert rig.stall_warnings() == []


def _throttled(content: bytes) -> Callable[[SeenRequest], Reply]:
    """GET 본문을 16KB씩 0.02초마다 보내는 스크립트 — 파트 하나에 1초 남짓 걸린다."""

    def script(request: SeenRequest) -> Reply:
        reply = range_reply(content, request.headers.get("range"))
        if request.method == "GET":
            reply.chunk, reply.gap = 16 * 1024, 0.02
        return reply

    return script


def test_connections_dropped_while_paused_are_received_again_after_resume(
    tmp_path: Path,
) -> None:
    """일시정지 중 서버가 연결을 모두 끊어도 재개하면 다시 받아 산출물이 원본과 같아야 한다.

    받는 중 일시정지, 작업자가 일시정지 대기에 들어간 뒤 서버가 열린 연결을 모두 끊음, 0.5초 뒤 재개
    -> 완료, 산출물 = 원본, 실패 0
    """
    with scripted_server(_throttled(CONTENT)) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        rig.wait_for_progress()
        assert rig.data.model.pause() is True
        assert rig.pause_event.worker_waiting.wait(FINISH_TIMEOUT)
        server.drop_connections()
        time.sleep(0.5)
        assert rig.data.model.resume() is True
        rig.finish()

    assert rig.output.read_bytes() == CONTENT
    assert rig.failures == []
    assert rig.data.model.state is DownloadState.FINISHED


def test_a_pause_longer_than_the_cancel_and_read_limits_cancels_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """취소 시간 · 요청 시간 제한보다 오래 일시정지해도 재개 뒤 끊거나 실패하지 않아야 한다.

    _STALL_CANCEL_SECONDS=0.5, 요청 시간 제한 1초, 받는 중 2.5초 일시정지 뒤 재개
    -> 완료, 산출물 = 원본, 취소 줄 0, 실패 줄 0, 실패 0
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.5)
    monkeypatch.setattr(fd_module, "REQUEST_TIMEOUT", 1)
    with scripted_server(_throttled(CONTENT)) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        rig.wait_for_progress()
        assert rig.data.model.pause() is True
        time.sleep(2.5)
        assert rig.data.model.resume() is True
        rig.finish()

    assert rig.output.read_bytes() == CONTENT
    assert rig.stall_warnings() == []
    assert rig.logger.errors == []
    assert rig.failures == []


# ================================================================ 이어받기 — 206 · 200


def _stall_part_zero_after(kept: int) -> Callable[[SeenRequest, Reply], Reply]:
    def first_get(request: SeenRequest, reply: Reply) -> Reply:
        if _part_start(request) == 0:
            reply.stall_after = kept
        return reply

    return first_get


def test_a_cancelled_part_resumes_with_a_range_from_what_it_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """멎어 취소된 파트는 받아 둔 바이트 뒤부터 범위 요청으로 이어받아야 한다(206).

    _STALL_CANCEL_SECONDS=0.5, 파트 0의 첫 GET이 256KB 보낸 뒤 멈춤
    -> 파트 0의 둘째 GET의 Range 시작이 0보다 크고 256KB 이하, 산출물 = 원본
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.5)
    with scripted_server(_script(CONTENT, _stall_part_zero_after(256 * 1024))) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        rig.finish()
        retry = _gets(server, 0)[1]

    assert 0 < (_part_start(retry) or 0) <= 256 * 1024
    assert rig.output.read_bytes() == CONTENT


def test_a_resume_answered_with_200_falls_back_to_the_start_of_the_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """이어받기 범위 요청에 서버가 200으로 답하면 파트 처음부터 다시 받아 산출물이 원본과 같아야 한다.

    _STALL_CANCEL_SECONDS=0.5, 파트 0의 첫 GET이 256KB 보낸 뒤 멈춤, 0이 아닌 곳에서 시작하는
    파트 0의 범위 요청은 Range를 무시하고 200 전체 응답
    -> "resume rejected" 경고, 파트 0의 마지막 GET이 0부터, 산출물 = 원본, 실패 0
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.5)
    first_get = _stall_part_zero_after(256 * 1024)
    answered: set[int] = set()

    def script(request: SeenRequest) -> Reply:
        start = _part_start(request)
        if request.method != "GET" or start is None:
            return range_reply(CONTENT, None)
        if 0 < start < PART:
            return range_reply(CONTENT, request.headers.get("range"), ignore_range=True)
        reply = range_reply(CONTENT, request.headers.get("range"))
        if start == 0 and 0 not in answered:
            answered.add(0)
            return first_get(request, reply)
        return reply

    with scripted_server(script) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        rig.finish()
        last = _gets(server, 0)[-1]

    assert any("resume rejected" in line for line in rig.logger.warnings)
    assert _part_start(last) == 0
    assert rig.output.read_bytes() == CONTENT
    assert rig.failures == []


# ================================================================ 늦은 판정 — 방금 답한 슬롯은 빼기


def _idle_engine(tmp_path: Path) -> FileDownloader:
    """슬롯 0 · 1이 받는 중인 엔진(실행 루프 없이 상태만 둔다)."""
    data = DownloadData(
        base_url="http://127.0.0.1:9/video.mp4",
        vod_url="https://chzzk.naver.com/video/1",
        output_path=str(tmp_path / "out.mp4"),
        resolution=144,
        content_type="video",
    )
    engine = FileDownloader(data, RunLogger(), on_finished=lambda: None, on_failed=lambda e: None)
    data.model.start()
    data.threads_progress = [0, 0]
    engine.future_dict = {0: 0, 1: 1}
    engine._received_at = engine._retry_now()
    return engine


def _engine_with_two_stalled_slots(tmp_path: Path) -> tuple[FileDownloader, Path]:
    """슬롯 0 · 1이 받는 중이고 둘 다 멎어 취소된 이력이 있으며 받은 바이트 없이 40초가 지난 엔진."""
    engine = _idle_engine(tmp_path)
    engine._stalled_slots = {0, 1}
    engine._received_at = engine._retry_now() - 40.0  # _STALLED_LOST_SECONDS(30)를 넘김
    return engine, tmp_path


def _stall_cancel(stalled: float = 10.0) -> TransferCancelled:
    return TransferCancelled(CANCEL_STALL, stalled)


def test_a_slot_whose_new_request_just_got_headers_keeps_the_download_alive(
    tmp_path: Path,
) -> None:
    """다른 슬롯이 방금 응답 머리를 받았으면 멎은 이력이 있어도 회선 끊김으로 끝내지 않아야 한다.

    슬롯 0 · 1 모두 멎은 이력, 받은 바이트 없이 40초, 슬롯 0의 지금 요청이 방금 응답 머리를 받음,
    슬롯 1이 멎어 취소됨
    -> 실패 없이 슬롯 1을 다시 넣음(stalled_for 설정)
    """
    engine, _ = _engine_with_two_stalled_slots(tmp_path)
    answered = TransferWatch()
    answered._progress()  # 응답 머리 한 줄을 받은 것과 같다
    engine._watches = {0: answered, 1: TransferWatch()}

    requeue = engine._requeue_failed((0, PART - 1), 1, _stall_cancel())

    assert requeue.failure is None
    assert requeue.stalled_for == 10.0


def test_slots_that_stay_silent_end_as_network_lost_after_the_late_limit(tmp_path: Path) -> None:
    """모든 슬롯이 멎은 이력이 있고 아무도 답하지 않으면 늦은 판정으로 회선 끊김이어야 한다.

    슬롯 0 · 1 모두 멎은 이력, 받은 바이트 없이 40초, 지금 요청 둘 다 받은 것 없음, 슬롯 1이 취소됨
    -> failure가 NetworkLostError
    """
    engine, _ = _engine_with_two_stalled_slots(tmp_path)
    engine._watches = {0: TransferWatch(), 1: TransferWatch()}

    requeue = engine._requeue_failed((0, PART - 1), 1, _stall_cancel())

    assert isinstance(requeue.failure, NetworkLostError)


def test_progress_recorded_before_the_stall_check_prevents_the_cancel() -> None:
    """멎은 시간을 넘긴 감시라도 판정 직전에 바이트가 오면 취소가 걸리지 않아야 한다.

    기다린 지 20초 된 감시에 진행 1번 기록 뒤 cancel_if_stalled(10)
    -> False, reason None. 다시 20초 멎은 상태로 cancel_if_stalled(10) -> True, reason stall
    """
    watch = TransferWatch()
    watch._enter()
    watch._since = time.monotonic() - 20.0
    watch._progress()

    assert watch.cancel_if_stalled(10.0) is False
    assert watch.reason is None

    watch._since = time.monotonic() - 20.0
    assert watch.cancel_if_stalled(10.0) is True
    assert watch.reason == CANCEL_STALL


# ================================================================ 같은 항목이 거듭 멎을 때 · 표본 사이 일시정지


def test_an_item_cancelled_more_than_the_free_count_is_counted_as_a_failure(
    tmp_path: Path,
) -> None:
    """같은 항목이 늦은 판정 시간 / 취소 시간 번을 넘겨 멎어 취소되면 그 뒤는 연결 오류로 세야 한다.

    기본값(_STALLED_LOST_SECONDS=30, _STALL_CANCEL_SECONDS=10 — 3번), 같은 항목을 4번 멎음 취소
    -> 1~3번: stalled_for 설정 · 실패 수 0, 4번: retry_in 설정 · 실패 수 1
    """
    engine = _idle_engine(tmp_path)
    engine._watches = {0: TransferWatch(), 1: TransferWatch()}
    item = (0, PART - 1)

    free = [engine._requeue_failed(item, 0, _stall_cancel()) for _ in range(3)]
    counted = engine._requeue_failed(item, 0, _stall_cancel())

    assert [requeue.stalled_for for requeue in free] == [10.0, 10.0, 10.0]
    assert counted.stalled_for is None
    assert counted.retry_in is not None
    assert engine.s.failed_threads == 1


def test_a_pause_between_two_samples_is_not_counted_as_stalled_time(tmp_path: Path) -> None:
    """표본 사이에 일시정지했다 재개했으면 멎은 시간이 한도를 넘었어도 그 표본에서 취소하지 않아야 한다.

    멎은 지 20초 된 감시, 지난 표본 뒤 일시정지 · 재개, _cancel_stalled
    -> 취소 없음, 멎은 시간 1초 아래. 같은 감시를 다시 20초로 두고 일시정지 없이 _cancel_stalled
    -> 취소(stall)
    """
    engine = _idle_engine(tmp_path)
    watch = TransferWatch()
    watch._enter()
    watch._since = time.monotonic() - 20.0
    engine._watches = {0: watch}
    engine._stall_paused_seen = engine.s.model.paused_seconds
    assert engine.s.model.pause() is True
    time.sleep(0.01)
    assert engine.s.model.resume() is True

    engine._cancel_stalled()

    assert watch.reason is None
    assert watch.stalled_seconds() < 1.0

    watch._since = time.monotonic() - 20.0
    engine._cancel_stalled()

    assert watch.reason == CANCEL_STALL


def test_a_part_that_keeps_more_bytes_between_cancels_is_never_counted_as_a_failure(
    tmp_path: Path,
) -> None:
    """이어받는 파트가 취소 사이마다 받아 둔 바이트를 늘리면 몇 번 멎어 취소돼도 실패로 세지 않아야 한다.

    같은 항목을 5번 멎음 취소, 취소마다 이어받을 바이트가 64KB씩 늘어 있음
    -> 5번 모두 stalled_for 설정, 실패 수 0
    """
    engine = _idle_engine(tmp_path)
    engine._watches = {0: TransferWatch(), 1: TransferWatch()}
    item = (0, PART - 1)
    requeues = []
    for round_ in range(1, 6):
        engine._part_progress[item] = round_ * 64 * 1024
        requeues.append(engine._requeue_failed(item, 0, _stall_cancel()))

    assert [requeue.stalled_for for requeue in requeues] == [10.0] * 5
    assert engine.s.failed_threads == 0


def test_a_part_resumed_through_many_stalls_completes_without_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """파트가 이어받을 때마다 조금 받고 멎기를 여러 번 거듭해도 끝까지 받아 산출물이 원본과 같아야 한다.

    _STALL_CANCEL_SECONDS=0.3, _STALLED_LOST_SECONDS=1.2(진행 없이 거듭 멎어도 되는 횟수 4),
    파트 0의 GET 처음 5번은 64KB 보낸 뒤 멈춤(풀리지 않음)
    -> 완료, 산출물 = 원본, 파트 0의 GET 6번 이상, 실패 수 0 · 실패 줄 0
    """
    monkeypatch.setattr(base_module, "_STALL_CANCEL_SECONDS", 0.3)
    monkeypatch.setattr(base_module, "_STALLED_LOST_SECONDS", 1.2)
    stalled_gets: list[int] = []
    lock = threading.Lock()

    def script(request: SeenRequest) -> Reply:
        reply = range_reply(CONTENT, request.headers.get("range"))
        start = _part_start(request)
        if request.method == "GET" and start is not None and start < PART:
            with lock:
                if len(stalled_gets) < 5:
                    stalled_gets.append(start)
                    reply.stall_after = 64 * 1024
        return reply

    with scripted_server(script) as server:
        rig = Rig(tmp_path, server, CONTENT)
        rig.start()
        rig.finish()
        part_zero_gets = len(_gets(server, 0))

    assert rig.output.read_bytes() == CONTENT
    assert part_zero_gets >= 6
    assert rig.data.failed_threads == 0
    assert rig.logger.errors == []
