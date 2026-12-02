"""카드를 등록할 때 파일명 템플릿으로 파일 이름을 채우고, 그 이름으로 저장 경로를 만든다 (#648).

템플릿은 카드를 등록할 때 파일 이름을 처음 채우는 양식일 뿐이다 — 채운 뒤에는 카드와 묶이지 않고,
카드는 파일 이름 전체(`ContentItem.file_name`, 확장자 앞까지) 하나만 든다. 편집 창의 파일명 칸이 그 값을
그대로 고친다(오너 2026-12-02).

이름 조립 · 정제 · 길이 맞춤 · 중복 회피는 core/utils/paths.py 한 곳이다. 받을 때는 카드의 파일 이름을
템플릿 `{title}` 하나짜리로 넘긴다 — 금지 글자 · 길이 처리(파일명 계약 #647)가 사용자가 쓴 이름에도
그대로 걸린다.
"""

import re
from datetime import datetime

from app.system.settings import DEFAULT_FILE_NAME_TEMPLATE
from app.viewmodels.data import ContentItem, resolution_text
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
# 카드 날짜 글(`YYYY-MM-DD HH:MM:SS`)의 앞 — 모르는 꼴이면 {upload_date}는 빈 글이다
_DATE_HEAD = re.compile(r"\d{4}-\d{2}-\d{2}")
# 이름을 채울 때 해상도 자리를 찾는 표지 — 사용 영역 글자라 정제에서 지워지지 않고 제목에도 나오지 않는다
_SPOT_MARK = ""


def name_fields(item: ContentItem, now: datetime) -> NameFields:
    """카드에서 템플릿 토큰 값을 꺼낸다 — 모르는 값은 빈 글이다.

    Args:
        now: {download_date}로 적을 시각(로컬) — 카드를 등록하는 때
    """
    date = _DATE_HEAD.match(str(item.live_open_date or ""))
    return NameFields(
        upload_date=date.group(0) if date else "",
        download_date=now.strftime("%Y-%m-%d %H-%M"),
        video_id=extract_content_no(item.vod_url)[1] or "",
        channel=_known(item.channel_name),
    )


def _known(channel: object) -> str:
    """채널명 — 조회 응답에 없을 때의 자리 글(「Unknown Channel」)과 null은 빈 글로 본다."""
    return "" if channel in (None, "Unknown Channel") else str(channel)


def effective_template(template: str) -> str:
    """빈 템플릿은 기본 템플릿으로 친다(오너 2026-12-02)."""
    return template or DEFAULT_FILE_NAME_TEMPLATE


def preview_name(template: str, item: ContentItem, now: datetime) -> str:
    """카드 하나를 그 템플릿으로 등록할 때의 파일 이름 — 길이를 맞추기 전 · 중복 표시 없음."""
    return (
        output_name(
            item.title,
            item.resolution,
            item.resolution_tag,
            effective_template(template),
            name_fields(item, now),
        )
        + ".mp4"
    )


def fill_file_name(item: ContentItem, template: str, now: datetime) -> None:
    """등록할 때 카드의 파일 이름을 템플릿으로 채운다 — 해상도 글의 자리도 함께 적는다.

    카드를 목록에 넣기 전에 한 번 부른다. 해상도는 카드가 지금 든 값이다 — 뒤에 기본 해상도를 고르면
    `ContentItem.select_rep`가 이름 안의 해상도 글을 따라 바꾼다.
    """
    template = effective_template(template)
    fields = name_fields(item, now)
    shown = resolution_text(item.resolution, item.resolution_tag)
    name = output_name(item.title, item.resolution, item.resolution_tag, template, fields)
    # 해상도 자리에 표지를 넣어 푼 이름에서 자리를 센다 — 자리는 이름 끝에서 세므로 그 뒤에 있는 해상도
    # 글이 표지에서 실제 글로 바뀌는 길이 차이를 더한다
    marked = output_name(item.title, _SPOT_MARK, "", template, fields)
    mark = _SPOT_MARK + "p"
    spots = []
    end = len(marked)
    while (start := marked.rfind(mark, 0, end)) != -1:
        after = marked[start + len(mark) :]
        spots.append(len(after) + after.count(mark) * (len(shown) - len(mark)))
        end = start
    item.file_name = name
    if not spots:
        item.name_resolution, item.name_resolution_spots = "", ()
    elif marked.replace(mark, shown) == name:
        item.name_resolution, item.name_resolution_spots = shown, tuple(spots)
    else:
        # 제목 · 채널에 표지 글자가 있었다 — 자리는 모르고 이름에 해상도 글이 하나일 때만 따라간다
        item.name_resolution, item.name_resolution_spots = shown, ()


def ensure_file_name(item: ContentItem, now: datetime) -> str:
    """카드의 파일 이름 — 아직 채우지 않은 카드(등록을 거치지 않고 만든 카드)는 기본 템플릿으로 채운다."""
    if not item.file_name:
        fill_file_name(item, DEFAULT_FILE_NAME_TEMPLATE, now)
    return item.file_name


def usable_file_name(text: str) -> str:
    """파일명 칸 글에서 파일 이름에 쓸 수 없는 글자를 뺀 이름 — 빈 글이면 저장할 수 없다.

    받을 때 core가 같은 정제를 한 번 더 한다(파일명 계약 #647). 칸을 저장할 때 미리 빼 두면 카드에 보이는
    이름이 실제 파일 이름과 같다.
    """
    return sanitize_filename(text)
