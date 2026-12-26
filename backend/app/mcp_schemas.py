from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, field_validator, model_validator


def _coerce_safe_bool(v: Any) -> bool:
    """Strictly parse a boolean: accepts native bool or exact 'true'/'false' strings.
    Explicitly prevents Python's `bool('false') == True` footgun and rejects numbers/garbage.
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        low = v.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    raise ValueError("布尔参数仅接受 true 或 false（拒绝非法字符串或数字）")


def _coerce_optional_safe_bool(v: Any) -> bool | None:
    if v is None:
        return None
    return _coerce_safe_bool(v)


def _reject_bool_as_number(v: Any) -> Any:
    if isinstance(v, bool):
        raise ValueError("数值参数不能传入布尔值")
    return v


SafeBool = Annotated[bool, BeforeValidator(_coerce_safe_bool)]
OptionalSafeBool = Annotated[bool | None, BeforeValidator(_coerce_optional_safe_bool)]
FiniteNonNegFloat = Annotated[
    float,
    BeforeValidator(_reject_bool_as_number),
    Field(ge=0.0, le=1e9, allow_inf_nan=False),
]
FinitePosFloat = Annotated[
    float,
    BeforeValidator(_reject_bool_as_number),
    Field(gt=0.0, le=1e7, allow_inf_nan=False),
]
PositiveInt = Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1)]


def _validate_shares_map(v: Any) -> dict[str, float] | None:
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError("split_shares 必须为成员名称到金额的对象映射")
    if len(v) > 50:
        raise ValueError("分摊成员数量不能超过 50")
    cleaned: dict[str, float] = {}
    for k, raw_val in v.items():
        if isinstance(raw_val, bool):
            raise ValueError(f"成员 {k} 的分摊份额不能为布尔值")
        try:
            fval = float(raw_val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"成员 {k} 的分摊份额格式无效") from exc
        if not math.isfinite(fval) or fval < 0 or fval > 1e9:
            raise ValueError(f"成员 {k} 的分摊份额必须为有限非负数")
        name = str(k or "").strip()
        if name:
            cleaned[name[:80]] = fval
    return cleaned


def _reject_non_finite_recursive(obj: Any, path: str = "extra_params") -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"{path} 包含非法非有限数字（NaN/Infinity）")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _reject_non_finite_recursive(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _reject_non_finite_recursive(item, f"{path}[{idx}]")


def validate_watch_sources(sources: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if sources is None:
        return None
    if not isinstance(sources, list):
        raise ValueError("sources 必须为数组")
    from app.services.url_guard import validate_url_scheme_only

    cleaned: list[dict[str, Any]] = []
    for idx, src in enumerate(sources[:15]):
        if not isinstance(src, dict):
            raise ValueError(f"sources[{idx}] 必须为对象")
        raw_url = str(src.get("url") or "").strip()
        if not raw_url:
            raise ValueError(f"sources[{idx}].url 不能为空")
        safe_url = validate_url_scheme_only(raw_url)
        item: dict[str, Any] = {"url": safe_url}
        if src.get("platform"):
            item["platform"] = str(src["platform"]).strip()[:80]
        if src.get("platform_code"):
            item["platform_code"] = str(src["platform_code"]).strip().lower()[:40]
        cleaned.append(item)
    return cleaned


def sanitize_watch_extra_params(extra: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate user-provided watch `extra_params` / `extra_params_patch`:
    - Rejects NaN/Infinity recursively.
    - Rejects reserved internal cache keys (`last_platform_quotes`) so untrusted callers
      cannot inject arbitrary domains into `record_verified_quote`'s URL allowlist.
    - Validates `sources` URLs and strict boolean filter flags.
    """
    if extra is None:
        return None
    if not isinstance(extra, dict):
        raise ValueError("extra_params 必须为 JSON 对象")
    _reject_non_finite_recursive(extra)
    cleaned = dict(extra)
    if "last_platform_quotes" in cleaned:
        raise ValueError("禁止直接注入受保护的内部字段 `last_platform_quotes`")
    if "sources" in cleaned and cleaned["sources"] is not None:
        cleaned["sources"] = validate_watch_sources(cleaned["sources"])
    for bool_key in ("breakfast", "free_cancellation", "exclude_basic_economy", "use_authenticated_profile"):
        if bool_key in cleaned and cleaned[bool_key] is not None:
            cleaned[bool_key] = _coerce_safe_bool(cleaned[bool_key])
    return cleaned


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=False)


