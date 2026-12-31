"""비정상 종료 알림 (#882) — 앞 실행이 충돌로 끝났을 때만 다음 시작에서 한 번 알린다.

시작 경로는 별도 프로세스에서 진입점(`CVDv2.py`)을 그대로 돌려 본다. 앱 데이터 폴더는 임시 폴더다.
"""

import logging
import os
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any

import pytest
from PySide6.QtCore import Qt, QTranslator, QUrl
from PySide6.QtTest import QTest
from PySide6.QtGui import QFontDatabase, QGuiApplication
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QWidget
from pytestqt.qtbot import QtBot
from shiboken6 import isValid

import app.system.crash_diagnostics as diagnostics
import app.system.crash_files as crash_files
import app.system.diagnostics as system_diagnostics
import app.system.settings as settings_module
import app.views.crash_notice as notice_module
import CVDv2 as main_module
import config.config as config
from app.views.crash_notice import CrashNotice, show_crash_notice
from tests.app.gui.active_wait import activate_and_wait

ROOT = Path(__file__).resolve().parents[3]
CLEAN_EXIT = "-- clean exit --"  # 정상 종료 표식 — 제품 상수를 쓰지 않고 따로 적는다
STACK = 'Fatal Python error: Segmentation fault\n\nThread 0x1 (most recent call first):\n  File "a.py", line 1 in f\n'
BUG_FORM = "https://github.com/honey720/chzzk-vod-downloader-v2/issues/new?template=bug.yml"
LEFT = "app_20260101_000001"  # 앞 실행이 남긴 충돌 기록 파일의 이름(확장자 앞)
WAIT_MS = 3000  # 창 활성 · 표시를 기다리는 한도(ms)

# ============ 충돌 판정 ============


def _names(folder: Path) -> list[str]:
    """폴더의 파일 이름 — 이번 실행이 연 빈 .tmp는 이름이 시각이라 뺀다."""
    own = diagnostics._crash_file
    own_name = "" if own is None else os.path.basename(own.name)
    return sorted(path.name for path in folder.iterdir() if path.name != own_name)


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], str | None]]:
    """임시 로그 폴더로 충돌 진단을 켜는 함수 — faulthandler 연결만 대역이다(pytest의 것을 덮지 않게)."""
    monkeypatch.setattr(diagnostics.faulthandler, "enable", lambda **_: None)
    monkeypatch.setattr(diagnostics, "_crash_file", None)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)

    def end_previous_run() -> None:
        """앞 실행이 끝난 것처럼 기록 파일을 닫는다."""
        if diagnostics._crash_file is not None:
            diagnostics._crash_file.close()
            diagnostics._crash_file = None

    def start_run() -> str | None:
        end_previous_run()
        return crash_files.install_crash_diagnostics(str(tmp_path))

    yield start_run
    end_previous_run()


@pytest.mark.parametrize(
    ("record", "crashed"),
    [
        (None, False),
        ("", False),
        ("\n", False),
        (STACK, True),
        (f"{STACK}\n{CLEAN_EXIT}\n", False),
        (f"{STACK}\n{CLEAN_EXIT}\n{STACK}", True),
        (f"{STACK * 1000}\n{CLEAN_EXIT}\n", False),  # 앱 로그로 옮기는 상한(64KiB)보다 길다
    ],
    ids=["missing", "empty", "blank", "stack", "clean", "crash-while-exiting", "long-clean"],
)
def test_start_reports_whether_the_previous_run_crashed(
    tmp_path: Path, start: Callable[[], str | None], record: str | None, crashed: bool
) -> None:
    """충돌 기록이 있고 정상 종료 표식으로 끝나지 않을 때만 시작이 앞 실행의 충돌을 알려야 한다.

    앞 실행의 .tmp = 매개변수의 글(None이면 파일 없음)
    -> crashed면 시작이 스택이 든 글을 돌려주고 파일 이름이 app-crash_….log, 아니면 None이고 crash 이름 없음
    """
    if record is not None:
        (tmp_path / f"{LEFT}.tmp").write_text(record, encoding="ascii")

    reported = start()

    assert (reported is not None) is crashed
    kept = "app-crash_20260101_000001.log" if crashed else f"{LEFT}.log"
    assert _names(tmp_path) == ([kept] if record else [])
    if crashed:
        assert STACK.strip() in reported


