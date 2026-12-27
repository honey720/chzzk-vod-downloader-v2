"""지원하지 않는 키 방식의 플레이리스트 — 세그먼트를 받기 전에 DRM 안내로 끝나는지 (#912).

다시보기(m3u8)와 암호화 VOD(hls_aes)를 전체 · 구간으로 실행한다. 요청은 가짜 세션이 답하고
받은 주소를 모두 적는다. 기대 키는 제품 상수가 아니라 번역 원문을 그대로 적는다.
"""

import threading
from pathlib import Path

import pytest

import core.engine.base as base_module
import core.sections.hls_fmp4 as hls_fmp4_module
import core.sections.hls_ts as hls_ts_module
import core.sources.hls_aes_downloader as aes_module
import core.sources.m3u8_downloader as m3u8_module
from core.models.download_data import DownloadData
from core.models.plan import TimeRange
from core.services.failure_keys import failure_message_key
from core.sources.hls_aes_downloader import HlsAesDownloader
from core.sources.m3u8_downloader import M3U8Downloader
from tests.core.sources import test_hls_aes_downloader as aes_case
from tests.core.sources import test_m3u8_downloader_run as m3u8_case

DRM = "Content is protected by DRM"
FAIRPLAY = 'KEYFORMAT="com.apple.streamingkeydelivery"'
WIDEVINE = 'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"'

SAMPLE_AES = f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://k",{FAIRPLAY}'
AES_IDENTITY = f'#EXT-X-KEY:METHOD=AES-128,URI="{aes_case.KEY_URI}"'
NONE = "#EXT-X-KEY:METHOD=NONE"

UNSUPPORTED = {
    "sample-aes": [SAMPLE_AES],
    "sample-aes-ctr": [f'#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:,k",{WIDEVINE}'],
    "sample-aes-no-keyformat": ['#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"'],
    "aes-256": ['#EXT-X-KEY:METHOD=AES-256,URI="k"'],
    "aes-128-fairplay": [f'#EXT-X-KEY:METHOD=AES-128,URI="skd://k",{FAIRPLAY}'],
    # 뒤의 태그만 보면 놓치는 꼴
    "drm-then-none": [SAMPLE_AES, NONE],
    "drm-then-identity": [SAMPLE_AES, AES_IDENTITY],
    # IV를 숫자로 읽을 수 없는 꼴
    "drm-bad-iv": [SAMPLE_AES + ",IV=0xZZ"],
}


class _Recorder:
    """감싼 세션의 요청 주소를 적는다. 플레이리스트에는 키 태그를 끼워 넣어 답한다."""

    def __init__(self, session: object, key_lines: list[str]) -> None:
        self._session = session
        self._key_lines = key_lines
        self.urls: list[str] = []

    def get(self, url: str, **kwargs: object) -> object:
        self.urls.append(url)
        response = self._session.get(url, **kwargs)
        if url.endswith(".m3u8"):
            lines = [x for x in response.text.splitlines() if not x.startswith("#EXT-X-KEY")]
            response.text = "\n".join([lines[0], *self._key_lines, *lines[1:]])
        return response


def _start(
    monkeypatch, tmp_path: Path, kind: str, key_lines: list[str], sections: bool
) -> tuple[object, _Recorder, list[BaseException], threading.Event, list[str]]:
    """kind의 엔진을 만들어 끝까지 실행하고 (엔진, 요청 기록, 실패, 완료, 키 요청)을 돌려준다."""
    if kind == "m3u8":
        engine_class: type = M3U8Downloader
        recorder = _Recorder(m3u8_case.M3U8Session(1), key_lines)
        modules = (m3u8_module, hls_fmp4_module)
        base_url, logger = m3u8_case.BASE_URL, m3u8_case.RunLogger()
    else:
        engine_class = HlsAesDownloader
        recorder = _Recorder(aes_case.FakeSession(aes_case._playlist_text()), key_lines)
        modules = (aes_module, hls_ts_module)
        base_url, logger = aes_case.BASE_URL, aes_case.RunLogger()
    for module in modules:
        monkeypatch.setattr(module, "get_thread_session", lambda: recorder)
    monkeypatch.setattr(base_module, "remux_stream", m3u8_case._passthrough_remux_stream)
    data = DownloadData(
        base_url=base_url,
        vod_url="https://chzzk.naver.com/video/1",
        output_path=str(tmp_path / "out.mp4"),
        resolution=1080,
        content_type=kind,
    )
    if sections:
        data.content.selections = (TimeRange(0.0, 1.0),)
        data.content.selection_paths = (str(tmp_path / "out_1.mp4"),)
    finished = threading.Event()
    failures: list[BaseException] = []
    key_calls: list[str] = []

    def on_finished() -> None:
        data.model.finish()
        finished.set()

    engine = engine_class(data, logger, on_finished=on_finished, on_failed=failures.append)
    if kind == "hls_aes":
        engine.set_key_resolver(lambda _content, uri: key_calls.append(uri) or aes_case.KEY)
    data.model.start()
    thread = threading.Thread(target=engine.run, daemon=True)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive()
    return engine, recorder, failures, finished, key_calls


@pytest.mark.parametrize("key_lines", UNSUPPORTED.values(), ids=UNSUPPORTED.keys())
@pytest.mark.parametrize("sections", [False, True], ids=["whole", "sections"])
@pytest.mark.parametrize("kind", ["m3u8", "hls_aes"])
def test_unsupported_key_stops_before_any_segment(
    monkeypatch, tmp_path: Path, kind: str, sections: bool, key_lines: list[str]
) -> None:
    """플레이리스트에 지원하지 않는 키 방식이 있으면 세그먼트를 받기 전에 DRM 안내로 실패해야 한다.

    다시보기 · 암호화 VOD, 전체 · 구간, 키 태그는 UNSUPPORTED
    -> 실패 1건의 안내 키가 DRM, 요청은 플레이리스트 1건, 키 요청 0건, 저장 폴더에 파일 없음
    """
    _, recorder, failures, finished, key_calls = _start(
        monkeypatch, tmp_path, kind, key_lines, sections
    )

    assert not finished.is_set()
    assert [failure_message_key(e) for e in failures] == [DRM]
    assert [url.rsplit("/", 1)[1].endswith(".m3u8") for url in recorder.urls] == [True]
    assert key_calls == []
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


@pytest.mark.parametrize(
    ("kind", "key_lines"),
    [
        ("m3u8", []),
        ("m3u8", [NONE]),
        ("hls_aes", [AES_IDENTITY]),
        ("hls_aes", [AES_IDENTITY + ',KEYFORMAT="identity",KEYFORMATVERSIONS="1"']),
    ],
    ids=["replay-plain", "replay-none", "aes", "aes-identity"],
)
def test_supported_playlists_are_still_downloaded(
    monkeypatch, tmp_path: Path, kind: str, key_lines: list[str]
) -> None:
    """평문 다시보기와 AES-128(identity) 암호화 VOD는 끝까지 받아져야 한다.

    키 태그 없음 · NONE · AES-128 · AES-128 + KEYFORMAT="identity"
    -> 완료, 실패 0건, 플레이리스트 요청 1건, 산출물 있음
    """
    _, recorder, failures, finished, key_calls = _start(
        monkeypatch, tmp_path, kind, key_lines, sections=False
    )

    assert failures == []
    assert finished.is_set()
    assert sum(url.endswith(".m3u8") for url in recorder.urls) == 1
    assert len(key_calls) == (1 if kind == "hls_aes" else 0)
    assert (tmp_path / "out.mp4").stat().st_size > 0