# ==============================================================================
# Offline Sync (`minitrip_sync_v1`) Strict Schema
# ==============================================================================

class OfflineSyncDayEditModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day_id: PositiveInt | None = None
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None
    title: str | None = Field(default=None, max_length=200)
    content_md: str | None = Field(default=None, max_length=100_000)
    is_completed: StrictBool | None = None

    @model_validator(mode="after")
    def _require_day_locator(self) -> "OfflineSyncDayEditModel":
        if self.day_id is None and self.day_number is None:
            raise ValueError("day_edits 条目必须指定 day_id 或 day_number")
        if self.title is not None and not self.title.strip():
            raise ValueError("day_edits 中的 title 不能为空白")
        return self


class OfflineSyncExpenseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=4, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    title: str = Field(min_length=1, max_length=200)
    amount: FinitePosFloat
    currency: str = Field(default="", max_length=10)
    category: str = Field(default="other", max_length=40)
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None
    paid_by: str = Field(default="", max_length=80)
    split_between: list[str] | None = Field(default=None, max_length=50)
    split_shares: dict[str, float] | None = None
    is_booked: StrictBool = True
    notes: str = Field(default="", max_length=2000)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("消费标题不能为空白")
        return s

    @field_validator("split_shares", mode="before")
    @classmethod
    def _check_shares(cls, v: Any) -> dict[str, float] | None:
        return _validate_shares_map(v)


class OfflineSyncPayloadModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_name: Literal["minitrip_sync_v1"] = Field(alias="schema")
    trip_id: PositiveInt | None = None
    trip_title: str | None = Field(default=None, max_length=200)
    trip_fingerprint: str | None = Field(default=None, max_length=64)
    synced_from: str | None = Field(default=None, max_length=80)
    exported_at: str | None = Field(default=None, max_length=64)
    day_edits: list[OfflineSyncDayEditModel] = Field(default_factory=list, max_length=100)
    new_expenses: list[OfflineSyncExpenseModel] = Field(default_factory=list, max_length=200)


# ==============================================================================
# Compact MCP `trip` Action Models
# ==============================================================================

class TripCreateArgs(_StrictModel):
    title: str = Field(default="New Trip", min_length=1, max_length=200)
    destination: str = Field(default="", max_length=120)
    start_date: str = Field(default="", max_length=20)
    end_date: str = Field(default="", max_length=20)
    base_currency: str = Field(default="", max_length=10)
    local_currency: str = Field(default="", max_length=10)
    total_budget: FiniteNonNegFloat = 0.0
    members: list[str] | None = Field(default=None, max_length=50)
    map_url: str = Field(default="", max_length=800)


class TripGetArgs(_StrictModel):
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None


class TripUpdateBudgetArgs(_StrictModel):
    total_budget: FiniteNonNegFloat | None = None
    base_currency: str | None = Field(default=None, max_length=10)
    local_currency: str | None = Field(default=None, max_length=10)
    members: list[str] | None = Field(default=None, max_length=50)


class TripImportMdArgs(_StrictModel):
    markdown: str = Field(default="", max_length=300_000)
    replace_existing_days: SafeBool = False


class TripExportShareArgs(_StrictModel):
    include_watches: SafeBool = True
    include_expenses: SafeBool = False


class TripImportShareArgs(_StrictModel):
    bundle_json: str = Field(min_length=2, max_length=1_000_000)
    title_override: str = Field(default="", max_length=200)


class TripOfflineLinkArgs(_StrictModel):
    base_url: str = Field(default="", max_length=500)
    include_watches: SafeBool = True
    include_expenses: SafeBool = True
    emit_html_card: SafeBool = False
    emit_snapshot_file: SafeBool = False
    omit_inline_url: SafeBool = False


class TripExportIcsArgs(_StrictModel):
    write_file: SafeBool = True
    out_path: str = Field(default="", max_length=500)


