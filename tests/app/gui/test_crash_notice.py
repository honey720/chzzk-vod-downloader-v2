"""비정상 종료 알림 (#882) — 앞 실행이 충돌로 끝났을 때만 다음 시작에서 한 번 알린다.

시작 경로는 별도 프로세스에서 진입점(`CVDv2.py`)을 그대로 돌려 본다. 앱 데이터 폴더는 임시 폴더다.
"""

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
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget
from pytestqt.qtbot import QtBot
from shiboken6 import isValid

import app.system.crash_diagnostics as diagnostics
import app.system.settings as settings_module
import app.views.crash_notice as notice_module
import CVDv2 as main_module
from app.views.crash_notice import CrashNotice, show_crash_notice
from tests.app.gui.active_wait import activate_and_wait

ROOT = Path(__file__).resolve().parents[3]
CLEAN_EXIT = "-- clean exit --"  # 정상 종료 표식 — 제품 상수를 쓰지 않고 따로 적는다
STACK = 'Fatal Python error: Segmentation fault\n\nThread 0x1 (most recent call first):\n  File "a.py", line 1 in f\n'
BUG_FORM = "https://github.com/honey720/chzzk-vod-downloader-v2/issues/new?template=bug.yml"
WAIT_MS = 3000  # 창 활성 · 표시를 기다리는 한도(ms)

# ============ 충돌 판정 ============


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], bool]]:
    """임시 로그 폴더로 충돌 진단을 켜는 함수 — faulthandler 연결만 대역이다(pytest의 것을 덮지 않게)."""
    monkeypatch.setattr(diagnostics.faulthandler, "enable", lambda **_: None)
    monkeypatch.setattr(diagnostics, "_crash_file", None)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    yield lambda: diagnostics.install_crash_diagnostics(str(tmp_path))
    if diagnostics._crash_file is not None:
        diagnostics._crash_file.close()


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
    tmp_path: Path, start: Callable[[], bool], record: str | None, crashed: bool
) -> None:
    """충돌 기록이 있고 정상 종료 표식으로 끝나지 않을 때만 시작이 앞 실행의 충돌을 알려야 한다.

    crash.log = 매개변수의 글(None이면 파일 없음) -> install_crash_diagnostics의 반환값 = crashed
    """
    if record is not None:
        (tmp_path / "crash.log").write_text(record, encoding="ascii")

    assert start() is crashed


def test_the_same_crash_is_reported_only_once(tmp_path: Path, start: Callable[[], bool]) -> None:
    """충돌 뒤 두 번째 시작은 같은 충돌을 다시 알리지 않아야 한다.

    crash.log = 스택, 시작 두 번 -> True, False
    """
    (tmp_path / "crash.log").write_text(STACK, encoding="ascii")

    assert [start(), start()] == [True, False]


def test_an_engine_crash_is_not_reported_as_an_app_crash(
    tmp_path: Path, start: Callable[[], bool]
) -> None:
    """엔진 프로세스의 충돌 기록만 있으면 앱 시작이 충돌을 알리지 않아야 한다.

    engine-crash.log = 스택, crash.log 없음 -> False, engine-crash.log는 그대로
    """
    engine_record = tmp_path / "engine-crash.log"
    engine_record.write_text(STACK, encoding="ascii")

    assert start() is False
    assert engine_record.read_text(encoding="ascii") == STACK


