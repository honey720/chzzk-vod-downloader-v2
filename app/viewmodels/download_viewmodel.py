"""다운로드 viewmodel — core DownloadService와 UI를 잇는 유일한 Signal emit 지점 (#75 → #259 B1).

Phase 3(#72~#75)에서 download/download.py·download_m3u8.py·monitor.py·
monitor_m3u8.py·manager.py에 분산돼 있던 Qt 어댑터(콜백→Signal 변환)를
download/qt_bridge.py 한 모듈로 수렴했고, #170에서 그 브리지를 소유하는 얇은
viewmodel(이 클래스)이 main_window의 릴레이 슬롯 6개를 흡수했다. B1(#259)에서
브리지 자체를 이 클래스로 흡수해 층이 하나가 됐다 — 다운로드 경로의 Signal은
이 모듈만 emit한다.

스레드 경계 규칙 (core/models/events.py 계약이 정본):
- core 서비스·엔진의 콜백은 **워커 스레드에서 호출된다**.
- 콜백은 **Signal emit까지만** 수행한다. emit은 스레드 세이프하며, content
  (ContentManager)의 반영은 큐 연결로 메인 스레드 슬롯에서 일어난다. 콜백
  안에서 content를 직접 부르거나 위젯을 만지는 것은 금지다 — 그러면 위젯이
  워커 스레드에서 갱신된다. tests/app/gui/test_download_viewmodel_contract.py의
  스레드 축 게이트가 이 경계를 잰다.
- 아이템(ContentItem)도 메인 스레드에서만 쓴다(#484) — 병합 표시(post_process)와
  상태(downloadState)는 내부 Signal을 거쳐 메인 스레드 슬롯에서 적는다. 진행 변환이 보는
  병합 단계는 아이템이 아니라 통지의 값 묶음(counters.merging)이다.
- 엔진 공유 데이터(DownloadData)의 카운터는 직접 읽지 않는다(#484) — 서비스 핸들이 진행 ·
  실패 통지에 싣는 값 묶음(DownloadCounters)만 읽는다. 실패도 예외 객체가 아니라 엔진 쪽이
  고른 안내 키로 받는다.
- 제품은 엔진 대리(app/download/engine_client.py)로 받는다(#812). 제출한 공유 데이터를 들지
  않고 제출한 컨텐츠 꼴(ContentSpec)만 든다. 이어받기 기록은 실패 통지에 실린 JSON 기록
  (ResumeRecord)으로 받아 카드에 SectionResume.from_record로 든다. 상태 기계는 거울이다
  (app/download/task.py).
- 완료·실패의 후처리(상태 정리, 참조 정리)는 내부 Signal을 거쳐 메인
  스레드 슬롯에서 수행한다.

진행 이벤트 변환식(남은 시간·크기·속도·%)은 구 MonitorThread /
MonitorM3U8Thread의 계산과 동일하며 모듈 수준 함수로 둔다.
"""

import dataclasses
import logging
import threading
import time
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace
from typing import Protocol

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, Signal

from app.system import settings
from app.system.instance_lock import note_engine
from app.system.platform_adapter import begin_background_work, end_background_work
from app.system.process_memory import log_process_memory
from app.system.thread_handoff import emit_from_worker
from app.system.user_activity import user_interacting
from app.viewmodels.clock_text import clock_text
from app.viewmodels.content_item import ContentItem
from app.viewmodels.footer_monitor import TransferReading, transfer_reading
from app.viewmodels.name_template import AS_IS_TEMPLATE, ensure_file_name
from app.viewmodels.section_edit import take_section_head, watch_section_head
from app.viewmodels.staged_progress import StagedProgress
from core.models.content_convert import spec_of
from core.models.engine_wire import ContentSpec, ResumeRecord
from core.models.events import DownloadCounters, ProgressEvent
from core.services.download_service import DownloadService
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.media.mp4_index import Mp4Head, PendingMp4Head
from core.models.section_resume import SectionResume
from core.services.failure_keys import failure_message_key as _failure_message_key
from core.utils.paths import resumed_section_candidates, section_output_candidates
from core.sections.timecode import frame_index
from app.download.child_transport import ChildProcessTransport, engine_process_enabled
from app.download.engine_client import EngineClient, InProcessTransport
from app.download.logger import DownloadLogger, StartInfoRecorder
from app.download.moov_handoff import discard_moov_file, discard_record_moov
from app.download.resolvers import resolve_aes_key, resolve_m3u8_base_url
from app.download.task import DownloadTask

logger = logging.getLogger(__name__)

# 중지·완료 정리 시 워커 종료를 기다리는 상한(초) (#137 — #136 제안 ①).
# 정상 종료는 대부분 즉시(워커가 청크 단위로 상태를 확인)지만, 파일 I/O에
# 갇힌 워커는 영원히 안 끝난다 — 여기는 메인 스레드라 무한 대기가 곧 앱
# 프리즈였다. 네트워크 read에 막힌 워커(최대 30초)도 UI를 잡아둘 가치가
# 없어 짧게 둔다
_HANDLE_WAIT_TIMEOUT_S = 2.0

# 구간 다운로드의 진행 막대는 받기와 컷 두 단계의 한 일로 찬다 (#390 — StagedProgress). 두 단계가
# 함께 남아 있는 동안 남은 몫을 나누는 데 각 단계의 예상 시간을 쓴다. 받기에 걸리는 시간은
# 재면서 알고, 컷에 걸릴 시간은 아래 두 값으로 어림한다 (#309):
#
#     컷 예상 시간(초) = 자를 구간 수 × CUT_SECONDS_PER_SECTION
#                      + 자를 구간 길이의 합(초) × CUT_SECONDS_PER_MEDIA_SECOND
#
# 전송과 컷의 몫을 고정하지 않는다 — 회선이 빠르면 컷이, 느리면 전송이 대부분이다(실측:
# 8시간 영상에서 구간 2개 678MB는 전송 6.8초 · 컷 13.9초, 구간 3개 73MB는 전송 1.3초 · 컷 5.5초).
# 값은 그 두 실측과 합성 영상의 단계별 측정에서 정했다 — 구간마다 ffmpeg를 다섯 번쯤 띄우는
# 고정비가 약 1초, 길이에 비례하는 몫(대부분 오디오 재인코딩)이 1초에 약 0.018초다.
# 어림이 틀려도 막대는 거꾸로 가지도 뛰지도 않고, 100은 마지막 구간을 다 잘랐을 때만 된다
CUT_SECONDS_PER_SECTION = 1.0  # 구간 하나의 고정비(초)
CUT_SECONDS_PER_MEDIA_SECOND = 0.018  # 구간 길이 1초에 드는 시간(초)

_clock = time.monotonic  # 진행 막대가 받던 시간을 재는 시계 — 테스트가 바꿔 끼운다

# 다운로드 준비(엔진이 받을 것을 정하는 단계 — 구간 다운로드는 moov · 플레이리스트를 받는다)가
# 이보다 오래 걸릴 때만 카드에 "준비 중"을 보인다(ms). moov를 다시 쓰는 카드의 준비는 0.2초
# 안팎이라, 바로 보이면 문구가 깜빡이기만 한다
PREPARE_NOTICE_DELAY_MS = 500


