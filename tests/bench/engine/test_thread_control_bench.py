"""조정기 replay 벤치마크 — 기록한 sample 열을 `ThreadController`에 다시 넣는다 (#793).

`CVDV2_BENCH=1`일 때만 돈다(`tests/conftest.py`). replay(기록한 sample을 다시 넣어 결정이 같은지 보는 것)의
입력은 `tests/fixtures/thread_replay`(로컬 대역 서버 기록 — 치지직 데이터가 아님)다. 시계는 sample 시각이라
기기와 상관없이 같은 결정이 나와야 한다.

측정값(결정 열 · 연결 수 요약 · flip-flop 수 · 붕괴 분기에 들어간 횟수)은 junit 속성 `bench`(JSON)로만 내보낸다.
단언은 결정 열이 기록한 목표 열과 같다는 불변 조건 하나다. 버전 사이 비교는 저장소 밖에서 한다.
"""

import csv
import json
from collections.abc import Callable
from pathlib import Path

import pytest

import core.engine.thread_control as thread_control_module
from core.engine.thread_control import ThreadController

pytestmark = pytest.mark.filterwarnings(
    "ignore:record_property is incompatible:pytest.PytestWarning"
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "thread_replay"
SCENES = ("s2-calibrated", "s3-slowmix", "s4-drop", "s5-rise", "s6-throttle")
START_TARGET = 4  # 픽스처 머리의 시작 목표
CAP = 48  # 픽스처 머리의 목표 상한
LOW_THREADS = 4  # 이 수 아래인 시간을 따로 센다 — 시작 목표
FLIP_SECONDS = 30.0  # 이 안에 반대 방향으로 되돌린 결정을 flip-flop으로 센다(초)


def _rows(scene: str) -> list[tuple[float, float, int]]:
    with open(FIXTURES / f"{scene}.csv", encoding="utf-8") as handle:
        lines = [line for line in handle if not line.startswith("#")]
    return [
        (float(r["now"]), float(r["speed_mb"]), int(r["target"])) for r in csv.DictReader(lines)
    ]


class _CountingController(ThreadController):
    """붕괴 분기(줄이지 않고 바로 올려 보기 — #628)에 들어간 횟수를 센다."""

    def __init__(self, target: int, cap: int) -> None:
        super().__init__(target, cap)
        self.halvings = 0  # 이름은 버전 사이 비교를 위해 그대로 둔다(#628 전에는 절반으로 줄였다)

    def _hold(self, now: float, total_speed: float) -> None:
        before = self.collapse_count
        super()._hold(now, total_speed)
        # 붕괴 확정은 센 틱을 0으로 되돌린다 — 확정 직전 값이 확정 문턱에 닿아 있었다
        if before <= -(thread_control_module.COLLAPSE_TICKS - 1) and self.collapse_count == 0:
            self.halvings += 1


def _decisions(times: list[float], targets: list[int]) -> list[tuple[float, int, int]]:
    """목표가 바뀐 시각과 (앞 목표, 새 목표) 열."""
    changes = []
    previous = START_TARGET
    for now, target in zip(times, targets, strict=True):
        if target != previous:
            changes.append((now, previous, target))
            previous = target
    return changes


def _flip_flops(changes: list[tuple[float, int, int]]) -> int:
    """앞 결정과 반대 방향의 결정이 `FLIP_SECONDS` 안에 온 횟수."""
    count = 0
    for (then, old_a, new_a), (now, old_b, new_b) in zip(changes, changes[1:], strict=False):
        if now - then <= FLIP_SECONDS and (new_a > old_a) != (new_b > old_b):
            count += 1
    return count


@pytest.mark.parametrize("scene", SCENES)
def test_bench_thread_control_replay(
    record_property: Callable[[str, object], None], scene: str
) -> None:
    """기록한 sample 열을 조정기에 다시 넣으면 결정 열이 기록한 목표 열과 같아야 한다 (#793 · #557).

    픽스처(로컬 대역 서버 150초) sample 간격 1초, 시작 목표 4 · 상한 48
    -> sample마다의 목표 == 기록한 목표
    """
    rows = _rows(scene)
    controller = _CountingController(START_TARGET, CAP)
    times, targets = [], []
    for now, speed, _recorded in rows:
        controller.step(now, speed)
        times.append(now)
        targets.append(controller.target)

    changes = _decisions(times, targets)
    seconds = [now - before for before, now in zip([times[0] - 1.0, *times], times, strict=False)]
    # sample 하나가 대표하는 구간 동안 연결 수는 그 sample을 처리하기 전의 목표다
    held = [START_TARGET, *targets[:-1]]
    record_property(
        "bench",
        json.dumps(
            {
                "bench": "E1",
                "scene": scene,
                "samples": len(rows),
                "decisions": [[now, old, new] for now, old, new in changes],
                "scale_up": sum(1 for _, old, new in changes if new > old),
                "scale_down": sum(1 for _, old, new in changes if new < old),
                "threads_max": max(targets),
                "threads_min": min(targets),
                "threads_avg": round(
                    sum(t * s for t, s in zip(held, seconds, strict=True)) / sum(seconds), 2
                ),
                "below_4_s": round(
                    sum(s for t, s in zip(held, seconds, strict=True) if t < LOW_THREADS), 1
                ),
                "at_1_s": round(sum(s for t, s in zip(held, seconds, strict=True) if t == 1), 1),
                "flip_flops": _flip_flops(changes),
                "halvings": controller.halvings,
            },
            sort_keys=True,
        ),
    )

    assert targets == [target for *_, target in rows]
