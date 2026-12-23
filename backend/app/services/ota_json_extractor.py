"""Deterministic Passive OTA XHR/JSON Price Extractor.

Inspired by Chrome DevTools MCP (`list_network_requests` / `get_network_request`)
and Moli (`--trace`): when an Agent captures a raw JSON response that the user's
real browser ALREADY downloaded while loading an OTA page, this module parses
exact prices, taxes, room names, flight numbers, breakfast, and cancellation
terms deterministically in Python — zero LLM arithmetic, zero font-obfuscation
errors, and ~95% fewer LLM tokens than pasting raw JSON into chat context.

Evidence-only invariants (never fabricate the fields downstream guards rely on):
  - Currency is inherited from ancestor nodes / price objects; it never silently
    falls back to the watch currency when the payload declares another one.
  - Amount strings are parsed as ONE complete locale-aware amount (no digit
    concatenation such as ``"共2晚 ¥1,580"`` -> 21580); ambiguous strings -> None.
  - Multi-hotel (list-page) payloads are filtered by hotel id / hotel name.
  - ``nights`` / ``is_full_stay_total`` / ``tax_included`` are only asserted when
    the JSON (or a consistent price history) proves them; otherwise the offer is
    returned with ``needs_confirmation`` reasons and is NOT eligible for auto-record.
  - Multi-passenger flight quotes are never treated as all-passenger totals
    without explicit evidence.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from app.models import PriceWatch
from app.providers.google_hotels import (
    _parse_bool_opt,
    _row_has_breakfast,
    _row_has_free_cancellation,
    _row_matches_room_keyword,
)


# ---------------------------------------------------------------------------
# Flight numbers (supports letter-digit IATA codes such as 3U / 9C / G5)
# ---------------------------------------------------------------------------
_FLIGHT_NO_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<code>[A-Z]{2}(?=\s?\d)|[A-Z][0-9](?=\d)|[0-9][A-Z](?=\d))"
    r"\s?(?P<num>\d{2,4})(?![0-9A-Za-z])",
    re.IGNORECASE,
)


def _normalize_flight_no(raw: str) -> str:
    """`'mu 0592'` -> `'MU592'`, `'3u8888'` -> `'3U8888'`; non-matching input -> compact upper text."""
    compact = re.sub(r"\s+", "", str(raw or "")).upper()
    if not compact:
        return ""
    m = _FLIGHT_NO_RE.fullmatch(compact)
    if not m:
        return compact
    return f"{m.group('code').upper()}{int(m.group('num'))}"


def _find_flight_nos(text: str) -> list[str]:
    return [f"{m.group('code').upper()}{int(m.group('num'))}" for m in _FLIGHT_NO_RE.finditer(text or "")]


# ---------------------------------------------------------------------------
# Numbers, amounts & currencies
# ---------------------------------------------------------------------------
_CURRENCY_ALIASES = {"RMB": "CNY", "CNH": "CNY"}

# Amount token: grouped thousands (`1,580` / `1.234,56` / `12 500` with nbsp/thin space/apostrophe)
# or a plain number with up to 2 decimals. Regular ASCII spaces are NOT accepted as thousands
# separators so `"¥1,200 3晚"` never becomes `1,200 3`.
_AMOUNT_PAT = (
    r"(?:\d{1,3}(?:[,.\u00a0\u202f\u2009']\d{3})+(?:[.,]\d{1,2})?(?!\d)"
    r"|\d+(?:[.,]\d{1,2})?(?!\d))"
)
# Currency-anchored amounts additionally accept ASCII-space thousands (`2 390 €`, `CNY 1 200`, `75 000 руб.`):
# the adjacent currency token removes the ambiguity that makes bare spaced numbers unsafe.
_ANCHORED_AMOUNT_PAT = (
    r"(?:\d{1,3}(?:[,.\u00a0\u202f\u2009']\d{3})+(?:[.,]\d{1,2})?(?!\d)"
    r"|\d{1,3}(?: \d{3})+(?:[.,]\d{1,2})?(?!\d)"
    r"|\d+(?:[.,]\d{1,2})?(?!\d))"
)
_CUR_PAT = (
    r"(?:US\$|CA\$|HK\$|NT\$|S\$|A\$|C\$|R\$|CN¥|JP¥|¥|￥|\$|€|£|₽|₩|฿|₫|₹|Rp\.?|RM|元|人民币|円"
    r"|(?<![A-Za-z])[A-Z]{3}(?![A-Za-z]))"
)
# Tokens that conventionally FOLLOW the amount (`1580元`, `1 200 ₽`, `1.234,56 €`, `1200 CNY`).
# Prefix symbols such as `¥`/`$` are excluded so `"12/20 ¥800"` never reads as `20 ¥`.
_SUFFIX_CUR_PAT = (
    r"(?:元|人民币|円|€|₽|₫|руб\.?|р\.|Р(?![а-яА-Я])|грн\.?|Kč|zł|Ft|lei|лв\.?|kr\.?"
    r"|(?<![A-Za-z])[A-Z]{3}(?![A-Za-z]))"
)
_AMOUNT_RE = re.compile(_AMOUNT_PAT)
_CUR_THEN_AMT_RE = re.compile(_CUR_PAT + r"\s*(" + _ANCHORED_AMOUNT_PAT + r")")
_AMT_THEN_CUR_RE = re.compile(r"(" + _ANCHORED_AMOUNT_PAT + r")\s*" + _SUFFIX_CUR_PAT)
_NEGATIVE_RE = re.compile(r"^\s*(?:" + _CUR_PAT + r"\s*)?[-−]\s*\d")


def _parse_amount_token(tok: str) -> float | None:
    t = re.sub(r"[\u00a0\u202f\u2009' ]", "", tok)
    last_dot, last_comma = t.rfind("."), t.rfind(",")
    if last_dot >= 0 and last_comma >= 0:
        dec = "." if last_dot > last_comma else ","
        thou = "," if dec == "." else "."
        t = t.replace(thou, "").replace(dec, ".")
    elif last_dot >= 0 or last_comma >= 0:
        sep = "," if last_comma >= 0 else "."
        parts = t.split(sep)
        if len(parts) > 2 or len(parts[-1]) == 3:
            t = "".join(parts)  # thousands separator(s)
        else:
            t = f"{parts[0]}.{parts[1]}"  # decimal separator (1-2 digits)
    try:
        return float(t)
    except ValueError:
        return None


def _parse_amount_str(raw: str) -> float | None:
    """Parse ONE complete amount from a price string.

    Currency-anchored amounts win (`"共2晚 ¥1,580"` -> 1580, `"3 nights CNY 1200"` -> 1200).
    Without a currency anchor exactly one amount must be present, otherwise the string is
    ambiguous (dates, ranges, "2 rooms 1580") and None is returned. Negative values -> None.
    """
    s = (raw or "").strip()
    if not s or _NEGATIVE_RE.search(s):
        return None
    anchored: list[tuple[int, str]] = []
    for rx in (_CUR_THEN_AMT_RE, _AMT_THEN_CUR_RE):
        m = rx.search(s)
        if m:
            anchored.append((m.start(), m.group(1)))
    if anchored:
        anchored.sort(key=lambda x: x[0])
        return _parse_amount_token(anchored[0][1])
    tokens = [m.group(0) for m in _AMOUNT_RE.finditer(s) if not s[m.end():m.end() + 2].lstrip().startswith("%")]
    if len(tokens) != 1:
        return None
    return _parse_amount_token(tokens[0])


def _clean_currency(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    c = val.strip().upper()
    c = _CURRENCY_ALIASES.get(c, c)
    return c if re.fullmatch(r"[A-Z]{3}", c) else None


def _node_currency(obj: dict[str, Any]) -> str | None:
    for ck in ("currency", "currencyCode", "priceCurrency", "curr", "currency_code"):
        got = _clean_currency(obj.get(ck))
        if got:
            return got
    return None


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if f >= 0 else None
    if isinstance(val, str):
        got = _parse_amount_str(val)
        return got if (got is not None and got >= 0) else None
    if isinstance(val, dict):
        for k in ("amount", "value", "price", "displayPrice", "totalPrice", "roundedAmount"):
            if k in val:
                got = _num(val[k])
                if got is not None:
                    return got
    return None


def _first_price(obj: dict[str, Any], keys: tuple[str, ...], *, allow_zero: bool = False) -> tuple[float | None, str | None, str | None]:
    """Return `(amount, key, currency_from_price_object)` for the first usable key (no `or` chaining, so 0 is handled)."""
    for k in keys:
        if k not in obj:
            continue
        raw = obj.get(k)
        val = _num(raw)
        if val is None or (val <= 0 and not allow_zero):
            continue
        return val, k, (_node_currency(raw) if isinstance(raw, dict) else None)
    return None, None, None


def _safe_int(val: Any, default: int | None = None, *, minimum: int | None = None) -> int | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        out = int(float(val)) if isinstance(val, (int, float, str)) else default
    except (TypeError, ValueError):
        return default
    if out is None:
        return default
    if minimum is not None and out < minimum:
        return default
    return out


def _count_stops(val: Any) -> int | None:
    """Stops may arrive as int, numeric string, a list of stop airports, or junk."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (list, tuple)):
        return len(val)
    if isinstance(val, (int, float)):
        return int(val) if val >= 0 else None
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _calc_nights(check_in: str | None, check_out: str | None) -> int:
    if not check_in or not check_out:
        return 1
    try:
        return max(1, (date.fromisoformat(check_out[:10]) - date.fromisoformat(check_in[:10])).days)
    except ValueError:
        return 1


