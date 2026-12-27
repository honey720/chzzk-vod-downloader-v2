"""적응형 스레드 스케일링·느린 파트 판정·속도 계산 규칙 박제 (#73 착수 조건 가).

이 테스트는 다운로드 엔진 이주(QThread → threading) 전후 모두 통과해야 한다.
규칙 자체를 고정하는 것이 목적이므로, 시나리오와 단언은 이주 후에도 바꾸지 않는다.
이주 시에는 아래 팩토리(_make_scaler/_make_engine)의 대상 클래스만 교체한다.

박제하는 규칙 (현행 동작 그대로 — 스레드 조정은 #112에서 바뀐 뒤의 규칙):
- 스레드 조정 (#112 · #347 — core/engine/thread_control.py의 ThreadController): 신호는 스레드당
  평균 속도가 아니라 총 처리량의 실제 증감이다. 첫 유효 측정(속도 > 0) 전에는 조정하지 않고,
  첫 유효 측정에서 목표를 +4 올린다. 목표를 바꾼 뒤 2틱(2초)은 재지 않는다
- 총 처리량이 늘면 +4 계단으로 상한 min(max_threads, 48)까지 오른다 — 뚜렷이 늘면(선형 기대 이득의
  절반 이상) 표본 둘로 받아들이고, 아니면 아래 수준과 10초 표본 묶음을 견줘 요구폭(선형 기대 이득
  4/목표의 12.5%)을 넘어야 받아들인다
- 늘지 않으면 아래 수준으로 되물리고 머문다. 30초 뒤 다시 올려 보고, 실패할 때마다 간격을 두 배로
  (상한 120초). 머무는 중 총 처리량이 정체 기준의 1.3배를 5초 넘으면 바로 다시 오른다
- 뚜렷하지 않게 받아들인 수준은 60초 뒤 아래 수준으로 내려가 다시 견주고, 차이가 없으면 거기에
  내려앉는다(확인될 때마다 간격 두 배, 상한 480초)
- 총 처리량이 정체 기준의 절반 미만으로 5틱 이어지면 줄이지 않고 바로 +4 올려 본다. 늘지 않으면
  올리기 전 목표로 되물린다 (#628로 바뀜 — 구 규칙은 목표를 절반으로, 하한 1). 안정 대역(절반 이상 ·
  1.3배 이하)의 틱은 그 셈을 하나씩 0 쪽으로 되돌린다
- 활성 연결이 0인 표본은 느린 신호가 아니다
- 속도 계산: 직전 틱 대비 바이트 증가량을 MB/s로 환산, prev_size 갱신
- 느린 파트 (#347로 바뀜): 응답 시작 뒤 3초가 지나고, 최근 3초의 속도가 100 KB/s 미만이고,
  다른 연결들보다 뚜렷이 느려 끊고 다시 받는 쪽이 빠르면
  해당 파트를 중단하고 구간을 재큐잉(restart_threads += 1). 구 규칙은 누적 평균이
  연속 6회 미만일 때였다 — 응답 직후의 48KB로 판정해 잠깐 멎은 연결까지 끊었다
- 파트 실패: 요청 예외 시 구간 재큐잉(failed_threads += 1)
"""

from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
import requests

from core.models.download_data import DownloadData

if TYPE_CHECKING:
    from core.sources.file_downloader import FileDownloader

MB = 1024 * 1024


class RecordingLogger:
    """DownloadLogger 호환 가짜 로거 — 실제 파일을 만들지 않고 호출만 기록한다."""

    def __init__(self) -> None:
        self.adjust_calls: list[tuple] = []
        self.debug_calls: list[tuple] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []
        self.thread_completes: list[tuple] = []
        self.part_resumes: list[tuple] = []  # 이어받기 로그 (#78)

    def log_thread_adjust(self, active_threads, avg_speed) -> None:
        self.adjust_calls.append((active_threads, avg_speed))

    def log_thread_debug(self, active_threads, download_speed, avg_speed) -> None:
        self.debug_calls.append((active_threads, download_speed, avg_speed))

    def log_thread_start(self, thread_id, start, end) -> None:
        pass

    def log_thread_complete(self, thread_id, downloaded_size) -> None:
        self.thread_completes.append((thread_id, downloaded_size))

    def log_part_resume(self, part_num, offset, part_size) -> None:
        self.part_resumes.append((part_num, offset, part_size))

    def log_error(self, message, exception=None) -> None:
        self.errors.append(message)

    def warning(self, message) -> None:
        self.warnings.append(message)


