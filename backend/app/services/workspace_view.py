from __future__ import annotations

import base64
from collections import defaultdict
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import SessionLocal, init_db
from app.models import Expense, PriceWatch, ReceiptPhoto, Trip, TripDay, utc_now
from app.services.affiliate import build_booking_url, enrich_platform_quotes_for_egress
from app.services.bricks import is_zh_language, load_bricks_config
from app.services.currency import infer_local_currency, prioritized_currencies
from app.services.fx_live import get_trip_fx_reference, trigger_background_fx_refresh
from app.services.markdown_io import detect_map_provider, strip_bare_map_links
from app.services.split_calc import compute_multi_currency_splits
from app.services.updater import check_for_updates

_TASK_LINE_RE = re.compile(r"^(\s*[-*]\s+\[)([ xX])(\]\s+)(.+)$")
_DAY_PREFIX_RE = re.compile(r"^(Day|DAY)\s*\d+(\s*[｜|·:\-—]?\s*)")


def compute_workspace_revision() -> str:
    """Compute a fast deterministic revision token across SQLite tables and bricks.json.
    Used by the MiniTrip MCP App for lightweight live sync without restarting the host.
    """
    init_db()
    h = hashlib.sha1()
    try:
        bricks_path = settings.resolved_bricks_config_path
        if bricks_path.is_file():
            h.update(bricks_path.read_bytes())
    except Exception:
        pass

    with SessionLocal() as db:
        trips = db.execute(
            select(
                Trip.id,
                Trip.title,
                Trip.destination,
                Trip.start_date,
                Trip.end_date,
                Trip.base_currency,
                Trip.local_currency,
                Trip.total_budget,
                Trip.map_provider,
                Trip.map_url,
                Trip.members,
                Trip.updated_at,
            ).order_by(Trip.id.asc())
        ).all()
        for row in trips:
            h.update(json.dumps([str(x) for x in row], ensure_ascii=False).encode("utf-8"))

        days = db.execute(
            select(
                TripDay.id,
                TripDay.trip_id,
                TripDay.day_number,
                TripDay.date_str,
                TripDay.title,
                TripDay.is_completed,
                TripDay.map_provider,
                TripDay.map_url,
                TripDay.updated_at,
                TripDay.content_md,
            ).order_by(TripDay.trip_id.asc(), TripDay.id.asc())
        ).all()
        for row in days:
            h.update(json.dumps([str(x) for x in row], ensure_ascii=False).encode("utf-8"))

        expenses = db.execute(
            select(
                Expense.id,
                Expense.trip_id,
                Expense.day_number,
                Expense.category,
                Expense.title,
                Expense.amount,
                Expense.currency,
                Expense.paid_by,
                Expense.split_between,
                Expense.split_shares,
                Expense.is_booked,
                Expense.notes,
            ).order_by(Expense.trip_id.asc(), Expense.id.asc())
        ).all()
        for row in expenses:
            h.update(json.dumps([str(x) for x in row], ensure_ascii=False).encode("utf-8"))

        watches = db.execute(
            select(
                PriceWatch.id,
                PriceWatch.trip_id,
                PriceWatch.name,
                PriceWatch.status,
                PriceWatch.last_price,
                PriceWatch.lowest_price,
                PriceWatch.target_price,
                PriceWatch.is_available,
                PriceWatch.last_state_text,
                PriceWatch.last_checked_at,
                PriceWatch.last_error,
            ).order_by(PriceWatch.trip_id.asc(), PriceWatch.id.asc())
        ).all()
        for row in watches:
            h.update(json.dumps([str(x) for x in row], ensure_ascii=False).encode("utf-8"))

        receipts = db.execute(
            select(
                ReceiptPhoto.id,
                ReceiptPhoto.trip_id,
                ReceiptPhoto.status,
                ReceiptPhoto.original_filename,
                ReceiptPhoto.note,
            ).order_by(ReceiptPhoto.trip_id.asc(), ReceiptPhoto.id.asc())
        ).all()
        for row in receipts:
            h.update(json.dumps([str(x) for x in row], ensure_ascii=False).encode("utf-8"))

    return h.hexdigest()[:16]


def parse_markdown_tasks(content_md: str) -> list[dict[str, Any]]:
    """Extract checklist items (`- [ ]` / `- [x]`) with stable line indices for interactive UI rendering."""
    tasks: list[dict[str, Any]] = []
    for line_idx, line in enumerate((content_md or "").splitlines()):
        m = _TASK_LINE_RE.match(line)
        if m:
            checked = m.group(2).lower() == "x"
            raw_text = m.group(4).strip()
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
        day.updated_at = utc_now()
        trip = db.get(Trip, trip_id)
        if trip:
            trip.updated_at = utc_now()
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
        day.updated_at = utc_now()
        trip = db.get(Trip, trip_id)
        if trip:
            trip.updated_at = utc_now()
        db.commit()
        return {"day_id": day.id, "day_number": day.day_number, "is_completed": day.is_completed}