# ---------------------------------------------------------------------------
# Tax evidence from free text
# ---------------------------------------------------------------------------
_TAX_EXCL_RE = re.compile(
    r"(?:不含税|税前|税费另付|另付税|excl(?:\.|uding|udes)?\s*(?:of\s*)?tax|\+\s*tax|before\s*tax|taxes?\s*(?:not\s*included|extra))",
    re.IGNORECASE,
)
_TAX_INCL_RE = re.compile(
    r"(?:含税|已含税|税费已含|incl(?:\.|uding|udes)?\s*(?:all\s*)?tax|tax(?:es)?\s*(?:and\s*fees\s*)?included|all[-\s]?in)",
    re.IGNORECASE,
)


def _text_tax_flag(obj: dict[str, Any]) -> bool | None:
    blob = " ".join(
        str(obj.get(k) or "")
        for k in ("priceType", "priceScope", "unit", "rateUnit", "priceDesc", "taxText", "taxDesc", "priceNote", "taxInfo")
    )
    if not blob.strip():
        return None
    if _TAX_EXCL_RE.search(blob):
        return False
    if _TAX_INCL_RE.search(blob):
        return True
    return None


# ---------------------------------------------------------------------------
# Hotel identity matching (filters list-page payloads with many hotels)
# ---------------------------------------------------------------------------
_HOTEL_NAME_KEYS = (
    "hotelName",
    "hotelNameEn",
    "hotelEnName",
    "hotelNameCn",
    "hotelCnName",
    "propertyName",
    "hotel_name",
    "property_name",
)
_HOTEL_ID_KEYS = ("hotelId", "hotelID", "hotel_id", "hotelid", "masterHotelId", "propertyId", "property_id")
_HOTEL_ID_URL_RES = (
    re.compile(r"(?:hotel_?id|propertyid|masterhotelid)=(\d{3,})", re.IGNORECASE),
    re.compile(r"hotel-detail-(\d{3,})", re.IGNORECASE),
    re.compile(r"ctrip\.com/hotels?/(\d{3,})\.html", re.IGNORECASE),
)
_GENERIC_LATIN = {
    "hotel", "hotels", "resort", "resorts", "spa", "the", "and", "room", "rooms", "suite", "suites",
    "king", "queen", "twin", "double", "single", "deluxe", "superior", "standard", "bed", "beds",
    "view", "with", "breakfast",
}
_CJK_GENERIC = ("度假酒店", "度假村", "大酒店", "酒店", "饭店", "宾馆", "旅馆", "民宿", "客栈", "大床房", "双床房", "标准间", "标间", "套房", "含早")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def _name_features(text: str, strip_terms: list[str]) -> tuple[set[str], set[str]]:
    """Return `(latin_tokens, cjk_bigrams)` after stripping city/room/generic words."""
    low = (text or "").lower()
    for term in strip_terms:
        if term:
            low = low.replace(term, " ")
    for g in _CJK_GENERIC:
        low = low.replace(g, " ")
    latin = {t for t in re.findall(r"[a-z0-9]+", low) if len(t) >= 3 and t not in _GENERIC_LATIN}
    cjk: set[str] = set()
    for run in _CJK_RUN_RE.findall(low):
        if len(run) == 1:
            cjk.add(run)
        else:
            cjk.update(run[i : i + 2] for i in range(len(run) - 1))
    return latin, cjk


