from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# Offline fallback reference rates relative to USD (only used if live free FX APIs are unreachable)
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
_FX_CACHE: dict[str, Any] = {}
_CACHE_TTL_SECONDS = 12 * 3600


def _refresh_usd_rates_sync() -> dict[str, Any]:
    now_ts = time.time()
    if _FX_CACHE and (now_ts - float(_FX_CACHE.get("fetched_at", 0))) < _CACHE_TTL_SECONDS:
        return _FX_CACHE

    client_kwargs: dict[str, Any] = {"timeout": 8.0, "follow_redirects": True}
    if settings.http_proxy_url:
        client_kwargs["proxy"] = settings.http_proxy_url

    # Provider 1: open.er-api.com (free, zero API key, covers CNY/JPY/HKD/TWD/SGD/KRW/THB/GBP/EUR/USD)
    try:
        with httpx.Client(**client_kwargs) as client:
            resp = client.get("https://open.er-api.com/v6/latest/USD")
            if resp.status_code == 200:
                data = resp.json()
                rates = data.get("rates")
                if isinstance(rates, dict) and "CNY" in rates and "JPY" in rates:
                    updated_str = str(data.get("time_last_update_utc") or "")[:16] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    _FX_CACHE.clear()
                    _FX_CACHE.update(
                        {
                            "fetched_at": now_ts,
                            "updated_date": updated_str,
                            "source": "live",
                            "rates_usd": {k.upper(): float(v) for k, v in rates.items() if isinstance(v, (int, float))},
                        }
                    )
                    return _FX_CACHE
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
                    merged = dict(_FALLBACK_USD_RATES)
                    for k, v in rates.items():
                        if isinstance(v, (int, float)):
                            merged[k.upper()] = float(v)
                    merged["USD"] = 1.0
                    _FX_CACHE.clear()
                    _FX_CACHE.update(
                        {
                            "fetched_at": now_ts,
                            "updated_date": str(data.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
                            "source": "live",
                            "rates_usd": merged,
                        }
                    )
                    return _FX_CACHE
    except Exception as exc:
        logger.debug("frankfurter.app FX fetch failed: %s", exc)

    # Offline fallback
    if not _FX_CACHE:
        _FX_CACHE.update(
            {
                "fetched_at": now_ts - _CACHE_TTL_SECONDS + 900,  # retry in 15 min
                "updated_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "source": "fallback",
                "rates_usd": dict(_FALLBACK_USD_RATES),
            }
        )
    return _FX_CACHE


def get_live_rate(from_currency: str, to_currency: str) -> tuple[float | None, str, str]:
    """Returns `(rate, updated_date, source['live'|'fallback'|'unavailable'])`.
    When either currency is missing from both live and offline fallback tables, returns
    `(None, updated_date, 'unavailable')` instead of fabricating a misleading `1.0` rate.
    """
    src = (from_currency or "CNY").upper()
    dst = (to_currency or "CNY").upper()
    if src == "RMB":
        src = "CNY"
    if dst == "RMB":
        dst = "CNY"
    if src == dst:
        return 1.0, datetime.now(timezone.utc).strftime("%Y-%m-%d"), "live"

    cache = _refresh_usd_rates_sync()
    rates = cache["rates_usd"]
    r_src = rates.get(src)
    r_dst = rates.get(dst)
    if not r_src or not r_dst:
        return None, cache["updated_date"], "unavailable"
    return round(r_dst / r_src, 6), cache["updated_date"], cache["source"]


async def get_live_rate_async(from_currency: str, to_currency: str) -> tuple[float | None, str, str]:
    """Non-blocking wrapper for async endpoints and background scheduler tasks."""
    return await asyncio.to_thread(get_live_rate, from_currency, to_currency)


def get_trip_fx_reference(base_currency: str, local_currency: str | None) -> dict[str, Any] | None:
    """Returns a friendly display payload for a trip's daily reference exchange rate.
    Uses 100-unit convention for low-unit currencies (JPY, KRW, TWD, THB) and 1-unit for others.
    """
    base = (base_currency or "CNY").upper()
    if not local_currency or local_currency.upper() == base:
        return None
    local = local_currency.upper()
    rate_1, updated_date, source = get_live_rate(local, base)
    inverse_1, _, _ = get_live_rate(base, local)
    if rate_1 is None or rate_1 <= 0 or inverse_1 is None or inverse_1 <= 0:
        return None

    unit = 10000 if local in ("VND", "IDR", "IRR", "LAK") else (100 if local in ("JPY", "KRW", "ISK", "HUF", "CLP", "COP") else 1)
    converted_unit = round(rate_1 * unit, 2 if unit >= 100 else 4)
    return {
        "local_currency": local,
        "base_currency": base,
        "unit": unit,
        "rate_per_1": rate_1,
        "rate_per_unit": converted_unit,
        "inverse_rate": round(inverse_1, 4),
        "display_text": f"{unit:,} {local} ≈ {converted_unit} {base}",
        "updated_date": updated_date,
        "source": source,
    }
