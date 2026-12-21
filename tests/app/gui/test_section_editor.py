"""구간 편집 창 — 카드에서 열기 · 시간 입력 · 검증 · 카드에 쓰기 · 편집 중 건너뛰기 · 해상도 변경 (#309).

실제 배선을 탄다: 카드의 구간 요약(재생 시간 자리) 클릭 → 위젯 시그널 → 뷰 릴레이 →
`VodDownloader.onCardSectionEdit` → 편집 창 ↔ 뷰모델 → `ContentItem.selections` → 카드 표시.
전역 다운로드는 버튼 클릭 → `onDownloadPause` → `downloadItem` → `startDownload`를 지난다.

네트워크는 타지 않는다. 프레임률 · 영상 길이 조회(`app.section_input.basis.probe_section_basis`)는
대역으로 바꾸고, 엔진 자리는 `DownloadViewModel.start` 기록 대역 또는 서비스 대역이 맡는다.
config는 conftest가 격리한다.

기대값은 손으로 계산한 값이다 — 제품의 해석 함수로 만들지 않는다.
"""

import os
import sys
import threading
from collections.abc import Callable, Iterator
from fractions import Fraction
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QWidget

import app.section_input.basis as section_basis
import app.theme as theme
import CVDv2 as main_module
from app.download.logger import DownloadLogger
from app.section_input.basis import SectionBasis
from app.viewmodels import card_text
from app.viewmodels.data import ContentItem
from app.viewmodels.name_template import fill_file_name
from app.views import mainWindow as mw_mod
from app.views.mainWindow import VodDownloader
from app.views.section_dialog import SectionEditDialog
from app.widgets.eliding_label import ElidingLabel
from core.media.representations import StreamEntry
from core.models.download_state import DownloadState
from core.models.plan import TimeRange
from core.utils.paths import release_output_paths
from app.viewmodels.section_edit import SectionRefitter, refit_selections
from tests.mocks.engine_side import engine_side
from tests.app.gui.section_input import leave_time, type_clock, type_frame, type_time
from tests.app.gui.section_reorder import alt_move, drag_handle
from tests.app.gui.card_helpers import drop_new_top_levels, shown, snapshot_top_levels
from typing import Never
from tests.app.gui.window_resize import resize_synced

HOUR = 3600.0  # 대역이 돌려주는 영상 길이(초) — 60fps · 30fps 모두에서 프레임 경계다


@pytest.fixture(autouse=True)
def _apply_production_qss(qapp) -> None:
    """실제 전역 QSS·스타일을 태운다. ⚠️ function scope 유지."""
    theme.set_color_scheme("dark")
    qapp.setStyle(theme.build_style())
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))


_OPENED: list = []  # `open_window`가 만든 메인 창 — 정리 전에 gc가 거두지 못하게 붙잡는다(#850)


@pytest.fixture(autouse=True)
def _destroy_windows() -> Iterator[None]:
    """테스트가 만든 최상위 창은 숨긴 채 두지 않고 파괴한다.

    `open_window`가 만든 메인 창은 파괴가 끝날 때까지 `_OPENED`가 붙잡는다 — 그 전에 gc가 거두면 열린
    메뉴가 이미 지워진 창을 건드린다(#850).
    """
    before = snapshot_top_levels()
    yield
    try:
        drop_new_top_levels(before)
    finally:
        _OPENED.clear()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch) -> None:
    """카드의 크기 조회가 네트워크를 타지 않게 막고, 다운로드 로그 파일을 만들지 않는다."""

    class _FailingSession:
        def head(self, *a, **k) -> Never:
            raise RuntimeError("network disabled in tests")

        def get(self, *a, **k) -> Never:
            raise RuntimeError("network disabled in tests")

    monkeypatch.setattr("app.widgets.widget.get_thread_session", lambda: _FailingSession())
    monkeypatch.setattr(DownloadLogger, "_setup_logging", lambda self: None)


@pytest.fixture
def basis(monkeypatch) -> type:
    """프레임률 · 영상 길이 조회 대역 — 기본 60fps · 1시간.

    해상도마다 다른 값을 돌려주거나(by_resolution) 실패시키고(fail_resolutions), 조회가 끝나는
    때를 테스트가 정할 수 있다(gate — 모든 조회, gates — 해상도별).
    """

    class _Basis:
        fps = Fraction(60)
        duration = HOUR
        fail = False
        calls: list = []  # 조회에 넘어온 것(편집 창은 카드 데이터, 다시 맞추기는 그 순간의 사본)
        returned: list = []  # 조회가 끝난 해상도 — 끝난 순서대로
        by_resolution: dict = {}  # 해상도 → (프레임률, 길이)
        fail_resolutions: set = set()
        gate = threading.Event()  # 내려 두면 모든 조회가 기다린다
        gates: dict = {}  # 해상도 → Event. 내려 두면 그 해상도의 조회가 기다린다

    def probe(item) -> SectionBasis:
        _Basis.calls.append(item)
        resolution = getattr(item, "resolution", None)
        assert _Basis.gate.wait(5), "조회 대역의 문이 열리지 않았다"
        if resolution in _Basis.gates:
            assert _Basis.gates[resolution].wait(5), "조회 대역의 해상도별 문이 열리지 않았다"
        try:
            if _Basis.fail or resolution in _Basis.fail_resolutions:
                raise RuntimeError("조회 실패(대역)")
            fps, duration = _Basis.by_resolution.get(resolution, (_Basis.fps, _Basis.duration))
            return SectionBasis(fps=fps, duration=duration)
        finally:
            _Basis.returned.append(resolution)

    _Basis.calls, _Basis.returned = [], []
    _Basis.by_resolution, _Basis.fail_resolutions, _Basis.gates = {}, set(), {}
    _Basis.gate.set()
    monkeypatch.setattr(section_basis, "probe_section_basis", probe)
    return _Basis


@pytest.fixture
def started(monkeypatch) -> list[ContentItem]:
    """`DownloadViewModel.start` 기록 대역 — 시작된 카드를 순서대로 남긴다."""
    calls: list = []
    monkeypatch.setattr(mw_mod.DownloadViewModel, "start", lambda self, item: calls.append(item))
    monkeypatch.setattr(mw_mod.QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(mw_mod.QMessageBox, "information", lambda *a, **k: None)
    return calls


def _pump() -> None:
    for _ in range(3):
        QApplication.processEvents()


def _make_item(download_path: str, title: str = "제목", content_type: str = "video") -> ContentItem:
    """대기 카드 하나 — 1080p 60fps와 480p 30fps, 저장 경로는 실존하는 임시 폴더."""
    item = ContentItem(
        f"https://chzzk.naver.com/video/{title}",
        {
            "title": title,
            "category": "",
            "channelName": "채널",
            "createdDate": "",
            "duration": int(HOUR),
        },
        [StreamEntry(1080, "u1", frame_rate=60.0), StreamEntry(480, "u2", frame_rate=30.0)],
        None,
        "",
        download_path,
        content_type,
        None,
    )
    item.total_size = "595.34 MB"
    return item


def open_window(tmp_path, *items: ContentItem) -> VodDownloader:
    """실제 메인 창에 카드를 넣는다 — 이름이 빈 카드는 템플릿 "{title} {resolution}"으로 등록한 카드가 된다."""
    win = VodDownloader()
    _OPENED.append(win)
    win.resize(1000, win.height())
    win.show()
    QTest.qWaitForWindowExposed(win)
    for item in items:
        win.contentManager.model.addItem(item)
    _pump()
    for item in items:
        register_name(item)
    return win


def register_name(item: ContentItem) -> None:
    """이름이 빈 카드에 템플릿 "{title} {resolution}"으로 파일 이름을 채운다 — 카드가 해상도를 고른 뒤에 부른다(#648)."""
    if not item.file_name:
        fill_file_name(item, "{title} {resolution}")


def ask_section_editor(win: VodDownloader, item: ContentItem) -> None:
    """메인 창에 그 카드의 구간 창을 청한다 — 카드의 구간 요약 클릭 길은 #550에서 없어졌다."""
    win.onCardSectionEdit(item)
    _pump()


def open_editor(qtbot, win: VodDownloader, item: ContentItem) -> SectionEditDialog:
    """카드를 눌러 편집 창을 열고 조회가 끝나기를 기다린다."""
    ask_section_editor(win, item)
    dialog = win._sectionDialog
    assert dialog is not None, "구간 창을 청했는데 열리지 않았다"
    qtbot.waitUntil(lambda: dialog.viewModel().state != "loading", timeout=3000)
    _pump()
    return dialog


def type_into(edit, text: str) -> None:
    """시각(시분초 칸 + 프레임 칸)을 비우고 키 입력으로 값을 넣는다 — 칸을 떠나지 않는다.

    text는 ``HH:MM:SS:FF`` 꼴이다(콜론은 읽기 좋으라고 적은 것 — 칸은 숫자만 받는다). 끝 두
    자리를 프레임 칸에, 그 앞을 시분초 칸에 친다(tests/app/gui/section_input.py).
    """
    type_time(edit, text)


def leave(edit) -> None:
    """그 시각의 편집을 끝낸다 — 두 칸을 모두 떠날 때 스스로 하는 일(`commit`)이다."""
    leave_time(edit)


def set_rows(dialog, rows: list[tuple[str, str]]) -> None:
    """편집 창의 행을 주어진 (시작, 끝) 타임코드로 만든다 — 추가 버튼과 키 입력으로, 칸마다 떠난다."""
    while len(dialog._rows) < len(rows):
        dialog.addButton.click()
        _pump()
    for index, (start, end) in enumerate(rows):
        for edit, text in (
            (dialog._rows[index].startEdit, start),
            (dialog._rows[index].endEdit, end),
        ):
            type_into(edit, text)
            leave(edit)


def press_ok(dialog) -> None:
    dialog.okButton.click()
    _pump()


def press_cancel(dialog) -> None:
    dialog.cancelButton.click()
    _pump()


def summary_text(win: VodDownloader, item: ContentItem) -> str:
    return shown(win.listView.widgetFor(item).fileSizeLabel)


def notice_of(win: VodDownloader, item: ContentItem) -> str:
    """카드가 구간 요약 뒤에 붙이는 알림 — 폭이 모자라 떼인 것과 무관한 전문.

    알림은 3줄에 들어갈 때만 정보 글 뒤에 붙는다. 들어가는 폭은 폰트마다 달라(로컬과 CI의
    offscreen 폰트가 다르다) 라벨의 글자로 재면 폰트에 기댄다. 알림 전문을 읽고, 라벨에는
    정보 글이 알림을 붙인 꼴인지 뗀 꼴인지만 본다(#550).
    """
    notice = card_text.section_notice(item)
    text = summary_text(win, item)
    allowed = {card_text.info_text(item), card_text.info_text(item, with_notice=False)}
    assert text in allowed, f"정보 글이 알림을 붙인 꼴도 뗀 꼴도 아니다: {text!r}"
    return notice


# ================================================================ 열기


def test_clicking_the_summary_of_a_waiting_card_opens_the_editor_with_the_whole_video(
    qtbot, tmp_path, basis
) -> None:
    """대기 카드의 구간 요약을 누르면 편집 창이 열리고 빈 행 하나가 보여야 한다.

    60fps · 길이 3600초, 구간 없는 카드
    -> 조회 중에는 안내가 보이고 확인이 꺼져 있다
    -> 조회 뒤 행 1개 ("", ""), 확인 켜짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)

    basis.gate.clear()  # 조회를 붙잡아 둔다 — 조회 중 화면을 본다
    ask_section_editor(win, item)
    dialog = win._sectionDialog
    assert dialog is not None and dialog.isVisible() and dialog.isModal()
    assert shown(dialog.statusLabel) == dialog.viewModel().loadingText()
    assert not dialog.okButton.isEnabled() and not dialog.scrollArea.isVisible()

    basis.gate.set()
    qtbot.waitUntil(lambda: dialog.viewModel().state == "ready", timeout=3000)
    _pump()
    assert basis.calls == [item]
    assert not dialog.statusLabel.isVisible()
    assert [(row.startEdit.text(), row.endEdit.text()) for row in dialog._rows] == [("", "")]
    assert dialog.okButton.isEnabled()


@pytest.mark.parametrize(
    "state", [DownloadState.RUNNING, DownloadState.PAUSED, DownloadState.FINISHED]
)
def test_clicking_the_summary_of_a_card_that_is_not_waiting_opens_nothing(
    tmp_path, basis, state
) -> None:
    """대기가 아닌 카드의 구간 창을 청하면 편집 창이 열리지 않아야 한다.

    상태가 RUNNING · PAUSED · FINISHED인 카드
    -> 편집 창 없음, 조회 0건
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    item.downloadState = state
    win.contentManager.model.notifyChanged(item)
    _pump()

    ask_section_editor(win, item)

    assert win._sectionDialog is None
    assert basis.calls == []


def test_clicking_the_summary_of_a_clip_card_opens_nothing(tmp_path, basis) -> None:
    """클립 카드는 대기 상태여도 구간 창이 열리지 않아야 한다.

    content_type="clip"인 대기 카드
    -> 편집 창 없음, 조회 0건
    """
    item = _make_item(str(tmp_path), content_type="clip")
    win = open_window(tmp_path, item)

    ask_section_editor(win, item)

    assert win._sectionDialog is None
    assert basis.calls == []


def test_failed_lookup_shows_the_reason_and_blocks_editing(qtbot, tmp_path, basis) -> None:
    """조회가 실패하면 실패 안내가 보이고 확인할 수 없어야 한다.

    조회 대역이 예외를 던짐
    -> 안내 문구 표시, 행 0개, 확인 꺼짐, 취소로 닫으면 구간은 그대로 빈 튜플
    """
    basis.fail = True
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)

    dialog = open_editor(qtbot, win, item)

    assert dialog.viewModel().state == "failed"
    assert shown(dialog.statusLabel) == dialog.viewModel().failureText()
    assert "조회 실패(대역)" not in dialog.statusLabel.text()  # 원시 예외 문자열을 올리지 않는다
    assert dialog._rows == [] and not dialog.scrollArea.isVisible()
    assert not dialog.okButton.isEnabled()
    press_cancel(dialog)
    assert win._sectionDialog is None and item.selections == ()


# ================================================================ 쓰기


def test_confirming_three_sections_writes_them_to_the_card_in_row_order(
    qtbot, tmp_path, basis
) -> None:
    """구간 셋을 넣고 확인하면 카드에 행 순서대로 쓰이고 요약이 바뀌어야 한다.

    60fps. 행: 00:10:00:00~00:20:00:00, 00:30:00:30~00:31:00:00, 00:00:05:00~00:00:06:00
    -> selections == ((600, 1200), (1800.5, 1860), (5, 6)), 정보 글 끝 「 · Sections 3」
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(
        dialog,
        [
            ("00:10:00:00", "00:20:00:00"),
            ("00:30:00:30", "00:31:00:00"),
            ("00:00:05:00", "00:00:06:00"),
        ],
    )
    press_ok(dialog)

    assert win._sectionDialog is None
    assert item.selections == (
        TimeRange(600.0, 1200.0),
        TimeRange(1800.5, 1860.0),  # FF 30 ÷ 60fps = 0.5초
        TimeRange(5.0, 6.0),
    )
    assert item.section_frame_rate == Fraction(60)
    # 길이의 합 600 + 59.5 + 1 = 660.5초 → "11:00"(초 아래 버림)
    assert summary_text(win, item).endswith(" · Sections 3")


def test_confirming_the_single_whole_row_keeps_the_card_a_whole_download(
    qtbot, tmp_path, basis
) -> None:
    """영상 전체 한 행뿐이면 확인해도 카드의 구간은 빈 튜플이고 표시가 그대로여야 한다.

    구간 없는 카드에서 편집 창을 열고 그대로 확인
    -> selections == (), 요약 자리의 글자는 열기 전과 같다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    before = summary_text(win, item)
    dialog = open_editor(qtbot, win, item)

    press_ok(dialog)

    assert item.selections == ()
    assert item.section_frame_rate is None
    assert summary_text(win, item) == before


def test_cancel_leaves_the_card_untouched(qtbot, tmp_path, basis) -> None:
    """취소로 닫으면 넣은 구간이 카드에 쓰이지 않아야 한다.

    행을 00:10:00:00~00:20:00:00으로 고친 뒤 취소
    -> selections == ()
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])

    press_cancel(dialog)

    assert item.selections == ()


def test_reopening_shows_the_sections_already_on_the_card(qtbot, tmp_path, basis) -> None:
    """구간이 있는 카드에서 다시 열면 그 구간이 행으로 보여야 한다.

    selections = ((600, 1200), (1800.5, 1860)), 60fps
    -> 행 ("00:10:00:00", "00:20:00:00"), ("00:30:00:30", "00:31:00:00")
    """
    item = _make_item(str(tmp_path))
    item.selections = (TimeRange(600.0, 1200.0), TimeRange(1800.5, 1860.0))
    win = open_window(tmp_path, item)

    dialog = open_editor(qtbot, win, item)

    assert [(row.startEdit.text(), row.endEdit.text()) for row in dialog._rows] == [
        ("00:10:00:00", "00:20:00:00"),
        ("00:30:00:30", "00:31:00:00"),
    ]


# ================================================================ 검증


ALL_FOUR = {"start clock", "start frame", "end clock", "end frame"}


def flagged_fields(row) -> set[str]:
    """붉게 칠해진 칸의 이름 — "start clock" · "start frame" · "end clock" · "end frame"."""
    fields = {
        "start clock": row.startEdit.clockEdit,
        "start frame": row.startEdit.frameEdit,
        "end clock": row.endEdit.clockEdit,
        "end frame": row.endEdit.frameEdit,
    }
    return {name for name, widget in fields.items() if widget.property("invalid") is True}


@pytest.mark.parametrize(
    "start, end, message, flagged",
    [
        # 시각 전체의 오류 — 시작과 끝의 두 칸 모두
        ("00:20:00:00", "00:10:00:00", "Start must be before end", ALL_FOUR),  # 역방향
        ("00:10:00:00", "00:10:00:00", "Start must be before end", ALL_FOUR),  # 길이 0
        # 시작과 끝이 모두 영상 끝을 넘음 — 넘은 시각의 칸 모두. 끝만 넘은 것은 오류가 아니라
        # 영상 끝으로 맞춘다(아래 "끝이 영상 끝을 넘으면 맞춘다"의 테스트들)
        ("01:10:00:00", "01:20:00:00", "Selection is outside the video", ALL_FOUR),
        # 초 · 분 · 프레임의 넘침은 오류가 아니다 — 칸을 떠나면 최대값으로 맞춘다
        # (아래 "칸의 최대값으로 맞춘다"의 테스트들)
    ],
)
def test_invalid_input_is_shown_on_the_row_and_cannot_be_confirmed(
    qtbot, tmp_path, basis, start, end, message, flagged
) -> None:
    """틀린 입력은 그 행에 오류로 보이고, 틀린 칸만 붉게 칠해지며, 확인으로 카드에 쓰이지 않아야 한다.

    60fps · 길이 3600초에서 위 표의 (시작, 끝)
    -> 행의 문구 == message, 붉게 칠해진 칸 == flagged, 확인 꺼짐, 확인을 눌러도 selections == ()
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [(start, end)])

    row = dialog._rows[0]
    assert shown(row.errorLabel) == message
    assert flagged_fields(row) == flagged
    assert not dialog.okButton.isEnabled()
    dialog.accept()  # 꺼진 버튼을 건너뛰어 직접 확인을 청해도
    _pump()
    assert win._sectionDialog is dialog, "오류가 있는데 창이 닫혔다"
    assert item.selections == ()


def test_frame_field_and_range_follow_the_looked_up_frame_rate_and_length(
    qtbot, tmp_path, basis
) -> None:
    """FF의 범위와 구간의 끝은 조회한 프레임률 · 길이로 판정해야 한다.

    29.97fps(2997/100) · 길이 10.02초
    -> 끝 "00:00:10:00" 통과 / "00:00:09:30"은 FF가 최대(29)로 맞춰져 "00:00:09:29" /
       "00:00:10:01"(10.0334초)은 길이를 넘어 영상 끝 "00:00:10:00"으로 맞춰진다
    -> 통과한 "00:00:01:15"~"00:00:10:00"의 시작 == 1 + 15 × 100 ÷ 2997초
    """
    basis.fps = Fraction(2997, 100)
    basis.duration = 10.02
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    set_rows(dialog, [("00:00:01:15", "00:00:09:30")])
    assert row.endEdit.text() == "00:00:09:29" and not row.errorLabel.isVisible()
    set_rows(dialog, [("00:00:01:15", "00:00:10:01")])
    assert row.endEdit.text() == "00:00:10:00" and not row.errorLabel.isVisible()
    set_rows(dialog, [("00:00:01:15", "00:00:10:00")])
    assert not row.errorLabel.isVisible()
    press_ok(dialog)

    assert len(item.selections) == 1
    assert item.selections[0].start == pytest.approx(1 + 1500 / 2997, abs=1e-12)
    assert item.selections[0].end == 10.0


def test_a_section_one_frame_long_is_accepted_and_the_same_frame_twice_is_not(
    qtbot, tmp_path, basis
) -> None:
    """한 프레임짜리 구간은 통과하고, 시작과 끝이 둘 다 같은 구간 둘은 막혀야 한다.

    60fps. 00:10:00:00~00:10:00:01 한 행 -> 오류 없음
    같은 행을 하나 더 -> 두 행 모두 "Duplicate selection", 확인 꺼짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("00:10:00:00", "00:10:00:01")])
    assert not dialog._rows[0].errorLabel.isVisible() and dialog.okButton.isEnabled()

    set_rows(dialog, [("00:10:00:00", "00:10:00:01"), ("00:10:00:00", "00:10:00:01")])
    assert [shown(row.errorLabel) for row in dialog._rows] == ["Duplicate selection"] * 2
    assert not dialog.okButton.isEnabled()


def test_overlapping_sections_are_accepted(qtbot, tmp_path, basis) -> None:
    """겹치는 구간은 통과해야 한다.

    60fps. 00:10:00:00~00:20:00:00, 00:15:00:00~00:25:00:00
    -> 오류 없음, 확인하면 두 구간이 쓰인다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:15:00:00", "00:25:00:00")])
    press_ok(dialog)

    assert item.selections == (TimeRange(600.0, 1200.0), TimeRange(900.0, 1500.0))