def _hotel_match_score(
    watch_feats: tuple[set[str], set[str]],
    hotel_name: str,
    strip_terms: list[str],
) -> float | None:
    """None = not comparable (different scripts / no features); 0.0 = mismatch; >0 = match strength."""
    h_lat, h_cjk = _name_features(hotel_name, strip_terms)
    w_lat, w_cjk = watch_feats
    w_set: set[str] = set()
    h_set: set[str] = set()
    if w_lat and h_lat:
        w_set |= w_lat
        h_set |= h_lat
    if w_cjk and h_cjk:
        w_set |= w_cjk
        h_set |= h_cjk
    if not w_set or not h_set:
        return None
    inter = len(w_set & h_set)
    c_watch = inter / len(w_set)
    c_hotel = inter / len(h_set)
    if c_watch < 0.6:
        return 0.0
    return round((c_watch + c_hotel) / 2, 4)


def _watch_hotel_ids(watch: PriceWatch) -> set[str]:
    extra = watch.extra_params or {}
    ids: set[str] = set()
    raw_id = extra.get("hotel_id")
    if isinstance(raw_id, (int, str)) and str(raw_id).strip():
        ids.add(str(raw_id).strip())
    urls: list[str] = [u for u in (watch.target_url, watch.last_platform_url, watch.lowest_platform_url) if isinstance(u, str)]
    canon = extra.get("canonical_urls")
    if isinstance(canon, dict):
        urls.extend(v for v in canon.values() if isinstance(v, str))
    for s in extra.get("sources") or []:
        if isinstance(s, dict) and isinstance(s.get("url"), str):
            urls.append(s["url"])
    for u in urls:
        for rx in _HOTEL_ID_URL_RES:
            m = rx.search(u)
            if m:
                ids.add(m.group(1))
    return ids


def _hotel_strip_terms(watch: PriceWatch) -> list[str]:
    terms: list[str] = []
    for src in (watch.city_or_route or "", watch.room_or_cabin or ""):
        for part in re.split(r"[\s,，/|·\-—–()（）]+", src.lower()):
            if len(part.strip()) >= 2:
                terms.append(part.strip())
    room_kw = str((watch.extra_params or {}).get("room_keyword") or "").lower()
    for part in re.split(r"[|/,，、]+", room_kw):
        if len(part.strip()) >= 2:
            terms.append(part.strip())
    # Longest first so "tokyo bay" is removed before "tokyo"
    return sorted(set(terms), key=len, reverse=True)


