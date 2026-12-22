"""벤치마크용 루프백 HTTPS 세그먼트 서버 — 별 프로세스로 띄운다 (#396).

전송 벤치마크(``tests/bench/engine/test_transport_bench.py``)가 쓴다. 서버를 받는 쪽과 다른
프로세스로 띄워 받는 쪽 CPU 시간에 서버 몫이 섞이지 않게 한다.

인증서는 그 자리에서 만든 자기 서명 인증서다(주체 대체 이름 IP 127.0.0.1). pycryptodome(이미
의존성이다)으로 RSA 키를 만들고 X.509 인증서를 DER로 직접 엮는다 — 키 파일을 저장소에 두지
않는다. 받는 쪽은 ``REQUESTS_CA_BUNDLE``에 이 인증서를 넣어 확인을 켠 채로 받는다.

서버는 모든 GET에 같은 본문(``size``바이트)을 200으로 답한다. ``pace``를 주면 연결 하나가 초당
그 바이트만큼만 보내고(CDN 한 연결의 속도 흉내), ``ttfb``를 주면 머리를 보내기 전에 그 시간을
쉰다(요청 왕복 흉내).

실행: ``python -m tests.support.tls_segment_server <인증서> <키> <size> <pace> <ttfb>`` —
듣는 포트를 표준 출력 첫 줄에 적는다.
"""

import datetime
import os
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA
from Crypto.Signature import pkcs1_15

_PACE_STEP = 64 * 1024  # 속도를 줄 때 한 번에 보내는 바이트 — 그만큼 보내고 쉰다
_BACKLOG = 128  # 듣기 대기열 길이 — 작업자가 한꺼번에 연결해도 거절하지 않는다(기본 5)
_KEY_BITS = 2048  # 인증서 RSA 키 길이(비트)
_VALID_DAYS = 2  # 인증서 유효 기간(일) — 벤치마크 한 번만 쓴다

# X.509에 쓰는 객체 식별자(DER로 인코딩한 값)
_OID_SHA256_RSA = bytes.fromhex("2a864886f70d01010b")  # sha256WithRSAEncryption
_OID_COMMON_NAME = bytes.fromhex("550403")  # commonName
_OID_SUBJECT_ALT_NAME = bytes.fromhex("551d11")  # subjectAltName
_OID_BASIC_CONSTRAINTS = bytes.fromhex("551d13")  # basicConstraints


def _tlv(tag: int, value: bytes) -> bytes:
    """DER 값 하나(태그 · 길이 · 값)를 만든다."""
    length = len(value)
    if length < 0x80:
        size = bytes([length])
    else:
        raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
        size = bytes([0x80 | len(raw)]) + raw
    return bytes([tag]) + size + value


def _seq(*items: bytes) -> bytes:
    return _tlv(0x30, b"".join(items))


def _utc(moment: datetime.datetime) -> bytes:
    return _tlv(0x17, moment.strftime("%y%m%d%H%M%SZ").encode("ascii"))


