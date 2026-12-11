from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import PriceWatch, ReceiptPhoto, Trip, TripDay
from app.schemas import (
    MarkdownExportResponse,
    MarkdownImportRequest,
    TripCreate,
    TripDayCreate,
    TripDayRead,
    TripDayReorderRequest,
    TripDayUpdate,
    TripDetailRead,
    TripSummaryRead,
    TripUpdate,
)
from app.services.bricks import is_zh_language, load_bricks_config
from app.services.markdown_io import (
    detect_map_provider,
    export_trip_to_markdown,
    parse_markdown_into_days,
    strip_bare_map_links,
)

router = APIRouter(prefix="/api/trips", tags=["trips"])


def _ordered_days(days: list[TripDay]) -> list[TripDay]:
    return sorted(days, key=lambda d: (1 if d.is_completed else 0, d.day_number))


DAY_PREFIX_RE = re.compile(r"^(Day|DAY)\s*\d+(\s*[｜|:\-—]?\s*)")


def _sync_day_number_metadata(trip: Trip, ordered_days: list[TripDay]) -> None:
    """Re-assign sequential day_number (1..N), keep leading `Day X｜` title prefix in sync,
    and recalculate sequential dates when trip.start_date is configured.
    """
    base_date: date | None = None
    if trip.start_date:
        try:
            base_date = date.fromisoformat(trip.start_date)
        except ValueError:
            base_date = None

    for idx, day in enumerate(ordered_days, start=1):
        day.day_number = idx
        if DAY_PREFIX_RE.match(day.title or ""):
            day.title = DAY_PREFIX_RE.sub(lambda m: f"Day {idx}{m.group(2)}", day.title, count=1)
        if base_date is not None:
            day.date_str = (base_date + timedelta(days=idx - 1)).isoformat()


@router.get("", response_model=list[TripSummaryRead])
def list_trips(db: Session = Depends(get_db)):
    trips = list(
        db.scalars(
            select(Trip)
            .options(
                selectinload(Trip.days),
                selectinload(Trip.price_watches),
                selectinload(Trip.receipts),
            )
            .order_by(Trip.updated_at.desc())
        )
    )
    result: list[TripSummaryRead] = []
    for t in trips:
        day_count = len(t.days)
        completed_count = sum(1 for d in t.days if d.is_completed)
        watch_count = sum(1 for w in t.price_watches if w.is_active)
        pending_receipts = sum(1 for r in t.receipts if r.status == "pending")
        result.append(
            TripSummaryRead(
                id=t.id,
                title=t.title,
                destination=t.destination,
                start_date=t.start_date,
                end_date=t.end_date,
                base_currency=t.base_currency,
                local_currency=t.local_currency,
                total_budget=t.total_budget,
                summary_md=t.summary_md,
                map_provider=t.map_provider,
                map_url=t.map_url,
                members=t.members or (["我"] if is_zh_language() else ["Me"]),
                day_count=day_count,
                completed_day_count=completed_count,
                active_watch_count=watch_count,
                pending_receipt_count=pending_receipts,
                created_at=t.created_at,
                updated_at=t.updated_at,
            )
        )
    return result


@router.post("", response_model=TripDetailRead, status_code=201)
def create_trip(payload: TripCreate, db: Session = Depends(get_db)):
    bricks_cfg = load_bricks_config()
    zh = is_zh_language(bricks_cfg)
    default_curr = str((bricks_cfg.get("app") or {}).get("default_currency") or ("CNY" if zh else "USD")).upper()
    data = payload.model_dump()
    if not data.get("base_currency"):
        data["base_currency"] = default_curr
    if data.get("map_url") and not data.get("map_provider"):
        data["map_provider"] = detect_map_provider(data["map_url"])
    if not data.get("members"):
        data["members"] = ["我"] if zh else ["Me"]
    trip = Trip(**data)
    db.add(trip)
    db.flush()
    day1 = TripDay(
        trip_id=trip.id,
        day_number=1,
        date_str=trip.start_date,
        title="Day 1｜出发与抵达" if zh else "Day 1 · Departure & Arrival",
        content_md=(
            "- [ ] **09:00 - 12:00 ｜ 出发前往目的地**\n  - 点击任意文字可直接微调内容与时间\n"
            if zh
            else "- [ ] **09:00 - 12:00 · Depart for destination**\n  - Click Edit to customize times and notes\n"
        ),
    )
    db.add(day1)
    db.commit()
    return get_trip(trip.id, db)


