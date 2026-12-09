"""창 크기·위치·최대화 상태 기억 게이트 (#253).

- 저장은 창을 닫을 때(`closeEvent` → `_rememberWindowState`) 한 번, 복원은 창 생성 시
  (`_restoreWindowState`)다 — 실제 배선을 탄다(핸들러 직접 호출 없음).
- 복원값은 그대로 쓰지 않는다: 기록된 위치가 놓인 화면의 작업 영역(`_availableGeometry`)으로
  크기를 줄이고 위치를 안으로 민다. 모니터가 바뀌어 창이 화면 밖으로 나가는 결함 방지.
- 행이 없는 설정(첫 실행 · config.json에서 넘어온 유저)·깨진 값은 첫 실행으로 취급해 초기 크기 규칙으로 뜬다.
- 스키마 표 등재 — 정규화가 미등재 키를 지우는 함정(#159 전례). 화이트리스트(`parse_saved_window`)
  게이트는 #257에서 config 계층으로 옮겨져 tests/app/logic/test_config_schema.py에 있다.

설정은 conftest의 autouse 픽스처가 테스트마다 임시 폴더로 격리한다. 화면은 이음새로
주입한다(절대 px는 주입한 화면과 그 파생값뿐).

복원 결과는 `show()` **전**에 앱이 요청한 위치 · 크기로 잰다(#486). 실제 화면에서는 주입한 화면이
실제 화면보다 크면 OS(macOS)가 `show()` 안에서 창을 옮기거나 줄여, 앱의 계산이 아니라 OS의 보정을 재게 된다.

⚠️ 파일 이름이 `test_shell_`로 시작하는 이유 — 실행 순서다. Windows offscreen에서
`test_theme.py`·`test_title_hover.py`·`test_widget.py`·`test_widget_theme.py`가 먼저 돈 뒤에
메인 창(`VodDownloader`)을 만들고 파괴하면 teardown의 `gc.collect()`에서 힙 손상
(0xc0000374, #243 계열)이 결정적으로 난다 — main의 `test_shell_layout.py`를 그 뒤로 옮겨도
같다(실측). 이 파일이 `test_t*`보다 앞에 놓이면 나지 않는다. 원인 수정은 #243 몫이다.
"""

import os
from collections.abc import Iterator

import pytest
from PySide6.QtCore import QMargins, QPoint, QRect
from PySide6.QtWidgets import QApplication

import app.system.settings as settings_module
import CVDv2 as main_module
import app.theme as theme
from app.views.mainWindow import VodDownloader, clamp_to_available
from tests.app.gui.card_helpers import (
    drop_new_top_levels,
    hold_style,
    resize_to,
    room_on_screen,
    snapshot_top_levels,
)
from tests.support.settings_db import read_settings, write_settings
from tests.app.gui.window_resize import resize_synced

#: 테스트가 주입하는 작업 영역 — 주 화면.
AVAILABLE = QRect(0, 0, 1920, 1040)
#: 깨진 기록 표본의 폭 — 작업 영역 안이고 어느 폰트의 창 최소폭(800px대)과도 겹치지 않는다. 깨진 기록을
#: 잘못 받아들이면 이 폭으로 떠 초기 규칙 폭과 갈린다(최소폭보다 좁으면 최소폭으로 늘어나 갈리지 않는다)
BROKEN_WIDTH = 1500


@pytest.fixture(autouse=True)
def _apply_production_qss(qapp) -> None:
    """실제 전역 QSS·스타일을 태운다(최소폭이 QSS padding·폰트에 좌우된다). ⚠️ function scope 유지."""
    theme.set_color_scheme("dark")
    qapp.setStyle(hold_style(theme.build_style()))  # 참조 보관 — 이중 해제 우회 (#243)
    qapp.setPalette(theme.build_palette())
    qapp.setStyleSheet(theme.load_stylesheet(main_module.resource_path(theme.QSS_RELATIVE_PATH)))


@pytest.fixture(autouse=True)
def _destroy_windows() -> Iterator[None]:
    """테스트가 만든 최상위 창은 close()가 아니라 파괴한다 — 숨은 채 남으면 다음 setStyle이 죽는다(#248 CI)."""
    before = snapshot_top_levels()
    yield
    drop_new_top_levels(before)