def test_the_same_crash_is_reported_only_once(
    tmp_path: Path, start: Callable[[], str | None]
) -> None:
    """충돌 뒤 두 번째 시작은 같은 충돌을 다시 알리지 않아야 한다.

    앞 실행의 .tmp = 스택, 시작 두 번 -> 스택, None
    """
    (tmp_path / f"{LEFT}.tmp").write_text(STACK, encoding="ascii")

    assert [start(), start()] == [STACK.strip(), None]


def test_an_engine_crash_is_not_reported_as_an_app_crash(
    tmp_path: Path, start: Callable[[], str | None]
) -> None:
    """엔진 프로세스의 충돌 기록만 있으면 앱 시작이 충돌을 알리지 않아야 한다.

    엔진의 .tmp와 정리된 엔진 기록 = 스택 -> None, 두 파일 그대로
    """
    names = ["engine-crash_20260101_000001.log", "engine_20260101_000002.tmp"]
    for name in names:
        (tmp_path / name).write_text(STACK, encoding="ascii")

    assert start() is None
    assert _names(tmp_path) == names
    assert all((tmp_path / name).read_text(encoding="ascii") == STACK for name in names)


@pytest.mark.parametrize("refused", ["read", "rename"])
def test_a_record_that_cannot_be_read_or_renamed_is_not_reported(
    tmp_path: Path, start: Callable[[], str | None], monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    """충돌 기록을 읽거나 이름을 바꾸지 못하면 시작이 예외 없이 끝나고 충돌을 알리지 않아야 한다.

    앞 실행의 .tmp = 스택, 읽기("r" · "rb") 또는 이름 바꾸기가 PermissionError -> None, 파일 그대로
    """
    path = tmp_path / f"{LEFT}.tmp"
    path.write_text(STACK, encoding="ascii")
    real_open, real_rename = open, os.rename
    hits: list[str] = []

    def refusing_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        if mode in ("r", "rb") and os.fspath(file) == str(path):
            hits.append(mode)
            raise PermissionError("denied")
        return real_open(file, mode, *args, **kwargs)

    def refusing_rename(source: str, target: str) -> None:
        if os.fspath(source) == str(path):
            hits.append("rename")
            raise PermissionError("denied")
        real_rename(source, target)

    if refused == "read":
        monkeypatch.setattr(diagnostics, "open", refusing_open, raising=False)
    else:
        monkeypatch.setattr(crash_files.os, "rename", refusing_rename)

    assert start() is None
    assert hits  # 전제: 거부가 실제로 걸렸다
    assert path.read_text(encoding="ascii") == STACK


def test_a_folder_that_cannot_be_written_does_not_stop_the_start(
    tmp_path: Path, start: Callable[[], str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """로그 폴더에 새 파일을 만들 수 없으면 시작이 예외 없이 끝나고 처리되지 않은 예외의 훅은 걸려야 한다.

    충돌 기록 파일 만들기(os.open)가 PermissionError -> None, 연 기록 없음, sys.excepthook이 바뀜
    """

    def refuse(*_args: Any) -> int:
        raise PermissionError("denied")

    hook = sys.excepthook
    with monkeypatch.context() as patch:
        patch.setattr(crash_files.os, "open", refuse)
        assert start() is None

    assert diagnostics._crash_file is None
    assert sys.excepthook is not hook
    diagnostics.mark_clean_exit()  # 연 기록이 없어도 앱 종료를 막지 않는다
    assert list(tmp_path.iterdir()) == []


def test_a_record_that_cannot_be_opened_releases_the_reserved_file(
    tmp_path: Path, start: Callable[[], str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """예약한 파일을 쓰기로 다시 열지 못하면 예약할 때 연 디스크립터를 닫아야 한다.

    예약은 되고 쓰기로 열기가 PermissionError -> None, 예약한 디스크립터로 fstat이 OSError
    """
    descriptors: list[int] = []
    real_open = os.open

    def recording(*args: Any) -> int:
        descriptors.append(real_open(*args))
        return descriptors[-1]

    def refuse(*_args: Any, **_kwargs: Any) -> IO[Any]:
        raise PermissionError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(crash_files.os, "open", recording)
        patch.setattr(crash_files, "open", refuse, raising=False)
        assert start() is None

    [descriptor] = descriptors
    with pytest.raises(OSError):
        os.fstat(descriptor)


def test_only_the_newest_of_several_crashes_is_reported(
    tmp_path: Path, start: Callable[[], str | None], caplog: pytest.LogCaptureFixture
) -> None:
    """남은 충돌 기록이 여럿이면 모두 앱 로그에 적고, 가장 나중에 적힌 것 하나만 알려야 한다.

    먼저 뜬 앱(이름의 시각이 이르다)이 나중에 충돌: 기록이 적힌 때 first 200 · second 100
    -> first, ERROR 레코드 2개, 두 파일 모두 app-crash_….log
    """
    for name, text, written in (("000001", "first", 200), ("000002", "second", 100)):
        path = tmp_path / f"app_20260101_{name}.tmp"
        path.write_text(text, encoding="ascii")
        os.utime(path, (written, written))

    with caplog.at_level(logging.ERROR):
        assert start() == "first"

    errors = [r.getMessage() for r in caplog.records if r.name == "app.system.crash_files"]
    assert len(errors) == 2
    assert "first" in errors[0] and "second" in errors[1]
    assert _names(tmp_path) == ["app-crash_20260101_000001.log", "app-crash_20260101_000002.log"]


@pytest.mark.parametrize(("text", "left"), [("", []), (STACK, ["crash.log"])])
def test_the_record_of_an_older_version_is_not_reported(
    tmp_path: Path, start: Callable[[], str | None], text: str, left: list[str]
) -> None:
    """앞 버전의 crash.log는 비었으면 지우고, 내용이 있으면 그대로 두고 알리지 않아야 한다.

    crash.log = 빈 글 또는 스택 -> None, 매개변수의 파일이 내용 그대로
    """
    (tmp_path / "crash.log").write_text(text, encoding="ascii")

    assert start() is None
    assert _names(tmp_path) == left
    assert all((tmp_path / name).read_text(encoding="ascii") == text for name in left)


def test_clean_exit_leaves_an_empty_record_empty(
    tmp_path: Path, start: Callable[[], str | None]
) -> None:
    """기록이 비어 있으면 정상 종료가 표식을 적지 않아야 한다.

    시작 → mark_clean_exit -> 이번 실행의 .tmp는 빈 파일
    """
    start()
    diagnostics.mark_clean_exit()

    [record] = tmp_path.iterdir()
    assert record.read_bytes() == b""


def test_a_record_kept_unread_is_reported_after_a_clean_run(
    tmp_path: Path, start: Callable[[], str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """읽지 못해 남겨 둔 충돌 기록은 그 실행이 정상 종료해도 다음 시작에서 알려야 한다.

    앞 실행의 .tmp = 스택. 읽기가 PermissionError인 시작 → mark_clean_exit → 읽기가 되는 시작
    -> None, 표식 없음, 스택
    """
    path = tmp_path / f"{LEFT}.tmp"
    path.write_text(STACK, encoding="ascii")
    real_open = open

    def refusing(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        if mode in ("r", "rb"):
            raise PermissionError("denied")
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(diagnostics, "open", refusing, raising=False)
        assert start() is None
        diagnostics.mark_clean_exit()

    assert CLEAN_EXIT not in path.read_text(encoding="ascii")
    assert start() == STACK.strip()


def test_a_record_from_a_run_that_exited_cleanly_is_not_reported(
    tmp_path: Path, start: Callable[[], str | None]
) -> None:
    """실행 중 스택이 적혔어도 정상 종료했으면 다음 시작이 충돌을 알리지 않아야 한다.

    시작 → 파일 디스크립터에 스택을 씀(faulthandler와 같은 길) → mark_clean_exit → 시작
    -> 기록이 표식으로 끝남, 두 번째 시작은 None이고 파일은 crash 없는 이름으로 남음
    """
    start()
    os.write(diagnostics._crash_file.fileno(), STACK.encode("ascii"))
    diagnostics.mark_clean_exit()

    [record] = tmp_path.iterdir()
    assert record.read_text(encoding="ascii").rstrip().endswith(CLEAN_EXIT)
    assert start() is None
    assert record.with_suffix(".log").name in _names(tmp_path)
    assert not any("crash" in name for name in _names(tmp_path))


def test_the_reported_record_hides_the_home_folder_and_url_tokens(
    tmp_path: Path, start: Callable[[], str | None]
) -> None:
    """시작이 돌려주는 충돌 기록에는 홈 폴더 경로와 주소의 토큰이 없어야 한다.

    앞 실행의 .tmp = 홈 폴더 아래의 파일 줄 + 토큰이 든 주소 -> "~"와 파일 이름은 있고 홈 폴더 · 토큰은 없다
    """
    home = os.path.expanduser("~")
    record = (
        f'{STACK}  File "{os.path.join(home, "work", "b.py")}", line 2 in g\n'
        "https://cdn.example/v.m3u8?token=secret-value\n"
    )
    (tmp_path / f"{LEFT}.tmp").write_text(record, encoding="ascii", errors="backslashreplace")

    reported = start()

    assert reported is not None
    assert "~" in reported and "b.py" in reported
    assert home not in reported
    assert "secret-value" not in reported


# ============ 신고에 붙일 글 ============

DIAGNOSTICS = "App: 9.9.9\nOS: Test OS (x86_64)"  # 진단 정보 자리의 글


def test_report_text_puts_the_record_in_a_code_block_after_the_diagnostics() -> None:
    """신고 글은 진단 정보 다음에 충돌 기록을 코드 블록으로 담아야 한다.

    진단 두 줄 + 스택 -> 진단, 빈 줄, ```text, 스택, ```
    """
    text = diagnostics.crash_report_text(DIAGNOSTICS, STACK.strip())

    assert text == f"{DIAGNOSTICS}\n\n```text\n{STACK.strip()}\n```\n"


def test_report_text_of_a_long_record_fits_the_issue_body() -> None:
    """충돌 기록이 아주 길면 신고 글이 이슈 본문 한도 안에서 줄 끝에 잘리고 코드 블록이 닫혀야 한다.

    100자 줄 5000개 -> 65,536자 미만, 진단 정보로 시작, "(cut at"과 닫는 ```로 끝남, 줄은 모두 온전하다
    """
    line = "x" * 99

    text = diagnostics.crash_report_text(DIAGNOSTICS, (line + "\n") * 5000)

    assert len(text) < 65_536
    assert text.startswith(DIAGNOSTICS)
    assert text.endswith("characters)\n```\n") and "(cut at" in text
    assert {row for row in text.splitlines() if row.startswith("x")} == {line}


# ============ 알림 창 ============


@pytest.fixture
def opened_urls(monkeypatch: pytest.MonkeyPatch) -> list[QUrl]:
    """OS로 열려는 주소를 기록하고 열지 않는다."""
    urls: list[QUrl] = []

    class _Desktop:
        @staticmethod
        def openUrl(url: QUrl) -> bool:
            urls.append(url)
            return True

    monkeypatch.setattr(notice_module, "QDesktopServices", _Desktop)
    return urls


@pytest.fixture
def window(qtbot: QtBot) -> QWidget:
    """메인 창 자리의 최상위 창 — 떠 있다. 활성은 청하지 않는다."""
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.show()
    qtbot.waitExposed(widget)
    return widget


def test_notice_buttons_open_the_logs_folder_and_the_bug_form(
    window: QWidget, opened_urls: list[QUrl]
) -> None:
    """로그 폴더 · 신고 버튼은 로그 폴더와 버그 리포트 양식을 열고, 눌러도 알림이 닫히지 않아야 한다.

    로그 폴더 버튼 → 신고 버튼 → 닫기 버튼
    -> 연 주소 = [로그 폴더, 양식 주소], 닫기 전까지 알림이 보인다
    """
    notice = show_crash_notice(window, STACK)

    QTest.mouseClick(notice.logsButton, Qt.MouseButton.LeftButton)
    assert notice.isVisible()
    QTest.mouseClick(notice.reportButton, Qt.MouseButton.LeftButton)
    assert notice.isVisible()
    assert opened_urls == [QUrl.fromLocalFile(settings_module.logs_dir()), QUrl(BUG_FORM)]

    QTest.mouseClick(notice.closeButton, Qt.MouseButton.LeftButton)
    assert not notice.isVisible()


def test_notice_shows_the_record_between_the_message_and_the_guide(
    window: QWidget, qtbot: QtBot
) -> None:
    """알림은 위에서부터 안내 글 · 읽기 전용 충돌 기록 · 신고 안내 · 버튼 넷 차례여야 한다.

    1000줄 기록으로 알림을 띄움
    -> 세로 차례, 버튼은 왼쪽부터 로그 폴더 · 복사 · 신고 · 닫기, 기록 칸은 고정폭 글꼴 · 안에서 스크롤
    """
    notice = show_crash_notice(window, "line\n" * 1000)
    qtbot.waitExposed(notice)
    rows = [notice.messageLabel, notice.recordView, notice.guideLabel, notice.logsButton]
    buttons = [notice.logsButton, notice.copyButton, notice.reportButton, notice.closeButton]

    assert all(widget.isVisible() for widget in (*rows, *buttons))
    assert [w.y() for w in rows] == sorted({w.y() for w in rows})
    assert [b.x() for b in buttons] == sorted({b.x() for b in buttons})
    assert len(notice.findChildren(QPushButton)) == len(buttons)
    assert notice.recordView.isReadOnly()
    assert notice.recordView.verticalScrollBar().maximum() > 0
    fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    assert notice.recordView.font().family() == fixed.family()


def test_copy_button_puts_the_diagnostics_and_the_record_on_the_clipboard(
    window: QWidget, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """복사 버튼은 진단 정보와 충돌 기록을 클립보드에 넣고 복사됐다고 보이며, 알림은 닫히지 않아야 한다.

    ffmpeg 버전 "7.1", 복사 버튼 누름
    -> 클립보드에 앱 버전 · OS · ffmpeg 줄과 코드 블록의 스택, 버튼 글이 바뀜, 알림이 보인다
    """
    monkeypatch.setattr(system_diagnostics, "ffmpeg_version", lambda: "7.1")
    QGuiApplication.clipboard().setText("before")
    notice = show_crash_notice(window, STACK.strip())
    idle = notice.copyButton.text()

    QTest.mouseClick(notice.copyButton, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: notice.copyButton.text() != idle, timeout=WAIT_MS)

    copied = QGuiApplication.clipboard().text()
    assert f"App: {config.get_app_version()}" in copied
    assert "\nOS: " in copied and "\nffmpeg: 7.1" in copied
    assert f"```text\n{STACK.strip()}\n```" in copied
    assert notice.isVisible()


def test_closing_while_the_diagnostics_are_read_leaves_the_clipboard_alone(
    window: QWidget, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """복사할 진단 정보를 읽는 중에 닫으면 늦게 온 답이 클립보드를 바꾸지 않아야 한다.

    ffmpeg 버전 읽기를 붙잡음 → 복사 버튼 → 닫기 → 알림이 파괴된 뒤 읽기를 풂
    -> 읽는 스레드가 끝나고 클립보드는 "before"
    """
    go = threading.Event()
    readers: list[threading.Thread] = []

    def held() -> str:
        readers.append(threading.current_thread())
        go.wait(WAIT_MS / 1000)
        return "7.1"

    monkeypatch.setattr(system_diagnostics, "ffmpeg_version", held)
    QGuiApplication.clipboard().setText("before")
    notice = show_crash_notice(window, STACK)
    try:
        QTest.mouseClick(notice.copyButton, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: len(readers) == 1, timeout=WAIT_MS)
        notice.close()
        qtbot.waitUntil(lambda: not isValid(notice), timeout=WAIT_MS)
    finally:
        go.set()
    readers[0].join(WAIT_MS / 1000)
    QApplication.processEvents()

    assert not readers[0].is_alive()
    assert QGuiApplication.clipboard().text() == "before"


@pytest.mark.parametrize("close", ["escape", "window"])
def test_notice_closes_after_an_action_button(
    window: QWidget, qtbot: QtBot, opened_urls: list[QUrl], close: str
) -> None:
    """신고 버튼을 누른 뒤에도 Esc와 창 닫기로 알림이 닫혀야 한다.

    신고 버튼 → Esc 또는 close() -> 알림이 보이지 않는다
    """
    notice = show_crash_notice(window, STACK)
    QTest.mouseClick(notice.reportButton, Qt.MouseButton.LeftButton)
    assert notice.isVisible()

    if close == "escape":
        QTest.keyClick(notice, Qt.Key.Key_Escape)
    else:
        notice.close()

    # 닫힌 알림은 곧 파괴된다
    qtbot.waitUntil(lambda: not isValid(notice) or not notice.isVisible(), timeout=WAIT_MS)


def test_notice_closes_with_the_main_window(window: QWidget) -> None:
    """메인 창이 닫히면 알림도 닫혀야 한다.

    알림을 띄운 채 메인 창 close() -> 알림이 보이지 않는다
    """
    notice = show_crash_notice(window, STACK)
    assert notice.isVisible()

    window.close()

    assert not notice.isVisible()


@pytest.mark.os_window
def test_notice_does_not_block_the_main_window(window: QWidget, qtbot: QtBot) -> None:
    """알림이 떠도 메인 창은 활성을 유지하고 모달 창이 없어야 한다.

    활성인 창 위에 알림을 띄움 -> 알림이 보인다, activeModalWidget 없음, 활성 창 = 메인 창
    """
    activate_and_wait(qtbot, window, WAIT_MS)
    notice = show_crash_notice(window, STACK)
    qtbot.waitExposed(notice)

    assert notice.isVisible()
    assert QApplication.activeModalWidget() is None
    assert QApplication.activeWindow() is window


def test_notice_names_what_could_not_be_opened(
    window: QWidget, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OS가 열기를 거부하면 열지 못한 폴더 · 주소를 경고 창에 보여야 한다.

    openUrl이 False, 로그 폴더 버튼 → 신고 버튼 -> 경고 글에 로그 폴더 경로, 양식 주소
    """
    shown: list[str] = []

    class _Refusing:
        @staticmethod
        def openUrl(_url: QUrl) -> bool:
            return False

    monkeypatch.setattr(notice_module, "QDesktopServices", _Refusing)
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: shown.append(text))
    notice = show_crash_notice(window, STACK)

    notice.logsButton.click()
    notice.reportButton.click()

    assert len(shown) == 2
    assert settings_module.logs_dir() in shown[0]
    assert BUG_FORM in shown[1]


@pytest.mark.parametrize(
    ("code", "texts"),
    [
        (
            "ko_KR",
            [
                "앱이 비정상 종료되었습니다.",
                "계속 반복되면 로그 폴더의 app.log를 첨부해 버그를 신고해 주세요.",
                "로그 폴더 열기",
                "오류 내용 복사",
                "버그 신고",
                "닫기",
            ],
        ),
        (
            "en_US",
            [
                "The app closed unexpectedly.",
                "If it keeps happening, report the bug and attach app.log from the logs folder.",
                "Open Logs Folder",
                "Copy Error Details",
                "Report a Bug",
                "Close",
            ],
        ),
    ],
    ids=["ko", "en"],
)
def test_notice_is_in_the_screen_language(
    window: QWidget, qapp: QApplication, code: str, texts: list[str]
) -> None:
    """알림의 글과 버튼은 화면 언어여야 한다.

    번역 카탈로그 ko_KR · en_US -> 안내 글 · 신고 안내 · 버튼 넷의 글 = texts
    """
    translator = QTranslator()
    assert translator.load(main_module.resource_path(f"translations/{code}.qm"))
    qapp.installTranslator(translator)
    try:
        notice = CrashNotice(window, STACK)
        shown = (
            notice.messageLabel,
            notice.guideLabel,
            notice.logsButton,
            notice.copyButton,
            notice.reportButton,
            notice.closeButton,
        )
        assert [widget.text() for widget in shown] == texts
    finally:
        qapp.removeTranslator(translator)


# ============ 시작 경로 ============

# 진입점을 __main__으로 돌린다. 이벤트 루프가 돌면 떠 있는 창을 출력하고 메인 창을 닫는다 —
# 알림이 떠 있어도 앱이 끝나야 프로세스가 끝난다
_START = textwrap.dedent(
    """
    import os
    import runpy
    import sys

    root, data = sys.argv[1:3]
    sys.path.insert(0, root)
    if sys.platform == "win32":
        import ctypes
        # 이 프로세스만의 오류 모드 — 충돌해도 오류 보고 창을 띄우지 않는다
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)

    from app.system import settings
    assert os.path.realpath(settings.data_dir()).startswith(os.path.realpath(data))
    # 이 프로세스에는 네트워크 가드가 없다 — 새 버전 확인이 GitHub에 요청하지 않게 한다 (#919)
    settings.update_settings({"checkUpdates": False})

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMainWindow

    real_exec = QApplication.exec

    def look_and_close():
        if "TEST_HANDLED_RECORD" in os.environ:
            from app.system import crash_diagnostics
            # faulthandler와 같은 길로 쓴다 — Windows는 처리된 예외에도 스택을 남긴다
            os.write(crash_diagnostics._crash_file.fileno(), b"handled exception\\n")
        shown = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
        print("main", sum(isinstance(w, QMainWindow) for w in shown))
        notices = [w for w in shown if w.objectName() == "crashNotice"]
        print("notice", sum("crash_if_requested" in w.recordView.toPlainText() for w in notices))
        print("all", len(notices))
        for w in shown:
            if isinstance(w, QMainWindow):
                w.close()

    def exec_and_look(*_args):
        QTimer.singleShot(0, look_and_close)
        return real_exec()

    QApplication.exec = exec_and_look
    if "TEST_CRASH_WHILE_EXITING" in os.environ:
        import atexit
        import faulthandler
        atexit.register(faulthandler._sigsegv)  # sys.exit 뒤 — 정상 종료를 적은 다음이다
    script = os.path.join(root, "CVDv2.py")
    sys.argv = [script]
    runpy.run_path(script, run_name="__main__")
    """
)


@pytest.fixture
def run_app(tmp_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """앱 데이터 폴더를 임시 폴더로 돌린 별도 프로세스에서 진입점을 한 번 돌리는 함수.

    macOS에서는 띄운 앱이 활성을 가져가지 않게 한다. 활성을 가져간 앱이 끝날 때 pytest에 보이는 창이
    없으면 macOS가 활성을 다른 앱에 넘기고, 뒤 테스트의 `activateWindow()`로는 되찾지 못한다.
    """
    script = tmp_path / "start.py"
    script.write_text(_START, encoding="utf-8")
    data = tmp_path / "home"
    data.mkdir()
    places = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")

    def run(
        crash: bool = False, handled: bool = False, exiting: bool = False
    ) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, **dict.fromkeys(places, str(data)), "PYTHONIOENCODING": "utf-8"}
        # Qt가 이 프로세스를 포그라운드 앱으로 바꾸지 않는다 — 창은 그대로 뜬다. macOS의 Qt만 읽는다
        env["QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"] = "1"
        env.pop("CVDV2_DEBUG_CRASH", None)
        if crash:
            env["CVDV2_DEBUG_CRASH"] = "1"
        if handled:
            env["TEST_HANDLED_RECORD"] = "1"
        if exiting:
            env["TEST_CRASH_WHILE_EXITING"] = "1"
        return subprocess.run(
            [sys.executable, str(script), str(ROOT), str(data)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            cwd=ROOT,
            env=env,
        )

    return run


def test_app_start_shows_the_notice_once_after_a_crash(
    run_app: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """앱이 충돌로 끝난 다음 시작에서만 메인 창과 함께 알림이 떠야 한다.

    진입점 네 번: 정상 → 시험용 충돌(CVDV2_DEBUG_CRASH=1) → 정상 → 정상
    -> 알림 수 0, (충돌), 1(충돌한 함수 crash_if_requested가 든 기록), 0. 정상 실행은 메인 창 1개, 종료 코드 0
    """
    first = run_app()
    crashed = run_app(crash=True)
    after_crash = run_app()
    last = run_app()

    assert crashed.returncode != 0, "전제: 충돌로 끝났다"
    for done, notices in ((first, 0), (after_crash, 1), (last, 0)):
        assert done.returncode == 0, done.stderr
        assert done.stdout.split() == ["main", "1", "notice", str(notices), "all", str(notices)]


def test_app_start_shows_no_notice_after_a_clean_exit_with_a_record(
    run_app: Callable[..., subprocess.CompletedProcess[str]], tmp_path: Path
) -> None:
    """실행 중 처리된 예외의 스택이 적힌 앱이 정상 종료했으면 다음 시작에서 알림이 뜨지 않아야 한다.

    진입점 두 번: 실행 중 충돌 기록 파일에 글을 씀 → 정상
    -> 둘 다 종료 코드 0, 둘째의 알림 0, 첫 기록은 crash 없는 app_….log
    """
    first = run_app(handled=True)
    second = run_app()

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert second.stdout.split() == ["main", "1", "notice", "0", "all", "0"]
    [record] = tmp_path.rglob("app_*.log")
    assert record.read_text(encoding="ascii").startswith("handled exception")
    assert list(tmp_path.rglob("app-crash_*")) == []


def test_app_start_shows_the_notice_after_a_crash_while_exiting(
    run_app: Callable[..., subprocess.CompletedProcess[str]], tmp_path: Path
) -> None:
    """이벤트 루프가 끝나 정상 종료를 적은 뒤에 충돌했으면 다음 시작에서 알림이 떠야 한다 (#928).

    진입점 두 번: 실행 중 기록이 적힘 · 정상 종료 표식 뒤에 충돌 → 정상
    -> 첫째 종료 코드 0 아님, 기록 가운데에 표식, 둘째 알림 1
    """
    first = run_app(handled=True, exiting=True)
    second = run_app()

    assert first.returncode != 0, "전제: 충돌로 끝났다"
    assert second.returncode == 0, second.stderr
    assert second.stdout.split() == ["main", "1", "notice", "0", "all", "1"]
    [record] = tmp_path.rglob("app-crash_*.log")
    before, _mark, after = record.read_text(encoding="ascii").partition(CLEAN_EXIT)
    assert before.startswith("handled exception")
    assert after.strip(), "전제: 표식 뒤에 충돌 기록이 있다"