def test_the_twenty_first_section_cannot_be_added(qtbot, tmp_path, basis) -> None:
    """구간이 20개면 추가 버튼이 꺼지고 21번째 행이 생기지 않아야 한다.

    추가 버튼을 19번 눌러 20행(모두 빈 행 — 구간으로는 맨 위 한 행만 센다)
    -> 추가 버튼 꺼짐, 뷰모델에 직접 추가를 청해도 20행, 머리줄의 구간 수는 1
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    for _ in range(19):
        assert dialog.addButton.isEnabled()
        dialog.addButton.click()
        _pump()

    assert len(dialog._rows) == 20
    assert not dialog.addButton.isEnabled()
    dialog.viewModel().addRow()
    _pump()
    assert len(dialog._rows) == 20 and len(dialog.viewModel().rows) == 20
    assert shown(dialog.headerLabel) == "Sections 1 / 20 · 60fps · video ends at 01:00:00:00"


ABOVE_MAX = "Above the maximum — leaving the field sets it to the maximum"
SET_TO_MAX = "Set to the maximum ({0})"


def _notice(row) -> str:
    """행 아래에 지금 보이는 흐린 안내의 전문. 보이지 않으면 빈 문자열.

    보이는 글이 아니라 전문을 읽는다 — 글꼴이 넓으면 안내가 말줄임되고(잘린 글은 툴팁), 말줄임 자체는
    `test_a_message_too_long_for_the_row_is_elided_on_one_line`이 잰다(#586 — 손잡이만큼 안내 줄이 좁아졌다).
    """
    return row.noticeLabel.text() if row.noticeLabel.isVisible() else ""


@pytest.mark.parametrize(
    ("fps", "column", "typed", "settled"),
    [
        (60, "startEdit", "00:75:00:00", "00:59:00:00"),  # 분 75
        (60, "startEdit", "00:00:99:00", "00:00:59:00"),  # 초 99
        (60, "startEdit", "00:10:00:75", "00:10:00:59"),  # 프레임 75 — 60fps의 프레임은 59까지
        (60, "endEdit", "00:20:00:75", "00:20:00:59"),
        (30, "startEdit", "00:10:00:45", "00:10:00:29"),  # 30fps의 프레임은 29까지
        (60, "startEdit", "00:75:99:75", "00:59:59:59"),  # 셋이 함께 넘는다
    ],
    ids=["분 75", "초 99", "프레임 75", "끝의 프레임 75", "30fps 프레임 45", "셋 모두"],
)
def test_digits_above_the_maximum_are_set_to_the_maximum_when_the_field_is_left(
    qtbot, tmp_path, basis, fps, column, typed, settled
) -> None:
    """분 · 초 · 프레임이 최대를 넘은 채 칸을 떠나면 오류 없이 최대값으로 맞춰지고, 맞췄다는 안내가 보여야 한다.

    3600초 영상. 표의 프레임률에서 표의 칸에 값을 치고 떠남
    -> 치는 동안: 값은 친 그대로, 오류 없음 · 칸 강조 없음, 안내 == 넘음 안내, 확인 켜짐
    -> 떠난 뒤: 값 == settled, 오류 없음 · 칸 강조 없음, 안내 == "Set to the maximum (settled)", 확인 켜짐
    """
    basis.fps = Fraction(fps)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    edit = getattr(row, column)

    type_into(edit, typed)
    _pump()
    during = (edit.text(), error_shown(row), flagged_fields(row), _notice(row))
    confirmable = dialog.okButton.isEnabled()
    leave(edit)
    _pump()

    assert during == (typed, "", set(), ABOVE_MAX)
    assert confirmable, "치는 칸의 넘침은 확인을 막지 않는다 — 확인이 그 칸을 맞춘다"
    assert edit.text() == settled
    assert (error_shown(row), flagged_fields(row)) == ("", set())
    assert _notice(row) == SET_TO_MAX.format(settled)
    assert dialog.okButton.isEnabled()


def test_an_end_that_is_not_a_timecode_is_left_as_it_is_and_shown_as_a_format_error(
    qtbot, tmp_path, basis
) -> None:
    """타임코드로 읽히지 않는 끝 값은 편집을 끝내도 영상 끝으로 맞추지 않고 그대로 두며, 형식 오류로 보여야 한다.

    60fps · 3600초. 뷰모델의 끝 칸에 칸이 모자란 글 "12:34:56"을 편집을 끝낸 값으로 넣음
    -> 끝의 글 == "12:34:56" 그대로, 맞춘 행 없음, 행의 문구 == "Invalid timecode format", 확인 꺼짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    viewmodel = dialog.viewModel()

    viewmodel.setText(0, 1, "12:34:56")
    _pump()

    assert viewmodel.rows[0][1] == "12:34:56"
    assert viewmodel.clampedRow() is None
    assert shown(dialog._rows[0].errorLabel) == "Invalid timecode format"
    assert not dialog.okButton.isEnabled()


@pytest.mark.parametrize(
    ("part", "digits", "typed", "settled"),
    [
        ("clockEdit", "7500", "00:75:00:00", "00:59:00:00"),  # 여섯 자리 가운데 넷 — 분 75
        ("clockEdit", "99", "00:00:99:00", "00:00:59:00"),  # 여섯 자리 가운데 둘 — 초 99
        ("clockEdit", "007500", "00:75:00:00", "00:59:00:00"),  # 여섯 자리를 다 채웠다
        ("frameEdit", "75", "00:00:00:75", "00:00:00:59"),  # 프레임 두 자리를 다 채웠다
    ],
    ids=["분 75 — 덜 채움", "초 99 — 덜 채움", "분 75 — 다 채움", "프레임 75 — 다 채움"],
)
def test_the_over_the_maximum_notice_waits_until_the_field_is_full(
    qtbot, tmp_path, basis, part, digits, typed, settled
) -> None:
    """최대를 넘는다는 안내는 넘은 칸의 자리를 다 채웠을 때만 보이고, 덜 채웠어도 칸을 떠나면 맞춰져야 한다.

    60fps · 3600초. 시작 시각의 표의 칸에 표의 숫자를 침(시분초 칸은 여섯 자리, 프레임 칸은 두 자리)
    -> 치는 동안: 값 == typed 그대로, 오류 없음, 안내 == (다 채웠으면 넘음 안내, 아니면 없음)
    -> 떠난 뒤: 값 == settled, 안내 == "Set to the maximum (settled)"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    field = getattr(row.startEdit, part)
    full = len(digits) == (6 if part == "clockEdit" else 2)

    QTest.keyClicks(field, digits)
    _pump()
    during = (row.startEdit.text(), error_shown(row), _notice(row))
    leave(row.startEdit)
    _pump()

    assert during == (typed, "", ABOVE_MAX if full else "")
    assert row.startEdit.text() == settled
    assert _notice(row) == SET_TO_MAX.format(settled)


def test_a_pasted_value_above_the_maximum_is_set_at_once(
    qtbot, tmp_path, basis, monkeypatch
) -> None:
    """붙여넣은 값의 분 · 초 · 프레임이 최대를 넘으면 칸을 떠나기를 기다리지 않고 바로 최대값으로 맞춰야 한다.

    60fps · 3600초. 클립보드 "00:75:99:75"를 시작 시분초 칸에 붙여넣음(포커스는 그 칸에 그대로)
    -> 시작 == "00:59:59:59", 맞춘 안내, 오류 없음
    """

    class _Clipboard:
        def text(self) -> str:
            return "00:75:99:75"

        def setText(self, text: str) -> None:
            pass

    monkeypatch.setattr(
        "app.widgets.timecode_edit.QGuiApplication.clipboard", staticmethod(lambda: _Clipboard())
    )
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    row.startEdit.clockEdit.setFocus()

    row.startEdit.clockEdit.paste()
    _pump()

    assert row.startEdit.text() == "00:59:59:59"
    assert (error_shown(row), _notice(row)) == ("", SET_TO_MAX.format("00:59:59:59"))


@pytest.mark.parametrize(
    ("text", "message", "flagged"),
    [
        ("00:10:60:00", "Minutes and seconds must be below 60", {"start clock"}),
        ("00:10:00:60", "Frame number must be below the frame rate", {"start frame"}),
    ],
    ids=["초 60", "프레임 60"],
)
def test_an_overflow_left_in_a_field_nobody_is_typing_in_is_shown_as_an_error(
    qtbot, tmp_path, basis, text, message, flagged
) -> None:
    """치고 있지 않은 칸에 넘는 값이 맞춰지지 않은 채 남아 있으면 그 칸의 오류로 보이고 확인을 막아야 한다.

    60fps. 뷰모델의 시작 칸에 넘는 값을 "치는 도중의 값"으로 직접 넣음(창은 아무 칸도 치고 있지 않다)
    -> 행의 문구 == message, 붉게 칠해진 칸 == flagged, 확인 꺼짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    dialog.viewModel().setText(0, 0, text, False)
    _pump()

    row = dialog._rows[0]
    assert shown(row.errorLabel) == message
    assert flagged_fields(row) == flagged
    assert not dialog.okButton.isEnabled()


def type_more(edit, digits: str) -> None:
    """시분초 칸을 비우지 않고 숫자를 이어 친다 — 한 글자씩 치며 화면을 보는 테스트용."""
    type_clock(edit, digits)


def error_shown(row) -> str:
    """행 아래에 지금 보이는 오류 문구. 보이지 않으면 빈 문자열."""
    return shown(row.errorLabel) if row.errorLabel.isVisible() else ""


def test_start_past_the_end_is_flagged_while_typing(qtbot, tmp_path, basis) -> None:
    """시작 칸을 치는 중 시작이 끝과 같거나 넘으면 칸을 떠나기 전에 바로 오류를 띄워야 한다.

    60fps · 3600초. 끝을 00:10:00:00으로 둔 행의 시작 시분초 칸에 2 · 0 · 0 · 0을 차례로 침
    -> 00:02:00(숫자 셋)까지는 오류 없음, 00:20:00(숫자 넷)이 되는 순간
       "Start must be before end"와 두 칸 강조, 확인 꺼짐 — 칸을 떠나지 않았다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    type_into(row.endEdit, "100000")
    leave(row.endEdit)

    type_into(row.startEdit, "20000")
    assert row.startEdit.text() == "00:02:00:00" and error_shown(row) == ""

    type_more(row.startEdit, "0")

    assert row.startEdit.text() == "00:20:00:00"
    assert error_shown(row) == "Start must be before end"
    assert row.startEdit.property("invalid") is True and row.endEdit.property("invalid") is True
    assert not dialog.okButton.isEnabled()


def test_an_end_still_below_the_start_waits_until_the_field_is_left(qtbot, tmp_path, basis) -> None:
    """끝 칸을 치는 중 끝이 아직 시작에 못 미치는 것은 칸을 떠날 때까지 띄우지 않되, 확인은 꺼 두어야 한다.

    60fps · 3600초. 시작 00:10:00:00인 행의 끝 시분초 칸을 비우고 2 · 0 · 0 · 0을 차례로 침
    -> 00:02:00(숫자 셋)까지 매 단계: 오류 문구 없음, 칸 강조 없음, 확인 꺼짐
    -> 00:20:00(숫자 넷): 오류 없음, 확인 켜짐
    끝을 프레임 5로 바꾸고 칸을 떠남 -> "Start must be before end", 시작 칸도 함께 강조
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    type_into(row.startEdit, "00:10:00:00")
    leave(row.startEdit)

    type_into(row.endEdit, "")
    for digit in "200":
        type_more(row.endEdit, digit)
        assert error_shown(row) == "", f"{row.endEdit.text()}: 치는 도중에 오류가 떴다"
        assert row.endEdit.property("invalid") is False
        assert not dialog.okButton.isEnabled(), "띄우지 않은 오류가 확인을 막지 않는다"
    type_more(row.endEdit, "0")
    assert row.endEdit.text() == "00:20:00:00"
    assert error_shown(row) == "" and dialog.okButton.isEnabled()

    type_into(row.endEdit, "00:00:00:05")
    assert error_shown(row) == ""
    leave(row.endEdit)

    assert error_shown(row) == "Start must be before end"
    assert row.startEdit.property("invalid") is True and row.endEdit.property("invalid") is True


def test_a_field_overflow_on_the_way_to_a_valid_value_is_not_flagged(
    qtbot, tmp_path, basis
) -> None:
    """치는 도중 잠깐 생기는 자리 넘침(초 ≥ 60)은 값을 바꾸지 않고 아무것도 띄우지 않으며, 다 친 값이 유효하면 그대로 남아야 한다.

    30fps · 3600초. 끝 시분초 칸에 1 · 9 · 0 · 0을 차례로 침
    -> "190"(00:01:90 — 초 90은 넘친다. 여섯 자리 가운데 셋만 찼다)에서 값 그대로, 오류 · 안내 없음
    -> "1900"(00:19:00)을 치고 칸을 떠나면 값 == "00:19:00:00"(맞춰지지 않았다), 오류 · 안내 없음, 확인 켜짐
    """
    basis.fps = Fraction(30)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    type_into(row.endEdit, "")  # 두 칸을 비운다
    type_more(row.endEdit, "190")
    assert row.endEdit.text() == "00:01:90:00"
    assert (error_shown(row), _notice(row)) == ("", "")

    type_more(row.endEdit, "0")
    leave(row.endEdit)

    assert row.endEdit.text() == "00:19:00:00"
    assert (error_shown(row), _notice(row)) == ("", "") and dialog.okButton.isEnabled()


def test_a_frame_past_the_frame_rate_shows_a_notice_while_typed_and_is_set_when_left(
    qtbot, tmp_path, basis
) -> None:
    """프레임 칸에 프레임률 이상을 치면 값을 바꾸지 않고 안내만 보이고, 칸을 떠나면 프레임률 − 1로 맞춰져야 한다.

    60fps. 끝 프레임 칸에 6 -> 안내 없음(00:30:00:06). 0을 더 침(60)
    -> 값 == "00:30:00:60" 그대로, 오류 없음 · 칸 강조 없음, 넘음 안내
    세 자리째 5를 침 -> 받지 않는다(값은 그대로 60). 칸을 떠남 -> "00:30:00:59", 맞춘 안내
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    type_into(row.endEdit, "00:30:00:00")

    type_frame(row.endEdit, "6")
    assert row.endEdit.text() == "00:30:00:06" and _notice(row) == ""

    type_frame(row.endEdit, "0")

    assert row.endEdit.text() == "00:30:00:60"
    assert (error_shown(row), flagged_fields(row), _notice(row)) == ("", set(), ABOVE_MAX)

    type_frame(row.endEdit, "5")
    assert row.endEdit.text() == "00:30:00:60"
    leave(row.endEdit)
    _pump()

    assert row.endEdit.text() == "00:30:00:59"
    assert _notice(row) == SET_TO_MAX.format("00:30:00:59")


def test_an_error_disappears_at_once_when_the_value_becomes_valid(qtbot, tmp_path, basis) -> None:
    """오류는 값이 유효해지는 순간 칸을 떠나지 않아도 바로 사라져야 한다.

    60fps · 3600초. 끝이 00:10:00:00인 행의 시작 시분초 칸에 2000(00:20:00 — 끝보다 뒤)을 쳐
    오류가 뜬 뒤 Backspace -> 00:02:00이 되는 순간 오류 문구 없음, 칸 강조 없음, 확인 켜짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    type_into(row.endEdit, "00:10:00:00")
    leave(row.endEdit)
    type_into(row.startEdit, "00:20:00:00")
    assert error_shown(row) == "Start must be before end"

    QTest.keyClick(row.startEdit.clockEdit, Qt.Key.Key_Backspace)
    _pump()

    assert row.startEdit.text() == "00:02:00:00"
    assert error_shown(row) == "" and row.startEdit.property("invalid") is False
    assert dialog.okButton.isEnabled()


def test_an_error_caused_in_another_row_shows_at_once(qtbot, tmp_path, basis) -> None:
    """치고 있는 칸 때문에 다른 행에 생긴 오류는 그 행에 바로 띄우고, 치고 있는 행의 것은 떠날 때 띄워야 한다.

    60fps. 첫째 행 00:10:00:00~00:20:00:00, 둘째 행 00:10:00:00~00:30:00:00.
    둘째 행의 끝 칸에 200000을 쳐 첫째 행과 같게 만듦(칸을 떠나지 않는다)
    -> 첫째 행: "Duplicate selection" 바로 표시. 둘째 행(치는 중): 오류 문구 없음. 확인 꺼짐
    둘째 행의 끝 칸을 떠남 -> 둘째 행에도 "Duplicate selection"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:10:00:00", "00:30:00:00")])
    first, second = dialog._rows

    type_into(second.endEdit, "200000")

    assert error_shown(first) == "Duplicate selection", "다른 행에 생긴 오류가 늦게 뜬다"
    assert error_shown(second) == ""
    assert not dialog.okButton.isEnabled()

    leave(second.endEdit)
    assert error_shown(second) == "Duplicate selection"


def test_every_error_is_shown_at_once_when_the_window_opens(qtbot, tmp_path, basis) -> None:
    """창을 열 때는 치고 있는 칸이 없으므로 떠날 때 띄우는 종류의 오류도 바로 띄워야 한다.

    카드의 구간이 600~1200초 둘(같은 구간 두 개 — 중복)인 채로 편집 창을 엶
    -> 두 행 모두 "Duplicate selection", 확인 꺼짐
    """
    item = _make_item(str(tmp_path))
    item.selections = (TimeRange(600.0, 1200.0), TimeRange(600.0, 1200.0))
    win = open_window(tmp_path, item)

    dialog = open_editor(qtbot, win, item)

    assert [error_shown(row) for row in dialog._rows] == ["Duplicate selection"] * 2
    assert not dialog.okButton.isEnabled()


def test_typed_digits_reach_the_card_and_the_fields_have_no_tooltip(qtbot, tmp_path, basis) -> None:
    """숫자만 쳐서 넣은 값이 카드에 쓰이고, 칸에는 툴팁이 없어야 한다 (#586).

    60fps. 시작의 시분초 칸에 503 · 프레임 칸에 30(00:05:03:30), 끝의 시분초 칸에 1000(00:10:00:00)을 치고 확인
    -> 시작의 값 "00:05:03:30", 두 칸의 툴팁 "", selections == ((303.5, 600),)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    type_into(row.startEdit, "50330")
    leave(row.startEdit)
    type_into(row.endEdit, "100000")
    leave(row.endEdit)

    assert row.startEdit.text() == "00:05:03:30"
    # 칸 툴팁(밀리초 · 쓰는 법)은 없앴다 — 입력법은 목록 아래 안내 한 줄이다(#586)
    assert row.startEdit.clockEdit.toolTip() == ""
    assert row.startEdit.frameEdit.toolTip() == ""
    press_ok(dialog)
    assert item.selections == (TimeRange(303.5, 600.0),)


def test_ok_takes_the_digits_of_the_field_still_being_typed(qtbot, tmp_path, basis) -> None:
    """칸을 떠나지 않고 확인을 눌러도 그 칸에 친 숫자가 카드에 쓰여야 한다.

    60fps. 끝 칸에 100000(00:10:00:00)을 치고 칸을 떠나지 않은 채 확인을 누름
    -> selections == ((0, 600),)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    type_into(dialog._rows[0].endEdit, "100000")
    press_ok(dialog)

    assert item.selections == (TimeRange(0.0, 600.0),)


@pytest.mark.parametrize("text", ["00:10:00", "5:03", "00:10:00.500", "00:10:00:0x"])
def test_viewmodel_still_refuses_text_that_is_not_four_fields(qtbot, tmp_path, basis, text) -> None:
    """뷰모델은 네 칸이 아니거나 숫자가 아닌 글을 형식 오류로 봐야 한다 — 입력 칸이 막아 주는 것에 기대지 않는다.

    60fps. 뷰모델의 첫 행 시작 칸에 세 칸 · 두 칸 · 밀리초 · 숫자 아닌 글자를 직접 넣음
    (빈 글은 빈 시각이다 — 오류가 아니다)
    -> 그 행의 오류 키 == "Invalid timecode format", 확인할 수 없다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    viewmodel = dialog.viewModel()

    viewmodel.setText(0, 0, text)

    assert viewmodel.errorKey(0) == "Invalid timecode format"
    assert not viewmodel.canCommit()


# ================================================================ 순서 · 삭제


def test_moved_rows_reach_the_engine_in_the_new_order_with_matching_file_numbers(
    qtbot, tmp_path, basis, monkeypatch
) -> None:
    """위 · 아래로 바꾼 행의 순서가 엔진에 넘어가는 구간 순서이고 파일 이름의 _N이어야 한다.

    행 A(600~1200) · B(1800~1860) · C(5~6)에서 C의 시작 칸 Alt+↑를 두 번, A(이제 2번째)의 시작 칸
    Alt+↓를 한 번(#586 — ▲ ▼를 대신한다). 맨 위 행의 Alt+↑ · 맨 아래 행의 Alt+↓
    -> 순서 C · B · A, 끝에서는 그대로
    -> 제출된 content.selections == (C, B, A), selection_paths의 이름 == "제목 1080p_1.mp4" ~ "_3.mp4"
    """
    submissions: list = []

    class _Handle:
        def elapsed_seconds(self) -> float:
            return 1.0

        def wait(self, timeout=None) -> bool:
            return True

    class _Service:
        def submit(self, content, **kwargs) -> "_Handle":
            submissions.append(content)
            return _Handle()

    monkeypatch.setattr(mw_mod.QMessageBox, "warning", lambda *a, **k: None)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    win.downloadViewModel._service = _Service()
    dialog = open_editor(qtbot, win, item)
    set_rows(
        dialog,
        [
            ("00:10:00:00", "00:20:00:00"),
            ("00:30:00:00", "00:31:00:00"),
            ("00:00:05:00", "00:00:06:00"),
        ],
    )

    alt_move(dialog._rows[2].startEdit.clockEdit, Qt.Key.Key_Up)
    alt_move(dialog._rows[1].startEdit.clockEdit, Qt.Key.Key_Up)
    alt_move(dialog._rows[1].startEdit.clockEdit, Qt.Key.Key_Down)
    moved = [list(row) for row in dialog.viewModel().rows]
    alt_move(dialog._rows[0].startEdit.clockEdit, Qt.Key.Key_Up)
    alt_move(dialog._rows[2].startEdit.clockEdit, Qt.Key.Key_Down)
    assert dialog.viewModel().rows == moved, "끝에서는 옮기지 않는다"
    press_ok(dialog)

    expected = (TimeRange(5.0, 6.0), TimeRange(1800.0, 1860.0), TimeRange(600.0, 1200.0))
    assert item.selections == expected
    try:
        win.downloadButton.click()
        _pump()
        assert len(submissions) == 1, "전역 다운로드가 카드를 엔진에 넘기지 않았다"
        content = submissions[0]
        assert content.selections == expected
        assert [os.path.basename(path) for path in content.selection_paths] == [
            f"제목 1080p_{number}.mp4" for number in (1, 2, 3)
        ]
    finally:
        if submissions:
            release_output_paths(submissions[0].selection_paths)


def test_deleting_a_row_removes_that_section_and_the_last_row_stays(qtbot, tmp_path, basis) -> None:
    """삭제는 그 행만 지우고, 하나 남은 행은 지워지지 않고 값만 비워져야 한다.

    행 A(600~1200) · B(1800~1860)에서 A의 ✕ -> 행 B만 남는다
    B의 ✕(값이 있어 켜져 있다) -> 행은 하나 그대로이고 값이 비워진다, 확인하면 selections == ()
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:30:00:00", "00:31:00:00")])

    dialog._rows[0].deleteButton.click()
    _pump()
    assert [(row.startEdit.text(), row.endEdit.text()) for row in dialog._rows] == [
        ("00:30:00:00", "00:31:00:00")
    ]

    assert dialog._rows[0].deleteButton.isEnabled()
    dialog._rows[0].deleteButton.click()
    _pump()
    assert [(row.startEdit.text(), row.endEdit.text()) for row in dialog._rows] == [("", "")]
    press_ok(dialog)
    assert item.selections == ()


# ================================================================ 편집 중 건너뛰기


def test_the_card_being_edited_is_skipped_and_the_next_card_starts(
    qtbot, tmp_path, basis, started
) -> None:
    """편집 창이 열린 카드는 시작되지 않고 다음 카드가 시작되어야 한다.

    카드 A(첫 줄) · B(둘째 줄) 모두 대기. A의 편집 창을 연 채 전역 다운로드를 청함
    -> 시작된 카드 == [B]. A의 상태는 WAITING 그대로
    """
    first, second = _make_item(str(tmp_path), "A"), _make_item(str(tmp_path), "B")
    win = open_window(tmp_path, first, second)
    open_editor(qtbot, win, first)

    win.contentManager.downloadItem()  # 창이 모달이라 버튼 대신 버튼이 부르는 것을 부른다
    _pump()

    assert started == [second], f"편집 중인 카드가 건너뛰어지지 않았다: {started}"
    assert first.downloadState == DownloadState.WAITING


def test_closing_the_editor_makes_the_card_a_target_again(qtbot, tmp_path, basis, started) -> None:
    """편집 창을 닫으면 그 카드가 다시 다운로드 대상이 되어야 한다.

    A 편집 중에 B가 시작됨 → A의 창을 취소로 닫음 → B가 끝남
    -> 시작된 카드 == [B, A]
    """
    first, second = _make_item(str(tmp_path), "A"), _make_item(str(tmp_path), "B")
    win = open_window(tmp_path, first, second)
    dialog = open_editor(qtbot, win, first)
    win.contentManager.downloadItem()
    _pump()
    assert started == [second]

    press_cancel(dialog)
    assert started == [second], "창을 닫는 것만으로 다운로드가 시작됐다"
    second.downloadState = DownloadState.FINISHED
    win.contentManager.emitFinishedRequest(second)
    _pump()

    assert started == [second, first]


def test_batch_waits_instead_of_finishing_while_the_only_card_left_is_being_edited(
    qtbot, tmp_path, basis, started
) -> None:
    """남은 대상이 편집 중인 카드뿐이면 배치를 끝내지 않고, 창을 닫으면 그 카드를 시작해야 한다.

    A 편집 중에 B가 시작되고 끝남(남은 대상은 A뿐)
    -> 전체 완료 신호 0건, 시작된 카드 == [B]
    A의 창을 닫음 -> 시작된 카드 == [B, A], 전체 완료 신호 0건
    """
    first, second = _make_item(str(tmp_path), "A"), _make_item(str(tmp_path), "B")
    win = open_window(tmp_path, first, second)
    finished_all = QSignalSpy(win.contentManager.finishedAllRequested)
    dialog = open_editor(qtbot, win, first)
    win.contentManager.downloadItem()
    _pump()

    second.downloadState = DownloadState.FINISHED
    win.contentManager.emitFinishedRequest(second)
    _pump()
    assert started == [second]
    assert finished_all.count() == 0, "편집 중인 카드를 두고 배치가 끝났다"

    press_cancel(dialog)

    assert started == [second, first]
    assert finished_all.count() == 0


def test_closing_the_editor_starts_nothing_when_no_download_was_waiting_on_it(
    qtbot, tmp_path, basis, started
) -> None:
    """멈춰 둔 배치가 없으면 편집 창을 닫아도 아무것도 시작하지 않아야 한다.

    다운로드를 청한 적 없이 A의 편집 창을 열고 확인으로 닫음
    -> 시작된 카드 == [], 전체 완료 신호 0건
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    finished_all = QSignalSpy(win.contentManager.finishedAllRequested)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])

    press_ok(dialog)

    assert started == [] and finished_all.count() == 0
    assert item.downloadState == DownloadState.WAITING


