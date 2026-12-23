"""구간을 정할 때 받은 moov를 엔진에 넘길 파일로 쓰고, 다 쓴 파일을 지운다 (#818).

엔진 프로세스에는 moov 객체를 넘길 수 없다. 앱 대리가 제출할 때 원본의 0부터 moov 끝까지의
바이트를 시스템 임시 폴더의 앱 전용 폴더(``core.utils.paths.moov_file_path``)에 쓰고 그 경로와
크기(``FileRef``)를 제출 명령에 싣는다. 엔진이 그 파일을 읽어 해석한다.

지우는 쪽:

- 엔진 쪽(호스트)이 시도가 끝날 때 넘겨받은 파일을 지운다. 일부 구간 실패의 기록이 가리키는
  파일과, 이어받기 기록이 가리키는 파일은 남긴다
- 카드가 완료를 받으면 앱이 카드가 들던 기록의 파일을 지운다 — 정지와 겹쳐 카드가 받지 않은
  완료면 기록과 함께 남는다 (#823)
- 카드가 그 기록을 버릴 때(다음 다운로드가 기록을 쓰지 않음 · 지운 카드를 놓음)와 새 기록으로
  바꿀 때는 앱이 옛 기록의 파일을 지운다(``discard_record_moov``) (#819)
- 정지 · 정리 뒤에 도착해 카드가 받지 않은 실패 기록의 파일은 앱이 지운다 — 앱을 닫으며 멈추기를
  기다리는 사이 온 기록도 같다(``DownloadViewModel.removeThreads``) (#819)
- 앱을 정상으로 닫을 때 남아 있는 카드 기록의 파일은 앱이 지운다 — 엔진이 멈춘 뒤에
  (``ContentViewModel.discardRetryRecords``)
- 앱이 지우지 못한 파일(다른 프로그램이 잠금 등)은 경로를 기억했다가 앱을 닫을 때 한 번 더
  지운다(``discard_undeleted_moov_files``) (#823)
- 앱이 비정상 종료해 남은 파일과, 닫을 때 엔진이 상한 안에 멈추지 않은 카드의 파일은 #190에서
  정리한다
"""

import logging
import os
import threading

from core.media.mp4_index import Mp4Head, PendingMp4Head
from core.models.engine_wire import FileRef
from core.models.section_resume import SectionResume
from core.utils.paths import moov_file_path

logger = logging.getLogger(__name__)

# 지우지 못한 moov 파일의 경로 — 카드가 기록을 버린 뒤에는 이 목록만 그 경로를 안다 (#823)
_undeleted: set[str] = set()
_undeleted_lock = threading.Lock()  # 엔진 대리의 읽기 · 감시 스레드도 파일을 지운다


def write_moov_file(moov: Mp4Head | PendingMp4Head | None) -> FileRef | None:
    """moov를 엔진에 넘길 파일로 쓰고 그 경로와 크기를 돌려준다. 쓸 것이 없거나 못 쓰면 None.

    쓰는 바이트는 원본 파일의 0부터 moov 끝까지다 — 엔진이 원본을 읽던 차례 그대로 그 파일에서
    moov를 찾는다. moov가 파일 앞부분에 없던 원본(앞부분의 바이트를 받지 않았다)은 쓰지 않는다 —
    엔진은 그 배치를 어차피 받지 않는다. None이면 엔진이 moov를 새로 받는다.
    """
    parts = _file_bytes(moov)
    if parts is None:
        return None
    path = moov_file_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            for part in parts:
                f.write(part)
    except OSError:
        logger.warning("moov 파일을 쓰지 못했다 — 엔진이 moov를 새로 받는다", exc_info=True)
        discard_moov_file(FileRef(path=path, size=0))
        return None
    return FileRef(path=path, size=sum(len(part) for part in parts))


def discard_moov_file(moov_file: FileRef | None) -> None:
    """moov 파일을 지운다. 없으면 아무 일도 없다.

    지우지 못하면 경고를 남기고 경로를 기억한다 — 앱을 닫을 때 다시 지운다 (#823).
    """
    if moov_file is None:
        return
    try:
        os.remove(moov_file.path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("moov 파일을 지우지 못했다: %s", moov_file.path, exc_info=True)
        with _undeleted_lock:
            _undeleted.add(moov_file.path)


def discard_undeleted_moov_files() -> None:
    """지우지 못해 기억해 둔 moov 파일을 한 번씩 다시 지운다 (#823). 앱을 닫을 때 부른다.

    또 지우지 못하면 경고만 남기고 돌아온다. 파일 이름은 쓸 때마다 새로 짓고(``moov_file_path``)
    기억한 경로는 카드가 이미 버린 것이라, 다른 다운로드가 쓰는 파일을 지우지 않는다.
    """
    with _undeleted_lock:
        paths = tuple(_undeleted)
        _undeleted.clear()
    for path in paths:
        discard_moov_file(FileRef(path=path, size=0))


def discard_record_moov(retry: tuple[object, SectionResume] | None) -> None:
    """카드가 버리는 이어받기 기록(``item.section_retry``)의 moov 파일을 지운다."""
    if retry is not None:
        discard_moov_file(getattr(retry[1], "moov_file", None))


def _file_bytes(moov: Mp4Head | PendingMp4Head | None) -> tuple[bytes, ...] | None:
    """파일에 쓸 바이트 조각 — 원본의 0부터 moov 끝까지. 쓸 수 없으면 None.

    해석 전이면 받아 둔 앞부분과 moov를 따로 내 이어 붙인 사본을 만들지 않는다. 그사이 다른 쪽이
    해석을 끝냈으면(받아 둔 바이트를 놓았다) 색인이 든 같은 바이트를 쓴다.
    """
    if isinstance(moov, PendingMp4Head):
        raw = moov.raw
        if raw is not None:
            return None if raw.prefix is None else (raw.prefix, raw.moov)
        moov = moov.peek()
    if moov is None or moov.data is None:
        return None
    return (moov.data,)