@pytest.fixture(autouse=True)
def _fake_available(monkeypatch) -> None:
    """모든 창이 같은 작업 영역을 본다 — 기록 위치가 어느 점이든 주 화면 하나."""
    monkeypatch.setattr(
        VodDownloader, "_availableGeometry", lambda self, near=None: QRect(AVAILABLE)
    )


@pytest.fixture(autouse=True)
def _record_requested(monkeypatch) -> None:
    """창이 `show()` · `showMaximized()`를 부르는 순간의 위치 · 크기(앱이 요청한 값)를 창마다 기록한다(#486)."""
    requested.clear()
    real_show, real_maximized = VodDownloader.show, VodDownloader.showMaximized

    def show(self) -> None:
        requested[id(self)] = QRect(self.pos(), self.size())
        real_show(self)

    def show_maximized(self) -> None:
        requested[id(self)] = QRect(self.pos(), self.size())
        real_maximized(self)

    monkeypatch.setattr(VodDownloader, "show", show)
    monkeypatch.setattr(VodDownloader, "showMaximized", show_maximized)


#: 창 id → `show()` 직전에 앱이 요청한 사각형(프레임 위치 + 클라이언트 크기).
requested: dict[int, QRect] = {}


def _requested(win: VodDownloader) -> QRect:
    """그 창이 `show()` 직전에 요청한 사각형 — OS가 보정하기 전 앱의 복원 계산 결과."""
    return requested[id(win)]


def _initial_width() -> int:
    """첫 실행 초기 폭 — 테스트가 토큰·주입 화면에서 직접 계산한다."""
    return min(int(AVAILABLE.width() * 0.45), theme.METRICS["initialWidthMax"])


def _floor_width() -> int:
    """초기 규칙으로 뜬 창의 폭 — 규칙 폭과 창 최소폭 중 큰 쪽(최소폭은 폰트마다 다르다)."""
    probe = VodDownloader()
    QApplication.processEvents()
    return max(_initial_width(), probe.minimumWidth())


def _record_width() -> int:
    """기록에 쓸 창 폭 — 최소폭보다 넓고 초기 규칙으로 뜬 폭과 다른 값. 폰트마다 최소폭이 달라 유도한다."""
    return _floor_width() + 60


def _saved_window() -> dict:
    """설정 DB에 기록된 창 상태를 직접 읽는다(제품의 load_settings 미사용)."""
    return read_settings().get("window")


def _write_window(state) -> None:
    """설정 DB의 window 행을 직접 쓴다 — 기록이 있는 상태·깨진 상태·행 부재를 만든다."""
    write_settings({} if state is None else {"window": state})


def _open() -> VodDownloader:
    """실제 메인 창을 만들고 대기 중인 이벤트를 소화한다(복원은 생성 시점에 일어난다)."""
    win = VodDownloader()
    QApplication.processEvents()
    QApplication.processEvents()
    return win


def _in_available(win: VodDownloader) -> bool:
    """요청한 창(프레임 위치 + 클라이언트 크기)이 주입한 작업 영역 안에 완전히 들어가는가."""
    return AVAILABLE.contains(_requested(win))


