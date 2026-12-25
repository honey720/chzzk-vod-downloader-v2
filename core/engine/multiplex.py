"""HTTP/2 연결 하나로 세그먼트 요청을 다중화하는 전송 풀 (#852, #814).

다운로드 한 번에 풀 하나를 둔다. 전용 I/O 스레드 하나가 pycurl multi handle 하나를 돌리고, 작업자
스레드는 지금처럼 ``iter_content``로 자기 스트림을 읽는다. multi handle은 스레드 안전하지 않아 I/O
스레드만 만진다 — 작업자는 명령 큐로 넣기 · 재개 · 떼기를 넘기고, 응답마다 둔 버퍼와
``threading.Condition``으로만 바이트를 주고받는다(core에 이벤트 버스를 두지 않는다).

- 협상: TLS ALPN으로 HTTP/2를 고르고(``CURL_HTTP_VERSION_2TLS``), 새 연결을 맺기 전에 다중화할 연결을
  기다린다(``PIPEWAIT``). 호스트당 연결은 하나다
- 판정: 첫 요청 하나만 먼저 보내고 다른 작업자는 판정을 기다린다. 첫 응답이 HTTP/2가 아니면 풀은
  「h1」이 되고 그 뒤 요청은 스레드마다 연결을 쓰는 전송(``fallback``)으로 보낸다 — 호스트당 연결이
  하나라 그대로 두면 HTTP/1.1 연결 하나에 모든 요청이 줄을 선다
- 배압(backpressure, 받는 쪽이 느릴 때 보내는 쪽을 멈추는 것): 스트림 버퍼가 높은 수위를 넘으면 그
  스트림만 ``WRITEFUNC_PAUSE``로 멈추고, 작업자가 꺼내 낮은 수위 아래로 내려가면 재개한다. HTTP/2 흐름
  제어는 스트림마다라 다른 스트림은 계속 받는다
- 연결 멎음: 받을 스트림이 있는데 연결이 ``stall_seconds`` 동안 바이트를 못 받으면 multi handle을
  새로 만든다(새 연결). 붙어 있던 스트림은 ``TransferCancelled(CANCEL_STALL)``로 끝나 엔진의 멎음
  재요청 경로를 그대로 탄다. 새 연결의 첫 응답이 프로토콜을 다시 정한다. 엔진이 먼저 취소해도 센다
- 넘김: 바이트를 받던 연결이 ``stall_limit``번 멎거나 판정이 「h1」로 바뀌면, 그 전에 확인을 통과해
  들어온 요청을 ``CANCEL_BROKEN``으로 거절한다. ``retire_unanswered``를 켜면 바이트를 한 번도 주지 않은
  연결은 한 번만 멎어도 같다(#869). 「h1」이면 붙어서 응답을 기다리던 요청도 같게 끝낸다
- 내부 예외: I/O 스레드가 예외로 끝나면 스트림과 그 뒤 요청이 ``TransferCancelled(CANCEL_BROKEN)``로
  끝난다 — 중지 취소와 달리 엔진이 구간을 다시 넣는다

다운로드마다 풀을 만들고 HTTP/1.1로 넘기는 일은 ``core/engine/http2_route.py``가 한다.
"""

import logging
import math
import queue
import threading
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

import requests

from core.engine.multiplex_response import _JOIN_SECONDS, MultiplexResponse
from core.engine.transport import (
    _PUMP_WAIT_SECONDS,
    CANCEL_BROKEN,
    CANCEL_STALL,
    CANCEL_STOP,
    Transport,
    TransferCancelled,
    TransportResponse,
    _accept_encoding,
    _current_watch,
    _report_missing_pycurl,
    configure_easy,
    own_transport,
)

if TYPE_CHECKING:
    import pycurl

logger = logging.getLogger(__name__)

STALL_SECONDS = 10.0  # 연결 멎음 판정 시간(초) — 엔진의 요청별 멎음 취소와 같은 값(#852 결정 2)
HIGH_WATER = 1 << 20  # 1MB — 스트림 버퍼가 이만큼 차면 그 스트림을 멈춘다
LOW_WATER = 256 << 10  # 256KB — 멈춘 스트림의 버퍼가 이 아래로 내려가면 다시 받는다
_SELECT_SECONDS = 0.005  # I/O 스레드가 소켓을 기다리는 한 번의 길이(초) — 명령 큐를 보는 간격.
# pycurl 7.49의 CurlMulti에는 wakeup이 없어 기다림을 짧게 끊는다