def test_sections_are_not_written_when_the_card_left_waiting_while_the_editor_was_open(
    qtbot, tmp_path, basis
) -> None:
    """편집 창이 열린 사이 카드가 대기가 아니게 됐으면 확인해도 구간을 쓰지 않아야 한다.

    편집 창을 연 뒤 카드 상태를 RUNNING으로 바꾸고 00:10:00:00~00:20:00:00을 확인
    -> selections == (), 창은 닫힌다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])
    item.downloadState = DownloadState.RUNNING

    press_ok(dialog)

    assert item.selections == ()
    assert win._sectionDialog is None


# ================================================================ 배치 중 편집


def test_a_waiting_card_can_be_edited_while_another_card_is_downloading(
    qtbot, tmp_path, basis, started
) -> None:
    """다른 카드가 받는 중이어도 대기 카드의 편집 창이 열리고 구간이 쓰여야 한다.

    카드 A가 RUNNING, 카드 B가 대기. B의 구간 요약을 누르고 00:10:00:00~00:20:00:00을 확인
    -> 편집 창이 열린다, B의 selections == ((600, 1200),), 새로 시작된 카드 없음
    """
    first, second = _make_item(str(tmp_path), "A"), _make_item(str(tmp_path), "B")
    win = open_window(tmp_path, first, second)
    first.downloadState = DownloadState.RUNNING
    win.contentManager.model.notifyChanged(first)
    _pump()

    dialog = open_editor(qtbot, win, second)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])
    press_ok(dialog)

    assert second.selections == (TimeRange(600.0, 1200.0),)
    assert started == []


# ================================================================ 해상도 변경


def _pick(win: VodDownloader, item: ContentItem, resolution: int) -> None:
    """카드 편집 창의 해상도 드롭다운에서 그 해상도를 골라 저장한다 — 카드의 해상도 버튼은 #550에서 없어졌다."""
    win.onCardEdit(item)
    _pump()
    dialog = win._editDialog
    assert dialog is not None, "전제: 카드 편집 창이 열렸다"
    combo = dialog.resolutionCombo
    row = next(
        r for r in range(combo.count()) if item.unique_reps[combo.itemData(r)][0] == resolution
    )
    combo.setCurrentIndex(row)
    dialog.saveButton.click()
    _pump()
    assert item.resolution == resolution, "전제: 해상도가 바뀌어야 한다"


def _refitter(win: VodDownloader) -> SectionRefitter:
    return win.contentManager._sectionRefitter


def settle(qtbot, win: VodDownloader, pending: int = 0) -> None:
    """결과를 기다리는 조회가 pending건이 될 때까지 기다린다."""
    qtbot.waitUntil(lambda: _refitter(win).pendingCount() == pending, timeout=5000)
    _pump()


def give_sections(qtbot, win: VodDownloader, item: ContentItem, rows) -> tuple:
    """편집 창으로 구간을 넣는다 — 60fps · 1시간으로 확인된 구간이 된다."""
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, rows)
    press_ok(dialog)
    assert len(item.selections) == len(rows), "전제: 구간이 쓰여야 한다"
    return item.selections


def _on_grid(seconds: float, fps: int) -> bool:
    return abs(seconds * fps - round(seconds * fps)) < 1e-9


ODD = [("00:00:10:31", "00:00:20:01")]  # 60fps의 홀수 프레임 — 30fps에는 없는 자리다


def test_changing_resolution_refits_by_the_declared_rate_at_once_and_marks_the_length_unchecked(
    qtbot, tmp_path, basis
) -> None:
    """해상도를 바꾸면 조회가 끝나기 전에도 선언 프레임률로 맞추고 길이를 확인하는 중이라고 알려야 한다.

    60fps에서 정한 10.5167~20.0167초, 480p의 선언값 30fps, 480p의 조회는 붙잡아 둠
    -> 곧바로: 시작 · 끝이 30fps의 프레임 경계, section_check == "pending",
       알림 == "refit to 30fps · checking length"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)
    basis.gates[480] = threading.Event()
    try:
        _pick(win, item, 480)

        after = item.selections[0]
        assert _on_grid(after.start, 30) and _on_grid(after.end, 30)
        assert item.section_check == "pending"
        assert notice_of(win, item) == "refit to 30fps · checking length"
    finally:
        basis.gates[480].set()
        settle(qtbot, win)


def test_the_looked_up_frame_rate_and_length_settle_the_sections(qtbot, tmp_path, basis) -> None:
    """조회가 끝나면 조회한 프레임률로 다시 맞추고 길이 확인 표시를 지워야 한다.

    60fps에서 정한 10.5167~20.0167초, 480p의 조회값 30fps · 3600초
    -> 시작 · 끝이 30fps의 프레임 경계이고 원래 시각에서 반 프레임(1/60초) 이내,
       section_frame_rate == 30, section_check == "", 알림 == "refit to 30fps"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    before = give_sections(qtbot, win, item, ODD)[0]
    basis.by_resolution[480] = (Fraction(30), HOUR)

    _pick(win, item, 480)
    settle(qtbot, win)

    after = item.selections[0]
    for moved, original in ((after.start, before.start), (after.end, before.end)):
        assert _on_grid(moved, 30), "30fps의 프레임 경계가 아니다"
        assert abs(moved - original) <= 1 / 60 + 1e-9
    assert (after.start, after.end) != (before.start, before.end)
    assert item.section_frame_rate == Fraction(30) and item.section_check == ""
    assert notice_of(win, item) == "refit to 30fps"
    assert [call.resolution for call in basis.calls[1:]] == [480], "새 해상도로 조회해야 한다"


def test_the_looked_up_rate_wins_over_the_declared_rate(qtbot, tmp_path, basis) -> None:
    """선언값과 조회값이 다르면 조회값으로 맞춰야 한다.

    480p의 선언값 30fps, 조회값 25fps · 3600초. 60fps에서 정한 10.5167~20.0167초
    -> 시작 · 끝이 25fps의 프레임 경계이고 원래 시각에서 반 프레임(1/50초) 이내,
       section_frame_rate == 25, 알림 == "refit to 25fps"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    before = give_sections(qtbot, win, item, ODD)[0]
    basis.by_resolution[480] = (Fraction(25), HOUR)

    _pick(win, item, 480)
    settle(qtbot, win)

    after = item.selections[0]
    for moved, original in ((after.start, before.start), (after.end, before.end)):
        assert _on_grid(moved, 25), "25fps의 프레임 경계가 아니다"
        assert abs(moved - original) <= 1 / 50 + 1e-9
    assert item.section_frame_rate == Fraction(25)
    assert notice_of(win, item) == "refit to 25fps"


def test_same_frame_rate_and_length_change_nothing(qtbot, tmp_path, basis) -> None:
    """프레임률 · 길이가 같은 해상도로 바꾸면 구간이 그대로이고 알림이 남지 않아야 한다.

    1080p · 720p 모두 60fps · 3600초인 카드에서 10.5167~20.0167초를 정한 뒤 720p를 고름
    -> 조회가 끝난 뒤 selections가 같은 객체, 정보 글 끝 == 「 · Sections 1」
    """
    item = _make_item(str(tmp_path))
    item.unique_reps = [
        StreamEntry(1080, "u1", frame_rate=60.0),
        StreamEntry(720, "u2", frame_rate=60.0),
    ]
    win = open_window(tmp_path, item)
    before = give_sections(qtbot, win, item, ODD)

    _pick(win, item, 720)
    settle(qtbot, win)

    assert item.selections is before
    assert item.section_refit_fps is None and item.section_check == ""
    assert summary_text(win, item).endswith(" · Sections 1")


def edit_summary_of(win: VodDownloader, item: ContentItem) -> str:
    """카드 편집 창의 구간 요약 — 카드 폭과 무관하게 알림이 붙는다(카드 정보 글에는 툴팁이 없다, #599).

    카드 정보 글은 툴팁을 달지 않는다.
    """
    assert win.listView.widgetFor(item).fileSizeLabel.toolTip() == ""
    return card_text.section_summary(item)  # 편집 창 sectionSummaryLabel이 적는 글


PULLED = "end pulled to the video length"
EXTENDED = "end extended to the video length"
UNFIT = "outside the video"


def test_a_section_that_reached_the_end_is_pulled_to_the_shorter_end(
    qtbot, tmp_path, basis
) -> None:
    """옛 영상의 끝에 닿아 있던 구간은 더 짧은 새 영상의 끝으로 당겨지고 카드에 적혀야 한다.

    60fps · 3600초에서 3540~3600초(끝 = 영상 끝)를 정함. 480p의 조회값 30fps · 3590초
    -> 구간 == (3540, 3590), section_end_pulled, 늘림 · 받을 수 없는 구간 없음, 편집 창 요약에 당김 알림
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, [("00:59:00:00", "01:00:00:00")])
    basis.by_resolution[480] = (Fraction(30), 3590.0)

    _pick(win, item, 480)
    settle(qtbot, win)

    assert item.selections == (TimeRange(3540.0, 3590.0),)
    assert item.section_end_pulled and not item.section_end_extended
    assert item.section_unfit == frozenset()
    assert PULLED in edit_summary_of(win, item)


def test_a_section_past_the_new_length_is_pulled_and_sections_inside_stay(
    qtbot, tmp_path, basis
) -> None:
    """끝이 새 길이를 넘는 구간은 새 영상의 끝으로 당겨지고, 길이 안의 구간은 그대로여야 한다.

    60fps · 3600초에서 600~1200초와 3500~3595초를 정함. 480p의 조회값 30fps · 3590초
    -> 구간 == ((600, 1200), (3500, 3590)), section_end_pulled, 편집 창 요약에 당김 알림
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(
        qtbot, win, item, [("00:10:00:00", "00:20:00:00"), ("00:58:20:00", "00:59:55:00")]
    )
    basis.by_resolution[480] = (Fraction(30), 3590.0)

    _pick(win, item, 480)
    settle(qtbot, win)

    assert item.selections == (TimeRange(600.0, 1200.0), TimeRange(3500.0, 3590.0))
    assert item.section_end_pulled and not item.section_end_extended
    assert item.section_unfit == frozenset()
    assert PULLED in edit_summary_of(win, item)


def test_only_the_section_that_reached_the_end_grows_with_a_longer_video(
    qtbot, tmp_path, basis
) -> None:
    """새 영상이 더 길면 옛 영상의 끝에 닿아 있던 구간만 늘어나고 그 밖의 구간은 그대로여야 한다.

    60fps · 3600초에서 600~1200초와 3540~3600초(끝 = 영상 끝)를 정함. 480p의 조회값 30fps · 3700초
    -> 구간 == ((600, 1200), (3540, 3700)), section_end_extended, 당김 없음, 편집 창 요약에 늘림 알림
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(
        qtbot, win, item, [("00:10:00:00", "00:20:00:00"), ("00:59:00:00", "01:00:00:00")]
    )
    basis.by_resolution[480] = (Fraction(30), 3700.0)

    _pick(win, item, 480)
    settle(qtbot, win)

    assert item.selections == (TimeRange(600.0, 1200.0), TimeRange(3540.0, 3700.0))
    assert item.section_end_extended and not item.section_end_pulled
    assert EXTENDED in edit_summary_of(win, item)


def test_a_section_that_starts_after_the_new_end_is_kept_and_flagged(
    qtbot, tmp_path, basis
) -> None:
    """새 영상의 끝 이후에서 시작하는 구간은 지우거나 고치지 않고 받을 수 없다고 경고해야 한다.

    60fps · 3600초에서 600~1200초와 3595~3599초를 정함. 480p의 조회값 30fps · 3590초
    -> 구간 == ((600, 1200), (3595, 3599)), section_unfit == {1}, 당김 없음,
       경고 알림 == "1 outside the video", 편집 창 요약에 같은 경고
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(
        qtbot, win, item, [("00:10:00:00", "00:20:00:00"), ("00:59:55:00", "00:59:59:00")]
    )
    basis.by_resolution[480] = (Fraction(30), 3590.0)

    _pick(win, item, 480)
    settle(qtbot, win)

    assert item.selections == (TimeRange(600.0, 1200.0), TimeRange(3595.0, 3599.0))
    assert item.section_unfit == frozenset({1})
    assert not item.section_end_pulled and not item.section_end_extended
    assert card_text.section_notice(item, warnings_only=True) == "1 outside the video"
    assert notice_of(win, item) == "refit to 30fps · 1 outside the video"
    assert UNFIT in edit_summary_of(win, item)


def test_a_failed_lookup_keeps_the_declared_refit_and_says_the_length_is_unchecked(
    qtbot, tmp_path, basis
) -> None:
    """조회가 실패하면 선언값으로 맞춘 구간을 두고 길이를 확인하지 못했다고 알려야 한다.

    60fps에서 정한 10.5167~20.0167초, 480p의 선언값 30fps, 480p의 조회는 예외
    -> 시작 · 끝이 30fps의 프레임 경계, section_check == "unverified",
       알림 == "refit to 30fps · length not checked"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)
    basis.fail_resolutions.add(480)

    _pick(win, item, 480)
    settle(qtbot, win)

    after = item.selections[0]
    assert _on_grid(after.start, 30) and _on_grid(after.end, 30)
    assert item.section_check == "unverified"
    assert notice_of(win, item) == "refit to 30fps · length not checked"


def test_a_late_result_for_an_earlier_resolution_is_dropped(qtbot, tmp_path, basis) -> None:
    """조회가 끝나기 전에 해상도를 또 바꾸면 앞 해상도의 늦은 결과를 버려야 한다.

    1080p(60) · 720p(60) · 480p(선언 30) 카드. 480p를 고르고(조회 붙잡음) 곧 720p를 고름.
    720p의 조회(60fps · 3600초)를 먼저 끝내고, 그 뒤에 480p의 조회(25fps · 3000초)를 끝냄
    -> 끝까지 selections == 처음 정한 구간, section_frame_rate == 60, 정보 글 끝 == 「 · Sections 1」
    """
    item = _make_item(str(tmp_path))
    item.unique_reps = [
        StreamEntry(1080, "u1", frame_rate=60.0),
        StreamEntry(720, "u2", frame_rate=60.0),
        StreamEntry(480, "u3", frame_rate=30.0),
    ]
    win = open_window(tmp_path, item)
    before = give_sections(qtbot, win, item, ODD)
    basis.by_resolution[480] = (Fraction(25), 3000.0)
    basis.gates[480], basis.gates[720] = threading.Event(), threading.Event()
    try:
        _pick(win, item, 480)
        _pick(win, item, 720)
        assert _refitter(win).pendingCount() == 2

        basis.gates[720].set()  # 새 해상도의 결과가 먼저 온다
        settle(qtbot, win, pending=1)
        assert item.selections == before and item.section_check == ""

        basis.gates[480].set()  # 앞 해상도의 결과가 늦게 온다
        settle(qtbot, win)
    finally:
        basis.gates[480].set()
        basis.gates[720].set()

    assert basis.returned[-2:] == [720, 480], "전제: 480p의 결과가 나중에 와야 한다"
    assert item.selections == before
    assert item.section_frame_rate == Fraction(60)
    assert summary_text(win, item).endswith(" · Sections 1")


def test_an_earlier_result_that_arrives_first_is_dropped_and_the_newer_one_settles(
    qtbot, tmp_path, basis
) -> None:
    """해상도를 또 바꾼 뒤 앞 해상도의 결과가 먼저 와도 쓰지 않고, 새 해상도의 결과로 정해야 한다.

    1080p(60) · 720p(60) · 480p(선언 30) 카드. 480p를 고르고(조회 붙잡음) 곧 720p를 고름.
    480p의 조회(25fps · 3000초)를 먼저 끝내고, 그 뒤에 720p의 조회(60fps · 3600초)를 끝냄
    -> 480p의 결과가 온 뒤에도 selections == 처음 정한 구간이고 section_check == "pending"
    -> 720p의 결과가 온 뒤 selections == 처음 정한 구간, section_frame_rate == 60, 알림 없음
    """
    item = _make_item(str(tmp_path))
    item.unique_reps = [
        StreamEntry(1080, "u1", frame_rate=60.0),
        StreamEntry(720, "u2", frame_rate=60.0),
        StreamEntry(480, "u3", frame_rate=30.0),
    ]
    win = open_window(tmp_path, item)
    before = give_sections(qtbot, win, item, ODD)
    basis.by_resolution[480] = (Fraction(25), 3000.0)
    basis.gates[480], basis.gates[720] = threading.Event(), threading.Event()
    try:
        _pick(win, item, 480)
        _pick(win, item, 720)

        basis.gates[480].set()  # 앞 해상도의 결과가 먼저 온다
        settle(qtbot, win, pending=1)
        assert basis.returned[-1] == 480, "전제: 480p의 조회가 먼저 끝나야 한다"
        assert item.selections == before, "앞 해상도의 결과가 쓰였다"
        assert item.section_check == "pending", "새 해상도의 조회를 아직 기다려야 한다"

        basis.gates[720].set()
        settle(qtbot, win)
    finally:
        basis.gates[480].set()
        basis.gates[720].set()

    assert item.selections == before
    assert item.section_frame_rate == Fraction(60) and item.section_check == ""
    assert summary_text(win, item).endswith(" · Sections 1")


def test_a_result_that_arrives_after_the_download_started_is_dropped(
    qtbot, tmp_path, basis
) -> None:
    """조회가 끝나기 전에 받기 시작한 카드에는 늦은 결과를 쓰지 않아야 한다.

    480p를 고르고(조회 붙잡음, 조회값 25fps · 3000초) 카드 상태를 RUNNING으로 바꾼 뒤 조회를 끝냄
    -> selections가 받기 시작할 때의 객체 그대로, section_frame_rate == 30(선언값)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)
    basis.by_resolution[480] = (Fraction(25), 3000.0)
    basis.gates[480] = threading.Event()
    try:
        _pick(win, item, 480)
        at_start = item.selections
        item.downloadState = DownloadState.RUNNING
        win.contentManager.model.notifyChanged(item)
    finally:
        basis.gates[480].set()
    settle(qtbot, win)

    assert basis.returned[-1] == 480, "전제: 조회가 끝나야 한다"
    assert item.selections is at_start
    assert item.section_frame_rate == Fraction(30)


def test_a_result_that_arrives_after_the_card_was_deleted_is_dropped(
    qtbot, tmp_path, basis
) -> None:
    """조회가 끝나기 전에 지운 카드에는 늦은 결과를 쓰지 않아야 한다.

    480p를 고르고(조회 붙잡음, 조회값 25fps · 3000초) 카드를 지운 뒤 조회를 끝냄
    -> selections가 지울 때의 객체 그대로, section_frame_rate == 30(선언값)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)
    basis.by_resolution[480] = (Fraction(25), 3000.0)
    basis.gates[480] = threading.Event()
    try:
        _pick(win, item, 480)
        at_delete = item.selections
        win.contentManager.removeItem(item)
        _pump()
    finally:
        basis.gates[480].set()
    settle(qtbot, win)

    assert basis.returned[-1] == 480, "전제: 조회가 끝나야 한다"
    assert item.selections is at_delete
    assert item.section_frame_rate == Fraction(30)


def test_editing_again_clears_the_refit_notice(qtbot, tmp_path, basis) -> None:
    """다시 맞춘 알림은 구간을 다시 편집해 확인하면 사라져야 한다.

    60fps에서 정한 구간을 480p(30fps)로 옮겨 알림이 뜬 뒤, 편집 창을 열어 확인
    -> 정보 글 끝 == 「 · Sections 1」
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)
    basis.by_resolution[480] = (Fraction(30), HOUR)
    _pick(win, item, 480)
    settle(qtbot, win)
    assert notice_of(win, item) == "refit to 30fps"

    dialog = open_editor(qtbot, win, item)
    press_ok(dialog)

    assert summary_text(win, item).endswith(" · Sections 1")
    assert len(item.selections) == 1


def test_whole_download_card_changes_resolution_without_a_lookup(qtbot, tmp_path, basis) -> None:
    """구간 없는 카드는 해상도를 바꿔도 조회를 돌리지 않고 요약 자리에 구간 요약이 나오지 않아야 한다.

    구간 없는 mp4 카드에서 480p를 고름
    -> 조회 0건, selections == (), 요약 자리의 글자에 "Sections" · "refit" · "length" 없음
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)

    _pick(win, item, 480)
    settle(qtbot, win)

    assert basis.calls == []
    assert item.selections == () and item.section_check == ""
    text = summary_text(win, item)
    assert not any(word in text for word in ("Sections", "refit", "length"))


