"""다운로드 실패 예외 클래스마다 든 실패 안내 키(``failure_key``) (#802).

실패 판정(``core.services.failure_keys``)은 이 속성을 ``getattr``로 읽는다. 기대값은 제품 상수가
아니라 번역 원문을 그대로 적는다.
"""

import pytest
import requests

from core.chzzk.playback_tracks import StreamSelectionError
from core.engine.base import (
    DISK_SPACE_SHORT_WHOLE,
    DiskSpaceError,
    FileSizeLimitError,
    NetworkLostError,
    PostprocessError,
)
from core.engine.decrypt import DecryptionError
from core.engine.integrity import TruncatedSegmentError
from core.media.protection import DrmProtectedError
from core.sections.hybrid_cut import CUT_FAILED, CUT_TIMEOUT, CutError
from core.utils.ffmpeg import FFmpegNotFoundError, FFmpegTimeoutError, RemuxError


def _caused_by(error: BaseException, cause: BaseException | None) -> BaseException:
    """``raise error from cause``와 같은 원인 사슬을 만든다."""
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (lambda: DiskSpaceError(10, 5), "Not enough disk space"),
        (
            lambda: DiskSpaceError(10, 5, DISK_SPACE_SHORT_WHOLE),
            "Not enough disk space for the download",
        ),
        (lambda: FileSizeLimitError(5 * 1024**3, "FAT32"), "File too large for a FAT32 drive"),
        (lambda: NetworkLostError(10.0), "Network connection lost"),
        (
            lambda: FFmpegNotFoundError("imageio-ffmpeg 패키지 미설치"),
            "Postprocessing failed - ffmpeg not found",
        ),
        (lambda: DecryptionError("키·IV 불일치"), "Decryption failed"),
        (lambda: DrmProtectedError("SAMPLE-AES"), "Content is protected by DRM"),
        (
            lambda: StreamSelectionError("720 해상도 스트림을 찾을 수 없습니다."),
            "Stream for the selected resolution not found",
        ),
        (lambda: TruncatedSegmentError("세그먼트 3 잘림"), "Segment was received truncated"),
    ],
    ids=[
        "disk-space",
        "disk-space-whole",
        "file-size-limit",
        "network-lost",
        "ffmpeg-not-found",
        "decryption",
        "drm",
        "stream-selection",
        "truncated-segment",
    ],
)
def test_exception_carries_its_failure_key(make, expected: str) -> None:
    """원인 사슬과 무관한 예외 클래스는 제 실패 키를 들어야 한다.

    클래스마다 예외 하나 -> 그 클래스의 번역 원문 키
    """
    assert make().failure_key == expected


@pytest.mark.parametrize(
    ("cause", "expected"),
    [
        (None, "Section cut failed"),
        (RemuxError("exit 1"), "Section cut failed"),
        (FFmpegTimeoutError("시간 초과"), "Section cut failed"),
        (
            FFmpegNotFoundError("imageio-ffmpeg 패키지 미설치"),
            "Postprocessing failed - ffmpeg not found",
        ),
    ],
    ids=["no-cause", "remux", "timeout", "ffmpeg-not-found"],
)
def test_cut_error_key_depends_on_whether_ffmpeg_was_missing(
    cause: BaseException | None, expected: str
) -> None:
    """CutError의 실패 키는 원인이 FFmpegNotFoundError일 때만 ffmpeg 없음 키여야 한다.

    CutError(CUT_FAILED) ← 원인 없음 · RemuxError · FFmpegTimeoutError -> "Section cut failed"
    CutError(CUT_FAILED) ← FFmpegNotFoundError -> "Postprocessing failed - ffmpeg not found"
    """
    assert _caused_by(CutError(CUT_FAILED, "시험"), cause).failure_key == expected


def test_cut_error_failure_key_is_not_its_message_key() -> None:
    """CutError의 실패 키는 message_key(CUT_*)와 달라야 한다.

    CutError(CUT_TIMEOUT) -> failure_key "Section cut failed", message_key "Cutting the video timed out"
    """
    error = CutError(CUT_TIMEOUT, "시험")

    assert error.failure_key == "Section cut failed"
    assert error.message_key == "Cutting the video timed out"


@pytest.mark.parametrize(
    ("cause", "expected"),
    [
        (None, "Postprocessing failed - invalid segments"),
        (RemuxError("exit 183: Invalid data found"), "Postprocessing failed - invalid segments"),
        (FFmpegNotFoundError("없음"), "Postprocessing failed - ffmpeg not found"),
        (CutError(CUT_FAILED, "exit 1"), "Section cut failed"),
        (
            _caused_by(CutError(CUT_FAILED, "ffmpeg 없음"), FFmpegNotFoundError("없음")),
            "Postprocessing failed - ffmpeg not found",
        ),
        (ValueError("키 없는 원인"), "Postprocessing failed - invalid segments"),
    ],
    ids=["no-cause", "remux", "ffmpeg-not-found", "cut", "cut-ffmpeg-not-found", "keyless-cause"],
)
def test_postprocess_error_key_follows_its_cause(
    cause: BaseException | None, expected: str
) -> None:
    """PostprocessError의 실패 키는 원인이 든 키여야 하고, 원인에 키가 없으면 손상 키여야 한다.

    원인 없음 · RemuxError · ValueError -> "Postprocessing failed - invalid segments"
    FFmpegNotFoundError · CutError ← FFmpegNotFoundError -> "Postprocessing failed - ffmpeg not found"
    CutError -> "Section cut failed"
    """
    assert _caused_by(PostprocessError("후처리 실패"), cause).failure_key == expected


@pytest.mark.parametrize(
    "error",
    [
        requests.HTTPError("HTTP 500"),
        requests.ConnectionError("끊김"),
        OSError(28, "No space left"),
        RuntimeError("아무것"),
    ],
    ids=["http-error", "connection-error", "oserror", "runtime-error"],
)
def test_third_party_and_builtin_exceptions_have_no_failure_key(error: BaseException) -> None:
    """제3자 · 내장 예외는 failure_key를 들지 않아야 한다.

    requests.HTTPError · requests.ConnectionError · OSError · RuntimeError -> failure_key 없음
    """
    assert getattr(error, "failure_key", None) is None