class DownloadViewModel(QObject):
    """다운로드 한 건의 수명 주기를 소유하고 core 콜백을 content 반영 호출로 잇는 viewmodel.

    위쪽 경계는 DownloadService(제출·핸들·콜백 4개), 아래쪽 경계는 content
    (update_progress/pause/resume/stop/finish/fail). Signal 시그니처는 구
    DownloadManager·QtDownloadBridge와 동일하다.
    """

    progress = Signal(str, str, str, float, object)  # 진행률은 소수(0 ~ 100) — 0.25초 통지 (#557)
    paused = Signal(object)
    resumed = Signal(object)
    stopped = Signal(object)
    finished = Signal(object, str)
    # 실패 통지 (#134): (item, 번역된 사유 메시지). 사유가 없으면 빈 문자열
    failed = Signal(object, str)

    # 내부 전용: 워커 스레드 콜백 → 메인 스레드 후처리 슬롯 전환용 큐 연결.
    # ⚠️ 이 둘을 직접 호출로 바꾸면 참조 정리·content 통지가 워커 스레드에서
    # 일어난다 — 스레드 축 게이트가 잡는다
    # 셋 다 시도 번호(start()마다 하나씩 오른다)를 싣는다 — 지금 시도의 것만 카드에 닿는다 (#410)
    # 진행 · 실패는 엔진이 실은 값 묶음(DownloadCounters)을, 실패는 안내 키(str | None)를 싣는다 (#484)
    # 진행은 끝에 하단바 모니터링 값(TransferReading)을 싣는다 (#504)
    # 실패는 끝에 이어받기 기록(ResumeRecord | None)을 싣는다 (#812)
    _engineProgress = Signal(int, str, str, str, float, object, object, object)
    _engineFinished = Signal(int, object)
    _engineFailed = Signal(int, object, object, object)
    # 내부 전용: 병합 시작 · 상태 전이 — 아이템은 메인 스레드에서만 적는다 (#484)
    _engineMerge = Signal(int)
    _engineState = Signal(int, object, object)
    # 내부 전용: 엔진이 예약한 구간 파일 경로(tuple[str, ...]) — 후보와 다르면 카드에 옮긴다 (#818)
    _engineAccepted = Signal(int, object)
    # 내부 전용: 받을 구간이 하나도 없는 카드 — 엔진에 넘기지 않고 실패로 끝낸다. 큐로 돌려
    # start()가 돌아간 뒤에 끝낸다(끝내는 통지가 다음 카드의 start()를 부른다)
    _nothingToReceive = Signal(object)
    # 내부 전용: 엔진이 죽었다 · 멈춤이 바뀌었다(인자: 응답하는지) (#825).
    # 엔진 대리의 읽기 · 감시 스레드에서 emit된다
    _engineDied = Signal()
    _engineResponsive = Signal(bool)
    # 엔진이 충돌로 죽었다 — 가려진 충돌 기록을 싣는다 (#885). 워커 스레드에서 emit된다
    engineCrashed = Signal(str)

    def __init__(
        self, content, service: DownloadService | EngineClient | None = None, parent=None
    ) -> None:
        """content: 다운로드 이벤트를 반영할 상대 — update_progress/pause/resume/
        stop/finish/fail을 가진 객체(ContentManager 바인더)를 받는다.
        service: DownloadService와 같은 꼴의 주입 이음새(테스트 대역용). None이면 제품과
        같은 엔진 대리(자식 프로세스 전송, #825)를 만든다."""
        super().__init__(parent)
        self._service = service or _product_engine()
        self.handle = None
        self.task: DownloadTask | None = None
        self.item: ContentItem | None = None
        # 실행 중인 다운로드에 제출한 컨텐츠 — 엔진이 읽는 값만이다 (#812). 엔진 공유 데이터는
        # 들지 않는다 — 카운터는 통지의 값 묶음으로, 이어받기 기록은 실패 통지로 받는다
        self._spec: ContentSpec | None = None
        # 실행 중인 다운로드에 옆으로 넘긴 moov (#309) — 다운로드가 끝나면 놓는다(_dropHead)
        self._moov: Mp4Head | PendingMp4Head | None = None
        # 지금 시도의 마지막 값 묶음 — 엔진이 진행 · 실패 통지에 실어 보낸 카운터 (#484)
        self._counters: DownloadCounters | None = None
        # 지금 시도의 마지막 하단바 값 — 진행 통지에서 뜬 속도 · 연결 수 · 남은 바이트 (#504)
        self._reading: TransferReading | None = None
        # 실행 중인 다운로드가 무엇을 받아 어디에 쓰는지를 가리키는 값 — 일부 구간 실패로 끝나면
        # 남긴 것과 함께 아이템에 적어, 다음 다운로드가 같은 값일 때만 이어받게 한다
        self._resume_key: tuple | None = None
        # 실행 중인 다운로드에서 엔진에 넘기지 않고 뺀 구간 수 (#309) — 새 영상의 끝 이후에서
        # 시작해 받을 수 없는 구간이다. 실패한 구간 수에 더해 카드에 보인다
        self._excluded = 0
        # 도는 다운로드를 백그라운드 일로 세어 두었는지 (#309) — 끝을 한 번만 알린다
        self._working = False
        # 지금 시도의 번호 — start()마다 오른다. 엔진의 통지는 제출할 때의 번호를 싣고, 번호가
        # 다르면(중지한 뒤 다시 시작해 앞 시도의 엔진이 아직 돈다) 버린다 (#410)
        self._attempt = 0
        # 중지 · 정리 때 상한 안에 끝나지 않은 시도의 (핸들, 카드, 시도 번호) (#818) — 엔진이 그
        # 카드의 이어받기 기록을 아직 읽고 있을 수 있다. 앱을 닫을 때 그 기록의 moov 파일을 남긴다.
        # 그 시도의 늦은 실패 기록이 오면 어느 카드의 것인지 여기서 찾는다 (#819)
        self._unended: list[tuple[object, ContentItem | None, int]] = []
        # 중지 · 정리로 마지막에 놓은 시도의 (번호, 카드) (#819) — 그 뒤에 도착한 그 시도의 실패
        # 기록은 카드에 싣지 않고, 그 기록의 moov 파일을 지운다(_dropLateRecord)
        self._released: tuple[int, ContentItem | None] | None = None
        # 정리(removeThreads)가 큐에 남은 통지를 받는 동안만 드는, 방금 놓은 핸들 (#823). 이때 온
        # 완료는 카드에 적는다. 정리가 끝난 뒤에 온 완료는 버린다
        self._settling: object | None = None
        self._content = content
        # 이 뷰모델이 사는 스레드(메인)의 id — 상태 콜백이 어느 스레드에서 불렸는지 가린다 (#484).
        # 워커 스레드에서 Qt API(QThread.currentThread)를 부르지 않으려고 파이썬 스레드 id로 견준다
        self._home_thread = threading.get_ident()
        # 준비가 길어지면 카드에 "준비 중"을 켜는 타이머 — 엔진의 첫 진행 통지가 끈다
        self._prepareTimer = QTimer(self)
        self._prepareTimer.setSingleShot(True)
        self._prepareTimer.setInterval(PREPARE_NOTICE_DELAY_MS)
        self._prepareTimer.timeout.connect(self._showPreparing)
        # 진행 통지가 메인 스레드에 닿으면 구간 상태를 아이템에 먼저 옮긴다 — content보다
        # 먼저 연결해, content가 카드를 다시 그릴 때 값이 이미 들어 있게 한다
        self.progress.connect(self._onPrepared)
        self.progress.connect(self._syncSections)
        self._engineProgress.connect(self._onEngineProgress)
        self._engineFinished.connect(self._onEngineFinished)
        self._engineFailed.connect(self._onEngineFailed)
        self._engineMerge.connect(self._onEngineMerge)
        self._engineState.connect(self._onEngineState)
        self._engineAccepted.connect(self._onEngineAccepted)
        self._nothingToReceive.connect(self._onNothingToReceive, Qt.ConnectionType.QueuedConnection)
        self._engineDied.connect(self._onEngineDied)
        self._engineResponsive.connect(self._onEngineResponsive)
        if isinstance(self._service, EngineClient):
            self._service.watch(
                partial(emit_from_worker, self._engineDied.emit),
                partial(emit_from_worker, self._engineResponsive.emit),
                partial(emit_from_worker, self.engineCrashed.emit),
            )
        # 구 main_window.setupThreadSignals의 다운로드 릴레이 6개 — 위임 없이 직결.
        # 워커 스레드에서 emit되는 progress도 이 연결이 큐로 메인 스레드에 배달한다
        self.progress.connect(content.update_progress)
        self.paused.connect(content.pause)
        self.resumed.connect(content.resume)
        self.stopped.connect(content.stop)
        self.finished.connect(content.finish)
        self.failed.connect(content.fail)

    def unendedItems(self) -> set[ContentItem]:
        """중지 · 정리 때 상한 안에 끝나지 않았고 아직도 도는 시도의 카드를 돌려준다 (#818).

        엔진이 그 카드의 이어받기 기록(moov 파일)을 아직 읽고 있을 수 있다. 앱을 닫을 때 이 카드의
        기록 파일은 지우지 않는다. 그사이 끝난 시도는 목록에서 뺀다.

        빼기 전에 큐에 남은 이 뷰모델의 통지를 받는다 (#819). 끝난 시도가 끝나기 전에 보낸 늦은 실패
        기록이 아직 처리되지 않았을 수 있다 — 목록에서 먼저 빼면 그 기록이 어느 카드의 것인지 잃어
        moov 파일이 남는다. 앱을 닫을 때는 이 뒤로 큐가 돌지 않는다.
        """
        running = [entry for entry in self._unended if not entry[0].wait(0)]
        if len(running) < len(self._unended):
            QCoreApplication.sendPostedEvents(self, QEvent.Type.MetaCall)
        self._unended = running
        return {item for _handle, item, _attempt in self._unended if item is not None}

    def isDownloading(self) -> bool:
        """활성 다운로드 핸들 존재 여부 — 구 d_thread/m_thread truthiness 폴링 대체."""
        return self.handle is not None

    def engineResidentBytes(self) -> int | None:
        """자식 엔진 프로세스의 상주 메모리(바이트). 같은 프로세스 엔진이거나 아직 모르면 None (#825)."""
        if isinstance(self._service, EngineClient):
            return self._service.resident_bytes()
        return None

    def shutdownEngine(self) -> None:
        """앱을 닫을 때 자식 엔진 프로세스를 끝낸다 (#825). 같은 프로세스 엔진은 할 일이 없다."""
        if isinstance(self._service, EngineClient):
            self._service.shutdown()

    # ============ 시작/일시정지/재개/중지 (구 DownloadManager 인터페이스) ============

    def start(self, item: ContentItem) -> None:
        """다운로드 한 건을 서비스에 제출한다 (구 DownloadManager.start).

        구 코드와 같은 순서를 보존한다: 공유 데이터·로거·태스크 생성 →
        RUNNING 전이+다운로드 정보 로깅(task.start) → 실행(서비스 제출).
        """
        self.item = item
        data = DownloadData(
            item.base_url, item.vod_url, item.output_path, item.resolution, item.content_type
        )
        # 해상도가 같은 두 스트림을 가르는 값 — 다운로드 시작 때 그 변형을 다시 찾는다 (#318)
        data.content.stream = getattr(item, "stream", None)
        selections = tuple(getattr(item, "selections", ()) or ())
        self._excluded = 0
        if selections:
            # 구간 다운로드 (#309) — 구간 파일명의 후보는 시작할 때 한꺼번에 정한다. 예약은 엔진이
            # 받을 때 하고(다른 다운로드가 쥔 이름이면 바꿔 accepted로 알린다), 끝날 때 푼다 (#818).
            # 받을 수 없는 구간(새 영상의 끝 이후에서 시작한다)은 엔진에 넘기지 않는다 — 엔진의
            # 길이 검사는 위반 구간이 하나라도 있으면 다운로드 전체를 실패시킨다. 그 구간만
            # 빼고 나머지를 받은 뒤, 뺀 수를 실패한 구간 수에 더해 일부 실패로 끝낸다
            unfit = _unfit_sections(item, len(selections))
            kept = [number for number in range(len(selections)) if number not in unfit]
            self._excluded = len(unfit)
            received = tuple(selections[number] for number in kept)
            ensure_file_name(item)  # 이어받기 열쇠에 파일 이름이 든다
            self._resume_key = _resume_key(item)
            resume = _usable_resume(item, received)
            if resume is not None:
                # 일부 구간만 실패한 다운로드를 이어서 처리한다 — 구간 파일 이름을 새로 배정하지
                # 않고 그때의 경로를 후보로 보낸다. 새로 배정하면 남아 있는 구간 파일 때문에
                # 모든 구간이 새 이름(" (n)")을 받는다. 끝내지 않은 구간의 이름을 디스크의 파일이
                # 차지했으면 후보가, 다른 다운로드가 예약했으면 엔진이 바꾼다. 기록의 경로는
                # 앞 실행의 것 그대로 넘긴다 — 엔진이 그 경로에서 남긴 본문을 찾아 새 이름으로
                # 옮긴다 (#392)
                paths = resumed_section_candidates(resume.paths, resume.done)
                item.sections_done = len(resume.done)
            else:
                # 기록을 쓰지 않는다 — 기록이 가리키는 moov 파일도 버린다 (#818)
                discard_record_moov(item.section_retry)
                item.section_retry = None
                # 파일 번호는 구간 목록의 순서다 — 뺀 구간의 번호는 비운다(3개 중 2번을 빼면
                # _1 · _3). 번호를 당기면 유저가 정한 순서와 파일 이름이 어긋난다
                numbered = section_output_candidates(
                    item.download_path,
                    ensure_file_name(item),
                    item.resolution,
                    len(selections),
                    AS_IS_TEMPLATE,
                )
                paths = tuple(numbered[number] for number in kept)
                item.sections_done = 0
            item.sections_failed = 0
            if self._excluded and item.sections_done == len(kept):
                # 받을 구간이 없다 — 전부 빠졌거나, 남은 구간은 이전 실행이 이미 끝냈다.
                # 엔진에 넘기지 않고 실패로 끝낸다
                item.sections_failed = self._excluded
                self._spec = None
                self._moov = None
                self._nothingToReceive.emit(item)
                return
            data.content.selections = received
            data.content.section_resume = resume
            data.content.selection_paths = paths
            item.section_paths = tuple(paths)  # 완료 카드의 폴더 열기가 여기서 구간 파일을 찾는다
            # 구간을 정하며 받은 moov를 넘긴다 (#309) — 주소가 같을 때만. 엔진이 다시 받지 않는다.
            # 카드에서는 비운다 — 이제 엔진이 들고, 다운로드가 끝나면 함께 사라진다
            moov = take_section_head(item)
            if isinstance(moov, PendingMp4Head):
                # 받아 둔 moov의 바이트를 넘긴다 — 엔진이 다시 받지 않고, 준비하면서 색인을
                # 만든다. 대기 카드는 색인을 만들어 두지 않는다(받을 크기는 표에서 센다)
                data.content.mp4_pending = moov
            else:
                data.content.mp4_head = moov
            self._moov = moov
        else:
            self._moov = None
        self._spec = spec_of(data.content)
        self._counters = None
        self._reading = None
        item.transfer_bytes = None
        item.output_bytes = None
        item.preparing = False
        item.prepare_pending = True
        # 받지 않는 동안 엔진이 멈췄으면 그 알림은 버려졌다 — 대리의 지금 값을 옮긴다 (#825)
        item.engine_unresponsive = self._engineUnresponsive()
        # 지난 실행의 진행 표시를 지운다 (#309) — 중단한 카드를 다시 시작하면 엔진의 첫 통지가
        # 올 때까지(준비 중) 지난 실행의 진행률 · 크기가 그대로 보였다
        item.download_progress = 0
        item.download_size = ""
        item.download_speed = ""
        item.download_remain_time = ""
        item.rate_text_at = None  # 새 실행의 첫 속도 · 남은 시간 글은 바로 보인다
        self._prepareTimer.start()
        log_process_memory("다운로드 시작")
        # 엔진 대리면 다운로드 로그 파일은 엔진이 만든다 — 앱은 시작 정보 블록만 만들어 보낸다 (#825)
        engine = isinstance(self._service, EngineClient)
        task_logger = StartInfoRecorder() if engine else DownloadLogger()
        # 시도 번호는 상태 연결보다 먼저 올린다 — 워커에서 온 상태 전이도 시도 번호를 싣는다 (#484)
        self._attempt += 1
        attempt = self._attempt
        # DownloadTask가 상태 전이 흡수와 모델↔카드(item) 상태 연결을 담당한다. 카드 상태는
        # 메인 스레드에서만 적는다 — 워커에서 일어난 전이(시작 · 완료)는 Signal로 넘긴다 (#484)
        self.task = DownloadTask(
            data, item, task_logger, on_state_change=self._make_state_relay(item, attempt)
        )
        self.task.start()
        logging_arg = (
            {"log_info": task_logger.start_info} if engine else {"task_logger": task_logger}
        )
        self.handle = self._service.submit(
            data.content,
            data=data,
            **logging_arg,
            on_progress=self._make_progress_relay(data, item, attempt),
            on_finished_counters=partial(emit_from_worker, self._engineFinished.emit, attempt),
            on_failed_key=partial(self._relay_failed, attempt),
            on_failed_record=partial(self._relay_failed_record, attempt),
            on_merge_start=partial(emit_from_worker, self._engineMerge.emit, attempt),
            **self._acceptedRelay(attempt),
        )
        self.task.attach(self.handle)  # 엔진 대리면 버튼의 전이를 명령으로 보낸다 (#812)
        self._beginWork()

    def _acceptedRelay(self, attempt: int) -> dict:
        """엔진 대리에만 넘기는 받은 경로 콜백 (#818). 서비스(대역 포함)에는 받은 경로 통지가 없다.

        서비스를 바로 쓰면 예약 · 경로는 부르는 쪽 그대로다 — 바꿀 것이 없다.
        """
        if not isinstance(self._service, EngineClient):
            return {}
        return {"on_accepted": partial(emit_from_worker, self._engineAccepted.emit, attempt)}

    def prepareRetry(self, item: ContentItem) -> None:
        """실패 카드의 재시도를 누른 순간에 한 번, 끝낸 구간의 파일이 그대로 있는지 확인한다 (#309).

        일부 구간만 실패한 구간 다운로드에만 할 일이 있다. 끝낸 것으로 적힌 구간 가운데
        파일이 없어졌거나 크기가 달라진 것은 끝나지 않은 구간으로 돌린다 — 다음 다운로드가 그
        구간도 다시 만든다(``SectionResume.with_files_checked``). 다운로드를 시작하지 않는다.
        같은 확인을 다운로드를 시작할 때(``_usable_resume``)와 엔진이 준비할 때도 한다 —
        재시도 버튼을 거치지 않은 시작과, 누른 뒤 시작하기까지의 사이를 덮는다.
        """
        retry = getattr(item, "section_retry", None)
        if retry is None:
            return
        resume_key, resume = retry
        item.section_retry = (resume_key, resume.with_files_checked())

    def transferReadings(self) -> list[TransferReading]:
        """받는 중인 다운로드들의 하단바 값 — 받는 중이 아니면(일시정지 · 없음) 빈 목록 (#504).

        받기 시작해 아직 진행 통지가 오지 않았으면(준비 중) 속도 · 연결 0, 남은 바이트를 모르는 값이다.
        동시 다운로드가 하나뿐이라 많아야 하나다.
        """
        if self.task is None or self.task.state != DownloadState.RUNNING:
            return []
        return [self._reading or TransferReading()]

    def isPaused(self) -> bool:
        """지금의 다운로드가 일시정지 상태인지 — 엔진의 상태로 답한다."""
        return self.task is not None and self.task.state == DownloadState.PAUSED

    def pause(self) -> bool:
        """다운로드 일시정지 (구 DownloadManager.pause). 일시정지로 바뀌었으면 True.

        엔진이 받는 중이 아니면 아무것도 알리지 않는다 — 엔진이 막 끝났는데 그 알림이 아직
        처리되지 않은 틈에 눌린 경우다. 알리면 카드와 버튼이 엔진과 어긋난다.
        """
        if self.task is None or not self.task.pause():
            return False
        self.paused.emit(self.item)
        return True

    def resume(self) -> bool:
        """다운로드 재개 (구 DownloadManager.resume). 받는 중으로 돌아왔으면 True."""
        if self.task is None or not self.task.resume():
            return False
        self.resumed.emit(self.item)
        return True

    def stop(self) -> None:
        """다운로드 중지 (구 DownloadManager.stop). 병합 표시도 함께 해제한다."""
        if self.task is not None:
            self.task.stop()
        self._endPreparing()
        self._dropHead()
        if self.item is not None:
            # 구 DownloadM3U8Thread가 run 종료 후 수행하던 WAITING 정리와 동일
            self.item.post_process = False
        self.stopped.emit(self.item)

    def _beginWork(self) -> None:
        """도는 다운로드를 백그라운드 일 하나로 센다 (#309) — 도는 동안 화면이 굼떠지지 않게 한다."""
        if not self._working:
            self._working = True
            begin_background_work()

    def _endWork(self) -> None:
        """다운로드가 끝났다(완료 · 실패 · 정지) — 세어 둔 것을 내린다. 두 번 불러도 한 번만 내린다."""
        if self._working:
            self._working = False
            end_background_work()

    def _dropHead(self) -> None:
        """엔진에 넘겼던 moov를 놓는다 (#309) — 다운로드가 끝났다(완료 · 실패 · 정지).

        긴 영상의 해석된 색인은 수백 MB다. 이 뷰모델은 다음 다운로드를 시작할 때까지 마지막
        다운로드의 값을 들고 있으므로 여기서 놓지 않으면 그때까지 남는다. 제출한 컨텐츠(지금
        시도의 상태 어댑터가 든다)의 moov도 비운다.
        """
        moov, self._moov = self._moov, None
        if moov is not None:
            # 엔진이 준비하며 만든 색인이 실제로 사라지면 프로세스 메모리를 적게 한다 — 대기 카드는
            # 색인을 만들어 두지 않으므로, 색인은 엔진에 넘긴 moov에서만 생긴다
            watch_section_head(moov.peek() if isinstance(moov, PendingMp4Head) else moov)
        if self.task is not None:
            content = self.task.data.content
            content.mp4_head = None
            content.mp4_pending = None

    def _showPreparing(self) -> None:
        """준비가 길어지고 있다 — 카드에 "준비 중"을 켠다 (#309). 타이머가 부른다."""
        item = self.item
        if item is None or self.handle is None or self.task is None:
            return  # 그사이 작업이 끝났거나 정리됐다
        item.preparing = True
        self._content.model.notifyChanged(item)

    def _endPreparing(self) -> None:
        """준비가 끝났다(또는 다운로드가 끝났다) — "준비 중"을 끄고 타이머를 멈춘다.

        카드를 다시 그리지는 않는다 — 부르는 쪽의 통지(진행 · 완료 · 실패 · 정지)가 그린다.
        """
        self._prepareTimer.stop()
        if self.item is not None:
            self.item.preparing = False
            self.item.prepare_pending = False

    def _onPrepared(self, *_args) -> None:
        """진행 통지가 왔다 — 엔진의 준비가 끝났다 (#309). 메인 스레드에서 돈다.

        엔진은 준비가 끝나면 받기 전에 진행을 한 번 알린다. "준비 중"을 끄고, 인코딩 완료
        VOD면 엔진이 정한 받을 크기를 카드에 옮긴다(``transfer_bytes``).

        구간 카드가 적는 크기(``section_bytes`` — 구간 파일 크기의 합의 추정)는 **이미 알면
        바꾸지 않는다.** 대기 카드가 적던 값이 받는 중 · 일시정지 · 다시 시작 · 실패 구간의
        재시도 동안 그대로 보인다. 엔진의 값은 받을 양(전송량)이라 뜻이 다르다. 대기 중에 세지
        못했을 때만 엔진의 값을 대신 쓴다.
        """
        self._endPreparing()
        item, counters = self.item, self._counters
        if item is None or counters is None or item.is_segment_based or not counters.total_size:
            return
        item.transfer_bytes = counters.total_size
        if counters.sections_total and not item.section_bytes:
            item.section_bytes = counters.total_size

    def removeThreads(self) -> None:
        """실행 중인 워커의 종료를 상한을 두고 기다린 뒤 참조를 정리한다 (구 removeThreads).

        상한 초과 시(파일 I/O에 갇힌 워커 — #136) 서비스 슬롯을 방출하고
        참조만 정리한다 (#137). 부분 산출물 정리가 생략되는 것은 아니다 —
        정리는 wait가 아니라 엔진 스레드(run 꼬리의 _cleanup_partial)가
        수행하므로, 포기해도 정리는 늦어질 뿐이며 갇힌 스레드가 깨어나면
        그때 수행된다. 재시작 충돌은 산출물 경로 유일화(#105)가 막는다.

        "준비 중" 타이머도 여기서 멈춘다 (#309) — 정리된 작업이나 지운 카드에 타이머가 닿지 않게.

        큐에 남은 이 뷰모델의 통지를 여기서 받는다 (#819). 엔진은 끝나기 전에 실패 통지를
        보낸다 — 정지를 기다리는 사이 새 기록과 함께 실패했으면 그 통지가 큐에 있다.
        앱을 닫을 때는 이 뒤로 큐가 돌지 않아, 여기서 받지 않으면 그 기록의 moov 파일을 잃는다.
        핸들을 비운 뒤에 받으므로 기록은 카드에 실리지 않는다(_dropLateRecord).

        큐에 완료 통지가 있으면 산출물이 다 만들어진 다운로드다 — 카드를 완료로 적는다
        (_finishStopped, #823). 상한 안에 끝나지 않았어도 받는다 — 완료를 알린 엔진이 뒤정리를
        하는 중일 수 있다.
        """
        self._endPreparing()
        handle = self.handle
        # 엔진이 멈췄으면(응답 없음) 기다리지 않고 바로 놓는다 — 자식 엔진은 끝낸다 (#825)
        wait = 0.0 if self._engineUnresponsive() else _HANDLE_WAIT_TIMEOUT_S
        if self.item is not None:
            self.item.engine_unresponsive = False
        if handle is not None and not handle.wait(wait):
            logger.warning(
                "워커가 %.0f초 안에 끝나지 않아 대기를 포기한다 — 슬롯 방출 (#137)",
                wait,
            )
            self._service.abandon(handle)
            self._unended.append((handle, self.item, self._attempt))
        if handle is not None:
            self._released = (self._attempt, self.item)
        self.handle = None
        self.task = None
        self._endWork()
        if handle is not None:
            self._settling = handle
            try:
                QCoreApplication.sendPostedEvents(self, QEvent.Type.MetaCall)
            finally:
                self._settling = None

    # ============ 워커 스레드 콜백 (emit까지만 수행) ============

    def _make_progress_relay(
        self, data: DownloadData, item: ContentItem, attempt: int
    ) -> Callable[[ProgressEvent], None]:
        """ProgressEvent를 기존 progress Signal 인자로 변환해 emit하는 콜백을 만든다.

        엔진 관측 스레드에서 호출되므로 계산과 Signal emit까지만 수행한다. 시도 번호를 실어
        내부 Signal로 넘기고, 메인 스레드에서 지금 시도의 것일 때만 progress로 내보낸다 (#410).

        카운터는 통지의 값 묶음에서만 읽는다 — 엔진 공유 데이터도 아이템도 이 스레드에서 읽지
        않는다(#484). 아이템에서 쓰는 값(세그먼트 기반인지 · 종류)은 바뀌지 않는 값이라 여기
        (메인 스레드)서 미리 떠 두고, 병합 단계는 값 묶음의 것을 쓴다.
        """
        is_segment_based, content_type = item.is_segment_based, item.content_type
        # 이 스레드가 막 받은 통지의 일시정지 누적 — 막대가 그 통지를 셀 때 읽는다. 관측 스레드와 컷
        # 스레드가 함께 부르므로 스레드마다 따로 둔다(한 통지가 다른 통지의 값을 읽지 않게)
        snapshot = threading.local()
        sections = _SectionProgress(
            _cut_seconds(data.content), lambda: getattr(snapshot, "paused", 0.0)
        )
        shown = _ShownSize()

        def relay(event: ProgressEvent) -> None:
            counters = event.counters or DownloadCounters()
            snapshot.paused = counters.paused_seconds
            stage = SimpleNamespace(
                is_segment_based=is_segment_based,
                content_type=content_type,
                post_process=counters.merging,
            )
            if counters.sections_total:
                args = _section_progress_args(event, counters, stage, sections)
            elif is_segment_based:
                args = _segment_progress_args(event, counters, stage)
            else:
                args = _file_progress_args(event)
            remaining, _size, speed, progress = args
            emit_from_worker(
                self._engineProgress.emit,
                attempt,
                remaining,
                shown.update(event.downloaded_size),
                speed,
                progress,
                item,
                counters,
                transfer_reading(event, counters, is_segment_based),
            )

        return relay

    def _make_state_relay(self, item: ContentItem, attempt: int) -> Callable[[DownloadState], None]:
        """상태 기계의 전이를 카드 상태로 옮기는 콜백을 만든다 (#484).

        메인 스레드에서 일어난 전이(시작 · 일시정지 · 재개 · 중지)는 바로 적는다. 워커 스레드에서
        일어난 전이(서비스의 시작 · 완료, 실패한 엔진이 스스로 대기로 돌아감)는 내부 Signal로 메인
        스레드에 넘겨 거기서 적는다(_onEngineState — 그 시도의 작업이 아직 살아 있을 때만).
        """

        def relay(state: DownloadState) -> None:
            if threading.get_ident() == self._home_thread:
                item.setDownloadState(state)
            else:
                emit_from_worker(self._engineState.emit, attempt, item, state)

        return relay

    def _relay_failed(
        self, attempt: int, key: str | None, counters: DownloadCounters | None = None
    ) -> None:
        """엔진 실패(키) 콜백 — 안내 키와 실패 때의 값 묶음을 내부 Signal로 메인 스레드에 넘긴다.

        카드의 병합 표시는 메인 스레드 슬롯(_onEngineFailed)이 끈다 (#484).
        """
        emit_from_worker(self._engineFailed.emit, attempt, key, counters, None)

    def _relay_failed_record(
        self,
        attempt: int,
        key: str | None,
        counters: DownloadCounters,
        record: ResumeRecord | None,
    ) -> None:
        """엔진 실패(기록) 콜백 — 안내 키 · 값 묶음과 이어받기 기록을 내부 Signal로 넘긴다 (#812).

        기록은 JSON으로 보낼 수 있는 꼴이다 — 엔진이 해석한 객체가 따라오지 않는다.
        """
        emit_from_worker(self._engineFailed.emit, attempt, key, counters, record)

    # ============ 메인 스레드 후처리 슬롯 ============

    def _onEngineProgress(self, attempt: int, *args) -> None:
        """엔진의 진행 통지를 지금 시도의 것일 때만 progress로 내보낸다 (#410). 메인 스레드에서 돈다.

        통지가 실은 값 묶음을 먼저 받아 둔다 — progress에 이어진 슬롯(구간 상태 · 준비 끝)이 읽는다.
        """
        if attempt == self._attempt:
            *shown, counters, reading = args
            self._counters = counters
            self._reading = reading
            self.progress.emit(*shown)

    def _onEngineMerge(self, attempt: int) -> None:
        """병합 시작 — 카드의 병합 표시를 켠다(구 post_process = True). 앞 시도의 것은 버린다.

        메인 스레드에서 돈다 (#484). 같은 시도의 실패가 뒤에 오면 그 슬롯이 다시 끈다.
        """
        if attempt == self._attempt and self.item is not None:
            self.item.post_process = True

    def _onEngineState(self, attempt: int, item: ContentItem, state: DownloadState) -> None:
        """워커 스레드에서 일어난 상태 전이를 카드에 적는다 (#484). 메인 스레드에서 돈다.

        지금 시도의 작업이 살아 있을 때만 적는다. 실패한 엔진은 스스로 대기로 돌아가는데, 그
        전이가 실패 처리(카드를 실패로 적음) 뒤에 닿으면 실패 표시를 덮는다 — 워커가 바로 적던
        때는 실패 처리가 늘 나중이었다. 앞 시도의 전이도 지금 카드에 닿지 않는다 (#410).
        """
        if attempt == self._attempt and self.task is not None:
            item.setDownloadState(state)

    def _onEngineAccepted(self, attempt: int, paths: tuple[str, ...]) -> None:
        """엔진이 예약한 구간 파일 경로를 카드와 제출한 값에 옮긴다 (#818). 메인 스레드에서 돈다.

        후보와 같으면 할 일이 없다. 다르면(다른 다운로드가 쥔 이름이라 엔진이 바꿨다) 카드의
        ``section_paths``(완료 카드의 폴더 열기)와 제출한 값(뺀 구간이 있는 완료가 이어받기 모델에
        쓴다)을 바꾼다. 다운로드 로그의 바뀐 이름 줄은 엔진이 예약하면서 적는다(#825). 앞 시도의 것은
        버린다.
        """
        item, spec = self.item, self._spec
        if attempt != self._attempt or item is None or spec is None or not paths:
            return
        paths = tuple(paths)
        if paths == tuple(spec.selection_paths):
            return
        if self.task is not None:
            self.task.data.content.selection_paths = paths
        self._spec = dataclasses.replace(spec, selection_paths=paths)
        item.section_paths = paths

    def _syncSections(self, *_args) -> None:
        """엔진의 구간 상태(완료 · 실패한 구간 수)를 아이템에 옮긴다 (#309). 메인 스레드에서 돈다.

        수는 통지가 몇 번 왔는지로 세지 않는다 — 같은 진행 통지가 두 번 올 수 있다(서비스는
        완료 뒤에 진행을 한 번 더 알린다). 엔진이 마지막 통지에 실어 보낸 값 묶음을
        그대로 읽는다 (#484).
        """
        counters = self._counters
        if self.item is None or counters is None or not counters.sections_total:
            return
        self.item.sections_done = counters.sections_done
        self.item.cut_preparing = counters.cut_preparing
        # 엔진이 컷을 마치며 센, 만든 구간 파일 크기의 합 — 완료 카드가 크기로 적는다
        self.item.output_bytes = counters.sections_output_size
        # 엔진에 넘기지 않고 뺀 구간도 받지 못한 구간이다
        self.item.sections_failed = counters.sections_failed + self._excluded

    def _onEngineFinished(self, attempt: int, counters: DownloadCounters | None = None) -> None:
        """정상 완료 후처리 (구 DownloadManager.finish의 잔여분).

        완료 전이·최종 진행 통지는 서비스가 이미 수행했다. 여기서는 소요 시간
        계산, 워커 종료 대기·참조 정리, 완료 Signal emit만 한다. 앞 시도의 완료는 버린다 —
        지금 시도의 핸들 · 카드를 끝내 버린다 (#410).

        정지 · 정리와 겹치면 정리하는 동안 온 완료만 카드에 적는다(_finishStopped). 정리가 끝난 뒤에
        온 완료는 버린다 — 카드는 이미 정지로 끝났고, 이어받기 기록과 그 moov 파일이 남아 있다 (#823).
        """
        if attempt != self._attempt:
            return
        if self.handle is None:
            if self._settling is not None:
                self._finishStopped(self._settling, counters)
            return
        item = self.item
        excluded = self._takeFinished(counters)
        download_time = clock_text(self.handle.elapsed_seconds())
        self.removeThreads()
        if excluded:
            self.failed.emit(item, self._outsideVideoMessage())
        else:
            self.finished.emit(item, download_time)

    def _finishStopped(self, handle: object, counters: DownloadCounters | None) -> None:
        """정지했지만 이미 완료된 다운로드를 카드에 완료로 적는다 (#823). 정리(removeThreads) 안에서 돈다.

        finished · failed를 emit하지 않는다 — content가 그 통지로 다음 카드를 시작한다. 사용자가
        정지했으므로 카드만 다시 그린다. 뺀 구간이 있으면 정지하지 않았을 때와 같이 일부 실패로 적는다.
        """
        item = self.item
        if self._takeFinished(counters):
            item.stateMessage = self._outsideVideoMessage()
            item.setDownloadState(DownloadState.FAILED)
        else:
            item.download_time = clock_text(handle.elapsed_seconds())
            item.setDownloadState(DownloadState.FINISHED)
        self._content.model.notifyChanged(item)

    def _takeFinished(self, counters: DownloadCounters | None) -> bool:
        """완료하던 때의 값을 카드에 옮기고 이어받기 기록을 정리한다. 뺀 구간이 있었는지 돌려준다.

        앞 기록의 moov 파일은 앱이 지운다 — 호스트는 앱이 완료를 받았는지 모르므로 남긴다 (#823).
        """
        item = self.item
        if counters is not None:
            self._counters = counters  # 완료하던 때의 값 묶음 (#484)
        self._syncSections()
        saved = self._counters.output_size if self._counters is not None else None
        if saved is not None:
            # 저장된 파일의 크기 — 엔진이 완료를 알리기 직전에 읽었다. 완료 카드가 크기로 적는다
            item.output_bytes = saved
        self._endPreparing()
        log_process_memory("다운로드 끝")
        self._dropHead()
        # 카드가 앞 기록을 놓는다 — 기록을 버리면 그 moov 파일의 경로를 잃으므로 먼저 지운다 (#818)
        discard_record_moov(item.section_retry)
        if self._excluded:
            # 넘긴 구간은 모두 만들었지만 뺀 구간이 있다 (#309) — 일부 실패로 끝낸다. 넘긴
            # 구간을 모두 끝낸 것으로 적어 둔다: 재시도해도 뺀 구간은 다시 빠지고, 만든 파일은
            # 다시 받지 않는다
            spec = self._spec
            item.section_retry = (
                self._resume_key,
                SectionResume(
                    selections=tuple(spec.selections),
                    paths=tuple(spec.selection_paths),
                    done=frozenset(range(len(spec.selections))),
                ),
            )
            return True
        item.section_retry = None  # 모든 구간을 만들었다 — 이어받을 것이 없다
        return False

    def _engineUnresponsive(self) -> bool:
        """자식 엔진이 멈춘 것으로 보이는지 — heartbeat가 끊겼다 (#825)."""
        return isinstance(self._service, EngineClient) and self._service.unresponsive()

    def _onEngineDied(self) -> None:
        """엔진이 죽었다 — 도는 카드의 「응답 없음」을 끈다 (#825). 메인 스레드에서 돈다.

        도는 시도의 실패는 엔진 대리가 실패 통지로 넘긴다(_onEngineFailed). 다음 제출이 엔진을
        다시 띄운다 — 몇 번 죽어도 시작을 막지 않는다(오너 12-18).
        """
        if self.item is not None and self.item.engine_unresponsive:
            self.item.engine_unresponsive = False

    def _onEngineResponsive(self, responsive: bool) -> None:
        """엔진의 멈춤이 바뀌었다 — 도는 카드에 「응답 없음」을 켜고 끈다 (#825). 메인 스레드에서 돈다.

        인자가 아니라 대리의 지금 값을 옮긴다 — 감시 스레드의 멈춤 알림과 읽기 스레드의 풀림 알림은
        차례가 바뀌어 도착할 수 있다. 늦게 온 옛 알림이 지금 상태를 덮지 않는다.
        """
        item = self.item
        if item is None or self.task is None:
            return
        unresponsive = self._engineUnresponsive()
        if item.engine_unresponsive == unresponsive:
            return
        item.engine_unresponsive = unresponsive
        self._content.model.notifyChanged(item)

    def _onNothingToReceive(self, item: ContentItem) -> None:
        """받을 구간이 하나도 없는 카드를 실패로 끝낸다 (#309). 엔진은 돌지 않았다."""
        self.failed.emit(item, self._outsideVideoMessage())

    def _outsideVideoMessage(self) -> str:
        """받을 수 없어 뺀 구간이 있는 카드의 실패 사유 — 첫 줄이 카드에 오르고 전문은 툴팁이다."""
        return self.tr(
            "Section is outside the video · edit the sections\n"
            "Sections that start after the end of this resolution were skipped. "
            "Edit the sections or pick another resolution."
        )

    def _onEngineFailed(
        self,
        attempt: int,
        key: str | None,
        counters: DownloadCounters | None,
        record: ResumeRecord | None = None,
    ) -> None:
        """실패 후처리 (#134) — 엔진 종료 신호 후 참조를 정리하고 failed Signal로 사유를 알린다.

        이전에는 exc를 읽지 않고 버려서 실패가 유저의 정지와 구분되지 않았다
        (#128 조사 ①). 사유는 키 기반 매핑을 거친 번역 문자열만 내보낸다.

        엔진 종료는 반드시 stop(WAITING)으로 한다 (죽은 네트워크 드라이브
        프리즈 회귀 — PR #135 코멘트). 워커 예외 경로(_download_completed_callback)의
        실패는 실행 루프가 살아 있는 중에 통지되는데, 루프는 WAITING만 종료
        신호로 보므로 여기서 모델을 FAILED로 전이하면 루프가 영원히 돌고,
        FAILED→WAITING은 불허 전이라 되돌릴 수도 없다. FAILED 표시는 모델이
        아니라 아이템 레벨(ContentManager.fail)에서 한다 — 사전 경로 검사
        실패와 같은 방식이다.

        참조 정리는 완료 경로와 달리 handle.wait() 없이 한다: run()의 꼬리
        정리(_cleanup_partial)가 죽은 마운트 I/O에 갇힐 수 있어, 메인 스레드가
        기다리면 UI가 얼어붙는다. 엔진 스레드는 stop 신호로 스스로 끝난다
        (v2.9.0·main도 실패 시 기다리지 않았다).

        앞 시도의 실패는 버린다 — 지금 시도를 실패로 끝내 버린다 (#410). 앞 시도의 실패면 카드의
        병합 표시도 건드리지 않는다 — 카드는 지금 시도의 것이다.

        사유는 엔진 쪽이 고른 안내 키로, 구간 수는 실패 때의 값 묶음으로 받는다 (#484).
        이어받기 기록은 실패 통지에 실린 JSON 기록으로 받는다 (#812).
        """
        if attempt == self._attempt and self.item is not None:
            # 병합 표시는 실패면 끈다 — 같은 시도의 병합 시작보다 뒤에 와 그것을 덮는다 (#484)
            self.item.post_process = False
        if attempt != self._attempt or self.handle is None:
            # 앞 시도의 실패이거나, 실패 도착 전에 사용자가 중지·정리를 마쳤다 (완료 경로의 가드와
            # 동일). 카드에 싣지 않는 기록의 moov 파일은 앱이 지운다 (#819)
            self._dropLateRecord(attempt, record)
            return
        item = self.item
        if counters is not None:
            self._counters = counters
        self._syncSections()  # 일부 구간만 실패했을 때 카드가 완료 · 실패 수를 보인다
        if record is not None:
            # 엔진이 끝낸 구간과 받아 둔 데이터를 남겼다 — 다음 다운로드가 실패한 구간만 다시
            # 처리한다. 남기지 않은 실패(전송 실패 등)는 아이템에 있던 것을 그대로 둔다.
            # 카드는 기록에서 만든 모델을 든다 — 해석된 객체는 없고, 엔진이 기록의 임시 폴더와
            # 확인 값으로 다시 만든다 (#812)
            replaced = item.section_retry
            item.section_retry = (self._resume_key, SectionResume.from_record(record))
            if _retry_moov_path(replaced) != _record_moov_path(record):
                # 카드가 바꾼 옛 기록의 moov 파일 — 호스트는 남긴다. 카드가 받은 뒤에 지운다 (#819)
                discard_record_moov(replaced)
        self._endPreparing()
        log_process_memory("다운로드 끝")
        self._dropHead()
        if self.task is not None:
            self.task.stop()
        self.handle = None
        self.task = None
        self._endWork()
        self.failed.emit(item, self._failure_message(key))

    def _dropLateRecord(self, attempt: int, record: ResumeRecord | None) -> None:
        """카드에 싣지 않는 실패 기록의 moov 파일을 지운다 (#819). 메인 스레드에서 돈다.

        정지 · 정리로 놓은 시도의 기록만 다룬다. 카드는 정지로 끝났다 — 정지가 카드의 기록을 바꾸지
        않듯 늦게 온 기록도 카드에 싣지 않는다. 호스트는 기록이 가리키는 파일을 남기므로, 아무도
        들지 않는 그 파일은 여기서 지운다. 카드의 기록이 같은 파일을 가리키면 남긴다. 놓은 시도가
        아니면(어느 카드의 것인지 모른다) 건드리지 않는다.
        """
        path = _record_moov_path(record)
        found = self._releasedItem(attempt)
        if path is None or found is None:
            return
        if path == _retry_moov_path(getattr(found[0], "section_retry", None)):
            return
        discard_moov_file(record.moov_file)

    def _releasedItem(self, attempt: int) -> tuple[ContentItem | None] | None:
        """정지 · 정리로 놓은 그 시도의 카드를 찾는다. 놓은 시도가 아니면 None (#819).

        마지막에 놓은 시도와, 상한 안에 끝나지 않아 아직 도는 시도(``_unended``)에서 찾는다 — 뒤의
        시도를 정리해도 앞 시도의 늦은 기록이 어느 카드의 것인지 잃지 않는다. 카드가 없으면 (None,)이다.
        """
        released = self._released
        if released is not None and released[0] == attempt:
            return (released[1],)
        for _handle, item, number in self._unended:
            if number == attempt:
                return (item,)
        return None

    def _failure_message(self, failure: str | BaseException | None) -> str:
        """실패 사유를 유저 표시용 번역 문자열로 바꾼다. 매핑에 없으면 빈 문자열.

        실패 통지는 엔진 쪽이 고른 안내 키(str | None)로 온다 (#484). 예외를 받으면 core의
        판정(``failure_message_key``)으로 키를 고른다 — 예외에서 번역까지를 한 번에 재는 입구다.

        lupdate가 `-no-obsolete`로 .ts를 재생성하므로 반드시 리터럴로 tr()을
        호출해 추출 대상을 유지한다 (content_viewmodel.py의 _translate_key와 동일).
        번역 컨텍스트는 이 클래스 이름(DownloadViewModel)이다 — B1(#259)에서
        QtDownloadBridge 컨텍스트의 번역문 7건을 그대로 옮겨 왔다.
        """
        # 문구 규약(#245): **첫 줄 = 핵심 한 줄(무엇을 해야 하는지 포함) /
        # 둘째 줄 = 상세.** 카드는 첫 줄만 3행에 올리고 전문을 툴팁으로 준다 —
        # 실패 사유는 마우스를 올려야 보이면 안 된다. 첫 줄 길이 상한은 언어별
        # (en ≤ 60자, ko ≤ 40자 — 640px 실측, tests/app/gui/test_card_state_matrix.py).
        # 왼쪽 키(매핑 키)는 내부 식별자라 그대로 두고 표시 문자열만 바꿨다.
        translated = {
            "Engine stopped": self.tr(
                "Download engine stopped · press retry\n"
                "The download engine stopped unexpectedly. It starts again when you retry."
            ),
            "Postprocessing failed - ffmpeg not found": self.tr(
                "ffmpeg not found · check the installation\n"
                "Postprocessing failed: the ffmpeg executable could not be found."
            ),
            "Postprocessing failed - invalid segments": self.tr(
                "Segments are corrupted · download the video again\n"
                "Postprocessing failed: the downloaded segments look corrupted. "
                "Please download the video again."
            ),
            "Decryption failed": self.tr(
                "Decryption failed · check your cookies\n"
                "The video could not be decrypted. Check the cookies in Settings and try again."
            ),
            "Content is protected by DRM": self.tr(
                "DRM-protected video · it can't be downloaded\n"
                "This video is protected by DRM. The app does not support DRM-protected videos."
            ),
            "Viewing permission required": self.tr(
                "Viewing permission required · add cookies in Settings\n"
                "This video requires viewing permission. Register the cookies of an account "
                "that can watch it in Settings."
            ),
            "Video not found": self.tr(
                "Video not found · check the URL\nThe video could not be found. Check the address."
            ),
            "Network connection error": self.tr(
                "Network connection error · check your connection\n"
                "A network error occurred while downloading. Check your connection and try again."
            ),
            "Network connection lost": self.tr(
                "Network connection lost · check it and try again\n"
                "Nothing arrived for a while because the network connection was lost. "
                "Check your connection and try again."
            ),
            "Failed to save file": self.tr(
                "Failed to save file · check the path and disk space\n"
                "The file could not be saved. Check the download path and free disk space."
            ),
            "Stream for the selected resolution not found": self.tr(
                "Stream not found · pick another resolution\n"
                "The stream for the selected resolution could not be found. "
                "Try another resolution."
            ),
            "Section cut failed": self.tr(
                "Could not cut the section · press retry\n"
                "Cutting the section failed. Retry processes only the failed sections."
            ),
            "Not enough disk space": self.tr(
                "Not enough disk space · free up space or pick another folder\n"
                "The download folder does not have enough free space for the section files."
            ),
            "File too large for a FAT32 drive": self.tr(
                "FAT32 drive can't hold files over 4 GB · pick another folder\n"
                "This drive (FAT32) cannot store a file larger than 4 GB. Pick another folder, "
                "or format the drive as exFAT or NTFS."
            ),
            "Not enough disk space for the download": self.tr(
                "Not enough disk space · free up space or pick another folder\n"
                "The download folder or the temporary folder does not have enough free space "
                "for the download."
            ),
            "Segment was received truncated": self.tr(
                "Video data arrived corrupted · try again later\n"
                "Part of the video kept arriving incomplete from the server. "
                "Try again later."
            ),
        }
        key = (
            failure
            if failure is None or isinstance(failure, str)
            else _failure_message_key(failure)
        )
        return translated.get(key, "") if key is not None else ""


