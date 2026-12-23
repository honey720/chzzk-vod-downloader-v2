"""HTTP/2 풀의 스트림 하나 — 작업자가 읽는 응답 (#852, #867).

풀(``core/engine/multiplex.py``)이 만들어 돌려준다. libcurl 콜백과 끝남 알림은 풀의 I/O 스레드에서,
받기(``iter_content``)와 닫기는 작업자 스레드에서 불린다. 두 스레드는 응답마다 둔 버퍼와
``threading.Condition``으로만 바이트를 주고받는다.
"""

import threading
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from core.engine.transport import _PUMP_WAIT_SECONDS, CANCEL_STALL, CurlResponse, _request_error

if TYPE_CHECKING:
    import pycurl

    from core.engine.multiplex import CurlMultiplexPool

_JOIN_SECONDS = 2.0  # I/O 스레드가 떼기나 닫기를 끝내기를 기다리는 한도(초)


class MultiplexResponse(CurlResponse):
    """풀의 스트림 하나 — ``TransportResponse`` 모양이다 (#852).

    머리 해석 · 상태 · ``raise_for_status`` · ``text``는 ``CurlResponse``를 그대로 쓴다. 받는 쪽만 다르다:
    libcurl 콜백은 I/O 스레드에서 불려 버퍼에 넣고, 작업자는 ``Condition``을 기다려 꺼낸다. 작업자가
    기다리는 동안만 멎은 시간으로 센다(``TransferWatch``) — ``CurlResponse``와 같다.
    """

    def __init__(
        self, pool: "CurlMultiplexPool", easy: "pycurl.Curl", url: str, probe: bool
    ) -> None:
        super().__init__(pool, easy, url, follow=True)  # type: ignore[arg-type]
        self._pool = pool
        self._cond = threading.Condition()  # 버퍼 · 상태를 I/O 스레드와 작업자 사이에서 지킨다
        self._probe = probe  # 프로토콜 판정을 정할 첫 요청인가
        self._paused = False  # 배압으로 libcurl 쪽 받기를 멈췄다
        self._resume_sent = False  # 재개 명령을 보내고 I/O 스레드가 아직 처리하지 않았다
        self._want = 0  # 기다리는 작업자가 버퍼에 채워지기를 바라는 바이트 — 안 기다리면 0
        self._settled = False  # 응답 머리 뒤 최종 주소 · 프로토콜을 읽었다
        self._settle_queued = False  # I/O 스레드의 읽기 목록에 올렸다
        self._http_version = 0  # libcurl INFO_HTTP_VERSION 값
        self._heard = 0.0  # 붙거나 마지막으로 받은 때의 연결 시계 — 다른 스트림이 더 받았는지 본다
        self._stalled = False  # 엔진이 멎음으로 취소했다
        self._detached = False  # I/O 스레드가 떼기 명령을 처리했다
        self.peak_buffered = 0  # 버퍼가 가장 많이 찼을 때의 바이트 — 배압을 재는 값

    @property
    def http_version(self) -> int:
        """이 응답을 받은 HTTP 버전 — libcurl ``INFO_HTTP_VERSION`` 값(HTTP/2는 3)."""
        return self._http_version

    # ------------------------------------------------------------ libcurl 콜백 (I/O 스레드)

    def _on_header(self, line: bytes) -> None:
        with self._cond:
            self._heard = self._pool._hear()
            super()._on_header(line)
            if self._headers_ready and not self._settle_queued:
                self._settle_queued = True
                self._pool._unsettled.append(self)
            self._cond.notify_all()

    def _on_body(self, data: bytes) -> int | None:  # type: ignore[override]
        with self._cond:
            if self._done:
                return None  # 작업자가 이미 닫았다 — 떼기 명령이 오기 전에 온 바이트는 버린다
            # 기다리는 작업자가 바라는 만큼 차기 전에는 멈추지 않는다 — 높은 수위보다 큰 조각을 읽을
            # 때 버퍼가 그 조각만큼 차야 작업자가 깬다. 바라는 만큼 찼으면 작업자가 알림을 받고 아직
            # 깨지 않았어도 멈춘다 — 그 사이 들어온 조각이 높은 수위를 넘어 쌓이지 않는다
            if self._buffered >= max(self._pool.high_water, self._want):
                self._paused = True
                # libcurl이 이 조각을 들고 있다가 재개하면 다시 넘긴다
                return self._pool._pause_code
            self._heard = self._pool._hear()
            if self._watch is not None:
                self._watch._progress()
            self._chunks.append(data)
            self._buffered += len(data)
            self.peak_buffered = max(self.peak_buffered, self._buffered)
            self._cond.notify_all()
        return None

    def _settle(self, easy: "pycurl.Curl") -> None:
        """응답 머리 뒤 최종 주소와 프로토콜을 읽는다 — I/O 스레드가 콜백 밖에서 부른다.

        libcurl 콜백 안에서는 ``getinfo``를 부를 수 없어 ``perform``이 돌아온 뒤에 읽는다.
        """
        import pycurl

        url = easy.getinfo(pycurl.EFFECTIVE_URL) or self.url
        version = easy.getinfo(pycurl.INFO_HTTP_VERSION)
        self._latency.read(easy, True)
        with self._cond:
            if self._settled:
                return
            self.url = url
            self._http_version = version
            self._settled = True
            self._cond.notify_all()
        self._pool._judge(version)

    def _finish_on_io(self, easy: "pycurl.Curl", code: int, message: str) -> None:
        """전송이 끝났을 때 I/O 스레드가 부른다 — 오류면 예외로 바꿔 둔다."""
        import pycurl

        if code:
            connected = bool(easy.getinfo(pycurl.PRIMARY_IP))
            with self._cond:
                headers_ready = self._headers_ready
            self._latency.read(easy, headers_ready)
            error = _request_error(code, message, headers_ready, connected)
            error.__cause__ = pycurl.error(code, message)
            self._fail(error)
            return
        if not self._headers_ready:
            with self._cond:
                # 머리 끝 줄을 못 본 채 끝났다 — libcurl이 아는 상태 코드로 채운다
                self._status = easy.getinfo(pycurl.RESPONSE_CODE)
                self._headers = self._block_headers
                self._headers_ready = True
        self._settle(easy)
        with self._cond:
            self._done = True
            self._easy = None
            self._cond.notify_all()

    def _fail(self, error: BaseException) -> None:
        """전송을 오류로 끝낸다 — I/O 스레드가 부른다. 판정 전 첫 요청이면 판정을 다른 요청에 넘긴다."""
        with self._cond:
            self._error = error
            self._done = True
            self._easy = None
            self._cond.notify_all()
            settled = self._settled
        if self._probe and not settled:
            self._pool._probe_over()

    # ------------------------------------------------------------ 받기 (작업자 스레드)

    def _resume_if_drained(self, want: int = 0) -> bool:
        """멈춘 스트림을 다시 받게 할지 정한다 — ``_cond`` 안에서 부른다. 재개를 요청하면 참.

        버퍼가 낮은 수위 아래로 내려갔거나, 작업자가 버퍼에 있는 것보다 많이(want바이트) 기다리면
        재개한다. 뒤의 경우가 없으면 높은 수위보다 큰 조각을 읽는 작업자가 영영 기다린다 — 버퍼는
        그 조각 크기만큼만 더 찬다. 전송이 끝났으면(``_done``) 재개하지 않는다 — easy handle이 이미
        떼어졌고, 풀이 닫힌 뒤 재개를 요청하면 중지 취소 대신 연결 오류가 올라온다.
        """
        if self._done or not self._paused or self._resume_sent:
            return False
        if self._buffered >= want and self._buffered > self._pool.low_water:
            return False
        self._resume_sent = True
        return True

    def _pump(self, ready: Callable[[], bool], want: int = 0) -> None:
        """``ready()``가 참이 되거나 전송이 끝날 때까지 기다린다.

        want는 ``ready()``가 참이 되려면 버퍼에 있어야 하는 바이트다(본문이 필요 없으면 0). 기다리는
        동안 ``_want``에 두어, I/O 스레드가 버퍼가 그만큼 찰 때까지만 일시정지를 미루게 한다.
        이 안에서 기다리는 시간이 멎은 시간이다(``TransferWatch``). 취소는 ``_PUMP_WAIT_SECONDS``마다
        본다 — 걸려 있으면 스트림을 떼고 ``TransferCancelled``를 던진다.
        """
        watch = self._watch
        if watch is not None:
            watch._enter()
        try:
            while True:
                with self._cond:
                    self._want = 0
                    if ready() or self._done:
                        return
                    resume = self._resume_if_drained(want)
                    if not resume and (watch is None or watch.reason is None):
                        self._want = want
                        self._cond.wait(_PUMP_WAIT_SECONDS)
                        continue
                if resume:
                    self._pool._send(("resume", self), quiet=True)
                    continue
                self._abort(stalled=watch is not None and watch.reason == CANCEL_STALL)
                if watch is not None:
                    watch.raise_if_cancelled()
        finally:
            if watch is not None:
                watch._leave()

    def _wait_for_headers(self) -> None:
        self._pump(lambda: self._settled)
        with self._cond:
            error = self._error
            headers_ready = self._headers_ready
        if error is not None and not headers_ready:
            raise error
        if headers_ready:
            self._call_session_hooks()

    def _take_locked(self, size: int) -> tuple[bytes, bool]:
        """버퍼에서 size바이트까지 꺼낸다 — ``_cond`` 안에서 부른다. 재개를 요청할지 함께 돌려준다."""
        taken = self._take(size)
        return taken, self._resume_if_drained()

    def _read_all(self) -> bytes:
        pieces: list[bytes] = []
        while True:
            self._pump(lambda: self._buffered > 0, want=1)
            with self._cond:
                if self._buffered:
                    piece, resume = self._take_locked(self._buffered)
                elif self._error is not None:
                    raise self._error
                elif self._done:
                    return b"".join(pieces)
                else:
                    continue
            pieces.append(piece)
            if resume:
                self._pool._send(("resume", self), quiet=True)

    def iter_content(self, chunk_size: int, early: int | None = None) -> Iterator[bytes]:
        """본문을 ``chunk_size``바이트씩 읽는다(마지막 조각은 짧을 수 있다).

        ``early``의 뜻은 ``CurlResponse.iter_content``와 같다.
        끊김 · 시간 초과는 requests 예외로, 엔진의 취소와 연결 멎음은 ``TransferCancelled``로 올라온다.
        """
        if self._content is not None:
            yield from super().iter_content(chunk_size, early)
            return
        ready = min(early or chunk_size, chunk_size)
        while True:
            self._pump(self._filled(chunk_size, early), want=chunk_size)
            with self._cond:
                if self._buffered >= ready or (self._done and self._buffered):
                    piece, resume = self._take_locked(chunk_size)
                elif self._error is not None:
                    raise self._error
                elif self._done:
                    return
                else:
                    continue
            if resume:
                self._pool._send(("resume", self), quiet=True)
            yield piece

    def _abort(self, stalled: bool = False) -> None:
        """스트림을 떼어 달라고 I/O 스레드에 넘긴다 — 받지 않은 본문은 버린다(RST_STREAM).

        stalled면 I/O 스레드가 멎음을 셀 때까지 기다린다 — 엔진이 그 뒤에 재요청과 전환을 정한다.
        """
        with self._cond:
            easy = self._easy
            self._done = True
            self._easy = None
            self._stalled |= stalled  # 뒤이은 close()가 지우지 않는다
            self._cond.notify_all()
        if easy is not None and self._pool._send(("remove", (easy, self)), True) and stalled:
            with self._cond:
                self._cond.wait_for(lambda: self._detached, _JOIN_SECONDS)

    def _detach(self) -> None:
        """떼기를 마쳤다고 알린다 — I/O 스레드가 부른다."""
        with self._cond:
            self._detached = True
            self._cond.notify_all()

    def close(self) -> None:
        """응답을 닫는다 — 다 받지 않았으면 남은 본문을 버리고 스트림을 끊는다."""
        self._abort()
        with self._cond:
            self._chunks.clear()
            self._buffered = 0
