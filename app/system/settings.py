"""설정 저장 — 앱 데이터 폴더의 SQLite DB 하나, 그 안의 설정 테이블 (#475).

설정 키 · 기본값 · 검증은 키 표(`SCHEMA`)가 단일 출처다(#257) — 저장소만 config.json에서 DB로
바뀌었다. 테이블은 `settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)`이고 최상위 키 하나가
한 행, 값은 JSON 문자열이다. 안쪽 계층(`cookies`의 두 이름 · `window`의 다섯 값)은 펼치지 않는다 —
늘 한 덩어리로 읽고 쓴다. 읽을 때 JSON 해석 → 표 검증이고, 한 행이 깨지면 그 키만 기본값 + 경고다.
키를 더해도 테이블은 바뀌지 않는다. 기본값은 표에만 있다 — DB에는 사용자가 정한 키의 행만 두고,
행이 없으면 표의 기본값으로 읽는다. 저장은 바뀐 키의 행만 쓰고, 초기화는 행을 지운다.

DB 버전은 파일 머리의 `PRAGMA user_version`이다(새 DB는 0). 열 때마다 목표(`DATABASE_VERSION`)까지
단계를 차례로 돌린다 — 한 단계는 테이블 바꾸기 · 값 넣기 · `user_version` 쓰기를 한 트랜잭션으로
하므로, 중간에 꺼지면 그 단계 전 버전으로 남고 다음 실행에서 다시 돈다. 코드가 모르는 버전(옛 판이
새 판의 DB를 엶)이면 그 파일에 쓰지 않고 이번 실행 동안 메모리 안 기본값으로 돈다(경고 한 번).
DB가 아니거나 손상된 파일은 `cvdv2.db.broken`으로 비켜 두고 새 DB로 시작한다. 2.13.0의 카드 ·
이력도 이 DB에 단계를 더해 넣는다.

연결은 부를 때마다 열고 닫는다 — 쿠키는 다운로드 워커 스레드에서도 읽으므로(`load_cookies`)
연결을 스레드 사이에 나누지 않는다. 쓰기는 메인 스레드뿐이다(설정 창 · 메인 창).
이 모듈은 Qt를 모른다 — 창 기하의 `QRect` 변환은 호출부(app/views/main_window.py)가 한다.
"""

import contextlib
import copy
import json
import logging
import math
import os
import platform
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

from app.system import platform_adapter
from core.utils.paths import name_template_problem

logger = logging.getLogger(__name__)

#: 앱 데이터 폴더 이름 — OS의 사용자 데이터 위치 아래에 이 이름으로 둔다.
APP_NAME = "chzzk-vod-downloader-v2"

#: DB 파일 이름 — 설정과 2.13.0의 카드 · 이력이 함께 드는 파일 하나.
DATABASE_NAME = "cvdv2.db"

#: standalone zip 표지 파일 이름 — 릴리즈 워크플로가 zip의 `CVDv2/` 폴더(실행 파일 옆)에 넣는다.
#: 있는지만 본다 — 내용은 사람이 읽는 설명글이라 판별에 쓰지 않는다(#721).
PORTABLE_MARKER = "portable.txt"

#: standalone 실행이면 진단 글 `App:` 줄과 다운로드 로그 `app_version:` 줄의 버전 뒤에 붙는 글(#752).
#: 버전 문자열(`config.get_app_version()`) · 창 제목 · 설정 「버전」 칸에는 붙이지 않는다.
PORTABLE_LABEL = " Portable"

#: standalone의 데이터 폴더 이름 — 실행 파일 폴더 아래에 둔다(#721).
PORTABLE_DATA_NAME = "data"

#: standalone 폴더에 쓸 수 없을 때 끝내는 종료 코드.
UNWRITABLE_EXIT_CODE = 1


