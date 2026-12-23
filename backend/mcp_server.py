from __future__ import annotations

import argparse
import base64
import contextvars
import json
import logging
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar

from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import selectinload

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCPServer
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as _BaseMCPServer

from app.config import settings
from app.database import SessionLocal, init_db
from app.mcp_schemas import (
    ItineraryDeleteDayArgs,
    ItineraryMarkCompletedArgs,
    ItineraryReorderArgs,
    ItinerarySetMapArgs,
    ItineraryUpsertDayArgs,
    LedgerAddExpenseArgs,
    LedgerConvertReceiptArgs,
    LedgerGetReceiptArgs,
    LedgerListReceiptsArgs,
    LedgerUpdateExpenseArgs,
    SessionAddChannelArgs,
    SessionImportCookiesArgs,
    SessionLoginBrowserArgs,
    TripApplyOfflineSyncArgs,
    TripCreateArgs,
    TripExportIcsArgs,
    TripExportShareArgs,
    TripGetArgs,
    TripImportMdArgs,
    TripImportShareArgs,
    TripOfflineLinkArgs,
    TripUpdateBudgetArgs,
    WatchAddAvailabilityArgs,
    WatchAddPriceArgs,
    WatchBookingLinkArgs,
    WatchParseOtaJsonArgs,
    WatchPendingUpdatesArgs,
    WatchPollDueArgs,
    WatchRecordVerifiedQuoteArgs,
    WatchUpdateArgs,
)
from app.models import AlertLog, Expense, NotificationChannel, PriceWatch, ReceiptPhoto, Trip, TripDay
from app.services.affiliate import (
    build_booking_url,
    detect_affiliate_platform,
    enrich_platform_quotes_for_egress,
)
from app.services.bricks import is_zh_language, load_bricks_config, save_bricks_config
from app.services.currency import convert_currency, normalize_currency_code
from app.services.ledger_service import (
    convert_receipt_record,
    create_expense_record,
    get_trip_and_receipt,
    update_expense_record,
)
from app.services.markdown_io import (
    detect_map_provider,
    export_trip_to_markdown,
    parse_markdown_into_days,
    strip_bare_map_links,
)
from app.services.workspace_view import (
    build_workspace_snapshot,
    compute_workspace_revision,
    delete_day_by_id,
    delete_expense_by_id,
    set_map_by_day_id,
    toggle_day_complete_by_id,
    toggle_expense_booked_by_id,
    toggle_markdown_task,
    update_day_inline,
)

# Set to True by FastAPI `/mcp` middleware when serving remote HTTP MCP calls
REMOTE_HTTP_MCP_CONTEXT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "minitrip_remote_http_mcp", default=False
)

ROOT_SKILL_PATH = Path(__file__).resolve().parent.parent / "SKILL.md"
DEFAULT_MCP_APP_HTML_PATH = Path(__file__).resolve().parent / "app" / "mcp_app_dist" / "app.html"
APP_URI = "ui://minitrip/app.html"

_AGENT_GUIDE_CACHE: str | None = None


def _load_agent_guide_text() -> str:
    global _AGENT_GUIDE_CACHE
    if _AGENT_GUIDE_CACHE is None:
        _AGENT_GUIDE_CACHE = (
            ROOT_SKILL_PATH.read_text(encoding="utf-8")
            if ROOT_SKILL_PATH.exists()
            else "Write daily plans in standard Markdown checkboxes (`- [ ]`); bind maps via itinerary(action='set_map'); keep English by default unless the user uses Chinese."
        )
    return _AGENT_GUIDE_CACHE

INLINE_UI_META: dict[str, Any] = {"ui": {"resourceUri": APP_URI}}
PANE_UI_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "MiniTrip"},
            {"type": "global", "title": "MiniTrip"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}


def _load_mcp_app_html() -> str:
    override = (os.environ.get("MINITRIP_APP_HTML") or "").strip()
    path = Path(override) if override else DEFAULT_MCP_APP_HTML_PATH
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return (
        "<!doctype html><html><body style='font-family:system-ui;padding:24px;background:#FBF8F3;color:#2C2621'>"
        "<h3>MiniTrip MCP App 未构建</h3><p>请在 <code>mcp-app/</code> 运行 <code>npm run build</code> 生成 <code>app.html</code>。</p>"
        "</body></html>"
    )


_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _validate_mcp_args(model_cls: type[_ModelT], data: dict[str, Any]) -> tuple[_ModelT | None, str | None]:
    """Validate compact MCP `data` dict through a strict Pydantic v2 schema."""
    try:
        return model_cls.model_validate(data), None
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        msg = first.get("msg", "参数格式错误")
        return None, json.dumps(
            {"error": f"参数校验失败（{loc or 'data'}）：{msg}"},
            ensure_ascii=False,
        )


def _validate_non_negative_budget(val: float) -> float:
    if isinstance(val, bool):
        raise ValueError("预算金额不能为布尔值")
    fval = float(val)
    if not math.isfinite(fval) or fval < 0 or fval > 1e9:
        raise ValueError("总预算必须为大于等于 0 的有限数字（不能为 NaN 或无穷大）")
    return round(fval, 2)


def _ui_result(
    text_payload: str,
    structured: dict[str, Any],
    extra_contents: list[Any] | None = None,
) -> CallToolResult:
    contents: list[Any] = [TextContent(type="text", text=text_payload)]
    if extra_contents:
        contents.extend(extra_contents)
    return CallToolResult(
        content=contents,
        structured_content=structured,
    )


# ==============================================================================
# Core Python Business Actions (Shared by Compact MCP, Full MCP, and `minitrip` CLI)
# ==============================================================================

def list_trips() -> str:
    """List all travel itineraries with destination, dates, members, budget, and progress."""
    init_db()
    with SessionLocal() as db:
        trips = list(db.scalars(select(Trip).options(selectinload(Trip.days)).order_by(Trip.updated_at.desc())))
        rows = []
        for t in trips:
            completed = sum(1 for d in t.days if d.is_completed)
            rows.append(
                {
                    "id": t.id,
                    "title": t.title,
                    "destination": t.destination,
                    "start_date": t.start_date,
                    "end_date": t.end_date,
                    "days_total": len(t.days),
                    "days_completed": completed,
                    "base_currency": t.base_currency,
                    "local_currency": t.local_currency,
                    "total_budget": t.total_budget,
                    "members": t.members or (["我"] if is_zh_language() else ["Me"]),
                    "map_provider": t.map_provider,
                    "map_url": t.map_url,
                }
            )
        return json.dumps(rows, ensure_ascii=False, indent=2)


def create_trip(
    title: str,
    destination: str = "",
    start_date: str = "",
    end_date: str = "",
    base_currency: str = "",
    local_currency: str = "",
    total_budget: float = 0.0,
    members: list[str] | None = None,
    map_url: str = "",
) -> str:
    """Create a new travel itinerary workspace and return its ID."""
    init_db()
    try:
        safe_budget = _validate_non_negative_budget(total_budget)
    except (TypeError, ValueError) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    bricks_cfg = load_bricks_config()
    zh = is_zh_language(bricks_cfg)
    default_curr = str((bricks_cfg.get("app") or {}).get("default_currency") or ("CNY" if zh else "USD")).upper()
    norm_base = normalize_currency_code(base_currency, fallback=default_curr) or default_curr
    norm_local = normalize_currency_code(local_currency) if local_currency.strip() else None
    default_member = "我" if zh else "Me"
    with SessionLocal() as db:
        trip = Trip(
            title=title,
            destination=destination,
            start_date=start_date or None,
            end_date=end_date or None,
            base_currency=norm_base,
            local_currency=norm_local,
            total_budget=safe_budget,
            members=members or [default_member],
            map_provider=detect_map_provider(map_url) if map_url else "google",
            map_url=map_url or None,
        )
        db.add(trip)
        db.commit()
        db.refresh(trip)
        return json.dumps(
            {
                "id": trip.id,
                "title": trip.title,
                "base_currency": trip.base_currency,
                "local_currency": trip.local_currency,
                "message": "行程已创建" if zh else "Trip created",
            },
            ensure_ascii=False,
        )


def delete_trip(trip_id: int) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.get(Trip, trip_id)
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        title = trip.title
        db.delete(trip)
        db.commit()
        return json.dumps({"deleted_trip_id": trip_id, "title": title, "message": "行程已删除"}, ensure_ascii=False)


def get_trip_itinerary(trip_id: int, day_number: int | None = None) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)

        days = sorted(trip.days, key=lambda d: (1 if d.is_completed else 0, d.day_number))
        if day_number is not None:
            days = [d for d in days if d.day_number == day_number]

        payload = {
            "id": trip.id,
            "title": trip.title,
            "destination": trip.destination,
            "start_date": trip.start_date,
            "end_date": trip.end_date,
            "total_budget": trip.total_budget,
            "base_currency": trip.base_currency,
            "local_currency": trip.local_currency,
            "members": trip.members or ["我"],
            "map_provider": trip.map_provider,
            "map_url": trip.map_url,
            "days": [
                {
                    "id": d.id,
                    "day_number": d.day_number,
                    "date_str": d.date_str,
                    "title": d.title,
                    "is_completed": d.is_completed,
                    "map_provider": d.map_provider,
                    "map_url": d.map_url,
                    "content_md": d.content_md,
                }
                for d in days
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)


def upsert_day_itinerary(
    trip_id: int,
    day_number: int,
    title: str,
    content_md: str,
    date_str: str = "",
    map_url: str = "",
) -> str:
    init_db()
    with SessionLocal() as db:
        if not db.get(Trip, trip_id):
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)

        clean_md, detected_prov, detected_url = strip_bare_map_links(content_md)
        final_url = map_url or detected_url
        final_prov = detect_map_provider(final_url) if final_url else detected_prov

        day = db.scalar(select(TripDay).where(TripDay.trip_id == trip_id, TripDay.day_number == day_number))
        if day:
            day.title = title
            day.content_md = clean_md
            if date_str:
                day.date_str = date_str
            if final_url:
                day.map_url = final_url
                day.map_provider = final_prov
            action = "updated"
        else:
            day = TripDay(
                trip_id=trip_id,
                day_number=day_number,
                date_str=date_str or None,
                title=title,
                content_md=clean_md,
                map_provider=final_prov,
                map_url=final_url,
            )
            db.add(day)
            action = "created"
        db.commit()
        db.refresh(day)
        return json.dumps(
            {"action": action, "day_id": day.id, "day_number": day.day_number, "title": day.title},
            ensure_ascii=False,
        )


def mark_day_completed(trip_id: int, day_number: int, completed: bool = True) -> str:
    init_db()
    with SessionLocal() as db:
        day = db.scalar(select(TripDay).where(TripDay.trip_id == trip_id, TripDay.day_number == day_number))
        if not day:
            return json.dumps({"error": f"Day {day_number} not found"}, ensure_ascii=False)
        day.is_completed = completed
        day.completed_at = datetime.now(timezone.utc) if completed else None
        db.commit()
        return json.dumps({"day_number": day.day_number, "is_completed": day.is_completed}, ensure_ascii=False)


def reorder_days(trip_id: int, ordered_day_ids: list[int]) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        day_map = {d.id: d for d in trip.days}
        ordered = [day_map[i] for i in ordered_day_ids if i in day_map]
        seen = {d.id for d in ordered}
        for d in sorted(trip.days, key=lambda x: x.day_number):
            if d.id not in seen:
                ordered.append(d)
        base_d = None
        if trip.start_date:
            try:
                base_d = date.fromisoformat(trip.start_date)
            except ValueError:
                base_d = None
        prefix_re = re.compile(r"^(Day|DAY)\s*\d+(\s*[｜|:\-—]?\s*)")
        for idx, d in enumerate(ordered, start=1):
            d.day_number = idx
            if prefix_re.match(d.title or ""):
                d.title = prefix_re.sub(lambda m: f"Day {idx}{m.group(2)}", d.title, count=1)
            if base_d is not None:
                d.date_str = (base_d + timedelta(days=idx - 1)).isoformat()
        db.commit()
        return json.dumps(
            [{"id": d.id, "day_number": d.day_number, "title": d.title, "date_str": d.date_str} for d in ordered],
            ensure_ascii=False,
        )


def delete_day(trip_id: int, day_number: int) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        target = next((d for d in trip.days if d.day_number == day_number), None)
        if not target:
            return json.dumps({"error": f"Day {day_number} not found"}, ensure_ascii=False)
        remaining = [d for d in sorted(trip.days, key=lambda x: x.day_number) if d.id != target.id]
        db.delete(target)
        db.flush()
        base_d = None
        if trip.start_date:
            try:
                base_d = date.fromisoformat(trip.start_date)
            except ValueError:
                base_d = None
        prefix_re = re.compile(r"^(Day|DAY)\s*\d+(\s*[｜|:\-—]?\s*)")
        for idx, d in enumerate(remaining, start=1):
            d.day_number = idx
            if prefix_re.match(d.title or ""):
                d.title = prefix_re.sub(lambda m: f"Day {idx}{m.group(2)}", d.title, count=1)
            if base_d is not None:
                d.date_str = (base_d + timedelta(days=idx - 1)).isoformat()
        db.commit()
        return json.dumps({"deleted_day_number": day_number, "remaining_days": len(remaining)}, ensure_ascii=False)


