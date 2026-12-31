# ruff: noqa: E402 — 엔진 갈래가 PySide6 import보다 먼저 와야 해서 import가 코드 뒤에 온다 (#825)
import sys
import os

# 엔진 프로세스(--engine)로 뜨면 PySide6 · 화면 모듈을 불러오기 전에 엔진으로 간다 (#825).
# 이 갈래는 맨 위에 둔다 — tests/meta/test_engine_process_no_qt.py가 잰다
if __name__ == "__main__" and "--engine" in sys.argv[1:]:
    from app.download.engine_process import main as engine_main

    # 갇힌 워커 스레드가 남아도 프로세스가 끝나게 os._exit로 끝낸다 — 로그는 main이 닫았다
    os._exit(engine_main(sys.argv[1:]))
# 실행 파일 점검(--engine-check) — 엔진 자식을 띄워 hello/ready를 보고 결과 한 줄을 찍는다 (#825)
if __name__ == "__main__" and "--engine-check" in sys.argv[1:]:
    from app.download.engine_check import run_engine_check

    sys.exit(run_engine_check(sys.argv[1:]))

import logging
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QIcon
from PySide6.QtCore import QTranslator, QLocale

from app.download.engine_process import settle_engine_leftovers
from app.network import stop_waiting_for_retries
from app.views.crash_notice import show_crash_notice
from app.views.main_window import VodDownloader
from app.views.running_instance import RunningAppChoices, answer_other_starts
from app.system import settings
import app.theme as theme
from app.system.crash_diagnostics import crash_if_requested, mark_clean_exit
from app.system.crash_files import install_crash_diagnostics
from app.system.instance_channel import meet_running_app
from app.system.instance_lock import Holder, InstanceLock, adopt
from app.system.log_setup import apply_verbose, setup_logging
from app.system.platform_adapter import enable_responsive_timing
from app.system.thread_handoff import close_worker_signals
from app.system.ui_language import resolve_language
from app.system.user_activity import watch_user_input
from config.config import get_app_version

logger = logging.getLogger(__name__)


def resource_path(relative_path: str) -> str:
    """소스 실행과 Nuitka onefile 빌드 양쪽에서 동작하는 리소스 절대 경로를 반환한다.

    Nuitka onefile은 리소스를 임시 해제 경로에 풀고 __file__도 그 안을 가리키므로,
    CWD가 아니라 이 파일의 위치를 기준으로 해석해야 한다 (#43).
    """
    base_path = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_path, relative_path)


def apply_theme(app, choice: str = "system") -> None:
    """고른 테마(「시스템」이면 감지한 OS 라이트/다크)로 앱 전역 팔레트·스타일시트를 적용한다 (#227 · #649).

    실패해도 앱은 뜬다 — 스타일이 없으면 Qt 기본 외형으로 보일 뿐이고,
    번들에서 리소스가 빠진 채로 나가는 사고(#216)가 다운로드 기능까지
    막을 이유는 없다. 대신 조용히 넘어가지 않고 로그로 남긴다.

    Fusion 고정은 유지한다 — 이 함수가 감지 결과로 채운 팔레트를 그대로
    따르게 하려는 것이 목적인데, 네이티브 스타일(Windows Vista·macOS)은
    팔레트를 상당 부분 무시해 카드 목록 뷰포트 배경만 시스템 기본 밝은
    회색으로 남는 문제가 있었다(#227 실측). Fusion + 감지된 팔레트 조합은
    그 문제를 피하면서도 OS 테마를 따라간다 — 다크로 고정하지만 않으면 된다.

    `theme.build_style()`로 감싸는 이유(#241 후속): Fusion은 콤보 팝업을
    선택 항목이 콤보 라벨과 겹치도록 띄우는데, v2.9.6(네이티브 스타일)은
    항상 아래로 떨어졌다 — 순정 `"Fusion"` 문자열 대신 이 래퍼를 써야
    그 배치 회귀가 같이 안 딸려온다.
    """
    app.setStyle(theme.build_style())

    # 시작 시점 적용과 실행 중 전환이 같은 함수를 탄다 — 경로가 둘이면 하나만 낡는다.
    # 팔레트 먼저 — QSS가 안 덮는 부분(스크롤 영역 뷰포트·컨텍스트 메뉴 등)을 담당한다
    qss_path = resource_path(theme.QSS_RELATIVE_PATH)
    theme.set_theme_choice(app, choice)
    scheme = theme.chosen_scheme(app)
    try:
        theme.apply_color_scheme(app, scheme, qss_path)
    except (OSError, KeyError) as e:
        # 시작 시점 폴백 — apply_color_scheme()은 원자적이라 여기 오면 아무것도 안 바뀐
        # 상태다. 시작 때는 지킬 "옛 테마"가 없으므로 예전과 같이 감지된 스킴의
        # 팔레트만 건다(QSS 없이 Qt 기본 외형, #216 정책). 실행 중 전환은 이 폴백을
        # 타지 않는다 — 실패하면 옛 테마가 그대로 남는다.
        logger.warning("stylesheet load failed (%s): %s — palette only", qss_path, e)
        theme.set_color_scheme(scheme)
        app.setPalette(theme.build_palette())
    theme.follow_os_color_scheme(app, qss_path)


