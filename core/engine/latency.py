"""다운로드 한 번의 연결 시간 · 첫 응답 시간을 모아 로그 한 줄로 만든다 (#889).

느리다는 제보가 왔을 때 먼 서버 때문인지 느린 회선 때문인지 다운로드 로그로 가리기 위한 값이다.
엔진이 다운로드마다 ``LatencyRecord``를 하나 만들어 요청을 보내는 스레드에 ``recording()``으로 걸고,
전송(``core/engine/transport.py`` · ``multiplex.py``)이 응답마다 libcurl이 잰 시간을 여기에 적는다.

- 연결 시간: TCP 연결을 맺는 데 걸린 시간. 이름 풀이와 TLS는 뺀다 — 서버까지 한 번 오가는 시간에 가장
  가깝다. 프록시를 쓰면 프록시까지의 시간이다. 이 요청이 새로 맺은 연결만 센다
- 첫 응답 시간: 요청을 보내기 시작한 때부터 응답의 첫 바이트까지. 연결 시간은 들어 있지 않다. 응답 머리를
  다 받은 요청만 센다 — libcurl은 연결에 실패한 요청에도 첫 바이트 시각을 0이 아닌 값으로 준다

요청이 어떻게 끝났는지가 아니라 그 시간을 실제로 쟀는지로 센다:

- 다시 보낸 요청은 새 요청으로 센다 — 요청마다 서버까지 오간 시간이 따로 있다
- 응답 머리를 받은 뒤 취소 · 실패한 요청과 4xx · 5xx는 첫 응답에 넣는다 — 서버가 답한 시간은 맞다
- 응답 머리를 다 받기 전에 취소 · 실패한 요청은 첫 응답에 넣지 않는다 — 넣으면 우리가 정한 시간 제한이 서버의
  지연으로 적힌다. 연결을 맺은 뒤였으면 연결 시간에는 넣는다
- 리다이렉트를 따라간 요청은 둘 다 넣지 않는다 — libcurl이 여러 요청의 시간을 더해 둔다
- requests 전송(``CVDV2_HTTP_TRANSPORT=requests``)은 연결 시간을 알려 주지 않아 재지 않는다

주소 · IP · 서버 이름은 받지도 적지도 않는다. 가까운 서버로 연결되므로 서버 IP로 사용자의 대략적인
지역이 드러나고, 사용자가 로그를 이슈에 붙이면 공개된다.
"""

import random
import statistics
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pycurl

MAX_SAMPLES = (
    512  # 중앙값을 내려고 들고 있는 값의 수 — 세그먼트가 아무리 많아도 이만큼(약 16KB)이다
)


class _Samples:
    """값의 수 · 최댓값은 모두 세고, 중앙값은 고르게 뽑은 ``MAX_SAMPLES``개로 낸다.

    넘치면 저수지 표본 추출(지금까지 온 값이 모두 같은 확률로 남게 바꿔 넣는 방법)로 고른다. 앞이나
    뒤의 것만 남기면 받는 동안 지연이 바뀔 때 중앙값이 한쪽으로 치우친다.
    """

    def __init__(self) -> None:
        self.count = 0
        self.largest = 0.0  # 초
        self.kept: list[float] = []  # 초

    def add(self, seconds: float) -> None:
        self.count += 1
        self.largest = max(self.largest, seconds)
        if len(self.kept) < MAX_SAMPLES:
            self.kept.append(seconds)
            return
        place = random.randrange(self.count)
        if place < MAX_SAMPLES:
            self.kept[place] = seconds

    def describe(self) -> str:
        if not self.count:
            return "none"
        median = statistics.median(self.kept) * 1000
        return f"median {median:.1f}ms, max {self.largest * 1000:.1f}ms, samples {self.count}"


class LatencyRecord:
    """다운로드 한 번의 연결 시간 · 첫 응답 시간. 여러 스레드가 함께 적는다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connects = _Samples()
        self._answers = _Samples()

    def add_connect(self, seconds: float) -> None:
        """새로 맺은 연결 하나의 연결 시간(초)을 적는다."""
        with self._lock:
            self._connects.add(seconds)

    def add_answer(self, seconds: float) -> None:
        """요청 하나의 첫 응답 시간(초)을 적는다."""
        with self._lock:
            self._answers.add(seconds)

    def summary(self) -> str:
        """다운로드 로그에 남길 한 줄. 잰 것이 없는 항목은 none이다."""
        with self._lock:
            return (
                f"Latency - Connect: {self._connects.describe()}"
                f" - First response: {self._answers.describe()}"
            )


class RequestLatency:
    """요청 하나의 시간을 easy handle에서 읽어 한 번만 적는다.

    응답을 만드는 스레드에 걸린 ``LatencyRecord``를 잡아 둔다. HTTP/2 풀은 I/O 스레드에서 읽으므로 읽을
    때 찾으면 늦다. 걸린 것이 없으면 아무 일도 하지 않는다.
    """

    __slots__ = ("_record",)

    def __init__(self) -> None:
        self._record: LatencyRecord | None = getattr(_local, "record", None)

    def read(self, easy: "pycurl.Curl", answered: bool) -> None:
        """지금까지 잰 시간을 적는다. 두 번째 호출부터는 아무 일도 하지 않는다.

        응답 머리를 받았거나 요청이 끝났을 때, handle을 닫거나 다시 쓰기 전에 부른다. libcurl 콜백
        안에서는 ``getinfo``를 부를 수 없으므로 콜백 밖에서 부른다.

        Args:
            answered: 응답 머리를 다 받았는가 — 거짓이면 첫 응답 시간을 적지 않는다
        """
        record, self._record = self._record, None
        if record is None:
            return
        import pycurl

        if easy.getinfo(pycurl.REDIRECT_COUNT):
            return  # libcurl이 옮겨 간 요청들의 시간을 더해 둔다 — 한 번의 시간을 알 수 없다
        # 다시 쓴 연결은 NUM_CONNECTS가 0이고, 맺지 못한 연결은 CONNECT_TIME이 0이다
        connected = easy.getinfo(pycurl.CONNECT_TIME)
        if connected and easy.getinfo(pycurl.NUM_CONNECTS):
            record.add_connect(max(connected - easy.getinfo(pycurl.NAMELOOKUP_TIME), 0.0))
        if answered:
            sent = easy.getinfo(pycurl.PRETRANSFER_TIME)
            record.add_answer(max(easy.getinfo(pycurl.STARTTRANSFER_TIME) - sent, 0.0))


_local = threading.local()


@contextmanager
def recording(record: LatencyRecord | None) -> Iterator[None]:
    """이 블록 안에서 호출한 스레드가 보내는 요청의 시간을 record에 적게 한다."""
    previous = getattr(_local, "record", None)
    _local.record = record
    try:
        yield
    finally:
        _local.record = previous
