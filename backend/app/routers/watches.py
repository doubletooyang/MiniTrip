from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from pydantic import BaseModel, Field

from app.database import get_db
from app.mcp_schemas import FiniteNonNegFloat, FinitePosFloat, OptionalSafeBool, SafeBool
from app.models import PriceWatch, Trip
from app.providers import get_provider, list_providers, reload_custom_providers
from app.schemas import ManualCheckResponse, PriceWatchCreate, PriceWatchRead, PriceWatchUpdate
from app.services.scheduler import poll_due_watches_once, record_verified_quote, run_price_check


class VerifiedQuoteRequest(BaseModel):
    price: FinitePosFloat
    currency: str | None = Field(default=None, max_length=10)
    platform: str = Field(default="会员核验", max_length=80)
    platform_code: str = Field(default="", max_length=40)
    source_url: str | None = Field(default=None, max_length=800)
    room_name: str = Field(default="", max_length=120)
    has_breakfast: OptionalSafeBool = None
    free_cancellation: OptionalSafeBool = None
    tax_included: SafeBool = True
    nights: int | None = Field(default=None, ge=1, le=90)
    is_full_stay_total: SafeBool = True
    member_tier: str = Field(default="", max_length=80)
    source_type: str = Field(default="agent_browser", max_length=40)
    tax_text: str = Field(default="", max_length=160)
    base_price: FinitePosFloat | None = None
    tax_and_fees: FiniteNonNegFloat | None = None
    evidence_snippet: str = Field(default="", max_length=320)
    card_selector: str = Field(default="", max_length=240)
    card_fingerprint: str = Field(default="", max_length=200)
    confirmed_double_check: SafeBool = False
    note: str = Field(default="", max_length=300)
    verified_by: str = Field(default="host_agent", max_length=60)
    notify: SafeBool = False

router = APIRouter(prefix="/api", tags=["price-radar"])


@router.get("/providers")
def get_available_providers():
    return {"providers": list_providers()}


@router.post("/providers/reload")
def reload_providers():
    """Hot-reloads custom provider plugins dropped into `app/providers/custom/`."""
    return {"providers": reload_custom_providers()}


@router.get("/trips/{trip_id}/watches", response_model=list[PriceWatchRead])
def list_watches(
    trip_id: int,
    day_number: int | None = None,
    category: str | None = None,
    db: Session = Depends(get_db),
):
    stmt = (
        select(PriceWatch)
        .options(selectinload(PriceWatch.snapshots))
        .where(PriceWatch.trip_id == trip_id)
    )
    if day_number is not None:
        stmt = stmt.where(PriceWatch.day_number == day_number)
    if category is not None:
        stmt = stmt.where(PriceWatch.category == category)
    stmt = stmt.order_by(PriceWatch.is_active.desc(), PriceWatch.id.asc())
    return list(db.scalars(stmt))


@router.post("/trips/{trip_id}/watches", response_model=PriceWatchRead, status_code=201)
def create_watch(trip_id: int, payload: PriceWatchCreate, db: Session = Depends(get_db)):
    if not db.get(Trip, trip_id):
        raise HTTPException(status_code=404, detail="Trip not found")
    try:
        get_provider(payload.provider)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    watch = PriceWatch(trip_id=trip_id, **payload.model_dump())
    db.add(watch)
    db.commit()
    stmt = select(PriceWatch).options(selectinload(PriceWatch.snapshots)).where(PriceWatch.id == watch.id)
    return db.scalar(stmt)


@router.patch("/watches/{watch_id}", response_model=PriceWatchRead)
def update_watch(watch_id: int, payload: PriceWatchUpdate, db: Session = Depends(get_db)):
    watch = db.scalar(
        select(PriceWatch).options(selectinload(PriceWatch.snapshots)).where(PriceWatch.id == watch_id)
    )
    if not watch:
        raise HTTPException(status_code=404, detail="Price watch not found")
    old_curr = (watch.currency or "").upper()
    updates = payload.model_dump(exclude_unset=True)
    for k, v in updates.items():
        setattr(watch, k, v)
    next_extra = dict(watch.extra_params or {})
    extra_dirty = False
    if "currency" in updates and (watch.currency or "").upper() != old_curr:
        # Reset old-currency baselines & alert dedup so next check never compares CNY vs JPY!
        watch.baseline_price = None
        watch.lowest_price = None
        watch.last_price = None
        if next_extra.pop("last_alerted_price", None) is not None:
            extra_dirty = True
    if "is_active" in updates:
        # User explicitly toggled active/paused -> clear any auto verification-pause flag
        if next_extra.pop("paused_by_verification", None) is not None:
            extra_dirty = True
        if updates["is_active"] is False and watch.status in ("ok", "paused_verification"):
            watch.status = "paused"
    if extra_dirty:
        watch.extra_params = next_extra
    db.commit()
    db.refresh(watch)
    return watch


@router.delete("/watches/{watch_id}", status_code=204)
def delete_watch(watch_id: int, db: Session = Depends(get_db)):
    watch = db.get(PriceWatch, watch_id)
    if not watch:
        raise HTTPException(status_code=404, detail="Price watch not found")
    db.delete(watch)
    db.commit()


@router.post("/watches/{watch_id}/check", response_model=ManualCheckResponse)
async def trigger_manual_check(watch_id: int, db: Session = Depends(get_db)):
    watch = db.get(PriceWatch, watch_id)
    if not watch:
        raise HTTPException(status_code=404, detail="Price watch not found")
    result = await run_price_check(db, watch)
    return ManualCheckResponse(**result)


@router.post("/watches/{watch_id}/record-quote", response_model=ManualCheckResponse)
async def record_host_verified_quote(
    watch_id: int,
    payload: VerifiedQuoteRequest,
    db: Session = Depends(get_db),
):
    """Persist a host-agent-verified price quote (e.g. member/Genius rate read inside Meta Muse,
    OpenAI Dots, or Claude Duet's cloud browser) with strict filter & FX validation.
    """
    watch = db.get(PriceWatch, watch_id)
    if not watch:
        raise HTTPException(status_code=404, detail="Price watch not found")
    try:
        result = await record_verified_quote(db, watch, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ManualCheckResponse(**result)


@router.post("/watches/poll-due")
async def trigger_stateless_poll(trip_id: int | None = None, force: bool = False):
    """Stateless event-driven polling trigger for external 24/7 Personal Agent Harnesses,
    Cron jobs, or GitHub Actions. Checks all due active watches (or all when `force=true`)
    and returns a structured `minitrip.poll_batch.v1` event payload.
    """
    return await poll_due_watches_once(trip_id=trip_id, force=force)
