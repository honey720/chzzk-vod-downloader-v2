"""내용에 맞춰 넓어지려는 QLabel을 대체하는 말줄임 라벨 (PR #229 후속).

`QLabel`은 기본적으로 전체 텍스트를 한 줄로 보여줄 수 있는 폭을 요구한다
(`minimumSizeHint()`가 내용 폭 그대로) — 긴 제목·다운로드 경로가 카드를
밀고 카드가 `QScrollArea` 뷰포트를 밀어 가로 스크롤이 생기던 원인이었다.
이 라벨은 (a) `minimumSizeHint()`를 말줄임표 하나 폭의 작은 고정값으로
override해 레이아웃이 내용 폭보다 좁게 줄 수 있게 하고, `sizeHint()`는
원문(`_full_text`) 기준으로 override해 여유가 있으면 레이아웃이 실제로
넓게 줄 수 있게 하고 (b) 실제 폭보다 넘치면 `elidedText()`로 잘라 보여주고
(c) 잘린 전체 값은 툴팁으로 노출한다.

`QLabel`에는 늘 전체 글을 넣고, 줄인 글은 `paintEvent`가 현재 폭으로 정해 그린다. 폭이 바뀔 때마다
줄인 글을 `QLabel.setText`로 넣으면 `setText`가 레이아웃에 크기 변경을 알려, 카드마다 안쪽 레이아웃이 다시
돈다(#232). 높이가 보이는 줄 수를 따르는 여러 줄 라벨(`max_lines` ≥ 2)만 줄인 글을 `QLabel`에 넣는다 —
줄 수가 바뀌면 행 높이를 다시 받아야 한다.

`app/widgets/contentItemWidget.py`(카드 위젯 구현, 손으로 유지)가 `titleLabel`/`channelNameLabel`
생성 시 `QLabel` 대신 이 클래스를 쓴다 — `app/widgets/widget.py`가 아니라 이
파일에 둔 이유는 `app/widgets/widget.py`가 `app/widgets/contentItemWidget.py`를
import하므로, 거꾸로 `contentItemWidget.py`가 `app/widgets/widget.py`를 import하면 순환
임포트가 나기 때문이다(`app/widgets/view.py`가 `ContentListView`를 이렇게
독립 모듈에 두는 것과 같은 이유).
"""

import unicodedata