class TripApplyOfflineSyncArgs(_StrictModel):
    sync_payload: str | dict[str, Any]


# ==============================================================================
# Compact MCP `itinerary` Action Models
# ==============================================================================

class ItineraryUpsertDayArgs(_StrictModel):
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] = 1
    title: str | None = Field(default=None, max_length=200)
    content_md: str = Field(default="", max_length=100_000)
    date_str: str = Field(default="", max_length=20)
    map_url: str = Field(default="", max_length=800)


class ItineraryMarkCompletedArgs(_StrictModel):
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] = 1
    completed: SafeBool = True


class ItineraryReorderArgs(_StrictModel):
    ordered_day_ids: list[PositiveInt] = Field(min_length=1, max_length=365)


class ItineraryDeleteDayArgs(_StrictModel):
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)]


class ItinerarySetMapArgs(_StrictModel):
    map_url: str = Field(default="", max_length=800)
    map_provider: str = Field(default="", max_length=20)
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None


# ==============================================================================
# Compact MCP `watch` Action Models
# ==============================================================================

class WatchAddPriceArgs(_StrictModel):
    name: str = Field(min_length=1, max_length=200)
    category: str = Field(default="hotel", max_length=30)
    provider: str = Field(default="", max_length=50)
    city_or_route: str = Field(default="", max_length=200)
    check_in: str = Field(default="", max_length=20)
    check_out: str = Field(default="", max_length=20)
    room_or_cabin: str = Field(default="", max_length=120)
    target_url: str = Field(default="", max_length=800)
    selector_hint: str = Field(default="", max_length=300)
    currency: str = Field(default="CNY", max_length=10)
    target_price: FinitePosFloat | None = None
    drop_percent_threshold: Annotated[float, BeforeValidator(_reject_bool_as_number), Field(gt=0, le=95, allow_inf_nan=False)] = 10.0
    bug_deal_percent_threshold: Annotated[float, BeforeValidator(_reject_bool_as_number), Field(gt=0, le=95, allow_inf_nan=False)] = 35.0
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None
    interval_minutes: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=15, le=10080)] = 240
    adults: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=20)] | None = None
    children: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=20)] | None = None
    children_ages: list[Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=17)]] | None = Field(default=None, max_length=20)
    rooms: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=10)] | None = None
    breakfast: OptionalSafeBool = None
    free_cancellation: OptionalSafeBool = None
    room_keyword: str = Field(default="", max_length=120)
    price_mode: str = Field(default="", max_length=40)
    infants: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=10)] | None = None
    seat: str = Field(default="", max_length=40)
    max_stops: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=5)] | None = None
    exclude_basic_economy: OptionalSafeBool = None
    carry_on_bags: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=5)] | None = None
    checked_bags: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=5)] | None = None
    airlines: list[str] | None = Field(default=None, max_length=30)
    airlines_exclude: list[str] | None = Field(default=None, max_length=30)
    departure_time_window: str = Field(default="", max_length=40)
    max_duration_minutes: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=15, le=4320)] | None = None
    sources: list[dict[str, Any]] | None = Field(default=None, max_length=15)
    platforms: list[str] | None = Field(default=None, max_length=20)
    region: Literal["domestic", "intl"] | None = None
    execution_mode: Literal["agent_browser", "hybrid", "script"] | None = None
    active_until: str = Field(default="", max_length=20)
    extra_params: dict[str, Any] | None = None

    @field_validator("sources")
    @classmethod
    def _check_sources(cls, v: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        return validate_watch_sources(v)

    @field_validator("extra_params")
    @classmethod
    def _check_extra_params(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return sanitize_watch_extra_params(v)


class WatchUpdateArgs(_StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    city_or_route: str | None = Field(default=None, max_length=200)
    check_in: str | None = Field(default=None, max_length=20)
    check_out: str | None = Field(default=None, max_length=20)
    room_or_cabin: str | None = Field(default=None, max_length=120)
    target_url: str | None = Field(default=None, max_length=800)
    selector_hint: str | None = Field(default=None, max_length=300)
    currency: str | None = Field(default=None, max_length=10)
    target_price: FinitePosFloat | None = None
    drop_percent_threshold: Annotated[float, BeforeValidator(_reject_bool_as_number), Field(gt=0, le=95, allow_inf_nan=False)] | None = None
    bug_deal_percent_threshold: Annotated[float, BeforeValidator(_reject_bool_as_number), Field(gt=0, le=95, allow_inf_nan=False)] | None = None
    interval_minutes: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=15, le=10080)] | None = None
    is_active: OptionalSafeBool = None
    adults: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=20)] | None = None
    children: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=20)] | None = None
    children_ages: list[Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=17)]] | None = Field(default=None, max_length=20)
    rooms: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=10)] | None = None
    breakfast: OptionalSafeBool = None
    free_cancellation: OptionalSafeBool = None
    room_keyword: str | None = Field(default=None, max_length=120)
    price_mode: str | None = Field(default=None, max_length=40)
    infants: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=10)] | None = None
    seat: str | None = Field(default=None, max_length=40)
    max_stops: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=5)] | None = None
    exclude_basic_economy: OptionalSafeBool = None
    carry_on_bags: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=5)] | None = None
    checked_bags: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=0, le=5)] | None = None
    airlines: list[str] | None = Field(default=None, max_length=30)
    airlines_exclude: list[str] | None = Field(default=None, max_length=30)
    departure_time_window: str | None = Field(default=None, max_length=40)
    max_duration_minutes: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=15, le=4320)] | None = None
    sources: list[dict[str, Any]] | None = Field(default=None, max_length=15)
    platforms: list[str] | None = Field(default=None, max_length=20)
    region: Literal["domestic", "intl"] | None = None
    execution_mode: Literal["agent_browser", "hybrid", "script"] | None = None
    active_until: str | None = Field(default=None, max_length=20)
    extra_params_patch: dict[str, Any] | None = None
    clear_filter_keys: list[str] | None = Field(default=None, max_length=30)

    @field_validator("sources")
    @classmethod
    def _check_upd_sources(cls, v: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        return validate_watch_sources(v)

    @field_validator("extra_params_patch")
    @classmethod
    def _check_upd_extra(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return sanitize_watch_extra_params(v)


class WatchAddAvailabilityArgs(_StrictModel):
    name: str = Field(default="放位监控", min_length=1, max_length=200)
    target_url: str = Field(min_length=4, max_length=800)
    category: str = Field(default="dining", max_length=30)
    watch_keyword: str = Field(default="满席,Sold Out,售罄", max_length=240)
    trigger_when: Literal["appears", "disappears", "changed"] = "disappears"
    selector_hint: str = Field(default="", max_length=300)
    check_in: str = Field(default="", max_length=20)
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None
    interval_minutes: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=15, le=10080)] = 60
    provider: str = Field(default="web_availability", max_length=50)
    active_until: str = Field(default="", max_length=20)


