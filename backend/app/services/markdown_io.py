from __future__ import annotations

import re
from dataclasses import dataclass

from app.models import Trip


@dataclass
class ParsedDayBlock:
    day_number: int
    title: str
    date_str: str | None
    content_md: str
    map_provider: str | None
    map_url: str | None


DAY_HEADING_RE = re.compile(
    r"^(#{1,3})\s*(?:🗓️\s*)?(?:Day|DAY|第)\s*(\d+)\s*(?:天|日)?\s*[:：｜|\-—]?\s*(.*)$"
)
MAP_LINK_RE = re.compile(
    r"https?://(?:www\.)?(?:google\.com/maps/[^\s)]+|maps\.app\.goo\.gl/[^\s)]+|ditu\.amap\.com/[^\s)]+|surl\.amap\.com/[^\s)]+|uri\.amap\.com/[^\s)]+|map\.baidu\.com/[^\s)]+|j\.map\.baidu\.com/[^\s)]+)"
)
DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


def detect_map_provider(url: str) -> str:
    lowered = url.lower()
    if "amap.com" in lowered or "gaode" in lowered:
        return "amap"
    if "baidu.com" in lowered:
        return "baidu"
    return "google"


def heal_broken_markdown(markdown: str) -> str:
    """Heals legacy corrupted Markdown lines ending with escaped `\\*\\*` (from broken WYSIWYG serializers)."""
    if not markdown:
        return ""
    text = markdown.replace("\r\n", "\n")
    text = re.sub(
        r"^(\s*[-*]\s+(?:\[[ xX]\]\s+)?)([^\n]+?)\\\*\\\*(\s*)$",
        lambda m: f"{m.group(1)}**{m.group(2).replace(r'\*\*', '').strip()}**{m.group(3)}",
        text,
        flags=re.MULTILINE,
    )
    return text


def strip_bare_map_links(markdown: str) -> tuple[str, str | None, str | None]:
    """Extracts any standalone map link (Google/Amap/Baidu) out of itinerary prose
    so the Notion-style itinerary canvas stays clean while the Map tab automatically receives it.
    """
    markdown = heal_broken_markdown(markdown)
    found_url: str | None = None
    found_provider: str | None = None
    cleaned_lines: list[str] = []

    for line in markdown.splitlines():
        stripped = line.strip()
        m = MAP_LINK_RE.fullmatch(stripped)
        if m:
            if not found_url:
                found_url = m.group(0)
                found_provider = detect_map_provider(found_url)
            continue
        cleaned_lines.append(line)

    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()
    return cleaned, found_provider, found_url


def export_trip_to_markdown(trip: Trip, include_completed_callout: bool = False) -> str:
    lines: list[str] = [f"# {trip.title}"]
    meta_parts: list[str] = []
    if trip.destination:
        meta_parts.append(f"**目的地：** {trip.destination}")
    if trip.start_date or trip.end_date:
        meta_parts.append(f"**日期：** {trip.start_date or '?'} ~ {trip.end_date or '?'}")
    if trip.total_budget:
        meta_parts.append(f"**总预算：** {trip.total_budget:,.0f} {trip.base_currency}")
    if meta_parts:
        lines.append("\n" + " ｜ ".join(meta_parts))
    if trip.summary_md:
        lines.append("\n" + trip.summary_md.strip())

    sorted_days = sorted(trip.days, key=lambda d: d.day_number)
    for day in sorted_days:
        lines.append("\n---\n")
        status_tag = " ✅ [已完成]" if (include_completed_callout and day.is_completed) else ""
        date_tag = f" ({day.date_str})" if day.date_str else ""
        heading = (
            day.title
            if re.match(r"^(?:Day|DAY|第)\s*\d+", day.title)
            else f"Day {day.day_number}｜{day.title}"
        )
        lines.append(f"# {heading}{date_tag}{status_tag}\n")
        if day.content_md.strip():
            lines.append(day.content_md.strip())

    return "\n".join(lines).strip() + "\n"


def parse_markdown_into_days(markdown: str) -> tuple[str, list[ParsedDayBlock]]:
    lines = markdown.replace("\r\n", "\n").split("\n")
    preamble: list[str] = []
    days: list[ParsedDayBlock] = []
    current_day_num: int | None = None
    current_title: str = ""
    current_date: str | None = None
    current_lines: list[str] = []

    def flush_current() -> None:
        nonlocal current_day_num, current_title, current_date, current_lines
        if current_day_num is not None:
            raw_body = "\n".join(current_lines).strip()
            clean_body, m_prov, m_url = strip_bare_map_links(raw_body)
            days.append(
                ParsedDayBlock(
                    day_number=current_day_num,
                    title=current_title.strip() or f"Day {current_day_num}",
                    date_str=current_date,
                    content_md=clean_body,
                    map_provider=m_prov,
                    map_url=m_url,
                )
            )
        current_day_num = None
        current_title = ""
        current_date = None
        current_lines = []

    for line in lines:
        match = DAY_HEADING_RE.match(line.strip())
        if match:
            flush_current()
            num = int(match.group(2))
            rest = match.group(3).strip()
            date_match = DATE_RE.search(rest)
            current_date = date_match.group(1) if date_match else None
            clean_rest = re.sub(r"\(?\b20\d{2}-\d{2}-\d{2}\b\)?", "", rest).strip(" ｜|-—")
            current_day_num = num
            current_title = f"Day {num}｜{clean_rest}" if clean_rest else f"Day {num}"
        else:
            if current_day_num is None:
                preamble.append(line)
            else:
                current_lines.append(line)

    flush_current()

    if not days and markdown.strip():
        clean_body, m_prov, m_url = strip_bare_map_links(markdown.strip())
        days.append(
            ParsedDayBlock(
                day_number=1,
                title="Day 1｜导入行程",
                date_str=None,
                content_md=clean_body,
                map_provider=m_prov,
                map_url=m_url,
            )
        )
        return "", days

    return "\n".join(preamble).strip(), days