@router.get("/{trip_id}/fx-rate")
def get_trip_daily_fx(trip_id: int, db: Session = Depends(get_db)):
    """Returns today's cached reference exchange rate for the trip's destination local currency -> base_currency,
    plus a full lookup map of rates into base_currency for one-click conversion in the ledger.
    """
    from app.services.currency import infer_local_currency, prioritized_currencies
    from app.services.fx_live import get_live_rate, get_trip_fx_reference

    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")

    base = (trip.base_currency or "CNY").upper()
    local = infer_local_currency(trip.destination, trip.title, explicit_local=trip.local_currency)
    ref = get_trip_fx_reference(base, local)
    from app.models import Expense
    used_currencies = list(
        dict.fromkeys(
            c.upper()
            for c in db.scalars(select(Expense.currency).where(Expense.trip_id == trip_id))
            if c
        )
    )
    rates_to_base: dict[str, float] = {}
    for curr in prioritized_currencies(
        base,
        trip.destination,
        trip.title,
        local_currency=trip.local_currency,
        used_currencies=used_currencies,
    ):
        r, _, _ = get_live_rate(curr, base)
        rates_to_base[curr] = r

    return {
        "trip_id": trip.id,
        "base_currency": base,
        "local_currency": local,
        "reference": ref,
        "rates_to_base": rates_to_base,
    }


@router.get("/{trip_id}", response_model=TripDetailRead)
def get_trip(trip_id: int, db: Session = Depends(get_db)):
    stmt = select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id)
    trip = db.scalar(stmt)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    ordered_days = _ordered_days(list(trip.days))
    return TripDetailRead(
        id=trip.id,
        title=trip.title,
        destination=trip.destination,
        start_date=trip.start_date,
        end_date=trip.end_date,
        base_currency=trip.base_currency,
        local_currency=trip.local_currency,
        total_budget=trip.total_budget,
        summary_md=trip.summary_md,
        map_provider=trip.map_provider,
        map_url=trip.map_url,
        members=trip.members or ["我"],
        created_at=trip.created_at,
        updated_at=trip.updated_at,
        days=[TripDayRead.model_validate(d) for d in ordered_days],
    )


@router.patch("/{trip_id}", response_model=TripDetailRead)
def update_trip(trip_id: int, payload: TripUpdate, db: Session = Depends(get_db)):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    updates = payload.model_dump(exclude_unset=True)
    if "map_url" in updates and updates["map_url"] and "map_provider" not in updates:
        updates["map_provider"] = detect_map_provider(updates["map_url"])
    if "members" in updates:
        cleaned = list(dict.fromkeys([m.strip() for m in (updates["members"] or []) if m.strip()]))
        updates["members"] = cleaned or ["我"]
    for k, v in updates.items():
        setattr(trip, k, v)
    db.commit()
    db.expire_all()
    return get_trip(trip_id, db)


@router.delete("/{trip_id}", status_code=204)
def delete_trip(trip_id: int, db: Session = Depends(get_db)):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    db.delete(trip)
    db.commit()


