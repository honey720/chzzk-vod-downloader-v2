"""테스트용 루프백 HTTPS 서버 — HTTP/2(ALPN h2)와 HTTP/1.1만 하는 서버 둘 다 (#852).

HTTP/2 전송 풀(``core.engine.multiplex.CurlMultiplexPool``)을 진짜 다중화 연결에 붙여 재려고 쓴다.
듣기 스레드 하나와 연결마다 스레드 하나를 돌린다. asyncio를 쓰지 않는 까닭: Windows의 이벤트 루프는
만들 때 ``socket.socketpair()``를 루프백 TCP 연결로 흉내 내는데, 테스트 네트워크 가드
(``tests/conftest.py``)가 파이썬 소켓의 ``connect``를 모두 막아 서버가 뜨지 않는다. 이 서버는
``accept``만 쓴다.

인증서는 ``tls_segment_server.make_certificate``로 그 자리에서 만든다 — 받는 쪽은
``REQUESTS_CA_BUNDLE``에 그 인증서를 넣는다. HTTP/2 판은 ``h2`` 패키지가 있어야 한다(dev 의존성 —
#852 승인 대기). HTTP/1.1만 하는 판(``h2=False``)은 표준 라이브러리만 쓴다.

경로:

- ``/blob`` — 길이 ``size``의 무늬 본문. ``Range``를 따르면 206
- ``/trickle`` — 같은 본문을 ``trickle_bytes``씩 ``trickle_gap``초마다 보낸다(느리게 흐르는 스트림)
- ``/hold`` — 머리와 본문 조금만 보내고 그 스트림은 멈춘다
- ``/silent`` — 그 스트림에는 아무것도 답하지 않는다(HTTP/2만). 다른 스트림은 그대로 답한다
- ``/status/<코드>`` — 그 상태 코드와 짧은 본문
- ``/redirect`` — ``/blob``으로 302

``stall_after``를 주면 HTTP/2 연결 가운데 앞의 ``stall_connections``개가 그만큼 보낸 뒤 그 연결에서 본문을
더 보내지 않는다(연결 전체 멎음). ``mute_stalled``면 멎은 연결이 새 요청의 머리도 답하지 않는다. ``h2_connections``를 주면 HTTP/2 연결을 그만큼 맺은 뒤의 연결은
HTTP/1.1로만 협상한다. ``dead_after``를 주면 그 수를 넘는 연결은 TLS도 맺지 않고 잡아 둔다(회선 끊김). ``BLOCK_RESET``과 함께 주면
잡아 두지 않고 리셋한다.
``h2_block``을 주면 HTTP/2를 제안한 연결 가운데 앞의 ``h2_open``개 뒤로는 답하지 않고, HTTP/1.1만 제안한
연결에는 그대로 답한다(HTTP/2만 막는 네트워크). 값은 막는 방법이다 — ``BLOCK_HELLO`` · ``BLOCK_TLS`` ·
``BLOCK_RESET``.
``h1_delay``는 HTTP/1.1 GET에 답하기 전에 기다리는 시간(초)이다.
``h2_delay``는 HTTP/2 연결마다 TLS를 맺은 뒤 첫 바이트를 보내기 전에 기다리는 시간(초)이다.
``pace``는 HTTP/2 본문을 스트림마다 한 조각씩 보낼 때마다 쉬는 시간(초)이다.
"""

import socket
import ssl
import struct
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

_PATTERN = bytes(range(256)) * 4096  # 1MB 무늬 — 위치마다 값이 달라 어긋난 바이트를 잡는다
_HOLD_BYTES = 16 * 1024  # /hold가 멈추기 전에 보내는 본문(바이트)
_POLL_SECONDS = 0.02  # 받기 한 번을 기다리는 길이(초) — 닫기 · 느린 스트림 시각을 보는 간격
_SEND_SECONDS = 10.0  # 보내기 한 번의 한도(초) — 받는 쪽이 읽지 않아 막히면 그 연결을 끝낸다
_JOIN_SECONDS = 5.0  # 닫을 때 스레드가 끝나기를 기다리는 한도(초)
_LINGER = "hh" if sys.platform == "win32" else "ii"  # SO_LINGER 구조체 — Windows는 16비트 둘이다
_TLS_HEADER = 5  # TLS 레코드 머리(바이트) — 뒤 두 바이트가 레코드 본문의 길이다
_TLS_RECORD = _TLS_HEADER + (1 << 14)  # 암호화하지 않은 TLS 레코드의 최대 길이(바이트)
_ALPN_H2 = b"\x02h2"  # ClientHello의 ALPN 목록에서 h2를 나타내는 바이트(길이 + 이름)

