"""새 버전 확인의 상태 (#919) — 요청 자리(`fetch_latest_release`)만 대역이고 워커 스레드는 실제로 돈다."""

import logging
import threading
from collections.abc import Callable

import pytest
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

import config.config as config
from app.system import release_check
from app.system.release_check import CheckFailure, Release, ReleaseCheckError
from app.viewmodels.update_check import CheckState, UpdateCheck
from tests.support.settings_db import read_settings, write_settings

WAIT_MS = 5000  # 워커 스레드의 답을 기다리는 한도(ms)
NEW = Release("9.1.0", "https://github.com/honey720/chzzk-vod-downloader-v2/releases/tag/v9.1.0")
OFFLINE = ReleaseCheckError(CheckFailure.OFFLINE, "ConnectionError")


class Source:
    """`fetch_latest_release` 대역 — 부른 횟수 · 스레드를 적고, `gate`가 열릴 때까지 답을 미룬다."""

    def __init__(self) -> None:
        self.outcome: Release | Exception = NEW
        self.threads: list[threading.Thread] = []
        self.gate = threading.Event()
        self.gate.set()

    def __call__(self) -> Release:
        self.threads.append(threading.current_thread())
        assert self.gate.wait(WAIT_MS / 1000)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> Source:
    """지금 버전 9.0.0, 최신 릴리즈 9.1.0."""
    made = Source()
    monkeypatch.setattr(release_check, "fetch_latest_release", made)
    monkeypatch.setattr(config, "get_app_version", lambda: "9.0.0")
    return made


@pytest.fixture
def settle(qtbot: QtBot) -> Callable[[UpdateCheck], None]:
    """도는 확인이 끝날 때까지 기다리는 함수."""

    def wait(updates: UpdateCheck) -> None:
        qtbot.waitUntil(lambda: updates.state is not CheckState.CHECKING, timeout=WAIT_MS)

    return wait


def test_the_start_check_reads_once_without_blocking(
    source: Source, settle: Callable[[UpdateCheck], None]
) -> None:
    """켤 때의 확인은 답을 기다리지 않고 돌아오고, 결과는 메인 스레드로 와야 한다.

    답을 막아 둠 -> checkAtStart가 돌아온 때 CHECKING, 답을 풀면 DONE · 알림 9.1.0,
    읽은 스레드 1개 ≠ 메인 스레드, 답을 푼 뒤 changed 1번 · 받은 스레드 = 메인 스레드
    """
    updates = UpdateCheck()
    heard: list[threading.Thread] = []
    updates.changed.connect(lambda: heard.append(threading.current_thread()))
    source.gate.clear()
    updates.checkAtStart()
    assert updates.state is CheckState.CHECKING
    assert updates.notice() is None
    heard.clear()
    source.gate.set()
    settle(updates)
    assert (updates.state, updates.notice()) == (CheckState.DONE, NEW)
    assert len(source.threads) == 1
    assert source.threads[0] is not threading.main_thread()
    assert heard == [threading.main_thread()]


def test_the_start_check_sends_nothing_when_turned_off(
    qapp: QApplication, source: Source, settle: Callable[[UpdateCheck], None]
) -> None:
    """켤 때 확인하기를 끄면 켤 때는 읽지 않고, 「지금 확인」은 그대로 읽어야 한다.

    checkUpdates False -> checkAtStart 뒤 읽기 0번 · UNKNOWN, checkNow 뒤 읽기 1번
    """
    write_settings({"checkUpdates": False})
    updates = UpdateCheck()
    updates.checkAtStart()
    assert updates.state is CheckState.UNKNOWN
    updates.checkNow()
    settle(updates)
    assert len(source.threads) == 1


@pytest.mark.parametrize("outcome", [OFFLINE, RuntimeError("unexpected")])
def test_a_failed_start_check_only_leaves_a_log(
    source: Source,
    settle: Callable[[UpdateCheck], None],
    caplog: pytest.LogCaptureFixture,
    outcome: Exception,
) -> None:
    """켤 때의 확인이 실패하면 상태가 확인 전으로 돌아가고 로그만 남아야 한다.

    연결 실패 · 예상 못 한 예외 -> UNKNOWN, failure None, 알림 None, update_check 로그 1건 이상
    """
    source.outcome = outcome
    updates = UpdateCheck()
    with caplog.at_level(logging.INFO):
        updates.checkAtStart()
        settle(updates)
    assert (updates.state, updates.failure, updates.notice()) == (CheckState.UNKNOWN, None, None)
    assert "app.viewmodels.update_check" in {record.name for record in caplog.records}


