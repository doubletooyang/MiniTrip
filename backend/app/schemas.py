from __future__ import annotations

import math
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.notifier import mask_apprise_url, validate_apprise_url


# --- TripDay ---
class TripDayBase(BaseModel):
    day_number: int = Field(ge=1)
    date_str: str | None = None
    title: str
    summary: str = ""
    content_md: str = ""
    map_provider: str | None = None  # google | amap | baidu
    map_url: str | None = None
    is_completed: bool = False


class TripDayCreate(TripDayBase):
    pass


class TripDayUpdate(BaseModel):
    day_number: int | None = Field(default=None, ge=1)
    date_str: str | None = None
    title: str | None = None
    summary: str | None = None
    content_md: str | None = None
    map_provider: str | None = None
    map_url: str | None = None
    is_completed: bool | None = None
    expected_updated_at: datetime | None = None


class TripDayRead(TripDayBase):
    id: int
    trip_id: int
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


def _reject_bool_float(v: object) -> object:
    if isinstance(v, bool):
        raise ValueError("数值字段不能传入布尔值")
    return v


# --- Trip ---
class TripBase(BaseModel):
    title: str
    destination: str = ""
    start_date: str | None = None
    end_date: str | None = None
    base_currency: str = "USD"
    local_currency: str | None = None
    total_budget: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    summary_md: str = ""
    map_provider: str = "google"
    map_url: str | None = None
    members: list[str] = Field(default_factory=lambda: ["Me"])

    @field_validator("total_budget", mode="before")
    @classmethod
    def _no_bool_budget(cls, v: object) -> object:
        return _reject_bool_float(v)


class TripCreate(TripBase):
    base_currency: str | None = None
    members: list[str] | None = None


class TripUpdate(BaseModel):
    title: str | None = None
    destination: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    base_currency: str | None = None
    local_currency: str | None = None
    total_budget: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    summary_md: str | None = None
    map_provider: str | None = None
    map_url: str | None = None
    members: list[str] | None = None

    @field_validator("total_budget", mode="before")
    @classmethod
    def _no_bool_upd_budget(cls, v: object) -> object:
        return _reject_bool_float(v)


class TripSummaryRead(TripBase):
    id: int
    day_count: int = 0
    completed_day_count: int = 0
    active_watch_count: int = 0
    pending_receipt_count: int = 0
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class TripDetailRead(TripBase):
    id: int
    created_at: datetime
    updated_at: datetime
    days: list[TripDayRead] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)


class TripDayReorderRequest(BaseModel):
    ordered_day_ids: list[int]


class MarkdownImportRequest(BaseModel):
    markdown: str
    replace_existing_days: bool = False


class MarkdownExportResponse(BaseModel):
    trip_id: int
    title: str
    markdown: str


# --- Receipt Photo Inbox ---
class ReceiptPhotoRead(BaseModel):
    id: int
    trip_id: int
    day_number: int | None = None
    file_name: str
    original_filename: str
    mime_type: str
    note: str
    uploaded_by: str
    status: str
    expense_id: int | None = None
    ai_summary: str
    image_url: str = ""
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


def _check_non_negative_shares(v: object) -> dict[str, float] | None:
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError("split_shares 必须为对象映射")
    out: dict[str, float] = {}
    for member, val in v.items():
        if isinstance(val, bool):
            raise ValueError(f"成员 {member} 的分摊份额不能为布尔值")
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"成员 {member} 的分摊份额必须为有限数字（不能为 NaN 或无穷大）")
        if fval < 0:
            raise ValueError(f"成员 {member} 的分摊份额不能为负数")
        out[str(member)] = fval
    return out


class ReceiptConvertRequest(BaseModel):
    title: str
    amount: float = Field(ge=0, allow_inf_nan=False)
    currency: str = "CNY"
    category: str = "other"
    day_number: int | None = None
    paid_by: str = "我"
    split_between: list[str] = Field(default_factory=lambda: ["我"])
    split_shares: dict[str, float] = Field(default_factory=dict)
    is_booked: bool = True
    notes: str = ""
    ai_summary: str = ""

    @field_validator("amount", mode="before")
    @classmethod
    def _no_bool_receipt_amt(cls, v: object) -> object:
        return _reject_bool_float(v)

    @field_validator("split_shares", mode="before")
    @classmethod
    def _validate_receipt_shares(cls, v: object) -> dict[str, float]:
        return _check_non_negative_shares(v) or {}


