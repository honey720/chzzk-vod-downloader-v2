# ruff: noqa: F811 — 픽스처를 다른 테스트 모듈에서 가져와 인자로 받는다
"""엔진 비정상 종료 알림 (#885) — 엔진이 충돌로 죽으면 앱이 켜진 채 바로 알림 창을 띄운다.

메인 창 · 뷰모델 · 엔진 대리 · 자식 전송의 줄 처리는 제품 그대로다. 엔진 쪽만 이 프로세스의 스레드에 있고, 충돌은
기록 파일을 쓴 뒤 통지 파이프를 끊어 낸다. 실제 엔진 프로세스의 충돌은
``tests/app/logic/test_engine_crash_record.py``가 잰다.
"""

from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from PySide6.QtCore import QTranslator
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

import CVDv2 as main_module
from app.system.crash_files import CrashFile
from app.views.crash_notice import CrashNotice, show_crash_notice, show_engine_crash_notice
from app.views.main_window import VodDownloader
from core.models.download_state import DownloadState
from tests.app.gui.test_engine_death_window import _cards, _die, _Factory, service, window  # noqa: F401
from tests.app.gui.test_engine_launch_failure import _Service
from tests.app.gui.test_footer_bar import _environment, answers  # noqa: F401 — 같은 환경 · 확인 창 대역
from tests.support.engine_transports import PipeEngineTransport

WAIT_MS = 5000  # 통지가 메인 스레드에 오기를 기다리는 한도(ms)


def _crash(transport: PipeEngineTransport, logs_dir: Path, record: str) -> None:
    """엔진이 충돌한 것처럼 기록 파일을 쓰고 통지 파이프를 끊는다."""
    crash_file = CrashFile.reserve(str(logs_dir), "engine")
    Path(crash_file.path).write_text(record, encoding="ascii")
    transport._crash_file = crash_file
    _die(transport)


def _notices(win: VodDownloader) -> list[CrashNotice]:
    return [notice for notice in win.findChildren(CrashNotice) if notice.isVisible()]


def test_engine_crash_shows_the_notice_at_once_and_the_card_still_fails(
    qtbot: QtBot,
    window: Callable[..., VodDownloader],
    service: _Service,
    answers: tuple,
    tmp_path: Path,
) -> None:
    """받는 중에 엔진이 충돌하면 알림이 바로 뜨고, 카드의 실패 표시와 다음 카드 시작은 그대로여야 한다.

    대기 카드 둘 → ▶ → 첫 엔진 충돌
    -> 엔진 알림 1개 · 칸에 그 기록 · 모달 아님 · 첫 카드 FAILED(엔진 멈춤 사유) · 둘째 카드 RUNNING
    """
    factory = _Factory(partial(PipeEngineTransport, service))
    win = window(factory, cards=2)
    first, second = _cards(win)
    win.downloadButton.click()
    qtbot.waitUntil(lambda: len(service.submissions) == 1, timeout=WAIT_MS)

    _crash(factory.made[0], tmp_path, "first stack")

    qtbot.waitUntil(lambda: len(_notices(win)) == 1, timeout=WAIT_MS)
    qtbot.waitUntil(lambda: len(service.submissions) == 2, timeout=WAIT_MS)
    [notice] = _notices(win)
    assert notice.messageLabel.text() == "The download engine closed unexpectedly."
    assert notice.recordView.toPlainText() == "first stack"
    assert QApplication.activeModalWidget() is None
    assert first.downloadState == DownloadState.FAILED
    assert first.stateMessage.splitlines()[0] == "Download engine stopped · press retry"
    assert second.downloadState == DownloadState.RUNNING