# --- Days ---
@router.post("/{trip_id}/days", response_model=TripDayRead, status_code=201)
def create_day(trip_id: int, payload: TripDayCreate, db: Session = Depends(get_db)):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    data = payload.model_dump()
    if data.get("content_md"):
        clean_md, m_prov, m_url = strip_bare_map_links(data["content_md"])
        data["content_md"] = clean_md
        if m_url and not data.get("map_url"):
            data["map_url"] = m_url
            data["map_provider"] = m_prov
    if not data.get("date_str") and trip.start_date:
        try:
            base_d = date.fromisoformat(trip.start_date)
            data["date_str"] = (base_d + timedelta(days=data["day_number"] - 1)).isoformat()
        except ValueError:
            pass
    day = TripDay(trip_id=trip_id, **data)
    db.add(day)
    db.commit()
    db.refresh(day)
    return day


def _to_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


@router.patch("/{trip_id}/days/{day_id}", response_model=TripDayRead)
def update_day(trip_id: int, day_id: int, payload: TripDayUpdate, db: Session = Depends(get_db)):
    day = db.scalar(select(TripDay).where(TripDay.id == day_id, TripDay.trip_id == trip_id))
    if not day:
        raise HTTPException(status_code=404, detail="Day not found")
    updates = payload.model_dump(exclude_unset=True)
    expected_updated_at = updates.pop("expected_updated_at", None)
    if expected_updated_at is not None and day.updated_at is not None:
        server_utc = _to_utc_naive(day.updated_at)
        expected_utc = _to_utc_naive(expected_updated_at)
        if (server_utc - expected_utc).total_seconds() > 0.5:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "day_conflict",
                    "message": "服务端已有更新版本的行程内容（可能由电脑端或 Agent 修改）",
                    "server_updated_at": day.updated_at.isoformat(),
                    "server_day": {
                        "title": day.title,
                        "content_md": day.content_md,
                        "updated_at": day.updated_at.isoformat(),
                    },
                },
            )
    if "content_md" in updates and updates["content_md"] is not None:
        clean_md, m_prov, m_url = strip_bare_map_links(updates["content_md"])
        updates["content_md"] = clean_md
        if m_url and not day.map_url and not updates.get("map_url"):
            updates["map_url"] = m_url
            updates["map_provider"] = m_prov
    if "map_url" in updates and updates["map_url"] and "map_provider" not in updates:
        updates["map_provider"] = detect_map_provider(updates["map_url"])
    if "is_completed" in updates:
        day.completed_at = datetime.now(timezone.utc) if updates["is_completed"] else None
    for k, v in updates.items():
        setattr(day, k, v)
    db.commit()
    db.refresh(day)
    return day


@router.post("/{trip_id}/days/{day_id}/toggle-complete", response_model=TripDayRead)
def toggle_day_complete(trip_id: int, day_id: int, db: Session = Depends(get_db)):
    day = db.scalar(select(TripDay).where(TripDay.id == day_id, TripDay.trip_id == trip_id))
    if not day:
        raise HTTPException(status_code=404, detail="Day not found")
    day.is_completed = not day.is_completed
    day.completed_at = datetime.now(timezone.utc) if day.is_completed else None
    db.commit()
    db.refresh(day)
    return day


@router.post("/{trip_id}/days/reorder", response_model=TripDetailRead)
def reorder_days(trip_id: int, payload: TripDayReorderRequest, db: Session = Depends(get_db)):
    trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")

    day_map = {d.id: d for d in trip.days}
    ordered: list[TripDay] = []
    seen: set[int] = set()
    for did in payload.ordered_day_ids:
        if did in day_map and did not in seen:
            ordered.append(day_map[did])
            seen.add(did)
    # Keep any omitted days (e.g. completed days) cleanly appended in their existing order
    for d in sorted(trip.days, key=lambda x: x.day_number):
        if d.id not in seen:
            ordered.append(d)

    _sync_day_number_metadata(trip, ordered)
    db.commit()
    db.expire_all()
    return get_trip(trip_id, db)