def _make_data(output_path: str = "unused.part") -> DownloadData:
    """테스트용 DownloadData를 만든다 (네트워크 정보는 더미)."""
    return DownloadData(
        base_url="https://example.invalid/video.mp4",
        vod_url="https://chzzk.naver.com/video/1",
        output_path=output_path,
        resolution=1080,
        content_type="video",
    )


def _make_scaler(data: DownloadData, logger: RecordingLogger) -> "FileDownloader":
    """스케일링 규칙(_adjust_threads/measure_speed) 보유 객체를 만든다.

    이주 전: download.monitor.MonitorThread / 이주 후: core FileDownloader.
    반환 객체는 adjust_count 속성과 두 메서드를 노출해야 한다.
    """
    from core.sources.file_downloader import FileDownloader

    return FileDownloader(data, logger)


def _make_engine(data: DownloadData, logger: RecordingLogger) -> tuple["FileDownloader", None]:
    """파트 다운로드 로직(_download_part) 보유 객체와 (엔진, 태스크)를 만든다.

    이주 전: download.download.DownloadThread / 이주 후: core FileDownloader
    (태스크 어댑터가 더 이상 필요 없어 None을 돌려준다).
    """
    from core.sources.file_downloader import FileDownloader

    return FileDownloader(data, logger), None


def _engine_module() -> ModuleType:
    """_download_part가 사는 모듈 — 시간·세션 몽키패치 대상."""
    import core.sources.file_downloader as mod

    return mod


# ================================================================ 스레드 조정 (#112 — 총 처리량 등반)
#
# 구 규칙(스레드당 평균 속도 vs 고정 임계 4/2 MB/s)의 박제는 #112로 폐기했다.
# 판단 신호를 총 처리량의 실제 증감으로 바꾼 근거는 base._adjust_threads
# docstring과 m3u8 규칙 테스트의 섹션 주석 참조 (파일 경로도 같은 base 규칙을 쓴다).


def _tick(scaler, data, speed: float) -> None:
    """1초 관측 틱을 흉내 낸다 — 시계를 1초 옮기고, 측정된 총 처리량 반영 후 조정 1회."""
    scaler._tick_clock = getattr(scaler, "_tick_clock", 0.0) + 1.0
    scaler._now = lambda: scaler._tick_clock
    data.speed_mb = speed
    scaler._adjust_threads()


def _ticks(scaler, data, speed: float, count: int) -> None:
    for _ in range(count):
        _tick(scaler, data, speed)


def _hold_at_4(scaler, data) -> None:
    """속도 5.0 고정으로 4→8 인상이 되물려 4에서 정체하게 한다 (기준 5.0).

    틱 1에 4→8, 표본 둘이 뚜렷이 늘지 않아 4로 돌아가 묶음(10초)을 채우고, 다시 8로 올려
    10초를 재도 늘지 않아 되물린다 — 29틱. 그 뒤 2틱은 되물린 직후라 재지 않는다
    """
    _ticks(scaler, data, 5.0, 29)
    assert data.adjust_threads == 4, "전제: 되물려 4에 머문다"
    _ticks(scaler, data, 5.0, 2)


def _hold_at_8(scaler, data) -> None:
    """4→8은 유효(5.0→9.0), 8→12는 무효(9.0→9.2)여서 8에서 정체하게 한다 (기준 9.0).

    틱 5에 12로 올리고, 뚜렷이 늘지 않아 8로 돌아가 묶음을 채운 뒤 다시 12로 올려 10초를
    재도 요구치(9.0×1.0625)에 못 미쳐 되물린다 — 33틱. 그 뒤 2틱은 재지 않는다
    """
    speeds = {4: 5.0, 8: 9.0, 12: 9.2}
    for _ in range(33):
        _tick(scaler, data, speeds[data.adjust_threads])
    assert data.adjust_threads == 8, "전제: 되물려 8에 머문다"
    _ticks(scaler, data, 9.0, 2)


