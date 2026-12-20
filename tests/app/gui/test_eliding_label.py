"""`ElidingLabel` 단위 테스트 (PR #229 후속 — 가로 스크롤 버그 수정).

좁아지면 `QLabel`이 내용 폭을 요구해 카드가 뷰포트를 밀던 문제(가로 스크롤)의
수정. 라벨이 실제로 좁아질 수 있는지(사이즈 정책)·좁을 때 말줄임(...)으로
잘리는지·전체 값이 툴팁으로 남는지·`text()`가 원본 그대로를 돌려주는지를
고정한다.
"""

from collections.abc import Callable

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QAccessible, QEnterEvent, QFontMetrics, QHelpEvent
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QToolTip, QWidget

from app.widgets.eliding_label import ElidingLabel, PathLabel, TwoLineLabel
from app.widgets.tip_bubble import hide_tip, install_tips
from tests.app.gui.window_resize import resize_synced


@pytest.fixture
def host(qapp) -> QWidget:
    """보여 줄 라벨을 넣을 부모 위젯을 띄워 돌려준다.

    라벨을 부모 없이 띄우면 최상위 창이 되고, 창 시스템이 최상위 창의 최소 폭을 정할 수 있다 — Windows에서
    요청 폭 115인 라벨이 폭 120이 됐다 (#784). 부모 안의 자식 라벨은 창 시스템을 거치지 않아 요청한 폭 그대로다.
    파괴는 전역 정리 픽스처(`_destroy_top_level_widgets`)가 한다.
    """
    widget = QWidget()
    widget.resize(400, 200)
    widget.show()
    return widget


class TestSizePolicy:
    def test_minimum_size_hint_is_small_regardless_of_text_length(self, qapp) -> None:
        """실제로 중요한 계약: `minimumSizeHint()`가 원문 길이와 무관하게 작아야
        레이아웃이 이 라벨을 content 폭 밑으로 줄일 수 있다(#226/#229 이전
        버그의 원인 — 기본 QLabel은 minimumSizeHint가 곧 content 폭이라
        절대 안 줄었다). `QSizePolicy.Ignored`로 처음 고쳤다가 `#232`에서
        같은 줄의 다른 Ignored 라벨·Expanding 스페이서와 경쟁해 폭 0으로
        눌리는 걸 실측으로 확인하고 `Preferred`+작은 `minimumSizeHint`로
        바꿨다 — 그래서 정책 enum 값이 아니라 이 계약 자체를 고정한다.
        """
        short = ElidingLabel()
        short.setText("짧음")

        long = ElidingLabel()
        long.setText("This is a very long piece of text " * 5)

        assert long.minimumSizeHint().width() == short.minimumSizeHint().width()
        assert long.minimumSizeHint().width() < 50


class TestTextContract:
    def test_text_returns_full_value_not_elided_display(self, qapp) -> None:
        label = ElidingLabel()
        label.resize(20, 20)  # 원문이 절대 안 들어갈 만큼 좁게
        full = "This is a very long value that will not fit in 20 pixels"
        label.setText(full)
        assert label.text() == full

    def test_tooltip_always_shows_full_value(self, qapp) -> None:
        label = ElidingLabel()
        label.resize(20, 20)
        full = "C:/Users/user/Desktop/AVeryLongPathThatWillDefinitelyBeElided/file.mp4"
        label.setText(full)
        assert label.toolTip() == full


