"""다운로드 파트 크기 결정·구간 분할 유틸.

download/download.py에서 이동한 순수 함수 (#50).
"""

from collections.abc import Sequence

from core.models.content import ContentType

MIN_PARTS = 4  # 작은 파일을 나누는 파트 수 — 엔진이 처음 여는 연결 수와 같다 (#207)
MIN_PART_SIZE = 1024 * 1024  # 1MB — 더 잘게 나누면 요청마다 드는 응답 대기의 비중이 커진다 (#207)


def decide_part_size(content_type: str, resolution: int) -> int:
    """
    해상도에 따라 파트 크기 가중치를 달리 부여한다.

    테스트를 위해 DownloadThread._decide_part_size에서 분리한 순수 함수 (#27).
    클립은 해상도와 관계없이 1MB다. 클립 값은 ``ContentType``에서 읽는다 — 엔진에 오는 값은
    URL의 ``"clips"``가 아니라 공유 데이터가 ``ContentType``을 거쳐 내는 값이다. 문자열을 따로
    적어 두면 한쪽만 바뀌었을 때 분기가 소리 없이 닿지 않는다 (#584).

    Args:
        content_type: 공유 데이터의 컨텐츠 타입 값(``ContentType``의 value)
        resolution: 세로 해상도(px)
    """
    base_part_size = 1024 * 1024  # 1MB
    if content_type == ContentType.CHZZK_CLIP.value:
        return base_part_size * 1
    elif resolution == 144:
        return base_part_size * 1
    elif resolution in [360, 480]:
        return base_part_size * 2
    elif resolution == 720:
        return base_part_size * 5
    else:
        return base_part_size * 10


def shrink_part_size(part_size: int, spans: Sequence[tuple[int, int]]) -> int:
    """받을 양이 적어 파트가 ``MIN_PARTS``개보다 적으면 파트 크기를 줄여 돌려준다 (#207).

    파트가 하나면 연결도 하나만 쓴다. 이미 ``MIN_PARTS``개 이상으로 나뉘면 ``part_size``
    그대로다. 줄인 크기는 받는 바이트 합의 1/``MIN_PARTS``이고 ``MIN_PART_SIZE``보다 작아지지
    않는다 — 4MB보다 작으면 파트가 ``MIN_PARTS``개보다 적을 수 있다. 파일 전체 크기가 아니라
    합을 쓰므로, 떨어진 범위가 여럿이어도 줄여서 늘어나는 요청은 3개를 넘지 않는다.

    Args:
        part_size: 해상도로 정한 파트 크기(바이트, ``decide_part_size``)
        spans: 받을 바이트 범위 (start, end) 목록 — 양 끝 포함, 서로 겹치지 않는다
    """
    sizes = [last - first + 1 for first, last in spans]
    if sum(-(-size // part_size) for size in sizes) >= MIN_PARTS:
        return part_size
    return min(part_size, max(MIN_PART_SIZE, -(-sum(sizes) // MIN_PARTS)))


def split_ranges(total_size: int, part_size: int) -> list[tuple[int, int]]:
    """
    total_size 바이트를 part_size 단위의 (start, end) 구간 목록으로 분할한다.

    테스트를 위해 DownloadThread.run의 인라인 계산에서 분리한 순수 함수 (#27).
    """
    return [
        (i * part_size, min((i + 1) * part_size - 1, total_size - 1))
        for i in range((total_size + part_size - 1) // part_size)
    ]


def split_span(first: int, last: int, part_size: int) -> list[tuple[int, int]]:
    """바이트 범위 first~last(양 끝 포함)를 part_size 단위의 (start, end) 목록으로 나눈다 (#309).

    ``split_ranges``가 0부터 시작하는 범위만 나누는 것과 달리 파일 중간의 범위를 나눈다.
    """
    return [
        (start, min(start + part_size - 1, last)) for start in range(first, last + 1, part_size)
    ]
