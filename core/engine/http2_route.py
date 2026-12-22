"""다운로드 한 번의 세그먼트 요청을 HTTP/2 풀로 보내고, 안 되면 HTTP/1.1로 넘긴다 (#867).

엔진(``core/engine/base.py``)이 작업자를 돌리는 동안만 ``segment_route()``를 연다. 작업자는
``transport.watching(route)`` 안에서 돌아 ``get_thread_session()``이 이 전송을 돌려준다. 준비 단계의
요청(크기 조회 · 플레이리스트 · 초기화 세그먼트)은 작업자 밖이라 지금처럼 스레드별 전송으로 간다.

기본은 꺼짐이다. 환경 변수 ``CVDV2_HTTP2=1``로 켠다. 꺼져 있으면 풀을 만들지 않는다.

남은 요청을 스레드별 전송(HTTP/1.1)으로 넘기는 때:

- 서버가 HTTP/2를 하지 않는다 — 풀이 판정한다
- 바이트를 받던 연결이 ``MAX_ANSWERED_STALLS``번 멎어 연결을 바꿨다
- 풀이 내부 예외로 끝났다
- HTTP/2 연결이 바이트를 한 번도 주지 않은 채 멎었거나, 연결 오류만 이어진다 (#869) — 회선이 끊긴
  것인지 HTTP/2만 막힌 것인지 구별할 수 없어, 회선 끊김으로 끝내기 전에 HTTP/1.1로 물어본다

넘긴 뒤에는 그 다운로드가 끝날 때까지 돌아가지 않는다. 다음 다운로드는 다시 HTTP/2로 시작한다. 끊긴
요청은 엔진의 멎음 재요청 경로를 타므로 다운로드가 실패하지 않고, 받아 둔 조각도 그대로 쓴다.
"""

import logging
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Protocol

from core.engine.multiplex import (
    STALL_SECONDS,
    VERDICT_H1,
    CurlMultiplexPool,
    http2_supported,
)
from core.engine.retry import LINK_ERRORS
from core.engine.transport import (
    CANCEL_BROKEN,
    REQUESTS_TRANSPORT,
    TRANSPORT_ENV,
    LinkDownError,
    TransferCancelled,
    TransportResponse,
    own_transport,
)
from core.models.download_state import DownloadState

logger = logging.getLogger(__name__)

HTTP2_ENV = "CVDV2_HTTP2"  # "1"이면 세그먼트를 HTTP/2로 받는다 — 받기를 시작할 때 읽는다

# 받던 연결이 이 횟수만큼 멎으면 HTTP/1.1로 넘긴다. 한두 번은 회선이 잠깐 끊긴 것일 수 있다. 멎음 한
# 번이 10초(multiplex.STALL_SECONDS)라 세 번이면 30초를 잃는다 — 더 기다리지 않는다.
# 바이트를 한 번도 못 받은 연결은 여기 세지 않고 한 번 멎으면 넘긴다(#869). 10초에 넘겨야 엔진의 회선
# 끊김 판정(30초) 안에서 HTTP/1.1을 시도할 시간이 남아, 회선이 정말 끊겼을 때의 판정이 늦어지지 않는다
MAX_ANSWERED_STALLS = 3

# 연결 오류만 이어질 때는 회선 끊김 판정 시간의 이 비율이 지나면 넘긴다(#869) — 잠깐의 오류로 넘기지
# 않고, 남은 절반 동안 HTTP/1.1로 다시 요청한다
_FAILING_SHARE = 0.5


class _HasState(Protocol):
    @property
    def state(self) -> DownloadState: ...


