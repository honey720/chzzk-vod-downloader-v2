"""진단 글(app/system/diagnostics.py)에 담기는 값과 담기지 않는 값 (#649)."""

import os
import platform
from pathlib import Path

import pytest

import app.system.diagnostics as diagnostics
import app.system.settings as settings_module
from tests.support.portable_run import set_portable
from tests.support.settings_db import write_settings

AUT = "aut-placeholder-value"
SES = "ses-placeholder-value"


def test_diagnostics_hold_four_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """진단 글이 앱 · OS · Qt · ffmpeg 네 줄이어야 한다.

    앱 "9.8.7" · ffmpeg "7.1" · standalone 판정 거짓
    -> 줄 머리 App · OS · Qt · ffmpeg, 앱 줄 "App: 9.8.7", 끝 줄 "ffmpeg: 7.1"
    """
    monkeypatch.setattr(diagnostics.config, "get_app_version", lambda: "9.8.7")
    # 실행 파일 옆 portable.txt 유무와 상관없이 같은 값을 잰다 (#752)
    set_portable(monkeypatch, False)
    lines = diagnostics.diagnostics_text("7.1").split("\n")
    assert [line.partition(": ")[0] for line in lines] == ["App", "OS", "Qt", "ffmpeg"]
    assert lines[0] == "App: 9.8.7"
    assert lines[-1] == "ffmpeg: 7.1"
    assert diagnostics.qVersion() in lines[2]


@pytest.mark.parametrize(
    ("portable", "app_line"), ((True, "App: 9.8.7 Portable"), (False, "App: 9.8.7"))
)
def test_app_line_ends_with_portable_only_in_a_portable_run(
    monkeypatch: pytest.MonkeyPatch, portable: bool, app_line: str
) -> None:
    """진단 글 App 줄은 standalone 실행일 때만 버전 뒤에 Portable이 붙어야 한다 (#752).

    앱 "9.8.7" · standalone 판정 참 / 거짓 -> 첫 줄 "App: 9.8.7 Portable" / "App: 9.8.7"
    """
    monkeypatch.setattr(diagnostics.config, "get_app_version", lambda: "9.8.7")
    set_portable(monkeypatch, portable)
    assert diagnostics.diagnostics_text("7.1").split("\n")[0] == app_line


def test_unread_ffmpeg_version_is_unknown() -> None:
    """ffmpeg 버전을 얻지 못하면 그 줄이 unknown이어야 한다.

    버전 None -> "ffmpeg: unknown"
    """
    assert diagnostics.diagnostics_text(None).endswith("\nffmpeg: unknown")


def test_diagnostics_hold_no_cookie_or_path(tmp_path: Path) -> None:
    """진단 글에 쿠키 · 경로 · 즐겨찾기 · 컴퓨터 이름이 없어야 한다 — 실제 앱 버전 · ffmpeg으로.

    쿠키 · 저장 위치 · 즐겨찾기 · 최근 위치를 저장 -> 그 값 · 앱 데이터 폴더 · 홈 · 작업 폴더 없음, OS 줄 밖에 경로 구분자 없음
    """
    saved = str(tmp_path / "vod")
    write_settings(
        {
            "cookies": {"NID_AUT": AUT, "NID_SES": SES},
            "downloadPath": saved,
            "favoritePaths": [{"name": "fav-name", "path": saved}],
            "recentPaths": [saved],
        }
    )
    text = diagnostics.diagnostics_text(diagnostics.ffmpeg_version())
    assert text.startswith("App: "), "전제 — 글이 나왔다"
    hidden = [AUT, SES, saved, "fav-name", settings_module.data_dir(), os.getcwd()]
    hidden.append(os.path.expanduser("~"))
    assert [value for value in hidden if value in text] == []
    # OS 이름에는 「/」가 있을 수 있다(Debian GNU/Linux)
    others = [line for line in text.split("\n") if not line.startswith("OS: ")]
    assert [line for line in others if "/" in line or "\\" in line] == []
    node = platform.node()
    assert not node or f" {node}" not in text
