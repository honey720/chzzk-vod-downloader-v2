"""창 빠른 좁힘 고침 후보 시험(`resize_trial`) — 환경 변수가 없으면 아무것도 걸지 않음 · 켜면 걸림 (#783)."""

import ctypes
import json
import os
from collections.abc import Iterator

import pytest
from PySide6.QtCore import QByteArray
from PySide6.QtWidgets import QApplication, QWidget

from app.system import resize_trial
from app.system.resize_trial import (
    NO_COPY_VARIABLE,
    PAINT_NOW_VARIABLE,
    TRACE_VARIABLE,
    WM_NCCALCSIZE,
    WM_SIZE,
    WVR_VALIDRECTS,
    ResizeTrial,
    TrialSwitches,
    install_resize_trial,
    read_switches,
)
from app.system.window_resize import WM_EXITSIZEMOVE
from tests.app.gui.card_helpers import drop_new_top_levels, snapshot_top_levels, system_resize

ALL_VARIABLES = (PAINT_NOW_VARIABLE, NO_COPY_VARIABLE, TRACE_VARIABLE)


@pytest.fixture(autouse=True)
def _drop_windows(qapp) -> Iterator[None]:
    """이 파일의 테스트가 띄운 창을 테스트 끝에 파괴한다."""
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture
def no_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """시험 환경 변수를 모두 지운다 — 러너 환경에 남은 값이 테스트를 바꾸지 않게."""
    for name in ALL_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def _window() -> QWidget:
    window = QWidget()
    window.resize(400, 300)
    window.show()
    QApplication.processEvents()
    return window


def _calc_size_message(
    hwnd: int, client: tuple[int, int, int, int]
) -> tuple[resize_trial._Msg, resize_trial._NcCalcSizeParams]:
    """wParam이 참인 WM_NCCALCSIZE 메시지와 그 NCCALCSIZE_PARAMS를 만든다 — 옮길 영역은 옛 창 전체."""
    params = resize_trial._NcCalcSizeParams()
    params.rgrc[0] = resize_trial._Rect(100, 100, 900, 700)  # 새 창 사각형(기본 처리 전)
    params.rgrc[1] = resize_trial._Rect(100, 100, 1300, 900)  # 옛 창 사각형
    params.rgrc[2] = resize_trial._Rect(*client)  # 옛 클라이언트 사각형
    msg = resize_trial._Msg(hwnd, WM_NCCALCSIZE, 1, ctypes.addressof(params))
    return msg, params


def _fake_def_window_proc(calls: list[int]) -> resize_trial.DefWindowProc:
    """기본 처리 대역 — rgrc[0]을 새 클라이언트 사각형으로 바꾸고 0을 돌려준다."""

    def proc(hwnd: int, message: int, wparam: int, lparam: int) -> int:
        calls.append(message)
        params = resize_trial._NcCalcSizeParams.from_address(lparam)
        params.rgrc[0] = resize_trial._Rect(108, 131, 892, 692)
        return 0

    return proc


def _rect(rect: resize_trial._Rect) -> tuple[int, int, int, int]:
    return rect.left, rect.top, rect.right, rect.bottom


