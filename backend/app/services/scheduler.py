from __future__ import annotations

import asyncio
import logging
import math
import random
from datetime import date, datetime, timedelta, timezone
from typing import Any

from urllib.parse import quote_plus, urlencode

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import AlertLog, PriceSnapshot, PriceWatch, Trip
from app.providers import get_provider
from app.providers.base import NoMatchingInventoryError, VerificationRequiredError
from app.services.affiliate import build_alert_clickout, build_booking_url
from app.services.anomaly import evaluate_price_change
from app.services.bricks import (
    detect_travel_region,
    get_monitor_mode,
    get_platform_prefs,
    load_bricks_config,
    resolve_preferred_platforms,
)
from app.services.fx_live import get_live_rate_async
from app.services.notifier import dispatch_alert_async, emit_agent_webhook_async
from app.services.url_guard import is_authenticated_ota_url, validate_verified_quote_source_url

logger = logging.getLogger(__name__)
scheduler = AsyncIOScheduler()

# Concurrency locks prevent duplicate checks / duplicate push alerts when Scheduler,
# REST API, MCP, and CLI trigger polling simultaneously.
_POLL_LOCK = asyncio.Lock()
_WATCH_LOCKS: dict[int, asyncio.Lock] = {}


def _get_watch_lock(watch_id: int) -> asyncio.Lock:
    lock = _WATCH_LOCKS.get(watch_id)
    if lock is None:
        lock = asyncio.Lock()
        _WATCH_LOCKS[watch_id] = lock
    return lock


async def run_price_check(db: Session, watch: PriceWatch) -> dict:
    """Executes a single polite price check under a per-watch async lock, stores winning
    lowest-price OTA platform + URL, evaluates 3-tier alerts, and dispatches notifications
    without blocking the FastAPI event loop.
    """
    async with _get_watch_lock(watch.id):
        return await _run_price_check_locked(db, watch)


_PLATFORM_DISPLAY_NAMES: dict[str, str] = {
    "ctrip": "携程",
    "trip": "Trip.com",
    "booking": "Booking",
    "agoda": "Agoda",
    "fliggy": "飞猪",
    "meituan": "美团",
    "google_flights": "Google Flights",
    "google_hotels": "Google Hotels",
    "train_12306": "12306",
    "official": "官方渠道",
}

_PLATFORM_DISTILL_HINTS: dict[str, str] = {
    "ctrip": "直达详情页核对整段含税总价（确认是否显示黑钻/铂金会员价），只看匹配房型与免费取消/早餐标签；如遇滑块或登录扫码立即暂停交由用户。",
    "trip": "核对币种与整段含税总价（含税费及其他费用），避开划线原价；记下匹配房型/航班号及退改政策。",
    "booking": "只读房型报价表（忽略评论与周边推荐），注意是否显示「+ 税费及其他费用」——若有必须相加计入整段含税总价，并核对 Genius 会员标签。",
    "agoda": "警惕默认税前单晚起价！必须切换或展开查看最终「含税及服务费整段总价」再回写。",
    "fliggy": "核对是否登录 88VIP / 平台会员价与券后实付整段总价；遇滑块或 App 专属券时请提示用户发 App 报价截图一键入库。",
    "meituan": "优先在手机 App 核对真实含税券后价，可直接发截图由 Agent 多模态读图写入。",
    "google_flights": "核对直飞/中转、舱位与是否含托运行李（排除无行李基础经济舱），读取最终往返/单程含税总价。",
    "official": "进入官网详情页或结算前一步，核对最终含税实付总价与退改规则。",
}


def _calc_watch_nights(check_in: str | None, check_out: str | None) -> int:
    if not check_in or not check_out:
        return 1
    try:
        return max(1, (date.fromisoformat(check_out[:10]) - date.fromisoformat(check_in[:10])).days)
    except ValueError:
        return 1


def _is_canonical_detail_url(url: str, platform_code: str) -> bool:
    low = (url or "").lower()
    if not low.startswith(("http://", "https://")):
        return False
    if platform_code == "booking":
        return "/hotel/" in low
    if platform_code == "ctrip":
        return "hotelid=" in low or "/hotels/detail" in low
    if platform_code == "trip":
        return "hotel-detail" in low or "hotelid=" in low or "midpolicyid=" in low
    if platform_code == "google_flights":
        return "/travel/flights/booking" in low or "tfs=" in low
    if platform_code == "agoda":
        return "/hotel/" in low or (".html" in low and "/search" not in low)
    return "/search" not in low and "/list" not in low


def _build_hotel_search_deeplink(platform_code: str, watch: PriceWatch) -> str | None:
    extra = watch.extra_params or {}
    adults = max(1, int(extra.get("adults") or 2))
    rooms = max(1, int(extra.get("rooms") or 1))
    curr = (watch.currency or "CNY").upper()
    ci = (watch.check_in or "").strip()
    co = (watch.check_out or "").strip()
    nights = _calc_watch_nights(ci, co)
    city = (watch.city_or_route or "").strip()
    name = (watch.name or "").strip()
    if city and name and city.lower() in name.lower():
        kw = name
    elif city and name and name.lower() in city.lower():
        kw = city
    else:
        kw = " ".join(x for x in (city, name) if x).strip() or name

    if platform_code == "ctrip":
        params = {"keyword": kw, "adult": str(adults), "crn": str(rooms), "curr": curr}
        if ci:
            params["checkin"] = ci
        if co:
            params["checkout"] = co
        return f"https://hotels.ctrip.com/hotels/list?{urlencode(params)}"
    if platform_code == "trip":
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in kw)
        params = {
            "keyword": kw,
            "adult": str(adults),
            "crn": str(rooms),
            "curr": curr,
            "barCurr": curr,
            "locale": "zh-CN" if has_cjk else "en-US",
        }
        if ci:
            params["checkIn"] = ci
        if co:
            params["checkOut"] = co
        return f"https://www.trip.com/hotels/list?{urlencode(params)}"
    if platform_code == "booking":
        # Keep search URL free of `nflt` filters: Booking search demotes valid properties into
        # "partial match" sections when `nflt=fc=2;mealplan=1` is applied on hotel-name queries.
        # Verify breakfast & free cancellation strictly inside the canonical `#hprt-table` detail page.
        params = {"ss": kw, "group_adults": str(adults), "no_rooms": str(rooms), "selected_currency": curr}
        if ci:
            params["checkin"] = ci
        if co:
            params["checkout"] = co
        return f"https://www.booking.com/searchresults.html?{urlencode(params)}"
    if platform_code == "agoda":
        params = {
            "textToSearch": kw,
            "los": str(nights),
            "rooms": str(rooms),
            "adults": str(adults),
            "currencyCode": curr,
        }
        if ci:
            params["checkIn"] = ci
        return f"https://www.agoda.com/search?{urlencode(params)}"
    if platform_code == "fliggy":
        return f"https://hotel.fliggy.com/hotel_list3.htm?keywords={quote_plus(kw)}"
    return None