def _product_engine() -> EngineClient:
    """제품의 엔진 대리 — 자식 프로세스 전송을 쓴다 (#825).

    환경 변수 ``CVDV2_ENGINE_PROCESS=0``이면 같은 프로세스 전송이다 — 테스트 · 개발용이다. 어느
    전송으로 받는지 로그에 한 줄 남긴다 — 자식 전송은 띄울 때(``_child_or_in_process``) 남긴다. 자식 프로세스 전송은 서비스를 앱 프로세스에서 만들지 않는다 — 엔진 프로세스가 만든다. 엔진은
    첫 제출 때 띄운다. 데이터 폴더는 앱이 정한 것을 넘긴다(설계 11.4-6).
    """
    if engine_process_enabled():
        return EngineClient(partial(_child_or_in_process, settings.data_dir()))
    logger.info("엔진: 같은 프로세스 전송 (CVDV2_ENGINE_PROCESS=0)")
    return EngineClient(_in_process_engine(_engine_service()))


def _child_or_in_process(data_dir: str) -> ChildProcessTransport | InProcessTransport:
    """첫 제출 때 엔진 전송을 만든다 — 설정이 메모리 모드면 같은 프로세스 전송으로 받는다 (#825).

    메모리 모드(설정 DB를 쓸 수 없음)에서는 사용자가 저장한 쿠키가 이 프로세스의 메모리에만 있다.
    엔진 프로세스는 DB에서 쿠키를 읽으므로 그 쿠키를 받지 못한다.
    """
    if settings.in_memory_mode():
        logger.warning("엔진: 설정이 메모리 모드라 자식 프로세스 대신 같은 프로세스로 받는다")
        return _in_process_engine(_engine_service())()
    logger.info("엔진: 자식 프로세스 전송")
    transport = ChildProcessTransport.launch(data_dir)
    # 이 앱이 응답하지 않아 새로 켠 앱이 끝낼 때 엔진도 함께 끝내게 적어 둔다 (#917)
    note_engine(transport.process.pid)
    return transport