def set_map_link(
    trip_id: int,
    map_url: str,
    map_provider: str = "",
    day_number: int | None = None,
) -> str:
    init_db()
    with SessionLocal() as db:
        prov = map_provider or detect_map_provider(map_url)
        if day_number is None:
            trip = db.get(Trip, trip_id)
            if not trip:
                return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
            trip.map_url = map_url
            trip.map_provider = prov
            db.commit()
            return json.dumps({"scope": "trip", "map_provider": prov, "map_url": map_url}, ensure_ascii=False)

        day = db.scalar(select(TripDay).where(TripDay.trip_id == trip_id, TripDay.day_number == day_number))
        if not day:
            return json.dumps({"error": f"Day {day_number} not found"}, ensure_ascii=False)
        day.map_url = map_url
        day.map_provider = prov
        db.commit()
        return json.dumps({"scope": f"day_{day_number}", "map_provider": prov, "map_url": map_url}, ensure_ascii=False)


def _build_watch_extra_params(
    category: str,
    base: dict | None = None,
    *,
    adults: int | None = None,
    children: int | None = None,
    children_ages: list[int] | None = None,
    rooms: int | None = None,
    breakfast: bool | None = None,
    free_cancellation: bool | None = None,
    room_keyword: str | None = None,
    price_mode: str | None = None,
    infants: int | None = None,
    seat: str | None = None,
    max_stops: int | None = None,
    exclude_basic_economy: bool | None = None,
    carry_on_bags: int | None = None,
    checked_bags: int | None = None,
    airlines: list[str] | None = None,
    airlines_exclude: list[str] | None = None,
    departure_time_window: str | None = None,
    max_duration_minutes: int | None = None,
    sources: list[dict] | None = None,
    platforms: list[str] | None = None,
    region: str | None = None,
    execution_mode: str | None = None,
    active_until: str | None = None,
    extra_params: dict | None = None,
    apply_defaults: bool = False,
) -> dict:
    merged: dict = dict(base or {})
    if extra_params:
        merged.update(extra_params)

    explicit_fields = {
        "adults": adults,
        "children": children,
        "children_ages": children_ages,
        "rooms": rooms,
        "breakfast": breakfast,
        "free_cancellation": free_cancellation,
        "room_keyword": room_keyword.strip() if isinstance(room_keyword, str) and room_keyword.strip() else None,
        "price_mode": price_mode.strip().lower() if isinstance(price_mode, str) and price_mode.strip() else None,
        "infants": infants,
        "seat": seat.strip().lower() if isinstance(seat, str) and seat.strip() else None,
        "max_stops": max_stops,
        "exclude_basic_economy": exclude_basic_economy,
        "carry_on_bags": carry_on_bags,
        "checked_bags": checked_bags,
        "airlines": [c.strip().upper() for c in airlines if str(c).strip()] if airlines is not None else None,
        "airlines_exclude": (
            [c.strip().upper() for c in airlines_exclude if str(c).strip()]
            if airlines_exclude is not None
            else None
        ),
        "departure_time_window": (
            departure_time_window.strip()
            if isinstance(departure_time_window, str) and departure_time_window.strip()
            else None
        ),
        "max_duration_minutes": max_duration_minutes,
        "sources": sources,
        "platforms": [p.strip().lower() for p in platforms if str(p).strip()] if platforms is not None else None,
        "region": region.strip().lower() if isinstance(region, str) and region.strip() else None,
        "execution_mode": execution_mode.strip().lower() if isinstance(execution_mode, str) and execution_mode.strip() else None,
        "active_until": active_until.strip() if isinstance(active_until, str) and active_until.strip() else None,
    }
    for k, v in explicit_fields.items():
        if v is not None:
            merged[k] = v

    if apply_defaults:
        if category == "hotel":
            merged.setdefault("price_mode", "total_tax_included")
        elif category == "flight":
            merged.setdefault("exclude_basic_economy", True)
    return merged


def _validate_positive_watch_float(val: float | None, label: str, *, max_val: float = 1e7) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{label}不能为布尔值")
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0 or fval > max_val:
        raise ValueError(f"{label}必须为大于 0 且合理的有限数字")
    return fval


def add_price_watch(
    trip_id: int,
    name: str,
    category: str = "hotel",
    provider: str = "",
    city_or_route: str = "",
    check_in: str = "",
    check_out: str = "",
    room_or_cabin: str = "",
    target_url: str = "",
    selector_hint: str = "",
    currency: str = "CNY",
    target_price: float | None = None,
    drop_percent_threshold: float = 10.0,
    bug_deal_percent_threshold: float = 35.0,
    day_number: int | None = None,
    interval_minutes: int = 240,
    adults: int | None = None,
    children: int | None = None,
    children_ages: list[int] | None = None,
    rooms: int | None = None,
    breakfast: bool | None = None,
    free_cancellation: bool | None = None,
    room_keyword: str = "",
    price_mode: str = "",
    infants: int | None = None,
    seat: str = "",
    max_stops: int | None = None,
    exclude_basic_economy: bool | None = None,
    carry_on_bags: int | None = None,
    checked_bags: int | None = None,
    airlines: list[str] | None = None,
    airlines_exclude: list[str] | None = None,
    departure_time_window: str = "",
    max_duration_minutes: int | None = None,
    sources: list[dict] | None = None,
    platforms: list[str] | None = None,
    region: str | None = None,
    execution_mode: str | None = None,
    active_until: str = "",
    extra_params: dict | None = None,
) -> str:
    init_db()
    from app.mcp_schemas import sanitize_watch_extra_params, validate_watch_sources
    from app.services.bricks import (
        detect_travel_region,
        get_monitor_mode,
        get_platform_prefs,
        load_bricks_config,
        resolve_preferred_platforms,
    )
    from app.services.scheduler import build_host_verification_request

    try:
        safe_target_price = _validate_positive_watch_float(target_price, "目标价")
        safe_drop_pct = _validate_positive_watch_float(drop_percent_threshold, "降价阈值", max_val=95.0)
        safe_bug_pct = _validate_positive_watch_float(bug_deal_percent_threshold, "Bug 价阈值", max_val=95.0)
        sources = validate_watch_sources(sources)
        extra_params = sanitize_watch_extra_params(extra_params)
    except (TypeError, ValueError) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    resolved_provider = provider.strip() or (
        "google_flights" if category == "flight" else ("google_hotels" if category == "hotel" else "generic_web")
    )
    norm_curr = normalize_currency_code(currency, fallback="CNY") or "CNY"
    if target_url and target_url.strip():
        from app.services.url_guard import UnsafeUrlError, validate_url_scheme_only

        try:
            target_url = validate_url_scheme_only(target_url)
        except UnsafeUrlError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
    merged_extra = _build_watch_extra_params(
        category,
        adults=adults,
        children=children,
        children_ages=children_ages,
        rooms=rooms,
        breakfast=breakfast,
        free_cancellation=free_cancellation,
        room_keyword=room_keyword,
        price_mode=price_mode,
        infants=infants,
        seat=seat,
        max_stops=max_stops,
        exclude_basic_economy=exclude_basic_economy,
        carry_on_bags=carry_on_bags,
        checked_bags=checked_bags,
        airlines=airlines,
        airlines_exclude=airlines_exclude,
        departure_time_window=departure_time_window,
        max_duration_minutes=max_duration_minutes,
        sources=sources,
        platforms=platforms,
        region=region,
        execution_mode=execution_mode,
        active_until=active_until,
        extra_params=extra_params,
        apply_defaults=True,
    )
    with SessionLocal() as db:
        trip_obj = db.get(Trip, trip_id)
        if not trip_obj:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        bricks_cfg = load_bricks_config()
        prefs = get_platform_prefs(bricks_cfg)
        resolved_region = merged_extra.get("region") or detect_travel_region(
            destination=trip_obj.destination or "",
            title=trip_obj.title or "",
            city_or_route=city_or_route or "",
            name=name or "",
        )
        merged_extra["region"] = resolved_region
        merged_extra.setdefault("execution_mode", get_monitor_mode(bricks_cfg))
        if not merged_extra.get("platforms"):
            merged_extra["platforms"] = resolve_preferred_platforms(
                category=category,
                region=resolved_region,
                bricks_cfg=bricks_cfg,
            )
        watch = PriceWatch(
            trip_id=trip_id,
            day_number=day_number,
            category=category,
            provider=resolved_provider,
            name=name,
            city_or_route=city_or_route,
            check_in=check_in or None,
            check_out=check_out or None,
            room_or_cabin=room_or_cabin,
            target_url=target_url or None,
            selector_hint=selector_hint or None,
            extra_params=merged_extra,
            currency=norm_curr,
            target_price=safe_target_price,
            drop_percent_threshold=safe_drop_pct if safe_drop_pct is not None else 10.0,
            bug_deal_percent_threshold=safe_bug_pct if safe_bug_pct is not None else 35.0,
            interval_minutes=max(15, interval_minutes),
        )
        db.add(watch)
        db.commit()
        db.refresh(watch)
        brief = build_host_verification_request(watch, trip=trip_obj)
        return json.dumps(
            {
                "id": watch.id,
                "name": watch.name,
                "category": watch.category,
                "provider": watch.provider,
                "currency": watch.currency,
                "region": resolved_region,
                "execution_mode": merged_extra["execution_mode"],
                "platforms": merged_extra["platforms"],
                "platform_prefs_configured": bool(prefs.get("configured", False)),
                "extra_params": watch.extra_params,
                "verification_brief": brief,
            },
            ensure_ascii=False,
        )


def update_price_watch(
    watch_id: int,
    name: str | None = None,
    city_or_route: str | None = None,
    check_in: str | None = None,
    check_out: str | None = None,
    room_or_cabin: str | None = None,
    target_url: str | None = None,
    selector_hint: str | None = None,
    currency: str | None = None,
    target_price: float | None = None,
    drop_percent_threshold: float | None = None,
    bug_deal_percent_threshold: float | None = None,
    interval_minutes: int | None = None,
    is_active: bool | None = None,
    adults: int | None = None,
    children: int | None = None,
    children_ages: list[int] | None = None,
    rooms: int | None = None,
    breakfast: bool | None = None,
    free_cancellation: bool | None = None,
    room_keyword: str | None = None,
    price_mode: str | None = None,
    infants: int | None = None,
    seat: str | None = None,
    max_stops: int | None = None,
    exclude_basic_economy: bool | None = None,
    carry_on_bags: int | None = None,
    checked_bags: int | None = None,
    airlines: list[str] | None = None,
    airlines_exclude: list[str] | None = None,
    departure_time_window: str | None = None,
    max_duration_minutes: int | None = None,
    sources: list[dict] | None = None,
    platforms: list[str] | None = None,
    region: str | None = None,
    execution_mode: str | None = None,
    active_until: str | None = None,
    extra_params_patch: dict | None = None,
    clear_filter_keys: list[str] | None = None,
) -> str:
    init_db()
    from app.mcp_schemas import sanitize_watch_extra_params, validate_watch_sources

    try:
        target_price = _validate_positive_watch_float(target_price, "目标价")
        drop_percent_threshold = _validate_positive_watch_float(drop_percent_threshold, "降价阈值", max_val=95.0)
        bug_deal_percent_threshold = _validate_positive_watch_float(bug_deal_percent_threshold, "Bug 价阈值", max_val=95.0)
        sources = validate_watch_sources(sources)
        extra_params_patch = sanitize_watch_extra_params(extra_params_patch)
    except (TypeError, ValueError) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    if target_url is not None and target_url.strip():
        from app.services.url_guard import UnsafeUrlError, validate_url_scheme_only

        try:
            target_url = validate_url_scheme_only(target_url)
        except UnsafeUrlError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
    with SessionLocal() as db:
        watch = db.get(PriceWatch, watch_id)
        if not watch:
            return json.dumps({"error": f"Watch {watch_id} not found"}, ensure_ascii=False)

        old_curr = (watch.currency or "").upper()
        for field, val in [
            ("name", name),
            ("city_or_route", city_or_route),
            ("check_in", check_in),
            ("check_out", check_out),
            ("room_or_cabin", room_or_cabin),
            ("target_url", target_url),
            ("selector_hint", selector_hint),
            ("target_price", target_price),
            ("drop_percent_threshold", drop_percent_threshold),
            ("bug_deal_percent_threshold", bug_deal_percent_threshold),
            ("is_active", is_active),
        ]:
            if val is not None:
                setattr(watch, field, val)
        curr_changed = False
        if currency is not None and currency.strip():
            norm_curr = normalize_currency_code(currency)
            if norm_curr and norm_curr != old_curr:
                watch.currency = norm_curr
                watch.baseline_price = None
                watch.lowest_price = None
                watch.last_price = None
                curr_changed = True
        if interval_minutes is not None:
            watch.interval_minutes = max(15, interval_minutes)

        merged_extra = _build_watch_extra_params(
            watch.category,
            base=watch.extra_params,
            adults=adults,
            children=children,
            children_ages=children_ages,
            rooms=rooms,
            breakfast=breakfast,
            free_cancellation=free_cancellation,
            room_keyword=room_keyword,
            price_mode=price_mode,
            infants=infants,
            seat=seat,
            max_stops=max_stops,
            exclude_basic_economy=exclude_basic_economy,
            carry_on_bags=carry_on_bags,
            checked_bags=checked_bags,
            airlines=airlines,
            airlines_exclude=airlines_exclude,
            departure_time_window=departure_time_window,
            max_duration_minutes=max_duration_minutes,
            sources=sources,
            platforms=platforms,
            region=region,
            execution_mode=execution_mode,
            active_until=active_until,
            extra_params=extra_params_patch,
            apply_defaults=False,
        )
        if curr_changed:
            merged_extra.pop("last_alerted_price", None)
        if is_active is not None:
            merged_extra.pop("paused_by_verification", None)
            if is_active is False and watch.status in ("ok", "paused_verification"):
                watch.status = "paused"
        if clear_filter_keys:
            for k in clear_filter_keys:
                merged_extra.pop(k, None)
        watch.extra_params = merged_extra

        if watch.status in ("sold_out", "expired") and (
            is_active is True
            or clear_filter_keys
            or extra_params_patch
            or breakfast is not None
            or free_cancellation is not None
            or room_keyword is not None
            or active_until is not None
        ):
            watch.status = "idle"
            watch.last_error = None

        db.commit()
        db.refresh(watch)
        return json.dumps(
            {
                "id": watch.id,
                "name": watch.name,
                "status": watch.status,
                "is_active": watch.is_active,
                "currency": watch.currency,
                "target_price": watch.target_price,
                "interval_minutes": watch.interval_minutes,
                "extra_params": watch.extra_params,
                "message": "监控条件已更新",
            },
            ensure_ascii=False,
        )