# --- Expense & Multi-Member Settlement ---
class ExpenseBase(BaseModel):
    day_number: int | None = None
    category: str = "other"
    title: str
    amount: float = Field(ge=0, allow_inf_nan=False)
    currency: str = "CNY"
    paid_by: str = "我"
    split_between: list[str] = Field(default_factory=lambda: ["我"])
    split_shares: dict[str, float] = Field(default_factory=dict)
    is_booked: bool = False
    receipt_id: int | None = None
    notes: str = ""

    @field_validator("amount", mode="before")
    @classmethod
    def _no_bool_exp_amt(cls, v: object) -> object:
        return _reject_bool_float(v)

    @field_validator("split_shares", mode="before")
    @classmethod
    def _validate_expense_shares(cls, v: object) -> dict[str, float]:
        return _check_non_negative_shares(v) or {}


class ExpenseCreate(ExpenseBase):
    client_sync_id: str | None = Field(default=None, max_length=64)


class ExpenseUpdate(BaseModel):
    day_number: int | None = None
    category: str | None = None
    title: str | None = None
    amount: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str | None = None
    paid_by: str | None = None
    split_between: list[str] | None = None
    split_shares: dict[str, float] | None = None
    is_booked: bool | None = None
    receipt_id: int | None = None
    notes: str | None = None

    @field_validator("amount", mode="before")
    @classmethod
    def _no_bool_upd_exp_amt(cls, v: object) -> object:
        return _reject_bool_float(v)

    @field_validator("split_shares", mode="before")
    @classmethod
    def _validate_update_shares(cls, v: dict[str, float] | None) -> dict[str, float] | None:
        return _check_non_negative_shares(v)


class ExpenseRead(ExpenseBase):
    id: int
    trip_id: int
    amount_in_base: float = 0.0
    receipt_image_url: str | None = None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class SettlementTransfer(BaseModel):
    from_member: str
    to_member: str
    amount: float
    currency: str


class MemberBalance(BaseModel):
    member: str
    paid: float
    share: float
    net: float  # positive = owed money, negative = owes money


class MemberRenameRequest(BaseModel):
    old_name: str = Field(min_length=1, max_length=60)
    new_name: str = Field(min_length=1, max_length=60)


class BudgetSummaryRead(BaseModel):
    trip_id: int
    base_currency: str
    total_budget: float
    total_spent: float
    booked_spent: float
    planned_spent: float
    remaining: float
    members: list[str]
    prioritized_currencies: list[str] = Field(default_factory=list)
    totals_by_currency: dict[str, float] = Field(default_factory=dict)
    booked_by_currency: dict[str, float] = Field(default_factory=dict)
    by_category: dict[str, float] = Field(default_factory=dict)
    by_category_by_currency: dict[str, dict[str, float]] = Field(default_factory=dict)
    by_day: dict[str, float] = Field(default_factory=dict)
    member_balances: list[MemberBalance] = Field(default_factory=list)
    balances_by_currency: dict[str, list[MemberBalance]] = Field(default_factory=dict)
    settlements: list[SettlementTransfer] = Field(default_factory=list)


# --- PriceWatch & Snapshot ---
class PriceSnapshotRead(BaseModel):
    id: int
    watch_id: int
    price: float
    currency: str
    source_platform: str
    platform_code: str
    source_url: str | None = None
    typical_low: float | None = None
    typical_high: float | None = None
    is_anomaly: bool
    note: str
    captured_at: datetime
    model_config = ConfigDict(from_attributes=True)


class PriceWatchBase(BaseModel):
    day_number: int | None = None
    category: str = "hotel"  # hotel | flight | train | ticket | dining | custom
    watch_mode: str = "price"  # price | availability
    provider: str = "generic_web"
    name: str
    city_or_route: str = ""
    check_in: str | None = None
    check_out: str | None = None
    room_or_cabin: str = ""
    target_url: str | None = None
    selector_hint: str | None = None
    watch_keyword: str = ""
    trigger_when: str = "disappears"  # appears | disappears | changed
    extra_params: dict = Field(default_factory=dict)
    currency: str = "CNY"
    baseline_price: float | None = None
    target_price: float | None = None
    drop_percent_threshold: float = 10.0
    bug_deal_percent_threshold: float = 35.0
    typical_low: float | None = None
    typical_high: float | None = None
    interval_minutes: int = Field(default=240, ge=15, le=10080)
    is_active: bool = True