# ---------------------------------------------------------------------------
# Hotels
# ---------------------------------------------------------------------------
_TOTAL_KEYS = (
    "totalPriceWithTax",
    "totalTaxIncludedPrice",
    "allInTotalPrice",
    "finalPrice",
    "totalPrice",
    "displayTotalPrice",
    "orderTotalPrice",
    "total_price",
)
_TAX_EXPLICIT_TOTAL_KEYS = {"totalPriceWithTax", "totalTaxIncludedPrice", "allInTotalPrice"}
_BASE_KEYS = ("basePrice", "roomPrice", "netPrice", "preTaxPrice", "priceBeforeTax", "base_price", "price")
_TAX_KEYS = ("taxAndFees", "taxPrice", "taxesAndCharges", "tax", "fees", "tax_and_fees")
_NIGHTS_KEYS = ("nights", "nightCount", "stayNights", "numberOfNights", "los", "night_count")
_ROOMISH_TOKENS = ("room", "suite", "king", "twin", "double", "deluxe", "villa", "studio", "房", "套房", "大床", "双床", "标间")


def _extract_hotel_offers_recursive(
    payload: Any,
    *,
    default_curr: str,
    expected_nights: int,
) -> list[dict[str, Any]]:
    """Walk Trip.com / Ctrip / Booking / Agoda / Schema.org JSON payloads for room-rate offers.

    Inherits room name, currency, and hotel identity (name/id) from ancestor nodes.
    """
    offers: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, float, str]] = set()

    def _walk(obj: Any, ctx: dict[str, Any], depth: int = 0) -> None:
        if depth > 12 or len(offers) >= 120:
            return
        if isinstance(obj, list):
            # Lists do not consume an extra depth level (deep OTA payloads nest list->dict->list often)
            for item in obj[:150]:
                _walk(item, ctx, depth)
            return
        if not isinstance(obj, dict):
            return

        node_ctx = dict(ctx)
        node_curr = _node_currency(obj)
        if node_curr:
            node_ctx["currency"] = node_curr

        # Hotel identity
        has_hotel_id_key = False
        for ik in _HOTEL_ID_KEYS:
            iv = obj.get(ik)
            if isinstance(iv, (int, str)) and not isinstance(iv, bool) and str(iv).strip():
                node_ctx["hotel_id"] = str(iv).strip()
                has_hotel_id_key = True
                break
        hotel_name_found = False
        for nk in _HOTEL_NAME_KEYS:
            nv = obj.get(nk)
            if isinstance(nv, str) and nv.strip():
                node_ctx["hotel_name"] = nv.strip()[:120]
                hotel_name_found = True
                break
        if not hotel_name_found and has_hotel_id_key:
            nv = obj.get("name")
            if isinstance(nv, str) and nv.strip():
                node_ctx["hotel_name"] = nv.strip()[:120]
        is_hotel_node = has_hotel_id_key or hotel_name_found

        # Room name (never take the hotel-level `name`/`title` as a room name)
        room_name = str(ctx.get("room_name") or "")
        room_keys: tuple[str, ...] = ("roomName", "saleRoomName", "baseRoomName", "roomTypeName", "room_name", "ratePlanName")
        if not is_hotel_node:
            room_keys = room_keys[:4] + ("name", "title") + room_keys[4:]
        for rk in room_keys:
            v = obj.get(rk)
            if isinstance(v, str) and 3 <= len(v.strip()) <= 120:
                if any(tok in v.lower() for tok in _ROOMISH_TOKENS):
                    room_name = v.strip()
                    break
                if not room_name:
                    room_name = v.strip()
        node_ctx["room_name"] = room_name

        total_p, total_key, total_curr = _first_price(obj, _TOTAL_KEYS)
        base_p, _base_key, base_curr = _first_price(obj, _BASE_KEYS)
        tax_p, _tax_key, _ = _first_price(obj, _TAX_KEYS, allow_zero=True)
        excluded_p, _, _ = _first_price(obj, ("excludedCharges", "excluded_charges", "payAtPropertyFees"))
        curr = total_curr or base_curr or node_ctx.get("currency") or default_curr

        price_from_total_key = total_p is not None
        if total_p is None and base_p is not None and tax_p is not None:
            total_p = round(base_p + tax_p, 2)
        elif total_p is not None and base_p is not None and tax_p is None and total_p >= base_p:
            tax_p = round(total_p - base_p, 2)
        elif total_p is None and base_p is not None:
            total_p = base_p  # bare price, tax status unknown

        # Booking-style "excluded charges" are NOT part of the displayed price -> add them in
        if total_p is not None and excluded_p is not None and excluded_p > 0 and total_key not in _TAX_EXPLICIT_TOTAL_KEYS:
            total_p = round(total_p + excluded_p, 2)
            tax_p = round((tax_p or 0.0) + excluded_p, 2)

        unit_blob = " ".join(
            str(obj.get(k) or "") for k in ("priceType", "priceScope", "unit", "rateUnit", "priceDesc", "taxText")
        ).lower()
        is_per_night = any(tok in unit_blob for tok in ("per_night", "per night", "nightly", "每晚", "均价"))

        if total_p is not None and total_p >= 20 and room_name:
            json_nights = None
            for nk in _NIGHTS_KEYS:
                jn = _safe_int(obj.get(nk), None, minimum=1)
                if jn is not None and jn <= 90:
                    json_nights = jn
                    break

            n_for_calc = json_nights or expected_nights
            if is_per_night:
                final_total = round(total_p * n_for_calc, 2)
                final_base = round(base_p * n_for_calc, 2) if base_p is not None else None
                final_tax = round(tax_p * n_for_calc, 2) if tax_p is not None else None
                basis = "per_night_x_nights" if n_for_calc > 1 else "single_night"
                nights_out: int | None = n_for_calc
            else:
                final_total = round(total_p, 2)
                final_base = base_p
                final_tax = tax_p
                if json_nights is not None:
                    basis, nights_out = "json_nights_field", json_nights
                elif price_from_total_key:
                    basis, nights_out = "explicit_total_field", expected_nights
                elif expected_nights == 1:
                    basis, nights_out = "single_night", 1
                else:
                    basis, nights_out = "unknown", None

            text_tax = _text_tax_flag(obj)
            if text_tax is False:
                tax_included: bool | None = False
            elif (
                total_key in _TAX_EXPLICIT_TOTAL_KEYS
                or tax_p is not None
                or text_tax is True
            ):
                tax_included = True
            else:
                tax_included = None

            # Breakfast & cancellation extraction
            bf_val: bool | None = None
            for bfk in ("hasBreakfast", "breakfastIncluded", "isBreakfastIncluded", "breakfast", "mealPlan"):
                if bfk in obj and obj[bfk] is not None:
                    raw_bf = obj[bfk]
                    if isinstance(raw_bf, bool):
                        bf_val = raw_bf
                    elif isinstance(raw_bf, (int, float)):
                        bf_val = raw_bf > 0
                    elif isinstance(raw_bf, str):
                        if _row_has_breakfast(raw_bf):
                            bf_val = True
                        elif any(x in raw_bf.lower() for x in ("no breakfast", "none", "room only", "不含", "无早")):
                            bf_val = False
                    if bf_val is not None:
                        break

            fc_val: bool | None = None
            for fck in ("freeCancellation", "isFreeCancel", "freeCancel", "refundable", "cancelPolicy", "cancellationPolicy"):
                if fck in obj and obj[fck] is not None:
                    raw_fc = obj[fck]
                    if isinstance(raw_fc, bool):
                        fc_val = raw_fc
                    elif isinstance(raw_fc, str):
                        if _row_has_free_cancellation(raw_fc):
                            fc_val = True
                        elif any(x in raw_fc.lower() for x in ("non-refund", "nonrefund", "不可退", "不可取消")):
                            fc_val = False
                    if fc_val is not None:
                        break

            text_blob = json.dumps(
                {k: v for k, v in obj.items() if isinstance(v, (str, int, float, bool))},
                ensure_ascii=False,
            )
            if bf_val is None and _row_has_breakfast(text_blob):
                bf_val = True
            if fc_val is None and _row_has_free_cancellation(text_blob):
                fc_val = True

            hotel_name = node_ctx.get("hotel_name")
            hotel_id = node_ctx.get("hotel_id")
            dedup_key = (str(hotel_id or hotel_name or "").lower(), room_name.lower(), final_total, curr)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                nights_label = f"{nights_out}晚" if nights_out else "晚数未知"
                offers.append(
                    {
                        "room_name": room_name[:120],
                        "hotel_name": hotel_name,
                        "hotel_id": hotel_id,
                        "price": final_total,
                        "base_price": round(final_base, 2) if final_base is not None and final_base > 0 else None,
                        "tax_and_fees": round(final_tax, 2) if final_tax is not None and final_tax >= 0 else None,
                        "currency": curr,
                        "currency_source": "payload" if (total_curr or base_curr or node_ctx.get("currency")) else "watch_default",
                        "nights": nights_out,
                        "json_nights": json_nights,
                        "price_basis": basis,
                        "is_full_stay_total": True if basis != "unknown" else None,
                        "tax_included": tax_included,
                        "has_breakfast": bf_val,
                        "free_cancellation": fc_val,
                        "tax_text": (
                            f"JSON实测含税总价（房费 {final_base:,.0f} + 税费 {final_tax:,.0f}）"
                            if (final_base is not None and final_tax is not None and tax_included)
                            else ("JSON实测含税总价" if tax_included else "JSON报价（含税口径未确认）")
                        ),
                        "evidence_snippet": f"[network_json] {room_name} · {nights_label} · {curr} {final_total:,.2f}",
                    }
                )

        # Recurse into nested dicts/lists
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk(v, node_ctx, depth + 1)

    _walk(payload, {"currency": None, "room_name": "", "hotel_name": None, "hotel_id": None})
    return offers


