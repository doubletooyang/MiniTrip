"""Pure OTA URL compiler, platform normalizer, and strict filter matchers.

Zero network calls, zero headless scrapers, zero HTML parsing libraries.
Used by MiniTrip's Browser-Only Agent verification engine (`scheduler.py`,
`ota_json_extractor.py`, `mcp_server.py`) to:
  1. Compile pre-dated, pre-filtered deep links for Ctrip, Trip.com, Booking,
     Agoda, Fliggy, and Google Flights (including native `tfs` protobuf URLs).
  2. Unambiguously map URLs & platform names to canonical `(display_name, code)`
     identities (correctly distinguishing `ctrip.com` from `trip.com`, and
     recognizing `google.com/travel/flights` / `google.com/travel/hotels`).
  3. Provide deterministic breakfast, free-cancellation, and room-keyword
     matchers shared by `record_verified_quote` and `ota_json_extractor`.
  4. Generate 1-click official 24/7 price-tracking URLs (e.g. Google Flights
     Track Prices) as zero-cost backup when the user's computer is offline.
"""

from __future__ import annotations

import base64
import re
from datetime import date
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

from app.models import PriceWatch


PLATFORM_DISPLAY_NAMES: dict[str, str] = {
    "ctrip": "携程",
    "trip": "Trip.com",
    "booking": "Booking",
    "agoda": "Agoda",
    "fliggy": "飞猪",
    "qunar": "去哪儿",
    "tongcheng": "同程",
    "meituan": "美团",
    "expedia": "Expedia",
    "hotels": "Hotels.com",
    "skyscanner": "Skyscanner",
    "klook": "Klook",
    "google_flights": "Google Flights",
    "google_hotels": "Google Hotels",
    "train_12306": "12306",
    "airline_official": "航司官网",
    "hotel_official": "酒店官网",
    "official": "官方渠道",
}

_PLATFORM_ALIAS_MAP: dict[str, str] = {
    "ctrip": "ctrip",
    "ctrip.com": "ctrip",
    "携程": "ctrip",
    "携程旅行": "ctrip",
    "trip": "trip",
    "trip.com": "trip",
    "booking": "booking",
    "booking.com": "booking",
    "缤客": "booking",
    "agoda": "agoda",
    "agoda.com": "agoda",
    "安可达": "agoda",
    "fliggy": "fliggy",
    "alitrip": "fliggy",
    "飞猪": "fliggy",
    "qunar": "qunar",
    "去哪儿": "qunar",
    "tongcheng": "tongcheng",
    "ly.com": "tongcheng",
    "同程": "tongcheng",
    "meituan": "meituan",
    "美团": "meituan",
    "expedia": "expedia",
    "hotels": "hotels",
    "hotels.com": "hotels",
    "skyscanner": "skyscanner",
    "天巡": "skyscanner",
    "klook": "klook",
    "客路": "klook",
    "google_flights": "google_flights",
    "google flights": "google_flights",
    "googleflights": "google_flights",
    "google_hotels": "google_hotels",
    "google hotels": "google_hotels",
    "googlehotels": "google_hotels",
    "12306": "train_12306",
    "train_12306": "train_12306",
    "airline_official": "airline_official",
    "航司官网": "airline_official",
    "hotel_official": "hotel_official",
    "酒店官网": "hotel_official",
    "official": "official",
    "官网": "official",
    "官方渠道": "official",
}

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
_FREE_CANCEL_POS_RE = re.compile(r"(?:免费取消|可免费取消|free\s+cancellation)", re.IGNORECASE)
_FREE_CANCEL_NEG_RE = re.compile(r"(?:不可退款|不可取消|不退不改|non[-\s]?refundable)", re.IGNORECASE)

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


# ---------------------------------------------------------------------------
# Basic option & filter helpers
# ---------------------------------------------------------------------------

def calc_nights(check_in: str | None, check_out: str | None) -> int:
    if not check_in or not check_out:
        return 1
    try:
        return max(1, (date.fromisoformat(check_out[:10]) - date.fromisoformat(check_in[:10])).days)
    except ValueError:
        return 1