class TestRoundTrip:
    def test_close_saves_and_the_next_window_restores_the_same_size_and_position(self) -> None:
        """실제 배선: 창을 옮기고 줄인 뒤 닫으면 기록되고, 다음 창이 같은 값으로 뜬다."""
        first = _open()
        resize_to(first, _record_width())  # 초기 규칙과 다른 값이어야 복원을 가를 수 있다
        # 기록할 자리로 먼저 옮긴다 — 첫 창은 OS가 다른 화면에 띄울 수 있고, 화면을 넘으면 OS가 그 화면
        # 배율에 맞춰 자리를 고친다. 그래서 한 번 더 옮겨 같은 화면 안에서 자리를 정한다(#784)
        for _ in range(2):
            first.move(QPoint(120, 90))
            QApplication.processEvents()
        # 옮긴 y(90)까지 더해도 옮긴 화면에 들어가는 높이 — 낮은 화면에서는 OS가 줄인다
        height = min(650, room_on_screen(first).height() - 90)
        assert height != first.height(), "전제: 높이가 실제로 바뀐다"
        resize_synced(first, first.width(), height)
        assert first.pos() == QPoint(120, 90), f"전제: 기록할 자리 · 실제 {first.pos().toTuple()}"
        assert first.height() == height, f"요청 높이 {height} · 실제 {first.height()}"
        expected = (first.pos().toTuple(), first.size().toTuple())
        assert first.close(), "closeEvent가 닫기를 거부했다"
        QApplication.processEvents()

        saved = _saved_window()
        assert saved == {
            "x": 120,
            "y": 90,
            "width": expected[1][0],
            "height": height,
            "maximized": False,
        }, saved

        second = _open()
        assert (second.pos().toTuple(), second.size().toTuple()) == expected, (
            f"복원값 {second.pos().toTuple()} {second.size().toTuple()} ≠ 기록값 {expected}"
        )

    def test_the_key_survives_open_settings(self) -> None:
        """기록된 키는 시작 시 `open_settings()`(정규화)를 거쳐도 남는다 — 스키마 표 등재의 이유."""
        first = _open()
        first.close()
        QApplication.processEvents()
        assert _saved_window() is not None
        settings_module.open_settings()
        assert _saved_window() is not None, (
            "정규화가 window 키를 지웠다 — 스키마 표에 등재되지 않았다"
        )
        assert "window" in settings_module.default_settings()

    def test_unchanged_state_does_not_rewrite_the_file(self) -> None:
        """같은 값이면 다시 쓰지 않는다 — 닫을 때마다 파일이 바뀌는 일이 없다.

        첫 창 위치를 OS에 맡기지 않는다 — 다중 모니터에서 주입한 작업 영역 밖에 뜰 수 있다 (#403).
        """
        first = _open()
        first.move(QPoint(120, 90))
        QApplication.processEvents()
        first.close()
        QApplication.processEvents()
        stamp = os.stat(settings_module.database_path()).st_mtime_ns
        second = _open()
        second.close()
        QApplication.processEvents()
        assert os.stat(settings_module.database_path()).st_mtime_ns == stamp


class TestRestoreIsClampedToTheCurrentScreen:
    def test_a_saved_rect_bigger_than_the_screen_shrinks_and_moves_inside(self) -> None:
        """모니터를 바꾼 상황: 기록이 작업 영역보다 크고 밖에 있으면 안으로 들어온다."""
        _write_window({"x": 3000, "y": 2000, "width": 2500, "height": 1500, "maximized": False})
        win = _open()
        assert _in_available(win), (
            f"복원된 창 {_requested(win).topLeft().toTuple()} {_requested(win).size().toTuple()}이 작업 영역 {AVAILABLE} 밖이다"
        )
        assert _requested(win).size().toTuple() == (AVAILABLE.width(), AVAILABLE.height())

    def test_a_partly_offscreen_position_is_pushed_back_in(self) -> None:
        """크기는 맞는데 오른쪽·아래로 걸쳐 있으면 위치만 민다 — 크기는 그대로."""
        width = _record_width()
        _write_window({"x": 1800, "y": 900, "width": width, "height": 600, "maximized": False})
        win = _open()
        assert _requested(win).size().toTuple() == (width, 600), "크기가 바뀔 이유가 없다"
        assert _requested(win).topLeft().toTuple() == (
            AVAILABLE.width() - width,
            AVAILABLE.height() - 600,
        )
        assert _in_available(win)

    def test_a_negative_position_is_pushed_to_the_edge(self) -> None:
        """왼쪽·위로 나간 기록은 작업 영역 가장자리(0, 0)로 민다."""
        width = _record_width()
        _write_window({"x": -400, "y": -50, "width": width, "height": 600, "maximized": False})
        win = _open()
        assert _requested(win).topLeft().toTuple() == (0, 0)

    def test_a_saved_rect_that_fits_is_left_alone(self) -> None:
        """작업 영역 안에 있는 기록은 그대로 되살린다."""
        width = _record_width()
        _write_window({"x": 200, "y": 150, "width": width, "height": 600, "maximized": False})
        win = _open()
        assert (_requested(win).topLeft().toTuple(), _requested(win).size().toTuple()) == (
            (200, 150),
            (width, 600),
        )


