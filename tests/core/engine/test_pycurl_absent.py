"""pycurl을 불러올 수 없을 때 — 앱이 뜨고, requests 전송으로 받고, 기본 전송은 연결 오류로 실패한다 (#396).

실행 파일 번들에서 pycurl이 빠진 상황을 ``sys.modules["pycurl"] = None``으로 만든다 — 그러면
``import pycurl``이 ``ImportError``를 낸다.
"""

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import requests

import core.engine.session as session_module
import core.engine.transport as transport_module
from core.models.download_data import DownloadData
from core.sources.file_downloader import FileDownloader
from tests.core.sources.test_file_downloader_run import RunLogger, _content_bytes
from tests.support.range_host import RangeHost
from tests.support.scripted_server import isolate_loopback

ROOT_DIR = Path(__file__).resolve().parents[3]
MB = 1024 * 1024
CONTENT = _content_bytes(2 * MB)  # 해상도 144 → 파트 1MB → 2파트
FINISH_TIMEOUT = 60.0  # 완료 · 실패를 기다리는 한도(초)
IMPORT_TIMEOUT = 120.0  # 새 프로세스가 앱 진입 모듈을 불러오는 한도(초) — PySide6 적재 포함

# pycurl을 막은 뒤 전송 모듈과 앱 진입 모듈을 불러온다
_IMPORT_PROBE = (
    "import sys\n"
    "sys.modules['pycurl'] = None\n"
    "import core.engine.transport\n"
    "import CVDv2\n"
    "print('imported')\n"
)


@pytest.fixture(autouse=True)
def _no_outside_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """바깥의 전송 전환 · 프록시 환경 변수를 지운다."""
    isolate_loopback(monkeypatch)


@pytest.fixture
def pycurl_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """이 테스트 동안 ``import pycurl``이 실패하게 한다. 스레드마다 둔 전송도 비운다."""
    monkeypatch.setitem(sys.modules, "pycurl", None)
    monkeypatch.setattr(transport_module, "_curl_local", threading.local())


class Rig:
    """루프백 서버에서 받는 FileDownloader 한 벌."""

    def __init__(self, tmp_path: Path, base_url: str) -> None:
        self.output = tmp_path / "out.mp4"
        self.data = DownloadData(
            base_url=base_url,
            vod_url="https://chzzk.naver.com/video/1",
            output_path=str(self.output),
            resolution=144,  # 파트 1MB
            content_type="video",
        )
        self.done = threading.Event()
        self.finished = False
        self.failures: list[BaseException] = []
        self.engine = FileDownloader(
            self.data, RunLogger(), on_finished=self._on_finished, on_failed=self._on_failed
        )

    def _on_finished(self) -> None:
        self.data.model.finish()
        self.finished = True
        self.done.set()

    def _on_failed(self, error: BaseException) -> None:
        self.failures.append(error)
        self.done.set()

    def run(self) -> None:
        self.data.model.start()
        thread = threading.Thread(target=self.engine.run, daemon=True)
        thread.start()
        assert self.done.wait(FINISH_TIMEOUT), "완료도 실패도 되지 않음"
        thread.join(timeout=FINISH_TIMEOUT)


def _serve_from(host: RangeHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """스레드마다 둔 requests 세션이 ``host``로 가는 요청에 답하게 한다 — 소켓을 쓰지 않는다."""
    sessions = threading.local()

    def thread_session() -> requests.Session:
        if not hasattr(sessions, "session"):
            sessions.session = host.session()
        return sessions.session

    monkeypatch.setattr(session_module, "get_thread_session", thread_session)


def test_transport_and_app_entry_import_without_pycurl(tmp_path: Path) -> None:
    """pycurl을 불러올 수 없어도 전송 모듈과 앱 진입 모듈의 import가 성공해야 한다.

    새 프로세스, sys.modules["pycurl"] = None
    -> import core.engine.transport · import CVDv2 성공(종료 코드 0, "imported" 출력)
    """
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    # 앱 데이터 폴더가 실제 위치를 가리키지 않게 한다 — import만 하지만 미리 막는다
    env["HOME"] = str(tmp_path)
    env["APPDATA"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    env["PYTHONIOENCODING"] = "utf-8"

    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=IMPORT_TIMEOUT,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("imported")


def test_requests_transport_downloads_without_pycurl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pycurl_blocked: None
) -> None:
    """pycurl을 불러올 수 없어도 CVDV2_HTTP_TRANSPORT=requests이면 파일 받기가 끝나야 한다.

    pycurl 막힘, CVDV2_HTTP_TRANSPORT=requests, 스레드 requests 세션이 RangeHost(2MB · 범위 응답)에 닿음
    -> 완료, 실패 0, 받은 파일 바이트 == CONTENT
    """
    monkeypatch.setenv(transport_module.TRANSPORT_ENV, transport_module.REQUESTS_TRANSPORT)
    host = RangeHost({"video.mp4": CONTENT})
    _serve_from(host, monkeypatch)

    rig = Rig(tmp_path, host.url("video.mp4"))
    rig.run()

    assert rig.finished, rig.failures
    assert rig.failures == []
    assert rig.output.read_bytes() == CONTENT


def test_default_transport_fails_as_connection_error_and_logs_once_without_pycurl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pycurl_blocked: None,
) -> None:
    """pycurl을 불러올 수 없고 전송을 고르지 않았으면 받기가 연결 오류로 실패하고 로그가 한 줄 남아야 한다.

    pycurl 막힘, CVDV2_HTTP_TRANSPORT 없음, 스레드 requests 세션이 RangeHost에 닿음
    -> 완료되지 않음, 실패 통지의 예외가 requests.ConnectionError,
       RangeHost가 받은 요청 0(requests로 몰래 바꿔 받지 않음),
       core.engine.transport 로거의 WARNING 1건 — "pycurl"과 "CVDV2_HTTP_TRANSPORT=requests"를 담음
    """
    monkeypatch.setattr(transport_module, "_pycurl_missing_reported", False)
    caplog.set_level(logging.WARNING)

    host = RangeHost({"video.mp4": CONTENT})
    _serve_from(host, monkeypatch)

    rig = Rig(tmp_path, host.url("video.mp4"))
    rig.run()

    assert not rig.finished
    assert len(rig.failures) == 1
    assert isinstance(rig.failures[0], requests.ConnectionError)
    assert host.requests == []
    records = [
        record
        for record in caplog.records
        if record.name == "core.engine.transport" and record.levelno == logging.WARNING
    ]
    assert len(records) == 1
    message = records[0].getMessage()
    assert "pycurl" in message
    assert "CVDV2_HTTP_TRANSPORT=requests" in message