def _in_process_engine(service: DownloadService) -> Callable[[], InProcessTransport]:
    """제품의 같은 프로세스 엔진 전송을 만드는 함수 — 엔진 대리가 첫 제출 때 부른다 (#825).

    서비스는 뷰모델을 만들 때 만든다(지금까지와 같다). 다운로드 로그 파일은 호스트가
    ``DownloadLogger``로 만든다.
    """
    return partial(InProcessTransport, service, logger_factory=DownloadLogger)


def _engine_service() -> DownloadService:
    """제품 엔진의 서비스 — resolver를 끼운다. 같은 프로세스 엔진 전송에 넣는다 (#812)."""
    return DownloadService(
        base_url_resolver=resolve_m3u8_base_url,
        key_resolver=resolve_aes_key,
        # 조작하는 동안에는 색인 해석이 조각 사이에서 쉰다 (#309)
        user_interacting=user_interacting,
        # 엔진이 moov 파일로 만든 색인이 사라지면 프로세스 메모리를 적는다 (#818)
        index_watcher=watch_section_head,
    )


def _record_moov_path(record: ResumeRecord | None) -> str | None:
    """실패 기록이 가리키는 moov 파일 경로. 없으면 None (#819)."""
    if record is None or record.moov_file is None:
        return None
    return record.moov_file.path


