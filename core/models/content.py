"""컨텐츠 도메인 모델 — 메타데이터 데이터클래스와 컨텐츠 타입 (#61, SPEC §4.1).

서브클래스 없는 단일 데이터클래스로 정의한다 — 타입 간 차이는 도메인 행동이
아니라 전달 방식이므로, 타입별 분기는 다운로더가 담당한다.
ERROR는 컨텐츠 타입이 아니다 — 파싱·조회 실패는 예외로 다루고, 실패를 가짜
Content로 만들지 않는다.
"""

from dataclasses import dataclass, field
from enum import Enum
from uuid import uuid4

from core.media.fmp4_index import Fmp4Head
from core.media.mp4_index import Mp4Head, PendingMp4Head
from core.models.engine_wire import FileRef, ResumeRecord
from core.models.plan import TimeRange
from core.models.section_resume import SectionResume
from core.media.ts_index import TsHead


class ContentType(Enum):
    """컨텐츠 타입 (SPEC §4.1). 값은 현행 코드가 쓰는 문자열과 동일하다."""

    CHZZK_VIDEO = "video"
    CHZZK_VIDEO_M3U8 = "m3u8"
    # AES(SEA) 암호화 VOD — HLS(MPEG-TS) 세그먼트 + AES-128-CBC 복호화 (#57).
    # m3u8(라이브 다시보기)과는 컨테이너·초기화 세그먼트 유무가 달라 별도 타입이다
    CHZZK_VIDEO_HLS_AES = "hls_aes"
    CHZZK_CLIP = "clip"
    CHZZK_LIVE = "live"


@dataclass(frozen=True)
class StreamKey:
    """마스터 플레이리스트의 변형 하나를 다시 찾는 값 (#318).

    목록에서 고른 변형의 정체다. 변형의 주소는 만료될 수 있어 싣지 않는다 — 다운로드를
    시작할 때 마스터 플레이리스트를 다시 받아 이 값으로 같은 변형을 찾는다.
    """

    width: int  # RESOLUTION의 가로 픽셀
    height: int  # RESOLUTION의 세로 픽셀
    frame_rate: float | None  # FRAME-RATE. 선언이 없으면 None
    bandwidth: int | None  # BANDWIDTH(bps). 선언이 없으면 None
    # AVERAGE-BANDWIDTH(bps) — 평균 비트레이트. 선언이 없으면 None이다. 받을 양을 어림하는 데만
    # 쓴다(BANDWIDTH는 최대값이라 어림이 크게 나온다). 변형을 다시 찾는 데는 쓰지 않는다
    average_bandwidth: int | None = None


@dataclass
class Content:
    """컨텐츠 메타데이터 (SPEC §4.1). 서브클래스 없는 단일 데이터클래스.

    필드는 현행 코드가 실제로 사용하는 것만 둔다. created_at·completed_at 등
    SPEC의 미사용 필드는 실제 소비처가 생길 때 추가한다.
    """

    content_type: ContentType
    url: str
    id: str = field(default_factory=lambda: uuid4().hex)
    download_path: str = ""
    output_path: str = ""
    channel_name: str | None = None
    title: str | None = None
    resolution: int | None = None
    # 재생·암호화 관련 필드
    base_url: str | None = None
    video_id: str | None = None
    in_key: str | None = None
    encryption_type: str | None = None
    live_rewind_playback_json: str | None = None
    # 받을 구간 목록 (#309). 빈 튜플 = 전체 다운로드(기존 동작). 순서가 구간 번호다
    selections: tuple[TimeRange, ...] = ()
    # 구간마다의 산출물 경로 — selections와 같은 순서·같은 길이. 다운로드를 시작하는 쪽이
    # core.utils.paths.build_section_output_paths로 배정한다(엔진 호스트를 거치면 앱이 후보를
    # 만들고 호스트가 예약한다, #818). 구간이 있으면 output_path는 쓰지 않는다
    selection_paths: tuple[str, ...] = ()
    # 구간을 정하면서 이미 받은 moov (core.media.mp4.fetch_mp4_head의 결과). 넘기면 엔진이
    # moov를 다시 받지 않는다. base_url의 파일에서 읽은 것이어야 한다. None이면 엔진이 받는다
    mp4_head: Mp4Head | None = None
    # 구간을 정하면서 이미 받았지만 아직 해석하지 않은 moov(core.media.mp4.pending_mp4_head의
    # 결과). 넘기면 엔진이 다시 받지 않는다 — 해석은 한 번만 돈다(다른 쪽이 해석하는 중이면
    # 엔진이 기다려 그 색인을 쓴다). mp4_head가 있으면 그것을 쓴다
    mp4_pending: PendingMp4Head | None = None
    # 구간을 정하면서 받은 moov를 쓴 파일(원본의 0부터 moov 끝까지, #818). 엔진 프로세스에는 객체를
    # 넘길 수 없어 앱 대리가 이 파일을 쓰고 호스트가 여기에 옮긴다. 엔진이 읽어 해석하고, 없거나
    # 크기가 다르면 새로 받는다. mp4_head · mp4_pending이 있으면 그것을 쓴다
    moov_file: FileRef | None = None
    # 구간을 정하면서 이미 받은 플레이리스트·초기화 세그먼트·moof
    # (core.sections.hls_fmp4.fetch_fmp4_head의 결과). 넘기면 엔진이 다시 받지 않는다.
    # 인코딩 전 다시보기(m3u8)에 쓴다. None이면 엔진이 받는다
    fmp4_head: Fmp4Head | None = None
    # 구간을 정하면서 이미 받은 플레이리스트·세그먼트의 프레임 정보
    # (core.sections.hls_ts.fetch_ts_head의 결과). 넘기면 엔진이 받아 둔 세그먼트를 다시 받지
    # 않는다. 암호화 VOD(hls_aes)에 쓴다. 복호화 키는 들어 있지 않다 — 엔진이 다시 받는다.
    # None이면 엔진이 받는다
    ts_head: TsHead | None = None
    # 이전 실행이 끝낸 구간과 받아 둔 데이터 (#309). 넘기면 엔진이 끝나지 않은 구간만 다시
    # 처리하고, 받아 둔 데이터가 온전하면 다시 받지 않는다. 구간 목록이 다르거나 끝낸 구간의
    # 경로가 다르면 쓰지 않는다. None이면 모든 구간을 처음부터 처리한다
    section_resume: SectionResume | None = None
    # 구간 없는 다운로드를 멈추며 남긴 기록 (#190). 넘기면 엔진이 기록이 가리키는 받던 파일을 다시
    # 열어 나머지 세그먼트만 받는다. 쓸 수 없는 기록이면 처음부터 받는다. None이면 처음부터 받는다
    whole_resume: ResumeRecord | None = None
    # 인코딩 전 다시보기에서 고른 변형의 정체 (#318). 없으면 해상도로 찾는다
    stream: StreamKey | None = None


@dataclass(frozen=True)
class VideoInfo:
    """get_video_info의 결과 객체 (#61).

    기존 8-tuple 반환을 대체한다 — tuple은 항목이 늘어날 때마다 모든 호출부가
    위치 기반으로 깨질 위험이 있고 필드 의미가 코드에 드러나지 않는다.
    필드의 값·의미는 기존 tuple 항목과 1:1 대응한다.
    """

    video_id: str | None
    in_key: str | None
    adult: bool | None
    vod_status: str | None
    live_rewind_playback_json: str | None
    membership_benefit_type: str | None
    encryption_type: str | None
    metadata: dict
