"""다운로더 공통 실행 엔진 — BaseDownloader 추상 (#82, SPEC §6).

file(#73)·m3u8(#74) 엔진이 평행 중복으로 갖고 있던 실행 엔진을 이 클래스
한 곳으로 흡수했다: 워커 풀 관리·작업 큐잉·실패/저속 재큐잉, 적응형 스레드
스케일링과 관측 스레드, 일시정지/재개 처리, 진행률 집계 → ProgressEvent 통지.
로직·수식은 두 엔진에서 식 그대로 옮겼다 — 규칙은 기존 박제 테스트
(tests/core/sources/test_file_downloader_rules.py / test_m3u8_downloader_rules.py)가
시나리오·단언 무수정으로 고정한다.

하위 다운로더가 구현·오버라이드하는 것 (새 다운로더를 추가할 때 보는 목록):

필수 (추상):
- ``supports(content)``: 이 다운로더가 처리할 컨텐츠 타입 판정 — 서비스의
  선택 로직이 구체 클래스 분기 없이 이 답을 따른다
- ``prepare(content)``: "무엇을 받을지"를 DownloadPlan으로 만든다 (#83 —
  items는 file: 바이트 범위, m3u8: (index, 세그먼트) 튜플). 총 크기 조회·
  매니페스트 파싱 등 타입 고유 사전 조회는 여기서 한다. 계획의 총 크기·
  후처리 필요 여부는 run()이 계획에서 읽는다 — 실행 중 추측하지 않는다
- ``_download_item(item, part_num)``: 작업 1건의 다운로드 (재시도 판정 포함)
- ``_log_item_start(part_num, item)`` / ``_download_start_log_args()``:
  타입별 로그 형식 유지용
- ``_prepare_output()``: 수신 준비 (file: 빈 파일, m3u8: 임시 폴더·초기화 세그먼트)
- ``_cleanup_partial()``: 실패·중단 시 부분 산출물 정리

선택 (기본 구현 있음):
- ``postprocess()``: 다운로드 완료 후 마무리 (m3u8: 병합). 계획의
  requires_postprocess가 참일 때만 run()이 호출한다 (#83)
- ``_initial_queue(items)``: 시작 시 작업 큐 구성 (기본: 목록 그대로)
- ``_cleanup_after_run()``: 정상 경로 종료 후 정리 (기본 no-op)
- ``_progress_total_size()``: ProgressEvent.total_size (기본: 전체 크기,
  m3u8은 미리 알 수 없어 None)
- ``_postprocess_output_size()``: 후처리 종료 로그에 남길 산출물 크기 (기본:
  output_path의 크기. 산출물이 여럿인 구간 다운로드는 합을 돌려준다)
- 클래스 속성: ``run_thread_name``(서비스 워커 스레드 이름),
  ``worker_pool_prefix``(풀 스레드 이름), ``supports_selections``(구간 다운로드를
  받는지 — 기본은 거부), ``requires_base_url_resolution``
  (다운로드 시작 전 base_url 해석 필요 여부 — 서비스가 resolver를 주입·실행),
  ``_failure_exceptions``(run이 실패로 처리할 예외 — 그 외는 전파)

스레드·콜백 규칙 (#72~#75와 동일):
- 관측(속도 측정·스레드 조정·진행 통지)은 엔진이 소유하는 일반 스레드
  (_monitor_loop)가 수행하고, core/models/events.py의 ProgressEvent 콜백으로
  보고한다. 완료·실패도 같은 계약의 콜백으로 알린다.
- 관측 스레드는 **전송 단계 동안만** 산다 (#89) — 전송이 끝나면 run()이
  정지시키고, 후처리(병합·remux) 진행 통지는 _remux_streamed의 공급 루프가
  같은 ProgressEvent 콜백으로 보고한다.
- 일시정지·중단은 DownloadTaskModel의 상태와 pause_event를 그대로 사용한다.
- 콜백은 작업 스레드에서 호출된다 — 어댑터는 Signal emit까지만 해야 한다.

호출 규약: 소유자(서비스·스크립트)가 DownloadTaskModel.start()로 RUNNING
전이를 마친 뒤 run()을 호출한다. run()은 완료·중단·실패까지 블로킹한다.
data·logger는 DownloadData/DownloadLogger 호환 객체를 주입받는다.
"""

import errno
import heapq
import logging
import math
import os
import re
import shutil
import statistics
import threading
import time as tm
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import requests

from core.engine import http2_route, transport
from core.engine.latency import LatencyRecord, recording
from core.engine.segment_space import SectionUse, SegmentSpace, check_space
from core.engine.thread_control import (
    EVAL_FILL,
    EVAL_SECONDS,
    TARGET_CAP,
    EvalBinner,
    Sample,
    ThreadController,
)
from core.models.content import Content
from core.models.download_state import DownloadState
from core.models.engine_wire import ResumeRecord
from core.models.events import (
    FailedCallback,
    FinishedCallback,
    ProgressCallback,
    ProgressEvent,
)
from core.models.plan import DownloadPlan
from core.utils.ffmpeg import FFmpegCancelledError, FFmpegError, read_in_chunks, remux_stream
from core.utils.filesystem import FAT_MAX_FILE_BYTES, filesystem_name, is_fat
from core.utils.rest_break import rest_totals
from core.engine.retry import LINK_ERRORS, retry_delay
from core.utils.stop import StopRequested


# ============ 저속 판정 (#347) ============
# 응답 직후의 몇십 KB로 판정하면 잠깐 멎었다 풀리는 연결까지 끊는다. 시간 창으로 본다 —
# 응답 시작 뒤 이 시간(초)은 판정하지 않고, 그 뒤로는 최근 이 시간의 속도로 판정한다
_SLOW_WINDOW_SECONDS = 3.0
# 회선 전체가 느려진 순간에는 모든 연결이 임계 아래로 내려간다 — 그때 전부 끊으면 받던 것을
# 버리고 다시 붙는 일만 는다. 다른 연결들보다 유독 느린 연결만 끊는다
_SLOW_PEER_RATIO = 0.3  # 다른 연결들의 중앙 속도의 이 비율보다 느려야 저속으로 본다
_SLOW_MIN_PEERS = 3  # 비교할 연결이 이보다 적으면 임계와 재시작 이득만으로 판정한다
# 비교할 연결이 모자랄 때 새 연결이 낼 것으로 보는 속도(KB/s) — 저속 임계와 같은 값이다 (#891).
# 임계만으로 끊으면 새 연결도 느린 회선에서 같은 세그먼트를 끝없이 다시 받는다
_FEW_PEER_RESTART_KB_S = 100.0
_PEER_FRESH_SECONDS = 2.0  # 이보다 오래 속도를 알리지 않은 연결과는 견주지 않는다
# 느린 연결이라도 끊는 것이 이득일 때만 끊는다 — 그대로 두면 남은 양을 받는 데 걸릴 시간이,
# 끊고 다시 받는 데 걸릴 시간보다 뚜렷이 길 때다. 세그먼트는 처음부터 다시 받아야 해서
# 조금 느린 정도로는 끊는 쪽이 더 늦다
_RESTART_CONNECT_SECONDS = 1.0  # 새 요청의 첫 바이트까지 걸리는 시간(초)으로 셈하는 값
_RESTART_MARGIN = (
    1.5  # 그대로 두는 쪽이 이 배수를 넘게 오래 걸려야 끊는다 — 순간 속도가 크게 흔들린다
)


# ============ 요청 타임아웃 (#320) ============
# 다운로드 경로의 모든 요청(총 크기 조회 · 플레이리스트 · 초기화 세그먼트 · 범위 ·
# 세그먼트)이 쓰는 값이다. 타임아웃 없는 요청은 서버가 응답하지 않으면 끝나지 않아
# 다운로드가 실패하지도 못하고 멈춘다. 값은 범위 · 세그먼트 요청이 써 오던 그대로다.
REQUEST_TIMEOUT = 30  # 초 — 연결과 응답 대기 각각의 한도
_MONITOR_POLL_SECONDS = 0.1  # 관측 루프가 다음 표본을 기다리며 정지 · 상태 변화를 살피는 간격(초)
# 관측 루프의 세 일 (#557) — sampler · 스레드 조정 · 진행 통지. 조정은 sample을 1초 evaluation
# window(thread_control.EVAL_SECONDS)로 받아 sample 간격과 무관하고, 통지는 자기 주기로 낸다
# sampler가 회선 바이트 · 속도를 재는 간격(초) — 진행 막대가 1%씩 끊기지 않게 자주 잰다(오너 2026-11-10).
# 조정은 1초 window로, 통지의 속도 값은 최근 1초 평균이라 이 값과 무관하다
SAMPLE_SECONDS = 0.25
PROGRESS_SECONDS = SAMPLE_SECONDS  # 진행 통지(ProgressEvent) 간격(초) — 표본 간격의 정수배

# ============ 오류 재큐 상한 (#131) ============
# 상한이 없으면 영구 오류(404·403)가 무한 재큐돼 다운로드가 끝나지도,
# 실패하지도 않는다. 상한은 예외로 인한 재큐(_requeue_failed)에만 건다 —
# 저속 재큐(_requeue_slow)는 잘 동작하는 회선에서도 정상적으로 여러 번
# 발동하는 규칙이라, 함께 세면 느린 회선의 정상 다운로드가 실패한다.
_PERMANENT_ERROR_REQUEUE_LIMIT = 2  # 항목별 최대 재큐 횟수 — 총 3회 시도
_TRANSIENT_ERROR_REQUEUE_LIMIT = 10  # 항목별 최대 재큐 횟수 — 총 11회 시도
# 4xx 중 일시적일 수 있는 상태 — 요청 타임아웃(408)·과요청(429)은 재시도가 유효하다
_TRANSIENT_HTTP_STATUSES = frozenset({408, 429})

# ============ 전체 실패 판정 (#329) ============
# 받는 중인 모든 작업자가 연결 오류로 실패했고 이 시간(초) 동안 한 바이트도 받지 못했으면
# 회선이 끊긴 것으로 보고 다운로드를 끝낸다. 세 값 사이에 둔다:
# - 저속 판정 창(_SLOW_WINDOW_SECONDS, 3초)보다 길다 — 그 안에 같은 항목을 세 번 넘게 다시
#   요청한다(대기 0.5 · 1 · 2 · 4초). 몇 초짜리 끊김은 버틴다
# - 요청 타임아웃(REQUEST_TIMEOUT, 30초)보다 짧다 — 응답을 기다리며 서 있는 작업자는 실패로
#   세지 않으므로, 그런 작업자가 있으면 판정은 그 요청이 타임아웃으로 끝날 때까지 미뤄진다
# - 항목 하나가 일시 오류 상한(재큐 10회)에 닿는 데 드는 대기의 합(흔들림을 넣어 약 28초)보다
#   짧다 — 곧바로 실패하는 연결 오류에서 상한보다 이 판정이 먼저 와 사유가 회선 끊김으로 나간다
_ALL_FAILED_QUIET_SECONDS = 10.0

# ============ 멎은 요청 취소 (#396) ============
# 받은 바이트(응답 머리 포함) 없이 이 시간(초)이 지난 요청은 엔진이 취소하고 곧바로 다시 요청한다.
# 연결을 맺는 동안도 센다 — 끊김 중에 시작한 연결 시도는 SYN 재전송 간격대로 늦어져, 끊김이 끝난
# 뒤에도 몇 초에서 십여 초를 더 기다린다. 다시 요청하면 새 연결 시도가 곧바로 나간다.
# - 저속 판정 창(_SLOW_WINDOW_SECONDS, 3초)보다 길다 — 느리게라도 흐르는 연결은 바이트가 와서
#   시계가 다시 시작하므로 끊지 않는다(#347). 느린 회선의 몇 초짜리 멈춤도 버틴다
# - 요청 타임아웃(REQUEST_TIMEOUT, 30초)보다 짧다 — 멎은 연결이 읽기 시간 제한까지 서 있지 않는다
# 취소한 요청은 실패로 세지 않는다 — 위의 전체 실패 판정(10초)에 넣지 않는다
_STALL_CANCEL_SECONDS = 10.0
# 받는 중인 모든 작업자가 연결 오류로 실패했거나 멎어 취소됐고 이 시간(초) 동안 아무것도 받지
# 못했으면 회선이 끊긴 것으로 보고 끝낸다. 취소를 실패로 세지 않으면 응답이 영영 오지 않는 끊김
# (패킷만 사라지는 끊김)에서 다운로드가 끝나지 않는다. 값은 요청 타임아웃과 같다 — 취소가 없던 때
# 멎은 연결이 읽기 시간 제한으로 실패해 전체 실패 판정이 나던 시점이다
_STALLED_LOST_SECONDS = float(REQUEST_TIMEOUT)


def _free_stall_requeues() -> int:
    """한 항목이 실패로 세지 않고 멎어 취소될 수 있는 횟수 (#396).

    넘으면 그 뒤의 멎음 취소는 연결 오류로 세어 재큐 상한 · 대기를 거친다 — 매번 같은 첫 조각만
    보내고 멎는 서버에서 같은 세그먼트를 끝없이 다시 받지 않는다. 이어받는 파트가 취소 사이에 받아
    둔 바이트를 늘렸으면 거듭된 것으로 보지 않는다. 끊김 한 번은 늦은 판정
    (_STALLED_LOST_SECONDS) 안에 끝나고 한 항목은 취소 시간마다 한 번 취소되므로, 그 몫(30 / 10 =
    3번)까지는 끊김으로 본다. 호출 때 계산한다 — 두 시간을 바꾸면 따라 바뀐다.
    """
    return math.ceil(_STALLED_LOST_SECONDS / _STALL_CANCEL_SECONDS)


DISK_SPACE_SHORT = "Not enough disk space"  # 저장 폴더의 여유 공간이 만들 구간 파일보다 적다
# 구간 없는 세그먼트 다운로드 — 저장 폴더나 임시 폴더의 여유 공간이 받을 양보다 적다.
# 구간 파일을 만들지 않는 다운로드라 안내가 구간 파일을 말하지 않는다
DISK_SPACE_SHORT_WHOLE = "Not enough disk space for the download"


class DiskSpaceError(OSError):
    """여유 공간이 만들 파일보다 적어 받기를 시작하지 않았거나 받다가 멈췄다 (#309).

    mp4 구간 다운로드는 받기 전에 저장 폴더를 본다. 세그먼트 다운로드(m3u8 · 암호화 VOD)는
    받기 전과, 세그먼트를 몇 개 받아 크기를 다시 어림한 뒤에 임시 폴더와 저장 폴더를 본다
    (core/engine/segment_space.py).

    ``message_key``는 번역하지 않은 i18n 키 원문이다. 표시 계층이 번역한다. 구간 다운로드는
    ``DISK_SPACE_SHORT``, 구간 없는 세그먼트 다운로드는 ``DISK_SPACE_SHORT_WHOLE``다. OSError의
    하위라 파일을 쓰다 난 오류와 같은 실패 처리(통지 · 정리)를 탄다.
    """

    def __init__(self, needed: int, free: int, message_key: str = DISK_SPACE_SHORT) -> None:
        super().__init__(f"필요 {needed}바이트 · 여유 {free}바이트")
        self.message_key = message_key
        self.needed = needed  # 그 볼륨에 비어 있어야 하는 양(바이트)
        self.free = free  # 그 볼륨의 여유 공간(바이트)

    @property
    def failure_key(self) -> str:
        """다운로드 실패 안내 키 — ``message_key`` 그대로다 (#802)."""
        return self.message_key


# 받는 중인 모든 작업자가 연결 오류로 실패했고 한동안 아무것도 받지 못했다 — 회선이 끊겼다
NETWORK_LOST = "Network connection lost"


class NetworkLostError(requests.ConnectionError):
    """받는 중인 모든 작업자가 연결 오류로 실패했고 한동안 아무것도 받지 못해 끝냈다 (#329).

    항목마다의 재큐 상한까지 끌지 않고 끝낸다(``_ALL_FAILED_QUIET_SECONDS``). 회선이 돌아오기를
    기다려 이어 받지 않는다. 마지막 연결 오류를 원인(``__cause__``)으로 잇는다.

    ``message_key``는 번역하지 않은 i18n 키 원문이다. 표시 계층이 번역한다. 연결 오류의
    하위라 연결 오류를 받는 처리는 그대로 받는다.
    """

    def __init__(self, quiet_seconds: float) -> None:
        super().__init__(
            f"{quiet_seconds:.1f}초 동안 받은 데이터 없음 · 받는 작업자 모두 연결 오류"
        )
        self.message_key = NETWORK_LOST
        self.quiet_seconds = quiet_seconds  # 마지막으로 받은 뒤 지난 시간(초, 일시정지 제외)

    @property
    def failure_key(self) -> str:
        """다운로드 실패 안내 키 — ``message_key`` 그대로다 (#802)."""
        return self.message_key


