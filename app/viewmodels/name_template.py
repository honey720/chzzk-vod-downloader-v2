"""파일명 템플릿에 넣을 카드 값과 화면에 보일 이름 모양을 만든다 (#648).

이름 조립 · 정제 · 길이 맞춤은 core/utils/paths.py 한 곳이다. 이 모듈은 카드에서 토큰 값을 꺼내 넘기고,
설정 창 미리 보기와 카드 편집 창의 파일명 칸 앞뒤 글을 그 함수로 만든다.
"""

import re
from datetime import datetime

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
    split_name_template,
)

# 설정 창(View)이 쓰는 템플릿 검사 이름은 이 모듈을 거쳐 내보낸다 — View는 core를 직접 부르지 않는다
__all__ = [
    "MAX_NAME_TEMPLATE",
    "NAME_TOKENS",
    "TEMPLATE_TOO_LONG",
    "TEMPLATE_UNKNOWN_TOKEN",
    "around_title",
    "name_fields",
    "name_template_problem",
    "preview_name",
]

# 카드 날짜 글(`YYYY-MM-DD HH:MM:SS`)의 앞 — 모르는 꼴이면 {upload_date}는 빈 글이다
_DATE_HEAD = re.compile(r"\d{4}-\d{2}-\d{2}")
# {title}이 없는 템플릿에서 파일명 칸 뒤에 붙는 표시 — 칸 글이 이름에 들어가지 않음을 보인다
_NOT_USED = " → "


def name_fields(item: ContentItem, now: datetime) -> NameFields:
    """카드에서 템플릿 토큰 값을 꺼낸다 — 모르는 값은 빈 글이다.

    Args:
        now: {download_date}로 적을 시각(로컬) — 받기 시작해 이름을 정하는 때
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


def preview_name(template: str, item: ContentItem, now: datetime) -> str:
    """카드 하나를 받을 때의 파일 이름 — 전체 다운로드 · 길이를 맞추기 전 · 중복 표시 없음."""
    return (
        output_name(
            item.title, item.resolution, item.resolution_tag, template, name_fields(item, now)
        )
        + ".mp4"
    )


def around_title(
    item: ContentItem,
    title: str,
    resolution: int,
    tag: str,
    sections: int,
    now: datetime,
) -> tuple[str, str]:
    """카드 편집 창 파일명 칸의 (앞 글, 뒤 글) — 카드의 템플릿에서 첫 ``{title}`` 앞과 뒤다.

    중복 회피 「 (n)」과 긴 이름 자르기는 받을 때 정해지므로 넣지 않는다. 구간 이름에는 원본 표시(tag)가
    붙지 않는다. 구간이 둘 이상이면 첫 이름 뒤에 「…」를 붙인다. ``{title}``이 없는 템플릿이면 앞은 비고 뒤는
    「 → 이름」이다.

    Args:
        title: 파일명 칸의 지금 글 — ``{title}``이 둘 이상일 때 뒤 글에 들어간다
        tag: 해상도 뒤 원본 표시(「(원본)」 또는 빈 글 — ``file_tag``)
        sections: 구간 수(0이면 전체 다운로드)
    """
    fields = name_fields(item, now)
    pieces = split_name_template(item.name_template, resolution, "" if sections else tag, fields)
    ending = "_1.mp4" if sections else ".mp4"
    if sections > 1:
        ending += " …"
    if len(pieces) == 1:
        return "", _NOT_USED + (pieces[0] or "video") + ending
    safe_title = sanitize_filename(title) or "video"
    return pieces[0], safe_title.join(pieces[1:]) + ending
