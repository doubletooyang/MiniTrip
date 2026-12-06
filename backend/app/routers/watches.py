from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import PriceWatch, Trip
from app.providers import get_provider, list_providers, reload_custom_providers
from app.schemas import ManualCheckResponse, PriceWatchCreate, PriceWatchRead, PriceWatchUpdate
from app.services.scheduler import poll_due_watches_once, run_price_check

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
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(watch, k, v)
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


@router.post("/watches/poll-due")
async def trigger_stateless_poll(trip_id: int | None = None, force: bool = False):
    """Stateless event-driven polling trigger for external 24/7 Personal Agent Harnesses,
    Cron jobs, or GitHub Actions. Checks all due active watches (or all when `force=true`)
    and returns a structured `minitrip.poll_batch.v1` event payload.
    """
    return await poll_due_watches_once(trip_id=trip_id, force=force)