VERDICT_H2 = "h2"  # 첫 응답이 HTTP/2였다 — 세그먼트 요청을 풀로 보낸다
VERDICT_H1 = "h1"  # 첫 응답이 HTTP/2가 아니었다 — 스레드마다 연결을 쓰는 전송으로 보낸다

# HTTP/2 다중화에 쓰는 pycurl 이름 — 휠에 하나라도 없으면 풀을 쓸 수 없다
_REQUIRED_NAMES = (
    "VERSION_HTTP2",
    "CURL_HTTP_VERSION_2TLS",
    "CURL_HTTP_VERSION_2_0",
    "PIPEWAIT",
    "M_PIPELINING",
    "PIPE_MULTIPLEX",
    "M_MAX_HOST_CONNECTIONS",
    "M_MAXCONNECTS",
    "WRITEFUNC_PAUSE",
    "PAUSE_CONT",
    "INFO_HTTP_VERSION",
)


def http2_supported() -> bool:
    """이 pycurl(libcurl)로 HTTP/2 다중화를 할 수 있는지 — nghttp2가 빠진 휠이면 거짓."""
    try:
        import pycurl
    except ImportError:
        return False
    if not all(hasattr(pycurl, name) for name in _REQUIRED_NAMES):
        return False
    return bool(pycurl.version_info()[4] & pycurl.VERSION_HTTP2)


