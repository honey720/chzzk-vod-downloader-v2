"""헤더바 2줄의 상태 필터 선택 칸 — 상태마다 한 줄(개수 포함)인 공용 선택 칸 (#710).

칩 여섯 개 줄(전체 · 대기 · 진행 · 일시정지 · 완료 · 실패)을 선택 칸 하나로 바꿨다. 펼침 · 키보드(F4 · Space ·
Alt+화살표 · 다시 누르면 닫힘) · 초점 규칙은 공용 선택 칸(`ChoiceCombo`)이 그대로 맡고, 이 클래스는 뷰모델과
잇는 일만 더한다. 모양은 전역 QSS가 정한다 — 「전체」가 아닐 때 세우는 `filtered` 속성으로 필터가 걸린 것을
닫힌 칸 글의 강조색으로 보인다. 실패 카드가 있으면 펼친 메뉴의 「실패」 줄 글을 실패 색으로 칠한다.

고른 필터는 유저만 바꾼다 — 카드를 추가해 그 카드가 지금 필터에 가려져도 앱이 필터를 바꾸지 않는다(#710).
"""

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QComboBox, QWidget

import app.theme as theme
from app.viewmodels.card_order import FILTER_KEYS
from app.widgets.choice_combo import ChoiceCombo

# 칸 폭을 잡는 개수 — 세 자리까지는 숫자가 바뀌어도 칸 폭 · 창 최소폭이 그대로다(옛 칩 드롭다운과 같다, #651)
COUNT_RESERVE = 999


class StatusFilterCombo(ChoiceCombo):
    """상태 필터 선택 칸 — 닫힌 칸 글은 「고른 상태 개수」, 펼치면 상태마다 「이름 개수」 한 줄 (#710).

    줄 차례는 `FILTER_KEYS`이고 줄 값(`itemData`)은 그 키다. 고른 줄은 뷰모델(`CardOrder`)의 필터를 따른다 —
    뷰모델이 바뀌면 시그널 없이 고른 줄만 옮긴다. 이미 고른 상태를 다시 골라도 필터는 그대로다(옛 칩의
    「다시 누르면 전체」는 선택 칸에 맞지 않는다 — 옛 좁은 폭 드롭다운과 같다).

    폭은 가장 긴 「이름 999」가 들어가는 고정 폭이다(`applyWidth`) — 숫자가 바뀌어도 정렬 · 선택 버튼이 움직이지
    않는다. 숫자는 뷰모델이 세어 둔 값만 읽는다(카드 목록을 돌지 않는다).
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._order = None
        self.setProperty("filtered", False)
        for key in FILTER_KEYS:
            self.addItem("", key)
        self.activated.connect(self._pick)

    def names(self) -> dict[str, str]:
        """상태 키 → 보이는 상태 이름(번역)."""
        return {
            "all": self.tr("All"),
            "waiting": self.tr("Waiting"),
            "running": self.tr("In progress"),
            "paused": self.tr("Paused"),
            "finished": self.tr("Finished"),
            "failed": self.tr("Failed"),
        }

    def bind(self, order) -> None:
        """순서 뷰모델과 잇는다 — 숫자 · 고른 필터가 바뀔 때마다 다시 쓴다."""
        self._order = order
        order.countsChanged.connect(self._refreshCounts)
        order.filterChanged.connect(self._refreshChosen)
        self.applyWidth()
        self._refreshCounts()
        self._refreshChosen()

    def keyAt(self, row: int) -> str:
        """그 줄의 상태 키."""
        return self.itemData(row)

    def filterKey(self) -> str:
        """지금 고른 줄의 상태 키."""
        return self.keyAt(self.currentIndex())

    def applyWidth(self) -> None:
        """가장 긴 「이름 999」가 들어가는 폭으로 고정한다 — 글꼴 · 번역이 바뀌면 다시 부른다.

        줄 글을 잠시 세 자리 글로 바꿔 `sizeHint`를 재고 지금 숫자로 되돌린다. 시그널은 막는다 — 고른 줄 ·
        펼친 메뉴 글이 바뀌지 않는다.
        """
        names = self.names()
        with QSignalBlocker(self), QSignalBlocker(self.model()):
            shown = [self.itemText(row) for row in range(self.count())]
            for row, key in enumerate(FILTER_KEYS):
                self.setItemText(row, f"{names[key]} {COUNT_RESERVE}")
            policy = self.sizeAdjustPolicy()
            self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
            self.ensurePolished()
            width = self.sizeHint().width()
            self.setSizeAdjustPolicy(policy)
            for row, text in enumerate(shown):
                self.setItemText(row, text)
        self.setFixedWidth(width)

    def _refreshCounts(self) -> None:
        """줄마다 「이름 개수」를 쓰고 실패 카드가 있으면 「실패」 줄을 실패 색으로 — 고른 줄은 그대로다."""
        counts = self._order.counts()
        names = self.names()
        for row, key in enumerate(FILTER_KEYS):
            self.setItemText(row, f"{names[key]} {counts[key]}")
        failed = FILTER_KEYS.index("failed")
        tone = "stateFailed" if counts["failed"] else ""
        if self.menuTone(failed) != tone:
            self.setMenuTone(failed, tone)

    def _refreshChosen(self) -> None:
        """뷰모델의 필터로 고른 줄을 옮기고 「전체」가 아니면 `filtered` 속성을 세운다."""
        key = self._order.filterKey()
        row = FILTER_KEYS.index(key)
        if row != self.currentIndex():
            with QSignalBlocker(self):
                self.setCurrentIndex(row)
        filtered = key != "all"
        if self.property("filtered") != filtered:
            self.setProperty("filtered", filtered)
            theme.repolish(self)

    def _pick(self, row: int) -> None:
        """메뉴 · 키보드로 고른 줄을 필터로 — 이미 고른 필터면 바꾸지 않는다."""
        key = self.keyAt(row)
        if key != self._order.filterKey():
            self._order.setFilter(key)
