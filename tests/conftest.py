"""pytest 공통 설정.

저장소 루트를 import 경로에 추가해 `content`, `download` 등 최상위 모듈을
어느 위치에서 pytest를 실행하든 import할 수 있게 한다.
"""

import ctypes
import faulthandler
import gc
import logging
import os
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pluggy
import pycurl
import pytest
import requests.adapters

# 전역 QSS 픽스처(app.setStyle(theme.build_style()) 등)를 테스트 하나를
# 넘어 살려두면 macOS CI에서만 프로세스 종료 시점에 SIGSEGV(exit code
# 139)가 난다(#242) — Python 예외가 아니라 네이티브 크래시라 기본적으로는
# 스택이 안 남는다. faulthandler를 세션 시작부터 켜 두니 실제로 크래시
# 스택을 한 번 잡았다 — pytest 자체의 세션 종료 강제 GC
# (_pytest/unraisableexception.py::gc_collect_harder) 도중에 죽는다.
# 상시 켜 둬서 다음에 재발해도 CI 로그만으로 실마리를 잡을 수 있게 한다.
# 상세 경계·가설은 tests/app/gui/test_widget_theme.py의
# `_apply_dark_card_qss` 픽스처 docstring 참고.
faulthandler.enable()

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.qt_platform import NATIVE_SWITCH  # noqa: E402
from tests.qt_platform import apply as apply_qt_platform_defaults  # noqa: E402
from tests.qt_platform import start_worker_display  # noqa: E402

# 로컬 테스트가 Qt 창을 실제 화면에 띄우지 않게 한다 (#399) — 값을 정하지 않은 로컬 실행만
# offscreen으로(CVDV2_TEST_NATIVE=1이면 실제 플랫폼, CI · 이미 정한 값은 그대로). Qt는 앱을 만들 때
# 이 값을 읽으므로 어느 테스트 모듈이 앱을 만들기 전, 여기서 정한다
apply_qt_platform_defaults(os.environ, sys.platform)
# Linux CI의 xdist 워커는 워커마다 따로 Xvfb를 쓴다 (#592) — 한 X 서버를 함께 쓰면 다른 워커의
# activateWindow()가 이 워커 창의 초점을 빼앗는다. 그 밖의 실행에서는 아무것도 하지 않는다
start_worker_display(os.environ, sys.platform)

import app.system.settings as settings_module  # noqa: E402 — sys.path 삽입 후에 와야 한다
import app.system.motion_preference as motion_preference  # noqa: E402
import app.system.card_store as card_store  # noqa: E402
import app.system.ui_language as ui_language  # noqa: E402
import app.viewmodels.card_display as card_display  # noqa: E402
import core.sources.hls_aes_downloader as hls_aes_module  # noqa: E402
import core.sources.m3u8_downloader as m3u8_module  # noqa: E402
from core.utils.paths import temp_dir_for  # noqa: E402
from tests.console_window import install as hide_console_windows  # noqa: E402

# Windows에서 테스트가 띄우는 자식 프로세스가 콘솔 창을 띄우지 않게 한다 (#399) — 수집 중의
# 호출도 덮도록 모듈을 읽을 때 건다. creationflags를 직접 준 호출(제품의 ffmpeg 등)은 그대로다
hide_console_windows(subprocess, sys.platform)

# ============ OS 창 활성을 바꾸는 테스트 (#523) ============
# 창 최소화 · 최소화 풀기 · activateWindow는 실제 화면에서 OS의 포그라운드 창을 바꾼다 — 같은 화면의
# 다른 xdist 워커(다른 프로세스) 창도 활성을 잃거나 얻는다. 활성만 바뀌어도 렌더가 달라지는 위젯이 있어
# (헤더 저장 위치 · 정렬 버튼) 그 워커의 렌더 비교 · 포커스 테스트가 실패한다. 프로세스마다 활성이 따로인
# offscreen과 CI에서는 그대로 돌고, 실제 화면 병렬(CVDV2_TEST_NATIVE=1 · xdist 워커)에서만 건너뛴다 —
# 그 테스트는 실제 화면 직렬(`-m os_window`, `-n` 없이)로 따로 돌린다.
OS_WINDOW_MARK = "os_window"  # OS 창 활성 · 최소화를 바꾸는 테스트 표시