from PySide6.QtCore import QEvent, QRect, Qt, QSize
from PySide6.QtGui import (
    QEnterEvent,
    QFontMetrics,
    QPainter,
    QPaintEvent,
    QResizeEvent,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import QLabel, QSizePolicy, QStyle


def _reads_right_to_left(text: str) -> bool:
    """글의 첫 방향 글자가 오른쪽에서 왼쪽으로 쓰는 글자인지 돌려준다 — `QLabel`이 정렬을 뒤집는 기준과 같다."""
    for char in text:
        direction = unicodedata.bidirectional(char)
        if direction in ("R", "AL"):
            return True
        if direction == "L":
            return False
    return False


def visual_text_flags(
    text: str, alignment: Qt.AlignmentFlag
) -> tuple[Qt.AlignmentFlag, Qt.TextFlag]:
    """`QLabel`이 그 글을 그릴 때 쓰는 정렬과 방향 플래그를 돌려준다 — 글 방향에 따라 좌우가 뒤집힌다."""
    if _reads_right_to_left(text):
        direction, force = Qt.LayoutDirection.RightToLeft, Qt.TextFlag.TextForceRightToLeft
    else:
        direction, force = Qt.LayoutDirection.LeftToRight, Qt.TextFlag.TextForceLeftToRight
    return QStyle.visualAlignment(direction, alignment), force


class ElidingLabel(QLabel):
    def __init__(
        self,
        parent=None,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
        tip_when_elided: bool = False,
        with_tip: bool = True,
        max_lines: int = 1,
    ) -> None:
        """말줄임 라벨을 만든다.

        Args:
            tip_when_elided: 참이면 툴팁을 글이 잘렸을 때만 단다 — 보이는 글을 되풀이하는 툴팁을
                없앤다(#550). 거짓이면 늘 전체 글을 툴팁으로 단다(기존 동작)
            with_tip: 거짓이면 툴팁을 달지 않는다 — 잘려도 그렇다. 카드 제목 · 정보 글이 쓴다(오너
                2026-11-15 「카드 정보는 툴팁에 숨기지 않는다」, #599)
            max_lines: 2 이상이면 폭을 넘는 글을 띄어쓰기에서 줄 바꿈해 이 줄 수까지 보이고, 그래도 남으면
                마지막 줄을 `elide_mode`로 줄인다. 높이는 지금 폭에서 보이는 줄 수를 따른다
                (`heightForWidth`). 1이면 한 줄 말줄임이다(기본, #648)
        """
        super().__init__(parent)
        self._elide_mode = elide_mode
        self._full_text = ""
        self._last_elide_width = -1  # 여러 줄 라벨이 마지막으로 줄 바꿈한 폭(px)
        self._tip_when_elided = tip_when_elided
        self._with_tip = with_tip
        self._max_lines = max(1, max_lines)
        self._cut = False  # 여러 줄 라벨에서 글이 다 보이지 않는지(isElided)
        self._shown_height = (
            0  # 여러 줄 라벨이 지금 보이는 글을 그리는 데 드는 높이(px, 0이면 아직 안 잼)
        )
        # 한 줄 라벨이 마지막으로 줄인 폭(px, -1이면 다시 계산)과 그 결과 — 스크롤로 다시 그릴 때 계산을 되풀이하지 않는다
        self._fit_width = -1
        self._fitted = ("", False)
        self._detail_tip = ""  # 잘렸는지와 무관하게 다는 툴팁(setDetailTip)
        self._elided_tip = ""  # 잘렸을 때 전체 글 대신 다는 툴팁(setElidedTip)
        # 줄인 글을 글자 그대로 그리므로 `QLabel`도 글을 서식으로 읽지 않게 한다
        self.setTextFormat(Qt.TextFormat.PlainText)
        # Ignored였던 첫 시도는 실제로 폭 0에 눌렸다(PR #229 오너 실기 확인 후속 실측 — 아래 참고).
        # Preferred(QLabel 기본값)를 유지하되 sizeHint를 작고 고정된 값으로
        # 바꿔치기하는 쪽이 맞다 — Ignored는 "sizeHint를 아예 안 본다"는
        # 뜻이라 레이아웃이 존중할 대상 자체가 없어져, 같은 줄(topLayout)의
        # Expanding 스페이서가 공간을 먼저 채가면 Ignored 라벨은 진짜로
        # 0을 받았다(모든 다운로드 상태에서 실측 확인). Preferred는 내가
        # 돌려주는(고정·작은) sizeHint를 레이아웃이 실제로 존중해준다.
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Preferred)
        self.setSizePolicy(policy)

    def minimumSizeHint(self) -> QSize:
        # 원문 길이와 무관하게 항상 이 작은 고정값을 돌려준다 — 이게 없으면
        # (a) 기본 QLabel처럼 원문 전체 폭이 최소치가 돼 #226/#229 이전처럼
        # 카드가 넘치거나, (b) 지금 표시 중인(이미 elide된) 텍스트 기준으로
        # 계산하면 극단적으로 좁아져 elidedText()가 ""를 반환할 때
        # minimumSizeHint도 0이 되어 레이아웃이 "필요 없다"로 읽고 다음
        # 패스에서도 0을 주는 되먹임 루프가 생긴다(PR #229 오너 실기 확인 후속 실측).
        # `sizeHint()`도 아래에서 override한다 — QLabel 기본 구현에 맡기면
        # "지금 표시 중인(이미 elide된) 텍스트" 기준으로 계산되어 또 다른
        # 되먹임 루프(여유가 생겨도 영원히 "..."에 갇힘)가 생긴다.
        metrics = QFontMetrics(self.font())
        if self._max_lines > 1:
            return QSize(metrics.horizontalAdvance("…") + 4, self._shownHeight())
        return QSize(metrics.horizontalAdvance("…") + 4, metrics.height())

    def hasHeightForWidth(self) -> bool:
        """여러 줄 라벨이면 높이가 폭을 따른다고 레이아웃에 알린다."""
        return self._max_lines > 1 or super().hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:
        """여러 줄 라벨이면 그 폭에서 보일 줄들을 그리는 데 드는 높이를 돌려준다."""
        if self._max_lines > 1:
            return self._wrappedHeight(self._wrap(width)[0])
        return super().heightForWidth(width)

    def _shownHeight(self) -> int:
        if not self._shown_height:
            self._shown_height = self._wrappedHeight(QLabel.text(self).split("\n"))
        return self._shown_height

    def _wrappedHeight(self, lines: list[str]) -> int:
        """줄들을 그리는 데 드는 높이 — QLabel이 글을 그리는 `drawText`와 같은 잣대로 잰다.

        줄 높이는 글꼴의 `lineSpacing`이 아니라 실제로 쓰인 글꼴을 따른다 — 한글이 대체 글꼴로 그려지면 그 글꼴의 줄이
        더 높아, 줄 수 × `lineSpacing`이면 첫 줄 · 끝 줄이 잘린다(#648 offscreen 캡처). 빈 글은 한 줄 높이다.
        """
        metrics = QFontMetrics(self.font())
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        box = metrics.boundingRect(QRect(0, 0, 1 << 20, 1 << 20), flags, "\n".join(lines))
        return max(box.height(), metrics.height())

    def _wrap(self, width: int) -> tuple[list[str], bool]:
        """전체 글을 폭에 맞춰 줄 바꿈한 줄 목록과 잘렸는지를 돌려준다.

        띄어쓰기에서 먼저 바꾸고, 띄어쓰기 없이 한 줄보다 긴 낱말만 글자 사이에서 바꾼다
        (`WrapAtWordBoundaryOrAnywhere`, #701 오너 실기). `max_lines`를 넘으면
        마지막 줄에 남은 글 전부를 넣고 `elide_mode`로 줄인다. 빈 글은 빈 줄 하나다.
        """
        text = self._full_text
        if not text:
            return [""], False
        metrics = QFontMetrics(self.font())
        if width <= 0:
            return [metrics.elidedText(text, self._elide_mode, 0)], True
        # 줄 자리(textStart · textLength)는 UTF-16 단위다 — 이모지 하나가 2라 파이썬 글자 자리로 자르지 않는다
        units = text.encode("utf-16-le")

        def part(start: int, length: int | None = None) -> str:
            end = len(units) if length is None else 2 * (start + length)
            return units[2 * start : end].decode("utf-16-le")

        layout = QTextLayout(text, self.font())
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        starts: list[tuple[int, int]] = []  # 줄마다 (시작 위치, 글자 수)
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            starts.append((line.textStart(), line.textLength()))
        layout.endLayout()
        if len(starts) <= self._max_lines:
            return [part(start, length) for start, length in starts], False
        lines = [part(start, length) for start, length in starts[: self._max_lines - 1]]
        rest = part(starts[self._max_lines - 1][0])
        lines.append(metrics.elidedText(rest, self._elide_mode, width))
        return lines, True

    def sizeHint(self) -> QSize:
        # override 안 하면 QLabel 기본 구현이 "지금 화면에 그려진(이미
        # elide된) 텍스트" 기준으로 계산한다 — 한 번이라도 좁은 폭에서
        # "..."까지 줄어들고 나면, 그 뒤로 창을 아무리 넓혀도 sizeHint가
        # 계속 "..." 하나 폭만 요구하니 레이아웃이 다시는 더 넓게 주지
        # 않는 게 되먹임 루프에 갇힌다(오너 실기 확인 — 여백이 충분해도
        # 파일 크기가 항상 "..."으로만 보이던 회귀). 항상 원문(`_full_text`)
        # 기준 폭을 요구해야, 레이아웃이 여유가 있을 때 그만큼 실제로
        # 돌려준다.
        metrics = QFontMetrics(self.font())
        if self._max_lines > 1:
            return QSize(metrics.horizontalAdvance(self._full_text) + 4, self._shownHeight())
        return QSize(metrics.horizontalAdvance(self._full_text) + 4, metrics.height())

    def setElideMode(self, mode: Qt.TextElideMode) -> None:
        self._elide_mode = mode
        self._refresh()

    def setText(self, text: str) -> None:
        self._full_text = text
        if self._with_tip and not self._tip_when_elided:
            self.setToolTip(text)
        self._refresh()

    def text(self) -> str:
        return self._full_text

    def shownText(self) -> str:
        """현재 폭에서 화면에 그리는 글을 돌려준다 — 넘치면 줄인 글이고, 여러 줄이면 줄 바꿈 문자로 나뉜다."""
        if self._max_lines > 1:
            return QLabel.text(self)
        return self._current()[0]

    def isElided(self) -> bool:
        """보이는 글이 전체 글과 다른지(잘렸는지) 돌려준다 — 여러 줄로 나눠 다 보이면 잘린 것이 아니다."""
        if self._max_lines > 1:
            return self._cut
        return self._current()[1]

    def _current(self) -> tuple[str, bool]:
        """한 줄 라벨이 현재 폭에서 그릴 글과 잘렸는지를 돌려준다 — 폭이 그대로면 앞 결과를 쓴다.

        글 · 말줄임 방식 · 글꼴이 바뀌면 앞 결과를 버린다(`_refresh` · `changeEvent`).
        """
        width = self.width()
        if width != self._fit_width:
            self._fitted = self._fit(width)
            self._fit_width = width
        return self._fitted

    def _fit(self, width: int) -> tuple[str, bool]:
        """한 줄 라벨이 그 폭에서 그릴 글과 잘렸는지를 돌려준다."""
        shown = QFontMetrics(self.font()).elidedText(self._full_text, self._elide_mode, width)
        return shown, shown != self._full_text

    def setDetailTip(self, tip: str) -> None:
        """잘렸는지와 무관하게 늘 다는 툴팁(실패 사유 전문 · 구간 설명 등)을 정한다 — 빈 글이면 없앤다.

        잘렸을 때만 툴팁을 다는 라벨(`tip_when_elided`)에서 쓴다. 정한 툴팁이 있으면 그것이
        잘린 글의 툴팁을 대신한다.
        """
        self._detail_tip = tip
        self._syncElidedTip()

    def setElidedTip(self, tip: str) -> None:
        """잘렸을 때 전체 글 대신 달 툴팁을 정한다 — 빈 글이면 전체 글로 돌아간다.

        보이는 글이 긴 값의 일부일 때 쓴다 — 카드 둘째 줄은 확장자 앞까지 보이고 툴팁은 전체 파일
        이름이다(#703). 잘리지 않으면 툴팁을 달지 않는 것은 그대로다.
        """
        self._elided_tip = tip
        self._syncElidedTip()

    def toolTip(self) -> str:
        """현재 폭에 맞는 툴팁을 돌려준다.

        잘렸을 때만 툴팁을 다는 라벨은 폭이 바뀔 때 툴팁을 고치지 않으므로 물을 때 정한다(#232).
        """
        if not (self._with_tip and self._tip_when_elided):
            return super().toolTip()
        if self._detail_tip:
            return self._detail_tip
        return (self._elided_tip or self._full_text) if self.isElided() else ""

    def _syncElidedTip(self) -> None:
        """잘렸을 때만 툴팁을 다는 라벨이면 Qt가 읽는 툴팁 속성을 지금 표시에 맞춘다."""
        if self._with_tip and self._tip_when_elided:
            tip = self.toolTip()
            if tip != super().toolTip():
                self.setToolTip(tip)

    def enterEvent(self, event: QEnterEvent) -> None:
        """포인터가 들어오면 툴팁을 현재 폭에 맞춘다."""
        self._syncElidedTip()
        super().enterEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        """여러 줄 라벨만 줄을 다시 나눈다 — 한 줄 라벨은 그릴 때 현재 폭으로 줄인다.

        포인터가 위에 있는 한 줄 라벨은 툴팁도 맞춘다 — 들어감이 다시 오지 않아 넓힌 뒤 옛 툴팁이 뜰 수 있다.
        """
        super().resizeEvent(event)
        if self._max_lines > 1:
            self._applyWrap()
        elif self.underMouse():
            self._syncElidedTip()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() != QEvent.Type.FontChange:
            return
        self._fit_width = -1
        if self._max_lines > 1:
            # 글꼴이 바뀌면(QSS 글 크기) 같은 폭에서도 줄 수 · 줄 높이가 달라진다
            self._applyWrap(force=True)

    def paintEvent(self, event: QPaintEvent) -> None:
        """현재 폭으로 줄인 글을 `QLabel`과 같은 정렬 · 색으로 그린다 — 줄이지 않은 글은 `QLabel`이 그린다."""
        if self._max_lines > 1 or (shown := self.shownText()) == self._full_text:
            super().paintEvent(event)
            return
        align, force = visual_text_flags(shown, self.alignment())
        painter = QPainter(self)
        self.drawFrame(painter)
        self.style().drawItemText(
            painter,
            self._textRect(align),
            align.value | force.value,
            self.palette(),
            self.isEnabled(),
            shown,
            self.foregroundRole(),
        )
        painter.end()

    def _textRect(self, align: Qt.AlignmentFlag) -> QRect:
        """줄인 글을 그릴 사각형 — `QLabel`처럼 여백(margin)과 정렬 쪽 들여쓰기(indent)를 뺀다.

        Args:
            align: 글 방향까지 반영한 정렬(`QStyle.visualAlignment`)
        """
        margin, indent = self.margin(), self.indent()
        rect = self.contentsRect().adjusted(margin, margin, -margin, -margin)
        if indent < 0 and self.frameWidth():
            # 들여쓰기를 정하지 않은 라벨에 프레임이 있으면 QLabel은 "x" 폭의 절반을 들인다
            indent = self.fontMetrics().horizontalAdvance("x") // 2 - margin
        if indent > 0:
            left = indent if align & Qt.AlignmentFlag.AlignLeft else 0
            top = indent if align & Qt.AlignmentFlag.AlignTop else 0
            right = indent if align & Qt.AlignmentFlag.AlignRight else 0
            bottom = indent if align & Qt.AlignmentFlag.AlignBottom else 0
            rect.adjust(left, top, -right, -bottom)
        return rect

    def _refresh(self) -> None:
        """글 · 말줄임 방식이 바뀐 뒤 표시와 툴팁을 맞춘다."""
        if self._max_lines > 1:
            self._applyWrap(force=True)
            return
        self._fit_width = -1
        # 글이 그대로면 QLabel.setText는 아무것도 하지 않는다 — 말줄임 방식만 바뀐 때도 다시 그리게 한다
        super().setText(self._full_text)
        self.update()
        self._syncElidedTip()

    def _applyWrap(self, force: bool = False) -> None:
        """여러 줄 라벨의 글을 현재 폭으로 나눠 `QLabel`에 넣는다. 폭이 그대로면 `force`일 때만 한다."""
        width = self.width()
        if not force and width == self._last_elide_width:
            return
        self._last_elide_width = width
        # 보이는 글이 바뀌면 아래 QLabel.setText가 updateGeometry를 부른다 — 행 높이를 다시 받는다
        lines, self._cut = self._wrap(width)
        self._shown_height = self._wrappedHeight(lines)
        shown = "\n".join(lines)
        if shown != super().text():
            super().setText(shown)
        self._syncElidedTip()


