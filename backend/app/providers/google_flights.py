from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import date
from typing import Any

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
from app.services.fx_live import get_live_rate

logger = logging.getLogger(__name__)

_MONTH_ABBR = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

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
    m = re.match(r"^\s*(\d{1,2})(?::\d{2})?\s*[-~到至]\s*(\d{1,2})(?::\d{2})?\s*$", str(raw))
    if not m:
        return None
    h1 = max(0, min(22, int(m.group(1))))
    h2 = max(1, min(23, int(m.group(2))))
    if h2 <= h1:
        return None
    return h1, h2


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


def _parse_trip_money(line: str, default_curr: str) -> tuple[float | None, str]:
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
        "¥": default_curr,
        "￥": default_curr,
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
    """
    extra = watch.extra_params or {}
    default_curr = (watch.currency or "CNY").upper()
    include_airlines = _parse_code_list(extra.get("airlines"))
    exclude_airlines = _parse_code_list(extra.get("airlines_exclude"))
    max_stops = _resolve_max_stops(extra)

    lines = [ln.strip() for ln in (visible_text or "").splitlines() if ln.strip()]

    # 1. Extract airline sidebar lowest quotes ("Cathay Pacific (19)" -> "CNY 2,877")
    airline_offers: list[tuple[float, str, str]] = []
    for idx in range(len(lines) - 1):
        m_air = re.match(r"^(.+?)\s*\(\d+\)$", lines[idx])
        if m_air:
            airline_name = m_air.group(1).strip()
            val, curr = _parse_trip_money(lines[idx + 1], default_curr)
            if val is not None:
                airline_offers.append((val, curr, airline_name))

    # 2. Extract exact selected-date fare from date strip ("Mar 18–Mar 22" -> "CNY 2,569")
    date_strip_offer: tuple[float, str] | None = None
    dep_lbl = _trip_date_label(watch.check_in or "")
    ret_lbl = _trip_date_label(watch.check_out) if watch.check_out else ""
    for idx in range(len(lines) - 1):
        ln = lines[idx]
        if dep_lbl and dep_lbl in ln and (not ret_lbl or ret_lbl in ln):
            val, curr = _parse_trip_money(lines[idx + 1], default_curr)
            if val is not None:
                date_strip_offer = (val, curr)
                break

    chosen_price: float | None = None
    chosen_curr = default_curr
    chosen_airline = ""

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
            best_air = min(filtered, key=lambda x: x[0])
            chosen_price, chosen_curr, chosen_airline = best_air
    else:
        if date_strip_offer is not None:
            chosen_price, chosen_curr = date_strip_offer
            if airline_offers:
                best_air = min(airline_offers, key=lambda x: x[0])
                if abs(best_air[0] - chosen_price) / max(chosen_price, 1) < 0.08:
                    chosen_airline = best_air[2]
        elif airline_offers:
            best_air = min(airline_offers, key=lambda x: x[0])
            chosen_price, chosen_curr, chosen_airline = best_air

    if chosen_price is None:
        return None

    route_str = f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}"
    note_parts = [route_str, "含税总价"]
    if max_stops == 0:
        note_parts.append("直飞")
    if chosen_airline:
        note_parts.append(chosen_airline)
    note_parts.extend(_build_flight_filter_tags(extra))

    return ProviderResult(
        price=round(chosen_price, 2),
        currency=chosen_curr,
        source_platform="Trip.com",
        platform_code="trip",
        source_url=trip_url,
        typical_low=watch.typical_low,
        typical_high=watch.typical_high,
        note=" · ".join(note_parts),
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
        codes = re.findall(r"\b([A-Z]{3})\b", (watch.city_or_route or watch.name).upper())
        if len(codes) >= 2:
            return codes[0], codes[1]
        raise ValueError("请在路线或参数中提供 3 位机场 IATA 代码（例如 PVG -> NRT）")

    def _build_google_flights_url(self, origin: str, dest: str, check_in: str, check_out: str | None) -> str:
        if check_out:
            return f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{check_in}+through+{check_out}"
        return f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{check_in}"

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

    async def _fetch_via_trip_flights(self, watch: PriceWatch, origin: str, dest: str) -> ProviderResult:
        trip_url = self._build_trip_flights_url(watch, origin, dest)
        pages = await render_urls_in_persistent_browser([("trip_flight", trip_url)], wait_ms=4800)
        pg = pages["trip_flight"]
        if pg.verification_required:
            raise VerificationRequiredError(pg.error or "Trip.com 触发验证提示")
        if pg.error:
            raise RuntimeError(pg.error)
        res = _parse_trip_flight_page(pg.visible_text, watch, origin, dest, trip_url)
        if res is None:
            raise RuntimeError(f"Trip.com 暂未解析出 {origin}→{dest} ({watch.check_in}) 的可用航班报价")
        return res

    async def _fetch_via_ctrip_flights(self, watch: PriceWatch, origin: str, dest: str) -> ProviderResult:
        ctrip_url = self._build_ctrip_flights_url(watch, origin, dest)
        pages = await render_urls_in_persistent_browser([("ctrip_flight", ctrip_url)], wait_ms=4000)
        pg = pages["ctrip_flight"]
        if pg.verification_required or pg.status in (403, 429, 432) or "whaleguard" in (pg.visible_text or "").lower():
            raise VerificationRequiredError(
                "携程触发风控拦截（如需监控携程，可先让 Agent 打开浏览器登录携程账号后再试）。"
            )
        if pg.error:
            raise RuntimeError(pg.error)
        nums = [
            float(m.replace(",", ""))
            for m in re.findall(r"[¥￥]\s*([0-9]{1,2},?[0-9]{3})", pg.visible_text or "")
            if float(m.replace(",", "")) >= 200
        ]
        if not nums:
            raise RuntimeError("携程页面暂未解析出可用航班价格")
        lowest = min(nums)
        return ProviderResult(
            price=round(lowest, 2),
            currency="CNY",
            source_platform="携程",
            platform_code="ctrip",
            source_url=ctrip_url,
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=f"{origin}↔{dest} · 含税参考价" if watch.check_out else f"{origin}→{dest} · 含税参考价",
        )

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

        base_host = "https://api.amadeus.com" if settings.amadeus_env == "production" else "https://test.api.amadeus.com"
        client_kwargs: dict[str, Any] = {"timeout": 25.0}
        proxy_url = resolve_proxy_url()
        if proxy_url:
            client_kwargs["proxy"] = proxy_url

        async with httpx.AsyncClient(**client_kwargs) as client:
            tok_resp = await client.post(
                f"{base_host}/v1/security/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": settings.amadeus_client_id or "",
                    "client_secret": settings.amadeus_client_secret or "",
                },
            )
            tok_resp.raise_for_status()
            access_token = tok_resp.json()["access_token"]

            params: dict[str, str | int] = {
                "originLocationCode": origin,
                "destinationLocationCode": dest,
                "departureDate": watch.check_in or "",
                "adults": adults,
                "travelClass": seat,
                "currencyCode": (watch.currency or "CNY").upper(),
                "max": 10,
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

        best = min(offers, key=lambda o: float((o.get("price") or {}).get("grandTotal", 1e12)))
        lowest = float(best["price"]["grandTotal"])
        curr = str(best["price"].get("currency") or watch.currency or "CNY").upper()
        carrier = ",".join(best.get("validatingAirlineCodes") or [])
        note_parts = [f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}", "含税总价"]
        if carrier:
            note_parts.append(f"航司 {carrier}")
        note_parts.extend(_build_flight_filter_tags(extra))
        return ProviderResult(
            price=lowest,
            currency=curr,
            source_platform="Amadeus GDS",
            platform_code="google_flights",
            source_url=self._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out),
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=" · ".join(note_parts),
        )

    def _build_fli_filters(self, watch: PriceWatch, origin: str, dest: str):
        from fli.models import (
            Airline,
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

        def _map_airlines(codes: list[str]) -> list[Any] | None:
            mapped = []
            for c in codes:
                try:
                    mapped.append(Airline[c])
                except KeyError:
                    continue
            return mapped or None

        include_airlines = _map_airlines(_parse_code_list(extra.get("airlines")))
        exclude_airlines = _map_airlines(_parse_code_list(extra.get("airlines_exclude")))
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
            if proxy_url:
                try:
                    sess = searcher.client._session()
                    sess.proxies = {"http": proxy_url, "https": proxy_url}
                except Exception:
                    pass
            return searcher.search(
                filters,
                top_n=5,
                currency=(watch.currency or "CNY").upper(),
                language="zh-CN",
            )

        try:
            results = await asyncio.to_thread(_sync_search)
        except (SearchConnectionError, SearchTimeoutError) as exc:
            raise RuntimeError(
                "当前网络暂无法直连 Google Flights（海外服务器或开启本机代理后将自动加入比价）"
            ) from exc
        except SearchHTTPError as exc:
            if getattr(exc, "status_code", None) in (403, 429):
                raise VerificationRequiredError(f"Google Flights 触发频率限制：{exc}") from exc
            raise RuntimeError(f"Google Flights 返回异常：{exc}") from exc

        if not results:
            raise NoMatchingInventoryError(
                f"Google Flights 暂未找到符合筛选条件的 {origin}→{dest} ({watch.check_in}) 可售航班"
            )

        best_item = results[0]
        outbound = best_item[0] if isinstance(best_item, tuple) else best_item
        price = float(outbound.price)
        curr = str(getattr(outbound, "currency", None) or watch.currency or "CNY").upper()
        airline = getattr(outbound, "primary_airline_name", "") or ""
        stops_count = getattr(outbound, "stops", 0)
        first_leg = outbound.legs[0] if getattr(outbound, "legs", None) else None
        flight_no = (
            f"{first_leg.airline.name}{first_leg.flight_number}"
            if first_leg and getattr(first_leg, "flight_number", None)
            else ""
        )

        stop_label = "直飞" if stops_count == 0 else f"中转{stops_count}次"
        note_bits = [
            f"{origin}↔{dest}" if watch.check_out else f"{origin}→{dest}",
            "含税总价",
            stop_label,
        ]
        if airline:
            note_bits.append(f"{airline} {flight_no}".strip())
        note_bits.extend(_build_flight_filter_tags(extra))

        return ProviderResult(
            price=round(price, 2),
            currency=curr,
            source_platform="Google Flights",
            platform_code="google_flights",
            source_url=self._build_google_flights_url(origin, dest, watch.check_in or "", watch.check_out),
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=" · ".join(note_bits),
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
        platforms = self._resolve_platforms(watch)

        async def _run_one(plat: str) -> tuple[str, ProviderResult | None, dict[str, Any]]:
            if plat == "trip":
                fallback_url = self._build_trip_flights_url(watch, origin, dest)
                p_name, p_code = "Trip.com", "trip"
                coro = self._fetch_via_trip_flights(watch, origin, dest)
            elif plat == "ctrip":
                fallback_url = self._build_ctrip_flights_url(watch, origin, dest)
                p_name, p_code = "携程", "ctrip"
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
                    rate, _, _ = get_live_rate(orig_curr, target_curr)
                    if rate is None or rate <= 0:
                        raise RuntimeError(f"暂缺 {orig_curr}→{target_curr} 汇率，已跳过假换算防误报")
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

        ok_items.sort(key=lambda pair: float(pair[1]["price"]))
        win_res, win_quote = ok_items[0]
        win_quote["is_lowest"] = True

        all_quotes = [q for _, q in ok_items] + non_ok
        compare_suffix = f" · 已比价 {len(ok_items)} 家平台" if len(ok_items) > 1 else ""

        return ProviderResult(
            price=win_quote["price"],
            currency=target_curr,
            source_platform=win_quote["platform"],
            platform_code=win_quote["platform_code"],
            source_url=win_quote["url"],
            typical_low=win_res.typical_low,
            typical_high=win_res.typical_high,
            note=f"{win_res.note}{compare_suffix}",
            raw_meta={"platform_quotes": all_quotes},
        )
