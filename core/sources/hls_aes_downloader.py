"""AES(SEA) 암호화 VOD 다운로드 엔진 — BaseDownloader 하위 구현 (#57, SPEC §6·§8.1).

치지직의 암호화 VOD는 HLS(MPEG-TS) 세그먼트에 AES-128-CBC가 걸려 있고, 키는
플레이리스트의 ``#EXT-X-KEY URI``가 가리키는 치지직 API가 **인증된 세션에**
평문 HTTP로 내준다. 즉 이 경로는 유저 본인의 쿠키로 유저 본인이 볼 권한이
있는 컨텐츠를 받는 것이며, 쿠키가 없으면 키 요청이 403으로 실패해 아무것도
받아지지 않는다(실측). 권한을 만들어내지 않는다.

m3u8(라이브 다시보기) 경로와의 차이:
- 컨테이너가 MPEG-TS(.ts)다 — fMP4가 아니므로 ``EXT-X-MAP`` 초기화 세그먼트가
  없고, 병합 대상은 세그먼트 파일 그 자체뿐이다
- 세그먼트마다 복호화 단계가 있다. IV는 ``#EXT-X-KEY``에 명시되면 그 값을,
  없으면 미디어 시퀀스 번호를 쓴다(RFC 8216 §5.2 — 치지직 실측은 후자)

키 취득은 쿠키가 필요해 core가 직접 할 수 없다(core→app 의존 금지).
``requires_key_resolution=True``로 선언하고 서비스가 주입한 리졸버를 쓴다 —
base_url 해석(#75)과 같은 주입 방식이다.

**키 값은 로그·예외 메시지·커밋에 절대 싣지 않는다.**

구간 다운로드 (#309) — ``Content.selections``가 비어 있지 않을 때:

- prepare: 플레이리스트와, 시각 축을 재는 세그먼트 · 구간의 양 끝이 든 세그먼트를 받아
  복호화해 읽고(core/sections/hls_ts.py) 구간마다 받을 세그먼트와 첫·끝 프레임을 정한다
  (core/sections/ts_sections.py). 받을 항목은 구간들의 세그먼트를 합친 것이다 — 두 구간이
  같은 세그먼트를 쓰면 한 번만 받는다. ``Content.ts_head``로 이미 받은 것이 오면 그것을 쓴다.
  여기서 받다가 실패한 세그먼트는 다시 받지 않고 다운로드가 실패한다
- **세그먼트에 범위 요청을 보내지 않는다.** 구간을 정하면서 받은 세그먼트(복호화한 것)는
  임시 폴더에 두고(``TsHead.segment_dir`` · ``stored``), 전송 단계는 그 파일이 온전하면 다시
  받지 않는다. 온전한지는 받은 세그먼트에 하는 것과 같은 검사(integrity.check_ts_segment)로
  다시 확인하고, 아니면 전송 단계가 다시 받는다
- **받아 둔 세그먼트는 그것을 받은 플레이리스트에 묶인다**(``TsHead.playlist_ref``). 엔진이 받을
  플레이리스트(``base_url``)와 다르면 — 구간을 해석한 뒤 해상도를 바꾼 경우 — 받아 둔 것을
  쓰지 않고 지운 뒤 처음부터 받는다
- **키는 받을 세그먼트가 있을 때만, 한 번 받는다.** 키가 맞는지 확인하려고 세그먼트를 따로
  받지 않는다 — 엔진이 처음 받는 세그먼트의 복호화 · TS 검사가 그 확인이다. 받을 세그먼트가
  모두 받아 둔 것이면 키를 받지 않는다
- postprocess: 구간마다 받은 세그먼트에서 바로 구간 파일을 쓴다(core/sections/ts_cut.py) — 경계
  GOP만 다시 인코딩하고 가운데 세그먼트는 그대로 흘린다. 긴 구간부터 만들고, 구간 파일로 넘긴
  세그먼트는 남은 구간이 쓰지 않으면 그 자리에서 지운다. 하나라도 실패하면 다운로드 전체가
  실패다. 구간마다의 작업 폴더(section_<번호>)는 임시 폴더 안에 두고 그 구간이 끝나면 지운다
- 쓰는 쪽은 한 번에 하나다 — 구간을 정하는 일(prepare)이 끝난 뒤에 작업자가 시작하고,
  작업자는 세그먼트마다 다른 이름의 파일에 쓴다. 잠금을 두지 않는다
- 임시 폴더(남은 세그먼트)는 구간을 모두 만들면 지운다. 컷이 실패하면
  남긴다(#92 · #185). 사용자가 중단하면 전체 다운로드와 같이 지운다. 이전 실행이 남긴
  파일은 쓰지 않는다(#190) — ``TsHead.stored``에 적혀 있고 검사를 통과한 것만 쓴다
- 전체 다운로드(구간 없음)의 경로는 그대로다
"""

import dataclasses
import logging
import os
import shutil
import time as tm
from collections import Counter
from fractions import Fraction
from urllib.parse import urljoin

import requests

import core.engine.base as base_module
import core.engine.integrity as integrity
from core.media.hls import parse_media_playlist
from core.sections.hls_ts import (
    fetch_ts_head,
    open_ts_segment,
    playlist_ref,
    segment_iv,
    segment_streams,
    stored_segment_streams,
    ts_key_uri,
    ts_segment_file_name,
)
from core.media.mpegts import TsError, parse_ts
from core.media.protection import check_playlist_keys
from core.engine.body_reader import read_body
from core.engine.transport import get_thread_session
from core.engine.base import REQUEST_TIMEOUT, BaseDownloader, PostprocessError
from core.engine.decrypt import DecryptionError, decrypt_segment, looks_like_ts
from core.models.content import Content, ContentType
from core.sections.cut_model import CutFrames, CutResult
from core.models.download_state import DownloadState
from core.models.events import ProgressEvent
from core.models.plan import DownloadPlan
from core.models.section_resume import SectionResume
from core.media.ts_index import TsHead, TsStreams
from core.sections.hybrid_cut import CutCancelled, CutError, io_failure
from core.utils.paths import choose_temp_dir, release_output_paths
from core.sections.section_plan import PlannedSection
from core.sections.ts_cut import cut_ts_section
from core.sections.ts_sections import TsSectionSource, choose_ts_frame_rate, plan_ts_sections