class TestElision:
    def test_narrow_width_elides_the_rendered_text(self, qapp) -> None:
        label = ElidingLabel()
        label.resize(30, 20)
        full = "This is a very long value that will not fit in 30 pixels at all"
        label.setText(full)
        rendered = label.shownText()
        assert rendered != full
        assert "…" in rendered

    def test_wide_enough_width_shows_full_text_unelided(self, qapp) -> None:
        label = ElidingLabel()
        label.resize(2000, 20)
        full = "short"
        label.setText(full)
        rendered = label.shownText()
        assert rendered == full

    def test_resize_recomputes_elision(self, host) -> None:
        """폭이 바뀌면 다시 잘려야 한다 — 창 크기 변경 시나리오.

        show() 없이 top-level 위젯에 resize()만 연달아 호출하면 Qt가
        resizeEvent를 지연시켜(아직 생성되지 않은 네이티브 윈도우) 두 번째
        resize가 반영 안 될 수 있다 — 실제 카드처럼 레이아웃 안에 놓고
        보여준 상태에서 검증한다(실제 앱에서 이 경로로 동작함을 스크린샷으로
        이미 확인함).
        """
        label = ElidingLabel(host)
        label.show()
        full = "This is a moderately long piece of text for resize testing"
        label.setText(full)

        resize_synced(label, 2000, 20)
        wide_rendered = label.shownText()

        resize_synced(label, 40, 20)
        narrow_rendered = label.shownText()

        assert wide_rendered == full
        assert narrow_rendered != full
        assert len(narrow_rendered) < len(wide_rendered)
        label.deleteLater()

    def test_elide_right_keeps_the_beginning(self, qapp) -> None:
        label = ElidingLabel(elide_mode=Qt.TextElideMode.ElideRight)
        label.resize(60, 20)
        label.setText("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAZZZZZZZZ")
        rendered = label.shownText()
        assert rendered.startswith("A")
        assert not rendered.endswith("Z")

    def test_elide_middle_keeps_both_ends(self, qapp) -> None:
        """경로는 드라이브(앞)·파일명(뒤)이 둘 다 정보라 가운데를 잘라야 한다.

        폭은 넉넉히 둔다 — 너무 좁으면 정확히 어디서 잘리는지가 플랫폼별
        폰트 메트릭에 좌우된다(3-OS CI에서 실제로 겪음, 다른 테스트 참고).
        """
        label = ElidingLabel(elide_mode=Qt.TextElideMode.ElideMiddle)
        label.resize(150, 20)
        label.setText("C:/StartOfPathThatMatters/Middle/Junk/Here/EndFileName.mp4")
        rendered = label.shownText()
        assert rendered.startswith("C:")
        assert rendered.endswith(".mp4")

    def test_set_elide_mode_reapplies_immediately(self, qapp) -> None:
        # 폭을 넉넉히 둔다 — 너무 좁으면 정확히 몇 글자가 남는지가 플랫폼별
        # 폰트 메트릭에 좌우돼("mp4"는 남고 그 앞의 "."만 잘리는 등) CI
        # 3-OS에서 결과가 갈릴 수 있다(실제로 Windows 로컬에선 통과, CI
        # 3-OS에서 전부 이 이유로 실패해 이번에 폭을 넓혀 고쳤다).
        label = ElidingLabel(elide_mode=Qt.TextElideMode.ElideRight)
        label.resize(150, 20)
        label.setText("StartMiddlePartThatIsLong-EndFileName.mp4")
        right = label.shownText()

        label.setElideMode(Qt.TextElideMode.ElideMiddle)
        middle = label.shownText()

        assert right != middle
        assert middle.endswith(".mp4")


class TestTipWhenElided:
    """잘렸을 때만 툴팁을 다는 라벨 (#550)."""

    TEXT = "This is a value that is long enough to need eliding at a narrow width"

    def _label(self, host: QWidget, width: int) -> ElidingLabel:
        label = ElidingLabel(host, tip_when_elided=True)
        label.setText(self.TEXT)
        self._resize(label, width)
        return label

    def _wide(self, label: ElidingLabel) -> int:
        """글이 다 들어가는 폭 — 전역 QSS 글꼴이 합쳐진 뒤(polish)의 글 폭 + 40."""
        label.ensurePolished()
        return label.fontMetrics().horizontalAdvance(self.TEXT) + 40

    @staticmethod
    def _resize(label: ElidingLabel, width: int) -> None:
        """폭을 바꾸고 보인다 — 숨은 위젯은 resizeEvent가 표시 때까지 미뤄진다."""
        resize_synced(label, width, 20)
        label.show()
        QApplication.processEvents()

    def test_fitting_text_has_no_tooltip(self, host) -> None:
        """글이 다 들어가는 폭이면 툴팁이 비어야 한다.

        폭 = 글 폭 + 40 -> 잘리지 않음, 툴팁 ""
        """
        label = ElidingLabel(host, tip_when_elided=True)
        label.setText(self.TEXT)
        self._resize(label, self._wide(label))
        assert not label.isElided()
        assert label.toolTip() == ""

    def test_elided_text_gets_the_full_text_as_tooltip_and_loses_it_when_widened(
        self, host
    ) -> None:
        """잘린 폭이면 툴팁이 전체 글이고, 다시 넓혀 다 들어가면 툴팁이 비어야 한다.

        폭 60 -> 툴팁 = 전체 글, 폭 = 글 폭 + 40 -> 툴팁 ""
        """
        label = self._label(host, 60)
        assert label.isElided() and label.toolTip() == self.TEXT
        self._resize(label, self._wide(label))
        assert label.toolTip() == ""

    def test_detail_tip_is_kept_whether_or_not_the_text_is_elided(self, host) -> None:
        """정한 툴팁(setDetailTip)은 잘림과 무관하게 남아야 한다.

        setDetailTip("자세히") · 폭 60 / 넓은 폭 -> 툴팁 둘 다 "자세히"
        """
        label = self._label(host, 60)
        label.setDetailTip("자세히")
        assert label.toolTip() == "자세히"
        self._resize(label, self._wide(label))
        assert label.toolTip() == "자세히"

    def test_default_label_keeps_the_full_text_tooltip(self, host) -> None:
        """옵션 없는 라벨은 다 들어가도 전체 글을 툴팁으로 달아야 한다(기존 동작).

        tip_when_elided 없음 · 넓은 폭 -> 툴팁 = 전체 글
        """
        label = ElidingLabel(host)
        label.setText(self.TEXT)
        self._resize(label, self._wide(label))
        assert label.toolTip() == self.TEXT