class TestClampFunction:
    """순수 함수 `clamp_to_available` — 창 없이 사각형만으로 잰다."""

    def test_fits_unchanged(self) -> None:
        """안에 들어가는 사각형은 바뀌지 않는다."""
        assert clamp_to_available(QRect(10, 20, 300, 200), QRect(0, 0, 800, 600)) == QRect(
            10, 20, 300, 200
        )

    def test_too_big_becomes_the_available_rect(self) -> None:
        """작업 영역보다 큰 사각형은 작업 영역 그 자체가 된다."""
        assert clamp_to_available(QRect(50, 50, 900, 700), QRect(0, 0, 800, 600)) == QRect(
            0, 0, 800, 600
        )

    def test_overhang_is_pushed_in_and_negative_origin_is_pushed_to_the_edge(self) -> None:
        """오른쪽·아래로 걸치면 안으로 밀고, 음수 원점은 가장자리로 민다."""
        assert clamp_to_available(QRect(700, 500, 300, 200), QRect(0, 0, 800, 600)) == QRect(
            500, 400, 300, 200
        )
        assert clamp_to_available(QRect(-100, -5, 300, 200), QRect(0, 0, 800, 600)) == QRect(
            0, 0, 300, 200
        )

    def test_respects_a_screen_that_does_not_start_at_the_origin(self) -> None:
        """두 번째 모니터처럼 작업 영역이 (1920, 0)에서 시작해도 그 안으로 민다."""
        available = QRect(1920, 0, 1280, 700)
        assert clamp_to_available(QRect(100, 100, 400, 300), available) == QRect(
            1920, 100, 400, 300
        )
        assert clamp_to_available(QRect(3100, 600, 400, 300), available) == QRect(
            2800, 400, 400, 300
        )


class TestFirstRunAndOldConfigs:
    def test_a_config_without_the_key_opens_at_the_initial_rule(self) -> None:
        """업데이트 전 유저의 config(키 없음): 초기 크기 규칙으로 뜨고 에러가 없다."""
        _write_window(None)
        floor = _floor_width()
        win = _open()
        assert win.width() == floor
        assert win.height() == AVAILABLE.height() // 2

    def test_an_empty_record_opens_at_the_initial_rule(self) -> None:
        """표의 기본값({}) — 파일이 새로 만들어진 첫 실행."""
        _write_window({})
        floor = _floor_width()
        win = _open()
        assert win.width() == floor

    @pytest.mark.parametrize(
        "broken",
        (
            {"x": "a", "y": 0, "width": BROKEN_WIDTH, "height": 600},
            {"x": 0, "y": 0, "width": 0, "height": 600},
            {"x": 0, "y": 0, "width": -5, "height": 600},
            {"width": BROKEN_WIDTH},
            "not a dict",
            None,
            {"x": 1e1000, "y": 0, "width": BROKEN_WIDTH, "height": 600},  # JSON 1e1000 → 무한대
            {"x": 0, "y": 0, "width": 1e1000, "height": 600},
            {
                "x": 10**30,
                "y": 0,
                "width": BROKEN_WIDTH,
                "height": 600,
            },  # C++ int 범위 밖의 거대 정수
            {"x": 0, "y": 0, "width": 2**31, "height": 600},
            {"x": float("nan"), "y": 0, "width": BROKEN_WIDTH, "height": 600},
            {"x": 0, "y": 0, "width": float("nan"), "height": 600},
            {
                "x": True,
                "y": 0,
                "width": BROKEN_WIDTH,
                "height": 600,
            },  # bool은 int의 하위 타입이지만 좌표가 아니다
            {"x": 0.5, "y": 0, "width": BROKEN_WIDTH, "height": 600},  # 정수값이 아닌 float
            {"x": 0, "y": 0, "width": BROKEN_WIDTH, "height": 600, "maximized": "yes"},
        ),
    )
    def test_a_broken_record_falls_back_to_the_initial_rule(self, broken) -> None:
        """깨진 기록(문자열·0/음수·필드 누락·비-dict·null·무한대·거대 정수·NaN·bool·비정수 float·비-bool 최대화)은 첫 실행으로 뜬다."""
        _write_window(broken)
        floor = _floor_width()
        win = _open()
        assert win.width() == floor, (
            f"깨진 기록 {broken!r}에서 초기 규칙으로 뜨지 않았다: {win.width()}"
        )


