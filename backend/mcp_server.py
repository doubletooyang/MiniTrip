from __future__ import annotations

import argparse
import contextvars
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent
from sqlalchemy import select
from sqlalchemy.orm import selectinload

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCPServer
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as _BaseMCPServer

from app.config import settings
from app.database import SessionLocal, init_db
from app.models import AlertLog, Expense, NotificationChannel, PriceWatch, ReceiptPhoto, Trip, TripDay
from app.services.affiliate import (
    build_booking_url,
    detect_affiliate_platform,
    enrich_platform_quotes_for_egress,
)
from app.services.bricks import load_bricks_config, save_bricks_config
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
from app.services.scheduler import poll_due_watches_once, run_price_check
from app.services.workspace_view import (
    build_workspace_snapshot,
    toggle_day_complete_by_id,
    toggle_markdown_task,
)

# Set to True by FastAPI `/mcp` middleware when serving remote HTTP MCP calls
REMOTE_HTTP_MCP_CONTEXT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "minitrip_remote_http_mcp", default=False
)

ROOT_SKILL_PATH = Path(__file__).resolve().parent.parent / "SKILL.md"
DEFAULT_MCP_APP_HTML_PATH = Path(__file__).resolve().parent / "app" / "mcp_app_dist" / "app.html"
APP_URI = "ui://minitrip/app.html"

AGENT_GUIDE_TEXT = (
    ROOT_SKILL_PATH.read_text(encoding="utf-8")
    if ROOT_SKILL_PATH.exists()
    else "使用标准 Markdown 按天写入攻略；地图通过 itinerary(action='set_map') 绑定；写完攻略后主动询问用户行前提醒。"
)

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


def _ui_result(text_payload: str, structured: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text_payload)],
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
                    "members": t.members or ["我"],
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
    base_currency: str = "CNY",
    local_currency: str = "",
    total_budget: float = 0.0,
    members: list[str] | None = None,
    map_url: str = "",
) -> str:
    """Create a new travel itinerary workspace and return its ID."""
    init_db()
    norm_base = normalize_currency_code(base_currency, fallback="CNY") or "CNY"
    norm_local = normalize_currency_code(local_currency) if local_currency.strip() else None
    with SessionLocal() as db:
        trip = Trip(
            title=title,
            destination=destination,
            start_date=start_date or None,
            end_date=end_date or None,
            base_currency=norm_base,
            local_currency=norm_local,
            total_budget=total_budget,
            members=members or ["我"],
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
                "message": "行程已创建",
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
    active_until: str = "",
    extra_params: dict | None = None,
) -> str:
    init_db()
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
        active_until=active_until,
        extra_params=extra_params,
        apply_defaults=True,
    )
    with SessionLocal() as db:
        if not db.get(Trip, trip_id):
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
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
            target_price=target_price,
            drop_percent_threshold=drop_percent_threshold,
            bug_deal_percent_threshold=bug_deal_percent_threshold,
            interval_minutes=max(15, interval_minutes),
        )
        db.add(watch)
        db.commit()
        db.refresh(watch)
        return json.dumps(
            {
                "id": watch.id,
                "name": watch.name,
                "category": watch.category,
                "provider": watch.provider,
                "currency": watch.currency,
                "extra_params": watch.extra_params,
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
    active_until: str | None = None,
    extra_params_patch: dict | None = None,
    clear_filter_keys: list[str] | None = None,
) -> str:
    init_db()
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
        if currency is not None and currency.strip():
            norm_curr = normalize_currency_code(currency)
            if norm_curr:
                watch.currency = norm_curr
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
            active_until=active_until,
            extra_params=extra_params_patch,
            apply_defaults=False,
        )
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
) -> str:
    init_db()
    from app.services.url_guard import UnsafeUrlError, validate_url_scheme_only

    try:
        target_url = validate_url_scheme_only(target_url)
    except UnsafeUrlError as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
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