class TestWithoutTip:
    """툴팁을 달지 않는 라벨 — 카드 제목 · 정보 글 (#599)."""

    TEXT = TestTipWhenElided.TEXT

    def test_elided_label_without_tip_has_no_tooltip(self, host) -> None:
        """with_tip=False 라벨은 잘려도 툴팁이 없어야 한다.

        with_tip=False · 폭 60 -> 잘림, 툴팁 ""
        """
        label = ElidingLabel(host, with_tip=False)
        label.setText(self.TEXT)
        TestTipWhenElided._resize(label, 60)
        assert label.isElided()
        assert label.toolTip() == ""

    def test_label_without_tip_ignores_the_detail_tip(self, host) -> None:
        """with_tip=False · tip_when_elided=True 라벨은 정한 툴팁(setDetailTip)도 달지 않아야 한다.

        setDetailTip("자세히") · 폭 60 -> 툴팁 ""
        """
        label = ElidingLabel(host, tip_when_elided=True, with_tip=False)
        label.setText(self.TEXT)
        TestTipWhenElided._resize(label, 60)
        label.setDetailTip("자세히")
        assert label.toolTip() == ""


class TestMaxLines:
    """여러 줄 라벨 — 띄어쓰기 줄 바꿈(없으면 글자 단위) · 최대 줄 수 · 넘으면 마지막 줄 말줄임 (#648)."""

    FIT = 10  # 한 줄에 드는 "W" 수 — 폭을 이 글자 수 + 반 글자로 잡는다

    @staticmethod
    def _label(host: QWidget, text: str, max_lines: int = 3) -> ElidingLabel:
        label = ElidingLabel(host, tip_when_elided=True, max_lines=max_lines)
        label.setText(text)
        label.ensurePolished()
        return label

    @classmethod
    def _width(cls, label: ElidingLabel, chars: int | None = None) -> int:
        """ "W" `chars`개가 들고 하나 더는 들지 않는 폭."""
        metrics = label.fontMetrics()
        count = cls.FIT if chars is None else chars
        return metrics.horizontalAdvance("W" * count) + metrics.horizontalAdvance("W") // 2

    @staticmethod
    def _show(label: ElidingLabel, width: int) -> list[str]:
        """폭을 바꾸고 보인 뒤 보이는 줄 목록을 돌려준다."""
        resize_synced(label, width, 20)
        label.show()
        QApplication.processEvents()
        return label.shownText().split("\n")

    @staticmethod
    def _wrap_values(label: ElidingLabel, width: int) -> str:
        """줄 바꿈 단언의 실패 메시지에 남길 요청 폭 · 실제 폭 · 화면 · 배율 · "W" 폭을 돌려준다 (#784)."""
        screen = label.screen()
        return (
            f"요청 폭={width} 실제 폭={label.width()} 화면={screen.name()} "
            f"배율={screen.devicePixelRatio()} W 폭={label.fontMetrics().horizontalAdvance('W')}"
        )

    @staticmethod
    def _assert_fits(label: ElidingLabel, height: int) -> None:
        """`height`가 보이는 글을 다 그릴 만큼이고 한 줄을 더 남기지 않는지 단언한다.

        필요한 높이는 Qt가 여러 줄 글을 그릴 때 쓰는 `QFontMetrics.boundingRect`로 잰다 — 대체 글꼴 줄 높이 포함.
        """
        metrics = label.fontMetrics()
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        need = metrics.boundingRect(QRect(0, 0, 100000, 100000), flags, label.shownText()).height()
        assert need <= height < need + metrics.lineSpacing(), (height, need)

    def test_short_text_stays_on_one_line(self, host) -> None:
        """폭에 드는 글이면 한 줄 · 잘리지 않음 · 툴팁 없음 · 높이 한 줄이어야 한다.

        max_lines=3 · "W" × 5 · 폭 W 10.5개 -> 줄 ["WWWWW"], 높이 한 줄
        """
        label = self._label(host, "W" * 5)
        width = self._width(label)
        assert self._show(label, width) == ["W" * 5]
        assert not label.isElided() and label.toolTip() == ""
        self._assert_fits(label, label.heightForWidth(width))
        self._assert_fits(label, label.sizeHint().height())

    def test_text_without_spaces_wraps_by_character(self, host) -> None:
        """띄어쓰기 없는 긴 글이면 글자 단위로 나뉘어 전부 보이고 잘리지 않아야 한다.

        max_lines=3 · "W" × 25 · 폭 W 10.5개 -> 줄 [W × 10, W × 10, W × 5], 툴팁 없음, 높이 세 줄
        """
        label = self._label(host, "W" * 25)
        width = self._width(label)
        lines = self._show(label, width)
        values = self._wrap_values(label, width)
        assert label.width() == width, f"전제 — 라벨 폭이 요청 폭과 같음: {values}"
        assert lines == ["W" * 10, "W" * 10, "W" * 5], values
        assert not label.isElided() and label.toolTip() == ""
        self._assert_fits(label, label.heightForWidth(width))
        self._assert_fits(label, label.minimumSizeHint().height())

    def test_text_with_spaces_wraps_at_the_space(self, host) -> None:
        """띄어쓰기가 있는 글이면 낱말 가운데가 아니라 띄어쓰기에서 나뉘어야 한다.

        max_lines=3 · "WWW WWWWWWWW" · 폭 W 10.5개 -> 줄 ["WWW", "WWWWWWWW"](첫 줄 끝 띄어쓰기 무시), 잘리지 않음
        """
        label = self._label(host, "WWW " + "W" * 8)
        width = self._width(label)
        lines = self._show(label, width)
        values = self._wrap_values(label, width)
        assert label.width() == width, f"전제 — 라벨 폭이 요청 폭과 같음: {values}"
        assert [line.rstrip() for line in lines] == ["WWW", "W" * 8], values
        assert not label.isElided()

    def test_text_with_emoji_splits_lines_at_the_right_characters(self, host) -> None:
        """이모지가 든 글을 여러 줄로 나누면 줄마다 제 글자만 들어야 한다.

        max_lines=3 · "WWW😀 " + "W" × 8 · 폭 W 10.5개 -> 줄 ["WWW😀", "WWWWWWWW"](첫 줄 끝 띄어쓰기 무시), 잘리지 않음
        """
        label = self._label(host, "WWW😀 " + "W" * 8)
        lines = self._show(label, self._width(label))
        assert [line.rstrip() for line in lines] == ["WWW😀", "W" * 8]
        assert not label.isElided()

    def test_text_over_the_line_limit_elides_the_end_of_the_last_line(self, host) -> None:
        """최대 줄 수를 넘는 글이면 마지막 줄 끝이 말줄임이고 툴팁이 전체 글이어야 한다.

        max_lines=3 · "AB" × 30 · 폭 W 10.5개 -> 세 줄, 앞 두 줄 + 셋째 줄 「…」 앞 = 글의 앞부분,
        셋째 줄 끝 「…」, 잘림, 툴팁 = 전체 글, 높이 세 줄
        """
        text = "AB" * 30
        label = self._label(host, text)
        width = self._width(label)
        lines = self._show(label, width)
        assert len(lines) == 3
        assert lines[-1].endswith("…")
        assert text.startswith("".join(lines)[:-1])
        assert label.isElided() and label.toolTip() == text
        self._assert_fits(label, label.heightForWidth(width))

    def test_line_count_follows_the_width(self, host) -> None:
        """폭을 줄이고 넓히면 보이는 줄 수와 바라는 높이가 따라 바뀌어야 한다.

        max_lines=3 · "W" × 20 · 폭 W 20.5개 -> 한 줄, W 10.5개 -> 두 줄, 다시 W 20.5개 -> 한 줄
        """
        label = self._label(host, "W" * 20)
        wide, narrow = self._width(label, 20), self._width(label)
        assert len(self._show(label, wide)) == 1
        self._assert_fits(label, label.sizeHint().height())
        assert len(self._show(label, narrow)) == 2
        self._assert_fits(label, label.sizeHint().height())
        assert len(self._show(label, wide)) == 1
        self._assert_fits(label, label.sizeHint().height())

    def test_new_text_redoes_the_lines_and_the_tooltip(self, host) -> None:
        """글을 바꾸면 줄 수 · 잘림 · 툴팁이 새 글로 다시 맞춰져야 한다.

        max_lines=3 · 폭 W 10.5개 · "W" × 50(잘림) -> "W" × 3 -> 한 줄, 잘리지 않음, 툴팁 ""
        """
        label = self._label(host, "W" * 50)
        width = self._width(label)
        self._show(label, width)
        assert label.isElided(), "전제 — 잘림"
        label.setText("W" * 3)
        QApplication.processEvents()
        assert label.shownText() == "W" * 3
        assert not label.isElided() and label.toolTip() == ""
        self._assert_fits(label, label.sizeHint().height())

    def test_bigger_font_redoes_the_lines_at_the_same_width(self, host) -> None:
        """폭은 그대로 글꼴만 커지면 줄 수와 바라는 높이가 새 글꼴로 다시 맞춰져야 한다.

        max_lines=3 · "W" × 20 · 폭 W 20.5개(한 줄) -> 글꼴 크기 × 2 -> 두 줄 이상, 높이 = 새 글꼴로 그 줄들을 그리는 높이
        """
        label = self._label(host, "W" * 20)
        assert len(self._show(label, self._width(label, 20))) == 1, "전제 — 한 줄"
        font = label.font()
        font.setPixelSize(2 * label.fontMetrics().height())
        label.setFont(font)
        QApplication.processEvents()
        lines = label.shownText().split("\n")
        assert len(lines) >= 2
        self._assert_fits(label, label.sizeHint().height())

    def test_korean_lines_are_not_cut(self, host) -> None:
        """한글 여러 줄이면 바라는 높이가 그 줄들을 다 그릴 만큼이어야 한다.

        max_lines=3 · "가나다라마바사" × 6 · 폭 "가나다라마바사" 1.5개 -> 세 줄, 높이 ≥ 그리는 데 드는 높이(대체 글꼴 줄 높이)
        """
        label = self._label(host, "가나다라마바사" * 6)
        metrics = label.fontMetrics()
        width = metrics.horizontalAdvance("가나다라마바사" * 3) // 2
        lines = self._show(label, width)
        assert len(lines) == 3
        self._assert_fits(label, label.sizeHint().height())
        self._assert_fits(label, label.heightForWidth(width))

    def test_one_line_label_does_not_wrap(self, host) -> None:
        """기본(max_lines=1) 라벨이면 넘치는 글이 줄 바꿈 없이 한 줄 말줄임이어야 한다.

        "W" × 25 · 폭 W 10.5개 -> 보이는 글에 줄 바꿈 없음 · 「…」 포함, 높이가 폭을 따르지 않음
        """
        label = self._label(host, "W" * 25, max_lines=1)
        lines = self._show(label, self._width(label))
        assert len(lines) == 1 and "…" in lines[0]
        assert not label.hasHeightForWidth()


