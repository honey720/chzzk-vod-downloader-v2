"""카드 이미지 받기 — 일시 실패 재시도 · 영구 실패 · 같은 주소 합치기 (#704).

네트워크 자리는 대역 세션이 맡는다. 주소마다 차례로 돌려줄 결과(예외 · 상태 코드 · 바이트)를 정해 두고
받은 요청을 센다. 카드는 실제 `ContentItemWidget`을 만들어 받기 → 시그널 → 라벨 표시 배선을 탄다.
"""

import logging
import threading
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
import requests
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QObject
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel

import app.viewmodels.card_fetch as fetch_module
import app.widgets.card as widget_module
from app.system.thread_handoff import MainCall
from app.viewmodels.content_item import ContentItem
from app.widgets.card import ContentItemWidget

THUMB = "https://img.invalid/thumb.jpg"  # 썸네일 주소
AVATAR = "https://img.invalid/channel.png"  # 채널 이미지 주소
DNS_FAILURE = requests.ConnectionError(
    "Failed to resolve 'img.invalid' (NameResolutionError: getaddrinfo failed)"
)  # requests가 DNS 조회 실패를 감싸 던지는 예외


def _png() -> bytes:
    """4×4 단색 PNG 바이트."""
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(QColor(200, 30, 30))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    buffer.close()
    return bytes(data)


class _Response:
    """응답 대역 — 상태 코드와 본문."""

    def __init__(self, status: int, content: bytes = b"") -> None:
        self.status_code = status
        self.content = content

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error")


class _ScriptedSession:
    """세션 대역 — 주소마다 정해 둔 결과를 차례로 돌려주고 받은 요청을 센다.

    결과가 예외면 던지고, 정수면 그 상태 코드의 빈 응답, 바이트면 200 응답이다. `gate`가 있으면
    첫 요청이 그 문이 열릴 때까지 멈춘다.
    """

    def __init__(self, script: dict[str, list[object]]) -> None:
        self.script = {url: list(outcomes) for url, outcomes in script.items()}
        self.calls: list[str] = []
        self.lock = threading.Lock()
        self.gate: threading.Event | None = None

    def get(self, url: str, **kwargs: object) -> _Response:
        with self.lock:
            self.calls.append(url)
            outcome = self.script[url].pop(0)
        if self.gate is not None:
            assert self.gate.wait(5), "대역의 문이 열리지 않았다"
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, int):
            return _Response(outcome)
        assert isinstance(outcome, bytes)
        return _Response(200, outcome)

    def count(self, url: str) -> int:
        with self.lock:
            return self.calls.count(url)


@pytest.fixture(autouse=True)
def _isolated(qapp, monkeypatch) -> Iterator[None]:
    """받는 중 목록을 테스트마다 새로 두고 재시도 간격을 0으로 줄인다. 끝에 미룬 지우기를 처리한다."""
    monkeypatch.setattr(fetch_module, "_image_waiters", {})
    monkeypatch.setattr(fetch_module, "IMAGE_RETRY_DELAY", 0.0)
    monkeypatch.setattr(widget_module, "_global_download_path", "C:/dl")
    yield
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def _use(monkeypatch: pytest.MonkeyPatch, session: _ScriptedSession) -> None:
    monkeypatch.setattr(fetch_module, "get_thread_session", lambda: session)


def _card(qtbot: QtBot, thumbnail: str = "", channel_image: str = "") -> ContentItemWidget:
    """이미지 주소를 정한 대기 카드 하나."""
    item = ContentItem(
        "https://chzzk.naver.com/video/1",
        {
            "title": "제목",
            "category": "",
            "channelName": "채널",
            "createdDate": "",
            "duration": 60,
            "thumbnailImageUrl": thumbnail,
            "channelImageUrl": channel_image,
        },
        [],
        None,
        "",
        "C:/dl",
        "video",
        None,
    )
    widget = ContentItemWidget(item, 0)
    qtbot.addWidget(widget)
    return widget


def _wait_done(qtbot: QtBot, *urls: str) -> None:
    """주소들의 받기가 끝나고 넘긴 결과가 메인 스레드에 닿을 때까지 기다린다."""
    qtbot.waitUntil(lambda: not any(u in fetch_module._image_waiters for u in urls), timeout=5000)
    QApplication.processEvents()


def _shown(label: QLabel) -> bool:
    return not label.pixmap().isNull()


def _error_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "app.viewmodels.card_fetch"
        and r.levelno == logging.ERROR
        and r.getMessage().startswith("Error loading image from")
    ]


