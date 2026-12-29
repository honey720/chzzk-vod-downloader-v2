"""구간 편집 창의 뷰모델 — 기준값 조회 · 행 해석 · 검증 · 카드에 쓰기 (#309).

구간 편집 창(``app/views/section_dialog.py``)은 이 뷰모델만 본다. 타임코드 해석과 구간
검증은 core의 기존 계약(``core/sections/timecode.py`` · ``core/sections/selections.py``)을 그대로
부른다 — 규칙을 여기서 다시 구현하지 않는다. 엔진이 다운로드를 시작할 때 같은 함수로 다시
검증하므로, 여기서 통과한 구간은 같은 프레임률 · 같은 길이에서 엔진도 통과시킨다.

행은 ``TimeRange``가 아니라 글자 둘(시작 · 끝)로 든다. ``TimeRange``는 시작 < 끝이 아니면
만들 수 없어 틀린 입력을 들고 있을 수 없다. 확인할 때만 ``TimeRange``로 바꾼다.

**전체 구간 하나 = 구간 없음.** 창은 구간이 없는 카드를 "처음 ~ 끝" 한 행으로 보여 주고,
확인할 때 행이 그 한 행뿐이면 카드에 빈 튜플을 쓴다 — 전체 다운로드는 구간 다운로드
경로(받은 뒤 자르기)가 아니라 기존 경로로 간다.
"""

import logging
import threading
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication, QObject, Qt, QThreadPool, QTimer, Signal

import app.section_input.basis as section_basis
from app.system.platform_adapter import background_work
from app.system.process_memory import log_process_memory
from app.system.thread_handoff import emit_from_worker, start_job
from app.section_input.basis import SectionBasis
from app.system.user_activity import user_interacting
from app.viewmodels.content_item import (
    SECTION_CHECK_PENDING,
    SECTION_CHECK_UNVERIFIED,
    ContentItem,
)
from core.media.mp4 import Mp4Error
from core.models.download_state import DownloadState
from core.media.mp4_index import Mp4Head, PendingMp4Head
from core.models.plan import TimeRange
from core.utils.rest_break import resting_while
from core.sections.mp4_ranges import sections_file_size
from core.sections.mp4_sizes import moov_sections_file_size
from core.utils.stop import StopRequested, check_stop, stoppable
from core.sections.selections import (
    MAX_SELECTIONS,
    SELECTION_DUPLICATE,
    SELECTION_ORDER,
    SELECTION_OUT_OF_RANGE,
    SELECTION_TOO_MANY,
    SELECTION_TOO_SHORT,
    reaches_end,
    validate_selections,
)
from core.sections.timecode import (
    TIMECODE_FIELD_OUT_OF_RANGE,
    TIMECODE_FRAME_OUT_OF_RANGE,
    TIMECODE_INVALID_FORMAT,
    TimecodeError,
    format_milliseconds,
    format_timecode,
    frame_index,
    frame_rate,
    frames_per_second,
    parse_timecode,
)

logger = logging.getLogger(__name__)

STATE_LOADING = "loading"  # 기준값을 조회하는 중 — 입력을 받지 않는다
STATE_READY = "ready"  # 조회가 끝났다 — 편집할 수 있다
STATE_FAILED = "failed"  # 조회가 실패했다 — 편집할 수 없다

START, END = 0, 1  # 행의 칸 번호

SHOW_NOW = "now"  # 치는 도중에도 바로 띄운다
SHOW_ON_LEAVE = "leave"  # 칸을 떠나거나 Enter를 칠 때 띄운다

# 치고 있는 칸의 오류를 언제 띄우는가 — 오류 키 → (시작 칸을 칠 때, 끝 칸을 칠 때).
#
# 숫자는 오른쪽부터 채워져 칠수록 값이 커지기만 한다(프레임률 10 이상). 그래서 "너무 크다"는
# 오류는 더 쳐도 풀리지 않아 바로 띄우고, "아직 작다"와 "자리 값이 넘쳤다"는 더 치면 풀릴 수
# 있어 칸을 떠날 때 띄운다.
#
# 이 표는 **치고 있는 행**에만 쓴다. 치고 있지 않은 행의 오류(다른 행의 값 때문에 생긴 중복
# 등)와 창을 열 때의 오류는 언제나 바로 띄운다. 오류가 사라지는 것도 언제나 바로다. 띄우지
# 않은 오류도 확인 버튼은 막는다(``canCommit``).
ERROR_TIMING: dict[str, tuple[str, str]] = {
    # 영상 길이 초과 — 더 쳐도 커지기만 한다. 단 **끝만** 영상 끝을 넘은 것은 오류로 띄우지
    # 않는다: 치는 동안에는 안내로 알리고, 칸을 떠나면 영상 끝으로 맞춘다(_endOverflows)
    SELECTION_OUT_OF_RANGE: (SHOW_NOW, SHOW_NOW),
    SELECTION_ORDER: (SHOW_NOW, SHOW_ON_LEAVE),  # 시작이 끝을 넘음 / 끝이 아직 시작에 못 미침
    SELECTION_TOO_SHORT: (SHOW_NOW, SHOW_ON_LEAVE),
    SELECTION_DUPLICATE: (SHOW_ON_LEAVE, SHOW_ON_LEAVE),  # 치는 도중 다른 행과 잠깐 같아진다
    SELECTION_TOO_MANY: (SHOW_NOW, SHOW_NOW),
    # 초 · 분 60 이상, 프레임 ≥ 프레임률 — 치고 있는 칸의 것은 오류로 띄우지 않는다: 치는 동안에는
    # 안내로 알리고, 칸을 떠나면 최대값으로 맞춘다(_fieldOverflows). 여기까지 오는 것은 치고 있지
    # 않은 칸에 남은 넘침뿐이다
    TIMECODE_FIELD_OUT_OF_RANGE: (SHOW_ON_LEAVE, SHOW_ON_LEAVE),
    TIMECODE_FRAME_OUT_OF_RANGE: (SHOW_ON_LEAVE, SHOW_ON_LEAVE),
    TIMECODE_INVALID_FORMAT: (SHOW_ON_LEAVE, SHOW_ON_LEAVE),
}

# 시각 하나의 입력은 칸 둘이다(app/widgets/timecode_edit.py의 TimePointEdit) — 오류를 어느
# 칸에 칠할지 가리키는 이름
_TOP_MINUTE_SECOND = 59  # 분 · 초 칸의 최대값 — 넘으면 이 값으로 맞춘다

PART_CLOCK = "clock"  # 시분초 칸
PART_FRAME = "frame"  # 프레임 칸
_BOTH_PARTS = (PART_CLOCK, PART_FRAME)

# 창이 받는 타임코드의 칸 수 — HH:MM:SS:FF. parse_timecode는 짧은 형태(MM:SS 등)도 받지만
# 창은 네 칸만 받는다(오너 결정)
_TIMECODE_FIELDS = 4

# 두 프레임률을 같은 것으로 보는 상대 오차의 상한 — 1%. 목록의 선언값(60.0)과 조회로 정한
# 값(60000/1001)의 차이는 0.1%이고, 30과 60 같은 실제 변경은 이보다 훨씬 크다
_SAME_RATE_TOLERANCE = Fraction(1, 100)


# 받은 moov를 들고 있는 카드 — 앱 전체에서 하나뿐이다. 약한 참조라 카드가 사라지면 함께 사라진다
_head_owner: weakref.ref | None = None


# 색인이 사라진 뒤 프로세스 메모리를 적기까지 두는 틈(ms). 약한 참조의 알림은 객체가 사라지기
# **시작할 때** 온다 — 그 순간에는 색인이 쥔 메모리가 아직 풀리지 않았다(수백만 개의 값을
# 놓는 데 수백 ms가 걸린다)
INDEX_RELEASE_LOG_DELAY_MS = 1000


class _IndexReleaseReporter(QObject):
    """moov 색인이 메모리에서 사라진 뒤 프로세스 메모리를 로그에 남긴다 (#309).

    앱이 참조를 놓은 시점이 아니라 **마지막 참조가 사라진 뒤**에 적는다 — 다른 곳(엔진 등)이
    쥐고 있으면 줄이 남지 않는다. 마지막 참조는 어느 스레드에서든 사라질 수 있어, 알림을
    큐 연결 시그널로 메인 스레드에 넘긴 뒤 타이머로 틈을 두고 적는다.
    """

    _released = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._watching: set[int] = set()  # 걸어 둔 moov의 id — 같은 것을 두 번 걸지 않는다
        # 엔진의 실행 스레드에서도 걸린다(#818) — 검사와 등록 사이에 다른 스레드가 끼지 않게
        self._lock = threading.Lock()
        self._released.connect(self._onReleased, Qt.ConnectionType.QueuedConnection)

    def watch(self, head) -> None:
        """그 색인이 사라지면 적게 한다. 같은 것을 두 번 걸지 않는다.

        해석한 색인(``Mp4Head``)에만 건다 — 아직 해석하지 않은 것(``PendingMp4Head``)은 수십
        MB라 놓여도 줄을 남기지 않는다.
        """
        key = id(head)
        if head is None or isinstance(head, PendingMp4Head):
            return
        with self._lock:
            if key in self._watching:
                return
            try:
                watcher = weakref.finalize(head, self._onDying, key)
            except TypeError:
                return  # 약한 참조를 걸 수 없는 대역 등 — 적지 않는다
            watcher.atexit = False  # 앱이 끝날 때는 적지 않는다
            self._watching.add(key)

    def _onDying(self, key: int) -> None:
        """마지막 참조가 사라졌다 — 그 참조를 놓은 스레드에서 불린다. 알림만 넘긴다."""
        with self._lock:
            self._watching.discard(key)
        emit_from_worker(self._released.emit)

    def _onReleased(self) -> None:
        QTimer.singleShot(INDEX_RELEASE_LOG_DELAY_MS, _log_index_released)


