from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup, Tag

from app.config import settings
from app.models import PriceWatch
from app.providers.base import NoMatchingInventoryError, ProviderResult, VerificationRequiredError
from app.providers.generic_web import (
    GenericWebPriceProvider,
    _extract_price_from_document,
    _infer_platform_from_url,
)
from app.services.browser_session import (
    RenderedPage,
    detect_verification_page,
    render_urls_in_ephemeral_browser,
    render_urls_in_persistent_browser,
    resolve_proxy_url,
)
from app.services.fx_live import get_live_rate, get_live_rate_async
from app.services.http_client import probe_google_reachable, safe_impersonated_get
from app.services.url_guard import is_authenticated_ota_url

logger = logging.getLogger(__name__)

_SOLD_OUT_MARKERS = (
    "暂无空房",
    "我们网站上已售完",
    "我们已售完",
    "所选日期无空房",
    "所选日期暂无空房",
    "已全部订满",
    "we have no availability",
    "no availability on our site",
    "sold out for your dates",
    "sold out on our site",
    "no rooms available",
    "not currently accepting bookings",
)

_LOGIN_URL_MARKERS = ("/account/signin", "/login", "passport.ctrip.com", "signin.agoda.com")
_LOGIN_TITLE_MARKERS = ("sign in to trip.com", "登录", "sign in")

_BREAKFAST_POS_RE = re.compile(
    r"(?<![不无])(?:含早餐|包含早餐|免费早餐|附早餐|含双早|含单早|含早)"
    r"|(?:(?:free|good|very\s+good|superb|fabulous|wonderful|exceptional|continental|buffet)\s+)?breakfast\s+included"
    r"|free\s+breakfast",
    re.IGNORECASE,
)
_BREAKFAST_NEG_RE = re.compile(
    r"(?:不含早餐|无早餐|不含早|可选早餐|早餐可选|早餐另付|收费早餐"
    r"|breakfast\s+optional|no\s+breakfast|breakfast\s+available\s+for)",
    re.IGNORECASE,
)
_FREE_CANCEL_POS_RE = re.compile(
    r"(?:免费取消|可免费取消|free\s+cancellation)",
    re.IGNORECASE,
)
_FREE_CANCEL_NEG_RE = re.compile(
    r"(?:不可退款|不可取消|不退不改|non[-\s]?refundable)",
    re.IGNORECASE,
)
_ORIGINAL_PRICE_STRIP_RE = re.compile(
    r"(?:原价|Original\s+price)\s*[:：]?\s*(?:[A-Z]{3}\s*|[¥￥$€£฿₩]\s*)?[0-9]{1,3}(?:,[0-9]{3})*(?:\.\d{1,2})?\s*(?:元|円|日元|[A-Z]{3})?",
    re.IGNORECASE,
)
_ONLINE_TAX_PLUS_RE = re.compile(
    r"\+\s*(?:[A-Z]{3}\s*|[¥￥$€£฿₩]\s*)?([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.(\d{1,2}))?"
)
_AMOUNT_RE = re.compile(r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.(\d{1,2}))?")


def _calc_nights(check_in: str | None, check_out: str | None) -> int:
    if not check_in or not check_out:
        return 1
    try:
        return max(1, (date.fromisoformat(check_out) - date.fromisoformat(check_in)).days)
    except ValueError:
        return 1


def _parse_int_opt(val: Any, default: int, minimum: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return max(minimum, int(val))
    except (TypeError, ValueError):
        return default


def _parse_bool_opt(val: Any) -> bool | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return val
    low = str(val).strip().lower()
    if low in ("true", "1", "yes", "y", "含早", "免费取消"):
        return True
    if low in ("false", "0", "no", "n", "不含早"):
        return False
    return None


def _parse_children_ages(extra: dict[str, Any], children: int) -> list[int]:
    raw = extra.get("children_ages")
    ages: list[int] = []
    if isinstance(raw, list):
        for x in raw:
            try:
                ages.append(max(0, min(17, int(x))))
            except (TypeError, ValueError):
                pass
    elif isinstance(raw, str) and raw.strip():
        for part in re.split(r"[,，\s]+", raw.strip()):
            if part:
                try:
                    ages.append(max(0, min(17, int(part))))
                except ValueError:
                    pass
    while len(ages) < children:
        ages.append(8)
    return ages[:children]


def _set_qsl(pairs: list[tuple[str, str]], key: str, value: str, overwrite: bool = True) -> bool:
    exists = any(k == key for k, _ in pairs)
    if exists and not overwrite:
        return False
    new_pairs = [(k, v) for k, v in pairs if k != key]
    new_pairs.append((key, value))
    changed = new_pairs != pairs
    pairs[:] = new_pairs
    return changed


def _inject_hotel_dates_into_url(url: str, watch: PriceWatch) -> str:
    """Automatically injects check-in / check-out / occupancy (adults, children, ages, rooms)
    and currency query parameters into Booking.com, Agoda, Trip.com, and Ctrip hotel URLs.
    """
    if not url:
        return url

    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    extra = watch.extra_params or {}
    adults_explicit = "adults" in extra and extra.get("adults") is not None
    rooms_explicit = "rooms" in extra and extra.get("rooms") is not None
    children = _parse_int_opt(extra.get("children"), 0, minimum=0)
    children_ages = _parse_children_ages(extra, children)
    adults = _parse_int_opt(extra.get("adults"), 2, minimum=1)
    rooms = _parse_int_opt(extra.get("rooms"), 1, minimum=1)
    curr = (watch.currency or "CNY").upper()

    changed = False
    if "booking.com" in host:
        if watch.check_in:
            changed |= _set_qsl(pairs, "checkin", watch.check_in, overwrite=True)
        if watch.check_out:
            changed |= _set_qsl(pairs, "checkout", watch.check_out, overwrite=True)
        changed |= _set_qsl(pairs, "group_adults", str(adults), overwrite=adults_explicit)
        changed |= _set_qsl(pairs, "no_rooms", str(rooms), overwrite=rooms_explicit)
        if children > 0 or "children" in extra:
            changed |= _set_qsl(pairs, "group_children", str(children), overwrite=True)
            old_ages = [v for k, v in pairs if k == "age"]
            new_ages = [str(a) for a in children_ages]
            if old_ages != new_ages:
                pairs[:] = [(k, v) for k, v in pairs if k != "age"]
                for a in new_ages:
                    pairs.append(("age", a))
                changed = True
        changed |= _set_qsl(pairs, "selected_currency", curr, overwrite=True)
    elif "agoda.com" in host:
        if watch.check_in:
            changed |= _set_qsl(pairs, "checkIn", watch.check_in, overwrite=True)
        if watch.check_in and watch.check_out:
            changed |= _set_qsl(pairs, "los", str(_calc_nights(watch.check_in, watch.check_out)), overwrite=True)
        changed |= _set_qsl(pairs, "adults", str(adults), overwrite=adults_explicit)
        changed |= _set_qsl(pairs, "rooms", str(rooms), overwrite=rooms_explicit)
        if children > 0:
            changed |= _set_qsl(pairs, "children", str(children), overwrite=True)
            changed |= _set_qsl(pairs, "childages", ",".join(str(a) for a in children_ages), overwrite=True)
        changed |= _set_qsl(pairs, "currency", curr, overwrite=True)
    elif "trip.com" in host or "ctrip.com" in host:
        if watch.check_in:
            changed |= _set_qsl(pairs, "checkIn", watch.check_in, overwrite=True)
        if watch.check_out:
            changed |= _set_qsl(pairs, "checkOut", watch.check_out, overwrite=True)
        changed |= _set_qsl(pairs, "adult", str(adults), overwrite=adults_explicit)
        changed |= _set_qsl(pairs, "crn", str(rooms), overwrite=rooms_explicit)
        if children > 0:
            changed |= _set_qsl(pairs, "children", str(children), overwrite=True)
        if "trip.com" in host:
            changed |= _set_qsl(pairs, "curr", curr, overwrite=True)

    if not changed:
        return url
    return urlunparse(parsed._replace(query=urlencode(pairs, doseq=True)))


def _text_without_strikethrough(node: Tag) -> str:
    """Return visible text of a price container while completely excluding strikethrough
    original retail prices (`<s>`, `<del>`, `.bui-price-display__original`, `.prco-faux-price`).
    """
    parts: list[str] = []

    def _walk(el: Any) -> None:
        if isinstance(el, str):
            parts.append(el)
            return
        if not isinstance(el, Tag):
            return
        if el.name in ("s", "del", "script", "style"):
            return
        classes = " ".join(el.get("class") or []).lower()
        if any(
            bad in classes
            for bad in ("bui-price-display__original", "prco-faux-price", "crossed", "strike")
        ):
            return
        aria = str(el.get("aria-label") or "").lower()
        if aria.startswith("原价") or aria.startswith("original price"):
            return
        for child in el.children:
            _walk(child)

    _walk(node)
    text = " ".join("".join(parts).split())
    text = _ORIGINAL_PRICE_STRIP_RE.sub("", text).strip()
    return text


_DOLLAR_CURRENCIES = frozenset({"USD", "HKD", "TWD", "AUD", "CAD", "SGD", "NZD", "MXN"})

# Ordered (currency, CJK names, prefixed-symbol/ISO regex on upper-cased text). Specific CJK names
# (港元/美元/新台币/韩元...) MUST be checked before the generic `元` -> CNY rule, and prefixed dollar
# symbols (HK$/US$/NT$/A$/C$/S$...) before the bare `$` rule.
_CURRENCY_NAME_RULES: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("JPY", ("円", "日元", "日圆", "日幣", "日币"), r"(?<![A-Z])(?:JPY\b|JP[¥￥])"),
    ("HKD", ("港元", "港币", "港幣", "港纸"), r"(?<![A-Z])(?:HK\$|HKD\b)"),
    ("TWD", ("新台币", "新台幣", "台币", "台幣"), r"(?<![A-Z])(?:NT\$|TWD\b)"),
    ("MOP", ("澳门元", "澳门币", "澳門幣", "澳門元"), r"(?<![A-Z])(?:MOP\$|MOP\b)"),
    ("SGD", ("新加坡元", "新加坡币", "新加坡幣", "新币", "新幣", "新元"), r"(?<![A-Z])(?:SG\$|S\$|SGD\b)"),
    ("NZD", ("纽元", "紐元", "纽币", "新西兰元"), r"(?<![A-Z])(?:NZ\$|NZD\b)"),
    ("AUD", ("澳元", "澳币", "澳幣", "澳大利亚元"), r"(?<![A-Z])(?:AU\$|A\$|AUD\b)"),
    ("CAD", ("加元", "加币", "加幣", "加拿大元"), r"(?<![A-Z])(?:CA\$|C\$|CAD\b)"),
    ("MXN", ("墨西哥比索",), r"(?<![A-Z])(?:MX\$|MXN\b)"),
    ("USD", ("美元", "美金"), r"(?<![A-Z])(?:US\$|USD\b)"),
    ("EUR", ("欧元", "歐元"), None),
    ("GBP", ("英镑", "英鎊"), None),
    ("KRW", ("韩元", "韓元", "韩币", "韓幣"), None),
    ("THB", ("泰铢", "泰銖"), None),
    ("CHF", ("瑞士法郎",), None),
    ("RUB", ("卢布", "盧布"), None),
    ("VND", ("越南盾",), None),
    ("IDR", ("印尼盾",), None),
    ("MYR", ("令吉", "马币", "林吉特"), None),
)

# Currency-aware lower bound for a plausible hotel room price (per-night or stay total). Meant only to
# filter noise such as "Option 2" / review counts — NEVER to drop genuine USD/EUR 40-90 nightly rates.
_MIN_PLAUSIBLE_PRICE: dict[str, float] = {
    "USD": 15, "EUR": 15, "GBP": 15, "CHF": 15, "AUD": 15, "CAD": 15, "SGD": 15, "NZD": 15,
    "CNY": 50, "HKD": 80, "MOP": 80, "TWD": 300, "THB": 300, "MYR": 40, "MXN": 200,
    "PHP": 500, "INR": 600, "JPY": 1500, "KRW": 15000, "IDR": 100000, "VND": 150000, "RUB": 800,
}