class CurlMultiplexPool:
    """HTTP/2 연결 하나로 세그먼트 GET을 다중화하는 전송 — 다운로드 한 번에 하나 (#852).

    여러 작업자 스레드가 함께 쓴다. ``get``은 ``Transport.get``과 같은 모양이고, 판정이 「h1」이면
    ``fallback``(기본: 그 스레드의 전송)으로 보낸다. ``head``는 늘 ``fallback``으로 보낸다. 다 쓰면
    ``close``로 I/O 스레드를 끝낸다 — 받는 중인 스트림은 ``TransferCancelled(CANCEL_STOP)``로 끝난다.
    """

    def __init__(
        self,
        *,
        stall_seconds: float = STALL_SECONDS,
        high_water: int = HIGH_WATER,
        low_water: int = LOW_WATER,
        fallback: Callable[[], Transport] = own_transport,
        on_hold: Callable[[], bool] = lambda: False,
    ) -> None:
        """pycurl을 불러와 I/O 스레드를 띄운다.

        Args:
            stall_seconds: 연결 멎음 판정 시간(초)
            high_water: 스트림을 멈추는 버퍼 바이트
            low_water: 멈춘 스트림을 다시 받는 버퍼 바이트(high_water보다 작게)
            fallback: 판정이 「h1」일 때 · HEAD에 쓸 전송을 돌려주는 함수. 부른 스레드의 것을 돌려준다
            on_hold: 다운로드가 일시정지 중인가 — 참인 동안은 연결 멎음으로 세지 않는다

        Raises:
            requests.ConnectionError: pycurl을 불러올 수 없을 때 — ``CurlTransport``와 같다
        """
        try:
            import pycurl
        except ImportError as exc:
            _report_missing_pycurl(exc)
            raise requests.ConnectionError(f"pycurl unavailable: {exc}") from exc
        self.stall_seconds = stall_seconds
        self.high_water = high_water
        self.low_water = low_water
        self._fallback = fallback
        self._pause_code = pycurl.WRITEFUNC_PAUSE
        self._encoding = _accept_encoding()
        self._commands: queue.SimpleQueue[tuple[str, object]] = queue.SimpleQueue()
        self._send_lock = threading.Lock()  # 닫힘 표시와 명령 넣기를 한 줄로 세운다
        self._closed = False  # 더 받지 않는다 — 새 명령을 거절한다
        self._closing = threading.Event()  # I/O 스레드에 끝내라고 알린다
        self._state = threading.Condition()  # 프로토콜 판정을 기다리는 작업자를 깨운다
        self._verdict: str | None = None  # VERDICT_H2 · VERDICT_H1 · 아직 모름
        self._probing = False  # 판정할 첫 요청이 나가 있다
        self._replacements = 0  # 연결 멎음으로 multi handle을 바꾼 횟수
        self._on_hold = on_hold
        self._heard = time.monotonic()  # 연결이 마지막으로 바이트를 받은(받을 것이 생긴) 시각
        self._carried = 0.0  # 멎음 취소로 빈 연결이 그때까지 조용했던 시간(초) — 쉬는 동안 멈춘다
        self._answered = False  # 지금 연결이 바이트를 받은 적이 있다
        self.stall_limit: float = math.inf  # answered_stalls가 이만큼이면 새 요청을 받지 않는다
        self.retire_unanswered = False  # 참이면 답한 적 없는 연결이 한 번 멎을 때 unanswered를 켠다
        self.unanswered = False  # HTTP/2로 답을 받지 못해 새 요청을 받지 않는다 (#869)
        self.answered_stalls = 0  # 그 가운데 바이트를 받던 연결이 멎은 것 — 닿지 못한 연결은 뺀다
        self.longest_stall = 0.0  # 받을 스트림이 있는데 아무것도 받지 못한 가장 긴 시간(초)
        self.broken = False  # I/O 스레드가 예외로 끝났다
        self.protocol: str | None = None  # 마지막으로 정한 판정 — 연결을 바꿔 판정을 거둬도 남는다
        self._unsettled: list[
            MultiplexResponse
        ] = []  # 머리를 받고 주소 · 프로토콜을 아직 안 읽은 응답
        self._active: dict[int, tuple[pycurl.Curl, MultiplexResponse]] = {}  # id(easy) → 전송 중
        self._multi = self._new_multi()
        self._thread = threading.Thread(target=self._run, name="cvdv2-http2-io", daemon=True)
        self._thread.start()

    @property
    def verdict(self) -> str | None:
        """프로토콜 판정 — ``VERDICT_H2`` · ``VERDICT_H1``, 아직 모르면 None."""
        return self._verdict

    @property
    def replacements(self) -> int:
        """연결 멎음으로 연결을 바꾼 횟수."""
        return self._replacements

    @property
    def retired(self) -> bool:
        """멎음이 ``stall_limit``에 닿았거나 HTTP/2로 답을 받지 못해 새 요청을 받지 않는가."""
        return self.unanswered or self.answered_stalls >= self.stall_limit

    @property
    def running(self) -> bool:
        """I/O 스레드가 돌고 있는가."""
        return self._thread.is_alive()

    # ------------------------------------------------------------ 작업자 쪽

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        timeout: float | None = None,
    ) -> TransportResponse:
        """GET을 보낸다 — ``Transport.get``과 같다. 판정이 「h1」이면 ``fallback``으로 보낸다."""
        probe = self._claim()
        if not probe and self._verdict == VERDICT_H1:
            return self._fallback().get(url, headers=headers, stream=stream, timeout=timeout)
        response = self._start(url, headers, timeout, probe)
        try:
            response._wait_for_headers()
            if not stream:
                response.content  # noqa: B018 — 본문을 다 받아 둔다(requests의 stream=False와 같다)
        except BaseException:
            response.close()
            raise
        return response

    def head(self, url: str, *, timeout: float | None = None) -> TransportResponse:
        """HEAD를 보낸다 — 세그먼트 요청이 아니므로 ``fallback``으로 보낸다."""
        return self._fallback().head(url, timeout=timeout)

    def close(self) -> None:
        """I/O 스레드를 끝낸다 — 받는 중인 스트림은 중지 취소로 끝난다. 여러 번 불러도 된다."""
        self._closing.set()
        with self._state:
            self._state.notify_all()
        if self._thread is not threading.current_thread():
            self._thread.join(_JOIN_SECONDS)

    def _claim(self) -> bool:
        """판정을 기다린다. 판정할 첫 요청을 이 작업자가 맡으면 참.

        기다리는 동안은 전송 안에서 기다리는 것이라 멎은 시간으로 센다. 취소가 걸리면
        ``TransferCancelled``를 던진다.
        """
        watch = _current_watch()
        if watch is not None:
            watch.raise_if_cancelled()
            watch._enter()
        try:
            with self._state:
                while True:
                    if self._closed or self._closing.is_set():
                        raise self._refusal()
                    if self._verdict is not None:
                        return False
                    if not self._probing:
                        self._probing = True
                        return True
                    if watch is not None:
                        watch.raise_if_cancelled()
                    self._state.wait(_PUMP_WAIT_SECONDS)
        finally:
            if watch is not None:
                watch._leave()

    def _start(
        self,
        url: str,
        headers: Mapping[str, str] | None,
        timeout: float | None,
        probe: bool,
    ) -> MultiplexResponse:
        import pycurl

        easy = pycurl.Curl()
        response = MultiplexResponse(self, easy, url, probe)
        try:
            configure_easy(
                easy,
                url,
                headers,
                timeout,
                head=False,
                encoding=self._encoding,
                http_version=pycurl.CURL_HTTP_VERSION_2TLS,
            )
            # 새 연결을 맺기 전에 다중화할 수 있는 연결을 기다린다 — 동시에 나간 요청이 연결을 따로
            # 맺지 않는다
            easy.setopt(pycurl.PIPEWAIT, 1)
            if timeout is not None:
                # libcurl은 속도를 1초마다 갱신한다 — 1초로 두면 첫 갱신 전에 잘 받는 스트림도 끊는다
                easy.setopt(pycurl.LOW_SPEED_TIME, max(2, math.ceil(timeout)))
            easy.setopt(pycurl.HEADERFUNCTION, response._on_header)
            easy.setopt(pycurl.WRITEFUNCTION, response._on_body)
            self._send(("add", response))
        except BaseException:
            easy.close()
            if probe:
                self._probe_over()
            raise
        return response

    def _send(self, command: tuple[str, object], quiet: bool = False) -> bool:
        """I/O 스레드에 명령을 넘겼으면 참. 닫힌 뒤면 거절한다(quiet면 버리고 거짓)."""
        with self._send_lock:
            if not self._closed:
                self._commands.put(command)
                return True
        if not quiet:
            raise self._refusal()
        return False

    def _refusal(self) -> requests.ConnectionError:
        """끝난 풀에 온 요청에 던질 예외 — 내부 예외로 끝났으면 다시 요청할 수 있는 취소다."""
        if self.broken:
            return TransferCancelled(CANCEL_BROKEN)
        return requests.ConnectionError("HTTP/2 pool is closed")

    # ------------------------------------------------------------ 판정

    def _judge(self, version: int) -> None:
        """응답의 HTTP 버전으로 판정을 정한다. 「h2」 뒤에 HTTP/2가 아닌 응답이 오면 「h1」로 바꾼다.

        libcurl이 끊긴 연결을 스스로 다시 맺을 때도 프로토콜이 바뀔 수 있어 응답마다 본다. 「h1」은
        다운로드가 끝날 때까지 그대로다.
        """
        import pycurl

        verdict = VERDICT_H2 if version == pycurl.CURL_HTTP_VERSION_2_0 else VERDICT_H1
        with self._state:
            if self._verdict in (VERDICT_H1, verdict):
                return
            self._verdict = self.protocol = verdict
            self._probing = False
            self._state.notify_all()
        if verdict == VERDICT_H2:
            logger.info("HTTP/2: on · 1 connection")
        else:
            logger.info("HTTP/2: server answered HTTP/1.1 — per-thread connections")

    def _probe_over(self) -> None:
        """판정 전에 첫 요청이 끝났다 — 기다리던 작업자 하나가 다시 첫 요청을 맡게 한다."""
        with self._state:
            self._probing = False
            self._state.notify_all()

    def _judge_again(self) -> None:
        """「h2」 판정을 거둔다 — 새 연결의 첫 응답이 다시 정하고, 다른 작업자는 그동안 기다린다."""
        with self._state:
            if self._verdict == VERDICT_H2:
                self._verdict = None
                self._probing = False

    # ------------------------------------------------------------ I/O 스레드

    def _new_multi(self) -> "pycurl.CurlMulti":
        import pycurl

        multi = pycurl.CurlMulti()
        multi.setopt(pycurl.M_PIPELINING, pycurl.PIPE_MULTIPLEX)
        multi.setopt(pycurl.M_MAX_HOST_CONNECTIONS, 1)
        multi.setopt(pycurl.M_MAXCONNECTS, 1)
        return multi

    def _run(self) -> None:
        try:
            while not self._closing.is_set():
                self._apply_commands()
                self._drive()
                self._watch_stall()
                if self._multi.select(_SELECT_SECONDS) == -1:
                    time.sleep(_SELECT_SECONDS)
        except Exception:
            self.broken = True
            logger.exception("HTTP/2 pool I/O thread failed")
        finally:
            self._shut_down()

    def _apply_commands(self) -> None:
        import pycurl

        while True:
            try:
                kind, target = self._commands.get_nowait()
            except queue.Empty:
                return
            if kind == "add":
                self._add(target)  # type: ignore[arg-type]
            elif kind == "remove":
                self._remove(*target)  # type: ignore[misc]
            elif kind == "resume":
                response: MultiplexResponse = target  # type: ignore[assignment]
                with response._cond:
                    response._paused = False
                    response._resume_sent = False
                    easy = response._easy
                if easy is not None and id(easy) in self._active:
                    try:
                        easy.pause(pycurl.PAUSE_CONT)
                    except pycurl.error:
                        pass  # 전송이 이미 끝났다 — 끝남은 info_read가 알린다

    def _add(self, response: MultiplexResponse) -> None:
        with response._cond:
            easy = response._easy
        if easy is None:
            # 넣기 전에 작업자가 닫았다 — 떼기 명령이 handle을 닫는다. 판정 전 첫 요청이었으면
            # 기다리는 작업자 하나가 다시 첫 요청을 맡게 한다
            if response._probe and not response._settled:
                self._probe_over()
            return
        if self.retired or self._verdict == VERDICT_H1:
            # 멎음과 판정을 정하는 스레드가 거절한다 — 부른 쪽이 확인한 뒤에 바뀐 것도 놓치지 않는다
            easy.close()
            response._fail(TransferCancelled(CANCEL_BROKEN))
            return
        response._heard = self._heard
        self._active[id(easy)] = (easy, response)
        self._multi.add_handle(easy)

    def _remove(self, easy: "pycurl.Curl", response: MultiplexResponse) -> None:
        import pycurl

        attached = self._active.pop(id(easy), None) is not None
        if attached:  # 붙기 전에 거절한 handle은 이미 닫혔다 — 읽으면 예외가 풀을 끝낸다
            response._latency.read(easy, response._headers_ready)
        try:
            self._multi.remove_handle(easy)
        except pycurl.error:
            pass
        easy.close()
        if attached and response._probe and not response._settled:
            self._probe_over()
        if attached and response._stalled:  # 풀이 먼저 세고 뗀 스트림은 다시 세지 않는다
            self._count_cut(response)
        response._detach()

    def _count_cut(self, response: MultiplexResponse) -> None:
        """엔진이 멎음으로 취소한 스트림을 뗄 때 연결의 멎음인지 보고 센다.

        연결이 멎음 시간을 넘겼으면 다른 스트림이 남아 있어도 센다 — 이 뒤에 깨어나는 작업자가 멎음
        수를 보고 HTTP/1.1로 넘길지 회선 끊김으로 끝낼지 정한다 (#904). 세면서 남은 스트림을 모두
        떼므로 같은 멎음을 두 번 세지 않는다. 멎음 시간을 넘기지 않았으면 마지막 스트림일 때만 본다:
        그 스트림이 멎어 있는 동안 다른 스트림이 받았으면 아직 세지 않고 연결이 조용했던 시간만
        남긴다 — 다음 요청이 이어서 센다.

        한계: 떼는 순간 멎음 시간에 조금 못 미쳤고 다른 스트림이 남았으면 세지 않는다. 깨어난 작업자가
        판정하기 전에 멎음 시간을 넘기면 그 판정은 세기 전의 수를 본다.
        """
        if self._on_hold():
            return
        quiet = time.monotonic() - self._heard
        if quiet >= self.stall_seconds:
            self._replace(quiet)
        elif self._live():
            return
        elif self._heard == response._heard:
            self._replace(quiet)
        else:
            self._carried = quiet

    def _drive(self) -> None:
        """multi handle을 한 번 돌리고, 머리를 받은 응답의 주소 · 프로토콜을 읽고, 끝난 전송을 알린다."""
        import pycurl

        while True:
            status, _running = self._multi.perform()
            if status != pycurl.E_CALL_MULTI_PERFORM:
                break
        while self._unsettled:
            response = self._unsettled.pop()
            with response._cond:
                easy = response._easy
            if easy is not None and id(easy) in self._active:
                response._settle(easy)
        if self._verdict == VERDICT_H1:
            # 연결이 하나라 응답을 기다리는 요청은 앞 요청이 끝나야 나간다 — 스레드별 전송으로 보낸다
            self._drop(
                [entry for entry in self._active.values() if not entry[1]._headers_ready],
                lambda: TransferCancelled(CANCEL_BROKEN),
            )
        while True:
            queued, finished, failed = self._multi.info_read()
            for easy in finished:
                self._finished(easy, 0, "")
            for easy, code, message in failed:
                self._finished(easy, code, message)
            if not queued:
                break

    def _finished(self, easy: "pycurl.Curl", code: int, message: str) -> None:
        import pycurl

        entry = self._active.get(id(easy))
        if entry is not None:
            entry[1]._finish_on_io(easy, code, message)
            # 끝낸 뒤에 뺀다 — 끝내다 예외가 나도 목록에 남아 있어 _shut_down이 작업자를 깨운다
            del self._active[id(easy)]
        try:
            self._multi.remove_handle(easy)
        except pycurl.error:
            pass
        easy.close()

    def _watch_stall(self) -> None:
        """받을 스트림이 있는데 연결이 ``stall_seconds`` 동안 바이트를 못 받았으면 연결을 바꾼다.

        한 스트림만 느린 것은 연결 멎음이 아니다 — 받은 스트림이 하나라도 있으면 바꾸지 않는다.
        스트림이 아니라 연결의 마지막 수신 시각을 본다 — 멎은 연결에 새 요청이 붙어도 시계가 다시
        시작하지 않는다. 배압으로 멈춘 스트림만 있거나 다운로드가 일시정지 중이면 세지 않는다.
        호스트마다 따로 보지 않는다 — 한 다운로드의 세그먼트는 호스트 하나에서 리다이렉트 없이 온다.
        """
        now = time.monotonic()
        held = self._on_hold()
        if held or not self._live():
            self._carried = 0.0 if held else self._carried
            self._heard = now - self._carried
            return
        self._carried = 0.0  # 연결 시계에 이미 들어 있다
        quiet = now - self._heard
        self.longest_stall = max(self.longest_stall, quiet)
        if quiet >= self.stall_seconds:
            self._replace(quiet)

    def _live(self) -> bool:
        """받을 스트림이 있는가 — 배압으로 멈춘 스트림은 뺀다."""
        return any(not response._paused for _easy, response in self._active.values())

    def _replace(self, quiet: float) -> None:
        """멎은 연결을 한 번 세고 새 연결로 바꾼다. quiet는 바이트를 못 받은 시간(초)이다."""
        self.longest_stall = max(self.longest_stall, quiet)
        self._replacements += 1
        self.answered_stalls += self._answered
        if self.retire_unanswered and not self._answered:
            self.unanswered = True  # 스트림을 끝내기 전에 켠다 — 깨어난 작업자가 다시 붙지 않는다
        logger.warning(
            "HTTP/2: connection stalled for %.1fs — reconnecting (%d streams)",
            quiet,
            len(self._active),
        )
        self._judge_again()
        self._drop_all(lambda: TransferCancelled(CANCEL_STALL, quiet))
        self._multi.close()
        self._multi = self._new_multi()
        self._heard = time.monotonic()
        self._carried = 0.0  # 새 연결은 자기가 조용했던 시간만 센다
        self._answered = False

    def _hear(self) -> float:
        """연결이 바이트(머리 포함)를 받은 시각을 적고 돌려준다 — libcurl 콜백이 부른다."""
        self._heard = time.monotonic()
        self._carried = 0.0  # 받았으므로 그 전의 조용한 시간은 이어 세지 않는다
        self._answered = True
        return self._heard

    def _drop_all(self, error: Callable[[], BaseException]) -> None:
        """붙어 있는 모든 스트림을 떼고 error로 끝낸다."""
        self._drop(list(self._active.values()), error)

    def _drop(
        self,
        entries: "list[tuple[pycurl.Curl, MultiplexResponse]]",
        error: Callable[[], BaseException],
    ) -> None:
        """entries의 스트림을 떼고 error로 끝낸다."""
        import pycurl

        for easy, _response in entries:
            del self._active[id(easy)]
        for easy, response in entries:
            response._latency.read(easy, response._headers_ready)
            try:
                self._multi.remove_handle(easy)
            except pycurl.error:
                pass
            easy.close()
            response._fail(error())

    def _shut_down(self) -> None:
        """I/O 스레드를 끝낼 때 — 새 명령을 막고, 남은 스트림과 넣기 명령을 취소로 끝낸다.

        사유는 닫았으면 중지, 예외로 끝났으면 ``CANCEL_BROKEN``이다 — 중지면 엔진이 구간을 버린다.
        """
        reason = CANCEL_BROKEN if self.broken else CANCEL_STOP
        with self._send_lock:
            self._closed = True
        self._drop_all(lambda: TransferCancelled(reason))
        while True:
            try:
                kind, target = self._commands.get_nowait()
            except queue.Empty:
                break
            if kind == "add":
                response: MultiplexResponse = target  # type: ignore[assignment]
                with response._cond:
                    easy = response._easy
                if easy is not None:
                    easy.close()
                response._fail(TransferCancelled(reason))
            elif kind == "remove":
                easy, response = target  # type: ignore[misc]
                easy.close()
                response._detach()
        self._multi.close()
        with self._state:
            self._state.notify_all()