@router.delete("/{trip_id}/days/{day_id}", response_model=TripDetailRead)
def delete_day(trip_id: int, day_id: int, db: Session = Depends(get_db)):
    trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    day = next((d for d in trip.days if d.id == day_id), None)
    if not day:
        raise HTTPException(status_code=404, detail="Day not found")

    remaining = [d for d in sorted(trip.days, key=lambda x: x.day_number) if d.id != day_id]
    db.delete(day)
    db.flush()
    _sync_day_number_metadata(trip, remaining)
    db.commit()
    db.expire_all()
    return get_trip(trip_id, db)


# --- Verbatim Markdown Import / Export ---
@router.get("/{trip_id}/export/markdown", response_model=MarkdownExportResponse)
def export_markdown(trip_id: int, db: Session = Depends(get_db)):
    trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    md = export_trip_to_markdown(trip, include_completed_callout=True)
    return MarkdownExportResponse(trip_id=trip.id, title=trip.title, markdown=md)


@router.post("/{trip_id}/import/markdown", response_model=TripDetailRead)
def import_markdown(trip_id: int, payload: MarkdownImportRequest, db: Session = Depends(get_db)):
    trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")

    preamble, parsed_days = parse_markdown_into_days(payload.markdown)
    if preamble:
        clean_pre, m_prov, m_url = strip_bare_map_links(preamble)
        if m_url and not trip.map_url:
            trip.map_url = m_url
            trip.map_provider = m_prov or "google"
        if clean_pre and not trip.summary_md:
            trip.summary_md = clean_pre

    if payload.replace_existing_days:
        for existing in list(trip.days):
            db.delete(existing)
        db.flush()

    existing_by_num = (
        {d.day_number: d for d in trip.days} if not payload.replace_existing_days else {}
    )
    for block in parsed_days:
        if block.day_number in existing_by_num:
            day = existing_by_num[block.day_number]
            day.title = block.title
            day.content_md = block.content_md
            if block.date_str:
                day.date_str = block.date_str
            if block.map_url:
                day.map_url = block.map_url
                day.map_provider = block.map_provider or "google"
        else:
            db.add(
                TripDay(
                    trip_id=trip.id,
                    day_number=block.day_number,
                    date_str=block.date_str,
                    title=block.title,
                    content_md=block.content_md,
                    map_provider=block.map_provider,
                    map_url=block.map_url,
                )
            )
    db.commit()
    db.expire_all()
    return get_trip(trip_id, db)


class OfflineSyncRequest(BaseModel):
    sync_payload: str | dict


@router.get("/{trip_id}/offline-link")
def get_offline_pwa_link(
    trip_id: int,
    base_url: str | None = None,
    include_watches: bool = True,
    include_expenses: bool = True,
):
    """Generate a zero-server `#s=v1.<compressed>` full-screen offline PWA link for mobile Personal Agents."""
    from app.services.snapshot_link import build_offline_pwa_link

    try:
        res = build_offline_pwa_link(
            trip_id=trip_id,
            base_url=base_url,
            include_watches=include_watches,
            include_expenses=include_expenses,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


@router.post("/{trip_id}/offline-sync")
def apply_trip_offline_sync(trip_id: int, payload: OfflineSyncRequest):
    """Apply offline mobile PWA edits (`minitrip_sync_v1`) back into SQLite idempotently."""
    from app.services.snapshot_link import apply_offline_sync_payload

    try:
        res = apply_offline_sync_payload(trip_id=trip_id, raw_sync=payload.sync_payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["error"])
    return res


@router.get("/{trip_id}/calendar.ics")
def export_trip_calendar_ics(trip_id: int, db: Session = Depends(get_db)):
    """Download an RFC 5545 `.ics` calendar file for native 100%-offline iOS/Android Calendar."""
    from app.services.calendar_ics import export_trip_to_ics

    trip = db.scalar(
        select(Trip)
        .options(selectinload(Trip.days), selectinload(Trip.price_watches))
        .where(Trip.id == trip_id)
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    try:
        ics_text = export_trip_to_ics(trip)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=ics_text,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="minitrip-{trip.id}.ics"'},
    )