def test_picking_the_resolution_already_picked_starts_no_lookup(qtbot, tmp_path, basis) -> None:
    """이미 고른 해상도를 다시 고르면 조회를 돌리지 않아야 한다.

    구간이 있는 카드(1080p)에서 1080p 버튼을 다시 누름
    -> 편집 창의 조회 1건뿐, section_check == ""
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)

    _pick(win, item, 1080)
    settle(qtbot, win)

    assert len(basis.calls) == 1
    assert item.section_check == ""


def test_the_default_pick_of_a_new_card_starts_no_lookup(qtbot, tmp_path, basis) -> None:
    """카드가 만들어질 때 스스로 고르는 기본 해상도는 조회를 돌리지 않아야 한다.

    구간과 확인된 기준값(60fps · 3600초)을 이미 든 아이템(고른 해상도 없음)을 목록에 넣음
    -> 카드가 1080p를 기본으로 고른다, 조회 0건, section_verified가 넣을 때의 객체 그대로
    """
    item = _make_item(str(tmp_path))
    item.selections = (TimeRange(600.0, 1200.0),)
    item.section_frame_rate = Fraction(60)
    verified = (item.selections, SectionBasis(fps=Fraction(60), duration=HOUR))
    item.section_verified = verified

    win = open_window(tmp_path, item)
    settle(qtbot, win)

    assert item.resolution == 1080, "전제: 카드가 기본 해상도를 골라야 한다"
    assert basis.calls == []
    assert item.section_verified is verified and item.section_check == ""


def test_notice_gives_way_when_it_does_not_fit_in_the_row(qtbot, tmp_path, basis) -> None:
    """알림까지 붙인 요약이 3행에 안 들어가면 알림을 떼고 요약만 적어야 한다.

    구간 하나인 대기 카드의 알림을 어떤 창 폭보다도 긴 글(프레임률 숫자 400자리)로 둠
    -> 정보 글 끝 == 「 · Sections 1」(알림 없음), 정보 글 툴팁 없음, 편집 창 요약에는 알림이 남는다
    -> 정보 글이 제 폭보다 좁게 눌리지 않고, 카드가 목록 폭을 넘지 않는다(카드의 해상도 버튼은 #550에서 없어졌다)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)
    widget = win.listView.widgetFor(item)

    item.section_refit_fps = Fraction(10**400)  # 폭을 폰트에서 유도하지 않아도 어떤 행보다 길다
    win.contentManager.model.notifyChanged(item)
    _pump()

    assert summary_text(win, item).endswith(" · Sections 1")
    assert "refit to " in edit_summary_of(win, item)
    info = widget.fileSizeLabel
    assert info.width() >= info.fontMetrics().horizontalAdvance(info.text())
    assert widget.width() <= win.listView.viewport().width()


# ================================================================ 받을 수 없는 구간 빼고 받기


class _Handle:
    """DownloadHandle 대역 — 뷰모델이 쓰는 것만."""

    def elapsed_seconds(self) -> float:
        return 72.0

    def wait(self, timeout=None) -> bool:
        return True


class _Service:
    """DownloadService 대역 — 제출된 것을 적어 두고 테스트가 엔진처럼 콜백을 부르게 한다."""

    def __init__(self) -> None:
        self.submissions: list[dict] = []

    def submit(self, content, **kwargs) -> _Handle:
        # 엔진 흉내 — 콜백 입구는 서비스 핸들의 중계(값 묶음 · 키를 싣는다, #484)
        self.submissions.append(engine_side(content, kwargs))
        return _Handle()

    def finish(self, index: int = -1) -> None:
        """엔진이 넘겨받은 구간을 모두 잘라 끝냈다고 알린다 — 구간 파일도 만든다."""
        submission = self.submissions[index]
        content, data = submission["content"], submission["data"]
        for path in content.selection_paths:
            with open(path, "wb") as file:
                file.write(b"section")
        data.sections_total = data.sections_done = len(content.selections)
        submission["on_finished"]()


@pytest.fixture
def service(monkeypatch) -> Iterator[Callable[[VodDownloader], _Service]]:
    """엔진 자리의 서비스 대역 — 창을 만든 뒤 `use(win)`으로 끼운다. 끝나면 파일명 예약을 푼다."""
    monkeypatch.setattr(mw_mod.QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(mw_mod.QMessageBox, "information", lambda *a, **k: None)
    fake = _Service()

    def use(win: VodDownloader) -> _Service:
        win.downloadViewModel._service = fake
        return fake

    yield use
    for submission in fake.submissions:
        release_output_paths(submission["content"].selection_paths)


THREE = [
    ("00:10:00:00", "00:20:00:00"),
    ("00:59:55:00", "00:59:59:00"),  # 480p(3590초)에서는 영상 끝 이후다
    ("00:30:00:00", "00:40:00:00"),
]
FIRST, SECOND, THIRD = (
    TimeRange(600.0, 1200.0),
    TimeRange(3595.0, 3599.0),
    TimeRange(1800.0, 2400.0),
)


def card_with_an_unfit_section(
    qtbot, tmp_path, basis, service, rows=THREE
) -> tuple[VodDownloader, ContentItem, _Service]:
    """구간을 정한 뒤 480p(30fps · 3590초)로 바꿔 둘째 구간이 받을 수 없게 된 대기 카드."""
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    engine = service(win)
    give_sections(qtbot, win, item, rows)
    basis.by_resolution[480] = (Fraction(30), 3590.0)
    _pick(win, item, 480)
    settle(qtbot, win)
    return win, item, engine


def start_batch(win: VodDownloader) -> None:
    win.downloadButton.click()
    _pump()


def names(paths) -> list[str]:
    return [os.path.basename(path) for path in paths]


def test_only_the_unfit_section_is_left_out_and_its_file_number_stays_empty(
    qtbot, tmp_path, basis, service
) -> None:
    """받을 수 없는 구간만 엔진에 넘어가지 않고, 파일 번호는 목록 순서대로 비워 두어야 한다.

    구간 셋 가운데 둘째가 받을 수 없는 카드(480p)를 받기 시작
    -> 제출된 selections == (첫째, 셋째), 파일 이름 == "제목 480p_1.mp4" · "제목 480p_3.mp4"
    -> 카드의 selections는 셋 그대로
    """
    win, item, engine = card_with_an_unfit_section(qtbot, tmp_path, basis, service)
    assert item.section_unfit == frozenset({1}), "전제: 둘째 구간이 받을 수 없어야 한다"

    start_batch(win)

    assert len(engine.submissions) == 1, "카드가 엔진에 넘어가지 않았다"
    content = engine.submissions[0]["content"]
    assert content.selections == (FIRST, THIRD)
    assert names(content.selection_paths) == ["제목 480p_1.mp4", "제목 480p_3.mp4"]
    assert item.selections == (FIRST, SECOND, THIRD)


def test_the_card_ends_as_a_partial_failure_counting_the_section_left_out(
    qtbot, tmp_path, basis, service
) -> None:
    """넘긴 구간을 다 받아도 뺀 구간이 있으면 카드는 일부 실패로 끝나고 뺀 수가 실패 수에 들어야 한다.

    구간 셋 가운데 둘째를 뺀 카드에서 엔진이 넘겨받은 둘을 모두 끝냄
    -> 상태 FAILED, sections_done == 2, sections_failed == 1,
       카드 문구에 "1 failed" · "2/3" · "Section is outside the video"
    """
    win, item, engine = card_with_an_unfit_section(qtbot, tmp_path, basis, service)
    start_batch(win)

    engine.finish()
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=3000)
    _pump()

    assert (item.sections_done, item.sections_failed) == (2, 1)
    status = shown(win.listView.widgetFor(item).statusLabel)
    assert "1 failed" in status and "2/3" in status
    assert "Section is outside the video" in status


def test_retry_leaves_the_same_section_out_again_and_does_not_redo_finished_files(
    qtbot, tmp_path, basis, service
) -> None:
    """재시도해도 받을 수 없는 구간은 다시 빠지고, 이미 만든 구간 파일은 다시 받지 않아야 한다.

    둘째를 빼고 끝난 카드에서 ↻ → 받기 시작: 구간 파일 둘이 그대로 있다
    -> 새 제출 없음, 카드는 다시 FAILED · "Section is outside the video"
    셋째 구간의 파일을 지우고 ↻ → 받기 시작
    -> 새 제출 1건: selections == (첫째, 셋째)(둘째는 다시 빠진다), 파일 이름 그대로,
       이어받기 기록의 끝낸 구간 == {0}
    """
    win, item, engine = card_with_an_unfit_section(qtbot, tmp_path, basis, service)
    start_batch(win)
    engine.finish()
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=3000)
    _pump()
    widget = win.listView.widgetFor(item)

    widget.retryButton.click()
    _pump()
    start_batch(win)
    qtbot.waitUntil(lambda: item.downloadState == DownloadState.FAILED, timeout=3000)
    _pump()
    assert len(engine.submissions) == 1, "끝낸 구간을 다시 받으려 했다"
    assert "Section is outside the video" in shown(widget.statusLabel)

    os.remove(engine.submissions[0]["content"].selection_paths[1])
    widget.retryButton.click()
    _pump()
    start_batch(win)

    assert len(engine.submissions) == 2
    content = engine.submissions[1]["content"]
    assert content.selections == (FIRST, THIRD)
    assert names(content.selection_paths) == ["제목 480p_1.mp4", "제목 480p_3.mp4"]
    assert content.section_resume.done == frozenset({0})


def test_a_card_whose_sections_are_all_unfit_fails_at_once_and_the_batch_goes_on(
    qtbot, tmp_path, basis, service
) -> None:
    """모든 구간이 빠지는 카드는 엔진에 넘기지 않고 곧바로 실패로 끝내고 다음 카드로 가야 한다.

    카드 A의 구간은 하나뿐이고 받을 수 없다(480p). 카드 B는 구간 없는 대기 카드
    -> A는 제출되지 않고 FAILED · "Section is outside the video", sections_failed == 1
    -> B가 제출된다(구간 없음)
    """
    win, first, engine = card_with_an_unfit_section(
        qtbot, tmp_path, basis, service, rows=[("00:59:55:00", "00:59:59:00")]
    )
    second = _make_item(str(tmp_path), "B")
    win.contentManager.model.addItem(second)
    _pump()
    assert first.section_unfit == frozenset({0}), "전제: 하나뿐인 구간이 받을 수 없어야 한다"

    start_batch(win)
    qtbot.waitUntil(lambda: first.downloadState == DownloadState.FAILED, timeout=3000)
    _pump()

    assert first.sections_failed == 1
    status = shown(win.listView.widgetFor(first).statusLabel)
    assert "Section is outside the video" in status
    assert [submission["content"].url for submission in engine.submissions] == [second.vod_url]
    assert engine.submissions[0]["content"].selections == ()


def test_a_card_whose_length_could_not_be_checked_hands_every_section_to_the_engine(
    qtbot, tmp_path, basis, service
) -> None:
    """길이를 확인하지 못한 카드는 구간을 빼지 않고 전부 엔진에 넘겨야 한다.

    구간 셋을 정한 뒤 480p로 바꿨는데 조회가 실패함(길이 미확인)
    -> 제출된 selections가 셋, 파일 이름 "_1" ~ "_3"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    engine = service(win)
    give_sections(qtbot, win, item, THREE)
    basis.fail_resolutions.add(480)
    _pick(win, item, 480)
    settle(qtbot, win)
    assert item.section_check == "unverified"

    start_batch(win)

    content = engine.submissions[0]["content"]
    assert len(content.selections) == 3
    assert names(content.selection_paths) == [f"제목 480p_{n}.mp4" for n in (1, 2, 3)]


# ================================================================ 길이 확인 중 건너뛰기


def card_checking_its_length(qtbot, win: VodDownloader, item: ContentItem, basis) -> None:
    """구간을 정한 뒤 480p로 바꿔, 조회가 붙잡혀 길이를 확인하는 중인 카드로 만든다."""
    give_sections(qtbot, win, item, ODD)
    basis.gates[480] = threading.Event()
    _pick(win, item, 480)
    assert item.section_check == "pending", "전제: 길이를 확인하는 중이어야 한다"


def test_a_card_still_checking_its_length_is_skipped_and_taken_after_the_lookup(
    qtbot, tmp_path, basis, started
) -> None:
    """길이를 확인하는 중인 카드는 건너뛰고, 조회가 끝난 뒤에는 다시 대상이 되어야 한다.

    카드 A(첫 줄)는 길이 확인 중, B는 대기. 받기를 청함 -> 시작된 카드 == [B]
    조회를 끝내고 B가 끝남 -> 시작된 카드 == [B, A]
    """
    first, second = _make_item(str(tmp_path), "A"), _make_item(str(tmp_path), "B")
    win = open_window(tmp_path, first, second)
    card_checking_its_length(qtbot, win, first, basis)
    try:
        win.contentManager.downloadItem()
        _pump()
        assert started == [second], f"길이 확인 중인 카드가 건너뛰어지지 않았다: {started}"
    finally:
        basis.gates[480].set()
    settle(qtbot, win)
    assert started == [second], "조회가 끝난 것만으로 받는 중에 또 시작됐다"

    second.downloadState = DownloadState.FINISHED
    win.contentManager.emitFinishedRequest(second)
    _pump()

    assert started == [second, first]


def test_batch_waits_for_the_lookup_when_only_a_checking_card_is_left(
    qtbot, tmp_path, basis, started
) -> None:
    """남은 대상이 길이 확인 중인 카드뿐이면 배치를 끝내지 않고, 조회가 끝나면 그 카드를 받아야 한다.

    길이 확인 중인 카드 하나만 있는 목록에서 받기를 청함 -> 시작된 카드 없음, 전체 완료 신호 0건
    조회를 끝냄 -> 시작된 카드 == [그 카드], 전체 완료 신호 0건
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    finished_all = QSignalSpy(win.contentManager.finishedAllRequested)
    card_checking_its_length(qtbot, win, item, basis)
    try:
        win.contentManager.downloadItem()
        _pump()
        assert started == [] and finished_all.count() == 0
    finally:
        basis.gates[480].set()

    qtbot.waitUntil(lambda: started == [item], timeout=5000)
    assert item.section_check == "" and finished_all.count() == 0


def test_a_card_whose_lookup_failed_is_received_as_it_is(qtbot, tmp_path, basis, started) -> None:
    """조회가 실패한 카드는 막지 않고 선언값으로 맞춘 그대로 받아야 한다.

    길이 확인 중인 카드 하나에서 받기를 청한 뒤 조회가 예외로 끝남
    -> 시작된 카드 == [그 카드], section_check == "unverified"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    basis.fail_resolutions.add(480)
    card_checking_its_length(qtbot, win, item, basis)
    try:
        win.contentManager.downloadItem()
        _pump()
        assert started == []
    finally:
        basis.gates[480].set()

    qtbot.waitUntil(lambda: started == [item], timeout=5000)
    assert item.section_check == "unverified"


# ================================================================ 편집 창 — 받을 수 없는 구간 · 기다리는 안내


def test_opening_the_editor_marks_the_unfit_section_and_fixing_it_clears_the_warning(
    qtbot, tmp_path, basis, service
) -> None:
    """받을 수 없는 구간이 든 카드를 열면 그 행이 강조되고 확인이 막히며, 고치면 풀려야 한다.

    둘째 구간(3595~3599초)이 받을 수 없는 480p(30fps · 3590초) 카드의 편집 창을 엶
    -> 둘째 행의 두 칸 invalid, 오류 문구 "Selection is outside the video", 첫째 · 셋째 행은 정상, 확인 꺼짐
    둘째 행을 00:45:00:00~00:50:00:00으로 고침 -> invalid 풀림, 확인 켜짐
    확인 -> section_unfit == 빈 집합, 알림 없음
    """
    win, item, _engine = card_with_an_unfit_section(qtbot, tmp_path, basis, service)

    dialog = open_editor(qtbot, win, item)

    rows = dialog._rows
    assert rows[1].startEdit.property("invalid") is True
    assert rows[1].endEdit.property("invalid") is True
    assert shown(rows[1].errorLabel) == "Selection is outside the video"
    for row in (rows[0], rows[2]):
        assert row.startEdit.property("invalid") is False and not row.errorLabel.isVisible()
    assert not dialog.okButton.isEnabled()

    type_into(rows[1].startEdit, "00:45:00:00")
    type_into(rows[1].endEdit, "00:50:00:00")
    assert rows[1].startEdit.property("invalid") is False
    assert rows[1].endEdit.property("invalid") is False
    assert not rows[1].errorLabel.isVisible() and dialog.okButton.isEnabled()
    press_ok(dialog)

    assert item.section_unfit == frozenset()
    assert notice_of(win, item) == ""


def test_the_waiting_hint_shows_only_while_the_batch_waits_for_the_edited_card(
    qtbot, tmp_path, basis, started
) -> None:
    """편집 창 아래쪽 안내는 배치가 그 카드를 기다리는 동안에만 보여야 한다.

    A 편집 중, B 대기. 창을 열었을 때 -> 안내 숨김
    받기를 청해 B가 받는 중 -> 안내 숨김
    B가 끝나 남은 대상이 A뿐 -> 안내 보임
    """
    first, second = _make_item(str(tmp_path), "A"), _make_item(str(tmp_path), "B")
    win = open_window(tmp_path, first, second)
    dialog = open_editor(qtbot, win, first)
    assert not dialog.waitHintLabel.isVisible()

    win.contentManager.downloadItem()
    _pump()
    assert started == [second]
    assert not dialog.waitHintLabel.isVisible(), "다른 카드를 받는 중인데 안내가 보인다"

    second.downloadState = DownloadState.FINISHED
    win.contentManager.emitFinishedRequest(second)
    _pump()

    assert win.contentManager.isWaitingOnEdit()
    assert "A download is waiting for this card" in shown(dialog.waitHintLabel)


def test_values_from_the_card_are_shown_bright_even_when_they_are_zero(
    qtbot, tmp_path, basis
) -> None:
    """목록에서 온 값은 0이어도 친 값처럼 전부 밝게 보여야 한다 — 아무것도 치지 않은 칸과 구분된다.

    구간 (0, 3600) · (600, 1200)이 있는 카드를 열면 첫 행은 00:00:00:00 ~ 01:00:00:00
    -> 시작의 시분초 칸은 밝은 부분 "00:00:00" · 흐린 부분 "", 프레임 칸은 밝은 부분 "00" · 흐린 부분 ""
    두 칸을 Delete로 비움 -> 시분초 칸은 흐린 부분 "00:00:00", 프레임 칸은 흐린 부분 "00"
    """
    item = _make_item(str(tmp_path))
    item.selections = (TimeRange(0.0, HOUR), TimeRange(600.0, 1200.0))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    edit = dialog._rows[0].startEdit

    assert (edit.clockEdit.dimText(), edit.clockEdit.brightText()) == ("", "00:00:00")
    assert (edit.frameEdit.dimText(), edit.frameEdit.brightText()) == ("", "00")

    QTest.keyClick(edit.clockEdit, Qt.Key.Key_Delete)
    QTest.keyClick(edit.frameEdit, Qt.Key.Key_Delete)
    assert (edit.clockEdit.dimText(), edit.clockEdit.brightText()) == ("00:00:00", "")
    assert (edit.frameEdit.dimText(), edit.frameEdit.brightText()) == ("00", "")


# ================================================================ 영상의 끝 타임코드


def test_header_shows_the_end_of_the_video_only_after_the_lookup(qtbot, tmp_path, basis) -> None:
    """머리줄은 조회가 끝난 뒤에만 영상의 끝 타임코드를 보여야 한다.

    조회를 붙잡아 둔 동안 -> 끝 타임코드 "" (모르는 값을 보이지 않는다), 머리줄 숨김
    60fps · 3600초로 조회가 끝남 -> 머리줄 "Sections 1 / 20 · 60fps · video ends at 01:00:00:00",
    머리줄 툴팁 ""
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    basis.gate.clear()
    ask_section_editor(win, item)
    dialog = win._sectionDialog
    assert dialog.viewModel().endTimecodeText() == ""
    assert not dialog.headerLabel.isVisible()

    basis.gate.set()
    qtbot.waitUntil(lambda: dialog.viewModel().state == "ready", timeout=3000)
    _pump()

    assert shown(dialog.headerLabel) == "Sections 1 / 20 · 60fps · video ends at 01:00:00:00"
    # 머리줄 툴팁(밀리초 · 무엇을 적는지)은 없앴다 — 보이는 글을 되풀이한다(#586)
    assert dialog.headerLabel.toolTip() == ""


def test_no_end_is_shown_when_the_lookup_failed(qtbot, tmp_path, basis) -> None:
    """조회가 실패하면 영상의 끝 타임코드를 보이지 않아야 한다.

    조회 대역이 예외를 던짐 -> 끝 타임코드 "", 머리줄 숨김
    """
    basis.fail = True
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)

    dialog = open_editor(qtbot, win, item)

    assert dialog.viewModel().endTimecodeText() == ""
    assert not dialog.headerLabel.isVisible()


@pytest.mark.parametrize(
    "fps, duration, end",
    [
        (Fraction(60), 3600.0, "01:00:00:00"),  # 길이가 프레임 경계다
        (Fraction(60), 11524.5, "03:12:04:30"),  # 0.5초 = 30프레임
        (Fraction(60), 10.99, "00:00:10:59"),  # 659.4프레임 → 659번째 경계
        (Fraction(30), 3600.5, "01:00:00:15"),
        (Fraction(2997, 100), 10.02, "00:00:10:00"),  # 300.3프레임 → 300번째 = 10초 + 0.3프레임
        (Fraction(30), 360000.0, "100:00:00:00"),  # 100시간 — 시가 세 자리여도 깨지지 않는다
    ],
)
def test_the_shown_end_is_the_last_frame_boundary_of_the_looked_up_length(
    qtbot, tmp_path, basis, fps, duration, end
) -> None:
    """영상의 끝 타임코드는 조회한 프레임률 · 길이에서 길이를 넘지 않는 마지막 프레임 경계여야 한다.

    위 표의 프레임률 · 길이 -> 끝 타임코드가 표와 같고, 머리줄에 그 값이 들어 있다
    """
    basis.fps, basis.duration = fps, duration
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)

    dialog = open_editor(qtbot, win, item)

    assert dialog.viewModel().endTimecodeText() == end
    assert shown(dialog.headerLabel).endswith(f"video ends at {end}")


@pytest.mark.parametrize(
    "fps, duration, end_digits, one_more",
    [
        (Fraction(60), 10.99, "1059", "1100"),
        (Fraction(30), 3600.5, "01000015", "01000016"),
        (Fraction(2997, 100), 10.02, "1000", "1001"),
    ],
)
def test_typing_the_shown_end_reaches_the_end_and_one_frame_more_is_set_back_to_it(
    qtbot, tmp_path, basis, fps, duration, end_digits, one_more
) -> None:
    """보인 끝 타임코드를 끝 칸에 치면 통과하고 전체 다운로드로 판정되며, 한 프레임 더하면 그 끝으로 맞춰져야 한다.

    위 표의 프레임률 · 길이에서 끝 칸에 끝 타임코드의 숫자를 침 -> 오류 없음, 확인하면 selections == ()
    한 프레임 뒤의 숫자를 치고 떠남 -> 끝 == 끝 타임코드(한 프레임 앞도 뒤도 아니다), 오류 없음
    """
    basis.fps, basis.duration = fps, duration
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    type_into(row.endEdit, one_more)
    leave(row.endEdit)
    assert row.endEdit.text() == dialog.viewModel().endTimecodeText()
    assert not row.errorLabel.isVisible()

    type_into(row.endEdit, end_digits)
    leave(row.endEdit)
    assert row.endEdit.text() == dialog.viewModel().endTimecodeText()
    assert not row.errorLabel.isVisible() and dialog.okButton.isEnabled()
    press_ok(dialog)
    assert item.selections == ()


def test_the_end_follows_the_looked_up_rate_not_the_declared_one(qtbot, tmp_path, basis) -> None:
    """영상의 끝 타임코드는 목록의 선언 프레임률이 아니라 조회한 프레임률로 정해야 한다.

    카드의 1080p 선언값 60fps, 조회값 30fps · 10.5초
    -> 끝 타임코드 "00:00:10:15"(30fps의 15프레임. 60fps로 계산하면 "00:00:10:30"이다)
    """
    basis.fps, basis.duration = Fraction(30), 10.5
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)

    dialog = open_editor(qtbot, win, item)

    assert dialog.viewModel().endTimecodeText() == "00:00:10:15"


# ================================================================ Enter


def test_enter_confirms_the_field_and_moves_on_without_closing_the_window(
    qtbot, tmp_path, basis
) -> None:
    """시분초 칸에서 Enter를 치면 값을 확정하고 프레임 칸을 건너뛰어 다음 시각의 시분초 칸으로 가야 하며 창은 닫히지 않아야 한다.

    60fps. 행 둘. 첫째 행 시작 시분초 칸에 1000(10분)을 치고 Enter -> 포커스가 첫째 행 끝의 시분초 칸, 창 열림
    끝에서 Enter -> 둘째 행 시작의 시분초 칸. 둘째 행 시작 → 끝 → Enter -> 확인 버튼. 창은 계속 열려 있다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    dialog.addButton.click()
    _pump()
    first, second = dialog._rows

    type_into(first.startEdit, "00:10:00:00")
    QTest.keyClick(first.startEdit.clockEdit, Qt.Key.Key_Return)
    _pump()
    assert dialog.focusWidget() is first.endEdit.clockEdit
    assert dialog.viewModel().rows[0][0] == "00:10:00:00", "Enter가 칸의 값을 확정하지 않았다"

    QTest.keyClick(first.endEdit.clockEdit, Qt.Key.Key_Enter)  # 숫자 키패드의 Enter
    _pump()
    assert dialog.focusWidget() is second.startEdit.clockEdit
    QTest.keyClick(second.startEdit.clockEdit, Qt.Key.Key_Return)
    _pump()
    assert dialog.focusWidget() is second.endEdit.clockEdit
    QTest.keyClick(second.endEdit.clockEdit, Qt.Key.Key_Return)
    _pump()

    assert dialog.focusWidget() is dialog.okButton
    assert win._sectionDialog is dialog and dialog.isVisible(), "Enter가 창을 닫았다"
    assert item.selections == ()


def test_enter_sets_digits_above_the_maximum_like_leaving_the_field(qtbot, tmp_path, basis) -> None:
    """Enter는 칸을 떠날 때처럼 최대를 넘은 값을 최대값으로 맞춰야 한다.

    30fps. 끝 시분초 칸에 75(초 75)를 치고 Enter
    -> 끝 == "00:00:59:00", 맞춘 안내, 오류 없음, 창은 열려 있다
    """
    basis.fps = Fraction(30)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    type_into(row.endEdit, "00:00:75:00")
    assert error_shown(row) == "", "전제: 치는 동안에는 띄우지 않는다"
    QTest.keyClick(row.endEdit.clockEdit, Qt.Key.Key_Return)
    _pump()

    assert row.endEdit.text() == "00:00:59:00"
    assert (error_shown(row), _notice(row)) == ("", SET_TO_MAX.format("00:00:59:00"))
    assert dialog.isVisible()


def test_enter_presses_only_the_focused_button(qtbot, tmp_path, basis) -> None:
    """Enter는 초점이 있는 버튼만 눌러야 한다 — 칸의 Enter는 창을 닫지 않고, 확인에 초점이 있을 때의 Enter는 닫는다.

    카드 편집 창과 같은 규칙이다(#586). 값이 유효한 창에서
    -> 확인 · 취소 모두 기본 버튼이 아니다
    -> 끝 시분초 칸에서 Enter: 창 열림, 구간 그대로, 초점이 확인으로
    -> 「+ 구간 추가」에 초점을 두고 Enter: 창 열림, 행 둘
    -> 확인에 초점을 두고 Enter: 창 닫힘, 구간이 쓰인다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    dialog.activateWindow()
    QTest.qWaitForWindowActive(dialog)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])
    assert not dialog.okButton.isDefault(), "기본 버튼이면 창 어디서든 Enter가 확인을 누른다"
    assert not dialog.cancelButton.isDefault()

    field = dialog._rows[0].endEdit.clockEdit
    field.setFocus()
    QTest.keyClick(field, Qt.Key.Key_Return)
    _pump()
    assert win._sectionDialog is dialog and dialog.isVisible()
    assert item.selections == ()
    assert dialog.focusWidget() is dialog.okButton

    dialog.addButton.setFocus()
    QTest.keyClick(dialog.addButton, Qt.Key.Key_Return)
    _pump()
    assert win._sectionDialog is dialog and len(dialog._rows) == 2
    dialog._rows[1].deleteButton.click()
    _pump()

    dialog.okButton.setFocus()
    QTest.keyClick(dialog.okButton, Qt.Key.Key_Return)
    _pump()

    assert win._sectionDialog is None
    assert item.selections == (TimeRange(600.0, 1200.0),)


