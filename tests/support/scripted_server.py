"""테스트용 로컬 HTTP 서버 — 요청마다 스크립트가 정한 대로 답한다 (#396).

pycurl 전송(``core.engine.transport.CurlTransport``)은 파이썬 소켓을 쓰지 않아 ``RangeHost``처럼
requests 어댑터 자리에서 답할 수 없다. 그래서 루프백(127.0.0.1)에 진짜 서버를 띄운다 — 테스트
네트워크 가드는 libcurl이 루프백에 닿는 것만 허용한다(tests/conftest.py).

스크립트는 요청(``SeenRequest``)을 받아 답(``Reply``)을 돌려준다. 답은 본문을 나눠 보내는 속도,
보내다 멈추기(``stall_after``) · 끊기(``cut_after``), 머리 전 멈추기를 정할 수 있다. 멈춘 응답은
``release()``나 서버 종료로 풀린다. 받은 요청은 도착한 시각과 함께 남는다.
"""

import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_RANGE = re.compile(r"bytes=(\d+)-(\d*)")
_FOREVER = 3600.0  # 멈춤에 시간을 주지 않았을 때 기다리는 한도(초) — 서버 종료가 먼저 푼다


@dataclass(frozen=True)
class SeenRequest:
    """서버가 받은 요청 하나."""

    index: int  # 서버가 받은 차례(0부터)
    method: str
    target: str  # 요청 줄의 대상 — 프록시로 받으면 절대 주소
    headers: dict[str, str]  # 이름은 소문자
    at: float  # 도착한 시각(time.monotonic)


@dataclass
class Reply:
    """요청 하나에 줄 답."""

    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    length: int | None = None  # 알릴 Content-Length — None이면 본문 길이
    chunk: int = 8192  # 한 번에 보내는 바이트
    gap: float = 0.0  # 조각 사이에 쉬는 시간(초) — 느리게 흐르는 연결
    stall_after: int | None = None  # 이만큼 보낸 뒤 멈춘다(바이트). 0이면 머리만 보내고 멈춘다
    stall_for: float | None = None  # 멈추는 시간(초). None이면 release() · 종료까지
    cut_after: int | None = None  # 이만큼 보낸 뒤 연결을 끊는다(바이트)
    silent: bool = False  # 머리도 보내지 않고 멈춘다(stall_for · release()까지)


def range_reply(content: bytes, range_header: str | None, ignore_range: bool = False) -> Reply:
    """``Range`` 머리대로 206 부분 응답을 만든다. 머리가 없거나 무시하면 200 전체 응답."""
    match = _RANGE.fullmatch(range_header or "")
    if match is None or ignore_range:
        return Reply(body=content)
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else len(content) - 1
    end = min(end, len(content) - 1)
    return Reply(
        status=206,
        headers={"Content-Range": f"bytes {start}-{end}/{len(content)}"},
        body=content[start : end + 1],
    )


class ScriptedServer:
    """루프백 HTTP/1.1 서버. ``with``로 띄우고 나가면 멈춘 응답을 풀고 닫는다."""

    def __init__(self, script: Callable[[SeenRequest], Reply]) -> None:
        self.script = script
        self.requests: list[SeenRequest] = []
        self._lock = threading.Lock()
        self._release = threading.Event()
        self._closing = threading.Event()
        self._sockets: set[socket.socket] = set()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        """서버가 듣는 포트."""
        return self._server.server_address[1]

    def url(self, path: str = "/video.mp4") -> str:
        """이 서버의 주소."""
        return f"http://127.0.0.1:{self.port}{path}"

    def release(self) -> None:
        """멈춘 응답을 모두 풀고, 그 뒤의 멈춤도 바로 지나가게 한다."""
        self._release.set()

    def drop_connections(self) -> None:
        """열린 연결을 서버 쪽에서 모두 끊는다."""
        with self._lock:
            sockets = list(self._sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def seen(self, predicate: Callable[[SeenRequest], bool] = lambda request: True) -> list:
        """받은 요청 가운데 predicate가 참인 것."""
        with self._lock:
            return [request for request in self.requests if predicate(request)]

    def __enter__(self) -> "ScriptedServer":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._closing.set()
        self._release.set()
        self.drop_connections()
        self._server.shutdown()
        self._server.server_close()

    def _wait(self, seconds: float | None) -> None:
        deadline = time.monotonic() + (_FOREVER if seconds is None else seconds)
        while not self._closing.is_set():
            if seconds is None and self._release.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.05))

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                with server._lock:
                    server._sockets.add(self.connection)

            def finish(self) -> None:
                with server._lock:
                    server._sockets.discard(self.connection)
                try:
                    super().finish()
                except OSError:
                    pass

            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                self._answer(send_body=True)

            def do_HEAD(self) -> None:
                self._answer(send_body=False)

            def _answer(self, send_body: bool) -> None:
                with server._lock:
                    seen = SeenRequest(
                        index=len(server.requests),
                        method=self.command,
                        target=self.path,
                        headers={name.lower(): value for name, value in self.headers.items()},
                        at=time.monotonic(),
                    )
                    server.requests.append(seen)
                reply = server.script(seen)
                try:
                    self._send(reply, send_body)
                except OSError:
                    self.close_connection = True

            def _send(self, reply: Reply, send_body: bool) -> None:
                if reply.silent:
                    server._wait(reply.stall_for)
                    self.close_connection = True
                    return
                self.send_response(reply.status)
                length = len(reply.body) if reply.length is None else reply.length
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.flush()
                if not send_body:
                    return
                sent = 0
                for piece in _pieces(reply.body, reply.chunk):
                    if reply.stall_after is not None and sent >= reply.stall_after:
                        server._wait(reply.stall_for)
                        reply.stall_after = None
                    if reply.cut_after is not None and sent >= reply.cut_after:
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    self.wfile.write(piece)
                    self.wfile.flush()
                    sent += len(piece)
                    if reply.gap:
                        time.sleep(reply.gap)
                if reply.stall_after is not None and sent >= reply.stall_after:
                    server._wait(reply.stall_for)

        return Handler


def _pieces(body: bytes, size: int) -> Iterator[bytes]:
    for offset in range(0, len(body), size):
        yield body[offset : offset + size]


@contextmanager
def scripted_server(script: Callable[[SeenRequest], Reply]) -> Iterator[ScriptedServer]:
    """``ScriptedServer``를 띄워 넘기고, 블록을 나가면 닫는다."""
    with ScriptedServer(script) as server:
        yield server