BLOCK_HELLO = "hello"  # ClientHello를 받고 아무것도 보내지 않는다 — TLS도 맺지 못한다
BLOCK_TLS = "tls"  # TLS로 h2까지 협상한 뒤 아무것도 보내지 않는다
BLOCK_RESET = "reset"  # ClientHello를 받고 연결을 리셋(RST)한다


def pattern_bytes(start: int, end: int) -> bytes:
    """무늬 본문의 [start, end] 구간(끝 포함)."""
    out = bytearray()
    pos = start
    while pos <= end:
        offset = pos % len(_PATTERN)
        take = min(len(_PATTERN) - offset, end - pos + 1)
        out += _PATTERN[offset : offset + take]
        pos += take
    return bytes(out)


@dataclass
class ServerLog:
    """서버가 본 것 — 테스트 스레드가 읽는다."""

    connections: list[str] = field(default_factory=list)  # TLS를 맺은 연결마다 협상된 ALPN
    paths: list[str] = field(default_factory=list)  # 받은 요청 경로 차례대로


def _send(sock: ssl.SSLSocket, data: bytes) -> None:
    """data를 다 보낸다 — 받기 대기 길이 대신 보내기 한도를 잠시 쓴다."""
    sock.settimeout(_SEND_SECONDS)
    try:
        sock.sendall(data)
    finally:
        sock.settimeout(_POLL_SECONDS)