def test_escape_cancels_the_window(qtbot, tmp_path, basis) -> None:
    """Esc는 취소와 같이 창을 닫고 구간을 쓰지 않아야 한다.

    구간을 고친 창의 입력 칸에서 Esc -> 창 닫힘, selections == ()
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])

    QTest.keyClick(dialog._rows[0].endEdit.clockEdit, Qt.Key.Key_Escape)
    _pump()

    assert win._sectionDialog is None and item.selections == ()


# ================================================================ 완료 카드의 폴더 열기


@pytest.fixture
def opened(monkeypatch) -> list[tuple[str, str] | str]:
    """폴더 열기가 OS에 넘기는 것을 적어 둔다 — 탐색기 · 파일 관리자를 실제로 띄우지 않는다."""
    import app.widgets.widget as widget_module

    calls: list = []

    def detached(program, arguments) -> bool:
        calls.append(("select", arguments[-1]))
        return True

    def open_url(url) -> bool:
        calls.append(("open", url.toLocalFile()))
        return True

    monkeypatch.setattr(widget_module.QProcess, "startDetached", staticmethod(detached))
    monkeypatch.setattr(widget_module.QDesktopServices, "openUrl", staticmethod(open_url))
    monkeypatch.setattr(
        widget_module.QMessageBox, "warning", lambda *a, **k: calls.append("warning")
    )
    return calls


def finished_section_card(
    qtbot, tmp_path, basis, service
) -> tuple[VodDownloader, ContentItem, tuple[str, ...]]:
    """구간 셋을 모두 받아 완료된 카드 — 구간 파일 `_1` · `_2` · `_3`이 디스크에 있다."""
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    engine = service(win)
    give_sections(
        qtbot,
        win,
        item,
        [
            ("00:10:00:00", "00:20:00:00"),
            ("00:30:00:00", "00:40:00:00"),
            ("00:50:00:00", "00:55:00:00"),
        ],
    )
    start_batch(win)
    # 완료 상태는 실제로는 서비스가 완료를 알리기 전에 태스크 모델을 거쳐 카드에 옮긴다 —
    # 대역에서는 직접 둔다. 알린 뒤에 두면 배치가 같은 카드를 한 번 더 집어 간다
    item.downloadState = DownloadState.FINISHED
    engine.finish()
    _pump()
    win.contentManager.model.notifyChanged(item)
    _pump()
    return win, item, engine.submissions[0]["content"].selection_paths


def _same_file(first: str, second: str) -> bool:
    return os.path.normcase(os.path.normpath(first)) == os.path.normcase(os.path.normpath(second))


def test_folder_button_of_a_section_card_selects_the_lowest_numbered_file_that_exists(
    qtbot, tmp_path, basis, service, opened
) -> None:
    """구간 카드의 폴더 버튼은 실제로 있는 구간 파일 가운데 번호가 가장 작은 것을 선택한 채 폴더를 열어야 한다.

    구간 파일 `_1` · `_2` · `_3`이 있는 완료 카드에서 폴더 버튼 -> `_1`을 선택
    `_1`을 지우고 다시 누름 -> `_2`를 선택. 전체 다운로드 이름("제목 1080p.mp4")은 쓰지 않는다
    """
    win, item, paths = finished_section_card(qtbot, tmp_path, basis, service)
    card = win.listView.widgetFor(item)
    card.setHovered(True)  # 카드 버튼은 호버 때만 보인다(#550)
    button = card.openDirectoryButton
    assert button.isVisible(), "전제: 호버한 완료 카드에 폴더 버튼이 보여야 한다"

    button.click()
    os.remove(paths[0])
    button.click()

    assert [kind for kind, _ in opened] == ["select", "select"], opened
    assert _same_file(opened[0][1], paths[0]) and _same_file(opened[1][1], paths[1])
    assert not any(_same_file(path, item.output_path) for _, path in opened)


def test_folder_button_only_warns_when_no_section_file_is_left(
    qtbot, tmp_path, basis, service, opened
) -> None:
    """구간 파일이 하나도 없으면 폴더 버튼은 경고만 하고 아무것도 열지 않아야 한다(#550 설계 §5).

    완료 카드의 구간 파일 셋을 모두 지우고 폴더 버튼 -> 경고 1번, 열기 0번
    """
    win, item, paths = finished_section_card(qtbot, tmp_path, basis, service)
    for path in paths:
        os.remove(path)

    win.listView.widgetFor(item).openDirectoryButton.click()

    assert opened == ["warning"]


def test_folder_button_of_a_whole_download_card_still_selects_its_output_file(
    qtbot, tmp_path, basis, opened
) -> None:
    """구간 없는 카드의 폴더 버튼은 전과 같이 산출물 파일을 선택한 채 폴더를 열어야 한다.

    산출물 파일("제목 1080p.mp4")이 있는 완료 카드에서 폴더 버튼 -> 그 파일을 선택
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    item.output_path = os.path.join(str(tmp_path), "제목 1080p.mp4")
    with open(item.output_path, "wb") as file:
        file.write(b"whole")
    item.downloadState = DownloadState.FINISHED
    win.contentManager.model.notifyChanged(item)
    _pump()

    win.listView.widgetFor(item).openDirectoryButton.click()

    assert len(opened) == 1 and opened[0][0] == "select"
    assert _same_file(opened[0][1], item.output_path)


# ================================================================ 시분초 칸 + 프레임 칸 (#309)


def test_a_row_has_a_clock_and_a_frame_field_for_each_time_with_a_tilde_between(
    qtbot, tmp_path, basis
) -> None:
    """한 행은 [시작 시분초][시작 프레임] ~ [끝 시분초][끝 프레임] 순서로 놓여야 한다.

    편집 창의 첫 행 -> 네 칸과 "~"가 보이고, 왼쪽 끝의 x가 그 순서로 커진다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    widgets = [
        row.startEdit.clockEdit,
        row.startEdit.frameEdit,
        row.rangeLabel,
        row.endEdit.clockEdit,
        row.endEdit.frameEdit,
    ]
    assert all(widget.isVisible() for widget in widgets)
    lefts = [widget.mapTo(row, widget.rect().topLeft()).x() for widget in widgets]
    assert lefts == sorted(lefts) and len(set(lefts)) == len(lefts)
    assert shown(row.rangeLabel) == "~"


def test_one_minute_typed_as_0100_reaches_the_card_as_sixty_seconds(qtbot, tmp_path, basis) -> None:
    """시분초 칸에 0100을 치면 1분이어야 한다 — 카드에 60초로 쓰인다.

    60fps. 시작 시분초 칸에 0100, 끝 시분초 칸에 012345 · 프레임 칸에 30을 치고 확인
    -> 시작 "00:01:00:00", 끝 "01:23:45:30", selections == ((60.0, 5025.5),)
    """
    basis.duration = 7200.0
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    type_into(row.startEdit, "")
    type_clock(row.startEdit, "0100")
    leave(row.startEdit)
    type_into(row.endEdit, "")
    type_clock(row.endEdit, "012345")
    type_frame(row.endEdit, "30")
    leave(row.endEdit)

    assert (row.startEdit.text(), row.endEdit.text()) == ("00:01:00:00", "01:23:45:30")
    press_ok(dialog)
    assert item.selections == (TimeRange(60.0, 5025.5),)


def test_tab_walks_the_four_fields_of_a_row_in_order(qtbot, tmp_path, basis) -> None:
    """Tab은 시작 시분초 → 시작 프레임 → 끝 시분초 → 끝 프레임 순서로 가고 Shift+Tab은 거꾸로 가야 한다.

    첫 행의 시작 시분초 칸에서 Tab을 세 번, 이어 Shift+Tab을 세 번
    -> 포커스: 시작 프레임 → 끝 시분초 → 끝 프레임 → 끝 시분초 → 시작 프레임 → 시작 시분초
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    dialog.activateWindow()
    row.startEdit.clockEdit.setFocus()
    _pump()
    seen = []

    for _ in range(3):
        QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Tab)
        _pump()
        seen.append(dialog.focusWidget())
    for _ in range(3):
        QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
        _pump()
        seen.append(dialog.focusWidget())

    assert seen == [
        row.startEdit.frameEdit,
        row.endEdit.clockEdit,
        row.endEdit.frameEdit,
        row.endEdit.clockEdit,
        row.startEdit.frameEdit,
        row.startEdit.clockEdit,
    ]


def test_enter_in_a_frame_field_goes_to_the_next_clock_field(qtbot, tmp_path, basis) -> None:
    """프레임 칸에서 Enter를 치면 다음 시각의 시분초 칸으로 가고, 마지막 끝의 프레임 칸에서는 확인 버튼으로 가야 한다.

    행 하나. 시작 프레임 칸에서 Enter -> 끝 시분초 칸. 끝 프레임 칸에서 Enter -> 확인 버튼. 창은 열려 있다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    dialog.activateWindow()
    row.startEdit.frameEdit.setFocus()
    _pump()

    QTest.keyClick(row.startEdit.frameEdit, Qt.Key.Key_Return)
    _pump()
    first = dialog.focusWidget()
    row.endEdit.frameEdit.setFocus()
    _pump()
    QTest.keyClick(row.endEdit.frameEdit, Qt.Key.Key_Return)
    _pump()

    assert first is row.endEdit.clockEdit
    assert dialog.focusWidget() is dialog.okButton
    assert dialog.isVisible()


def test_period_moves_from_the_clock_field_to_the_frame_field_of_the_same_time(
    qtbot, tmp_path, basis
) -> None:
    """시분초 칸에서 "."을 누르면 같은 시각의 프레임 칸으로 가고, 이어 친 숫자가 프레임이 되어야 한다.

    끝 시분초 칸에 1000 · "." · 30
    -> "."을 누른 뒤 포커스가 끝 프레임 칸, 끝의 값 "00:10:00:30"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    dialog.activateWindow()
    row.endEdit.clockEdit.setFocus()
    _pump()

    QTest.keyClicks(row.endEdit.clockEdit, "1000")
    QTest.keyClick(row.endEdit.clockEdit, Qt.Key.Key_Period)
    _pump()
    moved_to = dialog.focusWidget()
    QTest.keyClicks(row.endEdit.frameEdit, "30")
    _pump()

    assert moved_to is row.endEdit.frameEdit
    assert row.endEdit.text() == "00:10:00:30"


def test_end_timecode_of_the_header_typed_into_both_fields_reaches_the_end(
    qtbot, tmp_path, basis
) -> None:
    """머리줄의 끝 타임코드를 시분초 칸과 프레임 칸에 나눠 치면 영상 끝까지 받는 구간이어야 한다.

    60fps · 길이 100.25초(끝 타임코드 00:01:40:15). 끝 시분초 칸에 140, 프레임 칸에 15를 치고 확인
    -> 오류 없음, 카드의 구간 끝 == 100.25(영상 길이)
    """
    basis.duration = 100.25
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    assert dialog.viewModel().endTimecodeText() == "00:01:40:15", "전제: 머리줄의 끝 타임코드"
    type_into(row.startEdit, "00:00:10:00")
    leave(row.startEdit)

    type_into(row.endEdit, "")
    type_clock(row.endEdit, "140")
    type_frame(row.endEdit, "15")
    leave(row.endEdit)

    assert error_shown(row) == "" and dialog.okButton.isEnabled()
    press_ok(dialog)
    assert item.selections == (TimeRange(10.0, 100.25),)


def test_frame_change_that_breaks_the_whole_time_follows_the_timing_table(
    qtbot, tmp_path, basis
) -> None:
    """프레임 칸의 값이 바뀌어 생긴 시각 전체의 오류도 표를 따라야 한다 — 끝이 시작에 못 미치는 것은 떠날 때 띄운다.

    60fps. 시작 00:10:00:30, 끝 시분초 00:10:00인 행의 끝 프레임 칸에 2 · 0을 침(00:10:00:20 < 시작)
    -> 치는 동안 오류 문구 없음, 확인 꺼짐. 끝을 떠나면 "Start must be before end", 네 칸 모두 강조
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]
    type_into(row.startEdit, "00:10:00:30")
    leave(row.startEdit)
    type_into(row.endEdit, "00:10:00:00")

    type_frame(row.endEdit, "20")
    assert row.endEdit.text() == "00:10:00:20"
    assert error_shown(row) == "" and not dialog.okButton.isEnabled()

    leave(row.endEdit)

    assert error_shown(row) == "Start must be before end"
    assert flagged_fields(row) == ALL_FOUR


# ================================================================ 가운데 값의 방향 · 원래 값에서 다시 맞추기 (#309)


def _range(first: int, last: int, rate: Fraction) -> TimeRange:
    """그 프레임률의 프레임 번호 둘로 만든 구간 — 시각은 번호 ÷ 프레임률을 float로 바꾼 값."""
    return TimeRange(float(Fraction(first) / rate), float(Fraction(last) / rate))


@pytest.mark.parametrize(
    ("old", "new"),
    [(Fraction(60), Fraction(30)), (Fraction(60000, 1001), Fraction(30000, 1001))],
    ids=["60-30", "59.94-29.97"],
)
@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (31, 91, (15, 46)),  # 시작 31 → 15(앞), 끝 91 → 46(뒤)
        (33, 93, (16, 47)),  # 시작 33 → 16(앞), 끝 93 → 47(뒤)
        (10, 31, (5, 16)),  # 끝 31 → 16
        (10, 33, (5, 17)),  # 끝 33 → 17
        (30, 90, (15, 45)),  # 가운데가 아니면 그 프레임 그대로
    ],
)
def test_refit_sends_an_exact_midpoint_outwards(old, new, first, last, expected) -> None:
    """새 프레임률의 두 프레임 정확히 가운데에 오는 시각은 시작이면 앞 프레임, 끝이면 뒤 프레임으로 가야 한다.

    60fps(또는 59.94fps)의 프레임 번호 (first, last)로 만든 구간을 절반의 프레임률에 맞춤
    -> 새 프레임 번호 == expected (홀수 번호는 시작이면 내림, 끝이면 올림)
    """
    (refit,) = refit_selections([_range(first, last, old)], new)

    assert (round(Fraction(refit.start) * new), round(Fraction(refit.end) * new)) == expected
    assert refit == _range(*expected, new)


def test_refit_to_a_doubled_frame_rate_is_exactly_twice_the_frame_number() -> None:
    """30fps에서 60fps로 맞추면 프레임 번호가 정확히 두 배여야 한다 — 가운데가 생기지 않는다.

    30fps의 프레임 15~46 -> 60fps의 프레임 30~92
    """
    (refit,) = refit_selections([_range(15, 46, Fraction(30))], Fraction(60))

    assert refit == _range(30, 92, Fraction(60))


def test_refit_picks_the_nearest_frame_when_not_at_a_midpoint() -> None:
    """가운데가 아닌 시각은 시작이든 끝이든 가장 가까운 프레임으로 가야 한다.

    60fps의 프레임 7~101을 24fps에 맞춤(7/60초 = 24fps의 2.8번째, 101/60초 = 40.4번째)
    -> 24fps의 프레임 3~40
    """
    (refit,) = refit_selections([_range(7, 101, Fraction(60))], Fraction(24))

    assert refit == _range(3, 40, Fraction(24))


def test_going_back_to_the_original_frame_rate_restores_the_original_sections(
    qtbot, tmp_path, basis
) -> None:
    """해상도를 바꿨다가 원래 프레임률로 돌아오면 사용자가 확정한 원래 구간이 그대로 나와야 한다.

    60fps에서 홀수 프레임의 구간(00:00:10:31 ~ 00:00:20:01)을 확인 → 480p(30fps) → 1080p(60fps)
    -> 30fps에서는 30fps의 프레임 경계, 돌아온 뒤 selections == 처음 확정한 구간(31번 프레임은 31번)
    """
    basis.by_resolution[480] = (Fraction(30), HOUR)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    original = give_sections(qtbot, win, item, ODD)

    _pick(win, item, 480)
    settle(qtbot, win)
    at_thirty = item.selections
    _pick(win, item, 1080)
    settle(qtbot, win)

    assert at_thirty != original and _on_grid(at_thirty[0].start, 30)
    assert item.selections == original
    assert notice_of(win, item) == ""


def test_changing_twice_refits_from_the_original_not_from_the_last_result(
    qtbot, tmp_path, basis
) -> None:
    """해상도를 연달아 바꿔도 결과는 원래 구간을 지금의 프레임률에 한 번 맞춘 것이어야 한다.

    60fps에서 00:00:10:31 ~ 00:00:20:01을 확인 → 480p(30fps) → 1080p(60fps) → 480p(30fps)
    -> 마지막 selections == 첫 480p에서의 selections == (10.5초, 601/30초)
       (시작 631번은 가운데라 앞 프레임 315, 끝 1201번은 가운데라 뒤 프레임 601)
    """
    basis.by_resolution[480] = (Fraction(30), HOUR)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)

    seen = []
    for resolution in (480, 1080, 480):
        _pick(win, item, resolution)
        settle(qtbot, win)
        seen.append(item.selections)

    expected = (TimeRange(10.5, float(Fraction(601, 30))),)
    assert seen[0] == expected
    assert seen[2] == expected


def test_editing_after_a_change_makes_the_edit_the_new_original(qtbot, tmp_path, basis) -> None:
    """해상도를 바꾼 뒤 구간을 다시 확정하면 그 값이 새 원래 값이 되어야 한다.

    60fps에서 구간을 확인 → 480p(30fps)에서 편집 창을 열어 00:00:05:07 ~ 00:00:09:11로 확정
    → 1080p(60fps) → 480p(30fps)
    -> 60fps에서는 프레임 번호가 정확히 두 배(5초 14프레임 ~ 9초 22프레임),
       30fps로 돌아오면 selections == 480p에서 확정한 구간
    """
    basis.by_resolution[480] = (Fraction(30), HOUR)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    give_sections(qtbot, win, item, ODD)
    _pick(win, item, 480)
    settle(qtbot, win)
    edited = give_sections(qtbot, win, item, [("00:00:05:07", "00:00:09:11")])
    assert edited == (_range(157, 281, Fraction(30)),), "전제: 30fps의 프레임으로 확정됐다"

    _pick(win, item, 1080)
    settle(qtbot, win)
    at_sixty = item.selections
    _pick(win, item, 480)
    settle(qtbot, win)

    assert at_sixty == (_range(314, 562, Fraction(60)),)
    assert item.selections == edited


def test_a_section_pulled_to_a_shorter_end_gets_its_end_back(qtbot, tmp_path, basis) -> None:
    """더 짧은 해상도에서 끝이 당겨진 구간도 원래 해상도로 돌아오면 원래 끝으로 돌아가야 한다.

    60fps · 3600초에서 00:10:00:00 ~ 01:00:00:00(영상 끝)을 확인 → 480p(30fps · 3590초) → 1080p
    -> 480p에서는 끝이 3590초로 당겨지고 알림이 붙는다, 돌아온 뒤 끝 == 3600초 · 알림 없음
    """
    basis.by_resolution[480] = (Fraction(30), 3590.0)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    original = give_sections(qtbot, win, item, [("00:10:00:00", "01:00:00:00")])

    _pick(win, item, 480)
    settle(qtbot, win)
    pulled = item.selections[0].end
    was_marked = item.section_end_pulled
    _pick(win, item, 1080)
    settle(qtbot, win)

    assert (pulled, was_marked) == (3590.0, True)
    assert item.selections == original
    assert not item.section_end_pulled and not item.section_end_extended


# ================================================================ 빈 행 · 빈 시각 (#309)


def texts(dialog) -> list[tuple[str, str]]:
    return [(row.startEdit.text(), row.endEdit.text()) for row in dialog._rows]


def shown_error(row) -> str:
    """그 행에 보이는 오류 문구 — 보이지 않으면 빈 글."""
    return shown(row.errorLabel) if row.errorLabel.isVisible() else ""


def notes(dialog) -> list[str]:
    """행마다 보이는 무시 안내 — 보이지 않으면 빈 글."""
    return [shown(row.noteLabel) if row.noteLabel.isVisible() else "" for row in dialog._rows]


def numbers(dialog) -> list[str]:
    return [row.numberLabel.text() for row in dialog._rows]


def delete_enabled(dialog) -> list[bool]:
    return [row.deleteButton.isEnabled() for row in dialog._rows]


IGNORED = "Empty — this row is ignored"


def test_a_card_without_sections_opens_with_one_empty_row_that_confirms_as_a_whole_download(
    qtbot, tmp_path, basis
) -> None:
    """구간 없는 카드를 열면 빈 행 하나가 보이고, 그대로 확인하면 빈 튜플이어야 한다.

    60fps · 3600초, 구간 없는 카드
    -> 행 1개 ("", ""), 네 칸 모두 친 숫자 없음, 안내 없음, 번호 "1", 확인 켜짐
    확인 -> selections == ()
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    row = dialog._rows[0]
    assert texts(dialog) == [("", "")]
    assert [
        part.digits()
        for edit in (row.startEdit, row.endEdit)
        for part in (edit.clockEdit, edit.frameEdit)
    ] == ["", "", "", ""]
    assert notes(dialog) == [""] and numbers(dialog) == ["1"]
    assert dialog.okButton.isEnabled()
    press_ok(dialog)

    assert item.selections == ()


@pytest.mark.parametrize(
    ("column", "typer", "digits"),
    [
        ("startEdit", type_clock, "5"),
        ("startEdit", type_frame, "5"),
        ("endEdit", type_clock, "5"),
        ("endEdit", type_frame, "5"),
    ],
    ids=["시작 시분초", "시작 프레임", "끝 시분초", "끝 프레임"],
)
def test_the_only_row_can_be_cleared_as_soon_as_any_field_has_a_value(
    qtbot, tmp_path, basis, column, typer, digits
) -> None:
    """행이 하나뿐일 때 네 칸 중 하나라도 값이 있으면 ✕가 켜지고, 누르면 행은 남고 네 칸이 비워져야 한다.

    60fps · 3600초, 빈 행 하나. 네 칸 가운데 하나에 5를 침(칸마다)
    -> 치기 전: ✕ 꺼짐. 친 뒤: ✕ 켜짐
    ✕를 누름 -> 행 1개, 값 ("", ""), 네 칸 모두 친 숫자 없음, ✕ 꺼짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    before = delete_enabled(dialog)

    typer(getattr(dialog._rows[0], column), digits)
    _pump()
    typed = delete_enabled(dialog)
    dialog._rows[0].deleteButton.click()
    _pump()

    row = dialog._rows[0]
    assert (before, typed) == ([False], [True])
    assert len(dialog._rows) == 1 and texts(dialog) == [("", "")]
    assert [
        part.digits()
        for edit in (row.startEdit, row.endEdit)
        for part in (edit.clockEdit, edit.frameEdit)
    ] == ["", "", "", ""]
    assert delete_enabled(dialog) == [False]


def test_clearing_the_only_row_leaves_it_like_a_fresh_empty_row_and_focuses_its_start(
    qtbot, tmp_path, basis
) -> None:
    """하나뿐인 행의 값을 비우면 안내 줄 · 오류 · 확인 버튼이 빈 행 하나일 때와 같아야 하고, 포커스는 시작 시분초 칸이어야 한다.

    60fps · 3600초, 행 하나에 시작 00:20:00:00 · 끝 00:10:00:00(끝이 시작보다 앞이라 오류)을 넣고 ✕
    -> 비우기 전: 오류가 보이고 확인이 꺼져 있다
    -> 비운 뒤: 오류 없음, 안내 없음, 확인 켜짐, 포커스 == 그 행의 시작 시분초 칸. 확인하면 selections == ()
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    dialog.activateWindow()
    QTest.qWaitForWindowActive(dialog)
    set_rows(dialog, [("00:20:00:00", "00:10:00:00")])
    before = (bool(shown_error(dialog._rows[0])), dialog.okButton.isEnabled())

    dialog._rows[0].deleteButton.click()
    _pump()

    row = dialog._rows[0]
    assert before == (True, False)
    assert shown_error(row) == "" and notes(dialog) == [""]
    assert dialog.okButton.isEnabled()
    assert dialog.focusWidget() is row.startEdit.clockEdit
    press_ok(dialog)
    assert item.selections == ()