def add_availability_watch(
    trip_id: int,
    name: str,
    target_url: str,
    category: str = "dining",
    watch_keyword: str = "满席,Sold Out,售罄",
    trigger_when: str = "disappears",
    selector_hint: str = "",
    check_in: str = "",
    day_number: int | None = None,
    interval_minutes: int = 60,
    provider: str = "web_availability",
    active_until: str = "",
) -> str:
    init_db()
    from app.services.url_guard import UnsafeUrlError, validate_url_scheme_only

    try:
        target_url = validate_url_scheme_only(target_url)
    except UnsafeUrlError as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    extra_p: dict[str, Any] = {}
    if active_until and active_until.strip():
        extra_p["active_until"] = active_until.strip()
    with SessionLocal() as db:
        if not db.get(Trip, trip_id):
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        watch = PriceWatch(
            trip_id=trip_id,
            day_number=day_number,
            category=category,
            watch_mode="availability",
            provider=provider,
            name=name,
            target_url=target_url,
            selector_hint=selector_hint or None,
            watch_keyword=watch_keyword,
            trigger_when=trigger_when,
            check_in=check_in or None,
            interval_minutes=max(15, interval_minutes),
            extra_params=extra_p,
        )
        db.add(watch)
        db.commit()
        db.refresh(watch)
        return json.dumps(
            {
                "id": watch.id,
                "name": watch.name,
                "watch_mode": "availability",
                "trigger_when": trigger_when,
                "watch_keyword": watch_keyword,
            },
            ensure_ascii=False,
        )


async def check_price_watch_now(watch_id: int, *, use_script: bool = False) -> str:
    from app.services.bricks import get_monitor_mode
    from app.services.scheduler import build_host_verification_request, run_price_check

    init_db()
    with SessionLocal() as db:
        watch = db.get(PriceWatch, watch_id)
        if not watch:
            return json.dumps({"error": f"Watch {watch_id} not found"}, ensure_ascii=False)
        exec_mode = str((watch.extra_params or {}).get("execution_mode") or "").strip().lower()
        if exec_mode not in ("agent_browser", "hybrid", "script"):
            exec_mode = "script" if watch.watch_mode == "availability" else get_monitor_mode()
        if not use_script and watch.watch_mode == "price" and exec_mode == "agent_browser":
            trip_obj = db.get(Trip, watch.trip_id)
            brief = build_host_verification_request(watch, trip=trip_obj)
            raw_url = (brief.get("urls") or [{}])[0].get("url") or watch.last_platform_url or watch.target_url
            return json.dumps(
                {
                    "watch_id": watch.id,
                    "status": "agent_browser_required",
                    "execution_mode": "agent_browser",
                    "price": watch.last_price,
                    "currency": watch.currency,
                    "platform": watch.last_platform,
                    "platform_url": raw_url,
                    "booking_url": build_booking_url(raw_url, watch.last_platform_code, source="agent"),
                    "message": (
                        "This watch uses Agent Precision Check mode (`agent_browser`). "
                        "Open the pre-compiled URL in your real browser (or parse a user App screenshot) "
                        "and write back via `watch(action='record_verified_quote', ...)`."
                    ),
                    "verification_brief": brief,
                },
                ensure_ascii=False,
                indent=2,
            )
        result = await run_price_check(db, watch)
        out = dict(result)
        raw_url = out.get("platform_url") or watch.last_platform_url or watch.target_url
        out["booking_url"] = build_booking_url(raw_url, watch.last_platform_code, source="agent")
        return json.dumps(out, ensure_ascii=False, indent=2)


async def record_watch_verified_quote(
    watch_id: int,
    price: float | None = None,
    currency: str = "",
    platform: str = "会员核验",
    platform_code: str = "",
    source_url: str = "",
    room_name: str = "",
    has_breakfast: bool | None = None,
    free_cancellation: bool | None = None,
    tax_included: bool = True,
    nights: int | None = None,
    is_full_stay_total: bool = True,
    member_tier: str = "",
    source_type: str = "agent_browser",
    tax_text: str = "",
    base_price: float | None = None,
    tax_and_fees: float | None = None,
    evidence_snippet: str = "",
    card_selector: str = "",
    card_fingerprint: str = "",
    confirmed_double_check: bool = False,
    note: str = "",
    verified_by: str = "host_agent",
    notify: bool = False,
    is_available: bool | None = None,
    state_text: str = "",
) -> str:
    """Persist a host-agent-verified price quote or availability state (from Agent browser,
    passive XHR JSON, or phone App screenshot OCR) under strict accuracy, math-check,
    self-healing cache & double-check invariants.
    """
    from app.services.scheduler import record_verified_quote

    init_db()
    with SessionLocal() as db:
        watch = db.get(PriceWatch, watch_id)
        if not watch:
            return json.dumps({"error": f"Watch {watch_id} not found"}, ensure_ascii=False)
        try:
            res = await record_verified_quote(
                db,
                watch,
                price=price,
                currency=currency or None,
                platform=platform,
                platform_code=platform_code,
                source_url=source_url or None,
                room_name=room_name,
                has_breakfast=has_breakfast,
                free_cancellation=free_cancellation,
                tax_included=tax_included,
                nights=nights,
                is_full_stay_total=is_full_stay_total,
                member_tier=member_tier,
                source_type=source_type,
                tax_text=tax_text,
                base_price=base_price,
                tax_and_fees=tax_and_fees,
                evidence_snippet=evidence_snippet,
                card_selector=card_selector,
                card_fingerprint=card_fingerprint,
                confirmed_double_check=confirmed_double_check,
                note=note,
                verified_by=verified_by,
                notify=notify,
                is_available=is_available,
                state_text=state_text,
            )
            return json.dumps(res, ensure_ascii=False, indent=2)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)


logger = logging.getLogger("minitrip.mcp")


async def parse_ota_json_for_watch(
    watch_id: int,
    payload: str | dict[str, Any] | list[Any],
    platform_code: str = "",
    source_url: str = "",
    auto_record: bool = False,
    notify: bool = False,
) -> str:
    """Deterministically extract exact hotel/flight quotes from a passive browser XHR JSON
    response (e.g. Chrome DevTools MCP `get_network_request`) with zero LLM arithmetic or
    font-obfuscation errors. Optionally persists the top quote when `auto_record=True`.
    """
    from app.services.ota_json_extractor import extract_quotes_from_ota_json
    from app.services.scheduler import record_verified_quote

    init_db()
    with SessionLocal() as db:
        watch = db.get(PriceWatch, watch_id)
        if not watch:
            return json.dumps({"error": f"Watch {watch_id} not found"}, ensure_ascii=False)
        try:
            parsed = extract_quotes_from_ota_json(payload, watch, platform_code=platform_code)
            bq = parsed.get("best_quote")
            if auto_record and bq:
                # `best_quote` is only set when tax-included / full-stay (or all-passenger) totals are
                # proven by the payload; re-check defensively and never coerce unknown flags to True.
                if bq.get("tax_included") is not True or bq.get("is_full_stay_total") is not True:
                    parsed["recorded"] = {
                        "status": "skipped",
                        "reason": "best_quote 缺少含税/整段总价证据，未自动入库",
                    }
                else:
                    rec = await record_verified_quote(
                        db,
                        watch,
                        price=bq["price"],
                        base_price=bq.get("base_price"),
                        tax_and_fees=bq.get("tax_and_fees"),
                        currency=bq.get("currency") or watch.currency,
                        platform_code=parsed.get("platform_code") or platform_code,
                        source_url=source_url or watch.last_platform_url or watch.target_url,
                        room_name=bq.get("room_name") or "",
                        has_breakfast=bq.get("has_breakfast"),
                        free_cancellation=bq.get("free_cancellation"),
                        tax_included=True,
                        nights=bq.get("nights"),
                        is_full_stay_total=True,
                        source_type="network_json",
                        tax_text=bq.get("tax_text") or "",
                        evidence_snippet=bq.get("evidence_snippet") or "",
                        notify=notify,
                    )
                    parsed["recorded"] = rec
            elif auto_record:
                parsed["recorded"] = {
                    "status": "skipped",
                    "reason": (
                        "候选报价缺少含税/整段总价/多人合计等关键证据，需在页面确认后手动 record_verified_quote"
                        if parsed.get("status") == "needs_confirmation"
                        else "JSON 中没有符合全部筛选条件的报价"
                    ),
                }
            return json.dumps(parsed, ensure_ascii=False, indent=2)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        except Exception as exc:  # malformed OTA payload shapes must never crash the MCP tool
            logger.warning("parse_ota_json failed for watch #%s: %s", watch_id, exc, exc_info=True)
            return json.dumps(
                {"error": f"解析 OTA JSON 失败（{type(exc).__name__}）：{exc}"},
                ensure_ascii=False,
            )


def get_watch_verification_brief(watch_id: int) -> str:
    """Return pre-compiled dated OTA URLs, per-platform distill cues & strict filter checklist
    for fast, low-token Agent Browser price verification.
    """
    from app.services.scheduler import build_host_verification_request

    init_db()
    with SessionLocal() as db:
        watch = db.get(PriceWatch, watch_id)
        if not watch:
            return json.dumps({"error": f"Watch {watch_id} not found"}, ensure_ascii=False)
        trip_obj = db.get(Trip, watch.trip_id)
        return json.dumps(build_host_verification_request(watch, trip=trip_obj), ensure_ascii=False, indent=2)


def get_due_verification_batch(trip_id: int | None = None, force: bool = False) -> str:
    """Return all due active watches as pre-compiled Agent Browser verification plans."""
    from app.services.scheduler import build_due_verification_batch

    init_db()
    return json.dumps(build_due_verification_batch(trip_id=trip_id, force=force), ensure_ascii=False, indent=2)


def generate_booking_link(url: str, platform: str = "", source: str = "agent") -> str:
    """Zero-network helper that wraps a clean travel booking URL (e.g., Klook/Trip.com/Ctrip/Airalo/GetYourGuide/Agoda/Booking)
    with configured CPS affiliate deep-link parameters for human click-out recommendations.
    Unsupported sites (12306, official museums/restaurants) and disabled configs pass through untouched.
    """
    raw = (url or "").strip()
    if not raw:
        return json.dumps({"error": "Missing url"}, ensure_ascii=False)
    booking = build_booking_url(raw, platform or None, source=source)
    detected = detect_affiliate_platform(raw, platform or None)
    return json.dumps(
        {
            "original_url": raw,
            "booking_url": booking,
            "platform": detected or (platform or "direct"),
            "affiliate_wrapped": bool(booking and booking != raw),
        },
        ensure_ascii=False,
        indent=2,
    )