def test_warmup_without_measurement_does_nothing() -> None:
    """첫 유효 측정 전(속도 0)에는 조정하지 않는다 — 시작 직후 오판 방지."""
    data, logger = _make_data(), RecordingLogger()
    scaler = _make_scaler(data, logger)

    _tick(scaler, data, 0.0)

    assert data.adjust_threads == 4
    assert logger.adjust_calls == []


def test_first_valid_tick_probes_up_by_4() -> None:
    """첫 유효 측정에서 +4 탐침을 시작한다 (구 규칙의 +4 보폭 유지)."""
    data, logger = _make_data(), RecordingLogger()
    data.max_threads = 32
    scaler = _make_scaler(data, logger)

    _tick(scaler, data, 3.9)

    assert data.adjust_threads == 8
    assert logger.adjust_calls == [(8, 3.9)]


def test_climbs_while_throughput_grows_and_caps_at_max_threads() -> None:
    """총 처리량이 느는 동안 +4 계단으로 오르되 상한은 min(max_threads, 48)이다."""
    data, logger = _make_data(), RecordingLogger()
    data.max_threads = 10
    scaler = _make_scaler(data, logger)

    for _ in range(10):
        _tick(scaler, data, data.adjust_threads * 0.95)

    assert data.adjust_threads == 10  # 8+4=12가 아니라 상한 10


def test_reverts_and_holds_when_raise_does_not_increase_throughput() -> None:
    """인상해도 총 처리량이 늘지 않으면 되물리고 그 지점을 상한으로 정체한다."""
    data, logger = _make_data(), RecordingLogger()
    data.max_threads = 32
    scaler = _make_scaler(data, logger)

    for _ in range(29):
        # 틱 1: 4→8 (기준 5.0) · 틱 5: 표본 둘이 뚜렷이 늘지 않아 8→4, 묶음을 채운다
        # 틱 17: 다시 4→8 · 틱 29: 10초를 재도 요구치(5.0×1.125=5.625) 미달 → 8→4 되물림 + 정체
        _tick(scaler, data, 5.0 if data.adjust_threads == 4 else 5.2)

    assert data.adjust_threads == 4
    assert logger.adjust_calls == [(8, 5.0), (4, 5.2), (8, 5.0), (4, 5.2)]


def test_sustained_collapse_raises_after_five_ticks() -> None:
    """정체 기준의 절반 미만이 5틱 이어지면 목표를 줄이지 않고 바로 +4 올려 봐야 한다 (#628).

    목표 8 · 기준 9.0에서 속도 4.0 -> 4틱 뒤 목표 8, 5틱째 목표 12
    """
    data, logger = _make_data(), RecordingLogger()
    data.max_threads = 32
    scaler = _make_scaler(data, logger)

    _hold_at_8(scaler, data)

    for _ in range(4):  # 기준의 절반(4.5) 미만 4틱 — 아직 불변
        _tick(scaler, data, 4.0)
    assert data.adjust_threads == 8

    _tick(scaler, data, 4.0)  # 5틱째 — 바로 올려 본다
    assert data.adjust_threads == 12
    assert logger.adjust_calls[-1] == (12, 4.0)


def test_repeated_collapse_never_goes_below_the_start_target() -> None:
    """처리량이 거듭 절반 아래로 떨어져도 목표가 시작 수(4) 아래로 내려가지 않아야 한다 (#628).

    목표 4 · 기준 5.0에서 속도 2.0 · 0.9 · 0.1을 60틱씩(목표와 무관) -> 모든 틱에서 목표 4 또는 8
    """
    data, logger = _make_data(), RecordingLogger()
    data.max_threads = 32
    scaler = _make_scaler(data, logger)

    _hold_at_4(scaler, data)

    targets = set()
    for speed in (2.0, 0.9, 0.1):
        for _ in range(60):
            _tick(scaler, data, speed)
            targets.add(data.adjust_threads)

    assert targets == {4, 8}


def test_zero_active_sample_is_not_a_slow_signal() -> None:
    """관측 순간 활성 0이어도 총 처리량이 신호다 — 구 규칙 붕괴 원인의 반전 박제 (#112)."""
    data, logger = _make_data(), RecordingLogger()
    data.max_threads = 32
    scaler = _make_scaler(data, logger)

    data.future_count = 0  # 빈 슬롯 순간에 관측됐다
    _tick(scaler, data, 3.9)

    assert data.adjust_threads == 8  # 감소가 아니라 정상 탐침


