from __future__ import annotations

from datetime import datetime, timezone
from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Trip(Base):
    __tablename__ = "trips"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    destination: Mapped[str] = mapped_column(String(120), default="")
    start_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    end_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    base_currency: Mapped[str] = mapped_column(String(10), default="CNY")
    local_currency: Mapped[str | None] = mapped_column(String(10), nullable=True)
    total_budget: Mapped[float] = mapped_column(Float, default=0.0)
    summary_md: Mapped[str] = mapped_column(Text, default="")
    map_provider: Mapped[str] = mapped_column(String(20), default="google")  # google | amap | baidu
    map_url: Mapped[str | None] = mapped_column(String(800), nullable=True)
    members: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["我"])
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    days: Mapped[list[TripDay]] = relationship(
        "TripDay", back_populates="trip", cascade="all, delete-orphan", order_by="TripDay.day_number"
    )
    expenses: Mapped[list[Expense]] = relationship(
        "Expense", back_populates="trip", cascade="all, delete-orphan"
    )
    receipts: Mapped[list[ReceiptPhoto]] = relationship(
        "ReceiptPhoto", back_populates="trip", cascade="all, delete-orphan"
    )
    price_watches: Mapped[list[PriceWatch]] = relationship(
        "PriceWatch", back_populates="trip", cascade="all, delete-orphan"
    )


class TripDay(Base):
    __tablename__ = "trip_days"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), nullable=False, index=True)
    day_number: Mapped[int] = mapped_column(Integer, nullable=False)
    date_str: Mapped[str | None] = mapped_column(String(20), nullable=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="")
    content_md: Mapped[str] = mapped_column(Text, default="")
    map_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)  # google | amap | baidu
    map_url: Mapped[str | None] = mapped_column(String(800), nullable=True)
    is_completed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    trip: Mapped[Trip] = relationship("Trip", back_populates="days")


class ReceiptPhoto(Base):
    """Photo inbox for mobile camera captures or gallery uploads.
    AI Agents inspect pending receipts via MCP and convert them into structured Expense records.
    """

    __tablename__ = "receipt_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), nullable=False, index=True)
    day_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    file_name: Mapped[str] = mapped_column(String(260), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(260), default="receipt.jpg")
    mime_type: Mapped[str] = mapped_column(String(80), default="image/jpeg")
    note: Mapped[str] = mapped_column(Text, default="")
    uploaded_by: Mapped[str] = mapped_column(String(80), default="我")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending | processed
    expense_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_summary: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    trip: Mapped[Trip] = relationship("Trip", back_populates="receipts")


class Expense(Base):
    """Multi-currency & multi-member travel expense."""

    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), nullable=False, index=True)
    day_number: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    category: Mapped[str] = mapped_column(String(40), default="other")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), default="CNY")
    paid_by: Mapped[str] = mapped_column(String(80), default="我")
    split_between: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["我"])
    split_shares: Mapped[dict[str, float]] = mapped_column(JSON, default=dict)  # optional exact amounts in original currency
    is_booked: Mapped[bool] = mapped_column(Boolean, default=False)
    receipt_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_sync_id: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    trip: Mapped[Trip] = relationship("Trip", back_populates="expenses")


class PriceWatch(Base):
    __tablename__ = "price_watches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), nullable=False, index=True)
    day_number: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    category: Mapped[str] = mapped_column(String(30), default="hotel")  # hotel | flight | train | ticket | dining | custom
    watch_mode: Mapped[str] = mapped_column(String(20), default="price")  # price | availability
    provider: Mapped[str] = mapped_column(String(50), default="generic_web")
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    city_or_route: Mapped[str] = mapped_column(String(200), default="")
    check_in: Mapped[str | None] = mapped_column(String(20), nullable=True)
    check_out: Mapped[str | None] = mapped_column(String(20), nullable=True)
    room_or_cabin: Mapped[str] = mapped_column(String(120), default="")
    target_url: Mapped[str | None] = mapped_column(String(800), nullable=True)
    selector_hint: Mapped[str | None] = mapped_column(String(300), nullable=True)
    watch_keyword: Mapped[str] = mapped_column(String(240), default="")  # e.g. "满席,Sold Out" or "可预约,Available"
    trigger_when: Mapped[str] = mapped_column(String(20), default="disappears")  # appears | disappears | changed
    extra_params: Mapped[dict] = mapped_column(JSON, default=dict)

    currency: Mapped[str] = mapped_column(String(10), default="CNY")
    baseline_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    drop_percent_threshold: Mapped[float] = mapped_column(Float, default=10.0)
    bug_deal_percent_threshold: Mapped[float] = mapped_column(Float, default=35.0)
    typical_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    typical_high: Mapped[float | None] = mapped_column(Float, nullable=True)

    interval_minutes: Mapped[int] = mapped_column(Integer, default=240)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(40), default="idle")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_platform: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_platform_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_platform_url: Mapped[str | None] = mapped_column(String(800), nullable=True)
    lowest_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    lowest_platform: Mapped[str | None] = mapped_column(String(80), nullable=True)
    lowest_platform_url: Mapped[str | None] = mapped_column(String(800), nullable=True)
    is_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_state_text: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    trip: Mapped[Trip] = relationship("Trip", back_populates="price_watches")
    snapshots: Mapped[list[PriceSnapshot]] = relationship(
        "PriceSnapshot", back_populates="watch", cascade="all, delete-orphan", order_by="PriceSnapshot.captured_at"
    )
    alerts: Mapped[list[AlertLog]] = relationship(
        "AlertLog", back_populates="watch", cascade="all, delete-orphan", order_by="AlertLog.created_at.desc()"
    )


class PriceSnapshot(Base):
    __tablename__ = "price_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_id: Mapped[int] = mapped_column(ForeignKey("price_watches.id", ondelete="CASCADE"), nullable=False, index=True)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), default="CNY")
    source_platform: Mapped[str] = mapped_column(String(80), default="")
    platform_code: Mapped[str] = mapped_column(String(40), default="booking")
    source_url: Mapped[str | None] = mapped_column(String(800), nullable=True)
    typical_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    typical_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_anomaly: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(300), default="")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    watch: Mapped[PriceWatch] = relationship("PriceWatch", back_populates="snapshots")


class NotificationChannel(Base):
    __tablename__ = "notification_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(40), nullable=False)
    apprise_url: Mapped[str] = mapped_column(String(600), nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_on_drop: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_on_bug_deal: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_on_verification: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AlertLog(Base):
    __tablename__ = "alert_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_id: Mapped[int | None] = mapped_column(ForeignKey("price_watches.id", ondelete="SET NULL"), nullable=True, index=True)
    severity: Mapped[str] = mapped_column(String(30), default="drop")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    channels_sent: Mapped[str] = mapped_column(String(300), default="")
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    watch: Mapped[PriceWatch | None] = relationship("PriceWatch", back_populates="alerts")