__all__ = ["DecryptionError", "HlsAesDownloader"]  # DecryptionError는 decrypt.py에 있다

logger = logging.getLogger(__name__)


class HlsAesDownloader(BaseDownloader):
    """AES-128-CBC로 암호화된 HLS(TS) VOD를 세그먼트 단위로 받아 복호화·병합하는 엔진.

    호출 규약: 소유자(서비스·스크립트)가 data.base_url에 HLS 미디어 플레이리스트
    URL을 채우고 DownloadTaskModel.start()로 RUNNING 전이를 마친 뒤 run()을
    호출한다. run()은 완료·중단·실패까지 블로킹한다.
    """

    run_thread_name = "DownloadHlsAesThread"
    worker_pool_prefix = "DownloadHlsAesWorker"
    # base_url(HLS 미디어 플레이리스트 URL)은 SEA 매니페스트 파싱 시점에 해상도별로
    # 확정되어 Content에 실려 온다 — m3u8(라이브 다시보기)처럼 재해석하지 않는다
    requires_base_url_resolution = False
    requires_key_resolution = True
    # 구간의 컷 진행에서 프레임 정보 읽기의 몫 — 구간의 세그먼트를 모두 새로 읽을 때의 값이다.
    # 세그먼트를 통째로 읽어 길다: 실기의 70분 구간에서 읽기와 그 뒤의 단계가 반반이었다.
    # 앞 구간이 읽은 세그먼트는 다시 읽지 않으므로 겹치는 구간은 그만큼 줄여 쓴다(_cut_reporters)
    _cut_read_share = 0.5
    supports_selections = True  # 복호화한 TS의 PES 머리로 구간의 프레임을 정할 수 있다 (#309)
    # m3u8 경로와 동일하게 모든 예외를 실패로 처리한다 (플레이리스트·키 취득 실패 포함)
    _failure_exceptions = (Exception,)
    # 구간을 자를 때 조각마다 파라미터·패킷 수를 읽어 둘지 — 기본은 읽지 않는다.
    # 테스트가 True로 두고 cut_results를 정합 판정(check_cut)에 넘긴다
    _inspect_cuts: bool = False
    # 받은 키로 복호화에 성공한 세그먼트가 아직 없는지 — 구간 다운로드에서만 True가 된다.
    # True인 동안 받는 세그먼트는 복호화 결과가 TS로 보이지 않으면 키가 틀린 것으로 보고
    # 다운로드를 끝낸다(다시 받지 않는다). 전체 다운로드는 prepare가 키를 확인하므로 False다
    _key_unconfirmed: bool = False
    # 복호화 실패를 이미 알렸는지 — 키가 틀리면 동시에 받던 작업자가 모두 같은 실패를 만난다.
    # 처음 만난 작업자만 알리고(_fail_fatally) 나머지는 알리지 않고 끝난다. self.lock으로 지킨다
    _decrypt_failed: bool = False

    def __init__(self, data, logger, **callbacks) -> None:
        super().__init__(data, logger, **callbacks)
        # 세그먼트 저장용 임시 폴더 (실패 정리 경로가 참조하므로 실행 전에 확정).
        # 산출물 파일명에서 파생해 다운로드 간 폴더 공유·상호 삭제를 막는다 (#105).
        # 조건이 맞으면 시스템 임시 폴더(로컬 매체)로 보낸다(#192) — m3u8과 동일.
        # 구간 다운로드는 첫 구간 파일의 이름에서 파생한다 — output_path는 쓰지 않는 이름이라
        # 같은 영상의 구간 다운로드 둘이 겹칠 수 있다. 구간을 해석한 쪽이 세그먼트를 받아 둔
        # 폴더가 있으면 그 폴더를 쓴다(prepare가 플레이리스트를 견준 뒤 확정한다)
        content = self.s.content
        section_paths = content.selection_paths if content.selections else ()
        handed = content.ts_head if content.selections else None
        if handed is not None and handed.segment_dir is not None:
            self.temp_dir = handed.segment_dir
        else:
            self.temp_dir = choose_temp_dir(
                section_paths[0] if section_paths else self.s.output_path
            )
        self._key: bytes | None = None
        self._playlist = None
        # 구간 다운로드의 상태 (#309) — prepare가 채운다. 전체 다운로드면 비어 있다
        self._sections: tuple[PlannedSection, ...] = ()
        # 구간을 정할 때 받은 플레이리스트 · 세그먼트의 프레임 정보
        self._head: TsHead | None = None
        self._frame_rate: Fraction | None = None  # 구간을 정한 프레임률
        # 구간을 정하면서 이미 온전하게 받아 둔 세그먼트 — 인덱스 → 파일 크기. 다시 받지 않는다
        self._prefetched: dict[int, int] = {}
        self._made_sections: list[str] = []  # 이번 실행이 만든 구간 파일
        # 이전 실행이 끝내 이번 실행이 건너뛰는 구간의 번호(0부터) — Content.section_resume에서 온다
        self._done_before: frozenset[int] = frozenset()
        # 이전 실행이 받아 둔 것을 이어받았는지 — 이어받았으면 실패 · 중단해도 임시 폴더를 남긴다
        self._resumed: bool = False
        self._wanted: list[int] = []  # 이번 실행이 구간을 자르는 데 쓰는 세그먼트의 인덱스
        self.cut_results: list[CutResult] = []  # 구간마다의 컷 결과 — sections와 같은 순서
        # 구간마다 컷에 쓴 프레임 정보(구간의 세그먼트에서 읽은 것) — 판정이 쓴다
        self.cut_frames: list[CutFrames] = []

    @property
    def sections(self) -> tuple[PlannedSection, ...]:
        """구간 다운로드의 구간 목록 — 받을 세그먼트와 첫·끝 프레임의 시각. prepare 뒤에 채워진다."""
        return self._sections

    @classmethod
    def supports(cls, content: Content) -> bool:
        """AES(SEA) 암호화 VOD를 처리한다."""
        return content.content_type is ContentType.CHZZK_VIDEO_HLS_AES

    # ============ 작업 목록·수신 준비 ============

    def run(self) -> None:
        """다운로드를 실행하고, 끝나면 구간 파일명의 예약을 푼다 (#309)."""
        try:
            super().run()
        finally:
            release_output_paths(self.s.content.selection_paths)

    def prepare(self, content: Content) -> DownloadPlan:
        """플레이리스트를 받아 세그먼트 목록을 만들고 복호화 키를 취득한다.

        구간이 있으면 구간에 필요한 세그먼트만 담은 계획을 만든다 (#309). 받을 양을 어림할 수
        있으면 여유 공간을 확인하고, 모자라면 받기를 시작하지 않는다.

        Raises:
            DrmProtectedError: 지원하지 않는 키 방식이 있는 경우 (#912)
            DiskSpaceError: 어림한 크기가 임시 폴더 · 저장 폴더의 여유 공간에 들어가지 않는 경우
        """
        self._space = None  # 실행마다 다시 만든다
        self._remux_started = False  # 같은 엔진을 다시 돌려도 앞 실행의 것이 남지 않게 (#412)
        # 구간 다운로드의 상태는 실행마다 다시 채운다 — 같은 엔진을 다시 돌려도 남지 않는다
        self._sections = ()
        self._head = None
        self._prefetched = {}
        self._key_unconfirmed = False
        self._decrypt_failed = False
        if content.selections:
            return self._prepare_sections(content)
        response = get_thread_session().get(self.s.base_url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        check_playlist_keys(response.text)  # 키를 요청하기 전에 막는다 (#912)
        playlist = parse_media_playlist(response.text)

        if playlist.key is None:
            raise DecryptionError("암호화 정보(#EXT-X-KEY)가 없는 플레이리스트다")

        key_uri = urljoin(self.s.base_url, playlist.key.uri)
        self._key = self._resolve_key(content, key_uri)
        self._playlist = playlist
        self.s.merged_segments = 0
        # 세그먼트 임시 파일명 0채움 자릿수 — sorted() 병합 순서의 전제
        self.width = len(str(len(playlist.segments)))

        # 워커 풀을 띄우기 전에 키·IV 규칙을 첫 세그먼트로 검증한다.
        # 여기서 실패하면 run()의 실패 경로로 깔끔히 빠져 수 GB짜리 쓰레기
        # 파일을 만들지 않는다 (풀 안에서 터지면 정리 경로가 복잡해진다)
        if playlist.segments:
            self._verify_key(playlist)

        self._space = self._whole_space(playlist.durations, len(playlist.segments))
        self._require_space("start")

        # 전체 바이트 크기는 미리 알 수 없고(total_size=None), 병합 후처리가 필요하다
        return DownloadPlan(
            items=tuple(enumerate(playlist.segments)),
            total_size=None,
            requires_postprocess=True,
        )

    def _prepare_sections(self, content: Content) -> DownloadPlan:
        """구간 다운로드의 계획 — 구간들의 세그먼트를 합친 것을 받는다 (#309).

        플레이리스트와 세그먼트의 프레임 정보는 ``content.ts_head``가 있고 그것이 이 다운로드가
        받을 플레이리스트의 것이면 그것을 쓰고, 없는 것만 여기서 받는다. 프레임 정보를 읽으려고
        받는 세그먼트는 임시 폴더에 둔다 — 전송 단계가 다시 받지 않는다. 여기서 받다가 실패하면
        다시 받지 않고 그대로 실패한다.

        프레임률은 넘겨받은 값(``TsHead.frame_rate`` — 구간을 해석한 쪽이 매니페스트의 선언값,
        없으면 잰 값으로 정한 것)이 있으면 그것이고, 없으면 첫 세그먼트에서 잰다. 매니페스트의
        선언값은 엔진까지 오지 않는다 — 구간을 해석하는 쪽이 넣어 준다.

        키는 여기서 받을 세그먼트가 있거나 전송 단계가 받을 세그먼트가 있을 때만 받는다.

        Raises:
            ValueError: 구간과 산출물 경로의 수가 다른 경우, 프레임률을 정할 수 없는 경우
            DecryptionError: 플레이리스트를 복호화할 수 없거나 키가 맞지 않는 경우
            TruncatedSegmentError: 여기서 받은 세그먼트가 온전하지 않은 경우
            TsError: 세그먼트를 해석하지 못한 경우
            SelectionError: 구간이 검증을 통과하지 못했거나, 녹화가 끊긴 자리를 넘거나,
                구간의 시각이 놓인 세그먼트를 찾지 못한 경우
        """
        if len(content.selection_paths) != len(content.selections):
            raise ValueError(
                f"구간 {len(content.selections)}개에 산출물 경로 {len(content.selection_paths)}개"
            )
        self._key = None  # 이번 실행에서 받을 것이 있을 때만 받는다
        # 이전 실행이 만든 구간 파일은 이번 실행의 것이 아니다 — 이번 실행이 실패해도 지우지 않는다
        self._made_sections.clear()
        self.cut_results.clear()
        self.cut_frames.clear()
        self.s.section_resume = None
        resume = content.section_resume
        if resume is not None and not resume.fits(content.selections, content.selection_paths):
            resume = None
        if resume is not None and resume.ts_head is None:
            # 기록에서 만든 이어받기 모델 — 해석된 객체를 기록의 임시 폴더로 다시 만든다 (#812).
            # 다시 만드는 요청이 실패해도 실패 정리가 이전 실행의 임시 폴더를 지우지 않게, 이어받는
            # 실행으로 둔 채 부른다. 쓸 수 없는 기록이면 아래에서 이어받지 않는 실행으로 돌린다
            self._resumed = True
            head = self._head_from_record(resume)
            resume = None if head is None else dataclasses.replace(resume, ts_head=head)
        if resume is not None:
            # 끝낸 구간의 파일이 지워졌거나 바뀌었으면 그 구간은 다시 만든다
            resume = resume.with_files_checked()

        # 이전 실행이 받아 둔 것(플레이리스트 · 프레임 정보 · 세그먼트)이 있으면 그것을 쓴다
        head = resume.ts_head if resume is not None else content.ts_head
        if head is not None and head.playlist_ref != playlist_ref(self.s.base_url):
            # 다른 플레이리스트(해상도)에서 받아 둔 것이다 — 쓰지 않고 지운 뒤 처음부터 받는다.
            # 어느 플레이리스트의 것인지 모르는 것(None)도 쓰지 않는다
            if head.segment_dir is not None and os.path.exists(head.segment_dir):
                shutil.rmtree(head.segment_dir)
            head = None
            resume = None  # 다른 플레이리스트에서 끝낸 구간이다 — 이어받지 않는다
            self.temp_dir = choose_temp_dir(content.selection_paths[0])
        self._done_before = resume.done if resume is not None else frozenset()
        self._resumed = resume is not None
        if head is not None and head.segment_dir is not None:
            # 구간을 해석한 쪽이 세그먼트를 받아 둔 폴더 — 엔진을 만든 뒤에 넘겨받았을 수 있다
            self.temp_dir = head.segment_dir
        else:
            # 받아 둔 세그먼트가 없다 — 임시 폴더를 비우고 여기서 받는 것을 그 폴더에 둔다.
            # 이전 실행이 남긴 파일은 쓰지 않는다 (#190)
            if os.path.exists(self.temp_dir):
                shutil.rmtree(self.temp_dir)
            if head is None:
                head = fetch_ts_head(self.s.base_url, self.temp_dir)
            else:
                head.segment_dir = self.temp_dir

        confirmed = False  # 여기서 받은 세그먼트로 키가 맞는 것을 확인했는지

        def key() -> bytes:
            if self._key is None:
                self._key = self._resolve_key(content, ts_key_uri(self.s.base_url, head))
            return self._key

        def segment_at(index: int) -> TsStreams:
            nonlocal confirmed
            found = head.segments.get(index)
            if found is None:
                # 받아 둔 복호화한 파일이 있으면 읽는다 — 키가 필요 없다 (#812)
                found = stored_segment_streams(head, index)
            if found is None:
                # 복호화 결과가 TS가 아니면 키가 틀린 것으로 보고 DecryptionError가 난다
                found = segment_streams(head, self.s.base_url, index, key())
                confirmed = True
            return found

        fps = head.frame_rate
        if fps is None:
            fps = choose_ts_frame_rate([segment_at(0)]).rate
        sections = plan_ts_sections(head.playlist, content.selections, segment_at, fps)
        # 두 구간이 같은 세그먼트를 쓰면 한 번만 받는다
        # 이전 실행이 끝낸 구간의 세그먼트는 받지 않는다
        wanted = sorted(
            {
                index
                for number, s in enumerate(sections)
                if number not in self._done_before
                for index in range(s.first_segment, s.last_segment + 1)
            }
        )
        self._wanted = wanted
        self._head = head
        self._playlist = head.playlist
        self._frame_rate = fps
        self._sections = sections
        self.s.sections_total = len(sections)
        self.s.sections_done = self.s.sections_resumed = len(self._done_before)
        self.s.sections_failed = 0
        self.width = len(str(len(head.playlist.segments)))
        self._prefetched = self._whole_stored_segments(head, wanted)
        if any(index not in self._prefetched for index in wanted):
            # 전송 단계가 받을 세그먼트가 있다 — 키를 받는다. 키가 맞는지 확인하려고 세그먼트를
            # 따로 받지 않는다. 아직 확인하지 못했으면 전송 단계가 처음 받는 세그먼트가 확인한다
            key()
            self._key_unconfirmed = not confirmed
        self.postprocess_kind = "cut"  # 구간마다 자른다 — 전체 다운로드의 remux와 구분한다
        self.s.merged_segments = 0
        self._space = self._section_space(
            head.playlist.durations,
            len(head.playlist.segments),
            wanted,
            {
                n: (s.first_segment, s.last_segment, s.last_pts - s.first_pts)
                for n, s in enumerate(sections)
                if n not in self._done_before
            },
            self._prefetched,
        )
        self._require_space("start")
        return DownloadPlan(
            items=tuple((index, head.playlist.segments[index]) for index in wanted),
            total_size=None,
            requires_postprocess=True,
            selections=tuple(content.selections),
        )

    def _head_from_record(self, resume: SectionResume) -> TsHead | None:
        """이어받기 기록으로 ``TsHead``를 다시 만든다. 쓸 수 없는 기록이면 None (#812).

        기록에는 플레이리스트 객체 · 프레임 정보가 없다. 받을 플레이리스트가 기록을 남긴 실행의
        것과 같은 주소(``playlist_ref`` — 해상도)인지 먼저 보고, 다르면 받아 둔 폴더를 지운다 —
        해석된 객체로 넘겨받았을 때와 같은 규칙이다. 같으면 플레이리스트를 다시 받아 세그먼트 수 ·
        총 길이(``playlist_fingerprint``)를 비교하고(다르면 그 폴더를 지운다), 맞으면 받아 둔 세그먼트의 폴더 · 목록 ·
        프레임률을 기록의 것으로 둔다. 프레임 정보는 계획할 때 받아 둔 파일에서 읽는다
        (``stored_segment_streams``).

        Raises:
            DecryptionError · requests.RequestException: 플레이리스트를 받지 못했거나 암호화
                정보가 맞지 않는 경우 — 처음부터 받을 때와 같은 실패다
        """
        record = resume.record
        if record is None or record.temp_dir is None or record.playlist_fingerprint is None:
            return None
        if record.playlist_ref != playlist_ref(self.s.base_url):
            # 다른 플레이리스트(해상도)에서 받아 둔 것이다. 어느 것인지 모르는 것(None)도 쓰지 않는다
            if os.path.exists(record.temp_dir):
                shutil.rmtree(record.temp_dir)
            return None
        head = fetch_ts_head(self.s.base_url, record.temp_dir)
        fingerprint = record.playlist_fingerprint
        if (len(head.playlist.segments), head.playlist.duration) != (
            fingerprint.segments,
            fingerprint.duration,
        ):
            # 다른 플레이리스트다 — 받아 둔 세그먼트가 이것의 것이 아니다. 그 폴더는 이 기록만
            # 가리키므로 지운다(이번 실행의 임시 폴더가 다른 곳일 수 있다)
            if os.path.exists(record.temp_dir):
                shutil.rmtree(record.temp_dir)
            return None
        head.stored = set(record.stored)
        head.frame_rate = None if record.frame_rate is None else Fraction(record.frame_rate)
        return head

    def _whole_stored_segments(self, head: TsHead, wanted: list[int]) -> dict[int, int]:
        """wanted 가운데 임시 폴더에 온전하게 받아 둔 세그먼트 — 인덱스 → 파일 크기.

        ``head.stored``에 적혀 있고, 파일이 있고, 전송 단계가 받은 세그먼트에 하는 것과 같은
        검사(integrity.check_ts_segment)를 통과한 것만이다. 하나라도 아니면 그 세그먼트는
        전송 단계가 다시 받는다 — 구간을 해석한 쪽이 받아 둔 파일을 믿지 않는다. 폴더에
        있어도 ``head.stored``에 없는 파일(이전 실행이 남긴 것)은 쓰지 않는다 (#190).
        """
        found = {}
        for index in wanted:
            if index not in head.stored:
                continue
            try:
                with open(self._segment_path(index), "rb") as f:
                    data = f.read()
                integrity.check_ts_segment(data)
            except (integrity.TruncatedSegmentError, OSError):
                continue
            found[index] = len(data)
        return found

    def _download_start_log_args(self) -> tuple:
        # 전체 크기·파트 크기를 미리 알 수 없다 (m3u8 경로와 동일하게 0)
        return (0, 0, self.s.total_ranges, self.s.adjust_threads)

    def _prepare_output(self) -> None:
        """임시 폴더를 재생성한다 (TS 경로에는 초기화 세그먼트가 없다).

        구간 다운로드는 폴더를 통째로 지우지 않는다 — 구간을 정하면서 받아 둔 세그먼트가
        들어 있다(_prepare_section_output, #309).
        """
        if self._sections:
            self._prepare_section_output()
            return
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)
        os.makedirs(self.temp_dir)

    def _prepare_section_output(self) -> None:
        """구간 다운로드의 임시 폴더를 준비한다 — 온전하게 받아 둔 구간의 세그먼트만 남긴다.

        남기는 것은 이 다운로드의 구간에 쓰이고 온전한 것으로 확인된 세그먼트(_prefetched)뿐이다.
        그 밖의 것은 지운다 — 구간에 쓰이지 않는데 받아 둔 세그먼트(시각 축과 프레임률을 재려고
        받은 첫 · 마지막 세그먼트), 온전하지 않은 것, 이전 실행이 남긴 것. 지운 세그먼트 가운데
        구간에 쓰이는 것은 전송 단계가 다시 받는다.
        """
        os.makedirs(self.temp_dir, exist_ok=True)
        kept = {os.path.basename(self._segment_path(index)) for index in self._prefetched}
        for name in os.listdir(self.temp_dir):
            if name not in kept:
                stale = os.path.join(self.temp_dir, name)
                shutil.rmtree(stale) if os.path.isdir(stale) else os.remove(stale)

    def _log_item_start(self, part_num: int, item) -> None:
        _index, segment = item
        self.logger.log_m3u8_thread_start(part_num, segment)

    def _download_item(self, item, part_num: int) -> int:
        index, segment = item
        if index in self._prefetched:
            # 구간을 정하면서 이미 온전하게 받아 둔 세그먼트 — 다시 받지 않는다 (#309)
            self._complete_reused(part_num, self._prefetched[index])
            return part_num
        return self._download_segment(
            index=index, segment=segment, part_num=part_num, total_ranges=self.s.total_ranges
        )

    def _cleanup_partial(self) -> None:
        """실패·중단 시 임시 폴더와 이번 실행이 만든 파일을 지운다.

        구간 다운로드는 output_path에 쓰지 않는다 — 그 자리의 파일은 이 실행이 만든 것이
        아니므로(같은 영상의 전체 다운로드일 수 있다) 지우지 않고, 이번에 만든 구간 파일만
        지운다 (#309). 이전 실행을 이어받은 실행(Content.section_resume)은 임시
        폴더도 지우지 않는다 — 이전 실행의 구간 파일과 받아 둔 세그먼트가 남는다.

        전체 다운로드의 산출물은 후처리(remux)가 처음 쓴다 — 그 전(준비 · 전송)에 끝났으면
        output_path를 지우지 않는다. 그 자리의 파일은 이 실행의 것이 아니다 (#412).
        """
        if not self._resumed and os.path.exists(self.temp_dir):
            # 이전 실행을 이어받은 실행은 임시 폴더를 남긴다 — 받아 둔 세그먼트는 이전 실행의
            # 것이다. 이번 실행이 만든 구간 파일만 지운다
            shutil.rmtree(self.temp_dir)
        if self.s.content.selections:
            made = self._made_sections
        else:
            made = [self.s.output_path] if self._remux_started else []
        for path in made:
            if os.path.exists(path):
                os.remove(path)
        self._made_sections.clear()

    def _cleanup_after_run(self) -> None:
        """임시 폴더 삭제 (병합 후에는 빈 폴더만 남는다).

        이전 실행을 이어받은 실행이 중단됐으면 지우지 않는다 — 받아 둔 세그먼트는 이전 실행의
        것이고, 다음 실행이 다시 쓴다 (#309).
        """
        if self._resumed and self.state == DownloadState.WAITING:
            return
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def _progress_total_size(self) -> int | None:
        # 전체 바이트 크기를 미리 알 수 없다 — 세그먼트 수 기반 계산은 어댑터가 한다
        return None

    # ============ 키 취득 ============

    def _resolve_key(self, content: Content, key_uri: str) -> bytes:
        """주입된 리졸버로 복호화 키를 취득한다 (쿠키가 필요해 앱 계층이 수행).

        Raises:
            DecryptionError: 리졸버 미주입이거나 키 길이가 AES-128이 아닌 경우
        """
        if self._key_resolver is None:
            raise DecryptionError("암호화 VOD 다운로드에는 key_resolver 주입이 필요하다")
        key = self._key_resolver(content, key_uri)
        if len(key) != 16:
            # 값은 싣지 않고 길이만 보고한다
            raise DecryptionError(f"AES-128 키 길이가 올바르지 않다 (길이: {len(key)})")
        return key

    def _verify_key(self, playlist) -> None:
        """첫 세그먼트를 받아 복호화 결과가 MPEG-TS인지 확인한다 (prepare 단계).

        키가 틀리면 출력이 난수라 이 검사를 통과할 수 없다. 실행 전에 확인해
        잘못된 결과 파일을 만들지 않는 것이 목적이다. 전체 다운로드만 쓴다 — 구간
        다운로드는 확인하려고 세그먼트를 따로 받지 않는다(#309).

        Raises:
            DecryptionError: 복호화 결과가 유효한 미디어가 아닌 경우
        """
        url = urljoin(self.s.base_url, playlist.segments[0])
        response = get_thread_session().get(url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        plain = decrypt_segment(response.content, self._key, self._segment_iv(0))
        if not looks_like_ts(plain):
            raise DecryptionError("복호화 결과가 MPEG-TS가 아니다 — 키 또는 IV 규칙이 맞지 않는다")

    def _segment_iv(self, index: int) -> bytes:
        """세그먼트의 IV — 명시 IV가 있으면 그 값, 없으면 미디어 시퀀스 번호."""
        return segment_iv(self._playlist, index)

    # ============ 후처리: 순서 보장 병합 ============

    def postprocess(self) -> None:
        """복호화 세그먼트들을 순서 그대로 ffmpeg stdin에 흘려 mp4로 재포장한다 (#88·#92).

        바이트 연결만으로는 MPEG-TS 스트림이 .mp4 이름으로 저장되는 컨테이너
        불일치에 더해, 라이브 원본 타임라인(시작 오프셋≠0)과 전역 인덱스
        부재가 그대로다 — m3u8(fMP4) 경로와 같은 제약이라 같은 처리를 한다.
        #92부터 중간 병합 파일 없이 단일 패스로 재포장하며, 실패 시 폴백
        없이 명확히 실패한다. 넘긴 세그먼트는 곧바로 지운다 (규칙은 base의
        _remux_streamed 참조).

        구간 다운로드는 재포장하지 않고 구간마다 잘라 파일로 만든다 (#309).
        """
        self._on_merge_start()
        if self._sections:
            self._cut_sections()
            return
        segment_files = self._list_segment_files((".ts",))
        # 복호화한 세그먼트는 MPEG-TS다 — mpegts demuxer로만 연다 (#600)
        self._remux_streamed([os.path.join(self.temp_dir, f) for f in segment_files], "mpegts")

    # ============ 구간 다운로드의 후처리 (#309) ============

    def _reusable_item_count(self) -> int:
        # 구간을 정하며 온전한 것으로 확인한 세그먼트는 받지 않고 다시 쓴다 (_download_segment)
        return len(self._prefetched)

    def _segment_path(self, index: int) -> str:
        """임시 폴더 안 index번째 세그먼트의 경로 — _download_segment가 쓰는 이름과 같다."""
        name = ts_segment_file_name(len(self._playlist.segments), index)
        return os.path.join(self.temp_dir, name)

    def _cut_sections(self) -> None:
        """구간마다 받은 세그먼트에서 구간 파일을 쓴다 — 넘긴 세그먼트는 곧바로 지운다 (core/sections/ts_cut.py).

        규칙은 fMP4 구간(M3U8Downloader._cut_sections)과 같다. 긴 구간부터 만든다 — 세그먼트를
        가장 많이 쥔 구간이 먼저 디스크를 비운다. 구간 파일로 넘긴 세그먼트는 남은 구간이 쓰지
        않으면 그 자리에서 지우고, 경계 조각으로만 읽힌 세그먼트는 그 구간이 만들어진 뒤에
        지운다. 만들지 못한 구간이 쓰는 세그먼트는 그 구간이 넘긴 것 말고는 지우지 않는다 —
        다음 실행이 쓴다.

        만들지 못한 구간이 있어도 나머지 구간을 끝까지 만들고, 그 뒤에 PostprocessError로
        끝낸다 — 임시 폴더(남은 세그먼트)와 만든 구간 파일은 남는다. 구간마다의 결과는 공유
        데이터의 sections_done · sections_failed에 센다. 중단 · 일시정지는 구간 사이에서,
        그리고 컷이 도는 동안(세그먼트를 넘기는 사이 · 도는 ffmpeg)에 따른다.

        이전 실행이 끝낸 구간(Content.section_resume)은 만들지 않는다. 만들지 못한 구간이
        있으면 끝낸 구간과 남아 있는 세그먼트를 공유 데이터의 section_resume에 남긴다 — 다음
        실행은 없는 세그먼트만 다시 받는다.

        프레임 정보는 구간을 정할 때 읽어 둔 것을 쓰고, 전송 단계가 받은 세그먼트는 그 파일을
        읽는다(읽은 것은 들고 있는다 — 파일은 지워질 수 있다). 넘겨받은 ``TsHead``에는 적지
        않는다 — 그 객체에 쓰는 일은 prepare에서 끝난다.
        """
        head = self._head
        paths = self.s.content.selection_paths
        read: dict[int, TsStreams] = {}  # 전송 단계가 받은 세그먼트를 여기서 읽은 것

        def segment_at(index: int) -> TsStreams:
            found = head.segments.get(index)
            if found is None:
                found = read.get(index)
            if found is None:
                path = self._segment_path(index)
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                except OSError as e:
                    # 그 구간만 실패한다 — 글에는 파일 이름만, 경로는 경고 로그에 (#640)
                    raise io_failure("받은 세그먼트를 읽지 못했다", path, e, logger) from e
                found = read[index] = parse_ts(data)
            return found

        source = TsSectionSource(head.playlist, segment_at, self._frame_rate)
        failures: list[Exception] = []
        done = set(self._done_before)
        todo = [n for n in range(len(self._sections)) if n not in self._done_before]
        lengths = {n: self._sections[n].last_pts - self._sections[n].first_pts for n in todo}
        progress = self._track_cuts({n + 1: lengths[n] for n in todo})
        # 세그먼트마다 그것을 쓰는, 아직 만들어지지 않은 구간의 수
        uses = Counter(
            index
            for n in todo
            for index in range(self._sections[n].first_segment, self._sections[n].last_segment + 1)
        )
        finished: dict[int, tuple[CutResult, CutFrames]] = {}
        for turn, position in enumerate(base_module.cut_order(lengths), start=1):
            number = position + 1  # 구간 번호(1부터 — 구간 목록의 순서)
            section, output_path = self._sections[position], paths[position]
            if self.state == DownloadState.PAUSED:
                self.s._pause_event.wait()
            if self.state == DownloadState.WAITING:
                return  # 정리(임시 폴더·만든 구간 파일 삭제)는 run()의 중단 경로가 한다
            indexes = range(section.first_segment, section.last_segment + 1)
            stages: list[tuple[str, float]] = []

            def drop_fed(place: int, first: int = section.first_segment) -> None:
                # 구간 파일로 다 넘어간 세그먼트 — 다른 구간이 쓰지 않으면 더 읽을 일이 없다
                if uses[first + place] == 1:
                    base_module._remove_fed_segment(self._segment_path(first + place))

            # 앞 구간이 읽어 둔 세그먼트는 다시 읽지 않는다 — 읽기 몫과 그 안의 진행은 새로 읽을
            # 것만으로 센다
            fresh = {i for i in indexes if head.segments.get(i) is None and i not in read}
            on_read, on_cut = self._cut_reporters(
                progress.section(number), len(fresh), len(indexes)
            )
            read_seconds = 0.0
            self._begin_cut_reading()  # 컷의 read 단계가 끝나면 내려간다(_cut_stage_recorder)
            try:
                # 프레임 정보는 세그먼트를 하나씩 통째로 읽어 뽑는다 — 세그먼트 수에 비례해 걸린다
                # (400개에 몇 초). 세그먼트마다 중단 · 일시정지를 따르고 읽은 비율을 알린다
                read_began = tm.perf_counter()
                streams = []
                fresh_read = 0
                for index in indexes:
                    # 일시정지한 시간은 읽은 시간이 아니다
                    read_seconds -= self._wait_while_paused()
                    if self.state == DownloadState.WAITING:
                        self._end_cut_reading()
                        return  # 정리는 run()의 중단 경로가 한다
                    streams.append(segment_at(index))
                    if index in fresh:
                        fresh_read += 1
                        on_read(fresh_read / len(fresh))
                ts_frames = source.frames_of(
                    section.first_segment, section.last_segment, section.origin
                )
                read_seconds += tm.perf_counter() - read_began
                result, frames = cut_ts_section(
                    os.path.join(self.temp_dir, f"section_{number}"),
                    streams,
                    ts_frames,
                    [self._segment_path(index) for index in indexes],
                    output_path,
                    section.first_pts,
                    section.last_pts,
                    on_fed=drop_fed,
                    inspect=self._inspect_cuts,
                    on_stage=self._cut_stage_recorder(stages, lambda: read_seconds),
                    on_progress=on_cut,
                    should_stop=self._stop_requested,
                    should_pause=self._pause_requested,
                )
            except CutCancelled:
                self._end_cut_reading()
                return  # 컷이 도는 동안 중단됐다 — 정리는 run()의 중단 경로가 한다
            except (CutError, TsError) as e:
                # 이 구간은 만들지 못했다 — 나머지 구간은 끝까지 만든다
                self.logger.log_error("Cut failed — remaining segments preserved for retry", e)
                failures.append(e)
                self.s.sections_failed += 1
            else:
                finished[position] = (result, frames)
                # 판정이 구간 목록의 순서로 읽는다 — 만든 순서가 아니다
                self.cut_results[:] = [finished[n][0] for n in sorted(finished)]
                self.cut_frames[:] = [finished[n][1] for n in sorted(finished)]
                self._made_sections.append(output_path)
                self.s.sections_done += 1
                done.add(position)
                for index in indexes:
                    uses[index] -= 1
                    if not uses[index]:  # 경계 조각으로만 읽힌 것까지 — 이제 쓰는 구간이 없다
                        base_module._remove_fed_segment(self._segment_path(index))
            self._end_cut_reading()  # 읽다가 실패한 구간에서도 준비 중 표시가 남지 않게
            self._log_segment_section_frames(number, section, finished.get(position))
            self._log_cut_stages(number, stages)
            # 병합 진행(세그먼트 수 기반)을 구간 수에 비례해 올린다 — 어댑터의 분모는
            # 받은 세그먼트 수다(TS 경로에는 초기화 세그먼트가 없다)
            self.s.merged_segments = (
                self.s.max_threads * (len(self._done_before) + turn) // len(self._sections)
            )
            progress.finish(number)
            self._on_progress(
                ProgressEvent(
                    downloaded_size=self.s.total_downloaded_size,
                    total_size=self._progress_total_size(),
                    speed=0.0,
                    active_threads=0,
                )
            )
        # 지금 있는 구간 파일 크기의 합 — 이전 실행이 끝낸 구간의 것도 센다. 완료 카드가 적는다
        self.s.sections_output_size = sum(
            os.path.getsize(paths[number])
            for number in sorted(done)
            if os.path.exists(paths[number])
        )
        if failures:
            kept = {
                index
                for index in set(head.stored) | set(self._wanted)
                if os.path.exists(self._segment_path(index))
            }
            self.s.section_resume = SectionResume(
                selections=tuple(self.s.content.selections),
                paths=tuple(paths),
                done=frozenset(done),
                done_sizes=SectionResume.sizes_of(paths, done),
                # 넘겨받은 것에 적지 않고 새로 만든다. 남아 있는 세그먼트만 적는다 — 구간
                # 파일로 넘긴 것은 지워졌다. 다음 실행은 쓰기 전에 파일마다 다시 확인한다.
                # 키는 들어 있지 않다
                ts_head=dataclasses.replace(head, segment_dir=self.temp_dir, stored=kept),
            )
            raise PostprocessError(
                f"후처리(cut) 실패: 구간 {len(failures)}개 — {failures[0]}"
            ) from failures[0]

    def _postprocess_output_size(self) -> int:
        """후처리 종료 로그에 남길 크기 — 구간 다운로드는 구간 파일 크기의 합."""
        if self._sections:
            return sum(os.path.getsize(path) for path in self._made_sections)
        return super()._postprocess_output_size()

    # ============ 다운로드 동작 ============

    def _download_segment(self, index: int, segment: str, part_num: int, total_ranges: int) -> int:
        """개별 세그먼트를 받아 복호화해 임시 파일로 저장한다 (재시도 포함).

        저속 재시도·일시정지·중단 판정 규칙은 m3u8 경로와 동일하다. 차이는
        세그먼트 전체를 메모리에 모은 뒤 CBC 복호화해서 쓴다는 점이다 —
        CBC는 앞 블록에 의존하므로 스트리밍 중 부분 기록을 할 수 없다.
        """
        downloaded_size = 0
        segment_url = urljoin(self.s.base_url, segment)
        while not self.state == DownloadState.WAITING:
            try:
                # 스레드로컬 세션으로 같은 워커의 세그먼트 요청 간 연결을 재사용한다 (#31)
                response = get_thread_session().get(
                    segment_url, stream=True, timeout=REQUEST_TIMEOUT
                )
                response.raise_for_status()
                part_start_time = self._now()
                slow_watch = self._watch_slow(
                    part_num,
                    integrity.declared_length(getattr(response, "headers", None)),
                    item=(index, segment),
                )

                buffer = bytearray()
                for chunk in read_body(response):
                    if self.state == DownloadState.WAITING:
                        return part_num
                    # 일시정지한 시간은 이 파트의 속도 판정에서 뺀다 — 재개 직후 느린 속도로 끊기지 않게
                    part_start_time += self._wait_while_paused()

                    if chunk:
                        buffer.extend(chunk)
                        downloaded_size += len(chunk)
                        elapsed = self._now() - part_start_time

                        if elapsed > 0:
                            speed_kb_s = downloaded_size / elapsed / 1024
                            self._check_speed_and_update_progress(
                                part_num, downloaded_size, total_ranges, speed_kb_s
                            )
                            if slow_watch.is_slow(elapsed, downloaded_size):
                                # 속도가 너무 느리면 스레드 재시작
                                with self.lock:
                                    self._requeue_slow((index, segment), part_num)
                                self._abandon_response(part_num, response)
                                return part_num

                # 받은 세그먼트가 온전한지 확인하고 복호화한다 (#321) — 잘린 본문이 200과
                # 맞는 Content-Length로 올 수 있다. 블록 중간에서 잘린 암호문은 복호화가
                # 키 문제로 보고 전체를 실패시키므로 복호화 전에 걸러 다시 받고, 블록
                # 경계에서 잘린 암호문은 복호화를 통과하므로 복호화한 TS로 확인한다.
                # 확인하는 순서는 구간 해석과 같은 함수에 있다(open_ts_segment, #309).
                # 온전하지 않으면(TruncatedSegmentError) 아래 except가 일시 오류로 다시 받게 한다.
                # 구간 다운로드에서 키를 아직 확인하지 못했으면 이 세그먼트가 그 확인이다 —
                # 복호화 결과가 TS로 보이지 않으면 다시 받지 않고 DecryptionError로 끝낸다
                try:
                    plain = open_ts_segment(
                        bytes(buffer),
                        getattr(response, "headers", None),
                        self._key,
                        self._segment_iv(index),
                        key_check=self._key_unconfirmed,
                    )
                except (ValueError, DecryptionError) as e:
                    # 복호화 실패는 재시도해도 낫지 않는다(키·정렬 문제). 재큐잉하면
                    # 무한 루프가 되고, 그대로 전파하면 future_dict가 정리되지 않아
                    # 실행 루프가 끝나지 않는다 — 다운로드 전체를 중단시킨다.
                    # 알리는 것은 한 번이다 — 키가 틀리면 동시에 받던 작업자가 모두 여기로 온다
                    with self.lock:
                        first = not self._decrypt_failed
                        self._decrypt_failed = True
                    if first:
                        self._fail_fatally(e, "Segment decryption failed")
                    return part_num
                self._key_unconfirmed = False

                temp_file = os.path.join(self.temp_dir, f"{index:0{self.width}d}.ts")
                with open(temp_file, "wb") as f:
                    f.write(plain)
                self._note_received(index, len(plain))

                # 성공적으로 마무리된 경우
                with self.lock:
                    self.s.completed_threads += 1
                    self.s.completed_progress += downloaded_size
                    self.s.threads_progress[part_num] = 0
                self.logger.log_thread_complete(part_num, downloaded_size)
                return part_num

            except (
                requests.RequestException,
                requests.Timeout,
                integrity.TruncatedSegmentError,
            ) as e:
                with self.lock:
                    requeue = self._requeue_failed((index, segment), part_num, e)
                # 로그 · 실패 통지는 락을 놓은 뒤에 한다 (#329)
                self._settle_requeue(requeue, f"Part {part_num} download failed", e)
                return part_num