LONG = "This is a value that is long enough to need eliding at a narrow width"
HEBREW = "\u05d0\u05d1\u05d2 " * 20  # 오른쪽에서 왼쪽으로 쓰는 글


def _same_picture(label: ElidingLabel, expected: str) -> bool:
    """라벨이 그린 이미지가 `expected`를 넣은 같은 크기 · 정렬의 `QLabel`이 그린 이미지와 같은지 돌려준다."""
    plain = QLabel(label.parentWidget())
    plain.setTextFormat(Qt.TextFormat.PlainText)
    plain.setAlignment(label.alignment())
    plain.setMargin(label.margin())
    plain.setIndent(label.indent())
    plain.setFrameStyle(label.frameStyle())
    plain.setEnabled(label.isEnabled())
    plain.setText(expected)
    plain.resize(label.size())
    return label.grab().toImage() == plain.grab().toImage()


class TestPaintsForTheCurrentWidth:
    """그린 글은 현재 폭으로 줄인 글이고 `text()`는 전체 글이다 (#232)."""

    @pytest.mark.parametrize("enabled", [True, False])
    @pytest.mark.parametrize(
        "align",
        [
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        ],
    )
    @pytest.mark.parametrize("text", [LONG, HEBREW], ids=["latin", "hebrew"])
    def test_each_width_paints_the_text_elided_for_that_width(
        self, host: QWidget, text: str, align: Qt.AlignmentFlag, enabled: bool
    ) -> None:
        """폭을 잇달아 바꾸면 그때마다 그 폭으로 줄인 글이 그려져야 한다.

        영어 · 히브리어(오른쪽에서 왼쪽) 글, 왼쪽 · 오른쪽 정렬, 켬 · 끔, 폭 = 글 폭 + 40 → ÷ 2 → ÷ 3 → 글 폭 + 40
        -> 이미지 == 그 폭으로 줄인 글을 넣은 QLabel의 이미지, text() == 전체 글
        """
        label = ElidingLabel(host)
        label.setAlignment(align)
        label.setEnabled(enabled)
        label.setText(text)
        label.show()
        full = label.fontMetrics().horizontalAdvance(text)
        for width in (full + 40, full // 2, full // 3, full + 40):
            resize_synced(label, width, 30)
            expected = QFontMetrics(label.font()).elidedText(
                text, Qt.TextElideMode.ElideRight, width
            )
            assert (expected == text) == (width > full), "전제 — 넓은 폭에서만 다 들어감"
            assert _same_picture(label, expected), width
            assert label.text() == text

    @pytest.mark.parametrize(
        "align",
        [
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
        ],
    )
    @pytest.mark.parametrize("text", [LONG, HEBREW], ids=["latin", "hebrew"])
    @pytest.mark.parametrize(
        ("margin", "indent", "frame"),
        [
            (5, 8, QFrame.Shape.NoFrame),
            (0, -1, QFrame.Shape.Box),
            (1, -1, QFrame.Shape.Box),
        ],
        ids=["indent", "frame", "frame-margin"],
    )
    def test_margin_and_indent_are_kept_when_elided(
        self,
        host: QWidget,
        align: Qt.AlignmentFlag,
        text: str,
        margin: int,
        indent: int,
        frame: QFrame.Shape,
    ) -> None:
        """여백 · 들여쓰기 · 프레임을 준 라벨이 잘리면 글이 `QLabel`과 같은 자리에 그려져야 한다.

        영어 · 히브리어 글, 여백 5 · 들여쓰기 8 / 프레임 · 들여쓰기 기본값(-1), 폭 = 글 폭 ÷ 2
        -> 이미지 == 같은 설정의 QLabel 이미지
        """
        label = ElidingLabel(host)
        label.setAlignment(align)
        label.setMargin(margin)
        label.setIndent(indent)
        label.setFrameShape(frame)
        label.setText(text)
        label.show()
        width = label.fontMetrics().horizontalAdvance(text) // 2
        resize_synced(label, width, 60)
        expected = label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, width)
        assert expected != text, "전제 — 잘림"
        assert _same_picture(label, expected)

    def test_markup_like_text_is_painted_as_is(self, host: QWidget) -> None:
        """서식처럼 생긴 글이면 글자 그대로 그려져야 한다.

        "<b>bold</b>", 넓은 폭 -> 이미지 == 서식 해석을 끈 QLabel의 이미지
        """
        label = ElidingLabel(host)
        label.setText("<b>bold</b>")
        resize_synced(label, 300, 30)
        label.show()
        assert _same_picture(label, "<b>bold</b>")

    def test_elide_mode_change_repaints_without_a_text_change(self, host: QWidget) -> None:
        """글은 그대로 두고 말줄임 방식만 바꾸면 새 방식으로 그려져야 한다.

        폭 = 글 폭 ÷ 2, ElideRight -> ElideMiddle -> 이미지 == 가운데를 줄인 글을 넣은 QLabel의 이미지
        """
        label = ElidingLabel(host)
        label.setText(LONG)
        label.ensurePolished()
        width = label.fontMetrics().horizontalAdvance(LONG) // 2
        resize_synced(label, width, 30)
        label.show()
        label.setElideMode(Qt.TextElideMode.ElideMiddle)
        middle = label.fontMetrics().elidedText(LONG, Qt.TextElideMode.ElideMiddle, width)
        assert _same_picture(label, middle)

    def test_font_change_paints_the_text_elided_for_the_new_font(self, host: QWidget) -> None:
        """폭은 그대로 글꼴만 커지면 새 글꼴로 줄인 글이 그려져야 한다.

        폭 = 글 폭 + 40(다 들어감) -> 글꼴 크기 × 2 -> 잘림, 그리는 글 == 새 글꼴로 줄인 글
        """
        label = ElidingLabel(host)
        label.setText(LONG)
        label.ensurePolished()
        width = label.fontMetrics().horizontalAdvance(LONG) + 40
        resize_synced(label, width, 60)
        label.show()
        assert not label.isElided(), "전제 — 다 들어감"
        font = label.font()
        font.setPixelSize(2 * label.fontMetrics().height())
        label.setFont(font)
        expected = QFontMetrics(font).elidedText(LONG, Qt.TextElideMode.ElideRight, width)
        assert label.isElided() and label.shownText() == expected

    def test_repaint_at_the_same_width_does_not_elide_again(
        self, host: QWidget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """글 · 폭 · 글꼴이 그대로면 다시 그려도 말줄임 계산을 하지 않아야 한다 (#232).

        폭 = 글 폭 ÷ 2, 세 번 그림 -> 계산 0번, 폭을 바꾸고 그림 -> 계산 1번
        """
        label = ElidingLabel(host)
        label.setText(LONG)
        label.ensurePolished()
        width = label.fontMetrics().horizontalAdvance(LONG) // 2
        resize_synced(label, width, 30)
        label.show()
        label.grab()
        widths: list[int] = []
        original = ElidingLabel._fit

        def counted(self: ElidingLabel, width: int) -> tuple[str, bool]:
            widths.append(width)
            return original(self, width)

        monkeypatch.setattr(ElidingLabel, "_fit", counted)
        for _ in range(3):
            label.grab()
        assert widths == []
        resize_synced(label, width - 20, 30)
        label.grab()
        assert widths == [width - 20]

    def test_accessible_name_is_the_full_text_when_elided(self, host: QWidget) -> None:
        """잘린 라벨이면 접근성 이름이 전체 글이어야 한다.

        폭 60 -> 잘림, QAccessible 이름 == 전체 글
        """
        label = ElidingLabel(host)
        label.setText(LONG)
        resize_synced(label, 60, 30)
        label.show()
        assert label.isElided(), "전제 — 잘림"
        interface = QAccessible.queryAccessibleInterface(label)
        assert interface.text(QAccessible.Text.Name) == LONG


class _LayoutRequests(QObject):
    """위젯이 받은 레이아웃 요청 이벤트 수를 센다."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt의 이름
        self.count += event.type() == QEvent.Type.LayoutRequest
        return False


def _eliding() -> ElidingLabel:
    label = ElidingLabel(tip_when_elided=True)
    label.setText(LONG)
    return label


def _path() -> PathLabel:
    label = PathLabel()
    label.setPathParts("D:/first/second/third/last folder name", "D:/…/", "last folder name")
    return label


def _two_line() -> TwoLineLabel:
    label = TwoLineLabel(tip_when_elided=True)
    label.setLines("The first sentence of the notice", "The second sentence is longer than it")
    return label


@pytest.mark.parametrize("make", [_eliding, _path, _two_line])
def test_width_change_does_not_ask_for_a_new_layout(
    host: QWidget, monkeypatch: pytest.MonkeyPatch, make: Callable[[], ElidingLabel]
) -> None:
    """레이아웃에 든 라벨의 폭만 바뀌면 `QLabel.setText`도 레이아웃 요청도 없어야 한다 (#232).

    폭 = 전체 글 폭 + 40 → ÷ 2 → ÷ 4 → 전체 글 폭 + 40, 보이는 글은 폭마다 달라짐
    -> setText 호출 0, 부모의 LayoutRequest 0. 글을 바꾸면 LayoutRequest 1 이상(세기가 살아 있음)
    """
    box = QWidget(host)
    row = QHBoxLayout(box)
    row.setContentsMargins(0, 0, 0, 0)
    label = make()
    row.addWidget(label)
    label.ensurePolished()
    wide = label.fontMetrics().horizontalAdvance(label.text()) + 40
    box.show()
    resize_synced(box, wide, 60)
    QApplication.processEvents()

    calls: list[str] = []
    original = QLabel.setText

    def counted(self: QLabel, text: str) -> None:
        calls.append(text)
        original(self, text)

    monkeypatch.setattr(QLabel, "setText", counted)
    requests = _LayoutRequests()
    box.installEventFilter(requests)
    seen = []
    for width in (wide // 2, wide // 4, wide):
        resize_synced(box, width, 60)
        QApplication.processEvents()
        assert label.width() == width, "전제 — 라벨 폭이 부모 폭을 따름"
        seen.append(label.shownText())
    assert len(set(seen)) == 3, "전제 — 폭마다 보이는 글이 다름"
    assert (calls, requests.count) == ([], 0)

    label.setText("another text")
    QApplication.processEvents()
    assert calls == ["another text"] and requests.count >= 1


def test_pointer_entering_an_elided_label_sets_the_tooltip_property(host: QWidget) -> None:
    """폭이 바뀐 뒤 포인터가 들어오면 Qt가 읽는 툴팁 속성이 현재 폭에 맞아야 한다.

    폭 60으로 줄이고 들어감 -> 속성 == 전체 글, 글 폭 + 40으로 넓히고 들어감 -> 속성 ""
    """
    label = ElidingLabel(host, tip_when_elided=True)
    label.setText(LONG)
    label.show()
    wide = label.fontMetrics().horizontalAdvance(LONG) + 40
    for width, tip in ((wide, ""), (60, LONG), (wide, "")):
        resize_synced(label, width, 20)
        point = QPointF(2, 2)
        QApplication.sendEvent(label, QEnterEvent(point, point, point))
        assert (QWidget.toolTip(label), label.toolTip()) == (tip, tip), width


def test_pointer_coming_back_after_a_width_change_refreshes_the_tooltip(host: QWidget) -> None:
    """포인터가 나간 동안 폭이 바뀐 라벨에 포인터가 다시 들어오면 Qt가 읽는 툴팁 속성이 현재 폭에 맞아야 한다 (#845).

    글 폭 + 40 → 나감 → 폭 60 -> 속성 "", 들어감 -> 전체 글
    나감 → 글 폭 + 40 -> 속성 전체 글, 들어감 -> ""
    """
    label = ElidingLabel(host, tip_when_elided=True)
    label.setText(LONG)
    label.show()
    label.ensurePolished()
    wide = label.fontMetrics().horizontalAdvance(LONG) + 40
    resize_synced(label, wide, 20)
    point = QPointF(2, 2)
    QApplication.sendEvent(label, QEnterEvent(point, point, point))
    assert QWidget.toolTip(label) == "", "전제 — 다 들어가는 폭에서 툴팁이 없음"
    for width, stale, tip in ((60, "", LONG), (wide, LONG, "")):
        QApplication.sendEvent(label, QEvent(QEvent.Type.Leave))
        resize_synced(label, width, 20)
        assert QWidget.toolTip(label) == stale, f"전제 — 나간 동안에는 속성이 그대로임: {width}"
        QApplication.sendEvent(label, QEnterEvent(point, point, point))
        assert QWidget.toolTip(label) == tip, width


def test_widening_under_the_pointer_shows_no_stale_tooltip(host: QWidget) -> None:
    """포인터가 있는 동안 라벨이 넓어져 글이 다 보이면 Qt 툴팁 이벤트에 옛 툴팁이 뜨지 않아야 한다.

    말풍선 필터를 건 라벨, 폭 60에서 포인터가 들어옴 -> 글 폭 + 40으로 넓힘 -> Qt가 읽는 툴팁 속성 "",
    툴팁 이벤트 뒤 QToolTip의 글 != 전체 글
    """
    label = ElidingLabel(host, tip_when_elided=True)
    label.setText(LONG)
    install_tips(label)
    label.show()
    label.ensurePolished()
    resize_synced(label, 60, 20)
    point = QPointF(2, 2)
    label.setAttribute(Qt.WidgetAttribute.WA_UnderMouse)  # 실제 들어감에서 Qt가 세우는 값
    QApplication.sendEvent(label, QEnterEvent(point, point, point))
    assert QWidget.toolTip(label) == LONG, "전제 — 잘린 폭에서 툴팁이 달림"

    resize_synced(label, label.fontMetrics().horizontalAdvance(LONG) + 40, 20)
    QApplication.sendEvent(
        label, QHelpEvent(QEvent.Type.ToolTip, QPoint(2, 2), label.mapToGlobal(QPoint(2, 2)))
    )
    try:
        assert QWidget.toolTip(label) == ""
        assert QToolTip.text() != LONG
    finally:
        QToolTip.hideText()
        hide_tip(label)
