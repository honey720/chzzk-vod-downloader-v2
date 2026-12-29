"""워커 스레드가 Qt 객체를 안전하게 쓰는 도구 — 메인 스레드 부르기 · 풀 일 시작 (#564) · 종료 때 시그널 막기 (#928).

워커 스레드가 QWidget · QObject의 파이썬 참조를 들면, 다른 참조가 먼저 풀렸을 때 마지막 참조가
워커에 남는다. 워커가 그 참조를 놓는 순간 객체가 **워커 스레드에서** 지워진다 — QWidget이면
프로세스가 접근 위반으로 죽는다(메인 스레드가 이벤트를 처리하지 않고 기다리는 동안에도 죽는다).

- `MainCall` — 워커가 결과를 넘길 곳. 대상을 약한 참조로만 들고, 부르기는 메인 스레드에서 한다.
  대상이 그사이 지워졌으면 부르지 않는다
- `start_job` — `job.run()`을 풀 스레드에서 돌린다. 풀 스레드가 일을 다 쓴 뒤 메인 스레드가 마지막
  참조를 놓는다

두 도구의 중계 객체는 처음 쓸 때 메인 스레드에서 만들고 지우지 않는다 — 워커가 그것의 참조를 놓아도
지워지지 않는다.

앱이 끝날 때는 `QApplication`과 함께 Qt 객체가 모두 지워진다. 그동안 워커 스레드가 시그널을 내면
지워지는 객체에 접근해 프로세스가 죽는다 (#928). 워커 스레드의 시그널은 모두 `emit_from_worker`로 내고,
이벤트 루프가 끝나면 `close_worker_signals`로 막는다.
"""

import itertools
import logging
import threading
import weakref
from collections.abc import Callable
from typing import Protocol

import shiboken6
from PySide6.QtCore import QObject, QThreadPool, Signal


logger = logging.getLogger(__name__)

# 닫을 때 이미 내고 있는 시그널을 기다리는 한도(초) — 큐에 넣기만 하므로 보통 1ms 안에 끝난다
CLOSE_WAIT_SECONDS = 1.0


