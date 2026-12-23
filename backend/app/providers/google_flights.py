from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.config import settings
from app.models import PriceWatch
from app.providers.base import (
    BasePriceProvider,
    NoMatchingInventoryError,
    ProviderResult,
    VerificationRequiredError,
)
from app.services.browser_session import render_urls_in_persistent_browser, resolve_proxy_url
from app.services.fx_live import get_live_rate, get_live_rate_async

logger = logging.getLogger(__name__)

_MONTH_ABBR = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# In-process Amadeus OAuth2 token cache: (base_host, client_id) -> (access_token, expires_at_monotonic)
_AMADEUS_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_AMADEUS_TOKEN_SAFETY_MARGIN = 60.0

# Common IATA -> English/Chinese airline names shown on Trip.com sidebar for airline filtering
_AIRLINE_NAME_HINTS: dict[str, tuple[str, ...]] = {
    "NH": ("ana", "all nippon", "全日空"),
    "JL": ("japan airlines", "日航", "日本航空"),
    "MU": ("china eastern", "东方航空", "东航"),
    "FM": ("shanghai airlines", "上海航空", "上航"),
    "CA": ("air china", "中国国航", "国航"),
    "CZ": ("china southern", "南方航空", "南航"),
    "HO": ("juneyao", "吉祥航空"),
    "9C": ("spring airlines", "春秋航空"),
    "CX": ("cathay pacific", "国泰航空"),
    "KE": ("korean air", "大韩航空"),
    "OZ": ("asiana", "韩亚航空"),
    "SQ": ("singapore airlines", "新加坡航空"),
    "TG": ("thai airways", "泰国航空"),
    "BR": ("eva air", "长荣航空"),
    "CI": ("china airlines", "中华航空"),
    "MM": ("peach", "乐桃"),
    "ZG": ("zipair",),
    "BA": ("british airways", "英国航空"),
    "AF": ("air france", "法国航空"),
    "LH": ("lufthansa", "汉莎"),
    "UA": ("united", "美联航"),
    "DL": ("delta", "达美"),
    "AA": ("american airlines", "美航"),
}

_TRIP_PRICE_RE = re.compile(
    r"(?:(CNY|RMB|USD|US\$|JPY|HKD|HK\$|SGD|S\$|EUR|€|GBP|£|TWD|NT\$|KRW|THB|AUD|CAD|¥|￥)\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{3,7})(?:\.(\d{1,2}))?)"
)

# 3-letter tokens that commonly appear in route/name text but are NOT the intended airports
# (airline names, English filler words, currencies, cabin/trip abbreviations).
_ROUTE_TOKEN_STOPLIST = frozenset(
    {
        "ANA", "JAL", "KLM", "EVA", "SAS", "TAP", "LOT", "AUA", "THY", "CSA", "UIA", "AIR",
        "THE", "AND", "VIA", "FOR", "ONE", "WAY", "NON", "BIZ", "ECO", "ALL", "NEW", "DAY", "PAX", "ADT",
        "CNY", "RMB", "USD", "JPY", "EUR", "GBP", "HKD", "KRW", "THB", "SGD", "TWD", "AUD", "CAD", "NZD",
    }
)
_ROUTE_SEP_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{3})(?![A-Z0-9])\s*(?:-+>|=+>|→|⇄|↔|⇌|—+>?|–|-|~|/|>|\bTO\b|至|到|飞|往)\s*(?<![A-Z0-9])([A-Z]{3})(?![A-Z0-9])"
)

# Trip.com sidebar airline-label validation ("Cathay Pacific (19)" yes; "Nonstop (12)" / "Mar 18 (3)" no)
_AIRLINE_WORD_RE = re.compile(
    r"\bair(?!port)|airways|airlines|aviation|\baero|express\b|jetstar|scoot|航空", re.IGNORECASE
)
_FLIGHT_NO_RE = re.compile(r"(?<![A-Z0-9])(?:[A-Z]{2}|[A-Z]\d|\d[A-Z])\s?\d{2,4}(?!\d)")
_DATE_LABEL_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}\b|\d{1,2}月\d{1,2}日?|\d{4}-\d{2}-\d{2}",
    re.IGNORECASE,
)


def _parse_int(val: Any, default: int, minimum: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return max(minimum, int(val))
    except (TypeError, ValueError):
        return default


def _parse_bool(val: Any, default: bool) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    low = str(val).strip().lower()
    if low in ("true", "1", "yes", "y"):
        return True
    if low in ("false", "0", "no", "n"):
        return False
    return default


def _parse_code_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        items = re.split(r"[,，\s/]+", str(raw))
    out: list[str] = []
    for item in items:
        code = str(item).strip().upper()
        if len(code) == 2 and code.isalnum() and code not in out:
            out.append(code)
    return out


def _parse_time_window(raw: Any) -> tuple[int, int] | None:
    if not raw:
        return None
    m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*[-~到至]\s*(\d{1,2})(?::(\d{2}))?\s*$", str(raw))
    if not m:
        return None
    h1 = max(0, min(22, int(m.group(1))))
    h2 = max(1, min(23, int(m.group(3))))
    if h2 <= h1:
        return None
    return h1, h2


def _parse_time_window_minutes(raw: Any) -> tuple[int, int] | None:
    """Parse exact minute-precision time window like `08:00-12:00` -> `(480, 720)`."""
    if not raw:
        return None
    m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*[-~到至]\s*(\d{1,2})(?::(\d{2}))?\s*$", str(raw))
    if not m:
        return None
    h1, m1 = max(0, min(23, int(m.group(1)))), max(0, min(59, int(m.group(2) or 0)))
    h2, m2 = max(0, min(24, int(m.group(3)))), max(0, min(59, int(m.group(4) or 0)))
    start_min = h1 * 60 + m1
    end_min = min(24 * 60, h2 * 60 + m2)
    if end_min <= start_min:
        return None
    return start_min, end_min


def _parse_duration_minutes(raw: Any) -> int:
    """Parse flight duration from int/float minutes, `3h 20m`, `3小时20分`, `PT3H20M`, `3:20`."""
    if raw is None or raw == "":
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(round(float(raw))))
    s = str(raw).strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    # ISO-8601 duration: PT3H20M, PT4H, PT55M
    m_iso = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?$", s, re.IGNORECASE)
    if m_iso and (m_iso.group(1) or m_iso.group(2)):
        return int(m_iso.group(1) or 0) * 60 + int(m_iso.group(2) or 0)
    # Human strings: "3h 20m", "3小时20分", "3h", "45m", "195分钟"
    m_hm = re.search(r"(\d+)\s*(?:h|hr|hrs|hour|hours|小时|时)\s*(?:(\d+)\s*(?:m|min|mins|minute|minutes|分钟|分))?", s, re.IGNORECASE)
    if m_hm:
        return int(m_hm.group(1)) * 60 + int(m_hm.group(2) or 0)
    m_min = re.search(r"^(\d+)\s*(?:m|min|mins|minute|minutes|分钟|分)$", s, re.IGNORECASE)
    if m_min:
        return int(m_min.group(1))
    m_colon = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m_colon:
        return int(m_colon.group(1)) * 60 + int(m_colon.group(2))
    return 0


def _resolve_max_stops(extra: dict[str, Any]) -> int | None:
    raw = extra.get("max_stops")
    if raw is not None and raw != "":
        try:
            return max(0, min(2, int(raw)))
        except (TypeError, ValueError):
            pass
    if _parse_bool(extra.get("non_stop"), False):
        return 0
    return None


def _build_flight_filter_tags(extra: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    adults = _parse_int(extra.get("adults"), 1, minimum=1)
    children = _parse_int(extra.get("children"), 0, minimum=0)
    infants = _parse_int(extra.get("infants"), 0, minimum=0)
    if adults > 1 or children > 0 or infants > 0:
        p = f"{adults}成人"
        if children > 0:
            p += f"{children}儿童"
        if infants > 0:
            p += f"{infants}婴儿"
        tags.append(p)
    seat = str(extra.get("seat") or "economy").lower()
    seat_zh = {
        "premium_economy": "超经",
        "business": "商务舱",
        "first": "头等舱",
    }.get(seat)
    if seat_zh:
        tags.append(seat_zh)
    checked = _parse_int(extra.get("checked_bags"), 0, minimum=0)
    carry_on = _parse_int(extra.get("carry_on_bags"), 0, minimum=0)
    if checked > 0:
        tags.append(f"含{checked}件托运")
    elif carry_on > 0:
        tags.append("含登机箱")
    if seat == "economy" and _parse_bool(extra.get("exclude_basic_economy"), True):
        tags.append("排除基础经济舱")
    return tags


def _trip_date_label(iso_date: str) -> str:
    try:
        d = date.fromisoformat(iso_date[:10])
        return f"{_MONTH_ABBR[d.month]} {d.day}"
    except ValueError:
        return iso_date


def _parse_trip_money(line: str, default_curr: str, yen_curr: str | None = None) -> tuple[float | None, str]:
    m = _TRIP_PRICE_RE.search(line)
    if not m:
        return None, default_curr
    tok = m.group(1).upper()
    curr_map = {
        "RMB": "CNY",
        "US$": "USD",
        "HK$": "HKD",
        "S$": "SGD",
        "NT$": "TWD",
        "€": "EUR",
        "£": "GBP",
        "¥": yen_curr or default_curr,
        "￥": yen_curr or default_curr,
    }
    curr = curr_map.get(tok, tok if len(tok) == 3 else default_curr)
    whole = m.group(2).replace(",", "")
    frac = m.group(3)
    try:
        val = float(f"{whole}.{frac}" if frac else whole)
    except ValueError:
        return None, curr
    return (val if val >= 50 else None), curr


def _airline_label_matches_codes(label: str, codes: list[str]) -> bool:
    low = label.lower()
    for code in codes:
        hints = _AIRLINE_NAME_HINTS.get(code, (code.lower(),))
        if any(h in low for h in hints):
            return True
    return False


def _hint_in_label(hint: str, low_label: str) -> bool:
    if re.search(r"[a-z0-9]", hint):
        return re.search(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])", low_label) is not None
    return hint in low_label