def _log_index_released() -> None:
    log_process_memory("색인을 놓은 뒤")


_index_release_reporter: _IndexReleaseReporter | None = None


_index_release_reporter_lock = (
    threading.Lock()
)  # 알리미를 한 번만 만든다 — 처음 부르는 스레드가 여럿일 수 있다


def watch_section_head(head) -> None:
    """그 moov 색인이 메모리에서 사라지면 프로세스 메모리를 적게 한다.

    어느 스레드에서 불러도 된다 — 엔진이 만든 색인은 실행 스레드에서 걸린다(#818,
    ``DownloadService(index_watcher=...)``). 색인에는 약한 참조만 건다. 알리미는 처음 부른
    스레드와 상관없이 메인 스레드에 둔다 — 그래야 큐 연결 알림이 메인 스레드에서 배달된다.
    """
    global _index_release_reporter
    with _index_release_reporter_lock:
        if _index_release_reporter is None:
            reporter = _IndexReleaseReporter()
            app = QCoreApplication.instance()
            if app is not None and reporter.thread() is not app.thread():
                reporter.moveToThread(app.thread())
            _index_release_reporter = reporter
    _index_release_reporter.watch(head)


def section_file_bytes_of(head, selections) -> int | None:
    """그 moov로 본, 구간마다 만들어질 파일 크기의 합(추정) (#309). 알 수 없으면 None.

    카드가 크기로 적는 값이다 — 저장소에 생길 구간 파일 크기의 합. 겹치는 자리는 구간마다
    센다(``core.sections.mp4_ranges.sections_file_size``). 받을 양(전송량)과는 다른 값이다.

    head가 아직 해석하지 않은 moov(``PendingMp4Head``)면 **색인을 만들지 않고** 표에서 구간에
    닿는 샘플만 찾아 센다(``core.sections.mp4_sizes``) — 긴 영상의 색인은 만드는 데만 몇 초가
    걸린다. 값은 색인으로 센 것과 같다. moov가 없거나 구간이 그 영상에 맞지 않거나 부분 파일을
    만들 수 없는 배치면 None이다.
    """
    wanted = list(selections)
    if not wanted:
        return None
    try:
        if isinstance(head, PendingMp4Head):
            raw = head.raw
            if raw is not None:
                return moov_sections_file_size(raw, wanted)
            head = head.peek()  # 그사이 다른 쪽(엔진)이 색인을 만들었다 — 그것으로 센다
        index = getattr(head, "index", None)
        if index is None:
            return None
        return sections_file_size(index, wanted)
    except (ValueError, Mp4Error):
        return None  # 구간이 그 영상에 맞지 않는다 · 부분 파일을 만들 수 없다


def keep_section_head(item: ContentItem, base_url: str, head) -> None:
    """구간을 정하며 받은 moov를 카드에 둔다 — 다운로드를 시작할 때 엔진에 넘긴다 (#309).

    **한 번에 한 카드의 것만 든다.** 긴 영상의 moov는 수십 MB이고, 해석된 색인이면 훨씬 크다
    (8시간 60fps에서 약 770MB — 샘플마다의 시각 · 위치 · 크기). 다른 카드가 들고 있던 것은
    여기서 버린다.
    head가 None이면 이 카드의 것을 버린다.

    Args:
        base_url: 그 moov를 받은 주소 — 다운로드를 시작할 때의 주소와 같을 때만 넘긴다
    """
    global _head_owner
    owner = _head_owner() if _head_owner is not None else None
    if owner is not None and owner is not item:
        owner.section_head = None
    item.section_head = (base_url, head) if head is not None else None
    _head_owner = weakref.ref(item) if head is not None else None


def take_section_head(item: ContentItem) -> Mp4Head | PendingMp4Head | None:
    """카드에 둔 moov를 꺼낸다 — 카드에서는 비운다. 넘길 수 없으면 None.

    그 moov를 받은 주소가 지금의 주소와 같을 때만 돌려준다 — 해상도가 바뀌었으면 다른 파일의
    moov다. 꺼낸 뒤에는 엔진이 들고, 다운로드가 끝나면 엔진과 함께 사라진다.
    """
    kept = getattr(item, "section_head", None)
    item.section_head = None
    if kept is None:
        return None
    base_url, head = kept
    return head if base_url == item.base_url else None


def declared_frame_rate(rep) -> Fraction | None:
    """해상도 목록의 한 항목이 든 선언 프레임률. 없으면 None.

    항목의 값은 조회 때 응답에서 읽은 소수다(마스터 플레이리스트의 FRAME-RATE ·
    매니페스트의 frameRate, #318). 분모 1001까지의 가까운 비로 옮긴다.
    """
    declared = getattr(rep, "frame_rate", None)
    if not declared or declared <= 0:
        return None
    return Fraction(declared).limit_denominator(1001)


def same_frame_rate(first: Fraction, second: Fraction) -> bool:
    """두 프레임률이 같은 프레임 격자를 뜻하는지 — 상대 오차 1% 안이면 같다."""
    return abs(first - second) <= max(first, second) * _SAME_RATE_TOLERANCE


# 시각이 두 프레임의 "정확히 가운데"인지 가릴 때의 여유(프레임 단위). 시각은 float라 60fps의
# 31번 프레임(31/60초)에 30을 곱해도 15.5가 꼭 나오지 않는다 — 이만큼 안이면 가운데로 본다
_MIDPOINT_SLACK = Fraction(1, 10**6)
_HALF = Fraction(1, 2)


def _refit_frame(seconds: float, rate: Fraction, edge: str) -> int:
    """시각을 그 프레임률의 프레임 번호로 옮긴다 — 가장 가까운 프레임, 가운데면 구간이 넓어지는 쪽.

    두 프레임의 정확히 가운데에 오는 시각(60fps의 홀수 프레임을 30fps로 옮길 때)은 시작이면
    앞 프레임, 끝이면 뒤 프레임이다 — 고른 장면이 잘리지 않는다. 엔진이 실제 프레임을 고르는
    규칙(``core.sections.timecode.snap_to_frame``)과 같은 방향이다. ``frame_index``의 반올림은
    가운데에서 짝수 쪽으로 가(31 → 16 · 33 → 16) 시작과 끝의 방향이 뒤섞였다.

    Args:
        edge: ``"start"`` 또는 ``"end"``
    """
    position = Fraction(seconds) * rate
    before = position.numerator // position.denominator
    inside = position - before
    if abs(inside - _HALF) <= _MIDPOINT_SLACK:
        return before if edge == "start" else before + 1
    return before + 1 if inside > _HALF else before


def refit_selections(selections: Sequence[TimeRange], fps: Fraction) -> tuple[TimeRange, ...]:
    """구간을 시각 기준으로 새 프레임률의 프레임에 다시 맞춘다.

    시작 · 끝을 각각 가장 가까운 프레임의 시각으로 옮긴다. 두 프레임의 정확히 가운데면
    시작은 앞 프레임, 끝은 뒤 프레임으로 보낸다(``_refit_frame``). 옮긴 뒤 시작과 끝이 같은
    프레임이 되면(60fps의 한 프레임짜리 구간을 30fps로 옮길 때) 끝을 한 프레임 뒤로 둔다 —
    구간의 최소 길이는 한 프레임이다.
    """
    rate = frame_rate(fps)
    refit = []
    for selection in selections:
        first = max(_refit_frame(selection.start, rate, "start"), 0)
        last = max(_refit_frame(selection.end, rate, "end"), first + 1)
        refit.append(TimeRange(float(Fraction(first) / rate), float(Fraction(last) / rate)))
    return tuple(refit)


@dataclass(frozen=True)
class RefitResult:
    """구간을 새 기준값(프레임률 · 길이)에 다시 맞춘 결과를 담는다."""

    selections: tuple[TimeRange, ...]  # 다시 맞춘 구간. 바뀐 것이 없으면 받은 튜플 그대로다
    regridded: bool  # 프레임률이 달라 구간을 새 프레임 경계로 옮겼다
    end_pulled: bool  # 새 길이를 넘는 구간의 끝을 새 영상의 끝으로 당겼다
    end_extended: bool  # 영상 끝에 닿아 있던 구간의 끝을 더 긴 새 끝으로 늘렸다
    unfit: frozenset[int]  # 당길 수 없는 구간의 번호(0부터) — 새 영상의 끝 이후에서 시작한다


def refit_to_basis(
    selections: tuple[TimeRange, ...], old: SectionBasis, new: SectionBasis
) -> RefitResult:
    """조회한 기준값으로 구간을 다시 맞춘다 — 프레임은 시각 기준으로, 끝은 새 길이에.

    - 프레임률이 다르면 시작 · 끝을 새 프레임률의 가장 가까운 프레임 경계로 옮긴다
      (``refit_selections``)
    - **끝은 새 영상의 끝을 넘지 않는다.** 새 길이를 넘는 구간은 끝을 새 영상의 끝으로
      당긴다 — 새 해상도에 없는 부분만 잘린다
    - **옛 영상의 끝에 닿아 있던 구간**(``reaches_end``)은 새 영상의 끝을 따라간다. 새 영상이
      더 짧으면 당겨지고, 더 길면 늘어난다. 끝에 닿아 있지 않던 구간은 늘어나지 않는다
    - **당길 수 없는 구간** — 새 영상의 끝 이후에서 시작해 한 프레임도 남지 않는 구간 — 은
      고치지 않고 번호만 돌려준다. 지우지 않는다

    Args:
        selections: 옛 기준값으로 확인된 구간
        old: 그 구간을 확인한 기준값
        new: 새 해상도에서 조회한 기준값
    """
    old_rate, new_rate = frame_rate(old.fps), frame_rate(new.fps)
    regridded = old_rate != new_rate
    moved = refit_selections(selections, new_rate) if regridded else selections
    new_end = last_frame_seconds(new.duration, new_rate)
    last_frame = frame_index(new_end, new_rate)
    refit: list[TimeRange] = []
    unfit: set[int] = set()
    end_pulled = end_extended = False
    for number, (before, after) in enumerate(zip(selections, moved)):
        if _violations_of((after.start, new_end), new.duration, new_rate):
            unfit.add(number)  # 시작이 새 영상의 끝 이후다 — 끝을 당겨도 한 프레임이 안 남는다
            refit.append(after)
            continue
        end_frame = frame_index(after.end, new_rate)
        follows_end = reaches_end(before.end, old.duration, old_rate)
        if end_frame > last_frame:
            end_pulled = True
        elif follows_end and end_frame < last_frame:
            end_extended = True
        else:
            refit.append(after)
            continue
        refit.append(TimeRange(after.start, new_end))
    if not (regridded or end_pulled or end_extended):
        return RefitResult(selections, False, False, False, frozenset(unfit))
    return RefitResult(tuple(refit), regridded, end_pulled, end_extended, frozenset(unfit))