class _SignalGate:
    """워커 스레드의 시그널이 지나는 문 — 닫은 뒤에는 시그널을 버린다 (#928).

    잠금은 상태를 고치는 동안만 쥔다. 메인 스레드에서 낸 시그널은 받는 쪽이 그 자리에서 불리고, 그 안에서
    다시 시그널을 내거나 다른 워커를 기다릴 수 있다. 잠금은 같은 스레드가 다시 얻을 수 있는 `RLock`이다 —
    잠금을 쥔 사이 가비지 컬렉터가 돌아 객체의 끝맺음 함수가 시그널을 낼 수 있다.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition(threading.RLock())
        self._closed = False
        self._emitting: list[int] = []  # 지금 시그널을 내는 스레드의 id — 겹쳐 내면 여러 번 든다

    def emit(self, emit: Callable[..., object], *args: object) -> None:
        """열려 있으면 `emit(*args)`를 부른다. 닫혔으면 버린다."""
        me = threading.get_ident()
        with self._changed:
            if self._closed:
                return
            self._emitting.append(me)
        try:
            emit(*args)
        finally:
            with self._changed:
                self._emitting.remove(me)
                self._changed.notify_all()

    def close(self, seconds: float) -> bool:
        """닫고, 다른 스레드가 이미 내고 있는 시그널이 끝나기를 기다린다. 한도 안에 끝났으면 True."""
        me = threading.get_ident()
        with self._changed:
            self._closed = True
            return self._changed.wait_for(
                lambda: all(thread == me for thread in self._emitting), seconds
            )


_gate = _SignalGate()


def emit_from_worker(emit: Callable[..., object], *args: object) -> None:
    """워커 스레드에서 시그널을 낸다 — 앱이 끝나는 중이면 버린다 (#928).

    워커 스레드에서 불릴 수 있는 emit은 모두 이것으로 낸다. 메인 스레드에서 불러도 된다. `emit`이 낸
    예외는 그대로 나간다.

    Args:
        emit: 시그널의 `emit` — 예: `self.finished.emit`
    """
    _gate.emit(emit, *args)


def close_worker_signals() -> None:
    """워커 스레드의 시그널을 막는다 — `app.exec()`가 끝난 바로 뒤, Qt 객체가 지워지기 전에 한 번 부른다 (#928).

    이미 내고 있는 시그널은 `CLOSE_WAIT_SECONDS`까지 기다린다. 다시 열지 않는다.
    """
    if not _gate.close(CLOSE_WAIT_SECONDS):
        logger.warning("A worker signal did not finish in %.0f s", CLOSE_WAIT_SECONDS)


class _Job(Protocol):
    """풀 스레드에서 돌릴 일 — `run()` 하나."""

    def run(self) -> None: ...


class _Relay(QObject):
    """워커 스레드의 부르기를 메인 스레드로 넘기고, 풀 일의 참조를 들고 있는다.

    시그널은 워커 스레드에서 나고, 이 객체(메인 스레드)의 바운드 메서드가 큐로 받는다.
    """

    called = Signal(object, str, object)  # (대상 약한 참조, 메서드 · 시그널 이름, 인자 튜플)
    released = Signal(int)  # 풀 스레드가 그 번호의 일을 다 썼다

    def __init__(self) -> None:
        super().__init__()
        self._held: dict[int, object] = {}  # 번호 → 도는 일. 풀 스레드가 놓을 때까지 든다
        self._numbers = itertools.count()
        self.called.connect(self._onCalled)
        self.released.connect(self._onReleased)

    def hold(self, job: object) -> int:
        """일을 들고 그 번호를 돌려준다 — 메인 스레드."""
        number = next(self._numbers)
        self._held[number] = job
        return number

    def held(self, number: int) -> object:
        """번호의 일 — 풀 스레드가 읽는다. 놓기 전이라 늘 있다."""
        return self._held[number]

    def heldCount(self) -> int:
        """아직 풀 스레드가 놓지 않은 일의 수."""
        return len(self._held)

    def _onCalled(self, target: weakref.ref, name: str, args: tuple) -> None:
        """메인 스레드 — 대상이 살아 있으면 그 메서드를 부르거나 그 시그널을 낸다."""
        obj = target()
        if obj is None or not shiboken6.isValid(obj):
            return  # 결과가 오기 전에 대상이 지워졌다 — 버린다
        member = getattr(obj, name)
        emit: Callable[..., None] | None = getattr(member, "emit", None)
        (emit or member)(*args)

    def _onReleased(self, number: int) -> None:
        """메인 스레드 — 풀 스레드가 다 쓴 일을 놓는다. 마지막 참조면 여기(메인)에서 지워진다."""
        self._held.pop(number, None)


_relay: _Relay | None = None  # 처음 쓸 때 메인 스레드에서 만든다


def _the_relay() -> _Relay:
    """중계 객체 — 없으면 만든다. 메인 스레드에서만 부른다(만든 스레드가 받는 스레드다)."""
    global _relay
    if _relay is None or not shiboken6.isValid(_relay):
        _relay = _Relay()
    return _relay


class MainCall:
    """워커 스레드가 메인 스레드의 객체에 결과를 넘기는 값 — 대상을 강하게 잡지 않는다.

    메인 스레드에서 만들어 워커에 넘긴다. 워커는 `call(name, *args)`로 대상의 메서드를 부르거나
    시그널을 낸다(이름이 시그널이면 emit). 실제 부르기는 메인 스레드에서 하고, 그때 대상이
    지워졌으면(파이썬 참조가 다 풀렸거나 Qt가 지웠으면) 하지 않는다. 인자는 그대로 메인 스레드로
    가므로 Qt 객체를 싣지 않는다.
    """

    __slots__ = ("_relay", "_target")

    def __init__(self, target: QObject) -> None:
        self._target = weakref.ref(target)
        self._relay = _the_relay()

    def __call__(self, name: str, *args: object) -> None:
        """대상의 `name`을 메인 스레드에서 `args`로 부르게 한다 — 어느 스레드에서 불러도 된다.

        앱이 끝나는 중이면(`close_worker_signals` 뒤) 버린다.
        """
        try:
            emit_from_worker(self._relay.called.emit, self._target, name, args)
        except RuntimeError:
            pass  # 앱이 끝나 중계 객체가 지워졌다


def start_job(pool: QThreadPool, job: _Job) -> None:
    """`job.run()`을 풀 스레드에서 돌린다 — 일의 마지막 참조는 메인 스레드에서 놓는다.

    메인 스레드에서 부른다. 일이 내는 결과 시그널을 받은 쪽이 참조를 먼저 놓아도, 중계 객체가
    풀 스레드가 다 쓸 때까지 들고 있다가 메인 스레드에서 놓는다. `pool.start(lambda: job.run())`은
    풀 스레드가 마지막 참조를 놓을 수 있어 일(QObject)이 풀 스레드에서 지워진다.
    """
    relay = _the_relay()
    number = relay.hold(job)

    def run() -> None:
        held = relay.held(number)
        try:
            held.run()  # type: ignore[attr-defined]
        finally:
            del held  # 놓은 뒤에 알린다 — 알림을 받은 메인이 마지막 참조를 놓는다
            try:
                emit_from_worker(relay.released.emit, number)
            except RuntimeError:
                pass  # 앱이 끝나 중계 객체가 지워졌다

    pool.start(run)


def held_job_count() -> int:
    """풀 스레드가 아직 놓지 않은 일의 수 — 테스트가 다 끝났는지 본다."""
    return 0 if _relay is None or not shiboken6.isValid(_relay) else _relay.heldCount()