def _min_plausible_price(currency: str | None) -> float:
    return float(_MIN_PLAUSIBLE_PRICE.get((currency or "").upper(), 10))


def _detect_currency_from_price_text(text: str, default_curr: str) -> str:
    from app.services.currency import SUPPORTED_CURRENCIES
    from app.services.fx_live import _FALLBACK_USD_RATES

    upper = text.upper()
    for code, cjk_names, sym_re in _CURRENCY_NAME_RULES:
        if any(name in text for name in cjk_names):
            return code
        if sym_re and re.search(sym_re, upper):
            return code
    if "元" in text or "人民币" in text or re.search(r"\b(?:CNY|RMB)\b|CN[¥￥]", upper):
        return "CNY"
    if "$" in text:
        # Bare `$` is ambiguous: trust the watch currency when it is itself a dollar currency
        dflt = (default_curr or "").upper()
        return dflt if dflt in _DOLLAR_CURRENCIES else "USD"
    if "€" in text or re.search(r"\bEUR\b", upper):
        return "EUR"
    if "£" in text or re.search(r"\bGBP\b", upper):
        return "GBP"
    if "₩" in text or re.search(r"\bKRW\b", upper):
        return "KRW"
    if "฿" in text or re.search(r"\bTHB\b", upper):
        return "THB"
    known_iso = set(SUPPORTED_CURRENCIES) | set(_FALLBACK_USD_RATES.keys())
    for m_iso in re.finditer(r"\b([A-Z]{3})\b", upper):
        cand = m_iso.group(1)
        if cand in known_iso:
            return cand
    return (default_curr or "CNY").upper()


def _parse_price_amount(text: str, default_curr: str) -> tuple[float | None, str]:
    cleaned = _ORIGINAL_PRICE_STRIP_RE.sub("", text)
    m_curr_label = re.search(r"(?:现价|当前价格|Current\s+price)\s*[:：]?\s*(.+)$", cleaned, re.IGNORECASE)
    target = m_curr_label.group(1) if m_curr_label else cleaned
    m = _AMOUNT_RE.search(target)
    if not m:
        return None, (default_curr or "CNY").upper()
    whole = m.group(1).replace(",", "")
    frac = m.group(2)
    try:
        val = float(f"{whole}.{frac}" if frac else whole)
    except ValueError:
        return None, (default_curr or "CNY").upper()
    if val <= 0:
        return None, (default_curr or "CNY").upper()
    return val, _detect_currency_from_price_text(target, default_curr)


def _row_has_breakfast(row_text: str) -> bool:
    if _BREAKFAST_POS_RE.search(row_text):
        return True
    if _BREAKFAST_NEG_RE.search(row_text):
        return False
    return False


def _row_has_free_cancellation(row_text: str) -> bool:
    if _FREE_CANCEL_NEG_RE.search(row_text) and not _FREE_CANCEL_POS_RE.search(row_text):
        return False
    return bool(_FREE_CANCEL_POS_RE.search(row_text))


def _row_matches_room_keyword(room_name: str, row_text: str, keyword: str) -> bool:
    haystack = f"{room_name} {row_text}".lower()
    tokens = [t.strip().lower() for t in re.split(r"[|,，/]+", keyword) if t.strip()]
    if not tokens:
        return True
    return any(tok in haystack for tok in tokens)


def _describe_hotel_filters(extra: dict[str, Any]) -> str:
    parts: list[str] = []
    if extra.get("adults") or extra.get("rooms") or extra.get("children"):
        adults = _parse_int_opt(extra.get("adults"), 2, minimum=1)
        rooms = _parse_int_opt(extra.get("rooms"), 1, minimum=1)
        children = _parse_int_opt(extra.get("children"), 0, minimum=0)
        occ = f"{adults}成人"
        if children > 0:
            occ += f"{children}儿童"
        occ += f"{rooms}间"
        parts.append(occ)
    bf = _parse_bool_opt(extra.get("breakfast"))
    if bf is True:
        parts.append("含早餐")
    elif bf is False:
        parts.append("不含早")
    if _parse_bool_opt(extra.get("free_cancellation")) is True:
        parts.append("免费取消")
    kw = str(extra.get("room_keyword") or "").strip()
    if kw:
        parts.append(f"房型含「{kw}」")
    return " / ".join(parts)


def _cached_strict_fx_rate(src: str, dst: str) -> float | None:
    """Strict (no static fallback) FX lookup for the sync parsers. Uses `cache_only=True` so it never
    performs blocking network I/O inside the event loop — async callers pre-warm the cache via
    `_prewarm_fx_rates` first. Returns None (instead of raising) when no live rate is available.
    """
    if (src or "").upper() == (dst or "").upper():
        return 1.0
    try:
        rate, _, _ = get_live_rate(src, dst, allow_fallback=False, cache_only=True)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("FX lookup %s->%s failed: %s", src, dst, exc)
        return None
    if rate is None or rate <= 0:
        return None
    return float(rate)


async def _prewarm_fx_rates(target_curr: str, currencies: set[str] | None = None) -> None:
    """Warm the live FX cache off the event loop for every distinct quote currency -> target."""
    target = (target_curr or "CNY").upper()
    for cur in sorted({c.upper() for c in (currencies or {"USD"}) if c} - {target}):
        try:
            await get_live_rate_async(cur, target, allow_fallback=False)
        except Exception as exc:
            logger.warning("FX pre-warm %s->%s failed (quotes in %s may be dropped): %s", cur, target, cur, exc)


