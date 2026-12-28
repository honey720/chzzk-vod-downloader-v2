"""설정 키 표 게이트 (#257 · #475) — 표 단일 출처 · 깨진 값의 기본값 폴백.

핵심 단언은 **"새 키를 넣을 때 손댈 곳이 2(표 한 줄 + 사용처)인가"**다. `TestTheTableIsTheSingleSource`가
표에 임시 줄 하나를 붙이고 **다른 코드를 전혀 건드리지 않은 채** 등재 · 기본값 · 검증 ·
`open_settings`(시작 경로) 통과 후 보존이 전부 되는지 잰다. 기본값 dict가 표와 따로 하드코딩돼 있으면
(두 출처) 임시 키가 그 dict에 없어 여기서 실패한다 — 이 게이트가 없으면 "빠뜨려도 조용하다"
(#159·#253 전례)를 아무것도 막지 못한다.

그 밖: 기존 키 다섯과 #495의 세 키의 깨진 값이 전부 기본값 폴백 + 경고(시작 크래시 0, `open_settings` = 실제
시작 경로) · `window` 화이트리스트(`parse_saved_window` — 순수 파이썬 값).

#475에서 저장소가 config.json에서 설정 DB로 바뀌었다 — 씨앗과 판정은 DB를 직접 읽고 쓴다
(tests/support/settings_db.py, 제품 함수 미사용). config.json 시절의 버전 · 마이그레이션 게이트
(`version` 키 · `MIGRATIONS`)와 "표 순서 = 파일 키 순서" 게이트는 그 대상이 사라져 지웠다 — DB 버전 ·
올리기 단계 · config.json 가져오기는 tests/app/logic/test_settings_store.py가 잰다.

앱 데이터 폴더는 conftest의 autouse 픽스처가 테스트마다 임시 폴더로 격리한다. 위젯을 만들지 않는다.
"""

import json
import os

import pytest

import app.system.settings as settings_module
from app.system.settings import InvalidSetting, Setting, parse_saved_window
from tests.support.settings_db import read_settings, write_rows, write_settings

#: 테스트가 쓰는 자리표시 인증 값 — 실제 쿠키가 아니다.
COOKIES = {"NID_AUT": "aut-placeholder", "NID_SES": "ses-placeholder"}

#: 현재 스키마의 온전한 config — 정규화가 아무것도 바꾸지 않아야 하는 기준선.
VALID = {
    "cookies": dict(COOKIES),
    "afterDownload": "sleep",
    "language": "ko_KR",
    "downloadPath": "D:/vod",
    "window": {"x": 10, "y": 20, "width": 700, "height": 600, "maximized": False},
    "favoritePaths": [{"name": "녹화", "path": "D:/rec"}],
    "recentPaths": ["E:/vod", "D:/old"],
    "sortOrder": "title:desc",
    "cardCompactThumbnail": True,
    "cardStateTint": False,
    "animations": False,
    "defaultResolution": 720,
    "theme": "light",
    "fileNameTemplate": "{channel} {title}",
    "finishNotice": False,
    "verboseLog": True,
    "checkUpdates": False,
    "dismissedUpdate": "2.13.0",
}


def _write(cfg: dict) -> None:
    """설정 테이블에 키마다 값을 직접 쓴다(제품의 save_settings 미사용)."""
    write_settings(cfg)


def _read() -> dict:
    """설정 테이블을 직접 읽는다(제품의 load_settings 미사용)."""
    return read_settings()