def test_the_x_button_says_clear_for_the_only_row_and_delete_when_there_are_more(
    qtbot, tmp_path, basis
) -> None:
    """✕의 툴팁은 행이 하나뿐이면 값을 비운다고, 둘 이상이면 구간을 지운다고 말해야 한다.

    행 하나 -> "Clear values". 구간 추가로 두 행 -> 두 행 모두 "Delete section"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    alone = [row.deleteButton.toolTip() for row in dialog._rows]

    dialog.addButton.click()
    _pump()

    assert alone == ["Clear values"]
    assert [row.deleteButton.toolTip() for row in dialog._rows] == ["Delete section"] * 2


def test_the_only_row_cannot_be_deleted_and_no_action_leaves_zero_rows(
    qtbot, tmp_path, basis
) -> None:
    """행이 하나면 삭제 버튼이 꺼져 있고, 어떤 조작으로도 행이 0개가 되지 않아야 한다.

    행 1개 -> 삭제 꺼짐. 뷰모델에 직접 삭제를 청해도 1행
    구간 추가 -> 2행, 둘 다 삭제 켜짐. 첫 행 삭제 -> 1행, 삭제 꺼짐. 다시 삭제를 청해도 1행
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    viewmodel = dialog.viewModel()

    assert delete_enabled(dialog) == [False]
    viewmodel.removeRow(0)
    _pump()
    assert len(dialog._rows) == 1 and len(viewmodel.rows) == 1

    dialog.addButton.click()
    _pump()
    assert delete_enabled(dialog) == [True, True]

    dialog._rows[0].deleteButton.click()
    _pump()
    assert delete_enabled(dialog) == [False]
    dialog._rows[0].deleteButton.click()
    viewmodel.removeRow(0)
    _pump()
    assert len(dialog._rows) == 1 and len(viewmodel.rows) == 1


def test_adding_a_section_gives_an_empty_row_and_focuses_its_start_clock_field(
    qtbot, tmp_path, basis
) -> None:
    """구간 추가는 빈 행을 끝에 넣고 그 행의 시작 시분초 칸에 포커스를 줘야 한다.

    첫 행에 10분~20분을 넣고 구간 추가
    -> 2행, 둘째 행 ("", ""), 포커스 == 둘째 행의 시작 시분초 칸
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    dialog.activateWindow()
    QTest.qWaitForWindowActive(dialog)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])

    dialog.addButton.click()
    _pump()

    assert texts(dialog) == [("00:10:00:00", "00:20:00:00"), ("", "")]
    assert dialog.focusWidget() is dialog._rows[1].startEdit.clockEdit


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("00:10:00:00", "", TimeRange(600.0, HOUR)),  # 시작만 — 그 시각부터 끝까지
        ("", "00:20:00:00", TimeRange(0.0, 1200.0)),  # 끝만 — 처음부터 그 시각까지
    ],
)
def test_an_empty_start_means_the_beginning_and_an_empty_end_means_the_end(
    qtbot, tmp_path, basis, start, end, expected
) -> None:
    """빈 시작은 영상 맨 처음, 빈 끝은 영상 맨 끝이어야 한다.

    60fps · 3600초. 한 행의 시작만 00:10:00:00 / 끝만 00:20:00:00
    -> selections == ((600, 3600),) / ((0, 1200),), 오류 없음
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    for edit, text in ((row.startEdit, start), (row.endEdit, end)):
        if text:
            type_into(edit, text)
            leave(edit)
    assert not row.errorLabel.isVisible()
    press_ok(dialog)

    assert item.selections == (expected,)


def test_a_frame_typed_under_an_empty_clock_field_counts_from_zero(qtbot, tmp_path, basis) -> None:
    """시분초 칸이 빈 채 프레임 칸만 치면 그 시각은 00:00:00에 그 프레임이어야 한다.

    60fps. 끝의 프레임 칸에만 30을 침(시분초 칸은 치지 않음)
    -> 끝의 값 "00:00:00:30", 끝 시분초 칸의 흐린 글 "00:00:00"(영상 끝이 아니다)
    확인 -> selections == ((0, 0.5),)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    end = dialog._rows[0].endEdit

    type_frame(end, "30")

    assert end.text() == "00:00:00:30"
    assert end.clockEdit.dimText() == "00:00:00"
    leave(end)
    press_ok(dialog)
    assert item.selections == (TimeRange(0.0, 0.5),)


def test_three_empty_rows_keep_the_top_one_and_confirm_as_a_whole_download(
    qtbot, tmp_path, basis
) -> None:
    """모든 행이 비어 있으면 맨 위 행만 남고 나머지는 안내와 함께 걸러져야 한다.

    빈 행 셋
    -> 안내는 둘째 · 셋째 행에만, 번호 "1" · "" · "", 오류 없음, 머리줄 "Sections 1 / 20 …", 확인 켜짐
    확인 -> selections == (). 다시 열면 빈 행 하나
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    for _ in range(2):
        dialog.addButton.click()
        _pump()

    assert notes(dialog) == ["", IGNORED, IGNORED]
    assert numbers(dialog) == ["1", "", ""]
    assert not any(row.errorLabel.isVisible() for row in dialog._rows)
    assert shown(dialog.headerLabel).startswith("Sections 1 / 20 ")
    assert dialog.okButton.isEnabled()
    press_ok(dialog)
    assert item.selections == ()

    dialog = open_editor(qtbot, win, item)
    assert texts(dialog) == [("", "")]


def test_an_empty_row_beside_a_filled_row_is_left_out(qtbot, tmp_path, basis) -> None:
    """빈 행과 입력한 행이 함께 있으면 입력한 행만 구간이 되고 안내는 빈 행에만 보여야 한다.

    첫 행은 빈 채, 둘째 행에 10분~20분
    -> 안내 [IGNORED, ""], 번호 ["", "1"], 머리줄 "Sections 1 / 20 …"
    확인 -> selections == ((600, 1200),). 다시 열면 그 한 행뿐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    dialog.addButton.click()
    _pump()
    for edit, text in (
        (dialog._rows[1].startEdit, "00:10:00:00"),
        (dialog._rows[1].endEdit, "00:20:00:00"),
    ):
        type_into(edit, text)
        leave(edit)

    assert notes(dialog) == [IGNORED, ""]
    assert numbers(dialog) == ["", "1"]
    assert shown(dialog.headerLabel).startswith("Sections 1 / 20 ")
    press_ok(dialog)
    assert item.selections == (TimeRange(600.0, 1200.0),)

    dialog = open_editor(qtbot, win, item)
    assert texts(dialog) == [("00:10:00:00", "00:20:00:00")]


def test_rows_around_an_empty_row_are_numbered_one_and_two(qtbot, tmp_path, basis, service) -> None:
    """입력한 행 사이의 빈 행은 번호를 받지 않고, 남은 행의 파일 번호가 _1 · _2로 이어져야 한다.

    행: 10분~20분 · 빈 행 · 30분~31분. 확인하고 받기 시작
    -> 번호 ["1", "", "2"], selections == ((600, 1200), (1800, 1860)),
       파일 이름 == "제목 1080p_1.mp4" · "제목 1080p_2.mp4"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    engine = service(win)
    dialog = open_editor(qtbot, win, item)
    for _ in range(2):
        dialog.addButton.click()
        _pump()
    for index, (start, end) in (
        (0, ("00:10:00:00", "00:20:00:00")),
        (2, ("00:30:00:00", "00:31:00:00")),
    ):
        for edit, text in (
            (dialog._rows[index].startEdit, start),
            (dialog._rows[index].endEdit, end),
        ):
            type_into(edit, text)
            leave(edit)

    assert numbers(dialog) == ["1", "", "2"]
    press_ok(dialog)
    assert item.selections == (TimeRange(600.0, 1200.0), TimeRange(1800.0, 1860.0))
    start_batch(win)

    assert names(engine.submissions[0]["content"].selection_paths) == [
        "제목 1080p_1.mp4",
        "제목 1080p_2.mp4",
    ]


def test_two_rows_with_only_the_same_start_are_duplicates(qtbot, tmp_path, basis) -> None:
    """일부만 빈 행은 걸러지지 않아, 시작만 같은 값인 두 행은 중복 오류여야 한다.

    두 행 모두 시작만 00:10:00:00(끝은 빈 채)
    -> 두 행 모두 "Duplicate selection", 안내 없음, 확인 꺼짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    dialog.addButton.click()
    _pump()
    for row in dialog._rows:
        type_into(row.startEdit, "00:10:00:00")
        leave(row.startEdit)

    assert [shown(row.errorLabel) for row in dialog._rows] == ["Duplicate selection"] * 2
    assert notes(dialog) == ["", ""]
    assert not dialog.okButton.isEnabled()


def test_a_typed_whole_video_row_beside_another_row_is_a_section(qtbot, tmp_path, basis) -> None:
    """직접 00:00:00:00 ~ 끝을 친 행은 빈 행이 아니어서, 다른 행과 함께 있으면 구간으로 들어가야 한다.

    행: 직접 친 00:00:00:00~01:00:00:00 · 10분~20분
    -> 안내 없음, selections == ((0, 3600), (600, 1200))
    다시 열면 첫 행이 값 그대로 보인다(비워 보이지 않는다) — 다시 확인해도 두 구간이 남는다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:00:00:00", "01:00:00:00"), ("00:10:00:00", "00:20:00:00")])

    assert notes(dialog) == ["", ""]
    press_ok(dialog)
    expected = (TimeRange(0.0, HOUR), TimeRange(600.0, 1200.0))
    assert item.selections == expected

    dialog = open_editor(qtbot, win, item)
    assert texts(dialog) == [("00:00:00:00", "01:00:00:00"), ("00:10:00:00", "00:20:00:00")]
    press_ok(dialog)
    assert item.selections == expected


def test_the_empty_end_field_shows_the_end_of_the_video_dimmed(qtbot, tmp_path, basis) -> None:
    """빈 끝 칸에는 영상의 끝 타임코드가, 빈 시작 칸에는 00:00:00이 흐리게 보여야 한다.

    60fps · 3599.5초(끝 타임코드 00:59:59:30)인 카드의 빈 행
    -> 끝의 흐린 글: 시분초 "00:59:59" · 프레임 "30", 시작의 흐린 글: "00:00:00" · "00", 밝은 부분 없음
    """
    basis.duration = 3599.5
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    assert dialog.viewModel().endTimecodeText() == "00:59:59:30", "전제: 끝 타임코드"
    assert (row.endEdit.clockEdit.dimText(), row.endEdit.frameEdit.dimText()) == ("00:59:59", "30")
    assert (row.startEdit.clockEdit.dimText(), row.startEdit.frameEdit.dimText()) == (
        "00:00:00",
        "00",
    )
    assert [
        part.brightText()
        for edit in (row.startEdit, row.endEdit)
        for part in (edit.clockEdit, edit.frameEdit)
    ] == ["", "", "", ""]


def test_copying_from_an_empty_field_gives_the_value_it_stands_for(
    qtbot, tmp_path, basis, monkeypatch
) -> None:
    """빈 칸에서 복사하면 그 칸이 뜻하는 값이 클립보드에 들어가야 한다.

    60fps · 3600초의 빈 행. 시작 칸 · 끝 칸에서 차례로 복사
    -> "00:00:00:00", "01:00:00:00"
    """
    copied: list[str] = []

    class _Clipboard:
        def setText(self, text: str) -> None:
            copied.append(text)

        def text(self) -> str:
            return ""

    monkeypatch.setattr(
        "app.widgets.timecode_edit.QGuiApplication.clipboard", staticmethod(lambda: _Clipboard())
    )
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    row.startEdit.clockEdit.copy()
    row.endEdit.frameEdit.copy()

    assert copied == ["00:00:00:00", "01:00:00:00"]


def test_times_at_the_beginning_and_the_end_are_shown_as_empty_fields(
    qtbot, tmp_path, basis
) -> None:
    """구간이 있는 카드를 열 때 영상 맨 처음과 같은 시작 · 맨 끝과 같은 끝은 빈 칸으로 보여야 한다.

    60fps · 3600초, selections = ((0, 1200), (1800, 3600))
    -> 행 ("", "00:20:00:00"), ("00:30:00:00", "")
    그대로 확인 -> selections 그대로
    """
    item = _make_item(str(tmp_path))
    sections = (TimeRange(0.0, 1200.0), TimeRange(1800.0, HOUR))
    item.selections = sections
    win = open_window(tmp_path, item)

    dialog = open_editor(qtbot, win, item)

    assert texts(dialog) == [("", "00:20:00:00"), ("00:30:00:00", "")]
    press_ok(dialog)
    assert item.selections == sections


def test_a_section_with_an_empty_end_follows_the_new_end_after_a_resolution_change(
    qtbot, tmp_path, basis
) -> None:
    """빈 끝으로 정한 구간은 해상도를 바꾼 뒤 새 영상의 끝을 따라가야 한다.

    1080p(60fps · 3600초)에서 시작만 00:10:00:00으로 확인 → 480p(30fps · 3700초)를 고름
    -> 조회 뒤 selections == ((600, 3700),)
    """
    basis.by_resolution[480] = (Fraction(30), 3700.0)
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    type_into(dialog._rows[0].startEdit, "00:10:00:00")
    leave(dialog._rows[0].startEdit)
    press_ok(dialog)
    assert item.selections == (TimeRange(600.0, HOUR),), "전제: 빈 끝이 영상 끝으로 쓰였다"

    _pick(win, item, 480)
    settle(qtbot, win)

    assert item.selections == (TimeRange(600.0, 3700.0),)


def test_moving_a_row_while_a_field_has_focus_does_not_overwrite_the_row_that_took_its_place(
    qtbot, tmp_path, basis
) -> None:
    """칸에 포커스가 있는 채로 행의 순서를 바꿔도 그 자리에 온 행의 값이 덮이지 않아야 한다.

    행 A(10분~20분) · B(30분~31분). B의 시작 시분초 칸에 포커스를 두고 그 칸에서 Alt+↑(#586 — ▲를 대신한다)
    -> 행 B · A, 값 그대로
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    dialog.activateWindow()
    QTest.qWaitForWindowActive(dialog)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:30:00:00", "00:31:00:00")])
    dialog._rows[1].startEdit.clockEdit.setFocus()
    _pump()
    assert dialog.focusWidget() is dialog._rows[1].startEdit.clockEdit, "전제: 포커스"

    alt_move(dialog._rows[1].startEdit.clockEdit, Qt.Key.Key_Up)
    _pump()

    assert dialog.viewModel().rows == [
        ["00:30:00:00", "00:31:00:00"],
        ["00:10:00:00", "00:20:00:00"],
    ]


# ================================================================ 레이아웃 고정 — 스크롤바 · 안내 줄 (#309)


def _spots(dialog) -> list[tuple[int, int]]:
    """첫 행과 그 칸 · 삭제 버튼의 (창 기준 x, 폭)."""
    row = dialog._rows[0]
    widgets = (
        row,
        row.startEdit.clockEdit,
        row.startEdit.frameEdit,
        row.endEdit.clockEdit,
        row.endEdit.frameEdit,
        row.deleteButton,
    )
    return [(widget.mapTo(dialog, QPoint(0, 0)).x(), widget.width()) for widget in widgets]


def test_rows_keep_their_place_when_the_scroll_bar_appears_and_disappears(
    qtbot, tmp_path, basis
) -> None:
    """구간 목록의 스크롤바가 생기고 사라져도 행의 폭과 칸의 자리가 같아야 한다.

    창 560x420. 행 1개(스크롤바 없음) → 스크롤바가 보일 때까지 구간 추가 → 사라질 때까지 삭제
    -> 세 시점의 첫 행 · 네 칸 · 삭제 버튼의 (x, 폭)이 모두 같다
    -> 스크롤바가 보이는 동안 행 컨테이너의 오른쪽 여백 == 없을 때의 여백 − 스크롤바 폭
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    resize_synced(dialog, 560, 420)
    _pump()
    bar = dialog.scrollArea.verticalScrollBar()
    assert not bar.isVisible(), "전제: 행 하나는 스크롤 없이 보인다"
    without = _spots(dialog)
    margin_without = dialog._rowLayout.contentsMargins().right()

    while not bar.isVisible() and dialog.addButton.isEnabled():
        dialog.addButton.click()
        _pump()
    assert bar.isVisible(), "전제: 행이 늘어 스크롤바가 생겼다"
    with_bar = _spots(dialog)
    margin_with = dialog._rowLayout.contentsMargins().right()

    while bar.isVisible():
        dialog._rows[-1].deleteButton.click()
        _pump()
    again = _spots(dialog)

    assert with_bar == without
    assert again == without
    assert bar.width() > 0 and margin_with == margin_without - bar.width()
    assert dialog._rowLayout.contentsMargins().right() == margin_without


def test_row_height_is_the_same_with_and_without_a_message(qtbot, tmp_path, basis) -> None:
    """안내 줄은 글이 없어도 한 줄을 차지해, 오류 · 무시 안내가 생기고 사라져도 행의 높이가 같아야 한다.

    행 A(10분~20분) · B(30분~31분). 오류 없음 → A의 시작을 50분으로(시작이 끝보다 뒤) → 되돌림 →
    빈 행을 하나 더함(무시 안내)
    -> A의 높이가 네 시점에 같고, 빈 행의 높이도 같다. 글이 없을 때 안내 줄의 높이 > 0
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:30:00:00", "00:31:00:00")])
    _pump()
    row = dialog._rows[0]
    plain = row.height()
    assert not row.errorLabel.isVisible() and row.messageSlot.height() > 0

    type_into(row.startEdit, "00:50:00:00")
    leave(row.startEdit)
    _pump()
    assert shown(row.errorLabel) == "Start must be before end", "전제: 오류가 보인다"
    with_error = row.height()

    type_into(row.startEdit, "00:10:00:00")
    leave(row.startEdit)
    _pump()
    cleared = row.height()

    dialog.addButton.click()
    _pump()
    blank = dialog._rows[2]
    assert shown(blank.noteLabel) == IGNORED, "전제: 무시 안내가 보인다"

    assert with_error == plain and cleared == plain
    assert dialog._rows[0].height() == plain and blank.height() == plain


def test_message_line_sits_right_under_the_fields_with_no_gap(qtbot, tmp_path, basis) -> None:
    """안내 줄은 칸의 줄 바로 아래에 붙어야 한다 — 그 사이에 간격이 없다.

    행 A(10분~20분) 하나
    -> 행의 높이 == 위 빈 자리(sectionRowHoverPad) + 칸의 줄에서 가장 큰 위젯의 높이 + 안내 줄의 높이,
       안내 줄의 위쪽 == 칸의 줄에서 가장 낮은 아래쪽 + 1
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])
    _pump()
    row = dialog._rows[0]
    # 손잡이는 행이 하나뿐이면 숨는다(자리는 남는다) — 보이는 것만 줄에 센다(#586)
    line = [
        row.numberLabel,
        row.startEdit,
        row.rangeLabel,
        row.endEdit,
        row.infoLabel,
        row.deleteButton,
    ]
    assert all(part.isVisible() for part in line) and row.messageSlot.isVisible()

    tallest = max(part.height() for part in line)
    lowest = max(part.geometry().bottom() for part in line)

    pad = theme.METRICS["sectionRowHoverPad"]  # 호버 띠의 위 여백 자리(#586)
    assert row.height() == pad + tallest + row.messageSlot.height()
    assert row.messageSlot.y() == lowest + 1


def test_a_message_too_long_for_the_row_is_elided_on_one_line(qtbot, tmp_path, basis) -> None:
    """안내 줄은 줄바꿈하지 않고, 넘치는 글은 말줄임하며 전문을 툴팁에 둬야 한다. 행의 높이는 그대로다.

    창을 가장 좁게 줄이고 첫 행의 안내 줄에 행보다 긴 글(같은 글자 200개)을 오류로 보임
    -> 줄바꿈 꺼짐, 보이는 글이 "…"로 끝나고 전문보다 짧다, 툴팁 == 전문, 행의 높이 == 글이 없을 때
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    resize_synced(dialog, dialog.minimumSizeHint().width(), 300)
    _pump()
    row = dialog._rows[0]
    plain = row.height()
    long_text = "가" * 200

    row.showMessage({"error": long_text})
    _pump()

    assert not row.errorLabel.wordWrap() and not row.noteLabel.wordWrap()
    visible = shown(row.errorLabel)
    assert visible.endswith("…") and len(visible) < len(long_text)
    assert row.errorLabel.toolTip() == long_text
    assert row.height() == plain


def test_only_the_error_shows_when_an_error_and_a_note_fall_on_the_same_row(
    qtbot, tmp_path, basis
) -> None:
    """안내 줄에 오류와 무시 안내가 함께 걸리면 오류만 보여야 한다.

    첫 행의 안내 줄에 오류 "E"와 무시 안내 "N"을 함께 넘김 -> 오류 라벨만 보이고 글 == "E"
    무시 안내만 넘김 -> 무시 안내 라벨만 보이고 글 == "N"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    row.showMessage({"error": "E", "note": "N"})
    _pump()
    assert shown(row.errorLabel) == "E" and not row.noteLabel.isVisible()

    row.showMessage({"note": "N"})
    _pump()
    assert shown(row.noteLabel) == "N" and not row.errorLabel.isVisible()


# ================================================================ 끝이 영상 끝을 넘으면 맞춘다 (#309)

HALF_HOUR = 1800.0  # 30분 영상 — 60fps의 끝 타임코드는 00:30:00:00
PAST_END = "Past the end of the video — leaving the field sets it to the end"
SET_TO_END = "Set to the end of the video ({0})"


def notice_shown(row) -> str:
    """행 아래에 지금 보이는 흐린 안내(넘음 · 맞춤)의 전문. 보이지 않으면 빈 문자열 — `_notice`와 같은 까닭(#586)."""
    return _notice(row)


def half_hour_editor(
    qtbot, tmp_path, basis, rows: int = 1, duration: float = HALF_HOUR
) -> tuple[VodDownloader, ContentItem, SectionEditDialog]:
    """30분(60fps) 영상의 편집 창 — 행을 rows개로 늘려 둔다."""
    basis.duration = duration
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    while len(dialog._rows) < rows:
        dialog.addButton.click()
        _pump()
    return win, item, dialog


def wait_armed(qtbot, dialog) -> None:
    """맞춘 안내가 뜨고, 다음 조작이 그것을 내릴 수 있게 되기를 기다린다."""
    qtbot.waitUntil(dialog.clampNoticeArmed, timeout=3000)


def test_an_end_past_the_video_is_set_to_the_end_when_the_field_is_left(
    qtbot, tmp_path, basis
) -> None:
    """끝 칸이 영상의 끝을 넘은 채 떠나면 끝 타임코드로 바뀌고, 오류 없이 맞춘 안내가 보여야 한다.

    30분(60fps) 영상. 시작 00:10:00:00, 끝에 01:00:00:00을 치고 떠남
    -> 끝 == "00:30:00:00"(전부 밝게), 오류 없음 · 칸 강조 없음, 안내 == "Set to the end of the
       video (00:30:00:00)", 행의 높이는 치기 전과 같다, 확인 켜짐
    확인 -> selections == ((600, 1800),)
    """
    _win, item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]
    type_into(row.startEdit, "00:10:00:00")
    leave(row.startEdit)
    _pump()
    height = row.height()

    type_into(row.endEdit, "01:00:00:00")
    leave(row.endEdit)
    _pump()

    assert row.endEdit.text() == "00:30:00:00"
    assert (row.endEdit.clockEdit.dimText(), row.endEdit.clockEdit.brightText()) == ("", "00:30:00")
    assert error_shown(row) == "" and flagged_fields(row) == set()
    assert notice_shown(row) == SET_TO_END.format("00:30:00:00")
    assert row.height() == height
    assert dialog.okButton.isEnabled()
    press_ok(dialog)
    assert item.selections == (TimeRange(600.0, HALF_HOUR),)