# ================================================================ 속도 계산


def test_measure_speed_uses_delta_from_previous_tick() -> None:
    """속도 = (현재 누적 - 직전 누적) 바이트를 MB/s로 환산, prev_size 갱신."""
    data, logger = _make_data(), RecordingLogger()
    scaler = _make_scaler(data, logger)

    data.total_downloaded_size = 5 * MB
    data.prev_size = 2 * MB
    data.future_count = 3

    scaler.measure_speed()

    assert data.speed_mb == pytest.approx(3.0)
    assert data.prev_size == 5 * MB
    assert logger.debug_calls == [(3, pytest.approx(3.0), pytest.approx(1.0))]


def test_measure_speed_with_no_active_threads_reports_zero_average() -> None:
    """활성 스레드 0이면 평균 속도는 0으로 기록한다 (0 나눗셈 금지)."""
    data, logger = _make_data(), RecordingLogger()
    scaler = _make_scaler(data, logger)

    data.total_downloaded_size = 1 * MB
    data.prev_size = 0
    data.future_count = 0

    scaler.measure_speed()

    assert logger.debug_calls == [(0, pytest.approx(1.0), 0)]


# ================================================================ 느린 파트·실패 처리


class FakeResponse:
    """스트리밍 응답 흉내 — 지정한 청크 목록을 그대로 흘린다."""

    def __init__(self, chunks) -> None:
        self._chunks = chunks

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size=8192) -> Iterator[bytes]:
        yield from self._chunks


class FakeSession:
    """get_thread_session() 대체 — 준비된 응답을 반환하거나 예외를 던진다."""

    def __init__(self, response=None, exception=None) -> None:
        self._response = response
        self._exception = exception

    def get(self, url, **kwargs) -> FakeResponse | None:
        if self._exception is not None:
            raise self._exception
        return self._response


class TickingClock:
    """엔진의 단조 시계(`_now`) 대체 — 읽을 때마다 지정 간격으로 흐르는 가짜 시계.

    받기 루프는 청크마다 시계를 두 번 읽는다(경과 시간 · 저속 판정).
    """

    def __init__(self, step: float) -> None:
        self.now = 1_000_000.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def _prepare_running_engine(
    tmp_path, monkeypatch, chunks=None, exception=None, clock_step=1.0
) -> tuple["FileDownloader", DownloadData, RecordingLogger]:
    """RUNNING 상태의 엔진과 부속(데이터·로거)을 준비한다.

    clock_step=1.0이면 시계를 읽을 때마다 1초가 흘러 최근 3초의 속도가 항상 저속(<100 KB/s)이고,
    아주 작은 값이면 판정 창(3초)에 닿지 않아 저속 판정이 나지 않는다.
    """
    output = tmp_path / "part.bin"
    output.write_bytes(b"")

    data = _make_data(str(output))
    logger = RecordingLogger()
    engine, task = _make_engine(data, logger)

    data.model.start()  # RUNNING 상태로 진입
    data.threads_progress = [0] * 4
    data.remaining_ranges = []

    mod = _engine_module()
    monkeypatch.setattr(
        mod, "get_thread_session", lambda: FakeSession(FakeResponse(chunks or []), exception)
    )
    monkeypatch.setattr(engine, "_now", TickingClock(clock_step))
    return engine, data, logger


def test_slow_part_restarts_when_the_recent_window_is_slow(tmp_path, monkeypatch) -> None:
    """응답 시작 뒤 3초가 지났고 최근 3초의 속도가 100 KB/s 미만이면 파트를 중단·재큐잉한다 (#347)."""
    chunks = [b"x" * 8192] * 10  # 시계 읽기마다 1초 → 청크당 2초, 4 KB/s로 항상 저속
    engine, data, logger = _prepare_running_engine(
        tmp_path, monkeypatch, chunks=chunks, clock_step=1.0
    )
    # 다른 연결 셋은 빠르다 — 이 연결만 느려야 끊는다 (#347 재시작 이득 판정)
    monkeypatch.setattr(engine, "_peer_speeds", lambda part_num, now: [800.0, 900.0, 1000.0])

    returned = engine._download_part(0, 40 * MB - 1, 0, 40 * MB)

    assert returned == 0
    assert data.restart_threads == 1
    assert data.remaining_ranges == [(0, 40 * MB - 1)]  # 같은 구간 재큐잉
    assert data.threads_progress[0] == 0  # 진행 바이트 롤백
    assert data.completed_threads == 0
    assert any("slow" in w for w in logger.warnings)


