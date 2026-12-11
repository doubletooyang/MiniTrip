from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# Offline fallback reference rates relative to USD (UI display only; NEVER used for price-monitor alerts!)
_FALLBACK_USD_RATES: dict[str, float] = {
    "USD": 1.0,
    "CNY": 7.22,
    "JPY": 154.0,
    "EUR": 0.92,
    "GBP": 0.79,
    "HKD": 7.78,
    "MOP": 8.01,
    "TWD": 32.5,
    "SGD": 1.34,
    "KRW": 1390.0,
    "THB": 34.5,
    "VND": 25400.0,
    "IDR": 15900.0,
    "AUD": 1.53,
    "NZD": 1.69,
    "CAD": 1.39,
    "MYR": 4.45,
    "CHF": 0.88,
    "AED": 3.67,
    "TRY": 34.5,
    "ISK": 138.0,
    "PHP": 58.5,
    "NOK": 11.0,
    "SEK": 10.9,
    "DKK": 6.9,
    "EGP": 49.0,
    "RUB": 98.0,
    "MXN": 20.0,
}

# In-memory daily cache: {"fetched_at": float, "updated_date": str, "source": str, "rates_usd": dict[str, float]}
_FX_LOCK = threading.Lock()
_FX_CACHE: dict[str, Any] = {}
_CACHE_TTL_SECONDS = 12 * 3600
_FALLBACK_RETRY_SECONDS = 900
_DISK_LIVE_MAX_AGE_SECONDS = 7 * 86400  # 7 days max age for persisted live rates


def _fx_cache_file() -> Path:
    return settings.resolved_database_path.parent / "fx_cache.json"


def _load_disk_fx_cache(now_ts: float) -> dict[str, Any] | None:
    try:
        path = _fx_cache_file()
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        fetched_at = float(data.get("fetched_at") or 0.0)
        rates = data.get("rates_usd")
        if (
            isinstance(rates, dict)
            and "CNY" in rates
            and "USD" in rates
            and (now_ts - fetched_at) < _DISK_LIVE_MAX_AGE_SECONDS
        ):
            return {
                "fetched_at": fetched_at,
                "updated_date": str(data.get("updated_date") or ""),
                "source": "cached_live",
                "rates_usd": {str(k).upper(): float(v) for k, v in rates.items() if isinstance(v, (int, float)) and v > 0},
            }
    except Exception:
        return None
    return None


