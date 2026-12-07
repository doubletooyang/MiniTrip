from __future__ import annotations

import asyncio
import logging
import random
from datetime import date, datetime, timedelta, timezone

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

        if result.raw_meta.get("digest"):
            extra = dict(watch.extra_params or {})
            extra["last_digest"] = result.raw_meta["digest"]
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
    target_curr = (watch.currency or result.currency or "CNY").upper()
    fetched_curr = (result.currency or target_curr).upper()
    normalized_price = float(result.price)
    fx_note_suffix = ""
    if fetched_curr != target_curr:
        rate, _fx_date, _fx_src = await get_live_rate_async(fetched_curr, target_curr)
        if rate is None or rate <= 0:
            err_msg = f"暂缺 {fetched_curr}→{target_curr} 汇率，已跳过换算与告警以防误报（原报价 {result.price:,.2f} {fetched_curr}）"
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
            .where(PriceSnapshot.watch_id == watch.id)
            .order_by(PriceSnapshot.captured_at.desc())
            .limit(30)
        )
    ]

    if watch.baseline_price is None:
        watch.baseline_price = normalized_price

    decision = evaluate_price_change(
        new_price=normalized_price,
        currency=target_curr,
        baseline_price=watch.baseline_price,
        target_price=watch.target_price,
        drop_percent_threshold=watch.drop_percent_threshold,
        bug_deal_percent_threshold=watch.bug_deal_percent_threshold,
        historical_prices=history,
        typical_low=result.typical_low or watch.typical_low,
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

    if isinstance(result.raw_meta, dict) and result.raw_meta.get("platform_quotes"):
        next_extra = dict(watch.extra_params or {})
        next_extra["last_platform_quotes"] = result.raw_meta["platform_quotes"]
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
