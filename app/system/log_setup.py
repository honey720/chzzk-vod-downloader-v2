"""공통 logging 설정 진입점 — 구현은 core/utils/logging_setup.py로 이주 (#62, 원본 #30).

로그 저장 위치(앱 데이터 폴더의 logs/)는 app 영역 지식이므로 core에 두지 않고 여기서 주입한다.
기존 호출부(CVDv2.py, scripts/headless_download.py)의 import 경로와 시그니처는 그대로다.
"""

import logging

from app.system import settings
from core.utils import logging_setup as _logging_setup


def setup_logging(log_level: int = logging.DEBUG) -> None:
    """루트 로거 설정을 core 구현에 위임한다.

    로그 파일 위치는 기존 규칙(앱 데이터 폴더의 logs/, `settings.logs_dir`)을 그대로 따른다.

    Args:
        log_level: 루트 로거에 적용할 로깅 레벨 (기본값: DEBUG)
    """
    _logging_setup.setup_logging(settings.logs_dir(), log_level)
    # 데이터 폴더를 정한 일(standalone 대체 · 설정 복사)은 로그 파일이 생긴 뒤에야 남길 수 있다 (#721)
    settings.log_data_dir_notes()


def apply_verbose(verbose: bool) -> None:
    """상세 로그 설정을 루트 로거 레벨에 건다 — 켬이면 DEBUG, 끔이면 INFO (#649).

    시작할 때 설정을 연 뒤, 설정 창에서 저장 · 초기화한 뒤에 부른다. 다운로드 로그 파일은 자기 레벨이 있어
    바뀌지 않는다.
    """
    logging.getLogger().setLevel(logging.DEBUG if verbose else logging.INFO)