def _warnings(caplog) -> list[str]:
    """WARNING 이상 메시지."""
    return [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


class TestTheTableIsTheSingleSource:
    """★ 표에 임시 줄 하나를 붙이고 다른 코드를 안 건드린 채 등재·기본값·검증·보존이 전부 되는가."""

    PROBE_DEFAULT = 7

    @pytest.fixture
    def probe(self, monkeypatch) -> Setting:
        """표에 `_probe` 줄을 추가한다 — 정수만 받고 기본값 7. 다른 코드는 손대지 않는다."""

        def integer(value: object) -> int:
            """bool 아닌 정수만."""
            if isinstance(value, bool) or not isinstance(value, int):
                raise InvalidSetting(type(value).__name__)
            return value

        row = Setting("_probe", self.PROBE_DEFAULT, integer)
        monkeypatch.setattr(settings_module, "SCHEMA", (*settings_module.SCHEMA, row))
        return row

    def test_a_new_row_is_registered_in_the_defaults_and_the_fresh_database(self, probe) -> None:
        """등재: 기본값 표와 첫 시작의 읽기 둘 다에 임시 키가 있고, 기본값의 행은 쓰지 않는다."""
        assert settings_module.default_settings()["_probe"] == self.PROBE_DEFAULT, (
            "기본값 표가 표에서 도출되지 않는다(하드코딩된 dict가 따로 있다)"
        )
        cfg = settings_module.open_settings()  # DB 생성
        assert cfg["_probe"] == self.PROBE_DEFAULT
        assert "_probe" not in _read(), "기본값을 행으로 썼다 — DB에는 사용자가 정한 키의 행만 둔다"

    def test_a_missing_key_is_filled_with_the_row_default_on_startup(self, probe) -> None:
        """기본값: 행이 없는 키는 시작 경로(`open_settings`)를 거쳐도 표의 기본값으로 읽히고 행은 없다."""
        _write(VALID)  # `_probe` 없음
        assert settings_module.load_settings()["_probe"] == self.PROBE_DEFAULT
        assert settings_module.open_settings()["_probe"] == self.PROBE_DEFAULT
        assert "_probe" not in _read(), "행이 없던 키에 기본값 행을 썼다"

    def test_a_broken_value_falls_back_to_the_row_default_with_a_warning(
        self, probe, caplog
    ) -> None:
        """검증: 표의 검증기에 걸린 값은 기본값으로 대체되고 경고가 남는다."""
        _write({**VALID, "_probe": "seven"})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            cfg = settings_module.open_settings()
        assert cfg["_probe"] == self.PROBE_DEFAULT
        assert "_probe" not in _read(), "깨진 행이 지워지지 않았다"
        assert any("'_probe'" in m for m in _warnings(caplog)), _warnings(caplog)

    def test_a_valid_value_survives_open_settings(self, probe) -> None:
        """보존: 유효한 값은 시작 경로를 거쳐도 그대로다 — 미등재 키를 지우는 함정이 여기서 잡힌다."""
        _write({**VALID, "_probe": 42})
        assert settings_module.open_settings()["_probe"] == 42
        assert _read()["_probe"] == 42, "정규화가 표의 키를 지웠다"

    def test_unknown_keys_are_dropped_from_what_the_app_reads(self) -> None:
        """표에 없는 키는 읽은 설정에 없다 — 등재가 보존의 전제."""
        _write({**VALID, "stray": 1})
        assert "stray" not in settings_module.open_settings()
        assert "stray" not in settings_module.load_settings()

    def test_an_unknown_row_is_left_in_the_table(self) -> None:
        """표에 없는 행은 지우지 않는다 — 같은 DB 버전의 새 판이 더한 키를 옛 판이 지우지 않게.

        키를 더해도 DB 버전(user_version)은 오르지 않는다(#475) — 새 판의 키는 옛 판에 낯선 행이다.
        """
        _write({**VALID, "stray": 1})
        settings_module.open_settings()
        assert _read()["stray"] == 1


class TestBrokenValuesFallBackInsteadOfCrashing:
    """기존 키 다섯과 #495의 세 키의 깨진 값 — 시작 경로(`open_settings`)가 크래시하지 않고 기본값 + 경고."""

    @pytest.mark.parametrize(
        "key, broken",
        (
            ("cookies", "NID_AUT=a; NID_SES=b"),  # AttributeError: 'str' has no 'get' (실측)
            ("cookies", ["a", "b"]),
            ("cookies", None),
            ("downloadPath", ["D:/x"]),  # TypeError: _path_isdir … not list (실측)
            ("downloadPath", {"path": "D:/x"}),  # TypeError: _path_isdir … not dict (실측)
            ("downloadPath", 3),
            ("downloadPath", None),
            ("afterDownload", "hibernate"),
            ("afterDownload", 1),
            ("afterDownload", None),
            ("language", "xx_XX"),
            ("language", ["ko_KR"]),
            ("language", None),
            ("window", "not a dict"),
            ("window", {"x": "a", "y": 0, "width": 700, "height": 600}),
            ("window", None),
            # 저장 위치 즐겨찾기 · 최근 · 정렬(#495) — 모양이 어긋나면 키 전체가 기본값
            ("favoritePaths", {"name": "a", "path": "D:/x"}),
            ("favoritePaths", [{"name": "a"}]),
            ("favoritePaths", [{"name": "", "path": "D:/x"}]),
            ("favoritePaths", [{"name": "a", "path": "D:/x"}, {"name": "a", "path": "D:/y"}]),
            ("favoritePaths", [{"name": "a", "path": "D:/x"}, {"name": "b", "path": "D:/x"}]),
            ("favoritePaths", [{"name": f"n{n}", "path": f"D:/{n}"} for n in range(11)]),
            ("recentPaths", "D:/x"),
            ("recentPaths", ["D:/x", ""]),
            ("recentPaths", ["D:/x", "D:/x"]),
            ("recentPaths", [f"D:/{n}" for n in range(11)]),
            ("recentPaths", None),
            ("sortOrder", "title"),
            ("sortOrder", "size:asc"),
            ("sortOrder", None),
            # 카드 화면(#645) — 색조는 참 · 거짓만, 애니메이션은 참 · 거짓 · null만
            ("cardStateTint", None),
            ("cardStateTint", "true"),
            ("animations", 1),
            ("animations", "null"),
            # 기본 해상도(#646) — "best" 또는 선택지의 정수만. bool · 선택지 밖 · 문자열 숫자 · 소수는 거부
            ("defaultResolution", True),
            ("defaultResolution", 1000),
            ("defaultResolution", "720"),
            ("defaultResolution", 720.5),
            ("defaultResolution", None),
            # 파일명 템플릿(#648) — 쓸 수 있는 글만
            ("fileNameTemplate", "{title}/{resolution}"),
            ("fileNameTemplate", "{title}\n"),
            ("fileNameTemplate", "{foo}"),
            ("fileNameTemplate", "a" * 101),
            ("fileNameTemplate", 1),
            ("fileNameTemplate", None),
            # 테마(#649) — 세 이름만
            ("theme", "auto"),
            ("theme", "Dark"),
            ("theme", ""),
            ("theme", True),
            ("theme", None),
            # 다운로드 끝 알림 · 상세 로그(#649) — 참 · 거짓만
            ("finishNotice", 0),
            ("finishNotice", None),
            ("verboseLog", "true"),
            ("verboseLog", None),
            # 켤 때 새 버전 확인 · 닫은 버전(#919)
            ("checkUpdates", 1),
            ("checkUpdates", None),
            ("dismissedUpdate", 213),
            ("dismissedUpdate", None),
        ),
    )
    def test_the_key_falls_back_and_the_rest_is_preserved(self, key, broken, caplog) -> None:
        """깨진 키만 기본값이 되고 **나머지(인증 값 포함)는 그대로**이며 경고가 남는다."""
        _write({**VALID, key: broken})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            cfg = settings_module.open_settings()  # 크래시가 여기서 났었다
        default = settings_module.default_settings()[key]
        assert cfg[key] == default, (
            f"{key}={broken!r}가 기본값 {default!r}으로 대체되지 않았다: {cfg[key]!r}"
        )
        for other in VALID:
            if other != key:
                assert cfg[other] == VALID[other], f"{key}가 깨졌다고 {other}까지 바뀌었다"
        assert key not in _read(), "깨진 행이 지워지지 않았다 — 그 키는 기본값으로 읽혀야 한다"
        assert _read() == {k: v for k, v in VALID.items() if k != key}
        assert any(f"'{key}'" in m for m in _warnings(caplog)), (
            f"{key}의 폴백이 경고로 남지 않았다: {_warnings(caplog)}"
        )

    def test_a_broken_value_does_not_crash_the_readers(self) -> None:
        """읽기 쪽(`load_cookies`·`load_settings().get`)도 검증된 형태만 본다 — 실측 크래시 두 곳."""
        _write({**VALID, "cookies": "str", "downloadPath": ["x"]})
        assert settings_module.load_cookies() == {"NID_AUT": "", "NID_SES": ""}
        assert settings_module.load_settings()["downloadPath"] == ""

    @pytest.mark.parametrize("text", ("{broken", "", "NaN-ish text"))
    def test_a_row_that_is_not_json_falls_back_alone(self, text, caplog) -> None:
        """값이 JSON이 아닌 행은 그 키만 기본값 + 경고, 나머지 키는 그대로다 — 크래시 아님."""
        write_rows({**{k: json.dumps(v) for k, v in VALID.items()}, "language": text})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            cfg = settings_module.open_settings()
        assert cfg == {**VALID, "language": "system"}
        assert "language" not in _read(), "JSON이 아닌 행이 지워지지 않았다"
        assert any("'language'" in m for m in _warnings(caplog)), _warnings(caplog)

    def test_reading_without_startup_keeps_the_other_keys(self, caplog) -> None:
        """시작 경로를 거치지 않은 읽기에서도 깨진 두 행만 기본값이고 나머지 키는 그대로여야 한다.

        language 행 = JSON 아님 · downloadPath 행 = 숫자 3 · 나머지 VALID
        -> load_settings: language "system" · downloadPath "" · 나머지 VALID · 경고 둘
        """
        rows = {key: json.dumps(value) for key, value in VALID.items()}
        write_rows({**rows, "language": "{broken", "downloadPath": "3"})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            cfg = settings_module.load_settings()
        assert cfg == {**VALID, "language": "system", "downloadPath": ""}
        assert any("'language'" in m for m in _warnings(caplog)), _warnings(caplog)
        assert any("'downloadPath'" in m for m in _warnings(caplog)), _warnings(caplog)

    def test_a_valid_config_is_read_unchanged(self, caplog) -> None:
        """온전한 설정은 값 하나 안 바뀌고 경고도 없다."""
        _write(VALID)
        with caplog.at_level("WARNING", logger="app.system.settings"):
            assert settings_module.open_settings() == VALID
        assert _read() == VALID
        assert _warnings(caplog) == []


class TestCookiePolicy:
    """쿠키는 **문자열이 아닐 때만** 빈 문자열로 대체하고 내용은 검사하지 않는다(오너 결정)."""

    @pytest.mark.parametrize("weird", ("", " ", "not=a;cookie", "한글", "a" * 5000, "\n"))
    def test_string_contents_are_never_inspected(self, weird) -> None:
        """어떤 문자열이든 그대로 남는다 — 형식은 이 앱이 정하지 않는다."""
        _write({**VALID, "cookies": {"NID_AUT": weird, "NID_SES": "ses-placeholder"}})
        cfg = settings_module.open_settings()
        assert cfg["cookies"] == {"NID_AUT": weird, "NID_SES": "ses-placeholder"}

    def test_only_the_non_string_value_is_cleared(self, caplog) -> None:
        """값 하나가 숫자면 그 값만 비우고 다른 쿠키는 남긴다 — 통째로 지우지 않는다."""
        _write({**VALID, "cookies": {"NID_AUT": 12345, "NID_SES": "ses-placeholder"}})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            cfg = settings_module.open_settings()
        assert cfg["cookies"] == {"NID_AUT": "", "NID_SES": "ses-placeholder"}
        assert any("cookies.NID_AUT" in m for m in _warnings(caplog))

    def test_extra_cookie_keys_are_left_alone(self) -> None:
        """두 이름 밖의 키는 건드리지 않는다."""
        _write({**VALID, "cookies": {**COOKIES, "OTHER": "kept"}})
        assert settings_module.open_settings()["cookies"] == {**COOKIES, "OTHER": "kept"}

    def test_a_missing_cookie_name_is_tolerated(self) -> None:
        """이름이 하나 빠져도 나머지는 그대로이고 `load_cookies`가 빈 값으로 채운다."""
        _write({**VALID, "cookies": {"NID_AUT": "aut-placeholder"}})
        assert settings_module.open_settings()["cookies"] == {"NID_AUT": "aut-placeholder"}
        assert settings_module.load_cookies() == {"NID_AUT": "aut-placeholder", "NID_SES": ""}

    def test_warnings_never_contain_the_value(self, caplog) -> None:
        """경고에 값을 찍지 않는다 — 인증 값이 로그에 남으면 안 된다."""
        _write({**VALID, "cookies": {"NID_AUT": ["secret-list-item"], "NID_SES": "s"}})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            settings_module.open_settings()
        _write({**VALID, "cookies": ["secret-list-item"]})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            settings_module.open_settings()
        assert _warnings(caplog), "전제: 경고가 났어야 한다"
        assert not any("secret" in m for m in _warnings(caplog)), _warnings(caplog)


class TestLoadConfigReturnsAValidatedCopy:
    """`load_settings()`는 검증된 **복사본**을 돌려준다 — DB는 손대지 않는다."""

    def test_load_does_not_rewrite_the_database(self) -> None:
        """읽기만으로는 DB 파일이 바뀌지 않는다(정규화된 결과는 반환값에만)."""
        _write({**VALID, "downloadPath": 3, "stray": 1})
        before = os.stat(settings_module.database_path()).st_mtime_ns
        cfg = settings_module.load_settings()
        assert cfg["downloadPath"] == "" and "stray" not in cfg
        assert os.stat(settings_module.database_path()).st_mtime_ns == before
        assert _read()["downloadPath"] == 3

    def test_each_load_is_an_independent_object(self) -> None:
        """두 번 읽으면 중첩 dict까지 서로 다른 객체다."""
        _write(VALID)
        first, second = settings_module.load_settings(), settings_module.load_settings()
        first["cookies"]["NID_AUT"] = "changed"
        first["window"]["x"] = 999
        assert second["cookies"]["NID_AUT"] == "aut-placeholder"
        assert second["window"]["x"] == 10

    def test_defaults_come_out_as_fresh_copies(self) -> None:
        """표의 기본값 객체가 새어 나오지 않는다 — 반환값을 고쳐도 다음 기본값은 깨끗하다."""
        _write({})  # 행 없음 — 전부 기본값
        cfg = settings_module.load_settings()
        cfg["cookies"]["NID_AUT"] = "polluted"
        cfg["window"]["x"] = 1
        assert settings_module.load_settings()["cookies"]["NID_AUT"] == ""
        assert settings_module.default_settings()["window"] == {}


class TestWindowWhitelist:
    """`parse_saved_window` — 원하는 형태만 통과한다(#253). 순수 파이썬 값."""

    def test_a_proper_record_parses(self) -> None:
        """형태가 맞는 기록은 ((x, y, width, height), 최대화)로 나온다 — Qt 타입이 아니다."""
        assert parse_saved_window(
            {"x": 1, "y": 2, "width": 700, "height": 600, "maximized": True}
        ) == ((1, 2, 700, 600), True)

    def test_integral_floats_are_accepted_and_maximized_defaults_to_false(self) -> None:
        """JSON을 거치며 700.0처럼 실수가 된 정수는 받는다 — 정수값이면 형태가 같다."""
        parsed = parse_saved_window({"x": 1.0, "y": 2.0, "width": 700.0, "height": 600.0})
        assert parsed == ((1, 2, 700, 600), False)
        assert all(type(n) is int for n in parsed[0])

    @pytest.mark.parametrize(
        "bad",
        (
            {"x": 1e1000, "y": 0, "width": 700, "height": 600},
            {"x": 0, "y": 0, "width": 700, "height": -1e1000},
            {"x": 10**30, "y": 0, "width": 700, "height": 600},
            {"x": -(2**31) - 1, "y": 0, "width": 700, "height": 600},
            {"x": 0, "y": 0, "width": 2**31, "height": 600},
            {"x": float("nan"), "y": 0, "width": 700, "height": 600},
            {"x": True, "y": 0, "width": 700, "height": 600},
            {"x": 0.5, "y": 0, "width": 700, "height": 600},
            {"x": "1", "y": 0, "width": 700, "height": 600},
            {"x": 0, "y": 0, "width": 0, "height": 600},
            {"x": 0, "y": 0, "width": 700},
            {"x": 0, "y": 0, "width": 700, "height": 600, "maximized": 1},
            [],
            "x",
            None,
            {},
        ),
    )
    def test_anything_else_is_rejected(self, bad) -> None:
        """화이트리스트 밖의 값은 전부 None — 예외가 아니라 정상 반환이다."""
        assert parse_saved_window(bad) is None, f"화이트리스트가 {bad!r}를 통과시켰다"

    def test_the_boundary_of_the_int_range_is_inclusive(self) -> None:
        """32비트 int의 양 끝값은 범위 안이다."""
        assert (
            parse_saved_window({"x": 2**31 - 1, "y": -(2**31), "width": 1, "height": 1}) is not None
        )

    def test_the_table_uses_the_same_whitelist(self, caplog) -> None:
        """표의 `window` 줄이 같은 화이트리스트를 쓴다 — 빈 dict는 기록 없음으로 통과, 깨진 기록은 {}."""
        _write({**VALID, "window": {}})
        assert settings_module.open_settings()["window"] == {}
        _write({**VALID, "window": {"x": 0, "y": 0, "width": 2**31, "height": 600}})
        with caplog.at_level("WARNING", logger="app.system.settings"):
            assert settings_module.open_settings()["window"] == {}
        assert any("'window'" in m for m in _warnings(caplog))