def last_frame_seconds(duration: float, fps: Fraction) -> float:
    """구간의 끝으로 적을 수 있는 가장 늦은 시각 — 영상 길이를 넘지 않는 마지막 프레임 경계.

    영상 길이는 프레임 경계에 놓이지 않을 수 있어, 길이를 그대로 타임코드로 적으면 반올림으로
    길이를 넘을 수 있다. 검증(``validate_selections``)이 받는 가장 큰 프레임 번호를 고른다.
    """
    rate = frame_rate(fps)
    nearest = frame_index(duration, rate)
    for frames in (nearest, nearest - 1):
        end = float(Fraction(frames) / rate)
        if end > 0 and SELECTION_OUT_OF_RANGE not in _violations_of((0.0, end), duration, rate):
            return end
    return duration


def _violations_of(pair: tuple[float, float], duration: float, fps: Fraction) -> tuple[str, ...]:
    """구간 하나의 위반 키들."""
    return validate_selections([pair], duration, fps).get(0, ())


def format_fps(rate: Fraction) -> str:
    """프레임률을 표시 문자열로 — 정수면 "60", 아니면 소수 둘째 자리까지("29.97")."""
    if rate.denominator == 1:
        return str(rate.numerator)
    return f"{float(rate):.2f}".rstrip("0").rstrip(".")


class SectionBasisJob(QObject):
    """기준값 조회 한 건 — 풀 스레드에서 ``run()``하고 결과를 Signal로 메인에 넘긴다.

    emit은 풀 스레드에서 일어나고, 메인 스레드에 사는 뷰모델의 바운드 메서드가 큐로 받는다.
    뷰모델이 결과가 올 때까지 이 객체의 참조를 든다 — 참조가 없으면 ``run()``이 끝난 직후
    파괴되어 큐에 남은 전달이 유실된다(#124).
    """

    finished = Signal(object)  # SectionBasis
    failed = Signal()

    def __init__(self, item: ContentItem) -> None:
        super().__init__()
        self._item = item

    def run(self) -> None:
        """기준값을 조회해 finished(성공) 또는 failed(실패)를 emit한다."""
        try:
            # 조회는 moov를 읽느라 CPU를 쓴다 — 도는 동안 화면이 굼떠지지 않게 백그라운드 일로 센다
            with background_work():
                # 모듈 전역을 호출 시점에 조회한다 — 테스트의 monkeypatch 지점
                basis = section_basis.probe_section_basis(self._item)
        except Exception:
            # 원시 예외 문자열에는 주소가 섞여 있어 화면에 올리지 않는다 — 상세는 로그로만
            logger.exception("구간 기준값 조회 실패: %s", self._item.vod_url)
            emit_from_worker(self.failed.emit)
            return
        emit_from_worker(self.finished.emit, basis)