class H2TestServer:
    """루프백 HTTPS 서버. ``with``로 띄우고 나가면 닫는다."""

    def __init__(
        self,
        cert: Path,
        key: Path,
        *,
        h2: bool = True,
        size: int = 4 << 20,
        stall_after: int | None = None,
        stall_connections: int = 1,
        mute_stalled: bool = False,
        h2_connections: int | None = None,
        dead_after: int | None = None,
        h2_block: str | None = None,
        h2_open: int = 0,
        h1_delay: float = 0.0,
        h2_delay: float = 0.0,
        pace: float = 0.0,
        trickle_bytes: int = 1024,
        trickle_gap: float = 0.2,
    ) -> None:
        self._h1_context = self._tls(cert, key, ["http/1.1"])
        self._context = self._tls(cert, key, ["h2", "http/1.1"]) if h2 else self._h1_context
        self.size = size
        self.stall_after = stall_after
        self.stall_connections = stall_connections
        self.mute_stalled = mute_stalled
        self.h2_connections = h2_connections
        self.dead_after = dead_after
        self.h2_block = h2_block
        self.h2_open = h2_open
        self.h1_delay = h1_delay
        self.h2_delay = h2_delay
        self.blocked: list[float] = []  # 막은 HTTP/2 연결마다 ClientHello를 받은 시각(monotonic)
        self.stalled: list[int] = []  # stall_after로 멎은 HTTP/2 연결의 번호(1부터)
        self.h1_at: list[float] = []  # HTTP/1.1 GET을 받은 시각(monotonic)
        self.pace = pace
        self.trickle_bytes = trickle_bytes
        self.trickle_gap = trickle_gap
        self.log = ServerLog()
        self.port = 0
        self.accepted = 0  # TCP로 받은 연결 수
        self.stopping = threading.Event()  # 닫는 중 — 연결 스레드가 보고 끝낸다
        self._listener: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()  # 연결 수 · 스레드 목록을 스레드 사이에서 지킨다

    @staticmethod
    def _tls(cert: Path, key: Path, protocols: list[str]) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        context.set_alpn_protocols(protocols)
        return context

    def url(self, path: str = "/blob") -> str:
        """이 서버의 주소."""
        return f"https://127.0.0.1:{self.port}{path}"

    def __enter__(self) -> "H2TestServer":
        listener = socket.create_server(("127.0.0.1", 0), backlog=64)
        listener.settimeout(_POLL_SECONDS)
        self._listener = listener
        self.port = listener.getsockname()[1]
        self._start(self._accept_loop)
        return self

    def __exit__(self, *exc: object) -> None:
        self.stopping.set()
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            thread.join(_JOIN_SECONDS)
        if self._listener is not None:
            self._listener.close()

    def _start(self, target: object, *args: object) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)  # type: ignore[arg-type]
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def _accept_loop(self) -> None:
        assert self._listener is not None
        while not self.stopping.is_set():
            try:
                raw, _address = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self._start(self._serve, raw)

    # ------------------------------------------------------------ 연결

    def _serve(self, raw: socket.socket) -> None:
        raw.settimeout(_SEND_SECONDS)
        with self._lock:
            self.accepted += 1
            dead = self.dead_after is not None and self.accepted > self.dead_after
            made = self.log.connections.count("h2")
        if dead:
            if self.h2_block == BLOCK_RESET:
                raw.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(_LINGER, 1, 0))
            else:
                self.stopping.wait()
            raw.close()
            return
        block = self._blocked(raw)
        if block == BLOCK_RESET:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(_LINGER, 1, 0))
            raw.close()
            return
        if block == BLOCK_HELLO:
            self.stopping.wait()
            raw.close()
            return
        used_up = self.h2_connections is not None and made >= self.h2_connections
        context = self._h1_context if used_up else self._context
        try:
            sock = context.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError):
            raw.close()
            return
        with self._lock:
            alpn = sock.selected_alpn_protocol() or ""
            self.log.connections.append(alpn)
            number = self.log.connections.count("h2")
        sock.settimeout(_POLL_SECONDS)
        try:
            if block == BLOCK_TLS:
                self.stopping.wait()
            elif alpn == "h2":
                _H2Connection(self, sock, number).serve()
            else:
                self._serve_h1(sock)
        except (ssl.SSLError, OSError):
            pass
        finally:
            sock.close()

    def _blocked(self, raw: socket.socket) -> str | None:
        """이 연결을 막을 방법. ClientHello를 엿보고(``MSG_PEEK``) HTTP/2를 제안했을 때만 막는다."""
        if self.h2_block is None:
            return None
        try:
            offers_h2 = _ALPN_H2 in self._client_hello(raw)
        except OSError:
            return None
        if not offers_h2:
            return None
        with self._lock:
            if self.log.connections.count("h2") < self.h2_open:
                return None
            self.blocked.append(time.monotonic())
        return self.h2_block

    def _client_hello(self, raw: socket.socket) -> bytes:
        """ClientHello가 든 첫 TLS 레코드를 꺼내지 않고 읽는다. 나뉘어 오면 다 올 때까지 기다린다."""
        deadline = time.monotonic() + _SEND_SECONDS
        while True:
            data = raw.recv(_TLS_RECORD, socket.MSG_PEEK)
            whole = _TLS_HEADER + int.from_bytes(data[3:_TLS_HEADER])
            if not data or (len(data) >= _TLS_HEADER and len(data) >= whole):
                return data
            if time.monotonic() >= deadline or self.stopping.wait(0.005):
                return data  # 엿보기는 온 만큼 곧바로 돌려준다 — 쉬었다가 다시 본다

    def _range(self, value: str | None) -> tuple[int, int]:
        if not value:
            return 0, self.size - 1
        first, last = value.split("=", 1)[1].split("-")
        return int(first), min(int(last) if last else self.size - 1, self.size - 1)

    def _serve_h1(self, sock: ssl.SSLSocket) -> None:
        pending = b""
        while not self.stopping.is_set():
            if b"\r\n\r\n" not in pending:
                try:
                    data = sock.recv(65536)
                except TimeoutError:
                    continue
                if not data:
                    return
                pending += data
                continue
            head, pending = pending.split(b"\r\n\r\n", 1)
            lines = head.decode("latin-1").split("\r\n")
            path = lines[0].split(" ")[1]
            self.log.paths.append(path)
            if lines[0].startswith("GET "):
                self.h1_at.append(time.monotonic())
                if self.stopping.wait(self.h1_delay):
                    return
            headers = {}
            for line in lines[1:]:
                name, sep, value = line.partition(":")
                if sep:
                    headers[name.strip().lower()] = value.strip()
            first, last = self._range(headers.get("range"))
            status = "206 Partial Content" if "range" in headers else "200 OK"
            head_out = (
                f"HTTP/1.1 {status}\r\nContent-Length: {last - first + 1}\r\n"
                f"Content-Range: bytes {first}-{last}/{self.size}\r\n\r\n"
            )
            body = b"" if lines[0].startswith("HEAD ") else pattern_bytes(first, last)
            _send(sock, head_out.encode("ascii") + body)