def _looks_like_airline_label(label: str) -> bool:
    """True when a Trip.com sidebar `X (N)` label plausibly names an airline / flight, not a date,
    stop-count, time-of-day or airport filter bucket.
    """
    if not label or _DATE_LABEL_RE.search(label):
        return False
    low = label.lower()
    if any(_hint_in_label(h, low) for hints in _AIRLINE_NAME_HINTS.values() for h in hints):
        return True
    return bool(_AIRLINE_WORD_RE.search(label) or _FLIGHT_NO_RE.search(label))


def _date_label_in_line(label: str, line: str) -> bool:
    """Boundary-aware date-strip label match so "Mar 1" never matches "Mar 18"."""
    return bool(label) and re.search(r"(?<![A-Za-z])" + re.escape(label) + r"(?!\d)", line) is not None


def _resolve_trip_yen_currency(trip_url: str, visible_text: str, default_curr: str) -> str:
    """Resolve the ambiguous `¥` symbol on Trip.com pages. Watch currency CNY/JPY is trusted; otherwise use the
    URL `curr` param when it is CNY/JPY, JPY only when the page explicitly says 円/JPY, else CNY (zh/ctrip default).
    """
    if default_curr in ("CNY", "JPY"):
        return default_curr
    try:
        url_curr = (parse_qs(urlparse(trip_url or "").query).get("curr") or [""])[0].strip().upper()
    except ValueError:
        url_curr = ""
    if url_curr in ("CNY", "JPY"):
        return url_curr
    if "円" in (visible_text or "") or re.search(r"\bJPY\b", visible_text or ""):
        return "JPY"
    return "CNY"


def _split_fli_airlines(codes: list[str]) -> tuple[list[Any], list[str]]:
    """Map IATA codes to `fli.models.Airline`, returning `(mapped, unmapped_codes)`."""
    from fli.models import Airline

    mapped: list[Any] = []
    unmapped: list[str] = []
    for c in codes:
        try:
            mapped.append(Airline[c])
        except KeyError:
            unmapped.append(c)
    return mapped, unmapped