class TestSwitchesOff:
    """환경 변수가 없으면 지금 동작과 같다 — 아무것도 걸지 않는다."""

    def test_no_variables_read_as_all_off(self) -> None:
        """환경 변수가 없으면 세 스위치가 모두 꺼져야 한다.

        environ={} -> TrialSwitches(False, False, False)
        """
        assert read_switches({}) == TrialSwitches()
        assert not read_switches({}).anyOn()

    @pytest.mark.parametrize("value", ["0", "", "true", "yes", " 1"])
    def test_values_other_than_one_are_off(self, value: str) -> None:
        """환경 변수 값이 정확히 "1"이 아니면 꺼져야 한다.

        세 변수 = value -> anyOn False
        """
        assert not read_switches(dict.fromkeys(ALL_VARIABLES, value)).anyOn()

    def test_install_without_variables_returns_none_and_adds_nothing(
        self, qapp, no_switches: None, tmp_path
    ) -> None:
        """환경 변수가 없으면 install_resize_trial이 None을 돌려주고 창에 시험 객체가 없어야 한다.

        os.environ에 세 변수 없음 · native=True -> None · findChildren(ResizeTrial) == []
        """
        window = _window()
        trial = install_resize_trial(window, str(tmp_path), native=True)
        assert trial is None
        assert window.findChildren(ResizeTrial) == []

    def test_main_window_without_variables_has_no_trial(
        self, qapp, no_switches: None, tmp_path
    ) -> None:
        """환경 변수 없이 메인 창을 만들면 resizeTrial이 None이고 기록 파일이 없어야 한다.

        os.environ에 세 변수 없음 -> VodDownloader().resizeTrial is None · 시험 객체 0개 · 크기 변경 뒤 로그 폴더에 기록 파일 0개
        """
        from app.system import settings
        from app.views.mainWindow import VodDownloader

        window = VodDownloader()
        window.show()
        QApplication.processEvents()
        system_resize(window, window.width() - 40)
        assert window.resizeTrial is None
        assert window.findChildren(ResizeTrial) == []
        logs = settings.logs_dir()
        names = os.listdir(logs) if os.path.isdir(logs) else []
        assert [n for n in names if n.startswith(resize_trial.TRACE_FILE_PREFIX)] == []