def test_a_failed_manual_check_keeps_the_reason(
    source: Source, settle: Callable[[UpdateCheck], None]
) -> None:
    """「지금 확인」이 실패하면 까닭이 남고, 앞서 읽은 릴리즈의 알림은 그대로여야 한다.

    성공 → 연결 실패 -> FAILED · OFFLINE · 알림 9.1.0, 다시 성공 -> DONE · failure None
    """
    updates = UpdateCheck()
    updates.checkNow()
    settle(updates)
    source.outcome = OFFLINE
    updates.checkNow()
    settle(updates)
    assert (updates.state, updates.failure) == (CheckState.FAILED, CheckFailure.OFFLINE)
    assert updates.notice() == NEW
    source.outcome = NEW
    updates.checkNow()
    settle(updates)
    assert (updates.state, updates.failure) == (CheckState.DONE, None)


def test_checking_while_the_start_check_runs_shares_the_request(
    source: Source, settle: Callable[[UpdateCheck], None]
) -> None:
    """켤 때의 확인이 도는 중에 「지금 확인」을 누르면 요청을 더 보내지 않고 실패를 보여야 한다.

    켤 때의 답을 막아 둔 채 checkNow, 답 = 연결 실패 -> 읽기 1번, FAILED
    """
    source.outcome = OFFLINE
    source.gate.clear()
    updates = UpdateCheck()
    updates.checkAtStart()
    updates.checkNow()
    source.gate.set()
    settle(updates)
    assert len(source.threads) == 1
    assert updates.state is CheckState.FAILED


def test_a_worker_that_cannot_start_ends_the_check(
    source: Source, settle: Callable[[UpdateCheck], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """워커 스레드를 시작하지 못하면 예외 없이 확인이 끝나고 다시 확인할 수 있어야 한다.

    Thread.start가 RuntimeError -> checkAtStart 뒤 UNKNOWN, checkNow 뒤 FAILED, changed 1번씩,
    start가 돌아오면 checkNow -> DONE
    """

    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    updates = UpdateCheck()
    heard: list[CheckState] = []
    updates.changed.connect(lambda: heard.append(updates.state))
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refuse)
        updates.checkAtStart()
        updates.checkNow()
    assert heard == [CheckState.UNKNOWN, CheckState.FAILED]
    updates.checkNow()
    settle(updates)
    assert (updates.state, updates.failure) == (CheckState.DONE, None)


@pytest.mark.parametrize("current", ["9.1.0", "9.2.0", "9.2.0-rc1", "10.0.0+dev.gabc"])
def test_no_notice_without_a_newer_release(
    source: Source,
    settle: Callable[[UpdateCheck], None],
    monkeypatch: pytest.MonkeyPatch,
    current: str,
) -> None:
    """지금 버전이 최신 정식과 같거나 더 높으면 알리지 않아야 한다.

    최신 9.1.0, 지금 = 매개변수 -> DONE, 알림 None
    """
    monkeypatch.setattr(config, "get_app_version", lambda: current)
    updates = UpdateCheck()
    updates.checkAtStart()
    settle(updates)
    assert (updates.state, updates.notice()) == (CheckState.DONE, None)


def test_a_dismissed_version_stays_dismissed_until_the_next_one(
    source: Source, settle: Callable[[UpdateCheck], None]
) -> None:
    """닫은 알림은 다음 실행에서도 같은 버전으로 뜨지 않고, 더 새 버전이면 떠야 한다.

    9.1.0 닫음 -> 새 UpdateCheck의 알림 None(hasNewer는 참), 최신이 9.1.1이면 알림 9.1.1
    """
    updates = UpdateCheck()
    updates.checkAtStart()
    settle(updates)
    updates.dismiss()
    assert updates.notice() is None
    assert read_settings() == {"dismissedUpdate": "9.1.0"}

    again = UpdateCheck()
    again.checkAtStart()
    settle(again)
    assert again.hasNewer() and again.notice() is None

    source.outcome = Release("9.1.1", NEW.page)
    again.checkNow()
    settle(again)
    assert again.notice() == source.outcome
