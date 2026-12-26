"""Browser-Only Price & Availability Verification Coordinator.

MiniTrip v0.9.0 retired fragile headless OTA scrapers completely. All watches
(hotels, flights, AND timed ticket / restaurant availability slots) flow through
one unified, high-accuracy pipeline:
  1. `build_host_verification_request` / `build_due_verification_batch`:
     Compiles dated deep links (Ctrip / Google Flights protobuf `tfs` / Trip.com /
     Booking / Agoda / official booking pages), emits compact DOM distiller JS,
     and includes official 24x7 price-alert URLs as offline backup.
  2. Host Agent executes the check in its built-in browser (Antigravity) or host
     real Chrome/Edge (Codex via Chrome DevTools MCP / Playwright / local Chrome),
     or reads a user-supplied mobile App screenshot (`source_type="app_screenshot"`).
  3. `record_verified_quote`:
     Validates tax-included totals, arithmetic (`base_price + tax_and_fees`),
     nights/room/breakfast/cancellation constraints, live FX rates, URL trust,
     per-platform price history & anomaly/double-check gates, updates multi-platform
     comparison chips & lowest current price, and dispatches alerts cleanly.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import PriceSnapshot, PriceWatch, Trip
from app.services.affiliate import build_booking_url
from app.services.anomaly import evaluate_price_change
from app.services.bricks import (
    detect_travel_region,
    get_platform_prefs,
    load_bricks_config,
    resolve_preferred_platforms,
)
from app.services.fx_live import get_live_rate_async
from app.services.notifier import dispatch_alert_async
from app.services.ota_urls import (
    PLATFORM_DISPLAY_NAMES,
    build_ctrip_flights_url,
    build_google_flights_url,
    build_hotel_search_deeplink,
    build_official_alert_urls,
    build_trip_flights_url,
    calc_nights,
    collect_hotel_sources,
    inject_hotel_dates_into_url,
    is_canonical_detail_url,
    normalize_platform_identity,
    parse_bool_opt,
    parse_flight_route,
    row_matches_room_keyword,
)
from app.services.url_guard import is_authenticated_ota_url, validate_verified_quote_source_url

logger = logging.getLogger(__name__)

# Concurrency locks prevent duplicate writes / duplicate push alerts when REST API,
# MCP, and CLI trigger checks simultaneously.
_POLL_LOCK = asyncio.Lock()
_WATCH_LOCKS: dict[int, asyncio.Lock] = {}

_PLATFORM_DISPLAY_NAMES = PLATFORM_DISPLAY_NAMES

_PLATFORM_DISTILL_HINTS: dict[str, str] = {
    "ctrip": "直达携程页面核对含税总价（确认是否显示黑钻/铂金会员价），只看匹配房型/航班与免费取消/托运行李标签；如遇滑块或登录扫码立即暂停交由用户。",
    "trip": "核对币种与整段含税总价（含税费及其他费用），避开划线原价；记下匹配房型/航班号及退改政策。",
    "booking": "只读房型报价表（忽略评论与周边推荐），注意是否显示「+ 税费及其他费用」——若有必须相加计入整段含税总价，并核对 Genius 会员标签。",
    "agoda": "警惕默认税前单晚起价！必须切换或展开查看最终「含税及服务费整段总价」再回写。",
    "fliggy": "核对是否登录 88VIP / 平台会员价与券后实付整段总价；遇滑块或 App 专属券时请提示用户发 App 报价截图一键入库。",
    "meituan": "优先在手机 App 核对真实含税券后价，可直接发截图由 Agent 多模态读图写入。",
    "google_flights": "核对直飞/中转、舱位与是否含托运行李（排除无行李基础经济舱），读取最终单程/往返含税总价。",
    "official": "进入官网详情页或预约页面，核对最新含税总价或放位状态。",
}

_SUSPICIOUS_DROP_PCT = 30.0
_ALERT_COOLDOWN_HOURS = 12
_QUOTE_TTL_MIN_HOURS = 24


def _get_watch_lock(watch_id: int) -> asyncio.Lock:
    lock = _WATCH_LOCKS.get(watch_id)
    if lock is None:
        lock = asyncio.Lock()
        _WATCH_LOCKS[watch_id] = lock
    return lock


def _calc_watch_nights(check_in: str | None, check_out: str | None) -> int:
    return calc_nights(check_in, check_out)


def _is_canonical_detail_url(url: str, platform_code: str) -> bool:
    return is_canonical_detail_url(url, platform_code)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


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


def build_host_verification_request(
    watch: PriceWatch,
    trip: Trip | None = None,
    *,
    include_distill_script: bool = True,
) -> dict[str, Any]:
    """Build a compact Browser-Only verification plan for Antigravity (built-in browser)
    or Codex (host real Chrome/Edge via Chrome DevTools MCP / Playwright / local Chrome).
    Supports hotels, flights, AND availability/slot-drop watches uniformly.
    """
    from app.services.browser_runtime import build_runtime_hints
    from app.services.price_distiller import (
        build_availability_distiller_js,
        build_price_distiller_js,
        extract_target_keywords,
    )

    bricks_cfg = load_bricks_config()
    prefs = get_platform_prefs(bricks_cfg)
    extra = dict(watch.extra_params or {})
    is_avail = watch.watch_mode == "availability"

    region = str(extra.get("region") or "").strip().lower()
    if region not in ("domestic", "intl"):
        region = detect_travel_region(
            destination=trip.destination if trip else "",
            title=trip.title if trip else "",
            city_or_route=watch.city_or_route or "",
            name=watch.name or "",
        )

    explicit_plats = extra.get("platforms") if isinstance(extra.get("platforms"), list) else None
    preferred_plats = (
        ["official"]
        if is_avail
        else resolve_preferred_platforms(
            category=watch.category,
            region=region,
            bricks_cfg=bricks_cfg,
            explicit_platforms=explicit_plats,
        )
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
                "platform": plat_name or PLATFORM_DISPLAY_NAMES.get(plat_code, plat_code or "官方渠道"),
                "platform_code": plat_code,
                "url": u,
                "is_canonical_detail": is_canonical or is_canonical_detail_url(u, plat_code),
                "distill_hint": _PLATFORM_DISTILL_HINTS.get(plat_code, _PLATFORM_DISTILL_HINTS["official"]),
            }
        )

    if is_avail:
        if watch.target_url:
            p_name, p_code = normalize_platform_identity(
                platform=watch.last_platform or "",
                platform_code=watch.last_platform_code or "",
                url=watch.target_url,
            )
            _add_url(p_name, p_code, watch.target_url, is_canonical=True)
    elif watch.category == "hotel":
        for p_code in preferred_plats:
            saved_u = canonical_map.get(p_code)
            if isinstance(saved_u, str) and saved_u.strip():
                _add_url(
                    PLATFORM_DISPLAY_NAMES.get(p_code, p_code),
                    p_code,
                    inject_hotel_dates_into_url(saved_u.strip(), watch),
                    is_canonical=True,
                )
        for src in collect_hotel_sources(watch):
            p_code = str(src.get("platform_code") or "official").lower()
            if p_code in covered_plats:
                continue
            _add_url(
                str(src.get("platform") or PLATFORM_DISPLAY_NAMES.get(p_code, p_code)),
                p_code,
                inject_hotel_dates_into_url(src["url"], watch),
            )
        for p_code in preferred_plats:
            if p_code in covered_plats:
                continue
            dl = build_hotel_search_deeplink(p_code, watch)
            if dl:
                _add_url(PLATFORM_DISPLAY_NAMES.get(p_code, p_code), p_code, dl, is_canonical=False)
    elif watch.category == "flight":
        for p_code in preferred_plats:
            saved_u = canonical_map.get(p_code)
            if isinstance(saved_u, str) and saved_u.strip():
                _add_url(
                    PLATFORM_DISPLAY_NAMES.get(p_code, p_code),
                    p_code,
                    saved_u.strip(),
                    is_canonical=True,
                )
        try:
            origin, dest = parse_flight_route(watch)
            plat_map = {
                "ctrip": ("携程", "ctrip", build_ctrip_flights_url(watch, origin, dest)),
                "google_flights": (
                    "Google Flights",
                    "google_flights",
                    build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out, watch=watch),
                ),
                "trip": ("Trip.com", "trip", build_trip_flights_url(watch, origin, dest)),
            }
            for p_key in preferred_plats:
                if p_key in covered_plats:
                    continue
                entry = plat_map.get(p_key)
                if entry:
                    _add_url(entry[0], entry[1], entry[2], is_canonical=True)
        except Exception:
            if watch.target_url:
                p_name, p_code = normalize_platform_identity(
                    platform=watch.last_platform or "",
                    platform_code=watch.last_platform_code or "",
                    url=watch.target_url,
                )
                _add_url(p_name, p_code, watch.target_url)
        if not urls and watch.target_url:
            p_name, p_code = normalize_platform_identity(
                platform=watch.last_platform or "",
                platform_code=watch.last_platform_code or "",
                url=watch.target_url,
            )
            _add_url(p_name, p_code, watch.target_url)
    elif watch.target_url:
        p_name, p_code = normalize_platform_identity(
            platform=watch.last_platform or "",
            platform_code=watch.last_platform_code or "",
            url=watch.target_url,
        )
        _add_url(p_name, p_code, watch.target_url)

    nights = calc_nights(watch.check_in, watch.check_out) if (watch.category == "hotel" and not is_avail) else None
    checklist: dict[str, Any] = {
        "watch_mode": watch.watch_mode or "price",
        "currency": (watch.currency or "CNY").upper(),
        "check_in": watch.check_in,
        "check_out": watch.check_out,
        "must_be_tax_included": not is_avail,
        "must_be_full_stay_total": (
            watch.category == "hotel"
            and not is_avail
            and (extra.get("price_mode") or "total_tax_included") != "per_night"
        ),
        "exclude_strikethrough_original_price": not is_avail,
    }
    if nights is not None:
        checklist["nights"] = nights
    if is_avail:
        checklist["watch_keyword"] = watch.watch_keyword
        checklist["trigger_when"] = watch.trigger_when
        if watch.selector_hint:
            checklist["selector_hint"] = watch.selector_hint
    if watch.category == "hotel" and not is_avail:
        checklist["price_mode"] = extra.get("price_mode") or "total_tax_included"
        for k in ("adults", "children", "children_ages", "rooms", "breakfast", "free_cancellation", "room_keyword"):
            if extra.get(k) is not None and extra.get(k) != "":
                checklist[k] = extra[k]
    elif watch.category == "flight" and not is_avail:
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
    primary_plat = urls[0]["platform_code"] if urls else (preferred_plats[0] if preferred_plats else "")
    active_hint = extraction_hints.get(primary_plat) if isinstance(extraction_hints.get(primary_plat), dict) else None
    hints_by_platform: dict[str, Any] = {
        str(k): dict(v) for k, v in extraction_hints.items() if isinstance(v, dict)
    }
    if watch.category == "hotel" and not is_avail:
        strict_bf = parse_bool_opt(extra.get("breakfast"))
        strict_fc = parse_bool_opt(extra.get("free_cancellation"))
        if strict_bf is not None or strict_fc is True:
            active_hint = dict(active_hint or {})
            for h in [active_hint] + list(hints_by_platform.values()):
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
        "execution_mode": "agent_browser",
        "platforms": preferred_plats,
        "platform_prefs_configured": bool(prefs.get("configured", False)),
        "loyalty_notes": str(prefs.get("loyalty_notes") or ""),
        "nights": nights,
        "target_price": watch.target_price,
        "last_price": watch.last_price,
        "target_keywords": target_keywords,
        "extraction_hints": extraction_hints,
        "urls": urls,
        "official_alert_urls": [] if is_avail else build_official_alert_urls(watch),
        "checklist": checklist,
        "runtime_hints": build_runtime_hints(
            category=watch.category,
            platform_codes=preferred_plats,
            watch_mode=watch.watch_mode or "price",
        ),
        "playbook_ref": "references/browser_price_playbook.md",
        "callback_action": callback_hint,
    }
    if include_distill_script:
        if is_avail:
            brief_out["distill_script"] = build_availability_distiller_js(
                watch_keyword=watch.watch_keyword or "",
                trigger_when=watch.trigger_when or "disappears",
                selector_hint=watch.selector_hint or "",
            )
        else:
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
    """Return all due active watches (prices + availability slots) as pre-compiled
    Browser-Only verification plans (ideal for Antigravity `/schedule` or Codex sweeps).
    """
    from app.services.price_distiller import build_availability_distiller_js, build_price_distiller_js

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
    distill_scripts: dict[str, str] = {
        cat: build_price_distiller_js(category=cat if cat in ("hotel", "flight") else "hotel", keywords=[], max_cards=12)
        for cat in (categories or ["hotel"])
    }
    if any(b.get("watch_mode") == "availability" for b in due_briefs):
        distill_scripts["availability"] = build_availability_distiller_js()

    return {
        "schema": "minitrip.agent_verify_batch.v1",
        "generated_at": now.isoformat(),
        "due_count": len(due_briefs),
        "skipped_not_due": skipped_not_due,
        "expired_count": expired_count,
        "platform_prefs_configured": bool(prefs.get("configured", False)),
        "platform_prefs": prefs,
        "playbook_ref": "references/browser_price_playbook.md",
        "distill_script": distill_scripts.get("hotel") or build_price_distiller_js(category="hotel", keywords=[], max_cards=12),
        "distill_scripts": distill_scripts,
        "watches": due_briefs,
    }


async def run_price_check(db: Session, watch: PriceWatch) -> dict:
    """Browser-Only entrypoint (replaces legacy headless scraper checks).
    Always returns a clean `agent_browser_required` payload with pre-compiled deep links
    and `verification_brief` so callers (REST UI / MCP / CLI) route straight to real-browser check.
    """
    async with _get_watch_lock(watch.id):
        trip_obj = db.get(Trip, watch.trip_id)
        brief = build_host_verification_request(watch, trip=trip_obj)
        raw_url = (brief.get("urls") or [{}])[0].get("url") or watch.last_platform_url or watch.target_url
        return {
            "watch_id": watch.id,
            "status": "agent_browser_required",
            "execution_mode": "agent_browser",
            "price": watch.last_price,
            "currency": watch.currency,
            "platform": watch.last_platform,
            "platform_url": raw_url,
            "booking_url": build_booking_url(raw_url, watch.last_platform_code, source="pwa"),
            "alert_triggered": False,
            "severity": None,
            "message": (
                "MiniTrip 已全面采用真浏览器核验（零无头爬虫）：请由 Antigravity 内置浏览器或 Codex 宿主真实浏览器"
                "打开预编译直达链接核验后回写。"
            ),
            "verification_brief": brief,
        }


async def poll_due_watches_once(
    *,
    trip_id: int | None = None,
    force: bool = False,
    agent_first: bool = True,
) -> dict:
    """Stateless single-pass polling queue for Antigravity `/schedule` & Codex sweeps.
    Never invokes headless scrapers; expires ended watches and returns all due price &
    availability watches in `agent_verification_queue` with re-queue deduplication.
    """
    del agent_first  # Always browser-only in v0.9.0
    async with _POLL_LOCK:
        now = datetime.now(timezone.utc)
        today = date.today()
        agent_verification_queue: list[dict] = []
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

                w_extra = dict(watch.extra_params or {})
                queued_at = _parse_iso_utc(w_extra.get("agent_queued_at"))
                requeue_after = timedelta(minutes=min(max(int(watch.interval_minutes or 60), 10), 60))
                if not force and queued_at is not None and (now - queued_at) < requeue_after:
                    skipped_not_due += 1
                    continue

                if watch.trip_id not in trips_cache:
                    trips_cache[watch.trip_id] = db.get(Trip, watch.trip_id)
                brief = build_host_verification_request(watch, trip=trips_cache[watch.trip_id])
                agent_verification_queue.append(brief)
                w_extra["agent_queued_at"] = now.isoformat()
                watch.extra_params = w_extra
                db.commit()

        return {
            "schema": "minitrip.poll_batch.v1",
            "checked_at": now.isoformat(),
            "checked_count": 0,
            "agent_verification_count": len(agent_verification_queue),
            "skipped_not_due": skipped_not_due,
            "expired_count": expired_count,
            "major_alerts": [],
            "agent_hints": [],
            "sold_out": [],
            "verification_required": [],
            "agent_verification_queue": agent_verification_queue,
            "results": [],
        }


# ---------------------------------------------------------------------------
# Anti-false-alert guards, cooldown memory, and verified write-back
# ---------------------------------------------------------------------------

def _anchor_floor_violation(
    watch: PriceWatch,
    normalized_price: float,
    history: list[float],
    target_curr: str,
) -> str | None:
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


def _detect_suspicious_drop(
    watch: PriceWatch,
    normalized_price: float,
    *,
    prev_ref_price: float | None = None,
) -> dict[str, Any] | None:
    if prev_ref_price is None or prev_ref_price <= 0:
        prev_ref_price = (
            watch.last_price
            if (watch.last_price is not None and watch.last_price > 0)
            else watch.baseline_price
        )
    if prev_ref_price is None or prev_ref_price <= 0:
        return None
    extra = watch.extra_params or {}
    expected_nights = calc_nights(watch.check_in, watch.check_out)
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


def _mark_alerted(extra: dict[str, Any], price: float, now: datetime) -> None:
    extra["last_alerted_price"] = price
    extra["last_alerted_at"] = now.isoformat()


def _maybe_clear_alert_memory(extra: dict[str, Any], now: datetime) -> bool:
    if "last_alerted_price" not in extra:
        return False
    alerted_at = _parse_iso_utc(extra.get("last_alerted_at"))
    if alerted_at is not None and now - alerted_at < timedelta(hours=_ALERT_COOLDOWN_HOURS):
        return False
    extra.pop("last_alerted_price", None)
    extra.pop("last_alerted_at", None)
    return True


def _evidence_mentions_price(snippet: str, price: float) -> bool:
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
    """Validate and persist a browser-verified quote or availability state under strict accuracy,
    domain-trust, arithmetic, per-platform comparison, and anti-false-alert invariants.
    """
    async with _get_watch_lock(watch.id):
        if not isinstance(notify, bool):
            raise ValueError("notify 必须为布尔值（true/false）")

        extra = dict(watch.extra_params or {})

        # --- Availability / slot watch write-back path ---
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
            plat_name, plat_code = normalize_platform_identity(
                platform=platform,
                platform_code=platform_code,
                url=clean_url_av or "",
            )

            now = datetime.now(timezone.utc)
            prev_avail = watch.is_available
            was_active = bool(watch.is_active)
            was_paused_for_verification = (not was_active) and (
                watch.status == "paused_verification" or bool(extra.get("paused_by_verification"))
            )
            final_state = (
                state_text
                or note
                or ("浏览器核验：已检测到放位！" if is_available else "浏览器核验：暂无放位")
            ).strip()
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
                "platform_code": plat_code,
                "platform_url": clean_url_av,
                "booking_url": build_booking_url(clean_url_av, plat_code, source="pwa"),
                "alert_triggered": alert_triggered,
                "severity": severity,
                "message": final_state,
            }

        # --- Price watch validation ---
        if price is None or isinstance(price, bool):
            raise ValueError("报价金额必须为大于 0 的有效数字（不能为布尔值或空）")
        try:
            raw_price = float(price)
        except (TypeError, ValueError) as exc:
            raise ValueError("报价金额必须为有效数字") from exc
        if not math.isfinite(raw_price) or raw_price <= 0 or raw_price > 10_000_000:
            raise ValueError("报价金额必须为大于 0 且合理的有限数字")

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
                "请核对是否把划线原价或税后总价填反了。"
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
                    expected_nights = calc_nights(watch.check_in, watch.check_out)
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
            if req_room_kw and not row_matches_room_keyword(room_name.strip(), f"{room_name} {note}".strip(), req_room_kw):
                raise ValueError(
                    f"该酒店监控严格限定房型关键词「{req_room_kw}」，请传入匹配的 room_name 或 note（已拒绝不匹配房型报价）。"
                )
        elif watch.category == "flight":
            if tax_included is False:
                raise ValueError("机票监控要求含税全包总价（tax_included=true），已拒绝写入税前裸票价。")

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
        allow_known_ota = (not is_custom_pinned) and (watch.category in ("hotel", "flight", "ticket", "train"))

        clean_url = watch.last_platform_url or watch.target_url
        if source_url and source_url.strip():
            clean_url = validate_verified_quote_source_url(
                source_url,
                allowed_urls=allowed_urls,
                allow_known_ota=allow_known_ota,
            )

        plat_name, plat_code = normalize_platform_identity(
            platform=platform,
            platform_code=platform_code,
            url=clean_url or "",
        )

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

        # Resolve same-platform previous price so sequential multi-platform writes (Trip -> Google Flights -> Ctrip)
        # compare EACH platform against ITSELF rather than cross-comparing two different platforms!
        prev_same_plat_price: float | None = None
        if same_plat_history:
            prev_same_plat_price = same_plat_history[0]
        else:
            for q in extra.get("last_platform_quotes") or []:
                if (
                    isinstance(q, dict)
                    and str(q.get("platform_code") or "").lower() == plat_code
                    and isinstance(q.get("price"), (int, float))
                    and float(q["price"]) > 0
                ):
                    prev_same_plat_price = float(q["price"])
                    break

        eval_history = same_plat_history if len(same_plat_history) >= 3 else (same_plat_history or history)
        effective_baseline = prev_same_plat_price if prev_same_plat_price is not None else watch.baseline_price

        floor_err = _anchor_floor_violation(watch, normalized_price, history, target_curr)
        if floor_err:
            raise ValueError(f"核验报价 {floor_err}，已拒绝写入与推送。")

        suspicious = (
            None
            if confirmed_double_check
            else _detect_suspicious_drop(
                watch,
                normalized_price,
                prev_ref_price=prev_same_plat_price,
            )
        )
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
            baseline_price=effective_baseline or watch.baseline_price,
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

        was_active = bool(watch.is_active)
        was_paused_for_verification = (not was_active) and (
            watch.status == "paused_verification" or bool(extra.get("paused_by_verification"))
        )
        if was_active or was_paused_for_verification:
            watch.status = "ok"
            watch.last_error = None
            if was_paused_for_verification:
                extra["paused_by_verification"] = True
        watch.last_checked_at = now
        watch.currency = target_curr
        if watch.lowest_price is None or normalized_price < watch.lowest_price:
            watch.lowest_price = normalized_price
            watch.lowest_platform = plat_name
            watch.lowest_platform_url = clean_url

        # Merge into `last_platform_quotes` deduped strictly by normalized `platform_code` (or display name)
        quote_ttl = timedelta(hours=max(_QUOTE_TTL_MIN_HOURS, (int(watch.interval_minutes or 0) * 2) / 60))
        existing_quotes: list[dict[str, Any]] = []
        for q in extra.get("last_platform_quotes") or []:
            if not isinstance(q, dict):
                continue
            q_name, q_code = normalize_platform_identity(
                platform=str(q.get("platform") or ""),
                platform_code=str(q.get("platform_code") or ""),
                url=str(q.get("url") or ""),
            )
            if q_code == plat_code or q_name == plat_name:
                continue
            q_at = _parse_iso_utc(q.get("captured_at"))
            if q_at is not None and now - q_at > quote_ttl:
                continue
            cleaned_q = dict(q)
            cleaned_q["platform"] = q_name
            cleaned_q["platform_code"] = q_code
            existing_quotes.append(cleaned_q)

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
            best_q = min(priced_qs, key=lambda q: float(q["price"]))
            min_p = float(best_q["price"])
            for q in merged_quotes:
                q["is_lowest"] = isinstance(q.get("price"), (int, float)) and abs(float(q["price"]) - min_p) < 0.01
            # Display the current best (lowest) fresh quote across platforms on the watch card
            watch.last_price = round(min_p, 2)
            watch.last_platform = str(best_q.get("platform") or plat_name)
            watch.last_platform_code = str(best_q.get("platform_code") or plat_code)
            watch.last_platform_url = best_q.get("url") or clean_url
        else:
            watch.last_price = normalized_price
            watch.last_platform = plat_name
            watch.last_platform_code = plat_code
            watch.last_platform_url = clean_url
        extra["last_platform_quotes"] = merged_quotes

        # Self-learning Canonical Detail URL + Stagehand-style Extraction Cache memory
        canonical_url_cached = False
        if clean_url and plat_code and is_canonical_detail_url(clean_url, plat_code):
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
                if card_fingerprint.strip():
                    next_hint["card_fingerprint"] = card_fingerprint.strip()[:200]
                else:
                    next_hint.pop("card_fingerprint", None)
            elif card_fingerprint.strip():
                next_hint["card_fingerprint"] = card_fingerprint.strip()[:200]
            if room_name.strip():
                next_hint["room_anchor"] = room_name.strip()[:120]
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


def start_scheduler() -> None:
    """No-op in v0.9.0: background scraping was retired in favor of Agent Browser sweeps."""
    return None


def stop_scheduler() -> None:
    """No-op in v0.9.0."""
    return None
