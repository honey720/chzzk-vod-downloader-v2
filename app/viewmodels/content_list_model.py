"""카드 목록 데이터 저장소 — Qt 모델 아님 (#226).

`QAbstractListModel`을 상속하던 예전 버전은 `beginInsertRows`/`dataChanged`
등 Qt 아이템뷰 시그널을 통째로 물려받았는데, `content/view.py`가 그중
`rowsInserted`/`dataChanged`/`layoutChanged`를 전부 전체 재스캔 한 메서드에
연결해뒀었다 — 삽입·진행률 갱신마다 기존 카드 전체를 다시 훑는 원인이었다
(#208 실측: 카드 1000개 삽입 34.5초, `updateWidgets()`를 신규 행만 갱신하도록
패치해도 15%만 개선 — 진짜 원인은 `QListView`+`setIndexWidget()` 자체였다).

클래스 이름은 유지한다 — `QListView`를 더 상속하지 않지만, `app/widgets/card_list.py`가
여전히 카드의 순서 있는 컬렉션+변경 통지라는 같은 역할로 이 클래스를 쓰고,
이름을 바꾸면 번역 컨텍스트(`tr()`)·`project.json` lupdate 스캔 대상까지
갈아엎어야 한다(이 프로젝트에 기록된 함정) — 이번 변경 범위 밖이다.
"""

from PySide6.QtCore import QObject, Signal

from app.viewmodels.content_item import ContentItem


class ContentListModel(QObject):
    # 삽입/삭제/변경마다 해당 아이템 하나만 실어 보낸다 — 구독자(view)가
    # 자기 딕셔너리로 O(1) 조회해 그 위젯만 만지도록 강제하는 설계다.
    # 리스트 전체를 다시 훑을 근거(row/index)를 아예 안 준다.
    itemInserted = Signal(object)
    itemRemoved = Signal(object)
    itemChanged = Signal(object)
    # 되살릴 수 있게 들고 있던 지운 카드를 놓았다(#561) — 되돌리기 한도를 넘었거나 새 지우기가 되살리기를 지웠다.
    # 목록은 그 카드의 위젯을 그제야 지운다
    itemReleased = Signal(object)
    # 여러 장을 한 번에 넣거나 빼기 시작했다(True) · 끝났다(False) (#561 — 선택 지우기 · 되살리기). 구독자는 그동안
    # 카드마다 하던 다시 맞추기(목록 레이아웃 · 칩 숫자 알림)를 끝에 한 번으로 모은다. 겹쳐 불러도 바깥 한 쌍만 낸다
    bulkChanged = Signal(bool)
    # 저장된 카드를 한 묶음 넣기 시작했다(True) · 끝났다(False). `bulkChanged`와 달리 사용자가 목록을 쓰는
    # 중에 이어서 온다 — 구독자는 카드를 숨기지 않고, 보이는 카드와 초점 · 누르던 버튼을 그대로 둔다
    fillChanged = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.items: list[ContentItem] = []
        # 지웠지만 되살릴 수 있는 카드(#561) — 목록이 위젯을 지우지 않고 들고 있는다
        self._kept: set[ContentItem] = set()
        self._bulk = 0  # 여러 장 작업의 겹친 수

    def beginBulk(self) -> None:
        """여러 장 작업을 시작한다 — `endBulk`와 짝으로 부른다."""
        self._bulk += 1
        if self._bulk == 1:
            self.bulkChanged.emit(True)

    def endBulk(self) -> None:
        """여러 장 작업을 끝낸다."""
        self._bulk -= 1
        if self._bulk == 0:
            self.bulkChanged.emit(False)

    def inBulk(self) -> bool:
        """여러 장 작업 중인지."""
        return self._bulk > 0

    def beginFill(self) -> None:
        """저장된 카드 한 묶음을 넣기 시작한다 — 이벤트 루프로 돌아가기 전에 `endFill`을 부른다."""
        self.fillChanged.emit(True)

    def endFill(self) -> None:
        """저장된 카드 한 묶음을 다 넣었다."""
        self.fillChanged.emit(False)

    def rowCount(self) -> int:
        return len(self.items)

    def itemAt(self, row: int) -> ContentItem | None:
        if 0 <= row < len(self.items):
            return self.items[row]
        return None

    def addItem(self, item: ContentItem, row: int | None = None) -> None:
        """실제 ContentItem을 바로 모델에 삽입"""
        if row is None:
            row = self.rowCount()  # 항상 맨 끝에 삽입하거나, 필요한 위치를 row로 지정
        self.items.insert(row, item)
        self._kept.discard(item)
        self.itemInserted.emit(item)

    def removeRows(self, row: int, count: int = 1, keep: bool = False) -> None:
        """아이템 삭제 — 제거된 아이템별로 itemRemoved를 낸다.

        Args:
            keep: 참이면 되살릴 수 있게 들고 있는다(#561) — 목록이 위젯을 지우지 않는다.
                놓을 때는 `release`를 부른다
        """
        removed = self.items[row : row + count]
        del self.items[row : row + count]
        for item in removed:
            if keep:
                self._kept.add(item)
            self.itemRemoved.emit(item)

    def isKept(self, item: ContentItem) -> bool:
        """지웠지만 되살릴 수 있게 들고 있는 카드인지."""
        return item in self._kept

    def release(self, items) -> None:
        """들고 있던 지운 카드를 놓는다 — 놓은 카드마다 itemReleased를 낸다. 목록에 있는 카드는 그대로 둔다."""
        for item in items:
            if item in self._kept:
                self._kept.discard(item)
                self.itemReleased.emit(item)

    def getRow(self, item: ContentItem) -> int | None:
        """ContentItem 객체의 row 찾기"""
        try:
            return self.items.index(item)
        except ValueError:
            return None

    def rowAt(self, position: float) -> int:
        """추가된 차례가 `position`인 카드를 넣을 행 — 자리가 더 뒤인 카드 바로 앞이다 (#228)."""
        row = len(self.items)
        while row and (self.items[row - 1].position or 0.0) > position:
            row -= 1
        return row

    def isEmpty(self) -> bool:
        return len(self.items) == 0

    def notifyChanged(self, item: ContentItem) -> None:
        """아이템 필드가 바뀌었으니 그 위젯만 갱신하라고 알린다(진행률 등)."""
        self.itemChanged.emit(item)