class TestRestoreClampsAfterTheMinimumSizeIsApplied:
    """기록 크기가 최소 크기보다 작으면 Qt가 resize()에서 키운다 — 위치는 그 **뒤**의 실제 크기로 정해야 한다.

    최소 크기는 이음새 둘(`_contentMinimumWidth` · `_contentMinimumHeight` — 최소 높이는 #492부터
    계산값이라 작업 영역 높이 × 0.5를 이음새로 준다)로 키운다 — DPI·글꼴·번역이 바뀌어 최소가
    기록보다 커진 상황. 절대 px 대신 작업 영역에서 유도한다.
    """

    def test_a_small_record_at_the_bottom_right_ends_inside_after_growing(
        self, monkeypatch
    ) -> None:
        """오른쪽·아래 끝에 붙은 작은 기록이 최소 크기로 커져도 작업 영역 안에 남는다."""
        grown = AVAILABLE.width() // 2  # 기록 폭보다 훨씬 큰 최소폭
        monkeypatch.setattr(VodDownloader, "_contentMinimumWidth", lambda self: grown)
        monkeypatch.setattr(
            VodDownloader, "_contentMinimumHeight", lambda self: AVAILABLE.height() // 2
        )
        small = (120, 100)
        _write_window(
            {
                "x": AVAILABLE.width() - small[0],
                "y": AVAILABLE.height() - small[1],
                "width": small[0],
                "height": small[1],
                "maximized": False,
            }
        )
        win = _open()
        assert (
            _requested(win).width() == grown and _requested(win).height() == AVAILABLE.height() // 2
        ), "전제: 최소 크기가 기록을 키웠어야 한다"
        assert _requested(win).topLeft().toTuple() == (
            AVAILABLE.width() - grown,
            AVAILABLE.height() - AVAILABLE.height() // 2,
        ), (
            f"커진 크기로 위치를 다시 잡지 않아 창이 걸친다: {_requested(win).topLeft().toTuple()} {_requested(win).size().toTuple()}"
        )
        assert _in_available(win)

    def test_a_small_record_that_fits_after_growing_keeps_its_position(self, monkeypatch) -> None:
        """커진 뒤에도 자리가 있으면 기록 위치를 옮기지 않는다."""
        grown = AVAILABLE.width() // 2
        monkeypatch.setattr(VodDownloader, "_contentMinimumWidth", lambda self: grown)
        monkeypatch.setattr(
            VodDownloader, "_contentMinimumHeight", lambda self: AVAILABLE.height() // 2
        )
        _write_window({"x": 100, "y": 80, "width": 120, "height": 100, "maximized": False})
        win = _open()
        assert _requested(win).size().toTuple() == (grown, AVAILABLE.height() // 2)
        assert _requested(win).topLeft().toTuple() == (100, 80), "자리가 있으면 위치는 그대로다"


class TestMaximized:
    def test_maximized_state_is_saved_with_the_normal_geometry_and_restored(self) -> None:
        """최대화한 채 닫으면 플래그와 보통 크기가 함께 기록되고, 다음 창은 최대화로 뜬다."""
        first = _open()
        resize_synced(first, first.width(), 600)
        first.move(QPoint(100, 80))
        QApplication.processEvents()
        normal = (first.pos().toTuple(), first.size().toTuple())
        first.showMaximized()
        QApplication.processEvents()
        QApplication.processEvents()
        if not first.isMaximized():
            pytest.skip("이 QPA는 최대화 상태를 보고하지 않는다")
        first.close()
        QApplication.processEvents()
        saved = _saved_window()
        assert saved["maximized"] is True
        assert (saved["width"], saved["height"]) == normal[1], (
            "최대화 크기가 아니라 해제 시 돌아갈 보통 크기를 기록해야 한다"
        )

        second = _open()
        assert second.isMaximized(), "기록이 최대화인데 보통 창으로 떴다"
        second.showNormal()
        QApplication.processEvents()
        assert second.size().toTuple() == normal[1], (
            "최대화를 풀면 기록된 보통 크기로 돌아와야 한다"
        )


@pytest.fixture(autouse=True)
def _no_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    """이 파일은 프레임 없이 복원 계산만 잰다 — 프레임 여백은 0, 표시 뒤 다시 맞추기는 끈다.

    프레임 여백(제목 표시줄)을 넣은 복원은 test_shell_window_frame.py가 잰다 (#487). offscreen도
    창마다 테두리 여백을 주므로 막지 않으면 기록값이 그 여백만큼 줄어든다.
    """
    monkeypatch.setattr(VodDownloader, "_frameMargins", lambda self: QMargins())
    monkeypatch.setattr(VodDownloader, "_clampFrameAfterShow", lambda self: None)