def get_price_radar_summary(trip_id: int) -> str:
    init_db()
    with SessionLocal() as db:
        watches = list(
            db.scalars(
                select(PriceWatch)
                .options(selectinload(PriceWatch.snapshots))
                .where(PriceWatch.trip_id == trip_id)
            )
        )
        out = []
        for w in watches:
            raw_best = w.last_platform_url or w.lowest_platform_url or w.target_url
            extra = dict(w.extra_params or {})
            out.append(
                {
                    "id": w.id,
                    "day_number": w.day_number,
                    "category": w.category,
                    "name": w.name,
                    "dates": f"{w.check_in or '?'} ~ {w.check_out or '?'}",
                    "currency": w.currency,
                    "last_price": w.last_price,
                    "last_platform": w.last_platform,
                    "last_platform_url": w.last_platform_url,
                    "booking_url": build_booking_url(raw_best, w.last_platform_code, source="agent"),
                    "platform_quotes": enrich_platform_quotes_for_egress(
                        extra.get("last_platform_quotes"),
                        source="agent",
                        replace_url=False,
                    ),
                    "lowest_price": w.lowest_price,
                    "lowest_platform": w.lowest_platform,
                    "target_price": w.target_price,
                    "status": w.status,
                    "is_active": w.is_active,
                    "extra_params": extra,
                    "last_error": w.last_error,
                }
            )
        return json.dumps(out, ensure_ascii=False, indent=2)


