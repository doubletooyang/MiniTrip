from __future__ import annotations

from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Expense, ReceiptPhoto, Trip
from app.schemas import (
    BudgetSummaryRead,
    ExpenseCreate,
    ExpenseRead,
    ExpenseUpdate,
    MemberRenameRequest,
)
from app.services.currency import list_supported_currencies, prioritized_currencies
from app.services.split_calc import compute_multi_currency_splits

router = APIRouter(prefix="/api/trips/{trip_id}/expenses", tags=["budget"])


def _to_read(exp: Expense, base_currency: str) -> ExpenseRead:
    curr = (exp.currency or base_currency or "CNY").upper()
    base = (base_currency or "CNY").upper()
    return ExpenseRead(
        id=exp.id,
        trip_id=exp.trip_id,
        day_number=exp.day_number,
        category=exp.category,
        title=exp.title,
        amount=exp.amount,
        currency=curr,
        paid_by=exp.paid_by or "我",
        split_between=exp.split_between or [exp.paid_by or "我"],
        split_shares=exp.split_shares or {},
        is_booked=exp.is_booked,
        receipt_id=exp.receipt_id,
        receipt_image_url=f"/api/receipts/{exp.receipt_id}/image" if exp.receipt_id else None,
        notes=exp.notes,
        created_at=exp.created_at,
        amount_in_base=round(exp.amount, 2) if curr == base else 0.0,
    )


@router.get("/currencies")
def supported_currencies(trip_id: int, db: Session = Depends(get_db)):
    trip = db.get(Trip, trip_id)
    if trip:
        return {
            "currencies": prioritized_currencies(
                trip.base_currency, trip.destination, trip.title, local_currency=trip.local_currency
            )
        }
    return {"currencies": list_supported_currencies()}


@router.get("", response_model=list[ExpenseRead])
def list_expenses(trip_id: int, db: Session = Depends(get_db)):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    rows = list(
        db.scalars(
            select(Expense)
            .where(Expense.trip_id == trip_id)
            .order_by(Expense.day_number.asc().nulls_last(), Expense.id.desc())
        )
    )
    return [_to_read(e, trip.base_currency) for e in rows]


@router.get("/summary", response_model=BudgetSummaryRead)
def get_budget_summary(trip_id: int, db: Session = Depends(get_db)):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    rows = list(db.scalars(select(Expense).where(Expense.trip_id == trip_id)))

    base = (trip.base_currency or "CNY").upper()
    totals_by_currency: dict[str, float] = defaultdict(float)
    booked_by_currency: dict[str, float] = defaultdict(float)
    by_category_by_currency: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    by_day_base: dict[str, float] = defaultdict(float)
    planned_base = 0.0

    for exp in rows:
        curr = (exp.currency or base).upper()
        amt = float(exp.amount or 0.0)
        totals_by_currency[curr] = round(totals_by_currency[curr] + amt, 2)
        if exp.is_booked:
            booked_by_currency[curr] = round(booked_by_currency[curr] + amt, 2)
        elif curr == base:
            planned_base = round(planned_base + amt, 2)
        by_category_by_currency[curr][exp.category] = round(
            by_category_by_currency[curr][exp.category] + amt, 2
        )
        if curr == base:
            day_key = f"Day {exp.day_number}" if exp.day_number else "行前/通用"
            by_day_base[day_key] = round(by_day_base[day_key] + amt, 2)

    # Order currencies: base_currency first, then any remaining currencies in order
    ordered_totals: dict[str, float] = {}
    ordered_booked: dict[str, float] = {}
    ordered_cat_by_curr: dict[str, dict[str, float]] = {}
    present = ([base] if base in totals_by_currency else []) + [
        c for c in totals_by_currency if c != base
    ]
    for c in present:
        ordered_totals[c] = totals_by_currency[c]
        if c in booked_by_currency:
            ordered_booked[c] = booked_by_currency[c]
        ordered_cat_by_curr[c] = dict(by_category_by_currency[c])

    total_base = ordered_totals.get(base, 0.0)
    booked_base = ordered_booked.get(base, 0.0)

    members = trip.members or ["我"]
    known_members, balances_by_currency, settlements = compute_multi_currency_splits(
        rows, members, base
    )

    return BudgetSummaryRead(
        trip_id=trip.id,
        base_currency=base,
        total_budget=trip.total_budget,
        total_spent=round(total_base, 2),
        booked_spent=round(booked_base, 2),
        planned_spent=round(planned_base, 2),
        remaining=round(trip.total_budget - total_base, 2),
        members=known_members,
        prioritized_currencies=prioritized_currencies(
            base,
            trip.destination,
            trip.title,
            local_currency=trip.local_currency,
            used_currencies=list(ordered_totals.keys()),
        ),
        totals_by_currency=ordered_totals,
        booked_by_currency=ordered_booked,
        by_category=ordered_cat_by_curr.get(base, {}),
        by_category_by_currency=ordered_cat_by_curr,
        by_day=dict(by_day_base),
        member_balances=balances_by_currency.get(base, []),
        balances_by_currency=balances_by_currency,
        settlements=settlements,
    )