# Qt 표준 문구(QDialogButtonBox·QMessageBox의 OK/Cancel/Yes/No 등)는 우리 .ts가 아니라
# Qt 자체 카탈로그(qtbase_<언어>.qm)가 번역한다(#240 2단계). 그 카탈로그는 PySide6
# 동봉본에 있지만 Nuitka PySide6 플러그인은 QtWebEngine을 쓸 때만 그 폴더를 복사하므로
# 배포본에는 없었다. 필요한 언어 파일만 translations/에 복사해 두고(폴더째 동봉됨) 앱
# 언어에 맞춰 로드한다. 영어는 원문이라 파일이 없고, **파일이 없으면 영어로 남는 것이
# 정상 동작이다** — 앱이 죽어선 안 된다.
#: 설치한 Qt 카탈로그 QTranslator의 파이썬 참조 — 참조가 끊기면 번역기가 파괴돼 번역이 사라진다
_qt_translators: list[QTranslator] = []


def qt_catalog_path(language: str) -> str:
    """언어(`ko_KR` 등)에 맞는 Qt 표준 문구 카탈로그 경로 — `translations/qtbase_<언어코드>.qm`."""
    return resource_path(f"translations/qtbase_{QLocale(language).bcp47Name()}.qm")


def install_qt_catalog(app, language: str) -> QTranslator | None:
    """Qt 자체 카탈로그(qtbase_<언어코드>.qm)를 설치한다. 파일이 없거나 못 읽으면 None.

    설치 순서가 중요하다 — Qt는 **나중에 설치한 번역기를 먼저** 검색한다(실측: 같은
    키를 가진 번역기 둘을 순서를 바꿔 설치하면 항상 나중 것이 이긴다). 우리 번역이
    Qt 카탈로그보다 우선해야 하므로 이 함수는 우리 번역기를 설치하기 **전에** 부른다.
    창을 만들기 전이어야 한다 — 이미 만들어진 버튼 상자는 LanguageChange를 받아야
    다시 번역된다.
    """
    path = qt_catalog_path(language)
    if not os.path.exists(path):
        logger.info("qt catalog not bundled for %s — standard buttons stay in English", language)
        return None
    translator = QTranslator()
    if not translator.load(path):
        logger.warning("qt catalog load failed: %s", path)
        return None
    app.installTranslator(translator)
    _qt_translators.append(translator)
    return translator


def set_language(app_config, translator) -> list[QTranslator]:
    """앱 언어를 정하고 번역기를 설치한다 — 설치 순서: Qt 카탈로그 → 우리 번역(마지막이 우선).

    Returns:
        list: 설치한 번역기를 설치 순서대로. 게이트가 순서를 확인한다.
    """
    installed = []

    # 1. 설정 파일에서 언어 가져오기
    language = app_config.get("language")
    is_language_in_config = language is not None
    logger.debug("config_language : %s", language)
    logger.debug("is_language_in_config : %s", is_language_in_config)

    if not is_language_in_config:
        # 설정 파일에 언어가 없는 경우 시스템 언어 사용
        language = QLocale.system().name()
        logger.debug("local_language : %s", language)
    elif language == "system":
        # 고르지 않은 사용자 — 이번 실행의 시스템 언어로 풀기만 하고 저장하지 않는다(#649)
        language = resolve_language(language)
        logger.debug("system_language : %s", language)

    # 2. 번역 파일 로드 시도
    translation_file = resource_path(f"translations/{language}.qm")
    logger.debug(f"translation_file path: {translation_file}")
    logger.debug("translation_file : %s", os.path.exists(translation_file))

    if os.path.exists(translation_file) and translator.load(translation_file):
        logger.info("translation file load success")
        # Qt 표준 문구 카탈로그를 **먼저** — 나중에 설치한 우리 번역이 먼저 검색된다
        qt_translator = install_qt_catalog(app, language)
        if qt_translator is not None:
            installed.append(qt_translator)
        # 번역 파일 로드 성공
        app.installTranslator(translator)
        installed.append(translator)

        # 설정 파일에 언어가 없었던 경우에만 저장
        if not is_language_in_config:
            app_config["language"] = language
            settings.update_settings({"language": language})
    else:
        logger.warning("translation file load failed")
        # 번역 파일 로드 실패 -> 이번 실행에 한해 기본 언어(en_US) 사용.
        # 실패는 일시적일 수 있으므로 유저가 저장한 language 설정은 덮어쓰지 않는다.
        # 영어는 원문이라 Qt 카탈로그도 없다
        language = "en_US"
        if translator.load(resource_path(f"translations/{language}.qm")):
            app.installTranslator(translator)
            installed.append(translator)
    return installed