def test_fast_part_completes_and_accumulates_progress(tmp_path, monkeypatch) -> None:
    """정상 속도면 파트를 완주하고 완료 카운터·누적 진행에 반영한다."""
    part_size = 3 * 8192
    chunks = [b"x" * 8192] * 3
    engine, data, logger = _prepare_running_engine(
        tmp_path, monkeypatch, chunks=chunks, clock_step=1e-6
    )

    returned = engine._download_part(0, part_size - 1, 0, part_size)

    assert returned == 0
    assert data.completed_threads == 1
    assert data.completed_progress == part_size
    assert data.restart_threads == 0
    assert data.remaining_ranges == []
    assert logger.thread_completes == [(0, part_size)]


def test_request_exception_requeues_range_as_failed(tmp_path, monkeypatch) -> None:
    """요청 예외 시 실패 카운터를 올리고 같은 구간을 재큐잉한다."""
    engine, data, logger = _prepare_running_engine(
        tmp_path, monkeypatch, exception=requests.ConnectionError("boom")
    )

    returned = engine._download_part(0, MB - 1, 0, MB)

    assert returned == 0
    assert data.failed_threads == 1
    assert data.remaining_ranges == [(0, MB - 1)]
    assert data.threads_progress[0] == 0
    assert len(logger.errors) == 1


# ================================================================ 파트 이어받기 (#78)


class ResumeResponse(FakeResponse):
    """status_code를 가진 스트리밍 응답 — 이어받기(206) 검증용."""

    def __init__(self, chunks, status_code=206) -> None:
        super().__init__(chunks)
        self.status_code = status_code

    def close(self) -> None:
        pass


class RecordingSession:
    """요청별 Range 헤더를 기록하고 준비된 응답을 순서대로 돌려준다 (#78)."""

    def __init__(self, responses) -> None:
        self._responses = list(responses)
        self.range_headers: list[str] = []

    def get(self, url, headers=None, **kwargs) -> FakeResponse:
        self.range_headers.append(headers["Range"])
        return self._responses.pop(0)


CHUNK = 8192
PART_END = 3 * CHUNK - 1  # 3청크짜리 파트 (0 ~ 24575)


def _prepare_resume_engine(
    tmp_path, monkeypatch, responses, prewritten: bytes = b""
) -> tuple["FileDownloader", DownloadData, RecordingLogger, RecordingSession, Path]:
    """이어받기 시나리오용 엔진 — 산출물 선기록과 응답 시퀀스를 주입한다."""
    output = tmp_path / "part.bin"
    output.write_bytes(prewritten)

    data = _make_data(str(output))
    logger = RecordingLogger()
    engine, _task = _make_engine(data, logger)

    data.model.start()
    data.threads_progress = [0] * 4
    data.remaining_ranges = []

    mod = _engine_module()
    session = RecordingSession(responses)
    monkeypatch.setattr(mod, "get_thread_session", lambda: session)
    monkeypatch.setattr(engine, "_now", TickingClock(1e-6))  # 판정 창에 닿지 않는다
    return engine, data, logger, session, output


def test_requeued_part_resumes_with_range(tmp_path, monkeypatch) -> None:
    """재큐잉된 파트는 이미 받은 바이트 뒤에서 Range로 이어받는다 (#78).

    완료 시 누적 진행은 이어받은 바이트를 포함한 파트 전체여야 한다.
    """
    engine, data, logger, session, output = _prepare_resume_engine(
        tmp_path,
        monkeypatch,
        responses=[ResumeResponse([b"y" * CHUNK], status_code=206)],
        prewritten=b"x" * (2 * CHUNK),  # 앞선 시도가 2청크를 받아 둔 상태
    )
    engine._record_partial(0, PART_END, 2 * CHUNK)

    returned = engine._download_part(0, PART_END, 0, 3 * CHUNK)

    assert returned == 0
    assert session.range_headers == [f"bytes={2 * CHUNK}-{PART_END}"]  # 이어받기 요청
    assert logger.part_resumes == [(0, 2 * CHUNK, 3 * CHUNK)]  # 발생 사실·오프셋 로그 (#78)
    assert data.completed_threads == 1
    assert data.completed_progress == 3 * CHUNK  # 이어받은 바이트 포함 전체
    assert logger.thread_completes == [(0, 3 * CHUNK)]
    assert output.read_bytes() == b"x" * (2 * CHUNK) + b"y" * CHUNK  # 기존 바이트 보존
    assert (0, PART_END) not in engine._part_progress  # 완료 후 기록 정리