class WatchPendingUpdatesArgs(_StrictModel):
    mark_read: SafeBool = True


class WatchPollDueArgs(_StrictModel):
    force: SafeBool = False
    use_script: SafeBool = False


class WatchBookingLinkArgs(_StrictModel):
    url: str = Field(min_length=4, max_length=800)
    platform: str = Field(default="", max_length=60)
    source: Literal["agent", "pwa", "alert"] = "agent"


class WatchRecordVerifiedQuoteArgs(_StrictModel):
    price: FinitePosFloat | None = None
    currency: str = Field(default="", max_length=10)
    platform: str = Field(default="会员核验", max_length=80)
    platform_code: str = Field(default="", max_length=40)
    source_url: str = Field(default="", max_length=800)
    url: str = Field(default="", max_length=800)
    room_name: str = Field(default="", max_length=120)
    has_breakfast: OptionalSafeBool = None
    free_cancellation: OptionalSafeBool = None
    tax_included: SafeBool = True
    nights: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=90)] | None = None
    is_full_stay_total: SafeBool = True
    member_tier: str = Field(default="", max_length=80)
    source_type: Literal["agent_browser", "network_json", "app_screenshot", "host_agent"] = "agent_browser"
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
    is_available: OptionalSafeBool = None
    state_text: str = Field(default="", max_length=500)

    @property
    def resolved_source_url(self) -> str:
        return (self.source_url or self.url or "").strip()