def start_notice_app(running: Holder | None) -> list[QTranslator]:
    """이미 켜져 있는 앱을 어떻게 할지 묻는 창을 띄우기 전에 Qt 앱을 만들고 테마 · 언어 · 아이콘을 건다 (#917).

    설정은 켜져 있는 앱이 적어 둔 값을 따른다. 설정 DB는 열지 않는다 — 버전이 다르면 여는 것만으로 켜져 있는
    앱이 쓰는 DB의 버전이 올라갈 수 있다.

    Returns:
        list: 설치한 번역기 — 이어서 켜질 때 떼어 낸다
    """
    global app
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(resource_path("resources/icon.png")))
    apply_theme(app, running.theme if running is not None else "system")
    language = running.language if running is not None else "system"
    return set_language({"language": language}, QTranslator(app))


def end_notice_app(translators: list[QTranslator]) -> None:
    """묻는 창의 번역기를 떼어 낸다 — 이어서 켜는 앱은 자기 설정의 언어로 다시 설치한다."""
    for translator in translators:
        app.removeTranslator(translator)


if __name__ == "__main__":
    # standalone 폴더에 쓸 수 없으면 로그를 만들기 전에 안내하고 끝낸다 (#721)
    settings.stop_if_data_dir_unwritable()
    # 공통 로깅 설정 (콘솔 + logs/ 회전 파일)
    setup_logging()
    # 데이터 폴더마다 하나만 켠다 — 이미 켜져 있으면 그 창을 앞으로 가져오고 끝낸다 (#917). 충돌 기록 정리와
    # 설정 열기보다 먼저 정한다 — 켜져 있는 앱의 파일을 건드리지 않는다
    instance = InstanceLock(settings.data_dir())
    if not instance.claim(get_app_version()):
        choices = RunningAppChoices(start_notice_app, end_notice_app)
        if not meet_running_app(instance, get_app_version(), choices):
            sys.exit(0)
        choices.finish()
    adopt(instance)
    # 충돌 순간의 스택 · 처리되지 않은 예외를 로그 폴더에 남긴다 (#427) — 앱 로그 설정 뒤에 건다
    crash_record = install_crash_diagnostics(settings.logs_dir())
    # 앞 실행이 정리하지 못한 엔진의 충돌 기록 파일을 정리한다 (#885)
    settle_engine_leftovers(settings.logs_dir())
    # CVDV2_DEBUG_CRASH=1일 때만 여기서 일부러 충돌한다 — 실행 파일에서 충돌 기록을 보는 시험 경로
    crash_if_requested()
    # 백그라운드 일이 도는 동안 화면이 굼떠지지 않게 한다 (#309) — Windows에서만 움직인다
    enable_responsive_timing()

    # 켜져 있던 앱을 끝낼지 묻는 창을 띄웠으면 그때 만든 것을 이어 쓴다 (#917)
    app = QApplication.instance() or QApplication(sys.argv)
    # 사용자가 조작하는 동안에는 색인 해석이 조각 사이에서 쉰다 (#309) — 그 "조작 중"을 지켜본다
    watch_user_input(app)

    # 설정 열기 — DB 버전을 올리고(처음이면 옛 설정 파일을 가져온다) 깨진 행을 고친다 (#475)
    # 테마보다 먼저 연다 — 첫 화면부터 고른 테마로 그린다 (#649)
    app_config = settings.open_settings()
    apply_verbose(app_config["verboseLog"])  # 여기까지는 DEBUG로 남긴다(#649)

    # 전역 스타일시트 — 위젯이 만들어지기 전에 적용해야 첫 렌더부터 반영된다 (#227)
    # 실행 중 OS 테마 전환 추종은 apply_theme() 안에서 함께 건다 — #227 때는
    # 카드가 위젯별 setStyleSheet이라 반쪽만 갈아입어 뺐고(SPEC §8.5), #242로
    # 카드가 전역 .qss로 옮겨 온 뒤 "시작부터 라이트"와 "다크→라이트 전환"의
    # 렌더가 같은지를 게이트(tests/app/gui/test_theme_switch.py)로 재고 재도입했다.
    apply_theme(app, app_config["theme"])

    # 번역 시스템 초기화
    translator = QTranslator()

    set_language(app_config, translator)

    # 아이콘도 번역과 같은 기준(__file__)으로 해석한다 (#43)
    icon_path = resource_path("resources/icon.png")
    app.setWindowIcon(QIcon(icon_path))
    # 메인 UI 실행
    ex = VodDownloader()
    if crash_record is not None:
        show_crash_notice(ex, crash_record)  # 메인 창이 뜬 뒤에 알린다 (#882)
    # 또 켠 앱의 요청에 답한다 — 창이 뜬 뒤부터 (#917)
    answer_other_starts(ex, instance, app_config["language"], app_config["theme"])
    ex.updateCheck.checkAtStart()  # 새 버전 확인 — 워커 스레드가 읽어 시작을 막지 않는다 (#919)
    exit_code = app.exec()
    stop_waiting_for_retries()  # 다시 보내기를 기다리는 조회가 앱을 닫는 것을 늦추지 않게 한다 (#934)
    close_worker_signals()  # Qt 객체가 지워지는 동안 워커 스레드가 시그널을 내면 충돌한다 (#928)
    mark_clean_exit()
    sys.exit(exit_code)