class SegmentRoute:
    """풀을 먼저 쓰고, 풀을 쓸 수 없게 되면 부른 스레드의 전송으로 보내는 ``Transport``."""

    def __init__(self, pool: CurlMultiplexPool) -> None:
        self._pool = pool
        self._pool.stall_limit = MAX_ANSWERED_STALLS
        self._pool.retire_unanswered = True
        # 판정 시각을 더 늦출 일이 없다 — 넘기며 이미 한 번 정했거나 HTTP/1.1로 받았다
        self._retry_settled = False
        self._http1_tried = False  # HTTP/1.1 요청이 한 번 끝났다 — 응답을 받았든 실패했든
        # 이 시각(엔진 시계)까지는 HTTP/1.1 요청이 한 번 끝나기를 기다린다 — 답이 없어 넘길 때 정한다
        self._http1_deadline: float | None = None

    def switch_reason(self) -> str | None:
        """남은 요청을 HTTP/1.1로 보내는 까닭. HTTP/2로 받고 있으면 None."""
        if self._pool.broken:
            return "pool failed"
        if self._pool.unanswered:
            return "no answer over HTTP/2"
        if self._pool.retired:
            return f"connection stalled {self._pool.answered_stalls} times"
        if self._pool.verdict == VERDICT_H1:
            return "server answered HTTP/1.1"
        return None

    def grants_retry(self) -> bool:
        """멎음 · 풀 예외로 막 넘겼으면 한 번만 참 — 엔진이 회선 끊김 판정의 시간을 다시 센다.

        세 번째 멎음은 회선 끊김 판정(30초)과 거의 같은 때 온다. 다시 세지 않으면 HTTP/1.1로 한 번도
        요청하지 않고 다운로드가 실패한다. HTTP/1.1 응답을 받은 뒤에는 거짓이다 — 그 뒤의 멎음은
        회선이 끊긴 것이라 판정을 늦추지 않는다. 풀이 직접 받았거나 안에서 넘겨 받은 HTTP/1.1 응답은
        풀의 판정으로 안다. 엔진의 락 안에서 부른다.
        """
        if self._retry_settled or self._pool.verdict == VERDICT_H1:
            return False
        if not self._pool.broken and (self._pool.unanswered or not self._pool.retired):
            return False
        self._retry_settled = True
        return True

    def settle_failure(
        self,
        exc: BaseException,
        now: float,
        received_at: float | None,
        limits: tuple[float, float, float],
    ) -> float | None:
        """요청 하나가 실패했을 때 HTTP/1.1로 넘길지 보고, 회선 끊김 판정을 셀 시각을 돌려준다 (#869).

        답이 없어 넘겼으면 시각을 바꾸지 않고 ``awaits_http1``의 기한을 한 번 정한다. 엔진의 락
        안에서, 중지로 끊긴 요청이 아닐 때 부른다.

        Args:
            exc: 작업자가 만난 예외
            now: 엔진 시계의 지금(초) — 일시정지한 시간을 뺀 값
            received_at: 마지막으로 본문을 받은 시각(같은 시계)
            limits: 엔진의 시간(초) 셋 — 모두 연결 오류일 때의 회선 끊김 판정, 멎음 · 회선 끊김이
                섞였을 때의 판정, 멎은 요청 하나를 취소하는 시간
        """
        if self.grants_retry():
            return now
        if self._retry_settled or self._pool.verdict == VERDICT_H1 or received_at is None:
            return received_at
        all_failed, stalled_lost, stall_cancel = limits
        stalled = isinstance(exc, TransferCancelled)
        limit = stalled_lost if stalled or isinstance(exc, LinkDownError) else all_failed
        if (
            not stalled
            and isinstance(exc, LINK_ERRORS)
            and now - received_at >= limit * _FAILING_SHARE
        ):
            self._pool.unanswered = True
        if not self._pool.unanswered:
            return received_at
        self._retry_settled = True
        self._http1_deadline = now + stall_cancel
        return received_at

    def awaits_http1(self, now: float) -> bool:
        """답이 없어 넘긴 뒤 HTTP/1.1 요청이 아직 한 번도 끝나지 않았는가 (#869).

        참이면 엔진이 회선 끊김으로 끝내지 않는다. 다시 요청하기 전의 대기(최대 4초) 동안 다른 작업자가
        실패해도 HTTP/1.1로 물어보기 전에 끝나지 않는다. 멎은 요청 하나를 취소하는 시간이 지나면 요청이
        나가지 않았어도 거짓이다 — 판정이 끝없이 미뤄지지 않는다. 엔진의 락 안에서 부른다.
        """
        deadline = self._http1_deadline
        return deadline is not None and not self._http1_tried and now < deadline

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        timeout: float | None = None,
    ) -> TransportResponse:
        """GET을 보낸다 — ``Transport.get``과 같다.

        응답을 돌려주기 전에 풀이 예외로 끝나거나 요청을 거절하면 곧바로 스레드별 전송으로 다시 보낸다.
        """
        if self.switch_reason() is None:
            try:
                return self._pool.get(url, headers=headers, stream=stream, timeout=timeout)
            except TransferCancelled as exc:
                if exc.reason != CANCEL_BROKEN:
                    raise
        try:
            response = own_transport().get(url, headers=headers, stream=stream, timeout=timeout)
        finally:
            self._http1_tried = True
        self._retry_settled = True
        return response

    def head(self, url: str, *, timeout: float | None = None) -> TransportResponse:
        """HEAD를 보낸다 — 세그먼트 요청이 아니므로 스레드별 전송으로 보낸다."""
        return own_transport().head(url, timeout=timeout)

    def close(self) -> None:
        """풀을 닫는다. 작업자가 모두 끝난 뒤에 부른다."""
        self._pool.close()

    def summary(self) -> str:
        """다운로드 끝 요약 한 줄 — 주소는 넣지 않는다."""
        return (
            f"HTTP/2 - Protocol: {self._pool.protocol or 'unknown'}"
            f" - Reconnects: {self._pool.replacements}"
            f" - Longest stall: {self._pool.longest_stall:.2f}s"
            f" - Switched to HTTP/1.1: {self.switch_reason() or 'no'}"
        )


def http2_enabled() -> bool:
    """HTTP/2로 받도록 켰는지. requests 전송을 고르면 켜도 쓰지 않는다 — HTTP/2를 하지 못한다."""
    if os.environ.get(TRANSPORT_ENV, "").strip().lower() == REQUESTS_TRANSPORT:
        return False
    return os.environ.get(HTTP2_ENV, "").strip() == "1"


def _open(model: _HasState) -> SegmentRoute | None:
    if not http2_enabled():
        return None
    if not http2_supported():
        logger.warning("HTTP/2: this pycurl cannot multiplex — per-thread connections")
        return None
    try:
        pool = CurlMultiplexPool(
            stall_seconds=STALL_SECONDS, on_hold=lambda: model.state == DownloadState.PAUSED
        )
    except Exception:
        # 풀은 선택 기능이다 — 만들지 못해도 다운로드는 지금 전송으로 받는다
        logger.exception("HTTP/2: pool could not start — per-thread connections")
        return None
    return SegmentRoute(pool)


@contextmanager
def segment_route(
    model: _HasState, log: Callable[[str, str], None]
) -> Iterator[SegmentRoute | None]:
    """작업자를 돌리는 동안 쓸 HTTP/2 전송을 연다. 껐거나 쓸 수 없으면 None을 넘긴다.

    작업자가 모두 끝난 뒤에 나가야 한다 — 나가면서 풀을 닫고 다운로드 로그에 요약 한 줄을 남긴다.

    Args:
        model: 다운로드 상태를 읽을 모델 — 일시정지 동안은 연결 멎음으로 세지 않는다
        log: 다운로드 로거의 메서드 이름과 글을 받아 남기는 함수
    """
    route = _open(model)
    try:
        yield route
    finally:
        if route is not None:
            route.close()
            log("info", route.summary())
