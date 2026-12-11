from __future__ import annotations

import math
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Expense, ReceiptPhoto, Trip
from app.services.currency import normalize_currency_code

_SYNC_TAG_RE = re.compile(r"\[sync:([a-zA-Z0-9_-]{4,64})\]")


def _validate_finite_non_negative(value: float, label: str = "金额") -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label}不能为布尔值")
    try:
        fval = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}格式无效") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{label}必须为有限数字，不能为 NaN 或无穷大")
    if fval < 0:
        raise ValueError(f"{label}不能为负数")
    return fval


def _sync_trip_members(trip: Trip, names: list[str]) -> None:
    existing = list(trip.members or ["我"])
    changed = False
    for raw in names:
        cleaned = (raw or "").strip()
        if cleaned and cleaned not in existing:
            existing.append(cleaned)
            changed = True
    if changed:
        trip.members = existing


def _validate_non_negative_shares(split_shares: dict[str, float] | None) -> dict[str, float]:
    if not split_shares:
        return {}
    cleaned: dict[str, float] = {}
    for k, v in split_shares.items():
        name = str(k or "").strip()
        if not name:
            continue
        cleaned[name] = _validate_finite_non_negative(v, f"成员 {name} 的分摊份额")
    return cleaned


def create_expense_record(
    db: Session,
    trip: Trip,
    *,
    title: str,
    amount: float,
    currency: str | None = None,
    category: str = "other",
    day_number: int | None = None,
    paid_by: str = "我",
    split_between: list[str] | None = None,
    split_shares: dict[str, float] | None = None,
    is_booked: bool = False,
    receipt_id: int | None = None,
    client_sync_id: str | None = None,
    notes: str = "",
    commit: bool = True,
) -> Expense:
    safe_amount = _validate_finite_non_negative(amount, "消费金额")
    payer = (paid_by or "我").strip() or "我"
    participants = [p.strip() for p in (split_between or [payer]) if p and p.strip()] or [payer]
    norm_shares = _validate_non_negative_shares(split_shares)
    norm_curr = normalize_currency_code(currency, fallback=trip.base_currency) or trip.base_currency or "CNY"

    resolved_sync_id = (
        client_sync_id.strip()
        if isinstance(client_sync_id, str) and client_sync_id.strip()
        else None
    )
    if resolved_sync_id is None and notes:
        m_tag = _SYNC_TAG_RE.search(notes)
        if m_tag:
            resolved_sync_id = m_tag.group(1)

    if resolved_sync_id is not None:
        existing_exp = db.scalar(
            select(Expense).where(
                Expense.trip_id == trip.id,
                Expense.client_sync_id == resolved_sync_id,
            )
        )
        if existing_exp is not None:
            return existing_exp

    exp = Expense(
        trip_id=trip.id,
        day_number=day_number,
        category=category or "other",
        title=title.strip() or "未命名消费",
        amount=round(safe_amount, 2),
        currency=norm_curr,
        paid_by=payer,
        split_between=participants,
        split_shares=norm_shares,
        is_booked=bool(is_booked),
        receipt_id=receipt_id,
        client_sync_id=resolved_sync_id,
        notes=notes or "",
    )
    db.add(exp)
    _sync_trip_members(trip, [payer, *participants, *norm_shares.keys()])
    if commit:
        try:
            db.commit()
            db.refresh(exp)
        except IntegrityError:
            db.rollback()
            if resolved_sync_id is not None:
                existing_exp = db.scalar(
                    select(Expense).where(
                        Expense.trip_id == trip.id,
                        Expense.client_sync_id == resolved_sync_id,
                    )
                )
                if existing_exp is not None:
                    return existing_exp
            raise
    else:
        db.flush()
    return exp


def update_expense_record(
    db: Session,
    trip: Trip,
    exp: Expense,
    updates: dict[str, Any],
) -> Expense:
    if "amount" in updates and updates["amount"] is not None:
        safe_amount = _validate_finite_non_negative(updates["amount"], "消费金额")
        updates["amount"] = round(safe_amount, 2)
    if "currency" in updates and updates["currency"]:
        updates["currency"] = normalize_currency_code(updates["currency"], fallback=exp.currency) or exp.currency
    if "split_shares" in updates and updates["split_shares"] is not None:
        updates["split_shares"] = _validate_non_negative_shares(updates["split_shares"])
    if "paid_by" in updates and updates["paid_by"] is not None:
        updates["paid_by"] = updates["paid_by"].strip() or "我"
    if "split_between" in updates and updates["split_between"] is not None:
        updates["split_between"] = [p.strip() for p in updates["split_between"] if p and p.strip()] or [exp.paid_by or "我"]

    for k, v in updates.items():
        if v is not None:
            setattr(exp, k, v)

    _sync_trip_members(
        trip,
        [exp.paid_by or "我", *(exp.split_between or []), *(exp.split_shares or {}).keys()],
    )
    db.commit()
    db.refresh(exp)
    return exp


def convert_receipt_record(
    db: Session,
    trip: Trip,
    receipt: ReceiptPhoto,
    *,
    title: str,
    amount: float,
    currency: str | None = None,
    category: str = "food",
    day_number: int | None = None,
    paid_by: str | None = None,
    split_between: list[str] | None = None,
    split_shares: dict[str, float] | None = None,
    is_booked: bool = True,
    notes: str = "",
    ai_summary: str = "",
) -> Expense:
    # Idempotency guard: retries / double-clicks on an already-processed receipt never duplicate expenses
    if receipt.status == "processed":
        if receipt.expense_id:
            existing_exp = db.get(Expense, receipt.expense_id)
            if existing_exp is not None and existing_exp.trip_id == trip.id:
                return existing_exp
        raise ValueError("该小票已完成入账，请勿重复转换")

    safe_amount = _validate_finite_non_negative(amount, "消费金额")
    payer = (paid_by or receipt.uploaded_by or "我").strip() or "我"
    participants = [p.strip() for p in (split_between or [payer]) if p and p.strip()] or [payer]
    norm_shares = _validate_non_negative_shares(split_shares)
    norm_curr = normalize_currency_code(currency, fallback=trip.base_currency) or trip.base_currency or "CNY"

    exp = Expense(
        trip_id=trip.id,
        day_number=day_number if day_number is not None else receipt.day_number,
        category=category or "food",
        title=title.strip() or "小票消费",
        amount=round(safe_amount, 2),
        currency=norm_curr,
        paid_by=payer,
        split_between=participants,
        split_shares=norm_shares,
        is_booked=bool(is_booked),
        receipt_id=receipt.id,
        notes=notes or receipt.note or "",
    )
    db.add(exp)
    db.flush()

    receipt.status = "processed"
    receipt.expense_id = exp.id
    receipt.ai_summary = ai_summary or f"{exp.title} · {exp.amount} {exp.currency}"
    _sync_trip_members(trip, [payer, *participants, *norm_shares.keys()])
    db.commit()
    db.refresh(exp)
    return exp


def get_trip_and_receipt(db: Session, trip_id: int, receipt_id: int) -> tuple[Trip | None, ReceiptPhoto | None]:
    trip = db.get(Trip, trip_id)
    if not trip:
        return None, None
    receipt = db.scalar(select(ReceiptPhoto).where(ReceiptPhoto.id == receipt_id, ReceiptPhoto.trip_id == trip_id))
    return trip, receipt