def update_day_inline(
    trip_id: int,
    day_id: int,
    title: str | None = None,
    content_md: str | None = None,
) -> dict[str, Any]:
    """Persist direct title/markdown edits made inside the interactive app."""
    init_db()
    with SessionLocal() as db:
        day = db.scalar(select(TripDay).where(TripDay.id == day_id, TripDay.trip_id == trip_id))
        if not day:
            return {"error": f"Day {day_id} not found"}
        if title is not None:
            cleaned_title = title.strip()[:200]
            if cleaned_title:
                day.title = cleaned_title
        if content_md is not None:
            clean_md, detected_prov, detected_url = strip_bare_map_links(content_md)
            day.content_md = clean_md
            if detected_url and not day.map_url:
                day.map_url = detected_url
                day.map_provider = detected_prov
        day.updated_at = utc_now()
        trip = db.get(Trip, trip_id)
        if trip:
            trip.updated_at = utc_now()
        db.commit()
        return {"day_id": day.id, "day_number": day.day_number, "title": day.title}


def delete_day_by_id(trip_id: int, day_id: int) -> dict[str, Any]:
    """Delete a day by ID (keeping at least 1 day) and renumber remaining days seamlessly."""
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
        if not trip:
            return {"error": f"Trip {trip_id} not found"}
        if len(trip.days) <= 1:
            return {"error": "At least one day must remain in the trip"}
        target = next((d for d in trip.days if d.id == day_id), None)
        if not target:
            return {"error": f"Day {day_id} not found"}
        deleted_title = target.title
        db.delete(target)
        db.flush()

        remaining = sorted(
            [d for d in trip.days if d.id != day_id],
            key=lambda d: (1 if d.is_completed else 0, d.day_number, d.id),
        )
        base_d = None
        if trip.start_date:
            try:
                base_d = date.fromisoformat(trip.start_date)
            except ValueError:
                base_d = None
        for idx, d in enumerate(remaining, start=1):
            d.day_number = idx
            if _DAY_PREFIX_RE.match(d.title or ""):
                d.title = _DAY_PREFIX_RE.sub(lambda m: f"Day {idx}{m.group(2)}", d.title, count=1)
            if base_d is not None:
                d.date_str = (base_d + timedelta(days=idx - 1)).isoformat()
            d.updated_at = utc_now()
        trip.updated_at = utc_now()
        db.commit()
        return {"deleted_day_id": day_id, "deleted_title": deleted_title, "remaining_days": len(remaining)}


def set_map_by_day_id(
    trip_id: int,
    map_url: str | None = None,
    map_provider: str = "google",
    day_id: int | None = None,
) -> dict[str, Any]:
    """Bind or clear a map URL on either the whole trip (`day_id=None`) or a specific day."""
    init_db()
    cleaned_url = (map_url or "").strip() or None
    if cleaned_url and not (cleaned_url.startswith("http://") or cleaned_url.startswith("https://")):
        return {"error": "Map URL must start with http:// or https://"}
    resolved_prov = (
        detect_map_provider(cleaned_url)
        if cleaned_url
        else (map_provider if map_provider in ("google", "amap", "baidu") else "google")
    )
    with SessionLocal() as db:
        trip = db.get(Trip, trip_id)
        if not trip:
            return {"error": f"Trip {trip_id} not found"}
        if day_id is not None:
            day = db.scalar(select(TripDay).where(TripDay.id == day_id, TripDay.trip_id == trip_id))
            if not day:
                return {"error": f"Day {day_id} not found"}
            day.map_url = cleaned_url
            day.map_provider = resolved_prov
            day.updated_at = utc_now()
            trip.updated_at = utc_now()
            db.commit()
            return {"scope": "day", "day_id": day.id, "map_provider": resolved_prov, "map_url": cleaned_url}
        trip.map_url = cleaned_url
        trip.map_provider = resolved_prov
        trip.updated_at = utc_now()
        db.commit()
        return {"scope": "trip", "trip_id": trip.id, "map_provider": resolved_prov, "map_url": cleaned_url}


def toggle_expense_booked_by_id(trip_id: int, expense_id: int) -> dict[str, Any]:
    init_db()
    with SessionLocal() as db:
        exp = db.scalar(select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip_id))
        if not exp:
            return {"error": f"Expense {expense_id} not found"}
        exp.is_booked = not exp.is_booked
        trip = db.get(Trip, trip_id)
        if trip:
            trip.updated_at = utc_now()
        db.commit()
        return {"expense_id": exp.id, "is_booked": exp.is_booked}


