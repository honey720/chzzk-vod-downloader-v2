"""벤치마크 HTTPS 서버용 자기 서명 인증서 도우미(`tests.support.tls_segment_server`) 테스트 (#857)."""

import ssl
from pathlib import Path

import pytest

from tests.support.tls_segment_server import make_certificate

# 앞 바이트가 0x00이고 다음 바이트가 0x80보다 작은 일련번호 — 8바이트 고정 인코딩이면 DER 규칙에 어긋난다
_NON_MINIMAL_SERIALS = [
    0x0039_1111_1111_1111,  # 무작위 생성에서 거절이 재현된 앞 두 바이트 0039
    0x001A_1111_1111_1111,  # 무작위 생성에서 거절이 재현된 앞 두 바이트 001a
    0x007F_1111_1111_1111,  # 다음 바이트가 0x80 바로 아래
    0x01,  # 한 바이트로 끝나는 값
]


@pytest.mark.parametrize("serial", _NON_MINIMAL_SERIALS, ids=lambda serial: f"{serial:016x}")
def test_certificate_with_short_serial_loads(tmp_path: Path, serial: int) -> None:
    """make_certificate가 앞 바이트 0x00 · 다음 바이트 0x80 미만인 일련번호면 OpenSSL이 읽어야 한다.

    serial=0x0039111111111111 등
    -> load_cert_chain 성공 · 인증서의 serialNumber == serial
    """
    cert, key = make_certificate(tmp_path, serial=serial)

    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
    decoded = ssl._ssl._test_decode_cert(str(cert))  # noqa: SLF001 — 표준 라이브러리 안의 디코더
    assert int(decoded["serialNumber"], 16) == serial