def test_enter_sets_an_end_past_the_video_to_the_end_and_moves_on(qtbot, tmp_path, basis) -> None:
    """끝 칸에서 Enter를 쳐도 영상 끝으로 맞추고, 포커스는 다음 칸으로 가야 한다.

    30분 영상 · 행 둘. 첫 행의 끝 시분초 칸에 010000을 치고 Enter
    -> 끝 == "00:30:00:00", 맞춘 안내, 포커스 == 둘째 행의 시작 시분초 칸
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis, rows=2)
    dialog.activateWindow()
    QTest.qWaitForWindowActive(dialog)
    row = dialog._rows[0]
    row.endEdit.clockEdit.setFocus()
    QTest.keyClicks(row.endEdit.clockEdit, "010000")

    QTest.keyClick(row.endEdit.clockEdit, Qt.Key.Key_Return)
    _pump()

    assert row.endEdit.text() == "00:30:00:00"
    assert notice_shown(row) == SET_TO_END.format("00:30:00:00")
    assert dialog.focusWidget() is dialog._rows[1].startEdit.clockEdit


def test_pasting_an_end_past_the_video_sets_it_to_the_end_at_once(
    qtbot, tmp_path, basis, monkeypatch
) -> None:
    """끝 칸에 영상 끝을 넘는 값을 붙여넣으면 떠나기를 기다리지 않고 바로 영상 끝으로 맞춰야 한다.

    30분 영상. 클립보드 "01:00:00:00"을 끝 시분초 칸에 붙여넣음(포커스는 그 칸에 그대로)
    -> 끝 == "00:30:00:00", 맞춘 안내, 오류 없음
    """

    class _Clipboard:
        def text(self) -> str:
            return "01:00:00:00"

        def setText(self, text: str) -> None:
            pass

    monkeypatch.setattr(
        "app.widgets.timecode_edit.QGuiApplication.clipboard", staticmethod(lambda: _Clipboard())
    )
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]
    row.endEdit.clockEdit.setFocus()

    row.endEdit.clockEdit.paste()
    _pump()

    assert row.endEdit.text() == "00:30:00:00"
    assert notice_shown(row) == SET_TO_END.format("00:30:00:00")
    assert error_shown(row) == ""


def test_typing_past_the_end_changes_nothing_and_shows_a_notice_instead_of_an_error(
    qtbot, tmp_path, basis
) -> None:
    """끝 칸을 치는 동안 영상 끝을 넘으면 값을 바꾸지 않고, 붉은 오류 대신 흐린 안내만 보여야 한다.

    30분 영상. 끝 시분초 칸에 010000을 침(떠나지 않음) → Backspace 한 번(00:10:00)
    -> 넘는 동안: 끝 == "01:00:00:00" 그대로, 오류 없음 · 칸 강조 없음, 안내 == 넘음 안내, 확인 켜짐
    -> 고친 뒤: 안내 없음
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]
    row.endEdit.clockEdit.setFocus()

    QTest.keyClicks(row.endEdit.clockEdit, "010000")
    _pump()
    during = (row.endEdit.text(), error_shown(row), flagged_fields(row), notice_shown(row))
    enabled = dialog.okButton.isEnabled()
    QTest.keyClick(row.endEdit.clockEdit, Qt.Key.Key_Backspace)
    _pump()

    assert during == ("01:00:00:00", "", set(), PAST_END)
    assert enabled
    assert row.endEdit.text() == "00:10:00:00"
    assert notice_shown(row) == "" and error_shown(row) == ""


def test_ok_pressed_while_typing_past_the_end_sets_the_end_and_confirms(
    qtbot, tmp_path, basis
) -> None:
    """끝 칸을 치는 중 영상 끝을 넘은 채 확인을 눌러도 끝으로 맞춰 카드에 써야 한다.

    30분 영상. 시작 00:10:00:00, 끝 시분초 칸에 010000을 친 채(떠나지 않음) 확인
    -> selections == ((600, 1800),)
    """
    _win, item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]
    type_into(row.startEdit, "00:10:00:00")
    leave(row.startEdit)
    row.endEdit.clockEdit.setFocus()
    QTest.keyClicks(row.endEdit.clockEdit, "010000")
    _pump()

    press_ok(dialog)

    assert item.selections == (TimeRange(600.0, HALF_HOUR),)


def test_the_set_notice_stays_through_the_tab_that_caused_it_and_goes_with_the_next_key(
    qtbot, tmp_path, basis
) -> None:
    """맞춘 안내는 맞추게 만든 Tab으로는 남고, 그 뒤의 키 하나에 내려가며 그 키는 칸에 들어가야 한다.

    30분 영상. 끝 시분초 칸에 010000을 치고 프레임 칸에서 Tab(그 시각을 떠난다) → 시작 시분초
    칸에 5를 침
    -> Tab 뒤: 끝 == "00:30:00:00", 맞춘 안내가 보인다
    -> 5를 친 뒤: 안내 없음, 시작 시분초 칸의 친 숫자 == "5"
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]
    row.endEdit.clockEdit.setFocus()
    QTest.keyClicks(row.endEdit.clockEdit, "010000")
    row.endEdit.frameEdit.setFocus()

    QTest.keyClick(row.endEdit.frameEdit, Qt.Key.Key_Tab)
    _pump()
    after_tab = (row.endEdit.text(), notice_shown(row))
    wait_armed(qtbot, dialog)
    still = notice_shown(row)
    row.startEdit.clockEdit.setFocus()
    QTest.keyClick(row.startEdit.clockEdit, Qt.Key.Key_5)
    _pump()

    assert after_tab == ("00:30:00:00", SET_TO_END.format("00:30:00:00"))
    assert still == SET_TO_END.format("00:30:00:00")
    assert notice_shown(row) == ""
    assert row.startEdit.clockEdit.digits() == "5"


def test_the_set_notice_stays_through_the_click_that_caused_it_and_goes_with_the_next_click(
    qtbot, tmp_path, basis
) -> None:
    """맞춘 안내는 맞추게 만든 클릭으로는 남고, 그 뒤의 클릭 하나에 내려가며 그 클릭은 포커스를 줘야 한다.

    30분 영상. 끝 시분초 칸에 010000을 친 채 시작 시분초 칸을 클릭(끝을 떠난다) → 끝 프레임 칸을 클릭
    -> 첫 클릭 뒤: 끝 == "00:30:00:00", 맞춘 안내가 보인다, 포커스 == 시작 시분초 칸
    -> 둘째 클릭 뒤: 안내 없음, 포커스 == 끝 프레임 칸
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    dialog.activateWindow()
    QTest.qWaitForWindowActive(dialog)
    row = dialog._rows[0]
    row.endEdit.clockEdit.setFocus()
    QTest.keyClicks(row.endEdit.clockEdit, "010000")

    QTest.mouseClick(row.startEdit.clockEdit, Qt.MouseButton.LeftButton)
    _pump()
    after_first = (row.endEdit.text(), notice_shown(row), dialog.focusWidget())
    wait_armed(qtbot, dialog)
    QTest.mouseClick(row.endEdit.frameEdit, Qt.MouseButton.LeftButton)
    _pump()

    assert after_first == (
        "00:30:00:00",
        SET_TO_END.format("00:30:00:00"),
        row.startEdit.clockEdit,
    )
    assert notice_shown(row) == ""
    assert dialog.focusWidget() is row.endEdit.frameEdit


def test_an_end_inside_the_video_gets_no_notice(qtbot, tmp_path, basis) -> None:
    """영상 끝을 넘지 않는 끝을 치고 떠나면 값이 그대로이고 맞춘 안내가 뜨지 않아야 한다.

    30분 영상. 끝에 00:20:00:00, 그리고 끝 타임코드 그대로 00:30:00:00을 치고 떠남
    -> 두 번 모두 친 값 그대로, 안내 없음, 오류 없음
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]

    for text in ("00:20:00:00", "00:30:00:00"):
        type_into(row.endEdit, text)
        leave(row.endEdit)
        _pump()
        assert row.endEdit.text() == text
        assert notice_shown(row) == "" and error_shown(row) == ""
    assert dialog.viewModel().clampedRow() is None


def test_a_value_set_to_the_field_maximum_that_is_still_past_the_end_goes_on_to_the_end(
    qtbot, tmp_path, basis
) -> None:
    """끝의 프레임이 프레임률 이상이면 최대값으로 맞추고, 그 결과가 영상 끝을 넘으면 이어서 영상 끝으로 맞추며 안내는 하나여야 한다.

    60fps · 1800.5초(끝 타임코드 00:30:00:30). 끝에 00:30:00:45를 치고 떠남 → 00:30:00:75를 치고 떠남
    -> 45: 끝 == "00:30:00:30", 맞춘 안내(영상 끝)
    -> 75: 최대값 59로 맞춘 "00:30:00:59"가 영상 끝을 넘어 끝 == "00:30:00:30", 안내는 영상 끝으로
       맞췄다는 것 하나, 오류 없음 · 칸 강조 없음
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis, duration=1800.5)
    row = dialog._rows[0]
    assert dialog.viewModel().endTimecodeText() == "00:30:00:30", "전제: 끝 타임코드"

    type_into(row.endEdit, "00:30:00:45")
    leave(row.endEdit)
    _pump()
    set_to_end = (row.endEdit.text(), notice_shown(row))
    type_into(row.endEdit, "00:30:00:75")
    leave(row.endEdit)
    _pump()

    assert set_to_end == ("00:30:00:30", SET_TO_END.format("00:30:00:30"))
    assert row.endEdit.text() == "00:30:00:30"
    assert notice_shown(row) == SET_TO_END.format("00:30:00:30")
    assert (error_shown(row), flagged_fields(row)) == ("", set())


@pytest.mark.parametrize(
    ("end", "message"),
    [
        ("", "Start must be before end"),  # 빈 끝 = 영상 끝 — 시작이 그 뒤다
        (
            "01:00:00:00",
            "Selection is outside the video",
        ),  # 끝도 넘었다 — 맞춰도 한 프레임이 안 남는다
    ],
)
def test_a_start_at_or_past_the_end_of_the_video_stays_an_error(
    qtbot, tmp_path, basis, end, message
) -> None:
    """시작이 영상 끝 이상이면 맞추지 않고 오류로 둬야 한다 — 끝을 넘은 끝이 함께 있어도.

    30분 영상. 시작 00:40:00:00, 끝은 빈 칸 / 01:00:00:00, 둘 다 떠남
    -> 시작 · 끝 모두 친 값 그대로, 오류 == message, 맞춘 안내 없음, 확인 꺼짐
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]

    type_into(row.startEdit, "00:40:00:00")
    leave(row.startEdit)
    if end:
        type_into(row.endEdit, end)
        leave(row.endEdit)
    _pump()

    assert (row.startEdit.text(), row.endEdit.text()) == ("00:40:00:00", end)
    assert error_shown(row) == message
    assert notice_shown(row) == ""
    assert not dialog.okButton.isEnabled()


def test_an_error_caused_by_setting_the_end_is_shown_instead_of_the_notice(
    qtbot, tmp_path, basis
) -> None:
    """끝을 맞춘 뒤 생긴 중복은 오류이고, 안내 줄에는 맞춘 안내가 아니라 오류가 보여야 한다.

    30분 영상. 행 A: 10분~(빈 끝 = 영상 끝). 행 B: 시작 10분, 끝에 01:00:00:00을 치고 떠남
    -> B의 끝 == "00:30:00:00", 두 행 모두 "Duplicate selection", B에 맞춘 안내는 보이지 않는다
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis, rows=2)
    first, second = dialog._rows
    for row in (first, second):
        type_into(row.startEdit, "00:10:00:00")
        leave(row.startEdit)

    type_into(second.endEdit, "01:00:00:00")
    leave(second.endEdit)
    _pump()

    assert second.endEdit.text() == "00:30:00:00"
    assert dialog.viewModel().clampedRow() == 1, "전제: 뷰모델은 그 행을 맞췄다"
    assert [error_shown(row) for row in (first, second)] == ["Duplicate selection"] * 2
    assert notice_shown(second) == ""


def test_moving_a_row_settles_the_field_being_typed_before_it_moves_the_row(
    qtbot, tmp_path, basis
) -> None:
    """끝 칸을 치는 중 영상 끝을 넘은 채 그 칸에서 Alt+↓를 눌러도, 그 칸을 끝으로 맞춘 뒤 행을 옮겨야 한다.

    30분 영상 · 행 A(10분~) · B(20분~25분). A의 끝 시분초 칸에 010000을 친 채 그 칸에서 Alt+↓(#586 —
    ▼를 대신한다)
    -> 행 B · A, A의 끝 == "00:30:00:00", 오류 없음
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis, rows=2)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:20:00:00", "00:25:00:00")])
    first = dialog._rows[0]
    first.endEdit.clockEdit.setFocus()
    QTest.keyClicks(first.endEdit.clockEdit, "010000")
    _pump()

    alt_move(first.endEdit.clockEdit, Qt.Key.Key_Down)
    _pump()

    assert dialog.viewModel().rows == [
        ["00:20:00:00", "00:25:00:00"],
        ["00:10:00:00", "00:30:00:00"],
    ]
    assert [error_shown(row) for row in dialog._rows] == ["", ""]


def test_deleting_another_row_settles_the_field_being_typed_before_it_removes_the_row(
    qtbot: QtBot, tmp_path: Path, basis: type
) -> None:
    """끝 칸을 치는 중 영상 끝을 넘은 채 다른 행의 ✕를 눌러도, 그 칸을 끝으로 맞춘 뒤 행을 지워야 한다.

    30분 영상 · 행 A(10분~) · B(20분~25분). A의 끝 시분초 칸에 010000을 친 채 B의 ✕
    -> 행 A 하나, A의 끝 == "00:30:00:00", 오류 없음
    """
    _win, _item, dialog = half_hour_editor(qtbot, tmp_path, basis, rows=2)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:20:00:00", "00:25:00:00")])
    first, second = dialog._rows
    first.endEdit.clockEdit.setFocus()
    QTest.keyClicks(first.endEdit.clockEdit, "010000")
    _pump()
    assert first.endEdit.clockEdit.hasFocus(), "전제: 끝 칸을 치는 중"
    assert second.deleteButton.focusPolicy() == Qt.FocusPolicy.TabFocus, (
        "전제: ✕는 눌러도 초점을 가져가지 않는다"
    )

    second.deleteButton.click()
    _pump()

    assert dialog.viewModel().rows == [["00:10:00:00", "00:30:00:00"]]
    assert [error_shown(row) for row in dialog._rows] == [""]


def test_an_end_set_to_the_end_reopens_empty_and_follows_a_new_resolution_without_a_notice(
    qtbot, tmp_path, basis
) -> None:
    """맞춘 끝은 영상 끝으로 저장돼, 다시 열면 끝 칸이 비고 해상도를 바꾸면 새 끝을 따라가야 한다.

    1080p 30분(60fps)에서 시작 10분 · 끝 01:00:00:00을 떠나 맞추고 확인 → 다시 엶 → 닫고
    480p(30fps · 1900초)를 고름 → 다시 엶
    -> 다시 연 창: 행 ("00:10:00:00", ""), 맞춘 안내 없음
    -> 해상도 변경 뒤: selections == ((600, 1900),), 다시 연 창에 맞춘 안내 없음
    """
    basis.by_resolution[480] = (Fraction(30), 1900.0)
    win, item, dialog = half_hour_editor(qtbot, tmp_path, basis)
    row = dialog._rows[0]
    type_into(row.startEdit, "00:10:00:00")
    leave(row.startEdit)
    type_into(row.endEdit, "01:00:00:00")
    leave(row.endEdit)
    press_ok(dialog)
    assert item.selections == (TimeRange(600.0, HALF_HOUR),), "전제: 영상 끝으로 저장됐다"

    dialog = open_editor(qtbot, win, item)
    reopened = (texts(dialog), [notice_shown(r) for r in dialog._rows])
    press_cancel(dialog)
    _pick(win, item, 480)
    settle(qtbot, win)
    dialog = open_editor(qtbot, win, item)

    assert reopened == ([("00:10:00:00", "")], [""])
    assert item.selections == (TimeRange(600.0, 1900.0),)
    assert [notice_shown(r) for r in dialog._rows] == [""]
    assert dialog.viewModel().clampedRow() is None


def test_nothing_is_set_before_the_end_of_the_video_is_known(qtbot, tmp_path, basis) -> None:
    """영상의 끝을 모르는 동안(조회 중)에는 끝을 맞추지 않아야 한다.

    조회를 붙잡아 둔 편집 창의 뷰모델에 끝 칸의 값을 맞추라고 직접 청함 -> False, 맞춘 행 없음
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    basis.gate.clear()
    ask_section_editor(win, item)
    viewmodel = win._sectionDialog.viewModel()
    try:
        assert viewmodel.state == "loading", "전제: 조회 중이다"
        assert viewmodel.settle(0, 1) is False
        assert viewmodel.clampedRow() is None
    finally:
        basis.gate.set()


def test_a_saved_end_past_the_video_opens_as_an_error_on_the_end_and_is_set_when_the_field_is_left(
    qtbot, tmp_path, basis
) -> None:
    """카드에 있던 끝이 영상 끝을 넘으면 열 때는 끝 칸만 칠한 오류이고, 그 칸을 떠나면 끝으로 맞춰야 한다.

    60fps · 3600초. 카드의 selections = ((600, 3700),) — 끝이 영상 끝을 넘는다(시작은 안이다)
    -> 열면: 끝 "01:01:40:00", 오류 "Selection is outside the video", 끝의 두 칸만 강조, 확인 꺼짐
    -> 끝 칸의 편집을 끝내면: 끝 == "01:00:00:00", 오류 없음, 맞춘 안내, 확인 켜짐
    """
    item = _make_item(str(tmp_path))
    item.selections = (TimeRange(600.0, 3700.0),)
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    row = dialog._rows[0]

    opened = (
        row.endEdit.text(),
        error_shown(row),
        flagged_fields(row),
        dialog.okButton.isEnabled(),
    )
    leave(row.endEdit)
    _pump()

    assert opened == (
        "01:01:40:00",
        "Selection is outside the video",
        {"end clock", "end frame"},
        False,
    )
    assert row.endEdit.text() == "01:00:00:00"
    assert error_shown(row) == "" and notice_shown(row) == SET_TO_END.format("01:00:00:00")
    assert dialog.okButton.isEnabled()


# ================================================================ 툴팁은 손잡이 · ✕ · 길이 · 합계에만 (#586)


def test_only_handles_x_buttons_lengths_and_the_sum_have_tooltips(
    qtbot: QtBot, tmp_path: Path, basis: type
) -> None:
    """준비된 창에서 툴팁이 있는 위젯은 행의 손잡이 · ✕ · 길이와 합계뿐이어야 한다 — 말줄임으로 잘린 글의 전문 툴팁은 뺀다.

    60fps · 3600초, 두 행(10분~20분 / 30분~31분), 기본 크기
    -> 툴팁이 빈 글이 아닌 보이는 위젯(잘린 말줄임 라벨의 전문 툴팁 제외) == 행마다 손잡이 · ✕ · 길이, 합계(7개)
    -> 손잡이 "Reorder · Alt+↑↓"(macOS "Reorder · ⌥↑↓"), ✕ "Delete section",
       길이 "00:10:00.000" · "00:01:00.000", 합계 "00:11:00.000"(밀리초 표기 — 오너 2026-11-13, #586)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:30:00:00", "00:31:00:00")])
    _pump()
    keys = "⌥↑↓" if sys.platform == "darwin" else "Alt+↑↓"

    def elided_tip(widget: QWidget) -> bool:
        """말줄임 라벨이 잘려 전문을 툴팁으로 단 것인지 — 글꼴이 넓으면 생긴다(설계 §12.1 허용)."""
        return (
            isinstance(widget, ElidingLabel)
            and widget.isElided()
            and widget.toolTip() == widget.text()
        )

    with_tips = {
        widget
        for widget in dialog.findChildren(QWidget)
        if widget.isVisible() and widget.toolTip() and not elided_tip(widget)
    }

    expected = {row.handle for row in dialog._rows} | {row.deleteButton for row in dialog._rows}
    expected |= {row.infoLabel for row in dialog._rows} | {dialog.sumLabel}
    assert with_tips == expected
    assert [row.handle.toolTip() for row in dialog._rows] == [f"Reorder · {keys}"] * 2
    assert [row.deleteButton.toolTip() for row in dialog._rows] == ["Delete section"] * 2
    assert [row.infoLabel.toolTip() for row in dialog._rows] == ["00:10:00.000", "00:01:00.000"]
    assert dialog.sumLabel.toolTip() == "00:11:00.000"


def test_the_input_hint_is_a_dim_text_under_the_list(
    qtbot: QtBot, tmp_path: Path, basis: type
) -> None:
    """시각 입력법 · 최대 개수는 목록 아래, 버튼 위의 흐린 글이어야 한다.

    60fps · 3600초, 행 하나
    -> 안내 == "Digits fill from the right · '.' goes to the frame field · empty = start/end of the video · up to 20 sections"
    -> 안내의 위쪽 >= 목록의 아래쪽, 안내의 아래쪽 <= 버튼 상자의 위쪽, 높이 >= 그 폭에서 글이 드는 높이
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    hint = dialog.hintLabel

    assert hint.isVisible()
    assert hint.text() == (
        "Digits fill from the right · '.' goes to the frame field · "
        "empty = start/end of the video · up to 20 sections"
    )
    assert hint.geometry().top() >= dialog.scrollArea.geometry().bottom()
    assert hint.geometry().bottom() <= dialog.buttonBox.geometry().top()
    assert hint.height() >= hint.heightForWidth(hint.width()), "글이 다 들어간다"


def test_the_input_hint_is_hidden_while_the_lookup_runs(qtbot, tmp_path, basis) -> None:
    """조회 중에는 입력법 안내가 보이지 않아야 한다.

    조회를 붙잡아 둔 창 -> 안내 숨김, 글 ""
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    basis.gate.clear()
    ask_section_editor(win, item)
    dialog = win._sectionDialog
    try:
        assert not dialog.hintLabel.isVisible() and dialog.hintLabel.text() == ""
    finally:
        basis.gate.set()


# ================================================================ 구간 길이의 합이 영상보다 길면 알린다 (#309)

TOTAL_HEAD = "Sections add up to more than the video"  # 알림의 첫 문장 — 무슨 일인지
TOTAL_NUMBERS = "Sections {0} · Video {1}"  # 알림의 둘째 문장 — 합과 영상 길이
# 알림 전체 — 두 문장을 " · "로 이은 글(한 줄일 때 보이는 글 · 툴팁)
TOTAL_OVER = TOTAL_HEAD + " · " + TOTAL_NUMBERS


def total_shown(dialog) -> str:
    """버튼 줄 왼쪽에 지금 보이는 합 알림. 없으면 빈 문자열."""
    return dialog.totalLabel.text() if dialog.totalLabel.isVisible() else ""


def test_total_longer_than_the_video_is_noted_and_does_not_block_ok(qtbot, tmp_path, basis) -> None:
    """구간 길이의 합이 영상 길이보다 길면 버튼 줄 왼쪽에 알림이 보이고, 확인은 켜져 있어야 한다.

    60fps · 3600초. 세 행: 처음~10분 / 4분~끝 / 1분~끝(빈 끝 = 3600초)
    -> 합 = 10분 + 56분 + 59분 = 02:05:00:00 > 영상 01:00:00:00
    -> 알림 == "Sections add up to more than the video · Sections 02:05:00:00 · Video 01:00:00:00", 오류 없음, 확인 켜짐
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(
        dialog,
        [("", "00:10:00:00"), ("00:04:00:00", ""), ("00:01:00:00", "")],
    )
    _pump()

    assert total_shown(dialog) == TOTAL_OVER.format("02:05:00:00", "01:00:00:00")
    # 뷰모델이 주는 전체 글도 같은 글이다 — 두 문장을 같은 글자로 잇는다
    assert dialog.viewModel().totalNoticeText() == total_shown(dialog)
    assert [error_shown(row) for row in dialog._rows] == ["", "", ""]
    assert dialog.okButton.isEnabled()


