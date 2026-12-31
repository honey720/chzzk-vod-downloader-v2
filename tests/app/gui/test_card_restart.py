"""앱 프로세스를 강제로 끝낸 뒤 다시 켜도 마지막 변경까지 남는지 — 실제 앱 프로세스로 잰다 (#228)."""

from pathlib import Path

from app.system.process_identity import end_process
from tests.app.gui.test_single_instance import _holder, start  # noqa: F401 — 픽스처를 함께 쓴다
from tests.support.card_db import saved_cards, saved_history


def _kill(app, home: Path) -> None:
    """앱을 강제로 끝낸다 — 창 닫기 처리가 돌지 않는다."""
    assert end_process(_holder(home).process)
    app.finish()


def _cards(app) -> list[str]:
    """목록의 카드 — 되살리기가 끝난 뒤의 「제목:상태:파일 이름」."""
    app.tell("cards")
    return (app.said("cards") or [app.line("cards")])[-1].split()[1:]


def test_last_change_survives_a_kill(start, tmp_path: Path) -> None:  # noqa: F811
    """강제로 끝낸 앱을 다시 켜면 끝내기 직전의 변경까지 목록에 있어야 한다.

    A · B · C 추가 -> 강제 종료 · 다시 켬 -> 셋. B 지움 · A 이름 바꿈 · C 받기 시작 -> 강제 종료 · 다시 켬
    -> A(새 이름) · C(대기), 끝나지 않은 이력 1행
    """
    home = tmp_path / "home"
    first = start()
    first.line("ready")
    first.tell("card-add")
    _kill(first, home)

    second = start()
    second.line("ready")
    assert [card.split(":")[0] for card in _cards(second)] == ["A", "B", "C"]
    second.tell("card-change")
    _kill(second, home)
    [database] = home.rglob("cvdv2.db")
    assert [(card["title"], card["state"]) for card in saved_cards(database)] == [
        ("A", "waiting"),
        ("C", "paused"),
    ]

    third = start()
    third.line("ready")
    assert _cards(third) == ["A:WAITING:renamed", "C:WAITING:"]
    [row] = saved_history(database)
    assert (row["title"], row["ended_at"], row["result"]) == ("C", None, None)