# ============ 벤치마크 테스트 (#793) ============
# tests/bench/ 아래 테스트는 측정값을 junit 속성으로 내보내는 벤치마크다 — 시간이 오래 걸려 일반 실행 · CI에서는
# 돌지 않고 CVDV2_BENCH=1일 때만 돈다. CI 워크플로를 바꾸지 않고 일반 `uv run pytest`에서도 빠지도록
# `-m "not bench"` 대신 여기서 건너뛴다
BENCH_MARK = "bench"  # 벤치마크 테스트 표시 — tests/bench/ 아래 테스트에 저절로 붙는다
BENCH_SWITCH = "CVDV2_BENCH"  # 값이 "1"일 때만 벤치마크 테스트를 돌린다
BENCH_DIR = Path(__file__).resolve().parent / "bench"  # 벤치마크 테스트 자리


def pytest_configure(config: pytest.Config) -> None:
    """`os_window` · `bench` 표시를 등록한다."""
    config.addinivalue_line(
        "markers",
        f"{OS_WINDOW_MARK}: OS 창 활성 · 최소화를 바꾼다 — 실제 화면 병렬 실행에서는 건너뛴다",
    )
    config.addinivalue_line(
        "markers",
        f"{BENCH_MARK}: 벤치마크 — {BENCH_SWITCH}=1일 때만 돈다(#793)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """벤치마크 테스트를 표시 · 건너뛰고, 실제 화면 병렬 실행이면 `os_window` 테스트를 건너뛴다.

    `tests/bench/` 아래 테스트에는 `bench` 표시를 붙이고, `CVDV2_BENCH=1`이 아니면 건너뛴다(#793). 표시를
    파일마다 손으로 달지 않아도 그 자리에 두기만 하면 일반 실행에서 빠진다.
    """
    skip_bench = pytest.mark.skip(reason=f"벤치마크 — {BENCH_SWITCH}=1일 때만 돈다")
    for item in items:
        if item.path.is_relative_to(BENCH_DIR):
            item.add_marker(BENCH_MARK)
        if item.get_closest_marker(BENCH_MARK) and os.environ.get(BENCH_SWITCH) != "1":
            item.add_marker(skip_bench)
    if os.environ.get(NATIVE_SWITCH) != "1" or not os.environ.get("PYTEST_XDIST_WORKER"):
        return
    skip = pytest.mark.skip(
        reason="실제 화면 병렬에서는 다른 워커 창의 활성을 바꾼다 — -m os_window를 -n 없이 따로 돌린다"
    )
    for item in items:
        if item.get_closest_marker(OS_WINDOW_MARK):
            item.add_marker(skip)


# 외부 API 응답을 흉내 내는 픽스처 파일 저장 위치
MOCK_RESPONSES_DIR = Path(__file__).resolve().parent / "fixtures" / "mock_responses"


@pytest.fixture
def load_mock_response() -> Callable[[str], str]:
    """mock_responses 디렉토리의 픽스처 파일 내용을 문자열로 읽어 오는 헬퍼를 반환한다."""

    def _load(name: str) -> str:
        return (MOCK_RESPONSES_DIR / name).read_text(encoding="utf-8")

    return _load


# ============ 테스트 네트워크 가드 (#275) ============
# 규칙 "외부 API 실호출 금지"는 글로만 있었다 — 차단은 파일마다 세션 함수를
# 문자열로 monkeypatch하는 방식이고, 그것이 실제로 막는지는 아무도 재지 않았다.
# 실측: 유효한 차단 한 줄만 빠져도 카드의 썸네일·크기 조회 스레드가 예외를
# 삼켜 요청이 나가려 하는데도 테스트는 초록이었다. 그래서 경계 하나에서 막고
# (예외), 시도가 있었다는 사실을 남기고(기록), 테스트 끝에 0건을 단언한다.
#
# ⚠️ 예외만으로는 부족하다. 예외는 요청이 실제로 외부에 나가는 것을 막을 뿐이고,
# 기록과 단언이 "시도가 있었다"를 드러내는 장치다. 둘이 없으면 이 가드는
# 아무것도 안 잰다.
#
# 기록은 워커 스레드에서도 일어나므로 락으로 보호한다. 옵트아웃(마커·허용
# 목록)은 두지 않는다 — 지금 시도가 0건이라 예외가 필요한 자리가 없다.


class NetworkAttemptBlocked(RuntimeError):
    """테스트 네트워크 가드가 나가는 연결을 막았다 — 요청은 외부로 나가지 않았다."""


class _NetworkGuard:
    """나가는 연결의 시도를 막고 (어느 테스트가, 어디로) 기록한다. 스레드 안전."""

    def __init__(self) -> None:
        """기록 리스트와 그것을 지키는 락, 그리고 시도를 귀속시킬 현재 테스트 이름을 준비한다."""
        self._lock = threading.Lock()
        self._attempts: list[tuple[str, str]] = []
        self.current_test = "<세션 setup>"

    def record(self, target: str) -> None:
        """시도 하나를 남기고 예외로 막는다. 워커 스레드에서도 불린다."""
        with self._lock:
            self._attempts.append((self.current_test, target))
        raise NetworkAttemptBlocked(f"테스트 네트워크 가드: 외부 연결 차단 — {target}")

    def take(self) -> list[tuple[str, str]]:
        """지금까지의 시도를 꺼내고 비운다 — 테스트 끝 단언과 가드 자체 테스트가 쓴다."""
        with self._lock:
            taken, self._attempts = self._attempts, []
        return taken


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})  # libcurl이 닿아도 되는 주소


def _is_loopback(host: str) -> bool:
    """이 머신 안으로만 가는 주소인지 — 테스트가 띄운 로컬 서버만 허용한다."""
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


def _guarded_curl(guard: "_NetworkGuard") -> type:
    """libcurl 요청을 가드에 태우는 ``pycurl.Curl`` 하위 클래스를 만든다 (#396).

    libcurl은 파이썬 socket을 쓰지 않아 위의 socket 차단을 지나지 않는다. 그래서 요청 주소를
    정할 때(URL)와 소켓을 열 때(리다이렉트 · 프록시 포함) 두 자리에서 본다 — 루프백이 아니면
    기록하고 막는다. 전송이 handle을 다시 쓰며 ``reset()``을 불러도 소켓 자리를 다시 건다.
    """

    def open_socket(purpose: int, address: tuple) -> socket.socket | int:
        family, socktype, protocol, target = address
        if not _is_loopback(str(target[0])):
            try:
                guard.record(f"curl socket {target[0]}:{target[1]}")
            except NetworkAttemptBlocked:
                return pycurl.SOCKET_BAD
        return socket.socket(family, socktype, protocol)

    class GuardedCurl(pycurl.Curl):
        def __init__(self) -> None:
            super().__init__()
            super().setopt(pycurl.OPENSOCKETFUNCTION, open_socket)

        def reset(self) -> None:
            super().reset()
            super().setopt(pycurl.OPENSOCKETFUNCTION, open_socket)

        def setopt(self, option, value) -> None:
            if option == pycurl.URL:
                host = (urlsplit(value).hostname or "").strip("[]")
                if not _is_loopback(host):
                    try:
                        guard.record(f"curl GET {value}")
                    except NetworkAttemptBlocked:
                        value = "http://127.0.0.1:9/"  # discard 포트 — 닿지 않고 연결 오류로 끝난다
            super().setopt(option, value)

    return GuardedCurl


def _describe_socket_target(address) -> str:
    """socket 주소 튜플을 `socket host:port`로 — 기록·실패 메시지용. 쿠키·헤더는 없다."""
    try:
        host, port = address[0], address[1]
        return f"socket {host}:{port}"
    except (TypeError, IndexError):
        return f"socket {address!r}"


@pytest.fixture(scope="session", autouse=True)
def network_guard() -> Iterator[_NetworkGuard]:
    """세션 내내 socket 연결과 requests 어댑터 전송을 막는다 — 요청은 외부로 나가지 않는다.

    차단은 **되돌리지 않는다.** 세션이 끝나면 프로세스도 끝나므로 복원할 이유가
    없고, 복원하는 그 순간이 아직 살아 있는 워커가 실제로 나갈 수 있는 유일한
    틈이다. 세션 끝에는 마지막 테스트의 끝 단언 뒤에 일어난 시도를 받아내기
    위해 잔여 기록을 한 번 더 단언한다.
    """
    guard = _NetworkGuard()

    def blocked_connect(self, address, *args, **kwargs) -> None:
        """socket.socket.connect / connect_ex 자리 — 주소를 기록하고 연결 없이 예외."""
        guard.record(_describe_socket_target(address))

    def blocked_create_connection(address, *args, **kwargs) -> None:
        """socket.create_connection 자리 — urllib3 등 고수준 경로가 여기로 온다."""
        guard.record(_describe_socket_target(address))

    def blocked_send(self, request, *args, **kwargs) -> None:
        """requests HTTPAdapter.send 자리 — 소켓에 닿기 전, 메서드와 URL만 기록하고 예외."""
        guard.record(f"{request.method} {request.url}")

    socket.socket.connect = blocked_connect
    socket.socket.connect_ex = blocked_connect
    socket.create_connection = blocked_create_connection
    requests.adapters.HTTPAdapter.send = blocked_send
    pycurl.Curl = _guarded_curl(guard)  # libcurl 전송(#396)도 루프백 밖으로 나가지 않는다
    yield guard
    # 마지막 테스트의 끝 단언 뒤에 일어난 시도는 여기서만 받아낼 수 있다
    leftover = guard.take()
    assert not leftover, "세션 종료 시점의 외부 연결 시도 %d건 (차단됨): %s" % (
        len(leftover),
        "; ".join(f"{test} → {target}" for test, target in leftover),
    )


@pytest.fixture(autouse=True)
def _no_network_attempts(network_guard, request) -> Iterator[None]:
    """테스트가 끝나면 그 사이의 연결 시도가 0건임을 단언한다 — 예외를 삼킨 스레드가 있어도 드러난다."""
    network_guard.current_test = request.node.nodeid
    yield
    attempts = network_guard.take()
    assert not attempts, "테스트 중 외부 연결 시도 %d건 (차단됨): %s" % (
        len(attempts),
        "; ".join(f"{test} → {target}" for test, target in attempts),
    )


# ============ 전역 설정 격리 (#199 · #475) ============
# 개별 테스트가 앱 데이터 폴더(설정 DB · logs/)를 각자 격리하지 않으면
# app.views.main_window.VodDownloader 등 앱 계층을 실배선으로 태우는
# 테스트가 실유저 설정을 조용히 덮어쓴다(#475 전에는 config.json, 지금은 설정 DB) — #150이 만든 경로 찾기
# 로깅 테스트가 그 배선을 탔는데, #166이 같은 지점("입력 확정"·"창 닫기")에
# 실제 저장까지 발동하는 보존 로직을 얹으면서 오염이 시작됐다. #166은
# 자기가 새로 만든 테스트만 메모리로 격리했고, 먼저 있던 테스트는 새는
# 지점으로 남았다(tests/app/logic/test_path_action_logging.py::window). 개별
# 수정 대신 전역 autouse로 막아, 다음에 또 새 진입점이 생겨도 기본이
# 안전하게 유지되게 한다. 개별 테스트가 이미 갖고 있는 자체 격리
# (config_store 등, 저장 이력 검증 같은 자기 목적이 있다)는 그대로 둔다 —
# 같은 값으로 다시 monkeypatch되어도 무해하다.
@pytest.fixture(autouse=True)
def _isolate_real_config(tmp_path, monkeypatch) -> None:
    """모든 테스트에서 앱 데이터 폴더(설정 DB · 옛 config.json · logs/)를 임시 위치로 돌린다.

    메모리 모드(코드가 모르는 DB 버전)도 테스트마다 끈다 — 앞 테스트가 켠 채 남으면 뒤 테스트가
    DB 대신 메모리를 잰다.
    """
    isolated_dir = tmp_path / "_isolated_config"
    monkeypatch.setattr(settings_module, "DATA_DIR", str(isolated_dir))
    monkeypatch.setattr(settings_module, "_memory", None)


@pytest.fixture
def restores_cards() -> None:
    """이 픽스처를 쓰는 테스트의 메인 창은 카드를 저장하고 되살린다 (#228)."""


@pytest.fixture(autouse=True)
def _no_saved_cards(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """메인 창이 카드를 저장하지도 되살리지도 않게 한다 — 저장을 재는 테스트는 `restores_cards`를 쓴다 (#228).

    한 테스트가 메인 창을 여러 번 만들면 뒤에 만든 창이 앞 창의 카드를 되살려 카드 수가 달라진다. 카드를
    수백 장 넣는 테스트는 한 장마다 디스크에 쓰느라 느린 디스크에서 시간 제한을 넘는다.
    """
    if "restores_cards" not in request.fixturenames:
        monkeypatch.setattr(card_store, "available", lambda: False)


@pytest.fixture(autouse=True)
def _reset_card_display() -> Iterator[None]:
    """카드 화면 설정(`card_display`)의 읽어 둔 값을 테스트 앞뒤로 비운다 (#554).

    비우지 않으면 앞 테스트가 고른 진행 표시 · 썸네일 모양이 뒤 테스트의 카드에 남는다.
    """
    card_display.use(None)
    yield
    card_display.use(None)


@pytest.fixture(autouse=True)
def _pin_os_animations(monkeypatch: pytest.MonkeyPatch) -> None:
    """OS 애니메이션 설정 읽기(`motion_preference.system_animations`)를 켬으로 고정한다 (#645).

    고정하지 않으면 애니메이션을 고르지 않은 테스트의 카드가 그 머신의 OS 설정(러너의 접근성 설정 ·
    gsettings 유무)을 따른다. OS 읽기는 tests/app/logic/test_motion_preference.py가 갈래마다 잰다.
    """
    monkeypatch.setattr(motion_preference, "system_animations", lambda: True)


@pytest.fixture(autouse=True)
def _pin_system_language(monkeypatch: pytest.MonkeyPatch) -> None:
    """시스템 언어 읽기(`ui_language.system_language`)를 영어로 고정한다 (#649).

    고정하지 않으면 언어를 고르지 않은 테스트의 설정 창이 그 머신의 화면 언어를 보인다. OS 읽기는
    tests/app/logic/test_ui_language.py가 갈래마다 잰다.
    """
    monkeypatch.setattr(ui_language, "system_language", lambda: "en_US")


@pytest.fixture(autouse=True)
def _keep_root_log_level() -> Iterator[None]:
    """루트 로거 레벨을 테스트 끝에 되돌린다 (#649).

    설정 창 저장 · 초기화가 본 창에서 루트 레벨을 바꾼다 — 되돌리지 않으면 뒤 테스트의 로그 캡처가 앞 테스트의
    레벨을 잰다.
    """
    root = logging.getLogger()
    level = root.level
    yield
    root.setLevel(level)


# ============ 전역 choose_temp_dir 격리 (#192) ============
# choose_temp_dir(core/utils/paths.py)은 실제로 파일을 써서(fsync 포함)
# 속도를 재는 실 디스크 I/O다 — 격리하지 않으면 M3U8Downloader·
# HlsAesDownloader를 생성하는 기존 테스트 수십 건이 매번 이 프로브를
# 타 스위트가 느려지고, tmp_path와 시스템 임시 폴더가 우연히 같은
# 볼륨이 아닌 CI 환경에서는 판정이 흔들려 임시 폴더 위치가 테스트마다
# 달라질 수 있다(재현성 상실). #192 기능 자체를 검증하는 테스트
# (tests/core/sources/test_choose_temp_dir.py)만 이 픽스처를 지역적으로
# 되돌려(monkeypatch로 실제 choose_temp_dir를 복원) 실 프로브를 태운다.
@pytest.fixture(autouse=True)
def _isolate_choose_temp_dir(monkeypatch) -> None:
    """기본은 임시 폴더를 산출물 폴더에 그대로 두는 기존 동작으로 고정한다."""

    def _default_temp_dir(output_path: str) -> str:
        return temp_dir_for(output_path)

    monkeypatch.setattr(m3u8_module, "choose_temp_dir", _default_temp_dir)
    monkeypatch.setattr(hls_aes_module, "choose_temp_dir", _default_temp_dir)


# ============ 테스트가 만든 최상위 위젯 파괴 (#270) ============
# 테스트가 띄운 창·카드를 아무도 파괴하지 않으면 세션 내내 누적되고(파일 몇 개
# 지나면 최상위 창 140개), GUI 파일마다 있는 autouse 전역 스타일 픽스처
# (setStyle·setPalette·setStyleSheet)가 살아 있는 위젯 전부를 다시 폴리시한다 —
# 뒤로 갈수록 건당 setup이 길어져 스위트 시간의 85%가 setup이었다. 같은 누적이
# 종료 크래시(#243)의 확인된 경로이기도 하다(#248: close()만 한 창을 다음
# setStyle이 폴리시하다 죽는다).
#
# ⚠️ close()로는 부족하다 — 창은 숨은 채 살아 있다. deleteLater()도 부족하다 —
# 같은 이벤트 루프 층에서 부른 processEvents()는 DeferredDelete를 배달하지
# 않는다. sendPostedEvents(None, DeferredDelete)가 실제 파괴 지점이다.
#
# ⚠️ 이 정리는 깨져도 아무도 모른다 — 그냥 다시 느려질 뿐이고 느린 것은 결함으로
# 읽히지 않는다. 그래서 정리한 뒤 "최상위 위젯 0"을 스스로 단언한다. 남으면 어느
# 테스트가 무엇을 남겼는지 그 자리에서 드러난다. 조건을 느슨하게 만들지 말 것 —
# 그러면 아무것도 안 재는 게이트가 된다.
#
# 대상은 최상위 QWidget뿐이다. QApplication 자신과 pytest-qt가 관리하는 것은
# 건드리지 않는다. autouse 픽스처는 가장 먼저 세워져 가장 나중에 걷히므로,
# 테스트 자신의 정리(qtbot·파일별 픽스처)가 끝난 뒤의 잔여만 여기로 온다.
@pytest.fixture(autouse=True)
def _destroy_top_level_widgets(request, _isolate_real_config) -> Iterator[None]:
    """테스트가 끝나면 살아 있는 최상위 위젯을 닫고 실제로 파괴한 뒤, 하나도 안 남았음을 단언한다."""
    yield
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return  # Qt를 쓰지 않은 테스트(core 등)
    for widget in QApplication.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    # 테스트가 버린 Qt 객체(창 없이 만든 뷰모델과 그 타이머 등)를 여기 메인 스레드에서 수집한다.
    # 두면 순환 수집이 아무 스레드에서나 돌 때 파괴된다 — 카드의 크기 조회 스레드에서 돌면 도는
    # QTimer가 제 스레드 밖에서 파괴돼 등록이 남고, 그 타이머가 끝나는 순간 접근 위반으로 죽는다
    # (일부 테스트만 골라 돌릴 때 재현됐다 #309). Qt 앱을 청한 테스트(qapp · qtbot) 뒤에만 돈다 —
    # 세션에 QApplication이 한 번 생기면 그 뒤의 모든 테스트가 여기까지 오는데, 전체 수집은 힙이
    # 클수록 오래 걸려 Qt를 쓰지 않는 테스트 수천 건에서 돌리면 전체 시간이 크게 늘어난다
    if "qapp" in request.fixturenames:
        gc.collect()
    leftover = [
        f"{type(w).__name__}({w.objectName() or '-'})" for w in QApplication.topLevelWidgets()
    ]
    assert not leftover, f"테스트 뒤 파괴되지 않은 최상위 위젯 {len(leftover)}개: {leftover}"


# ============ macOS autorelease pool 비우기 (#674) ============
# pytest는 테스트 본문과 정리 픽스처를 Cocoa 이벤트 처리 밖(메인 스레드)에서 부른다. 그 자리에서 Qt가
# 창을 파괴할 때 생기는 autorelease는 메인 스레드의 암묵 autorelease pool에 쌓이고, 이 pool은 프로세스가
# 끝날 때까지 비워지지 않는다 — 파괴한 창의 NSWindow가 해제되지 않고 테스트마다 쌓인다.
# processEvents · qWait로는 줄지 않는다(Qt 이벤트 디스패처의 pool은 이벤트 처리 한 바퀴 안의 것만 비운다).
# 테스트 하나(setup · call · teardown)를 pool 하나로 감싸 정리 픽스처까지 끝난 뒤 비운다.
# macOS가 아니면 아무것도 하지 않는다 — libobjc도 열지 않는다
LIBOBJC_PATH = "/usr/lib/libobjc.A.dylib"  # macOS Objective-C 런타임
_OBJC: ctypes.CDLL | None = None  # 연 libobjc — macOS에서 처음 쓸 때 연다


def _autorelease_pool() -> tuple[Callable[[], int], Callable[[int], None]] | None:
    """autorelease pool을 여는 함수와 비우는 함수를 돌려준다. macOS가 아니면 None이다."""
    global _OBJC
    if sys.platform != "darwin":
        return None
    if _OBJC is None:
        objc = ctypes.CDLL(LIBOBJC_PATH)
        objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
        objc.objc_autoreleasePoolPush.argtypes = []
        objc.objc_autoreleasePoolPop.restype = None
        objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
        _OBJC = objc
    return _OBJC.objc_autoreleasePoolPush, _OBJC.objc_autoreleasePoolPop


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator:
    """macOS에서 테스트 하나(setup · call · teardown)를 autorelease pool 하나로 감싼다(#674).

    pool은 정리 픽스처(`_destroy_top_level_widgets`)까지 끝난 뒤 비운다. 그래야 정리 픽스처가
    파괴한 창의 NSWindow가 그 테스트 안에서 해제된다. macOS가 아니면 그대로 넘긴다.
    """
    pool_functions = _autorelease_pool()
    if pool_functions is None:
        return (yield)
    push, pop = pool_functions
    pool = push()
    try:
        return (yield)
    finally:
        pop(pool)


# ============ 실패 GUI 테스트 스크린샷 (#154) ============
# 실패한 테스트의 최상위 위젯을 grab해 PNG로 남긴다. 기본은 실패 시에만,
# CVDV2_SHOT_ALL=1이면 성공 테스트도 찍는다(전체 갤러리용).
# offscreen에서도 실픽셀이 렌더됨은 실측 확인 — 단 폰트는 QT_QPA_FONTDIR 필요.
SHOT_DIR = Path(os.environ.get("CVDV2_SHOT_DIR", "test-screenshots"))
SHOT_ALL = os.environ.get("CVDV2_SHOT_ALL") == "1"


def _screenshot_slug(nodeid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", nodeid)[:120]


def _capture_screenshots(nodeid: str, outcome: str) -> list[str]:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return []
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    for n, w in enumerate(app.topLevelWidgets()):
        if not w.isVisible() or w.width() == 0 or w.height() == 0:
            continue
        name = f"{sys.platform}-{outcome}-{_screenshot_slug(nodeid)}-{n}.png"
        if w.grab().save(str(SHOT_DIR / name), "PNG"):
            saved.append(name)
    return saved


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(
    item, call
) -> Generator[None, pluggy.Result[pytest.TestReport], None]:
    outcome = yield
    rep = outcome.get_result()
    if rep.when != "call":
        return
    if rep.failed or SHOT_ALL:
        saved = _capture_screenshots(item.nodeid, "FAIL" if rep.failed else "PASS")
        if saved:
            rep.sections.append(("screenshots", "\n".join(saved)))
