"""충돌 진단 — 충돌 순간의 스택과 처리되지 않은 예외를 로그 폴더에 남긴다 (#427).

앱이 스스로 꺼졌다는 제보를 가를 자료를 남긴다.

- 네이티브 충돌(접근 위반 등): ``faulthandler``가 이 프로세스의 충돌 기록 파일에 모든 스레드의
  스택을 쓴다. 신호 처리기 안에서 쓰므로 로그 포매터를 거치지 않는다 — 읽을 때 홈 폴더 · 주소의
  토큰을 가린다. 파일의 이름과 정리는 ``app/system/crash_files.py``가 정한다 (#885 · #902).
- 프로세스가 충돌로 끝났는지: 기록이 있고 그 끝에 정상 종료 표식이 없으면 충돌이다 (#882). Windows의
  ``faulthandler``는 앱이 처리하고 계속 도는 예외에도 스택을 쓰므로, 기록이 있다는 것만으로는 알 수 없다.
- 처리되지 않은 예외(메인 스레드 · 다른 스레드): ``sys.excepthook`` · ``threading.excepthook``이
  앱 로그에 남긴다 — 로그 포매터의 가리기를 거친다. Qt 이벤트 처리 중(시그널 · 슬롯 · 오버라이드한
  가상 메서드) 난 예외도 PySide6가 ``sys.excepthook``으로 넘긴다.

릴리즈 빌드는 콘솔이 없어 표준 오류가 없을 수 있다(``sys.stderr``가 None) — 충돌 기록은 늘
파일로 연다.
"""

import faulthandler
import logging
import os
import sys
import threading
from types import TracebackType
from typing import TextIO

from core.utils.logging_setup import redact_home, redact_urls

logger = logging.getLogger(__name__)

# 이 환경 변수가 "1"이면 앱이, "engine"이면 엔진 프로세스가 시작 직후 일부러 충돌한다 — 실행 파일에서
# 충돌 기록과 알림을 확인하는 시험 경로
DEBUG_CRASH_VARIABLE = "CVDV2_DEBUG_CRASH"
DEBUG_CRASH_APP = "1"
DEBUG_CRASH_ENGINE = "engine"

# 충돌 기록에서 읽을 최대 글자 수 — faulthandler의 덤프는 스레드 100개 · 스레드마다 프레임 100개까지라
# 이보다 짧다. 다른 것이 파일에 쓰였을 때 기록을 적는 앱 로그가 불어나지 않게
_CARRIED_CHARS = 64 * 1024

# 신고에 붙일 글의 최대 글자 수 — GitHub 이슈 본문 한도(65,536자)에서 이슈 양식의 다른 칸 몫을 남긴다 (#882)
REPORT_CHARS = 60_000

# 기록이 남은 채 정상 종료한 실행이 기록 끝에 적는 줄 (#882) — 이 줄로 끝나는 기록은 충돌이 아니다
_CLEAN_EXIT_LINE = "-- clean exit --"

# 충돌 기록 파일 — faulthandler가 파일 디스크립터를 기억하므로 프로세스가 끝날 때까지 붙잡아
# 둔다. 닫히거나 디스크립터가 다른 파일로 다시 쓰이면 엉뚱한 곳에 쓴다
_crash_file = None


def attach_crash_file(crash_file: TextIO) -> None:
    """충돌 스택을 ``crash_file``에 쓰게 한다 — 이 모듈이 프로세스가 끝날 때까지 파일을 쥔다."""
    global _crash_file
    faulthandler.enable(file=crash_file, all_threads=True)
    previous, _crash_file = _crash_file, crash_file
    if previous is not None:
        previous.close()


def read_crash_record(path: str) -> str:
    """충돌 기록 파일을 화면 · 신고에 쓸 글로 읽는다 — 홈 폴더와 주소의 토큰을 가렸다.

    충돌로 끝났는지는 판정하지 않는다. 파일을 바꾸지 않는다. `_CARRIED_CHARS`보다 길면 그 자리에서 잘린 끝
    줄은 뺀다 — 가운데서 잘린 경로는 홈 폴더로 알아보지 못한다.

    Returns:
        가려진 기록. 비어 있으면 빈 글

    Raises:
        OSError: 파일이 없거나 읽지 못했을 때
    """
    return redact_home(redact_urls(_read_record(path))).strip()


def _read_record(path: str) -> str:
    """충돌 기록을 `_CARRIED_CHARS`까지 읽는다 — 더 길면 끝 줄을 온전히 남기고 자른다."""
    with open(path, encoding="ascii", errors="replace") as f:
        return _cut(f.read(_CARRIED_CHARS + 1), _CARRIED_CHARS)