class PathLabel(ElidingLabel):
    """카드 3행 경로 라벨 — **줄어드는 순서가 정해져 있다** (#245).

    ① 전체(축약형 원문) → ② 중간 폴더 접기(`뿌리/…/마지막폴더`, 마지막 폴더는
    온전) → ③ 마지막 폴더에만 ElideMiddle(접두 `뿌리/…/`는 고정) → ④ 아이콘만
    (이 단계는 ContentItemWidget._layoutPathLabel이 정한다). 파일이 실제로
    들어가는 곳은 **마지막 폴더**이므로 정보 가치가 낮은 중간 폴더부터 접고,
    마지막 폴더는 가장 늦게 잘린다 — 3행의 "정체를 살리고 맥락을 접는다"를
    경로 문자열 안에서도 지킨다. 중간 폴더가 하나뿐이어도 ②를 거친다.

    단계 정보는 `setPathParts()`로 받는다(문자열 분해는 app/widgets/widget.py의
    `path_display_parts` — 이 모듈은 위젯을 import할 수 없다). `text()`·
    `sizeHint()`는 항상 ① 기준이라 창을 넓히면 ①로 회복된다(되먹임 없음).
    `setText()`만 부르면(Designer 초기 문구 등) 단계 없이 기본 말줄임이다.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent, elide_mode=Qt.TextElideMode.ElideMiddle)
        self._prefix = ""
        self._last = ""

    def setPathParts(self, full: str, prefix: str, last: str) -> None:
        """①의 문자열 `full`, ②③의 고정 접두 `prefix`(`뿌리/…/`), 마지막 폴더 `last`."""
        self._prefix = prefix
        self._last = last
        super().setText(full)

    def setText(self, text: str) -> None:
        """단계 정보 없이 텍스트만 바꾸면 기본 ElidingLabel로 동작한다."""
        self._prefix = ""
        self._last = ""
        super().setText(text)

    def _fit(self, width: int) -> tuple[str, bool]:
        if not self._last:
            return super()._fit(width)
        metrics = QFontMetrics(self.font())
        folded = self._prefix + self._last
        if metrics.horizontalAdvance(self._full_text) <= width:
            shown = self._full_text  # ① 전체
        elif metrics.horizontalAdvance(folded) <= width:
            shown = folded  # ② 중간 폴더 접기 — 마지막 폴더 온전
        else:
            room = max(width - metrics.horizontalAdvance(self._prefix), 0)
            shown = self._prefix + metrics.elidedText(
                self._last, Qt.TextElideMode.ElideMiddle, room
            )  # ③
        return shown, shown != self._full_text


class TwoLineLabel(ElidingLabel):
    """두 문장(핵심 · 덧붙이는 글)을 한 줄에 잇거나 두 줄로 나눠 보이는 라벨 (#309).

    편집 창의 "구간 합이 영상보다 길다"는 알림에 쓴다. 첫 문장이 무슨 일인지를 말하고 둘째
    문장이 숫자(합 · 영상 길이)를 적는다. 한 문장이던 때에는 창을 좁히면 한 줄 말줄임이 뒤의
    숫자를 잘랐다.

    보이는 순서는 ① 한 줄 — 두 문장을 ``JOINER``로 잇는다 → ② 두 줄 — 문장마다 한 줄 →
    ③ 둘째 줄만 말줄임이다. 첫 줄은 어느 단계에서도 줄이지 않는다. 툴팁은 두 문장을 이은
    전체 글이다. ``tip_when_elided``이면 글이 다 보이지 않을 때(③ 말줄임, 또는 첫 줄이 폭보다
    넓을 때)만 단다 — ② 두 줄로 나눠도 다 보이면 툴팁이 없다(#626).

    높이는 글이 없어도 늘 두 줄만큼을 청한다 — 글이 생기고 사라져도, 한 줄에서 두 줄로 바뀌어도
    줄의 높이가 움직이지 않는다. 폭은 ``ElidingLabel``과 같다(최소는 작게, 바라는 폭은 한 줄로
    이은 글의 폭) — 여유가 생기면 한 줄로 돌아온다.
    """

    JOINER = " · "  # 한 줄일 때 두 문장을 잇는 글
    LINES = 2  # 청하는 높이의 줄 수

    def __init__(self, parent=None, tip_when_elided: bool = False) -> None:
        super().__init__(parent, tip_when_elided=tip_when_elided)
        self._head = ""
        self._tail = ""
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

    def setLines(self, head: str, tail: str) -> None:
        """두 문장을 넣는다 — head는 줄이지 않는 첫 문장, tail은 덧붙이는 글. 둘 다 비면 빈 라벨이다."""
        self._head = head
        self._tail = tail
        super().setText(self.JOINER.join(part for part in (head, tail) if part))

    def setText(self, text: str) -> None:
        """문장 하나만 넣으면 기본 ``ElidingLabel``로 동작한다."""
        self._head = text
        self._tail = ""
        super().setText(text)

    def minimumSizeHint(self) -> QSize:
        return QSize(super().minimumSizeHint().width(), self._linesHeight())

    def sizeHint(self) -> QSize:
        return QSize(super().sizeHint().width(), self._linesHeight())

    def _linesHeight(self) -> int:
        return QFontMetrics(self.font()).lineSpacing() * self.LINES

    def _fit(self, width: int) -> tuple[str, bool]:
        """그릴 글과 두 문장이 다 보이지 않는지를 돌려준다 — 두 줄로 나눈 것은 잘린 것이 아니다."""
        if not self._tail:
            return super()._fit(width)  # 문장 하나 — 기본 말줄임
        metrics = QFontMetrics(self.font())
        whole = self._full_text
        if metrics.horizontalAdvance(whole) <= width:
            return whole, False  # ① 한 줄
        # ② 두 줄 — 둘째 줄이 넘치면 ③ 그 줄만 줄인다. 첫 줄은 그대로 둔다.
        # 들어가는지는 한 줄로 이을지를 정할 때와 같은 잣대(글의 폭)로 직접 비교한다 —
        # elidedText에 맡기면 폭이 글의 폭과 꼭 같을 때도 줄이는 플랫폼이 있다(macOS)
        tail = self._tail
        if metrics.horizontalAdvance(tail) > width:
            tail = metrics.elidedText(tail, self._elide_mode, width)
        # 첫 줄은 줄이지 않으므로 폭보다 넓으면 라벨 끝에서 잘려 보인다 — 그것도 잘린 것이다
        cut = tail != self._tail or metrics.horizontalAdvance(self._head) > width
        return self._head + "\n" + tail, cut