def _select_best_hotel_offer(
    *,
    platform: str,
    platform_code: str,
    all_offers: list[dict[str, Any]],
    matched_offers: list[dict[str, Any]],
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult:
    extra = watch.extra_params or {}
    want_breakfast = _parse_bool_opt(extra.get("breakfast"))
    want_free_cancel = _parse_bool_opt(extra.get("free_cancellation"))
    room_keyword = str(extra.get("room_keyword") or "").strip()
    price_mode = str(extra.get("price_mode") or "total_tax_included").strip().lower()
    nights = _calc_nights(watch.check_in, watch.check_out)

    has_strict_filters = (
        (want_breakfast is not None) or (want_free_cancel is True) or bool(room_keyword)
    )
    if has_strict_filters and not matched_offers:
        filter_desc = _describe_hotel_filters(extra) or "指定筛选条件"
        raise NoMatchingInventoryError(
            f"{platform} 当前共有 {len(all_offers)} 个可订报价，但没有符合筛选条件（{filter_desc}）的房型，可能已售罄。"
        )

    pool = matched_offers if matched_offers else all_offers
    target_curr = (watch.currency or "CNY").upper()
    distinct_currs = {str(o.get("currency") or target_curr).upper() for o in pool}
    def _unverified_count(o: dict[str, Any]) -> int:
        return int(bool(o.get("tax_unverified"))) + int(bool(o.get("nights_unverified")))

    if len(distinct_currs) > 1:
        aligned_pool: list[tuple[int, float, dict[str, Any]]] = []
        for o in pool:
            oc = str(o.get("currency") or target_curr).upper()
            if oc == target_curr:
                aligned_pool.append((_unverified_count(o), float(o["total_price"]), o))
            else:
                rate = _cached_strict_fx_rate(oc, target_curr)
                if rate is None:
                    # Never cross-compare raw amounts of different currencies: drop just this quote (logged)
                    logger.warning(
                        "%s: dropping %s %.2f quote (%s) from mixed-currency pool %s: no live %s->%s FX rate",
                        platform, oc, float(o["total_price"]), o.get("room_name", ""),
                        sorted(distinct_currs), oc, target_curr,
                    )
                    continue
                aligned_pool.append((_unverified_count(o), round(float(o["total_price"]) * rate, 2), o))
        if not aligned_pool:
            raise RuntimeError(
                f"{platform} 房型包含多币种（{', '.join(sorted(distinct_currs))}）且暂缺到 {target_curr} 的实时汇率，已拒绝跨币种混比。"
            )
        best = min(aligned_pool, key=lambda item: (item[0], item[1]))[2]
    else:
        # Verified quotes outrank unverified quotes (just like flight provider & ota_json_extractor)
        best = min(pool, key=lambda o: (_unverified_count(o), o["total_price"]))

    rooms = _parse_int_opt(extra.get("rooms"), 1, minimum=1)
    rooms_tag = f"{rooms}间" if rooms > 1 else ""
    if price_mode == "per_night" and nights > 1:
        reported_price = round(best["total_price"] / nights, 2)
        mode_label = f"含税每晚均价({nights}晚{rooms_tag}拆算)"
    else:
        reported_price = round(best["total_price"], 2)
        stay_desc = f"{nights}晚{rooms_tag}" if (nights > 1 or rooms > 1) else ""
        mode_label = f"含税总价({stay_desc})" if stay_desc else "含税总价"

    note_bits = [f"{platform} {mode_label}"]
    if best.get("room_name"):
        note_bits.append(best["room_name"])
    if best.get("has_breakfast"):
        note_bits.append("含早")
    if best.get("free_cancellation"):
        note_bits.append("免费取消")
    if (best.get("tax_added") or 0) > 0:
        note_bits.append(f"已加+{best['tax_added']:g}税费")
    unverified_filters: list[str] = []
    if best.get("tax_unverified"):
        unverified_filters.append("含税口径")
    if best.get("nights_unverified"):
        unverified_filters.append("晚数口径")
    if unverified_filters:
        note_bits.append(f"⚠️未核验:{'/'.join(unverified_filters)}")
    extra_meta: dict[str, Any] = {"unverified_filters": unverified_filters} if unverified_filters else {}

    return ProviderResult(
        price=reported_price,
        currency=best["currency"],
        source_platform=platform,
        platform_code=platform_code,
        source_url=dated_url,
        typical_low=watch.typical_low,
        typical_high=watch.typical_high,
        note=" · ".join(note_bits) + f" ({source_tag})",
        raw_meta={
            "room_name": best.get("room_name", ""),
            "base_price": best.get("base_price", reported_price),
            "tax_added": best.get("tax_added", 0.0),
            "total_stay_price": best["total_price"],
            "nights": nights,
            "price_mode": price_mode,
            "has_breakfast": best.get("has_breakfast", False),
            "free_cancellation": best.get("free_cancellation", False),
            "matched_count": len(matched_offers),
            "total_rows": len(all_offers),
            **extra_meta,
        },
    )


def _parse_booking_room_table(
    html: str,
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult | None:
    """Structured Booking.com room-table parser (`#hprt-table`).
    Reads actual discounted room price (strictly excludes strikethrough original retail prices),
    adds any separately listed online taxes/fees, and enforces strict hidden filters.
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("table#hprt-table tbody tr, tr.js-rt-block-row")
    if not rows:
        page_text = soup.get_text(" ", strip=True).lower()
        if any(m in page_text for m in _SOLD_OUT_MARKERS):
            raise NoMatchingInventoryError("Booking 所选日期暂无空房，可能已售罄。")
        return None

    extra = watch.extra_params or {}
    want_breakfast = _parse_bool_opt(extra.get("breakfast"))
    want_free_cancel = _parse_bool_opt(extra.get("free_cancellation"))
    room_keyword = str(extra.get("room_keyword") or "").strip()
    default_curr = (watch.currency or "CNY").upper()

    all_offers: list[dict[str, Any]] = []
    matched_offers: list[dict[str, Any]] = []
    current_room_name = ""

    for tr in rows:
        room_el = tr.select_one(
            ".hprt-roomtype-icon-link, .hprt-roomtype-link, span.hprt-roomtype-icon-link"
        )
        if room_el:
            cand_name = " ".join(room_el.get_text(" ", strip=True).split())
            if cand_name:
                current_room_name = cand_name

        price_node = None
        for sel in (
            ".bui-price-display__value",
            "[data-testid='price-and-discounted-price']",
            ".prco-valign-middle-helper",
            ".hprt-price-price-standard",
            ".hprt-price-price-actual",
        ):
            found = tr.select_one(sel)
            if found is not None:
                price_node = found
                break

        if price_node is None:
            continue

        price_text = _text_without_strikethrough(price_node)
        base_price, row_curr = _parse_price_amount(price_text, default_curr)
        if base_price is None:
            continue

        tax_added = 0.0
        tax_node = tr.select_one(".prd-taxes-and-fees-under-price, [data-testid='taxes-and-charges']")
        tax_text = " ".join(tax_node.get_text(" ", strip=True).split()) if tax_node else ""
        if tax_text:
            m_plus = _ONLINE_TAX_PLUS_RE.search(tax_text)
            if m_plus:
                whole = m_plus.group(1).replace(",", "")
                frac = m_plus.group(2)
                try:
                    tax_added = float(f"{whole}.{frac}" if frac else whole)
                except ValueError:
                    tax_added = 0.0

        rooms = _parse_int_opt(extra.get("rooms"), 1, minimum=1)
        # Booking `#hprt-table` displays per-room stay price; scale cleanly by `rooms` when rooms > 1
        unit_base = round(base_price * rooms, 2)
        unit_tax = round(tax_added * rooms, 2)
        total_price = round(unit_base + unit_tax, 2)
        row_text = " ".join(tr.get_text(" ", strip=True).split())
        has_bf = _row_has_breakfast(row_text)
        has_fc = _row_has_free_cancellation(row_text)

        offer = {
            "room_name": current_room_name,
            "base_price": unit_base,
            "tax_added": unit_tax,
            "total_price": total_price,
            "currency": row_curr,
            "has_breakfast": has_bf,
            "free_cancellation": has_fc,
        }
        all_offers.append(offer)

        if want_breakfast is True and not has_bf:
            continue
        if want_breakfast is False and has_bf:
            continue
        if want_free_cancel is True and not has_fc:
            continue
        if room_keyword and not _row_matches_room_keyword(current_room_name, row_text, room_keyword):
            continue
        matched_offers.append(offer)

    if not all_offers:
        return None

    return _select_best_hotel_offer(
        platform="Booking",
        platform_code="booking",
        all_offers=all_offers,
        matched_offers=matched_offers,
        watch=watch,
        dated_url=dated_url,
        source_tag=source_tag,
    )


def _parse_agoda_room_page(
    html: str,
    visible_text: str,
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult | None:
    """Structured Agoda hotel room parser.
    Agoda renders per-night tax-included rates (`¥ 2,455 / 含税单价`) or stay totals (`含税总价`),
    strictly separated from crossed-out retail prices (`原价: ¥ 2,529`) and coupon lines (`已减296 RMB`).
    Automatically multiplies per-night rates by `nights` so comparisons against Booking's stay total
    are strictly apples-to-apples!
    """
    extra = watch.extra_params or {}
    want_breakfast = _parse_bool_opt(extra.get("breakfast"))
    want_free_cancel = _parse_bool_opt(extra.get("free_cancellation"))
    room_keyword = str(extra.get("room_keyword") or "").strip()
    default_curr = (watch.currency or "CNY").upper()
    nights = _calc_nights(watch.check_in, watch.check_out)

    lines = [ln.strip() for ln in (visible_text or "").splitlines() if ln.strip()]
    joined_low = " ".join(lines).lower()

    all_offers: list[dict[str, Any]] = []
    matched_offers: list[dict[str, Any]] = []

    # Locate start of room section ("选择房型" / "Select your room") to skip header/nav noise
    start_idx = 0
    for idx, ln in enumerate(lines):
        if ln in ("选择房型", "Select your room", "Rooms") or "选择房型" in ln:
            start_idx = idx
            break
    room_lines = lines[start_idx:]

    # Track current room name and option blocks separated by "选项 N" / "Option N"
    current_room = ""
    i = 0
    while i < len(room_lines):
        ln = room_lines[i]
        # Detect room title headers (e.g. "Renewal Superior Queen Room, Non-Smoking", "高级双床房")
        if (
            len(ln) >= 6
            and len(ln) <= 95
            and (
                re.search(r"(?:Room|Suite|Studio|Twin|Queen|King|Double|Single|大床房|双床房|套房|标准间|客房)", ln, re.IGNORECASE)
            )
            and not re.search(r"(?:查看|更多|评分|优惠|原价|已减|选项|含税|照片|点评|酒店住宿)", ln)
        ):
            current_room = ln

        # Trigger on Agoda's price unit marker line — STRICT tax-included guard:
        # Inspect ONLY the current line (plus the immediate subtitle line if it is NOT another price/unit line)
        # so an adjacent pre-tax or tax-included line NEVER bleeds across rows!
        _UNIT_LINE_RE = re.compile(r"(?:含税单价|每晚|per\s*night|含税总价|总价|total\s+for\s+\d+\s+night)", re.IGNORECASE)
        is_per_night_marker = bool(re.search(r"(?:含税单价|每晚|per\s*night)", ln, re.IGNORECASE))
        is_total_marker = bool(re.search(r"(?:含税总价|总价|total\s+for\s+\d+\s+night)", ln, re.IGNORECASE))
        if is_per_night_marker or is_total_marker:
            tax_ctx_parts = [ln]
            if i + 1 < len(room_lines) and not _UNIT_LINE_RE.search(room_lines[i + 1]):
                tax_ctx_parts.append(room_lines[i + 1])
            nearby_tax_ctx = " ".join(tax_ctx_parts).lower()
            is_pre_tax = bool(
                re.search(
                    r"(?:不含税|税前|before\s*tax|excl\.?\s*tax|excluding\s*tax|\+\s*税|\+\s*tax|plus\s*tax)",
                    nearby_tax_ctx,
                    re.IGNORECASE,
                )
            )
            has_tax_incl = bool(
                re.search(
                    r"(?:含税|含稅|tax(?:es)?\s*(?:and\s*fees\s*)?included|incl\.?\s*tax|including\s*tax)",
                    nearby_tax_ctx,
                    re.IGNORECASE,
                )
            )
            if is_pre_tax or not has_tax_incl:
                i += 1
                continue

            # Look at current line or back 1..3 lines for the actual discounted price (skipping "原价" & "已减")
            found_val: float | None = None
            found_curr = default_curr
            for back in range(0, 4):
                if i - back < 0:
                    break
                cand = room_lines[i - back]
                if "原价" in cand or "已减" in cand or "save" in cand.lower():
                    continue
                # Sometimes currency symbol is on line i-2 ("¥") and number is on line i-1 ("2,455")
                combined = cand
                if i - back - 1 >= 0 and len(room_lines[i - back - 1]) <= 4:
                    prev_tok = room_lines[i - back - 1]
                    if prev_tok in ("¥", "￥", "$", "S$", "HK$", "US$", "€", "£", "NT$", "CNY", "JPY", "SGD", "USD"):
                        combined = f"{prev_tok} {cand}"
                val, curr = _parse_price_amount(combined, default_curr)
                if val is not None and val >= _min_plausible_price(curr):
                    found_val = val
                    found_curr = curr
                    break

            if found_val is not None:
                # Context window for breakfast / cancellation flags (up to 15 lines before marker)
                block_start = max(0, i - 16)
                for b in range(i - 1, block_start - 1, -1):
                    if re.match(r"^(?:选项|Option)\s*\d+", room_lines[b], re.IGNORECASE):
                        block_start = b
                        break
                block_text = " ".join(room_lines[block_start : i + 1])

                rooms = _parse_int_opt(extra.get("rooms"), 1, minimum=1)
                already_multi_room = rooms <= 1 or bool(
                    re.search(rf"(?:{rooms}\s*间|{rooms}\s*rooms?)", nearby_tax_ctx, re.IGNORECASE)
                )
                room_mult = 1 if (is_total_marker and already_multi_room) else rooms
                total_stay = (
                    round(found_val * nights * room_mult, 2)
                    if (is_per_night_marker and not is_total_marker)
                    else round(found_val * room_mult, 2)
                )
                has_bf = _row_has_breakfast(block_text)
                has_fc = _row_has_free_cancellation(block_text)

                offer = {
                    "room_name": current_room,
                    "base_price": found_val,
                    "tax_added": 0.0,
                    "total_price": total_stay,
                    "currency": found_curr,
                    "has_breakfast": has_bf,
                    "free_cancellation": has_fc,
                }
                all_offers.append(offer)
                ok = True
                if want_breakfast is True and not has_bf:
                    ok = False
                elif want_breakfast is False and has_bf:
                    ok = False
                if want_free_cancel is True and not has_fc:
                    ok = False
                if room_keyword and not _row_matches_room_keyword(current_room, block_text, room_keyword):
                    ok = False
                if ok:
                    matched_offers.append(offer)
        i += 1

    if not all_offers:
        if any(m in joined_low for m in _SOLD_OUT_MARKERS):
            raise NoMatchingInventoryError("Agoda 所选日期暂无空房，可能已售罄。")
        return None

    return _select_best_hotel_offer(
        platform="Agoda",
        platform_code="agoda",
        all_offers=all_offers,
        matched_offers=matched_offers,
        watch=watch,
        dated_url=dated_url,
        source_tag=source_tag,
    )


def _parse_trip_hotel_page(
    visible_text: str,
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult | None:
    """Structured Trip.com hotel room-table parser.
    Anchors strictly on Trip.com's `Total price: CNY 10,167` / `总价：...` tax-included lines
    so promo banners (`Up to CNY 80 off`) and paid breakfast add-ons (`breakfast for CNY 104.99`)
    can NEVER be mistaken for room prices!
    """
    extra = watch.extra_params or {}
    want_breakfast = _parse_bool_opt(extra.get("breakfast"))
    want_free_cancel = _parse_bool_opt(extra.get("free_cancellation"))
    room_keyword = str(extra.get("room_keyword") or "").strip()
    default_curr = (watch.currency or "CNY").upper()

    lines = [ln.strip() for ln in (visible_text or "").splitlines() if ln.strip()]
    joined_low = " ".join(lines).lower()

    total_re = re.compile(r"(?:Total\s+price|总价|含税总价)\s*[:：]\s*(.+)", re.IGNORECASE)

    all_offers: list[dict[str, Any]] = []
    matched_offers: list[dict[str, Any]] = []
    current_room = ""

    for idx, ln in enumerate(lines):
        if (
            4 <= len(ln) <= 95
            and re.search(r"(?:Room|Suite|Studio|Twin|Queen|King|Double|Single|大床房|双床房|套房|标准间|客房)", ln, re.IGNORECASE)
            and not re.search(r"(?:Room\s+Details|Room\s+only|1\s+room\s*×|View\s+Other|All\s+properties|Up\s+to|off|promo|coupon)", ln, re.IGNORECASE)
        ):
            current_room = ln

        m_tot = total_re.match(ln)
        if not m_tot:
            continue

        val, curr = _parse_price_amount(m_tot.group(1), default_curr)
        if val is None or val < _min_plausible_price(curr):
            continue

        # Context window for breakfast / cancellation policies right above the Total price line
        win_start = max(0, idx - 10)
        for b in range(idx - 1, win_start - 1, -1):
            if lines[b] in ("Reserve", "Book at This Price", "Room Details", "预订", "立即预订"):
                win_start = b + 1
                break
        block_text = " ".join(lines[win_start : min(len(lines), idx + 2)])
        has_bf = _row_has_breakfast(block_text)
        has_fc = _row_has_free_cancellation(block_text)

        offer = {
            "room_name": current_room,
            "base_price": val,
            "tax_added": 0.0,
            "total_price": round(val, 2),
            "currency": curr,
            "has_breakfast": has_bf,
            "free_cancellation": has_fc,
        }
        all_offers.append(offer)

        ok = True
        if want_breakfast is True and not has_bf:
            ok = False
        elif want_breakfast is False and has_bf:
            ok = False
        if want_free_cancel is True and not has_fc:
            ok = False
        if room_keyword and not _row_matches_room_keyword(current_room, block_text, room_keyword):
            ok = False
        if ok:
            matched_offers.append(offer)

    if not all_offers:
        if any(m in joined_low for m in _SOLD_OUT_MARKERS):
            raise NoMatchingInventoryError("Trip.com 所选日期暂无可订房型，可能已售罄。")
        return None

    return _select_best_hotel_offer(
        platform="Trip.com",
        platform_code="trip",
        all_offers=all_offers,
        matched_offers=matched_offers,
        watch=watch,
        dated_url=dated_url,
        source_tag=source_tag,
    )


def _extract_embedded_json_blobs(html: str) -> list[Any]:
    """Extract structured JSON blobs from `<script id="__NEXT_DATA__">`, `window.__INITIAL_STATE__`,
    or `window.initParams` blocks so OTA parsers prefer deterministic JSON over visible-text heuristics.
    """
    blobs: list[Any] = []
    if not html:
        return blobs
    try:
        soup = BeautifulSoup(html, "html.parser")
        next_data = soup.find("script", attrs={"id": "__NEXT_DATA__"})
        if next_data and next_data.string:
            parsed = json.loads(next_data.string)
            if isinstance(parsed, (dict, list)):
                blobs.append(parsed)
    except Exception as exc:
        logger.debug("Failed to parse __NEXT_DATA__ JSON blob (len=%d): %s", len(html), exc)

    for marker in ("window.__INITIAL_STATE__", "window.initParams", "window.__PRELOADED_STATE__"):
        idx = html.find(marker)
        if idx == -1:
            continue
        eq_idx = html.find("=", idx)
        if eq_idx == -1:
            continue
        snippet = html[eq_idx + 1 : eq_idx + 400_000].lstrip()
        if not snippet.startswith(("{", "[")):
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(snippet)
            if isinstance(obj, (dict, list)):
                blobs.append(obj)
        except Exception as exc:
            logger.debug("Failed to decode embedded JSON after %s: %s", marker, exc)
            continue
    return blobs


def _to_positive_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if f > 0 else None
    if isinstance(val, str):
        parsed, _ = _parse_price_amount(val, "CNY")
        return parsed
    if isinstance(val, dict):
        for k in (
            "totalPriceWithTax",
            "inclusivePrice",
            "totalPrice",
            "total",
            "amount",
            "displayPrice",
            "price",
            "value",
            "salePrice",
        ):
            if k in val:
                got = _to_positive_float(val[k])
                if got is not None:
                    return got
    return None


_PER_NIGHT_JSON_KEYS = frozenset(
    {"pricePerNightWithTax", "pricePerNight", "avgPrice", "averagePrice", "nightlyPrice"}
)
_PER_NIGHT_UNIT_RE = re.compile(r"(?:每晚|均价|单晚|per[\s_-]*night|/\s*night|nightly|\bavg\b|average|\bnight\b)", re.IGNORECASE)
_TOTAL_UNIT_RE = re.compile(r"(?:总价|全程|\btotal\b|stay[\s_]*total|all[\s_]*nights)", re.IGNORECASE)


def _extract_offer_from_json_node(
    node: dict[str, Any],
    *,
    default_curr: str,
    nights: int,
    rooms: int = 1,
    parent_room_name: str = "",
) -> dict[str, Any] | None:
    """Parse a single structured OTA room/rate JSON object into a normalized offer dict."""
    # Skip explicitly unavailable / sold-out entries
    for avail_key in ("isAvailable", "available", "bookable", "canBook", "hasInventory"):
        if node.get(avail_key) is False:
            return None
    for stock_key in ("stock", "remainRoom", "remainingRooms", "availableRooms"):
        st = node.get(stock_key)
        if isinstance(st, (int, float)) and st <= 0:
            return None
    status_str = str(node.get("status") or node.get("saleStatus") or "").lower()
    if status_str in ("sold_out", "soldout", "unavailable", "full"):
        return None

    room_name = ""
    for rk in (
        "roomName",
        "baseRoomName",
        "physicRoomName",
        "masterRoomName",
        "name",
        "title",
    ):
        rv = node.get(rk)
        if isinstance(rv, str) and rv.strip():
            room_name = rv.strip()
            break
    if not room_name:
        room_name = parent_room_name

    # Merge nested price sub-objects (common in Ctrip/Trip/Agoda XHR like `priceInfo`, `rateInfo`, `priceDetail`)
    merged_node = dict(node)
    for sub_k in ("priceInfo", "rateInfo", "priceDetail", "priceObj", "salePriceInfo"):
        sub = node.get(sub_k)
        if isinstance(sub, dict):
            for sk, sv in sub.items():
                if sk not in merged_node or merged_node[sk] is None:
                    merged_node[sk] = sv

    # Prefer explicit tax-included stay total over per-night rate
    total_price: float | None = None
    base_price: float | None = None
    tax_added = 0.0
    matched_price_key = ""
    price_key_is_total = False

    for tk in (
        "totalPriceWithTax",
        "taxIncludedTotalPrice",
        "stayTotalPrice",
        "totalInclusivePrice",
        "displayTotalPrice",
        "totalPrice",
        "totalAmount",
    ):
        v = _to_positive_float(merged_node.get(tk))
        if v is not None:
            total_price = v
            base_price = v
            matched_price_key = tk
            price_key_is_total = True
            break

    nights_unverified = False
    if total_price is None:
        unit_text = " ".join(
            str(merged_node.get(k) or "")
            for k in ("priceType", "priceScope", "unit", "rateUnit", "priceUnit", "priceDesc", "priceNote")
        ).lower()
        for pk in (
            "inclusivePrice",
            "pricePerNightWithTax",
            "pricePerNight",
            "avgPrice",
            "averagePrice",
            "nightlyPrice",
            "displayPrice",
            "salePrice",
            "roomPrice",
            "price",
        ):
            v = _to_positive_float(merged_node.get(pk))
            if v is not None:
                base_price = v
                matched_price_key = pk
                is_already_total = bool(
                    merged_node.get("isTotalPrice")
                    or merged_node.get("isStayTotal")
                    or str(merged_node.get("priceType") or "").lower() in ("total", "stay_total", "all_nights")
                    or (not _PER_NIGHT_UNIT_RE.search(unit_text) and _TOTAL_UNIT_RE.search(unit_text))
                )
                is_per_night = (not is_already_total) and (
                    pk in _PER_NIGHT_JSON_KEYS or bool(_PER_NIGHT_UNIT_RE.search(unit_text))
                )
                price_key_is_total = is_already_total
                if is_already_total:
                    total_price = v
                else:
                    # Ambiguous key (`price` / `displayPrice` / `inclusivePrice` ...) without an explicit
                    # per-night signal: keep the historical per-night assumption but flag it as unverified.
                    total_price = round(v * nights, 2)
                    nights_unverified = (not is_per_night) and nights > 1
                break

    curr = default_curr
    for ck in ("currency", "currencyCode", "priceCurrency"):
        cv = merged_node.get(ck)
        if isinstance(cv, str) and len(cv.strip()) == 3:
            curr = cv.strip().upper()
            break

    if total_price is None or total_price < _min_plausible_price(curr):
        return None

    # Tax status is evidence-based: tax-explicit keys, explicit flags, separate tax fields or tax text.
    from app.services.ota_json_extractor import _text_tax_flag  # lazy: that module imports this one

    tax_included_flag = merged_node.get("taxIncluded")
    if tax_included_flag is None:
        tax_included_flag = merged_node.get("isTaxIncluded")
    text_tax_flag = _text_tax_flag(merged_node)
    key_implies_tax_included = any(
        tok in matched_price_key.lower() for tok in ("withtax", "taxincluded", "inclusive")
    )
    tax_verified = tax_included_flag is True or key_implies_tax_included or text_tax_flag is True
    if tax_included_flag is not True and not key_implies_tax_included:
        for tax_k in ("taxFee", "tax", "taxesAndFees", "taxAmount"):
            raw_tax = merged_node.get(tax_k)
            tv = _to_positive_float(raw_tax)
            if tv is not None:
                tax_added = tv if (price_key_is_total or merged_node.get("isTotalPrice")) else round(tv * nights, 2)
                total_price = round(total_price + tax_added, 2)
                tax_verified = True
                break
            if isinstance(raw_tax, (int, float)) and not isinstance(raw_tax, bool) and raw_tax == 0:
                # Explicit zero tax field is evidence that nothing is added on top
                tax_verified = tax_included_flag is not False and text_tax_flag is not False
                break
        # If the rate card EXPLICITLY declares pre-tax (`taxIncluded: false` / "excl. tax" text) and
        # supplies NO separate tax figure, refuse to misreport a pre-tax price as tax-included!
        if (tax_included_flag is False or text_tax_flag is False) and tax_added == 0.0:
            return None

    # Scale per-room rates by `rooms` when rooms > 1 unless explicitly flagged as all-rooms total
    if rooms > 1:
        already_all_rooms = bool(
            merged_node.get("isAllRoomsTotal")
            or merged_node.get("includesAllRooms")
            or str(merged_node.get("roomPriceScope") or "").lower() in ("all_rooms", "order_total")
        )
        if not already_all_rooms:
            base_price = round((base_price or total_price) * rooms, 2)
            tax_added = round(tax_added * rooms, 2)
            total_price = round(total_price * rooms, 2)

    # Breakfast detection: explicit boolean / integer count / policy text
    has_bf: bool | None = None
    for bk in ("isBreakfastIncluded", "breakfastIncluded", "hasBreakfast", "freeBreakfast"):
        if isinstance(node.get(bk), bool):
            has_bf = bool(node[bk])
            break
    if has_bf is None:
        for cnt_k in ("breakfastCount", "mealCount", "breakfast"):
            cv = node.get(cnt_k)
            if isinstance(cv, bool):
                has_bf = cv
                break
            if isinstance(cv, (int, float)):
                has_bf = cv > 0
                break
    meal_text_parts = [
        str(node.get(k) or "")
        for k in ("mealInfo", "mealDesc", "breakfastDesc", "breakfastInfo", "breakfast", "benefits", "tags")
    ]
    meal_text = " ".join(meal_text_parts)
    if has_bf is None:
        has_bf = _row_has_breakfast(meal_text)

    # Free cancellation detection: explicit boolean / policy text
    # NOTE: `refundable: true` only means refundable (possibly with a fee) — it is NOT evidence of free
    # cancellation. Only `refundable: false` is used, as a negative signal.
    has_fc: bool | None = None
    for fk in ("isFreeCancellation", "freeCancellation", "freeCancel", "isFreeCancel"):
        if isinstance(node.get(fk), bool):
            has_fc = bool(node[fk])
            break
    if has_fc is None and node.get("refundable") is False:
        has_fc = False
    cancel_text_parts = [
        str(node.get(k) or "")
        for k in ("cancelInfo", "cancelDesc", "cancelPolicy", "cancellationPolicy", "refundPolicy", "tags")
    ]
    cancel_text = " ".join(cancel_text_parts)
    if has_fc is None:
        has_fc = _row_has_free_cancellation(cancel_text)

    full_text = f"{room_name} {meal_text} {cancel_text}"
    return {
        "room_name": room_name,
        "base_price": base_price or total_price,
        "tax_added": tax_added,
        "total_price": round(total_price, 2),
        "currency": curr,
        "has_breakfast": bool(has_bf),
        "free_cancellation": bool(has_fc),
        "tax_unverified": not tax_verified,
        "nights_unverified": nights_unverified,
        "_search_text": full_text,
    }


_IGNORED_JSON_CONTAINER_TOKENS: tuple[str, ...] = (
    "daily",
    "nightly",
    "calendar",
    "coupon",
    "promo",
    "discount",
    "voucher",
    "addon",
    "add_on",
    "extrabed",
    "extra_bed",
    "cancel",
    "refund",
    "recommend",
    "similar",
    "nearby",
    "competitor",
    "crosssell",
    "upsell",
    "otherhotel",
    "relatedhotel",
    "banner",
    "advert",
    "marketing",
    "cashback",
    "reward",
    "point",
    "feedetail",
    "taxdetail",
    "breakdown",
)
_SUB_RATE_LIST_KEYS: frozenset[str] = frozenset(
    {
        "ratePlans",
        "rates",
        "offers",
        "saleRooms",
        "subRooms",
        "roomRates",
        "products",
        "plans",
        "rooms",
        "roomList",
        "saleRoomMap",
        "saleRoomList",
        "rateList",
        "priceList",
        "roomRateList",
        "childRooms",
        "subRooms",
        "saleRooms",
        "options",
        "packages",
    }
)


def _is_blacklisted_json_key(key: str) -> bool:
    low = (key or "").lower()
    return any(tok in low for tok in _IGNORED_JSON_CONTAINER_TOKENS)


def _collect_structured_room_offers(
    payloads: list[Any],
    *,
    default_curr: str,
    nights: int,
    rooms: int = 1,
    room_list_keys: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Recursively traverse captured XHR / embedded JSON objects to collect structured room offers.
    Strictly ignores daily-rate breakdowns, coupons/promotions, add-ons, cancellation penalties,
    and nearby/recommended hotels so they can NEVER win `min(pool)`!
    """
    offers: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, float, bool, bool]] = set()
    allowed_sub_keys = _SUB_RATE_LIST_KEYS | set(room_list_keys)

    def _walk(obj: Any, parent_room: str = "", depth: int = 0) -> None:
        if depth > 10 or len(offers) >= 200:
            return
        if isinstance(obj, list):
            for item in obj[:120]:
                _walk(item, parent_room, depth + 1)
            return
        if not isinstance(obj, dict):
            return

        cur_room = parent_room
        for rk in ("roomName", "baseRoomName", "physicRoomName", "masterRoomName"):
            rv = obj.get(rk)
            if isinstance(rv, str) and rv.strip():
                cur_room = rv.strip()
                break

        # If this dict itself looks like a rate/offer card with direct or nested price + policy/room metadata
        _NESTED_PRICE_KEYS = ("priceInfo", "rateInfo", "priceDetail", "priceObj", "salePriceInfo")
        has_price_hint = any(
            k in obj
            for k in (
                "totalPriceWithTax",
                "taxIncludedTotalPrice",
                "stayTotalPrice",
                "totalInclusivePrice",
                "totalPrice",
                "inclusivePrice",
                "pricePerNightWithTax",
                "pricePerNight",
                "displayPrice",
                "salePrice",
                "roomPrice",
                *_NESTED_PRICE_KEYS,
            )
        )
        has_room_or_policy = bool(cur_room) or any(
            k in obj
            for k in (
                "roomName",
                "baseRoomName",
                "isBreakfastIncluded",
                "breakfastIncluded",
                "hasBreakfast",
                "mealInfo",
                "breakfastDesc",
                "breakfast",
                "isFreeCancellation",
                "freeCancellation",
                "freeCancel",
                "cancelInfo",
                "cancelPolicy",
            )
        )
        # If this node contains child rate-plan lists (e.g. a master room with nested `rates` / `saleRoomList`),
        # recurse into those child rate plans FIRST so a pre-tax/summary headline price on the parent room
        # never undercuts concrete bookable rate plans!
        sub_lists = [
            (k, v)
            for k, v in obj.items()
            if k in allowed_sub_keys and isinstance(v, (dict, list)) and v and not _is_blacklisted_json_key(k)
        ]
        if sub_lists:
            before_count = len(offers)
            for _k, v in sub_lists:
                _walk(v, cur_room, depth + 1)
            if len(offers) > before_count:
                return

        extracted_here = False
        if has_price_hint and has_room_or_policy:
            parsed = _extract_offer_from_json_node(
                obj, default_curr=default_curr, nights=nights, rooms=rooms, parent_room_name=cur_room
            )
            if parsed is not None:
                extracted_here = True
                sig = (parsed["room_name"], parsed["total_price"], parsed["has_breakfast"], parsed["free_cancellation"])
                if sig not in seen_keys:
                    seen_keys.add(sig)
                    offers.append(parsed)

        # If this node is already a concrete leaf rate card without nested sub-rate lists, stop recursing
        # so child objects (dailyPrices, couponInfo, taxBreakdown, etc.) are never extracted as fake rooms!
        if extracted_here:
            return

        # Recurse prioritized room-container keys first, skipping blacklisted non-room containers
        for k, v in obj.items():
            if _is_blacklisted_json_key(k):
                continue
            if isinstance(v, (dict, list)):
                if k in room_list_keys or depth < 6:
                    _walk(v, cur_room, depth + 1)

    for payload in payloads:
        data = payload.get("data", payload) if isinstance(payload, dict) and "data" in payload and "url" in payload else payload
        _walk(data)
    return offers