def _der_integer(value: int) -> bytes:
    """음이 아닌 정수를 DER INTEGER 값 바이트로 만든다.

    DER은 정수를 가장 짧은 길이로 인코딩하라고 정한다. 길이를 고정하면 앞 바이트가 0x00이고 다음
    바이트가 0x80보다 작은 값이 규칙에 어긋나 OpenSSL이 인증서를 거절한다(#857). 맨 앞 비트가 1이면
    음수로 읽히지 않게 0x00 한 바이트를 앞에 붙인다.
    """
    return value.to_bytes(value.bit_length() // 8 + 1, "big")


def _build_certificate(
    subject: str, issuer: str, public: bytes, signer: RSA.RsaKey, serial: int, *extensions: bytes
) -> bytes:
    """X.509 v3 인증서를 DER로 만들고 signer로 서명한다. subject · issuer는 commonName이다."""
    algorithm = _seq(_tlv(0x06, _OID_SHA256_RSA), _tlv(0x05, b""))
    now = datetime.datetime.now(datetime.UTC)
    validity = _seq(
        _utc(now - datetime.timedelta(hours=1)), _utc(now + datetime.timedelta(days=_VALID_DAYS))
    )
    tbs = _seq(
        _tlv(0xA0, _tlv(0x02, b"\x02")),  # 판 v3
        _tlv(0x02, _der_integer(serial)),
        algorithm,
        _name(issuer),
        validity,
        _name(subject),
        public,
        _tlv(0xA3, _seq(*extensions)),
    )
    signature = pkcs1_15.new(signer).sign(SHA256.new(tbs))
    return _seq(tbs, algorithm, _tlv(0x03, b"\x00" + signature))


def _name(common: str) -> bytes:
    return _seq(_tlv(0x31, _seq(_tlv(0x06, _OID_COMMON_NAME), _tlv(0x0C, common.encode("ascii")))))


def _ca_extension() -> bytes:
    """basicConstraints cA TRUE — 인증서를 신뢰 시작점으로 쓴다."""
    return _seq(_tlv(0x06, _OID_BASIC_CONSTRAINTS), _tlv(0x04, _seq(_tlv(0x01, b"\xff"))))


def _loopback_extension() -> bytes:
    """subjectAltName IP 127.0.0.1."""
    alt_name = _seq(_tlv(0x87, bytes([127, 0, 0, 1])))  # iPAddress
    return _seq(_tlv(0x06, _OID_SUBJECT_ALT_NAME), _tlv(0x04, alt_name))


def _random_serial() -> int:
    return (int.from_bytes(os.urandom(8), "big") >> 1) or 1  # 일련번호는 양수여야 한다


def _write_pem(path: Path, der: bytes) -> Path:
    path.write_text(ssl.DER_cert_to_PEM_cert(der), encoding="ascii")
    return path


def make_certificate(directory: Path, serial: int | None = None) -> tuple[Path, Path]:
    """127.0.0.1용 자기 서명 인증서와 키를 directory에 PEM으로 쓴다.

    Args:
        serial: 인증서 일련번호(양의 정수). 주지 않으면 63비트 무작위 값을 쓴다

    Returns:
        (인증서 경로, 키 경로)
    """
    key = RSA.generate(_KEY_BITS)
    der = _build_certificate(
        "127.0.0.1",
        "127.0.0.1",
        key.publickey().export_key("DER"),
        key,
        _random_serial() if serial is None else serial,
        _ca_extension(),
        _loopback_extension(),
    )
    cert_path = _write_pem(directory / "segment-cert.pem", der)
    key_path = directory / "segment-key.pem"
    key_path.write_bytes(key.export_key("PEM", pkcs=8))
    return cert_path, key_path


def make_issued_certificate(directory: Path) -> tuple[Path, Path, Path]:
    """테스트 CA와, 그 CA가 서명한 127.0.0.1용 서버 인증서 · 키를 directory에 PEM으로 쓴다 (#847).

    서버 인증서에 해지 목록 주소를 넣지 않는다. 해지를 조회하는 TLS(Windows Schannel 기본값)는 해지
    상태를 알 수 없어 이 인증서를 거절한다. 자기 서명 인증서는 신뢰 시작점이라 해지를 조회하지 않는다.

    Returns:
        (CA 인증서 경로, 서버 인증서 경로, 서버 키 경로)
    """
    ca_key, key = RSA.generate(_KEY_BITS), RSA.generate(_KEY_BITS)
    ca_name = "CVDv2 test CA"
    ca_public = ca_key.publickey().export_key("DER")
    ca = _build_certificate(ca_name, ca_name, ca_public, ca_key, _random_serial(), _ca_extension())
    issued = _build_certificate(
        "127.0.0.1",
        ca_name,
        key.publickey().export_key("DER"),
        ca_key,
        _random_serial(),
        _loopback_extension(),
    )
    key_path = directory / "issued-key.pem"
    key_path.write_bytes(key.export_key("PEM", pkcs=8))
    return (
        _write_pem(directory / "issuer-cert.pem", ca),
        _write_pem(directory / "issued-cert.pem", issued),
        key_path,
    )


def serve(cert: str, key: str, size: int, pace: float, ttfb: float) -> None:
    """HTTPS 세그먼트 서버를 띄우고 듣는 포트를 표준 출력에 적은 뒤 멈출 때까지 답한다."""
    body = os.urandom(size)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — 부모 이름
            return

        def do_GET(self) -> None:  # noqa: N802 — http.server 이름
            if ttfb:
                time.sleep(ttfb)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "video/mp4")
            self.end_headers()
            if not pace:
                self.wfile.write(body)
                return
            for offset in range(0, len(body), _PACE_STEP):
                self.wfile.write(body[offset : offset + _PACE_STEP])
                time.sleep(_PACE_STEP / pace)

    class Server(ThreadingHTTPServer):
        request_queue_size = _BACKLOG
        daemon_threads = True

    server = Server(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    # TLS 핸드셰이크는 연결마다 그 처리 스레드에서 한다 — 받아들이는 스레드 하나에서 차례로
    # 하면 한꺼번에 들어온 연결이 대기열에 쌓인다
    server.socket = context.wrap_socket(
        server.socket, server_side=True, do_handshake_on_connect=False
    )
    sys.stdout.write(f"{server.server_address[1]}\n")
    sys.stdout.flush()
    server.serve_forever()


if __name__ == "__main__":
    serve(sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), float(sys.argv[5]))