def delete_expense_by_id(trip_id: int, expense_id: int) -> dict[str, Any]:
    init_db()
    with SessionLocal() as db:
        exp = db.scalar(select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip_id))
        if not exp:
            return {"error": f"Expense {expense_id} not found"}
        title = exp.title
        db.delete(exp)
        trip = db.get(Trip, trip_id)
        if trip:
            trip.updated_at = utc_now()
        db.commit()
        return {"deleted_expense_id": expense_id, "title": title}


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
    state_rev = compute_workspace_revision()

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
                "total_budget": round(float(t.total_budget or 0.0), 2),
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
                "state_rev": state_rev,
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
                "updated_at": d.updated_at.isoformat() if d.updated_at else None,
                "tasks": parse_markdown_tasks(d.content_md),
                "content_md": (d.content_md or "").strip()[:24000],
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
        base_curr = (t.base_currency or ("CNY" if is_zh_language(bricks) else "USD")).upper()
        members = list(t.members or (["我"] if is_zh_language(bricks) else ["Me"]))
        raw_totals: dict[str, float] = {}
        raw_booked: dict[str, float] = {}
        raw_by_cat: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for e in t.expenses:
            c = (e.currency or base_curr).upper()
            amt = float(e.amount or 0.0)
            raw_totals[c] = round(raw_totals.get(c, 0.0) + amt, 2)
            if e.is_booked:
                raw_booked[c] = round(raw_booked.get(c, 0.0) + amt, 2)
            raw_by_cat[c][e.category or "other"] = round(raw_by_cat[c][e.category or "other"] + amt, 2)

        present_currs = ([base_curr] if base_curr in raw_totals else []) + [
            c for c in raw_totals if c != base_curr
        ]
        totals_by_curr = {c: raw_totals[c] for c in present_currs}
        booked_by_curr = {c: raw_booked[c] for c in present_currs if c in raw_booked}
        by_category_by_curr = {c: dict(raw_by_cat[c]) for c in present_currs}

        total_budget_val = round(float(t.total_budget or 0.0), 2)
        total_spent_base = totals_by_curr.get(base_curr, 0.0)
        booked_spent_base = booked_by_curr.get(base_curr, 0.0)
        remaining_base = round(total_budget_val - total_spent_base, 2)

        known_members, balances_by_curr_raw, settlements = compute_multi_currency_splits(
            t.expenses, members, base_curr
        )
        balances_by_curr = {
            c: [
                {
                    "member": b.member,
                    "paid": b.paid,
                    "share": b.share,
                    "net": b.net,
                }
                for b in b_list
            ]
            for c, b_list in balances_by_curr_raw.items()
        }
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
                "currency": (e.currency or base_curr).upper(),
                "paid_by": e.paid_by,
                "split_between": e.split_between or [e.paid_by],
                "split_shares": e.split_shares or {},
                "is_booked": e.is_booked,
                "notes": e.notes,
            }
            for e in sorted(t.expenses, key=lambda x: x.id, reverse=True)[:200]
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
        fx_ref = get_trip_fx_reference(base_curr, local_curr, cache_only=True)
        if fx_ref and fx_ref.get("source") == "fallback":
            trigger_background_fx_refresh()
        prio_currs = prioritized_currencies(
            base_curr,
            t.destination,
            t.title,
            local_currency=local_curr,
            used_currencies=list(totals_by_curr.keys()),
        )

        # Keep routine snapshots lean: generate heavy `#s=` offline URL ONLY when explicitly requested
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
            "state_rev": state_rev,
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
                "base_currency": base_curr,
                "local_currency": local_curr,
                "total_budget": total_budget_val,
                "total_spent_base": total_spent_base,
                "booked_spent_base": booked_spent_base,
                "remaining_base": remaining_base,
                "members": known_members,
                "prioritized_currencies": prio_currs,
                "map_provider": t.map_provider,
                "map_url": t.map_url,
                "fx_display": fx_ref["display_text"] if fx_ref else None,
                "fx_ref": fx_ref,
                "offline_pwa_url": offline_pwa_url,
                "days": days_payload,
                "watches": watches_payload,
                "totals_by_currency": totals_by_curr,
                "booked_by_currency": booked_by_curr,
                "by_category_by_currency": by_category_by_curr,
                "balances_by_currency": balances_by_curr,
                "settlements": settlements_payload,
                "expenses": expenses_payload,
                "pending_receipts": pending_receipts,
            },
        }