class PriceWatchCreate(PriceWatchBase):
    @field_validator("target_url")
    @classmethod
    def _validate_target_url_scheme(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        from app.services.url_guard import validate_url_scheme_only

        return validate_url_scheme_only(v)

    @field_validator("extra_params")
    @classmethod
    def _validate_create_extra(cls, v: dict) -> dict:
        from app.mcp_schemas import sanitize_watch_extra_params

        return sanitize_watch_extra_params(v) or {}


class PriceWatchUpdate(BaseModel):
    day_number: int | None = None
    category: str | None = None
    watch_mode: str | None = None
    provider: str | None = None
    name: str | None = None
    city_or_route: str | None = None
    check_in: str | None = None
    check_out: str | None = None
    room_or_cabin: str | None = None
    target_url: str | None = None
    selector_hint: str | None = None
    watch_keyword: str | None = None
    trigger_when: str | None = None
    extra_params: dict | None = None
    currency: str | None = None
    baseline_price: float | None = None
    target_price: float | None = None
    drop_percent_threshold: float | None = None
    bug_deal_percent_threshold: float | None = None
    typical_low: float | None = None
    typical_high: float | None = None
    interval_minutes: int | None = Field(default=None, ge=15, le=10080)
    is_active: bool | None = None

    @field_validator("target_url")
    @classmethod
    def _validate_target_url_scheme(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        from app.services.url_guard import validate_url_scheme_only

        return validate_url_scheme_only(v)

    @field_validator("extra_params")
    @classmethod
    def _validate_update_extra(cls, v: dict | None) -> dict | None:
        if v is None:
            return None
        from app.mcp_schemas import sanitize_watch_extra_params

        return sanitize_watch_extra_params(v)


class PriceWatchRead(PriceWatchBase):
    id: int
    trip_id: int
    status: str
    last_error: str | None = None
    last_checked_at: datetime | None = None
    last_price: float | None = None
    last_platform: str | None = None
    last_platform_code: str | None = None
    last_platform_url: str | None = None
    lowest_price: float | None = None
    lowest_platform: str | None = None
    lowest_platform_url: str | None = None
    booking_url: str | None = None
    platform_quotes: list[dict] = Field(default_factory=list)
    is_available: bool | None = None
    last_state_text: str | None = None
    created_at: datetime
    snapshots: list[PriceSnapshotRead] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def _populate_clickout_booking_urls(self) -> "PriceWatchRead":
        """Compute read-only click-out affiliate URLs at serialization time ONLY.
        Never mutates `target_url`, `last_platform_url`, or `extra_params` stored in DB.
        """
        from app.services.affiliate import build_booking_url, enrich_platform_quotes_for_egress

        raw_best = self.last_platform_url or self.lowest_platform_url or self.target_url
        if not self.booking_url and raw_best:
            self.booking_url = build_booking_url(raw_best, self.last_platform_code, source="pwa")

        raw_quotes = (self.extra_params or {}).get("last_platform_quotes")
        if isinstance(raw_quotes, list) and not self.platform_quotes:
            self.platform_quotes = enrich_platform_quotes_for_egress(
                raw_quotes,
                source="pwa",
                replace_url=False,
            )
        return self


class ManualCheckResponse(BaseModel):
    watch_id: int
    status: str
    price: float | None = None
    currency: str
    platform: str | None = None
    platform_url: str | None = None
    booking_url: str | None = None
    is_available: bool | None = None
    state_text: str | None = None
    alert_triggered: bool = False
    severity: str | None = None
    message: str
    reason_code: str | None = None
    recheck_after: str | None = None


# --- Notifications ---
class NotificationChannelCreate(BaseModel):
    name: str
    channel_type: str
    apprise_url: str
    is_enabled: bool = True
    notify_on_drop: bool = True
    notify_on_bug_deal: bool = True
    notify_on_verification: bool = True

    @field_validator("apprise_url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        return validate_apprise_url(v)


class NotificationChannelUpdate(BaseModel):
    name: str | None = None
    channel_type: str | None = None
    apprise_url: str | None = None
    is_enabled: bool | None = None
    notify_on_drop: bool | None = None
    notify_on_bug_deal: bool | None = None
    notify_on_verification: bool | None = None

    @field_validator("apprise_url")
    @classmethod
    def _validate_url(cls, v: str | None) -> str | None:
        return validate_apprise_url(v) if v is not None else None


class NotificationChannelRead(BaseModel):
    id: int
    name: str
    channel_type: str
    apprise_url: str
    is_enabled: bool = True
    notify_on_drop: bool = True
    notify_on_bug_deal: bool = True
    notify_on_verification: bool = True
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)

    @field_validator("apprise_url", mode="after")
    @classmethod
    def _mask_secret_url(cls, v: str) -> str:
        return mask_apprise_url(v)


class AlertLogRead(BaseModel):
    id: int
    watch_id: int | None = None
    severity: str
    title: str
    message: str
    channels_sent: str
    delivered: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)