def _save_disk_fx_cache(cache_obj: dict[str, Any]) -> None:
    tmp: Path | None = None
    try:
        path = _fx_cache_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(cache_obj, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        logger.debug("Failed to persist fx_cache.json: %s", exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def _store_cache_locked(fresh: dict[str, Any]) -> dict[str, Any]:
    with _FX_LOCK:
        _FX_CACHE.clear()
        _FX_CACHE.update(fresh)
        return dict(_FX_CACHE)


_BG_FX_REFRESH_LOCK = threading.Lock()
_BG_FX_LAST_ATTEMPT: float = 0.0


def trigger_background_fx_refresh() -> None:
    """Kick off a non-blocking daemon refresh of today's live FX rates into `fx_cache.json`
    whenever a UI snapshot falls back to static offline rates (throttled to once per 10 min,
    skipped under pytest so unit tests never touch the network).
    """
    global _BG_FX_LAST_ATTEMPT
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    now = time.time()
    with _BG_FX_REFRESH_LOCK:
        if now - _BG_FX_LAST_ATTEMPT < 600:
            return
        _BG_FX_LAST_ATTEMPT = now

    def _worker() -> None:
        try:
            _refresh_usd_rates_sync(network_allowed=True, require_live=True)
        except Exception:
            pass

    threading.Thread(target=_worker, name="minitrip-fx-refresh", daemon=True).start()


def _refresh_usd_rates_sync(*, network_allowed: bool = True, require_live: bool = False) -> dict[str, Any]:
    now_ts = time.time()
    with _FX_LOCK:
        cached = dict(_FX_CACHE) if _FX_CACHE else None

    if cached and "rates_usd" in cached:
        age = now_ts - float(cached.get("fetched_at", 0.0))
        src = str(cached.get("source") or "fallback")
        # If caller requires live FX and cache only holds static fallback, bypass the 15-min fallback cache
        if age < _CACHE_TTL_SECONDS and (not require_live or src in ("live", "cached_live")):
            return cached

    # Seed from persisted live disk cache before attempting network (or when cache-only mode)
    disk_cache = _load_disk_fx_cache(now_ts)
    if disk_cache is not None and (not cached or cached.get("source") == "fallback"):
        cached = _store_cache_locked(disk_cache)
        if not network_allowed or (now_ts - float(disk_cache.get("fetched_at", 0.0))) < _CACHE_TTL_SECONDS:
            return cached

    if not network_allowed:
        if cached and "rates_usd" in cached:
            return cached
        return {
            "fetched_at": 0.0,
            "updated_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "source": "fallback",
            "rates_usd": dict(_FALLBACK_USD_RATES),
        }

    proxy_url: str | None = settings.http_proxy_url
    if not proxy_url:
        try:
            from app.services.browser_session import resolve_proxy_url

            proxy_url = resolve_proxy_url()
        except Exception:
            proxy_url = None

    client_kwargs: dict[str, Any] = {"timeout": 8.0, "follow_redirects": True}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    # Provider 1: open.er-api.com (free, zero API key, covers CNY/JPY/HKD/TWD/SGD/KRW/THB/GBP/EUR/USD)
    try:
        with httpx.Client(**client_kwargs) as client:
            resp = client.get("https://open.er-api.com/v6/latest/USD")
            if resp.status_code == 200:
                data = resp.json()
                rates = data.get("rates")
                if isinstance(rates, dict) and "CNY" in rates and "JPY" in rates:
                    updated_str = str(data.get("time_last_update_utc") or "")[:16] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    fresh = {
                        "fetched_at": now_ts,
                        "updated_date": updated_str,
                        "source": "live",
                        "rates_usd": {k.upper(): float(v) for k, v in rates.items() if isinstance(v, (int, float)) and v > 0},
                    }
                    _save_disk_fx_cache(fresh)
                    return _store_cache_locked(fresh)
    except Exception as exc:
        logger.debug("open.er-api.com FX fetch failed: %s", exc)

    # Provider 2: Frankfurter API (European Central Bank daily rates, free & zero key)
    try:
        with httpx.Client(**client_kwargs) as client:
            resp = client.get("https://api.frankfurter.app/latest?from=USD")
            if resp.status_code == 200:
                data = resp.json()
                rates = data.get("rates")
                if isinstance(rates, dict) and rates:
                    live_rates = {k.upper(): float(v) for k, v in rates.items() if isinstance(v, (int, float)) and v > 0}
                    live_rates["USD"] = 1.0
                    fresh = {
                        "fetched_at": now_ts,
                        "updated_date": str(data.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
                        "source": "live",
                        "rates_usd": live_rates,
                    }
                    _save_disk_fx_cache(fresh)
                    return _store_cache_locked(fresh)
    except Exception as exc:
        logger.debug("frankfurter.app FX fetch failed: %s", exc)

    # Preserve recent persisted live cache if available (retry live API after 15 min)
    if disk_cache is not None:
        disk_copy = dict(disk_cache)
        disk_copy["fetched_at"] = now_ts - _CACHE_TTL_SECONDS + _FALLBACK_RETRY_SECONDS
        return _store_cache_locked(disk_copy)

    # Offline fallback (display-only; rejected by `allow_fallback=False` price monitors)
    fallback_obj = {
        "fetched_at": now_ts - _CACHE_TTL_SECONDS + _FALLBACK_RETRY_SECONDS,
        "updated_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "source": "fallback",
        "rates_usd": dict(_FALLBACK_USD_RATES),
    }
    return _store_cache_locked(fallback_obj)


def get_live_rate(
    from_currency: str,
    to_currency: str,
    *,
    allow_fallback: bool = True,
    cache_only: bool = False,
) -> tuple[float | None, str, str]:
    """Returns `(rate, updated_date, source['live'|'cached_live'|'fallback'|'unavailable'])`.
    When `allow_fallback=False` (strict price-monitoring mode), refuses static hardcoded fallback
    rates so transient FX outages can NEVER fabricate false 5%–12% price-drop alerts!
    """
    src = (from_currency or "CNY").upper()
    dst = (to_currency or "CNY").upper()
    if src == "RMB":
        src = "CNY"
    if dst == "RMB":
        dst = "CNY"
    if src == dst:
        return 1.0, datetime.now(timezone.utc).strftime("%Y-%m-%d"), "live"

    cache = _refresh_usd_rates_sync(network_allowed=not cache_only, require_live=not allow_fallback)
    source = str(cache.get("source") or "fallback")
    if not allow_fallback and source not in ("live", "cached_live"):
        return None, str(cache.get("updated_date") or ""), "unavailable"

    rates = cache.get("rates_usd") or {}
    r_src = rates.get(src)
    r_dst = rates.get(dst)
    if (not r_src or not r_dst) and allow_fallback:
        # For display/budget convenience when Frankfurter omitted a minor currency, fall back cleanly
        r_src = r_src or _FALLBACK_USD_RATES.get(src)
        r_dst = r_dst or _FALLBACK_USD_RATES.get(dst)
        if r_src and r_dst:
            source = "fallback"
    if not r_src or not r_dst:
        return None, str(cache.get("updated_date") or ""), "unavailable"
    return round(r_dst / r_src, 6), str(cache.get("updated_date") or ""), source


async def get_live_rate_async(
    from_currency: str,
    to_currency: str,
    *,
    allow_fallback: bool = True,
    cache_only: bool = False,
) -> tuple[float | None, str, str]:
    """Non-blocking wrapper for async endpoints and background scheduler tasks."""
    return await asyncio.to_thread(
        get_live_rate,
        from_currency,
        to_currency,
        allow_fallback=allow_fallback,
        cache_only=cache_only,
    )


def get_trip_fx_reference(
    base_currency: str,
    local_currency: str | None,
    *,
    cache_only: bool = False,
) -> dict[str, Any] | None:
    """Returns a friendly display payload for a trip's daily reference exchange rate.
    Uses 100-unit convention for low-unit currencies (JPY, KRW, TWD, THB) and 1-unit for others.
    """
    base = (base_currency or "CNY").upper()
    if not local_currency or local_currency.upper() == base:
        return None
    local = local_currency.upper()
    rate_1, updated_date, source = get_live_rate(local, base, allow_fallback=True, cache_only=cache_only)
    inverse_1, _, _ = get_live_rate(base, local, allow_fallback=True, cache_only=cache_only)
    if rate_1 is None or rate_1 <= 0 or inverse_1 is None or inverse_1 <= 0:
        return None

    if rate_1 < 0.005:
        unit = 10000
    elif rate_1 < 0.15:
        unit = 100
    else:
        unit = 1
    converted = round(rate_1 * unit, 2)
    return {
        "local_currency": local,
        "base_currency": base,
        "unit": unit,
        "rate_per_1": rate_1,
        "converted_unit_amount": converted,
        "inverse_rate": round(inverse_1, 3),
        "updated_date": updated_date,
        "source": source,
        "display_text": f"{unit:,} {local} ≈ {converted:.2f} {base}",
    }