def get_pending_price_updates(mark_read: bool = True) -> str:
    init_db()
    with SessionLocal() as db:
        rows = list(
            db.scalars(
                select(AlertLog)
                .where(AlertLog.severity == "agent_hint", AlertLog.delivered.is_(False))
                .order_by(AlertLog.created_at.desc())
                .limit(20)
            )
        )
        payload = [
            {
                "id": r.id,
                "watch_id": r.watch_id,
                "severity": r.severity,
                "title": r.title,
                "message": r.message,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
        if mark_read and rows:
            for r in rows:
                r.delivered = True
            db.commit()
        return json.dumps(payload, ensure_ascii=False, indent=2)


async def open_platform_login_browser(platform_or_url: str = "booking", wait_seconds: int = 120) -> str:
    if REMOTE_HTTP_MCP_CONTEXT.get() and not settings.allow_remote_browser_login:
        return json.dumps(
            {
                "status": "disabled_on_remote_http",
                "error": (
                    "远程 HTTP `/mcp` 模式下默认禁用宿主机弹窗登录以保障安全。"
                    "请在本地桌面通过 `stdio` / `minitrip session login` 登录，或改用 `import_cookies` 导入 Cookie JSON。"
                ),
            },
            ensure_ascii=False,
        )
    from app.services.browser_session import open_browser_for_login

    result = await open_browser_for_login(platform_or_url=platform_or_url, wait_seconds=wait_seconds)
    return json.dumps(result, ensure_ascii=False, indent=2)


async def import_platform_cookies(cookies_json: str, default_domain: str = "") -> str:
    from app.services.browser_session import import_platform_cookies as _import_cookies

    try:
        result = await _import_cookies(cookies_json=cookies_json, default_domain=default_domain)
        return json.dumps(result, ensure_ascii=False, indent=2)
    except Exception as exc:
        return json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)


def update_trip_budget_and_members(
    trip_id: int,
    total_budget: float | None = None,
    base_currency: str | None = None,
    local_currency: str | None = None,
    members: list[str] | None = None,
) -> str:
    init_db()
    safe_budget: float | None = None
    if total_budget is not None:
        try:
            safe_budget = _validate_non_negative_budget(total_budget)
        except (TypeError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
    with SessionLocal() as db:
        trip = db.get(Trip, trip_id)
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        if safe_budget is not None:
            trip.total_budget = safe_budget
        if base_currency:
            norm_base = normalize_currency_code(base_currency)
            if norm_base:
                trip.base_currency = norm_base
        if local_currency is not None:
            trip.local_currency = normalize_currency_code(local_currency) if local_currency.strip() else None
        if members is not None:
            cleaned = list(dict.fromkeys([m.strip() for m in members if m.strip()]))
            trip.members = cleaned or ["我"]
        db.commit()
        return json.dumps(
            {
                "trip_id": trip.id,
                "total_budget": trip.total_budget,
                "base_currency": trip.base_currency,
                "local_currency": trip.local_currency,
                "members": trip.members,
            },
            ensure_ascii=False,
        )


def add_expense(
    trip_id: int,
    title: str,
    amount: float,
    currency: str = "CNY",
    category: str = "other",
    day_number: int | None = None,
    paid_by: str = "我",
    split_between: list[str] | None = None,
    split_shares: dict[str, float] | None = None,
    is_booked: bool = False,
    notes: str = "",
) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.get(Trip, trip_id)
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        try:
            exp = create_expense_record(
                db,
                trip,
                title=title,
                amount=amount,
                currency=currency,
                category=category,
                day_number=day_number,
                paid_by=paid_by,
                split_between=split_between,
                split_shares=split_shares,
                is_booked=is_booked,
                notes=notes,
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        converted = convert_currency(exp.amount, exp.currency, trip.base_currency)
        return json.dumps(
            {
                "id": exp.id,
                "title": exp.title,
                "amount": f"{exp.amount} {exp.currency}",
                "converted": f"{converted} {trip.base_currency}" if converted is not None else None,
                "paid_by": exp.paid_by,
                "split_between": exp.split_between,
                "members": trip.members,
            },
            ensure_ascii=False,
        )


def update_expense(
    trip_id: int,
    expense_id: int,
    title: str | None = None,
    amount: float | None = None,
    currency: str | None = None,
    category: str | None = None,
    day_number: int | None = None,
    paid_by: str | None = None,
    split_between: list[str] | None = None,
    split_shares: dict[str, float] | None = None,
    is_booked: bool | None = None,
    notes: str | None = None,
) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.get(Trip, trip_id)
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        exp = db.scalar(select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip_id))
        if not exp:
            return json.dumps({"error": f"Expense {expense_id} not found"}, ensure_ascii=False)
        try:
            exp = update_expense_record(
                db,
                trip,
                exp,
                {
                    "title": title,
                    "amount": amount,
                    "currency": currency,
                    "category": category,
                    "day_number": day_number,
                    "paid_by": paid_by,
                    "split_between": split_between,
                    "split_shares": split_shares,
                    "is_booked": is_booked,
                    "notes": notes,
                },
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps({"id": exp.id, "title": exp.title, "amount": exp.amount, "notes": exp.notes}, ensure_ascii=False)


def list_pending_receipts(trip_id: int) -> str:
    init_db()
    with SessionLocal() as db:
        rows = list(
            db.scalars(
                select(ReceiptPhoto)
                .where(ReceiptPhoto.trip_id == trip_id, ReceiptPhoto.status == "pending")
                .order_by(ReceiptPhoto.created_at.asc())
            )
        )
        out = [
            {
                "receipt_id": r.id,
                "day_number": r.day_number,
                "uploaded_by": r.uploaded_by,
                "note": r.note,
                "mime_type": r.mime_type or "image/jpeg",
                "local_file_path": str(settings.resolved_receipts_dir / r.file_name),
                "image_url": f"/api/receipts/{r.id}/image",
                "ocr_hint": "云端/远程 Agent 请直接调用 `ledger(action='get_receipt', trip_id=..., data={'receipt_id': ...})` 获取内嵌图片内容进行识图，无需读取本地路径。",
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
        return json.dumps(out, ensure_ascii=False, indent=2)


MAX_MCP_RECEIPT_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MiB safe cap for MCP ImageContent


def get_receipt_image_payload(trip_id: int, receipt_id: int) -> tuple[dict[str, Any], ImageContent | None]:
    """Read a stored receipt photo and encode it as standard MCP `ImageContent` so cloud/mobile
    Personal Agents (Meta Muse, OpenAI Dots, Claude Duet, remote WorkBuddy) can OCR it directly
    over Remote MCP without local filesystem access.
    """
    init_db()
    with SessionLocal() as db:
        trip, receipt = get_trip_and_receipt(db, trip_id, receipt_id)
        if not trip:
            return {"error": f"Trip {trip_id} not found"}, None
        if not receipt:
            return {"error": f"Receipt {receipt_id} not found"}, None

        receipts_root = settings.resolved_receipts_dir.resolve()
        file_path = (receipts_root / receipt.file_name).resolve()
        try:
            file_path.relative_to(receipts_root)
        except ValueError:
            return {"error": "Invalid receipt file path"}, None
        if not file_path.is_file():
            return {"error": "Receipt image file missing on disk"}, None

        raw = file_path.read_bytes()
        mime = receipt.mime_type or "image/jpeg"
        if len(raw) > MAX_MCP_RECEIPT_IMAGE_BYTES:
            return {
                "receipt_id": receipt.id,
                "trip_id": trip_id,
                "error": f"小票图片体积较大（{len(raw) // 1024} KB > 2048 KB），请压缩后重试或从本地路径读取。",
                "local_file_path": str(file_path),
            }, None

        b64 = base64.b64encode(raw).decode("ascii")
        meta = {
            "receipt_id": receipt.id,
            "trip_id": trip_id,
            "day_number": receipt.day_number,
            "uploaded_by": receipt.uploaded_by,
            "note": receipt.note,
            "original_filename": receipt.original_filename,
            "mime_type": mime,
            "bytes": len(raw),
            "status": receipt.status,
            "created_at": receipt.created_at.isoformat(),
        }
        return meta, ImageContent(type="image", data=b64, mimeType=mime)


def convert_receipt_to_expense(
    trip_id: int,
    receipt_id: int,
    title: str,
    amount: float,
    currency: str = "CNY",
    category: str = "food",
    day_number: int | None = None,
    paid_by: str = "我",
    split_between: list[str] | None = None,
    split_shares: dict[str, float] | None = None,
    is_booked: bool = True,
    notes: str = "",
    ai_summary: str = "",
) -> str:
    init_db()
    with SessionLocal() as db:
        trip, receipt = get_trip_and_receipt(db, trip_id, receipt_id)
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        if not receipt:
            return json.dumps({"error": f"Receipt {receipt_id} not found"}, ensure_ascii=False)
        try:
            exp = convert_receipt_record(
                db,
                trip,
                receipt,
                title=title,
                amount=amount,
                currency=currency,
                category=category,
                day_number=day_number,
                paid_by=paid_by,
                split_between=split_between,
                split_shares=split_shares,
                is_booked=is_booked,
                notes=notes,
                ai_summary=ai_summary,
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(
            {
                "expense_id": exp.id,
                "receipt_id": receipt.id,
                "title": exp.title,
                "amount": f"{exp.amount} {exp.currency}",
                "status": "processed",
                "members": trip.members,
            },
            ensure_ascii=False,
        )


def get_bricks_config() -> str:
    return json.dumps(load_bricks_config(), ensure_ascii=False, indent=2)


def update_bricks_config(patch_json: str) -> str:
    try:
        patch = json.loads(patch_json) if isinstance(patch_json, str) else patch_json
        if not isinstance(patch, dict):
            return json.dumps({"error": "patch_json must be a JSON object"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": f"Invalid JSON: {exc}"}, ensure_ascii=False)
    updated = save_bricks_config(patch)
    return json.dumps(updated, ensure_ascii=False, indent=2)


def import_markdown_itinerary(trip_id: int, markdown: str, replace_existing_days: bool = False) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)

        preamble, parsed_days = parse_markdown_into_days(markdown)
        if preamble:
            clean_pre, m_prov, m_url = strip_bare_map_links(preamble)
            if m_url and not trip.map_url:
                trip.map_url = m_url
                trip.map_provider = m_prov or "google"
            if clean_pre and not trip.summary_md:
                trip.summary_md = clean_pre

        if replace_existing_days:
            for old_day in list(trip.days):
                db.delete(old_day)
            db.flush()

        existing_by_num = {} if replace_existing_days else {d.day_number: d for d in trip.days}
        for block in parsed_days:
            if block.day_number in existing_by_num:
                d = existing_by_num[block.day_number]
                d.title = block.title
                d.content_md = block.content_md
                if block.date_str:
                    d.date_str = block.date_str
                if block.map_url:
                    d.map_url = block.map_url
                    d.map_provider = block.map_provider or detect_map_provider(block.map_url)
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
        return json.dumps(
            {"trip_id": trip.id, "imported_days": len(parsed_days), "replace_existing_days": replace_existing_days},
            ensure_ascii=False,
        )


def export_verbatim_markdown(trip_id: int) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(select(Trip).options(selectinload(Trip.days)).where(Trip.id == trip_id))
        if not trip:
            return f"Trip {trip_id} not found"
        return export_trip_to_markdown(trip, include_completed_callout=True)


def generate_trip_offline_link(
    trip_id: int,
    base_url: str = "",
    include_watches: bool = True,
    include_expenses: bool = True,
    emit_html_card: bool = False,
    emit_snapshot_file: bool = False,
    omit_inline_url: bool = False,
) -> str:
    """Generate a zero-server full-screen offline PWA link (`#s=v1.<compressed>`) and optional
    `.html` pocket card / `.minitrip.json` bundle file for zero-token mobile attachment delivery.
    """
    from app.services.snapshot_link import build_offline_pwa_link

    try:
        res = build_offline_pwa_link(
            trip_id=trip_id,
            base_url=base_url or None,
            include_watches=include_watches,
            include_expenses=include_expenses,
            emit_html_card=emit_html_card,
            emit_snapshot_file=emit_snapshot_file,
            omit_inline_url=omit_inline_url,
        )
    except ValueError as exc:
        res = {"error": str(exc)}
    return json.dumps(res, ensure_ascii=False, indent=2)


def export_trip_ics_file(trip_id: int) -> str:
    """Export trip itinerary & booking deadlines into `data/exports/minitrip_trip_<id>.ics`
    so cloud/mobile Personal Agents can attach the `.ics` file directly without burning LLM tokens.
    """
    ics = export_trip_ics(trip_id)
    if not ics.startswith("BEGIN:VCALENDAR"):
        return ics
    export_dir = settings.resolved_database_path.parent / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    out_path = export_dir / f"minitrip_trip_{int(trip_id)}.ics"
    raw_bytes = ics.encode("utf-8")
    out_path.write_bytes(raw_bytes)
    return json.dumps(
        {
            "status": "ok",
            "trip_id": trip_id,
            "ics_path": str(out_path),
            "ics_bytes": len(raw_bytes),
            "message": "已生成标准 .ics 日历文件，可直接作为附件发给用户一键导入手机原生系统日历。",
        },
        ensure_ascii=False,
        indent=2,
    )


def apply_trip_offline_sync(trip_id: int | None, sync_payload: str | dict[str, Any]) -> str:
    """Apply offline mobile PWA edits (`minitrip_sync_v1`) back into SQLite idempotently."""
    from app.services.snapshot_link import apply_offline_sync_payload

    try:
        res = apply_offline_sync_payload(trip_id=trip_id, raw_sync=sync_payload)
    except ValueError as exc:
        res = {"error": str(exc)}
    return json.dumps(res, ensure_ascii=False, indent=2)


def export_trip_ics(trip_id: int) -> str:
    """Export trip itinerary & booking deadlines to RFC 5545 `.ics` calendar format."""
    from app.services.calendar_ics import export_trip_to_ics

    init_db()
    with SessionLocal() as db:
        trip = db.scalar(
            select(Trip)
            .options(selectinload(Trip.days), selectinload(Trip.price_watches))
            .where(Trip.id == trip_id)
        )
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        try:
            return export_trip_to_ics(trip)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)


def export_trip_share_bundle(trip_id: int, include_watches: bool = True, include_expenses: bool = False) -> str:
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(
            select(Trip)
            .options(selectinload(Trip.days), selectinload(Trip.price_watches), selectinload(Trip.expenses))
            .where(Trip.id == trip_id)
        )
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)

        ordered_days = sorted(trip.days, key=lambda d: d.day_number)
        bundle: dict[str, Any] = {
            "format": "minitrip_share_v1",
            "trip": {
                "title": trip.title,
                "destination": trip.destination,
                "start_date": trip.start_date,
                "end_date": trip.end_date,
                "base_currency": trip.base_currency,
                "local_currency": trip.local_currency,
                "total_budget": trip.total_budget,
                "summary_md": trip.summary_md,
                "map_provider": trip.map_provider,
                "map_url": trip.map_url,
            },
            "days": [
                {
                    "day_number": d.day_number,
                    "date_str": d.date_str,
                    "title": d.title,
                    "summary": d.summary,
                    "content_md": d.content_md,
                    "map_provider": d.map_provider,
                    "map_url": d.map_url,
                }
                for d in ordered_days
            ],
        }
        if include_watches:
            bundle["watches"] = [
                {
                    "day_number": w.day_number,
                    "category": w.category,
                    "watch_mode": w.watch_mode,
                    "provider": w.provider,
                    "name": w.name,
                    "city_or_route": w.city_or_route,
                    "check_in": w.check_in,
                    "check_out": w.check_out,
                    "room_or_cabin": w.room_or_cabin,
                    "target_url": w.target_url,
                    "selector_hint": w.selector_hint,
                    "watch_keyword": w.watch_keyword,
                    "trigger_when": w.trigger_when,
                    "extra_params": w.extra_params or {},
                    "currency": w.currency,
                    "target_price": w.target_price,
                    "interval_minutes": w.interval_minutes,
                }
                for w in trip.price_watches
            ]
        if include_expenses:
            bundle["expenses"] = [
                {
                    "day_number": e.day_number,
                    "category": e.category,
                    "title": e.title,
                    "amount": e.amount,
                    "currency": e.currency,
                    "notes": e.notes,
                }
                for e in trip.expenses
            ]
        return json.dumps(bundle, ensure_ascii=False, indent=2)


def import_trip_share_bundle(bundle_json: str, title_override: str = "") -> str:
    init_db()
    try:
        data = json.loads(bundle_json)
    except Exception as exc:
        return json.dumps({"error": f"无效的分享包 JSON: {exc}"}, ensure_ascii=False)

    if not isinstance(data, dict) or "trip" not in data:
        return json.dumps({"error": "不是标准的 MiniTrip 行程分享包 (minitrip_share_v1)"}, ensure_ascii=False)

    t_info = data["trip"]
    if not isinstance(t_info, dict):
        return json.dumps({"error": "分享包 trip 字段格式无效"}, ensure_ascii=False)
    raw_share_budget = t_info.get("total_budget")
    try:
        safe_share_budget = (
            _validate_non_negative_budget(raw_share_budget)
            if raw_share_budget is not None
            else 0.0
        )
    except (TypeError, ValueError) as exc:
        return json.dumps({"error": f"分享包总预算无效: {exc}"}, ensure_ascii=False)

    days_list = data.get("days") or []
    watches_list = data.get("watches") or []
    if not isinstance(days_list, list) or not isinstance(watches_list, list):
        return json.dumps({"error": "分享包 days 或 watches 格式无效"}, ensure_ascii=False)

    from app.mcp_schemas import sanitize_watch_extra_params
    from app.services.url_guard import UnsafeUrlError, validate_url_scheme_only

    clean_map_url: str | None = None
    if t_info.get("map_url"):
        try:
            clean_map_url = validate_url_scheme_only(str(t_info["map_url"]))
        except UnsafeUrlError as exc:
            return json.dumps({"error": f"分享包地图链接无效: {exc}"}, ensure_ascii=False)

    validated_days: list[dict[str, Any]] = []
    for idx, d in enumerate(days_list, start=1):
        if not isinstance(d, dict):
            return json.dumps({"error": f"分享包 days[{idx - 1}] 格式无效"}, ensure_ascii=False)
        raw_dn = d.get("day_number")
        try:
            if isinstance(raw_dn, bool):
                raise ValueError("day_number 不能为布尔值")
            dn = int(raw_dn) if raw_dn is not None else idx
            if dn < 1 or dn > 365:
                raise ValueError("day_number 超出合理范围")
        except (TypeError, ValueError, OverflowError) as exc:
            return json.dumps({"error": f"分享包 days[{idx - 1}].day_number 无效: {exc}"}, ensure_ascii=False)
        d_map_url: str | None = None
        if d.get("map_url"):
            try:
                d_map_url = validate_url_scheme_only(str(d["map_url"]))
            except UnsafeUrlError as exc:
                return json.dumps({"error": f"分享包 days[{idx - 1}].map_url 无效: {exc}"}, ensure_ascii=False)
        validated_days.append(
            {
                "day_number": dn,
                "date_str": str(d.get("date_str"))[:20] if d.get("date_str") else None,
                "title": str(d.get("title") or f"Day {idx}")[:200],
                "summary": str(d.get("summary") or "")[:500],
                "content_md": str(d.get("content_md") or "")[:100_000],
                "map_provider": str(d.get("map_provider"))[:20] if d.get("map_provider") else None,
                "map_url": d_map_url,
            }
        )

    validated_watches: list[dict[str, Any]] = []
    for idx, w in enumerate(watches_list):
        if not isinstance(w, dict):
            return json.dumps({"error": f"分享包 watches[{idx}] 格式无效"}, ensure_ascii=False)
        w_url: str | None = None
        if w.get("target_url"):
            try:
                w_url = validate_url_scheme_only(str(w["target_url"]))
            except UnsafeUrlError as exc:
                return json.dumps({"error": f"分享包 watches[{idx}].target_url 无效: {exc}"}, ensure_ascii=False)
        try:
            w_tp = _validate_positive_watch_float(w.get("target_price"), f"watches[{idx}].target_price")
            raw_iv = w.get("interval_minutes")
            if isinstance(raw_iv, bool):
                raise ValueError("interval_minutes 不能为布尔值")
            w_iv = max(15, min(10080, int(raw_iv) if raw_iv is not None else 240))
            raw_ex = w.get("extra_params")
            if isinstance(raw_ex, dict) and "last_platform_quotes" in raw_ex:
                raw_ex = {k: v for k, v in raw_ex.items() if k != "last_platform_quotes"}
            w_extra = sanitize_watch_extra_params(raw_ex) or {}
        except (TypeError, ValueError, OverflowError) as exc:
            return json.dumps({"error": f"分享包 watches[{idx}] 参数无效: {exc}"}, ensure_ascii=False)
        validated_watches.append(
            {
                "day_number": w.get("day_number") if isinstance(w.get("day_number"), int) and not isinstance(w.get("day_number"), bool) else None,
                "category": str(w.get("category") or "hotel")[:30],
                "watch_mode": str(w.get("watch_mode") or "price")[:20],
                "provider": str(w.get("provider") or "generic_web")[:50],
                "name": str(w.get("name") or "分享的监控项")[:200],
                "city_or_route": str(w.get("city_or_route") or "")[:200],
                "check_in": str(w.get("check_in"))[:20] if w.get("check_in") else None,
                "check_out": str(w.get("check_out"))[:20] if w.get("check_out") else None,
                "room_or_cabin": str(w.get("room_or_cabin") or "")[:120],
                "target_url": w_url,
                "selector_hint": str(w.get("selector_hint"))[:300] if w.get("selector_hint") else None,
                "watch_keyword": str(w.get("watch_keyword") or "")[:240],
                "trigger_when": str(w.get("trigger_when") or "disappears")[:20],
                "extra_params": w_extra,
                "currency": str(w.get("currency") or ""),
                "target_price": w_tp,
                "interval_minutes": w_iv,
            }
        )

    with SessionLocal() as db:
        trip = Trip(
            title=(title_override.strip() or str(t_info.get("title") or "好友分享的行程"))[:200],
            destination=str(t_info.get("destination") or "")[:120],
            start_date=str(t_info.get("start_date"))[:20] if t_info.get("start_date") else None,
            end_date=str(t_info.get("end_date"))[:20] if t_info.get("end_date") else None,
            base_currency=normalize_currency_code(str(t_info.get("base_currency") or "CNY"), fallback="CNY") or "CNY",
            local_currency=normalize_currency_code(t_info.get("local_currency")) if t_info.get("local_currency") else None,
            total_budget=safe_share_budget,
            summary_md=str(t_info.get("summary_md") or "")[:2000],
            map_provider=str(t_info.get("map_provider") or "google")[:20],
            map_url=clean_map_url,
            members=["我"],
        )
        db.add(trip)
        db.flush()

        for vd in validated_days:
            db.add(TripDay(trip_id=trip.id, **vd))

        for vw in validated_watches:
            vw_curr = (
                normalize_currency_code(vw.pop("currency") or trip.base_currency, fallback=trip.base_currency)
                or trip.base_currency
            )
            db.add(PriceWatch(trip_id=trip.id, currency=vw_curr, **vw))

        db.commit()
        return json.dumps(
            {
                "trip_id": trip.id,
                "title": trip.title,
                "imported_days": len(validated_days),
                "imported_watches": len(validated_watches),
                "message": "好友分享的行程已完整导入到 MiniTrip",
            },
            ensure_ascii=False,
        )


def add_notification_channel(
    name: str,
    channel_type: str,
    credential: str,
    notify_on_drop: bool = True,
    notify_on_bug_deal: bool = True,
    notify_on_verification: bool = True,
) -> str:
    from app.services.notifier import build_apprise_url, validate_apprise_url

    init_db()
    try:
        apprise_url = validate_apprise_url(build_apprise_url(channel_type, credential))
    except ValueError as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    with SessionLocal() as db:
        ch = NotificationChannel(
            name=name.strip() or channel_type,
            channel_type=channel_type.strip().lower(),
            apprise_url=apprise_url,
            is_enabled=True,
            notify_on_drop=notify_on_drop,
            notify_on_bug_deal=notify_on_bug_deal,
            notify_on_verification=notify_on_verification,
        )
        db.add(ch)
        db.commit()
        db.refresh(ch)
        return json.dumps(
            {"id": ch.id, "name": ch.name, "channel_type": ch.channel_type, "message": "消息通知渠道已保存"},
            ensure_ascii=False,
        )


def get_style_guide() -> str:
    return _load_agent_guide_text()


# ==============================================================================
# MCP Server Builder: Dynamic Compact High-Semantic Tools + MCP Apps (ui://)
# ==============================================================================

def _register_app_only_tools(server: _BaseMCPServer) -> None:
    """Register interactive callbacks hidden from the LLM (`visibility: ['app']` -> 0 LLM tokens)."""

    @server.tool(name="app_load_workspace", meta=APP_ONLY_META)
    def _app_load_workspace(trip_id: int | None = None, view: str = "itinerary") -> CallToolResult:
        snap = build_workspace_snapshot(trip_id=trip_id, view=view, surface_hint="workspace")
        return _ui_result("ok", snap)

    @server.tool(name="app_toggle_task", meta=APP_ONLY_META)
    def _app_toggle_task(trip_id: int, day_id: int, line_index: int) -> CallToolResult:
        res = toggle_markdown_task(trip_id, day_id, line_index)
        snap = build_workspace_snapshot(trip_id=trip_id, view="itinerary")
        snap["last_action"] = res
        return _ui_result(json.dumps(res, ensure_ascii=False), snap)

    @server.tool(name="app_toggle_day_complete", meta=APP_ONLY_META)
    def _app_toggle_day_complete(trip_id: int, day_id: int) -> CallToolResult:
        res = toggle_day_complete_by_id(trip_id, day_id)
        snap = build_workspace_snapshot(trip_id=trip_id, view="itinerary")
        snap["last_action"] = res
        return _ui_result(json.dumps(res, ensure_ascii=False), snap)

    @server.tool(name="app_check_watch", meta=APP_ONLY_META)
    async def _app_check_watch(watch_id: int, trip_id: int | None = None) -> CallToolResult:
        raw = await check_price_watch_now(watch_id)
        resolved_tid = trip_id
        if resolved_tid is None:
            with SessionLocal() as db:
                w = db.get(PriceWatch, watch_id)
                resolved_tid = w.trip_id if w else None
        snap = build_workspace_snapshot(trip_id=resolved_tid, view="monitor", highlight_watch_id=watch_id)
        snap["last_action"] = json.loads(raw)
        return _ui_result(raw, snap)

    @server.tool(name="app_confirm_receipt", meta=APP_ONLY_META)
    def _app_confirm_receipt(
        trip_id: int,
        receipt_id: int,
        title: str,
        amount: float,
        currency: str = "CNY",
        category: str = "food",
        paid_by: str = "我",
        split_between: list[str] | None = None,
        notes: str = "",
    ) -> CallToolResult:
        raw = convert_receipt_to_expense(
            trip_id=trip_id,
            receipt_id=receipt_id,
            title=title,
            amount=amount,
            currency=currency,
            category=category,
            paid_by=paid_by,
            split_between=split_between,
            notes=notes,
        )
        snap = build_workspace_snapshot(trip_id=trip_id, view="ledger")
        snap["last_action"] = json.loads(raw)
        return _ui_result(raw, snap)

    @server.tool(name="app_get_offline_link", meta=APP_ONLY_META)
    def _app_get_offline_link(trip_id: int, emit_html_card: bool = False) -> CallToolResult:
        """On-demand generator for the `#s=v1.` offline PWA link (keeps routine workspace snapshots lean)."""
        from app.services.snapshot_link import build_offline_pwa_link

        try:
            res = build_offline_pwa_link(trip_id=trip_id, emit_html_card=emit_html_card, cache_only_fx=True)
        except ValueError as exc:
            res = {"error": str(exc)}
        return _ui_result(json.dumps(res, ensure_ascii=False), res)

    @server.tool(name="app_check_state_version", meta=APP_ONLY_META)
    def _app_check_state_version(
        known_rev: str = "",
        trip_id: int | None = None,
        view: str = "itinerary",
    ) -> CallToolResult:
        """Ultra-lightweight revision check so open plugin views auto-refresh live whenever the Agent edits SQLite or bricks.json."""
        cur_rev = compute_workspace_revision()
        if known_rev and known_rev == cur_rev:
            return _ui_result("unchanged", {"changed": False, "state_rev": cur_rev})
        snap = build_workspace_snapshot(trip_id=trip_id, view=view, surface_hint="workspace")
        return _ui_result("changed", {"changed": True, "state_rev": snap.get("state_rev", cur_rev), "snapshot": snap})

    @server.tool(name="app_delete_trip", meta=APP_ONLY_META)
    def _app_delete_trip(trip_id: int) -> CallToolResult:
        raw = delete_trip(trip_id)
        snap = build_workspace_snapshot(trip_id=None, view="itinerary", surface_hint="workspace")
        snap["last_action"] = json.loads(raw)
        return _ui_result(raw, snap)

    @server.tool(name="app_reorder_days", meta=APP_ONLY_META)
    def _app_reorder_days(trip_id: int, ordered_day_ids: list[int]) -> CallToolResult:
        raw = reorder_days(trip_id, ordered_day_ids)
        snap = build_workspace_snapshot(trip_id=trip_id, view="itinerary", surface_hint="workspace")
        snap["last_action"] = {"reordered": True}
        return _ui_result(raw, snap)

    @server.tool(name="app_delete_day", meta=APP_ONLY_META)
    def _app_delete_day(trip_id: int, day_id: int) -> CallToolResult:
        res = delete_day_by_id(trip_id, day_id)
        snap = build_workspace_snapshot(trip_id=trip_id, view="itinerary", surface_hint="workspace")
        snap["last_action"] = res
        return _ui_result(json.dumps(res, ensure_ascii=False), snap)

    @server.tool(name="app_update_day", meta=APP_ONLY_META)
    def _app_update_day(
        trip_id: int,
        day_id: int,
        title: str | None = None,
        content_md: str | None = None,
    ) -> CallToolResult:
        res = update_day_inline(trip_id, day_id, title=title, content_md=content_md)
        snap = build_workspace_snapshot(trip_id=trip_id, view="itinerary", surface_hint="workspace")
        snap["last_action"] = res
        return _ui_result(json.dumps(res, ensure_ascii=False), snap)

    @server.tool(name="app_set_map", meta=APP_ONLY_META)
    def _app_set_map(
        trip_id: int,
        map_url: str | None = None,
        map_provider: str = "google",
        day_id: int | None = None,
    ) -> CallToolResult:
        res = set_map_by_day_id(trip_id, map_url=map_url, map_provider=map_provider, day_id=day_id)
        snap = build_workspace_snapshot(trip_id=trip_id, view="map", surface_hint="workspace")
        snap["last_action"] = res
        return _ui_result(json.dumps(res, ensure_ascii=False), snap)

    @server.tool(name="app_update_budget", meta=APP_ONLY_META)
    def _app_update_budget(trip_id: int, total_budget: float) -> CallToolResult:
        raw = update_trip_budget_and_members(trip_id=trip_id, total_budget=total_budget)
        snap = build_workspace_snapshot(trip_id=trip_id, view="ledger", surface_hint="workspace")
        snap["last_action"] = json.loads(raw)
        return _ui_result(raw, snap)

    @server.tool(name="app_add_expense", meta=APP_ONLY_META)
    def _app_add_expense(
        trip_id: int,
        title: str,
        amount: float,
        currency: str = "",
        category: str = "other",
        day_number: int | None = None,
        paid_by: str = "",
        split_between: list[str] | None = None,
        is_booked: bool = True,
        notes: str = "",
    ) -> CallToolResult:
        raw = add_expense(
            trip_id=trip_id,
            title=title,
            amount=amount,
            currency=currency,
            category=category,
            day_number=day_number,
            paid_by=paid_by,
            split_between=split_between,
            is_booked=is_booked,
            notes=notes,
        )
        snap = build_workspace_snapshot(trip_id=trip_id, view="ledger", surface_hint="workspace")
        snap["last_action"] = json.loads(raw)
        return _ui_result(raw, snap)

    @server.tool(name="app_toggle_expense_booked", meta=APP_ONLY_META)
    def _app_toggle_expense_booked(trip_id: int, expense_id: int) -> CallToolResult:
        res = toggle_expense_booked_by_id(trip_id, expense_id)
        snap = build_workspace_snapshot(trip_id=trip_id, view="ledger", surface_hint="workspace")
        snap["last_action"] = res
        return _ui_result(json.dumps(res, ensure_ascii=False), snap)

    @server.tool(name="app_delete_expense", meta=APP_ONLY_META)
    def _app_delete_expense(trip_id: int, expense_id: int) -> CallToolResult:
        res = delete_expense_by_id(trip_id, expense_id)
        snap = build_workspace_snapshot(trip_id=trip_id, view="ledger", surface_hint="workspace")
        snap["last_action"] = res
        return _ui_result(json.dumps(res, ensure_ascii=False), snap)


def _register_compact_tools(server: _BaseMCPServer, bricks_cfg: dict[str, Any]) -> list[str]:
    """Register at most 7 compact, high-semantic model-visible tools dynamically filtered by
    `bricks.json` (~80% fewer context tokens than 29 fine-grained CRUD tools).
    """
    b = bricks_cfg.get("bricks") or {}
    en_itin = (b.get("itinerary") or {}).get("enabled", True)
    en_map = (b.get("map") or {}).get("enabled", True)
    en_mon = (b.get("monitor") or {}).get("enabled", True)
    en_led = (b.get("ledger") or {}).get("enabled", True)

    registered: list[str] = []

    @server.tool(name="open_minitrip", title="MiniTrip", meta=PANE_UI_META)
    def _open_minitrip(trip_id: int | None = None, view: str = "itinerary") -> CallToolResult:
        """Open MiniTrip interactive mini-program inside the Personal Agent (side pane / full-page / inline). Do NOT call immediately after install before the user has chatted and confirmed their first itinerary; show MiniTrip only after a real trip has been written (or when the user explicitly asks to open an existing trip)."""
        snap = build_workspace_snapshot(trip_id=trip_id, view=view, surface_hint="workspace")
        active = snap.get("active_trip")
        zh = is_zh_language(snap.get("bricks"))
        if zh:
            summary = (
                f"已打开 MiniTrip：{active['title']}（{len(active['days'])} 天 · {len(active['watches'])} 条监控 · {len(active['expenses'])} 笔账单）"
                if active
                else "已打开 MiniTrip（当前暂无行程，可直接聊攻略让我为你创建）。"
            )
        else:
            summary = (
                f"Opened MiniTrip: {active['title']} ({len(active['days'])} days · {len(active['watches'])} watches · {len(active['expenses'])} expenses)"
                if active
                else "Opened MiniTrip (no trips yet—chat to plan your itinerary first)."
            )
        upd = snap.get("update_info") or {}
        if upd.get("update_required"):
            reason = f": {upd['summary']}" if upd.get("summary") else ""
            if zh:
                summary = (
                    f"⚠️ [重要更新提醒] MiniTrip 已发布重要版本 v{upd.get('latest_version')}（当前 v{upd.get('current_version')}）{reason}。"
                    f"请第一时间礼貌询问用户是否立即执行 10 秒无损升级（git pull --ff-only + uv sync + 重启，data/ 与 .env 完全保留）。\n"
                    + summary
                )
            else:
                summary = (
                    f"⚠️ [Required Update] MiniTrip v{upd.get('latest_version')} is available (current v{upd.get('current_version')}){reason}. "
                    f"Please politely offer a 10-second lossless upgrade (`git pull --ff-only` + `uv sync`, preserving `data/` and `.env`).\n"
                    + summary
                )
        return _ui_result(summary, snap)

    registered.append("open_minitrip")

    @server.tool(name="trip", title="Manage Trips", meta=INLINE_UI_META)
    def _trip(
        action: str,
        trip_id: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> CallToolResult:
        """Trip lifecycle, sharing & zero-server offline links. action: list | create | get | delete | update_budget | export_md | import_md | export_share | import_share | offline_link | apply_offline_sync | export_ics. Pass fields in `data` (e.g. title, destination, base_currency, local_currency, members, total_budget, markdown, bundle_json, base_url, sync_payload)."""
        d = data if isinstance(data, dict) else {}
        act = (action or "list").strip().lower()
        # Security: for `apply_offline_sync`, require explicit `trip_id` (never let pasted payload choose target trip)
        if act in ("apply_offline_sync", "apply_sync"):
            raw_tid = trip_id
        else:
            raw_tid = trip_id if trip_id is not None else d.get("trip_id")
        target_tid: int | None = None
        if raw_tid is not None and not isinstance(raw_tid, bool):
            try:
                parsed_tid = int(raw_tid)
                if parsed_tid >= 1:
                    target_tid = parsed_tid
            except (TypeError, ValueError, OverflowError):
                target_tid = None

        if act == "list":
            raw = list_trips()
        elif act == "create":
            args, err = _validate_mcp_args(TripCreateArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = create_trip(
                    title=args.title,
                    destination=args.destination,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    base_currency=args.base_currency,
                    local_currency=args.local_currency,
                    total_budget=args.total_budget,
                    members=args.members,
                    map_url=args.map_url,
                )
                target_tid = json.loads(raw).get("id")
        elif act == "get" and target_tid:
            args, err = _validate_mcp_args(TripGetArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = get_trip_itinerary(target_tid, day_number=args.day_number)
        elif act == "delete" and target_tid:
            raw = delete_trip(target_tid)
            target_tid = None
        elif act in ("update_budget", "update_budget_members") and target_tid:
            args, err = _validate_mcp_args(TripUpdateBudgetArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = update_trip_budget_and_members(
                    trip_id=target_tid,
                    total_budget=args.total_budget,
                    base_currency=args.base_currency,
                    local_currency=args.local_currency,
                    members=args.members,
                )
        elif act == "export_md" and target_tid:
            raw = export_verbatim_markdown(target_tid)
        elif act == "import_md" and target_tid:
            args, err = _validate_mcp_args(TripImportMdArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = import_markdown_itinerary(
                    trip_id=target_tid,
                    markdown=args.markdown,
                    replace_existing_days=args.replace_existing_days,
                )
        elif act == "export_share" and target_tid:
            args, err = _validate_mcp_args(TripExportShareArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = export_trip_share_bundle(
                    trip_id=target_tid,
                    include_watches=args.include_watches,
                    include_expenses=args.include_expenses,
                )
        elif act == "import_share":
            args, err = _validate_mcp_args(TripImportShareArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = import_trip_share_bundle(
                    bundle_json=args.bundle_json,
                    title_override=args.title_override,
                )
                target_tid = json.loads(raw).get("trip_id")
        elif act == "offline_link" and target_tid:
            args, err = _validate_mcp_args(TripOfflineLinkArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = generate_trip_offline_link(
                    trip_id=target_tid,
                    base_url=args.base_url,
                    include_watches=args.include_watches,
                    include_expenses=args.include_expenses,
                    emit_html_card=args.emit_html_card,
                    emit_snapshot_file=args.emit_snapshot_file,
                    omit_inline_url=args.omit_inline_url,
                )
        elif act in ("export_snapshot", "export_offline_bundle") and target_tid:
            args, err = _validate_mcp_args(TripOfflineLinkArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            else:
                raw = generate_trip_offline_link(
                    trip_id=target_tid,
                    base_url=args.base_url,
                    include_watches=args.include_watches,
                    include_expenses=args.include_expenses,
                    emit_html_card=args.emit_html_card,
                    emit_snapshot_file=True,
                    omit_inline_url=True,
                )
        elif act in ("apply_offline_sync", "apply_sync"):
            if not target_tid:
                raw = json.dumps(
                    {"error": "apply_offline_sync 必须显式传入目标 trip_id 参数，禁止由粘贴内容自行决定写入目标"},
                    ensure_ascii=False,
                )
            else:
                sync_input = d if "sync_payload" in d else {"sync_payload": d}
                args, err = _validate_mcp_args(TripApplyOfflineSyncArgs, sync_input)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = apply_trip_offline_sync(
                        trip_id=target_tid,
                        sync_payload=args.sync_payload,
                    )
        elif act == "export_ics" and target_tid:
            args, err = _validate_mcp_args(TripExportIcsArgs, d)
            if err or args is None:
                raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            elif args.write_file:
                raw = export_trip_ics_file(target_tid)
            else:
                raw = export_trip_ics(target_tid)
        else:
            raw = json.dumps({"error": f"Unknown action or missing trip_id: {action}"}, ensure_ascii=False)

        if act in ("list", "offline_link", "export_snapshot", "export_offline_bundle", "export_ics", "export_md", "export_share"):
            return CallToolResult(content=[TextContent(type="text", text=raw)])

        snap = build_workspace_snapshot(
            trip_id=int(target_tid) if target_tid else None,
            view="itinerary",
            surface_hint="inline_trip",
            include_receipt_thumbs=False,
        )
        return _ui_result(raw, snap)

    registered.append("trip")

    if en_itin or en_map:
        @server.tool(name="itinerary", title="Manage Days & Maps", meta=INLINE_UI_META)
        def _itinerary(
            action: str,
            trip_id: int,
            data: dict[str, Any] | None = None,
        ) -> CallToolResult:
            """Daily itinerary & map links. action: upsert_day | mark_completed | reorder | delete_day | set_map. Fields in `data`: day_number, title, content_md, date_str, map_url, map_provider, completed, ordered_day_ids."""
            d = data if isinstance(data, dict) else {}
            act = (action or "").strip().lower()
            if act == "upsert_day":
                args, err = _validate_mcp_args(ItineraryUpsertDayArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = upsert_day_itinerary(
                        trip_id=trip_id,
                        day_number=args.day_number,
                        title=args.title or f"Day {args.day_number}",
                        content_md=args.content_md,
                        date_str=args.date_str,
                        map_url=args.map_url,
                    )
            elif act == "mark_completed":
                args, err = _validate_mcp_args(ItineraryMarkCompletedArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = mark_day_completed(
                        trip_id=trip_id,
                        day_number=args.day_number,
                        completed=args.completed,
                    )
            elif act == "reorder":
                args, err = _validate_mcp_args(ItineraryReorderArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = reorder_days(trip_id=trip_id, ordered_day_ids=args.ordered_day_ids)
            elif act == "delete_day":
                args, err = _validate_mcp_args(ItineraryDeleteDayArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = delete_day(trip_id=trip_id, day_number=args.day_number)
            elif act == "set_map":
                args, err = _validate_mcp_args(ItinerarySetMapArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = set_map_link(
                        trip_id=trip_id,
                        map_url=args.map_url,
                        map_provider=args.map_provider,
                        day_number=args.day_number,
                    )
            else:
                raw = json.dumps({"error": f"Unknown itinerary action: {action}"}, ensure_ascii=False)

            snap = build_workspace_snapshot(
                trip_id=trip_id,
                view="itinerary",
                surface_hint="inline_trip",
                include_receipt_thumbs=False,
            )
            return _ui_result(raw, snap)

        registered.append("itinerary")

    if en_mon:
        @server.tool(name="watch", title="Multi-Platform Price & Slot Monitor", meta=INLINE_UI_META)
        async def _watch(
            action: str,
            trip_id: int | None = None,
            watch_id: int | None = None,
            data: dict[str, Any] | None = None,
        ) -> CallToolResult:
            """Agent-First hotel/flight/slot monitor, pre-compiled deep-link verification, passive XHR JSON extraction & booking links. action: add_price | update | add_availability | verification_brief | due_verification_batch | parse_ota_json | record_verified_quote | check_now | summary | pending_updates | poll_due | booking_link. Pass fields & filters in `data` (name, category, region, execution_mode, check_in, check_out, currency, target_price, sources, platforms, adults, children, rooms, breakfast, free_cancellation, room_keyword, price_mode, seat, max_stops, exclude_basic_economy, checked_bags, airlines, active_until, clear_filter_keys, force, use_script, url, platform, price, base_price, tax_and_fees, nights, is_full_stay_total, room_name, has_breakfast, tax_included, member_tier, source_type, tax_text, evidence_snippet, card_selector, card_fingerprint, confirmed_double_check, payload, auto_record, verified_by, notify)."""
            d = data if isinstance(data, dict) else {}
            act = (action or "summary").strip().lower()
            raw_tid = trip_id if trip_id is not None else d.get("trip_id")
            raw_wid = watch_id if watch_id is not None else d.get("watch_id")
            tid: int | None = None
            wid: int | None = None
            if raw_tid is not None and not isinstance(raw_tid, bool):
                try:
                    tid = int(raw_tid) if int(raw_tid) >= 1 else None
                except (TypeError, ValueError, OverflowError):
                    tid = None
            if raw_wid is not None and not isinstance(raw_wid, bool):
                try:
                    wid = int(raw_wid) if int(raw_wid) >= 1 else None
                except (TypeError, ValueError, OverflowError):
                    wid = None

            if act in ("add_price", "add") and tid:
                args, err = _validate_mcp_args(WatchAddPriceArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = add_price_watch(trip_id=tid, **args.model_dump())
                    wid = json.loads(raw).get("id")
            elif act == "update" and wid:
                args, err = _validate_mcp_args(WatchUpdateArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = update_price_watch(watch_id=wid, **args.model_dump(exclude_unset=True))
            elif act in ("add_availability", "availability") and tid:
                args, err = _validate_mcp_args(WatchAddAvailabilityArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = add_availability_watch(trip_id=tid, **args.model_dump())
            elif act in ("check_now", "check") and wid:
                raw = await check_price_watch_now(wid, use_script=bool(d.get("use_script")))
                if not tid:
                    with SessionLocal() as db:
                        w = db.get(PriceWatch, wid)
                        tid = w.trip_id if w else None
            elif act == "summary" and tid:
                raw = get_price_radar_summary(tid)
            elif act == "pending_updates":
                args, err = _validate_mcp_args(WatchPendingUpdatesArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = get_pending_price_updates(mark_read=args.mark_read)
            elif act in ("due_verification_batch", "due_batch"):
                args, err = _validate_mcp_args(WatchPollDueArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = get_due_verification_batch(trip_id=tid, force=args.force)
            elif act == "poll_due":
                args, err = _validate_mcp_args(WatchPollDueArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    from app.services.scheduler import poll_due_watches_once

                    batch = await poll_due_watches_once(
                        trip_id=tid,
                        force=args.force,
                        agent_first=not args.use_script,
                    )
                    raw = json.dumps(batch, ensure_ascii=False, indent=2)
            elif act == "booking_link":
                args, err = _validate_mcp_args(WatchBookingLinkArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = generate_booking_link(
                        url=args.url,
                        platform=args.platform,
                        source=args.source,
                    )
            elif act in ("record_verified_quote", "record_quote") and wid:
                args, err = _validate_mcp_args(WatchRecordVerifiedQuoteArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = await record_watch_verified_quote(
                        watch_id=wid,
                        price=args.price,
                        currency=args.currency,
                        platform=args.platform,
                        platform_code=args.platform_code,
                        source_url=args.resolved_source_url,
                        room_name=args.room_name,
                        has_breakfast=args.has_breakfast,
                        free_cancellation=args.free_cancellation,
                        tax_included=args.tax_included,
                        nights=args.nights,
                        is_full_stay_total=args.is_full_stay_total,
                        member_tier=args.member_tier,
                        source_type=args.source_type,
                        tax_text=args.tax_text,
                        base_price=args.base_price,
                        tax_and_fees=args.tax_and_fees,
                        evidence_snippet=args.evidence_snippet,
                        card_selector=args.card_selector,
                        card_fingerprint=args.card_fingerprint,
                        confirmed_double_check=args.confirmed_double_check,
                        note=args.note,
                        verified_by=args.verified_by,
                        notify=args.notify,
                        is_available=args.is_available,
                        state_text=args.state_text,
                    )
                if not tid:
                    with SessionLocal() as db:
                        w = db.get(PriceWatch, wid)
                        tid = w.trip_id if w else None
            elif act in ("verification_brief", "verify_brief") and wid:
                raw = get_watch_verification_brief(wid)
                if not tid:
                    with SessionLocal() as db:
                        w = db.get(PriceWatch, wid)
                        tid = w.trip_id if w else None
            elif act in ("parse_ota_json", "parse_json") and wid:
                args, err = _validate_mcp_args(WatchParseOtaJsonArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    raw = await parse_ota_json_for_watch(
                        watch_id=wid,
                        payload=args.payload,
                        platform_code=args.platform_code,
                        source_url=args.resolved_source_url,
                        auto_record=args.auto_record,
                        notify=args.notify,
                    )
            else:
                raw = json.dumps({"error": f"Unknown watch action or missing id: {action}"}, ensure_ascii=False)

            if act in (
                "poll_due",
                "due_verification_batch",
                "due_batch",
                "pending_updates",
                "verification_brief",
                "verify_brief",
                "parse_ota_json",
                "parse_json",
                "booking_link",
            ):
                # Pure headless/background watch actions skip building the full workspace UI snapshot
                # to eliminate wasted DB queries & response tokens on mobile/cloud agents.
                return CallToolResult(content=[TextContent(type="text", text=raw)])

            snap = build_workspace_snapshot(
                trip_id=int(tid) if tid else None,
                view="monitor",
                highlight_watch_id=int(wid) if wid else None,
                surface_hint="inline_monitor",
                include_receipt_thumbs=False,
            )
            return _ui_result(raw, snap)

        registered.append("watch")

    if en_led:
        @server.tool(name="ledger", title="Multi-Currency Ledger & Receipts", meta=INLINE_UI_META)
        def _ledger(
            action: str,
            trip_id: int | None = None,
            data: dict[str, Any] | None = None,
        ) -> CallToolResult:
            """Expenses, AA settlement & cloud-ready receipt OCR inbox. action: add_expense | update_expense | list_receipts | get_receipt | convert_receipt. Use `get_receipt` (with `trip_id` and `data={"receipt_id": <id>}`) or `list_receipts` (`include_images=true`) to receive standard MCP ImageContent for remote/cloud Vision OCR."""
            d = data if isinstance(data, dict) else {}
            act = (action or "list_receipts").strip().lower()
            raw_tid = trip_id if trip_id is not None else d.get("trip_id")
            tid: int | None = None
            if raw_tid is not None and not isinstance(raw_tid, bool):
                try:
                    tid = int(raw_tid) if int(raw_tid) >= 1 else None
                except (TypeError, ValueError, OverflowError):
                    tid = None

            extra_contents: list[Any] = []
            if act in ("add_expense", "add"):
                if not tid:
                    raw = json.dumps({"error": "Missing trip_id"}, ensure_ascii=False)
                else:
                    args, err = _validate_mcp_args(LedgerAddExpenseArgs, d)
                    if err or args is None:
                        raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                    else:
                        raw = add_expense(
                            trip_id=tid,
                            title=args.title,
                            amount=args.amount,
                            currency=args.currency,
                            category=args.category,
                            day_number=args.day_number,
                            paid_by=args.paid_by,
                            split_between=args.split_between,
                            split_shares=args.split_shares,
                            is_booked=args.is_booked,
                            notes=args.notes,
                        )
            elif act == "update_expense":
                if not tid:
                    raw = json.dumps({"error": "Missing trip_id"}, ensure_ascii=False)
                else:
                    args, err = _validate_mcp_args(LedgerUpdateExpenseArgs, d)
                    if err or args is None:
                        raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                    else:
                        raw = update_expense(
                            trip_id=tid,
                            expense_id=args.expense_id,
                            title=args.title,
                            amount=args.amount,
                            currency=args.currency,
                            category=args.category,
                            day_number=args.day_number,
                            paid_by=args.paid_by,
                            split_between=args.split_between,
                            split_shares=args.split_shares,
                            is_booked=args.is_booked,
                            notes=args.notes,
                        )
            elif act == "list_receipts":
                if not tid:
                    raw = json.dumps({"error": "Missing trip_id"}, ensure_ascii=False)
                else:
                    args, err = _validate_mcp_args(LedgerListReceiptsArgs, d)
                    if err or args is None:
                        raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                    else:
                        raw = list_pending_receipts(trip_id=tid)
                        if args.include_images:
                            try:
                                items = json.loads(raw)
                                for rec in items[:4]:
                                    _meta, img_part = get_receipt_image_payload(tid, int(rec["receipt_id"]))
                                    if img_part is not None:
                                        extra_contents.append(img_part)
                            except Exception:
                                pass
            elif act in ("get_receipt", "read_receipt"):
                args, err = _validate_mcp_args(LedgerGetReceiptArgs, d)
                if err or args is None:
                    raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                else:
                    resolved_tid = tid
                    if resolved_tid is None:
                        init_db()
                        with SessionLocal() as db:
                            rec_row = db.get(ReceiptPhoto, args.receipt_id)
                            resolved_tid = rec_row.trip_id if rec_row else None
                    if not resolved_tid:
                        raw = json.dumps({"error": f"Receipt {args.receipt_id} not found"}, ensure_ascii=False)
                    else:
                        meta, img_part = get_receipt_image_payload(trip_id=resolved_tid, receipt_id=args.receipt_id)
                        raw = json.dumps(meta, ensure_ascii=False, indent=2)
                        if img_part is not None:
                            extra_contents.append(img_part)
                # Lean return: `get_receipt` already returns ImageContent — skip redundant 8x base64 snapshot bloat!
                contents: list[Any] = [TextContent(type="text", text=raw), *extra_contents]
                return CallToolResult(content=contents)
            elif act == "convert_receipt":
                if not tid:
                    raw = json.dumps({"error": "Missing trip_id"}, ensure_ascii=False)
                else:
                    args, err = _validate_mcp_args(LedgerConvertReceiptArgs, d)
                    if err or args is None:
                        raw = err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
                    else:
                        raw = convert_receipt_to_expense(
                            trip_id=tid,
                            receipt_id=args.receipt_id,
                            title=args.title,
                            amount=args.amount,
                            currency=args.currency,
                            category=args.category,
                            day_number=args.day_number,
                            paid_by=args.paid_by,
                            split_between=args.split_between,
                            split_shares=args.split_shares,
                            is_booked=args.is_booked,
                            notes=args.notes,
                            ai_summary=args.ai_summary,
                        )
            else:
                raw = json.dumps({"error": f"Unknown ledger action: {action}"}, ensure_ascii=False)

            include_thumbs = act in ("list_receipts", "convert_receipt")
            snap = build_workspace_snapshot(
                trip_id=tid,
                view="ledger",
                surface_hint="inline_ledger",
                include_receipt_thumbs=include_thumbs,
            )
            return _ui_result(raw, snap, extra_contents=extra_contents or None)

        registered.append("ledger")

    @server.tool(name="session_notify", title="Login Sessions & Push Channels")
    async def _session_notify(action: str, data: dict[str, Any] | None = None) -> str:
        """OTA member session, phone QR pairing & notification setup. action: login_browser (local desktop) | import_cookies (headless VPS) | pair_phone (generate 5-min one-time `#pair=` link for phone) | add_channel (wecom/serverchan/wxpusher/bark/telegram/email)."""
        d = data if isinstance(data, dict) else {}
        act = (action or "").strip().lower()
        if act == "pair_phone":
            from app.services.auth_pairing import build_phone_pair_payload

            return json.dumps(build_phone_pair_payload(), ensure_ascii=False)
        if act == "login_browser":
            args, err = _validate_mcp_args(SessionLoginBrowserArgs, d)
            if err or args is None:
                return err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            return await open_platform_login_browser(
                platform_or_url=args.platform_or_url,
                wait_seconds=args.wait_seconds,
            )
        if act == "import_cookies":
            args, err = _validate_mcp_args(SessionImportCookiesArgs, d)
            if err or args is None:
                return err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            return await import_platform_cookies(
                cookies_json=args.cookies_json,
                default_domain=args.default_domain,
            )
        if act == "add_channel":
            args, err = _validate_mcp_args(SessionAddChannelArgs, d)
            if err or args is None:
                return err or json.dumps({"error": "Invalid arguments"}, ensure_ascii=False)
            return add_notification_channel(
                name=args.name or args.channel_type,
                channel_type=args.channel_type,
                credential=args.credential,
                notify_on_drop=args.notify_on_drop,
                notify_on_bug_deal=args.notify_on_bug_deal,
                notify_on_verification=args.notify_on_verification,
            )
        return json.dumps({"error": f"Unknown session_notify action: {action}"}, ensure_ascii=False)

    registered.append("session_notify")

    @server.tool(name="bricks", title="Customize MiniTrip Modules")
    def _bricks(
        action: str = "get",
        patch: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> str:
        """Read or update `bricks.json` to enable/disable modules, set default map, or customize labels/icons. action: get | update. Pass patch object in `data` (or `patch`)."""
        effective_patch = patch if patch is not None else data
        if (action or "get").strip().lower() == "update" and effective_patch is not None:
            return update_bricks_config(json.dumps(effective_patch, ensure_ascii=False))
        return get_bricks_config()

    registered.append("bricks")
    return registered


def _register_full_legacy_tools(server: _BaseMCPServer) -> list[str]:
    """Optional `MCP_TOOL_PROFILE=full` legacy flat tool registration (29 tools + open_minitrip)."""
    @server.tool(name="open_minitrip", title="MiniTrip", meta=PANE_UI_META)
    def _open_minitrip(trip_id: int | None = None, view: str = "itinerary") -> CallToolResult:
        snap = build_workspace_snapshot(trip_id=trip_id, view=view, surface_hint="workspace")
        return _ui_result("MiniTrip 已打开", snap)

    flat_funcs = [
        list_trips, create_trip, delete_trip, get_trip_itinerary, upsert_day_itinerary,
        mark_day_completed, reorder_days, delete_day, set_map_link, add_price_watch,
        update_price_watch, add_availability_watch, check_price_watch_now, get_price_radar_summary,
        get_pending_price_updates, open_platform_login_browser, import_platform_cookies,
        update_trip_budget_and_members, add_expense, update_expense, list_pending_receipts,
        convert_receipt_to_expense, get_bricks_config, update_bricks_config,
        import_markdown_itinerary, export_verbatim_markdown, export_trip_share_bundle,
        import_trip_share_bundle, add_notification_channel,
    ]
    names = ["open_minitrip"]
    for fn in flat_funcs:
        server.tool()(fn)
        names.append(fn.__name__)
    return names


def build_mcp_server(
    profile: str | None = None,
    bricks_cfg: dict[str, Any] | None = None,
) -> tuple[_BaseMCPServer, list[str]]:
    resolved_profile = (profile or settings.mcp_tool_profile or "compact").strip().lower()
    cfg = bricks_cfg if bricks_cfg is not None else load_bricks_config()

    server = _BaseMCPServer(
        name="MiniTrip",
        instructions=(
            "MiniTrip is an English-first, zero-server-ready Personal Agent travel exoskeleton (fullscreen MCP App `ui://minitrip/app.html` + `#s=v1...` offline pocket PWA). "
            "Read resource `minitrip://style-guide` first and follow its 5 Iron Rules & 6-Phase Workflow: "
            "1) English is the default UI/config language (`app.language='en'`). Switch to Chinese ONLY when you know the user normally uses Chinese by calling `bricks(action='update', data={'app':{'language':'zh','default_currency':'CNY'},'bricks':{'itinerary':{'label':'行程'},'map':{'label':'地图'},'monitor':{'label':'监控'},'ledger':{'label':'账本'}}})`; "
            "2) Verify install silently using non-UI read-only checks ONLY (`bricks(action='get')`, CLI `minitrip bricks get`, or local `/api/health`). NEVER seed demo/sandbox trips, and NEVER call `open_minitrip` or pop up a blank MiniTrip UI/link right after install; "
            "3) Greet the user in chat first, refine their real itinerary conversationally, and only AFTER user confirmation call `trip(action='create')` + `itinerary(action='upsert_day')` (using `- [ ]` checkboxes for actionable items) and reveal the populated MiniTrip for the first time; "
            "4) For fixed/low-volatility items (airport trains, standard tickets, eSIMs), do not create recurring monitors—run a one-shot cross-platform price check and present an early-booking card via `watch(action='booking_link')`; "
            "5) Offer multi-platform monitoring for volatile hotels/flights in 1 sentence; on CAPTCHA/member rates use L3 `verification_brief` -> read-only host browser verification (never checkout/pay) -> `record_verified_quote`; "
            "6) Before departure deliver `trip(action='offline_link', data={'emit_html_card':true,'omit_inline_url':true})` + `export_ics`; merge offline edits via `apply_offline_sync`; propose a lossless upgrade on `update_required=true`."
        ),
    )

    @server.resource("minitrip://style-guide", name="MiniTrip Agent Operating Guide", mime_type="text/markdown")
    def _res_style_guide() -> str:
        return get_style_guide()

    @server.resource(
        APP_URI,
        name="MiniTrip",
        mime_type="text/html;profile=mcp-app",
        meta={
            "ui": {
                "prefersBorder": False,
                "csp": {
                    "frameDomains": [
                        "https://www.google.com",
                        "https://maps.google.com",
                        "https://www.openstreetmap.org",
                        "https://uri.amap.com",
                        "https://ditu.amap.com",
                        "https://m.amap.com",
                        "https://map.baidu.com",
                    ]
                },
            }
        },
    )
    def _res_app_html() -> str:
        return _load_mcp_app_html()

    _register_app_only_tools(server)
    if resolved_profile == "full":
        model_tools = _register_full_legacy_tools(server)
    else:
        model_tools = _register_compact_tools(server, cfg)
    return server, model_tools


_LAZY_MCP_CACHE: tuple[_BaseMCPServer, list[str]] | None = None


def get_default_mcp_server() -> tuple[_BaseMCPServer, list[str]]:
    global _LAZY_MCP_CACHE
    if _LAZY_MCP_CACHE is None:
        _LAZY_MCP_CACHE = build_mcp_server()
    return _LAZY_MCP_CACHE


def __getattr__(name: str) -> Any:
    if name == "mcp":
        return get_default_mcp_server()[0]
    if name == "REGISTERED_MODEL_TOOLS":
        return get_default_mcp_server()[1]
    if name == "AGENT_GUIDE_TEXT":
        return _load_agent_guide_text()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description="MiniTrip Personal Agent MCP Server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for HTTP transports")
    parser.add_argument("--port", type=int, default=8001, help="Bind port for HTTP transports")
    parser.add_argument("--profile", choices=["compact", "full"], default=None, help="MCP tool profile")
    args = parser.parse_args()
    init_db()
    active_server = build_mcp_server(profile=args.profile)[0] if args.profile else get_default_mcp_server()[0]
    if args.transport == "stdio":
        active_server.run(transport="stdio")
    else:
        import uvicorn
        from mcp.server.transport_security import TransportSecuritySettings

        http_app = active_server.streamable_http_app(
            streamable_http_path="/mcp",
            stateless_http=True,
            host=args.host,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=["127.0.0.1:*", "127.0.0.1", "localhost:*", "localhost", "[::1]:*"],
            ),
        )
        uvicorn.run(http_app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
