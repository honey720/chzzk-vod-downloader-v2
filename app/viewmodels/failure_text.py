"""실패 키를 카드에 적을 번역 문구로 바꾼다 (#134 · #245 · #228).

카드의 실패 까닭은 키로 저장하고 문구는 보일 때 만든다 — 화면 언어를 바꾼 뒤 되살린 카드도 지금 언어로 보인다.
키는 엔진 쪽 판정(`core/services/failure_keys.py`) · 조회(`core/chzzk/metadata_service.py`) · 이 모듈의 상수에서
온다. 번역 컨텍스트는 문구가 원래 있던 클래스 이름 그대로다 — 번역 파일의 항목이 바뀌지 않는다.
"""

from PySide6.QtCore import QCoreApplication

OUTSIDE_VIDEO = "Section outside the video"  # 받을 수 없어 뺀 구간이 있다
INVALID_PATH = "Invalid file path"  # 저장 폴더가 없다
SAVE_FAILED = "Failed to save file"  # 저장 폴더에 쓸 수 없다
RESOLUTION_GONE = "Stream for the selected resolution not found"  # 고른 해상도가 목록에 없다


def failure_text(key: str | None) -> str:
    """실패 키의 번역 문구를 돌려준다. 키가 None이거나 표에 없으면 빈 글이다.

    lupdate가 `-no-obsolete`로 .ts를 다시 만들므로 원문은 반드시 리터럴로 적는다.
    """
    # 문구 규약(#245): **첫 줄 = 핵심 한 줄(무엇을 해야 하는지 포함) /
    # 둘째 줄 = 상세.** 카드는 첫 줄만 3행에 올리고 전문을 툴팁으로 준다 —
    # 실패 사유는 마우스를 올려야 보이면 안 된다. 첫 줄 길이 상한은 언어별
    # (en ≤ 60자, ko ≤ 40자 — 640px 실측, tests/app/gui/test_card_state_matrix.py).
    # 왼쪽 키(매핑 키)는 내부 식별자라 그대로 두고 표시 문자열만 바꿨다.
    translated = {
        "Engine stopped": QCoreApplication.translate(
            "DownloadViewModel",
            "Download engine stopped · press retry\n"
            "The download engine stopped unexpectedly. It starts again when you retry.",
        ),
        "Postprocessing failed - ffmpeg not found": QCoreApplication.translate(
            "DownloadViewModel",
            "ffmpeg not found · check the installation\n"
            "Postprocessing failed: the ffmpeg executable could not be found.",
        ),
        "Postprocessing failed - invalid segments": QCoreApplication.translate(
            "DownloadViewModel",
            "Segments are corrupted · download the video again\n"
            "Postprocessing failed: the downloaded segments look corrupted. "
            "Please download the video again.",
        ),
        "Decryption failed": QCoreApplication.translate(
            "DownloadViewModel",
            "Decryption failed · check your cookies\n"
            "The video could not be decrypted. Check the cookies in Settings and try again.",
        ),
        "Content is protected by DRM": QCoreApplication.translate(
            "DownloadViewModel",
            "DRM-protected video · it can't be downloaded\n"
            "This video is protected by DRM. The app does not support DRM-protected videos.",
        ),
        "Viewing permission required": QCoreApplication.translate(
            "DownloadViewModel",
            "Viewing permission required · add cookies in Settings\n"
            "This video requires viewing permission. Register the cookies of an account "
            "that can watch it in Settings.",
        ),
        "Video not found": QCoreApplication.translate(
            "DownloadViewModel",
            "Video not found · check the URL\nThe video could not be found. Check the address.",
        ),
        "Network connection error": QCoreApplication.translate(
            "DownloadViewModel",
            "Network connection error · check your connection\n"
            "A network error occurred while downloading. Check your connection and try again.",
        ),
        "Network connection lost": QCoreApplication.translate(
            "DownloadViewModel",
            "Network connection lost · check it and try again\n"
            "Nothing arrived for a while because the network connection was lost. "
            "Check your connection and try again.",
        ),
        "Failed to save file": QCoreApplication.translate(
            "DownloadViewModel",
            "Failed to save file · check the path and disk space\n"
            "The file could not be saved. Check the download path and free disk space.",
        ),
        "Stream for the selected resolution not found": QCoreApplication.translate(
            "DownloadViewModel",
            "Stream not found · pick another resolution\n"
            "The stream for the selected resolution could not be found. "
            "Try another resolution.",
        ),
        "Section cut failed": QCoreApplication.translate(
            "DownloadViewModel",
            "Could not cut the section · press retry\n"
            "Cutting the section failed. Retry processes only the failed sections.",
        ),
        "Not enough disk space": QCoreApplication.translate(
            "DownloadViewModel",
            "Not enough disk space · free up space or pick another folder\n"
            "The download folder does not have enough free space for the section files.",
        ),
        "File too large for a FAT32 drive": QCoreApplication.translate(
            "DownloadViewModel",
            "FAT32 drive can't hold files over 4 GB · pick another folder\n"
            "This drive (FAT32) cannot store a file larger than 4 GB. Pick another folder, "
            "or format the drive as exFAT or NTFS.",
        ),
        "Not enough disk space for the download": QCoreApplication.translate(
            "DownloadViewModel",
            "Not enough disk space · free up space or pick another folder\n"
            "The download folder or the temporary folder does not have enough free space "
            "for the download.",
        ),
        "Segment was received truncated": QCoreApplication.translate(
            "DownloadViewModel",
            "Video data arrived corrupted · try again later\n"
            "Part of the video kept arriving incomplete from the server. "
            "Try again later.",
        ),
        OUTSIDE_VIDEO: QCoreApplication.translate(
            "DownloadViewModel",
            "Section is outside the video · edit the sections\n"
            "Sections that start after the end of this resolution were skipped. "
            "Edit the sections or pick another resolution.",
        ),
        # 다운로드를 시작하기 전의 저장 위치 검사(`ContentViewModel.downloadItem`)
        INVALID_PATH: QCoreApplication.translate("ContentViewModel", "Invalid file path"),
        # 되살린 카드의 재조회 — 등록할 때와 같은 문구다. 위에 있는 키는 위 문구를 쓴다
        "Invalid VOD URL": QCoreApplication.translate("FetchJob", "Invalid VOD URL"),
        "Invalid cookies value": QCoreApplication.translate("FetchJob", "Invalid cookies value"),
        "Encrypted content is not supported": QCoreApplication.translate(
            "FetchJob", "Encrypted content is not supported"
        ),
        "Channel membership required": QCoreApplication.translate(
            "FetchJob", "Channel membership required"
        ),
        "Unencoded Video(.m3u8)": QCoreApplication.translate("FetchJob", "Unencoded Video(.m3u8)"),
        "Failed to get DASH manifest": QCoreApplication.translate(
            "FetchJob", "Failed to get DASH manifest"
        ),
        "Server response is slow": QCoreApplication.translate(
            "FetchJob", "Server response is slow"
        ),
        "Failed to fetch video information": QCoreApplication.translate(
            "FetchJob", "Failed to fetch video information"
        ),
    }
    return translated.get(key, "") if key is not None else ""