class WatchParseOtaJsonArgs(_StrictModel):
    payload: str | dict[str, Any] | list[Any]
    platform_code: str = Field(default="", max_length=40)
    source_url: str = Field(default="", max_length=800)
    url: str = Field(default="", max_length=800)
    auto_record: SafeBool = False
    notify: SafeBool = False

    @property
    def resolved_source_url(self) -> str:
        return (self.source_url or self.url or "").strip()


# ==============================================================================
# Compact MCP `ledger` Action Models
# ==============================================================================

class LedgerAddExpenseArgs(_StrictModel):
    title: str = Field(default="未命名消费", min_length=1, max_length=200)
    amount: FiniteNonNegFloat = 0.0
    currency: str = Field(default="CNY", max_length=10)
    category: str = Field(default="other", max_length=40)
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None
    paid_by: str = Field(default="我", max_length=80)
    split_between: list[str] | None = Field(default=None, max_length=50)
    split_shares: dict[str, float] | None = None
    is_booked: SafeBool = False
    notes: str = Field(default="", max_length=2000)

    @field_validator("split_shares", mode="before")
    @classmethod
    def _check_shares(cls, v: Any) -> dict[str, float] | None:
        return _validate_shares_map(v)


class LedgerUpdateExpenseArgs(_StrictModel):
    expense_id: PositiveInt
    title: str | None = Field(default=None, min_length=1, max_length=200)
    amount: FiniteNonNegFloat | None = None
    currency: str | None = Field(default=None, max_length=10)
    category: str | None = Field(default=None, max_length=40)
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None
    paid_by: str | None = Field(default=None, max_length=80)
    split_between: list[str] | None = Field(default=None, max_length=50)
    split_shares: dict[str, float] | None = None
    is_booked: OptionalSafeBool = None
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("split_shares", mode="before")
    @classmethod
    def _check_shares(cls, v: Any) -> dict[str, float] | None:
        return _validate_shares_map(v)


class LedgerListReceiptsArgs(_StrictModel):
    include_images: SafeBool = False


class LedgerGetReceiptArgs(_StrictModel):
    receipt_id: PositiveInt


class LedgerConvertReceiptArgs(_StrictModel):
    receipt_id: PositiveInt
    title: str = Field(default="小票消费", min_length=1, max_length=200)
    amount: FiniteNonNegFloat = 0.0
    currency: str = Field(default="CNY", max_length=10)
    category: str = Field(default="food", max_length=40)
    day_number: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1, le=365)] | None = None
    paid_by: str = Field(default="我", max_length=80)
    split_between: list[str] | None = Field(default=None, max_length=50)
    split_shares: dict[str, float] | None = None
    is_booked: SafeBool = True
    notes: str = Field(default="", max_length=2000)
    ai_summary: str = Field(default="", max_length=2000)

    @field_validator("split_shares", mode="before")
    @classmethod
    def _check_convert_shares(cls, v: Any) -> dict[str, float] | None:
        return _validate_shares_map(v)


# ==============================================================================
# Compact MCP `session_notify` Action Models
# ==============================================================================

class SessionLoginBrowserArgs(_StrictModel):
    platform_or_url: str = Field(default="ctrip", min_length=1, max_length=800)
    wait_seconds: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=10, le=600)] = 120


class SessionOpenBrowserArgs(_StrictModel):
    urls: list[str] = Field(min_length=1, max_length=6)
    cdp_port: Annotated[int, BeforeValidator(_reject_bool_as_number), Field(ge=1024, le=65535)] | None = None


class SessionImportCookiesArgs(_StrictModel):
    cookies_json: str = Field(min_length=2, max_length=500_000)
    default_domain: str = Field(default="", max_length=120)


class SessionAddChannelArgs(_StrictModel):
    name: str | None = Field(default=None, max_length=120)
    channel_type: str = Field(default="wecom", min_length=1, max_length=40)
    credential: str = Field(min_length=1, max_length=600)
    notify_on_drop: SafeBool = True
    notify_on_bug_deal: SafeBool = True
    notify_on_verification: SafeBool = True