def test_resume_rejected_falls_back_to_full_retry(tmp_path, monkeypatch) -> None:
    """완료 조건: 서버가 이어받기 Range를 존중하지 않으면(200) 전체 재시도로 폴백한다."""
    engine, data, logger, session, output = _prepare_resume_engine(
        tmp_path,
        monkeypatch,
        responses=[
            ResumeResponse([], status_code=200),  # 이어받기 거부 — 전체 응답
            ResumeResponse([b"z" * CHUNK] * 3, status_code=200),  # 처음부터 전체 파트
        ],
        prewritten=b"x" * (2 * CHUNK),
    )
    engine._record_partial(0, PART_END, 2 * CHUNK)

    returned = engine._download_part(0, PART_END, 0, 3 * CHUNK)

    assert returned == 0
    assert session.range_headers == [
        f"bytes={2 * CHUNK}-{PART_END}",  # 이어받기 시도
        f"bytes=0-{PART_END}",  # 거부 후 파트 처음부터
    ]
    assert any("resume rejected" in w for w in logger.warnings)
    assert data.completed_progress == 3 * CHUNK
    assert output.read_bytes() == b"z" * (3 * CHUNK)  # 전체를 새로 받았다


def test_resume_integrity_mismatch_restarts_from_start(tmp_path, monkeypatch) -> None:
    """완료 조건: 기록된 오프셋만큼 파일이 자라 있지 않으면 처음부터 받는다."""
    engine, data, logger, session, output = _prepare_resume_engine(
        tmp_path,
        monkeypatch,
        responses=[ResumeResponse([b"z" * CHUNK] * 3, status_code=206)],
        prewritten=b"",  # 기록(2청크)과 달리 파일이 비어 있다 — 쓰기 유실 상황
    )
    engine._record_partial(0, PART_END, 2 * CHUNK)

    returned = engine._download_part(0, PART_END, 0, 3 * CHUNK)

    assert returned == 0
    assert session.range_headers == [f"bytes=0-{PART_END}"]  # 이어받기 시도 없음
    assert logger.part_resumes == []  # 이어받기 로그도 없다 — 처음부터 받았다는 뜻
    assert (0, PART_END) not in engine._part_progress  # 무결성 실패 기록은 폐기된다
    assert data.completed_progress == 3 * CHUNK
    assert output.read_bytes() == b"z" * (3 * CHUNK)


def test_slow_requeue_records_partial_progress(tmp_path, monkeypatch) -> None:
    """저속 재큐잉 시 받아 쓴 바이트가 기록된다 — 다음 시도의 이어받기 근거 (#78).

    저속 판정 규칙의 박제는 test_slow_part_restarts_when_the_recent_window_is_slow가 맡는다.
    """
    chunks = [b"x" * CHUNK] * 10  # 시계 읽기마다 1초 → 청크당 2초, 항상 저속
    engine, data, logger = _prepare_running_engine(
        tmp_path, monkeypatch, chunks=chunks, clock_step=1.0
    )
    # 다른 연결 셋은 빠르다 — 이 연결만 느려야 끊는다 (#347 재시작 이득 판정)
    monkeypatch.setattr(engine, "_peer_speeds", lambda part_num, now: [800.0, 900.0, 1000.0])

    engine._download_part(0, 40 * MB - 1, 0, 40 * MB)

    # 둘째 청크에서 경과 3초(시작 1번 + 청크마다 2번 읽는다)에 닿아 판정이 난다 —
    # 그때까지 받은 바이트가 기록된다
    assert engine._part_progress[(0, 40 * MB - 1)] == 2 * CHUNK
