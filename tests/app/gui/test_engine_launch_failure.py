"""엔진 프로세스를 띄우지 못한 첫 제출 — 그 카드는 실패하고 다음 카드가 이어서 받는다 (#825).

main_window와 같은 배선(ContentViewModel ↔ ContentListView ↔ DownloadViewModel)을 세운다. 뷰모델은
제품의 엔진 대리(``EngineClient``)를 쓰고, 전송 공장은 첫 호출에서 ``Popen``처럼 ``OSError``를 낸
뒤 둘째 호출부터 같은 프로세스 전송을 만든다. 호스트 아래의 ``DownloadService``만 대역이다.
"""

import threading
from collections.abc import Iterator
from typing import Never

import pytest

from app.download.child_transport import ENGINE_PROCESS_ENV, ChildProcessTransport
from app.download.engine_client import EngineClient, EngineTransport, InProcessTransport
from app.viewmodels import download_viewmodel
from app.viewmodels.content_viewmodel import ContentViewModel
from app.viewmodels.content_item import ContentItem
from app.viewmodels.download_viewmodel import DownloadViewModel
from app.widgets.card_list import ContentListView
from core.models.download_state import DownloadState
from tests.app.gui.test_section_card import WindowHarness

WAIT_MS = 3000  # 통지가 메인 스레드에 오기를 기다리는 한도


@pytest.fixture(autouse=True)
def _no_widget_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """위젯의 크기 조회가 네트워크로 나가지 않게 막는다."""

    class _FailingSession:
        def head(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *args: object, **kwargs: object) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.viewmodels.card_fetch.get_thread_session", lambda: _FailingSession())


class _Handle:
    """서비스 핸들 대역 — 상태 명령은 받기만 한다."""

    suspended = False  # 받은 것을 남기고 멈추지 않는다 (#190)

    def __init__(self) -> None:
        self.state = DownloadState.RUNNING
        self.engine: object | None = object()

    def stop(self) -> bool:
        return True

    def pause(self) -> bool:
        return True

    resume = pause


class _Service:
    """호스트 아래의 DownloadService 대역 — 받은 content와 콜백을 적어 둔다."""

    def __init__(self) -> None:
        self.submissions: list[tuple[object, dict]] = []
        self._lock = threading.Lock()

    def submit(self, content: object, **kwargs: object) -> _Handle:
        with self._lock:
            self.submissions.append((content, kwargs))
        return _Handle()

    def abandon(self, handle: object) -> bool:
        return False


class _FailingFirstLaunch:
    """전송 공장 — 첫 호출은 OSError(프로세스를 띄우지 못함), 그 뒤는 같은 프로세스 전송."""

    def __init__(self, service: _Service) -> None:
        self.service = service
        self.calls = 0

    def __call__(self) -> EngineTransport:
        self.calls += 1
        if self.calls == 1:
            raise FileNotFoundError("engine executable not found")  # Popen이 내는 OSError
        return InProcessTransport(self.service)


class _Cards:
    """카드 목록 · 다운로드 뷰모델 · 엔진 대리 · 호스트 아래 서비스 대역."""

    def __init__(self, qapp: object, folder: object, *, product: bool = False) -> None:
        """product가 참이면 뷰모델이 제품의 엔진 대리를 스스로 만든다."""
        self.qapp = qapp
        self.folder = folder
        self.view = ContentListView()
        self.manager = ContentViewModel()
        self.view.bind(self.manager)
        self.service = _Service()
        self.factory = _FailingFirstLaunch(self.service)
        service = None if product else EngineClient(self.factory)
        self.viewmodel = DownloadViewModel(self.manager, service=service)
        self.harness = WindowHarness(self.manager, self.viewmodel)

    def add(self, title: str) -> ContentItem:
        """1080p 영상 카드를 더한다."""
        item = ContentItem(
            "https://chzzk.naver.com/video/1",
            {"title": title, "category": "게임", "channelName": "채널", "duration": 7200},
            [[1080, "http://example.invalid/1080"]],
            1080,
            "http://example.invalid/1080",
            str(self.folder),
            "video",
            None,
        )
        self.manager.model.addItem(item)
        self.qapp.processEvents()
        return item

    def close(self) -> None:
        for _content, kwargs in self.service.submissions:
            kwargs["on_done"]()  # 끝내지 않은 시도를 끝낸다
        self.view.deleteLater()
        self.qapp.processEvents()


@pytest.fixture
def cards(qapp: object, tmp_path: object) -> Iterator[_Cards]:
    made = _Cards(qapp, tmp_path)
    yield made
    made.close()


def test_launch_failure_fails_that_card_and_the_next_card_is_submitted(
    qtbot: object, cards: _Cards
) -> None:
    """엔진을 띄우지 못한 첫 제출이면 그 카드는 FAILED가 되고 다음 카드가 엔진에 제출돼야 한다.

    카드 둘. 전역 다운로드 → 전송 공장 첫 호출이 FileNotFoundError
    -> 첫째 카드 downloadState == FAILED · 사유 첫 줄 "Download engine stopped · press retry", 둘째 카드가 서비스 대역에 제출됨(제출 1건),
       전송 공장 호출 2번
    """
    first, second = cards.add("첫째"), cards.add("둘째")

    cards.manager.downloadItem()

    qtbot.waitUntil(lambda: first.downloadState == DownloadState.FAILED, timeout=WAIT_MS)
    qtbot.waitUntil(lambda: len(cards.service.submissions) == 1, timeout=WAIT_MS)
    assert first.stateMessage.splitlines()[0] == "Download engine stopped · press retry"
    assert cards.factory.calls == 2
    assert second.downloadState == DownloadState.RUNNING


def test_product_engine_launch_failure_fails_the_card_without_an_in_process_engine(
    qtbot: object, qapp: object, tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """제품 기본에서 엔진을 띄우지 못하면 카드는 엔진 멈춤 사유로 실패하고 앱에서 서비스를 만들지 않아야 한다.

    환경 변수 없음 · 띄우기가 늘 FileNotFoundError → (카드 하나 더함 → 전역 다운로드) 2번
    -> 두 카드 FAILED · 사유 첫 줄 "Download engine stopped · press retry" · 띄우기 2번 · 만든 서비스 0개
    """
    launched: list[str] = []
    services: list[dict] = []

    def launch(cls: type, data_dir: str) -> Never:
        launched.append(data_dir)
        raise FileNotFoundError("engine executable not found")

    def service(**kwargs: object) -> _Service:
        services.append(kwargs)
        return _Service()

    monkeypatch.delenv(ENGINE_PROCESS_ENV, raising=False)
    monkeypatch.setattr(ChildProcessTransport, "launch", classmethod(launch))
    monkeypatch.setattr(download_viewmodel, "DownloadService", service)
    cards = _Cards(qapp, tmp_path, product=True)
    try:
        for title in ("첫째", "둘째"):
            card = cards.add(title)
            cards.manager.downloadItem()
            qtbot.waitUntil(
                lambda card=card: card.downloadState == DownloadState.FAILED, timeout=WAIT_MS
            )
            assert card.stateMessage.splitlines()[0] == "Download engine stopped · press retry"
            qtbot.waitUntil(lambda: not cards.viewmodel.isDownloading(), timeout=WAIT_MS)
    finally:
        cards.close()

    assert len(launched) == 2
    assert services == []
