"""완료 콜백 등록과 엔진 락 — 등록할 때 이미 끝난 future의 콜백이 락을 잡을 수 있는지 잰다 (#716).

이미 끝난 future에 ``add_done_callback``을 부르면 콜백이 부른 스레드에서 바로 돈다. 엔진의 완료
콜백은 재진입할 수 없는 ``engine.lock``을 잡으므로, 락을 쥔 채 등록하면 실행 루프가 멈춘다 (#147).
"""

from concurrent.futures import Future
from typing import Any, Self

import core.engine.base as base_module
from tests.core.sources import test_m3u8_downloader_run as m3u8_run

_RUN_LIMIT = 10.0  # 실행 스레드가 끝나기를 기다리는 상한(초) — 정상이면 1초 안에 끝난다


class _FinishedFutureExecutor:
    """``ThreadPoolExecutor`` 대역 — 일을 돌리지 않고, 예외로 이미 끝난 future를 돌려준다."""

    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.submitted = 0  # submit을 부른 횟수

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def submit(self, *_args: Any, **_kwargs: Any) -> Future:
        self.submitted += 1
        future: Future = Future()
        future.set_exception(self._error)
        return future


def test_run_ends_when_the_future_is_finished_before_registration(tmp_path, monkeypatch) -> None:
    """완료 콜백을 등록할 때 future가 이미 끝나 있으면 실행 루프가 멈추지 않고 실패로 끝나야 한다.

    submit -> OSError로 끝난 future
    -> run()이 상한 안에 끝남, 실패 통지 1번(그 OSError)
    """
    engine, data, _logger, _output, finished, failures, _merge = m3u8_run._make_engine(
        tmp_path, monkeypatch
    )
    error = OSError("이미 끝난 작업의 오류")
    executor = _FinishedFutureExecutor(error)
    monkeypatch.setattr(base_module, "ThreadPoolExecutor", lambda *_args, **_kwargs: executor)

    data.model.start()
    thread = m3u8_run._run_in_thread(engine)
    thread.join(_RUN_LIMIT)
    stuck = thread.is_alive()
    if stuck and engine.lock.locked():
        engine.lock.release()  # 교착한 실행 스레드를 풀어 다음 테스트까지 남지 않게 한다
        thread.join(_RUN_LIMIT)

    assert executor.submitted >= 1, "가짜 실행기를 거치지 않았다"
    assert not stuck, "실행 루프가 끝나지 않았다 — 락을 쥔 채 완료 콜백을 등록했는지 확인할 것"
    assert failures == [error]
    assert not finished.is_set()