@pytest.mark.parametrize("refused", ["read", "clear"])
def test_a_record_that_cannot_be_read_or_cleared_is_not_reported(
    tmp_path: Path, start: Callable[[], bool], monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    """충돌 기록을 읽지 못하거나 비우지 못하면 시작이 예외 없이 끝나고 충돌을 알리지 않아야 한다.

    crash.log = 스택, 읽기("r" · "rb") 또는 비우기("w")가 PermissionError -> False
    """
    path = tmp_path / "crash.log"
    path.write_text(STACK, encoding="ascii")
    modes = ("r", "rb") if refused == "read" else ("w",)
    real_open = open
    hits: list[str] = []

    def refusing(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        if mode in modes and os.fspath(file) == str(path):
            hits.append(mode)
            raise PermissionError("denied")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(diagnostics, "open", refusing, raising=False)

    assert start() is False
    assert hits  # 전제: 거부가 실제로 걸렸다
    assert path.read_text(encoding="ascii") == STACK


def test_clean_exit_leaves_an_empty_record_empty(tmp_path: Path, start: Callable[[], bool]) -> None:
    """기록이 비어 있으면 정상 종료가 표식을 적지 않아야 한다.

    시작 → mark_clean_exit -> crash.log는 빈 파일
    """
    start()
    diagnostics.mark_clean_exit()

    assert (tmp_path / "crash.log").read_bytes() == b""


def test_a_record_from_a_run_that_exited_cleanly_is_not_reported(
    tmp_path: Path, start: Callable[[], bool]
) -> None:
    """실행 중 스택이 적혔어도 정상 종료했으면 다음 시작이 충돌을 알리지 않아야 한다.

    시작 → 파일 디스크립터에 스택을 씀(faulthandler와 같은 길) → mark_clean_exit → 시작
    -> 기록이 표식으로 끝남, 두 번째 시작은 False
    """
    start()
    os.write(diagnostics._crash_file.fileno(), STACK.encode("ascii"))
    diagnostics.mark_clean_exit()

    assert (tmp_path / "crash.log").read_text(encoding="ascii").rstrip().endswith(CLEAN_EXIT)
    assert start() is False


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
    """메인 창 자리의 최상위 창 — 떠 있고 활성이다."""
    widget = QWidget()
    qtbot.addWidget(widget)
    widget.show()
    qtbot.waitExposed(widget)
    activate_and_wait(qtbot, widget, WAIT_MS)
    return widget


def test_notice_buttons_open_the_logs_folder_and_the_bug_form(
    window: QWidget, opened_urls: list[QUrl]
) -> None:
    """두 버튼은 로그 폴더와 버그 리포트 양식을 열고, 눌러도 알림이 닫히지 않아야 한다.

    로그 폴더 버튼 → 신고 버튼 → 닫기 버튼
    -> 연 주소 = [로그 폴더, 양식 주소], 닫기 전까지 알림이 보인다
    """
    notice = show_crash_notice(window)

    QTest.mouseClick(notice.logsButton, Qt.MouseButton.LeftButton)
    assert notice.isVisible()
    QTest.mouseClick(notice.reportButton, Qt.MouseButton.LeftButton)
    assert notice.isVisible()
    assert opened_urls == [QUrl.fromLocalFile(settings_module.logs_dir()), QUrl(BUG_FORM)]

    QTest.mouseClick(notice.closeButton, Qt.MouseButton.LeftButton)
    assert not notice.isVisible()


@pytest.mark.parametrize("close", ["escape", "window"])
def test_notice_closes_after_an_action_button(
    window: QWidget, qtbot: QtBot, opened_urls: list[QUrl], close: str
) -> None:
    """신고 버튼을 누른 뒤에도 Esc와 창 닫기로 알림이 닫혀야 한다.

    신고 버튼 → Esc 또는 close() -> 알림이 보이지 않는다
    """
    notice = show_crash_notice(window)
    QTest.mouseClick(notice.reportButton, Qt.MouseButton.LeftButton)
    assert notice.isVisible()

    if close == "escape":
        QTest.keyClick(notice, Qt.Key.Key_Escape)
    else:
        notice.close()

    # Qt는 macOS에서 Esc를 버튼 누름 애니메이션(animateClick) 뒤에 처리한다. 닫힌 알림은 곧 파괴된다
    qtbot.waitUntil(lambda: not isValid(notice) or not notice.isVisible(), timeout=WAIT_MS)


def test_notice_closes_with_the_main_window(window: QWidget) -> None:
    """메인 창이 닫히면 알림도 닫혀야 한다.

    알림을 띄운 채 메인 창 close() -> 알림이 보이지 않는다
    """
    notice = show_crash_notice(window)
    assert notice.isVisible()

    window.close()

    assert not notice.isVisible()


@pytest.mark.os_window
def test_notice_does_not_block_the_main_window(window: QWidget, qtbot: QtBot) -> None:
    """알림이 떠도 메인 창은 활성을 유지하고 모달 창이 없어야 한다.

    활성인 창 위에 알림을 띄움 -> 알림이 보인다, activeModalWidget 없음, 활성 창 = 메인 창
    """
    notice = show_crash_notice(window)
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
    notice = show_crash_notice(window)

    notice.logsButton.click()
    notice.reportButton.click()

    assert len(shown) == 2
    assert settings_module.logs_dir() in shown[0]
    assert BUG_FORM in shown[1]


@pytest.mark.parametrize(
    ("code", "texts"),
    [
        ("ko_KR", ("지난번에 앱이 비정상 종료되었습니다.", "로그 폴더 열기", "문제 신고")),
        (
            "en_US",
            ("The app closed unexpectedly last time.", "Open Logs Folder", "Report a Problem"),
        ),
    ],
)
def test_notice_is_in_the_screen_language(
    window: QWidget, qapp: QApplication, code: str, texts: tuple[str, str, str]
) -> None:
    """알림의 글과 버튼은 화면 언어여야 한다.

    번역 카탈로그 ko_KR · en_US -> 본문 · 로그 폴더 버튼 · 신고 버튼의 글 = texts
    """
    translator = QTranslator()
    assert translator.load(main_module.resource_path(f"translations/{code}.qm"))
    qapp.installTranslator(translator)
    try:
        notice = CrashNotice(window)
        assert (notice.text(), notice.logsButton.text(), notice.reportButton.text()) == texts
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

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMainWindow

    real_exec = QApplication.exec

    def look_and_close():
        shown = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
        print("main", sum(isinstance(w, QMainWindow) for w in shown))
        print("notice", sum(w.objectName() == "crashNotice" for w in shown))
        for w in shown:
            if isinstance(w, QMainWindow):
                w.close()

    def exec_and_look(*_args):
        QTimer.singleShot(0, look_and_close)
        return real_exec()

    QApplication.exec = exec_and_look
    script = os.path.join(root, "CVDv2.py")
    sys.argv = [script]
    runpy.run_path(script, run_name="__main__")
    """
)


@pytest.fixture
def run_app(tmp_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """앱 데이터 폴더를 임시 폴더로 돌린 별도 프로세스에서 진입점을 한 번 돌리는 함수."""
    script = tmp_path / "start.py"
    script.write_text(_START, encoding="utf-8")
    data = tmp_path / "home"
    data.mkdir()
    places = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")

    def run(crash: bool = False) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, **dict.fromkeys(places, str(data)), "PYTHONIOENCODING": "utf-8"}
        env.pop("CVDV2_DEBUG_CRASH", None)
        if crash:
            env["CVDV2_DEBUG_CRASH"] = "1"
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
    -> 알림 수 0, (충돌), 1, 0. 정상 실행은 메인 창 1개, 종료 코드 0
    """
    first = run_app()
    crashed = run_app(crash=True)
    after_crash = run_app()
    last = run_app()

    assert crashed.returncode != 0, "전제: 충돌로 끝났다"
    for done, notices in ((first, 0), (after_crash, 1), (last, 0)):
        assert done.returncode == 0, done.stderr
        assert done.stdout.split() == ["main", "1", "notice", str(notices)]
