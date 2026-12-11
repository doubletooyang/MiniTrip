from __future__ import annotations

import asyncio
import logging
import math
import random
from datetime import date, datetime, timedelta, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import AlertLog, PriceSnapshot, PriceWatch
from app.providers import get_provider
from app.providers.base import NoMatchingInventoryError, VerificationRequiredError
from app.services.affiliate import build_alert_clickout, build_booking_url
from app.services.anomaly import evaluate_price_change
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


def build_host_verification_request(watch: PriceWatch) -> dict[str, Any]:
    """Build a structured verification brief so cloud Personal Agents with built-in logged-in
    browsers (Meta Muse Secure VM / OpenAI Dots / Claude Duet) can open exact pre-dated OTA URLs,
    read true member rates (Booking Genius / Agoda VIP / Ctrip Black Diamond), and write them back
    via `watch(action="record_verified_quote")` without MiniTrip ever hosting user credentials.
    """
    from app.providers.google_hotels import _collect_hotel_sources, _inject_hotel_dates_into_url

    extra = dict(watch.extra_params or {})
    urls: list[dict[str, str]] = []
    if watch.category == "hotel":
        for src in _collect_hotel_sources(watch):
            urls.append(
                {
                    "platform": src["platform"],
                    "platform_code": src["platform_code"],
                    "url": _inject_hotel_dates_into_url(src["url"], watch),
                }
            )
    elif watch.category == "flight":
        from app.providers.google_flights import GoogleFlightsProvider

        gf = GoogleFlightsProvider()
        try:
            origin, dest = gf._parse_route(watch)
            plat_map = {
                "google_flights": ("Google Flights", "google_flights", gf._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out)),
                "trip": ("Trip.com", "trip", gf._build_trip_flights_url(watch, origin, dest)),
                "ctrip": ("携程", "ctrip", gf._build_ctrip_flights_url(watch, origin, dest)),
                "amadeus": ("Google Flights", "google_flights", gf._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out)),
            }
            seen_u: set[str] = set()
            for p_key in gf._resolve_platforms(watch):
                entry = plat_map.get(p_key)
                if entry and entry[2] not in seen_u:
                    seen_u.add(entry[2])
                    urls.append({"platform": entry[0], "platform_code": entry[1], "url": entry[2]})
        except Exception:
            if watch.target_url:
                urls.append(
                    {
                        "platform": watch.last_platform or "机票页",
                        "platform_code": watch.last_platform_code or "google_flights",
                        "url": watch.target_url,
                    }
                )
    elif watch.target_url:
        urls.append(
            {
                "platform": watch.last_platform or "官网",
                "platform_code": watch.last_platform_code or "official",
                "url": watch.target_url,
            }
        )

    is_avail = watch.watch_mode == "availability"
    checklist: dict[str, Any] = {
        "watch_mode": watch.watch_mode or "price",
        "currency": (watch.currency or "CNY").upper(),
        "check_in": watch.check_in,
        "check_out": watch.check_out,
        "must_be_tax_included": not is_avail,
        "exclude_strikethrough_original_price": not is_avail,
    }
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
        else "watch(action='record_verified_quote', watch_id=..., data={price, currency, platform, url, tax_included=true, ...})"
    )
    return {
        "watch_id": watch.id,
        "name": watch.name,
        "category": watch.category,
        "watch_mode": watch.watch_mode or "price",
        "urls": urls,
        "checklist": checklist,
        "callback_action": callback_hint,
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
        plat_name = (platform or "").strip() or inferred_name
        plat_code = (platform_code or "").strip().lower() or inferred_code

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

        history = [
            float(p)
            for p in db.scalars(
                select(PriceSnapshot.price)
                .where(
                    PriceSnapshot.watch_id == watch.id,
                    PriceSnapshot.currency == target_curr,
                )
                .order_by(PriceSnapshot.captured_at.desc())
                .limit(30)
            )
        ]

        # Sanity bound against forged/parse-corrupted extreme-low quotes AND step-down median poisoning:
        # 1. Anchor against baseline_price, target_price, typical_low, and historical median (taking max so
        #    repeated lowball submissions cannot drag the anchor down).
        # 2. Enforce a currency-aware plausibility floor for hotels/flights even on brand-new watches.
        hist_median = sorted(history)[len(history) // 2] if history else None
        anchors = [
            float(v)
            for v in (watch.baseline_price, watch.target_price, watch.typical_low, hist_median)
            if isinstance(v, (int, float)) and v > 0
        ]
        if anchors:
            ref_anchor = max(anchors)
            if normalized_price < ref_anchor * 0.25:
                raise ValueError(
                    f"核验报价 {normalized_price:,.2f} {target_curr} 低于参考价（{ref_anchor:,.2f} {target_curr}）的 25%，"
                    "疑似解析错误、漏算晚数/税费或异常伪造报价，已拒绝写入与推送。"
                )
        elif watch.category in ("hotel", "flight"):
            min_floor = 20.0 if target_curr in ("CNY", "JPY", "KRW", "TWD", "HKD", "THB") else 5.0
            if normalized_price < min_floor:
                raise ValueError(
                    f"核验报价 {normalized_price:,.2f} {target_curr} 低于酒店/机票最低合理阈值（{min_floor:g} {target_curr}），已拒绝写入与推送。"
                )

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
            historical_prices=history,
            typical_low=watch.typical_low,
            last_alerted_price=prev_alerted_f,
        )

        bits = [f"{plat_name} 含税核验价"]
        if room_name.strip():
            bits.append(room_name.strip())
        if has_breakfast is True:
            bits.append("含早")
        if free_cancellation is True:
            bits.append("免费取消")
        if note.strip():
            bits.append(note.strip())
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

        # Merge into `last_platform_quotes` preserving pure merchant URLs
        existing_quotes = [
            q for q in (extra.get("last_platform_quotes") or [])
            if isinstance(q, dict) and q.get("platform") != plat_name
        ]
        new_q = {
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
        }
        merged_quotes = [new_q] + existing_quotes
        priced_qs = [q for q in merged_quotes if isinstance(q.get("price"), (int, float))]
        if priced_qs:
            min_p = min(float(q["price"]) for q in priced_qs)
            for q in merged_quotes:
                q["is_lowest"] = isinstance(q.get("price"), (int, float)) and abs(float(q["price"]) - min_p) < 0.01
        extra["last_platform_quotes"] = merged_quotes

        booking_url_pwa = build_booking_url(clean_url, plat_code, source="pwa")
        booking_url_agent = build_booking_url(clean_url, plat_code, source="agent")
        should_push = bool(notify and (was_active or was_paused_for_verification) and decision.should_notify and clean_url)
        if should_push:
            extra["last_alerted_price"] = normalized_price
        elif not decision.in_alert_zone:
            extra.pop("last_alerted_price", None)
        watch.extra_params = extra
        db.commit()
        if should_push and clean_url:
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
            "platform_url": clean_url,
            "booking_url": booking_url_pwa,
            "verified_by": verified_by,
            "alert_triggered": should_push,
            "alert_candidate": decision.should_notify,
            "severity": decision.severity if decision.should_notify else None,
            "message": f"{decision.summary}{fx_note_suffix}",
        }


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
    if watch.watch_mode == "availability" or result.price is None:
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

    history = [
        float(p)
        for p in db.scalars(
            select(PriceSnapshot.price)
            .where(
                PriceSnapshot.watch_id == watch.id,
                PriceSnapshot.currency == target_curr,
            )
            .order_by(PriceSnapshot.captured_at.desc())
            .limit(30)
        )
    ]

    if watch.baseline_price is None:
        watch.baseline_price = normalized_price

    next_extra = dict(watch.extra_params or {})
    prev_alerted = next_extra.get("last_alerted_price")
    prev_alerted_f = float(prev_alerted) if isinstance(prev_alerted, (int, float)) and prev_alerted > 0 else None

    decision = evaluate_price_change(
        new_price=normalized_price,
        currency=target_curr,
        baseline_price=watch.baseline_price,
        target_price=watch.target_price,
        drop_percent_threshold=watch.drop_percent_threshold,
        bug_deal_percent_threshold=watch.bug_deal_percent_threshold,
        historical_prices=history,
        typical_low=result.typical_low or watch.typical_low,
        last_alerted_price=prev_alerted_f,
    )

    final_note = f"{result.note or decision.summary}{fx_note_suffix}"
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
    if watch.lowest_price is None or normalized_price < watch.lowest_price:
        watch.lowest_price = normalized_price
        watch.lowest_platform = result.source_platform
        watch.lowest_platform_url = resolved_url

    extra_changed = False
    if isinstance(result.raw_meta, dict) and result.raw_meta.get("platform_quotes"):
        next_extra["last_platform_quotes"] = result.raw_meta["platform_quotes"]
        extra_changed = True
    if decision.should_notify:
        next_extra["last_alerted_price"] = normalized_price
        extra_changed = True
    elif "last_alerted_price" in next_extra and not decision.in_alert_zone:
        next_extra.pop("last_alerted_price", None)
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
) -> dict:
    """Stateless single-pass polling entry point protected by `_POLL_LOCK`.
    Each watch is isolated in its own try/except so a single broken watch never aborts the batch.
    """
    async with _POLL_LOCK:
        now = datetime.now(timezone.utc)
        today = date.today()
        checked_results: list[dict] = []
        major_alerts: list[dict] = []
        agent_hints: list[dict] = []
        sold_out_events: list[dict] = []
        verification_events: list[dict] = []
        skipped_not_due = 0
        expired_count = 0

        with SessionLocal() as db:
            stmt = select(PriceWatch).where(PriceWatch.is_active.is_(True))
            if trip_id is not None:
                stmt = stmt.where(PriceWatch.trip_id == trip_id)
            active_watches = list(db.scalars(stmt))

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

                    if not force:
                        jitter_min = random.randint(0, max(1, settings.default_jitter_seconds // 60))
                        due_delta = timedelta(minutes=watch.interval_minutes + jitter_min)
                        last_dt = watch.last_checked_at
                        if last_dt is not None and last_dt.tzinfo is None:
                            last_dt = last_dt.replace(tzinfo=timezone.utc)
                        if last_dt is not None and (now - last_dt) < due_delta:
                            skipped_not_due += 1
                            continue

                    logger.info("Polling price check for watch #%s (%s)", w_id, w_name)
                    res = await run_price_check(db, watch)
                    enriched = {**res, "name": w_name, "trip_id": w_trip_id}
                    checked_results.append(enriched)

                    sev = res.get("severity")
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
            "skipped_not_due": skipped_not_due,
            "expired_count": expired_count,
            "major_alerts": major_alerts,
            "agent_hints": agent_hints,
            "sold_out": sold_out_events,
            "verification_required": verification_events,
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
