"""테스트용 루프백 HTTPS 서버 — HTTP/2(ALPN h2)와 HTTP/1.1만 하는 서버 둘 다 (#852).

HTTP/2 전송 풀(``core.engine.multiplex.CurlMultiplexPool``)을 진짜 다중화 연결에 붙여 재려고 쓴다.
asyncio 이벤트 루프를 백그라운드 스레드에서 돌린다. 인증서는 ``tls_segment_server.make_certificate``로
그 자리에서 만든다 — 받는 쪽은 ``REQUESTS_CA_BUNDLE``에 그 인증서를 넣는다.

HTTP/2 판은 ``h2`` 패키지가 있어야 한다(dev 의존성 — #852 승인 대기). HTTP/1.1만 하는 판
(``h2=False``)은 표준 라이브러리만 쓴다.

경로:

- ``/blob`` — 길이 ``size``의 무늬 본문. ``Range``를 따르면 206
- ``/trickle`` — 같은 본문을 ``trickle_bytes``씩 ``trickle_gap``초마다 보낸다(느리게 흐르는 스트림)
- ``/hold`` — 머리와 본문 조금만 보내고 그 스트림은 멈춘다
- ``/status/<코드>`` — 그 상태 코드와 짧은 본문
- ``/redirect`` — ``/blob``으로 302

``stall_after``를 주면 첫 연결이 그만큼 보낸 뒤 그 연결에서 더 보내지 않는다(연결 전체 멎음).
"""

import asyncio
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

_PATTERN = bytes(range(256)) * 4096  # 1MB 무늬 — 위치마다 값이 달라 어긋난 바이트를 잡는다
_HOLD_BYTES = 16 * 1024  # /hold가 멈추기 전에 보내는 본문(바이트)
_START_SECONDS = 10.0  # 서버가 뜨기를 기다리는 한도(초)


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

    connections: list[str] = field(default_factory=list)  # 연결마다 협상된 ALPN(없으면 "")
    paths: list[str] = field(default_factory=list)  # 받은 요청 경로 차례대로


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
        trickle_bytes: int = 1024,
        trickle_gap: float = 0.2,
    ) -> None:
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(str(cert), str(key))
        self._context.set_alpn_protocols(["h2", "http/1.1"] if h2 else ["http/1.1"])
        self.size = size
        self.stall_after = stall_after
        self.trickle_bytes = trickle_bytes
        self.trickle_gap = trickle_gap
        self.log = ServerLog()
        self.port = 0
        self._loop = asyncio.new_event_loop()
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)

    def url(self, path: str = "/blob") -> str:
        """이 서버의 주소."""
        return f"https://127.0.0.1:{self.port}{path}"

    def __enter__(self) -> "H2TestServer":
        self._thread.start()
        started = asyncio.run_coroutine_threadsafe(self._start(), self._loop)
        started.result(_START_SECONDS)
        return self

    def __exit__(self, *exc: object) -> None:
        asyncio.run_coroutine_threadsafe(self._stop(), self._loop).result(_START_SECONDS)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(_START_SECONDS)
        self._loop.close()

    async def _start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._context)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for writer in list(self._writers):
            writer.close()
        # 연결마다 도는 작업을 끝까지 거둔다 — 남기면 루프를 닫을 때 경고가 난다
        current = asyncio.current_task()
        tasks = [task for task in asyncio.all_tasks() if task is not current]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ 연결

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        alpn = writer.get_extra_info("ssl_object").selected_alpn_protocol() or ""
        self.log.connections.append(alpn)
        number = len(self.log.connections)
        try:
            if alpn == "h2":
                await _H2Connection(self, reader, writer, number).serve()
            else:
                await self._serve_h1(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    def _range(self, value: str | None) -> tuple[int, int]:
        if not value:
            return 0, self.size - 1
        first, last = value.split("=", 1)[1].split("-")
        return int(first), min(int(last) if last else self.size - 1, self.size - 1)

    async def _serve_h1(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            path = lines[0].split(" ")[1]
            self.log.paths.append(path)
            headers = {}
            for line in lines[1:]:
                name, sep, value = line.partition(":")
                if sep:
                    headers[name.strip().lower()] = value.strip()
            first, last = self._range(headers.get("range"))
            status = "206 Partial Content" if "range" in headers else "200 OK"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: {last - first + 1}\r\n"
                f"Content-Range: bytes {first}-{last}/{self.size}\r\n\r\n".encode("ascii")
            )
            writer.write(pattern_bytes(first, last))
            await writer.drain()


class _H2Connection:
    """HTTP/2 연결 하나 — 흐름 제어 창만큼 보내고, 창이 열리면 이어 보낸다."""

    def __init__(
        self,
        server: H2TestServer,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        number: int,
    ) -> None:
        import h2.config
        import h2.connection

        self.server = server
        self.reader = reader
        self.writer = writer
        self.number = number  # 이 서버에서 몇 번째 연결인가(1부터)
        self.conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        self.pending: dict[int, memoryview] = {}  # 스트림 → 아직 못 보낸 본문
        self.held: set[int] = set()  # 본문을 다 보내지 않고 멈춘 스트림(/hold)
        self.sent = 0  # 이 연결로 보낸 본문 바이트
        self.stalled = False  # 연결 전체 멎음에 들어갔다

    async def serve(self) -> None:
        import h2.events

        self.conn.initiate_connection()
        await self._flush()
        while True:
            data = await self.reader.read(65536)
            if not data:
                return
            for event in self.conn.receive_data(data):
                if isinstance(event, h2.events.RequestReceived):
                    self._request(event.stream_id, event.headers)
                elif isinstance(event, h2.events.StreamReset):
                    self.pending.pop(event.stream_id, None)
                elif isinstance(event, h2.events.ConnectionTerminated):
                    return
            await self._flush()
            await self._pump()

    def _request(self, stream_id: int, raw: list[tuple[bytes | str, bytes | str]]) -> None:
        headers = {
            (name.decode() if isinstance(name, bytes) else name): (
                value.decode() if isinstance(value, bytes) else value
            )
            for name, value in raw
        }
        path = headers.get(":path", "/")
        self.server.log.paths.append(path)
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
            self.held.add(stream_id)
            return
        if path == "/trickle":
            asyncio.ensure_future(self._trickle(stream_id, body))
            return
        self.pending[stream_id] = body

    async def _trickle(self, stream_id: int, body: memoryview) -> None:
        step = self.server.trickle_bytes
        while body:
            await asyncio.sleep(self.server.trickle_gap)
            if self.conn.local_flow_control_window(stream_id) < step:
                continue
            piece, body = body[:step], body[step:]
            self.conn.send_data(stream_id, bytes(piece), end_stream=not body)
            await self._flush()

    async def _pump(self) -> None:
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
                if stall_after is not None and self.number == 1 and self.sent >= stall_after:
                    self.stalled = True
                    break
            await self._flush()
            if not progressed:
                return

    async def _flush(self) -> None:
        out = self.conn.data_to_send()
        if out:
            self.writer.write(out)
            await self.writer.drain()


@contextmanager
def h2_test_server(cert: Path, key: Path, **options: object) -> Iterator[H2TestServer]:
    """``H2TestServer``를 띄워 넘기고, 블록을 나가면 닫는다."""
    with H2TestServer(cert, key, **options) as server:  # type: ignore[arg-type]
        yield server