def _extract_minutes_from_datetime(raw: Any) -> int | None:
    if not raw:
        return None
    s = str(raw).strip()
    m = re.search(r"(?:T|\s)(\d{1,2}):(\d{2})", s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m2 = re.match(r"^(\d{1,2}):(\d{2})", s)
    if m2:
        return int(m2.group(1)) * 60 + int(m2.group(2))
    return None


def _extract_hour_from_datetime(raw: Any) -> int | None:
    mins = _extract_minutes_from_datetime(raw)
    return (mins // 60) if mins is not None else None


def _parse_structured_flight_xhr(
    xhr_json: list[dict[str, Any]],
    watch: PriceWatch,
    origin: str,
    dest: str,
    *,
    platform: str,
    platform_code: str,
    source_url: str,
) -> ProviderResult | None:
    """Parse structured flight itineraries from captured Ctrip/Trip.com XHR JSON (`batchSearch` /
    `flightItineraryList` / `itineraryList`) with GENUINE enforcement across ALL segments (outbound +
    return) of stops, airlines, minute-precision departure window, max flight duration, checked baggage,
    basic-economy exclusion, and multi-passenger total-price alignment.
    """
    if not xhr_json:
        return None

    extra = watch.extra_params or {}
    default_curr = (watch.currency or "CNY").upper()
    adults = _parse_int(extra.get("adults"), 1, minimum=1)
    children = _parse_int(extra.get("children"), 0, minimum=0)
    infants = _parse_int(extra.get("infants"), 0, minimum=0)
    is_multi_pax = adults > 1 or children > 0 or infants > 0
    max_stops = _resolve_max_stops(extra)
    include_airlines = _parse_code_list(extra.get("airlines"))
    exclude_airlines = _parse_code_list(extra.get("airlines_exclude"))
    dep_win_min = _parse_time_window_minutes(extra.get("departure_time_window"))
    max_dur = _parse_int(extra.get("max_duration_minutes"), 0, minimum=0)
    checked_bags = _parse_int(extra.get("checked_bags"), 0, minimum=0)
    seat = str(extra.get("seat") or "economy").lower()
    exclude_basic = _parse_bool(extra.get("exclude_basic_economy"), True) if seat == "economy" else False

    raw_itineraries: list[dict[str, Any]] = []

    def _collect_itins(obj: Any, depth: int = 0) -> None:
        if depth > 7 or len(raw_itineraries) >= 150:
            return
        if isinstance(obj, list):
            for item in obj[:120]:
                if isinstance(item, dict) and (
                    "flightSegments" in item
                    or "segments" in item
                    or "legs" in item
                    or "priceList" in item
                    or "priceInfo" in item
                ):
                    raw_itineraries.append(item)
                else:
                    _collect_itins(item, depth + 1)
            return
        if isinstance(obj, dict):
            for k in ("flightItineraryList", "itineraryList", "flights", "flightList", "items", "data", "result"):
                if k in obj:
                    _collect_itins(obj[k], depth + 1)

    for entry in xhr_json:
        payload = entry.get("data", entry) if isinstance(entry, dict) else entry
        _collect_itins(payload)

    if not raw_itineraries:
        return None

    def _pos_num(v: Any) -> float | None:
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)) and float(v) > 0:
            return float(v)
        return None

    all_offers: list[dict[str, Any]] = []
    matched_offers: list[dict[str, Any]] = []

    for itin in raw_itineraries:
        segs = itin.get("flightSegments") or itin.get("segments") or itin.get("legs") or []
        if not isinstance(segs, list) or not segs:
            continue

        # Inspect EVERY segment (outbound + return) and EVERY flight leg inside each segment
        seg_stops_list: list[int] = []
        seg_dur_list: list[int] = []
        all_carrier_codes: list[str] = []
        primary_carrier = ""
        primary_airline_name = ""
        primary_flight_no = ""
        dep_min: int | None = None

        for seg_idx, seg in enumerate(segs):
            if not isinstance(seg, dict):
                continue
            flights_in_seg = seg.get("flightList") or seg.get("flights") or [seg]
            if not isinstance(flights_in_seg, list) or not flights_in_seg:
                flights_in_seg = [seg]
            dict_legs = [lg for lg in flights_in_seg if isinstance(lg, dict)] or [seg]

            stops_val = seg.get("transferCount")
            if stops_val is None:
                stops_val = seg.get("stops")
            if stops_val is None:
                stops_val = max(0, len(dict_legs) - 1)
            try:
                seg_stops_list.append(max(0, int(stops_val)))
            except (TypeError, ValueError):
                seg_stops_list.append(max(0, len(dict_legs) - 1))

            seg_dur = _parse_duration_minutes(
                seg.get("duration") or seg.get("durationMinutes") or seg.get("flightDuration")
            )
            if seg_dur <= 0:
                leg_dur_sum = sum(
                    _parse_duration_minutes(lg.get("duration") or lg.get("durationMinutes") or lg.get("flightDuration"))
                    for lg in dict_legs
                )
                seg_dur = leg_dur_sum
            if seg_dur > 0:
                seg_dur_list.append(seg_dur)

            for leg_idx, lg in enumerate(dict_legs):
                c_code = str(
                    lg.get("marketAirlineCode")
                    or lg.get("airlineCode")
                    or lg.get("carrierCode")
                    or ""
                ).strip().upper()
                f_no = str(lg.get("flightNo") or lg.get("flightNumber") or "").strip().upper()
                if not c_code and len(f_no) >= 2:
                    c_code = f_no[:2]
                if c_code and c_code not in all_carrier_codes:
                    all_carrier_codes.append(c_code)
                if seg_idx == 0 and leg_idx == 0:
                    primary_carrier = c_code
                    primary_flight_no = f_no
                    primary_airline_name = str(
                        lg.get("marketAirlineName") or lg.get("airlineName") or c_code
                    ).strip()
                    dep_min = _extract_minutes_from_datetime(
                        lg.get("departureDateTime")
                        or lg.get("departureTime")
                        or seg.get("departureDateTime")
                    )

        stops_int = max(seg_stops_list) if seg_stops_list else 0
        dur_min = max(seg_dur_list) if seg_dur_list else 0

        # Extract candidate fare entries (priceList or single priceInfo)
        price_entries = itin.get("priceList") or []
        if not isinstance(price_entries, list) or not price_entries:
            single_p = itin.get("priceInfo") or itin.get("price")
            price_entries = [single_p] if isinstance(single_p, dict) else [itin]

        for p_entry in price_entries:
            if not isinstance(p_entry, dict):
                continue

            price_scope = str(p_entry.get("priceScope") or p_entry.get("priceType") or "").strip().lower()
            is_explicit_group_flag = bool(
                p_entry.get("isGroupTotal")
                or p_entry.get("isAllPassengerTotal")
                or p_entry.get("isTotalPriceForAll")
                or price_scope in ("group", "all", "order", "total_all_passengers", "all_passengers")
            )
            group_total_val = None
            for gk in ("groupTotalPrice", "allPassengerTotalPrice", "grandTotal", "orderTotalPrice", "totalOrderPrice"):
                v = _pos_num(p_entry.get(gk))
                if v is not None:
                    group_total_val = v
                    break

            pax_unverified = False
            final_price: float | None = None

            if group_total_val is not None and group_total_val >= 50:
                final_price = group_total_val
            elif is_explicit_group_flag:
                cand = _pos_num(p_entry.get("totalPrice") or p_entry.get("displayPrice") or p_entry.get("price"))
                if cand is not None and cand >= 50:
                    final_price = cand
            else:
                # Check explicit per-adult price fields first
                adult_unit = _pos_num(p_entry.get("adultTotalPrice"))
                if adult_unit is None:
                    ap = _pos_num(p_entry.get("adultPrice"))
                    if ap is not None:
                        at = _pos_num(p_entry.get("adultTax")) or 0.0
                        adult_unit = ap + at

                if adult_unit is not None and adult_unit >= 50:
                    if not is_multi_pax:
                        final_price = adult_unit
                    elif children == 0 and infants == 0:
                        final_price = adult_unit * adults
                    else:
                        child_unit = _pos_num(p_entry.get("childTotalPrice"))
                        if child_unit is None and _pos_num(p_entry.get("childPrice")) is not None:
                            child_unit = (_pos_num(p_entry.get("childPrice")) or 0.0) + (_pos_num(p_entry.get("childTax")) or 0.0)
                        infant_unit = _pos_num(p_entry.get("infantTotalPrice"))
                        if infant_unit is None and _pos_num(p_entry.get("infantPrice")) is not None:
                            infant_unit = (_pos_num(p_entry.get("infantPrice")) or 0.0) + (_pos_num(p_entry.get("infantTax")) or 0.0)
                        has_all_child = (children == 0) or (child_unit is not None)
                        has_all_infant = (infants == 0) or (infant_unit is not None)
                        if has_all_child and has_all_infant:
                            final_price = (
                                adult_unit * adults
                                + (child_unit or 0.0) * children
                                + (infant_unit or 0.0) * infants
                            )
                        else:
                            # Cannot verify child/infant tariff cleanly -> keep conservative estimate & flag unverified
                            final_price = adult_unit * adults + (child_unit or adult_unit) * children + (infant_unit or 0.0) * infants
                            pax_unverified = True
                else:
                    # Generic `totalPrice` / `displayPrice` / `price + tax`
                    raw_p = _pos_num(p_entry.get("totalPrice")) or _pos_num(p_entry.get("displayPrice"))
                    if raw_p is None:
                        base_p = _pos_num(p_entry.get("price")) or _pos_num(p_entry.get("salePrice"))
                        tax_p = _pos_num(p_entry.get("tax")) or 0.0
                        if base_p is not None:
                            raw_p = base_p + tax_p
                    if raw_p is not None and raw_p >= 50:
                        if not is_multi_pax:
                            final_price = raw_p
                        elif price_scope in ("per_person", "adult", "per_adult") and children == 0 and infants == 0:
                            final_price = raw_p * adults
                        else:
                            # Ambiguous multi-pax scope: do NOT allow it to falsely undercut verified multi-pax totals!
                            final_price = raw_p
                            pax_unverified = True

            if final_price is None or final_price < 50:
                continue

            curr = str(p_entry.get("currency") or p_entry.get("currencyCode") or default_curr).strip().upper()
            fare_name = str(
                p_entry.get("fareName")
                or p_entry.get("cabinName")
                or p_entry.get("brandName")
                or p_entry.get("productName")
                or ""
            )
            is_basic = bool(
                p_entry.get("isBasicEconomy")
                or re.search(r"(?:basic\s*economy|light|super\s*saver|基础经济|无行李特惠|lite)", fare_name, re.IGNORECASE)
            )

            # Checked baggage pieces / weight
            bag_pieces: int | None = None
            bag_raw = p_entry.get("checkedBaggage") if "checkedBaggage" in p_entry else p_entry.get("baggage")
            if isinstance(bag_raw, (int, float)):
                bag_pieces = int(bag_raw)
            elif isinstance(bag_raw, dict):
                pc = bag_raw.get("pieces")
                if pc is None:
                    pc = bag_raw.get("pieceCount")
                if pc is None:
                    pc = bag_raw.get("checked")
                wt = bag_raw.get("weight") or bag_raw.get("weightKg") or 0
                if isinstance(pc, (int, float)):
                    bag_pieces = int(pc)
                elif isinstance(wt, (int, float)):
                    bag_pieces = 1 if wt > 0 else 0
            elif isinstance(bag_raw, str):
                if re.search(r"(?:无免费托运|不含托运|0\s*(?:件|pc|kg)|no\s+checked)", bag_raw, re.IGNORECASE):
                    bag_pieces = 0
                else:
                    m_pc = re.search(r"(\d+)\s*(?:件|pc|pcs|bag|bags)\b", bag_raw, re.IGNORECASE)
                    if m_pc:
                        bag_pieces = int(m_pc.group(1))
                    else:
                        m_kg = re.search(r"(\d+)\s*kg\b", bag_raw, re.IGNORECASE)
                        if m_kg:
                            bag_pieces = 1 if int(m_kg.group(1)) > 0 else 0
                        elif re.search(r"含托运", bag_raw):
                            bag_pieces = 1

            if is_basic is False and bag_pieces == 0 and exclude_basic:
                # Zero-baggage ultra-light fares behave like basic economy
                is_basic = True

            offer = {
                "price": round(float(final_price), 2),
                "currency": curr,
                "carrier_code": primary_carrier,
                "all_carriers": all_carrier_codes,
                "airline_name": primary_airline_name,
                "flight_no": primary_flight_no,
                "stops": stops_int,
                "dep_min": dep_min,
                "duration_min": dur_min,
                "bag_pieces": bag_pieces,
                "is_basic": is_basic,
                "pax_unverified": pax_unverified,
            }
            all_offers.append(offer)

            if max_stops is not None and stops_int > max_stops:
                continue
            if include_airlines and (not all_carrier_codes or not all(c in include_airlines for c in all_carrier_codes)):
                continue
            if exclude_airlines and any(c in exclude_airlines for c in all_carrier_codes):
                continue
            if dep_win_min and (dep_min is None or not (dep_win_min[0] <= dep_min <= dep_win_min[1])):
                continue
            if max_dur > 0 and (dur_min <= 0 or dur_min > max_dur):
                continue
            if exclude_basic and is_basic:
                continue
            if checked_bags > 0 and (bag_pieces is None or bag_pieces < checked_bags):
                continue
            matched_offers.append(offer)

    if not all_offers:
        return None
    if not matched_offers:
        raise NoMatchingInventoryError(
            f"{platform} 在 {origin}→{dest} ({watch.check_in}) 共查到 {len(all_offers)} 个航班报价，但无符合全部筛选条件的航班。"
        )

    # Align currencies before taking min — fail CLOSED if a mixed-currency pool cannot convert every offer!
    distinct_currs = {str(o["currency"] or default_curr).upper() for o in matched_offers}
    comparable: list[tuple[dict[str, Any], float, str]] = []
    for o in matched_offers:
        oc = str(o["currency"] or default_curr).upper()
        op = float(o["price"])
        if oc == default_curr:
            comparable.append((o, op, default_curr))
        else:
            rate, _, _ = get_live_rate(oc, default_curr, allow_fallback=False)
            if rate is not None and rate > 0:
                comparable.append((o, round(op * rate, 2), default_curr))
            elif len(distinct_currs) == 1:
                comparable.append((o, op, oc))
            else:
                raise RuntimeError(
                    f"{platform} XHR 返回多币种报价（{', '.join(sorted(distinct_currs))}）且暂缺 {oc}→{default_curr} 实时汇率，已拒绝局部丢弃与混币比价。"
                )

    if not comparable:
        raise RuntimeError(f"{platform} XHR 返回外币报价但暂缺实时汇率，已拒绝混币比价。")

    # Prefer offers with verified multi-pax total over ambiguous pax scope, then lowest aligned price
    best, best_price, best_curr = min(comparable, key=lambda x: (1 if x[0]["pax_unverified"] else 0, x[1]))
    unverified_filters: list[str] = ["多人总价口径"] if best["pax_unverified"] else []

    route_str = f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}"
    stop_label = "直飞" if best["stops"] == 0 else f"中转{best['stops']}次"
    note_parts = [route_str, "含税总价", stop_label]
    if best["airline_name"] or best["flight_no"]:
        note_parts.append(f"{best['airline_name']} {best['flight_no']}".strip())
    note_parts.extend(_build_flight_filter_tags(extra))
    note_parts.append("XHR结构化核验")
    if unverified_filters:
        note_parts.append(f"⚠️未核验:{'/'.join(unverified_filters)}")

    return ProviderResult(
        price=round(best_price, 2),
        currency=best_curr,
        source_platform=platform,
        platform_code=platform_code,
        source_url=source_url,
        typical_low=watch.typical_low,
        typical_high=watch.typical_high,
        note=" · ".join(note_parts),
        raw_meta={"verified_via_xhr": True, "unverified_filters": unverified_filters},
    )


