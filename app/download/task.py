"""DownloadTask 어댑터 — 순수 상태 머신은 core/models/download_task.py로 이주 (#60).

기존 호출부(download manager·worker·monitor)의 인터페이스(state 속성, lock,
start/pause/resume/stop/finish/isRunning)를 그대로 유지하면서, 상태 보유·전이는
core의 DownloadTaskModel에 위임한다. Qt 계층과의 연결(ContentItem 상태 반영,
다운로드 로깅)은 이 어댑터에 남는다.

엔진 대리(``app/download/engine_client.py``)로 받을 때 이 어댑터의 모델은 엔진 상태 기계의
거울이다 (#812). 버튼을 누르면 거울을 바로 바꿔 그 결과로 답하고, 바뀌었으면 엔진에 명령을
보낸다(``attach``로 받은 핸들에 ``run_command``가 있을 때). 엔진이 그 전이를 거절하면 뒤따르는
상태 통지가 거울을 바로잡는다 — 화면은 엔진의 답을 기다리지 않는다.

엔진 대리로 받을 때 다운로드 로그 파일은 엔진이 만든다(#825). 이 어댑터의 로거는 시작 정보
블록을 사전으로만 만들고(``StartInfoRecorder``), 일시정지 · 재개 줄은 엔진이 전이하면서 적는다.
"""

import threading
from collections.abc import Callable

from app.viewmodels.content_item import ContentItem
from core.models.download_state import DownloadState
from core.models.download_task import InvalidStateTransitionError
from core.models.download_data import DownloadData
from app.download.logger import DownloadLogger


class DownloadTask:
    """core 상태 머신을 감싸 기존 다운로드 엔진과 UI 계층을 연결하는 어댑터."""

    def __init__(
        self,
        data: DownloadData,
        item: ContentItem,
        logger: DownloadLogger,
        on_state_change: Callable[[DownloadState], None] | None = None,
    ) -> None:
        """어댑터를 만든다.

        Args:
            on_state_change: 상태 전이를 카드에 옮길 콜백. 주지 않으면 전이한 스레드에서 바로
                ``item.setDownloadState``를 부른다. 뷰모델은 워커 스레드의 전이를 메인 스레드로
                넘기는 콜백을 준다 (#484)
        """
        self.data = data
        self.item = item
        self.logger = logger
        # 엔진(worker/monitor)이 future_count 등 공유 변수 동기화에 쓰는 락.
        # 모델 내부의 상태 전이 락과는 별개다 (엔진 무변경 유지 — Phase 3에서 정리).
        self.lock = threading.Lock()
        # 상태·진행률의 소유처는 DownloadData가 가진 core 모델 하나다 (#61).
        # 별도 모델을 만들지 않고 같은 모델에 UI 반영 콜백만 연결한다
        self.model = data.model
        self.model.set_on_state_change(on_state_change or item.setDownloadState)
        # core 다운로드 엔진(FileDownloader) 공유 슬롯 (#73).
        # DownloadThread 어댑터가 생성 시 채우고, MonitorThread 어댑터가
        # 진행 콜백을 연결할 때 읽는다 (manager의 생성 순서가 이를 보장한다)
        self.engine = None
        # 상태 명령을 보낼 엔진 대리의 핸들 (#812). 없거나 run_command가 없으면(서비스 대역 ·
        # 서비스 핸들) 명령을 보내지 않는다 — 그때 이 모델은 엔진과 같은 객체다
        self._run_command = None

    def attach(self, handle: object) -> None:
        """제출한 핸들을 붙인다. 핸들에 ``run_command``가 있으면 전이마다 엔진에 명령을 보낸다 (#812)."""
        self._run_command = getattr(handle, "run_command", None)

    def _move(self, name: str, *, always: bool = False) -> bool:
        """거울을 전이하고, 붙은 대리가 있으면 상태 명령을 보낸다. 거울이 바뀌었는지 돌려준다.

        전이와 명령 등록은 대리가 한 잠금 안에서 한다(``EngineJob.run_command``). always면 거울이
        바뀌지 않았어도 명령을 보낸다.
        """
        if self._run_command is None:
            return self._try_transition(name)
        return self._run_command(name, lambda: self._try_transition(name), always=always)

    @property
    def state(self) -> DownloadState:
        """현재 다운로드 상태 (core 모델에 위임)."""
        return self.model.state

    def _try_transition(self, transition_name: str) -> bool:
        """모델의 전이 메서드를 호출하되, 허용되지 않는 전이는 크래시 대신 경고 로그로 남긴다.

        기존 코드는 어떤 상태에서든 전이를 허용했으므로, UI 이벤트 타이밍 문제로
        어긋난 호출이 와도 앱이 죽지 않도록 어댑터에서 흡수한다.
        """
        try:
            return getattr(self.model, transition_name)()
        except InvalidStateTransitionError as e:
            self.logger.warning(f"상태 전이 무시: {e}")
            return False

    def start(self) -> None:
        """다운로드 시작. 성공 시 다운로드 정보를 로그로 남긴다."""
        if self._try_transition("start"):
            # 구간 다운로드는 실제로 생기는 구간 파일 경로를 함께 넘긴다 (#309)
            section_paths = self.data.content.selection_paths
            if section_paths:
                self.logger.log_download_info(self.item, section_paths)
            else:
                self.logger.log_download_info(self.item)

    def pause(self) -> bool:
        """다운로드 일시정지. 성공 시 로그를 남긴다 (#78 스모크 — UI→엔진 도달 확인용).

        Returns:
            일시정지로 바뀌었는지 — 받는 중이 아니면(이미 끝났거나 이미 일시정지) False
        """
        changed = self._move("pause")
        if changed and self._run_command is None:
            # 엔진 대리면 엔진이 전이하면서 적는다 (#825)
            self.logger.info("Download paused")
        return changed

    def resume(self) -> bool:
        """다운로드 재개. 성공 시 로그를 남긴다 (#78 스모크 — UI→엔진 도달 확인용).

        Returns:
            받는 중으로 돌아왔는지 — 일시정지가 아니었으면 False
        """
        changed = self._move("resume")
        if changed and self._run_command is None:
            self.logger.info("Download resumed")
        return changed

    def stop(self) -> None:
        """다운로드 취소(대기 상태로 복귀).

        엔진 대리에는 거울이 바뀌지 않았어도 늘 중지 명령을 보낸다 — 실패한 엔진의 실행 루프는
        대기(WAITING)만 끝내라는 신호로 보고, 거울은 답이 오기 전의 명령만큼 엔진과 어긋나 있을 수
        있다. 엔진이 이미 대기면 거절로 끝난다.
        """
        self._move("stop", always=True)

    def finish(self) -> None:
        """다운로드 완료 처리."""
        self._try_transition("finish")

    def isRunning(self) -> bool:
        """현재 다운로드가 실행 중인지 여부 (기존 메서드명 유지)."""
        return self.model.is_running()
