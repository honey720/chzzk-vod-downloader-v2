"""받기 루프가 본문을 읽는 단위를 정한다 (#877).

받기 루프는 조각 하나마다 상태 확인 · 파일 쓰기 · 받은 양 계산을 한다. 조각이 작으면 빠른 회선에서
그 일이 최고 속도를 정하고, 조각이 차기를 기다리기만 하면 느린 연결에서 일시정지 · 진행 표시 · 저속
판정이 늦어진다. 그래서 큰 조각을 읽되, 잠깐 기다려도 차지 않으면 받은 만큼 먼저 받는다.
"""

from collections.abc import Iterator

from core.engine.transport import CurlResponse, TransportResponse

CHUNK_BYTES = 128 * 1024  # 128KB — 한 번에 읽는 최대 크기
# 8KB — CHUNK_BYTES가 차지 않아도 먼저 받는 최소 크기. 조각을 키우기 전의 크기라, 느린 연결에서는
# 조각을 받는 간격이 그때와 같다
EARLY_BYTES = 8 * 1024


def read_body(response: TransportResponse) -> Iterator[bytes]:
    """응답의 본문을 받기 루프에 맞는 크기로 읽는다.

    pycurl 응답(HTTP/1.1 · HTTP/2)은 ``CHUNK_BYTES``까지 모아 읽고, 느리면 ``EARLY_BYTES`` 이상 받은
    만큼 먼저 준다. 그 밖의 응답(requests 전송)은 조각이 다 차야 주므로 ``EARLY_BYTES``씩 읽는다.
    예외는 ``iter_content``와 같다.
    """
    if isinstance(response, CurlResponse):
        return response.iter_content(CHUNK_BYTES, early=EARLY_BYTES)
    return response.iter_content(chunk_size=EARLY_BYTES)
