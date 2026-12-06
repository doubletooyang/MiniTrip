from __future__ import annotations

import uuid
from pathlib import Path
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Expense, ReceiptPhoto, Trip
from app.schemas import ExpenseRead, ReceiptConvertRequest, ReceiptPhotoRead
from app.services.currency import convert_currency

router = APIRouter(tags=["receipts"])

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif"}
SAFE_IMAGE_MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".gif": "image/gif",
}
MAX_RECEIPT_BYTES = 15 * 1024 * 1024  # 15 MB cap to protect small VPS RAM


def _to_receipt_read(r: ReceiptPhoto) -> ReceiptPhotoRead:
    return ReceiptPhotoRead(
        id=r.id,
        trip_id=r.trip_id,
        day_number=r.day_number,
        file_name=r.file_name,
        original_filename=r.original_filename,
        mime_type=r.mime_type,
        note=r.note,
        uploaded_by=r.uploaded_by,
        status=r.status,
        expense_id=r.expense_id,
        ai_summary=r.ai_summary,
        image_url=f"/api/receipts/{r.id}/image",
        created_at=r.created_at,
    )


@router.get("/api/trips/{trip_id}/receipts", response_model=list[ReceiptPhotoRead])
def list_receipts(
    trip_id: int,
    status: str | None = None,
    db: Session = Depends(get_db),
):
    stmt = select(ReceiptPhoto).where(ReceiptPhoto.trip_id == trip_id)
    if status:
        stmt = stmt.where(ReceiptPhoto.status == status)
    stmt = stmt.order_by(ReceiptPhoto.created_at.desc())
    return [_to_receipt_read(r) for r in db.scalars(stmt)]


@router.post("/api/trips/{trip_id}/receipts", response_model=ReceiptPhotoRead, status_code=201)
async def upload_receipt_photo(
    trip_id: int,
    file: UploadFile = File(...),
    day_number: int | None = Form(default=None),
    uploaded_by: str = Form(default="我"),
    note: str = Form(default=""),
    db: Session = Depends(get_db),
):
    if not db.get(Trip, trip_id):
        raise HTTPException(status_code=404, detail="Trip not found")

    orig_name = file.filename or "receipt.jpg"
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        ext = ".jpg"

    stored_name = f"trip{trip_id}_{uuid.uuid4().hex[:12]}{ext}"
    dest_path = settings.resolved_receipts_dir / stored_name
    raw = await file.read(MAX_RECEIPT_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="上传的照片文件为空")
    if len(raw) > MAX_RECEIPT_BYTES:
        raise HTTPException(status_code=413, detail="单张小票照片不能超过 15 MB")
    dest_path.write_bytes(raw)
    safe_mime = SAFE_IMAGE_MIME_BY_EXT.get(ext, "image/jpeg")

    receipt = ReceiptPhoto(
        trip_id=trip_id,
        day_number=day_number,
        file_name=stored_name,
        original_filename=orig_name,
        mime_type=safe_mime,
        note=note,
        uploaded_by=uploaded_by or "我",
        status="pending",
    )
    db.add(receipt)
    db.commit()
    db.refresh(receipt)
    return _to_receipt_read(receipt)


@router.get("/api/receipts/{receipt_id}/image")
def serve_receipt_image(receipt_id: int, db: Session = Depends(get_db)):
    receipt = db.get(ReceiptPhoto, receipt_id)
    if not receipt:
        raise HTTPException(status_code=404, detail="Receipt not found")
    path = settings.resolved_receipts_dir / receipt.file_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="Receipt image file missing")
    safe_mime = SAFE_IMAGE_MIME_BY_EXT.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=safe_mime, headers={"X-Content-Type-Options": "nosniff"})


@router.post("/api/trips/{trip_id}/receipts/{receipt_id}/convert", response_model=ExpenseRead)
def convert_receipt_to_expense(
    trip_id: int,
    receipt_id: int,
    payload: ReceiptConvertRequest,
    db: Session = Depends(get_db),
):
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    receipt = db.scalar(
        select(ReceiptPhoto).where(ReceiptPhoto.id == receipt_id, ReceiptPhoto.trip_id == trip_id)
    )
    if not receipt:
        raise HTTPException(status_code=404, detail="Receipt not found")

    exp = Expense(
        trip_id=trip_id,
        day_number=payload.day_number if payload.day_number is not None else receipt.day_number,
        category=payload.category,
        title=payload.title,
        amount=payload.amount,
        currency=payload.currency.upper(),
        paid_by=payload.paid_by or receipt.uploaded_by or "我",
        split_between=payload.split_between or [payload.paid_by or "我"],
        split_shares=payload.split_shares or {},
        is_booked=payload.is_booked,
        receipt_id=receipt.id,
        notes=payload.notes or receipt.note,
    )
    db.add(exp)
    db.flush()

    receipt.status = "processed"
    receipt.expense_id = exp.id
    receipt.ai_summary = payload.ai_summary or f"{exp.title} · {exp.amount} {exp.currency}"
    db.commit()
    db.refresh(exp)

    return ExpenseRead(
        id=exp.id,
        trip_id=exp.trip_id,
        day_number=exp.day_number,
        category=exp.category,
        title=exp.title,
        amount=exp.amount,
        currency=exp.currency,
        paid_by=exp.paid_by,
        split_between=exp.split_between,
        split_shares=exp.split_shares,
        is_booked=exp.is_booked,
        receipt_id=exp.receipt_id,
        receipt_image_url=f"/api/receipts/{receipt.id}/image",
        notes=exp.notes,
        created_at=exp.created_at,
        amount_in_base=convert_currency(exp.amount, exp.currency, trip.base_currency),
    )


@router.delete("/api/trips/{trip_id}/receipts", status_code=204)
def clear_pending_receipts(trip_id: int, db: Session = Depends(get_db)):
    rows = list(
        db.scalars(
            select(ReceiptPhoto).where(
                ReceiptPhoto.trip_id == trip_id, ReceiptPhoto.status == "pending"
            )
        )
    )
    for receipt in rows:
        path = settings.resolved_receipts_dir / receipt.file_name
        if path.exists():
            path.unlink(missing_ok=True)
        db.delete(receipt)
    db.commit()


@router.delete("/api/trips/{trip_id}/receipts/{receipt_id}", status_code=204)
def delete_receipt(trip_id: int, receipt_id: int, db: Session = Depends(get_db)):
    receipt = db.scalar(
        select(ReceiptPhoto).where(ReceiptPhoto.id == receipt_id, ReceiptPhoto.trip_id == trip_id)
    )
    if not receipt:
        raise HTTPException(status_code=404, detail="Receipt not found")
    path = settings.resolved_receipts_dir / receipt.file_name
    if path.exists():
        path.unlink(missing_ok=True)
    db.delete(receipt)
    db.commit()