def _retry_moov_path(retry: tuple[object, SectionResume] | None) -> str | None:
    """카드가 든 이어받기 기록(``item.section_retry``)이 가리키는 moov 파일 경로. 없으면 None (#819)."""
    moov_file = None if retry is None else getattr(retry[1], "moov_file", None)
    return None if moov_file is None else moov_file.path


def _resume_key(item: ContentItem) -> tuple:
    """아이템이 지금 무엇을 받아 어디에 쓰려는지를 가리키는 값 (#309).

    받을 스트림(종류 · 주소 · 해상도 · 변형)과, 구간 파일이 놓일 자리(저장 폴더 · 파일 이름 —
    #648)다. 해상도 · 저장 폴더 · 파일 이름 가운데 하나라도 바꾸면 달라진다.
    """
    return (
        item.content_type,
        item.base_url,
        item.resolution,
        getattr(item, "stream", None),
        item.download_path,
        item.file_name,
    )


def _unfit_sections(item: ContentItem, count: int) -> frozenset[int]:
    """엔진에 넘기지 않을 구간의 번호(0부터) — 카드에 받을 수 없다고 표시된 구간이다 (#309).

    조회로 확인된 길이를 기준으로 표시된 것만 뺀다. 길이를 확인하는 중이거나 확인하지 못한
    카드는 아무것도 빼지 않는다 — 그대로 넘기고 엔진이 실제 길이로 검사한다.
    """
    if getattr(item, "section_check", ""):
        return frozenset()
    return frozenset(n for n in getattr(item, "section_unfit", ()) if 0 <= n < count)


