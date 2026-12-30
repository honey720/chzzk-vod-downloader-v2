"""DownloadService 오케스트레이션 규칙 검증 (#75).

실제 다운로더 엔진 대신 페이크 엔진을 주입(monkeypatch)해 서비스의
오케스트레이션 — 다운로더 선택, 큐잉·동시 실행 수 제한, 상태 전이,
콜백 중계, resolver 주입 — 만 검증한다. 엔진 자체의 규칙은
test_file_downloader_*·test_m3u8_downloader_*가 박제한다.
"""

import gc
import threading
import time
import weakref
from collections.abc import Callable

import pytest

import core.services.download_service as download_service_module
from core.models.content import Content, ContentType
from core.models.download_state import DownloadState
from core.services.download_service import DownloadService

WAIT = 5.0  # 스레드 동기화 대기 상한(초) — 초과는 테스트 실패


class FakeEngine:
    """엔진 계약(생성자 시그니처·run·emit_progress)만 흉내 내는 페이크.

    release Event가 set될 때까지 run()이 블로킹해 동시 실행 검증을 가능하게 한다.
    """

    def __init__(
        self,
        data,
        logger,
        on_progress=None,
        on_finished=None,
        on_failed=None,
        on_merge_start=None,
        **_,
    ) -> None:
        self.data = data
        self.logger = logger
        self.on_progress = on_progress
        self.on_finished = on_finished
        self.on_failed = on_failed
        self.on_merge_start = on_merge_start
        self.key_resolver = None
        self.started = threading.Event()
        self.release = threading.Event()
        self.fail_with: BaseException | None = None
        self.final_progress_calls = 0

    def run(self) -> None:
        self.started.set()
        assert self.release.wait(WAIT), "테스트가 release를 set하지 않았다"
        if self.fail_with is not None:
            self.on_failed(self.fail_with)
        else:
            self.on_finished()

    def emit_progress(self) -> None:
        self.final_progress_calls += 1

    def report_resume_point(self) -> None:
        """기록을 만들지 않는 다운로더의 기본 동작 — 알리지 않는다 (#190)."""

    def set_on_resume_point(self, callback) -> None:
        """BaseDownloader의 이어받기 기록 콜백 등록을 흉내 낸다 (#190)."""
        self.on_resume_point = callback

    def set_key_resolver(self, resolver) -> None:
        """BaseDownloader의 키 리졸버 주입 계약을 흉내 낸다 (#57)."""
        self.key_resolver = resolver


class FakeEngineFactory:
    """서비스 모듈의 엔진 심볼을 대체해 생성된 페이크 엔진을 수집한다.

    #82 이후 서비스는 BaseDownloader 계약(supports/run_thread_name/
    requires_base_url_resolution)만 참조하므로 그 계약을 함께 흉내 낸다.
    """

    def __init__(
        self,
        supported: set[ContentType],
        requires_base_url_resolution: bool = False,
        requires_key_resolution: bool = False,
        run_thread_name: str = "DownloadThread",
    ) -> None:
        self.supported = supported
        self.requires_base_url_resolution = requires_base_url_resolution
        self.requires_key_resolution = requires_key_resolution
        self.run_thread_name = run_thread_name
        self.instances: list[FakeEngine] = []
        self.created = threading.Event()

    def supports(self, content: Content) -> bool:
        return content.content_type in self.supported

    def __call__(self, **kwargs) -> FakeEngine:
        engine = FakeEngine(**kwargs)
        self.instances.append(engine)
        self.created.set()
        return engine


