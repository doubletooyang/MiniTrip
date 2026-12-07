from __future__ import annotations

import asyncio
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AlertLog, NotificationChannel
from app.schemas import (
    AlertLogRead,
    NotificationChannelCreate,
    NotificationChannelRead,
    NotificationChannelUpdate,
)
from app.services.notifier import CHANNEL_TEMPLATES, test_single_channel

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("/templates")
def list_channel_templates():
    return {"templates": CHANNEL_TEMPLATES}


@router.get("/channels", response_model=list[NotificationChannelRead])
def list_channels(db: Session = Depends(get_db)):
    return list(db.scalars(select(NotificationChannel).order_by(NotificationChannel.id.desc())))


@router.post("/channels", response_model=NotificationChannelRead, status_code=201)
def create_channel(payload: NotificationChannelCreate, db: Session = Depends(get_db)):
    ch = NotificationChannel(**payload.model_dump())
    db.add(ch)
    db.commit()
    db.refresh(ch)
    return ch


@router.patch("/channels/{channel_id}", response_model=NotificationChannelRead)
def update_channel(
    channel_id: int, payload: NotificationChannelUpdate, db: Session = Depends(get_db)
):
    ch = db.get(NotificationChannel, channel_id)
    if not ch:
        raise HTTPException(status_code=404, detail="Notification channel not found")
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(ch, k, v)
    db.commit()
    db.refresh(ch)
    return ch


@router.delete("/channels/{channel_id}", status_code=204)
def delete_channel(channel_id: int, db: Session = Depends(get_db)):
    ch = db.get(NotificationChannel, channel_id)
    if not ch:
        raise HTTPException(status_code=404, detail="Notification channel not found")
    db.delete(ch)
    db.commit()


@router.post("/channels/{channel_id}/test")
async def send_test_notification(channel_id: int, db: Session = Depends(get_db)):
    ch = db.get(NotificationChannel, channel_id)
    if not ch:
        raise HTTPException(status_code=404, detail="Notification channel not found")
    ok, message = await asyncio.to_thread(test_single_channel, ch)
    return {"success": ok, "message": message}


@router.get("/alerts", response_model=list[AlertLogRead])
def list_alerts(limit: int = 50, db: Session = Depends(get_db)):
    stmt = select(AlertLog).order_by(AlertLog.created_at.desc()).limit(min(limit, 200))
    return list(db.scalars(stmt))