def build_host_verification_request(
    watch: PriceWatch,
    trip: Trip | None = None,
    *,
    include_distill_script: bool = True,
) -> dict[str, Any]:
    """Build a compact Browser-First verification plan so any Personal Agent (Antigravity, OpenAI Dots,
    Claude Duet, Cursor, OpenClaw) can jump straight to pre-dated detail/search URLs on the user's
    preferred 1-2 platforms, distill candidate cards in 5ms, read true tax-included member rates,
    and write back via `record_verified_quote`.
    """
    from app.providers.google_hotels import _collect_hotel_sources, _inject_hotel_dates_into_url
    from app.services.browser_runtime import build_runtime_hints
    from app.services.price_distiller import build_price_distiller_js, extract_target_keywords

    bricks_cfg = load_bricks_config()
    prefs = get_platform_prefs(bricks_cfg)
    extra = dict(watch.extra_params or {})

    region = str(extra.get("region") or "").strip().lower()
    if region not in ("domestic", "intl"):
        region = detect_travel_region(
            destination=trip.destination if trip else "",
            title=trip.title if trip else "",
            city_or_route=watch.city_or_route or "",
            name=watch.name or "",
        )

    exec_mode = str(extra.get("execution_mode") or "").strip().lower()
    if exec_mode not in ("agent_browser", "hybrid", "script"):
        exec_mode = "script" if watch.watch_mode == "availability" else get_monitor_mode(bricks_cfg)

    explicit_plats = extra.get("platforms") if isinstance(extra.get("platforms"), list) else None
    preferred_plats = resolve_preferred_platforms(
        category=watch.category,
        region=region,
        bricks_cfg=bricks_cfg,
        explicit_platforms=explicit_plats,
    )

    canonical_map = extra.get("canonical_urls") if isinstance(extra.get("canonical_urls"), dict) else {}
    urls: list[dict[str, Any]] = []
    seen_u: set[str] = set()
    covered_plats: set[str] = set()

    def _add_url(plat_name: str, plat_code: str, raw_url: str, *, is_canonical: bool = False) -> None:
        u = (raw_url or "").strip()
        if not u or u in seen_u:
            return
        seen_u.add(u)
        covered_plats.add(plat_code)
        urls.append(
            {
                "platform": plat_name or _PLATFORM_DISPLAY_NAMES.get(plat_code, plat_code or "官网"),
                "platform_code": plat_code,
                "url": u,
                "is_canonical_detail": is_canonical or _is_canonical_detail_url(u, plat_code),
                "distill_hint": _PLATFORM_DISTILL_HINTS.get(plat_code, _PLATFORM_DISTILL_HINTS["official"]),
            }
        )

    if watch.category == "hotel":
        # 1. Saved canonical detail URLs take top priority (1-click straight to room table!)
        for p_code in preferred_plats:
            saved_u = canonical_map.get(p_code)
            if isinstance(saved_u, str) and saved_u.strip():
                _add_url(
                    _PLATFORM_DISPLAY_NAMES.get(p_code, p_code),
                    p_code,
                    _inject_hotel_dates_into_url(saved_u.strip(), watch),
                    is_canonical=True,
                )
        # 2. Explicit watch sources / target_url
        for src in _collect_hotel_sources(watch):
            p_code = str(src.get("platform_code") or "official").lower()
            if p_code in covered_plats:
                continue
            _add_url(
                str(src.get("platform") or _PLATFORM_DISPLAY_NAMES.get(p_code, p_code)),
                p_code,
                _inject_hotel_dates_into_url(src["url"], watch),
            )
        # 3. Pre-compiled search deep-links for any preferred platform still missing a URL
        for p_code in preferred_plats:
            if p_code in covered_plats:
                continue
            dl = _build_hotel_search_deeplink(p_code, watch)
            if dl:
                _add_url(_PLATFORM_DISPLAY_NAMES.get(p_code, p_code), p_code, dl, is_canonical=False)
    elif watch.category == "flight":
        from app.providers.google_flights import GoogleFlightsProvider

        # 1. Prioritize saved canonical flight booking/drawer URLs (e.g. Google Flights booking?tfs= or Trip midpolicyid=)
        for p_code in preferred_plats:
            saved_u = canonical_map.get(p_code)
            if isinstance(saved_u, str) and saved_u.strip():
                _add_url(
                    _PLATFORM_DISPLAY_NAMES.get(p_code, p_code),
                    p_code,
                    saved_u.strip(),
                    is_canonical=True,
                )

        gf = GoogleFlightsProvider()
        try:
            origin, dest = gf._parse_route(watch)
            plat_map = {
                "google_flights": (
                    "Google Flights",
                    "google_flights",
                    gf._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out, watch=watch),
                ),
                "trip": ("Trip.com", "trip", gf._build_trip_flights_url(watch, origin, dest)),
                "ctrip": ("携程", "ctrip", gf._build_ctrip_flights_url(watch, origin, dest)),
                "amadeus": (
                    "Google Flights",
                    "google_flights",
                    gf._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out, watch=watch),
                ),
            }
            for p_key in preferred_plats:
                if p_key in covered_plats:
                    continue
                entry = plat_map.get(p_key)
                if entry:
                    _add_url(entry[0], entry[1], entry[2], is_canonical=True)
        except Exception:
            if watch.target_url:
                _add_url(
                    watch.last_platform or "机票页",
                    watch.last_platform_code or "google_flights",
                    watch.target_url,
                )
        if not urls and watch.target_url:
            _add_url(
                watch.last_platform or "机票页",
                watch.last_platform_code or "google_flights",
                watch.target_url,
            )
    elif watch.target_url:
        _add_url(
            watch.last_platform or "官网",
            watch.last_platform_code or "official",
            watch.target_url,
        )

    is_avail = watch.watch_mode == "availability"
    nights = _calc_watch_nights(watch.check_in, watch.check_out) if watch.category == "hotel" else None
    checklist: dict[str, Any] = {
        "watch_mode": watch.watch_mode or "price",
        "currency": (watch.currency or "CNY").upper(),
        "check_in": watch.check_in,
        "check_out": watch.check_out,
        "must_be_tax_included": not is_avail,
        "must_be_full_stay_total": (watch.category == "hotel" and not is_avail and (extra.get("price_mode") or "total_tax_included") != "per_night"),
        "exclude_strikethrough_original_price": not is_avail,
    }
    if nights is not None:
        checklist["nights"] = nights
    if is_avail:
        checklist["watch_keyword"] = watch.watch_keyword
        checklist["trigger_when"] = watch.trigger_when
        if watch.selector_hint:
            checklist["selector_hint"] = watch.selector_hint
    if watch.category == "hotel":
        checklist["price_mode"] = extra.get("price_mode") or "total_tax_included"
        for k in ("adults", "children", "children_ages", "rooms", "breakfast", "free_cancellation", "room_keyword"):
            if extra.get(k) is not None and extra.get(k) != "":
                checklist[k] = extra[k]
    elif watch.category == "flight":
        for k in (
            "adults",
            "children",
            "infants",
            "seat",
            "max_stops",
            "exclude_basic_economy",
            "carry_on_bags",
            "checked_bags",
            "airlines",
            "airlines_exclude",
            "departure_time_window",
            "max_duration_minutes",
        ):
            if extra.get(k) is not None and extra.get(k) != "":
                checklist[k] = extra[k]

    callback_hint = (
        "watch(action='record_verified_quote', watch_id=..., data={is_available: true|false, state_text: '...', url: '...', notify: true})"
        if is_avail
        else (
            "watch(action='record_verified_quote', watch_id=..., data={"
            "price, base_price, tax_and_fees, currency, platform, platform_code, url, "
            "tax_included: true, is_full_stay_total: true, nights, room_name, has_breakfast, "
            "free_cancellation, member_tier, tax_text, evidence_snippet, card_selector, card_fingerprint, "
            "source_type: 'agent_browser'|'network_json'|'app_screenshot', confirmed_double_check: false, notify: true})"
        )
    )
    target_keywords = extract_target_keywords(
        name=watch.name or "",
        city_or_route=watch.city_or_route or "",
        room_or_cabin=watch.room_or_cabin or "",
        extra_params=extra,
    )
    extraction_hints = extra.get("extraction_hints") if isinstance(extra.get("extraction_hints"), dict) else {}
    primary_plat = (urls[0]["platform_code"] if urls else (preferred_plats[0] if preferred_plats else ""))
    active_hint = extraction_hints.get(primary_plat) if isinstance(extraction_hints.get(primary_plat), dict) else None
    hints_by_platform: dict[str, Any] = {
        str(k): dict(v) for k, v in extraction_hints.items() if isinstance(v, dict)
    }
    if watch.category == "hotel":
        # Strict watch filters always override remembered rate attributes so the distiller ranks /
        # validates the right rate plan (e.g. breakfast-included + free-cancellation) among same-room rates.
        from app.providers.google_hotels import _parse_bool_opt

        strict_bf = _parse_bool_opt(extra.get("breakfast"))
        strict_fc = _parse_bool_opt(extra.get("free_cancellation"))
        if strict_bf is not None or strict_fc is True:
            active_hint = dict(active_hint or {})
            targets = [active_hint] + list(hints_by_platform.values())
            for h in targets:
                if strict_bf is not None:
                    h["rate_breakfast"] = strict_bf
                if strict_fc is True:
                    h["rate_free_cancel"] = True
    brief_out: dict[str, Any] = {
        "watch_id": watch.id,
        "trip_id": watch.trip_id,
        "name": watch.name,
        "category": watch.category,
        "watch_mode": watch.watch_mode or "price",
        "region": region,
        "execution_mode": exec_mode,
        "platforms": preferred_plats,
        "platform_prefs_configured": bool(prefs.get("configured", False)),
        "loyalty_notes": str(prefs.get("loyalty_notes") or ""),
        "nights": nights,
        "target_price": watch.target_price,
        "last_price": watch.last_price,
        "target_keywords": target_keywords,
        "extraction_hints": extraction_hints,
        "urls": urls,
        "checklist": checklist,
        "runtime_hints": build_runtime_hints(category=watch.category, platform_codes=preferred_plats),
        "playbook_ref": "references/browser_price_playbook.md",
        "callback_action": callback_hint,
    }
    if include_distill_script and not is_avail:
        brief_out["distill_script"] = build_price_distiller_js(
            category=watch.category,
            keywords=target_keywords,
            max_cards=10,
            extraction_hint=active_hint,
            hints_by_platform=hints_by_platform,
        )
    return brief_out