def _apply_hotel_identity_filter(
    offers: list[dict[str, Any]],
    watch: PriceWatch,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Drop offers belonging to other hotels. Returns `(kept, excluded_hotel_names)`."""
    watch_ids = _watch_hotel_ids(watch)
    strip_terms = _hotel_strip_terms(watch)
    watch_feats = _name_features(watch.name or "", strip_terms)
    distinct = {
        (o.get("hotel_id") or "") + "|" + (o.get("hotel_name") or "").lower()
        for o in offers
        if o.get("hotel_id") or o.get("hotel_name")
    }
    multi_hotel = len(distinct) >= 2

    kept: list[dict[str, Any]] = []
    excluded: list[str] = []
    for off in offers:
        h_id, h_name = off.get("hotel_id"), off.get("hotel_name")
        if not h_id and not h_name:
            off["hotel_match"] = "no_hotel_context"
            kept.append(off)
            continue
        if watch_ids and h_id:
            if h_id in watch_ids:
                off["hotel_match"] = "hotel_id"
                off["_hotel_score"] = 2.0
                kept.append(off)
            else:
                excluded.append(h_name or f"hotelId={h_id}")
            continue
        score = _hotel_match_score(watch_feats, h_name or "", strip_terms) if h_name else None
        if score is None:
            if multi_hotel:
                excluded.append(h_name or f"hotelId={h_id}")
            else:
                off["hotel_match"] = "unverified_single_hotel"
                kept.append(off)
        elif score <= 0:
            excluded.append(h_name or f"hotelId={h_id}")
        else:
            off["hotel_match"] = "name"
            off["_hotel_score"] = score
            kept.append(off)

    # When several hotels matched by name (e.g. "Hilton Tokyo" vs "DoubleTree by Hilton Tokyo"), keep the best one
    scored = [o for o in kept if "_hotel_score" in o]
    if scored:
        best = max(o["_hotel_score"] for o in scored)
        for o in scored:
            if o["_hotel_score"] < best - 1e-9:
                excluded.append(o.get("hotel_name") or "")
        kept = [o for o in kept if "_hotel_score" not in o or o["_hotel_score"] >= best - 1e-9]
    for o in kept:
        o.pop("_hotel_score", None)
    return kept, excluded


def _resolve_hotel_basis_with_history(off: dict[str, Any], watch: PriceWatch, expected_nights: int) -> None:
    """For offers whose full-stay basis is unknown, use the watch's own price history (same currency)
    to accept prices consistent with a full-stay total. Suspected per-night prices are flagged, never
    auto-multiplied (that could mask a genuine big drop)."""
    if off.get("price_basis") != "unknown" or expected_nights <= 1:
        return
    ref = None
    for cand in (watch.last_price, watch.baseline_price):
        if isinstance(cand, (int, float)) and cand > 0:
            ref = float(cand)
            break
    if ref is None or off.get("currency") != (watch.currency or "CNY").upper():
        return
    price = float(off["price"])
    per_night_ref = ref / expected_nights
    if abs(price - ref) / ref <= 0.30:
        off["price_basis"] = "inferred_total_vs_history"
        off["nights"] = expected_nights
        off["is_full_stay_total"] = True
        off["evidence_snippet"] = off["evidence_snippet"].replace("晚数未知", f"{expected_nights}晚(按历史价推断)")
    elif abs(price - per_night_ref) / per_night_ref <= 0.30:
        off["price_basis"] = "suspected_per_night"
        off["suggested_full_stay_total"] = round(price * expected_nights, 2)


def _confirmation_reasons(off: dict[str, Any], *, category: str, expected_nights: int) -> list[str]:
    reasons: list[str] = []
    if off.get("tax_included") is False:
        reasons.append("tax_excluded")
    elif off.get("tax_included") is not True:
        reasons.append("tax_unknown")
    if category == "hotel":
        if off.get("price_basis") == "suspected_per_night":
            reasons.append("suspected_per_night")
        elif off.get("is_full_stay_total") is not True:
            reasons.append("full_stay_total_unknown")
        if off.get("nights") is not None and int(off["nights"]) != expected_nights:
            reasons.append("nights_mismatch")
    elif category == "flight":
        if off.get("is_full_stay_total") is not True:
            reasons.append("pax_total_unverified")
    return reasons


# ---------------------------------------------------------------------------
# Flights
# ---------------------------------------------------------------------------
def _wanted_flight_no(watch: PriceWatch) -> str:
    found = _find_flight_nos(f"{watch.name or ''} {watch.room_or_cabin or ''}")
    return found[0] if found else ""


def _extract_flight_offers_recursive(
    payload: Any,
    *,
    watch: PriceWatch,
    default_curr: str,
) -> list[dict[str, Any]]:
    """Extract structured flight quotes from passive OTA XHR JSON (reusing MiniTrip's strict
    flight XHR parser first, then falling back to a recursive flight-offer scanner with flight# matching).
    """
    extra = watch.extra_params or {}
    adults = _safe_int(extra.get("adults"), 1, minimum=1) or 1
    children = _safe_int(extra.get("children"), 0, minimum=0) or 0
    infants = _safe_int(extra.get("infants"), 0, minimum=0) or 0
    pax_total = adults + children + infants
    wanted_flight_no = _wanted_flight_no(watch)
    max_stops = _safe_int(extra.get("max_stops"), None, minimum=0)

    candidates: list[dict[str, Any]] = []
    # 1. Try existing strict Trip/Ctrip flight XHR parser (handles multi-segment itineraries & pax alignment)
    try:
        from app.providers.google_flights import GoogleFlightsProvider, _parse_structured_flight_xhr

        origin, dest = GoogleFlightsProvider()._parse_route(watch)
        wrapped = payload if isinstance(payload, list) else [payload]
        parsed_res = _parse_structured_flight_xhr(
            wrapped,
            watch,
            origin,
            dest,
            platform=watch.last_platform or "OTA JSON",
            platform_code=watch.last_platform_code or "trip",
            source_url=watch.last_platform_url or watch.target_url or "",
        )
        if parsed_res is not None and parsed_res.price is not None and parsed_res.price > 0:
            note = parsed_res.note or ""
            if not wanted_flight_no or wanted_flight_no in _find_flight_nos(note):
                unverified = (parsed_res.raw_meta or {}).get("unverified_filters") or []
                pax_ok = not any("多人总价口径" in str(u) for u in unverified)
                candidates.append(
                    {
                        "room_name": (note or watch.name or "")[:120],
                        "flight_no": wanted_flight_no or None,
                        "price": round(float(parsed_res.price), 2),
                        "base_price": None,
                        "tax_and_fees": None,
                        "currency": (parsed_res.currency or default_curr).upper(),
                        "nights": None,
                        "pax": pax_total,
                        "price_basis": "strict_xhr_parser" if pax_ok else "per_person_unverified",
                        "is_full_stay_total": True if pax_ok else None,
                        "tax_included": True,
                        "has_breakfast": None,
                        "free_cancellation": None,
                        "tax_text": "XHR JSON 含税全包价",
                        "evidence_snippet": f"[network_json] {note or watch.name} · {parsed_res.currency} {parsed_res.price:,.2f}",
                    }
                )
    except Exception:
        pass

    # 2. Universal recursive flight offer scanner (exact flight number filtering, inherited currency)
    seen: set[tuple[str, float, str]] = set()

    def _walk_flt(obj: Any, inherited_curr: str | None, depth: int = 0) -> None:
        if depth > 10 or len(candidates) >= 30:
            return
        if isinstance(obj, list):
            for it in obj[:150]:
                _walk_flt(it, inherited_curr, depth)
            return
        if not isinstance(obj, dict):
            return

        node_curr = _node_currency(obj) or inherited_curr

        raw_fn = str(obj.get("flightNo") or obj.get("flightNumber") or obj.get("flight_number") or "").strip().upper()
        carrier = str(obj.get("airlineCode") or obj.get("carrierCode") or obj.get("marketAirlineCode") or "").strip().upper()
        if raw_fn and raw_fn.isdigit() and carrier:
            raw_fn = f"{carrier}{raw_fn}"
        clean_fn = _normalize_flight_no(raw_fn) if raw_fn else ""

        grand_p, grand_key, grand_curr = _first_price(obj, ("grandTotal", "totalPriceAllPassengers", "orderTotalPrice", "totalForAllPassengers"))
        unit_p, unit_key, unit_curr = _first_price(obj, ("totalPrice", "allInPrice", "price"))
        base_p, _, base_curr = _first_price(obj, ("basePrice", "adultPrice", "fare", "ticketPrice"))
        tax_p, _, _ = _first_price(obj, ("tax", "taxPrice", "taxes", "fuelAndTax", "taxAndFees"), allow_zero=True)
        curr = grand_curr or unit_curr or base_curr or node_curr or default_curr

        per_person = unit_p
        if per_person is None and base_p is not None and tax_p is not None:
            per_person = round(base_p + tax_p, 2)
        elif per_person is not None and base_p is not None and tax_p is None and per_person >= base_p:
            tax_p = round(per_person - base_p, 2)

        stops_v = _count_stops(obj.get("stops") if obj.get("stops") is not None else obj.get("transferCount"))
        has_price = grand_p is not None or per_person is not None
        if clean_fn and has_price:
            if wanted_flight_no and wanted_flight_no != clean_fn:
                pass
            elif max_stops is not None and stops_v is not None and stops_v > max_stops:
                pass
            else:
                obj_pax = _safe_int(
                    next((obj.get(k) for k in ("passengerCount", "paxCount", "travelerCount") if obj.get(k) is not None), None),
                    None,
                    minimum=1,
                )
                out_base: float | None = base_p
                out_tax: float | None = tax_p
                per_person_price: float | None = None
                if grand_p is not None:
                    total_p = grand_p
                    basis = "all_pax_total_field"
                    pax_ok = True
                    if pax_total > 1:
                        out_base, out_tax = None, None  # per-person components cannot be checked against all-pax total
                elif pax_total == 1:
                    total_p = float(per_person)  # type: ignore[arg-type]
                    basis, pax_ok = "single_pax", True
                elif obj_pax == pax_total and unit_key == "totalPrice":
                    total_p = float(per_person)  # type: ignore[arg-type]
                    basis, pax_ok = "all_pax_total_field", True
                else:
                    per_person_price = float(per_person)  # type: ignore[arg-type]
                    if children == 0 and infants == 0:
                        total_p = round(per_person_price * adults, 2)
                        basis = f"estimated_per_person_x{adults}"
                    else:
                        total_p = per_person_price
                        basis = "per_person_unverified"
                    pax_ok = False
                    out_base, out_tax = None, None

                text_tax = _text_tax_flag(obj)
                if text_tax is False:
                    tax_included: bool | None = False
                elif tax_p is not None or grand_key is not None or unit_key == "allInPrice" or text_tax is True:
                    tax_included = True
                else:
                    tax_included = None

                if total_p >= 50:
                    airline_name = str(obj.get("airlineName") or obj.get("marketAirlineName") or carrier or "").strip()
                    cabin = str(obj.get("cabin") or obj.get("cabinClass") or "").strip()
                    label = " ".join(x for x in (airline_name, clean_fn, cabin) if x).strip()
                    key = (clean_fn, round(total_p, 2), curr)
                    if key not in seen:
                        seen.add(key)
                        cand: dict[str, Any] = {
                            "room_name": label[:120],
                            "flight_no": clean_fn,
                            "price": round(total_p, 2),
                            "base_price": round(out_base, 2) if out_base is not None and out_base > 0 else None,
                            "tax_and_fees": round(out_tax, 2) if out_tax is not None and out_tax >= 0 else None,
                            "currency": curr,
                            "nights": None,
                            "pax": pax_total,
                            "price_basis": basis,
                            "is_full_stay_total": True if pax_ok else None,
                            "tax_included": tax_included,
                            "has_breakfast": None,
                            "free_cancellation": None,
                            "tax_text": (
                                f"JSON含税总价（票面 {out_base:,.0f} + 税费 {out_tax:,.0f}）"
                                if (out_base is not None and out_tax is not None and tax_included)
                                else ("JSON含税总价" if tax_included else "JSON报价（含税口径未确认）")
                            ),
                            "evidence_snippet": f"[network_json] {label} · {pax_total}人 · {curr} {total_p:,.2f}",
                        }
                        if per_person_price is not None:
                            cand["per_person_price"] = round(per_person_price, 2)
                        if stops_v is not None:
                            cand["stops"] = stops_v
                        candidates.append(cand)

        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk_flt(v, node_curr, depth + 1)

    _walk_flt(payload, None)
    return candidates


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def extract_quotes_from_ota_json(
    payload: str | dict[str, Any] | list[Any],
    watch: PriceWatch,
    *,
    platform_code: str = "",
) -> dict[str, Any]:
    """Deterministically parse candidate quotes matching a PriceWatch from passive OTA XHR JSON.

    `best_quote` is only set when the top candidate has evidence for every field that the
    `record_verified_quote` guards rely on; otherwise `status='needs_confirmation'` and each
    candidate carries `needs_confirmation` reasons.
    """
    if isinstance(payload, str):
        raw_str = payload.strip()
        if not raw_str:
            raise ValueError("payload 不能为空")
        try:
            data = json.loads(raw_str)
        except json.JSONDecodeError as exc:
            raise ValueError(f"payload 不是合法 JSON：{exc}") from exc
    elif isinstance(payload, (dict, list)):
        data = payload
    else:
        raise ValueError("payload 必须为 JSON 字符串、对象或数组")

    extra = watch.extra_params or {}
    default_curr = (watch.currency or "CNY").upper()
    expected_nights = _calc_nights(watch.check_in, watch.check_out)
    p_code = (platform_code or watch.last_platform_code or "").strip().lower()
    excluded_hotels: list[str] = []

    if watch.category == "flight":
        matched = _extract_flight_offers_recursive(data, watch=watch, default_curr=default_curr)
        total_scanned = len(matched)
    else:
        all_offers = _extract_hotel_offers_recursive(
            data,
            default_curr=default_curr,
            expected_nights=expected_nights,
        )
        total_scanned = len(all_offers)
        identity_ok, excluded_hotels = _apply_hotel_identity_filter(all_offers, watch)

        want_bf = _parse_bool_opt(extra.get("breakfast"))
        want_fc = _parse_bool_opt(extra.get("free_cancellation"))
        room_kw = str(extra.get("room_keyword") or "").strip()

        matched = []
        for off in identity_ok:
            if want_bf is True and off.get("has_breakfast") is not True:
                continue
            if want_bf is False and off.get("has_breakfast") is True:
                continue
            if want_fc is True and off.get("free_cancellation") is not True:
                continue
            if room_kw and not _row_matches_room_keyword(off["room_name"], off["evidence_snippet"], room_kw):
                continue
            _resolve_hotel_basis_with_history(off, watch, expected_nights)
            matched.append(off)

    for off in matched:
        off["needs_confirmation"] = _confirmation_reasons(off, category=watch.category, expected_nights=expected_nights)
    # Fully evidenced quotes rank first, then by price
    matched.sort(key=lambda x: (bool(x["needs_confirmation"]), float(x["price"])))

    top = matched[:5]
    best = top[0] if (top and not top[0]["needs_confirmation"]) else None
    if best:
        status = "ok"
        next_action = (
            "Pass `best_quote` fields directly to `watch(action='record_verified_quote', ...)` with `source_type='network_json'`."
        )
    elif top:
        status = "needs_confirmation"
        next_action = (
            "Offers were found but key fields are not proven by the JSON (see each candidate's `needs_confirmation`: "
            "tax_unknown / full_stay_total_unknown / suspected_per_night / pax_total_unverified ...). Confirm the full-stay / "
            "all-passenger tax-included total on the page (or run `distill_script`), then call `record_verified_quote` manually."
        )
    else:
        status = "no_matching_offers"
        next_action = "No offer in this JSON matched all strict watch filters; inspect another XHR response or fall back to `distill_script`."

    out: dict[str, Any] = {
        "watch_id": watch.id,
        "category": watch.category,
        "platform_code": p_code,
        "status": status,
        "total_scanned_offers": total_scanned,
        "matched_count": len(matched),
        "best_quote": best,
        "candidates": top,
        "source_type": "network_json",
        "confidence": "high" if best else "low",
        "next_action": next_action,
    }
    if excluded_hotels:
        uniq = list(dict.fromkeys(h for h in excluded_hotels if h))
        out["excluded_other_hotels"] = len(excluded_hotels)
        out["other_hotels_sample"] = uniq[:3]
    return out
