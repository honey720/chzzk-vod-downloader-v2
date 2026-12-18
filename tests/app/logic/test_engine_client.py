"""엔진 대리(EngineClient)의 통지 거르기 · 상태 거울 테스트 (#812).

전송은 보낸 명령 줄을 적고 테스트가 넣은 통지 줄을 돌려주는 대역으로 바꾼다. 통지는 대리의 읽기
스레드가 넘긴다 — 테스트는 그 시도의 ended까지 기다린 뒤 잰다.
"""

import queue
import threading

from app.download.engine_client import ENGINE_STOPPED_KEY, EngineClient
from app.download.task import DownloadTask
from core.models.download_data import DownloadData
from core.models.download_state import DownloadState
from core.models.engine_wire import (
    EndedNotice,
    Notice,
    PauseCommand,
    ProgressNotice,
    RejectedNotice,
    StateNotice,
    SubmitCommand,
    decode,
    encode,
)
from core.models.events import DownloadCounters, ProgressEvent

WAIT = 5.0  # 통지를 기다리는 한도(초)


class _Transport:
    """명령 줄을 적고, 넣어 둔 통지 줄을 차례로 돌려주는 전송 대역."""

    handover = None

    def __init__(self) -> None:
        self.sent: list = []
        self.lines: queue.Queue[str | None] = queue.Queue()

    def send(self, line: str) -> None:
        self.sent.append(decode(line))

    def receive(self) -> str | None:
        try:
            return self.lines.get(timeout=WAIT)
        except queue.Empty:
            return None  # 넣을 통지가 끝났다 — 읽기 스레드를 끝낸다

    def push(self, notice: Notice) -> None:
        self.lines.put(encode(notice))


class _Item:
    """ContentItem 대역 — 받은 상태만 적는다."""

    def __init__(self) -> None:
        self.downloadState = DownloadState.WAITING

    def setDownloadState(self, state: DownloadState) -> None:
        self.downloadState = state


class _Logger:
    """DownloadLogger 대역 — 아무것도 쓰지 않는다."""

    def __getattr__(self, name: str):  # noqa: ANN204
        return lambda *args, **kwargs: None


def _data() -> DownloadData:
    return DownloadData(
        base_url="https://example.invalid/a.m3u8",
        vod_url="https://chzzk.naver.com/video/1",
        output_path="unused.mp4",
        resolution=144,
        content_type="m3u8",
    )


def _client() -> tuple[EngineClient, _Transport]:
    transport = _Transport()
    return EngineClient(lambda: transport), transport


def _progress(job: str, attempt: int, seq: int, downloaded: int) -> ProgressNotice:
    return ProgressNotice(
        job=job,
        attempt=attempt,
        seq=seq,
        downloaded=downloaded,
        total=100,
        speed=None,
        active=None,
        counters=DownloadCounters(),
    )


def test_client_drops_notices_of_an_attempt_it_did_not_submit() -> None:
    """대리가 제출하지 않은 시도의 통지는 콜백에 넘기지 않아야 한다.

    제출 1번(attempt 1) → progress(attempt 2, 받은 값 99) · progress(attempt 1, 받은 값 10) · ended
    -> 진행 콜백이 받은 값 == [10]
    """
    client, transport = _client()
    data = _data()
    received: list[ProgressEvent] = []
    job = client.submit(data.content, data=data, on_progress=received.append)
    content_id = data.content.id

    transport.push(_progress(content_id, 2, 1, 99))
    transport.push(_progress(content_id, 1, 1, 10))
    transport.push(EndedNotice(job=content_id, attempt=1, seq=2, how="finished"))

    assert job.wait(WAIT)
    assert [event.downloaded_size for event in received] == [10]