class _H2Connection:
    """HTTP/2 연결 하나 — 흐름 제어 창만큼 보내고, 창이 열리면 이어 보낸다."""

    def __init__(self, server: H2TestServer, sock: ssl.SSLSocket, number: int) -> None:
        import h2.config
        import h2.connection

        self.server = server
        self.sock = sock
        self.number = number  # 이 서버에서 몇 번째 HTTP/2 연결인가(1부터)
        self.conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        self.pending: dict[int, memoryview] = {}  # 스트림 → 아직 못 보낸 본문
        self.trickles: dict[int, list] = {}  # 느린 스트림 → [남은 본문, 다음에 보낼 시각]
        self.sent = 0  # 이 연결로 보낸 본문 바이트
        self.stalled = False  # 연결 전체 멎음에 들어갔다

    def serve(self) -> None:
        import h2.events

        if self.server.stopping.wait(self.server.h2_delay):
            return
        self.conn.initiate_connection()
        self._flush()
        while not self.server.stopping.is_set():
            try:
                data = self.sock.recv(65536)
            except TimeoutError:
                data = None
            if data == b"":
                return
            if data:
                for event in self.conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        self._request(event.stream_id, event.headers)
                    elif isinstance(event, h2.events.StreamReset):
                        self.pending.pop(event.stream_id, None)
                        self.trickles.pop(event.stream_id, None)
                    elif isinstance(event, h2.events.ConnectionTerminated):
                        return
            self._trickle()
            self._pump()
            self._flush()

    def _request(self, stream_id: int, raw: list[tuple[bytes | str, bytes | str]]) -> None:
        if self.stalled and self.server.mute_stalled:
            return
        headers = {
            (name.decode() if isinstance(name, bytes) else name): (
                value.decode() if isinstance(value, bytes) else value
            )
            for name, value in raw
        }
        path = headers.get(":path", "/")
        self.server.log.paths.append(path)
        if path == "/silent":
            return
        if path.startswith("/status/"):
            code = path.rsplit("/", 1)[1]
            body = f"status {code}".encode("ascii")
            self.conn.send_headers(
                stream_id, [(":status", code), ("content-length", str(len(body)))]
            )
            self.conn.send_data(stream_id, body, end_stream=True)
            return
        if path == "/redirect":
            self.conn.send_headers(
                stream_id,
                [(":status", "302"), ("location", "/blob"), ("content-length", "0")],
                end_stream=True,
            )
            return
        first, last = self.server._range(headers.get("range"))
        status = "206" if "range" in headers else "200"
        self.conn.send_headers(
            stream_id,
            [
                (":status", status),
                ("content-length", str(last - first + 1)),
                ("content-range", f"bytes {first}-{last}/{self.server.size}"),
            ],
        )
        body = memoryview(pattern_bytes(first, last))
        if path == "/hold":
            self.conn.send_data(stream_id, bytes(body[:_HOLD_BYTES]))
            return
        if path == "/trickle":
            self.trickles[stream_id] = [body, time.monotonic() + self.server.trickle_gap]
            return
        self.pending[stream_id] = body

    def _trickle(self) -> None:
        now = time.monotonic()
        step = self.server.trickle_bytes
        for stream_id, state in list(self.trickles.items()):
            body, due = state
            if now < due or self.conn.local_flow_control_window(stream_id) < step:
                continue
            piece, rest = body[:step], body[step:]
            self.conn.send_data(stream_id, bytes(piece), end_stream=not rest)
            if rest:
                self.trickles[stream_id] = [rest, now + self.server.trickle_gap]
            else:
                del self.trickles[stream_id]

    def _stall(self) -> None:
        if not self.stalled:
            self.stalled = True
            self.server.stalled.append(self.number)

    def _pump(self) -> None:
        if self.server.stall_after == 0 and self.number <= self.server.stall_connections:
            self._stall()  # 응답 머리만 보내고 멎는다
            self._flush()
        while not self.stalled:
            progressed = False
            for stream_id in list(self.pending):
                data = self.pending[stream_id]
                window = min(
                    self.conn.local_flow_control_window(stream_id),
                    self.conn.max_outbound_frame_size,
                )
                if window <= 0:
                    continue
                piece = data[:window]
                end = len(piece) == len(data)
                self.conn.send_data(stream_id, bytes(piece), end_stream=end)
                self.sent += len(piece)
                progressed = True
                if end:
                    del self.pending[stream_id]
                else:
                    self.pending[stream_id] = data[window:]
                stall_after = self.server.stall_after
                stalls = stall_after is not None and self.number <= self.server.stall_connections
                if stalls and self.sent >= stall_after:
                    self._stall()
                    break
            self._flush()
            if progressed and self.server.pace:
                time.sleep(self.server.pace)
            if not progressed:
                return

    def _flush(self) -> None:
        out = self.conn.data_to_send()
        if out:
            _send(self.sock, out)


@contextmanager
def h2_test_server(cert: Path, key: Path, **options: object) -> Iterator[H2TestServer]:
    """``H2TestServer``를 띄워 넘기고, 블록을 나가면 닫는다."""
    with H2TestServer(cert, key, **options) as server:  # type: ignore[arg-type]
        yield server
