"""이어받기 테스트의 엔진 프로세스 — 제품의 엔진 호스트를 재생 목록의 주소만 정해 띄운다 (#190).

실행: ``python -m tests.support.resume_engine <재생 목록의 주소>``. 명령과 통지는 제품과 같이 표준 입출력의
줄로 주고받는다. 치지직 API로 재생 목록의 주소를 찾는 부분만 인자로 바꾼다.
"""

import sys

from app.download.engine_process import claim_stdio, serve
from core.services.download_service import DownloadService


def main(playlist_url: str) -> None:
    """명령 파이프가 닫힐 때까지 돈다."""
    commands, notices = claim_stdio()
    service = DownloadService(base_url_resolver=lambda _content: playlist_url)
    serve(service, commands, notices).join()


if __name__ == "__main__":
    main(sys.argv[1])