def test_client_drops_a_notice_whose_seq_does_not_rise() -> None:
    """한 시도 안에서 seq가 오르지 않은 통지는 버려야 한다.

    제출 → progress seq 2(받은 값 20) · seq 1(10) · seq 2(21) · seq 3(30) · ended seq 4
    -> 진행 콜백이 받은 값 == [20, 30]
    """
    client, transport = _client()
    data = _data()
    received: list[ProgressEvent] = []
    job = client.submit(data.content, data=data, on_progress=received.append)
    content_id = data.content.id

    for seq, downloaded in ((2, 20), (1, 10), (2, 21), (3, 30)):
        transport.push(_progress(content_id, 1, seq, downloaded))
    transport.push(EndedNotice(job=content_id, attempt=1, seq=4, how="finished"))

    assert job.wait(WAIT)
    assert [event.downloaded_size for event in received] == [20, 30]


def test_client_numbers_each_submit_of_one_content_as_a_new_attempt() -> None:
    """같은 컨텐츠를 두 번 제출하면 시도 번호가 1 · 2로 오른 제출 명령을 보내야 한다.

    같은 data로 제출 2번
    -> 보낸 명령 == [submit(attempt 1), submit(attempt 2)], 둘 다 job == content.id
    """
    client, transport = _client()
    data = _data()

    client.submit(data.content, data=data)
    client.submit(data.content, data=data)

    assert [type(command) for command in transport.sent] == [SubmitCommand, SubmitCommand]
    assert [(command.job, command.attempt) for command in transport.sent] == [
        (data.content.id, 1),
        (data.content.id, 2),
    ]


def test_mirror_returns_to_the_engine_state_after_a_rejected_pause() -> None:
    """엔진이 일시정지를 거절하면 거울이 뒤따르는 state 통지의 상태로 돌아와야 한다.

    DownloadTask 시작 → 제출 · attach → task.pause()(거울 PAUSED, pause 명령 보냄)
    → rejected(pause, RUNNING) · state(RUNNING) · ended
    -> pause 직후 거울 == PAUSED, 보낸 명령 끝 == pause, 끝난 뒤 거울 == RUNNING · 카드 == RUNNING
    """
    client, transport = _client()
    data = _data()
    item = _Item()
    task = DownloadTask(data, item, _Logger())
    task.start()
    job = client.submit(data.content, data=data)
    task.attach(job)
    content_id = data.content.id

    assert task.pause()
    paused = task.state
    transport.push(
        RejectedNotice(job=content_id, attempt=1, command="pause", state=DownloadState.RUNNING)
    )
    transport.push(StateNotice(job=content_id, attempt=1, seq=1, state=DownloadState.RUNNING))
    transport.push(EndedNotice(job=content_id, attempt=1, seq=2, how="stopped"))

    assert job.wait(WAIT)
    assert paused == DownloadState.PAUSED
    assert isinstance(transport.sent[-1], PauseCommand)
    assert task.state == DownloadState.RUNNING
    assert item.downloadState == DownloadState.RUNNING


def test_mirror_keeps_the_command_state_until_every_command_is_answered() -> None:
    """보낸 명령의 답이 다 오기 전의 state 통지는 거울에 옮기지 않아야 한다.

    시작 → pause(명령 1) → resume(명령 2) → state(PAUSED, 명령 1의 답) 뒤 확인 → state(RUNNING) · ended
    -> 첫 답 뒤 거울 == RUNNING(resume이 둔 상태), 끝난 뒤 거울 == RUNNING
    """
    client, transport = _client()
    data = _data()
    task = DownloadTask(data, _Item(), _Logger())
    task.start()
    job = client.submit(data.content, data=data)
    task.attach(job)
    content_id = data.content.id
    first_answered = threading.Event()
    seen: list[DownloadState] = []

    task.pause()
    task.resume()
    original = job._take_state

    def take(state: DownloadState) -> None:
        original(state)
        if not first_answered.is_set():
            seen.append(task.state)
            first_answered.set()

    job._take_state = take
    transport.push(StateNotice(job=content_id, attempt=1, seq=1, state=DownloadState.PAUSED))
    assert first_answered.wait(WAIT)
    transport.push(StateNotice(job=content_id, attempt=1, seq=2, state=DownloadState.RUNNING))
    transport.push(EndedNotice(job=content_id, attempt=1, seq=3, how="stopped"))

    assert job.wait(WAIT)
    assert seen == [DownloadState.RUNNING]
    assert task.state == DownloadState.RUNNING