def _select_from_structured_json_offers(
    *,
    platform: str,
    platform_code: str,
    all_offers: list[dict[str, Any]],
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult | None:
    if not all_offers:
        return None
    extra = watch.extra_params or {}
    want_breakfast = _parse_bool_opt(extra.get("breakfast"))
    want_free_cancel = _parse_bool_opt(extra.get("free_cancellation"))
    room_keyword = str(extra.get("room_keyword") or "").strip()

    matched_offers: list[dict[str, Any]] = []
    for offer in all_offers:
        if want_breakfast is True and not offer["has_breakfast"]:
            continue
        if want_breakfast is False and offer["has_breakfast"]:
            continue
        if want_free_cancel is True and not offer["free_cancellation"]:
            continue
        if room_keyword and not _row_matches_room_keyword(
            offer["room_name"], offer.get("_search_text", ""), room_keyword
        ):
            continue
        matched_offers.append(offer)

    return _select_best_hotel_offer(
        platform=platform,
        platform_code=platform_code,
        all_offers=all_offers,
        matched_offers=matched_offers,
        watch=watch,
        dated_url=dated_url,
        source_tag=source_tag,
    )


def _parse_ctrip_hotel_json(
    xhr_json: list[dict[str, Any]],
    html: str,
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult | None:
    """Strict structured Ctrip hotel parser using captured XHR room JSON (`getHotelRoomList` /
    `saleRoomMap` / `roomList`) and embedded state JSON.
    NEVER falls back to blind page-wide currency regex (`nums[0]`) so promo banners or mismatched
    rooms can NEVER be misreported as valid hotel rates!
    """
    payloads: list[Any] = list(xhr_json or []) + _extract_embedded_json_blobs(html)
    default_curr = (watch.currency or "CNY").upper()
    nights = _calc_nights(watch.check_in, watch.check_out)
    rooms = _parse_int_opt((watch.extra_params or {}).get("rooms"), 1, minimum=1)
    offers = _collect_structured_room_offers(
        payloads,
        default_curr=default_curr,
        nights=nights,
        rooms=rooms,
        room_list_keys=("saleRoomMap", "physicRoomMap", "roomList", "baseRooms", "hotelRooms", "rooms"),
    )
    if not offers:
        low_html = (html or "").lower()
        if any(m in low_html for m in _SOLD_OUT_MARKERS):
            raise NoMatchingInventoryError("携程所选日期暂无空房，可能已售罄。")
        return None
    return _select_from_structured_json_offers(
        platform="携程",
        platform_code="ctrip",
        all_offers=offers,
        watch=watch,
        dated_url=dated_url,
        source_tag=f"{source_tag}/XHR",
    )


def _parse_agoda_hotel_json(
    xhr_json: list[dict[str, Any]],
    html: str,
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult | None:
    """Structured Agoda room JSON parser (preferred over visible-text line offsets)."""
    payloads: list[Any] = list(xhr_json or []) + _extract_embedded_json_blobs(html)
    default_curr = (watch.currency or "CNY").upper()
    nights = _calc_nights(watch.check_in, watch.check_out)
    rooms = _parse_int_opt((watch.extra_params or {}).get("rooms"), 1, minimum=1)
    offers = _collect_structured_room_offers(
        payloads,
        default_curr=default_curr,
        nights=nights,
        rooms=rooms,
        room_list_keys=("masterRooms", "rooms", "roomGridData", "offers", "cheapestRoom"),
    )
    if not offers:
        return None
    return _select_from_structured_json_offers(
        platform="Agoda",
        platform_code="agoda",
        all_offers=offers,
        watch=watch,
        dated_url=dated_url,
        source_tag=f"{source_tag}/JSON",
    )


def _parse_trip_hotel_json(
    xhr_json: list[dict[str, Any]],
    html: str,
    watch: PriceWatch,
    dated_url: str,
    source_tag: str,
) -> ProviderResult | None:
    """Structured Trip.com room JSON parser (preferred over visible-text fallback)."""
    payloads: list[Any] = list(xhr_json or []) + _extract_embedded_json_blobs(html)
    default_curr = (watch.currency or "CNY").upper()
    nights = _calc_nights(watch.check_in, watch.check_out)
    rooms = _parse_int_opt((watch.extra_params or {}).get("rooms"), 1, minimum=1)
    offers = _collect_structured_room_offers(
        payloads,
        default_curr=default_curr,
        nights=nights,
        rooms=rooms,
        room_list_keys=("roomInfoList", "saleRoomList", "roomList", "rooms"),
    )
    if not offers:
        return None
    return _select_from_structured_json_offers(
        platform="Trip.com",
        platform_code="trip",
        all_offers=offers,
        watch=watch,
        dated_url=dated_url,
        source_tag=f"{source_tag}/JSON",
    )


def _parse_google_hotels_http_html(
    html: str,
    watch: PriceWatch,
    search_url: str,
) -> ProviderResult | None:
    """Parse structured OTA quotes embedded in Google Travel Hotels SSR/AF_initDataCallback HTML.
    Enforces strict filter safety: refuses to return unverified rates when strict room-level
    filters (`breakfast`, `room_keyword`) are requested and cannot be verified from overview data.
    """
    extra = watch.extra_params or {}
    want_breakfast = _parse_bool_opt(extra.get("breakfast"))
    want_free_cancel = _parse_bool_opt(extra.get("free_cancellation"))
    room_keyword = str(extra.get("room_keyword") or "").strip()
    if want_breakfast is not None or room_keyword:
        raise ValueError(
            "Google Hotels 免浏览器直连概览无法核验精确房型/含早条件；请绑定 Booking/Agoda/Trip.com 具体酒店页链接或由宿主浏览器核验以保证准确度。"
        )

    target_curr = (watch.currency or "CNY").upper()
    nights = _calc_nights(watch.check_in, watch.check_out)
    rooms = _parse_int_opt(extra.get("rooms"), 1, minimum=1)
    price_mode = str(extra.get("price_mode") or "total_tax_included").strip().lower()

    # Extract OTA quotes from AF_initDataCallback structured arrays
    # Pattern looks for [ota_name, link, ... price ...] or known OTA pairs in callback JSON
    quotes: list[dict[str, Any]] = []
    quote_idx_by_plat: dict[str, int] = {}
    callback_re = re.compile(r"AF_initDataCallback\(\{.*?data:(\[.*?\]),\s*sideChannel", re.DOTALL)

    known_otas = {
        "booking.com": ("Booking", "booking"),
        "agoda": ("Agoda", "agoda"),
        "trip.com": ("Trip.com", "trip"),
        "expedia": ("Expedia", "expedia"),
        "hotels.com": ("Hotels.com", "hotels"),
        "ctrip": ("携程", "ctrip"),
    }

    def _scan_google_array(arr: Any, depth: int = 0) -> None:
        if depth > 9 or len(quotes) >= 12:
            return
        if isinstance(arr, list):
            # Look for an entry containing a known OTA name, an http link, and a numeric price
            str_items = [x for x in arr if isinstance(x, str)]
            matched_ota: tuple[str, str] | None = None
            found_url = ""
            for s in str_items:
                low_s = s.lower()
                if not matched_ota:
                    for kw, pair in known_otas.items():
                        if kw in low_s and len(s) < 60:
                            matched_ota = pair
                            break
                if not found_url and (low_s.startswith("https://") or low_s.startswith("http://")):
                    if any(dom in low_s for dom in ("booking.com", "agoda.com", "trip.com", "expedia", "hotels.com", "ctrip.com", "google.com/travel")):
                        found_url = s

            if matched_ota and found_url:
                joined_meta = " ".join(str(x) for x in arr if isinstance(x, str))
                if want_free_cancel is True and not _row_has_free_cancellation(joined_meta):
                    return
                # Extract ONLY explicitly currency-labeled price strings (NEVER bare integers like review counts or distances!)
                labeled_prices: list[tuple[float, str, bool]] = []

                def _has_explicit_currency(txt: str) -> bool:
                    return bool(
                        re.search(
                            r"(?:[¥￥$€£]|(?:CNY|RMB|USD|JPY|EUR|GBP|HKD|TWD|SGD|KRW|THB|AUD|CAD|HK\$|US\$|S\$|NT\$)\s*\d|\d[\d,.]*\s*(?:元|円|CNY|RMB|USD|JPY|EUR|GBP))",
                            txt,
                            re.IGNORECASE,
                        )
                    )

                def _find_labeled_prices(sub: Any, d: int = 0) -> None:
                    if d > 4:
                        return
                    if isinstance(sub, str) and len(sub) <= 80 and _has_explicit_currency(sub):
                        low_p = sub.lower()
                        # Never treat crossed-out originals or explicitly pre-tax figures as the offer price
                        if re.search(
                            r"(?:原价|划线价|original|\bwas\b|不含税|税前|before\s*tax|excl\.?\s*tax|excluding\s*tax|\+\s*tax)",
                            low_p,
                        ):
                            return
                        pv, pc = _parse_price_amount(sub, target_curr)
                        if pv is not None and _min_plausible_price(pc) <= pv <= _min_plausible_price(pc) * 50_000:
                            is_per_night_str = bool(re.search(r"(?:per\s*night|/\s*night|每晚|for\s+1\s+night)", low_p))
                            is_tot = (not is_per_night_str) and (
                                any(tok in low_p for tok in ("total", "总价", "含税总", "all nights"))
                                or (nights > 1 and bool(re.search(rf"for\s+{nights}\s+night", low_p)))
                            )
                            labeled_prices.append((pv, pc, is_tot))
                    elif isinstance(sub, list):
                        for e in sub[:20]:
                            _find_labeled_prices(e, d + 1)

                _find_labeled_prices(arr)
                if labeled_prices:
                    # Within ONE OTA row Google may list the pre-tax and the tax-included figure side by side;
                    # the higher one is the tax-included price, so `max` is intentional here. Across several
                    # rows/offers of the SAME OTA we keep the cheapest one (see below).
                    explicit_totals = [p for p in labeled_prices if p[2]]
                    if explicit_totals:
                        raw_val, raw_curr, _ = max(explicit_totals, key=lambda x: x[0])
                        total_val = round(raw_val, 2)
                    else:
                        raw_val, raw_curr, _ = max(labeled_prices, key=lambda x: x[0])
                        low_meta = joined_meta.lower()
                        meta_is_per_night = bool(re.search(r"(?:per\s*night|/\s*night|每晚|for\s+1\s+night)", low_meta))
                        meta_is_total = (not meta_is_per_night) and (
                            any(tok in low_meta for tok in ("total", "总价", "含税总", "all nights"))
                            or (nights > 1 and bool(re.search(rf"for\s+{nights}\s+night", low_meta)))
                        )
                        total_val = round(raw_val, 2) if (nights <= 1 or meta_is_total) else round(raw_val * nights, 2)
                    meta_has_multi_room = rooms > 1 and (
                        f"{rooms} room" in joined_meta.lower() or f"{rooms}间" in joined_meta
                    )
                    if rooms > 1 and not meta_has_multi_room:
                        total_val = round(total_val * rooms, 2)
                    rep_val = round(total_val / nights, 2) if (price_mode == "per_night" and nights > 1) else total_val
                    new_quote = {
                        "platform": matched_ota[0],
                        "platform_code": matched_ota[1],
                        "price": rep_val,
                        "currency": raw_curr,
                        "orig_price": rep_val,
                        "orig_currency": raw_curr,
                        "url": found_url,
                        "status": "ok",
                        "note": f"{matched_ota[0]} Google Hotels 直连比价",
                        "is_lowest": False,
                    }
                    prev_idx = quote_idx_by_plat.get(matched_ota[0])
                    if prev_idx is None:
                        quote_idx_by_plat[matched_ota[0]] = len(quotes)
                        quotes.append(new_quote)
                    else:
                        prev = quotes[prev_idx]
                        # Keep the cheapest offer per OTA (only comparable within the same currency)
                        if prev["orig_currency"] == raw_curr and rep_val < float(prev["orig_price"]):
                            quotes[prev_idx] = new_quote
                        elif prev["orig_currency"] != raw_curr:
                            logger.debug(
                                "Google Hotels: ignoring %s %s %.2f offer (first offer was in %s)",
                                matched_ota[0], raw_curr, rep_val, prev["orig_currency"],
                            )
                return

            for child in arr[:80]:
                if isinstance(child, list):
                    _scan_google_array(child, depth + 1)

    for m in callback_re.finditer(html or ""):
        try:
            parsed_arr = json.loads(m.group(1))
            _scan_google_array(parsed_arr)
        except Exception as exc:
            logger.debug("Google Hotels: skipping undecodable AF_initDataCallback block: %s", exc)
            continue

    if not quotes:
        return None

    # Normalize currencies honestly BEFORE sorting — NEVER overwrite USD/EUR/JPY with `target_curr`.
    # In a mixed-currency pool an unconvertible quote is dropped (logged) rather than mis-compared.
    distinct_currs = {str(q.get("orig_currency") or target_curr).upper() for q in quotes}
    normalized_quotes: list[dict[str, Any]] = []
    for q in quotes:
        oc = str(q.get("orig_currency") or target_curr).upper()
        op = float(q["orig_price"])
        if oc == target_curr:
            normalized_quotes.append({**q, "price": round(op, 2), "currency": target_curr})
        else:
            rate = _cached_strict_fx_rate(oc, target_curr)
            if rate is not None:
                normalized_quotes.append({**q, "price": round(op * rate, 2), "currency": target_curr})
            elif len(distinct_currs) == 1:
                # All quotes share the same single foreign currency and live FX wasn't cached yet:
                # preserve the TRUE foreign currency so upstream `scheduler.py` converts it accurately!
                normalized_quotes.append({**q, "price": round(op, 2), "currency": oc})
            else:
                logger.warning(
                    "Google Hotels: dropping %s quote %s %.2f from mixed-currency pool %s: no live %s->%s FX rate",
                    q.get("platform"), oc, op, sorted(distinct_currs), oc, target_curr,
                )

    if not normalized_quotes:
        raise RuntimeError(f"Google Hotels 返回外币报价（{', '.join(sorted(distinct_currs))}）但暂缺实时汇率，已拒绝假标币种。")

    normalized_quotes.sort(key=lambda q: float(q["price"]))
    normalized_quotes[0]["is_lowest"] = True
    winner = normalized_quotes[0]
    scope_parts: list[str] = []
    if nights > 1 and price_mode != "per_night":
        scope_parts.append(f"{nights}晚")
    if rooms > 1:
        scope_parts.append(f"{rooms}间")
    scope_suffix = f"({''.join(scope_parts)})" if scope_parts else ""
    mode_label = (
        f"含税每晚均价({rooms}间)" if (price_mode == "per_night" and rooms > 1) else
        ("含税每晚均价" if price_mode == "per_night" else f"含税总价{scope_suffix}")
    )
    return ProviderResult(
        price=float(winner["price"]),
        currency=str(winner["currency"]),
        source_platform=winner["platform"],
        platform_code=winner["platform_code"],
        source_url=winner["url"] or search_url,
        typical_low=watch.typical_low,
        typical_high=watch.typical_high,
        note=f"{winner['platform']} {mode_label}（Google Hotels 协议直连 · 已比价 {len(normalized_quotes)} 家）",
        raw_meta={"platform_quotes": normalized_quotes},
    )


def _is_login_redirect(pg: RenderedPage) -> bool:
    final_low = (pg.final_url or "").lower()
    title_low = (pg.title or "").lower()
    if any(m in final_low for m in _LOGIN_URL_MARKERS):
        return True
    if any(title_low.startswith(m) for m in _LOGIN_TITLE_MARKERS):
        return True
    return False


def _parse_single_ota_page(
    pg: RenderedPage,
    plat_name: str,
    plat_code: str,
    watch: PriceWatch,
    dated_url: str,
) -> ProviderResult | None:
    host = (urlparse(dated_url).netloc or "").lower()
    xhr_json = getattr(pg, "xhr_json", None) or []
    if "booking.com" in host:
        return _parse_booking_room_table(pg.html, watch, dated_url, "Playwright")
    if "agoda.com" in host:
        json_res = _parse_agoda_hotel_json(xhr_json, pg.html, watch, dated_url, "Playwright")
        if json_res is not None:
            return json_res
        res = _parse_agoda_room_page(pg.html, pg.visible_text, watch, dated_url, "Playwright")
        if res is not None:
            return res
        return None
    if "trip.com" in host:
        json_res = _parse_trip_hotel_json(xhr_json, pg.html, watch, dated_url, "Playwright")
        if json_res is not None:
            return json_res
        # Strict structured parser only (never fall back to generic regex which could match "Up to CNY 80 off" promo codes!)
        return _parse_trip_hotel_page(pg.visible_text, watch, dated_url, "Playwright")
    if "ctrip.com" in host:
        # Strict structured JSON/XHR parser ONLY for Ctrip — NEVER fall back to blind `nums[0]` regex!
        return _parse_ctrip_hotel_json(xhr_json, pg.html, watch, dated_url, "Playwright")

    # Official / custom hotel pages: strip strikethrough prices first
    soup = BeautifulSoup(pg.html, "html.parser")
    for tag in soup.select("s, del, .bui-price-display__original, .prco-faux-price"):
        tag.decompose()
    cleaned_html = str(soup)
    cleaned_text = soup.get_text(" ", strip=True)
    proxy_watch = SimpleNamespace(
        target_url=dated_url,
        selector_hint=watch.selector_hint,
        currency=watch.currency,
        typical_low=watch.typical_low,
        typical_high=watch.typical_high,
    )
    extracted = _extract_price_from_document(
        cleaned_html, cleaned_text, proxy_watch, plat_name, plat_code, "Playwright"  # type: ignore[arg-type]
    )
    if extracted is not None:
        extracted.source_url = dated_url
    return extracted


def _collect_hotel_sources(watch: PriceWatch) -> list[dict[str, str]]:
    """Collect deduplicated list of `{platform, platform_code, url}` targets from
    `extra_params.sources` and `watch.target_url`.
    """
    extra = watch.extra_params or {}
    raw_sources = extra.get("sources") or []
    collected: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _add(url: str, plat_hint: str = "") -> None:
        u = (url or "").strip()
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        inferred_name, inferred_code = _infer_platform_from_url(u)
        if plat_hint:
            hint_low = plat_hint.strip().lower()
            code_map = {
                "booking": ("Booking", "booking"),
                "agoda": ("Agoda", "agoda"),
                "trip": ("Trip.com", "trip"),
                "trip.com": ("Trip.com", "trip"),
                "ctrip": ("携程", "ctrip"),
                "携程": ("携程", "ctrip"),
                "fliggy": ("飞猪", "fliggy"),
                "飞猪": ("飞猪", "fliggy"),
            }
            name, code = code_map.get(hint_low, (inferred_name, inferred_code))
        else:
            name, code = inferred_name, inferred_code
        collected.append({"platform": name, "platform_code": code, "url": u})

    if isinstance(raw_sources, list):
        for item in raw_sources:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict) and item.get("url"):
                _add(str(item["url"]), str(item.get("platform") or item.get("platform_code") or ""))

    if watch.target_url:
        _add(watch.target_url)

    return collected


def _serpapi_property_matches_watch(watch: PriceWatch, prop_name: str) -> bool:
    """True only when a SerpApi search-result property name meaningfully overlaps the watched hotel
    name (generic words such as hotel/酒店 and city tokens stripped). Unverifiable -> False.
    """
    from app.services.ota_json_extractor import _hotel_match_score, _name_features  # lazy: circular import

    watch_name = str(getattr(watch, "name", "") or "")
    if not watch_name.strip() or not prop_name.strip():
        return False
    strip_terms: list[str] = []
    for part in re.split(r"[\s,，/|·\-—–()（）]+", str(getattr(watch, "city_or_route", "") or "").lower()):
        if len(part.strip()) >= 2:
            strip_terms.append(part.strip())
    strip_terms.sort(key=len, reverse=True)
    feats = _name_features(watch_name, strip_terms)
    if not feats[0] and not feats[1]:
        # Watch name is only city/generic words: retry without stripping the city
        strip_terms = []
        feats = _name_features(watch_name, strip_terms)
    score = _hotel_match_score(feats, prop_name, strip_terms)
    return bool(score and score > 0)


class GoogleHotelsProvider(GenericWebPriceProvider):
    """True multi-OTA parallel hotel price monitor:
    1) When `SERPAPI_API_KEY` is configured -> queries SerpApi Google Hotels to compare ALL OTAs
       (Booking, Agoda, Trip.com, Expedia, official site) and returns full `platform_quotes`.
    2) Without API key -> fetches ALL bound OTA URLs (`extra_params.sources` + `target_url`, e.g.,
       Booking + Agoda + Trip.com + 携程) concurrently inside a single persistent Playwright profile
       (`data/browser_profile/`), parses tax-included stay totals, normalizes currencies via live FX,
       picks the true global minimum, and records every platform's quote in `raw_meta['platform_quotes']`.
    """

    id = "google_hotels"
    name = "多平台酒店监控 (Booking / Agoda / Trip.com / 携程 / Google Hotels)"
    categories = ["hotel"]
    watch_modes = ["price"]
    recommended_interval_minutes = 240
    description = (
        "支持单条监控并行比价 Booking / Agoda / Trip.com / 携程等全平台含税总价，复用本地持久化会话（可选登录拿会员价），"
        "自动选出最低价平台并展示各平台报价一览；配置 SERPAPI_API_KEY 后可一步联动 Google Hotels 全网比价。"
    )

    async def _fetch_via_serpapi(self, watch: PriceWatch) -> ProviderResult:
        extra = watch.extra_params or {}
        query = f"{watch.name} {watch.city_or_route}".strip()
        adults = _parse_int_opt(extra.get("adults"), 2, minimum=1)
        children = _parse_int_opt(extra.get("children"), 0, minimum=0)
        children_ages = _parse_children_ages(extra, children)
        price_mode = str(extra.get("price_mode") or "total_tax_included").strip().lower()
        nights = _calc_nights(watch.check_in, watch.check_out)
        target_curr = (watch.currency or "CNY").upper()

        params: dict[str, str | int] = {
            "engine": "google_hotels",
            "q": query,
            "check_in_date": watch.check_in or "",
            "check_out_date": watch.check_out or "",
            "currency": target_curr,
            "hl": "zh-cn",
            "adults": adults,
            "api_key": settings.serpapi_api_key or "",
        }
        if children > 0:
            params["children"] = children
            params["children_ages"] = ",".join(str(a) for a in children_ages)
        if _parse_bool_opt(extra.get("free_cancellation")) is True:
            params["free_cancellation"] = "true"

        client_kwargs: dict[str, Any] = {"timeout": 25.0}
        proxy_url = resolve_proxy_url()
        if proxy_url:
            client_kwargs["proxy"] = proxy_url

        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get("https://serpapi.com/search.json", params=params)
            resp.raise_for_status()
            data = resp.json()

        want_breakfast = _parse_bool_opt(extra.get("breakfast"))
        want_free_cancel = _parse_bool_opt(extra.get("free_cancellation"))
        room_keyword = str(extra.get("room_keyword") or "").strip()
        has_strict_filters = (
            (want_breakfast is not None) or (want_free_cancel is True) or bool(room_keyword)
        )

        def _extract_serpapi_price(item: dict[str, Any]) -> float | None:
            total_rate = item.get("total_rate") or {}
            per_night = item.get("rate_per_night") or {}
            if price_mode == "per_night":
                val = per_night.get("extracted_lowest") or per_night.get("extracted_before_taxes_fees")
                if isinstance(val, (int, float)) and val > 0:
                    return float(val)
                tot = total_rate.get("extracted_lowest") or total_rate.get("extracted_before_taxes_fees")
                if isinstance(tot, (int, float)) and tot > 0:
                    return round(float(tot) / nights, 2)
                return None
            tot = total_rate.get("extracted_lowest")
            if isinstance(tot, (int, float)) and tot > 0:
                return float(tot)
            pn = per_night.get("extracted_lowest")
            if isinstance(pn, (int, float)) and pn > 0:
                return round(float(pn) * nights, 2)
            # Never silently mislabel pre-tax `extracted_before_taxes_fees` as tax-included total!
            return None

        all_offers: list[tuple[float, str, str, str, str]] = []
        matched_offers: list[tuple[float, str, str, str, str]] = []

        for item in data.get("prices") or []:
            val = _extract_serpapi_price(item)
            if val is None:
                continue
            src = str(item.get("source") or "OTA")
            link = str(item.get("link") or watch.target_url or "")
            _, code = _infer_platform_from_url(link or src)
            if code == "official":
                low_src = src.lower()
                if "booking" in low_src:
                    code = "booking"
                elif "agoda" in low_src:
                    code = "agoda"
                elif "trip" in low_src:
                    code = "trip"
            remarks = " ".join(str(r) for r in (item.get("remarks") or []))
            item_text = f"{src} {item.get('name') or ''} {remarks}"
            entry = (val, src, code, link, item_text)
            all_offers.append(entry)

            ok = True
            if want_breakfast is True and not _row_has_breakfast(item_text):
                ok = False
            elif want_breakfast is False and _row_has_breakfast(item_text):
                ok = False
            if want_free_cancel is True and not (
                item.get("free_cancellation") is True or _row_has_free_cancellation(item_text)
            ):
                ok = False
            if room_keyword and not _row_matches_room_keyword(str(item.get("name") or ""), item_text, room_keyword):
                ok = False
            if ok:
                matched_offers.append(entry)

        if not all_offers:
            # The `properties` list is a free-text SEARCH result that may contain other hotels: only accept
            # a property whose name actually matches the watched hotel — never another hotel's price.
            rejected_names: list[str] = []
            for prop in data.get("properties") or []:
                val = _extract_serpapi_price(prop)
                if val is not None:
                    prop_name = str(prop.get("name") or "")
                    if not _serpapi_property_matches_watch(watch, prop_name):
                        rejected_names.append(prop_name)
                        logger.info("SerpApi: skipping non-matching property %r for watch %r", prop_name, watch.name)
                        continue
                    link = str(prop.get("link") or watch.target_url or "")
                    plat_name, code = _infer_platform_from_url(link)
                    prop_text = f"{prop.get('name') or ''} {' '.join(str(a) for a in (prop.get('amenities') or []))}"
                    entry = (val, plat_name if plat_name != "官网" else "Google Hotels", code, link, prop_text)
                    all_offers.append(entry)
                    # Honor strict filters even on properties fallback — NEVER bypass breakfast/free_cancel/room_keyword!
                    ok = True
                    if want_breakfast is True and not _row_has_breakfast(prop_text):
                        ok = False
                    elif want_breakfast is False and _row_has_breakfast(prop_text):
                        ok = False
                    if want_free_cancel is True and not _row_has_free_cancellation(prop_text):
                        ok = False
                    if room_keyword and not _row_matches_room_keyword(str(prop.get("name") or ""), prop_text, room_keyword):
                        ok = False
                    if ok:
                        matched_offers.append(entry)
                    break
            if not all_offers and rejected_names:
                raise NoMatchingInventoryError(
                    f"Google Hotels 搜索「{query}」返回的候选酒店（{'、'.join(rejected_names[:3])}）与监控酒店名称不符，"
                    "已拒绝采用其他酒店的报价（请绑定具体酒店链接或使用更精确的酒店名）。"
                )

        if not all_offers:
            raise NoMatchingInventoryError(f"Google Hotels 未找到「{query}」在所选日期的可用房型报价")

        if has_strict_filters and not matched_offers:
            filter_desc = _describe_hotel_filters(extra) or "指定筛选条件"
            raise NoMatchingInventoryError(
                f"Google Hotels 有房但无符合筛选条件（{filter_desc}）的报价，可能已售罄。"
            )

        rooms = _parse_int_opt(extra.get("rooms"), 1, minimum=1)
        pool = sorted(matched_offers if matched_offers else all_offers, key=lambda o: o[0])
        lowest_val, win_plat, win_code, win_url, _ = pool[0]
        if rooms > 1:
            lowest_val = round(lowest_val * rooms, 2)
        scope_bits: list[str] = []
        if nights > 1 and price_mode != "per_night":
            scope_bits.append(f"{nights}晚")
        if rooms > 1:
            scope_bits.append(f"{rooms}间")
        scope_str = f"({''.join(scope_bits)})" if scope_bits else ""
        mode_label = (
            f"含税每晚均价({rooms}间)"
            if (price_mode == "per_night" and rooms > 1)
            else ("含税每晚均价" if price_mode == "per_night" else f"含税总价{scope_str}")
        )

        # Deduplicate per platform for clean multi-OTA comparison strip
        seen_plats: set[str] = set()
        platform_quotes: list[dict[str, Any]] = []
        for idx, (v, p_name, p_code, p_url, _) in enumerate(pool):
            if p_name in seen_plats:
                continue
            seen_plats.add(p_name)
            scaled_v = round(v * rooms, 2) if rooms > 1 else round(v, 2)
            platform_quotes.append(
                {
                    "platform": p_name,
                    "platform_code": p_code,
                    "price": scaled_v,
                    "currency": target_curr,
                    "orig_price": scaled_v,
                    "orig_currency": target_curr,
                    "url": p_url,
                    "status": "ok",
                    "note": mode_label,
                    "is_lowest": idx == 0,
                }
            )

        return ProviderResult(
            price=round(lowest_val, 2),
            currency=target_curr,
            source_platform=win_plat,
            platform_code=win_code,
            source_url=win_url or watch.target_url,
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=f"{win_plat} {mode_label}（Google Hotels 全网比价）",
            raw_meta={"platform_quotes": platform_quotes},
        )

    async def _try_fetch_ota_via_http(
        self,
        key: str,
        dated_url: str,
        plat_name: str,
        plat_code: str,
        watch: PriceWatch,
    ) -> tuple[ProviderResult | None, RenderedPage | None, Exception | None]:
        """Zero-browser `curl_cffi` TLS-impersonated fast-path for Booking.com SSR room tables.
        Uses the EXACT same `_parse_booking_room_table` parser as Playwright so accuracy is 100% identical
        while saving ~500MB RAM and ~5s per check! Returns `(result, None, None)` on clean hit,
        `(None, None, NoMatchingInventoryError)` on strict sold-out, or `(None, None, None)` to fall back to browser.
        """
        if not settings.hotel_http_fast_path:
            return None, None, None
        host = (urlparse(dated_url).netloc or "").lower()
        if "booking.com" not in host:
            return None, None, None
        proxy_url = resolve_proxy_url()
        try:
            resp = await safe_impersonated_get(
                dated_url,
                timeout=14.0,
                proxy_url=proxy_url,
                use_ota_cookies=True,
            )
            if resp.status_code in (403, 429, 432) or detect_verification_page(resp.text, resp.status_code):
                return (
                    None,
                    None,
                    VerificationRequiredError(
                        f"{plat_name} 返回访问受限/验证提示（HTTP {resp.status_code}），MiniTrip 遵循合规原则不绕过反爬，已暂停转人工核验。"
                    ),
                )
            if resp.status_code != 200:
                return None, None, None
            final_low = (resp.url or "").lower()
            if any(m in final_low for m in _LOGIN_URL_MARKERS):
                return None, None, None
            res = _parse_booking_room_table(resp.text, watch, dated_url, "HTTP/TLS")
            if res is not None:
                return res, None, None
        except NoMatchingInventoryError as exc:
            return None, None, exc
        except Exception as exc:
            logger.debug("Booking HTTP/TLS fast-path missed for %s: %s", dated_url, exc)
        return None, None, None

    async def _fetch_via_google_hotels_http(self, watch: PriceWatch) -> ProviderResult:
        """Zero-browser, zero-API-key Google Hotels direct HTTP/TLS comparison fallback."""
        query = f"{watch.name} {watch.city_or_route}".strip()
        if not query:
            raise ValueError("请提供酒店名称与城市以进行 Google Hotels 协议直连比价。")
        extra = watch.extra_params or {}
        want_breakfast = _parse_bool_opt(extra.get("breakfast"))
        room_keyword = str(extra.get("room_keyword") or "").strip()
        if want_breakfast is not None or room_keyword:
            raise ValueError(
                "Google Hotels 概览页无法核验房型关键词或含早政策，请绑定具体酒店链接（Booking/Agoda/Trip.com/携程）或由宿主浏览器核验以确保 100% 准确。"
            )
        proxy_url = resolve_proxy_url()
        if not await probe_google_reachable(proxy_url=proxy_url):
            raise RuntimeError(
                "当前网络暂无法直连 Google Hotels（国内网络请绑定 Booking/Trip.com/携程具体酒店页链接，或在海外云 Agent 虚拟机如 Meta Muse / Dots 中自动启用）。"
            )
        adults = _parse_int_opt(extra.get("adults"), 2, minimum=1)
        curr = (watch.currency or "CNY").upper()
        params: dict[str, str] = {"q": query, "hl": "zh-CN", "curr": curr, "adults": str(adults)}
        if watch.check_in and watch.check_out:
            params["dates"] = f"{watch.check_in}/{watch.check_out}"
        search_url = "https://www.google.com/travel/search?" + urlencode(params)
        resp = await safe_impersonated_get(search_url, timeout=16.0, proxy_url=proxy_url)
        if resp.status_code in (403, 429, 432) or detect_verification_page(resp.text, resp.status_code):
            raise VerificationRequiredError(
                f"Google Hotels 触发访问受限/验证提示（HTTP {resp.status_code}），已遵守合规原则暂停。"
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"Google Hotels 返回 HTTP {resp.status_code}")
        # Warm live FX cache off the event loop before sync HTML parsing runs
        await _prewarm_fx_rates(curr)
        res = _parse_google_hotels_http_html(resp.text, watch, search_url)
        if res is None:
            raise RuntimeError(
                f"Google Hotels 协议直连暂未提取到「{query}」的明确含税比价，请绑定具体酒店链接（Booking/Agoda/Trip.com）确保准确度。"
            )
        return res

    async def _fetch_multi_ota_direct(self, watch: PriceWatch, sources: list[dict[str, str]]) -> ProviderResult:
        target_curr = (watch.currency or "CNY").upper()
        # Warm live FX cache asynchronously before sync OTA parsers run (the cache is a USD-based table,
        # so this also covers mixed-currency pools; parsers only read the cache and never block on I/O)
        await _prewarm_fx_rates(target_curr)
        targets: list[tuple[str, str]] = []
        meta_by_key: dict[str, dict[str, str]] = {}

        for idx, src in enumerate(sources):
            dated_url = _inject_hotel_dates_into_url(src["url"], watch)
            key = f"ota_{idx}"
            targets.append((key, dated_url))
            meta_by_key[key] = {
                "platform": src["platform"],
                "platform_code": src["platform_code"],
                "dated_url": dated_url,
            }

        # Stage 1: Zero-browser `curl_cffi` HTTP/TLS fast-path for eligible OTAs (e.g. Booking SSR table)
        http_results: dict[str, ProviderResult] = {}
        http_errors: dict[str, Exception] = {}
        browser_targets: list[tuple[str, str]] = []

        if settings.hotel_http_fast_path:
            fast_checks = await asyncio.gather(
                *(
                    self._try_fetch_ota_via_http(
                        k, u, meta_by_key[k]["platform"], meta_by_key[k]["platform_code"], watch
                    )
                    for k, u in targets
                )
            )
            for (k, u), (res, _pg, err) in zip(targets, fast_checks):
                if res is not None:
                    http_results[k] = res
                elif err is not None:
                    http_errors[k] = err
                else:
                    browser_targets.append((k, u))
        else:
            browser_targets = list(targets)

        use_auth_override = (watch.extra_params or {}).get("use_authenticated_profile") is True
        ota_targets: list[tuple[str, str]] = []
        guest_targets: list[tuple[str, str]] = []
        for k, u in browser_targets:
            if use_auth_override or is_authenticated_ota_url(u):
                ota_targets.append((k, u))
            else:
                guest_targets.append((k, u))

        rendered: dict[str, RenderedPage] = {}
        if ota_targets:
            try:
                rendered.update(await render_urls_in_persistent_browser(ota_targets, wait_ms=3000))
            except VerificationRequiredError as exc:
                for k, u in ota_targets:
                    rendered[k] = RenderedPage(key=k, url=u, verification_required=True, error=str(exc))
            except Exception as exc:
                for k, u in ota_targets:
                    rendered[k] = RenderedPage(key=k, url=u, error=str(exc))
        if guest_targets:
            try:
                rendered.update(await render_urls_in_ephemeral_browser(guest_targets, wait_ms=3000))
            except VerificationRequiredError as exc:
                for k, u in guest_targets:
                    rendered[k] = RenderedPage(key=k, url=u, verification_required=True, error=str(exc))
            except Exception as exc:
                for k, u in guest_targets:
                    rendered[k] = RenderedPage(key=k, url=u, error=str(exc))

        ok_quotes: list[dict[str, Any]] = []
        non_ok_quotes: list[dict[str, Any]] = []
        best_result_by_key: dict[str, ProviderResult] = {}

        for key, info in meta_by_key.items():
            plat_name = info["platform"]
            plat_code = info["platform_code"]
            dated_url = info["dated_url"]

            res: ProviderResult | None = None
            if key in http_results:
                res = http_results[key]
            elif key in http_errors:
                exc = http_errors[key]
                non_ok_quotes.append(
                    {
                        "platform": plat_name,
                        "platform_code": plat_code,
                        "price": None,
                        "currency": target_curr,
                        "url": dated_url,
                        "status": (
                            "sold_out"
                            if isinstance(exc, NoMatchingInventoryError)
                            else ("verification_required" if isinstance(exc, VerificationRequiredError) else "error")
                        ),
                        "note": str(exc),
                        "is_lowest": False,
                    }
                )
                continue
            else:
                pg = rendered.get(key)
                if pg is None:
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "error",
                            "note": "页面未响应",
                            "is_lowest": False,
                        }
                    )
                    continue

                if pg.verification_required or pg.status in (403, 429, 432):
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "verification_required",
                            "note": f"{plat_name} 触发风控/验证（可先登录会话或由宿主云浏览器核验回填）",
                            "is_lowest": False,
                        }
                    )
                    continue

                if pg.error:
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "error",
                            "note": pg.error[:100],
                            "is_lowest": False,
                        }
                    )
                    continue

                if _is_login_redirect(pg):
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "login_required",
                            "note": f"需登录 {plat_name} 查看房型价（可由宿主云浏览器核验回填或导入 Cookie）",
                            "is_lowest": False,
                        }
                    )
                    continue

                try:
                    res = _parse_single_ota_page(pg, plat_name, plat_code, watch, dated_url)
                except NoMatchingInventoryError as exc:
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "sold_out",
                            "note": str(exc),
                            "is_lowest": False,
                        }
                    )
                    continue
                except Exception as exc:
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "error",
                            "note": str(exc)[:100],
                            "is_lowest": False,
                        }
                    )
                    continue

            if res is None or res.price is None:
                non_ok_quotes.append(
                    {
                        "platform": plat_name,
                        "platform_code": plat_code,
                        "price": None,
                        "currency": target_curr,
                        "url": dated_url,
                        "status": "error",
                        "note": "页面未识别出结构化房型含税总价（为保准确度拒绝盲猜，可由宿主浏览器核验回填）",
                        "is_lowest": False,
                    }
                )
                continue

            # Normalize to watch.currency via daily live FX for fair cross-platform comparison
            orig_price = float(res.price)
            orig_curr = (res.currency or target_curr).upper()
            norm_price = orig_price
            if orig_curr != target_curr:
                rate, _, _ = await get_live_rate_async(orig_curr, target_curr, allow_fallback=False)
                if rate is None or rate <= 0:
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "error",
                            "note": f"暂缺 {orig_curr}→{target_curr} 实时汇率，已跳过假换算",
                            "is_lowest": False,
                        }
                    )
                    continue
                norm_price = round(orig_price * rate, 2)

            best_result_by_key[key] = res
            ok_quotes.append(
                {
                    "_key": key,
                    "platform": plat_name,
                    "platform_code": plat_code,
                    "price": round(norm_price, 2),
                    "currency": target_curr,
                    "orig_price": round(orig_price, 2),
                    "orig_currency": orig_curr,
                    "url": dated_url,
                    "status": "ok",
                    "note": res.note,
                    "is_lowest": False,
                }
            )

        if not ok_quotes:
            if any(q["status"] == "sold_out" for q in non_ok_quotes):
                reasons = "；".join(q["note"] for q in non_ok_quotes if q["status"] == "sold_out")
                err: Exception = NoMatchingInventoryError(reasons)
            elif non_ok_quotes and all(q["status"] == "verification_required" for q in non_ok_quotes):
                err = VerificationRequiredError(
                    "全部已绑平台均触发验证提示，MiniTrip 遵循合规原则不绕过验证，已暂停并通知你人工查看。"
                )
            else:
                summary_err = "；".join(f"{q['platform']}: {q['note']}" for q in non_ok_quotes) or "未获取到有效报价"
                err = RuntimeError(summary_err)
            setattr(err, "platform_quotes", non_ok_quotes)
            raise err

        # Strictly prioritize OTAs with fewer unverified scope flags before comparing prices
        ok_quotes.sort(
            key=lambda q: (
                len((best_result_by_key[q["_key"]].raw_meta or {}).get("unverified_filters") or []),
                float(q["price"]),
            )
        )
        ok_quotes[0]["is_lowest"] = True
        winner = ok_quotes[0]
        win_res = best_result_by_key[winner["_key"]]

        clean_quotes = [{k: v for k, v in q.items() if k != "_key"} for q in ok_quotes] + non_ok_quotes
        ok_count = len(ok_quotes)
        compare_suffix = f" · 已比价 {ok_count} 家平台" if len(sources) > 1 else ""

        return ProviderResult(
            price=winner["price"],
            currency=target_curr,
            source_platform=winner["platform"],
            platform_code=winner["platform_code"],
            source_url=winner["url"],
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=f"{win_res.note}{compare_suffix}",
            raw_meta={
                **(win_res.raw_meta or {}),
                "platform_quotes": clean_quotes,
            },
        )

    async def fetch_price(self, watch: PriceWatch) -> ProviderResult:
        if settings.serpapi_api_key and watch.check_in and watch.check_out:
            return await self._fetch_via_serpapi(watch)

        sources = _collect_hotel_sources(watch)
        if sources:
            return await self._fetch_multi_ota_direct(watch, sources)

        if watch.name and watch.check_in and watch.check_out:
            return await self._fetch_via_google_hotels_http(watch)

        raise ValueError(
            "请由 Agent 绑定多平台酒店链接（如 Booking + Agoda + Trip.com），或填写入住退房日期启用 Google Hotels 协议直连比价。"
        )