class RecordingLogger:
    """호출된 로그 메서드 이름을 기록하는 DownloadLogger 호환 페이크."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name) -> Callable[..., None]:
        def record(*args, **kwargs) -> None:
            self.calls.append(name)

        return record


def _make_content(content_type: ContentType = ContentType.CHZZK_VIDEO) -> Content:
    return Content(
        content_type=content_type,
        url="https://chzzk.naver.com/video/1",
        output_path="out.mp4",
        resolution=720,
        base_url="https://cdn.example/video.mp4",
    )


@pytest.fixture
def file_factory(monkeypatch) -> FakeEngineFactory:
    factory = FakeEngineFactory({ContentType.CHZZK_VIDEO, ContentType.CHZZK_CLIP})
    monkeypatch.setattr(download_service_module, "FileDownloader", factory)
    return factory


@pytest.fixture
def m3u8_factory(monkeypatch) -> FakeEngineFactory:
    factory = FakeEngineFactory(
        {ContentType.CHZZK_VIDEO_M3U8},
        requires_base_url_resolution=True,
        run_thread_name="DownloadM3U8Thread",
    )
    monkeypatch.setattr(download_service_module, "M3U8Downloader", factory)
    return factory


def _finish(engine: FakeEngine) -> None:
    """페이크 엔진을 정상 완료 경로로 종료시킨다."""
    engine.release.set()


def _wait_until(predicate, timeout: float = WAIT) -> bool:
    """조건이 참이 될 때까지 폴링한다 (상한 초과 시 False)."""
    deadline = time.time() + timeout
    while not predicate():
        if time.time() > deadline:
            return False
        time.sleep(0.01)
    return True


class TestAbandon:
    """갇힌 핸들의 슬롯 방출 (#137 — #136 부수 발견 ②).

    파일 I/O에 갇힌 엔진 스레드는 중단시킬 수 없으므로(#136 조사), abandon은
    스레드를 남긴 채 동시 실행 슬롯만 되돌린다. 갇힌 워커는 release를 늦게
    set하는 페이크 엔진으로 흉내 낸다.
    """

    def test_abandon_active_handle_releases_slot_for_next(self, file_factory) -> None:
        """활성 핸들을 방출하면 대기 중이던 다음 건이 시작된다 (max_concurrent=1)."""
        service = DownloadService()
        first = service.submit(_make_content())
        assert file_factory.created.wait(WAIT)
        assert file_factory.instances[0].started.wait(WAIT)  # 첫 건이 슬롯 점유 (갇힘 흉내)
        second = service.submit(_make_content())
        assert service.pending_count == 1  # 슬롯이 없어 대기

        service.abandon(first)

        # 두 번째 엔진이 생성·시작된다 — 갇힌 첫 건이 더는 시작을 막지 않는다
        assert _wait_until(lambda: len(file_factory.instances) == 2)
        assert file_factory.instances[1].started.wait(WAIT)

        # 갇혔던 첫 워커가 나중에 깨어나는 상황 — finally의 discard는 멱등이라 무해
        _finish(file_factory.instances[0])
        _finish(file_factory.instances[1])
        assert first.wait(WAIT)
        assert second.wait(WAIT)
        assert _wait_until(lambda: service.active_count == 0)

    def test_abandon_pending_handle_removes_from_queue(self, file_factory) -> None:
        """대기 중 핸들의 방출은 큐에서 제거한다 — 시작되지 않는다."""
        service = DownloadService()
        first = service.submit(_make_content())
        assert file_factory.created.wait(WAIT)
        assert file_factory.instances[0].started.wait(WAIT)
        second = service.submit(_make_content())
        assert service.pending_count == 1

        service.abandon(second)

        assert service.pending_count == 0
        _finish(file_factory.instances[0])
        assert first.wait(WAIT)
        assert len(file_factory.instances) == 1  # 두 번째 엔진은 생성되지 않았다

    def test_abandon_reports_whether_it_took_the_handle_out_of_the_queue(
        self, file_factory
    ) -> None:
        """abandon은 대기 중 핸들이면 True, 실행 중 핸들이면 False를 돌려줘야 한다 (#812).

        max_concurrent=1, 첫 건 실행 중 · 둘째 건 대기 -> abandon(둘째) is True, abandon(첫째) is False
        """
        service = DownloadService()
        first = service.submit(_make_content())
        assert file_factory.created.wait(WAIT)
        assert file_factory.instances[0].started.wait(WAIT)
        second = service.submit(_make_content())

        assert service.abandon(second) is True
        assert service.abandon(first) is False
        _finish(file_factory.instances[0])
        assert first.wait(WAIT)


class TestDownloaderSelection:
    """컨텐츠 타입 → 다운로더 선택 규칙."""

    @pytest.mark.parametrize("content_type", [ContentType.CHZZK_VIDEO, ContentType.CHZZK_CLIP])
    def test_video_and_clip_use_file_downloader(self, file_factory, content_type) -> None:
        service = DownloadService()
        handle = service.submit(_make_content(content_type))
        assert file_factory.created.wait(WAIT)
        _finish(file_factory.instances[0])
        assert handle.wait(WAIT)

    def test_m3u8_uses_m3u8_downloader_and_resolver(self, m3u8_factory) -> None:
        """m3u8은 시작 시점에 resolver로 base_url을 해석한 뒤 엔진을 실행한다."""
        resolved: list[Content] = []

        def resolver(content: Content) -> str:
            resolved.append(content)
            return "https://cdn.example/playlist.m3u8"

        service = DownloadService(base_url_resolver=resolver)
        content = _make_content(ContentType.CHZZK_VIDEO_M3U8)
        content.base_url = None
        handle = service.submit(content)

        assert m3u8_factory.created.wait(WAIT)
        engine = m3u8_factory.instances[0]
        assert engine.started.wait(WAIT)
        # 해석 결과가 엔진 공유 데이터(base_url)에 반영된 뒤 run이 시작된다
        assert handle.data.base_url == "https://cdn.example/playlist.m3u8"
        assert resolved == [content]
        _finish(engine)
        assert handle.wait(WAIT)

    def test_m3u8_without_resolver_fails(self, m3u8_factory) -> None:
        """resolver 미주입 상태의 m3u8 제출은 실패 콜백으로 통지된다 (엔진 미실행)."""
        failures: list[BaseException] = []
        recording = RecordingLogger()
        service = DownloadService()
        content = _make_content(ContentType.CHZZK_VIDEO_M3U8)
        handle = service.submit(content, task_logger=recording, on_failed=failures.append)

        assert handle.wait(WAIT)
        assert len(failures) == 1
        assert not m3u8_factory.instances[0].started.is_set()
        # 구 어댑터와 동일한 실패 로깅·로그 마감
        assert "log_exception" in recording.calls
        assert "save_and_close" in recording.calls

    def test_resolver_failure_notifies_failed(self, m3u8_factory) -> None:
        """resolver가 던진 예외는 실패 콜백으로 그대로 전달된다."""
        boom = RuntimeError("resolve 실패")
        failures: list[BaseException] = []

        def resolver(content: Content) -> str:
            raise boom

        service = DownloadService(base_url_resolver=resolver)
        handle = service.submit(
            _make_content(ContentType.CHZZK_VIDEO_M3U8), on_failed=failures.append
        )
        assert handle.wait(WAIT)
        assert failures == [boom]

    def test_hls_aes_uses_aes_downloader_and_injects_key_resolver(self, monkeypatch) -> None:
        """암호화 VOD는 AES 다운로더가 선택되고 키 리졸버가 주입돼야 한다 (#57)."""
        factory = FakeEngineFactory(
            {ContentType.CHZZK_VIDEO_HLS_AES},
            requires_key_resolution=True,
            run_thread_name="DownloadHlsAesThread",
        )
        monkeypatch.setattr(download_service_module, "HlsAesDownloader", factory)

        def key_resolver(content, key_uri) -> bytes:
            return bytes(16)

        service = DownloadService(key_resolver=key_resolver)
        handle = service.submit(_make_content(ContentType.CHZZK_VIDEO_HLS_AES))

        assert factory.created.wait(WAIT)
        engine = factory.instances[0]
        assert engine.started.wait(WAIT)
        # 키 취득은 엔진의 prepare()가 수행하므로 여기서는 주입만 확인한다
        assert engine.key_resolver is key_resolver
        _finish(engine)
        assert handle.wait(WAIT)

    def test_real_hls_aes_downloader_declares_key_resolution(self) -> None:
        """실제 다운로더가 키 리졸버 주입 계약을 선언한다 — 서비스 배선의 근거."""
        from core.sources.hls_aes_downloader import HlsAesDownloader

        assert HlsAesDownloader.supports(_make_content(ContentType.CHZZK_VIDEO_HLS_AES)) is True
        assert HlsAesDownloader.requires_key_resolution is True

    def test_unsupported_type_raises(self, file_factory) -> None:
        with pytest.raises(ValueError):
            DownloadService().submit(_make_content(ContentType.CHZZK_LIVE))

    @pytest.mark.parametrize(
        ("content_type", "file_ok", "m3u8_ok"),
        [
            (ContentType.CHZZK_VIDEO, True, False),
            (ContentType.CHZZK_CLIP, True, False),
            (ContentType.CHZZK_VIDEO_M3U8, False, True),
            (ContentType.CHZZK_LIVE, False, False),
        ],
    )
    def test_real_downloader_supports_matrix(self, content_type, file_ok, m3u8_ok) -> None:
        """실제 다운로더의 supports() 판정 매트릭스 (#82) — 서비스 선택 규칙의 근거."""
        from core.sources.file_downloader import FileDownloader
        from core.sources.m3u8_downloader import M3U8Downloader

        content = _make_content(content_type)
        assert FileDownloader.supports(content) is file_ok
        assert M3U8Downloader.supports(content) is m3u8_ok

    def test_mismatched_data_raises(self, file_factory) -> None:
        from core.models.download_data import DownloadData

        content = _make_content()
        other = DownloadData.from_content(_make_content())
        with pytest.raises(ValueError):
            DownloadService().submit(content, data=other)


class TestConcurrencyAndQueue:
    """동시 실행 수 제한과 큐잉."""

    def test_default_limit_is_one_and_queues(self, file_factory) -> None:
        """기본값(1)에서는 두 번째 제출이 첫 건 완료까지 대기한다 — 현행 GUI와 동일."""
        service = DownloadService()
        h1 = service.submit(_make_content())
        h2 = service.submit(_make_content())

        assert file_factory.created.wait(WAIT)
        assert file_factory.instances[0].started.wait(WAIT)
        # 첫 건이 실행 중인 동안 두 번째 엔진은 만들어지지 않는다
        assert len(file_factory.instances) == 1
        assert service.pending_count == 1

        _finish(file_factory.instances[0])
        assert h1.wait(WAIT)
        # 첫 건 종료 후 큐의 다음 건이 시작된다
        assert _wait_for_second(file_factory)
        assert file_factory.instances[1].started.wait(WAIT)
        _finish(file_factory.instances[1])
        assert h2.wait(WAIT)

    def test_limit_two_runs_concurrently(self, file_factory) -> None:
        service = DownloadService(max_concurrent=2)
        h1 = service.submit(_make_content())
        h2 = service.submit(_make_content())

        assert _wait_for_count(file_factory, 2)
        assert file_factory.instances[0].started.wait(WAIT)
        assert file_factory.instances[1].started.wait(WAIT)

        for engine in file_factory.instances:
            _finish(engine)
        assert h1.wait(WAIT) and h2.wait(WAIT)

    def test_invalid_limit_raises(self) -> None:
        with pytest.raises(ValueError):
            DownloadService(max_concurrent=0)

    def test_stop_before_start_skips_engine(self, file_factory) -> None:
        """큐 대기 중 중지된 건은 엔진을 실행하지 않고 종료 처리된다."""
        service = DownloadService()
        h1 = service.submit(_make_content())
        h2 = service.submit(_make_content())
        assert file_factory.instances[0].started.wait(WAIT)

        h2.stop()
        _finish(file_factory.instances[0])
        assert h1.wait(WAIT)
        assert h2.wait(WAIT)
        # 취소된 건의 엔진은 만들어지지 않는다
        assert len(file_factory.instances) == 1


class TestLifecycleAndCallbacks:
    """상태 전이와 콜백 중계."""

    def test_finish_flow(self, file_factory) -> None:
        """완료 시: FINISHED 전이 → 최종 진행 통지 → 완료 콜백 (구 manager.finish 순서)."""
        finished = threading.Event()
        states: list[DownloadState] = []
        service = DownloadService()
        handle = service.submit(
            _make_content(), on_state_change=states.append, on_finished=finished.set
        )

        engine = _first(file_factory)
        assert engine.started.wait(WAIT)
        assert handle.state is DownloadState.RUNNING
        _finish(engine)

        assert finished.wait(WAIT)
        assert handle.wait(WAIT)
        assert handle.state is DownloadState.FINISHED
        assert engine.final_progress_calls == 1
        assert states == [DownloadState.RUNNING, DownloadState.FINISHED]

    def test_stop_before_the_finish_transition_does_not_notify_finished(
        self, file_factory: FakeEngineFactory
    ) -> None:
        """엔진이 완료를 알리기 직전에 중지되면 완료 콜백을 부르지 않아야 한다.

        받는 중 → 중지(WAITING) → 엔진이 완료 콜백을 부름 (#823)
        -> on_finished · on_finished_counters · 최종 진행 통지 0회, 상태 WAITING
        """
        notified: list[str] = []
        service = DownloadService()
        handle = service.submit(
            _make_content(),
            on_finished=lambda: notified.append("finished"),
            on_finished_counters=lambda _counters: notified.append("counters"),
        )
        engine = _first(file_factory)
        assert engine.started.wait(WAIT)

        handle.stop()
        _finish(engine)

        assert handle.wait(WAIT)
        assert notified == []
        assert engine.final_progress_calls == 0
        assert handle.state is DownloadState.WAITING

    def test_pause_reports_a_resume_point(self, file_factory: FakeEngineFactory) -> None:
        """받는 중에 일시정지하면 그때까지의 이어받기 기록을 한 번 알려야 한다 (#190)."""
        records: list[object] = []
        service = DownloadService()
        handle = service.submit(_make_content(), on_resume_point=records.append)
        engine = _first(file_factory)
        assert engine.started.wait(WAIT)
        record = object()
        engine.report_resume_point = lambda: engine.on_resume_point(record)

        handle.pause()
        reported = list(records)
        _finish(engine)

        assert handle.wait(WAIT)
        assert reported == [record]

    def test_pause_before_the_finish_transition_still_notifies_finished(
        self, file_factory: FakeEngineFactory
    ) -> None:
        """엔진이 완료를 알리기 직전에 일시정지되면 완료 콜백을 불러야 한다.

        받는 중 → 일시정지(PAUSED) → 엔진이 완료 콜백을 부름 (#823)
        -> on_finished 1회, 상태 FINISHED
        """
        notified: list[str] = []
        service = DownloadService()
        handle = service.submit(_make_content(), on_finished=lambda: notified.append("finished"))
        engine = _first(file_factory)
        assert engine.started.wait(WAIT)

        handle.pause()
        _finish(engine)

        assert handle.wait(WAIT)
        assert notified == ["finished"]
        assert handle.state is DownloadState.FINISHED

    def test_pre_started_model_is_idempotent(self, file_factory) -> None:
        """호출자(브리지)가 먼저 RUNNING 전이를 마쳐도 실행에 지장이 없다."""
        from core.models.download_data import DownloadData

        content = _make_content()
        data = DownloadData.from_content(content)
        data.model.start()

        service = DownloadService()
        handle = service.submit(content, data=data)
        engine = _first(file_factory)
        assert engine.started.wait(WAIT)
        _finish(engine)
        assert handle.wait(WAIT)
        assert handle.state is DownloadState.FINISHED

    def test_failed_relays_exception_without_transition(self, file_factory) -> None:
        """실패는 예외 객체 그대로 콜백 통지만 한다 — 상태 정리는 어댑터 몫 (구 흐름 보존)."""
        boom = RuntimeError("다운로드 실패")
        failures: list[BaseException] = []
        service = DownloadService()
        handle = service.submit(_make_content(), on_failed=failures.append)

        engine = _first(file_factory)
        assert engine.started.wait(WAIT)
        engine.fail_with = boom
        engine.release.set()

        assert handle.wait(WAIT)
        assert failures == [boom]
        assert handle.state is DownloadState.RUNNING

    def test_progress_callback_relays_events(self, file_factory) -> None:
        """엔진 진행 콜백이 제출 시 등록한 콜백으로 전달된다."""
        from core.models.events import ProgressEvent

        events: list[ProgressEvent] = []
        service = DownloadService()
        handle = service.submit(_make_content(), on_progress=events.append)

        engine = _first(file_factory)
        assert engine.started.wait(WAIT)
        event = ProgressEvent(downloaded_size=10, total_size=100, speed=1.0, active_threads=2)
        engine.on_progress(event)
        _finish(engine)
        assert handle.wait(WAIT)
        assert events == [event]


def _first(factory: FakeEngineFactory) -> FakeEngine:
    assert factory.created.wait(WAIT)
    return factory.instances[0]


def _wait_for_count(factory: FakeEngineFactory, count: int, timeout: float = WAIT) -> bool:
    """팩토리가 count개 이상의 엔진을 만들 때까지 폴링 대기한다."""
    deadline = threading.Event()
    for _ in range(int(timeout / 0.05)):
        if len(factory.instances) >= count:
            return True
        deadline.wait(0.05)
    return len(factory.instances) >= count


def _wait_for_second(factory: FakeEngineFactory) -> bool:
    return _wait_for_count(factory, 2)


class TestHandleOutlivesItsCaller:
    """엔진의 콜백은 핸들을 약하게만 가리킨다 (#309) — 호출한 쪽이 핸들을 버려도 실행 중에는
    서비스(실행 목록과 실행 스레드)가 핸들을 쥐고 있어 알림이 모두 닿아야 한다."""

    @staticmethod
    def _submit_and_drop(service: DownloadService, **callbacks) -> weakref.ref:
        """제출하고 핸들을 버린다 — 약한 참조만 돌려준다."""
        return weakref.ref(service.submit(_make_content(), **callbacks))

    def test_progress_merge_and_finish_arrive_after_the_caller_drops_the_handle(
        self, file_factory
    ) -> None:
        """핸들을 버린 채 돌려도 진행 · 병합 시작 · 완료 알림이 모두 와야 하고, 도는 중 순환 수집을 돌려도 같아야 한다.

        제출한 핸들을 버림 → 엔진이 도는 중 gc.collect() → 엔진이 진행 · 병합 시작을 알리고 끝남
        -> 도는 중 핸들이 살아 있다, 진행 1건 · 병합 시작 1건 · 완료 1건이 온다
        """
        seen: list[str] = []
        finished = threading.Event()
        service = DownloadService()
        handle = self._submit_and_drop(
            service,
            on_progress=lambda event: seen.append(f"progress:{event}"),
            on_merge_start=lambda: seen.append("merge"),
            on_finished=lambda: (seen.append("finished"), finished.set()),
        )
        engine = _first(file_factory)
        assert engine.started.wait(WAIT)

        gc.collect()
        alive_while_running = handle() is not None
        engine.on_progress("event")
        engine.on_merge_start()
        _finish(engine)

        assert finished.wait(WAIT)
        assert alive_while_running
        assert seen == ["progress:event", "merge", "finished"]

    def test_failure_arrives_after_the_caller_drops_the_handle(self, file_factory) -> None:
        """핸들을 버린 채 돌려도 실패 알림이 예외 객체 그대로 와야 한다.

        제출한 핸들을 버림 → gc.collect() → 엔진이 OSError로 실패
        -> on_failed가 그 예외 객체를 받는다
        """
        failures: list[BaseException] = []
        failed = threading.Event()
        service = DownloadService()
        self._submit_and_drop(service, on_failed=lambda exc: (failures.append(exc), failed.set()))
        engine = _first(file_factory)
        assert engine.started.wait(WAIT)
        error = OSError("전송 실패(대역)")

        gc.collect()
        engine.fail_with = error
        _finish(engine)

        assert failed.wait(WAIT)
        assert failures == [error]

    def test_stop_releases_the_slot_and_starts_the_next_after_the_caller_drops_the_handle(
        self, file_factory
    ) -> None:
        """핸들을 버린 채 정지해도 상태 알림이 오고, 서비스가 자리를 비워 기다리던 다음 건을 시작해야 한다.

        동시 실행 1. 첫 건의 핸들을 버림, 둘째 건을 제출(대기) → gc.collect() → 첫 건의 공유 데이터로 정지 → 엔진이 끝남
        -> 첫 건의 상태 알림에 WAITING이 온다, 둘째 건의 엔진이 시작된다
        """
        from core.models.download_data import DownloadData

        states: list[DownloadState] = []
        content = _make_content()
        data = DownloadData.from_content(content)
        service = DownloadService(max_concurrent=1)
        weakref.ref(service.submit(content, data=data, on_state_change=states.append))
        service.submit(_make_content())
        engine = _first(file_factory)
        assert engine.started.wait(WAIT)

        gc.collect()
        data.model.stop()
        _finish(engine)

        assert _wait_for_second(file_factory)
        assert DownloadState.WAITING in states

    def test_service_lets_go_of_the_handle_when_the_run_ends(self, file_factory) -> None:
        """실행이 끝나면 서비스는 핸들을 놓아야 한다 — 순환 수집 없이 사라진다.

        순환 수집기를 끔. 제출한 핸들을 버림 → 엔진이 끝남
        -> 도는 중에는 약한 참조가 살아 있고, 끝난 뒤에는 None이 된다
        """
        finished = threading.Event()
        service = DownloadService()
        gc.collect()
        gc.disable()
        try:
            handle = self._submit_and_drop(service, on_finished=finished.set)
            engine = _first(file_factory)
            assert engine.started.wait(WAIT)
            alive_while_running = handle() is not None
            file_factory.instances.clear()  # 테스트가 든 엔진 참조를 놓는다
            _finish(engine)
            del engine

            assert finished.wait(WAIT)
            assert alive_while_running
            assert _wait_until(lambda: handle() is None)
        finally:
            gc.enable()


class TestUserInteracting:
    """조작 중인지 묻는 값이 엔진을 돌리는 스레드에 걸리는지 (#309)."""

    @pytest.fixture
    def rests(self, monkeypatch) -> list[str]:
        """쉰 스레드의 이름을 담는 리스트 — 쉬는 일을 자지 않고 적기만 하는 대역으로 바꾼다."""
        import core.utils.rest_break as rest_break

        rested: list[str] = []
        monkeypatch.setattr(
            rest_break, "_rest", lambda: rested.append(threading.current_thread().name)
        )
        return rested

    @staticmethod
    def _run_resting(engine) -> None:
        """엔진의 run 대역 — 조각 사이의 틈을 한 번 흉내 내고 끝낸다."""
        from core.utils.rest_break import rest_if_user_interacting

        rest_if_user_interacting()
        engine.started.set()
        engine.on_finished()

    def test_engine_thread_rests_while_the_given_value_says_interacting(
        self, file_factory, monkeypatch, rests
    ) -> None:
        """서비스에 준 값이 조작 중이라고 답하면 엔진을 돌리는 스레드의 틈에서 쉬어야 한다.

        DownloadService(user_interacting=늘 참). 엔진의 run이 틈을 한 번 흉내 냄
        -> 쉰 스레드 == ["DownloadThread"]
        """
        monkeypatch.setattr(FakeEngine, "run", self._run_resting)
        service = DownloadService(user_interacting=lambda: True)

        handle = service.submit(_make_content())

        assert handle.wait(WAIT)
        assert rests == ["DownloadThread"]

    def test_engine_thread_does_not_rest_when_no_value_is_given(
        self, file_factory, monkeypatch, rests
    ) -> None:
        """서비스에 값을 주지 않으면 엔진을 돌리는 스레드는 쉬지 않아야 한다(헤드리스).

        DownloadService(). 엔진의 run이 틈을 한 번 흉내 냄 -> 엔진은 돌았고 쉰 스레드 == []
        """
        monkeypatch.setattr(FakeEngine, "run", self._run_resting)
        service = DownloadService()

        handle = service.submit(_make_content())

        assert handle.wait(WAIT)
        assert _first(file_factory).started.is_set()
        assert rests == []


def test_run_that_ends_without_closing_the_log_has_it_closed_by_the_service(
    monkeypatch, file_factory
) -> None:
    """엔진이 로그를 닫지 않고 끝나면(중단으로 끝난 실행) 서비스가 그 시도의 로그를 닫아야 한다 (#410).

    엔진의 run이 아무 통지 없이 돌아오게 바꿈
    -> 실행이 끝난 뒤 로거가 받은 호출 == ["save_and_close"]
    """
    monkeypatch.setattr(FakeEngine, "run", lambda self: None)
    recording = RecordingLogger()

    handle = DownloadService().submit(_make_content(), task_logger=recording)

    assert handle.wait(WAIT)
    assert recording.calls == ["save_and_close"]


def test_handle_cancelled_while_waiting_has_its_log_closed(file_factory) -> None:
    """대기 중에 취소한 다운로드도 실행되지 않은 채 끝날 때 그 시도의 로그가 닫혀야 한다 (#410).

    max_concurrent=1, 첫 건이 슬롯을 쥔 동안 둘째 건을 제출해 stop() → 첫 건을 끝냄
    -> 둘째 엔진은 만들어지지 않는다, 둘째 로거가 받은 호출 == ["save_and_close"]
    """
    service = DownloadService()
    first = service.submit(_make_content())
    assert file_factory.created.wait(WAIT)
    assert file_factory.instances[0].started.wait(WAIT)
    recording = RecordingLogger()
    second = service.submit(_make_content(), task_logger=recording)
    assert service.pending_count == 1

    second.stop()
    _finish(file_factory.instances[0])

    assert first.wait(WAIT)
    assert second.wait(WAIT)
    assert len(file_factory.instances) == 1
    assert recording.calls == ["save_and_close"]