def _usable_resume(item: ContentItem, selections: tuple) -> SectionResume | None:
    """아이템에 남아 있는, 지금 시작하는 다운로드가 이어받을 수 있는 것을 돌려준다. 없으면 None.

    그때와 같은 스트림 · 같은 저장 폴더 · 같은 파일 이름 · 같은 구간 목록일 때만 이어받는다.
    해상도를 바꿨으면 받아 둔 데이터와 만든 구간 파일이 다른 영상의 것이다. 저장 폴더나
    파일 이름을 바꿨으면 남겨 둔 경로는 지금 고른 자리가 아니다 — 이어받으면 시작 전 쓰기 검사를
    거친 폴더가 아닌 곳에 쓰게 된다. 그때는 새 자리에 새 이름으로 처음부터 받는다.
    """
    retry = getattr(item, "section_retry", None)
    if retry is None:
        return None
    resume_key, resume = retry
    if resume_key != _resume_key(item):
        return None
    if resume.selections != selections:
        resume = _resume_for_edited_sections(item, resume, selections)
    # 끝낸 구간의 파일이 그사이 지워졌거나 바뀌었으면 끝낸 것으로 치지 않는다 — 구간 파일
    # 이름을 예약하기 전에 가려야, 바뀐 파일을 덮어쓰지 않고 그 구간이 새 이름을 받는다
    return resume.with_files_checked() if resume is not None else None