def _cut(dump: str, limit: int) -> str:
    """`limit`자보다 길면 그 앞의 줄 끝에서 자르고 잘렸다고 적는다."""
    if len(dump) <= limit:
        return dump
    return dump[: dump.rfind("\n", 0, limit) + 1] + f"... (cut at {limit} characters)"


def crash_report_text(diagnostics: str, record: str) -> str:
    """GitHub 이슈 칸에 붙일 글 — 진단 정보와 코드 블록에 담은 충돌 기록 (#882).

    전체가 `REPORT_CHARS`를 넘지 않게 기록의 뒤쪽을 자른다 — 기록은 충돌 종류와 충돌한 스레드부터 적힌다.

    Args:
        diagnostics: 앱 · OS · Qt 버전 글(`diagnostics_text`)
        record: 가려진 충돌 기록(`read_crash_record`)
    """
    head, tail = f"{diagnostics}\n\n```text\n", "\n```\n"
    note = 40  # 잘렸다는 글의 자리(글자)
    return head + _cut(record, REPORT_CHARS - len(head) - len(tail) - note) + tail


def record_ends_in_crash(path: str) -> bool:
    """충돌 기록이 비어 있지 않고 정상 종료 표식으로 끝나지 않는지 끝부분만 읽어 본다.

    Raises:
        OSError: 파일이 없거나 읽지 못했을 때
    """
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 1024))  # 1KB — 표식 한 줄보다 넉넉하다
        tail = f.read().strip()
    return bool(tail) and not tail.endswith(_CLEAN_EXIT_LINE.encode("ascii"))


def mark_clean_exit() -> None:
    """이번 실행의 기록이 비어 있지 않으면 끝에 정상 종료 표식을 적는다 (#882).

    앱은 이벤트 루프가, 엔진은 호스트가 끝난 뒤에 부른다. 기록이 비어 있으면 파일을 그대로 비워 둔다. 적지
    못해도 예외를 내지 않는다 — 앱 종료를 막지 않는다.
    """
    if _crash_file is None:
        return
    try:
        if os.fstat(_crash_file.fileno()).st_size > 0:
            _crash_file.write(f"\n{_CLEAN_EXIT_LINE}\n")
            _crash_file.flush()
    except (OSError, ValueError):  # ValueError — 이미 닫힌 파일
        logger.warning("Could not mark the clean exit in the crash record", exc_info=True)


def crash_if_requested(target: str = DEBUG_CRASH_APP) -> None:
    """환경 변수 ``CVDV2_DEBUG_CRASH``가 ``target``이면 일부러 네이티브 충돌을 일으킨다 (#427).

    실행 파일(릴리즈 빌드)에서 충돌 기록에 무엇이 남는지 보는 시험 경로다. 충돌 기록 파일을 연 바로 뒤에
    부른다. 변수가 없거나 다른 값이면 아무것도 하지 않는다.

    Args:
        target: 부르는 프로세스의 값 — 앱은 ``DEBUG_CRASH_APP``, 엔진은 ``DEBUG_CRASH_ENGINE`` (#885)
    """
    if os.environ.get(DEBUG_CRASH_VARIABLE) == target:
        logger.warning(
            "%s=%s — crashing on purpose to test the crash record", DEBUG_CRASH_VARIABLE, target
        )
        faulthandler._sigsegv()


def install_exception_hooks() -> None:
    """처리되지 않은 예외를 앱 로그에 남기는 훅을 건다 — 메인 스레드와 다른 스레드.

    앞의 훅(기본은 표준 오류에 찍기)도 그대로 부른다 — 소스 실행의 콘솔 출력은 바뀌지 않는다.
    """
    previous_hook = sys.excepthook
    previous_thread_hook = threading.excepthook

    def log_unhandled(
        kind: type[BaseException], value: BaseException, traceback: TracebackType | None
    ) -> None:
        if not issubclass(kind, KeyboardInterrupt):
            logger.critical("Unhandled exception", exc_info=(kind, value, traceback))
        previous_hook(kind, value, traceback)

    def log_unhandled_in_thread(args: threading.ExceptHookArgs) -> None:
        if not issubclass(args.exc_type, SystemExit):  # 스레드의 SystemExit는 기본 훅도 조용하다
            name = args.thread.name if args.thread is not None else "?"
            logger.critical(
                "Unhandled exception in thread %s",
                name,
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        previous_thread_hook(args)

    sys.excepthook = log_unhandled
    threading.excepthook = log_unhandled_in_thread
