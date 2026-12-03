"""카드를 등록할 때 파일명 템플릿으로 파일 이름을 채우고, 그 이름으로 저장 경로를 만든다 (#648).

카드는 등록할 때 쓴 템플릿과 토큰 값을 들고 있다 — 설정에서 템플릿을 바꿔도 이미 등록한 카드는 그대로다.
그 템플릿을 카드의 지금 값(해상도 등)으로 푼 것이 자동 이름(`ContentItem.auto_file_name`)이다. 카드의 파일
이름(`ContentItem.file_name`, 확장자 앞까지)이 자동 이름과 같으면 자동이고 해상도를 바꾸면 이름 전체를 다시
만든다. 다르면 사용자가 고친 이름이고 해상도를 바꿔도 그대로다. 편집 창의 파일명 칸이 그 값을 고친다(오너
2026-12-02).

`{added_date}`는 카드를 목록에 추가(등록)한 날이다. 등록할 때 토큰 값에 한 번 적고 다시 적지 않는다 — 받기를
시작해도 이름은 그대로이고, 해상도를 바꿔 자동 이름을 다시 만들 때도 그 날짜를 쓴다(오너 2026-12-03).

이름 조립 · 정제 · 길이 맞춤 · 중복 회피는 core/utils/paths.py 한 곳이다. 받을 때는 카드의 파일 이름을
템플릿 `{title}` 하나짜리로 넘긴다 — 금지 글자 · 길이 처리(파일명 계약 #647)가 사용자가 쓴 이름에도
그대로 걸린다.
"""

import re
from datetime import date

from app.system.settings import DEFAULT_FILE_NAME_TEMPLATE
from app.viewmodels.data import ContentItem
from core.chzzk.url_parser import extract_content_no
from core.utils.paths import (
    MAX_NAME_TEMPLATE,
    NAME_TOKENS,
    TEMPLATE_TOO_LONG,
    TEMPLATE_UNKNOWN_TOKEN,
    NameFields,
    name_template_problem,
    output_name,
    sanitize_filename,
)

# 설정 창(View)이 쓰는 템플릿 검사 이름은 이 모듈을 거쳐 내보낸다 — View는 core를 직접 부르지 않는다
__all__ = [
    "AS_IS_TEMPLATE",
    "DEFAULT_FILE_NAME_TEMPLATE",
    "MAX_NAME_TEMPLATE",
    "NAME_TOKENS",
    "TEMPLATE_TOO_LONG",
    "TEMPLATE_UNKNOWN_TOKEN",
    "effective_template",
    "ensure_file_name",
    "fill_file_name",
    "name_fields",
    "name_template_problem",
    "preview_name",
    "usable_file_name",
]

# 카드의 파일 이름을 그대로 산출물 이름으로 쓰는 템플릿 — 그 이름이 `{title}` 자리에 들어간다
AS_IS_TEMPLATE = "{title}"
# 카드 날짜 글(`YYYY-MM-DD HH:MM:SS`)의 앞 — 모르는 꼴이면 {live_date}는 빈 글이다
_DATE_HEAD = re.compile(r"\d{4}-\d{2}-\d{2}")


def name_fields(item: ContentItem, today: date | None = None) -> NameFields:
    """카드에서 템플릿 토큰 값을 꺼낸다 — 모르는 값은 빈 글이다.

    {live_date}는 카드 날짜(`live_open_date`)의 날짜 부분이다. 그 값은 조회 응답의 라이브 시작 시각
    (`liveOpenDate`)이고, 다시 보기가 아닌 업로드 영상은 공개 시각(`publishDate`)이다(app/network.py).

    Args:
        today: {added_date}로 적을 날짜(카드를 추가한 날) — 없으면 오늘(로컬)
    """
    live = _DATE_HEAD.match(str(item.live_open_date or ""))
    return NameFields(
        live_date=live.group(0) if live else "",
        added_date=(today or date.today()).isoformat(),
        video_id=extract_content_no(item.vod_url)[1] or "",
        channel=_known(item.channel_name),
    )


def _known(channel: object) -> str:
    """채널명 — 조회 응답에 없을 때의 자리 글(「Unknown Channel」)과 null은 빈 글로 본다."""
    return "" if channel in (None, "Unknown Channel") else str(channel)


def effective_template(template: str) -> str:
    """빈 템플릿은 기본 템플릿으로 친다(오너 2026-12-02)."""
    return template or DEFAULT_FILE_NAME_TEMPLATE


def preview_name(template: str, item: ContentItem, today: date | None = None) -> str:
    """카드 하나를 그 템플릿으로 등록할 때의 파일 이름 — 길이를 맞추기 전 · 중복 표시 없음.

    `{resolution}`은 「1080p」 꼴이다 — 원본 표시는 넣지 않는다(`ContentItem.auto_file_name`과 같다).
    `{added_date}`는 `today`(없으면 오늘)다 — 지금 추가하면 적힐 날이다.
    """
    fields = name_fields(item, today)
    return (
        output_name(item.title, item.resolution, "", effective_template(template), fields) + ".mp4"
    )


def fill_file_name(item: ContentItem, template: str, today: date | None = None) -> None:
    """등록할 때 카드에 템플릿 · 토큰 값을 적고 파일 이름을 자동 이름으로 채운다.

    카드를 목록에 넣기 전에 한 번 부른다. 해상도는 카드가 지금 든 값이다 — 뒤에 기본 해상도를 고르면
    `ContentItem.select_rep`가 자동 이름을 새 해상도로 다시 만든다.
    """
    item.name_template = effective_template(template)
    item.name_fields = name_fields(item, today)
    item.file_name = item.auto_file_name()


def ensure_file_name(item: ContentItem) -> str:
    """카드의 파일 이름 — 아직 채우지 않은 카드(등록을 거치지 않고 만든 카드)는 기본 템플릿으로 채운다."""
    if not item.file_name:
        fill_file_name(item, DEFAULT_FILE_NAME_TEMPLATE)
    return item.file_name


def usable_file_name(text: str) -> str:
    """파일명 칸 글에서 파일 이름에 쓸 수 없는 글자를 뺀 이름 — 빈 글이면 저장할 수 없다.

    받을 때 core가 같은 정제를 한 번 더 한다(파일명 계약 #647). 칸을 저장할 때 미리 빼 두면 카드에 보이는
    이름이 실제 파일 이름과 같다.
    """
    return sanitize_filename(text)