def test_a_second_engine_crash_keeps_the_open_notice(
    qtbot: QtBot,
    window: Callable[..., VodDownloader],
    service: _Service,
    answers: tuple,
    tmp_path: Path,
) -> None:
    """알림이 떠 있는 동안 엔진이 또 충돌하면 창을 더 띄우지 않고 떠 있는 기록을 그대로 두어야 한다.

    대기 카드 둘 → ▶ → 첫 엔진 충돌 → 둘째 엔진 충돌
    -> 두 카드 FAILED · 같은 알림 1개 · 칸은 첫 기록
    """
    factory = _Factory(partial(PipeEngineTransport, service))
    win = window(factory, cards=2)
    second = _cards(win)[1]
    crashes: list[str] = []
    win.downloadViewModel.engineCrashed.connect(crashes.append)
    win.downloadButton.click()
    qtbot.waitUntil(lambda: len(service.submissions) == 1, timeout=WAIT_MS)
    _crash(factory.made[0], tmp_path, "first stack")
    qtbot.waitUntil(lambda: len(_notices(win)) == 1, timeout=WAIT_MS)
    qtbot.waitUntil(lambda: len(service.submissions) == 2, timeout=WAIT_MS)
    [shown] = _notices(win)

    _crash(factory.made[1], tmp_path, "second stack")
    qtbot.waitUntil(lambda: second.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    qtbot.waitUntil(lambda: len(crashes) == 2, timeout=WAIT_MS)
    QApplication.processEvents()

    assert crashes == ["first stack", "second stack"]
    assert _notices(win) == [shown]
    assert shown.recordView.toPlainText() == "first stack"


def test_a_crash_after_the_notice_was_closed_shows_a_new_one(
    window: Callable[..., VodDownloader], service: _Service
) -> None:
    """알림을 닫은 뒤의 엔진 충돌은 새 알림으로 떠야 한다.

    알림(첫 기록) → 닫기 → 바로 다음 충돌 -> 보이는 알림 1개, 칸은 둘째 기록
    """
    win = window(_Factory(partial(PipeEngineTransport, service)), cards=0)
    first = show_engine_crash_notice(win, "first stack")
    assert first is not None and first.isVisible()
    first.close()

    show_engine_crash_notice(win, "second stack")

    assert [notice.recordView.toPlainText() for notice in _notices(win)] == ["second stack"]


def test_engine_notice_shows_beside_the_app_notice(
    window: Callable[..., VodDownloader], service: _Service
) -> None:
    """앞 실행의 앱 충돌 알림이 떠 있어도 엔진 충돌 알림은 떠야 한다.

    앱 알림 → 엔진 알림 -> 보이는 알림 2개
    """
    win = window(_Factory(partial(PipeEngineTransport, service)), cards=0)
    show_crash_notice(win, "app stack")

    show_engine_crash_notice(win, "engine stack")

    shown = {notice.recordView.toPlainText() for notice in _notices(win)}
    assert shown == {"app stack", "engine stack"}


def test_no_notice_after_the_main_window_closed(
    window: Callable[..., VodDownloader], service: _Service
) -> None:
    """메인 창이 숨은 뒤 도착한 엔진 충돌은 알림을 띄우지 않아야 한다.

    메인 창 hide() → 엔진 충돌 -> 알림 없음
    """
    win = window(_Factory(partial(PipeEngineTransport, service)), cards=0)
    win.hide()

    assert show_engine_crash_notice(win, "stack") is None
    assert win.findChildren(CrashNotice) == []


@pytest.mark.parametrize(
    ("code", "texts"),
    [
        (
            "ko_KR",
            [
                "다운로드 엔진 비정상 종료",
                "다운로드 엔진이 비정상 종료되었습니다.",
                "계속 반복되면 로그 폴더의 app.log와 engine.log를 첨부해 버그를 신고해 주세요.",
            ],
        ),
        (
            "en_US",
            [
                "Download engine crash",
                "The download engine closed unexpectedly.",
                "If it keeps happening, report the bug and attach app.log and engine.log "
                "from the logs folder.",
            ],
        ),
    ],
    ids=["ko", "en"],
)
def test_engine_notice_is_in_the_screen_language(
    qtbot: QtBot,
    window: Callable[..., VodDownloader],
    service: _Service,
    qapp: QApplication,
    code: str,
    texts: list[str],
) -> None:
    """엔진 알림의 창 제목 · 첫 줄 · 신고 안내는 화면 언어로 엔진과 두 로그 파일을 가리켜야 한다.

    번역 카탈로그 ko_KR · en_US -> 창 제목 · 첫 줄 · 신고 안내 = texts
    """
    win = window(_Factory(partial(PipeEngineTransport, service)), cards=0)
    translator = QTranslator()
    assert translator.load(main_module.resource_path(f"translations/{code}.qm"))
    qapp.installTranslator(translator)
    try:
        notice = CrashNotice(win, "stack", engine=True)
        shown = [notice.windowTitle(), notice.messageLabel.text(), notice.guideLabel.text()]
        assert shown == texts
    finally:
        qapp.removeTranslator(translator)