@router.post("/rename-member")
def rename_member(trip_id: int, payload: MemberRenameRequest, db: Session = Depends(get_db)):
    """Atomically renames a trip member across trip.members, all expenses, and receipts."""
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")

    old_n = payload.old_name.strip()
    new_n = payload.new_name.strip()
    if not old_n or not new_n:
        raise HTTPException(status_code=400, detail="成员名称不能为空")
    if old_n == new_n:
        return {"members": trip.members or ["我"]}

    # Update trip.members preserving order and deduplicating
    updated_members = []
    for m in trip.members or ["我"]:
        target = new_n if m == old_n else m
        if target not in updated_members:
            updated_members.append(target)
    if new_n not in updated_members:
        updated_members.append(new_n)
    trip.members = updated_members

    # Update all expenses in this trip
    expenses = list(db.scalars(select(Expense).where(Expense.trip_id == trip_id)))
    for exp in expenses:
        if exp.paid_by == old_n:
            exp.paid_by = new_n
        if exp.split_between:
            new_split = []
            for m in exp.split_between:
                t = new_n if m == old_n else m
                if t not in new_split:
                    new_split.append(t)
            exp.split_between = new_split
        if exp.split_shares and old_n in exp.split_shares:
            shares = dict(exp.split_shares)
            old_val = shares.pop(old_n)
            shares[new_n] = round(float(shares.get(new_n, 0)) + float(old_val), 2)
            exp.split_shares = shares

    # Update receipts uploader label
    receipts = list(db.scalars(select(ReceiptPhoto).where(ReceiptPhoto.trip_id == trip_id)))
    for r in receipts:
        if r.uploaded_by == old_n:
            r.uploaded_by = new_n

    db.commit()
    return {"members": updated_members}


@router.post("", response_model=ExpenseRead, status_code=201)
def create_expense(trip_id: int, payload: ExpenseCreate, db: Session = Depends(get_db)):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    data = payload.model_dump()
    data["currency"] = (data.get("currency") or trip.base_currency or "CNY").upper()
    if not data.get("split_between"):
        data["split_between"] = [data.get("paid_by") or "我"]
    exp = Expense(trip_id=trip_id, **data)
    db.add(exp)

    existing_members = list(trip.members or ["我"])
    for m in [exp.paid_by, *(exp.split_between or [])]:
        if m and m not in existing_members:
            existing_members.append(m)
    trip.members = existing_members

    db.commit()
    db.refresh(exp)
    return _to_read(exp, trip.base_currency)


@router.patch("/{expense_id}", response_model=ExpenseRead)
def update_expense(
    trip_id: int, expense_id: int, payload: ExpenseUpdate, db: Session = Depends(get_db)
):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    exp = db.scalar(select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip_id))
    if not exp:
        raise HTTPException(status_code=404, detail="Expense not found")
    updates = payload.model_dump(exclude_unset=True)
    if "currency" in updates and updates["currency"]:
        updates["currency"] = updates["currency"].upper()
    for k, v in updates.items():
        setattr(exp, k, v)
    db.commit()
    db.refresh(exp)
    return _to_read(exp, trip.base_currency)


@router.delete("/{expense_id}", status_code=204)
def delete_expense(trip_id: int, expense_id: int, db: Session = Depends(get_db)):
    exp = db.scalar(select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip_id))
    if not exp:
        raise HTTPException(status_code=404, detail="Expense not found")
    db.delete(exp)
    db.commit()