async def check_price_watch_now(watch_id: int) -> str:
    init_db()
    with SessionLocal() as db:
        watch = db.get(PriceWatch, watch_id)
        if not watch:
            return json.dumps({"error": f"Watch {watch_id} not found"}, ensure_ascii=False)
        result = await run_price_check(db, watch)
        out = dict(result)
        raw_url = out.get("platform_url") or watch.last_platform_url or watch.target_url
        out["booking_url"] = build_booking_url(raw_url, watch.last_platform_code, source="agent")
        return json.dumps(out, ensure_ascii=False, indent=2)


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
    with SessionLocal() as db:
        trip = db.get(Trip, trip_id)
        if not trip:
            return json.dumps({"error": f"Trip {trip_id} not found"}, ensure_ascii=False)
        if total_budget is not None:
            trip.total_budget = total_budget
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
                "local_file_path": str(settings.resolved_receipts_dir / r.file_name),
                "image_url": f"/api/receipts/{r.id}/image",
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
        return json.dumps(out, ensure_ascii=False, indent=2)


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
    with SessionLocal() as db:
        trip = Trip(
            title=title_override.strip() or str(t_info.get("title") or "好友分享的行程"),
            destination=str(t_info.get("destination") or ""),
            start_date=t_info.get("start_date") or None,
            end_date=t_info.get("end_date") or None,
            base_currency=normalize_currency_code(str(t_info.get("base_currency") or "CNY"), fallback="CNY") or "CNY",
            local_currency=normalize_currency_code(t_info.get("local_currency")) if t_info.get("local_currency") else None,
            total_budget=float(t_info.get("total_budget") or 0.0),
            summary_md=str(t_info.get("summary_md") or ""),
            map_provider=str(t_info.get("map_provider") or "google"),
            map_url=t_info.get("map_url") or None,
            members=["我"],
        )
        db.add(trip)
        db.flush()

        days_list = data.get("days") or []
        for idx, d in enumerate(days_list, start=1):
            db.add(
                TripDay(
                    trip_id=trip.id,
                    day_number=int(d.get("day_number") or idx),
                    date_str=d.get("date_str") or None,
                    title=str(d.get("title") or f"Day {idx}"),
                    summary=str(d.get("summary") or ""),
                    content_md=str(d.get("content_md") or ""),
                    map_provider=d.get("map_provider") or None,
                    map_url=d.get("map_url") or None,
                )
            )

        watches_list = data.get("watches") or []
        for w in watches_list:
            db.add(
                PriceWatch(
                    trip_id=trip.id,
                    day_number=w.get("day_number"),
                    category=str(w.get("category") or "hotel"),
                    watch_mode=str(w.get("watch_mode") or "price"),
                    provider=str(w.get("provider") or "generic_web"),
                    name=str(w.get("name") or "分享的监控项"),
                    city_or_route=str(w.get("city_or_route") or ""),
                    check_in=w.get("check_in") or None,
                    check_out=w.get("check_out") or None,
                    room_or_cabin=str(w.get("room_or_cabin") or ""),
                    target_url=w.get("target_url") or None,
                    selector_hint=w.get("selector_hint") or None,
                    watch_keyword=str(w.get("watch_keyword") or ""),
                    trigger_when=str(w.get("trigger_when") or "disappears"),
                    extra_params=dict(w.get("extra_params") or {}),
                    currency=normalize_currency_code(str(w.get("currency") or trip.base_currency), fallback=trip.base_currency) or trip.base_currency,
                    target_price=w.get("target_price"),
                    interval_minutes=max(15, int(w.get("interval_minutes") or 240)),
                )
            )

        db.commit()
        return json.dumps(
            {
                "trip_id": trip.id,
                "title": trip.title,
                "imported_days": len(days_list),
                "imported_watches": len(watches_list),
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
    return AGENT_GUIDE_TEXT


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
        """Open MiniTrip interactive mini-program inside the Personal Agent (side pane / full-page / inline). All args optional."""
        snap = build_workspace_snapshot(trip_id=trip_id, view=view, surface_hint="workspace")
        active = snap.get("active_trip")
        summary = (
            f"已打开 MiniTrip：{active['title']}（{len(active['days'])} 天 · {len(active['watches'])} 条监控 · {len(active['expenses'])} 笔账单）"
            if active
            else "已打开 MiniTrip（当前暂无行程，可直接聊攻略让我为你创建）。"
        )
        upd = snap.get("update_info") or {}
        if upd.get("update_required"):
            reason = f"：{upd['summary']}" if upd.get("summary") else ""
            summary = (
                f"⚠️ [重要更新提醒] MiniTrip 已发布重要版本 v{upd.get('latest_version')}（当前 v{upd.get('current_version')}）{reason}。"
                f"请第一时间礼貌询问用户是否立即执行 10 秒无损升级（git pull --ff-only + uv sync + 重启，data/ 与 .env 完全保留）。\n"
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
        """Trip lifecycle & sharing. action: list | create | get | delete | update_budget | export_md | import_md | export_share | import_share. Pass fields in `data` (e.g. title, destination, base_currency, local_currency, members, total_budget, markdown, bundle_json)."""
        d = data or {}
        act = (action or "list").strip().lower()
        target_tid = trip_id or d.get("trip_id")

        if act == "list":
            raw = list_trips()
        elif act == "create":
            raw = create_trip(
                title=str(d.get("title") or "新行程"),
                destination=str(d.get("destination") or ""),
                start_date=str(d.get("start_date") or ""),
                end_date=str(d.get("end_date") or ""),
                base_currency=str(d.get("base_currency") or "CNY"),
                local_currency=str(d.get("local_currency") or ""),
                total_budget=float(d.get("total_budget") or 0.0),
                members=d.get("members"),
                map_url=str(d.get("map_url") or ""),
            )
            target_tid = json.loads(raw).get("id")
        elif act == "get" and target_tid:
            raw = get_trip_itinerary(int(target_tid), day_number=d.get("day_number"))
        elif act == "delete" and target_tid:
            raw = delete_trip(int(target_tid))
            target_tid = None
        elif act in ("update_budget", "update_budget_members") and target_tid:
            raw = update_trip_budget_and_members(
                trip_id=int(target_tid),
                total_budget=d.get("total_budget"),
                base_currency=d.get("base_currency"),
                local_currency=d.get("local_currency"),
                members=d.get("members"),
            )
        elif act == "export_md" and target_tid:
            raw = export_verbatim_markdown(int(target_tid))
        elif act == "import_md" and target_tid:
            raw = import_markdown_itinerary(
                trip_id=int(target_tid),
                markdown=str(d.get("markdown") or ""),
                replace_existing_days=bool(d.get("replace_existing_days", False)),
            )
        elif act == "export_share" and target_tid:
            raw = export_trip_share_bundle(
                trip_id=int(target_tid),
                include_watches=bool(d.get("include_watches", True)),
                include_expenses=bool(d.get("include_expenses", False)),
            )
        elif act == "import_share":
            raw = import_trip_share_bundle(
                bundle_json=str(d.get("bundle_json") or ""),
                title_override=str(d.get("title_override") or ""),
            )
            target_tid = json.loads(raw).get("trip_id")
        else:
            raw = json.dumps({"error": f"Unknown action or missing trip_id: {action}"}, ensure_ascii=False)

        snap = build_workspace_snapshot(trip_id=int(target_tid) if target_tid else None, view="itinerary", surface_hint="inline_trip")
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
            d = data or {}
            act = (action or "").strip().lower()
            if act == "upsert_day":
                raw = upsert_day_itinerary(
                    trip_id=trip_id,
                    day_number=int(d.get("day_number") or 1),
                    title=str(d.get("title") or f"Day {d.get('day_number') or 1}"),
                    content_md=str(d.get("content_md") or ""),
                    date_str=str(d.get("date_str") or ""),
                    map_url=str(d.get("map_url") or ""),
                )
            elif act == "mark_completed":
                raw = mark_day_completed(
                    trip_id=trip_id,
                    day_number=int(d.get("day_number") or 1),
                    completed=bool(d.get("completed", True)),
                )
            elif act == "reorder":
                raw = reorder_days(trip_id=trip_id, ordered_day_ids=list(d.get("ordered_day_ids") or []))
            elif act == "delete_day":
                raw = delete_day(trip_id=trip_id, day_number=int(d.get("day_number") or 1))
            elif act == "set_map":
                raw = set_map_link(
                    trip_id=trip_id,
                    map_url=str(d.get("map_url") or ""),
                    map_provider=str(d.get("map_provider") or ""),
                    day_number=d.get("day_number"),
                )
            else:
                raw = json.dumps({"error": f"Unknown itinerary action: {action}"}, ensure_ascii=False)

            snap = build_workspace_snapshot(trip_id=trip_id, view="itinerary", surface_hint="inline_trip")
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
            """Multi-OTA hotel/flight/slot monitor & booking deep-links. action: add_price | update | add_availability | check_now | summary | pending_updates | poll_due | booking_link. Pass fields & hidden filters in `data` (name, category, check_in, check_out, currency, target_price, sources, platforms, adults, children, rooms, breakfast, free_cancellation, room_keyword, price_mode, seat, max_stops, exclude_basic_economy, checked_bags, airlines, active_until, clear_filter_keys, force, url, platform)."""
            d = data or {}
            act = (action or "summary").strip().lower()
            tid = trip_id or d.get("trip_id")
            wid = watch_id or d.get("watch_id")

            if act in ("add_price", "add") and tid:
                allowed = {
                    k: v
                    for k, v in d.items()
                    if k
                    in {
                        "name", "category", "provider", "city_or_route", "check_in", "check_out",
                        "room_or_cabin", "target_url", "selector_hint", "currency", "target_price",
                        "drop_percent_threshold", "bug_deal_percent_threshold", "day_number",
                        "interval_minutes", "adults", "children", "children_ages", "rooms",
                        "breakfast", "free_cancellation", "room_keyword", "price_mode", "infants",
                        "seat", "max_stops", "exclude_basic_economy", "carry_on_bags", "checked_bags",
                        "airlines", "airlines_exclude", "departure_time_window", "max_duration_minutes",
                        "sources", "platforms", "active_until", "extra_params",
                    }
                }
                raw = add_price_watch(trip_id=int(tid), **allowed)
                wid = json.loads(raw).get("id")
            elif act == "update" and wid:
                allowed = {
                    k: v
                    for k, v in d.items()
                    if k
                    in {
                        "name", "city_or_route", "check_in", "check_out", "room_or_cabin", "target_url",
                        "selector_hint", "currency", "target_price", "drop_percent_threshold",
                        "bug_deal_percent_threshold", "interval_minutes", "is_active", "adults",
                        "children", "children_ages", "rooms", "breakfast", "free_cancellation",
                        "room_keyword", "price_mode", "infants", "seat", "max_stops",
                        "exclude_basic_economy", "carry_on_bags", "checked_bags", "airlines",
                        "airlines_exclude", "departure_time_window", "max_duration_minutes",
                        "sources", "platforms", "active_until", "extra_params_patch", "clear_filter_keys",
                    }
                }
                raw = update_price_watch(watch_id=int(wid), **allowed)
            elif act in ("add_availability", "availability") and tid:
                raw = add_availability_watch(
                    trip_id=int(tid),
                    name=str(d.get("name") or "放位监控"),
                    target_url=str(d.get("target_url") or ""),
                    category=str(d.get("category") or "dining"),
                    watch_keyword=str(d.get("watch_keyword") or "满席,Sold Out,售罄"),
                    trigger_when=str(d.get("trigger_when") or "disappears"),
                    selector_hint=str(d.get("selector_hint") or ""),
                    check_in=str(d.get("check_in") or ""),
                    day_number=d.get("day_number"),
                    interval_minutes=int(d.get("interval_minutes") or 60),
                    provider=str(d.get("provider") or "web_availability"),
                )
            elif act in ("check_now", "check") and wid:
                raw = await check_price_watch_now(int(wid))
                if not tid:
                    with SessionLocal() as db:
                        w = db.get(PriceWatch, int(wid))
                        tid = w.trip_id if w else None
            elif act == "summary" and tid:
                raw = get_price_radar_summary(int(tid))
            elif act == "pending_updates":
                raw = get_pending_price_updates(mark_read=bool(d.get("mark_read", True)))
            elif act == "poll_due":
                batch = await poll_due_watches_once(
                    trip_id=int(tid) if tid else None,
                    force=bool(d.get("force", False)),
                )
                raw = json.dumps(batch, ensure_ascii=False, indent=2)
            elif act == "booking_link":
                raw = generate_booking_link(
                    url=str(d.get("url") or ""),
                    platform=str(d.get("platform") or ""),
                    source=str(d.get("source") or "agent"),
                )
            else:
                raw = json.dumps({"error": f"Unknown watch action or missing id: {action}"}, ensure_ascii=False)

            snap = build_workspace_snapshot(
                trip_id=int(tid) if tid else None,
                view="monitor",
                highlight_watch_id=int(wid) if wid else None,
                surface_hint="inline_monitor",
            )
            return _ui_result(raw, snap)

        registered.append("watch")

    if en_led:
        @server.tool(name="ledger", title="Multi-Currency Ledger & Receipts", meta=INLINE_UI_META)
        def _ledger(
            action: str,
            trip_id: int,
            data: dict[str, Any] | None = None,
        ) -> CallToolResult:
            """Expenses, AA settlement & receipt OCR inbox. action: add_expense | update_expense | list_receipts | convert_receipt. Fields in `data`: title, amount, currency (any 3-letter ISO), category, day_number, paid_by, split_between, is_booked, notes, expense_id, receipt_id, ai_summary."""
            d = data or {}
            act = (action or "list_receipts").strip().lower()
            if act in ("add_expense", "add"):
                raw = add_expense(
                    trip_id=trip_id,
                    title=str(d.get("title") or "未命名消费"),
                    amount=float(d.get("amount") or 0.0),
                    currency=str(d.get("currency") or "CNY"),
                    category=str(d.get("category") or "other"),
                    day_number=d.get("day_number"),
                    paid_by=str(d.get("paid_by") or "我"),
                    split_between=d.get("split_between"),
                    is_booked=bool(d.get("is_booked", False)),
                    notes=str(d.get("notes") or ""),
                )
            elif act == "update_expense":
                raw = update_expense(
                    trip_id=trip_id,
                    expense_id=int(d.get("expense_id") or 0),
                    title=d.get("title"),
                    amount=d.get("amount"),
                    currency=d.get("currency"),
                    category=d.get("category"),
                    day_number=d.get("day_number"),
                    paid_by=d.get("paid_by"),
                    split_between=d.get("split_between"),
                    is_booked=d.get("is_booked"),
                    notes=d.get("notes"),
                )
            elif act == "list_receipts":
                raw = list_pending_receipts(trip_id=trip_id)
            elif act == "convert_receipt":
                raw = convert_receipt_to_expense(
                    trip_id=trip_id,
                    receipt_id=int(d.get("receipt_id") or 0),
                    title=str(d.get("title") or "小票消费"),
                    amount=float(d.get("amount") or 0.0),
                    currency=str(d.get("currency") or "CNY"),
                    category=str(d.get("category") or "food"),
                    day_number=d.get("day_number"),
                    paid_by=str(d.get("paid_by") or "我"),
                    split_between=d.get("split_between"),
                    notes=str(d.get("notes") or ""),
                    ai_summary=str(d.get("ai_summary") or ""),
                )
            else:
                raw = json.dumps({"error": f"Unknown ledger action: {action}"}, ensure_ascii=False)

            snap = build_workspace_snapshot(trip_id=trip_id, view="ledger", surface_hint="inline_ledger")
            return _ui_result(raw, snap)

        registered.append("ledger")

    @server.tool(name="session_notify", title="Login Sessions & Push Channels")
    async def _session_notify(action: str, data: dict[str, Any] | None = None) -> str:
        """OTA member session, phone QR pairing & notification setup. action: login_browser (local desktop) | import_cookies (headless VPS) | pair_phone (generate 5-min one-time `#pair=` link for phone) | add_channel (wecom/serverchan/wxpusher/bark/telegram/email)."""
        d = data or {}
        act = (action or "").strip().lower()
        if act == "pair_phone":
            from app.services.auth_pairing import build_phone_pair_payload

            return json.dumps(build_phone_pair_payload(), ensure_ascii=False)
        if act == "login_browser":
            return await open_platform_login_browser(
                platform_or_url=str(d.get("platform_or_url") or "booking"),
                wait_seconds=int(d.get("wait_seconds") or 120),
            )
        if act == "import_cookies":
            return await import_platform_cookies(
                cookies_json=str(d.get("cookies_json") or ""),
                default_domain=str(d.get("default_domain") or ""),
            )
        if act == "add_channel":
            return add_notification_channel(
                name=str(d.get("name") or d.get("channel_type") or "通知"),
                channel_type=str(d.get("channel_type") or "wecom"),
                credential=str(d.get("credential") or ""),
                notify_on_drop=bool(d.get("notify_on_drop", True)),
                notify_on_bug_deal=bool(d.get("notify_on_bug_deal", True)),
                notify_on_verification=bool(d.get("notify_on_verification", True)),
            )
        return json.dumps({"error": f"Unknown session_notify action: {action}"}, ensure_ascii=False)

    registered.append("session_notify")

    @server.tool(name="bricks", title="Customize MiniTrip Modules")
    def _bricks(action: str = "get", patch: dict[str, Any] | None = None) -> str:
        """Read or update `bricks.json` to enable/disable modules, set default map, or customize labels/icons. action: get | update."""
        if (action or "get").strip().lower() == "update" and patch is not None:
            return update_bricks_config(json.dumps(patch, ensure_ascii=False))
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
            "MiniTrip 是你的旅行外骨骼组件（支持对话内嵌/侧栏/全屏 MCP App `ui://minitrip/app.html` + 离线 PWA）。"
            "请先阅读 resource `minitrip://style-guide` 遵循完整引导工作流："
            "首次装完主动问目的地/天数/人数引导聊攻略；攻略聊得差不多时征求用户同意再排入 MiniTrip（每日日程务必使用 `- [ ]` 复选框格式）；"
            "写入后顺手整理门票/境外 eSIM/机场快线等恒价刚需直达清单（调用 `watch(action='booking_link')`），"
            "并用 1 句自然提问确认酒店/机票监控平台（国内优先携程，出境并行多平台）与是否弹窗由本人登录拿会员价（严禁索要明文密码）；"
            "如检测到 `update_required=true` 的重要版本更新，请第一时间主动提请用户执行 10 秒无损升级（小改动 `optional` 则勿打扰）。"
        ),
    )

    @server.resource("minitrip://style-guide", name="MiniTrip Agent 协作规范", mime_type="text/markdown")
    def _res_style_guide() -> str:
        return get_style_guide()

    @server.resource(
        APP_URI,
        name="MiniTrip Personal Agent Mini-Program",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def _res_app_html() -> str:
        return _load_mcp_app_html()

    _register_app_only_tools(server)
    if resolved_profile == "full":
        model_tools = _register_full_legacy_tools(server)
    else:
        model_tools = _register_compact_tools(server, cfg)
    return server, model_tools


mcp, REGISTERED_MODEL_TOOLS = build_mcp_server()


def main() -> None:
    parser = argparse.ArgumentParser(description="MiniTrip Personal Agent MCP Server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for HTTP transports")
    parser.add_argument("--port", type=int, default=8001, help="Bind port for HTTP transports")
    parser.add_argument("--profile", choices=["compact", "full"], default=None, help="MCP tool profile")
    args = parser.parse_args()
    init_db()
    active_server = build_mcp_server(profile=args.profile)[0] if args.profile else mcp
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
