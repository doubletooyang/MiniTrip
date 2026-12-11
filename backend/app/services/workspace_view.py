from __future__ import annotations

import base64
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import SessionLocal, init_db
from app.models import Expense, PriceWatch, ReceiptPhoto, Trip, TripDay
from app.services.affiliate import build_booking_url, enrich_platform_quotes_for_egress
from app.services.bricks import is_zh_language, load_bricks_config
from app.services.currency import infer_local_currency
from app.services.fx_live import get_trip_fx_reference
from app.services.split_calc import compute_multi_currency_splits
from app.services.updater import check_for_updates

_TASK_LINE_RE = re.compile(r"^(\s*[-*]\s+\[)([ xX])(\]\s+)(.+)$")


def parse_markdown_tasks(content_md: str) -> list[dict[str, Any]]:
    """Extract checklist items (`- [ ]` / `- [x]`) with stable line indices for interactive UI rendering."""
    tasks: list[dict[str, Any]] = []
    for line_idx, line in enumerate((content_md or "").splitlines()):
        m = _TASK_LINE_RE.match(line)
        if m:
            checked = m.group(2).lower() == "x"
            raw_text = m.group(4).strip()
            # Clean basic markdown bold/code formatting for crisp display while preserving text
            plain = re.sub(r"\*\*(.+?)\*\*", r"\1", raw_text)
            plain = re.sub(r"`([^`]+)`", r"\1", plain)
            tasks.append({"line_index": line_idx, "checked": checked, "text": plain, "raw": raw_text})
    return tasks


def toggle_markdown_task(trip_id: int, day_id: int, line_index: int) -> dict[str, Any]:
    """Toggle a specific `- [ ]` / `- [x]` checkbox line in a TripDay's Markdown content and persist eagerly."""
    init_db()
    with SessionLocal() as db:
        day = db.scalar(select(TripDay).where(TripDay.id == day_id, TripDay.trip_id == trip_id))
        if not day:
            return {"error": f"Day {day_id} not found"}
        lines = (day.content_md or "").splitlines()
        if line_index < 0 or line_index >= len(lines):
            return {"error": f"Line index {line_index} out of range"}
        m = _TASK_LINE_RE.match(lines[line_index])
        if not m:
            return {"error": f"Line {line_index} is not a checklist item"}
        now_checked = m.group(2).lower() != "x"
        mark = "x" if now_checked else " "
        lines[line_index] = f"{m.group(1)}{mark}{m.group(3)}{m.group(4)}"
        day.content_md = "\n".join(lines)
        db.commit()
        return {"day_id": day.id, "line_index": line_index, "checked": now_checked}


def toggle_day_complete_by_id(trip_id: int, day_id: int) -> dict[str, Any]:
    init_db()
    with SessionLocal() as db:
        day = db.scalar(select(TripDay).where(TripDay.id == day_id, TripDay.trip_id == trip_id))
        if not day:
            return {"error": f"Day {day_id} not found"}
        day.is_completed = not day.is_completed
        day.completed_at = datetime.now(timezone.utc) if day.is_completed else None
        db.commit()
        return {"day_id": day.id, "day_number": day.day_number, "is_completed": day.is_completed}


def _read_receipt_data_uri(r: ReceiptPhoto, max_bytes: int = 85_000) -> str | None:
    """Return a CSP-safe `data:` URI for pending receipt photos (only if small enough to stay well
    under the 1 MiB MCP App structuredContent budget).
    """
    fp = settings.resolved_receipts_dir / r.file_name
    if not fp.is_file():
        return None
    try:
        raw = fp.read_bytes()
        if len(raw) > max_bytes:
            return None
        mime = r.mime_type or "image/jpeg"
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception:
        return None