def test_image_after_one_dns_failure_is_fetched_again_and_shown(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """썸네일 첫 요청이 DNS 조회 실패면 한 번 다시 받아 썸네일이 보여야 한다.

    THUMB: DNS 실패 → PNG
    -> 요청 2번, 썸네일 라벨에 그림, 오류 로그 0줄
    """
    session = _ScriptedSession({THUMB: [DNS_FAILURE, _png()]})
    _use(monkeypatch, session)
    with caplog.at_level(logging.DEBUG):
        card = _card(qtbot, thumbnail=THUMB)
        qtbot.waitUntil(lambda: _shown(card.thumbnailLabel), timeout=5000)
    assert session.count(THUMB) == 2
    assert _error_lines(caplog) == []


def test_image_failing_twice_leaves_default_and_logs_one_line(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """채널 이미지가 연결 실패 뒤 시간 초과로 또 실패하면 기본 이미지로 남고 오류 로그가 한 줄이어야 한다.

    AVATAR: DNS 실패 → 읽기 시간 초과
    -> 요청 2번, 채널 이미지 라벨 빈 그림, 오류 로그 1줄
    """
    session = _ScriptedSession({AVATAR: [DNS_FAILURE, requests.ReadTimeout("read timed out")]})
    _use(monkeypatch, session)
    with caplog.at_level(logging.DEBUG):
        card = _card(qtbot, channel_image=AVATAR)
        _wait_done(qtbot, AVATAR)
    assert session.count(AVATAR) == 2
    assert not _shown(card.channelImageLabel)
    assert len(_error_lines(caplog)) == 1


def test_image_not_found_is_not_fetched_again(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """썸네일 응답이 404면 다시 받지 않고 기본 이미지로 남아야 한다.

    THUMB: 404
    -> 요청 1번, 썸네일 라벨 빈 그림, 오류 로그 1줄
    """
    session = _ScriptedSession({THUMB: [404]})
    _use(monkeypatch, session)
    with caplog.at_level(logging.DEBUG):
        card = _card(qtbot, thumbnail=THUMB)
        _wait_done(qtbot, THUMB)
    assert session.count(THUMB) == 1
    assert not _shown(card.thumbnailLabel)
    assert len(_error_lines(caplog)) == 1


def test_image_succeeding_first_sends_one_request(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """썸네일 · 채널 이미지가 첫 요청에 받아지면 주소마다 요청이 1번이어야 한다.

    THUMB: PNG, AVATAR: PNG
    -> 두 라벨에 그림, 요청 각 1번
    """
    session = _ScriptedSession({THUMB: [_png()], AVATAR: [_png()]})
    _use(monkeypatch, session)
    card = _card(qtbot, thumbnail=THUMB, channel_image=AVATAR)
    qtbot.waitUntil(
        lambda: _shown(card.thumbnailLabel) and _shown(card.channelImageLabel), timeout=5000
    )
    assert session.count(THUMB) == 1
    assert session.count(AVATAR) == 1


def test_image_thread_start_failure_leaves_no_waiting_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """이미지 받기 스레드를 띄우지 못하면 RuntimeError가 나고 받는 중 목록에 그 주소가 없어야 한다.

    threading.Thread.start → RuntimeError
    -> request_image가 RuntimeError, _image_waiters에 THUMB 없음
    """

    class _NoThread:
        def __init__(self, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(fetch_module, "threading", SimpleNamespace(Thread=_NoThread))
    owner = QObject()
    with pytest.raises(RuntimeError):
        fetch_module.request_image(MainCall(owner), "thumbnail", THUMB, 62)
    assert THUMB not in fetch_module._image_waiters


def test_same_image_for_two_cards_at_once_is_requested_once(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """두 카드가 같은 채널 이미지를 동시에 부르면 요청은 1번이고 두 카드 모두 그림을 받아야 한다.

    AVATAR: PNG(첫 요청이 두 번째 카드가 생길 때까지 멈춤)
    -> 요청 1번, 두 카드의 채널 이미지 라벨에 그림
    """
    session = _ScriptedSession({AVATAR: [_png()]})
    session.gate = threading.Event()
    _use(monkeypatch, session)
    first = _card(qtbot, channel_image=AVATAR)
    qtbot.waitUntil(lambda: session.count(AVATAR) == 1, timeout=5000)
    second = _card(qtbot, channel_image=AVATAR)
    session.gate.set()
    qtbot.waitUntil(
        lambda: _shown(first.channelImageLabel) and _shown(second.channelImageLabel),
        timeout=5000,
    )
    assert session.count(AVATAR) == 1