def _compute_trip_visible_text_filter_status(extra: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Split requested flight filters into `(verified_tags, unverified_filters)` for Trip.com's
    visible-text fallback so MiniTrip NEVER falsely claims unverified filters or multi-pax totals were applied.
    """
    verified: list[str] = []
    unverified: list[str] = []

    adults = _parse_int(extra.get("adults"), 1, minimum=1)
    children = _parse_int(extra.get("children"), 0, minimum=0)
    infants = _parse_int(extra.get("infants"), 0, minimum=0)
    if adults > 1 or children > 0 or infants > 0:
        # Trip.com showfarefirst sidebar & date strip display per-adult fares, NOT multi-pax totals!
        unverified.append("多人总价口径(页面常显单人价)")

    seat = str(extra.get("seat") or "economy").lower()
    seat_zh = {"premium_economy": "超经", "business": "商务舱", "first": "头等舱"}.get(seat)
    if seat_zh:
        verified.append(seat_zh)

    max_stops = _resolve_max_stops(extra)
    if max_stops is not None and max_stops > 0:
        unverified.append("中转次数")

    if _parse_int(extra.get("checked_bags"), 0, minimum=0) > 0:
        unverified.append("托运行李")
    if _parse_int(extra.get("carry_on_bags"), 0, minimum=0) > 0:
        unverified.append("登机箱")
    if seat == "economy" and _parse_bool(extra.get("exclude_basic_economy"), True):
        unverified.append("排除基础经济舱")
    if _parse_time_window_minutes(extra.get("departure_time_window")):
        unverified.append("起飞时段")
    if _parse_int(extra.get("max_duration_minutes"), 0, minimum=0) > 0:
        unverified.append("最长飞行时长")
    return verified, unverified


def _parse_trip_flight_page(
    visible_text: str,
    watch: PriceWatch,
    origin: str,
    dest: str,
    trip_url: str,
) -> ProviderResult | None:
    """Parse live all-in flight fares from Trip.com's universal `showfarefirst` page.
    Extracts:
    1) Individual airline sidebar lowest quotes (honoring `airlines` / `airlines_exclude`),
    2) Exact selected-date fare right beneath e.g. `Mar 18–Mar 22` / `Mar 18`.
    Honesty guarantee: ONLY displays filter tags actually enforced; explicitly annotates any
    `unverified_filters` (such as baggage / basic economy) instead of falsely claiming compliance.
    """
    extra = watch.extra_params or {}
    default_curr = (watch.currency or "CNY").upper()
    include_airlines = _parse_code_list(extra.get("airlines"))
    exclude_airlines = _parse_code_list(extra.get("airlines_exclude"))
    max_stops = _resolve_max_stops(extra)

    lines = [ln.strip() for ln in (visible_text or "").splitlines() if ln.strip()]
    yen_curr = _resolve_trip_yen_currency(trip_url, visible_text, default_curr)

    # 2. Locate the exact selected-date fare in the date strip ("Mar 18–Mar 22" -> "CNY 2,569") first, so neither
    #    it nor neighbouring calendar-day fares are ever mistaken for airline sidebar quotes.
    date_strip_offer: tuple[float, str] | None = None
    dep_lbl = _trip_date_label(watch.check_in or "")
    ret_lbl = _trip_date_label(watch.check_out) if watch.check_out else ""
    for idx in range(len(lines) - 1):
        ln = lines[idx]
        if _date_label_in_line(dep_lbl, ln) and (
            _date_label_in_line(ret_lbl, ln) if ret_lbl else len(_DATE_LABEL_RE.findall(ln)) == 1
        ):
            val, curr = _parse_trip_money(lines[idx + 1], default_curr, yen_curr)
            if val is not None:
                date_strip_offer = (val, curr)
                break

    # 1. Extract airline sidebar lowest quotes ("Cathay Pacific (19)" -> "CNY 2,877"); the label must look like an
    #    airline/flight (date-strip / stop-count / time-of-day buckets are rejected).
    airline_offers: list[tuple[float, str, str]] = []
    for idx in range(len(lines) - 1):
        m_air = re.match(r"^(.+?)\s*\(\d+\)$", lines[idx])
        if m_air:
            airline_name = m_air.group(1).strip()
            if not _looks_like_airline_label(airline_name):
                continue
            val, curr = _parse_trip_money(lines[idx + 1], default_curr, yen_curr)
            if val is not None:
                airline_offers.append((val, curr, airline_name))

    chosen_price: float | None = None
    chosen_curr = default_curr
    chosen_airline = ""

    def _align_trip_offers(cands: list[tuple[float, str, str]]) -> list[tuple[float, str, str]]:
        distinct = {c[1] for c in cands}
        if len(distinct) <= 1:
            return cands
        aligned: list[tuple[float, str, str]] = []
        for val, curr, air_name in cands:
            if curr == default_curr:
                aligned.append((val, default_curr, air_name))
            else:
                rate, _, _ = get_live_rate(curr, default_curr, allow_fallback=False)
                if rate is None or rate <= 0:
                    raise RuntimeError(
                        f"Trip.com 航司报价含多币种（{', '.join(sorted(distinct))}）且暂缺 {curr}→{default_curr} 实时汇率，已拒绝跨币种直接比大小。"
                    )
                aligned.append((round(val * rate, 2), default_curr, air_name))
        return aligned

    if include_airlines or exclude_airlines:
        filtered = []
        for val, curr, air_name in airline_offers:
            if include_airlines and not _airline_label_matches_codes(air_name, include_airlines):
                continue
            if exclude_airlines and _airline_label_matches_codes(air_name, exclude_airlines):
                continue
            filtered.append((val, curr, air_name))
        if not filtered:
            if airline_offers:
                raise NoMatchingInventoryError(
                    f"Trip.com 在 {origin}→{dest} ({watch.check_in}) 有航班，但无符合指定航司条件的报价。"
                )
        else:
            best_air = min(_align_trip_offers(filtered), key=lambda x: x[0])
            chosen_price, chosen_curr, chosen_airline = best_air
    else:
        if date_strip_offer is not None:
            chosen_price, chosen_curr = date_strip_offer
            if airline_offers:
                best_air = min(_align_trip_offers(airline_offers), key=lambda x: x[0])
                if best_air[1] == chosen_curr and abs(best_air[0] - chosen_price) / max(chosen_price, 1) < 0.08:
                    chosen_airline = best_air[2]
        elif airline_offers:
            best_air = min(_align_trip_offers(airline_offers), key=lambda x: x[0])
            chosen_price, chosen_curr, chosen_airline = best_air

    if chosen_price is None:
        return None

    verified_tags, unverified_filters = _compute_trip_visible_text_filter_status(extra)
    route_str = f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}"
    note_parts = [route_str, "含税总价"]
    if max_stops == 0:
        note_parts.append("直飞")
    if chosen_airline:
        note_parts.append(chosen_airline)
    note_parts.extend(verified_tags)
    if unverified_filters:
        note_parts.append(f"⚠️未核验:{'/'.join(unverified_filters)}")

    return ProviderResult(
        price=round(chosen_price, 2),
        currency=chosen_curr,
        source_platform="Trip.com",
        platform_code="trip",
        source_url=trip_url,
        typical_low=watch.typical_low,
        typical_high=watch.typical_high,
        note=" · ".join(note_parts),
        raw_meta={"verified_via_xhr": False, "unverified_filters": unverified_filters},
    )


class GoogleFlightsProvider(BasePriceProvider):
    """Multi-platform real-time all-in (tax + fuel + airport fees + bags) flight monitor:
    Runs all enabled platforms concurrently (`extra_params.platforms`, default: `["trip", "google_flights"]`,
    plus `serpapi`/`amadeus` when configured and optional `ctrip`):
    - **Trip.com** (works directly from mainland China AND globally with ZERO VPN and ZERO API key!)
    - **Google Flights (`fli`)** (ultra-fast direct RPC; automatically uses OS/env proxy or runs natively on overseas VPS)
    - **SerpApi Google Flights** / **Amadeus GDS** (optional official APIs)
    - **携程 (Ctrip)** (optional when user enables `ctrip` and logs in via persistent browser profile)
    """

    id = "google_flights"
    name = "多平台机票监控 (Trip.com / Google Flights / 携程 / SerpApi)"
    categories = ["flight"]
    watch_modes = ["price"]
    recommended_interval_minutes = 120
    description = (
        "支持多平台并行比价机票含税全包价（默认排除基础经济舱）：国内网络可直接通过 Trip.com 免翻墙查真实含税价，"
        "海外网络或配置本机代理/API Key 时同步并联 Google Flights / SerpApi / Amadeus 一起比价取最低。"
    )

    def _parse_route(self, watch: PriceWatch) -> tuple[str, str]:
        extra = watch.extra_params or {}
        if extra.get("origin") and extra.get("destination"):
            return str(extra["origin"]).upper(), str(extra["destination"]).upper()
        sources = [s.upper() for s in (watch.city_or_route, watch.name) if s]
        # 1. Explicit separator ("PVG -> NRT", "PVG-NRT", "PVG→NRT", "PVG to NRT", "PVG至NRT"), route field first.
        for src in sources:
            for m in _ROUTE_SEP_RE.finditer(src):
                o, d = m.group(1), m.group(2)
                if o != d and o not in _ROUTE_TOKEN_STOPLIST and d not in _ROUTE_TOKEN_STOPLIST:
                    return o, d
        # 2. Otherwise the first two plausible 3-letter tokens (airline names / filler words / currencies skipped).
        for src in sources:
            codes = [
                c for c in re.findall(r"(?<![A-Z0-9])([A-Z]{3})(?![A-Z0-9])", src) if c not in _ROUTE_TOKEN_STOPLIST
            ]
            if len(codes) >= 2:
                return codes[0], codes[1]
        raise ValueError("请在路线或参数中提供 3 位机场 IATA 代码（例如 PVG -> NRT）")

    @staticmethod
    def _encode_pb_varint(val: int) -> bytes:
        if val < 0:
            val &= (1 << 64) - 1
        out = bytearray()
        while True:
            b = val & 0x7F
            val >>= 7
            if val:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    @classmethod
    def _pb_field_varint(cls, field_num: int, val: int) -> bytes:
        return cls._encode_pb_varint((field_num << 3) | 0) + cls._encode_pb_varint(val)

    @classmethod
    def _pb_field_bytes(cls, field_num: int, data: bytes) -> bytes:
        return cls._encode_pb_varint((field_num << 3) | 2) + cls._encode_pb_varint(len(data)) + data

    @classmethod
    def _encode_google_flights_tfs(
        cls,
        origin: str,
        dest: str,
        check_in: str,
        check_out: str | None = None,
        *,
        adults: int = 1,
        seat: str = "economy",
        max_stops: int | None = None,
        airline_code: str = "",
        flight_number_digits: str = "",
    ) -> str:
        """Encode Google Flights' native `tfs` protobuf wire format (base64url) so the browser
        lands directly on exact filtered results (or exact flight booking options) with 0 form input.
        """
        import base64

        def _place(iata: str) -> bytes:
            return cls._pb_field_varint(1, 1) + cls._pb_field_bytes(2, iata.upper().encode("ascii"))

        def _leg(dep: str, arr: str, dt: str, include_selected: bool = False) -> bytes:
            buf = bytearray()
            if dt:
                buf.extend(cls._pb_field_bytes(2, dt.encode("ascii")))
            if include_selected and airline_code and flight_number_digits:
                sel = (
                    cls._pb_field_bytes(1, dep.upper().encode("ascii"))
                    + cls._pb_field_bytes(2, dt.encode("ascii"))
                    + cls._pb_field_bytes(3, arr.upper().encode("ascii"))
                    + cls._pb_field_bytes(5, airline_code.upper().encode("ascii"))
                    + cls._pb_field_bytes(6, flight_number_digits.encode("ascii"))
                )
                buf.extend(cls._pb_field_bytes(4, sel))
            else:
                if max_stops in (0, 1, 2):
                    buf.extend(cls._pb_field_varint(5, int(max_stops)))
                if airline_code:
                    buf.extend(cls._pb_field_bytes(6, airline_code.upper().encode("ascii")))
            buf.extend(cls._pb_field_bytes(13, _place(dep)))
            buf.extend(cls._pb_field_bytes(14, _place(arr)))
            return bytes(buf)

        seat_map = {"economy": 1, "premium_economy": 2, "business": 3, "first": 4}
        seat_val = seat_map.get((seat or "economy").strip().lower(), 1)
        is_rt = bool(check_out)
        select_exact = bool((not is_rt) and airline_code and flight_number_digits and (max_stops in (None, 0)))

        msg = bytearray()
        msg.extend(cls._pb_field_varint(1, 28))
        msg.extend(cls._pb_field_varint(2, 2))
        msg.extend(cls._pb_field_bytes(3, _leg(origin, dest, check_in, include_selected=select_exact)))
        if is_rt and check_out:
            msg.extend(cls._pb_field_bytes(3, _leg(dest, origin, check_out, include_selected=False)))
        for _ in range(max(1, min(9, int(adults or 1)))):
            msg.extend(cls._pb_field_varint(8, 1))
        msg.extend(cls._pb_field_varint(9, seat_val))
        msg.extend(cls._pb_field_varint(14, 1))
        msg.extend(cls._pb_field_bytes(16, cls._pb_field_varint(1, (1 << 64) - 1)))
        msg.extend(cls._pb_field_varint(19, 1 if is_rt else 2))
        return base64.urlsafe_b64encode(bytes(msg)).decode("ascii").rstrip("=")

    def _build_google_flights_url(
        self,
        origin: str,
        dest: str,
        check_in: str,
        check_out: str | None,
        watch: PriceWatch | None = None,
    ) -> str:
        extra = (watch.extra_params or {}) if watch is not None else {}
        adults = _parse_int(extra.get("adults"), 1, minimum=1) if watch is not None else 1
        max_stops = _resolve_max_stops(extra) if watch is not None else None
        seat = str(extra.get("seat") or "economy").strip().lower()
        airlines = _parse_code_list(extra.get("airlines"))
        flight_digits = ""
        if watch is not None:
            m_fn = re.search(r"\b([A-Z]{2})\s*(\d{2,4})\b", f"{watch.name or ''} {watch.room_or_cabin or ''}", re.IGNORECASE)
            if m_fn:
                if not airlines:
                    airlines = [m_fn.group(1).upper()]
                if len(airlines) == 1 and airlines[0] == m_fn.group(1).upper():
                    flight_digits = m_fn.group(2)

        airline_code = airlines[0] if len(airlines) == 1 else ""
        curr = (watch.currency or "CNY").strip().upper() if watch is not None else ""

        if check_in and len(origin) == 3 and len(dest) == 3:
            tfs = self._encode_google_flights_tfs(
                origin,
                dest,
                check_in,
                check_out,
                adults=adults,
                seat=seat,
                max_stops=max_stops,
                airline_code=airline_code,
                flight_number_digits=flight_digits,
            )
            endpoint = "booking" if ((not check_out) and airline_code and flight_digits and (max_stops in (None, 0))) else "search"
            url = f"https://www.google.com/travel/flights/{endpoint}?tfs={tfs}"
            if curr:
                url += f"&curr={curr}"
            return url

        # Fallback if dates or 3-letter IATA codes are missing
        if check_out:
            url = f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{check_in}+through+{check_out}"
        else:
            url = f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{check_in}"
        if curr:
            url += f"&curr={curr}"
        return url

    def _build_trip_flights_url(self, watch: PriceWatch, origin: str, dest: str) -> str:
        extra = watch.extra_params or {}
        adults = _parse_int(extra.get("adults"), 1, minimum=1)
        children = _parse_int(extra.get("children"), 0, minimum=0)
        infants = _parse_int(extra.get("infants"), 0, minimum=0)
        seat = str(extra.get("seat") or "economy").lower()
        cls_map = {"economy": "y", "premium_economy": "s", "business": "c", "first": "f"}
        cls_code = cls_map.get(seat, "y")
        max_stops = _resolve_max_stops(extra)
        curr = (watch.currency or "CNY").upper()

        params = [
            f"dcity={origin.lower()}",
            f"acity={dest.lower()}",
            f"ddate={watch.check_in or ''}",
            f"triptype={'rt' if watch.check_out else 'ow'}",
            f"class={cls_code}",
            f"quantity={adults}",
            f"curr={curr}",
        ]
        if watch.check_out:
            params.append(f"rdate={watch.check_out}")
        if children > 0:
            params.append(f"childqty={children}")
        if infants > 0:
            params.append(f"babyqty={infants}")
        if max_stops == 0:
            params.append("nonstoponly=on")
        return "https://www.trip.com/flights/showfarefirst?" + "&".join(params)

    def _build_ctrip_flights_url(self, watch: PriceWatch, origin: str, dest: str) -> str:
        extra = watch.extra_params or {}
        adults = _parse_int(extra.get("adults"), 1, minimum=1)
        children = _parse_int(extra.get("children"), 0, minimum=0)
        infants = _parse_int(extra.get("infants"), 0, minimum=0)
        if watch.check_out:
            return (
                f"https://flights.ctrip.com/online/list/round-{origin.lower()}-{dest.lower()}"
                f"?depdate={watch.check_in}_{watch.check_out}&cabin=y_s&adult={adults}&child={children}&infant={infants}"
            )
        return (
            f"https://flights.ctrip.com/online/list/oneway-{origin.lower()}-{dest.lower()}"
            f"?depdate={watch.check_in}&cabin=y_s&adult={adults}&child={children}&infant={infants}"
        )

    def _parse_trip_rendered_page(self, pg, watch: PriceWatch, origin: str, dest: str, trip_url: str) -> ProviderResult:
        if pg.verification_required or pg.status in (403, 429, 432):
            raise VerificationRequiredError(pg.error or f"Trip.com 触发访问受限/验证提示（HTTP {pg.status}）")
        if pg.error:
            raise RuntimeError(pg.error)
        xhr_res = _parse_structured_flight_xhr(
            getattr(pg, "xhr_json", None) or [],
            watch,
            origin,
            dest,
            platform="Trip.com",
            platform_code="trip",
            source_url=trip_url,
        )
        if xhr_res is not None:
            return xhr_res
        res = _parse_trip_flight_page(pg.visible_text, watch, origin, dest, trip_url)
        if res is None:
            raise RuntimeError(f"Trip.com 暂未解析出 {origin}→{dest} ({watch.check_in}) 的可用航班报价")
        return res

    def _parse_ctrip_rendered_page(self, pg, watch: PriceWatch, origin: str, dest: str, ctrip_url: str) -> ProviderResult:
        if pg.verification_required or pg.status in (403, 429, 432) or "whaleguard" in (pg.visible_text or "").lower():
            raise VerificationRequiredError(
                "携程触发风控拦截（可由宿主云浏览器核验回填，或在本地浏览器登录携程账号后再试）。"
            )
        if pg.error:
            raise RuntimeError(pg.error)
        # Strict XHR structured JSON only — NEVER blind-regex `¥[0-9]+` across page text!
        xhr_res = _parse_structured_flight_xhr(
            getattr(pg, "xhr_json", None) or [],
            watch,
            origin,
            dest,
            platform="携程",
            platform_code="ctrip",
            source_url=ctrip_url,
        )
        if xhr_res is None:
            raise RuntimeError(
                "携程未返回结构化航班 JSON 数据包（为保证价格与舱位筛选准确度拒绝正则盲猜，可登录会话或由宿主浏览器核验回填）。"
            )
        return xhr_res

    async def _fetch_via_trip_flights(self, watch: PriceWatch, origin: str, dest: str) -> ProviderResult:
        trip_url = self._build_trip_flights_url(watch, origin, dest)
        pages = await render_urls_in_persistent_browser([("trip_flight", trip_url)], wait_ms=4800)
        return self._parse_trip_rendered_page(pages["trip_flight"], watch, origin, dest, trip_url)

    async def _fetch_via_ctrip_flights(self, watch: PriceWatch, origin: str, dest: str) -> ProviderResult:
        ctrip_url = self._build_ctrip_flights_url(watch, origin, dest)
        pages = await render_urls_in_persistent_browser([("ctrip_flight", ctrip_url)], wait_ms=4200)
        return self._parse_ctrip_rendered_page(pages["ctrip_flight"], watch, origin, dest, ctrip_url)

    async def _fetch_via_serpapi(self, watch: PriceWatch, origin: str, dest: str) -> ProviderResult:
        extra = watch.extra_params or {}
        adults = _parse_int(extra.get("adults"), 1, minimum=1)
        children = _parse_int(extra.get("children"), 0, minimum=0)
        infants = _parse_int(extra.get("infants"), 0, minimum=0)
        seat = str(extra.get("seat") or "economy").lower()
        travel_class_map = {"economy": 1, "premium_economy": 2, "business": 3, "first": 4}
        max_stops = _resolve_max_stops(extra)
        carry_on = _parse_int(extra.get("carry_on_bags"), 0, minimum=0)
        exclude_basic = _parse_bool(extra.get("exclude_basic_economy"), True)
        include_airlines = _parse_code_list(extra.get("airlines"))
        exclude_airlines = _parse_code_list(extra.get("airlines_exclude"))
        dep_win = _parse_time_window(extra.get("departure_time_window"))
        max_dur = _parse_int(extra.get("max_duration_minutes"), 0, minimum=0)

        params: dict[str, str | int] = {
            "engine": "google_flights",
            "departure_id": origin,
            "arrival_id": dest,
            "outbound_date": watch.check_in or "",
            "currency": (watch.currency or "CNY").upper(),
            "hl": "zh-cn",
            "adults": adults,
            "travel_class": travel_class_map.get(seat, 1),
            "api_key": settings.serpapi_api_key or "",
        }
        if watch.check_out:
            params["return_date"] = watch.check_out
            params["type"] = 1
        else:
            params["type"] = 2

        if children > 0:
            params["children"] = children
        if infants > 0:
            params["infants_on_lap"] = infants
        if max_stops is not None:
            params["stops"] = max_stops + 1
        if carry_on > 0:
            params["bags"] = carry_on
        if seat == "economy" and exclude_basic:
            params["exclude_basic"] = "true"
        if include_airlines:
            params["include_airlines"] = ",".join(include_airlines)
        elif exclude_airlines:
            params["exclude_airlines"] = ",".join(exclude_airlines)
        if dep_win:
            params["outbound_times"] = f"{dep_win[0]},{dep_win[1]}"
        if max_dur > 0:
            params["max_duration"] = max_dur

        client_kwargs: dict[str, Any] = {"timeout": 25.0}
        proxy_url = resolve_proxy_url()
        if proxy_url:
            client_kwargs["proxy"] = proxy_url
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get("https://serpapi.com/search.json", params=params)
            resp.raise_for_status()
            data = resp.json()

        candidates = (data.get("best_flights") or []) + (data.get("other_flights") or [])
        priced = [c for c in candidates if isinstance(c.get("price"), (int, float))]
        if not priced:
            raise NoMatchingInventoryError(
                f"SerpApi Google Flights 未找到符合条件的 {origin}→{dest} ({watch.check_in}) 可售航班"
            )

        best = min(priced, key=lambda c: float(c["price"]))
        lowest = float(best["price"])
        first_leg = (best.get("flights") or [{}])[0]
        airline = first_leg.get("airline") or ""
        flight_no = first_leg.get("flight_number") or ""

        insights = data.get("price_insights") or {}
        typical_range = insights.get("typical_price_range") or []
        typical_low = float(typical_range[0]) if len(typical_range) >= 2 else watch.typical_low
        typical_high = float(typical_range[1]) if len(typical_range) >= 2 else watch.typical_high
        price_level = insights.get("price_level") or ""

        note_parts = [
            f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}",
            "含税总价",
        ]
        if airline:
            note_parts.append(f"{airline} {flight_no}".strip())
        note_parts.extend(_build_flight_filter_tags(extra))
        if price_level:
            note_parts.append(f"评级:{price_level}")

        direct_url = (data.get("search_metadata") or {}).get("google_flights_url") or self._build_google_flights_url(
            origin, dest, watch.check_in or "", watch.check_out
        )
        return ProviderResult(
            price=lowest,
            currency=(watch.currency or "CNY").upper(),
            source_platform="Google Flights",
            platform_code="google_flights",
            source_url=direct_url,
            typical_low=typical_low,
            typical_high=typical_high,
            note=" · ".join(note_parts),
        )

    async def _fetch_via_amadeus(self, watch: PriceWatch, origin: str, dest: str) -> ProviderResult:
        extra = watch.extra_params or {}
        adults = _parse_int(extra.get("adults"), 1, minimum=1)
        children = _parse_int(extra.get("children"), 0, minimum=0)
        infants = _parse_int(extra.get("infants"), 0, minimum=0)
        seat = str(extra.get("seat") or "economy").upper()
        if seat not in ("ECONOMY", "PREMIUM_ECONOMY", "BUSINESS", "FIRST"):
            seat = "ECONOMY"
        max_stops = _resolve_max_stops(extra)
        include_airlines = _parse_code_list(extra.get("airlines"))
        exclude_airlines = _parse_code_list(extra.get("airlines_exclude"))
        dep_win_min = _parse_time_window_minutes(extra.get("departure_time_window"))
        max_dur = _parse_int(extra.get("max_duration_minutes"), 0, minimum=0)
        checked_bags = _parse_int(extra.get("checked_bags"), 0, minimum=0)
        exclude_basic = _parse_bool(extra.get("exclude_basic_economy"), True) if seat == "ECONOMY" else False

        base_host = "https://api.amadeus.com" if settings.amadeus_env == "production" else "https://test.api.amadeus.com"
        client_id = settings.amadeus_client_id or ""
        client_secret = settings.amadeus_client_secret or ""
        cache_key = (base_host, client_id)

        client_kwargs: dict[str, Any] = {"timeout": 25.0}
        proxy_url = resolve_proxy_url()
        if proxy_url:
            client_kwargs["proxy"] = proxy_url

        async def _get_token(client: httpx.AsyncClient, *, force_refresh: bool = False) -> str:
            now_m = time.monotonic()
            if not force_refresh:
                cached = _AMADEUS_TOKEN_CACHE.get(cache_key)
                if cached and cached[1] > now_m:
                    return cached[0]
            tok_resp = await client.post(
                f"{base_host}/v1/security/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            tok_resp.raise_for_status()
            tok_data = tok_resp.json()
            access_token = str(tok_data["access_token"])
            expires_in = float(tok_data.get("expires_in") or 1799)
            ttl = max(30.0, expires_in - _AMADEUS_TOKEN_SAFETY_MARGIN)
            _AMADEUS_TOKEN_CACHE[cache_key] = (access_token, now_m + ttl)
            return access_token

        params: dict[str, str | int] = {
            "originLocationCode": origin,
            "destinationLocationCode": dest,
            "departureDate": watch.check_in or "",
            "adults": adults,
            "travelClass": seat,
            "currencyCode": (watch.currency or "CNY").upper(),
            "max": 50,
        }
        if watch.check_out:
            params["returnDate"] = watch.check_out
        if children > 0:
            params["children"] = children
        if infants > 0:
            params["infants"] = infants
        if max_stops == 0:
            params["nonStop"] = "true"
        if include_airlines:
            params["includedAirlineCodes"] = ",".join(include_airlines)
        elif exclude_airlines:
            params["excludedAirlineCodes"] = ",".join(exclude_airlines)

        async with httpx.AsyncClient(**client_kwargs) as client:
            access_token = await _get_token(client)
            offers_resp = await client.get(
                f"{base_host}/v2/shopping/flight-offers",
                headers={"Authorization": f"Bearer {access_token}"},
                params=params,
            )
            if offers_resp.status_code == 401:
                _AMADEUS_TOKEN_CACHE.pop(cache_key, None)
                access_token = await _get_token(client, force_refresh=True)
                offers_resp = await client.get(
                    f"{base_host}/v2/shopping/flight-offers",
                    headers={"Authorization": f"Bearer {access_token}"},
                    params=params,
                )
            offers_resp.raise_for_status()
            offers = offers_resp.json().get("data") or []

        if not offers:
            raise NoMatchingInventoryError(
                f"Amadeus 未找到符合条件的 {origin}→{dest} ({watch.check_in}) 可售航班"
            )

        # Post-filter offers for constraints the Amadeus query parameters cannot express directly
        any_bag_info = False
        any_brand_info = False
        filtered_offers: list[dict[str, Any]] = []
        for o in offers:
            if not isinstance(o, dict):
                continue
            itins = o.get("itineraries") or []
            if max_stops is not None and itins:
                if any(max(0, len((it.get("segments") or [])) - 1) > max_stops for it in itins if isinstance(it, dict)):
                    continue
            if max_dur > 0 and itins:
                durs = [_parse_duration_minutes(it.get("duration")) for it in itins if isinstance(it, dict)]
                if any(d > max_dur for d in durs if d > 0):
                    continue
            if dep_win_min and itins and isinstance(itins[0], dict):
                segs0 = itins[0].get("segments") or []
                dep_at = ((segs0[0].get("departure") or {}).get("at")) if segs0 and isinstance(segs0[0], dict) else None
                dep_m = _extract_minutes_from_datetime(dep_at)
                if dep_m is not None and not (dep_win_min[0] <= dep_m <= dep_win_min[1]):
                    continue

            t_pricings = o.get("travelerPricings") or []
            fare_details = [
                fd
                for tp in t_pricings
                if isinstance(tp, dict)
                for fd in (tp.get("fareDetailsBySegment") or [])
                if isinstance(fd, dict)
            ]
            if checked_bags > 0 and fare_details:
                bag_qtys = [
                    int(fd["includedCheckedBags"]["quantity"])
                    for fd in fare_details
                    if isinstance(fd.get("includedCheckedBags"), dict)
                    and isinstance(fd["includedCheckedBags"].get("quantity"), (int, float))
                ]
                if bag_qtys:
                    any_bag_info = True
                    if min(bag_qtys) < checked_bags:
                        continue
            if exclude_basic and fare_details:
                brands = [
                    str(fd.get("brandedFare") or fd.get("brandedFareLabel") or "").strip().upper()
                    for fd in fare_details
                    if fd.get("brandedFare") or fd.get("brandedFareLabel")
                ]
                if brands:
                    any_brand_info = True
                    if any(any(tok in b for tok in ("BASIC", "LIGHT", "HAND BAG", "NO BAG")) for b in brands):
                        continue
            filtered_offers.append(o)

        if not filtered_offers:
            raise NoMatchingInventoryError(
                f"Amadeus 共返回 {len(offers)} 个航班报价，但无符合全部筛选条件（中转/时长/起飞时段/行李/舱位）的可售航班"
            )

        unverified_filters: list[str] = []
        if checked_bags > 0 and not any_bag_info:
            unverified_filters.append("托运行李")
        if exclude_basic and not any_brand_info:
            unverified_filters.append("排除基础经济舱")

        best = min(filtered_offers, key=lambda o: float((o.get("price") or {}).get("grandTotal", 1e12)))
        lowest = float(best["price"]["grandTotal"])
        curr = str(best["price"].get("currency") or watch.currency or "CNY").upper()
        carrier = ",".join(best.get("validatingAirlineCodes") or [])
        note_parts = [f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}", "含税总价"]
        if carrier:
            note_parts.append(f"航司 {carrier}")
        note_parts.extend(_build_flight_filter_tags(extra))
        if unverified_filters:
            note_parts.append(f"⚠️未核验:{'/'.join(unverified_filters)}")
        return ProviderResult(
            price=lowest,
            currency=curr,
            source_platform="Amadeus GDS",
            platform_code="google_flights",
            source_url=self._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out),
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=" · ".join(note_parts),
            raw_meta={"unverified_filters": unverified_filters},
        )

    def _build_fli_filters(self, watch: PriceWatch, origin: str, dest: str):
        from fli.models import (
            Airport,
            BagsFilter,
            FlightSearchFilters,
            FlightSegment,
            MaxStops,
            PassengerInfo,
            SeatType,
            SortBy,
            TimeRestrictions,
            TripType,
        )

        try:
            dep_airport = Airport[origin]
            arr_airport = Airport[dest]
        except KeyError as exc:
            raise ValueError(f"无法识别机场 IATA 代码：{exc}") from exc

        extra = watch.extra_params or {}
        adults = _parse_int(extra.get("adults"), 1, minimum=1)
        children = _parse_int(extra.get("children"), 0, minimum=0)
        infants_on_lap = _parse_int(extra.get("infants"), 0, minimum=0)
        infants_in_seat = _parse_int(extra.get("infants_in_seat"), 0, minimum=0)

        seat_raw = str(extra.get("seat", "economy")).upper()
        seat_map = {
            "ECONOMY": SeatType.ECONOMY,
            "PREMIUM_ECONOMY": SeatType.PREMIUM_ECONOMY,
            "BUSINESS": SeatType.BUSINESS,
            "FIRST": SeatType.FIRST,
        }
        seat_type = seat_map.get(seat_raw, SeatType.ECONOMY)

        max_stops_int = _resolve_max_stops(extra)
        stops_map = {
            0: MaxStops.NON_STOP,
            1: MaxStops.ONE_STOP_OR_FEWER,
            2: MaxStops.TWO_OR_FEWER_STOPS,
        }
        stops = stops_map.get(max_stops_int, MaxStops.ANY) if max_stops_int is not None else MaxStops.ANY

        dep_win = _parse_time_window(extra.get("departure_time_window"))
        arr_win = _parse_time_window(extra.get("arrival_time_window"))
        out_time_res = None
        if dep_win or arr_win:
            out_time_res = TimeRestrictions(
                earliest_departure=dep_win[0] if dep_win else None,
                latest_departure=dep_win[1] if dep_win else None,
                earliest_arrival=arr_win[0] if arr_win else None,
                latest_arrival=arr_win[1] if arr_win else None,
            )

        segments = [
            FlightSegment(
                departure_airport=[[dep_airport, 0]],
                arrival_airport=[[arr_airport, 0]],
                travel_date=watch.check_in or "",
                time_restrictions=out_time_res,
            )
        ]
        trip_type = TripType.ONE_WAY
        if watch.check_out:
            trip_type = TripType.ROUND_TRIP
            segments.append(
                FlightSegment(
                    departure_airport=[[arr_airport, 0]],
                    arrival_airport=[[dep_airport, 0]],
                    travel_date=watch.check_out,
                )
            )

        include_airlines, _ = _split_fli_airlines(_parse_code_list(extra.get("airlines")))
        exclude_airlines, _ = _split_fli_airlines(_parse_code_list(extra.get("airlines_exclude")))
        # Unmappable codes are surfaced as `航司筛选` in `unverified_filters` by `_fetch_via_fli` (never silent).
        include_airlines = include_airlines or None
        exclude_airlines = exclude_airlines or None
        if include_airlines:
            exclude_airlines = None

        checked_bags = _parse_int(extra.get("checked_bags"), 0, minimum=0)
        carry_on_bags = _parse_int(extra.get("carry_on_bags"), 0, minimum=0)
        bags = (
            BagsFilter(checked_bags=checked_bags, carry_on=bool(carry_on_bags > 0))
            if (checked_bags > 0 or carry_on_bags > 0)
            else None
        )

        max_dur = _parse_int(extra.get("max_duration_minutes"), 0, minimum=0)
        exclude_basic = (
            _parse_bool(extra.get("exclude_basic_economy"), True)
            if seat_type == SeatType.ECONOMY
            else False
        )

        return FlightSearchFilters(
            trip_type=trip_type,
            passenger_info=PassengerInfo(
                adults=adults,
                children=children,
                infants_in_seat=infants_in_seat,
                infants_on_lap=infants_on_lap,
            ),
            flight_segments=segments,
            seat_type=seat_type,
            stops=stops,
            airlines=include_airlines,
            airlines_exclude=exclude_airlines,
            max_duration=max_dur if max_dur > 0 else None,
            exclude_basic_economy=exclude_basic,
            bags=bags,
            sort_by=SortBy.CHEAPEST,
        )

    async def _fetch_via_fli(self, watch: PriceWatch, origin: str, dest: str) -> ProviderResult:
        from fli.search import SearchFlights
        from fli.search.exceptions import SearchConnectionError, SearchHTTPError, SearchTimeoutError

        filters = self._build_fli_filters(watch, origin, dest)
        extra = watch.extra_params or {}

        proxy_url = resolve_proxy_url()

        def _sync_search():
            searcher = SearchFlights()
            try:
                sess = searcher.client._session()
                if proxy_url:
                    sess.proxies = {"http": proxy_url, "https": proxy_url}
                # Avoid libcurl error (77) on Windows when `.venv/certifi/cacert.pem` is under a non-ASCII folder
                if sys.platform == "win32":
                    from curl_cffi import CurlOpt

                    opts = dict(getattr(sess, "curl_options", None) or {})
                    opts[CurlOpt.SSL_OPTIONS] = 16
                    sess.curl_options = opts
            except Exception as sess_exc:
                logger.debug("fli session proxy/SSL setup skipped for %s->%s: %s", origin, dest, sess_exc)
            res_list = searcher.search(
                filters,
                top_n=5,
                currency=(watch.currency or "CNY").upper(),
                language="zh-CN",
            )
            return res_list, bool(getattr(searcher, "sparse_passenger_mix", False))

        try:
            results, sparse_mix = await asyncio.to_thread(_sync_search)
        except (SearchConnectionError, SearchTimeoutError) as exc:
            raise RuntimeError(
                "当前网络暂无法直连 Google Flights（海外服务器或开启本机代理后将自动加入比价）"
            ) from exc
        except SearchHTTPError as exc:
            sc = getattr(exc, "status_code", None)
            if sc in (429, 503):
                # Transient rate limit / upstream busy: record error and retry next poll instead of pausing the watch
                raise RuntimeError(f"Google Flights 触发临时限流（HTTP {sc}），将在下个周期重试：{exc}") from exc
            if sc == 403:
                raise VerificationRequiredError(f"Google Flights 访问受限（HTTP 403）：{exc}") from exc
            raise RuntimeError(f"Google Flights 返回异常：{exc}") from exc

        if not results:
            if sparse_mix:
                raise RuntimeError(
                    "Google Flights 免浏览器通道对含儿童/婴儿的组合未内联报价，已避免误判售罄（将优先参考其他平台或宿主浏览器核验）。"
                )
            raise NoMatchingInventoryError(
                f"Google Flights 暂未找到符合筛选条件的 {origin}→{dest} ({watch.check_in}) 可售航班"
            )

        # Pick the genuine cheapest flight/combo across all returned candidates (round-trip `_expand_multi_leg` is not globally sorted)
        def _combo_price(item: Any) -> float:
            seg = item[0] if isinstance(item, tuple) else item
            p = getattr(seg, "price", None)
            return float(p) if isinstance(p, (int, float)) and p > 0 else float("inf")

        valid_results = [r for r in results if _combo_price(r) < float("inf")]
        if not valid_results:
            raise NoMatchingInventoryError(
                f"Google Flights 暂未返回有效价格的 {origin}→{dest} ({watch.check_in}) 航班"
            )

        def _combo_segments(item: Any) -> list[Any]:
            return list(item) if isinstance(item, tuple) else [item]

        def _is_mixed_cabin(item: Any) -> bool:
            return any(bool(getattr(seg, "mixed_cabin", False)) for seg in _combo_segments(item))

        def _is_self_transfer(item: Any) -> bool:
            return any(bool(getattr(seg, "self_transfer", False)) for seg in _combo_segments(item))

        seat_pref = str(extra.get("seat") or "economy").lower()
        selected_pool = valid_results
        mixed_cabin_warning = False
        if seat_pref in ("premium_economy", "business", "first"):
            pure_cabin_pool = [r for r in valid_results if not _is_mixed_cabin(r)]
            if pure_cabin_pool:
                selected_pool = pure_cabin_pool
            else:
                mixed_cabin_warning = True

        best_item = min(selected_pool, key=_combo_price)
        outbound = best_item[0] if isinstance(best_item, tuple) else best_item
        has_self_transfer = _is_self_transfer(best_item)
        price = float(outbound.price)
        curr = str(getattr(outbound, "currency", None) or watch.currency or "CNY").upper()
        airline = getattr(outbound, "primary_airline_name", "") or ""
        stops_count = max(int(getattr(seg, "stops", 0) or 0) for seg in _combo_segments(best_item))
        first_leg = outbound.legs[0] if getattr(outbound, "legs", None) else None
        flight_no = (
            f"{first_leg.airline.name}{first_leg.flight_number}"
            if first_leg and getattr(first_leg, "flight_number", None)
            else ""
        )

        # Honestly surface any filters ignored by `fli`'s tfs search-page transport (e.g. bags / exclude_basic_economy)
        fli_ignored: set[str] = set()
        try:
            from fli.search._tfs import unsupported_filters as _fli_unsupported

            fli_ignored = set(_fli_unsupported(filters) or [])
        except Exception as unsup_exc:
            logger.debug("fli unsupported_filters probe unavailable: %s", unsup_exc)
            fli_ignored = set()

        unverified_filters: list[str] = []
        _, unmapped_inc = _split_fli_airlines(_parse_code_list(extra.get("airlines")))
        _, unmapped_exc = _split_fli_airlines(_parse_code_list(extra.get("airlines_exclude")))
        unmapped_airlines = list(dict.fromkeys(unmapped_inc + unmapped_exc))
        if unmapped_airlines:
            unverified_filters.append(f"航司筛选(未识别:{','.join(unmapped_airlines)})")
        if "exclude_basic_economy" in fli_ignored and getattr(filters, "exclude_basic_economy", False):
            unverified_filters.append("排除基础经济舱")
        if "bags" in fli_ignored and getattr(filters, "bags", None) is not None:
            if getattr(filters.bags, "checked_bags", 0) > 0:
                unverified_filters.append("托运行李")
            if getattr(filters.bags, "carry_on", False):
                unverified_filters.append("登机箱")
        if mixed_cabin_warning:
            unverified_filters.append("混舱")

        verified_extra = dict(extra)
        if "exclude_basic_economy" in fli_ignored:
            verified_extra["exclude_basic_economy"] = False
        if "bags" in fli_ignored:
            verified_extra["checked_bags"] = 0
            verified_extra["carry_on_bags"] = 0

        stop_label = "直飞" if stops_count == 0 else f"中转{stops_count}次"
        note_bits = [
            f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}",
            "含税总价",
            stop_label,
        ]
        if airline:
            note_bits.append(f"{airline} {flight_no}".strip())
        note_bits.extend(_build_flight_filter_tags(verified_extra))
        if has_self_transfer:
            note_bits.append("⚠️非联程(自行转机)")
        if mixed_cabin_warning:
            note_bits.append("⚠️含混舱")
        if unverified_filters:
            note_bits.append(f"⚠️未核验:{'/'.join(unverified_filters)}")

        return ProviderResult(
            price=round(price, 2),
            currency=curr,
            source_platform="Google Flights",
            platform_code="google_flights",
            source_url=self._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out),
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=" · ".join(note_bits),
            raw_meta={
                "unverified_filters": unverified_filters,
                "mixed_cabin": mixed_cabin_warning,
                "self_transfer": has_self_transfer,
            },
        )

    def _resolve_platforms(self, watch: PriceWatch) -> list[str]:
        extra = watch.extra_params or {}
        raw = extra.get("platforms")
        if isinstance(raw, list) and raw:
            out = [str(x).strip().lower() for x in raw if str(x).strip()]
            return list(dict.fromkeys(out))
        platforms = ["trip", "google_flights"]
        if settings.amadeus_client_id and settings.amadeus_client_secret:
            platforms.append("amadeus")
        return platforms

    async def fetch_price(self, watch: PriceWatch) -> ProviderResult:
        origin, dest = self._parse_route(watch)
        if not watch.check_in:
            raise ValueError("机票监控需要填写出发日期 (check_in: YYYY-MM-DD)")

        target_curr = (watch.currency or "CNY").upper()
        # Warm live FX cache asynchronously before sync XHR/HTML parsers run
        try:
            await get_live_rate_async("USD", target_curr, allow_fallback=False)
        except Exception as fx_exc:
            logger.warning("Flight FX pre-warm failed (USD->%s): %s", target_curr, fx_exc)
        platforms = self._resolve_platforms(watch)

        # If BOTH browser-backed platforms (`trip` & `ctrip`) are requested AND neither method is mocked
        # on the instance, batch them into ONE Chromium session to eliminate double cold starts!
        batched_browser_pages: dict[str, Any] = {}
        browser_plats = [p for p in platforms if p in ("trip", "ctrip")]
        if (
            len(browser_plats) > 1
            and "_fetch_via_trip_flights" not in self.__dict__
            and "_fetch_via_ctrip_flights" not in self.__dict__
        ):
            batch_targets: list[tuple[str, str]] = []
            for bp in browser_plats:
                if bp == "trip":
                    batch_targets.append(("trip", self._build_trip_flights_url(watch, origin, dest)))
                elif bp == "ctrip":
                    batch_targets.append(("ctrip", self._build_ctrip_flights_url(watch, origin, dest)))
            try:
                batched_browser_pages = await render_urls_in_persistent_browser(batch_targets, wait_ms=4800)
            except Exception as batch_exc:
                logger.warning("Batched Trip/Ctrip browser render failed, falling back per-platform: %s", batch_exc)
                batched_browser_pages = {}

        async def _run_one(plat: str) -> tuple[str, ProviderResult | None, dict[str, Any]]:
            if plat == "trip":
                fallback_url = self._build_trip_flights_url(watch, origin, dest)
                p_name, p_code = "Trip.com", "trip"
                if "trip" in batched_browser_pages:
                    async def _from_batch_trip():
                        return self._parse_trip_rendered_page(
                            batched_browser_pages["trip"], watch, origin, dest, fallback_url
                        )
                    coro = _from_batch_trip()
                else:
                    coro = self._fetch_via_trip_flights(watch, origin, dest)
            elif plat == "ctrip":
                fallback_url = self._build_ctrip_flights_url(watch, origin, dest)
                p_name, p_code = "携程", "ctrip"
                if "ctrip" in batched_browser_pages:
                    async def _from_batch_ctrip():
                        return self._parse_ctrip_rendered_page(
                            batched_browser_pages["ctrip"], watch, origin, dest, fallback_url
                        )
                    coro = _from_batch_ctrip()
                else:
                    coro = self._fetch_via_ctrip_flights(watch, origin, dest)
            elif plat == "amadeus":
                fallback_url = self._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out)
                p_name, p_code = "Amadeus GDS", "google_flights"
                coro = self._fetch_via_amadeus(watch, origin, dest)
            else:
                fallback_url = self._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out)
                p_name, p_code = "Google Flights", "google_flights"
                coro = (
                    self._fetch_via_serpapi(watch, origin, dest)
                    if settings.serpapi_api_key
                    else self._fetch_via_fli(watch, origin, dest)
                )

            try:
                res = await coro
                orig_price = float(res.price or 0.0)
                orig_curr = (res.currency or target_curr).upper()
                norm_price = orig_price
                if orig_curr != target_curr and orig_price > 0:
                    rate, _, _ = await get_live_rate_async(orig_curr, target_curr, allow_fallback=False)
                    if rate is None or rate <= 0:
                        raise RuntimeError(f"暂缺 {orig_curr}→{target_curr} 实时汇率，已跳过假换算防误报")
                    norm_price = round(orig_price * rate, 2)
                quote = {
                    "platform": res.source_platform or p_name,
                    "platform_code": res.platform_code or p_code,
                    "price": round(norm_price, 2),
                    "currency": target_curr,
                    "orig_price": round(orig_price, 2),
                    "orig_currency": orig_curr,
                    "url": res.source_url or fallback_url,
                    "status": "ok",
                    "note": res.note,
                    "is_lowest": False,
                }
                return plat, res, quote
            except NoMatchingInventoryError as exc:
                return (
                    plat,
                    None,
                    {
                        "platform": p_name,
                        "platform_code": p_code,
                        "price": None,
                        "currency": target_curr,
                        "url": fallback_url,
                        "status": "sold_out",
                        "note": str(exc),
                        "is_lowest": False,
                    },
                )
            except VerificationRequiredError as exc:
                return (
                    plat,
                    None,
                    {
                        "platform": p_name,
                        "platform_code": p_code,
                        "price": None,
                        "currency": target_curr,
                        "url": fallback_url,
                        "status": "verification_required",
                        "note": str(exc),
                        "is_lowest": False,
                    },
                )
            except Exception as exc:
                return (
                    plat,
                    None,
                    {
                        "platform": p_name,
                        "platform_code": p_code,
                        "price": None,
                        "currency": target_curr,
                        "url": fallback_url,
                        "status": "unavailable",
                        "note": str(exc)[:110],
                        "is_lowest": False,
                    },
                )

        outcomes = await asyncio.gather(*(_run_one(p) for p in platforms))
        ok_items = [(res, q) for _, res, q in outcomes if res is not None and q["status"] == "ok"]
        non_ok = [q for _, res, q in outcomes if res is None or q["status"] != "ok"]

        if not ok_items:
            if any(q["status"] == "sold_out" for q in non_ok):
                err: Exception = NoMatchingInventoryError("；".join(q["note"] for q in non_ok if q["status"] == "sold_out"))
            elif non_ok and all(q["status"] == "verification_required" for q in non_ok):
                err = VerificationRequiredError("；".join(q["note"] for q in non_ok))
            else:
                err = RuntimeError("；".join(f"{q['platform']}: {q['note']}" for q in non_ok) or "未获取到机票报价")
            setattr(err, "platform_quotes", non_ok)
            raise err

        # Strictly prioritize platforms that verified the MOST requested filters (fewest `unverified_filters`),
        # breaking ties by lowest tax-included price — so an unverified fallback NEVER falsely undercuts a
        # strictly verified quote!
        ranked_items = sorted(
            ok_items,
            key=lambda pair: (len((pair[0].raw_meta or {}).get("unverified_filters") or []), float(pair[1]["price"])),
        )
        win_res, win_quote = ranked_items[0]
        win_quote["is_lowest"] = True

        all_quotes = [q for _, q in ranked_items] + non_ok
        compare_suffix = f" · 已比价 {len(ranked_items)} 家平台" if len(ranked_items) > 1 else ""

        return ProviderResult(
            price=win_quote["price"],
            currency=target_curr,
            source_platform=win_quote["platform"],
            platform_code=win_quote["platform_code"],
            source_url=win_quote["url"],
            typical_low=win_res.typical_low,
            typical_high=win_res.typical_high,
            note=f"{win_res.note}{compare_suffix}",
            raw_meta={
                "platform_quotes": all_quotes,
                "unverified_filters": (win_res.raw_meta or {}).get("unverified_filters", []),
            },
        )
