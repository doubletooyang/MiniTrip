from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from app.models import Trip
from app.services.bricks import is_zh_language


def _ics_escape(raw: str) -> str:
    return (
        (raw or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
    )


def _fold_ics_line(line: str, max_octets: int = 75) -> str:
    """Strict RFC 5545 Section 3.1 line folding at <= 75 UTF-8 octets per line.
    Iterates Unicode code points so multi-byte Chinese/emoji characters are NEVER split mid-sequence.
    """
    if len(line.encode("utf-8")) <= max_octets:
        return line
    out: list[str] = []
    buf: list[str] = []
    cur_bytes = 0
    limit = max_octets  # First line allows 75 octets; folded continuations start with 1-byte space -> 74 payload octets
    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if cur_bytes + ch_bytes > limit and buf:
            out.append("".join(buf))
            buf = [" ", ch]
            cur_bytes = 1 + ch_bytes
            limit = max_octets
        else:
            buf.append(ch)
            cur_bytes += ch_bytes
    if buf:
        out.append("".join(buf))
    return "\r\n".join(out)


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def export_trip_to_ics(trip: Trip) -> str:
    """Export a MiniTrip itinerary + watch booking deadlines into a standard RFC 5545 `.ics`
    calendar file that opens natively and works 100% offline in iOS / Android Calendar!
    """
    now_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base_start = _parse_iso_date(trip.start_date)
    zh = is_zh_language()

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:-//MiniTrip//Personal Agent Travel Companion//{'ZH' if zh else 'EN'}",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_ics_escape(trip.title)}",
    ]

    event_count = 0
    ordered_days = sorted(trip.days, key=lambda d: d.day_number)
    for d in ordered_days:
        ev_date = _parse_iso_date(d.date_str)
        if ev_date is None and base_start is not None:
            ev_date = base_start + timedelta(days=max(0, d.day_number - 1))
        if ev_date is None:
            continue
        event_count += 1

        dtstart = ev_date.strftime("%Y%m%d")
        dtend = (ev_date + timedelta(days=1)).strftime("%Y%m%d")

        # Clean markdown syntax lightly for crisp mobile calendar readability
        desc_lines: list[str] = []
        for raw_ln in (d.content_md or "").splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            ln = re.sub(r"^[-*]\s+\[([ xX])\]\s+", lambda m: "✓ " if m.group(1).lower() == "x" else "□ ", ln)
            ln = re.sub(r"\*\*(.+?)\*\*", r"\1", ln)
            ln = re.sub(r"`([^`]+)`", r"\1", ln)
            desc_lines.append(ln)
        if d.map_url or trip.map_url:
            desc_lines.append(f"{'地图导航' if zh else 'Map'}: {d.map_url or trip.map_url}")

        summary = f"[{trip.title}] Day {d.day_number} · {d.title}"
        if re.match(r"^Day\s*\d+", d.title or "", re.IGNORECASE):
            summary = f"[{trip.title}] {d.title}"

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:minitrip-trip{trip.id}-day{d.id}@minitrip.local",
                f"DTSTAMP:{now_stamp}",
                f"DTSTART;VALUE=DATE:{dtstart}",
                f"DTEND;VALUE=DATE:{dtend}",
                f"SUMMARY:{_ics_escape(summary)}",
                f"LOCATION:{_ics_escape(trip.destination or '')}",
                f"DESCRIPTION:{_ics_escape(chr(10).join(desc_lines))}",
                "END:VEVENT",
            ]
        )

    # Also emit watch deadline / check-in reminders (e.g. free cancellation `active_until`)
    for w in getattr(trip, "price_watches", []) or []:
        extra = w.extra_params or {}
        until_d = _parse_iso_date(extra.get("active_until"))
        if until_d is not None:
            event_count += 1
            latest_price_str = str(w.last_price) if w.last_price is not None else ("待查" if zh else "Pending")
            deadline_summary = f"⏰ [截止提醒] {w.name}" if zh else f"⏰ [Deadline] {w.name}"
            deadline_desc = (
                f"监控截止日期（免费取消/预订锁定检查）。最新报价：{latest_price_str} {w.currency}"
                if zh
                else f"Watch deadline (free cancellation / booking lock reminder). Latest quote: {latest_price_str} {w.currency}"
            )
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:minitrip-watch{w.id}-deadline@minitrip.local",
                    f"DTSTAMP:{now_stamp}",
                    f"DTSTART;VALUE=DATE:{until_d.strftime('%Y%m%d')}",
                    f"DTEND;VALUE=DATE:{(until_d + timedelta(days=1)).strftime('%Y%m%d')}",
                    f"SUMMARY:{_ics_escape(deadline_summary)}",
                    f"DESCRIPTION:{_ics_escape(deadline_desc)}",
                    "END:VEVENT",
                ]
            )

    if event_count == 0:
        raise ValueError("该行程尚未设置出发日期（start_date）或任何日程具体日期，暂无法生成有效 .ics 日历事件，请先补充日期后再导出。")

    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_ics_line(ln) for ln in lines) + "\r\n"