def _is_network_error(exc: BaseException) -> bool:
    """서버의 답이 아니라 회선에서 난 오류인지 — 연결 실패 · 타임아웃 · 받다 끊김 (#329).

    HTTP 오류(서버가 답했다)와 잘린 본문(받기는 했다)은 회선이 살아 있다는 뜻이라 넣지 않는다.
    """
    return isinstance(exc, LINK_ERRORS)


@dataclass(frozen=True)
class _Requeue:
    """오류 재큐 한 번의 결정 — 락 안에서 정하고, 로그 · 실패 통지는 락 밖에서 한다 (#329)."""

    part_num: int  # 실패한 작업자의 슬롯
    attempt: int = 0  # 이 항목의 몇 번째 오류 재큐인가. 재큐하지 않았으면 0
    retry_in: float | None = None  # 다시 꺼낼 수 있을 때까지의 대기(초). 재큐하지 않았으면 None
    failure: BaseException | None = None  # 다운로드를 실패로 끝낼 때 알릴 예외
    reason: str = ""  # 실패로 끝낼 때 로그에 남길 사유
    stalled_for: float | None = None  # 멎어 취소한 요청을 다시 넣었으면 멎은 시간(초) (#396)
    stopped: bool = False  # 중지로 취소된 요청 — 다시 넣지도 남기지도 않는다 (#396)
    link_down: bool = False  # 회선 끊김 실패를 함께 쓰는 대기 뒤로 다시 넣었다 (#396)


# 저장 폴더의 파일 시스템(FAT · FAT32)이 파일 하나에 담을 수 있는 크기보다 만들 파일이 크다
FILE_TOO_LARGE_FOR_FAT = "File too large for a FAT32 drive"
# 파일을 쓰지 못했다 — 표시 계층이 OSError에 주는 것과 같은 이미 있는 키다
FILE_SAVE_FAILED = "Failed to save file"

# 쓰기가 "남은 공간이 없다"로 실패했을 때 ffmpeg가 stderr에 적는 글 — ffmpeg가 쓰다 실패하면
# OSError가 아니라 이 글이 든 실패로 온다
_NO_SPACE_TEXT = "No space left on device"
# 파일이 파일 시스템의 파일 하나의 한계를 넘었을 때(EFBIG) ffmpeg가 stderr에 적는 글
_FILE_TOO_LARGE_TEXT = "File too large"


class FileSizeLimitError(OSError):
    """저장 폴더의 파일 시스템이 담을 수 없는 크기의 파일을 만들게 되어 받지 않았다 (#309).

    FAT 계열(FAT · FAT32)은 파일 하나가 4GiB − 1바이트를 넘을 수 없다. 넘는 순간의 쓰기는
    공간이 넉넉해도 "남은 공간이 없다"로 실패한다 — 받기 전에 알린다. ``message_key``는
    번역하지 않은 i18n 키 원문이다. OSError의 하위라 파일을 쓰다 난 오류와 같은 실패 처리를 탄다.
    """

    def __init__(self, largest: int, filesystem: str) -> None:
        super().__init__(f"파일 {largest}바이트 · 파일 시스템 {filesystem}")
        self.message_key = FILE_TOO_LARGE_FOR_FAT
        self.largest = largest  # 만들 파일 가운데 가장 큰 것의 크기(바이트, 어림일 수 있다)
        self.filesystem = filesystem  # 저장 폴더의 파일 시스템 이름(OS가 준 그대로)

    @property
    def failure_key(self) -> str:
        """다운로드 실패 안내 키 — ``message_key`` 그대로다 (#802)."""
        return self.message_key


def _ran_out_of_space(exc: BaseException) -> bool:
    """그 실패의 원인 사슬에 "남은 공간이 없다"(ENOSPC)가 있는지.

    파이썬이 쓰다 실패하면 errno가 ENOSPC인 OSError로, ffmpeg가 쓰다 실패하면 stderr의 글이 든
    실패로 온다. 원인(``__cause__``)을 따라 올라가며 둘 다 본다.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            return True
        if _NO_SPACE_TEXT in str(exc):
            return True
        exc = exc.__cause__
    return False


def _hit_file_size_limit(exc: BaseException) -> bool:
    """그 실패의 원인 사슬에 "파일이 너무 크다"(EFBIG)가 있는지 — 파일 시스템의 파일 하나의 한계.

    FAT32는 파일 하나가 4GiB − 1바이트를 넘으면 쓰기가 실패한다. macOS · Linux는 EFBIG을 낸다
    (Windows는 ENOSPC — ``_ran_out_of_space``가 본다). 파이썬이 쓰다 실패하면 errno가 EFBIG인
    OSError로, ffmpeg가 쓰다 실패하면 stderr의 글("File too large")이 든 실패로 온다. 원인
    (``__cause__``)을 따라 올라가며 둘 다 본다 — ``_ran_out_of_space``와 같은 방식이다.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno == errno.EFBIG:
            return True
        if _FILE_TOO_LARGE_TEXT in str(exc):
            return True
        exc = exc.__cause__
    return False


class TruncatedBodyError(requests.RequestException):
    """받은 본문이 잘렸다 — 서버가 말한 길이나 파일이 스스로 말하는 크기보다 짧다 (#309).

    요청 예외의 하위라 워커의 실패 처리(재큐)가 그대로 받는다. 4xx가 아니므로 일시 오류로
    세어 여러 번 다시 받아 보고, 계속 잘려 오면 다운로드가 실패로 끝난다.
    """


def cut_order(lengths: Mapping[int, float]) -> list[int]:
    """구간을 만드는 순서 — 긴 구간부터, 길이가 같으면 번호순 (#309).

    세그먼트를 가장 많이 쥔 구간이 먼저 디스크를 비운다. 구간을 자르는 쪽(_cut_sections)과
    디스크 사용량을 어림하는 쪽(segment_space)이 같은 순서를 써야 어림이 맞는다.

    Args:
        lengths: 구간 번호 → 그 구간의 길이
    """
    return sorted(lengths, key=lambda number: (-lengths[number], number))


def _remove_fed_segment(path: str) -> None:
    """ffmpeg에 다 넘긴 세그먼트 파일을 지운다. 지우지 못해도 후처리는 이어 간다.

    지우지 못한 파일은 끝난 뒤 임시 폴더와 함께 지워진다 — 디스크를 덜 쓰는 일이
    실패했을 뿐 산출물은 그대로다.
    """
    try:
        os.remove(path)
    except OSError:
        pass


def _is_permanent_error(exc: BaseException) -> bool:
    """재시도해도 결과가 같은 오류인지 판정한다 (#131).

    4xx 응답(408·429 제외)은 같은 요청에 같은 답이 돌아온다 — 세그먼트
    소실(404)·권한/만료(403)가 대표다. 그 외(5xx·타임아웃·연결 끊김)는
    일시적일 수 있어 재시도 여지를 더 준다.
    """
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        return 400 <= status < 500 and status not in _TRANSIENT_HTTP_STATUSES
    return False


# 실패 키 — ffmpeg는 돌았지만 받은 데이터로 결과 파일을 만들지 못했다
POSTPROCESS_INVALID = "Postprocessing failed - invalid segments"


class PostprocessError(Exception):
    """후처리(remux) 실패 (#92).

    다운로드 자체는 완결된 상태라, 이 실패로 세그먼트(임시 폴더)를 지우지
    않는다 — 수십 분짜리 재다운로드를 강요하지 않기 위함이다. 불완전한
    산출물은 후처리 단계가 이미 삭제했다. run()이 이 예외를 일반 실패와
    구분해 처리한다.
    """

    @property
    def failure_key(self) -> str:
        """다운로드 실패 안내 키 — 원인(``__cause__``)이 키를 들면 그 키다 (#180 · #309 · #802).

        "ffmpeg 실행 파일을 못 찾음"(``FFmpegNotFoundError``)과 "구간을 자르지 못함"
        (``CutError``)은 유저가 할 수 있는 조치가 손상과 다르다. 원인이 키를 들지 않거나 원인이
        없으면 손상 쪽 키를 준다 — 설치 안내는 확신할 때만 보인다.
        """
        cause_key = getattr(self.__cause__, "failure_key", None)
        return cause_key if cause_key else POSTPROCESS_INVALID


def _with_rests(note: str, before: tuple[int, float], after: tuple[int, float]) -> str:
    """준비 줄에 덧붙일 말 뒤에, 준비하는 동안 조작 때문에 쉰 횟수 · 시간을 잇는다 (#309).

    사용자가 조작하는 동안 색인 해석은 조각 사이에서 쉰다(``core.utils.rest_break``) — 준비가
    길었을 때 그 쉼 때문인지를 로그로 가른다. 쉰 적이 없으면 note 그대로다.

    Args:
        before: 준비를 시작할 때의 ``rest_totals()``
        after: 준비를 끝냈을 때의 ``rest_totals()``
    """
    rests = after[0] - before[0]
    if rests <= 0:
        return note
    rested = f"rested {rests} times for {after[1] - before[1]:.2f}s"
    return f"{note} - {rested}" if note else rested


class _PostprocessAborted(Exception):
    """후처리 공급 루프의 사용자 중단 신호 — 실패가 아니라 중단 경로로 보낸다."""


# 구간 없는 후처리에서 세그먼트를 다 넘긴 뒤 ffmpeg가 끝나기를 기다리는 제한 시간(초) — 남은
# 일은 받은 것을 마저 쓰고 mp4의 moov를 쓰는 것이다. 구간 컷의 복사 단계와 같은 한 시간
_REMUX_END_TIMEOUT = 3600


# 컷 진행을 이만큼 오를 때마다 알린다 — 막대의 1%보다 잘게, ffmpeg가 알리는 횟수보다는 드물게
_CUT_PROGRESS_STEP = 0.002


class SectionCutProgress:
    """구간마다의 컷 진행(0~1)을 구간 길이로 가중해 하나의 값(0~1)으로 합친다 (#309).

    구간 하나를 자르는 동안에는 ``section(number)``이 돌려준 함수로 그 구간의 진행을 받고,
    그 구간의 일이 끝나면(자르지 못했어도) ``finish(number)``로 그 구간의 몫을 다 채운다.
    알리는 값은 줄지 않는다. 1은 모든 구간이 끝났을 때만 알린다.
    """

    def __init__(self, lengths: dict[int, float], publish: Callable[[float], None]) -> None:
        self._lengths = lengths
        self._total = sum(lengths.values())
        self._publish = publish
        self._finished: set[int] = set()
        self._published = 0.0

    def section(self, number: int) -> Callable[[float], None]:
        """그 구간의 컷이 진행(0~1)을 알릴 함수 — 컷 함수의 on_progress로 넘긴다."""

        def on_progress(fraction: float) -> None:
            inside = min(max(fraction, 0.0), 1.0)
            self._advance(self._done() + self._lengths[number] * inside, final=False)

        return on_progress

    def finish(self, number: int) -> None:
        """그 구간의 일이 끝났다 — 만들었든 자르지 못했든 그 구간의 몫을 다 채운다."""
        self._finished.add(number)
        self._advance(self._done(), final=True)

    def _done(self) -> float:
        return sum(self._lengths[number] for number in self._finished)

    def _advance(self, amount: float, final: bool) -> None:
        everything = len(self._finished) == len(self._lengths)
        value = 1.0 if everything else amount / self._total if self._total > 0 else 0.0
        if not everything:
            value = min(value, 0.999)  # 1은 모든 구간이 끝났을 때만
        if value <= self._published:
            return
        if not final and value - self._published < _CUT_PROGRESS_STEP:
            return
        self._published = value
        self._publish(value)


# 재개 직후의 속도를 잴 때, 직전 측정 뒤로 받던 시간이 이보다 짧으면 재지 않는다(초) —
# 수십 ms로 나누면 값이 튄다
_MIN_ACTIVE_SECONDS = 0.1


