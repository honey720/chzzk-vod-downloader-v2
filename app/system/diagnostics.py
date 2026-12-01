"""제보에 붙일 진단 글 — 앱 · OS · Qt · ffmpeg 버전만 담는다 (#649).

쿠키 · 경로 · 영상 제목 · 컴퓨터 이름은 담지 않는다. 글은 어느 화면 언어에서나 같은 영어다 — 제보를 읽는 쪽이 값을
찾기 쉽게.
"""

import PySide6
from PySide6.QtCore import QSysInfo, qVersion

import config.config as config
from core.utils.ffmpeg import ffmpeg_version

UNKNOWN = "unknown"  # 값을 얻지 못한 자리에 적는 글


def diagnostics_text() -> str:
    """진단 글 네 줄을 돌려준다.

    ffmpeg를 한 번 실행한다(최대 `ffmpeg.VERSION_TIMEOUT`초) — 얻지 못하면 그 줄은 `unknown`이다.
    """
    system = f"{QSysInfo.prettyProductName()} ({QSysInfo.currentCpuArchitecture()})"
    return "\n".join(
        (
            f"App: {config.get_app_version()}",
            f"OS: {system}",
            f"Qt: {qVersion()} (PySide6 {PySide6.__version__})",
            f"ffmpeg: {ffmpeg_version() or UNKNOWN}",
        )
    )