def _resume_for_edited_sections(
    item: ContentItem, resume: SectionResume, selections: tuple
) -> SectionResume | None:
    """구간을 편집한 카드가 이어받을 수 있는 것을 만든다. 이어받을 구간이 없으면 None (#309).

    **같은 번호에 같은 값(시작 · 끝 프레임)인 구간만** 끝낸 것으로 이어받는다 — 그 구간의 파일은
    다시 받지 않는다. 값이 바뀐 구간과 새로 생긴 구간은 새로 받는다. 번호와 값이 함께 맞는
    끝낸 구간이 하나도 없으면(순서를 바꾼 경우 등) None이다 — 기록을 버리고 처음부터 받는다.

    파일 이름은 번호를 따른다. 그때 있던 번호는 그때의 경로를 그대로 후보로 두고, 새로 생긴
    번호만 새 후보를 만든다(예약하지 않는다, #818). 후보 자리에 이미 파일이 있거나 다른 다운로드가
    쥔 이름이면(값이 바뀐 구간의 옛 파일 등) 엔진이 예약할 때 피한다 — 덮어쓰지 않는다.

    받아 둔 것 가운데 구간 목록에 묶인 것은 넘기지 않는다 — mp4의 임시 원본은 그때의 구간
    범위만 담고 있다. 구간과 무관한 것(moov · 플레이리스트 · 받아 둔 세그먼트)은 그대로 넘긴다.

    받을 수 없어 뺀 구간이 있는 카드는 대상이 아니다 — 뺀 뒤의 순서와 파일 번호가 어긋난다.
    """
    if _unfit_sections(item, len(item.selections)):
        return None
    fps = getattr(item, "section_frame_rate", None)

    def frames(selection) -> tuple:
        if fps is None:
            return (selection.start, selection.end)
        return (frame_index(selection.start, fps), frame_index(selection.end, fps))

    kept = frozenset(
        number
        for number in resume.done
        if number < len(selections)
        and frames(resume.selections[number]) == frames(selections[number])
    )
    if not kept:
        return None
    # 새로 생긴 번호의 이름만 얻는다 — 예약은 엔진이 받을 때 한다
    numbered = section_output_candidates(
        item.download_path,
        ensure_file_name(item),
        item.resolution,
        len(selections),
        AS_IS_TEMPLATE,
    )
    paths = tuple(
        resume.paths[number] if number < len(resume.paths) else numbered[number]
        for number in range(len(selections))
    )
    return dataclasses.replace(
        resume,
        selections=tuple(selections),
        paths=paths,
        done=kept,
        source_path=None,
        source_size=None,
        source_sections=None,
    )


# ============ 진행 이벤트 변환식 (구 MonitorThread / MonitorM3U8Thread) ============


class _CountersView(Protocol):
    """진행 변환이 읽는 카운터 — 통지의 값 묶음(DownloadCounters)이 이 꼴이다 (#484)."""

    max_threads: int
    completed_threads: int
    merged_segments: int
    reused_threads: int
    sections_total: int
    sections_done: int
    sections_failed: int
    sections_resumed: int


class _StageView(Protocol):
    """진행 변환이 읽는 아이템 쪽 값 — 세그먼트 기반인지 · 종류 · 병합 단계(값 묶음의 merging) (#484)."""

    is_segment_based: bool
    content_type: str
    post_process: bool


def _file_progress_args(event: ProgressEvent) -> tuple[str, str, str, float]:
    """파일 다운로드 진행 변환 — 계산식은 구 MonitorThread.update_progress와 같고 진행률은 소수다 (#557)."""
    total_size = event.total_size or 0
    speed_mb = event.speed or 0.0

    progress = (event.downloaded_size / total_size) * 100 if total_size > 0 else 0.0

    if speed_mb > 0:
        remaining_time = (total_size - event.downloaded_size) / (speed_mb * 1024 * 1024)
        remaining_time_str = clock_text(remaining_time)
    else:
        remaining_time_str = "N/A"

    return remaining_time_str, str(event.downloaded_size), f"{speed_mb:.1f} MB/s", progress


class _ShownSize:
    """카드에 보일 받은 크기 — 전에 보인 값 아래로 내리지 않는다 (#395).

    엔진의 받은 양은 다시 요청하며 받다 만 세그먼트를 버리면 그만큼 준다. 버린 것은 다시 받으므로
    카드는 그동안 전에 보인 값에 서 있다가, 다시 받은 양이 그 값을 넘으면 따라 오른다. 다운로드를
    시작할 때마다 새로 만든다. 엔진의 관측 스레드와 컷을 돌리는 스레드가 함께 부른다.
    """

    def __init__(self) -> None:
        self._shown = 0  # 지금까지 보인 가장 큰 받은 양(바이트)
        self._lock = threading.Lock()

    def update(self, downloaded_size: int) -> str:
        """이번 통지의 받은 양으로 카드에 보일 크기(바이트 수의 문자열)를 낸다."""
        with self._lock:
            self._shown = max(self._shown, downloaded_size)
            return str(self._shown)