class SectionEditViewModel(QObject):
    """구간 편집 창 한 번의 상태 — 조회 상태, 행, 검증 결과.

    ``start()``로 조회를 시작하고, ``commit()``으로 카드에 쓴다. 창을 닫으면 버린다.
    """

    stateChanged = Signal()  # 조회 상태가 바뀌었다(loading → ready/failed)
    rowsReset = Signal()  # 행의 수 · 순서가 바뀌었다 — 창이 행을 다시 만든다
    validated = Signal()  # 행의 글자 · 검증 결과가 바뀌었다 — 창이 표시만 고친다
    endClamped = Signal(int)  # 그 행의 끝을 영상 끝으로 맞췄다 — validated 앞에 나온다

    def __init__(
        self,
        item: ContentItem,
        notify: Callable[[ContentItem], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        """
        Args:
            item: 편집할 카드의 데이터
            notify: 카드에 쓴 뒤 부르는 함수 — 목록 모델의 ``notifyChanged``
        """
        super().__init__(parent)
        self.item = item
        self.state = STATE_LOADING
        self.fps: Fraction | None = None
        self.duration = 0.0
        # 행마다 [시작 글자, 끝 글자]. 빈 글은 빈 시각이다 — 시작이면 영상 맨 처음, 끝이면 맨 끝
        self.rows: list[list[str]] = []
        # 걸러 낸 행 — 행이 둘 이상일 때의 완전히 빈 행. 구간도 오류도 아니고 번호도 받지 않는다
        self._ignored: frozenset[int] = frozenset()
        # 값을 방금 맞춘 행 — 그 행의 안내 줄에 맞췄다고 적는다. 없으면 None.
        # 창이 다음 조작에서 내린다(clearClampNotice)
        self._clamped: int | None = None
        # 그 행에서 무엇을 맞췄는지 — 끝을 영상 끝으로 맞췄으면 True(칸의 최대값도 함께 맞췄을
        # 수 있다), 칸의 최대값만 맞췄으면 False. 그리고 최대값으로 맞춘 칸(START · END)
        self._clampedToEnd = False
        self._clampedColumn = END
        self._notify = notify
        self._job: SectionBasisJob | None = None
        self._head = None  # 조회하며 받은 moov(인코딩 완료 VOD) — 없으면 None
        self._released = False  # 창이 닫혔다 — 늦게 온 조회 결과의 moov를 받아 두지 않는다
        self._errors: dict[int, str] = {}  # 행 번호 → 오류 키
        self._columnErrors: dict[int, dict[int, str]] = {}  # 행 번호 → {칸 번호: 해석 오류 키}
        self._allErrors: dict[int, tuple[str, ...]] = {}  # 행 번호 → 그 행의 오류 키 전부
        self._pairs: dict[int, tuple[float, float]] = {}  # 행 번호 → 해석한 (시작, 끝) 초

    # ---- 조회 ----

    def start(self, pool: QThreadPool | None = None) -> None:
        """기준값 조회를 풀 스레드에서 시작한다. 한 번만 부른다.

        일의 마지막 참조는 메인 스레드에서 놓는다(`start_job`, #564) — 결과를 받으며 `_job`을
        비워도 일이 풀 스레드에서 지워지지 않는다.
        """
        job = SectionBasisJob(self.item)
        job.finished.connect(self._onBasis)
        job.failed.connect(self._onBasisFailed)
        self._job = job
        start_job(pool or QThreadPool.globalInstance(), job)

    def release(self) -> None:
        """조회하며 받은 moov를 놓는다 — 편집 창이 닫힐 때 부른다 (#309).

        이 객체는 ``deleteLater`` 뒤에도 한동안 남을 수 있고, 긴 영상의 해석된 색인은 수백 MB다.
        확인했으면 카드가 이미 넘겨받았고, 취소했으면 쓸 곳이 없다.
        """
        self._released = True
        self._head = None

    def _onBasis(self, basis) -> None:
        self._job = None
        self.fps = frame_rate(basis.fps)
        self.duration = basis.duration
        # 조회가 받은 moov — 해석한 색인이 있으면 그것, 없으면 바이트. 확인하면 카드에 둔다
        moov = getattr(basis, "mp4_head", None) or getattr(basis, "mp4_pending", None)
        if not self._released:
            self._head = moov
        watch_section_head(moov)
        log_process_memory("조회 끝")
        self.rows = [self._rowOf(selection) for selection in self.item.selections] or [
            self._emptyRow()
        ]
        self.state = STATE_READY
        self._evaluate()
        self.stateChanged.emit()
        self.rowsReset.emit()

    def _onBasisFailed(self) -> None:
        self._job = None
        self.state = STATE_FAILED
        self.stateChanged.emit()

    def failureText(self) -> str:
        """조회 실패 때 창에 보이는 문구."""
        return self.tr(
            "Could not read the video information.\n"
            "Check your connection and cookies, then open this window again."
        )

    def loadingText(self) -> str:
        """조회 중에 창에 보이는 문구."""
        return self.tr("Reading the video information...")

    # ---- 행 ----

    @staticmethod
    def _emptyRow() -> list[str]:
        """빈 행 — 시작 · 끝이 모두 빈 시각이다. 한 행뿐이면 영상 전체를 가리킨다."""
        return ["", ""]

    def _rowOf(self, selection: TimeRange) -> list[str]:
        """카드의 구간 하나를 행의 글자로 바꾼다.

        시작이 영상 맨 처음이면 시작을, 끝이 영상 맨 끝이면 끝을 빈 시각으로 보인다. 둘 다
        해당하는 구간(영상 전체)은 값을 그대로 적는다 — 둘 다 비우면 완전히 빈 행이 되어, 다른
        구간과 함께 있을 때 다시 확인하는 순간 걸러져 사라진다.
        """
        texts = [
            format_timecode(selection.start, self.fps),
            format_timecode(selection.end, self.fps),
        ]
        at_start = frame_index(selection.start, self.fps) == 0
        # 영상의 끝을 넘은 끝(해상도를 바꿔 받을 수 없게 된 구간)은 비우지 않는다 — 넘었다는
        # 오류가 그 값으로 보여야 한다
        last = frame_index(last_frame_seconds(self.duration, self.fps), self.fps)
        at_end = (
            reaches_end(selection.end, self.duration, self.fps)
            and frame_index(selection.end, self.fps) <= last
        )
        if at_start and at_end:
            return texts
        return ["" if at_start else texts[START], "" if at_end else texts[END]]

    def canAdd(self) -> bool:
        """행을 더 넣을 수 있는지 — 구간은 ``MAX_SELECTIONS``개까지다."""
        return self.state == STATE_READY and len(self.rows) < MAX_SELECTIONS

    def addRow(self) -> None:
        """빈 행을 끝에 넣는다."""
        if not self.canAdd():
            return
        self.rows.append(self._emptyRow())
        self._clamped = None
        self._evaluate()
        self.rowsReset.emit()

    def canRemove(self) -> bool:
        """행을 지울 수 있는지 — 행은 언제나 하나 이상이다. 하나뿐이면 지울 수 없다."""
        return self.state == STATE_READY and len(self.rows) > 1

    def removeRow(self, row: int) -> None:
        """행을 지운다. 하나뿐인 행은 지우지 않는다."""
        if not self.canRemove() or not 0 <= row < len(self.rows):
            return
        del self.rows[row]
        self._clamped = None  # 행 번호가 바뀐다
        self._evaluate()
        self.rowsReset.emit()

    def canClear(self) -> bool:
        """하나뿐인 행의 값을 비울 수 있는지 — 행이 하나뿐이고 시각이 하나라도 적혀 있을 때다.

        하나뿐인 행은 지울 수 없다(``canRemove``). 대신 그 행의 값을 비워 처음(영상 전체)으로
        돌아갈 수 있다. 이미 비어 있으면 비울 것이 없다.
        """
        return self.state == STATE_READY and len(self.rows) == 1 and any(self.rows[0])

    def clearRow(self, row: int) -> None:
        """하나뿐인 행의 시작 · 끝을 비운다 — 행은 남는다. 비울 수 없으면 아무것도 하지 않는다."""
        if not self.canClear() or row != 0:
            return
        self.rows[row] = self._emptyRow()
        self._clamped = None  # 맞춘 안내도 그 값과 함께 사라진다
        self._evaluate()
        self.rowsReset.emit()

    def moveRow(self, row: int, target: int) -> None:
        """행 하나를 target 자리로 옮긴다 — 사이의 행은 한 칸씩 밀린다. 행의 순서가 구간 번호이고 파일 이름의 번호다.

        손잡이 끌기는 몇 칸이든 한 번에, Alt+↑/↓는 한 칸을 옮긴다(#586). 같은 자리 · 범위 밖이면
        아무것도 하지 않는다. 옮긴 뒤 다시 검증하므로 오류 · 안내는 값을 따라 옮겨 간 행에 붙는다.
        """
        if (
            self.state != STATE_READY
            or row == target
            or not (0 <= row < len(self.rows) and 0 <= target < len(self.rows))
        ):
            return
        self.rows.insert(target, self.rows.pop(row))
        self._clamped = None  # 행 번호가 바뀐다
        self._evaluate()
        self.rowsReset.emit()

    def setText(self, row: int, column: int, text: str, normalize: bool = True) -> None:
        """칸의 글자를 받아 다시 검증한다.

        편집을 끝낸 칸(normalize=True)은 두 가지를 차례로 맞춘다.

        1. 분 · 초가 59를, 프레임이 프레임률 − 1을 넘으면 그 최대값으로 맞춘다(``_clampFields``)
        2. 그 결과 끝 칸이 영상의 끝을 넘으면 영상 끝으로 맞춘다(``_clampEnd``)

        입력하는 도중에는 맞추지 않는다 — 숫자가 오른쪽부터 채워져, 치는 도중에 값을 바꾸면
        입력이 깨진다("1900"을 치는 도중 "190"이 거쳐 간다). 맞춘 뒤에도 시작이 끝 이상이면
        지금 판정 그대로 오류다.

        Args:
            normalize: 해석되는 글자를 ``HH:MM:SS:FF`` 표기로 고쳐 들지 여부. 입력하는 도중에는
                False로 준다 — 치고 있는 글자를 고쳐 쓰지 않는다
        """
        if self.state != STATE_READY or not 0 <= row < len(self.rows):
            return
        fields_clamped = False
        try:
            if normalize and text:  # 빈 시각은 빈 글 그대로 둔다
                fixed = self._clampFields(text)
                if fixed is not None:
                    text, fields_clamped = fixed, True
                text = format_timecode(self._parse(text), self.fps)
        except TimecodeError:
            pass  # 틀린 글자는 그대로 들고 오류로 보인다
        self.rows[row][column] = text
        self._evaluate()
        end_clamped = normalize and column == END and self._clampEnd(row)
        if fields_clamped or end_clamped:
            self._noteClamp(row, column, end_clamped)
        self.validated.emit()

    def settle(self, row: int, column: int) -> bool:
        """그 칸에 지금 든 글을 편집을 끝낸 것으로 다룬다 — 넘는 값을 맞춘다. 값이 바뀌었으면 True.

        붙여넣은 값처럼 한 번에 들어온 값에 창이 부른다(떠나기를 기다리지 않는다).
        """
        if self.state != STATE_READY or not 0 <= row < len(self.rows):
            return False
        before = self.rows[row][column]
        self.setText(row, column, before)
        return self.rows[row][column] != before

    # ---- 칸의 최대값으로 맞추기 ----

    def _clampFields(self, text: str) -> str | None:
        """분 · 초 · 프레임이 최대를 넘는 글을 최대값으로 고친 글. 넘는 칸이 없으면 None.

        분 · 초는 59, 프레임은 프레임률 − 1이 최대다(30fps면 29). 시는 건드리지 않는다 — 시의
        상한은 입력 칸의 자릿수다. 네 칸의 숫자가 아닌 글은 None이다(형식 오류로 보인다).
        """
        parts = text.strip().split(":")
        if len(parts) != _TIMECODE_FIELDS or not all(part.isdigit() for part in parts):
            return None
        hours, minutes, seconds, frames = (int(part) for part in parts)
        top_frame = frames_per_second(self.fps) - 1
        if minutes <= _TOP_MINUTE_SECOND and seconds <= _TOP_MINUTE_SECOND and frames <= top_frame:
            return None
        fixed = (
            hours,
            min(minutes, _TOP_MINUTE_SECOND),
            min(seconds, _TOP_MINUTE_SECOND),
            min(frames, top_frame),
        )
        return ":".join(f"{value:02d}" for value in fixed)

    def _overflowParts(self, text: str) -> frozenset[str]:
        """그 글에서 최대를 넘은 칸 — 분 · 초가 넘으면 시분초 칸, 프레임이 넘으면 프레임 칸."""
        parts = text.strip().split(":")
        if len(parts) != _TIMECODE_FIELDS or not all(part.isdigit() for part in parts):
            return frozenset()
        _hours, minutes, seconds, frames = (int(part) for part in parts)
        over = set()
        if minutes > _TOP_MINUTE_SECOND or seconds > _TOP_MINUTE_SECOND:
            over.add(PART_CLOCK)
        if frames > frames_per_second(self.fps) - 1:
            over.add(PART_FRAME)
        return frozenset(over)

    def _fieldOverflows(self, row: int, column: int) -> bool:
        """그 칸의 분 · 초 · 프레임 가운데 최대를 넘은 것이 있는지 — 칸을 떠나면 맞춰질 값이다."""
        if self.state != STATE_READY or not 0 <= row < len(self.rows):
            return False
        return self._clampFields(self.rows[row][column]) is not None

    def _noteClamp(self, row: int, column: int, to_end: bool) -> None:
        """그 행의 값을 맞췄다고 적어 둔다 — 안내 줄에 한 줄로 보인다(``noticeText``)."""
        self._clamped = row
        self._clampedToEnd = to_end
        self._clampedColumn = column
        self.endClamped.emit(row)

    # ---- 끝을 영상 끝으로 맞추기 ----

    def _endOverflows(self, row: int) -> bool:
        """그 행이 **끝만** 영상의 끝을 넘었는지 — 끝을 영상 끝으로 맞추면 풀리는 행이다.

        시작이 영상 끝 이상이면 아니다(맞춰도 한 프레임이 안 남는다 — 오류다). 칸의 글자가
        타임코드로 읽히지 않는 행(프레임 ≥ 프레임률 등)도 아니다 — 그것은 칸 오류다.
        """
        # 해석된 행만 본다 — 조회가 끝나기 전에는 행이 없어 맞출 것도 없다
        if row not in self._pairs or not self.rows[row][END]:
            return False
        start, end = self._pairs[row]
        last = frame_index(last_frame_seconds(self.duration, self.fps), self.fps)
        return frame_index(end, self.fps) > last and frame_index(start, self.fps) < last

    def _clampEnd(self, row: int) -> bool:
        """끝만 영상의 끝을 넘은 행의 끝을 영상 끝으로 고친다. 고쳤으면 True — 알리지는 않는다."""
        if not self._endOverflows(row):
            return False
        self.rows[row][END] = self.endTimecodeText()
        self._evaluate()  # 맞춘 뒤에 생기는 중복 등은 지금 판정 그대로 오류다
        return True

    def clampedRow(self) -> int | None:
        """값을 방금 맞춘 행(영상 끝 · 칸의 최대값). 없으면 None."""
        return self._clamped

    def clearClampNotice(self) -> None:
        """값을 맞췄다는 안내를 내린다 — 창이 맞춘 뒤의 다음 조작에서 부른다."""
        if self._clamped is None:
            return
        self._clamped = None
        self.validated.emit()

    def noticeText(
        self,
        row: int,
        typing: tuple[int, int] | None = None,
        full_parts: frozenset[str] = frozenset(),
    ) -> str:
        """행의 안내 줄에 흐리게 적을 글 — 값이 넘는 중이거나 방금 맞췄을 때. 없으면 빈 글.

        한 번에 하나만 나간다. 칸의 최대값과 영상 끝을 함께 맞췄으면 영상 끝으로 맞췄다는 글
        하나다 — 칸에 남은 값이 영상 끝이다.

        최대를 넘는다는 안내는 넘은 칸의 자리를 **다 채웠을 때만** 나간다. 숫자가 오른쪽부터
        채워져, 덜 채운 동안의 넘침은 치는 도중에 거쳐 가는 값이다("1900"의 "190"은 초 90이다).
        영상 끝을 넘는다는 안내는 그 규칙을 따르지 않는다 — 숫자를 더 칠수록 값이 커지기만 하므로
        치는 도중에 영상 끝을 넘었으면 다 쳐도 넘는다.

        Args:
            typing: 숫자를 치고 있는 (행, 칸). 그 칸의 분 · 초 · 프레임이 최대를 넘거나 끝 칸이
                영상 끝을 넘으면 오류 대신 이 안내가 나간다
            full_parts: 치고 있는 시각에서 자리를 다 채운 칸(``PART_CLOCK`` · ``PART_FRAME``)
        """
        if typing is not None and typing[0] == row:
            if self._overflowParts(self.rows[row][typing[1]]) & full_parts:
                return self.tr("Above the maximum — leaving the field sets it to the maximum")
        if typing == (row, END) and self._endOverflows(row):
            return self.tr("Past the end of the video — leaving the field sets it to the end")
        if row == self._clamped:
            if self._clampedToEnd:
                return self.tr("Set to the end of the video ({0})").format(self.endTimecodeText())
            return self.tr("Set to the maximum ({0})").format(self.rows[row][self._clampedColumn])
        return ""

    # ---- 검증 ----

    def _parse(self, text: str) -> float:
        """칸의 글자를 명목 시각(초)으로 바꾼다 — 네 칸(HH:MM:SS:FF)만 받는다.

        Raises:
            TimecodeError: 네 칸이 아니거나 ``parse_timecode``가 거부한 경우
        """
        if len(text.strip().split(":")) != _TIMECODE_FIELDS:
            raise TimecodeError(TIMECODE_INVALID_FORMAT, text)
        return parse_timecode(text, self.fps)

    def _seconds(self, column: int, text: str) -> float:
        """칸의 글자가 뜻하는 시각(초). 빈 시각은 시작이면 영상 맨 처음, 끝이면 맨 끝이다.

        Raises:
            TimecodeError: 글자가 타임코드로 읽히지 않는 경우
        """
        if text:
            return self._parse(text)
        if column == START:
            return 0.0
        return last_frame_seconds(self.duration, self.fps)  # 머리줄의 끝 타임코드와 같은 값

    def _blankRows(self) -> frozenset[int]:
        """걸러 낼 행 — 행이 둘 이상일 때의 완전히 빈 행(두 시각 모두 빈 시각).

        남는 행은 언제나 하나 이상이다. 모든 행이 비어 있으면 맨 위 행을 남긴다.
        """
        if len(self.rows) < 2:
            return frozenset()
        blank = [row for row, texts in enumerate(self.rows) if not any(texts)]
        if len(blank) == len(self.rows):
            blank = blank[1:]
        return frozenset(blank)

    def _evaluate(self) -> None:
        """모든 행을 해석하고 검증해 행마다의 오류 키를 정한다.

        무엇이 오류인지는 이 순서로 정한다 — 앞 단계에서 빠진 행은 뒤 단계에 들어가지 않는다.

        1. 완전히 빈 행을 걸러 낸다(``_blankRows``)
        2. 남은 행이 영상 전체를 가리키는 한 행뿐이면 구간 없음이다(``selections``) — 그 행은
           아래 단계에서 걸릴 것이 없다
        3. 칸 오류 — 초 · 분 60 이상, 프레임 ≥ 프레임률. 편집을 끝낸 칸은 ``setText``가 최대값으로
           맞춰 두므로 여기 걸리는 것은 치는 도중의 값이다(치는 칸의 것은 안내로 보인다)
        4. 시각 오류 — 빈 시각을 처음 · 끝의 값으로 바꾼 뒤 시작 ≥ 끝, 길이 초과
        5. 행 사이 오류 — 중복 · 개수

        해석된 행만 모아 ``validate_selections``에 넣는다 — 중복 · 개수는 행 사이의 규칙이라
        한꺼번에 봐야 한다. 행의 오류는 그 행의 첫 위반 키다(4 · 5의 키 순서는 core가 정한다).
        """
        self._errors, self._pairs, self._allErrors, self._columnErrors = {}, {}, {}, {}
        self._ignored = self._blankRows()
        for row, texts in enumerate(self.rows):
            if row in self._ignored:
                continue
            values = []
            for column, text in enumerate(texts):
                try:
                    values.append(self._seconds(column, text))
                except TimecodeError as e:
                    # 칸마다 따로 적는다 — 어느 시각의 어느 칸을 칠할지 가린다
                    self._columnErrors.setdefault(row, {})[column] = e.message_key
            if row in self._columnErrors:
                first = self._columnErrors[row][min(self._columnErrors[row])]
                self._errors[row] = first
                self._allErrors[row] = (first,)
            else:
                self._pairs[row] = (values[START], values[END])
        parsed = sorted(self._pairs)
        violations = validate_selections(
            [self._pairs[row] for row in parsed], self.duration, self.fps
        )
        for position, keys in violations.items():
            self._errors[parsed[position]] = keys[0]
            self._allErrors[parsed[position]] = tuple(keys)

    def shownErrorKey(self, row: int, typing: tuple[int, int] | None = None) -> str:
        """행에 지금 띄울 오류 키. 띄울 것이 없으면 빈 문자열.

        치고 있는 행이 아니면 그 행의 첫 오류다. 치고 있는 행이면 ``ERROR_TIMING``이 바로
        띄우라고 한 오류 가운데 첫 것이다 — 떠날 때 띄울 오류만 있으면 아직 띄우지 않는다.

        Args:
            typing: 숫자를 치고 있는 (행, 칸). 없으면 None — 모든 오류를 바로 띄운다
        """
        keys = self._allErrors.get(row, ())
        if typing is None or typing[0] != row:
            return keys[0] if keys else ""
        column = typing[1]
        for key in keys:
            if key == SELECTION_OUT_OF_RANGE and column == END and self._endOverflows(row):
                continue  # 끝 칸을 치는 중 끝만 넘었다 — 오류가 아니라 안내다(noticeText)
            if ERROR_TIMING.get(key, (SHOW_NOW, SHOW_NOW))[column] == SHOW_NOW:
                return key
        return ""

    def shownErrorText(self, row: int, typing: tuple[int, int] | None = None) -> str:
        """행에 지금 띄울 오류 문구(번역된 것). 띄울 것이 없으면 빈 문자열."""
        key = self.shownErrorKey(row, typing)
        return self._translate(key) if key else ""

    def shownErrorParts(
        self, row: int, typing: tuple[int, int] | None = None
    ) -> frozenset[tuple[int, str]]:
        """지금 띄운 오류로 붉게 칠할 칸들 — (칸 번호 START · END, ``PART_CLOCK`` · ``PART_FRAME``).

        - 초 · 분 넘침: 그 시각의 시분초 칸
        - 프레임 넘침: 그 시각의 프레임 칸
        - 시각 전체의 오류(시작 ≥ 끝 · 중복 · 개수): 시작과 끝의 두 칸 모두
        - 길이 초과: 영상의 끝을 넘은 시각의 두 칸. 가리지 못하면 시작과 끝 모두
        띄울 오류가 없으면 빈 집합이다.
        """
        key = self.shownErrorKey(row, typing)
        if not key:
            return frozenset()
        own = self._columnErrors.get(row)
        if own:  # 칸의 글자가 타임코드로 읽히지 않는다 — 읽히지 않는 칸만 칠한다
            parts = set()
            for column, column_key in own.items():
                if column_key == TIMECODE_FIELD_OUT_OF_RANGE:
                    parts.add((column, PART_CLOCK))
                elif column_key == TIMECODE_FRAME_OUT_OF_RANGE:
                    parts.add((column, PART_FRAME))
                else:
                    parts.update((column, part) for part in _BOTH_PARTS)
            return frozenset(parts)
        columns = (START, END)
        if key == SELECTION_OUT_OF_RANGE and row in self._pairs:
            start, end = self._pairs[row]
            past = tuple(
                column
                for column, seconds in ((START, start), (END, end))
                if seconds > self.duration or (column == START and seconds >= self.duration)
            )
            columns = past or columns
        return frozenset((column, part) for column in columns for part in _BOTH_PARTS)

    def errorKey(self, row: int) -> str:
        """행의 오류 키(번역하지 않은 원문). 오류가 없으면 빈 문자열."""
        return self._errors.get(row, "")

    def errorText(self, row: int) -> str:
        """행의 오류 문구(번역된 것). 오류가 없으면 빈 문자열."""
        key = self.errorKey(row)
        return self._translate(key) if key else ""

    def isIgnored(self, row: int) -> bool:
        """걸러 낸 행인지 — 완전히 비어 있어 구간에 넣지 않는다."""
        return row in self._ignored

    def ignoredText(self) -> str:
        """걸러 낸 행 아래에 보이는 안내."""
        return self.tr("Empty — this row is ignored")

    def rowNumber(self, row: int) -> int | None:
        """행의 구간 번호(1부터) — 파일 이름의 번호다. 걸러 낸 행은 번호가 없다(None)."""
        if row in self._ignored:
            return None
        return row + 1 - sum(1 for ignored in self._ignored if ignored < row)

    def sectionCount(self) -> int:
        """구간으로 세는 행의 수 — 걸러 낸 행을 뺀다."""
        return len(self.rows) - len(self._ignored)

    def _lengthFrames(self, row: int) -> int | None:
        """행의 구간 길이(프레임). 오류가 있는 행 · 걸러 낸 행은 None."""
        if row in self._errors or row not in self._pairs:
            return None
        start, end = self._pairs[row]
        return frame_index(end, self.fps) - frame_index(start, self.fps)

    def _framesSeconds(self, frames: int) -> float:
        """프레임 수를 명목 시각(초)으로 — 타임코드 · 밀리초 표기의 입력이다."""
        return float(Fraction(frames) / frame_rate(self.fps))

    def lengthText(self, row: int) -> str:
        """행의 구간 길이 — 입력 칸과 같은 프레임 타임코드 ``HH:MM:SS:FF``. 오류가 있는 행 · 걸러 낸 행은 빈 문자열.

        시작 · 끝을 프레임 번호로 바꾼 차이를 그 영상의 프레임률로 적는다 — 60fps에서 27프레임은
        「00:00:00:27」이다. 밀리초 표기는 툴팁(``lengthMillisecondsText``)에 있다(오너 2026-11-13, #586).
        """
        frames = self._lengthFrames(row)
        return "" if frames is None else format_timecode(self._framesSeconds(frames), self.fps)

    def lengthMillisecondsText(self, row: int) -> str:
        """행의 구간 길이를 밀리초 표기 ``HH:MM:SS.mmm``로 — 길이 글의 툴팁. 길이가 없으면 빈 문자열.

        ``lengthText``와 같은 프레임 수에서 적는다 — 두 표기가 늘 같은 시간을 가리킨다.
        """
        frames = self._lengthFrames(row)
        return "" if frames is None else format_milliseconds(self._framesSeconds(frames))

    def _totalFrames(self) -> int:
        """오류가 없는 행의 길이의 합(프레임) — 걸러 낸 행 · 오류인 행은 세지 않는다."""
        return sum(
            frame_index(end, self.fps) - frame_index(start, self.fps)
            for row, (start, end) in self._pairs.items()
            if row not in self._errors
        )

    def totalText(self) -> str:
        """구간 길이의 합 — "Total HH:MM:SS:FF"(행의 길이와 같은 표기). 조회가 끝나기 전에는 빈 글이다 (#309).

        행마다의 길이 표시(``lengthText``)와 같은 기준으로 더한다: 길이가 적히는 행만 센다.
        오류인 행(시작 ≥ 끝 · 영상 밖 · 중복 · 개수 초과)과 걸러 낸 빈 행은 길이가 적히지 않고
        합에도 들지 않는다. 빈 시각은 처음 · 끝으로 푼 값이다. 겹치는 자리는 구간마다 센다.
        더하는 단위는 프레임이다 — 프레임이 프레임률만큼 차면 초로 넘긴다. 셀 행이 없으면 0이다.
        밀리초 표기는 툴팁(``totalMillisecondsText``)에 있다(오너 2026-11-13, #586).
        """
        if self.state != STATE_READY or self.fps is None:
            return ""
        seconds = self._framesSeconds(self._totalFrames())
        return self.tr("Total {0}").format(format_timecode(seconds, self.fps))

    def totalMillisecondsText(self) -> str:
        """구간 길이의 합을 밀리초 표기 ``HH:MM:SS.mmm``로 — 합계 글의 툴팁. 조회가 끝나기 전에는 빈 글."""
        if self.state != STATE_READY or self.fps is None:
            return ""
        return format_milliseconds(self._framesSeconds(self._totalFrames()))

    def totalNoticeText(self) -> str:
        """구간 길이의 합이 영상 길이보다 길 때의 알림 전체 — 두 문장을 " · "로 이은 글. 없으면 빈 글."""
        return " · ".join(line for line in self.totalNoticeLines() if line)

    def totalNoticeLines(self) -> tuple[str, str]:
        """구간 길이의 합이 영상 길이보다 길 때의 알림 — (무슨 일인지, 숫자). 없으면 빈 글 둘.

        첫 문장은 "구간 합이 영상보다 깁니다", 둘째 문장은 합과 영상 길이다("구간 합 … · 영상 …").
        창은 들어가면 한 줄로 잇고, 좁으면 두 줄로 나눠 숫자 쪽만 줄인다. 오류가 아니다.

        오류가 없는 행의 길이만 더한다 — 행마다의 길이 표시(``lengthText``)와 같은 기준이다.
        빈 시각은 처음 · 끝으로 푼 값이다. 오류인 행(영상 밖 · 중복 · 개수 초과)은 확인할 수 없는
        구간이라 세지 않는다.
        구간이 겹치면 합이 영상보다 길어질 수 있다 — 겹치는 부분을 구간마다 따로 만든다는 뜻이라
        확인은 막지 않고 알리기만 한다. 견주는 단위는 프레임이다(초로 더하면 끝자리가 흔들린다).
        영상 길이를 모르면(조회 전 · 실패) 알리지 않는다.

        숫자는 길이 · 합계와 같은 프레임 타임코드 ``HH:MM:SS:FF``다. 영상 길이는 머리줄의 영상 끝
        타임코드(``endTimecodeText``)와 같은 값을 적는다 — 한 창 안의 표기를 하나로 맞춘다
        (오너 2026-11-13, #586).
        """
        if self.state != STATE_READY or self.fps is None or self.duration <= 0:
            return "", ""
        total_frames = self._totalFrames()
        video_frames = round(self.duration * frame_rate(self.fps))
        if total_frames <= video_frames:
            return "", ""
        return (
            self.tr("Sections add up to more than the video"),
            self.tr("Sections {0} · Video {1}").format(
                format_timecode(self._framesSeconds(total_frames), self.fps),
                self.endTimecodeText(),
            ),
        )

    def topFrame(self) -> int | None:
        """프레임 칸에 넣을 수 있는 가장 큰 값 — 프레임률 − 1. 프레임률을 모르면 None."""
        if self.state != STATE_READY or self.fps is None:
            return None
        return frames_per_second(self.fps) - 1

    @staticmethod
    def maxSections() -> int:
        """구간을 넣을 수 있는 최대 개수."""
        return MAX_SELECTIONS

    def headerText(self) -> str:
        """머리줄 — 구간 수 · 프레임률 · 영상의 끝 타임코드. 조회가 끝나기 전에는 빈 문자열."""
        if self.state != STATE_READY:
            return ""
        return self.tr("Sections {0} / {1} · {2}fps · video ends at {3}").format(
            self.sectionCount(), MAX_SELECTIONS, format_fps(self.fps), self.endTimecodeText()
        )

    def endSeconds(self) -> float | None:
        """구간의 끝으로 적을 수 있는 가장 늦은 시각(초). 조회가 끝나기 전에는 None.

        조회한 프레임률 · 길이로 정한다 — 영상 길이를 넘지 않는 마지막 프레임 경계다. 끝 칸에
        이 값을 넣은 구간은 영상의 마지막 프레임까지 받는다(``reaches_end``).
        """
        if self.state != STATE_READY:
            return None
        return last_frame_seconds(self.duration, self.fps)

    def endTimecodeText(self) -> str:
        """영상의 끝 타임코드 ``HH:MM:SS:FF`` — 끝 칸에 그대로 치면 "영상 끝까지"가 되는 값.

        조회가 끝나기 전 · 실패한 뒤에는 빈 문자열이다 — 모르는 값을 보이지 않는다.
        """
        end = self.endSeconds()
        return "" if end is None else format_timecode(end, self.fps)

    def canCommit(self, typing: tuple[int, int] | None = None) -> bool:
        """확인할 수 있는지 — 조회가 끝났고 오류가 없다.

        Args:
            typing: 숫자를 치고 있는 (행, 칸). 그 칸의 분 · 초 · 프레임이 최대를 넘었거나 끝
                칸이 끝만 영상 끝을 넘은 것은 오류로 세지 않는다 — 확인을 누르면 그 칸의
                편집이 끝나며 맞춰진다(맞춘 뒤에 남는 오류는 그때 확인을 막는다)
        """
        if self.state != STATE_READY:
            return False
        blocking = set(self._errors)
        if typing is not None:
            row, column = typing
            if self._fieldOverflows(row, column) and set(self._columnErrors.get(row, ())) == {
                column
            }:
                blocking.discard(row)
            elif column == END and self._endOverflows(row):
                if self._allErrors.get(row) == (SELECTION_OUT_OF_RANGE,):
                    blocking.discard(row)
        return not blocking

    def selections(self) -> tuple[TimeRange, ...]:
        """지금의 행을 카드에 쓸 구간 목록으로 바꾼다. 오류가 없을 때만 부른다.

        걸러 낸 행은 넣지 않는다 — 남은 행의 순서가 구간 번호다. 남은 행이 영상 전체를 가리키는
        한 행뿐이면 빈 튜플(전체 다운로드)이다.
        """
        pairs = [self._pairs[row] for row in range(len(self.rows)) if row not in self._ignored]
        if len(pairs) == 1:
            start, end = pairs[0]
            if frame_index(start, self.fps) == 0 and reaches_end(end, self.duration, self.fps):
                return ()
        return tuple(TimeRange(start, end) for start, end in pairs)

    def commit(self) -> bool:
        """구간을 카드에 쓴다. 썼으면 True.

        카드가 대기 상태가 아니면 쓰지 않는다 — 창이 열린 사이 받기 시작한 카드는 그때의
        구간으로 이미 돌고 있다.
        """
        if not self.canCommit():
            return False
        if self.item.downloadState != DownloadState.WAITING:
            logger.info("구간 편집 무시 — 창이 열린 사이 상태가 %s로 바뀜", self.item.downloadState)
            return False
        selections = self.selections()
        basis = SectionBasis(fps=self.fps, duration=self.duration)
        self.item.selections = selections
        self.item.section_frame_rate = self.fps if selections else None
        # 조회한 값으로 확인한 구간이다 — 해상도를 바꾸면 이것을 다시 맞춘다. 돌고 있던
        # 다시 맞추기 조회의 결과는 버려진다(section_check가 조회 중이 아니게 된다)
        self.item.section_verified = (selections, basis) if selections else None
        self.item.section_check = ""
        self.item.section_refit_fps = None
        self.item.section_end_pulled = self.item.section_end_extended = False
        self.item.section_unfit = frozenset()
        # 받을 크기는 색인을 만들어야 셀 수 있다 — 여기서 세지 않고 창이 닫힌 뒤 백그라운드에서
        # 센다(SectionSizer). 그때까지 카드는 크기 자리에 "확인 중..."을 적는다
        self.item.section_bytes = None
        # 조회하며 받은 moov를 카드에 둔다 — 구간이 있을 때만(전체 다운로드는 moov를 쓰지 않는다)
        keep_section_head(self.item, self.item.base_url, self._head if selections else None)
        logger.info("구간 편집: %d개 (%sfps)", len(selections), format_fps(self.fps))
        if self._notify is not None:
            self._notify(self.item)
        return True

    def _translate(self, key: str) -> str:
        """오류 키를 현재 언어로 번역한다.

        키는 core가 내는 원문이다. lupdate가 추출하도록 리터럴로 tr()을 부른다 — 키 목록은
        ``core/sections/timecode.py``의 ``TIMECODE_*``와 ``core/sections/selections.py``의
        ``SELECTION_*`` 가운데 입력 검증이 내는 것 전부다.
        """
        translated = {
            TIMECODE_INVALID_FORMAT: self.tr("Invalid timecode format"),
            TIMECODE_FIELD_OUT_OF_RANGE: self.tr("Minutes and seconds must be below 60"),
            TIMECODE_FRAME_OUT_OF_RANGE: self.tr("Frame number must be below the frame rate"),
            SELECTION_ORDER: self.tr("Start must be before end"),
            SELECTION_OUT_OF_RANGE: self.tr("Selection is outside the video"),
            SELECTION_TOO_SHORT: self.tr("Selection is shorter than one frame"),
            SELECTION_DUPLICATE: self.tr("Duplicate selection"),
            SELECTION_TOO_MANY: self.tr("Too many selections"),
        }
        return translated.get(key, key)


class SectionSizeJob(QObject):
    """구간 파일 크기의 합을 세는 일 한 건 — 풀 스레드에서 받아 둔 moov의 표를 읽어 크기를 센다.

    색인은 만들지 않는다(``section_file_bytes_of``). 그래도 긴 영상의 표는 읽는 데 0.1~0.3초가
    걸린다 — 메인 스레드에서 하지 않는다.

    결과를 쓸 곳이 사라지면(카드의 해상도가 바뀌었다 · 카드가 지워졌다) ``cancel()``로 그만두게
    한다 — 아직 시작하지 않았으면 시작하지 않고, 도는 중이면 단계 사이에서 멈춘다.
    그만둔 일도 done을 emit한다(셌는지 자리는 False) — 받는 쪽이 참조를 놓는다.
    """

    done = Signal(object, object, object)  # (token, 셌는지(bool), 크기 또는 None)

    def __init__(self, moov, selections, token) -> None:
        super().__init__()
        self._moov = moov
        self._selections = selections
        self._token = token
        self._stop = threading.Event()  # 그만두라는 표시 — 메인이 켜고 풀 스레드가 읽는다

    def cancel(self) -> None:
        """이 일을 그만두게 한다 — 어느 스레드에서 불러도 된다. 다시 켤 수 없다."""
        self._stop.set()

    def cancelled(self) -> bool:
        """그만두라는 표시가 켜졌는지."""
        return self._stop.is_set()

    def run(self) -> None:
        """크기를 세어 done을 emit한다. 그만뒀거나 실패하면 셌는지 자리에 False를 싣는다."""
        counted, size = False, None
        try:
            # 그만둘지는 시작하기 전 · 표를 읽는 단계 사이에 묻는다(core.utils.stop).
            # 표를 읽는 조각 사이에서, 사용자가 조작하는 동안에는 잠깐 쉰다(core.utils.rest_break)
            # — 모듈 전역을 호출 시점에 조회한다(테스트의 monkeypatch 지점)
            with background_work(), stoppable(self._stop.is_set), resting_while(user_interacting):
                check_stop()
                # 모듈 전역을 호출 시점에 조회한다 — 테스트의 monkeypatch 지점
                size = section_file_bytes_of(self._moov, self._selections)
                counted = True
        except StopRequested:
            size = None  # 그만뒀다 — 실패가 아니다. 적지 않는다
        except Exception:
            logger.exception("받을 구간의 크기를 세지 못했다")
            size = None
        self._moov = None  # 결과를 넘긴 뒤에는 이 객체가 moov를 붙들지 않는다
        emit_from_worker(self.done.emit, self._token, counted, size)


class SectionSizer(QObject):
    """구간 카드가 적을 크기(구간 파일 크기의 합)를 백그라운드에서 센다 (#309).

    편집 창의 조회는 moov의 바이트만 받는다. 구간을 확인했거나 해상도 변경의 조회가 끝나면
    여기서 그 바이트의 표를 읽어 크기를 센다 — **색인은 만들지 않는다.** 긴 영상의 색인은 만드는
    데 몇 초가 걸리고 그동안 화면이 굼떠진다. 카드는 바이트를 그대로 쥐고, 색인은 다운로드를
    시작할 때 엔진이 만든다.

    늦게 온 결과는 버린다: 카드가 지워졌거나, 대기가 아니게 됐거나(받기 시작했다), 그사이 구간이나
    해상도가 바뀌어 쥔 moov가 달라진 경우다.
    """

    def __init__(self, model, pool: QThreadPool, parent: QObject | None = None) -> None:
        """
        Args:
            model: 목록 모델 — ``getRow`` · ``notifyChanged``를 쓴다
            pool: 일을 돌릴 스레드 풀
        """
        super().__init__(parent)
        self._model = model
        self._pool = pool
        self._generation: dict[ContentItem, int] = {}  # 카드마다의 마지막 요청 번호
        # 결과를 기다리는 일 — (카드, 요청 번호) → (일, 넘긴 moov, 그때의 구간). 결과가 올 때까지
        # 일의 참조를 든다(#124)
        self._jobs: dict[tuple, tuple] = {}

    def request(self, item: ContentItem) -> None:
        """카드가 받을 크기를 세기 시작한다. 셀 것이 없으면 아무것도 하지 않는다.

        대기 중인 인코딩 완료 VOD의 구간 카드이고, 지금의 주소에서 받은 moov를 쥐고 있으며,
        아직 크기를 모를 때만 센다.
        """
        kept = getattr(item, "section_head", None)
        if (
            item.downloadState != DownloadState.WAITING
            or not item.selections
            or item.is_segment_based
            or item.section_bytes is not None
            or kept is None
            or kept[0] != item.base_url
        ):
            return
        unfit = getattr(item, "section_unfit", frozenset())
        wanted = tuple(s for number, s in enumerate(item.selections) if number not in unfit)
        if not wanted:
            return
        generation = self._generation.get(item, 0) + 1
        self._generation[item] = generation
        token = (item, generation)
        # 이 카드의 앞 요청이 다른 moov를 세고 있으면 그만두게 한다 — 그 결과는 버려진다.
        # 같은 moov를 세고 있으면 둔다 — 그 결과는 요청 번호가 달라 버려질 뿐이다
        self._cancelJobs(item, keep=kept[1])
        job = SectionSizeJob(kept[1], wanted, token)
        job.done.connect(self._onDone)
        self._jobs[token] = (job, kept[1], item.selections)
        item.section_sizing = True  # 카드가 크기 자리에 "확인 중..."을 적는다
        self._model.notifyChanged(item)
        start_job(self._pool, job)  # 일의 마지막 참조는 메인 스레드에서 놓는다(#564)

    def cancel(self, item: ContentItem) -> None:
        """그 카드의 크기 세기를 그만두게 한다 — 해상도가 바뀌었거나 카드가 지워졌다 (#309).

        도는 일은 단계 사이에서 멈추고, 아직 시작하지 않은 일은 시작하지 않는다.
        결과를 기다리는 일의 참조는 그 일이 done을 알릴 때 놓는다.
        """
        self._cancelJobs(item, keep=None)

    def _cancelJobs(self, item: ContentItem, keep) -> None:
        """그 카드의 일 가운데 keep이 아닌 moov를 세는 것을 그만두게 한다."""
        for (owner, _generation), (job, moov, _selections) in self._jobs.items():
            if owner is item and moov is not keep:
                job.cancel()

    def pendingCount(self) -> int:
        """결과를 기다리는 일의 수."""
        return len(self._jobs)

    def _onDone(self, token, counted, size) -> None:
        """결과를 받는다 — 아직 유효하면 크기를 적는다. 카드가 쥔 moov는 그대로 둔다."""
        job, moov, selections = self._jobs.pop(token)
        item, generation = token
        if self._model.getRow(item) is None:
            self._generation.pop(item, None)  # 카드가 지워졌다
            return
        if self._generation.get(item) != generation:
            return  # 더 새 요청이 세고 있다 — 표시는 그 요청이 끝낸다
        item.section_sizing = False  # 다 셌다 — 쓸 수 없는 결과여도 "확인 중..."은 내린다
        self._model.notifyChanged(item)
        kept = getattr(item, "section_head", None)
        if (
            item.downloadState != DownloadState.WAITING
            or kept is None
            or kept[1] is not moov
            or item.selections != selections
            or not counted
        ):
            return
        item.section_bytes = size
        self._model.notifyChanged(item)


class SectionRefitJob(QObject):
    """해상도를 바꾼 뒤의 기준값 조회 한 건 — 풀 스레드에서 돌고 결과를 Signal로 메인에 넘긴다.

    조회는 요청한 순간의 값(``snapshot``)으로 한다 — 카드의 값은 그사이 또 바뀔 수 있다.
    ``token``은 요청을 가리키는 값이고 결과와 함께 돌려준다. 받는 쪽이 그것으로 늦게 온
    결과를 가려낸다.
    """

    done = Signal(object, object)  # (token, SectionBasis 또는 None — 조회 실패)

    def __init__(self, snapshot, token) -> None:
        super().__init__()
        self._snapshot = snapshot
        self._token = token
        self._stop = threading.Event()  # 그만두라는 표시 — 메인이 켜고 풀 스레드가 읽는다

    def cancel(self) -> None:
        """이 조회를 그만두게 한다 — 어느 스레드에서 불러도 된다. 그사이 해상도를 또 바꿨다."""
        self._stop.set()

    def run(self) -> None:
        """기준값을 조회해 done을 emit한다. 실패했거나 그만뒀으면 값 자리에 None을 싣는다."""
        try:
            # 그만둘지는 조회 함수가 묻는다 — 시작하기 전 · 받는 동안 · 단계 사이에(core.utils.stop).
            # 여기서는 그 물음에 답할 값만 이 스레드에 걸어 둔다. 조회는 moov를 읽느라 CPU를
            # 쓴다 — 도는 동안 화면이 굼떠지지 않게 백그라운드 일로 세고, 사용자가 조작하는
            # 동안에는 표를 읽는 조각 사이에서 잠깐 쉰다(core.utils.rest_break)
            with background_work(), stoppable(self._stop.is_set), resting_while(user_interacting):
                # 모듈 전역을 호출 시점에 조회한다 — 테스트의 monkeypatch 지점
                basis = section_basis.probe_section_basis(self._snapshot)
        except StopRequested:
            basis = None  # 그만뒀다 — 받는 쪽은 요청 번호로 이 결과를 버린다
        except Exception:
            logger.exception("해상도 변경 뒤 구간 기준값 조회 실패: %s", self._snapshot.vod_url)
            basis = None
        emit_from_worker(self.done.emit, self._token, basis)


class SectionRefitter(QObject):
    """구간이 있는 카드의 해상도가 바뀌면 구간을 새 해상도에 다시 맞춘다 (#309).

    두 단계다.

    1. **곧바로**: 목록 항목의 선언 프레임률로 맞춘다 — 네트워크를 타지 않는다. 카드에는
       길이를 확인하는 중이라고 표시된다(``section_check``)
    2. **조회가 끝나면**: 편집 창과 같은 조회(``probe_section_basis``)로 얻은 프레임률 · 길이로
       다시 맞춘다(``refit_to_basis``). 선언값과 조회값이 다르면 조회값이 이긴다. 조회가
       실패하면 1의 결과를 두고 길이를 확인하지 못했다고 표시한다

    두 단계 모두 **사용자가 마지막으로 확정한 구간**(``ContentItem.section_verified`` — 편집 창이
    확인할 때만 바뀐다)에서 출발한다. 맞춘 것을 또 맞추지 않는다 — 선언값으로 맞춘 것을
    조회값으로 또 맞추거나, 한 해상도에서 맞춘 것을 다음 해상도에 또 맞추면 반올림이 쌓인다.
    그래서 해상도를 몇 번 바꾸든 결과는 "원래 값을 지금의 해상도에 한 번 맞춘 것"이고, 원래
    프레임률로 돌아오면 원래 값이 그대로 나온다. 끝 당기기 · 늘리기 · 당길 수 없는 구간의
    판정도 원래 값과 그때의 길이에서 출발한다.

    늦게 온 결과는 버린다: 그사이 해상도를 또 바꿨거나(요청 번호가 다르다), 카드가 지워졌거나,
    대기 상태가 아니게 됐거나(받기 시작했다), 구간을 다시 편집한 경우다.

    조회가 도는 동안(``section_check``가 조회 중) 그 카드는 다운로드 대상에서 빠진다
    (``ContentViewModel.findItem``). 조회가 끝나면 ``settled``로 알린다 — 그 카드를 기다리던
    배치가 이어 간다.
    """

    settled = Signal(object)  # 카드의 조회가 끝났다(성공 · 실패) — 더는 조회 중이 아니다

    def __init__(self, model, pool: QThreadPool, parent: QObject | None = None) -> None:
        """
        Args:
            model: 목록 모델 — ``getRow`` · ``notifyChanged``를 쓴다
            pool: 조회를 돌릴 스레드 풀
        """
        super().__init__(parent)
        self._model = model
        self._pool = pool
        self._generation: dict[ContentItem, int] = {}  # 카드마다의 마지막 요청 번호
        # 결과를 기다리는 조회 — (카드, 요청 번호) → 조회 객체. 결과가 올 때까지 참조를 든다(#124)
        self._jobs: dict[tuple[ContentItem, int], SectionRefitJob] = {}

    def request(self, item: ContentItem) -> None:
        """카드의 해상도가 바뀌었다 — 구간을 선언값으로 맞추고 새 해상도의 조회를 시작한다.

        구간이 없는 카드, 대기가 아닌 카드, 확인된 구간이 없는 카드는 아무것도 하지 않는다 —
        조회도 돌리지 않는다.
        """
        verified = item.section_verified
        if item.downloadState != DownloadState.WAITING or not item.selections or verified is None:
            return
        selections, basis = verified
        declared = declared_frame_rate(SimpleNamespace(frame_rate=item.selected_frame_rate))
        if declared is not None and not same_frame_rate(basis.fps, declared):
            item.selections = refit_selections(selections, declared)
            item.section_frame_rate = item.section_refit_fps = declared
        else:
            item.selections = selections
            item.section_frame_rate, item.section_refit_fps = basis.fps, None
        item.section_end_pulled = item.section_end_extended = False
        item.section_unfit = frozenset()
        item.section_check = SECTION_CHECK_PENDING
        item.section_head = None  # 앞 해상도의 moov다 — 새 해상도의 조회가 끝나면 새로 둔다
        item.section_bytes = None  # 앞 해상도의 크기다 — 새 moov로 다시 센다

        self.cancel(item)  # 앞 해상도의 조회가 아직 돌고 있으면 그만두게 한다 — 결과는 버려진다
        generation = self._generation.get(item, 0) + 1
        self._generation[item] = generation
        token = (item, generation)
        snapshot = SimpleNamespace(
            content_type=item.content_type,
            base_url=item.base_url,
            vod_url=item.vod_url,
            resolution=item.resolution,
            stream=item.stream,
        )
        job = SectionRefitJob(snapshot, token)
        job.done.connect(self._onDone)
        self._jobs[token] = job
        start_job(self._pool, job)  # 일의 마지막 참조는 메인 스레드에서 놓는다(#564)
        self._model.notifyChanged(item)

    def cancel(self, item: ContentItem) -> None:
        """그 카드의 돌고 있는 조회를 그만두게 한다 — 해상도를 또 바꿨거나 카드가 지워졌다 (#309).

        참조는 그 조회가 done을 알릴 때 놓는다.
        """
        for (owner, _generation), job in self._jobs.items():
            if owner is item:
                job.cancel()

    def pendingCount(self) -> int:
        """결과를 기다리는 조회의 수."""
        return len(self._jobs)

    def _onDone(self, token, basis) -> None:
        """조회 결과를 받는다 — 아직 유효한 요청이면 구간을 조회값으로 다시 맞춘다."""
        self._jobs.pop(token, None)
        item, generation = token
        if self._model.getRow(item) is None:
            self._generation.pop(item, None)  # 카드가 지워졌다
            return
        if self._generation.get(item) != generation:
            return  # 그사이 해상도를 또 바꿨다 — 새 요청의 결과를 기다린다
        if (
            item.downloadState != DownloadState.WAITING
            or item.section_check != SECTION_CHECK_PENDING
            or item.section_verified is None
        ):
            return  # 받기 시작했거나 구간을 다시 편집했다
        if basis is None:
            item.section_check = SECTION_CHECK_UNVERIFIED
            self._model.notifyChanged(item)
            self.settled.emit(item)
            return
        # 사용자가 마지막으로 확정한 구간(원래 값)에서 출발한다. 맞춘 결과를 원래 값 자리에 적지
        # 않는다 — 적으면 다음에 해상도를 바꿀 때 맞춘 것을 또 맞추게 되어, 원래 프레임률로
        # 돌아와도 원래 값이 나오지 않는다(60 → 30 → 60에서 31번 프레임이 30이나 32가 된다)
        selections, old = item.section_verified
        result = refit_to_basis(selections, old, basis)
        rate = frame_rate(basis.fps)
        item.selections = result.selections
        item.section_frame_rate = rate
        item.section_check = ""
        item.section_refit_fps = rate if result.regridded else None
        item.section_end_pulled = result.end_pulled
        item.section_end_extended = result.end_extended
        item.section_unfit = result.unfit
        # 새 해상도를 조회하며 받은 moov(바이트 또는 색인) — 요청이 아직 유효하므로 지금의
        # 주소에서 받은 것이다. 받을 크기는 settled를 받은 쪽이 백그라운드에서 센다(SectionSizer)
        moov = getattr(basis, "mp4_head", None) or getattr(basis, "mp4_pending", None)
        item.section_bytes = None
        watch_section_head(moov)
        log_process_memory("조회 끝")
        keep_section_head(item, item.base_url, moov)
        logger.info(
            "해상도 변경으로 구간을 다시 맞춤: %sfps%s%s%s",
            format_fps(rate),
            " · 끝을 당김" if result.end_pulled else "",
            " · 끝을 늘림" if result.end_extended else "",
            f" · 당길 수 없는 구간 {len(result.unfit)}개" if result.unfit else "",
        )
        self._model.notifyChanged(item)
        self.settled.emit(item)
