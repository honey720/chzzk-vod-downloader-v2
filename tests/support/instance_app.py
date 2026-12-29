"""앱 진입점을 별도 프로세스로 돌리는 테스트용 실행 — 상태를 표준 출력에 적고 명령 파일을 읽는다 (#917).

인자: 저장소 루트 · 명령 파일. 환경 변수:

- ``TEST_VERSION``: 앱 버전 대신 쓸 값
- ``TEST_CHOICE``: 묻는 창에서 고를 것 — ``end``면 끝내기, 그 밖은 닫기
- ``TEST_ANSWER_SECONDS``: 켜져 있는 앱의 답을 기다리는 한도(초)

출력하는 줄: ``ready``(메인 창이 뜸) · ``front <최소화였는지> <최소화인지>`` · ``notice <글>`` · ``engine <pid>`` ·
``release-check``(새 버전 확인 — GitHub에 요청하지 않고 연결 실패로 답한다, #919) ·
``done <명령>``. 명령: ``minimize`` · ``engine`` · ``hang`` · ``close`` · ``slow-close``.
"""

import os
import runpy
import sys
import time

root, command_file = sys.argv[1], sys.argv[2]
sys.path.insert(0, root)

import config.config as config  # noqa: E402

if "TEST_VERSION" in os.environ:
    config.get_app_version = lambda: os.environ["TEST_VERSION"]

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from app.system import instance_channel, release_check, settings  # noqa: E402
from app.viewmodels import download_viewmodel  # noqa: E402
from app.views.main_window import VodDownloader  # noqa: E402
from app.views.running_instance import RunningAppNotice  # noqa: E402

if "TEST_ANSWER_SECONDS" in os.environ:
    instance_channel.ANSWER_SECONDS = float(os.environ["TEST_ANSWER_SECONDS"])


def say(*words: object) -> None:
    # 줄 바꿈까지 한 번에 쓴다 — 새 버전 확인은 워커 스레드에서 적어 줄이 섞일 수 있다
    sys.stdout.write(" ".join(map(str, words)) + "\n")
    sys.stdout.flush()


def no_release() -> release_check.Release:
    """이 프로세스에는 네트워크 가드가 없다 — 요청 대신 부른 것만 적는다 (#919)."""
    say("release-check")
    raise release_check.ReleaseCheckError(release_check.CheckFailure.OFFLINE, "test")


release_check.fetch_latest_release = no_release


bring_to_front = VodDownloader._bringToFront


def told_front(window: VodDownloader) -> None:
    before = window.isMinimized()
    bring_to_front(window)
    say("front", before, window.isMinimized())


def answered_exec(notice: RunningAppNotice) -> int:
    """창을 실제로 띄워 이벤트 루프를 돌리고, 정해 둔 버튼을 누른다."""
    label = notice.findChild(QLabel)
    say("notice", label.text().replace("\n", "|"))
    ends = os.environ.get("TEST_CHOICE") == "end" and notice.endButton.isVisibleTo(notice)
    button = notice.endButton if ends else notice.closeButton
    QTimer.singleShot(0, button.click)
    return notice_exec(notice)


VodDownloader._bringToFront = told_front
notice_exec = RunningAppNotice.exec
RunningAppNotice.exec = answered_exec
kept = []  # 띄운 엔진 전송 — 놓으면 파이프가 닫혀 엔진이 스스로 끝난다


def main_window() -> VodDownloader:
    [window] = [w for w in QApplication.topLevelWidgets() if isinstance(w, VodDownloader)]
    return window


def obey() -> None:
    """명령 파일이 있으면 읽고 지운 뒤 그 명령을 한다."""
    try:
        with open(command_file, encoding="ascii") as f:
            command = f.read()
        os.remove(command_file)
    except OSError:
        return
    if command == "minimize":
        main_window().showMinimized()
    elif command == "engine":
        kept.append(download_viewmodel._child_or_in_process(settings.data_dir()))
        say("engine", kept[-1].process.pid)
    say("done", command)
    if command == "hang":
        time.sleep(600)
    elif command == "close":
        main_window().close()
    elif command == "slow-close":
        main_window().close()
        time.sleep(3)  # 엔진을 끝내느라 닫힌 뒤에도 잠금을 쥔 앱의 자리


real_exec = QApplication.exec


def exec_and_obey(*_args: object) -> int:
    timer = QTimer()
    timer.setInterval(20)
    timer.timeout.connect(obey)
    timer.start()
    QTimer.singleShot(0, lambda: say("ready"))
    return real_exec()


QApplication.exec = exec_and_obey
entry = os.path.join(root, "CVDv2.py")
sys.argv = [entry]
runpy.run_path(entry, run_name="__main__")