def _user_data_dir() -> str:
    """OS 사용자 데이터 위치 아래의 앱 폴더 — 표지가 없는 실행의 데이터 폴더다.

    소스 실행 · onefile · macOS `.app` · Linux 실행 파일이 여기를 쓴다. standalone은 이 폴더를
    쓰지 않는다(#721).
    """
    if platform.system() == "Windows":
        return os.path.join(os.getenv("APPDATA"), APP_NAME)
    if platform.system() == "Darwin":
        return os.path.join(os.path.expanduser("~/Library/Application Support"), APP_NAME)
    return os.path.join(os.getenv("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), APP_NAME)


def _executable_dir() -> str:
    """실행 중인 실행 파일의 폴더 — standalone이면 `CVDv2.exe`가 있는 `CVDv2/` 폴더다.

    소스 실행이면 파이썬 인터프리터 폴더, onefile이면 실행할 때 임시로 푼 폴더라 둘 다 표지가 없다.
    """
    return os.path.dirname(os.path.abspath(sys.executable))


def _writable_folder(path: str) -> bool:
    """폴더를 만들고 임시 파일을 하나 써 본다 — 쓸 수 있으면 True.

    `os.access`는 Windows에서 읽기 전용 속성만 보고 폴더 권한(Program Files)을 보지 않으므로
    실제로 써 본다. 쓸 수 있으면 폴더를 만든 채로 둔다 — 곧 그 안에 DB와 로그가 생긴다.
    쓸 수 없으면 이 함수가 만든 폴더는 지운다 — 앱은 뜨지 않으므로 빈 폴더만 남는다.
    """
    existed = os.path.isdir(path)
    try:
        os.makedirs(path, exist_ok=True)
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError:
        if not existed:
            with contextlib.suppress(OSError):
                os.rmdir(path)
        return False
    return True


@dataclass(frozen=True)
class DataDirChoice:
    """앱 데이터 폴더를 정한 결과 (#721)."""

    path: str  # 설정 DB와 `logs/`를 두는 폴더
    portable: bool  # 표지가 있는 standalone 실행인가
    writable: bool  # 그 폴더에 쓸 수 있는가 — 거짓이면 앱을 띄우지 않는다


def _choose_data_dir(executable_dir: str, user_data_dir: Callable[[], str]) -> DataDirChoice:
    """앱 데이터 폴더를 정한다 — 설정 DB와 `logs/`를 두는 곳을 정하는 유일한 자리다 (#721).

    실행 파일 옆에 표지(`portable.txt`)가 있으면 standalone zip이다 — 실행 파일 폴더 아래
    `data/`만 쓴다. onefile판 설정과 섞이지 않게 사용자 데이터 폴더는 경로도 구하지 않고,
    거기서 설정을 복사해 오지도 않는다. `data/`에 쓸 수 없어도(Program Files 등) 사용자 데이터
    폴더로 대신하지 않는다 — `stop_if_data_dir_unwritable()`이 안내하고 앱을 끝낸다.
    표지가 없으면 사용자 데이터 폴더다.

    Args:
        user_data_dir: 사용자 데이터 폴더를 구하는 함수 — 표지가 없을 때만 부른다
    """
    if not os.path.isfile(os.path.join(executable_dir, PORTABLE_MARKER)):
        return DataDirChoice(user_data_dir(), portable=False, writable=True)
    portable_dir = os.path.join(executable_dir, PORTABLE_DATA_NAME)
    return DataDirChoice(portable_dir, portable=True, writable=_writable_folder(portable_dir))


def _default_data_dir() -> str:
    """이 실행의 앱 데이터 폴더 — `_choose_data_dir`에 실제 실행 파일 폴더를 넣은 결과다."""
    return _choose_data_dir(_executable_dir(), _user_data_dir).path


#: 코드가 아는 DB 버전(`PRAGMA user_version`의 목표). 단계를 더하면 함께 올린다.
DATABASE_VERSION = 1

#: 다른 실행이 DB를 쓰는 중일 때 기다리는 최대 시간(초) — 설정 쓰기는 행 몇 개라 순간이다.
#: 넘기면 `sqlite3.OperationalError`가 호출부로 올라간다(config.json 저장 실패와 같은 자리).
BUSY_TIMEOUT = 5.0

#: 이 실행의 앱 데이터 폴더를 정한 결과 — 모듈을 불러올 때 한 번 정한다(로그 설정보다 먼저).
_data_dir_choice = _choose_data_dir(_executable_dir(), _user_data_dir)

#: 앱 데이터 폴더 — 테스트는 이 값을 임시 폴더로 돌린다(tests/conftest.py). 경로를 쓰는 곳은
#: 아래 함수들을 거친다 — 부르는 시점에 이 값을 읽는다.
DATA_DIR = _data_dir_choice.path

#: 로그 설정 뒤 남길 글이 아직 있는가 — `log_data_dir_notes()`가 한 번 남기고 끈다.
_data_dir_note_pending = _data_dir_choice.portable


def data_dir() -> str:
    """앱 데이터 폴더 경로."""
    return DATA_DIR


def is_portable() -> bool:
    """이 실행이 표지가 있는 standalone 실행인지 돌려준다 (#752).

    모듈을 불러올 때 `_choose_data_dir`가 정한 값을 읽기만 한다 — 판정을 다시 하지 않는다.
    """
    return _data_dir_choice.portable


def database_path() -> str:
    """설정 DB 파일 경로 — 앱 데이터 폴더 안."""
    return os.path.join(DATA_DIR, DATABASE_NAME)


def logs_dir() -> str:
    """로그 폴더 경로 — 앱 데이터 폴더의 `logs/`. 만드는 것은 로그를 쓰는 쪽이다."""
    return os.path.join(DATA_DIR, "logs")


def unwritable_data_dir_message(path: str) -> str:
    """standalone 폴더에 쓸 수 없을 때 보일 안내 글 — 한국어 · 영어 두 줄과 폴더 경로.

    이때는 설정 DB를 열 수 없어 앱 언어 설정을 모르므로 두 언어를 함께 쓴다(#721).
    """
    return (
        "이 폴더에 쓸 수 없습니다 — 쓸 수 있는 곳에 풀어 실행해 주세요.\n"
        "This folder is not writable — extract the app to a writable location and run it.\n"
        f"\n{path}"
    )


def stop_if_data_dir_unwritable() -> None:
    """standalone `data/`에 쓸 수 없으면 안내 창을 띄우고 종료 코드 1로 끝낸다 (#721).

    로그 설정보다 먼저, 앱 시작 때 한 번 부른다 — 쓸 수 없는 폴더에 로그를 만들려 하지 않고,
    사용자 데이터 폴더에 로그를 남기지도 않는다. 폴더는 모듈을 불러올 때(Qt 앱을 만들기 전)
    정하므로 안내 창은 Qt가 아니라 OS 대화상자다(`platform_adapter.show_startup_error`).
    쓸 수 있으면 아무것도 하지 않는다.

    Raises:
        SystemExit: 쓸 수 없을 때 — 코드 `UNWRITABLE_EXIT_CODE`
    """
    if _data_dir_choice.writable:
        return
    folder = os.path.dirname(_data_dir_choice.path)
    platform_adapter.show_startup_error("CVDv2", unwritable_data_dir_message(folder))
    sys.exit(UNWRITABLE_EXIT_CODE)


def log_data_dir_notes() -> None:
    """standalone이면 데이터 폴더가 앱 폴더의 `data/`라는 글을 로그에 한 번 남긴다 (#721).

    폴더는 모듈을 불러올 때 정하므로 그때는 로그 파일이 없다 — 로그 설정 직후 한 번 부른다
    (`app.system.log_setup.setup_logging`). 다시 부르면 남길 것이 없다.
    """
    global _data_dir_note_pending
    if _data_dir_note_pending:
        _data_dir_note_pending = False
        logger.info("Settings and logs are kept in the app folder's data/")


# ============ 설정 키 표 (#257) ============
#
# 설정 키의 **단일 출처**다. 기본값(`default_settings`) · 등재 · 검증(`normalize_settings`)이 전부
# 이 표에서 나온다 — 하드코딩된 기본값 dict를 표와 따로 두지 않는다. 두 출처가 되는 순간
# "등재를 빠뜨렸는데 조용하다"(#159·#253 전례 — 미등재 키를 정규화가 소리 없이 지웠다)가 다시
# 가능해진다. 새 키를 넣을 때 손댈 곳은 **표 한 줄 + 그 값을 쓰는 곳**뿐이다 — 테이블은 바뀌지 않는다.
# 게이트: tests/app/logic/test_config_schema.py — 표에 임시 줄을 붙이고 다른 코드를 안 건드린 채
# 등재·기본값·검증·보존이 전부 되는지 잰다.


class InvalidSetting(ValueError):
    """표의 검증기가 값을 거부할 때 던진다 — 정규화가 잡아 기본값으로 대체하고 경고를 남긴다."""


@dataclass(frozen=True)
class Setting:
    """설정 키 표의 한 줄 — 키 이름 · 기본값 · 검증기.

    `normalize`는 저장된 값을 받아 **정규화된 값**을 돌려주거나 `InvalidSetting`을 던진다
    (화이트리스트 — 원하는 형태가 아니면 거부한다. 예외 목록을 늘리는 블랙리스트는 다음 종류의
    깨진 값에 또 샌다, #180 전례). 기본값은 `fallback()`으로 꺼낸다 — 중첩 dict(cookies·window)라
    매번 깊은 복사본이어야 호출부의 수정이 표를 오염시키지 않는다(#255).
    """

    key: str
    default: object
    normalize: Callable[[object], object]

    def fallback(self) -> object:
        """기본값의 깊은 복사본."""
        return copy.deepcopy(self.default)


#: 32비트 부호 있는 정수 범위 — 창 기하 호출부(Qt `QRect`)가 C++ int라 기록값을 이 범위로
#: 제한한다. 범위 밖 정수는 QRect를 만들다 OverflowError가 난다(#254 CodeRabbit).
_GEOMETRY_INT_MIN, _GEOMETRY_INT_MAX = -(2**31), 2**31 - 1


def _integer(value: object) -> int:
    """bool이 아닌 정수 또는 정수값 float(JSON을 거치며 `2.0`이 된 정수)를 int로. 그 외 거부."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidSetting(type(value).__name__)
    if isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
        raise InvalidSetting("non-integral float")
    return int(value)


def _boolean(value: object) -> bool:
    """bool만 통과한다 — 0 · 1 · 문자열은 거부한다(JSON true/false만)."""
    if not isinstance(value, bool):
        raise InvalidSetting(type(value).__name__)
    return value


def _optional_boolean(value: object) -> bool | None:
    """bool 또는 null(None)만 통과한다 — null은 「사용자가 고르지 않음」이다(#645)."""
    if value is None:
        return None
    return _boolean(value)


def _string(value: object) -> str:
    """문자열이면 그대로. 내용은 보지 않는다."""
    if not isinstance(value, str):
        raise InvalidSetting(type(value).__name__)
    return value


def _one_of(choices: tuple[str, ...]) -> Callable[[object], str]:
    """열거값 검증기 — `choices` 중 하나인 문자열만 통과한다."""

    def normalize(value: object) -> str:
        """`choices`에 없는 값은 거부한다."""
        if not isinstance(value, str):
            raise InvalidSetting(type(value).__name__)
        if value not in choices:
            raise InvalidSetting("not one of " + "/".join(choices))
        return value

    return normalize


#: 쿠키 이름 — 설정 창(app/views/settings_dialog.py)이 이 두 값을 쓰고 `load_cookies`가 이 둘을 조립한다.
COOKIE_NAMES = ("NID_AUT", "NID_SES")


def _cookies(value: object) -> dict:
    """`cookies` — dict여야 한다. 안의 값은 **문자열이 아닐 때만** 빈 문자열로 대체한다.

    ⚠️ 문자열의 **내용은 검사하지 않는다**(오너 결정, #257). 쿠키 형식은 이 앱이 정하는 것이
    아니고, 잘못 대체하면 유저가 다시 로그인해야 한다. 두 이름 밖의 키는 건드리지 않고,
    비-dict일 때만 통째로 기본값이 된다. 경고에 값을 찍지 않는다 — 인증 값이 로그에 남으면
    안 된다.
    """
    if not isinstance(value, dict):
        raise InvalidSetting(type(value).__name__)
    cleaned = dict(value)
    for name in COOKIE_NAMES:
        if not isinstance(cleaned.get(name, ""), str):
            logger.warning(
                "Setting 'cookies.%s' is not a string (%s) — cleared; log in again",
                name,
                type(cleaned[name]).__name__,
            )
            cleaned[name] = ""
    return cleaned


def parse_saved_window(saved: object) -> tuple[tuple[int, int, int, int], bool] | None:
    """설정의 `window` 기록을 **화이트리스트**로 검증해 ((x, y, width, height), 최대화)로 돌려준다 (#253).

    저장된 값은 유저가 손으로 고칠 수 있으므로 잘못된 값은 예외가 아니라 정상 시나리오다 —
    원하는 형태가 아니면 `None`(= 기록 없음, 첫 실행)이다. 통과 조건:
    dict · x/y/width/height가 bool 아닌 정수(또는 정수값 float) · 유한(NaN·무한 아님) ·
    32비트 int 범위 안 · width/height 양수 · maximized는 없거나 bool.
    순수 파이썬 값만 돌려준다 — `QRect` 변환은 호출부(app/views/main_window.py)가 한다(#257).
    """
    if not isinstance(saved, dict):
        return None
    values: list[int] = []
    for key in ("x", "y", "width", "height"):
        try:
            number = _integer(saved.get(key))
        except InvalidSetting:
            return None
        if not _GEOMETRY_INT_MIN <= number <= _GEOMETRY_INT_MAX:
            return None
        values.append(number)
    x, y, width, height = values
    if width <= 0 or height <= 0:
        return None
    maximized = saved.get("maximized", False)
    if not isinstance(maximized, bool):
        return None
    return (x, y, width, height), maximized


def _window(value: object) -> dict:
    """`window` — 빈 dict(기록 없음) 또는 `parse_saved_window`를 넘는 기록만. 값은 그대로 둔다."""
    if value == {}:
        return {}
    if parse_saved_window(value) is None:
        raise InvalidSetting(type(value).__name__)
    return dict(value)


#: 저장 위치 즐겨찾기의 최대 수 (#495 — 설계 「저장 위치 버튼」).
FAVORITES_MAX = 10
#: 최근 저장 위치를 기억하는 수 — 메뉴에는 지금 위치 · 즐겨찾기를 뺀 앞 3개만 보인다(#495).
RECENT_PATHS_MAX = 10
#: 기본 해상도 선택지 — "best"(가장 높은 것) 또는 해상도 정수(설정 창 다운로드 탭의 차례, #646).
RESOLUTION_CHOICES = ("best", 1080, 720, 480, 360, 144)
#: 기본 파일명 템플릿 — 같은 채널의 영상이 id · 채널 순으로 모인다(오너 2026-12-02, #648). 빈 템플릿도 이것이다.
#: core의 `DEFAULT_NAME_TEMPLATE`(템플릿 없이 부르는 헤드리스 이름 — 파일명 계약 #647)와 따로 둔다
DEFAULT_FILE_NAME_TEMPLATE = "{video_id} {channel} {title} {resolution}"
#: 목록 정렬 — `<기준>:<방향>`. 기준은 추가된 순서 · 제목 · 채널명 · 업로드 · 상태(#495).
SORT_ORDERS = tuple(
    f"{by}:{direction}"
    for by in ("added", "title", "channel", "upload", "state")
    for direction in ("asc", "desc")
)


def _path_list(limit: int) -> Callable[[object], list]:
    """빈 문자열이 아닌 경로 문자열의 목록(최대 `limit`개, 겹침 없음) 검증기."""

    def normalize(value: object) -> list:
        """목록 · 개수 · 각 항목이 하나라도 어긋나면 거부한다."""
        if not isinstance(value, list):
            raise InvalidSetting(type(value).__name__)
        if len(value) > limit:
            raise InvalidSetting(f"more than {limit} entries")
        if not all(isinstance(path, str) and path for path in value):
            raise InvalidSetting("entry is not a non-empty string")
        if len(set(value)) != len(value):
            raise InvalidSetting("duplicate entries")
        return list(value)

    return normalize


def _favorites(value: object) -> list:
    """`favoritePaths` — `{"name", "path"}` 목록(최대 `FAVORITES_MAX`개). 별칭 · 경로가 겹치면 거부한다."""
    if not isinstance(value, list):
        raise InvalidSetting(type(value).__name__)
    if len(value) > FAVORITES_MAX:
        raise InvalidSetting(f"more than {FAVORITES_MAX} entries")
    cleaned = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"name", "path"}:
            raise InvalidSetting("entry is not {name, path}")
        name, path = entry["name"], entry["path"]
        if not (isinstance(name, str) and name and isinstance(path, str) and path):
            raise InvalidSetting("name or path is not a non-empty string")
        cleaned.append({"name": name, "path": path})
    if len({entry["name"] for entry in cleaned}) != len(cleaned):
        raise InvalidSetting("duplicate names")
    if len({entry["path"] for entry in cleaned}) != len(cleaned):
        raise InvalidSetting("duplicate paths")
    return cleaned


def _resolution_choice(value: object) -> str | int:
    """`defaultResolution` — `RESOLUTION_CHOICES` 중 하나만 통과한다(#646).

    정수는 bool이 아닌 정수 또는 정수값 float(JSON을 거친 값)만 받는다 — `True`가 1로 읽히지 않게.
    """
    if value == "best":
        return "best"
    number = _integer(value)
    if number not in RESOLUTION_CHOICES:
        raise InvalidSetting("not one of " + "/".join(map(str, RESOLUTION_CHOICES)))
    return number


def _name_template(value: object) -> str:
    """`fileNameTemplate` — 쓸 수 있는 템플릿 글만 통과한다(#648). 규칙은 core/utils/paths.py 하나다.

    빈 글은 기본 템플릿으로 읽는다 — 설정에서 칸을 비우고 저장하면 기본 템플릿이 된다.
    """
    template = _string(value)
    problem = name_template_problem(template)
    if problem is not None:
        raise InvalidSetting(problem[0])
    return template or DEFAULT_FILE_NAME_TEMPLATE


#: 설정 키 표 — 새 키는 여기 한 줄로 끝난다. DB 버전은 키가 아니라 `PRAGMA user_version`이다.
SCHEMA: tuple[Setting, ...] = (
    Setting("cookies", {name: "" for name in COOKIE_NAMES}, _cookies),
    # 다운로드 완료 후 동작 — 설정 창(app/views/settings_dialog.py)의 세 항목
    Setting("afterDownload", "none", _one_of(("none", "sleep", "shutdown"))),
    # 다운로드 끝 OS 알림 — 거짓이면 작업 표시줄 깜빡임 · 트레이 알림을 띄우지 않는다(#649)
    Setting("finishNotice", True, _boolean),
    # UI 언어 — "system"은 시스템 언어(한국어면 한국어, 아니면 English)다. 나머지 둘은 설정 창의 두 항목이자
    # translations/*.qm의 이름이다. 풀이는 app/system/ui_language.py 한 곳(#649)
    Setting("language", "system", _one_of(("system", "en_US", "ko_KR"))),
    # 기본 저장 위치 — 앱은 늘 이 위치로 시작한다(#495). 빈 값 = 미설정 → 시스템 다운로드 폴더 폴백.
    # 실존 여부는 사용처(_default_download_path)가 본다 — 외장 드라이브 분리 대비. 저장 위치를
    # 골라도 이 값은 바뀌지 않는다(바꾼 위치는 recentPaths에 남는다). 2.11까지는 마지막으로 쓴
    # 경로를 여기 적었으므로(#159 · #165) 올린 유저는 그 경로가 기본 위치가 된다.
    Setting("downloadPath", "", _string),
    # 저장 위치 즐겨찾기 — [{"name": 별칭, "path": 경로}], 보이는 차례(#495). 설정 창 다운로드 탭이
    # 더하기 · 별칭 · 순서 · 지우기를 하고 헤더 저장 위치 메뉴가 같은 목록을 본다(#646)
    Setting("favoritePaths", [], _favorites),
    # 기본 해상도 — 카드를 추가할 때 고르는 해상도. "best" = 가장 높은 것(2.11까지의 동작), 정수면 그
    # 해상도, 없으면 그보다 낮은 것 중 가장 높은 것(#646). 저장 뒤 추가하는 카드부터
    Setting("defaultResolution", "best", _resolution_choice),
    # 파일명 템플릿 — 카드를 등록할 때 파일 이름을 처음 채우는 양식. 저장 뒤 추가하는 카드부터(#648)
    Setting("fileNameTemplate", DEFAULT_FILE_NAME_TEMPLATE, _name_template),
    # 최근 저장 위치 — 최근에 고른 것이 앞(#495). 즐겨찾기에 있는 경로는 넣지 않는다
    Setting("recentPaths", [], _path_list(RECENT_PATHS_MAX)),
    # 목록 정렬 — SORT_ORDERS 중 하나(#495). 보이는 순서이자 다운로드 차례다
    Setting("sortOrder", "added:asc", _one_of(SORT_ORDERS)),
    # 마지막 창 크기·위치·최대화 상태 (#253). 빈 값 = 기록 없음(첫 실행) → 초기 크기 규칙
    # (app/views/main_window.py). 채워지면 {"x","y","width","height","maximized"}.
    Setting("window", {}, _window),
    # 카드 화면(#554 — 설계 §12.1). 설정 창 화면 탭이 고른다(#645) — 애니메이션은 일반 탭(#649).
    # 키 이름은 app/viewmodels/card_display.py 한 곳에서 쓴다
    # 썸네일 줄이기 — 참이면 늘 「위 두 줄 옆」(68×38), 거짓이면 늘 큰 썸네일(110×62)
    Setting("cardCompactThumbnail", False, _boolean),
    # 완료 · 실패 색조 — 거짓이면 완료 · 실패 카드 면에 색을 칠하지 않는다(#645)
    Setting("cardStateTint", True, _boolean),
    # 부드러운 애니메이션(막대 이어 움직임 · 중지 모션) — 거짓이면 바뀜이 바로 일어난다(설계 §8의 12).
    # null(행 없음 포함) = 사용자가 고르지 않음 → OS 애니메이션 설정을 따른다(#645, 설계 §14.4)
    Setting("animations", None, _optional_boolean),
    # 앱 테마 — "system"은 OS 라이트/다크를 따르고 나머지 둘은 고정이다(#649). 설정 창 일반 탭이 고른다
    Setting("theme", "system", _one_of(("system", "dark", "light"))),
    # 상세 로그 — 참이면 앱 로그에 DEBUG까지, 거짓이면 INFO부터 남긴다(app/system/log_setup.py, #649)
    Setting("verboseLog", False, _boolean),
    # 켤 때 새 버전 확인 — 거짓이면 켤 때 GitHub에 요청하지 않는다(#919)
    Setting("checkUpdates", True, _boolean),
    # 새 버전 알림을 닫은 버전 — 이 버전은 다시 알리지 않는다. 빈 값 = 닫은 적 없음(#919)
    Setting("dismissedUpdate", "", _string),
)


def _setting(key: str) -> Setting:
    """표에서 키의 줄을 찾는다 — 부르는 시점의 표를 본다(테스트가 표에 줄을 붙인다)."""
    return next(setting for setting in SCHEMA if setting.key == key)


def default_settings() -> dict:
    """표에서 도출한 기본 설정 — 호출마다 새 깊은 복사본이다(#255)."""
    return {setting.key: setting.fallback() for setting in SCHEMA}


def normalize_settings(raw: dict) -> dict:
    """설정 dict를 표로 정규화한다 — 알려진 키만, 누락은 기본값, 깨진 값은 기본값 + 경고.

    항상 새 dict를 돌려준다. 표에 없는 키는 버린다. 경고에 값 자체는 찍지 않는다(cookies가
    같은 경로를 탄다 — 인증 값이 로그에 남으면 안 된다).
    """
    normalized = {}
    for setting in SCHEMA:
        if setting.key not in raw:
            normalized[setting.key] = setting.fallback()
            continue
        try:
            normalized[setting.key] = setting.normalize(raw[setting.key])
        except InvalidSetting as reason:
            logger.warning(
                "Setting %r has an invalid value (%s) — falling back to the default",
                setting.key,
                reason,
            )
            normalized[setting.key] = setting.fallback()
    return normalized


# ============ DB ============

#: 메모리 모드의 설정 — None이면 DB를 쓴다. 코드가 모르는 버전을 만나거나 손상된 DB를 비켜 두지
#: 못하면 기본값으로 채워지고, 그 뒤 이번 실행의 읽기 · 쓰기는 전부 여기서 한다(DB는 열지 않는다).
_memory: dict | None = None


def in_memory_mode() -> bool:
    """이번 실행이 설정을 메모리에만 두고 도는지 — 그때는 다른 프로세스가 DB에서 같은 설정을 읽지 못한다 (#825)."""
    return _memory is not None


def _enter_memory_mode(reason: str) -> None:
    """이번 실행 동안 DB에 쓰지 않고 메모리 안 기본값으로 돈다 — 경고는 이때 한 번."""
    global _memory
    _memory = default_settings()
    logger.warning(
        "Settings database %s %s — settings are kept in memory only for this run",
        database_path(),
        reason,
    )


@contextlib.contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """쓰기 잠금을 먼저 잡는 트랜잭션(`BEGIN IMMEDIATE`) — 예외면 되돌리고 그 예외를 그대로 올린다.

    되돌리기(`ROLLBACK`)가 실패해도 로그만 남기고 **원래 예외**를 올린다 — 손상된 DB에서는
    되돌리기도 실패할 수 있는데, 그 예외가 원래 예외(`SQLITE_CORRUPT`)를 가리면 `_use`가 손상을
    알아보지 못해 비켜 두지 않는다(#476 CodeRabbit).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                logger.warning("Settings rollback failed", exc_info=True)
        raise
    conn.execute("COMMIT")


def _user_version(conn: sqlite3.Connection) -> int:
    """DB 파일 머리의 `PRAGMA user_version`."""
    return conn.execute("PRAGMA user_version").fetchone()[0]


#: config.json에서 가져오는 키 — 쿠키 · 저장 위치 · 언어. 창 크기 · 다운로드 뒤 동작 · version은 버린다.
IMPORTED_KEYS = ("cookies", "downloadPath", "language")


def import_config_json(conn: sqlite3.Connection) -> list[str]:
    """옛 `config.json`의 세 키를 설정 테이블에 넣고, 커밋한 뒤 지울 파일 경로를 돌려준다 (#475).

    ⚠️ **2.14.0에서 이 함수와 그 테스트(tests/app/logic/test_settings_store.py의
    `TestImportConfigJson`)를 지운다.** 2.13.x까지만 둔다 — 그 뒤에 2.12.0보다 앞 판에서 바로
    올리면 설정이 기본값으로 시작한다. 다른 코드는 config.json을 모른다.

    0 → 1 단계의 트랜잭션 안에서 불린다 — 지우는 것은 커밋한 뒤 부르는 쪽이 한다(커밋 전에
    지우면 그 단계가 실패했을 때 쿠키가 사라진다). 가져오는 키는 `IMPORTED_KEYS` 셋이고 각 값은
    표로 검증한다 — 검증에 걸린 키는 넣지 않는다(기본값 + 경고). 못 읽는 파일(깨진 JSON ·
    인코딩 · 읽기 실패 · 최상위가 dict가 아님)이면 아무것도 넣지 않고 지울 목록에만 올린다.
    """
    path = os.path.join(DATA_DIR, "config.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as file:
            raw = json.load(file)
    except (OSError, ValueError) as error:
        logger.warning("Old config.json is unreadable (%s) — starting from defaults", error)
        return [path]
    if not isinstance(raw, dict):
        logger.warning("Old config.json is not an object — starting from defaults")
        return [path]
    imported = []
    for key in IMPORTED_KEYS:
        if key not in raw:
            continue
        try:
            value = _setting(key).normalize(raw[key])
        except InvalidSetting as reason:
            logger.warning("Old config.json key %r is invalid (%s) — not imported", key, reason)
            continue
        _write_rows(conn, {key: value})
        imported.append(key)
    logger.info("Imported settings from config.json: %s", ", ".join(imported) or "none")
    return [path]


def _create_settings_table(conn: sqlite3.Connection) -> list[str]:
    """0 → 1: 설정 테이블을 만들고 config.json을 가져온다. 커밋 뒤 지울 파일을 돌려준다."""
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return import_config_json(conn)


#: DB 버전 올리기 단계 — 시작 버전 → 그 단계. 단계는 커밋한 뒤 지울 파일 목록을 돌려준다.
STEPS: dict[int, Callable[[sqlite3.Connection], list[str]]] = {
    0: _create_settings_table,
}


def _run_step(conn: sqlite3.Connection, version: int) -> int:
    """한 단계를 한 트랜잭션으로 돌리고 바뀐 버전을 돌려준다.

    `BEGIN IMMEDIATE`로 쓰기 잠금을 먼저 잡고 버전을 다시 읽는다 — 두 실행이 함께 떠서
    둘 다 0을 봤으면 뒤의 것은 앞의 것이 커밋할 때까지 기다린 뒤 이미 올라간 버전을 보고
    아무것도 하지 않는다. 예외가 나면 되돌리고 그대로 올린다 — 버전은 그 단계 전 그대로다.
    """
    with _transaction(conn):
        current = _user_version(conn)
        if current != version:
            return current
        remove_after_commit = STEPS[version](conn)
        conn.execute(f"PRAGMA user_version = {version + 1}")
    for path in remove_after_commit:
        try:
            os.remove(path)
        except OSError as error:
            logger.warning("Could not remove %s after importing it: %s", path, error)
    return version + 1


def _open() -> sqlite3.Connection | None:
    """DB를 열고 목표 버전까지 올린 연결을 돌려준다. 메모리 모드면 None.

    코드가 모르는 버전이면 그 파일은 그대로 두고 메모리 모드로 바꾼다. 그 밖의 오류는 연결을
    닫고 그대로 올린다 — 손상은 `_use`가 비켜 둔다.
    """
    if _memory is not None:
        return None
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(database_path(), timeout=BUSY_TIMEOUT, isolation_level=None)
    try:
        version = _user_version(conn)
        while version < DATABASE_VERSION:
            version = _run_step(conn, version)
    except BaseException:
        conn.close()
        raise
    if version > DATABASE_VERSION:
        conn.close()
        _enter_memory_mode(f"has version {version}, newer than this app ({DATABASE_VERSION})")
        return None
    return conn


#: 손상된 DB를 비켜 둘 이름 — 같은 폴더, 하나만 유지(다음 손상이 덮어쓴다 — 더 최신이다).
BROKEN_SUFFIX = ".broken"

#: DB가 아니거나 손상됐다는 SQLite 오류 이름의 앞머리 — 확장 코드(SQLITE_CORRUPT_INDEX 등)까지.
_DAMAGED_ERRORS = ("SQLITE_CORRUPT", "SQLITE_NOTADB")

#: `_use`가 메모리 모드라 DB 일을 하지 않았다는 표시.
_IN_MEMORY = object()


def broken_database_path() -> str:
    """손상된 DB를 옮겨 둘 경로 — DB 파일 옆의 `cvdv2.db.broken`."""
    return database_path() + BROKEN_SUFFIX


def _is_damaged(error: sqlite3.DatabaseError) -> bool:
    """DB가 아니거나 손상된 파일이라는 오류인가 — 잠금 · 권한(`OperationalError`)은 아니다.

    잠금 대기 초과를 손상으로 보면 다른 실행이 쓰는 멀쩡한 DB를 비켜 두게 된다. 그 밖의
    `DatabaseError` 하위 오류(무결성 · 사용법)도 파일 탓이 아니므로 비켜 두지 않는다.
    """
    if isinstance(error, sqlite3.OperationalError):
        return False
    return getattr(error, "sqlite_errorname", "").startswith(_DAMAGED_ERRORS)


def _set_aside(error: sqlite3.DatabaseError) -> None:
    """손상된 DB를 `.broken`으로 옮긴다 — 다음 열기는 새 DB다. 못 옮기면 메모리 모드.

    연결은 부르는 쪽이 이미 닫았다(Windows는 열린 파일을 옮기지 못한다).
    """
    path, broken = database_path(), broken_database_path()
    try:
        os.replace(path, broken)
    except OSError as move_error:
        _enter_memory_mode(f"is damaged ({error}) and could not be moved aside ({move_error})")
        return
    logger.error(
        "Settings database is damaged (%s) — moved to %s and starting with a new database",
        error,
        broken,
    )


def _use(action: Callable[[sqlite3.Connection], object]) -> object:
    """DB를 열어 `action(conn)`을 돌리고 그 결과를 돌려준다. 메모리 모드면 `_IN_MEMORY`.

    열 때든 일하는 중이든 손상(`_is_damaged`)이 드러나면 파일을 비켜 두고 새 DB로 한 번 더 한다.
    새 DB에서도 손상이 나면 그대로 올린다. 그 밖의 오류(잠금 대기 초과 포함)는 그대로 올라간다.
    """
    for attempt in range(2):
        damaged = None
        try:
            conn = _open()
        except sqlite3.DatabaseError as error:
            if attempt or not _is_damaged(error):
                raise
            _set_aside(error)
            continue
        if conn is None:
            return _IN_MEMORY
        try:
            return action(conn)
        except sqlite3.DatabaseError as error:
            if attempt or not _is_damaged(error):
                raise
            damaged = error
        finally:
            conn.close()
        _set_aside(damaged)
    raise AssertionError("두 번째 시도는 돌려주거나 올린다")  # 반복이 여기 닿지 않는다


def _write_rows(conn: sqlite3.Connection, values: dict) -> None:
    """키마다 한 행(값은 JSON 문자열)을 넣거나 바꾼다 — 트랜잭션은 부르는 쪽이 연다."""
    conn.executemany(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        [(key, json.dumps(value, ensure_ascii=False)) for key, value in values.items()],
    )


def _stored(conn: sqlite3.Connection) -> dict[str, str]:
    """설정 테이블의 행 전부 — 키 → 저장된 JSON 문자열 그대로."""
    return dict(conn.execute("SELECT key, value FROM settings").fetchall())


def load_settings() -> dict:
    """설정 전체를 읽어 **표로 검증한 새 dict**를 돌려준다.

    앱 코드는 키 하나씩 읽는다(`load_setting`) — 이 함수는 `open_settings`의 반환값을 만든다(#519).
    이 dict를 고쳐 다시 저장하지 않는다 — 쓰기는 바꾼 키만 `update_settings`로 한다. 반환값은 늘
    새 객체다 — 고쳐도 기본값 표가 오염되지 않는다(#255). 행이 없는 키는 표의 기본값이고(DB에는 사용자가 정한
    키의 행만 있다), 깨진 행(JSON이 아님 · 검증에 걸림)은 그 키만 기본값 + 경고다. 읽기만으로는
    DB에 아무것도 쓰지 않는다(버전 올리기는 예외 — 열 때 돈다).
    """
    rows = _use(_stored)
    if rows is _IN_MEMORY:
        return copy.deepcopy(_memory)
    raw = {}
    for key, text in rows.items():
        try:
            raw[key] = json.loads(text)
        except ValueError:
            logger.warning("Setting %r is not valid JSON — falling back to the default", key)
    return normalize_settings(raw)


def load_setting(key: str) -> object:
    """키 하나의 값을 읽어 **표로 검증한 새 객체**로 돌려준다 (#519).

    그 키의 행만 읽고 그 키만 검증한다. 행이 없으면 표의 기본값이고, 깨진 행(JSON이 아님 · 검증에
    걸림)은 기본값 + 경고다 — `load_settings()`가 그 키에 내는 값과 같다. 반환값은 늘 새 깊은
    복사본이라 고쳐도 저장된 값 · 기본값 표가 바뀌지 않는다. 읽기만으로는 DB에 아무것도 쓰지 않는다.
    표에 없는 키는 `KeyError`.
    """
    setting = _setting_or_key_error(key)
    rows = _use(lambda conn: _stored_rows(conn, (key,)))
    if rows is _IN_MEMORY:
        return copy.deepcopy(_memory[key])
    if key not in rows:
        return setting.fallback()
    try:
        value = json.loads(rows[key])
    except ValueError:
        logger.warning("Setting %r is not valid JSON — falling back to the default", key)
        return setting.fallback()
    try:
        return setting.normalize(value)
    except InvalidSetting as reason:
        logger.warning(
            "Setting %r has an invalid value (%s) — falling back to the default", key, reason
        )
        return setting.fallback()


def update_settings(changes: Mapping[str, object]) -> None:
    """넘긴 키만 표로 검증해, **저장된 값과 다른 키의 행만** 한 트랜잭션으로 쓴다 (#519).

    부르는 쪽은 자기가 바꾼 키만 넘긴다 — 설정 전체를 넘기면 읽은 뒤 다른 곳(다른 화면 · 함께 띄운
    다른 실행)이 바꾼 키를 읽을 때의 값으로 되돌린다. 넘기지 않은 키의 행은 읽지도 쓰지도 않는다.
    비교 대상은 잠금을 잡은 뒤 다시 읽은 그 키들의 행이다 — 행이 없으면 표의 기본값, JSON이
    아니면 다른 값으로 본다. 같은 값이면 쓰지 않으므로 행이 없던 키(기본값)는 계속 행이 없다.

    Raises:
        KeyError: 표에 없는 키가 있다 — 아무것도 쓰지 않는다(미등재 키가 조용히 버려지는 일, #159)
        InvalidSetting: 검증에 걸린 값이 있다 — 아무것도 쓰지 않는다
        sqlite3.Error: 잠금 대기 초과 등 DB 오류(손상된 DB는 비켜 두고 새 DB에 쓴다 — `_use`)
    """
    unknown = set(changes) - {setting.key for setting in SCHEMA}
    if unknown:
        raise KeyError(f"not in the settings table: {sorted(unknown)}")
    values = {key: _setting(key).normalize(value) for key, value in changes.items()}

    def write_changed(conn: sqlite3.Connection) -> None:
        """잠금을 잡은 뒤 다시 읽은 그 키들의 행과 비교해 다른 키만 쓴다."""
        with _transaction(conn):
            stored = _stored_rows(conn, tuple(values))
            changed = {key: value for key, value in values.items() if _differs(key, value, stored)}
            _write_rows(conn, changed)

    if _use(write_changed) is _IN_MEMORY:
        _memory.update(copy.deepcopy(values))


def _stored_rows(conn: sqlite3.Connection, keys: tuple[str, ...]) -> dict[str, str]:
    """그 키들의 행만 — 키 → 저장된 JSON 문자열 그대로. 행이 없는 키는 빠진다."""
    marks = ", ".join("?" * len(keys))
    query = f"SELECT key, value FROM settings WHERE key IN ({marks})"
    return dict(conn.execute(query, keys).fetchall())


def _differs(key: str, value: object, stored: dict[str, str]) -> bool:
    """`value`가 저장된 값(행이 없으면 표의 기본값)과 다른가 — JSON이 아닌 행은 다르다고 본다."""
    if key not in stored:
        return value != _setting(key).default
    try:
        return value != json.loads(stored[key])
    except ValueError:
        return True


def open_settings() -> dict:
    """앱 시작 때 한 번 — DB를 열어 버전을 올리고, 깨진 행을 고친 뒤 설정을 돌려준다.

    깨진 행(JSON이 아님 · 검증에 걸림)은 지운다 — 그 키는 기본값으로 읽힌다(경고는 이때 한 번).
    검증이 값을 고친 행(쿠키 값 하나가 문자열이 아님 → 빈 문자열)은 고친 값으로 다시 쓴다. 나머지
    행은 쓰지 않고, 표에 없는 행도 지우지 않는다 — 키를 더해도 DB 버전이 오르지 않으므로 같은
    버전의 새 판이 더한 키일 수 있다.
    """

    def repair(conn: sqlite3.Connection) -> None:
        """깨진 행 지우기 · 고친 행 다시 쓰기를 한 트랜잭션으로."""
        with _transaction(conn):
            _repair_rows(conn)

    _use(repair)
    return load_settings()


def _repair_rows(conn: sqlite3.Connection) -> None:
    """표에 있는 키의 행을 검증해 깨진 행은 지우고 검증이 고친 행은 다시 쓴다."""
    known = {setting.key for setting in SCHEMA}
    broken, fixed = [], {}
    for key, text in _stored(conn).items():
        if key not in known:
            continue
        try:
            value = json.loads(text)
        except ValueError:
            logger.warning("Setting %r is not valid JSON — removed, the default applies", key)
            broken.append(key)
            continue
        try:
            normalized = _setting(key).normalize(value)
        except InvalidSetting as reason:
            logger.warning(
                "Setting %r has an invalid value (%s) — removed, the default applies", key, reason
            )
            broken.append(key)
            continue
        if normalized != value:
            fixed[key] = normalized
    conn.executemany("DELETE FROM settings WHERE key = ?", [(key,) for key in broken])
    _write_rows(conn, fixed)


def reset_settings(key: str | None = None) -> None:
    """설정을 기본값으로 되돌린다 — 그 키의 행(키가 없으면 전부)을 지운다. 읽으면 기본값이 나온다.

    설정 파일을 지워 초기화하던 길이 없어져 둔 것이다. 설정 창 고급 탭의 설정 초기화가 전부를 지운다(#649).
    표에 없는 키는 `KeyError`.
    """
    global _memory
    if key is not None:
        _setting_or_key_error(key)

    def delete_rows(conn: sqlite3.Connection) -> None:
        """그 키의 행(키가 없으면 전부)을 지운다."""
        with _transaction(conn):
            if key is None:
                conn.execute("DELETE FROM settings")
            else:
                conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    if _use(delete_rows) is _IN_MEMORY:
        if key is None:
            _memory = default_settings()
        else:
            _memory[key] = _setting(key).fallback()


def _setting_or_key_error(key: str) -> Setting:
    """표에서 키의 줄 — 없으면 `KeyError`."""
    for setting in SCHEMA:
        if setting.key == key:
            return setting
    raise KeyError(f"not in the settings table: {key!r}")


def load_cookies() -> dict:
    """등록된 치지직 인증 쿠키를 {NID_AUT, NID_SES} 형태로 읽는다 (#170).

    조립의 단일 지점이다. 미설정 키는 빈 문자열이다. 다운로드 워커 스레드에서도 불린다 — cookies
    행만 읽는다(#519).
    """
    data = load_setting("cookies")
    return {name: data.get(name, "") for name in COOKIE_NAMES}