class _PauseClock:
    """일시정지가 이어진 시간을 잰다 — 컷이 일시정지를 물을 때마다(짧은 간격) 본다 (#309).

    컷의 단계 시간에는 ffmpeg가 멈춰 있던 시간이 들어 있다. 단계가 끝날 때 ``take``로 그동안의
    일시정지 시간을 꺼내 뺀다. 여러 스레드가 부른다(컷을 도는 스레드 · ffmpeg를 지켜보는 스레드).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since: float | None = None  # 일시정지를 처음 본 시각. 일시정지 중이 아니면 None
        self._total = 0.0  # 꺼내 가지 않은 일시정지 시간(초)

    def see(self, paused: bool) -> None:
        """지금 일시정지 중인지 본 것을 적는다."""
        now = tm.perf_counter()
        with self._lock:
            if paused and self._since is None:
                self._since = now
            elif not paused and self._since is not None:
                self._total += now - self._since
                self._since = None

    def take(self) -> float:
        """지난번에 꺼낸 뒤로 일시정지가 이어진 시간(초)을 꺼낸다 — 아직 일시정지 중이면 지금까지."""
        now = tm.perf_counter()
        with self._lock:
            if self._since is not None:
                self._total += now - self._since
                self._since = now
            taken, self._total = self._total, 0.0
        return taken


class _SlowWatch:
    """요청 하나의 저속 판정 창 (#347).

    응답을 받기 시작할 때 만들고(``BaseDownloader._watch_slow``), 조각을 받을 때마다
    ``is_slow``에 그때까지의 경과 시간과 받은 양을 넣는다. 경과 시간은 일시정지한 시간을 뺀
    단조 시계 값이어야 한다.
    """

    def __init__(
        self,
        engine: "BaseDownloader",
        part_num: int,
        expected: int | None,
        resumes: bool,
        item: object,
    ) -> None:
        self._engine = engine
        self._part_num = part_num
        self._expected = expected  # 이 응답이 줄 본문의 길이(바이트). 모르면 None
        self._resumes = resumes  # 끊은 뒤 받은 데서 이어받는가(아니면 처음부터 다시 받는다)
        self._item = item  # 받는 항목(세그먼트 · 파트) — 비교할 연결이 모자랄 때 끊은 것을 센다
        self._window: deque[tuple[float, int]] = deque([(0.0, 0)])  # (경과 시간, 받은 양)

    def is_slow(self, elapsed: float, received: int) -> bool:
        """이 연결을 지금 저속으로 끊을지 답한다.

        응답 시작 뒤 ``_SLOW_WINDOW_SECONDS``가 지나기 전에는 판정하지 않는다. 그 뒤로는
        최근 그 시간 동안의 속도가 임계 미만이고, 다른 연결들의 중앙 속도보다도 뚜렷이
        느리고, 끊고 다시 받는 쪽이 뚜렷이 빠를 때만 참이다(``_restart_pays``). 견줄 연결이
        모자라면 다른 연결과의 비교를 빼고 판정한다(``_cut_with_few_peers``). 받을 양을 모르면
        이득을 셈하지 않는다 — 그 셈을 할 수 없을 때 끊지 않기로 하면 혼자 받는 느린 연결이
        끝까지 남는다. 참이면 호출자는 반드시 끊는다 — 끊은 것으로 세어 둔다.
        """
        window = self._window
        window.append((elapsed, received))
        while len(window) > 1 and window[1][0] <= elapsed - _SLOW_WINDOW_SECONDS:
            window.popleft()
        span = elapsed - window[0][0]
        if span <= 0:
            return False
        speed_kb_s = (received - window[0][1]) / span / 1024
        engine = self._engine
        now = engine._now()
        engine._publish_speed(self._part_num, speed_kb_s, now)
        if elapsed < _SLOW_WINDOW_SECONDS:
            return False
        if speed_kb_s >= engine._slow_speed_threshold_kb_s:
            return False
        peers = engine._peer_speeds(self._part_num, now)
        if len(peers) < _SLOW_MIN_PEERS:
            return self._cut_with_few_peers(received, speed_kb_s)
        peer_speed_kb_s = statistics.median(peers)
        if speed_kb_s >= _SLOW_PEER_RATIO * peer_speed_kb_s:
            return False  # 다른 연결들도 느리다 — 회선 전체의 일이다
        if self._expected is None:
            return True  # 받을 양을 모른다 — 이득을 셈할 수 없어 여기까지의 판정으로 끊는다
        return self._restart_pays(self._expected, received, speed_kb_s, peer_speed_kb_s)

    def _cut_with_few_peers(self, received: int, speed_kb_s: float) -> bool:
        """비교할 연결이 모자랄 때, 임계보다 느린 이 연결을 끊을지 정한다 (#891).

        새 연결도 느리면 끊을수록 늦어지므로 한 항목은 한 번만 끊는다. 새 연결의 속도는
        ``_FEW_PEER_RESTART_KB_S``로 보고 이득일 때만 끊는다. 받을 양을 모르면 이득을 셈하지 않는다.
        """
        cuts = self._engine._few_peer_cuts
        if self._item in cuts:
            return False
        if self._expected is not None and not self._restart_pays(
            self._expected, received, speed_kb_s, _FEW_PEER_RESTART_KB_S
        ):
            return False
        cuts.add(self._item)
        return True

    def _restart_pays(
        self, expected: int, received: int, speed_kb_s: float, peer_speed_kb_s: float
    ) -> bool:
        """끊고 다시 받는 쪽이 그대로 두는 쪽보다 뚜렷이 빨리 끝나는가.

        그대로 두면 남은 양 ÷ 이 연결의 최근 속도, 끊으면 다시 받을 양 ÷ 다른 연결들의 중앙
        속도(모자라면 가정한 속도) + 새 요청의 시작 비용이 든다. 다시 받을 양은 이어받는 경로면
        남은 양, 아니면 응답 전체다.
        """
        remaining = expected - received
        if remaining <= 0:
            return False
        if speed_kb_s <= 0:
            return True  # 최근 창에 한 바이트도 오지 않았다 — 그대로 두면 끝나지 않는다
        redo = remaining if self._resumes else expected
        keep_seconds = remaining / 1024 / speed_kb_s
        restart_seconds = redo / 1024 / peer_speed_kb_s + _RESTART_CONNECT_SECONDS
        return keep_seconds > _RESTART_MARGIN * restart_seconds


class BaseDownloader(ABC):
    """작업 목록 기반 멀티스레드 다운로드의 공통 실행 엔진."""

    # 서비스가 이 다운로더의 run()을 실행할 워커 스레드 이름 (다운로드 로그 형식 보존)
    run_thread_name: str = "DownloadThread"
    # ThreadPoolExecutor 풀 스레드 이름 접두사
    worker_pool_prefix: str = "DownloadWorker"
    # 다운로드 시작 전 base_url 해석(resolver 주입·실행)이 필요한지 — 서비스가 참조
    requires_base_url_resolution: bool = False
    # 복호화 키 리졸버 주입이 필요한지 — 서비스가 참조해 set_key_resolver를 호출한다 (#57).
    # 키 취득은 유저 쿠키가 필요해 core가 직접 할 수 없다(core→app 의존 금지)
    requires_key_resolution: bool = False
    # 구간 다운로드(비어 있지 않은 selections)를 받는지 (#309). 받지 않는 다운로더는
    # run()이 NotImplementedError로 거부한다 — 조용히 전체를 받지 않는다
    supports_selections: bool = False
    # 구간 하나의 컷 진행 가운데 프레임 정보 읽기가 차지하는 몫(0~1) — 막대가 고르게 오르게
    # 하는 데만 쓴다(틀려도 진행은 거꾸로 가지 않는다). 세그먼트 다운로더가 형식에 맞게 정한다
    _cut_read_share: float = 0.0
    # 후처리 시작 로그(#110)에 남길 작업 이름 — 현행 세그먼트 경로는 모두 remux다
    postprocess_kind: str = "remux"
    # run()이 실패 콜백으로 환원할 예외 타입 — 그 외 예외는 전파한다
    _failure_exceptions: tuple[type[BaseException], ...] = (Exception,)
    # 저속 재큐 판정 임계(KB/s) — 기본값 100은 구 규칙 그대로 불변.
    # 속성으로 둔 이유(#160): pause/resume 통합 테스트가 느린 CI 러너에서
    # 정상적인 저속 재큐를 유발해 간헐 실패했다(3회 중 2회). 테스트가 0으로
    # 두면 판정이 비활성화되어 러너 속도와 무관해진다. 제품 동작 무변경
    _slow_speed_threshold_kb_s: float = 100.0

    def __init__(
        self,
        data,
        logger,
        on_progress: ProgressCallback | None = None,
        on_finished: FinishedCallback | None = None,
        on_failed: FailedCallback | None = None,
        on_merge_start: Callable[[], None] | None = None,
    ) -> None:
        """엔진을 생성한다.

        Args:
            data: DownloadData 호환 공유 데이터 (진행률·엔진 변수·model 보유)
            logger: DownloadLogger 호환 로거
            on_progress: 관측 주기마다 ProgressEvent를 받는 콜백
            on_finished: 정상 완료 시 인자 없이 호출되는 콜백
            on_failed: 실패 시 예외 객체를 그대로 받는 콜백
            on_merge_start: 후처리(병합) 시작 시 인자 없이 호출되는 콜백.
                후처리가 없는 다운로더는 호출하지 않는다
        """
        self.s = data
        self.model = data.model
        self.logger = logger
        self.lock = threading.Lock()
        self.future_dict: dict = {}
        # 항목별 오류 재큐 횟수 (#131) — 상한 판정용. 저속 재큐는 세지 않는다
        self._error_requeues: dict = {}
        # 항목 → (이어받을 바이트가 늘지 않은 채 거듭된 멎음 취소 횟수, 마지막 취소 때 이어받을 바이트)
        # (#396) — 횟수가 _free_stall_requeues()를 넘으면 연결 오류로 센다
        self._stall_requeues: dict = {}
        # 멎은 시간을 마지막으로 맞춘 때의 일시정지 합(초) (#396) — 바뀌었으면 표본 사이에 일시정지했다
        self._stall_paused_seen = 0.0
        # 오류로 재큐해 대기 중인 항목 → 다시 꺼낼 수 있는 시각(_retry_now 기준) (#329).
        # 항목은 remaining_ranges에 그대로 있고, 이 시각 전에는 실행 루프가 꺼내지 않는다
        self._retry_at: dict = {}
        self._retry_heap: list = []  # (시각, 순번, 항목) — 가장 먼저 풀리는 항목을 찾는다
        self._retry_seq = 0  # 힙에서 시각이 같은 항목끼리 비교하지 않게 붙이는 순번
        # 마지막으로 바이트를 받은 시각(_retry_now 기준). 전송을 시작할 때 채운다 (#329)
        self._received_at: float | None = None
        # 마지막으로 받은 뒤 연결 오류로 실패한 작업자의 슬롯 — 전체 실패 판정용 (#329)
        self._failing_slots: set[int] = set()
        # 마지막으로 받은 뒤 멎어 취소됐거나 pycurl 전송이 회선 끊김(LinkDownError)으로 실패한 적이
        # 있는 작업자의 슬롯 (#396) — 다시 요청해도 지우지 않는다. 받거나 서버가 답하면 지운다.
        # 회선 끊김의 늦은 판정(_STALLED_LOST_SECONDS)용
        self._stalled_slots: set[int] = set()
        # 회선 끊김(LinkDownError) 뒤 모든 작업자가 함께 기다리는 대기의 몇 번째 차례인가 (#396) —
        # 받거나 서버가 답하면 0으로 돌린다
        self._link_down_round = 0
        # 이 시각(_retry_now 기준) 전에는 어떤 항목도 꺼내지 않는다 — 회선 끊김 뒤 함께 기다리는
        # 대기의 끝 (#396). 새 항목도 이 대기를 따른다
        self._link_down_until = 0.0
        # 슬롯 → 그 작업자가 지금 받는 항목의 전송 감시 (#396) — 관측 루프가 멎은 요청을 취소하고,
        # 중지하면 실행 루프가 모두 취소한다
        self._watches: dict[int, transport.TransferWatch] = {}
        self._route: http2_route.SegmentRoute | None = None  # 작업자의 HTTP/2 전송 (#867)
        self._latency: LatencyRecord | None = None  # 이번 실행의 연결 · 첫 응답 시간 (#889)
        # 이번 실행을 실패로 끝내기로 정했는가 — 락 안에서 한 번만 정하고, 정한 뒤에는 새로
        # 꺼내지도 다시 알리지도 않는다 (#329)
        self._fatal_claimed = False
        # 전송 종료 시 관측 스레드를 깨워 끝내는 신호 — 후처리는 관측 대상이 아니다 (#89)
        self._monitor_stop = threading.Event()
        # 작업이 끝나 슬롯이 빈 것을 실행 루프에 알리는 신호 — 루프는 이것을 최대 0.1초 기다린다.
        # 고정 0.1초를 쉬면 처리량이 작업자 수 × 초당 10개로 묶였다 (#376)
        self._slot_freed = threading.Event()
        self._pause_clock = _PauseClock()  # 컷이 도는 동안의 일시정지 시간
        self._cut_paused = 0.0  # 지금 자르는 구간에서 일시정지한 시간의 합(초)
        # 이번 실행이 실패를 알렸는지 — 실패로 멈춘 것과 사용자가 멈춘 것을 로그에서 가른다
        self._failure_notified = False
        self._measured_paused = 0.0  # 속도를 마지막으로 잰 때까지 일시정지한 시간의 합(초)
        # 이번 실행의 후처리(remux)가 산출물(output_path)을 쓰기 시작했는지 — 세그먼트를 받는
        # 다운로더의 정리는 그 뒤에만 산출물을 지운다 (#412)
        self._remux_started = False
        # 전송 중 관측된 정점 동시 스레드 수 — 전송 종료 요약 로그용 (#110)
        self._peak_threads = 0
        # 목표 스레드 조정기 (#112 · #347) — 첫 표본에 만든다(_adjust_threads)
        self._threads: ThreadController | None = None
        # 표본을 조정기의 1초 판정 표본으로 묶는다 (#557) — 조정기와 함께 만든다
        self._binner: EvalBinner | None = None
        self._measured_at: float | None = None  # 속도를 마지막으로 잰 시각 (#347)
        # 마지막 sample이 잰 시간(초) — window의 가중치. 재기 전(관측 루프 밖에서 조정만 부르는 테스트 ·
        # 시뮬레이션)에는 sample 하나를 1초로 본다 — 1초 틱으로 부르면 sample 하나가 window 하나다
        self._sample_seconds = EVAL_SECONDS
        # 최근 1초의 sample (잰 시간, 속도) — 통지의 속도 값(1초 평균)을 셈한다 (#557)
        self._recent_samples: deque[tuple[float, float]] = deque()
        self._logged_at: float | None = None  # 속도 줄을 마지막으로 남긴 시각 — 1초에 한 번
        # 슬롯 → (알린 시각, KB/s). 저속 판정이 다른 연결과 견주는 데 쓴다 (#347)
        self._conn_speeds: dict[int, tuple[float, float]] = {}
        # 비교할 연결이 모자랄 때 저속으로 끊은 항목 — 한 항목은 한 번만 그렇게 끊는다 (#891)
        self._few_peer_cuts: set[object] = set()
        self._on_progress: ProgressCallback = on_progress or (lambda event: None)
        self._on_finished: FinishedCallback = on_finished or (lambda: None)
        self._on_failed: FailedCallback = on_failed or (lambda exc: None)
        self._on_merge_start: Callable[[], None] = on_merge_start or (lambda: None)
        self._on_resume_point: Callable[[ResumeRecord], None] = lambda record: None
        # requires_key_resolution인 다운로더에 서비스가 주입한다 (#57)
        self._key_resolver = None
        # 만든 moov 색인을 넘겨받는 함수 — 서비스가 주입한다 (#818). None이면 알리지 않는다
        self._index_watcher: Callable[[object], None] | None = None
        # 세그먼트 다운로더가 prepare에서 채운다 — 받을 양의 어림과 여유 공간 검사 (#309).
        # None이면 검사하지 않는다(mp4는 제 방식으로 본다)
        self._space: SegmentSpace | None = None

    @property
    def state(self) -> DownloadState:
        """현재 다운로드 상태 (DownloadTaskModel에 위임)."""
        return self.model.state

    @property
    def adjust_count(self) -> int:
        """정체 중 붕괴 방향으로 센 틱 수(음수). 조정기가 아직 없으면 0이다."""
        return self._threads.collapse_count if self._threads is not None else 0

    def set_on_progress(self, callback: ProgressCallback) -> None:
        """진행 이벤트 콜백을 등록한다 (어댑터가 생성 후 연결하는 경우용)."""
        self._on_progress = callback

    def set_key_resolver(self, resolver) -> None:
        """복호화 키 리졸버를 등록한다 (requires_key_resolution인 다운로더용, #57).

        리졸버는 ``(content, key_uri) -> bytes``다. 쿠키 로드·인증 요청은 앱
        계층이 수행하며 core는 호출만 한다.
        """
        self._key_resolver = resolver

    def set_index_watcher(self, watcher: Callable[[object], None] | None) -> None:
        """이 엔진이 만든 moov 색인을 넘겨받을 함수를 등록한다 (#818).

        색인을 쓰는 다운로더(파일 다운로더)만 부른다 — 다른 다운로더에서는 불리지 않을 뿐이다.
        함수는 실행 스레드에서 불리므로 어느 스레드에서 불려도 되는 것이어야 한다. 함수는 색인에
        강한 참조를 남기지 않아야 한다 — 남기면 다운로드가 끝나도 색인이 풀리지 않는다.
        """
        self._index_watcher = watcher

    def set_on_resume_point(self, callback: Callable[[ResumeRecord], None]) -> None:
        """이어받기 기록을 받을 콜백을 등록한다 (#190). 기록을 만들지 않는 다운로더는 부르지 않는다."""
        self._on_resume_point = callback

    def report_resume_point(self) -> None:
        """지금까지 받은 것의 이어받기 기록을 알린다 (기본: 없음) — 일시정지한 쪽도 부른다 (#190)."""

    def suspend(self) -> bool:
        """받은 것을 남기고 멈춘다 (기본: 지원하지 않음) (#190).

        Returns:
            멈추기 시작했는지. 거짓이면 아무것도 바뀌지 않았다
        """
        return False

    @property
    def suspended(self) -> bool:
        """suspend를 받아들였는지 (#190)."""
        return False

    # ============ 시계 · 저속 판정 도우미 (#347) ============

    def _now(self) -> float:
        """단조 시계(초). 속도 측정과 저속 판정이 쓴다 — 벽시계는 시각 보정에 흔들린다."""
        return tm.perf_counter()

    def _retry_now(self) -> float:
        """일시정지한 시간을 뺀 단조 시계(초) — 재요청 대기와 전체 실패 판정이 쓴다 (#329).

        일시정지해 있는 동안은 흐르지 않는다 — 일시정지한 시간은 대기에도, 아무것도 받지 못한
        시간에도 넣지 않는다. 재개하면 남은 대기를 이어 간다.
        """
        return self._now() - self.s.model.paused_seconds

    def _wait_while_paused(self) -> float:
        """일시정지 중이면 풀릴 때까지(재개 · 중단) 기다리고, 기다린 시간(초)을 돌려준다.

        받는 스레드는 이 시간을 속도 판정에서 뺀다 — 빼지 않으면 일시정지한 만큼 속도가
        낮게 나와 재개 직후 파트가 느린 속도로 끊긴다.
        """
        if self.state != DownloadState.PAUSED:
            return 0.0
        started = self._now()
        self.s._pause_event.wait()
        return self._now() - started

    def _watch_slow(
        self,
        part_num: int,
        expected: int | None = None,
        resumes: bool = False,
        item: object = None,
    ) -> _SlowWatch:
        """요청 하나의 저속 판정 창을 만든다 — 응답을 받기 시작할 때 부른다.

        Args:
            expected: 이 응답이 줄 본문의 길이(바이트). 모르면 None — 그러면 재시작 이득을 셈하지 않는다
            resumes: 끊은 뒤 받은 데서 이어받는 경로인가. 아니면 처음부터 다시 받는 것으로 셈한다
            item: 받는 항목(재큐할 때 넣는 값) — 비교할 연결이 모자랄 때 항목마다 한 번만 끊게 한다
        """
        self._conn_speeds.pop(part_num, None)
        return _SlowWatch(self, part_num, expected, resumes, item)

    def _publish_speed(self, part_num: int, speed_kb_s: float, now: float) -> None:
        """이 슬롯의 지금 속도를 알린다 — 다른 연결의 저속 판정이 견준다."""
        self._conn_speeds[part_num] = (now, speed_kb_s)

    def _peer_speeds(self, part_num: int, now: float) -> list[float]:
        """이 슬롯을 뺀, 방금(now 기준) 속도를 알린 연결들의 속도(KB/s)."""
        return [
            speed
            for slot, (at, speed) in list(self._conn_speeds.items())
            if slot != part_num and now - at <= _PEER_FRESH_SECONDS
        ]

    def _abandon_response(self, part_num: int, response) -> None:
        """받다 만 응답을 닫고 그 슬롯의 속도 기록을 지운다 — 저속 재시작으로 빠져나올 때 부른다.

        닫지 않으면 본문이 남은 연결이 참조가 풀릴 때까지 열려 있다.
        """
        self._conn_speeds.pop(part_num, None)
        close = getattr(response, "close", None)
        if close is not None:
            close()

    # ============ 멎은 요청 취소 (#396) ============

    def _watched_item(self, item, part_num: int) -> int:
        """작업 1건을 전송 감시를 건 채 받는다 — 실행 루프가 워커 풀에 넘기는 일이다.

        감시를 슬롯에 둔 동안 관측 루프는 멎은 요청을 취소하고(``_cancel_stalled``), 중지하면
        실행 루프가 모두 취소한다. 감시를 둔 뒤에 중지를 한 번 더 본다 — 실행 루프가 취소를 돈
        다음에 둔 감시도 중지로 끊기게 한다.
        """
        with recording(self._latency), transport.watching(self._route) as watch:
            self._watches[part_num] = watch
            try:
                if self.state == DownloadState.WAITING:
                    watch.cancel(transport.CANCEL_STOP)
                return self._download_item(item, part_num)
            finally:
                if self._watches.get(part_num) is watch:
                    del self._watches[part_num]

    def _cancel_watches(self, reason: str) -> None:
        """받는 중인 모든 요청에 취소를 건다."""
        for watch in list(self._watches.values()):
            watch.cancel(reason)

    def _cancel_stalled(self) -> None:
        """받은 바이트 없이 ``_STALL_CANCEL_SECONDS``가 지난 요청을 취소한다 — 관측 루프가 부른다.

        취소된 작업자는 ``TransferCancelled``를 받아 받기 루프의 요청 예외 처리로 빠지고,
        ``_requeue_failed``가 실패와 따로 세어 곧바로 다시 요청한다.
        """
        paused = self.s.model.paused_seconds
        if paused != self._stall_paused_seen:
            # 지난 표본 뒤에 일시정지했다가 재개했다 — 그 시간은 멎은 시간이 아니다
            self._stall_paused_seen = paused
            self._restart_stall_clocks()
            return
        for watch in list(self._watches.values()):
            watch.cancel_if_stalled(_STALL_CANCEL_SECONDS)

    def _answered_since_stall(self, part_num: int) -> bool:
        """part_num 밖의 슬롯 가운데 지금 요청이 최근에 바이트(응답 머리 포함)를 받은 것이 있는지.

        멎어 취소된 이력(``_stalled_slots``)은 본문 바이트가 와야 지워진다. 다시 보낸 요청이 응답
        머리만 받은 참이면 이력은 남아 있어도 회선은 답하고 있다 — 늦은 회선 끊김 판정에서 뺀다.
        self.lock 안에서 부른다.
        """
        return any(
            watch.received_within(_STALL_CANCEL_SECONDS)
            for slot, watch in list(self._watches.items())
            if slot != part_num
        )

    def _restart_stall_clocks(self) -> None:
        """멎은 시간을 지금부터 다시 센다 — 일시정지에서 재개한 직후 관측 루프가 부른다.

        일시정지한 동안 받지 못한 시간은 멎은 시간이 아니다. 재개 직후 그 시간 때문에 취소하지 않는다.
        """
        for watch in list(self._watches.values()):
            watch.restart_clock()

    # ============ 하위 다운로더의 책임 (추상) ============

    @classmethod
    @abstractmethod
    def supports(cls, content: Content) -> bool:
        """이 다운로더가 해당 컨텐츠를 처리할 수 있는지 판정한다."""

    @abstractmethod
    def prepare(self, content: Content) -> DownloadPlan:
        """다운로드 계획(DownloadPlan)을 만든다 (타입 고유 사전 조회 포함).

        계획의 part_count가 max_threads·total_ranges·진행 배열의 기준이 되고,
        total_size·requires_postprocess도 run()이 계획에서 읽는다 (#83).
        """

    @abstractmethod
    def _download_item(self, item, part_num: int) -> int:
        """작업 1건을 다운로드한다 (저속 재시도·일시정지·중단 핸들링 포함).

        풀 스레드에서 실행된다. part_num 반환이 완료 콜백의 슬롯 해제 신호다.
        """

    @abstractmethod
    def _log_item_start(self, part_num: int, item) -> None:
        """작업 시작 로그를 남긴다 (타입별 로그 메서드·형식 유지)."""

    @abstractmethod
    def _download_start_log_args(self) -> tuple:
        """log_download_start 인자 (타입별 로그 형식 유지)."""

    @abstractmethod
    def _prepare_output(self) -> None:
        """수신 준비 — 결과 파일·임시 폴더 등 산출물 자리를 만든다."""

    @abstractmethod
    def _cleanup_partial(self) -> None:
        """실패·중단 시 부분 산출물을 정리한다."""

    # ============ 저장 폴더가 담을 수 있는 파일 크기 · 쓰다가 난 공간 부족 (#309) ============

    def _output_folder(self) -> str:
        """산출물을 쓰는 폴더 — 구간 다운로드는 첫 구간 파일이 놓이는 곳이다."""
        paths = self.s.content.selection_paths
        output = paths[0] if paths else self.s.output_path
        return os.path.dirname(os.path.abspath(output))

    def _require_file_size_fits(self, largest: int) -> None:
        """만들 파일 가운데 가장 큰 것이 저장 폴더의 파일 시스템에 담기는지 받기 전에 확인한다.

        저장 폴더가 FAT 계열이고 그 크기가 4GiB − 1바이트를 넘으면 받지 않는다. 파일 시스템
        이름을 읽지 못하면 확인하지 않는다. 읽은 이름과 크기는 로그 한 줄로 남긴다.

        어림은 소수일 수 있다 — 바이트로 올림한 한 값을 한계와 견주고, 로그와 예외에도 그 값을
        적는다. 견주는 값과 적는 값이 다르면, 적힌 값이 한계와 같은데도 거부되는 일이 생긴다.

        Args:
            largest: 만들 파일 가운데 가장 큰 것의 크기(바이트) — 어림이어도 된다

        Raises:
            FileSizeLimitError: 저장 폴더가 FAT 계열이고 largest가 한계를 넘는 경우
        """
        name = filesystem_name(self._output_folder())
        largest = math.ceil(largest)
        self._log_if_supported("log_file_size_check", name, largest)
        if is_fat(name) and largest > FAT_MAX_FILE_BYTES:
            raise FileSizeLimitError(largest, name)

    def _notify_failed(self, exc: BaseException) -> None:
        """실패를 알린다 — 쓰다가 공간이 없어 난 실패면 그 사실을 예외에 적은 뒤에(``_marked``).

        엔진이 실패를 알리는 자리는 모두 이 메서드를 거친다. 콜백을 감싸 두지 않는 까닭: 엔진을
        붙잡는 함수를 엔진이 들면 서로를 가리켜, 다운로드가 끝나도 엔진이 바로 풀리지 않는다.
        """
        self._failure_notified = True
        self._on_failed(self._marked(exc))

    def _marked(self, exc: BaseException) -> BaseException:
        """쓰다가 공간이 없어 난 실패면 안내 키를 예외의 ``space_key``에 적어 돌려준다.

        표시 계층은 그 키가 있으면 다른 판정보다 먼저 쓴다 — 자르다 난 실패여도 원인이 공간
        부족이면 공간 부족으로 알린다. 예외의 종류와 글은 바꾸지 않는다.

        파일 하나의 한계에 닿은 실패(EFBIG · "File too large")는 공간 부족보다 먼저 본다 — 공간이
        아니라 파일 크기의 문제다. 키는 ``_size_limit_failure_key``가 고른다.
        """
        if getattr(exc, "space_key", None) is None and _hit_file_size_limit(exc):
            try:
                exc.space_key = self._size_limit_failure_key()
            except AttributeError:
                pass  # 속성을 받지 않는 예외 — 적지 못해도 실패는 그대로 알린다
        if getattr(exc, "space_key", None) is None and _ran_out_of_space(exc):
            key = self._space_failure_key()
            if key is not None:
                try:
                    exc.space_key = key
                except AttributeError:
                    pass  # 속성을 받지 않는 예외 — 적지 못해도 실패는 그대로 알린다
        return exc

    def _size_limit_failure_key(self) -> str:
        """쓰다가 "파일이 너무 크다"(EFBIG)로 실패했을 때의 안내 키.

        그 한계를 두는 것은 FAT 계열이다 — 저장 폴더가 FAT 계열이거나 파일 시스템 이름을 읽지
        못했으면 FAT 안내를 준다(읽지 못하는 경우를 빼면 FAT32에서 안내가 빠진다). FAT이 아닌
        이름이 확인되면 FAT32라고 말하지 않고 파일 저장 실패로 알린다 — 손상 · 컷 실패로 가지
        않게 키는 적는다.
        """
        name = filesystem_name(self._output_folder())
        return FILE_TOO_LARGE_FOR_FAT if name is None or is_fat(name) else FILE_SAVE_FAILED

    def _space_failure_key(self) -> str | None:
        """쓰다가 "남은 공간이 없다"로 실패했을 때의 안내 키.

        저장 폴더가 FAT 계열이고 지금도 파일 하나의 한계만큼은 비어 있으면, 공간이 아니라 그
        한계에 닿은 것이다 — FAT 안내를 준다. 그 밖에는 공간 부족 안내를 준다(구간이 있는지에
        따라 키가 다르다).
        """
        folder = self._output_folder()
        if is_fat(filesystem_name(folder)):
            try:
                roomy = shutil.disk_usage(folder).free >= FAT_MAX_FILE_BYTES
            except OSError:
                roomy = True  # 여유를 모른다 — FAT인 것은 알므로 그 한계로 알린다
            if roomy:
                return FILE_TOO_LARGE_FOR_FAT
        return DISK_SPACE_SHORT if self.s.content.selections else DISK_SPACE_SHORT_WHOLE

    # ============ 세그먼트 다운로드의 여유 공간 검사 (#309) ============

    def _space_folders(self) -> tuple[str, str]:
        """(세그먼트를 두는 임시 폴더, 산출물을 쓰는 폴더) — 여유 공간을 볼 두 곳.

        ``_space``를 채우는 다운로더(임시 폴더 ``temp_dir``가 있는 세그먼트 다운로더)만 불린다.
        구간 다운로드의 산출물 폴더는 첫 구간 파일이 놓이는 곳이다.
        """
        paths = self.s.content.selection_paths
        output = paths[0] if paths else self.s.output_path
        return self.temp_dir, os.path.dirname(os.path.abspath(output))

    def _whole_space(self, durations: Sequence[float], segment_count: int) -> SegmentSpace | None:
        """구간 없는 세그먼트 다운로드의 크기 어림 — 세그먼트 길이(#EXTINF)를 모르면 None이다.

        Args:
            durations: 세그먼트마다의 길이(초) — 받을 세그먼트 목록과 같은 순서
            segment_count: 받을 세그먼트 수. 길이의 수와 다르면 짝을 지을 수 없어 어림하지 않는다
        """
        if len(durations) != segment_count or sum(durations) <= 0:
            return None
        return SegmentSpace(dict(enumerate(durations)), bandwidth=self._declared_bandwidth())

    def _section_space(
        self,
        durations: Sequence[float],
        segment_count: int,
        wanted: Sequence[int],
        spans: Mapping[int, tuple[int, int, float]],
        on_disk: Mapping[int, int],
    ) -> SegmentSpace | None:
        """구간 다운로드의 크기 어림 — 세그먼트 길이(#EXTINF)를 모르면 None이다.

        Args:
            durations: 플레이리스트의 세그먼트마다의 길이(초)
            segment_count: 플레이리스트의 세그먼트 수
            wanted: 이번 실행이 쓰는 세그먼트의 인덱스
            spans: 이번 실행이 만들 구간의 번호 → (첫 세그먼트, 마지막 세그먼트, 구간 길이[초])
            on_disk: 이미 받아 둔 세그먼트의 인덱스 → 크기(바이트)
        """
        if len(durations) != segment_count or sum(durations[index] for index in wanted) <= 0:
            return None
        order = cut_order({number: span[2] for number, span in spans.items()})
        return SegmentSpace(
            {index: durations[index] for index in wanted},
            bandwidth=self._declared_bandwidth(),
            sections=[SectionUse(*spans[number]) for number in order],
            on_disk=on_disk,
        )

    def _declared_bandwidth(self) -> int | None:
        """고른 변형의 선언된 비트레이트(bit/s). 변형의 정체를 넘겨받지 못했으면 None.

        평균(AVERAGE-BANDWIDTH)이 선언돼 있으면 그 값을, 없으면 최대(BANDWIDTH)를 쓴다 — 받을
        양의 어림에는 평균이 맞고, 최대로 어림하면 크게 나온다.
        """
        stream = self.s.content.stream
        if stream is None:
            return None
        return stream.average_bandwidth or stream.bandwidth

    def _require_space(self, stage: str, decide: bool = True) -> None:
        """받을 양을 어림해 여유 공간에 들어가는지 확인한다.

        시작 전(``start``)에는 선언된 비트레이트로, 전송 중(``transfer``)에는 받은 세그먼트의
        실제 평균으로 어림한다. 어림할 수 없으면 확인하지 않는다. 어림한 값과 결과는 로그 한
        줄로 남긴다 — 어림이 실제와 얼마나 다른지 로그로 견줄 수 있다. 전송 중의 줄에는 몇
        번째 다시 어림인지도 남긴다 (#695).

        Args:
            decide: 거짓이면 어림과 결과를 로그로만 남기고 멈추지 않는다 — 25% 지점보다 앞의
                다시 어림이다 (#695). 로그 줄에 로그만이라고 적는다

        Raises:
            DiskSpaceError: 여유 공간이 모자란 경우
            FileSizeLimitError: 저장 폴더가 FAT 계열이고 만들 파일 하나가 그 한계를 넘는 경우
        """
        if self._space is None:
            return
        need = self._space.need(measured=stage == "transfer")
        if need is None:
            return
        # 저장 폴더가 FAT 계열이면 4GiB를 넘는 파일을 담지 못한다 — 공간보다 먼저 본다(공간이
        # 넉넉해도 그 파일은 만들 수 없다). 받기 전 어림이 없는 다운로드는 전송 중 어림에서 걸린다
        if decide:
            self._require_file_size_fits(need.largest)
        checks = check_space(need, *self._space_folders())
        logged = (
            stage,
            int(need.temp),
            int(need.output),
            tuple((check.where, check.needed, check.free) for check in checks),
        )
        if stage == "transfer" and not decide:
            self._log_if_supported(
                "log_space_check", *logged, reestimate=self._space.reestimates, log_only=True
            )
            return
        if stage == "transfer":
            self._log_if_supported("log_space_check", *logged, reestimate=self._space.reestimates)
        else:
            self._log_if_supported("log_space_check", *logged)
        # 구간 파일을 만들지 않는 다운로드는 안내가 구간 파일을 말하지 않는 키를 쓴다
        key = DISK_SPACE_SHORT if self.s.content.selections else DISK_SPACE_SHORT_WHOLE
        for check in checks:
            if check.short:
                raise DiskSpaceError(check.needed, check.free, key)

    def _note_received(self, index: int, size: int) -> None:
        """세그먼트 하나를 다 받아 디스크에 썼다 — 크기 어림에 실제 크기를 알린다."""
        if self._space is not None:
            self._space.received(index, size)

    def _watch_space(self) -> None:
        """전송 중 다시 어림할 지점마다 받은 세그먼트의 실제 평균으로 다시 어림해 여유 공간을 본다.

        지점은 20개째와 세그먼트 수의 25 · 50 · 75%다(``SegmentSpace.reestimate_due``, #695).
        실행 루프가 돌 때마다 부른다. 모자라면 전송을 멈추고 실패로 알린다 — 받던 세그먼트의
        정리는 run()의 중단 경로가 한다. 25% 지점보다 앞의 다시 어림은 로그만 남긴다
        (``SegmentSpace.decides``, #695).
        """
        if self._space is None or not self._space.reestimate_due():
            return
        try:
            self._require_space("transfer", decide=self._space.decides)
        except DiskSpaceError as e:
            self._fail_fatally(e, "Not enough disk space — transfer stopped")
        except FileSizeLimitError as e:
            self._fail_fatally(e, "File too large for the drive — transfer stopped")

    def _stop_requested(self) -> bool:
        """다운로드를 중단하라는 요청이 왔는지 — 컷이 도는 ffmpeg를 끝낼지 묻는 데 쓴다 (#309).

        컷의 ffmpeg를 지켜보는 스레드에서도 불린다. 일시정지는 중단이 아니다
        (``_pause_requested``).
        """
        return self.state == DownloadState.WAITING

    def _pause_requested(self) -> bool:
        """다운로드가 일시정지 중인지 — 컷이 도는 ffmpeg를 멈춰 둘지 묻는 데 쓴다 (#309).

        일시정지하는 순간 도는 컷이 서고(ffmpeg 프로세스를 멈춘다) 재개하면 멈춘 자리에서 이어
        간다. 컷의 ffmpeg를 지켜보는 스레드에서도 불린다. 일시정지가 이어진 시간을 여기서
        잰다 — 컷의 단계 시간에서 뺀다(``_stage_recorder``).
        """
        paused = self.state == DownloadState.PAUSED
        self._pause_clock.see(paused)
        return paused

    def _stage_recorder(self, stages: list) -> Callable[[str, float], None]:
        """컷의 on_stage로 넘길 것 — 단계 시간에서 일시정지한 시간을 빼고 stages에 적는다 (#309).

        ffmpeg가 멈춰 있던 시간은 그 단계가 일한 시간이 아니다. 뺀 시간은 구간마다 모아
        ``_log_cut_stages``가 따로 적는다.
        """

        def on_stage(name: str, seconds: float) -> None:
            paused = self._pause_clock.take()
            self._cut_paused += paused
            stages.append((name, max(seconds - paused, 0.0)))

        return on_stage

    # ============ 하위 다운로더가 선택적으로 오버라이드 ============

    def postprocess(self) -> None:
        """다운로드 완료 후 마무리. m3u8은 여기서 병합한다.

        계획(DownloadPlan)의 requires_postprocess가 참일 때만 run()이 호출한다.
        """

    def _list_segment_files(self, extensions: tuple[str, ...]) -> list[str]:
        """임시 폴더에서 우리가 만든 세그먼트 파일만 화이트리스트로 골라 정렬해 반환한다.

        os.listdir()은 임시 폴더의 모든 항목을 무차별로 반환한다 — macOS가
        xattr을 지원하지 않는 파일시스템(exFAT 등)에 쓸 때 만드는 AppleDouble
        사이드카(``._세그먼트명``)나 Finder의 ``.DS_Store`` 같은 잡파일이 하나만
        섞여도 이름이 '.'로 시작해 사전순 정렬에서 항상 맨 앞으로 온다 — 그게
        진짜 세그먼트보다 먼저 ffmpeg stdin에 들어가 파이프 첫 바이트를
        오염시킨다(#180 — 오너 실기에서 세그먼트 수만큼 실물 확인, 임시
        폴더가 exFAT 외장 SD 카드 위였다).

        블랙리스트(예: '.'로 시작하는 것만 제외)는 다른 잡파일 유형(동기화
        도구의 충돌 사본, 백신 격리 사본 등)에 또 뚫린다 — 우리가 직접 만든
        세그먼트 이름 패턴(숫자 + 다운로더별 확장자)에 맞는 것만 받는다.
        걸러진 항목은 조용히 넘기지 않고 경고 로그로 남긴다 — 다음에 다른
        종류의 오염이 왔을 때 또 못 보는 사태를 막기 위함이다.
        """
        pattern = re.compile(r"^\d+(?:" + "|".join(re.escape(ext) for ext in extensions) + r")$")
        entries = os.listdir(self.temp_dir)
        matched = sorted(e for e in entries if pattern.match(e))
        skipped = sorted(set(entries) - set(matched))
        if skipped:
            # 오염 항목이 세그먼트 수만큼(수천 개) 쏟아지면(#180류) 파일명을
            # 전부 한 줄에 찍는 게 로그를 수십 KB로 부풀려 읽기 어렵게 만든다
            # (#191 실기에서 AppleDouble 1011개로 실측) — 개수 + 샘플 몇 개만 남긴다
            sample_size = 10
            sample = skipped[:sample_size]
            more = f" 외 {len(skipped) - sample_size}개 더" if len(skipped) > sample_size else ""
            self.logger.warning(
                f"임시 폴더에서 세그먼트가 아닌 항목 {len(skipped)}개를 건너뜀"
                f"(병합에서 제외): {sample!r}{more}"
            )
        return matched

    def _remux_streamed(
        self,
        segments: Sequence,
        input_format: str,
        read: Callable[..., Iterator[bytes]] | None = None,
        drop: Callable[..., None] | None = None,
        output_path: str | None = None,
    ) -> None:
        """세그먼트 파일들을 순서대로 ffmpeg stdin에 흘려 산출물을 만든다 (#92).

        input_format은 세그먼트의 형식이다(``core.utils.ffmpeg.input_lock``의 인자, #600) —
        받는 형식은 다운로더 종류로 정해지므로 하위 다운로더가 넘긴다. segments는 세그먼트 파일의
        경로들이다. 파일이 아니면 읽는 함수(read)와 넘긴 뒤 부를 함수(drop)를 함께 준다 (#190).
        output_path를 주면 산출물 대신 그 파일에 쓴다. 정리와 이름 바꾸기는 부른 쪽이 한다.

        중간 병합 파일을 만들지 않는 단일 패스다 — fMP4·TS는 바이트 연결이
        곧 유효한 스트림이라 파이프 공급이 병합 의미를 정확히 보존한다.

        **넘긴 세그먼트는 곧바로 지운다 (#309).** 세그먼트 하나를 ffmpeg에 다 넘기면 그 파일을
        지운다 — 산출물이 커지는 만큼 세그먼트가 줄어, 후처리 동안의 디스크 사용량이
        세그먼트 + 산출물(약 2배)이 아니라 약 1배다. 예전에는 후처리가 실패해도 다시 받지
        않게 세그먼트를 모두 남겼다(#92). 지금은 실패하면 이미 넘긴 세그먼트는 없고, 그
        범위는 다시 받는다(오너 결정 2026-10-12) — 아직 넘기지 않은 세그먼트와 임시 폴더는
        건드리지 않는다. 빈 폴더의 정리는 run()의 _cleanup_after_run이 한다.

        remux가 실패하면 폴백 없이 PostprocessError로 명확히 실패한다 —
        바이트 연결본은 #88이 고치려던 결함품이라 조용히 대체하지 않는다.
        일시정지·중단은 공급 루프가 세그먼트 병합과 같은 규칙으로 처리한다.

        후처리 구간의 진행 통지도 이 공급 루프가 담당한다 (#89) — 관측
        스레드는 전송 종료 시점에 정지되므로, 파이프 공급 진행(병합된
        세그먼트 수)이 곧 진행 신호다.
        """
        total_segments = len(segments)
        read, drop = read or read_in_chunks, drop or _remove_fed_segment
        last_percent = -1

        def feed() -> Iterator[bytes]:
            nonlocal last_percent
            for segment in segments:
                for chunk in read(segment):
                    # 다운로드 중지 상태라면 중단 — 공급을 끊고 산출물을 지운다
                    if self.state == DownloadState.WAITING:
                        raise _PostprocessAborted
                    # 일시정지 상태라면 대기 (ffmpeg는 stdin을 기다리며 멈춘다)
                    if self.state == DownloadState.PAUSED:
                        self.s._pause_event.wait()
                        # 일시정지한 채로 중단됐다 — 깨어나서 조각을 더 넘기지 않는다. 넘기면 그
                        # 세그먼트가 "다 넘긴 것"이 되어 지워진다 (#309)
                        if self.state == DownloadState.WAITING:
                            raise _PostprocessAborted
                    yield chunk
                # 여기 왔으면 이 세그먼트의 마지막 조각까지 ffmpeg에 넘어갔다(공급받는 쪽이
                # 그것을 쓰고 나서야 다음 조각을 청한다) — 더 읽을 일이 없으니 지운다
                drop(segment)
                self.s.merged_segments += 1
                # 어댑터가 표시하는 정수 %(분모 = 병합 대상 수 = 이 목록 길이)가
                # 바뀔 때만 통지한다 — 세그먼트 수천 개짜리 VOD에서도 통지가
                # 최대 ~101회로 묶인다. 속도 0·활성 0은 구 관측 스레드가 병합
                # 구간에서 내보내던 값과 동일해 UI 표시 결과가 변하지 않는다
                percent = int(self.s.merged_segments / total_segments * 100)
                if percent != last_percent:
                    last_percent = percent
                    self._on_progress(
                        ProgressEvent(
                            downloaded_size=self.s.total_downloaded_size,
                            total_size=self._progress_total_size(),
                            speed=0.0,
                            active_threads=0,
                        )
                    )

        # 이제부터 output_path는 이번 실행이 쓰는 자리다 — 중단 · 실패하면 정리가 지운다 (#412)
        self._remux_started = output_path is None
        try:
            remux_stream(
                feed(),
                output_path or self.s.output_path,
                input_format=input_format,
                # 세그먼트를 다 넘긴 뒤 ffmpeg가 끝나기를 기다리는 동안에도 중단 · 일시정지를 따른다
                timeout=_REMUX_END_TIMEOUT,
                should_stop=lambda: self.state == DownloadState.WAITING,
                should_pause=lambda: self.state == DownloadState.PAUSED,
            )
        except (_PostprocessAborted, FFmpegCancelledError):
            # 중단 정리(임시 폴더·산출물 삭제)는 run()의 중단 경로가 수행한다
            return
        except FFmpegError as e:
            self.logger.log_error("Remux failed — fed segments are gone, retry receives again", e)
            raise PostprocessError(f"후처리(remux) 실패: {e}") from e

    def _initial_queue(self, items: list) -> list:
        """시작 시 작업 큐를 구성한다 (기본: 계획의 items 그대로)."""
        return list(items)

    def _cleanup_after_run(self) -> None:
        """정상 경로(비예외) 종료 후 정리 (기본 no-op). m3u8은 임시 폴더를 지운다."""

    def _cleanup_after_finish(self) -> None:
        """완료를 알린 뒤 정리하고, 정리 실패는 경고 로그로만 남긴 뒤 로거를 닫는다.

        완료를 알린 다운로드에 실패를 함께 알리지 않는다 (#603). 경고가 이 다운로드의 로그
        파일에 남도록 로거는 정리 뒤에 닫는다 — 닫힌 로거의 줄은 버려진다. 로거를 닫다 난 예외도
        완료를 바꾸지 않으므로, 그 경고는 닫히는 로거 대신 앱 로그에 남긴다.
        """
        try:
            self._cleanup_after_run()
        except self._failure_exceptions as e:
            self.logger.warning(f"Cleanup after completion failed: {type(e).__name__}: {e}")
        finally:
            try:
                self.logger.save_and_close()
            except self._failure_exceptions as e:
                logging.getLogger(__name__).warning(
                    "Closing the download log after completion failed: %s: %s",
                    type(e).__name__,
                    e,
                )

    def _progress_total_size(self) -> int | None:
        """ProgressEvent에 실을 전체 크기. 미리 알 수 없는 다운로더는 None."""
        return self.s.total_size

    def _reusable_item_count(self) -> int:
        """계획의 항목 가운데 받지 않고 다시 쓸 항목의 수 (기본: 0) — prepare가 끝난 뒤 부른다 (#390)."""
        return 0

    def _prepare_note(self) -> str:
        """준비 단계의 로그 줄에 덧붙일 말 (기본: 없음). 무엇을 받았고 무엇을 다시 썼는지 등."""
        return ""

    def _track_cuts(self, lengths: dict[int, float]) -> "SectionCutProgress":
        """이번 실행이 자를 구간들의 컷 진행을 공유 데이터(``cut_progress``)에 싣는 것을 만든다.

        Args:
            lengths: 구간 번호 → 그 구간의 길이(단위는 무엇이든 같기만 하면 된다 — 초, 프레임 수).
                이번 실행이 자를 구간만 담는다
        """
        return SectionCutProgress(lengths, self._publish_cut_progress)

    def _begin_cut_reading(self) -> None:
        """구간 하나의 세그먼트에서 프레임 정보를 읽기 시작한다 — 준비 중임을 적고 알린다 (#309)."""
        self.s.cut_preparing = True
        self._notify_cut_state()

    def _end_cut_reading(self) -> None:
        """프레임 정보를 다 읽었다(또는 그 구간의 일이 끝났다) — 준비 중 표시를 내리고 알린다."""
        if self.s.cut_preparing:
            self.s.cut_preparing = False
            self._notify_cut_state()

    def _notify_cut_state(self) -> None:
        self._on_progress(
            ProgressEvent(
                downloaded_size=self.s.total_downloaded_size,
                total_size=self._progress_total_size(),
                speed=0.0,
                active_threads=0,
            )
        )

    def _cut_reporters(
        self, report: Callable[[float], None], fresh: int | None = None, total: int | None = None
    ) -> tuple[Callable[[float], None], Callable[[float], None]]:
        """구간 하나의 진행(0~1)을 읽기 몫과 자르기 몫으로 나눠 받는 함수 둘 — (읽기, 자르기).

        읽기는 그 구간의 진행의 앞 몫을, 자르기는 나머지를 채운다. 읽기에 진행 신호가 없으면
        세그먼트가 많은 구간에서 막대가 그동안 멈췄다가 건너뛴다.

        Args:
            fresh: 그 구간에서 새로 읽을 세그먼트 수. 앞 구간이 이미 읽은 세그먼트는 다시 읽지
                않는다 — 겹치는 구간은 읽는 시간이 그만큼 짧다. 주지 않으면 모두 새로 읽는
                것으로 본다
            total: 그 구간이 쓰는 세그먼트 수. fresh와 함께 준다

        읽기 몫은 ``_cut_read_share``(모두 새로 읽을 때의 몫 s)에서 읽는 일만 fresh ÷ total로
        줄인 것이다 — s x fresh ÷ (s x fresh + (1 − s) x total). 새로 읽을 것이 없으면 0이다.
        """
        share = self._cut_read_share
        if fresh is not None and total:
            reading = share * fresh
            share = reading / (reading + (1.0 - share) * total) if reading > 0 else 0.0

        def on_read(fraction: float) -> None:
            report(share * min(max(fraction, 0.0), 1.0))

        def on_cut(fraction: float) -> None:
            report(share + (1.0 - share) * min(max(fraction, 0.0), 1.0))

        return on_read, on_cut

    def _cut_stage_recorder(
        self, stages: list, read_seconds: Callable[[], float] = lambda: 0.0
    ) -> Callable[[str, float], None]:
        """세그먼트 구간 컷의 on_stage — ``_stage_recorder``에 읽기의 끝을 알아채는 일을 더한다.

        컷의 ``read`` 단계가 끝나면 준비 중 표시를 내린다. 엔진이 컷을 부르기 전에 스스로 읽은
        시간(read_seconds — 암호화 VOD는 세그먼트를 엔진이 읽는다)은 그 단계의 시간에 더한다 —
        로그의 ``read``가 프레임 정보를 읽는 데 든 시간 전부가 된다.
        """
        record = self._stage_recorder(stages)

        def on_stage(name: str, seconds: float) -> None:
            if name == "read":
                seconds += read_seconds()
                self._end_cut_reading()
            record(name, seconds)

        return on_stage

    def _publish_cut_progress(self, value: float) -> None:
        """컷 진행을 공유 데이터에 적고 진행 통지를 보낸다 — 구간을 자르는 스레드에서 돈다."""
        self.s.cut_progress = value
        self._on_progress(
            ProgressEvent(
                downloaded_size=self.s.total_downloaded_size,
                total_size=self._progress_total_size(),
                speed=0.0,
                active_threads=0,
            )
        )

    def _log_cut_stages(self, number: int, stages: Sequence[tuple[str, float]]) -> None:
        """구간 하나의 컷이 단계마다 걸린 시간을 로그 한 줄로 남긴다 (#309).

        Args:
            number: 구간 번호(1부터 — 구간 목록의 순서)
            stages: 컷 함수의 on_stage가 알린 (단계 이름, 걸린 초) — 알린 순서대로.
                ``_stage_recorder``로 모은 것이면 일시정지한 시간이 빠져 있다

        그 구간을 자르는 동안 일시정지한 시간이 있으면 그 합을 함께 넘긴다(없으면 넘기지 않는다 —
        그 인자를 모르는 로거를 깨뜨리지 않는다).
        """
        paused, self._cut_paused = self._cut_paused, 0.0
        extra = (paused,) if paused > 0 else ()
        self._log_if_supported(
            "log_cut_stages", number, len(self.s.content.selections), tuple(stages), *extra
        )

    def _log_section_frames(
        self, number: int, selection, first_pts: float, last_pts: float, frames: int | None
    ) -> None:
        """구간 하나의 명목 시각과 고른 첫 · 끝 프레임 · 프레임 수를 로그 한 줄로 남긴다.

        컷이 끝난 뒤(실패했어도) 부른다. 프레임 수는 계획 값이다 — 결과 파일을 다시 읽지 않는다.

        Args:
            number: 구간 번호(1부터 — 구간 목록의 순서)
            selection: 요청한 구간(``TimeRange``)
            first_pts: 고른 첫 프레임의 PTS(VOD 시각, 초)
            last_pts: 고른 끝 프레임의 PTS(VOD 시각, 초)
            frames: 첫 프레임부터 끝 프레임까지의 프레임 수. 모르면 None
        """
        self._log_if_supported(
            "log_section_frames",
            number,
            len(self.s.content.selections),
            selection.start,
            selection.end,
            first_pts,
            last_pts,
            frames,
        )

    def _log_segment_section_frames(self, number: int, section, made) -> None:
        """세그먼트 방식(fMP4 · TS) 구간 하나의 프레임 줄을 남긴다.

        컷이 끝났으면 컷에 쓴 프레임 정보에서 첫 · 끝 프레임의 PTS와 그 사이 프레임 수를 읽고,
        실패했으면 계획의 PTS만 적는다(프레임 수는 모름).

        Args:
            number: 구간 번호(1부터)
            section: 계획한 구간 — ``selection`` · ``first_pts`` · ``last_pts``가 있다
            made: 컷 결과와 프레임 정보 ``(CutResult, CutFrames)``. 실패했으면 None
        """
        if made is None:
            self._log_section_frames(
                number, section.selection, section.first_pts, section.last_pts, None
            )
            return
        result, frames = made
        self._log_section_frames(
            number,
            section.selection,
            frames.frame_pts[result.plan.first],
            frames.frame_pts[result.plan.last],
            result.plan.last - result.plan.first + 1,
        )

    def _log_if_supported(self, name: str, *args, **kwargs) -> None:
        """로거에 그 메서드가 있을 때만 부른다.

        나중에 더한 로그 줄에 쓴다 — 그 메서드가 없는 로거(기존 대역 등)를 깨뜨리지 않는다.
        """
        method = getattr(self.logger, name, None)
        if callable(method):
            method(*args, **kwargs)

    def _postprocess_output_size(self) -> int:
        """후처리 종료 로그에 남길 산출물 크기(바이트) (기본: output_path의 크기)."""
        return os.path.getsize(self.s.output_path)

    def _saved_size(self) -> int | None:
        """완료한 다운로드가 저장한 파일의 크기(바이트) — 구간 다운로드는 구간 파일 크기의 합.

        완료를 알리기 직전에 부른다. 구간 다운로드는 컷을 마치며 센 값(sections_output_size)
        이고, 그 밖에는 산출물 파일의 크기다. 파일을 읽지 못하면 None이다 — 크기를 모른다고
        완료한 다운로드를 실패로 바꾸지 않는다.
        """
        if self.s.sections_output_size is not None:
            return self.s.sections_output_size
        try:
            return os.path.getsize(self.s.output_path)
        except OSError:
            return None

    # ============ 실행 파이프라인 (구 file/m3u8 run의 공통 골격) ============

    def run(self) -> None:
        """다운로드 파이프라인을 실행한다. 관측 스레드도 여기서 소유·시작한다."""
        monitor = threading.Thread(target=self._monitor_loop, name="DownloadMonitor", daemon=True)
        stopped_in = None  # 중단을 처음 본 단계 — prepare · transfer · postprocess
        phase = "prepare"  # 지금 도는 단계 — 일이 그만두라는 답을 받아 멈췄을 때 적는다 (#410)
        finish_notified = False  # 완료를 알렸는가 — 그 뒤의 정리 실패는 결과를 바꾸지 않는다 (#603)
        self._failure_notified = False
        self._latency = LatencyRecord()
        try:
            self.s.start_time = tm.time()
            # 모델이 세는 일시정지 시간은 모델이 사는 동안의 합이다 — 같은 모델로 다시 실행하면
            # 앞 실행의 것이 들어 있다. 이번 실행의 것만 쓰도록 시작할 때의 값을 적어 둔다
            paused_before = self.s.model.paused_seconds
            rested_before = rest_totals()
            with recording(self._latency):
                plan = self.prepare(self.s.content)
            phase = "transfer"
            # 준비(받을 것을 정하는 단계 — 구간 다운로드는 여기서 moov · 플레이리스트를 받는다)에
            # 걸린 시간. 전송 시간(Transfer)은 이것을 포함한 채로 둔다 — 그 줄의 뜻을 바꾸지
            # 않고, 준비를 뺀 값을 따로 한 줄 남긴다 (#309)
            prepare_elapsed = tm.time() - self.s.start_time
            self._log_if_supported(
                "log_prepare_complete",
                prepare_elapsed,
                _with_rests(self._prepare_note(), rested_before, rest_totals()),
            )
            if plan.selections and not self.supports_selections:
                # 구간을 해석하지 못하는 다운로더는 명시적으로 거부한다 (#83, #309)
                raise NotImplementedError(
                    "이 다운로더는 구간 선택 다운로드(selections)를 아직 지원하지 않는다"
                )
            if plan.total_size is not None:
                # 총 크기는 계획에서 읽는다 — 진행 통지·파트 로그가 참조한다
                self.s.total_size = plan.total_size
            items = list(plan.items)

            self.s.max_threads = self.s.total_ranges = plan.part_count
            # 진행 막대가 받기의 일에서 뺄 수 — 아래의 준비 끝 통지보다 먼저 적는다 (#390)
            self.s.reusable_threads = self._reusable_item_count()
            self.s.adjust_threads = min(self.s.adjust_threads, self.s.max_threads)
            # 칸은 동시 작업 수만큼만 둔다 — 조각마다 모두 더하므로 세그먼트 수에 비례하면 안 된다 (#877)
            slots = max(TARGET_CAP, self.s.adjust_threads)
            self.s.threads_progress = [0] * min(self.s.total_ranges, slots)
            self.logger.log_download_start(*self._download_start_log_args())

            with recording(self._latency):  # 초기화 세그먼트를 여기서 받는다
                self._prepare_output()

            # 준비가 끝났다 — 받기 전에 진행을 한 번 알린다 (#309). 표시 계층은 이 통지로
            # "준비 중"을 걷고, 받을 크기(total_size)를 안다. 관측 스레드의 첫 통지는 첫 표본
            # (SAMPLE_SECONDS) 뒤다
            self._on_progress(
                ProgressEvent(
                    downloaded_size=self.s.total_downloaded_size,
                    total_size=self._progress_total_size(),
                    speed=0.0,
                    active_threads=0,
                )
            )

            # 준비하는 동안 일시정지됐으면 받기를 띄우지 않고 여기서 선다 — 재개하면 그때
            # 받기 시작한다 (#309). 중단되면 아래의 받기 루프가 돌지 않고 지나간다
            self._wait_while_paused()
            if self.state == DownloadState.WAITING:
                stopped_in = "prepare"  # 준비하는 동안이나 준비 뒤 서 있는 동안 중단됐다

            # 진행률 배열이 준비된 뒤에 관측을 시작한다
            monitor.start()

            with (
                http2_route.segment_route(self.model, self._log_if_supported) as self._route,
                ThreadPoolExecutor(self.s.max_threads, self.worker_pool_prefix) as executor,
            ):
                self.s.remaining_ranges = self._initial_queue(items)
                # 재사용 시 초기화 필수
                with self.lock:
                    self.s.future_count = 0
                    self.future_dict = {}
                    self._error_requeues = {}
                    self._stall_requeues = {}
                    self._few_peer_cuts = set()
                    self._retry_at = {}
                    self._retry_heap = []
                    self._failing_slots = set()
                    self._stalled_slots = set()
                    self._link_down_round = 0
                    self._link_down_until = 0.0
                    self._fatal_claimed = False
                    self._received_at = self._retry_now()

                while not self.state == DownloadState.WAITING:
                    # 이 뒤에 끝난 작업만 (2)의 대기를 깨운다 — 그 앞에 끝난 것은 (1)이 이미 채웠다
                    self._slot_freed.clear()
                    # (1) 현재 활성 스레드 수보다 적으면 -> 추가 스레드 할당.
                    # 오류로 재큐한 항목은 대기가 끝나야 꺼낸다 — 그동안 다른 항목을 받는다 (#329)
                    while self.s.future_count < self.s.adjust_threads and self._has_ready_item():
                        for part_num in range(self.s.adjust_threads):
                            submitted = None
                            with self.lock:
                                if part_num not in self.future_dict:
                                    item = self._take_ready_item()
                                    if item is None:
                                        break  # 지금 꺼낼 수 있는 항목이 없다
                                    # 새 요청은 아직 실패하지 않았다 — 응답을 기다리는 동안 전체
                                    # 실패 판정에서 실패한 작업자로 세지 않는다 (#329)
                                    self._failing_slots.discard(part_num)
                                    self.s.future_count += 1
                                    # 전송 종료 요약(#110)용 정점 동시 스레드 수
                                    self._peak_threads = max(
                                        self._peak_threads, self.s.future_count
                                    )
                                    self._log_item_start(part_num, item)
                                    submitted = executor.submit(self._watched_item, item, part_num)
                                    self.future_dict[part_num] = (item, submitted)
                            if submitted is not None:
                                # 콜백 등록은 락 밖에서 한다 (#147) — 이미 끝난 future의
                                # 콜백은 등록 시점에 이 스레드에서 동기 실행되는데,
                                # 콜백의 슬롯 정리가 같은 락을 잡으므로(비재진입 락)
                                # 락 안에서 등록하면 즉시 실패하는 작업에서 교착한다
                                submitted.add_done_callback(self._download_completed_callback)

                    # (2) 작업이 끝나 슬롯이 비면 바로, 아니면 0.1초마다 상태 확인 (#376) — 중단 ·
                    # 일시정지 · 스레드 수 조정 · 재요청 대기가 끝난 항목은 길어야 0.1초 뒤에 본다
                    self._slot_freed.wait(0.1)
                    # 세그먼트를 몇 개 받았으면 크기를 다시 어림해 여유 공간을 본다 (#309)
                    self._watch_space()

                    # (3) 남은 작업이 없고 스레드도 없으면 종료
                    if not self.s.remaining_ranges and not self.future_dict:
                        break

                if self.state == DownloadState.WAITING:
                    # 중지됐다 — 받는 중인 요청을 모두 끊는다 (#396). 풀을 나가며 작업자가 모두
                    # 돌아오기를 기다리는데, 멎은 요청이 읽기 시간 제한까지 서 있지 않게 한다
                    self._cancel_watches(transport.CANCEL_STOP)

            self._log_latency()
            # 전송이 끝났다 — 후처리는 관측 대상이 아니므로 관측 스레드를 먼저
            # 정지한다 (#89). 병합 중 스레드 수가 절반씩 줄어드는 로그 꼬리와
            # 무의미한 speed 0.00 관측이 사라진다. 후처리 진행 통지는
            # _remux_streamed의 공급 루프가 담당한다
            self._stop_monitor(monitor)
            # 전송 구간 소요는 관측 정지까지 포함해 여기서 확정한다 (#110) —
            # 이후 구간(후처리)과 합이 전체와 어긋나지 않게 하기 위함이다.
            # 일시정지해 있던 시간은 전송에 든 시간이 아니다 — 빼고, 그 합은 따로 적는다 (#309)
            transfer_paused = self.s.model.paused_seconds - paused_before
            transfer_elapsed = max(tm.time() - self.s.start_time - transfer_paused, 0.0)
            if self.state == DownloadState.WAITING and stopped_in is None:
                stopped_in = "transfer"

            if self.state == DownloadState.RUNNING:
                # 전송 단계 종료 요약 한 줄 (#110)
                # 일시정지한 시간은 있었을 때만 넘긴다 — 그 인자를 모르는 로거를 깨뜨리지 않는다
                self.logger.log_transfer_complete(
                    transfer_elapsed,
                    self.s.total_downloaded_size,
                    self.s.failed_threads + self.s.restart_threads,
                    self._peak_threads,
                    *((transfer_paused,) if transfer_paused > 0 else ()),
                )
                self._log_if_supported(
                    "log_transfer_net", max(transfer_elapsed - prepare_elapsed, 0.0)
                )
                if self.s.reused_threads:
                    # 위 줄의 Bytes는 전송 단계가 받은 것만이다 — 받아 둔 것은 따로 적는다 (#376)
                    self._log_if_supported(
                        "log_transfer_reused", self.s.reused_threads, self.s.reused_bytes
                    )
                if self.s.discarded_bytes:
                    # 위 줄의 Bytes는 산출물에 남은 것만이다 — 다시 요청하며 버린 것은 따로 적는다 (#395)
                    self._log_if_supported("log_transfer_discarded", self.s.discarded_bytes)
                # (4) 다운로드 완료 후 타입별 마무리(병합 등) 후 완료 통지 —
                # 후처리 필요 여부는 실행 중 추측하지 않고 계획이 답한다 (#83)
                postprocess_elapsed = None
                if plan.requires_postprocess:
                    self.logger.log_postprocess_start(self.postprocess_kind)
                    phase = "postprocess"
                    postprocess_started = tm.time()
                    self.postprocess()
                    if self.state != DownloadState.WAITING:
                        # 후처리 중 일시정지한 시간은 후처리에 든 시간이 아니다 — 빼고, 있었으면
                        # 따로 넘긴다. 전송 줄 · 시간 구분 줄과 같은 기준이다 (#309)
                        postprocess_paused = (
                            self.s.model.paused_seconds - paused_before - transfer_paused
                        )
                        postprocess_elapsed = max(
                            tm.time() - postprocess_started - postprocess_paused, 0.0
                        )
                        self.logger.log_postprocess_complete(
                            postprocess_elapsed,
                            self._postprocess_output_size(),
                            *((postprocess_paused,) if postprocess_paused > 0 else ()),
                        )
                # 후처리 중 중단(stop)됐다면 완료 통지를 생략한다 (#92) —
                # WAITING → FINISHED는 허용되지 않는 전이라, 무조건 완료
                # 처리하면 전이 예외가 실패 콜백으로 둔갑한다 (구 병합 코드의
                # 잠재 결함이 중단 테스트로 드러난 것)
                if self.state != DownloadState.WAITING:
                    self.s.output_size = self._saved_size()
                    self.s.end_time = tm.time()
                    total_time = self.s.end_time - self.s.start_time
                    self.logger.log_download_complete(total_time)
                    # 전체 = 전송 + 후처리 구분 (#110) — 위 완료 줄(형식 불변)이
                    # 전체 시간임을 새 줄이 드러낸다
                    # 구분의 두 값도 일시정지한 시간을 뺀 것이다 — 전송 줄 · 후처리 줄에 적은 값 그대로다
                    all_paused = self.s.model.paused_seconds - paused_before
                    self.logger.log_total_breakdown(
                        transfer_elapsed,
                        postprocess_elapsed,
                        *((all_paused,) if all_paused > 0 else ()),
                    )
                    self._on_finished()
                    finish_notified = True

            # (5) 정상 경로 종료 후 정리 (중단으로 빠져나온 경우 포함)
            if finish_notified:
                self._cleanup_after_finish()
            else:
                self._cleanup_after_run()

            # 사용자가 강제로 중단한 경우 부분 산출물 삭제 (#185 — try 안으로 이동).
            # 여기 있어야 하는 이유: 이 블록은 예외 없이 끝난 경로에서만 닿는다.
            # 예전엔 이 체크가 try/except/finally 전체 바깥에 있어, PostprocessError
            # 등 except 분기가 이미 각자 정리 여부를 결정한 뒤에도 다시 실행됐다.
            # 실패 콜백(_on_failed)이 비동기로(Qt 큐드 시그널 등) task.stop()을
            # 불러 상태가 WAITING으로 바뀌면, 그 바깥 체크가 "유저가 중단한
            # 경우"로 오인해 PostprocessError가 보존하려던 세그먼트를 도로
            # 지웠다(#92 정책 위반, #185 실측 확인) — 실패로 인한 stop()과 유저
            # 중단을 같은 신호(WAITING)로 뭉뚱그려 구분하지 못한 게 뿌리였다
            # (#135와 같은 자리: 엔진 종료 신호와 실패 처리를 분리해야 한다).
            if self.state == DownloadState.WAITING:
                # 중단됐다 — 어느 단계였는지 한 줄 남긴다 (#309). 로그가 완료도 실패도 없이
                # 끊기면 중단인지 죽은 것인지 가릴 수 없다. 실패를 알린 뒤의 중단은 엔진이
                # 스스로 멈춘 것이다(``_fail_fatally``) — 사용자가 멈춘 것과 다른 줄을 남긴다
                self._log_if_supported(
                    "log_stopped_after_failure" if self._failure_notified else "log_stopped",
                    stopped_in or "postprocess",
                )
                self._cleanup_partial()

        except StopRequested:
            # 이 실행의 스레드에 걸린 "중단됐는가"(서비스가 건다)에 답을 받아 해석 · moov 받기 등이
            # 조각 사이에서 멈췄다 (#410). 실패가 아니다 — 위의 중단 경로와 같은 줄을 남긴다.
            # 준비 안에서 멈췄으면 시작 줄 · 산출물 파일 만들기로 가지 않았다 — 지울 것이 없다.
            # 정리하지 않는다: 준비가 끝나기 전에는 지울 자리(``_target_path``)가 산출물의 이름이다
            self._log_if_supported(
                "log_stopped_after_failure" if self._failure_notified else "log_stopped",
                stopped_in or phase,
            )
            if phase != "prepare":
                self._cleanup_partial()

        except PostprocessError as e:
            # 후처리 실패 (#92) — 다운로드는 완결됐으므로 세그먼트(임시 폴더)를
            # 보존한다. 불완전한 산출물은 후처리 단계가 이미 삭제했다.
            # _cleanup_partial()을 부르지 않는 것이 이 분기의 존재 이유다
            self._notify_failed(e)
            self.logger.log_exception("Postprocess failed", e)
            self.logger.save_and_close()

        except self._failure_exceptions as e:
            # 실패를 먼저 알리고 남긴 뒤 부분 산출물을 지운다 (#389) — 정리가 예외를 내면 예전에는
            # 알림 · 로그가 돌지 않고 그 예외가 run() 밖으로 나가 실패 사유를 대신했다. 정리가 죽은
            # 마운트에 갇혀도 실패는 이미 알려져 있다. 실패 콜백이 예외를 내도 정리는 한다(finally)
            try:
                self._notify_failed(e)
                self.logger.log_exception("Download failed", e)
            finally:
                self._log_latency()
                self._cleanup_after_failure()
                self.logger.save_and_close()

        finally:
            # 실패·전파 예외 경로에서도 관측 스레드를 남기지 않는다 (#89).
            # 실패 후 상태가 RUNNING인 채 남는 경로(헤드리스 등)에서는 기존
            # 관측 루프가 상태 변화만 기다리며 영원히 돌았다
            self._stop_monitor(monitor)
            self._log_latency()
            self._release_after_run()

    def _cleanup_after_failure(self) -> None:
        """실패한 실행의 부분 산출물을 지운다. 지우다 난 예외는 로그로만 남긴다 (#389).

        실패를 알리고 남긴 뒤에 부른다. 정리의 예외가 실패 사유를 바꾸거나 run() 밖으로 나가지
        않게 한다 — 남은 것은 다음 정리(같은 이름의 다음 실행 · 유저)의 몫이다.
        """
        try:
            self._cleanup_partial()
        except Exception as e:
            self.logger.log_error("Cleanup after failure failed — partial files may remain", e)

    def _log_latency(self) -> None:
        """연결 · 첫 응답 시간 요약을 실행마다 한 줄 남긴다 — 로거를 닫기 전에 부른다 (#889).

        받기가 끝난 자리, 받기 전에 실패한 자리, 그 밖의 끝(받기 전 중단)에서 부른다. 먼저 온 것만 남긴다.
        """
        record, self._latency = self._latency, None
        if record is not None:
            self._log_if_supported("info", record.summary())

    def _release_after_run(self) -> None:
        """실행이 끝난 뒤(완료 · 실패 · 중단 모두) 실행 동안만 쓰는 큰 데이터를 놓는다 (기본: 없음).

        엔진 객체는 실행이 끝난 뒤에도 핸들에 걸려 한동안 남는다. 그동안 붙잡고 있으면 안 되는
        것을 여기서 놓는다. 다음 실행에 넘길 것(이어받기 기록)은 이미 공유 데이터에 적혀 있다.
        """

    # ============ 다운로드 조정 및 콜백 메서드 ============

    def _download_completed_callback(self, future) -> None:
        """future 종료 콜백 — 성공·실패 모든 경로에서 슬롯을 반드시 정리한다 (#147 E2).

        정리를 finally로 보장하는 이유: 실패 경로에서 future_dict 항목이
        남으면 실행 루프의 종료 조건(잔여 작업·활성 future 없음)이 영원히
        성립하지 않아, 실패를 통지하고도 루프가 무한 회전했다(#146 감사에서
        워커 OSError 주입으로 실측). 실패 시 part_num을 얻을 수 없으므로
        future 동일성으로 등록 항목을 찾는다.
        """
        part_num = None
        try:
            part_num = future.result()
        except Exception as e:
            # 여기까지 오는 예외는 워커가 잡지 않은 것 — 네트워크 오류는
            # 워커가 이미 잡아 재큐 규칙(#131)을 태우므로, 남는 것은 출력
            # 파일 OSError(디스크 부족·마운트 해제·잠금) 등 파일시스템류다.
            # 재시도해도 같은 결과라 재큐 상한(#131)에 태우지 않고 즉시
            # 전체 실패로 보낸다 — 상한(10회)까지 도는 것은 유저가 보는
            # 멈춤 시간일 뿐이다.
            self._fail_fatally(e, "Thread failed — failing download")
        finally:
            with self.lock:
                for pn, (_item, fut) in list(self.future_dict.items()):
                    if fut is future:
                        del self.future_dict[pn]
                        self.s.future_count -= 1
                        break
        if part_num is not None:
            with self.lock:  # 받은 양은 락 안에서만 고친다 — 반쯤 고친 값을 속도가 읽지 않게 (#395)
                self.update_progress()  # 즉각적 진행도 반영
        # 실행 루프를 깨운다 — 받은 양을 반영한 뒤에 깨워야 전송이 끝났다고 본 루프가 마지막
        # 작업의 바이트까지 센다 (#376)
        self._slot_freed.set()

    def _requeue_failed(self, item, part_num: int, exc: BaseException) -> _Requeue:
        """예외 발생 시 작업을 다시 다운로드할 수 있도록 remaining_ranges에 등록할지 정한다.

        **호출자가 self.lock을 쥔 채 부른다.** 여기서는 정하기만 하고, 로그와 실패 통지는
        호출자가 락을 놓은 뒤 ``_settle_requeue``에 결정을 넘겨 한다 (#329) — 실패 콜백이
        엔진 락을 다시 잡아도 교착하지 않는다.

        항목별 재큐 횟수에 상한을 둔다 (#131) — 영구 오류(4xx)는 짧게,
        일시 오류(5xx·타임아웃·연결 끊김)는 길게 허용한다. 상한 도달 시
        재큐 대신 다운로드 전체를 실패로 끝낸다.
        저속 재큐(_requeue_slow)는 이 상한에 세지 않는다.

        재큐한 항목은 곧바로 다시 꺼내지 않는다 (#329) — 이 항목의 재큐 횟수에 따라
        ``retry_delay``만큼(0.5 · 1 · 2 · 4 · 4 …초) 지나야 실행 루프가 꺼낸다.

        받는 중인 모든 작업자가 연결 오류로 실패했고 ``_ALL_FAILED_QUIET_SECONDS`` 동안
        아무것도 받지 못했으면, 상한까지 끌지 않고 회선 끊김(NetworkLostError)으로 끝낸다.

        이미 실패로 끝내기로 정한 뒤에 온 실패는 재큐하지도 알리지도 않는다.

        엔진이 취소한 요청(``TransferCancelled``)은 실패로 세지 않는다 (#396). 중지로 취소됐으면
        다시 넣지도 남기지도 않는다. 멎어 취소됐으면 재큐 상한 · 대기 없이 곧바로 다시 넣는다 —
        저속 재시작처럼 다시 시작한 수(``restart_threads``)로 센다. 멎어 취소된 작업자는 위의 전체
        실패 판정에 넣지 않고, ``_STALLED_LOST_SECONDS`` 동안 아무것도 받지 못했을 때만 연결 오류로
        실패한 작업자와 함께 회선 끊김으로 본다.

        pycurl 전송이 회선 끊김으로 분류한 실패(``LinkDownError`` — 연결 거부 · 이름 풀이 실패 ·
        연결 시간 초과 · 응답 머리 전 리셋)도 멎어 취소된 것처럼 다룬다 (#396). 재큐 상한에 세지 않고
        10초 판정에 넣지 않으며, 30초 늦은 판정으로만 끝낸다. 다시 꺼내기 전 대기는 항목마다가 아니라
        모든 작업자가 함께 쓴다(``_link_down_until``) — 대기가 끝난 뒤 처음 온 끊김 실패마다
        0.5 · 1 · 2 · 4 · 4 …초로 늘리고, 그동안 새 항목도 꺼내지 않는다. requests 전송의 연결
        오류는 이 예외가 아니므로 지금처럼 10초 판정을 탄다.
        """
        cancelled = isinstance(exc, transport.TransferCancelled)
        link_down = isinstance(exc, transport.LinkDownError)
        if cancelled and (
            exc.reason == transport.CANCEL_STOP or self.state == DownloadState.WAITING
        ):
            return _Requeue(part_num, stopped=True)
        if self._fatal_claimed:
            return _Requeue(part_num)
        now = self._retry_now()
        if self._route is not None:  # HTTP/1.1로 막 넘겼으면 그 전송으로 받을 시간을 준다
            limits = (_ALL_FAILED_QUIET_SECONDS, _STALLED_LOST_SECONDS, _STALL_CANCEL_SECONDS)
            self._received_at = self._route.settle_failure(exc, now, self._received_at, limits)
        if cancelled:
            # 같은 항목이 이어받을 바이트를 늘리지 못한 채 거듭 멎으면 그 뒤로는 연결 오류처럼 센다.
            # 이어받는 파트가 취소 사이에 받아 둔 바이트를 늘렸으면 처음부터 다시 센다
            kept = self._kept_on_requeue(item)
            stalls, kept_before = self._stall_requeues.get(item, (0, -1))
            stalls = 1 if kept > kept_before else stalls + 1
            self._stall_requeues[item] = (stalls, kept)
            cancelled = stalls <= _free_stall_requeues()
        if cancelled or link_down:
            self._failing_slots.discard(part_num)
            self._stalled_slots.add(part_num)
        elif _is_network_error(exc):
            self._failing_slots.add(part_num)
        else:
            # 서버가 답했다 — 회선은 살아 있다
            self._failing_slots.discard(part_num)
            self._stalled_slots.discard(part_num)
            self._end_link_down_wait()
        quiet = now - self._received_at if self._received_at is not None else 0.0
        lost_reason = None
        if (
            part_num in self._failing_slots
            and quiet >= _ALL_FAILED_QUIET_SECONDS
            and self._failing_slots.issuperset(self.future_dict)
        ):
            lost_reason = "every worker failing"
        elif (
            quiet >= _STALLED_LOST_SECONDS
            and self._stalled_slots
            and (self._failing_slots | self._stalled_slots).issuperset(self.future_dict)
            and not self._answered_since_stall(part_num)
        ):
            lost_reason = "every worker failing or stalled"
        if lost_reason is not None and not (self._route and self._route.awaits_http1(now)):
            lost = NetworkLostError(quiet)
            lost.__cause__ = exc
            self._fatal_claimed = True
            return _Requeue(
                part_num,
                failure=lost,
                reason=f"Part {part_num}: {lost_reason} with no data for "
                f"{quiet:.1f}s — network connection lost",
            )
        if cancelled:
            self.s.restart_threads += 1
            self._release_slot(item, part_num)
            self.s.remaining_ranges.append(item)
            return _Requeue(part_num, stalled_for=exc.stalled_seconds)
        if link_down:
            if now >= self._link_down_until:
                # 함께 쓰는 대기가 끝난 뒤 처음 온 끊김 실패 — 대기를 한 차례 늘린다
                self._link_down_round += 1
                self._link_down_until = now + retry_delay(self._link_down_round)
            self.s.failed_threads += 1
            self._release_slot(item, part_num)
            self.s.remaining_ranges.append(item)
            return _Requeue(part_num, retry_in=self._link_down_until - now, link_down=True)
        count = self._error_requeues.get(item, 0)
        permanent = _is_permanent_error(exc)
        limit = _PERMANENT_ERROR_REQUEUE_LIMIT if permanent else _TRANSIENT_ERROR_REQUEUE_LIMIT
        if count >= limit:
            kind = "permanent" if permanent else "transient"
            self._fatal_claimed = True
            return _Requeue(
                part_num,
                failure=exc,
                reason=f"Part {part_num} requeue limit reached "
                f"({count} requeues, {kind} error) — giving up",
            )
        self._error_requeues[item] = count + 1
        self.s.failed_threads += 1
        self._release_slot(item, part_num)
        self.s.remaining_ranges.append(item)
        delay = retry_delay(count + 1)
        self._retry_seq += 1
        self._retry_at[item] = now + delay
        heapq.heappush(self._retry_heap, (now + delay, self._retry_seq, item))
        return _Requeue(part_num, attempt=count + 1, retry_in=delay)

    def _end_link_down_wait(self) -> None:
        """회선 끊김 뒤 함께 기다리던 대기를 거둔다 — 받았거나 서버가 답했다. self.lock 안에서 부른다 (#396)."""
        self._link_down_round = 0
        self._link_down_until = 0.0

    def _settle_requeue(self, requeue: _Requeue, message: str, exc: BaseException) -> None:
        """오류 재큐의 결정을 로그와 실패 통지로 옮긴다 — 락을 놓은 뒤 부른다 (#329).

        실패로 끝내기로 정했으면 그 사유를 남기고 알린 뒤 멈춘다(``_announce_failure``). 그다음
        호출자의 실패 줄(message)을 남기고, 재큐했으면 몇 번째 재요청을 몇 초 뒤에 하는지 남긴다.
        워커는 이 메서드가 돌아온 뒤에 끝나야 한다 — 실행 루프는 워커가 남아 있는 동안 끝나지
        않으므로, 멈춤(WAITING)이 완료 판정보다 먼저 온다.

        Args:
            message: 이 실패를 남길 줄 — 요약 스크립트가 읽는 형식("Part N download failed")
            exc: 이 작업자가 만난 예외
        """
        if requeue.stopped:
            return  # 중지로 끊긴 요청 — 실패가 아니다
        if requeue.stalled_for is not None:
            # 엔진이 멎은 요청을 끊었다 — 실패 줄("download failed")과 따로 남긴다 (#396)
            quiet = f"received no data for {requeue.stalled_for:.1f}s"
            cause = quiet if requeue.stalled_for else "lost the HTTP/2 pool"
            self.logger.warning(f"Part {requeue.part_num} {cause} — cancelled, will retry")
            return
        if requeue.failure is not None:
            self._announce_failure(requeue.failure, requeue.reason)
        self.logger.log_error(message, exc)
        if requeue.link_down:
            self.logger.warning(
                f"Part {requeue.part_num} link down — all workers retry in {requeue.retry_in:.2f}s"
            )
        elif requeue.retry_in is not None:
            self.logger.warning(
                f"Part {requeue.part_num} retry {requeue.attempt} in {requeue.retry_in:.2f}s"
            )

    def _has_ready_item(self) -> bool:
        """지금 꺼낼 수 있는 항목이 있는지 (#329)."""
        with self.lock:
            return self._ready_position() is not None

    def _take_ready_item(self) -> object | None:
        """지금 꺼낼 수 있는 항목 하나를 remaining_ranges에서 꺼낸다. 없으면 None (#329).

        **호출자가 self.lock을 쥔 채 부른다.** 대기가 끝난 재큐 항목을 먼저 꺼낸다 — 같은 항목의
        재요청 간격이 정한 대기와 같아진다. 없으면 대기 중이 아닌 항목을 앞에서부터 꺼낸다.
        """
        position = self._ready_position()
        if position is None:
            return None
        item = self.s.remaining_ranges.pop(position)
        if self._retry_at.pop(item, None) is not None:
            heapq.heappop(self._retry_heap)  # 꺼낸 항목은 _ready_position이 본 힙의 맨 앞이다
        return item

    def _ready_position(self) -> int | None:
        """지금 꺼낼 항목의 remaining_ranges 안 위치. 없으면 None. self.lock 안에서 부른다.

        실패로 끝내기로 정한 뒤에는 꺼내지 않는다 — 멈추기 전에 새 요청을 내보내지 않는다.
        """
        queue = self.s.remaining_ranges
        if self._fatal_claimed or not queue:
            return None
        if self._link_down_until > self._retry_now():
            return None  # 회선 끊김 뒤 모든 작업자가 함께 기다리는 중이다 (#396)
        if not self._retry_at:
            return 0
        heap = self._retry_heap
        while heap:
            at, _seq, item = heap[0]
            if self._retry_at.get(item) == at and item in queue:
                break
            heapq.heappop(heap)  # 이미 꺼냈거나 다시 재큐되어 시각이 바뀐 항목의 자취
            if self._retry_at.get(item) == at:
                del self._retry_at[item]  # 대기열에서 사라진 항목 — 기다릴 것이 없다
        if heap and heap[0][0] <= self._retry_now():
            return queue.index(heap[0][2])
        for position, item in enumerate(queue):
            if item not in self._retry_at:
                return position
        return None

    def _fail_fatally(self, exc: BaseException, log_message: str) -> None:
        """워커에서 회복 불가능한 오류가 났을 때 다운로드 전체를 중단시킨다.

        상태를 중단으로 돌려 실행 루프·관측 루프가 빠져나오게 하고, 실패를
        통지한다. 부분 산출물 정리는 run()의 중단 경로가 수행한다.
        (hls_aes 복호화 실패 경로에서 승격 — #131부터 재큐 상한 도달도 쓴다)

        **self.lock을 쥐지 않은 채 부른다** (#329) — 실패로 끝낼지는 락 안에서 한 번만 정하고,
        통지는 락 밖에서 한다. 이미 실패로 끝내기로 정했으면 로그만 남기고 다시 알리지 않는다.
        """
        with self.lock:
            first = not self._fatal_claimed
            self._fatal_claimed = True
        if first:
            self._announce_failure(exc, log_message)
        else:
            self.logger.log_error(log_message, exc)

    def _announce_failure(self, exc: BaseException, log_message: str) -> None:
        """실패 사유를 남기고 알린 뒤 멈춘다 — self.lock 밖에서, 실패로 끝내기로 정한 쪽만 부른다."""
        self.logger.log_error(log_message, exc)
        self._notify_failed(exc)
        self.model.stop()

    def _requeue_slow(self, item, part_num: int, diagnostic: str = "") -> None:
        """저속으로 중도 중단한 작업을 재시작하도록 등록.

        오류 재큐와 달리 대기 없이 곧바로 다시 꺼낼 수 있다 (#329) — 서버는 답하고 있고, 느린
        연결을 바꾸려는 것이다.

        diagnostic — 임시 진단용(#191 실기 확인). write_elapsed/total_elapsed
        비율을 문자열로 받아 경고 로그에 덧붙인다. 디스크 쓰기 시간을 뺀
        수정(#191)이 실기에서 재큐를 얼마나 줄이는지 애매했던 재현 결과
        (70→62회, 11% 감소)의 원인이 "write()가 OS 페이지 캐시에 즉시
        반환돼 write_elapsed가 애초에 작다"인지, 다른 요인인지 실측으로
        가리기 위함 — 최종 커밋에 남길지는 실기 결과를 보고 판단한다.
        """
        self.s.restart_threads += 1
        self._release_slot(item, part_num)
        self.s.remaining_ranges.append(item)
        suffix = f" ({diagnostic})" if diagnostic else ""
        self.logger.warning(f"Part {part_num} stopped due to slow speed, will retry{suffix}")

    def _check_speed_and_update_progress(
        self, part_num: int, downloaded_size: int, total_size: int, speed_kb_s: float
    ) -> None:
        """
        스레드가 다운로드 중일 때 속도 체크 및 진행 상황 업데이트.

        바이트를 받았다는 기록도 여기서 한다 (#329) — 전체 실패 판정은 이 시각부터 센다.
        """
        received_at = self._retry_now()
        with self.lock:
            self.s.threads_progress[part_num] = downloaded_size
            self.update_progress()
            # 락 밖에서 잰 시각이라 늦게 잰 쪽이 먼저 들어올 수 있다 — 뒤로 가지 않게 한다
            if self._received_at is None or received_at > self._received_at:
                self._received_at = received_at
            self._failing_slots.clear()
            self._stalled_slots.clear()
            self._end_link_down_wait()

    def _complete_reused(self, part_num: int, size: int) -> None:
        """전송 단계 전에 받아 둔 항목을 받지 않고 끝낸 것으로 센다 (#376).

        받아 둔 것은 구간을 정할 때 받은 세그먼트와 이전 실행이 남긴 세그먼트다.
        완료 수(진행률 · 완료 판정)에는 넣고 받은 바이트(completed_progress)에는 넣지 않는다 —
        받은 바이트는 속도 · 스레드 조정 · 전송 줄의 Bytes가 되므로 이번 실행이 받은 것만이어야
        한다. 다시 쓴 수와 크기는 따로 센다. 항목마다의 완료 줄은 그대로 남긴다 — 로그 요약이
        완료 줄 수를 세그먼트 수와 견준다.
        """
        with self.lock:
            self.s.completed_threads += 1
            self.s.reused_threads += 1
            self.s.reused_bytes += size
            self.s.threads_progress[part_num] = 0
        self.logger.log_thread_complete(part_num, size)

    def _kept_on_requeue(self, item) -> int:
        """다시 요청할 항목이 산출물에 남겨 두어 다음 요청이 이어받을 바이트 — self.lock 안에서 부른다 (#395).

        기본은 0이다 — 세그먼트는 받다 만 것을 버리고 처음부터 다시 받는다. 이어받는 다운로더가
        덮어쓴다.
        """
        return 0

    def _release_slot(self, item, part_num: int) -> None:
        """다시 요청할 항목의 받던 바이트를 슬롯에서 내린다 — self.lock 안에서 부른다 (#395).

        이어받을 바이트(``_kept_on_requeue``)는 대기열에 둔 몫(``parked_progress``)으로 옮겨 받은
        양에 그대로 두고, 나머지는 버린 바이트로 센다. 받은 양은 실제로 버린 만큼만 줄고, 받은 양 +
        버린 바이트(속도를 재는 값)는 줄지 않는다.
        """
        held = self.s.threads_progress[part_num]
        kept = self._kept_on_requeue(item)
        self.s.threads_progress[part_num] = 0
        self.s.parked_progress += kept
        # 마지막 진행 기록 뒤에 받은 바이트가 이어받을 몫에 들어 있으면 kept가 더 크다
        self.s.discarded_bytes += max(held - kept, 0)
        self._recount()

    def _resume_slot(self, part_num: int, parked: int, resumed: int) -> None:
        """대기열에 둔 몫을 다시 받기 시작한 슬롯으로 옮긴다 — self.lock 안에서 부른다 (#395).

        Args:
            parked: 이 항목을 대기열에 돌려 놓을 때 남겨 둔 바이트(``_kept_on_requeue``의 값)
            resumed: 그 가운데 이번 요청이 이어받는 바이트 — 나머지는 버린 바이트로 센다
        """
        self.s.parked_progress -= parked
        self.s.discarded_bytes += parked - resumed
        self.s.threads_progress[part_num] = resumed
        self._recount()

    def _discard_slot(self, part_num: int) -> None:
        """슬롯의 받던 바이트를 버린 바이트로 옮긴다 — self.lock 안에서 부른다 (#395)."""
        self.s.discarded_bytes += self.s.threads_progress[part_num]
        self.s.threads_progress[part_num] = 0
        self._recount()

    # ============ 관측 루프 (구 Monitor 스레드 — 엔진이 흡수) ============

    def _stop_monitor(self, monitor: threading.Thread) -> None:
        """관측 스레드를 정지시키고 종료를 기다린다 (#89). 여러 번 불려도 무해하다.

        전송 종료 직후 run()이 호출한다 — 후처리(병합·remux)가 관측 스레드
        정지 이후에 시작됨을 보장한다. join 타임아웃은 일시정지 대기
        (_pause_event.wait)에 막혀 있는 극단 경로 대비다(데몬 스레드라
        프로세스를 붙잡지는 않는다).
        """
        self._monitor_stop.set()
        if monitor.is_alive():
            monitor.join(timeout=2)

    def _monitor_loop(self) -> None:
        """표본기 · 스레드 조정 · 진행 통지를 도는 관측 루프 (#557).

        전송 단계 동안만 산다 — 전송이 끝나면 run()이 _monitor_stop으로
        정지시킨다. 후처리(병합·remux)는 관측 대상이 아니다 (#89).

        세 일은 주기가 따로다:
        - 표본기: ``SAMPLE_SECONDS``마다 회선 바이트로 속도를 잰다(``measure_speed``). 시각은 단조
          시계의 마감(직전 마감 + 표본 간격)으로 잡는다 — 한 일의 시간만큼 주기가 늘어지지 않는다 (#347)
        - 스레드 조정: 표본을 1초 판정 표본으로 묶어(``EvalBinner``) 묶음이 찰 때만 조정기를 부른다
          (``_adjust_threads``) — 조정의 뜻이 표본 간격과 무관하다
        - 진행 통지: ``PROGRESS_SECONDS``마다(표본 간격의 정수배) 낸다(``emit_progress``)
        같은 표본에서는 재고 → 조정하고 → 통지한다. 지금 값(셋 다 1초)에서는 표본마다 세 일을 한 번씩
        해 나누기 전과 같다.
        """
        sample_seconds = SAMPLE_SECONDS
        progress_every = max(1, round(PROGRESS_SECONDS / sample_seconds))  # 통지 하나의 표본 수
        samples = 0
        self._measured_at = self._now()
        self._measured_paused = self.s.model.paused_seconds
        self._stall_paused_seen = self._measured_paused
        self._monitor_stop.wait(sample_seconds)
        deadline = self._now()
        while self._monitoring():
            if not self.s._pause_event.is_set():
                paused_at = self._now()
                self.s._pause_event.wait()
                if self.state != DownloadState.RUNNING:
                    # 재개가 아니라 중단으로 깨어났다 — 재지도 적지도 않는다 (#309). 일시정지한
                    # 채 중단하면 중단 직전에 속도 줄이 하나 찍혔다
                    continue
                self.measure_speed(since_pause=True)
                self._restart_stall_clocks()
                # 재개 직후 궤적 앵커 (#78) — 관측 로그가 스레드 수 변화 시에만
                # 남으면 재개 후 재상승 여부를 로그로 확인할 수 없다. 기존
                # 조정 로그와 같은 형식으로 현재 목표·속도를 한 줄 남긴다.
                # 일시정지 구간이 섞인 이 측정으로는 조정 판단을 하지 않는다
                self.logger.log_thread_adjust(self.s.adjust_threads, self.s.speed_mb)
                now = self._now()
                if self._threads is not None:
                    # 일시정지는 판정 표본 단위로 뺀다 — 채우던 묶음을 버리고, 재개 뒤 묶음 하나
                    # (EVAL_SECONDS)를 더 버린다. 표본 간격과 무관하다 (#557)
                    self._threads.shift(now - paused_at)
                    if self._binner is not None:
                        self._binner.clear()
                    self._threads.skip(now, EVAL_SECONDS)
            elif self.state == DownloadState.RUNNING:
                # 일시정지가 위의 확인과 여기 사이에 들어올 수 있다 — 일시정지 중에는 스레드
                # 수를 고치지도 속도를 적지도 않는다(받는 스레드가 서 있어 값이 뜻이 없다)
                self.measure_speed()
                self._adjust_threads()
                self._cancel_stalled()
                samples += 1
                if samples % progress_every == 0:
                    self.emit_progress()
            deadline += sample_seconds
            if deadline < self._now():
                # 표본 하나가 주기보다 오래 걸렸다 — 몰아서 돌지 않고 지금부터 한 주기를 다시 센다
                deadline = self._now() + sample_seconds
            while self._monitoring():
                remaining = deadline - self._now()
                if remaining <= 0:
                    break
                self._monitor_stop.wait(min(_MONITOR_POLL_SECONDS, remaining))

    def _monitoring(self) -> bool:
        """관측을 이어 갈 상태인가 — 정지 신호가 없고 전송 중(일시정지 포함)이다."""
        return not self._monitor_stop.is_set() and self.state in [
            DownloadState.RUNNING,
            DownloadState.PAUSED,
        ]

    def _adjust_threads(self) -> None:
        """직전 표본의 총 처리량(speed_mb)을 1초 판정 표본으로 묶어 목표 스레드 수를 조정한다 (#112 · #347 · #557).

        판단은 ThreadController가 한다 — 규칙과 근거는 그 모듈에 있다. 여기서는 표본마다 시각 ·
        속도 · 잰 시간을 묶음(``EvalBinner``)에 넣고, 묶음이 차면 그 값을 조정기에 넘긴다. 목표가
        바뀌면 공유 데이터와 로그에 옮긴다. 표본 간격이 1초면 표본 하나가 곧 판정 표본이다.

        판단 신호가 스레드당 속도가 아니라 총 처리량인 이유 (#112 실측):
        - 치지직은 연결당 처리량을 제한한다(144p 연결당 ~0.95 MB/s). 총량은
          스레드 수에 선형(4→3.85, 8→7.64, 16→15.06, 32→29.57 MB/s)이라
          "스레드당 속도가 낮으면 줄인다"는 총 처리량만 떨어뜨린다 — 방향이
          반대다
        - 평균의 분모가 관측 순간의 활성 수(future_count)였다. 세그먼트가
          잘게 쪼개진 저해상도에서는 빈 슬롯 순간(활성 0)이 '저속'으로
          오판돼 실제 4.7 MB/s로 받는 중에도 4→2→1로 붕괴했다(로그 실측).
          총 처리량은 활성 수와 무관해 이 오판이 구조적으로 사라진다
        """
        total_speed = self.s.speed_mb
        if self._threads is None:
            cap = min(self.s.max_threads, TARGET_CAP)
            self._threads = ThreadController(self.s.adjust_threads, cap)
            self._binner = EvalBinner()
        evaluation = self._binner.add(Sample(self._now(), total_speed, self._sample_seconds))
        if evaluation is None:
            return  # window가 아직 덜 찼다
        before = self._threads.target
        self._threads.step(evaluation.now, evaluation.speed)
        if self._threads.target != before:
            self.s.adjust_threads = self._threads.target
            self.logger.log_thread_adjust(self.s.adjust_threads, evaluation.speed)

    def measure_speed(self, since_pause: bool = False) -> None:
        """직전 측정 뒤로 받은 바이트를 그 사이의 실제 시간으로 나눠 속도(MB/s)를 계산한다.

        표본기의 측정이다(``SAMPLE_SECONDS``마다, #557). 받은 양을 실제 경과로 나눈다 — 표본
        간격이 늘거나 줄어도 MB/s로 읽힌다 (#347). 잰 시간은 조정 묶음의 가중치로 남긴다. 직전 측정
        시각이 없으면(관측 루프 밖에서 처음 부른 경우) 나누지 않는다.

        Args:
            since_pause: 재개 직후의 측정이다 — 직전 측정 뒤로 실제로 받던 시간(일시정지해 있던
                시간을 뺀 것)으로 나눈다 (#309). 받던 시간이 너무 짧거나(0.1초 미만) 직전 측정
                시각이 없으면 직전 값을 그대로 둔다. 이 측정으로는 조정 판단을 하지 않는다
        """
        # 받은 양이 아니라 회선으로 받은 바이트로 잰다 (#395) — 다시 요청하며 버린 바이트는 받은
        # 양에서 빠지지만 받는 데 쓴 시간은 그대로 들었다. 받은 양으로 재면 버린 틱에 속도가 음수다
        with self.lock:
            current_size = self.s.total_downloaded_size + self.s.discarded_bytes
        speed = current_size - self.s.prev_size
        self.s.prev_size = current_size
        now, paused = self._now(), self.s.model.paused_seconds
        active = None
        if self._measured_at is not None:
            active = (now - self._measured_at) - (paused - self._measured_paused)
        if not since_pause and self._measured_at is not None and now > self._measured_at:
            self._sample_seconds = now - self._measured_at
            speed = speed / self._sample_seconds
        self._measured_at = now
        self._measured_paused = paused

        if since_pause:
            self._recent_samples.clear()  # 일시정지 앞의 sample은 통지 속도에 섞지 않는다
            if active is not None and active >= _MIN_ACTIVE_SECONDS:
                self.s.speed_mb = speed / (1024 * 1024) / active
                self._recent_samples.append((active, self.s.speed_mb))
            self._log_speed(now, self.s.speed_mb)  # 재개 직후 한 줄
        else:
            # MB/s로 변환
            self.s.speed_mb = speed / (1024 * 1024)
            self._recent_samples.append((self._sample_seconds, self.s.speed_mb))
            while (
                len(self._recent_samples) > 1
                and sum(s for s, _ in self._recent_samples) - self._recent_samples[0][0]
                >= EVAL_SECONDS * EVAL_FILL
            ):
                self._recent_samples.popleft()  # 최근 1초만 남긴다
            if self._logged_at is None or now - self._logged_at >= EVAL_SECONDS * EVAL_FILL:
                self._log_speed(now, self.window_speed())  # 속도 줄은 1초에 한 번 — 최근 1초 값

    def _log_speed(self, now: float, speed_mb: float) -> None:
        """속도 줄(활성 수 · 총 속도 · 연결당 속도)을 남긴다 — 1초에 한 번 · 재개 때 (#557)."""
        self._logged_at = now
        with self.lock:
            future_count = self.s.future_count
        avg_speed = speed_mb / future_count if future_count > 0 else 0
        self.logger.log_thread_debug(future_count, speed_mb, avg_speed)

    def window_speed(self) -> float:
        """최근 1초(``EVAL_SECONDS``)의 총 처리량(MB/s) — 진행 통지 · 남은 시간이 쓰는 속도 (#557).

        sample 간격이 짧아도 표시 속도가 그 순간값으로 흔들리지 않게 시간 가중 평균을 낸다. sample이
        하나뿐이면 그 값을 그대로 쓴다(sample 간격 1초에서는 나누기 전의 속도와 같다). 재기 전이면
        ``speed_mb``다.
        """
        recent = self._recent_samples
        if not recent:
            return self.s.speed_mb
        if len(recent) == 1:
            return recent[0][1]
        seconds = sum(s for s, _ in recent)
        return sum(s * v for s, v in recent) / seconds if seconds > 0 else self.s.speed_mb

    # ============ 진행 상황 업데이트 ============

    def update_progress(self) -> None:
        """
        다운로드된 총량을 저장한다.
        """
        if self.state in [DownloadState.PAUSED, DownloadState.WAITING]:  # 중단 플래그 확인
            return

        self._recount()

    def _recount(self) -> None:
        """받은 양을 끝낸 항목 · 받는 중인 슬롯 · 대기열에 둔 몫의 합으로 다시 센다. self.lock 안에서."""
        active_downloaded_size = sum(self.s.threads_progress)
        self.s.total_downloaded_size = (
            self.s.completed_progress + active_downloaded_size + self.s.parked_progress
        )

    def emit_progress(self) -> None:
        """진행 상태를 집계해 ProgressEvent 콜백으로 통지한다 (구 Monitor.update_progress)."""
        with self.lock:
            self._recount()
            future_count = self.s.future_count

        self._on_progress(
            ProgressEvent(
                downloaded_size=self.s.total_downloaded_size,
                total_size=self._progress_total_size(),
                speed=self.window_speed(),
                active_threads=future_count,
            )
        )