def parse_int_opt(val: Any, default: int, minimum: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return max(minimum, int(val))
    except (TypeError, ValueError):
        return default


def parse_bool_opt(val: Any) -> bool | None:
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


def _parse_code_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        items = re.split(r"[,，\s/|]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        return []
    out: list[str] = []
    for item in items:
        code = item.strip().upper()
        if code and code not in out:
            out.append(code)
    return out


def _resolve_max_stops(extra: dict[str, Any]) -> int | None:
    raw = extra.get("max_stops")
    if raw is None or raw == "":
        if parse_bool_opt(extra.get("nonstop")) is True or parse_bool_opt(extra.get("direct_only")) is True:
            return 0
        return None
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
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


def row_has_breakfast(row_text: str) -> bool:
    if _BREAKFAST_POS_RE.search(row_text):
        return True
    if _BREAKFAST_NEG_RE.search(row_text):
        return False
    return False


def row_has_free_cancellation(row_text: str) -> bool:
    if _FREE_CANCEL_NEG_RE.search(row_text) and not _FREE_CANCEL_POS_RE.search(row_text):
        return False
    return bool(_FREE_CANCEL_POS_RE.search(row_text))


def row_matches_room_keyword(room_name: str, row_text: str, keyword: str) -> bool:
    haystack = f"{room_name} {row_text}".lower()
    tokens = [t.strip().lower() for t in re.split(r"[|,，/]+", keyword) if t.strip()]
    if not tokens:
        return True
    return any(tok in haystack for tok in tokens)


# ---------------------------------------------------------------------------
# Platform identity inference & normalization (fixes ctrip vs trip & Google Flights!)
# ---------------------------------------------------------------------------

def infer_platform_from_url(url: str) -> tuple[str, str]:
    """Infer `(display_name, platform_code)` strictly from hostname + path.
    Checks `ctrip.com` BEFORE `trip.com` so `flights.ctrip.com` is never misclassified as `trip`.
    """
    raw = (url or "").strip()
    if not raw:
        return "官方渠道", "official"
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()

    if host == "ctrip.com" or host.endswith(".ctrip.com"):
        return "携程", "ctrip"
    if host == "trip.com" or host.endswith(".trip.com"):
        return "Trip.com", "trip"
    if host == "booking.com" or host.endswith(".booking.com"):
        return "Booking", "booking"
    if host == "agoda.com" or host.endswith(".agoda.com"):
        return "Agoda", "agoda"
    if "google." in host and "/travel/flights" in path:
        return "Google Flights", "google_flights"
    if "google." in host and "/travel/hotels" in path:
        return "Google Hotels", "google_hotels"
    if "fliggy" in host or "alitrip" in host:
        return "飞猪", "fliggy"
    if host == "qunar.com" or host.endswith(".qunar.com"):
        return "去哪儿", "qunar"
    if host == "ly.com" or host.endswith(".ly.com"):
        return "同程", "tongcheng"
    if host == "meituan.com" or host.endswith(".meituan.com"):
        return "美团", "meituan"
    if host == "expedia.com" or host.endswith(".expedia.com"):
        return "Expedia", "expedia"
    if host == "hotels.com" or host.endswith(".hotels.com"):
        return "Hotels.com", "hotels"
    if "skyscanner" in host:
        return "Skyscanner", "skyscanner"
    if host == "klook.com" or host.endswith(".klook.com"):
        return "Klook", "klook"
    if host == "12306.cn" or host.endswith(".12306.cn"):
        return "12306", "train_12306"
    return "官方渠道", "official"


def normalize_platform_identity(
    platform: str = "",
    platform_code: str = "",
    url: str = "",
) -> tuple[str, str]:
    """Resolve canonical `(display_name, platform_code)` from explicit inputs + URL.
    Explicit `platform_code` or recognized `platform` alias takes precedence over generic URL fallback,
    while URL inference breaks ties cleanly.
    """
    raw_code = (platform_code or "").strip().lower()
    raw_plat = (platform or "").strip()
    inferred_name, inferred_code = infer_platform_from_url(url)

    code = _PLATFORM_ALIAS_MAP.get(raw_code, raw_code) if raw_code else ""
    if not code and raw_plat:
        code = _PLATFORM_ALIAS_MAP.get(raw_plat.lower(), "")
    if not code:
        code = inferred_code

    if raw_plat and raw_plat != "会员核验":
        # Prefer canonical Chinese/English display label when raw_plat is just a bare code ("ctrip" -> "携程")
        if raw_plat.lower() in _PLATFORM_ALIAS_MAP and code in PLATFORM_DISPLAY_NAMES:
            display = PLATFORM_DISPLAY_NAMES[code]
        else:
            display = raw_plat
    elif code in PLATFORM_DISPLAY_NAMES:
        display = PLATFORM_DISPLAY_NAMES[code]
    else:
        display = raw_plat or inferred_name
    return display, code or "official"


def is_canonical_detail_url(url: str, platform_code: str) -> bool:
    low = (url or "").lower()
    if not low.startswith(("http://", "https://")):
        return False
    if platform_code == "booking":
        return "/hotel/" in low
    if platform_code == "ctrip":
        return "hotelid=" in low or "/hotels/detail" in low or "/online/list/" in low
    if platform_code == "trip":
        return "hotel-detail" in low or "hotelid=" in low or "midpolicyid=" in low
    if platform_code == "google_flights":
        return "/travel/flights/booking" in low or "tfs=" in low
    if platform_code == "agoda":
        return "/hotel/" in low or (".html" in low and "/search" not in low)
    return "/search" not in low and "/list" not in low


# ---------------------------------------------------------------------------
# Hotel deep-link compilation & date/occupancy injection
# ---------------------------------------------------------------------------

def _set_qsl(pairs: list[tuple[str, str]], key: str, value: str, overwrite: bool = True) -> bool:
    exists = any(k == key for k, _ in pairs)
    if exists and not overwrite:
        return False
    new_pairs = [(k, v) for k, v in pairs if k != key]
    new_pairs.append((key, value))
    changed = new_pairs != pairs
    pairs[:] = new_pairs
    return changed


def inject_hotel_dates_into_url(url: str, watch: PriceWatch) -> str:
    """Inject check-in, check-out, occupancy, and currency query parameters into
    Booking.com, Agoda, Trip.com, and Ctrip hotel URLs.
    """
    if not url:
        return url

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    extra = watch.extra_params or {}
    adults_explicit = "adults" in extra and extra.get("adults") is not None
    rooms_explicit = "rooms" in extra and extra.get("rooms") is not None
    children = parse_int_opt(extra.get("children"), 0, minimum=0)
    children_ages = _parse_children_ages(extra, children)
    adults = parse_int_opt(extra.get("adults"), 2, minimum=1)
    rooms = parse_int_opt(extra.get("rooms"), 1, minimum=1)
    curr = (watch.currency or "CNY").upper()

    changed = False
    if host == "booking.com" or host.endswith(".booking.com"):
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
    elif host == "agoda.com" or host.endswith(".agoda.com"):
        if watch.check_in:
            changed |= _set_qsl(pairs, "checkIn", watch.check_in, overwrite=True)
        if watch.check_in and watch.check_out:
            changed |= _set_qsl(pairs, "los", str(calc_nights(watch.check_in, watch.check_out)), overwrite=True)
        changed |= _set_qsl(pairs, "adults", str(adults), overwrite=adults_explicit)
        changed |= _set_qsl(pairs, "rooms", str(rooms), overwrite=rooms_explicit)
        if children > 0:
            changed |= _set_qsl(pairs, "children", str(children), overwrite=True)
            changed |= _set_qsl(pairs, "childages", ",".join(str(a) for a in children_ages), overwrite=True)
        changed |= _set_qsl(pairs, "currency", curr, overwrite=True)
    elif host == "ctrip.com" or host.endswith(".ctrip.com"):
        if watch.check_in:
            changed |= _set_qsl(pairs, "checkin", watch.check_in, overwrite=True)
        if watch.check_out:
            changed |= _set_qsl(pairs, "checkout", watch.check_out, overwrite=True)
        changed |= _set_qsl(pairs, "adult", str(adults), overwrite=adults_explicit)
        changed |= _set_qsl(pairs, "crn", str(rooms), overwrite=rooms_explicit)
        if children > 0:
            changed |= _set_qsl(pairs, "children", str(children), overwrite=True)
    elif host == "trip.com" or host.endswith(".trip.com"):
        if watch.check_in:
            changed |= _set_qsl(pairs, "checkIn", watch.check_in, overwrite=True)
        if watch.check_out:
            changed |= _set_qsl(pairs, "checkOut", watch.check_out, overwrite=True)
        changed |= _set_qsl(pairs, "adult", str(adults), overwrite=adults_explicit)
        changed |= _set_qsl(pairs, "crn", str(rooms), overwrite=rooms_explicit)
        if children > 0:
            changed |= _set_qsl(pairs, "children", str(children), overwrite=True)
        changed |= _set_qsl(pairs, "curr", curr, overwrite=True)

    if not changed:
        return url
    return urlunparse(parsed._replace(query=urlencode(pairs, doseq=True)))


def collect_hotel_sources(watch: PriceWatch) -> list[dict[str, str]]:
    """Collect deduplicated `{platform, platform_code, url}` entries from `extra_params.sources` + `target_url`."""
    extra = watch.extra_params or {}
    raw_sources = extra.get("sources") or []
    collected: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _add(url: str, plat_hint: str = "") -> None:
        u = (url or "").strip()
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        name, code = normalize_platform_identity(platform=plat_hint, url=u)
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


def build_hotel_search_deeplink(platform_code: str, watch: PriceWatch) -> str | None:
    extra = watch.extra_params or {}
    adults = max(1, parse_int_opt(extra.get("adults"), 2, minimum=1))
    rooms = max(1, parse_int_opt(extra.get("rooms"), 1, minimum=1))
    curr = (watch.currency or "CNY").upper()
    ci = (watch.check_in or "").strip()
    co = (watch.check_out or "").strip()
    nights = calc_nights(ci, co)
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


# ---------------------------------------------------------------------------
# Flight route parsing & pre-compiled deep links (Google Flights tfs / Trip / Ctrip)
# ---------------------------------------------------------------------------

def parse_flight_route(watch: PriceWatch) -> tuple[str, str]:
    extra = watch.extra_params or {}
    if extra.get("origin") and extra.get("destination"):
        return str(extra["origin"]).strip().upper(), str(extra["destination"]).strip().upper()
    sources = [s.upper() for s in (watch.city_or_route, watch.name) if s]
    for src in sources:
        for m in _ROUTE_SEP_RE.finditer(src):
            o, d = m.group(1), m.group(2)
            if o != d and o not in _ROUTE_TOKEN_STOPLIST and d not in _ROUTE_TOKEN_STOPLIST:
                return o, d
    for src in sources:
        codes = [
            c for c in re.findall(r"(?<![A-Z0-9])([A-Z]{3})(?![A-Z0-9])", src) if c not in _ROUTE_TOKEN_STOPLIST
        ]
        if len(codes) >= 2:
            return codes[0], codes[1]
    raise ValueError("请在路线或参数中提供 3 位机场 IATA 代码（例如 SVO -> PVG）")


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


def _pb_field_varint(field_num: int, val: int) -> bytes:
    return _encode_pb_varint((field_num << 3) | 0) + _encode_pb_varint(val)


def _pb_field_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_pb_varint((field_num << 3) | 2) + _encode_pb_varint(len(data)) + data


def encode_google_flights_tfs(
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
    lands directly on exact filtered results or exact flight booking options with zero form input.
    """
    def _place(iata: str) -> bytes:
        return _pb_field_varint(1, 1) + _pb_field_bytes(2, iata.upper().encode("ascii"))

    def _leg(dep: str, arr: str, dt: str, include_selected: bool = False) -> bytes:
        buf = bytearray()
        if dt:
            buf.extend(_pb_field_bytes(2, dt.encode("ascii")))
        if include_selected and airline_code and flight_number_digits:
            sel = (
                _pb_field_bytes(1, dep.upper().encode("ascii"))
                + _pb_field_bytes(2, dt.encode("ascii"))
                + _pb_field_bytes(3, arr.upper().encode("ascii"))
                + _pb_field_bytes(5, airline_code.upper().encode("ascii"))
                + _pb_field_bytes(6, flight_number_digits.encode("ascii"))
            )
            buf.extend(_pb_field_bytes(4, sel))
        else:
            if max_stops in (0, 1, 2):
                buf.extend(_pb_field_varint(5, int(max_stops)))
            if airline_code:
                buf.extend(_pb_field_bytes(6, airline_code.upper().encode("ascii")))
        buf.extend(_pb_field_bytes(13, _place(dep)))
        buf.extend(_pb_field_bytes(14, _place(arr)))
        return bytes(buf)

    seat_map = {"economy": 1, "premium_economy": 2, "business": 3, "first": 4}
    seat_val = seat_map.get((seat or "economy").strip().lower(), 1)
    is_rt = bool(check_out)
    select_exact = bool((not is_rt) and airline_code and flight_number_digits and (max_stops in (None, 0)))

    msg = bytearray()
    msg.extend(_pb_field_varint(1, 28))
    msg.extend(_pb_field_varint(2, 2))
    msg.extend(_pb_field_bytes(3, _leg(origin, dest, check_in, include_selected=select_exact)))
    if is_rt and check_out:
        msg.extend(_pb_field_bytes(3, _leg(dest, origin, check_out, include_selected=False)))
    for _ in range(max(1, min(9, int(adults or 1)))):
        msg.extend(_pb_field_varint(8, 1))
    msg.extend(_pb_field_varint(9, seat_val))
    msg.extend(_pb_field_varint(14, 1))
    msg.extend(_pb_field_bytes(16, _pb_field_varint(1, (1 << 64) - 1)))
    msg.extend(_pb_field_varint(19, 1 if is_rt else 2))
    return base64.urlsafe_b64encode(bytes(msg)).decode("ascii").rstrip("=")


def build_google_flights_url(
    origin: str,
    dest: str,
    check_in: str,
    check_out: str | None = None,
    watch: PriceWatch | None = None,
    *,
    force_search: bool = False,
) -> str:
    extra = (watch.extra_params or {}) if watch is not None else {}
    adults = parse_int_opt(extra.get("adults"), 1, minimum=1) if watch is not None else 1
    max_stops = _resolve_max_stops(extra) if watch is not None else None
    seat = str(extra.get("seat") or "economy").strip().lower()
    airlines = _parse_code_list(extra.get("airlines"))
    flight_digits = ""
    if watch is not None and not force_search:
        m_fn = re.search(
            r"\b([A-Z]{2})\s*(\d{2,4})\b",
            f"{watch.name or ''} {watch.room_or_cabin or ''}",
            re.IGNORECASE,
        )
        if m_fn:
            if not airlines:
                airlines = [m_fn.group(1).upper()]
            if len(airlines) == 1 and airlines[0] == m_fn.group(1).upper():
                flight_digits = m_fn.group(2)

    airline_code = airlines[0] if len(airlines) == 1 else ""
    curr = (watch.currency or "CNY").strip().upper() if watch is not None else ""

    if check_in and len(origin) == 3 and len(dest) == 3:
        tfs = encode_google_flights_tfs(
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
        endpoint = (
            "booking"
            if ((not force_search) and (not check_out) and airline_code and flight_digits and (max_stops in (None, 0)))
            else "search"
        )
        url = f"https://www.google.com/travel/flights/{endpoint}?tfs={tfs}"
        if curr:
            url += f"&curr={curr}"
        return url

    if check_out:
        url = f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{check_in}+through+{check_out}"
    else:
        url = f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{check_in}"
    if curr:
        url += f"&curr={curr}"
    return url


def build_trip_flights_url(watch: PriceWatch, origin: str, dest: str) -> str:
    extra = watch.extra_params or {}
    adults = parse_int_opt(extra.get("adults"), 1, minimum=1)
    children = parse_int_opt(extra.get("children"), 0, minimum=0)
    infants = parse_int_opt(extra.get("infants"), 0, minimum=0)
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


def build_ctrip_flights_url(watch: PriceWatch, origin: str, dest: str) -> str:
    extra = watch.extra_params or {}
    adults = parse_int_opt(extra.get("adults"), 1, minimum=1)
    children = parse_int_opt(extra.get("children"), 0, minimum=0)
    infants = parse_int_opt(extra.get("infants"), 0, minimum=0)
    if watch.check_out:
        return (
            f"https://flights.ctrip.com/online/list/round-{origin.lower()}-{dest.lower()}"
            f"?depdate={watch.check_in}_{watch.check_out}&cabin=y_s&adult={adults}&child={children}&infant={infants}"
        )
    return (
        f"https://flights.ctrip.com/online/list/oneway-{origin.lower()}-{dest.lower()}"
        f"?depdate={watch.check_in}&cabin=y_s&adult={adults}&child={children}&infant={infants}"
    )


def build_official_alert_urls(watch: PriceWatch) -> list[dict[str, str]]:
    """Return 1-click official 24/7 price-tracking pages (free backup while user's computer is offline)."""
    out: list[dict[str, str]] = []
    if watch.category == "flight":
        try:
            origin, dest = parse_flight_route(watch)
            out.append(
                {
                    "platform": "Google Flights",
                    "label": "Google Flights 官方 24×7 邮件降价提醒（打开页面开启 Track prices）",
                    "url": build_google_flights_url(
                        origin,
                        dest,
                        watch.check_in or "",
                        watch.check_out,
                        watch=watch,
                        force_search=True,
                    ),
                }
            )
            out.append(
                {
                    "platform": "携程",
                    "label": "携程直达航班页（可在携程 App 开启低价提醒）",
                    "url": build_ctrip_flights_url(watch, origin, dest),
                }
            )
        except Exception:
            pass
    elif watch.category == "hotel":
        ctrip_u = build_hotel_search_deeplink("ctrip", watch)
        if ctrip_u:
            out.append(
                {
                    "platform": "携程",
                    "label": "携程酒店搜索页",
                    "url": ctrip_u,
                }
            )
    return out