def _cut_seconds(content) -> float:
    """이번 다운로드가 자를 구간들의 컷에 걸릴 시간의 어림(초). 구간이 없으면 0.

    이전 실행이 끝낸 구간(``section_resume.done``)은 자르지 않으므로 세지 않는다.
    """
    resume = getattr(content, "section_resume", None)
    done = resume.done if resume is not None else frozenset()
    todo = [
        selection
        for number, selection in enumerate(getattr(content, "selections", ()) or ())
        if number not in done
    ]
    length = sum(selection.end - selection.start for selection in todo)
    return len(todo) * CUT_SECONDS_PER_SECTION + length * CUT_SECONDS_PER_MEDIA_SECOND


class _SectionProgress:
    """구간 다운로드 하나의 진행 막대(%) — 받기와 컷 두 단계의 한 일로 찬다 (#309 · #390).

    막대는 ``StagedProgress``가 낸다 — 한 일만큼 오르고, 지난 시간으로는 오르지 않는다. 받기가
    멈춘 동안(회선이 끊김 · 일시정지) 막대도 서 있고, 재개해도 뛰지 않는다.

    두 단계가 함께 남은 동안 남은 몫을 나누는 받기의 예상 시간은 **실제로 받던 시간** ÷ 받기의
    진행이다. 받던 시간은 통지 사이에 받기가 나아간 때만 그 사이의 시간을 더하고, 그 사이에
    일시정지해 있던 시간은 뺀다 — 정체 · 일시정지가 예상을 부풀리지 않는다. 나아갔는지는 받기의
    진행과 받은 바이트 둘 다로 본다 — 세그먼트 기반의 진행은 세그먼트가 끝날 때만 올라, 세그먼트
    하나를 받는 데 통지 여럿이 걸리면 그 사이의 통지를 정체로 볼 것이다. 컷의 예상 시간은
    ``_cut_seconds``의 어림이다. 엔진의 관측 스레드와 컷을 돌리는 스레드가 함께 부른다.
    """

    def __init__(
        self, cut_seconds: float, paused_seconds: Callable[[], float] = lambda: 0.0
    ) -> None:
        """막대를 만든다.

        Args:
            cut_seconds: 이번 실행이 자를 구간들의 컷 예상 시간(초)
            paused_seconds: 이 다운로드가 지금까지 일시정지해 있던 시간의 합(초)을 돌려주는 함수
        """
        self._cut_seconds = cut_seconds
        self._paused_seconds = paused_seconds
        self._bar = StagedProgress(("transfer", "cut"))
        self._received_seconds = 0.0  # 받기가 나아가던 시간의 합(초)
        self._seen_at = _clock()  # 직전 통지의 시각
        self._seen_paused = paused_seconds()  # 직전 통지 때까지 일시정지해 있던 시간
        self._seen_transfer = 0.0  # 직전 통지 때의 받기의 진행
        self._seen_received = 0  # 직전 통지 때의 받은 바이트
        self._lock = threading.Lock()

    def percent(self, transfer: float, cutting: bool, cut: float, received: int = 0) -> float:
        """지금 막대에 보일 값(0~100, 소수 — #557).

        Args:
            transfer: 받기의 진행(0~1) — 이번 실행이 받을 것 가운데 받은 몫. 받을 것이 없으면 1
            cutting: 컷 단계에 들어갔는지 — 들어갔으면 받기는 끝난 것으로 본다
            cut: 컷의 진행(0~1) — 컷 단계에서만 쓴다
            received: 이번 실행이 받은 바이트 — 받기의 진행이 그대로여도 이것이 늘었으면 그
                사이에 받고 있었던 것이다. 줄면(다시 요청한 항목의 바이트를 버림) 나아가지 않은 것이다
        """
        with self._lock:
            now, paused = _clock(), self._paused_seconds()
            if cutting:
                transfer = 1.0
            moved = transfer > self._seen_transfer or (
                not cutting and received > self._seen_received
            )
            if moved:
                spent = (now - self._seen_at) - (paused - self._seen_paused)
                self._received_seconds += max(spent, 0.0)
            self._seen_transfer = max(self._seen_transfer, transfer)
            self._seen_received = received
            self._seen_at, self._seen_paused = now, paused
            # 받기를 다 하기까지 걸릴 시간 = 받던 시간 ÷ 받기의 진행. 아직 받은 것이 없으면 그
            # 단계의 일이 0이라 예상이 막대를 움직이지 않는다
            transfer_seconds = (
                self._received_seconds / self._seen_transfer if self._seen_transfer > 0 else 0.0
            )
            return self._bar.update(
                {"transfer": transfer, "cut": cut if cutting else 0.0},
                {"transfer": transfer_seconds, "cut": self._cut_seconds},
            )


def _section_progress_args(
    event: ProgressEvent, counters: _CountersView, stage: _StageView, sections: _SectionProgress
) -> tuple[str, str, str, float]:
    """구간 다운로드의 진행 변환 — 전송과 컷을 하나의 막대로 합친다 (#309).

    막대는 받기와 컷의 한 일로 찬다(``_SectionProgress``). 받기의 진행은 전달 방식의 단위
    그대로다(파일은 받은 바이트 ÷ 받을 바이트, 세그먼트 기반은 받은 세그먼트 수 ÷ 받을 세그먼트
    수). 받지 않고 다시 쓰는 세그먼트(``reusable_threads`` · ``reused_threads``, #390)는 양쪽에서
    뺀다 — 받아 둔 것만 쓰는 재시도도 막대가 0에서 차고, 다시 쓴 것으로 막대가 뛰지 않는다. 받을
    것이 없으면(받아 둔 것을 모두 다시 쓴다) 받기는 끝난 것이다. 컷의 진행은 엔진이 적어 둔 값(``cut_progress`` — 구간 안에서도 오른다)이고,
    그 값이 없으면 (끝난 구간 수 ÷ 구간 수)다. 끝난 구간에는 자르지 못한 구간도 센다 — 그
    구간의 일은 끝났다.

    이전 실행이 끝낸 구간을 이어받은 다운로드는 이번에 처리할 구간만으로 센다 — 막대는 0에서
    다시 찬다. 카드의 완료 구간 수는 전체 기준 그대로다(2/3에서 이어진다).

    남은 시간 · 크기 · 속도는 전달 방식의 변환식 그대로다. 컷 단계에서는 카드가 그 값을
    쓰지 않고 단계 문구를 보인다.
    """
    if stage.is_segment_based:
        remaining, size, speed, _percent = _segment_progress_args(event, counters, stage)
        reused = getattr(counters, "reused_threads", 0)
        to_receive = counters.max_threads - getattr(counters, "reusable_threads", 0)
        transfer = (counters.completed_threads - reused) / to_receive if to_receive > 0 else 1.0
    else:
        remaining, size, speed, _percent = _file_progress_args(event)
        total_size = event.total_size or 0
        transfer = event.downloaded_size / total_size if total_size > 0 else 1.0
    cut = 0.0
    if stage.post_process:
        todo = counters.sections_total - counters.sections_resumed
        handled = counters.sections_done + counters.sections_failed - counters.sections_resumed
        cut = handled / todo if todo > 0 else 1.0
        reported = getattr(counters, "cut_progress", None)
        if reported is not None and handled < todo:
            # 구간 안에서도 오르는 값. 다 찼다고 적혀 있어도 끝나지 않은 구간이 있으면 1로
            # 보지 않는다 — 100은 마지막 구간의 일이 끝났을 때(위의 1.0)만이다
            cut = min(reported, 0.999)
    transfer = min(max(transfer, 0.0), 1.0)
    progress = sections.percent(transfer, bool(stage.post_process), cut, event.downloaded_size)
    return remaining, size, speed, progress


def _segment_progress_args(
    event: ProgressEvent, counters: _CountersView, stage: _StageView
) -> tuple[str, str, str, float]:
    """세그먼트 기반(m3u8·hls_aes) 진행 변환 — 구 MonitorM3U8Thread.update_progress와 같고 진행률은 소수다.

    전체 크기를 미리 알 수 없어 진행률은 세그먼트 수 기반이다. 병합 단계
    (stage.post_process)에서는 병합된 세그먼트 수, 그 전에는 완료된 세그먼트 수를
    쓰고, 남은 시간은 평균 세그먼트 크기로 추정한다.

    병합 분모는 m3u8이 초기화 세그먼트(EXT-X-MAP) 1개를 더 병합하므로 +1이고,
    hls_aes(TS)는 초기화 세그먼트가 없어 세그먼트 수 그대로다 (#57).
    """
    speed_mb = event.speed or 0.0
    merge_total = counters.max_threads + (1 if stage.content_type == "m3u8" else 0)

    if stage.post_process:
        progress = (counters.merged_segments / merge_total) * 100 if merge_total > 0 else 0.0
    else:
        progress = (
            (counters.completed_threads / counters.max_threads) * 100
            if counters.max_threads > 0
            else 0.0
        )

    # 받은 크기에는 받아 두었던 세그먼트가 들어 있지 않다 — 평균도 받은 것만으로 낸다 (#376)
    received_segments = counters.completed_threads - counters.reused_threads
    if speed_mb > 0 and received_segments > 0:
        avg_segment_size = event.downloaded_size / received_segments
        remaining_segments = counters.max_threads - counters.completed_threads
        remaining_time = (avg_segment_size * remaining_segments) / (speed_mb * 1024 * 1024)
        remaining_time_str = clock_text(remaining_time)
    else:
        remaining_time_str = "N/A"

    return remaining_time_str, str(event.downloaded_size), f"{speed_mb:.1f} MB/s", progress
