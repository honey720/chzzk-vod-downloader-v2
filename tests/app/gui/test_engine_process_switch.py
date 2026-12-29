"""엔진 프로세스 스위치 — 환경 변수 ``CVDV2_ENGINE_PROCESS``가 뷰모델의 엔진 전송을 고른다 (#825)."""

import logging
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject

from app.download.child_transport import ENGINE_PROCESS_ENV, ChildProcessTransport
from app.download.engine_client import EngineClient
from app.system import settings
from app.viewmodels import download_viewmodel


class _Content(QObject):
    """뷰모델이 잇는 content 대역 — 받는 메서드만 있다."""

    def update_progress(self, *args: object) -> None: ...
    def pause(self, *args: object) -> None: ...
    def resume(self, *args: object) -> None: ...
    def stop(self, *args: object) -> None: ...
    def finish(self, *args: object) -> None: ...
    def fail(self, *args: object) -> None: ...


@pytest.fixture
def made_services(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """뷰모델이 앱 프로세스에서 만든 서비스의 인자를 적는다."""
    made: list[dict] = []

    class Service:
        def __init__(self, **kwargs: object) -> None:
            made.append(kwargs)

    monkeypatch.setattr(download_viewmodel, "DownloadService", Service)
    return made


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """엔진 프로세스 띄우기를 받은 데이터 폴더를 적는 대역으로 바꾼다 — 프로세스는 띄우지 않는다."""
    launched: list[str] = []

    def launch(_cls: type, data_dir: str) -> SimpleNamespace:
        launched.append(data_dir)
        return SimpleNamespace(process=SimpleNamespace(pid=0))  # 0 — 어느 프로세스도 아니다

    monkeypatch.setattr(ChildProcessTransport, "launch", classmethod(launch))
    return launched


def _transport_factory(viewmodel: download_viewmodel.DownloadViewModel) -> Callable[[], object]:
    service = viewmodel._service
    assert isinstance(service, EngineClient)
    return service._transport_factory


@pytest.mark.parametrize("value", [None, "", "1"])
def test_default_launches_the_engine_process_with_the_app_data_dir(
    qapp,
    monkeypatch: pytest.MonkeyPatch,
    made_services: list[dict],
    launches: list[str],
    value: str | None,
) -> None:
    """CVDV2_ENGINE_PROCESS가 없거나 "0"이 아니면 뷰모델은 앱에서 서비스를 만들지 않고, 엔진을 앱 데이터 폴더로 띄워야 한다.

    환경 변수 없음 · "" · "1" → DownloadViewModel(content) → 대리의 전송 공장을 부름
    -> 만든 서비스 0개 · 띄우기가 받은 폴더 == settings.data_dir()
    """
    if value is None:
        monkeypatch.delenv(ENGINE_PROCESS_ENV, raising=False)
    else:
        monkeypatch.setenv(ENGINE_PROCESS_ENV, value)

    viewmodel = download_viewmodel.DownloadViewModel(_Content())
    _transport_factory(viewmodel)()

    assert made_services == []
    assert launches == [settings.data_dir()]


def test_switch_zero_uses_the_in_process_engine(
    qapp, monkeypatch: pytest.MonkeyPatch, made_services: list[dict], launches: list[str]
) -> None:
    """CVDV2_ENGINE_PROCESS=0이면 뷰모델은 앱에서 서비스를 만들고 첫 제출의 전송은 같은 프로세스여야 한다.

    환경 변수 "0" → DownloadViewModel(content) → 대리의 전송 공장을 부름
    -> 만든 서비스 1개 · 띄우기 0번
    """
    monkeypatch.setenv(ENGINE_PROCESS_ENV, "0")

    viewmodel = download_viewmodel.DownloadViewModel(_Content())
    _transport_factory(viewmodel)()

    assert len(made_services) == 1
    assert launches == []


@pytest.mark.parametrize(
    ("value", "line"),
    [
        (None, "엔진: 자식 프로세스 전송"),
        ("0", "엔진: 같은 프로세스 전송 (CVDV2_ENGINE_PROCESS=0)"),
    ],
)
def test_log_names_the_engine_transport(
    qapp,
    monkeypatch: pytest.MonkeyPatch,
    made_services: list[dict],
    launches: list[str],
    caplog: pytest.LogCaptureFixture,
    value: str | None,
    line: str,
) -> None:
    """첫 제출의 전송을 만들면 어느 전송으로 받는지 로그에 한 줄 남아야 한다.

    환경 변수 없음 · "0" → DownloadViewModel(content) → 대리의 전송 공장을 부름
    -> 「엔진: 」으로 시작하는 로그가 그 전송의 한 줄
    """
    if value is None:
        monkeypatch.delenv(ENGINE_PROCESS_ENV, raising=False)
    else:
        monkeypatch.setenv(ENGINE_PROCESS_ENV, value)

    with caplog.at_level(logging.INFO, logger=download_viewmodel.__name__):
        viewmodel = download_viewmodel.DownloadViewModel(_Content())
        _transport_factory(viewmodel)()

    lines = [r.getMessage() for r in caplog.records if r.name == download_viewmodel.__name__]
    assert [text for text in lines if text.startswith("엔진: ")] == [line]


def test_settings_in_memory_use_the_in_process_engine(
    qapp,
    monkeypatch: pytest.MonkeyPatch,
    made_services: list[dict],
    launches: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """기본 전송이어도 설정이 메모리 모드면 첫 제출의 전송은 같은 프로세스고 로그도 그렇게 남아야 한다.

    환경 변수 없음 · settings.in_memory_mode() 참 → DownloadViewModel(content) → 대리의 전송 공장을 부름
    -> 띄우기 0번 · 앱에서 만든 서비스 1개(공장을 부를 때) · 「엔진: 」 로그는 메모리 모드 한 줄
    """
    monkeypatch.delenv(ENGINE_PROCESS_ENV, raising=False)
    monkeypatch.setattr(settings, "in_memory_mode", lambda: True)

    with caplog.at_level(logging.INFO, logger=download_viewmodel.__name__):
        viewmodel = download_viewmodel.DownloadViewModel(_Content())
        made_before_factory = len(made_services)
        _transport_factory(viewmodel)()

    lines = [r.getMessage() for r in caplog.records if r.name == download_viewmodel.__name__]
    assert [text for text in lines if text.startswith("엔진: ")] == [
        "엔진: 설정이 메모리 모드라 자식 프로세스 대신 같은 프로세스로 받는다"
    ]
    assert made_before_factory == 0
    assert launches == []
    assert len(made_services) == 1