@pytest.mark.parametrize(
    ("second_start", "shown_text"),
    [
        # 처음~30분(108000프레임) + 그 시각~끝(216000프레임째)
        ("00:30:00:00", ""),  # 108000 + 108000 = 216000 == 영상의 프레임 수 — 같으면 알리지 않는다
        # 108000 + 108001 = 216001프레임 = 01:00:00:01
        ("00:29:59:59", TOTAL_OVER.format("01:00:00:01", "01:00:00:00")),
    ],
    ids=["합이 영상과 같다", "합이 한 프레임 길다"],
)
def test_total_is_noted_only_when_it_is_longer_than_the_video(
    qtbot, tmp_path, basis, second_start, shown_text
) -> None:
    """구간 길이의 합이 영상 길이와 같거나 짧으면 알림이 없고, 한 프레임이라도 길면 보여야 한다.

    60fps · 3600초(216000프레임). 행 처음~00:30:00:00, 행 second_start~끝 -> 알림 == shown_text
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("", "00:30:00:00"), (second_start, "")])
    _pump()

    assert total_shown(dialog) == shown_text


def test_an_empty_row_is_left_out_of_the_total_and_an_empty_end_counts_to_the_end(
    qtbot, tmp_path, basis
) -> None:
    """완전히 빈 행은 합에 들지 않고, 빈 끝은 영상 끝까지로 세야 한다.

    60fps · 3600초
    행 처음~00:59:00:00 과 완전히 빈 행 -> 알림 없음(빈 행을 영상 전체로 세면 넘는다)
    그 빈 행의 시작에 00:50:00:00을 넣음(끝은 빈 채 — 영상 끝) -> 59분 + 10분 = 01:09:00:00
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("", "00:59:00:00"), ("", "")])
    _pump()
    with_blank_row = (total_shown(dialog), notes(dialog))
    type_into(dialog._rows[1].startEdit, "00:50:00:00")
    leave(dialog._rows[1].startEdit)
    _pump()

    assert with_blank_row == ("", ["", IGNORED])
    assert total_shown(dialog) == TOTAL_OVER.format("01:09:00:00", "01:00:00:00")


def test_the_total_note_coming_and_going_moves_neither_the_rows_nor_the_buttons(
    qtbot, tmp_path, basis
) -> None:
    """합 알림이 생기고 사라져도 행 영역과 취소 · 확인 버튼의 자리가 그대로여야 한다.

    60fps · 3600초. 두 행(알림 없음) → 둘째 행의 시작을 당겨 합이 넘게 함(알림) → 되돌림(알림 없음)
    -> 세 시점의 (행 영역의 자리, 취소 버튼의 자리, 확인 버튼의 자리)가 모두 같다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    def places() -> tuple[QRect, QRect, QRect]:
        return (
            dialog.scrollArea.geometry(),
            dialog.cancelButton.geometry(),
            dialog.okButton.geometry(),
        )

    set_rows(dialog, [("", "00:30:00:00"), ("00:40:00:00", "")])
    _pump()
    quiet = (total_shown(dialog), places())
    type_into(dialog._rows[1].startEdit, "00:10:00:00")
    leave(dialog._rows[1].startEdit)
    _pump()
    noted = (bool(total_shown(dialog)), places())
    type_into(dialog._rows[1].startEdit, "00:40:00:00")
    leave(dialog._rows[1].startEdit)
    _pump()

    assert quiet[0] == "" and noted[0] is True and total_shown(dialog) == ""
    assert noted[1] == quiet[1] and places() == quiet[1]


def test_no_total_is_noted_before_the_length_of_the_video_is_known(qtbot, tmp_path, basis) -> None:
    """영상 길이를 모르는 동안(조회 중)에는 합 알림이 없어야 한다.

    조회를 붙잡아 둔 편집 창 -> 뷰모델의 합 알림 == "", 창의 합 알림 없음
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    basis.gate.clear()
    ask_section_editor(win, item)
    dialog = win._sectionDialog
    try:
        assert dialog.viewModel().state == "loading", "전제: 조회 중이다"
        assert dialog.viewModel().totalNoticeText() == ""
        assert total_shown(dialog) == ""
    finally:
        basis.gate.set()


# ================================================================ 가장 좁은 창에서도 행이 다 보인다 (#309)


@pytest.mark.parametrize("row_count", [3, 20], ids=["스크롤 없음", "스크롤 있음"])
def test_rows_fit_inside_the_dialog_at_its_narrowest(qtbot, tmp_path, basis, row_count) -> None:
    """편집 창을 가장 좁게 줄여도 각 행의 ✕ 버튼이 스크롤 영역의 보이는 부분 안에 있어야 한다.

    행 row_count개, 머리줄 · 버튼 줄의 글을 한 글자로 줄여 행보다 좁게 둠,
    창의 폭을 1로 요청(창의 최소 폭으로 맞춰진다), 높이 300
    -> 행마다 ✕ 버튼의 오른쪽 끝 <= 보이는 부분의 오른쪽 끝, ✕ 버튼의 폭 == 넓은 창(1200)에서의 폭
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("", "")] * row_count)
    # 글이 긴 언어에서는 머리줄이 행보다 넓어 창의 최소 폭을 대신 정한다 — 그 줄들을 좁혀 둔다
    dialog.headerLabel.setText("")
    for button in (dialog.addButton, dialog.cancelButton, dialog.okButton):
        button.setText("+")
    _pump()
    layout = dialog.layout()
    lines = [layout.itemAt(at) for at in range(layout.count())]
    others = max(
        line.minimumSize().width() for line in lines if line.widget() is not dialog.scrollArea
    )
    assert others < dialog._rows[0].minimumSizeHint().width(), "전제: 다른 줄이 행보다 좁다"
    resize_synced(dialog, 1200, 300)
    _pump()
    wide = [row.deleteButton.width() for row in dialog._rows]

    resize_synced(dialog, 1, 300)
    _pump()

    viewport = dialog.scrollArea.viewport()
    assert dialog.width() == dialog.minimumSizeHint().width()  # 요청한 1이 아니라 최소 폭이다
    assert dialog._rows[0].deleteButton.isVisible()
    for index, row in enumerate(dialog._rows):
        button = row.deleteButton
        right = button.mapTo(viewport, button.rect().topRight()).x()
        assert right <= viewport.rect().right(), f"{index + 1}행의 ✕가 잘린다"
        assert button.width() == wide[index]


def _set_notice_width(dialog, target: int) -> None:
    """합 알림 라벨의 폭이 target(px)이 되도록 창의 폭을 바꾼다 — target은 글꼴에서 유도한 값이다.

    알림 라벨은 버튼 줄의 남는 자리를 받으므로 창의 폭을 바꾼 만큼 달라진다. 바꾼 뒤 라벨의
    실제 폭을 확인한다(창의 최소 폭에 걸리면 이 폭에서는 아무것도 재지 않는다).
    """
    label = dialog.totalLabel
    resize_synced(dialog, dialog.width() - (label.width() - target), 300)
    _pump()
    assert label.width() == target, (
        f"알림 라벨 {label.width()}px — 요청 {target}px "
        f"(창의 최소 폭 {dialog.minimumSizeHint().width()}px)"
    )


def _notice_width(dialog, text: str) -> int:
    """그 글을 알림 라벨의 글꼴로 한 줄에 적는 폭(px)."""
    return QFontMetrics(dialog.totalLabel.font()).horizontalAdvance(text)


def test_total_notice_too_wide_for_one_line_is_split_into_its_two_sentences(
    qtbot, tmp_path, basis
) -> None:
    """합 알림이 한 줄에 안 들어가면 말줄임하지 않고 두 문장을 한 줄씩 보여야 한다.

    60fps · 3600초. 세 행: 처음~10분 / 4분~끝 / 1분~끝. 알림 라벨의 폭을 전체 글의 한 줄 폭으로
    맞춘 뒤 1px 줄임
    -> 한 줄 폭일 때: 보이는 글 == 두 문장을 " · "로 이은 한 줄
    -> 1px 줄인 뒤: 보이는 글 == 첫 문장 + 줄바꿈 + 둘째 문장("…" 없음), 툴팁 없음(#626)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("", "00:10:00:00"), ("00:04:00:00", ""), ("00:01:00:00", "")])
    numbers = TOTAL_NUMBERS.format("02:05:00:00", "01:00:00:00")
    whole = TOTAL_HEAD + " · " + numbers
    _set_notice_width(dialog, _notice_width(dialog, whole))
    fitting = shown(dialog.totalLabel)

    _set_notice_width(dialog, _notice_width(dialog, whole) - 1)

    assert fitting == whole
    assert shown(dialog.totalLabel) == TOTAL_HEAD + "\n" + numbers
    assert dialog.totalLabel.toolTip() == ""


def test_total_notice_that_fits_on_one_line_has_no_tooltip(qtbot, tmp_path, basis) -> None:
    """합 알림이 한 줄에 다 들어가면 툴팁이 없어야 한다.

    60fps · 3600초. 세 행: 처음~10분 / 4분~끝 / 1분~끝. 알림 라벨 폭 = 전체 글의 한 줄 폭
    -> 보이는 글 == 전체 글, 툴팁 == ""
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("", "00:10:00:00"), ("00:04:00:00", ""), ("00:01:00:00", "")])
    whole = TOTAL_OVER.format("02:05:00:00", "01:00:00:00")

    _set_notice_width(dialog, _notice_width(dialog, whole))

    assert dialog.totalLabel.isVisible()
    assert shown(dialog.totalLabel) == whole
    assert dialog.totalLabel.toolTip() == ""


def test_total_notice_label_tooltip_follows_whether_it_is_cut(qtbot, tmp_path, basis) -> None:
    """구간 창의 합 알림 라벨은 다 보이지 않을 때만 전체 글을 툴팁으로 달아야 한다.

    60fps · 3600초. 세 행: 처음~10분 / 4분~끝 / 1분~끝. 알림 라벨에 둘째 문장을 지금 라벨
    폭보다 넓게 넣고(창의 최소 폭 때문에 실제 알림으로는 잘리는 폭이 나오지 않는다), 창을 그
    전체 글의 한 줄 폭까지 넓힘
    -> 넣었을 때 보이는 글에 "…", 툴팁 == 두 문장을 " · "로 이은 글
    -> 넓힌 뒤 보이는 글 == 전체 글, 툴팁 == ""
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("", "00:10:00:00"), ("00:04:00:00", ""), ("00:01:00:00", "")])
    label = dialog.totalLabel
    numbers = TOTAL_NUMBERS.format("02:05:00:00", "01:00:00:00")
    tail = " · ".join([numbers] * 3)  # 둘째 문장을 세 번 이어 라벨 폭보다 넓게
    whole = TOTAL_HEAD + " · " + tail
    assert _notice_width(dialog, tail) > label.width()  # 전제: 둘째 문장이 라벨보다 넓다
    label.setLines(TOTAL_HEAD, tail)
    _pump()
    cut_shown, cut_tip = shown(label), label.toolTip()

    _set_notice_width(dialog, _notice_width(dialog, whole))

    assert "…" in cut_shown
    assert cut_tip == whole
    assert label.isVisible()
    assert shown(label) == whole
    assert label.toolTip() == ""


def test_buttons_stay_where_they_are_when_the_total_notice_takes_two_lines(
    qtbot, tmp_path, basis
) -> None:
    """합 알림이 두 줄이 되어도 버튼 줄과 행 영역의 자리 · 높이가 그대로여야 한다.

    60fps · 3600초, 같은 창 폭(알림이 두 줄이 되는 폭)에서
    겹치는 세 행(알림 두 줄) -> 겹치지 않는 세 행(알림 없음)
    -> 확인 · 취소 버튼의 위치와 크기, 행 영역(스크롤 영역)의 위치와 크기가 같다
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("", "00:10:00:00"), ("00:04:00:00", ""), ("00:01:00:00", "")])
    whole = TOTAL_OVER.format("02:05:00:00", "01:00:00:00")
    _set_notice_width(dialog, _notice_width(dialog, whole) - 1)
    assert "\n" in shown(dialog.totalLabel)  # 전제: 이 폭에서 알림은 두 줄이다
    parts = (dialog.okButton, dialog.cancelButton, dialog.scrollArea)
    with_notice = [part.geometry() for part in parts]

    set_rows(dialog, [("", "00:10:00:00"), ("00:20:00:00", "00:30:00:00"), ("00:40:00:00", "")])
    _pump()

    assert total_shown(dialog) == ""  # 전제: 알림이 사라졌다
    assert [part.geometry() for part in parts] == with_notice


# ================================================================ 합 알림은 오류가 없는 행만 더한다 (#309)


def test_duplicate_rows_are_left_out_of_the_total(qtbot, tmp_path, basis) -> None:
    """같은 구간을 두 행에 넣어 중복 오류가 나면, 그 행들은 합에 들지 않아 합 알림이 없어야 한다.

    60fps · 3600초. 두 행 모두 00:10:00:00~00:50:00:00(40분씩 — 더하면 80분으로 영상보다 길다)
    -> 두 행 모두 "Duplicate selection", 합 알림 없음
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("00:10:00:00", "00:50:00:00"), ("00:10:00:00", "00:50:00:00")])
    _pump()

    assert [error_shown(row) for row in dialog._rows] == ["Duplicate selection"] * 2
    assert total_shown(dialog) == ""


def test_a_row_outside_the_video_is_left_out_of_the_total(qtbot, tmp_path, basis) -> None:
    """영상 밖이라 오류인 행은 합에 들지 않아야 한다.

    60fps · 3600초. 행 처음~00:55:00:00(55분), 행 01:10:00:00~01:20:00:00(영상 밖 — 10분)
    -> 둘째 행 "Selection is outside the video", 합 알림 없음(둘째 행을 더하면 65분으로 알림이 뜬다)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("", "00:55:00:00"), ("01:10:00:00", "01:20:00:00")])
    _pump()

    assert error_shown(dialog._rows[1]) == "Selection is outside the video"
    assert dialog.viewModel().lengthText(1) == ""  # 행의 길이 표시도 이 행을 세지 않는다
    assert total_shown(dialog) == ""


def test_overlapping_rows_without_errors_both_count_in_the_total(qtbot, tmp_path, basis) -> None:
    """겹치지만 오류가 아닌 두 행은 둘 다 합에 들어야 한다.

    60fps · 3600초. 행 처음~00:40:00:00(40분), 행 00:20:00:00~끝(40분) — 20분이 겹친다
    -> 오류 없음, 알림 == "Sections add up to more than the video · Sections 01:20:00:00 · Video 01:00:00:00"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("", "00:40:00:00"), ("00:20:00:00", "")])
    _pump()

    assert [error_shown(row) for row in dialog._rows] == ["", ""]
    assert total_shown(dialog) == TOTAL_OVER.format("01:20:00:00", "01:00:00:00")


# ================================================================ 구간 길이의 합을 「+ 구간 추가」 오른쪽에 적는다 (#309 · #586)


def sum_shown(dialog) -> str:
    """「+ 구간 추가」 줄 오른쪽 끝에 지금 보이는 합계. 없으면 빈 문자열."""
    return dialog.sumLabel.text() if dialog.sumLabel.isVisible() else ""


def test_sum_of_the_row_lengths_is_shown_right_of_the_add_button(qtbot, tmp_path, basis) -> None:
    """편집 창은 목록 아래 「+ 구간 추가」 오른쪽에 행 길이의 합을 행 길이와 같은 표기로 적어야 한다.

    60fps · 3600초. 두 행: 00:10:00:00~00:20:00:30(10분 30프레임) / 00:30:00:00~00:31:00:00(1분)
    -> 행 길이 == ["00:10:00:30", "00:01:00:00"], 합계 == "Total 00:11:00:30"
    -> 「+ 구간 추가」가 목록 아래 왼쪽, 합계가 그 오른쪽 · 같은 줄, 둘 다 버튼 상자 위 (#586)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(dialog, [("00:10:00:00", "00:20:00:30"), ("00:30:00:00", "00:31:00:00")])
    _pump()

    assert [row.infoLabel.text() for row in dialog._rows] == ["00:10:00:30", "00:01:00:00"]
    assert sum_shown(dialog) == "Total 00:11:00:30"
    label, add = dialog.sumLabel.geometry(), dialog.addButton.geometry()
    scroll, buttons = dialog.scrollArea.geometry(), dialog.buttonBox.geometry()
    assert add.top() >= scroll.bottom() and add.left() <= scroll.left() + 1
    assert add.right() < label.left()
    assert add.top() <= label.center().y() <= add.bottom()
    assert max(add.bottom(), label.bottom()) < buttons.top()


def test_sum_follows_every_change_of_the_rows(qtbot, tmp_path, basis) -> None:
    """칸의 값 · 구간 추가 · 삭제 · 순서 바꿈이 있을 때마다 합계가 바로 바뀌어야 한다.

    60fps · 3600초. 처음: 00:10:00:00~00:20:00:00(10분) / 00:30:00:00~00:31:00:00(1분) -> 11분
    -> 첫 행의 끝을 00:25:00:00으로(15분): "Total 00:16:00:00"
    -> 셋째 행 00:40:00:00~00:40:30:00(30초)을 더함: "Total 00:16:30:00"
    -> 첫 행을 아래로 옮김: 그대로 "Total 00:16:30:00"
    -> 맨 위 행(1분짜리)을 지움: "Total 00:15:30:00"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00"), ("00:30:00:00", "00:31:00:00")])
    _pump()
    seen = [sum_shown(dialog)]

    type_into(dialog._rows[0].endEdit, "00:25:00:00")
    leave(dialog._rows[0].endEdit)
    _pump()
    seen.append(sum_shown(dialog))
    set_rows(
        dialog,
        [
            ("00:10:00:00", "00:25:00:00"),
            ("00:30:00:00", "00:31:00:00"),
            ("00:40:00:00", "00:40:30:00"),
        ],
    )
    _pump()
    seen.append(sum_shown(dialog))
    drag_handle(dialog, 0, gap=2)  # 첫 행을 한 칸 아래로 — 손잡이 끌기(#586 — ▼를 대신한다)
    seen.append(sum_shown(dialog))
    dialog._rows[0].deleteButton.click()
    _pump()
    seen.append(sum_shown(dialog))

    assert seen == [
        "Total 00:11:00:00",
        "Total 00:16:00:00",
        "Total 00:16:30:00",
        "Total 00:16:30:00",
        "Total 00:15:30:00",
    ]


def test_sum_changes_while_a_value_is_being_typed(qtbot, tmp_path, basis) -> None:
    """칸을 떠나지 않아도 친 값이 합계에 바로 반영돼야 한다.

    60fps · 3600초. 행 00:10:00:00~00:20:00:00(10분). 끝 칸에 00:21:00:00을 치고 떠나지 않음
    -> 합계 == "Total 00:11:00:00"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])
    _pump()
    assert sum_shown(dialog) == "Total 00:10:00:00"

    type_into(dialog._rows[0].endEdit, "00:21:00:00")
    _pump()

    assert sum_shown(dialog) == "Total 00:11:00:00"


def test_rows_with_an_error_and_empty_rows_are_left_out_of_the_sum(qtbot, tmp_path, basis) -> None:
    """오류인 행과 완전히 빈 행은 합계에 들지 않아야 한다 — 길이가 적히는 행만 센다.

    60fps · 3600초. 네 행: 00:10:00:00~00:20:00:00(10분) / 00:30:00:00~00:25:00:00(시작이 끝보다
    늦다) / 01:10:00:00~01:20:00:00(영상 밖) / 완전히 빈 행
    -> 행 길이 == ["00:10:00:00", "", "", ""], 합계 == "Total 00:10:00:00"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(
        dialog,
        [
            ("00:10:00:00", "00:20:00:00"),
            ("00:30:00:00", "00:25:00:00"),
            ("01:10:00:00", "01:20:00:00"),
            ("", ""),
        ],
    )
    _pump()

    assert [error_shown(row) != "" for row in dialog._rows] == [False, True, True, False]
    assert [row.infoLabel.text() for row in dialog._rows] == ["00:10:00:00", "", "", ""]
    assert sum_shown(dialog) == "Total 00:10:00:00"


def test_sum_is_added_in_frames_not_in_rounded_row_lengths(qtbot, tmp_path, basis) -> None:
    """합계는 프레임으로 더한 값이어야 한다 — 행마다 밀리초로 반올림한 길이를 더한 값이 아니다.

    60fps · 3600초. 한 프레임짜리 행 셋(00:00:01:00~00:00:01:01 등)
    -> 행 길이 == "00:00:00:01" 셋, 행 길이 툴팁 == "00:00:00.017" 셋
    -> 합계 == "Total 00:00:00:03", 합계 툴팁 == "00:00:00.050" (3프레임 = 0.05초. 0.017을 세 번 더하면 0.051이다)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)

    set_rows(
        dialog,
        [
            ("00:00:01:00", "00:00:01:01"),
            ("00:00:02:00", "00:00:02:01"),
            ("00:00:03:00", "00:00:03:01"),
        ],
    )
    _pump()

    assert [row.infoLabel.text() for row in dialog._rows] == ["00:00:00:01"] * 3
    assert [row.infoLabel.toolTip() for row in dialog._rows] == ["00:00:00.017"] * 3
    assert sum_shown(dialog) == "Total 00:00:00:03"
    assert dialog.sumLabel.toolTip() == "00:00:00.050"


def test_sum_gives_way_to_the_notice_that_already_carries_it(qtbot, tmp_path, basis) -> None:
    """합이 영상보다 길어 알림이 뜨면 합계 글은 숨고 알림이 그 합을 적어야 한다.

    60fps · 3600초. 행 처음~00:40:00:00, 행 00:20:00:00~끝 (합 80분 > 60분)
    -> 합계 없음, 알림 == "Sections add up to more than the video · Sections 01:20:00:00 · Video 01:00:00:00"
    -> 둘째 행의 시작을 00:50:00:00으로(합 50분): 알림 없음, 합계 == "Total 00:50:00:00"
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("", "00:40:00:00"), ("00:20:00:00", "")])
    _pump()
    over = (sum_shown(dialog), total_shown(dialog))

    type_into(dialog._rows[1].startEdit, "00:50:00:00")
    leave(dialog._rows[1].startEdit)
    _pump()

    assert over == ("", TOTAL_OVER.format("01:20:00:00", "01:00:00:00"))
    assert (sum_shown(dialog), total_shown(dialog)) == ("Total 00:50:00:00", "")


def test_sum_is_not_shown_until_the_lookup_ends(qtbot, tmp_path, basis) -> None:
    """조회가 끝나기 전에는 합계를 적지 않아야 하고, 끝나면 적어야 한다.

    조회를 막아 둔 채 편집 창을 엶 -> 합계 없음
    조회를 풂 -> 행 길이 == "01:00:00:00"(하나뿐인 빈 행은 처음~끝이다), 합계 == "Total 01:00:00:00"
    """
    basis.gate.clear()
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    ask_section_editor(win, item)
    dialog = win._sectionDialog
    _pump()
    before = sum_shown(dialog)

    basis.gate.set()
    qtbot.waitUntil(lambda: dialog.viewModel().state != "loading", timeout=3000)
    _pump()

    assert before == ""
    assert dialog._rows[0].infoLabel.text() == "01:00:00:00"
    assert sum_shown(dialog) == "Total 01:00:00:00"


def test_dialog_at_its_narrowest_keeps_the_sum_and_both_buttons_inside(
    qtbot, tmp_path, basis
) -> None:
    """창을 가장 좁게 줄여도 합계 · 취소 · 확인이 창 안에 다 보여야 한다.

    60fps · 3600초, 행 00:10:00:00~00:20:00:00. 창 폭을 1로 청함(최소 폭으로 선다)
    -> 합계의 왼쪽 끝 >= 「+ 구간 추가」의 오른쪽, 합계의 폭 >= 그 글의 폭, 합계의 오른쪽 끝 <= 창의 폭,
       취소 · 확인이 창 안(#586 — 합계는 목록 아래 줄로 옮겼다)
    """
    item = _make_item(str(tmp_path))
    win = open_window(tmp_path, item)
    dialog = open_editor(qtbot, win, item)
    set_rows(dialog, [("00:10:00:00", "00:20:00:00")])

    resize_synced(dialog, 1, 300)
    _pump()

    label = dialog.sumLabel
    assert label.isVisible() and label.text() == "Total 00:10:00:00"
    assert label.geometry().left() > dialog.addButton.geometry().right()
    assert label.width() >= label.fontMetrics().horizontalAdvance(label.text())
    assert label.geometry().right() <= dialog.width()
    for button in (dialog.cancelButton, dialog.okButton):
        corner = button.mapTo(dialog, button.rect().bottomRight())
        assert button.mapTo(dialog, QPoint(0, 0)).x() >= 0 and corner.x() <= dialog.width()