def build_due_verification_batch(
    *,
    trip_id: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Return all due active watches as pre-compiled Agent Browser verification plans
    without invoking fragile scrapers (ideal for Personal Agent `/schedule` or Cron sweeps).
    """
    from app.services.price_distiller import build_price_distiller_js

    now = datetime.now(timezone.utc)
    today = date.today()
    due_briefs: list[dict[str, Any]] = []
    skipped_not_due = 0
    expired_count = 0

    with SessionLocal() as db:
        stmt = select(PriceWatch).where(PriceWatch.is_active.is_(True))
        if trip_id is not None:
            stmt = stmt.where(PriceWatch.trip_id == trip_id)
        active_watches = list(db.scalars(stmt))
        trips_cache: dict[int, Trip | None] = {}

        for watch in active_watches:
            if _is_watch_expired(watch, today=today):
                until_raw = (watch.extra_params or {}).get("active_until")
                watch.is_active = False
                watch.status = "expired"
                watch.last_error = f"监控已到达截止日期 ({until_raw})，已自动停止"
                db.commit()
                expired_count += 1
                continue

            if not force:
                due_delta = timedelta(minutes=watch.interval_minutes)
                last_dt = watch.last_checked_at
                if last_dt is not None and last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if last_dt is not None and (now - last_dt) < due_delta:
                    skipped_not_due += 1
                    continue

            if watch.trip_id not in trips_cache:
                trips_cache[watch.trip_id] = db.get(Trip, watch.trip_id)
            due_briefs.append(
                build_host_verification_request(
                    watch,
                    trip=trips_cache[watch.trip_id],
                    include_distill_script=False,
                )
            )

    bricks_cfg = load_bricks_config()
    prefs = get_platform_prefs(bricks_cfg)
    categories = sorted({str(b.get("category") or "hotel") for b in due_briefs if b.get("watch_mode") != "availability"})
    distill_scripts = {
        cat: build_price_distiller_js(category=cat if cat in ("hotel", "flight") else "hotel", keywords=[], max_cards=12)
        for cat in (categories or ["hotel"])
    }
    return {
        "schema": "minitrip.agent_verify_batch.v1",
        "generated_at": now.isoformat(),
        "due_count": len(due_briefs),
        "skipped_not_due": skipped_not_due,
        "expired_count": expired_count,
        "platform_prefs_configured": bool(prefs.get("configured", False)),
        "platform_prefs": prefs,
        "playbook_ref": "references/browser_price_playbook.md",
        # Back-compat generic script (hotel); `distill_scripts` has one generic script per due category.
        # For keyword ranking + self-healing cache hints, call `verification_brief` for the specific watch.
        "distill_script": distill_scripts.get("hotel") or build_price_distiller_js(category="hotel", keywords=[], max_cards=12),
        "distill_scripts": distill_scripts,
        "watches": due_briefs,
    }


async def record_verified_quote(
    db: Session,
    watch: PriceWatch,
    *,
    price: float | None = None,
    currency: str | None = None,
    platform: str = "会员核验",
    platform_code: str = "",
    source_url: str | None = None,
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
) -> dict:
    """Validate and persist a host-agent-verified quote or availability state (e.g. from Meta Muse /
    OpenAI Dots / Claude Duet logged-in cloud browser) under strict accuracy, domain-trust & filter invariants.
    Never re-activates manually paused watches and never pushes external alerts without opt-in + verified URL.
    """
    async with _get_watch_lock(watch.id):
        if not isinstance(notify, bool):
            raise ValueError("notify 必须为布尔值（true/false）")

        extra = dict(watch.extra_params or {})

        # Availability / slot watch write-back path (no price required)
        if watch.watch_mode == "availability":
            if not isinstance(is_available, bool):
                raise ValueError("放位/预约监控回写必须明确提供布尔值 `is_available`（true=已放位，false=暂无放位）")
            allowed_urls_av: list[str | None] = [
                watch.target_url,
                watch.last_platform_url,
                watch.lowest_platform_url,
            ]
            clean_url_av = watch.last_platform_url or watch.target_url
            if source_url and source_url.strip():
                clean_url_av = validate_verified_quote_source_url(
                    source_url,
                    allowed_urls=allowed_urls_av,
                    allow_known_ota=False,
                )
            from app.providers.generic_web import _infer_platform_from_url

            inferred_name, inferred_code = _infer_platform_from_url(clean_url_av or "")
            plat_name = (platform or "").strip() or inferred_name
            plat_code = (platform_code or "").strip().lower() or inferred_code

            now = datetime.now(timezone.utc)
            prev_avail = watch.is_available
            was_active = bool(watch.is_active)
            was_paused_for_verification = (not was_active) and (
                watch.status == "paused_verification" or bool(extra.get("paused_by_verification"))
            )
            final_state = (state_text or note or ("宿主浏览器核验：已检测到放位！" if is_available else "宿主浏览器核验：暂无放位")).strip()
            final_state = f"{final_state} ({verified_by})"[:295]

            if was_active or was_paused_for_verification:
                watch.status = "ok"
                watch.last_error = None
                if was_paused_for_verification:
                    extra["paused_by_verification"] = True
            watch.is_available = is_available
            watch.last_state_text = final_state
            watch.last_checked_at = now
            watch.last_platform = plat_name
            watch.last_platform_code = plat_code
            watch.last_platform_url = clean_url_av
            extra.pop("pending_scripted_drop", None)
            extra.pop("agent_queued_at", None)
            watch.extra_params = extra
            db.commit()

            alert_triggered = False
            severity: str | None = None
            if notify and is_available and not prev_avail and (was_active or was_paused_for_verification):
                alert_triggered = True
                severity = "availability"
                clickout = build_booking_url(clean_url_av, plat_code, source="alert")
                title = f"🎉 [放位/预约提醒] {watch.name}"
                msg = f"{final_state}\n直达链接：{clickout or '无链接'}"
                await dispatch_alert_async(
                    severity="availability",
                    title=title,
                    message=msg,
                    watch_id=watch.id,
                    extra_webhook_data={
                        "watch_id": watch.id,
                        "trip_id": watch.trip_id,
                        "name": watch.name,
                        "is_available": True,
                        "state_text": final_state,
                        "booking_url": clickout,
                        "verified_by": verified_by,
                    },
                )
            return {
                "watch_id": watch.id,
                "status": watch.status,
                "watch_mode": "availability",
                "is_available": is_available,
                "state_text": final_state,
                "platform": plat_name,
                "platform_url": clean_url_av,
                "booking_url": build_booking_url(clean_url_av, plat_code, source="pwa"),
                "alert_triggered": alert_triggered,
                "severity": severity,
                "message": final_state,
            }

        if price is None or isinstance(price, bool):
            raise ValueError("报价金额必须为大于 0 的有效数字（不能为布尔值或空）")
        try:
            raw_price = float(price)
        except (TypeError, ValueError) as exc:
            raise ValueError("报价金额必须为有效数字") from exc
        if not math.isfinite(raw_price) or raw_price <= 0 or raw_price > 10_000_000:
            raise ValueError("报价金额必须为大于 0 且合理的有限数字")

        # Deterministic decomposed math verification (offloads arithmetic from small models!)
        math_verified = False
        parsed_base: float | None = None
        parsed_tax: float | None = None
        if base_price is not None:
            if isinstance(base_price, bool):
                raise ValueError("base_price 必须为有效数字")
            parsed_base = float(base_price)
            if not math.isfinite(parsed_base) or parsed_base <= 0:
                raise ValueError("base_price 必须为大于 0 的有限数字")
        if tax_and_fees is not None:
            if isinstance(tax_and_fees, bool):
                raise ValueError("tax_and_fees 必须为有效数字")
            parsed_tax = float(tax_and_fees)
            if not math.isfinite(parsed_tax) or parsed_tax < 0:
                raise ValueError("tax_and_fees 必须为大于等于 0 的有限数字")

        if parsed_base is not None and parsed_tax is not None:
            expected_sum = round(parsed_base + parsed_tax, 2)
            tol = max(5.0, raw_price * 0.03)
            if abs(expected_sum - raw_price) > tol:
                diff = round(raw_price - expected_sum, 2)
                raise ValueError(
                    f"拆账数学验算不通过：房费/票面 {parsed_base:,.2f} + 税费 {parsed_tax:,.2f} = {expected_sum:,.2f}，"
                    f"但提交的总价 price={raw_price:,.2f}（差额 {diff:+,.2f}）。请核对是否漏加税费/机建燃油或抄错数字。"
                )
            math_verified = True
        elif parsed_base is not None and parsed_base > raw_price * 1.03:
            raise ValueError(
                f"拆账验算不通过：税前价 base_price={parsed_base:,.2f} 高于含税总价 price={raw_price:,.2f}，"
                f"请核对是否把划线原价或税后总价填反了。"
            )

        if not isinstance(tax_included, bool):
            raise ValueError("tax_included 必须为布尔值（true/false）")
        if has_breakfast is not None and not isinstance(has_breakfast, bool):
            raise ValueError("has_breakfast 必须为布尔值或 null")
        if free_cancellation is not None and not isinstance(free_cancellation, bool):
            raise ValueError("free_cancellation 必须为布尔值或 null")

        def _extra_bool(val: Any) -> bool | None:
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                low = val.strip().lower()
                if low == "true":
                    return True
                if low == "false":
                    return False
            return None

        if watch.category == "hotel":
            if tax_included is False:
                raise ValueError("酒店监控要求含税整段总价（tax_included=true），已拒绝写入税前价以保持准确度。")
            price_mode_req = str(extra.get("price_mode") or "total_tax_included").strip().lower()
            if price_mode_req != "per_night":
                if is_full_stay_total is False:
                    raise ValueError("该酒店监控要求整段入住含税总价（is_full_stay_total=true），已拒绝写入单晚报价。")
                if watch.check_in and watch.check_out and nights is not None:
                    expected_nights = _calc_watch_nights(watch.check_in, watch.check_out)
                    if int(nights) != expected_nights:
                        raise ValueError(
                            f"该酒店监控为 {expected_nights} 晚（{watch.check_in} ~ {watch.check_out}），"
                            f"但核验传入 nights={nights}，疑似误读单晚价或日期不符，请核对整段含税总价后重试。"
                        )
            req_bf = _extra_bool(extra.get("breakfast"))
            if req_bf is True and has_breakfast is not True:
                raise ValueError("该酒店监控严格要求含早餐，请明确核验并传入 has_breakfast=true（已拒绝不含早或未确认报价）。")
            if req_bf is False and has_breakfast is True:
                raise ValueError("该酒店监控要求不含早餐，已拒绝写入含早报价。")
            if _extra_bool(extra.get("free_cancellation")) is True and free_cancellation is not True:
                raise ValueError("该酒店监控严格要求免费取消，请明确核验并传入 free_cancellation=true（已拒绝不可退或未确认报价）。")
            req_room_kw = str(extra.get("room_keyword") or "").strip()
            if req_room_kw:
                from app.providers.google_hotels import _row_matches_room_keyword

                if not _row_matches_room_keyword(room_name.strip(), f"{room_name} {note}".strip(), req_room_kw):
                    raise ValueError(
                        f"该酒店监控严格限定房型关键词「{req_room_kw}」，请传入匹配的 room_name 或 note（已拒绝不匹配房型报价）。"
                    )
        elif watch.category == "flight":
            if tax_included is False:
                raise ValueError("机票监控要求含税全包总价（tax_included=true），已拒绝写入税前裸票价。")

        # Only trust watch-owned target/platform URLs & validated `sources`, NEVER untrusted `last_platform_quotes`
        allowed_urls: list[str | None] = [
            watch.target_url,
            watch.last_platform_url,
            watch.lowest_platform_url,
        ]
        for s in extra.get("sources") or []:
            if isinstance(s, dict) and s.get("url"):
                allowed_urls.append(str(s["url"]))

        is_custom_pinned = (
            watch.provider in ("generic_web", "web_availability")
            and bool(watch.target_url)
            and not is_authenticated_ota_url(watch.target_url)
        )
        allow_known_ota = (not is_custom_pinned) and (
            watch.category in ("hotel", "flight", "ticket", "train")
        )

        clean_url = watch.last_platform_url or watch.target_url
        if source_url and source_url.strip():
            clean_url = validate_verified_quote_source_url(
                source_url,
                allowed_urls=allowed_urls,
                allow_known_ota=allow_known_ota,
            )

        from app.providers.generic_web import _infer_platform_from_url

        inferred_name, inferred_code = _infer_platform_from_url(clean_url or "")
        plat_code = (platform_code or "").strip().lower() or inferred_code
        raw_plat = (platform or "").strip()
        if raw_plat and raw_plat != "会员核验":
            plat_name = raw_plat
        elif plat_code and plat_code in _PLATFORM_DISPLAY_NAMES:
            plat_name = _PLATFORM_DISPLAY_NAMES[plat_code]
        else:
            plat_name = raw_plat or inferred_name

        now = datetime.now(timezone.utc)
        target_curr = (watch.currency or currency or "CNY").upper()
        fetched_curr = (currency or target_curr).strip().upper()

        normalized_price = raw_price
        fx_note_suffix = ""
        if fetched_curr != target_curr:
            rate, _fx_date, _fx_src = await get_live_rate_async(fetched_curr, target_curr, allow_fallback=False)
            if rate is None or rate <= 0:
                raise ValueError(f"暂缺 {fetched_curr}→{target_curr} 实时汇率，已拒绝使用静态兜底汇率假换算以防误报。")
            normalized_price = round(raw_price * rate, 2)
            fx_note_suffix = f" · 原价 {raw_price:,.0f} {fetched_curr}（按当日参考汇率折算）"

        hist_rows = list(
            db.execute(
                select(PriceSnapshot.price, PriceSnapshot.platform_code)
                .where(
                    PriceSnapshot.watch_id == watch.id,
                    PriceSnapshot.currency == target_curr,
                )
                .order_by(PriceSnapshot.captured_at.desc())
                .limit(30)
            )
        )
        history = [float(p) for p, _ in hist_rows]
        same_plat_history = [float(p) for p, pc in hist_rows if plat_code and (pc or "").lower() == plat_code]
        eval_history = same_plat_history if len(same_plat_history) >= 5 else history

        # Sanity bound against forged/parse-corrupted extreme-low quotes AND step-down median poisoning
        # (shared with the scripted scraper path via `_anchor_floor_violation`).
        floor_err = _anchor_floor_violation(watch, normalized_price, history, target_curr)
        if floor_err:
            raise ValueError(f"核验报价 {floor_err}，已拒绝写入与推送。")

        # Entry-level model safety nets (run AFTER unbypassable forgery guard):
        # 1) Multi-night hotel nightly-rate trap radar (catches quoting 1 night instead of N nights)
        # 2) Sudden >=30% anomaly drop Double-Check Gate (prevents false "Big Drop" alerts on misreads)
        suspicious = None if confirmed_double_check else _detect_suspicious_drop(watch, normalized_price)
        if suspicious and suspicious["reason_code"] == "suspected_nightly_rate":
            prev_ref_price = suspicious["previous_price"]
            expected_nights = suspicious["expected_nights"]
            est_per_night = suspicious["estimated_per_night_prev"]
            return {
                "watch_id": watch.id,
                "status": "needs_double_check",
                **suspicious,
                "currency": target_curr,
                "alert_triggered": False,
                "message": (
                    f"拦截防误报：该酒店为 {expected_nights} 晚监控，上次含税总价 {prev_ref_price:,.0f} {target_curr}"
                    f"（约 {est_per_night:,.0f}/晚），本次提交的 {normalized_price:,.0f} {target_curr} "
                    f"高度疑似单晚均价而非 {expected_nights} 晚总价。请点开价格明细或截取目标卡片局部图确认全住期总价；"
                    f"若确认真为 {expected_nights} 晚总价，请带 confirmed_double_check=true 重新提交。"
                ),
            }
        if suspicious:
            prev_ref_price = suspicious["previous_price"]
            drop_pct_vs_prev = suspicious["drop_percent"]
            return {
                "watch_id": watch.id,
                "status": "needs_double_check",
                **suspicious,
                "currency": target_curr,
                "alert_triggered": False,
                "message": (
                    f"触发异常降幅二次复核闸门：新报价 {normalized_price:,.0f} {target_curr} 较上次 {prev_ref_price:,.0f} {target_curr} "
                    f"骤降 {drop_pct_vs_prev:.1f}%（≥30%）。高概率为单晚价、税前裸价、不含早/不可退房型、基础经济舱或字体加密误读。"
                    f"请点开价格明细/结算前页或截取目标卡片局部图二次确认无误后，带 confirmed_double_check=true 重新提交。"
                ),
            }

        if watch.baseline_price is None:
            watch.baseline_price = normalized_price

        prev_alerted = extra.get("last_alerted_price")
        prev_alerted_f = float(prev_alerted) if isinstance(prev_alerted, (int, float)) and prev_alerted > 0 else None
        decision = evaluate_price_change(
            new_price=normalized_price,
            currency=target_curr,
            baseline_price=watch.baseline_price,
            target_price=watch.target_price,
            drop_percent_threshold=watch.drop_percent_threshold,
            bug_deal_percent_threshold=watch.bug_deal_percent_threshold,
            historical_prices=eval_history,
            typical_low=watch.typical_low,
            last_alerted_price=prev_alerted_f,
        )

        bits = [f"{plat_name} 含税核验价"]
        if member_tier.strip():
            bits.append(member_tier.strip())
        if nights is not None and watch.category == "hotel":
            bits.append(f"{nights}晚总价")
        if room_name.strip():
            bits.append(room_name.strip())
        if has_breakfast is True:
            bits.append("含早")
        if free_cancellation is True:
            bits.append("免费取消")
        if tax_text.strip():
            bits.append(tax_text.strip())
        if note.strip():
            bits.append(note.strip())
        if source_type == "app_screenshot":
            bits.append("手机App截图")
        elif source_type == "network_json":
            bits.append("接口核验")
        bits.append(f"({verified_by})")
        final_note = f"{' · '.join(bits)}{fx_note_suffix}"

        db.add(
            PriceSnapshot(
                watch_id=watch.id,
                price=normalized_price,
                currency=target_curr,
                source_platform=plat_name,
                platform_code=plat_code,
                source_url=clean_url,
                typical_low=watch.typical_low,
                typical_high=watch.typical_high,
                is_anomaly=decision.is_anomaly,
                note=final_note[:295],
                captured_at=now,
            )
        )

        # Preserve user manual pause state: NEVER re-enable a manually paused watch automatically.
        # However, if the watch was auto-paused strictly due to anti-bot verification (`status == "paused_verification"`),
        # a legitimate host-verified quote clears the stuck `paused_verification` status and allows verified drop alerts!
        was_active = bool(watch.is_active)
        was_paused_for_verification = (not was_active) and (
            watch.status == "paused_verification" or bool(extra.get("paused_by_verification"))
        )
        if was_active or was_paused_for_verification:
            watch.status = "ok"
            watch.last_error = None
            if was_paused_for_verification:
                # Preserve marker so 2nd/3rd host-verified quotes keep working (cleared on manual pause/resume)
                extra["paused_by_verification"] = True
        watch.last_checked_at = now
        watch.last_price = normalized_price
        watch.last_platform = plat_name
        watch.last_platform_code = plat_code
        watch.last_platform_url = clean_url
        watch.currency = target_curr
        if watch.lowest_price is None or normalized_price < watch.lowest_price:
            watch.lowest_price = normalized_price
            watch.lowest_platform = plat_name
            watch.lowest_platform_url = clean_url

        # Merge into `last_platform_quotes` preserving pure merchant URLs; dedupe by platform code (fallback:
        # display name) and drop stale quotes so an old cheaper quote can't keep claiming `is_lowest`.
        quote_ttl = timedelta(hours=max(_QUOTE_TTL_MIN_HOURS, (int(watch.interval_minutes or 0) * 2) / 60))
        existing_quotes = []
        for q in extra.get("last_platform_quotes") or []:
            if not isinstance(q, dict):
                continue
            same_plat = (plat_code and q.get("platform_code") == plat_code) or q.get("platform") == plat_name
            if same_plat:
                continue
            q_at = _parse_iso_utc(q.get("captured_at"))
            if q_at is not None and now - q_at > quote_ttl:
                continue
            existing_quotes.append(q)
        new_q: dict[str, Any] = {
            "platform": plat_name,
            "platform_code": plat_code,
            "price": round(normalized_price, 2),
            "currency": target_curr,
            "orig_price": round(raw_price, 2),
            "orig_currency": fetched_curr,
            "url": clean_url,
            "status": "ok",
            "note": final_note[:140],
            "is_lowest": False,
            "verified_by_host_agent": True,
            "source_type": source_type or "agent_browser",
            "captured_at": now.isoformat(),
        }
        if member_tier.strip():
            new_q["member_tier"] = member_tier.strip()
        if nights is not None:
            new_q["nights"] = int(nights)
        if tax_text.strip():
            new_q["tax_text"] = tax_text.strip()
        if parsed_base is not None:
            new_q["base_price"] = round(parsed_base, 2)
        if parsed_tax is not None:
            new_q["tax_and_fees"] = round(parsed_tax, 2)
        if evidence_snippet.strip():
            new_q["evidence_snippet"] = evidence_snippet.strip()[:220]
        if confirmed_double_check:
            new_q["confirmed_double_check"] = True
        if math_verified:
            new_q["math_verified"] = True
        if card_selector.strip():
            new_q["card_selector"] = card_selector.strip()[:240]
        if card_fingerprint.strip():
            new_q["card_fingerprint"] = card_fingerprint.strip()[:200]
        evidence_matches = _evidence_mentions_price(evidence_snippet, raw_price)
        verification_confidence = (
            "high"
            if (
                math_verified
                or source_type in ("network_json", "app_screenshot")
                or (tax_included and evidence_matches)
            )
            else "medium"
        )
        new_q["verification_confidence"] = verification_confidence
        if evidence_snippet.strip() and not evidence_matches:
            new_q["evidence_price_mismatch"] = True
        merged_quotes = [new_q] + existing_quotes
        priced_qs = [q for q in merged_quotes if isinstance(q.get("price"), (int, float))]
        if priced_qs:
            min_p = min(float(q["price"]) for q in priced_qs)
            for q in merged_quotes:
                q["is_lowest"] = isinstance(q.get("price"), (int, float)) and abs(float(q["price"]) - min_p) < 0.01
        extra["last_platform_quotes"] = merged_quotes

        # Self-learning Canonical Detail URL + Stagehand-style Extraction Cache memory
        canonical_url_cached = False
        if clean_url and plat_code and _is_canonical_detail_url(clean_url, plat_code):
            c_map = dict(extra.get("canonical_urls") or {})
            c_map[plat_code] = clean_url
            extra["canonical_urls"] = c_map
            canonical_url_cached = True
        extraction_cache_saved = False
        if plat_code and (card_selector.strip() or room_name.strip() or card_fingerprint.strip()):
            hints_map = dict(extra.get("extraction_hints") or {})
            prev_hint = hints_map.get(plat_code) if isinstance(hints_map.get(plat_code), dict) else {}
            next_hint = dict(prev_hint)
            if card_selector.strip():
                next_hint["card_selector"] = card_selector.strip()[:240]
                # A new selector invalidates any fingerprint that described the previously cached card
                if card_fingerprint.strip():
                    next_hint["card_fingerprint"] = card_fingerprint.strip()[:200]
                else:
                    next_hint.pop("card_fingerprint", None)
            elif card_fingerprint.strip():
                next_hint["card_fingerprint"] = card_fingerprint.strip()[:200]
            if room_name.strip():
                next_hint["room_anchor"] = room_name.strip()[:120]
            # Remember the verified rate plan so the cache can tell apart same-room rates (breakfast / refundable)
            for hint_key, val in (("rate_breakfast", has_breakfast), ("rate_free_cancel", free_cancellation)):
                if isinstance(val, bool):
                    next_hint[hint_key] = val
                else:
                    next_hint.pop(hint_key, None)
            next_hint["hit_count"] = int(prev_hint.get("hit_count") or 0) + 1
            next_hint["last_verified_at"] = now.isoformat()
            hints_map[plat_code] = next_hint
            extra["extraction_hints"] = hints_map
            extraction_cache_saved = True
        if member_tier.strip():
            extra["last_member_tier"] = member_tier.strip()
        extra["last_source_type"] = source_type or "agent_browser"
        extra.pop("pending_scripted_drop", None)
        extra.pop("agent_queued_at", None)

        booking_url_pwa = build_booking_url(clean_url, plat_code, source="pwa")
        booking_url_agent = build_booking_url(clean_url, plat_code, source="agent")
        should_push = bool(
            notify
            and (was_active or was_paused_for_verification)
            and decision.should_notify
            and (clean_url or source_type == "app_screenshot")
        )
        if should_push:
            _mark_alerted(extra, normalized_price, now)
        elif not decision.in_alert_zone:
            _maybe_clear_alert_memory(extra, now)
        watch.extra_params = extra
        db.commit()
        if should_push and (clean_url or source_type == "app_screenshot"):
            if clean_url:
                # Re-verify URL trust right before external push dispatch
                validate_verified_quote_source_url(
                    clean_url,
                    allowed_urls=allowed_urls,
                    allow_known_ota=allow_known_ota,
                )
            prefix = "🔥 [Bug 价/大跳水]" if decision.severity == "bug_deal" else "📉 [降价提醒]"
            await dispatch_alert_async(
                severity=decision.severity,
                title=f"{prefix} {watch.name} → {normalized_price:,.0f} {target_curr} ({plat_name})",
                message=f"{decision.summary}\n{final_note}",
                watch_id=watch.id,
                extra_webhook_data={
                    "trip_id": watch.trip_id,
                    "price": normalized_price,
                    "currency": target_curr,
                    "platform": plat_name,
                    "booking_url": booking_url_agent,
                },
            )

        return {
            "watch_id": watch.id,
            "status": "ok",
            "is_active": was_active,
            "price": normalized_price,
            "currency": target_curr,
            "platform": plat_name,
            "platform_code": plat_code,
            "platform_url": clean_url,
            "booking_url": booking_url_pwa,
            "verified_by": verified_by,
            "source_type": source_type or "agent_browser",
            "member_tier": member_tier.strip() or None,
            "canonical_url_cached": canonical_url_cached,
            "extraction_cache_saved": extraction_cache_saved,
            "verification_confidence": verification_confidence,
            "math_verified": math_verified,
            "confirmed_double_check": bool(confirmed_double_check),
            "alert_triggered": should_push,
            "alert_candidate": decision.should_notify,
            "severity": decision.severity if decision.should_notify else None,
            "message": f"{decision.summary}{fx_note_suffix}",
        }


# ---------------------------------------------------------------------------
# Shared anti-false-alert gates (used by BOTH the host-verified write-back path and the scripted
# scraper path, so a single parse glitch can never fire a "Bug Deal" push on either path).
# ---------------------------------------------------------------------------
_SUSPICIOUS_DROP_PCT = 30.0
_SCRIPTED_CONFIRM_TOLERANCE = 0.03  # re-fetched price must be within ±3% of the pending suspicious price
_SCRIPTED_RECHECK_MINUTES = 10  # pending suspicious drops become due for a re-fetch after this delay


def _anchor_floor_violation(
    watch: PriceWatch,
    normalized_price: float,
    history: list[float],
    target_curr: str,
) -> str | None:
    """Return a reason string when the price is implausibly low, else None.

    1. Anchor against baseline_price, target_price, typical_low, and historical median (taking max so
       repeated lowball quotes cannot drag the anchor down).
    2. Enforce a currency-aware plausibility floor for hotels/flights even on brand-new watches.
    """
    hist_median = sorted(history)[len(history) // 2] if history else None
    anchors = [
        float(v)
        for v in (watch.baseline_price, watch.target_price, watch.typical_low, hist_median)
        if isinstance(v, (int, float)) and v > 0
    ]
    if anchors:
        ref_anchor = max(anchors)
        if normalized_price < ref_anchor * 0.25:
            return (
                f"{normalized_price:,.2f} {target_curr} 低于参考价（{ref_anchor:,.2f} {target_curr}）的 25%，"
                "疑似解析错误、漏算晚数/税费或异常伪造报价"
            )
    elif watch.category in ("hotel", "flight"):
        min_floor = 20.0 if target_curr in ("CNY", "JPY", "KRW", "TWD", "HKD", "THB") else 5.0
        if normalized_price < min_floor:
            return f"{normalized_price:,.2f} {target_curr} 低于酒店/机票最低合理阈值（{min_floor:g} {target_curr}）"
    return None


def _detect_suspicious_drop(watch: PriceWatch, normalized_price: float) -> dict[str, Any] | None:
    """Detect multi-night nightly-rate misreads and sudden >=30% drops vs the previous accepted price."""
    prev_ref_price = watch.last_price if (watch.last_price is not None and watch.last_price > 0) else watch.baseline_price
    if prev_ref_price is None or prev_ref_price <= 0:
        return None
    extra = watch.extra_params or {}
    expected_nights = _calc_watch_nights(watch.check_in, watch.check_out)
    if (
        watch.category == "hotel"
        and str(extra.get("price_mode") or "total_tax_included").strip().lower() != "per_night"
        and expected_nights >= 2
    ):
        est_per_night = prev_ref_price / expected_nights
        if (
            normalized_price < prev_ref_price * 0.65
            and est_per_night > 0
            and abs(normalized_price - est_per_night) / est_per_night <= 0.20
        ):
            return {
                "reason_code": "suspected_nightly_rate",
                "previous_price": prev_ref_price,
                "proposed_price": normalized_price,
                "expected_nights": expected_nights,
                "estimated_per_night_prev": round(est_per_night, 2),
            }
    drop_pct_vs_prev = (prev_ref_price - normalized_price) / prev_ref_price * 100.0
    if drop_pct_vs_prev >= _SUSPICIOUS_DROP_PCT:
        return {
            "reason_code": "sudden_drop_over_30pct",
            "previous_price": prev_ref_price,
            "proposed_price": normalized_price,
            "drop_percent": round(drop_pct_vs_prev, 1),
        }
    return None


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pending_drop_confirms(
    pending: Any,
    *,
    price: float,
    currency: str,
    now: datetime,
    interval_minutes: int,
) -> bool:
    """A suspicious scripted drop is confirmed when an independent later re-fetch returns the same
    price (±3%, same currency) within a bounded window."""
    if not isinstance(pending, dict):
        return False
    p_price = pending.get("price")
    if not isinstance(p_price, (int, float)) or p_price <= 0 or pending.get("currency") != currency:
        return False
    seen_at = _parse_iso_utc(pending.get("first_seen_at"))
    if seen_at is None:
        return False
    max_age = timedelta(minutes=max(int(interval_minutes or 0) * 2, 60) + 30)
    if now - seen_at > max_age:
        return False
    return abs(price - float(p_price)) / float(p_price) <= _SCRIPTED_CONFIRM_TOLERANCE


def _pending_recheck_due(watch: PriceWatch, now: datetime) -> bool:
    pending = (watch.extra_params or {}).get("pending_scripted_drop")
    if not isinstance(pending, dict):
        return False
    due_at = _parse_iso_utc(pending.get("recheck_after"))
    return due_at is not None and now >= due_at


# ---------------------------------------------------------------------------
# Alert memory (cooldown), comparability guards & evidence helpers
# ---------------------------------------------------------------------------
_ALERT_COOLDOWN_HOURS = 12  # leaving the alert zone does not reset the dedupe memory before this
_QUOTE_TTL_MIN_HOURS = 24  # other-platform verified quotes older than max(24h, 2x interval) are dropped
_UNVERIFIED_SCOPE_TOKENS = ("含税口径", "晚数口径")


def _mark_alerted(extra: dict[str, Any], price: float, now: datetime) -> None:
    extra["last_alerted_price"] = price
    extra["last_alerted_at"] = now.isoformat()


def _maybe_clear_alert_memory(extra: dict[str, Any], now: datetime) -> bool:
    """Clear dedupe memory after leaving the alert zone, but only once the cooldown has elapsed, so a
    price flapping around the threshold cannot re-push the same deal again and again."""
    if "last_alerted_price" not in extra:
        return False
    alerted_at = _parse_iso_utc(extra.get("last_alerted_at"))
    if alerted_at is not None and now - alerted_at < timedelta(hours=_ALERT_COOLDOWN_HOURS):
        return False
    extra.pop("last_alerted_price", None)
    extra.pop("last_alerted_at", None)
    return True


def _unreliable_platform_switch(watch: PriceWatch, result: Any) -> str:
    """Return a hold reason when the winning platform changed only because the previous winner produced
    no usable quote this round (lowest-of-a-different-subset is not a like-for-like price move)."""
    prev_code = (watch.last_platform_code or "").strip().lower()
    new_code = (getattr(result, "platform_code", "") or "").strip().lower()
    if not prev_code or not new_code or prev_code == new_code:
        return ""
    raw_meta = result.raw_meta if isinstance(getattr(result, "raw_meta", None), dict) else {}
    quotes = raw_meta.get("platform_quotes")
    if not isinstance(quotes, list) or not quotes:
        return ""
    prev_q = next(
        (q for q in quotes if isinstance(q, dict) and str(q.get("platform_code") or "").lower() == prev_code),
        None,
    )
    prev_ok = bool(
        prev_q
        and str(prev_q.get("status") or "ok").lower() == "ok"
        and isinstance(prev_q.get("price"), (int, float))
    )
    if prev_ok:
        return ""
    prev_name = watch.last_platform or prev_code
    return f"最低价平台由 {prev_name} 切换为 {getattr(result, 'source_platform', new_code)}，但 {prev_name} 本轮未取到报价，暂不推送以防误报"


def _evidence_mentions_price(snippet: str, price: float) -> bool:
    """True when the verbatim evidence line contains a currency-anchored amount matching the price (±1%)."""
    text = (snippet or "").strip()
    if not text or not price:
        return False
    from app.services.ota_json_extractor import _AMT_THEN_CUR_RE, _CUR_THEN_AMT_RE, _parse_amount_token

    for rx in (_CUR_THEN_AMT_RE, _AMT_THEN_CUR_RE):
        for m in rx.finditer(text):
            amt = _parse_amount_token(m.group(1))
            if amt and abs(amt - float(price)) / float(price) <= 0.01:
                return True
    return False


def _attach_fallback_quotes_from_exc(watch: PriceWatch, exc: Exception) -> None:
    fallback_quotes = getattr(exc, "platform_quotes", None)
    if not (isinstance(fallback_quotes, list) and fallback_quotes):
        return
    next_extra = dict(watch.extra_params or {})
    next_extra["last_platform_quotes"] = fallback_quotes
    watch.extra_params = next_extra
    if not watch.last_platform_url:
        first_q = next((q for q in fallback_quotes if isinstance(q, dict) and q.get("url")), None)
        if first_q:
            watch.last_platform_url = first_q.get("url")
            watch.last_platform = first_q.get("platform")
            watch.last_platform_code = first_q.get("platform_code")


async def _run_price_check_locked(db: Session, watch: PriceWatch) -> dict:
    now = datetime.now(timezone.utc)

    try:
        provider = get_provider(watch.provider)
        result = await provider.fetch_price(watch)
    except VerificationRequiredError as exc:
        _attach_fallback_quotes_from_exc(watch, exc)
        verif_extra = dict(watch.extra_params or {})
        verif_extra["paused_by_verification"] = True
        watch.extra_params = verif_extra
        watch.status = "paused_verification"
        watch.is_active = False
        watch.last_error = str(exc)
        watch.last_checked_at = now
        db.commit()

        verif_clickout = build_booking_url(
            watch.last_platform_url or watch.target_url,
            watch.last_platform_code,
            source="alert",
        )
        await dispatch_alert_async(
            severity="verification",
            title=f"⚠️ 监控已暂停（需人工验证）：{watch.name}",
            message=f"{exc}\n\n请手动检查后恢复监控：{verif_clickout or '无链接'}",
            watch_id=watch.id,
        )
        return {
            "watch_id": watch.id,
            "status": "paused_verification",
            "price": watch.last_price,
            "currency": watch.currency,
            "platform": watch.last_platform,
            "platform_url": watch.last_platform_url,
            "booking_url": build_booking_url(
                watch.last_platform_url or watch.target_url,
                watch.last_platform_code,
                source="pwa",
            ),
            "alert_triggered": True,
            "severity": "verification",
            "message": str(exc),
            "host_verification_request": build_host_verification_request(watch),
        }
    except NoMatchingInventoryError as exc:
        _attach_fallback_quotes_from_exc(watch, exc)
        prev_status = watch.status
        watch.status = "sold_out"
        watch.last_error = str(exc)
        watch.last_checked_at = now
        if prev_status != "sold_out":
            db.add(
                AlertLog(
                    watch_id=watch.id,
                    severity="agent_hint",
                    title=f"[条件房型/航班暂售罄] {watch.name}",
                    message=(
                        f"{exc}\n请由 Personal Agent 通知用户，并询问是否需要放宽后台筛选条件"
                        "（例如取消含早/免费取消/指定房型/直飞限制）。"
                    ),
                    channels_sent="Personal Agent 待提醒队列",
                    delivered=False,
                )
            )
            db.commit()
            await emit_agent_webhook_async(
                "watch.sold_out",
                {
                    "watch_id": watch.id,
                    "trip_id": watch.trip_id,
                    "name": watch.name,
                    "message": str(exc),
                },
            )
        else:
            db.commit()
        return {
            "watch_id": watch.id,
            "status": "sold_out",
            "price": watch.last_price,
            "currency": watch.currency,
            "platform": watch.last_platform,
            "platform_url": watch.last_platform_url,
            "alert_triggered": prev_status != "sold_out",
            "severity": "agent_hint" if prev_status != "sold_out" else None,
            "message": str(exc),
        }
    except Exception as exc:
        _attach_fallback_quotes_from_exc(watch, exc)
        watch.status = "error"
        watch.last_error = str(exc)
        watch.last_checked_at = now
        db.commit()
        return {
            "watch_id": watch.id,
            "status": "error",
            "price": watch.last_price,
            "currency": watch.currency,
            "platform": watch.last_platform,
            "platform_url": watch.last_platform_url,
            "booking_url": build_booking_url(
                watch.last_platform_url or watch.target_url,
                watch.last_platform_code,
                source="pwa",
            ),
            "alert_triggered": False,
            "severity": None,
            "message": str(exc),
        }

    resolved_url = result.source_url or watch.target_url

    # --- Mode B: Webpage Availability / Slot Reservation Monitor ---
    if watch.watch_mode == "availability":
        prev_available = watch.is_available
        now_available = bool(result.is_available)
        state_text = result.state_text or result.note or ("检测到可预约放位！" if now_available else "暂无放位")

        if result.raw_meta.get("digest") or result.raw_meta.get("had_sold_out_baseline"):
            extra = dict(watch.extra_params or {})
            if result.raw_meta.get("digest"):
                extra["last_digest"] = result.raw_meta["digest"]
            if result.raw_meta.get("had_sold_out_baseline"):
                extra["had_sold_out_baseline"] = True
            watch.extra_params = extra

        watch.status = "ok"
        watch.last_error = None
        watch.last_checked_at = now
        watch.last_platform = result.source_platform
        watch.last_platform_code = result.platform_code
        watch.last_platform_url = resolved_url
        watch.is_available = now_available
        watch.last_state_text = state_text

        db.add(
            PriceSnapshot(
                watch_id=watch.id,
                price=1.0 if now_available else 0.0,
                currency=watch.currency,
                source_platform=result.source_platform,
                platform_code=result.platform_code,
                source_url=resolved_url,
                is_anomaly=now_available,
                note=state_text,
                captured_at=now,
            )
        )
        db.commit()

        should_alert = now_available and (prev_available is not True)
        avail_booking_pwa = build_booking_url(resolved_url, result.platform_code, source="pwa")
        avail_booking_agent = build_booking_url(resolved_url, result.platform_code, source="agent")
        if should_alert:
            alert_url, alert_label = build_alert_clickout(
                resolved_url,
                result.platform_code,
                trip_id=watch.trip_id,
                watch_id=watch.id,
            )
            await dispatch_alert_async(
                severity="drop",
                title=f"🎉 [放位/预约提醒] {watch.name}",
                message=f"{state_text}\n目标日期：{watch.check_in or '未指定'}\n{alert_label}：{alert_url or '无链接'}",
                watch_id=watch.id,
                extra_webhook_data={
                    "trip_id": watch.trip_id,
                    "platform": result.source_platform,
                    "booking_url": avail_booking_agent,
                },
            )

        return {
            "watch_id": watch.id,
            "status": "ok",
            "price": None,
            "currency": watch.currency,
            "platform": result.source_platform,
            "platform_url": resolved_url,
            "booking_url": avail_booking_pwa,
            "is_available": now_available,
            "state_text": state_text,
            "alert_triggered": should_alert,
            "severity": "drop" if should_alert else None,
            "message": state_text,
        }

    # --- Mode A: Numeric Price Monitor ---
    if result.price is None:
        err_msg = result.note or "数据提供方未返回有效数值报价，已拒绝写入空价格。"
        watch.status = "error"
        watch.last_error = err_msg[:500]
        watch.last_checked_at = now
        db.commit()
        return {
            "watch_id": watch.id,
            "status": "error",
            "price": watch.last_price,
            "currency": (watch.currency or result.currency or "CNY").upper(),
            "platform": result.source_platform,
            "platform_url": resolved_url,
            "booking_url": build_booking_url(resolved_url, result.platform_code, source="pwa"),
            "alert_triggered": False,
            "severity": None,
            "message": err_msg,
        }

    # Guard against unverified multi-passenger per-person fallback quotes poisoning lowest_price / firing false Bug Deals!
    unverified_list = (result.raw_meta or {}).get("unverified_filters") if isinstance(result.raw_meta, dict) else None
    if isinstance(unverified_list, list) and any("多人总价口径" in str(u) for u in unverified_list):
        err_msg = (
            "仅获取到无法确认多人合计口径的单人页面报价，已拒绝写入史低或触发虚假降价告警"
            "（建议补充直连/GDS 平台或调用 verification_brief 由宿主云浏览器核验总价）。"
        )
        watch.status = "error"
        watch.last_error = err_msg
        watch.last_checked_at = now
        if isinstance(result.raw_meta, dict) and result.raw_meta.get("platform_quotes"):
            e_copy = dict(watch.extra_params or {})
            e_copy["last_platform_quotes"] = result.raw_meta["platform_quotes"]
            watch.extra_params = e_copy
        db.commit()
        return {
            "watch_id": watch.id,
            "status": "error",
            "price": watch.last_price,
            "currency": (watch.currency or result.currency or "CNY").upper(),
            "platform": result.source_platform,
            "platform_url": resolved_url,
            "booking_url": build_booking_url(resolved_url, result.platform_code, source="pwa"),
            "alert_triggered": False,
            "severity": None,
            "message": err_msg,
        }

    target_curr = (watch.currency or result.currency or "CNY").upper()
    fetched_curr = (result.currency or target_curr).upper()
    normalized_price = float(result.price)
    fx_note_suffix = ""
    if fetched_curr != target_curr:
        rate, _fx_date, _fx_src = await get_live_rate_async(fetched_curr, target_curr, allow_fallback=False)
        if rate is None or rate <= 0:
            err_msg = f"暂缺 {fetched_curr}→{target_curr} 实时汇率，已跳过换算与告警以防误报（原报价 {result.price:,.2f} {fetched_curr}）"
            watch.status = "error"
            watch.last_error = err_msg
            watch.last_checked_at = now
            db.commit()
            return {
                "watch_id": watch.id,
                "status": "error",
                "price": watch.last_price,
                "currency": target_curr,
                "platform": result.source_platform,
                "platform_url": resolved_url,
                "alert_triggered": False,
                "severity": None,
                "message": err_msg,
            }
        raw_orig = result.price
        normalized_price = round(raw_orig * rate, 2)
        fx_note_suffix = f" · 原价 {raw_orig:,.0f} {fetched_curr}（按当日参考汇率折算）"

    hist_rows = list(
        db.execute(
            select(PriceSnapshot.price, PriceSnapshot.platform_code)
            .where(
                PriceSnapshot.watch_id == watch.id,
                PriceSnapshot.currency == target_curr,
            )
            .order_by(PriceSnapshot.captured_at.desc())
            .limit(30)
        )
    )
    history = [float(p) for p, _ in hist_rows]
    res_plat_code = (result.platform_code or "").strip().lower()
    same_plat_history = [float(p) for p, pc in hist_rows if res_plat_code and (pc or "").lower() == res_plat_code]
    eval_history = same_plat_history if len(same_plat_history) >= 5 else history

    next_extra = dict(watch.extra_params or {})

    # --- Shared anti-false-alert gates (same invariants as the host-verified write-back path) ---
    # 1) Hard plausibility floor: never persist / alert on implausibly low scraped prices.
    floor_err = _anchor_floor_violation(watch, normalized_price, history, target_curr)
    if floor_err:
        err_msg = f"脚本抓价 {floor_err}，已拒绝写入与推送（建议由 Agent 按 verification_brief 核验真实含税总价）。"
        watch.status = "error"
        watch.last_error = err_msg[:500]
        watch.last_checked_at = now
        db.commit()
        return {
            "watch_id": watch.id,
            "status": "error",
            "reason_code": "below_anchor_floor",
            "price": watch.last_price,
            "rejected_price": normalized_price,
            "currency": target_curr,
            "platform": result.source_platform,
            "platform_url": resolved_url,
            "booking_url": build_booking_url(resolved_url, result.platform_code, source="pwa"),
            "alert_triggered": False,
            "severity": None,
            "message": err_msg,
            "host_verification_request": build_host_verification_request(watch),
        }

    # 2) Suspicious drop (nightly-rate misread / >=30% sudden drop): hold it as pending and only accept
    #    + alert after an independent re-fetch returns the same price (±3%) within a bounded window.
    confirm_note = ""
    suspicious = _detect_suspicious_drop(watch, normalized_price)
    if suspicious:
        pending = next_extra.get("pending_scripted_drop")
        if _pending_drop_confirms(
            pending,
            price=normalized_price,
            currency=target_curr,
            now=now,
            interval_minutes=watch.interval_minutes,
        ):
            confirm_note = f" · 异常降幅已经二次复抓确认（首次 {float(pending['price']):,.0f} {target_curr}）"
            next_extra.pop("pending_scripted_drop", None)
        else:
            prev_ref = float(suspicious["previous_price"])
            if suspicious["reason_code"] == "suspected_nightly_rate":
                why = (
                    f"该酒店为 {suspicious['expected_nights']} 晚监控，本次 {normalized_price:,.0f} {target_curr} "
                    f"接近上次总价 {prev_ref:,.0f} 的单晚均价，疑似误读单晚价"
                )
            else:
                why = (
                    f"本次 {normalized_price:,.0f} {target_curr} 较上次 {prev_ref:,.0f} {target_curr} "
                    f"骤降 {suspicious['drop_percent']:.1f}%（≥{_SUSPICIOUS_DROP_PCT:.0f}%）"
                )
            recheck_after = now + timedelta(minutes=_SCRIPTED_RECHECK_MINUTES)
            msg = (
                f"异常降幅待复核：{why}。已暂不写入历史、不推送，"
                f"将于约 {_SCRIPTED_RECHECK_MINUTES} 分钟后自动复抓（价格一致 ±{_SCRIPTED_CONFIRM_TOLERANCE * 100:.0f}% 才确认），"
                "也可由 Agent 按 verification_brief 立即核验。"
            )
            next_extra["pending_scripted_drop"] = {
                "price": normalized_price,
                "currency": target_curr,
                "platform": result.source_platform,
                "platform_code": result.platform_code,
                "url": resolved_url,
                "reason_code": suspicious["reason_code"],
                "previous_price": prev_ref,
                "first_seen_at": now.isoformat(),
                "recheck_after": recheck_after.isoformat(),
            }
            watch.extra_params = next_extra
            watch.last_error = msg[:500]
            watch.last_checked_at = now
            db.commit()
            return {
                "watch_id": watch.id,
                "status": "needs_double_check",
                **suspicious,
                "price": watch.last_price,
                "currency": target_curr,
                "platform": result.source_platform,
                "platform_url": resolved_url,
                "booking_url": build_booking_url(resolved_url, result.platform_code, source="pwa"),
                "recheck_after": recheck_after.isoformat(),
                "alert_triggered": False,
                "severity": None,
                "message": msg,
                "host_verification_request": build_host_verification_request(watch),
            }
    pending_cleared = next_extra.pop("pending_scripted_drop", None) is not None

    if watch.baseline_price is None:
        watch.baseline_price = normalized_price

    prev_alerted = next_extra.get("last_alerted_price")
    prev_alerted_f = float(prev_alerted) if isinstance(prev_alerted, (int, float)) and prev_alerted > 0 else None

    decision = evaluate_price_change(
        new_price=normalized_price,
        currency=target_curr,
        baseline_price=watch.baseline_price,
        target_price=watch.target_price,
        drop_percent_threshold=watch.drop_percent_threshold,
        bug_deal_percent_threshold=watch.bug_deal_percent_threshold,
        historical_prices=eval_history,
        typical_low=result.typical_low or watch.typical_low,
        last_alerted_price=prev_alerted_f,
    )

    # Scope / comparability guards: never push on quotes whose tax/nights scope is unverified, and hold
    # one poll when the winning platform switched only because the previous winner failed this round.
    raw_meta = result.raw_meta if isinstance(result.raw_meta, dict) else {}
    unverified_scope = [
        str(u) for u in (raw_meta.get("unverified_filters") or []) if any(k in str(u) for k in _UNVERIFIED_SCOPE_TOKENS)
    ]
    switch_note = _unreliable_platform_switch(watch, result)
    hold_reason = ""
    if decision.should_notify and unverified_scope:
        hold_reason = f"报价口径未核验（{'/'.join(unverified_scope)}），暂不推送，建议由 Agent 核验含税整段总价"
    elif decision.should_notify and switch_note:
        hold_reason = switch_note
    if hold_reason:
        decision.should_notify = False
        decision.notify_agent_hint = True
        decision.severity = "minor_change"
        decision.summary = f"{decision.summary}（{hold_reason}）"

    final_note = f"{result.note or decision.summary}{confirm_note}{fx_note_suffix}"
    snapshot = PriceSnapshot(
        watch_id=watch.id,
        price=normalized_price,
        currency=target_curr,
        source_platform=result.source_platform,
        platform_code=result.platform_code,
        source_url=resolved_url,
        typical_low=result.typical_low or watch.typical_low,
        typical_high=result.typical_high or watch.typical_high,
        is_anomaly=decision.is_anomaly,
        note=final_note[:295],
        captured_at=now,
    )
    db.add(snapshot)

    watch.status = "ok"
    watch.last_error = None
    watch.last_checked_at = now
    watch.last_price = normalized_price
    watch.last_platform = result.source_platform
    watch.last_platform_code = result.platform_code
    watch.last_platform_url = resolved_url
    watch.currency = target_curr
    if result.typical_low is not None:
        watch.typical_low = result.typical_low
    if result.typical_high is not None:
        watch.typical_high = result.typical_high
    if not unverified_scope and (watch.lowest_price is None or normalized_price < watch.lowest_price):
        watch.lowest_price = normalized_price
        watch.lowest_platform = result.source_platform
        watch.lowest_platform_url = resolved_url

    extra_changed = pending_cleared or bool(confirm_note)
    if isinstance(result.raw_meta, dict) and result.raw_meta.get("platform_quotes"):
        next_extra["last_platform_quotes"] = result.raw_meta["platform_quotes"]
        extra_changed = True
    if decision.should_notify:
        _mark_alerted(next_extra, normalized_price, now)
        extra_changed = True
    elif not decision.in_alert_zone and _maybe_clear_alert_memory(next_extra, now):
        extra_changed = True
    if extra_changed:
        watch.extra_params = next_extra

    db.commit()

    booking_url_pwa = build_booking_url(resolved_url, result.platform_code, source="pwa")
    booking_url_agent = build_booking_url(resolved_url, result.platform_code, source="agent")

    if decision.should_notify:
        prefix = "🔥 [Bug 价/大跳水]" if decision.severity == "bug_deal" else "📉 [降价提醒]"
        detail_lines = [
            decision.summary,
            f"监控标的：{watch.name}（最低价平台：{result.source_platform}）",
        ]
        if watch.check_in:
            date_span = f"{watch.check_in} ~ {watch.check_out}" if watch.check_out else watch.check_in
            detail_lines.append(f"日期：{date_span}")
        alert_url, alert_label = build_alert_clickout(
            resolved_url,
            result.platform_code,
            trip_id=watch.trip_id,
            watch_id=watch.id,
        )
        if alert_url:
            detail_lines.append(f"{alert_label}：{alert_url}")

        await dispatch_alert_async(
            severity=decision.severity,
            title=f"{prefix} {watch.name} → {normalized_price:,.0f} {target_curr} ({result.source_platform})",
            message="\n".join(detail_lines),
            watch_id=watch.id,
            extra_webhook_data={
                "trip_id": watch.trip_id,
                "price": normalized_price,
                "currency": target_curr,
                "platform": result.source_platform,
                "booking_url": booking_url_agent,
            },
        )
    elif decision.notify_agent_hint:
        db.add(
            AlertLog(
                watch_id=watch.id,
                severity="agent_hint",
                title=f"[小幅变动] {watch.name} → {normalized_price:,.0f} {target_curr}",
                message=decision.summary,
                channels_sent="Personal Agent 待提醒队列",
                delivered=False,
            )
        )
        db.commit()
        await emit_agent_webhook_async(
            "watch.agent_hint",
            {
                "watch_id": watch.id,
                "trip_id": watch.trip_id,
                "name": watch.name,
                "price": normalized_price,
                "currency": target_curr,
                "platform": result.source_platform,
                "booking_url": booking_url_agent,
                "summary": decision.summary,
            },
        )

    return {
        "watch_id": watch.id,
        "status": "ok",
        "price": normalized_price,
        "currency": target_curr,
        "platform": result.source_platform,
        "platform_url": resolved_url,
        "booking_url": booking_url_pwa,
        "alert_triggered": decision.should_notify,
        "severity": decision.severity if decision.should_notify else None,
        "message": f"{decision.summary}{fx_note_suffix}",
    }


def _is_watch_expired(watch: PriceWatch, today: date | None = None) -> bool:
    extra = watch.extra_params or {}
    until_raw = str(extra.get("active_until") or "").strip()
    if not until_raw:
        return False
    try:
        until_date = date.fromisoformat(until_raw[:10])
    except ValueError:
        return False
    return (today or date.today()) > until_date


async def poll_due_watches_once(
    *,
    trip_id: int | None = None,
    force: bool = False,
    agent_first: bool = False,
) -> dict:
    """Stateless single-pass polling entry point protected by `_POLL_LOCK`.
    Each watch is isolated in its own try/except so a single broken watch never aborts the batch.
    When `agent_first=True`, watches configured with `execution_mode == 'agent_browser'` are queued
    into `agent_verification_queue` with pre-compiled deep links instead of invoking fragile scrapers.
    """
    async with _POLL_LOCK:
        now = datetime.now(timezone.utc)
        today = date.today()
        checked_results: list[dict] = []
        major_alerts: list[dict] = []
        agent_hints: list[dict] = []
        sold_out_events: list[dict] = []
        verification_events: list[dict] = []
        agent_verification_queue: list[dict] = []
        skipped_not_due = 0
        expired_count = 0

        bricks_cfg = load_bricks_config()
        default_exec_mode = get_monitor_mode(bricks_cfg)
        with SessionLocal() as db:
            stmt = select(PriceWatch).where(PriceWatch.is_active.is_(True))
            if trip_id is not None:
                stmt = stmt.where(PriceWatch.trip_id == trip_id)
            active_watches = list(db.scalars(stmt))
            trips_cache: dict[int, Trip | None] = {}

            for watch in active_watches:
                w_id = watch.id
                w_trip_id = watch.trip_id
                w_name = watch.name
                try:
                    if _is_watch_expired(watch, today=today):
                        until_raw = (watch.extra_params or {}).get("active_until")
                        watch.is_active = False
                        watch.status = "expired"
                        watch.last_error = f"监控已到达截止日期 ({until_raw})，已自动停止"
                        db.commit()
                        expired_count += 1
                        logger.info("Auto-expired watch #%s (%s) after %s", w_id, w_name, until_raw)
                        continue

                    if not force and not _pending_recheck_due(watch, now):
                        jitter_min = random.randint(0, max(1, settings.default_jitter_seconds // 60))
                        due_delta = timedelta(minutes=watch.interval_minutes + jitter_min)
                        last_dt = watch.last_checked_at
                        if last_dt is not None and last_dt.tzinfo is None:
                            last_dt = last_dt.replace(tzinfo=timezone.utc)
                        if last_dt is not None and (now - last_dt) < due_delta:
                            skipped_not_due += 1
                            continue

                    w_mode = str((watch.extra_params or {}).get("execution_mode") or "").strip().lower() or default_exec_mode
                    if agent_first and watch.watch_mode == "price" and w_mode != "script":
                        # Don't hand the same watch to the agent again on every 10-minute poll while it
                        # is still working on it: re-queue at most once per min(interval, 60) minutes.
                        w_extra = dict(watch.extra_params or {})
                        queued_at = _parse_iso_utc(w_extra.get("agent_queued_at"))
                        requeue_after = timedelta(minutes=min(max(int(watch.interval_minutes or 60), 10), 60))
                        if not force and queued_at is not None and now - queued_at < requeue_after:
                            skipped_not_due += 1
                            continue
                        if w_trip_id not in trips_cache:
                            trips_cache[w_trip_id] = db.get(Trip, w_trip_id)
                        brief = build_host_verification_request(watch, trip=trips_cache[w_trip_id])
                        agent_verification_queue.append(brief)
                        w_extra["agent_queued_at"] = now.isoformat()
                        watch.extra_params = w_extra
                        db.commit()
                        continue

                    logger.info("Polling price check for watch #%s (%s)", w_id, w_name)
                    res = await run_price_check(db, watch)
                    enriched = {**res, "name": w_name, "trip_id": w_trip_id}
                    checked_results.append(enriched)

                    sev = res.get("severity")
                    if res.get("status") == "needs_double_check" and isinstance(res.get("host_verification_request"), dict):
                        # Suspicious scripted drop held for confirmation: also hand it to the Personal Agent
                        agent_verification_queue.append(res["host_verification_request"])
                    if res.get("status") == "sold_out":
                        sold_out_events.append(enriched)
                    elif res.get("status") == "paused_verification":
                        verification_events.append(enriched)
                    elif sev in ("drop", "bug_deal"):
                        major_alerts.append(enriched)
                    elif sev == "agent_hint" or "已留给 Personal Agent" in str(res.get("message") or ""):
                        agent_hints.append(enriched)
                except Exception as exc:
                    try:
                        db.rollback()
                        db.expire_all()
                    except Exception:
                        pass
                    logger.warning("Isolated poll failure on watch #%s (%s): %s", w_id, w_name, exc)
                    checked_results.append(
                        {
                            "watch_id": w_id,
                            "trip_id": w_trip_id,
                            "name": w_name,
                            "status": "error",
                            "alert_triggered": False,
                            "severity": None,
                            "message": str(exc),
                        }
                    )

        return {
            "schema": "minitrip.poll_batch.v1",
            "checked_at": now.isoformat(),
            "checked_count": len(checked_results),
            "agent_verification_count": len(agent_verification_queue),
            "skipped_not_due": skipped_not_due,
            "expired_count": expired_count,
            "major_alerts": major_alerts,
            "agent_hints": agent_hints,
            "sold_out": sold_out_events,
            "verification_required": verification_events,
            "agent_verification_queue": agent_verification_queue,
            "results": checked_results,
        }


async def poll_due_watches() -> None:
    await poll_due_watches_once(force=False)


def start_scheduler() -> None:
    if not settings.scheduler_enabled:
        return
    if not scheduler.running:
        scheduler.add_job(
            poll_due_watches,
            trigger="interval",
            minutes=10,
            id="minitrip_price_poller",
            replace_existing=True,
        )
        scheduler.start()


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