class TestSwitchesOn:
    """켜면 그 스위치가 걸린다."""

    @pytest.mark.parametrize(
        ("variable", "expected"),
        [
            (PAINT_NOW_VARIABLE, TrialSwitches(paint_now=True)),
            (NO_COPY_VARIABLE, TrialSwitches(no_copy=True)),
            (TRACE_VARIABLE, TrialSwitches(trace=True)),
        ],
    )
    def test_each_variable_turns_on_only_its_switch(
        self, variable: str, expected: TrialSwitches
    ) -> None:
        """환경 변수 하나가 "1"이면 그 스위치만 켜져야 한다.

        {variable: "1"} -> expected
        """
        assert read_switches({variable: "1"}) == expected

    @pytest.mark.parametrize(
        ("variables", "filter_installed"),
        [
            ((PAINT_NOW_VARIABLE,), False),  # 후보 A는 창 메시지를 보지 않는다
            ((NO_COPY_VARIABLE,), True),
            ((TRACE_VARIABLE,), True),
            ((PAINT_NOW_VARIABLE, NO_COPY_VARIABLE), True),
        ],
    )
    def test_install_with_variables_attaches_trial_and_native_filter(
        self,
        qapp,
        no_switches: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
        variables: tuple[str, ...],
        filter_installed: bool,
    ) -> None:
        """환경 변수를 켜면 창에 시험 객체가 붙고, B · 기록이면 창 메시지 필터가 걸려야 한다.

        native=True · variables = "1" -> 시험 객체 1개 · nativeFilter 있음 = filter_installed
        """
        for name in variables:
            monkeypatch.setenv(name, "1")
        window = _window()
        trial = install_resize_trial(window, str(tmp_path), native=True)
        assert trial is not None
        assert window.findChildren(ResizeTrial) == [trial]
        assert (trial.nativeFilter() is not None) is filter_installed

    def test_no_copy_is_not_attached_without_window_messages(self, qapp, tmp_path) -> None:
        """Windows 창 메시지를 받지 않으면 후보 B를 켜도 창 메시지 필터가 걸리지 않아야 한다.

        native=False · NO_COPY=1 -> nativeFilter None
        """
        window = _window()
        trial = install_resize_trial(
            window, str(tmp_path), environ={NO_COPY_VARIABLE: "1"}, native=False
        )
        assert trial is not None
        assert trial.nativeFilter() is None

    def test_main_window_with_paint_now_repaints_after_system_resize(
        self, qapp, no_switches: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """후보 A를 켠 메인 창은 창 시스템 크기 변경 뒤 repaint를 불러야 한다.

        PAINT_NOW=1 · 창 시스템으로 폭 -40 -> repaint 1번 이상
        """
        from app.views.mainWindow import VodDownloader

        monkeypatch.setenv(PAINT_NOW_VARIABLE, "1")
        window = VodDownloader()
        window.show()
        QApplication.processEvents()
        assert window.resizeTrial is not None
        calls: list[int] = []
        monkeypatch.setattr(window, "repaint", lambda: calls.append(window.width()))
        system_resize(window, window.width() - 40)
        assert calls


class TestPaintNow:
    """후보 A — 창 시스템이 보낸 크기 변경 뒤에만 바로 칠한다."""

    @pytest.mark.parametrize(
        ("paint_now", "spontaneous", "expected"),
        [(True, True, 1), (True, False, 0), (False, True, 0)],
    )
    def test_after_resize_repaints_only_for_system_resize_with_switch(
        self,
        qapp,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
        paint_now: bool,
        spontaneous: bool,
        expected: int,
    ) -> None:
        """afterResize는 후보 A가 켜졌고 창 시스템 크기 변경일 때만 repaint를 불러야 한다.

        (켬, 창 시스템) -> 1번 · (켬, 앱이 부름) -> 0번 · (끔, 창 시스템) -> 0번
        """
        window = _window()
        switches = TrialSwitches(paint_now=paint_now, trace=not paint_now)
        trial = ResizeTrial(window, switches, str(tmp_path), native=False)
        calls: list[int] = []
        monkeypatch.setattr(window, "repaint", lambda: calls.append(1))
        trial.afterResize(spontaneous)
        assert len(calls) == expected


class TestNoCopy:
    """후보 B — WM_NCCALCSIZE에서 옛 내용을 옮길 영역을 1px로 줄인다."""

    def test_calc_size_keeps_default_client_and_shrinks_copy_rects(self, qapp, tmp_path) -> None:
        """후보 B가 켜졌으면 WM_NCCALCSIZE를 기본 처리한 뒤 옮길 영역 둘을 새 클라이언트 왼쪽 위 1px로 바꿔야 한다.

        기본 처리가 rgrc[0]=(108,131,892,692) -> (True, WVR_VALIDRECTS) · rgrc[1] = rgrc[2] = (108,131,109,132)
        """
        window = _window()
        calls: list[int] = []
        trial = ResizeTrial(window, TrialSwitches(no_copy=True), str(tmp_path), native=True)
        native_filter = resize_trial._TrialFilter(trial, _fake_def_window_proc(calls))
        msg, params = _calc_size_message(trial.windowHandle(), (108, 131, 1292, 892))
        handled = native_filter.nativeEventFilter(
            QByteArray(b"windows_generic_MSG"), ctypes.addressof(msg)
        )
        assert handled == (True, WVR_VALIDRECTS)
        assert calls == [WM_NCCALCSIZE]
        assert _rect(params.rgrc[0]) == (108, 131, 892, 692)
        assert _rect(params.rgrc[1]) == (108, 131, 109, 132)
        assert _rect(params.rgrc[2]) == (108, 131, 109, 132)

    def test_calc_size_passes_through_when_no_copy_is_off(self, qapp, tmp_path) -> None:
        """후보 B가 꺼졌으면(기록만 켬) WM_NCCALCSIZE를 건드리지 않아야 한다.

        TRACE만 켬 -> (False, 0) · 기본 처리 0번 · rgrc 그대로
        """
        window = _window()
        calls: list[int] = []
        trial = ResizeTrial(window, TrialSwitches(trace=True), str(tmp_path), native=True)
        native_filter = resize_trial._TrialFilter(trial, _fake_def_window_proc(calls))
        msg, params = _calc_size_message(trial.windowHandle(), (108, 131, 1292, 892))
        handled = native_filter.nativeEventFilter(
            QByteArray(b"windows_generic_MSG"), ctypes.addressof(msg)
        )
        assert handled == (False, 0)
        assert calls == []
        assert _rect(params.rgrc[2]) == (108, 131, 1292, 892)

    def test_calc_size_of_another_window_is_ignored(self, qapp, tmp_path) -> None:
        """다른 창의 WM_NCCALCSIZE면 후보 B가 켜져도 건드리지 않아야 한다.

        다른 창 핸들 -> (False, 0) · 기본 처리 0번
        """
        window, other = _window(), _window()
        calls: list[int] = []
        trial = ResizeTrial(window, TrialSwitches(no_copy=True), str(tmp_path), native=True)
        native_filter = resize_trial._TrialFilter(trial, _fake_def_window_proc(calls))
        msg, _params = _calc_size_message(int(other.winId()), (108, 131, 1292, 892))
        handled = native_filter.nativeEventFilter(
            QByteArray(b"windows_generic_MSG"), ctypes.addressof(msg)
        )
        assert handled == (False, 0)
        assert calls == []


class TestTrace:
    """기록 — WM_SIZE부터 크기 이벤트 · 칠하기까지 ms를 로그 폴더 파일에 남긴다."""

    def test_native_size_then_paint_is_written_on_exit_size_move(self, qapp, tmp_path) -> None:
        """WM_SIZE 뒤 하단바가 칠해지고 WM_EXITSIZEMOVE가 오면 기록 파일에 그 줄이 있어야 한다.

        WM_SIZE(500×400) -> 하단바 repaint -> WM_EXITSIZEMOVE -> 파일 1줄 · size [500, 400] · footer_paint_ms ≥ 0
        """
        window = _window()
        footer = QWidget(window)
        footer.resize(100, 20)
        footer.show()
        QApplication.processEvents()
        trial = ResizeTrial(
            window,
            TrialSwitches(trace=True),
            str(tmp_path),
            watched={"footer": footer},
            native=True,
        )
        native_filter = trial.nativeFilter()
        assert native_filter is not None
        event_type = QByteArray(b"windows_generic_MSG")
        size = resize_trial._Msg(trial.windowHandle(), WM_SIZE, 0, (400 << 16) | 500)
        native_filter.nativeEventFilter(event_type, ctypes.addressof(size))
        footer.repaint()
        end = resize_trial._Msg(trial.windowHandle(), WM_EXITSIZEMOVE, 0, 0)
        native_filter.nativeEventFilter(event_type, ctypes.addressof(end))
        path = trial.tracePath()
        assert path is not None and os.path.dirname(path) == str(tmp_path)
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        assert len(rows) == 1
        assert rows[0]["size"] == [500, 400]
        assert rows[0]["footer_paint_ms"] >= 0
        assert rows[0]["switches"]["trace"] is True

    def test_system_resize_starts_row_without_window_messages(self, qapp, tmp_path) -> None:
        """Windows 창 메시지가 없으면 창 시스템 크기 이벤트가 기록 줄을 열어야 한다.

        native=False · 창 시스템으로 폭 -40 -> traceRows에 source "Resize" · 새 폭
        """
        window = _window()
        trial = ResizeTrial(window, TrialSwitches(trace=True), str(tmp_path), native=False)
        system_resize(window, window.width() - 40)
        rows = trial.traceRows()
        assert rows and rows[-1]["source"] == "Resize"
        assert rows[-1]["size"][0] == window.width()

    def test_trace_off_writes_nothing(self, qapp, tmp_path) -> None:
        """기록이 꺼졌으면 flushTrace가 파일을 만들지 않아야 한다.

        PAINT_NOW만 켬 · 창 시스템으로 폭 -40 · flushTrace -> tmp_path 비어 있음
        """
        window = _window()
        trial = ResizeTrial(window, TrialSwitches(paint_now=True), str(tmp_path), native=False)
        system_resize(window, window.width() - 40)
        trial.flushTrace()
        assert os.listdir(tmp_path) == []

    def test_failed_write_keeps_rows_for_next_flush(self, qapp, tmp_path) -> None:
        """기록 파일을 쓰지 못하면 예외 없이 줄을 남기고, 다음 flushTrace가 그 줄을 써야 한다.

        로그 폴더 자리에 파일 -> flushTrace 예외 없음 · 줄 1개 남음 -> 파일 지움 · flushTrace -> 파일 1줄 · 남은 줄 0개
        """
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        window = _window()
        trial = ResizeTrial(window, TrialSwitches(trace=True), str(blocker / "logs"), native=False)
        system_resize(window, window.width() - 40)
        trial.flushTrace()
        assert len(trial.traceRows()) == 1
        blocker.unlink()
        trial.flushTrace()
        assert trial.traceRows() == []
        with open(trial.tracePath(), encoding="utf-8") as f:
            assert len(f.readlines()) == 1