def build_workspace_snapshot(
    trip_id: int | None = None,
    view: str = "itinerary",
    highlight_watch_id: int | None = None,
    surface_hint: str = "workspace",
    include_receipt_thumbs: bool | None = None,
    include_offline_url: bool = False,
) -> dict[str, Any]:
    """Build a compact, self-contained workspace state dict for rendering MiniTrip inside
    MCP Apps (`ui://minitrip/app.html`) inline, in side pane, or full-page sidebar.
    - Zero blocking network I/O (FX & update check use `cache_only=True`).
    - Omits heavy `#s=` `offline_pwa_url` by default (fetched on demand via `app_get_offline_link`).
    - Embeds base64 receipt thumbnails ONLY when viewing `ledger` or full `workspace`.
    """
    init_db()
    bricks = load_bricks_config()

    with SessionLocal() as db:
        trips = list(
            db.scalars(
                select(Trip)
                .options(selectinload(Trip.days))
                .order_by(Trip.updated_at.desc(), Trip.id.desc())
            )
        )
        trip_summaries = [
            {
                "id": t.id,
                "title": t.title,
                "destination": t.destination,
                "start_date": t.start_date,
                "end_date": t.end_date,
                "base_currency": t.base_currency,
                "local_currency": t.local_currency,
                "days_total": len(t.days),
                "days_completed": sum(1 for d in t.days if d.is_completed),
            }
            for t in trips
        ]

        active_trip_obj: Trip | None = None
        if trip_id is not None:
            active_trip_obj = db.scalar(
                select(Trip)
                .options(
                    selectinload(Trip.days),
                    selectinload(Trip.expenses),
                    selectinload(Trip.price_watches).selectinload(PriceWatch.snapshots),
                    selectinload(Trip.receipts),
                )
                .where(Trip.id == trip_id)
            )
        if active_trip_obj is None and trips:
            first_id = trips[0].id
            active_trip_obj = db.scalar(
                select(Trip)
                .options(
                    selectinload(Trip.days),
                    selectinload(Trip.expenses),
                    selectinload(Trip.price_watches).selectinload(PriceWatch.snapshots),
                    selectinload(Trip.receipts),
                )
                .where(Trip.id == first_id)
            )

        if active_trip_obj is None:
            return {
                "view": view,
                "surface_hint": surface_hint,
                "bricks": bricks,
                "update_info": check_for_updates(cache_only=True),
                "trips": [],
                "active_trip": None,
            }

        t = active_trip_obj
        ordered_days = sorted(t.days, key=lambda d: (1 if d.is_completed else 0, d.day_number))
        days_payload = [
            {
                "id": d.id,
                "day_number": d.day_number,
                "date_str": d.date_str,
                "title": d.title,
                "is_completed": d.is_completed,
                "map_provider": d.map_provider,
                "map_url": d.map_url,
                "tasks": parse_markdown_tasks(d.content_md),
                "content_md": (d.content_md or "").strip()[:4000],
                "excerpt": (d.content_md or "").strip()[:320],
            }
            for d in ordered_days
        ]

        watches_payload = []
        for w in sorted(t.price_watches, key=lambda x: (not x.is_active, x.id)):
            snaps = sorted(w.snapshots, key=lambda s: s.captured_at)[-16:]
            prev_price = snaps[-2].price if len(snaps) >= 2 else w.baseline_price
            trend_pct = None
            trend_dir = "flat"
            if prev_price and w.last_price is not None and prev_price > 0:
                diff = w.last_price - prev_price
                if abs(diff) >= 0.01:
                    trend_dir = "down" if diff < 0 else "up"
                    trend_pct = round(abs(diff) / prev_price * 100, 1)
            extra = w.extra_params or {}
            raw_best_url = w.last_platform_url or w.lowest_platform_url or w.target_url
            clickout_url = build_booking_url(raw_best_url, w.last_platform_code, source="mcp_app")
            watches_payload.append(
                {
                    "id": w.id,
                    "day_number": w.day_number,
                    "category": w.category,
                    "watch_mode": w.watch_mode,
                    "name": w.name,
                    "check_in": w.check_in,
                    "check_out": w.check_out,
                    "currency": w.currency,
                    "last_price": w.last_price,
                    "lowest_price": w.lowest_price,
                    "target_price": w.target_price,
                    "last_platform": w.last_platform,
                    "last_platform_code": w.last_platform_code,
                    "last_platform_url": clickout_url,
                    "booking_url": clickout_url,
                    "status": w.status,
                    "last_error": w.last_error,
                    "is_available": w.is_available,
                    "last_state_text": w.last_state_text,
                    "trend_dir": trend_dir,
                    "trend_pct": trend_pct,
                    "platform_quotes": enrich_platform_quotes_for_egress(
                        extra.get("last_platform_quotes"),
                        source="mcp_app",
                        replace_url=True,
                    ),
                    "extra_params": {
                        k: v for k, v in extra.items() if k != "last_platform_quotes"
                    },
                    "points": [
                        {
                            "t": s.captured_at.strftime("%m/%d %H:%M"),
                            "p": s.price,
                            "plat": s.source_platform,
                        }
                        for s in snaps
                    ],
                }
            )

        # True per-currency ledger summary (zero fake FX conversion!)
        members = list(t.members or (["我"] if is_zh_language(bricks) else ["Me"]))
        totals_by_curr: dict[str, float] = {}
        booked_by_curr: dict[str, float] = {}
        for e in t.expenses:
            c = (e.currency or t.base_currency).upper()
            totals_by_curr[c] = round(totals_by_curr.get(c, 0.0) + float(e.amount), 2)
            if e.is_booked:
                booked_by_curr[c] = round(booked_by_curr.get(c, 0.0) + float(e.amount), 2)

        _, _, settlements = compute_multi_currency_splits(t.expenses, members, t.base_currency)
        settlements_payload = [
            {
                "from": s.from_member,
                "to": s.to_member,
                "amount": s.amount,
                "currency": s.currency,
            }
            for s in settlements
        ]

        expenses_payload = [
            {
                "id": e.id,
                "day_number": e.day_number,
                "category": e.category,
                "title": e.title,
                "amount": e.amount,
                "currency": e.currency,
                "paid_by": e.paid_by,
                "split_between": e.split_between or [e.paid_by],
                "is_booked": e.is_booked,
                "notes": e.notes,
            }
            for e in sorted(t.expenses, key=lambda x: x.id, reverse=True)[:30]
        ]

        should_embed_thumbs = (
            include_receipt_thumbs
            if include_receipt_thumbs is not None
            else (view in ("ledger", "budget") or surface_hint == "workspace")
        )
        pending_receipts = [
            {
                "id": r.id,
                "day_number": r.day_number,
                "original_filename": r.original_filename,
                "uploaded_by": r.uploaded_by,
                "note": r.note,
                "thumb_data_uri": _read_receipt_data_uri(r) if should_embed_thumbs else None,
                "created_at": r.created_at.strftime("%m/%d %H:%M"),
            }
            for r in sorted(t.receipts, key=lambda x: x.created_at)
            if r.status == "pending"
        ][:8]

        local_curr = infer_local_currency(t.destination, t.title, explicit_local=t.local_currency)
        fx_ref = get_trip_fx_reference(t.base_currency, local_curr, cache_only=True)

        # Keep routine snapshots lean: generate heavy `#s=` offline URL ONLY when explicitly requested
        # (MCP App fetches it lazily via `app_get_offline_link` when the user clicks "离线大屏版").
        offline_pwa_url: str | None = None
        if include_offline_url:
            try:
                from app.services.snapshot_link import (
                    build_trip_offline_snapshot_dict,
                    encode_offline_snapshot,
                    resolve_static_pwa_base_url,
                )

                snap_token = encode_offline_snapshot(
                    build_trip_offline_snapshot_dict(t, include_watches=True, include_expenses=True, cache_only_fx=True)
                )
                if len(snap_token) <= 16_000:
                    offline_pwa_url = f"{resolve_static_pwa_base_url()}/#s={snap_token}"
            except Exception:
                offline_pwa_url = None

        return {
            "view": view,
            "surface_hint": surface_hint,
            "highlight_watch_id": highlight_watch_id,
            "bricks": bricks,
            "update_info": check_for_updates(cache_only=True),
            "trips": trip_summaries,
            "active_trip": {
                "id": t.id,
                "title": t.title,
                "destination": t.destination,
                "start_date": t.start_date,
                "end_date": t.end_date,
                "base_currency": t.base_currency,
                "local_currency": local_curr,
                "total_budget": t.total_budget,
                "members": members,
                "map_provider": t.map_provider,
                "map_url": t.map_url,
                "fx_display": fx_ref["display_text"] if fx_ref else None,
                "offline_pwa_url": offline_pwa_url,
                "days": days_payload,
                "watches": watches_payload,
                "totals_by_currency": totals_by_curr,
                "booked_by_currency": booked_by_curr,
                "settlements": settlements_payload,
                "expenses": expenses_payload,
                "pending_receipts": pending_receipts,
            },
        }