def test_command_made_while_an_answer_is_applied_is_not_overwritten_by_that_answer() -> None:
    """거울에 답을 옮기는 도중에 누른 일시정지는 그 답에 덮이지 않아야 한다.

    시작 → 일시정지 · 재개(명령 둘) → state(PAUSED) → state(RUNNING) 반영이 거울 adopt 안에서 멈춤 →
    그동안 다른 스레드가 task.pause() → adopt를 풂 → ended
    -> 끝난 뒤 거울 == PAUSED, 보낸 명령 끝 == pause
    """
    client, transport = _client()
    data = _data()
    task = DownloadTask(data, _Item(), _Logger())
    task.start()
    job = client.submit(data.content, data=data)
    task.attach(job)
    content_id = data.content.id
    entered = threading.Event()
    go = threading.Event()
    real_adopt = data.model.adopt

    def adopt(state: DownloadState) -> bool:
        if state == DownloadState.RUNNING:
            entered.set()
            go.wait(WAIT)
        return real_adopt(state)

    data.model.adopt = adopt
    task.pause()
    task.resume()
    transport.push(StateNotice(job=content_id, attempt=1, seq=1, state=DownloadState.PAUSED))
    transport.push(StateNotice(job=content_id, attempt=1, seq=2, state=DownloadState.RUNNING))
    assert entered.wait(WAIT)
    pauser = threading.Thread(target=task.pause)
    pauser.start()
    pauser.join(0.5)  # 같은 잠금이면 adopt가 끝날 때까지 끝나지 않는다
    go.set()
    pauser.join(WAIT)
    transport.push(EndedNotice(job=content_id, attempt=1, seq=3, how="stopped"))

    assert job.wait(WAIT)
    assert task.state == DownloadState.PAUSED
    assert isinstance(transport.sent[-1], PauseCommand)


def _unlaunchable() -> _Transport:
    raise FileNotFoundError("engine executable not found")  # Popen이 내는 OSError


def test_launch_failure_reports_the_attempt_failed_from_another_thread() -> None:
    """전송 공장이 OSError를 내면 그 시도는 다른 스레드에서 실패 · ended로 끝나야 한다.

    전송 공장이 FileNotFoundError → 제출 1번 → 정지 명령
    -> 키 콜백 1번(키 "Engine stopped"), 콜백을 부른 스레드 != 제출한 스레드, wait() 참
    """
    client = EngineClient(_unlaunchable)
    data = _data()
    failures: list[tuple[str | None, int]] = []
    failed = threading.Event()

    def on_failed_key(key: str | None, counters: DownloadCounters | None) -> None:
        failures.append((key, threading.get_ident()))
        failed.set()

    job = client.submit(data.content, data=data, on_failed_key=on_failed_key)
    job.run_command("stop", lambda: True, always=True)  # 엔진이 없으면 명령은 버린다

    assert job.wait(WAIT)
    assert failed.wait(WAIT)
    assert [key for key, _thread in failures] == [ENGINE_STOPPED_KEY]
    assert failures[0][1] != threading.get_ident()


def test_launch_failure_ends_the_attempt_even_if_the_failure_callback_raises() -> None:
    """전송 공장이 OSError를 내고 실패 콜백이 예외를 내도 그 시도의 wait()는 참이어야 한다.

    전송 공장이 FileNotFoundError · 키 콜백이 RuntimeError → 제출 1번
    -> 키 콜백 1번 불림 · wait() 참
    """
    client = EngineClient(_unlaunchable)
    data = _data()
    calls: list[str | None] = []

    def on_failed_key(key: str | None, counters: DownloadCounters | None) -> None:
        calls.append(key)
        raise RuntimeError("callback failed")

    job = client.submit(data.content, data=data, on_failed_key=on_failed_key)

    assert job.wait(WAIT)
    assert calls == [ENGINE_STOPPED_KEY]
