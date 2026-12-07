from __future__ import annotations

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
    render_urls_in_ephemeral_browser,
    render_urls_in_persistent_browser,
    resolve_proxy_url,
)
from app.services.fx_live import get_live_rate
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


def _detect_currency_from_price_text(text: str, default_curr: str) -> str:
    upper = text.upper()
    if "円" in text or "日元" in text or "JPY" in upper or "JP¥" in upper:
        return "JPY"
    if "元" in text or "CNY" in upper or "RMB" in upper:
        return "CNY"
    if "HK$" in upper or "HKD" in upper:
        return "HKD"
    if "NT$" in upper or "TWD" in upper:
        return "TWD"
    if "S$" in upper or "SGD" in upper:
        return "SGD"
    if "US$" in upper or "USD" in upper or "$" in text:
        return "USD"
    if "€" in text or "EUR" in upper:
        return "EUR"
    if "£" in text or "GBP" in upper:
        return "GBP"
    if "₩" in text or "KRW" in upper:
        return "KRW"
    if "฿" in text or "THB" in upper:
        return "THB"
    m_iso = re.search(r"\b([A-Z]{3})\b", upper)
    if m_iso:
        return m_iso.group(1)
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
    best = min(pool, key=lambda o: o["total_price"])

    if price_mode == "per_night" and nights > 1:
        reported_price = round(best["total_price"] / nights, 2)
        mode_label = f"含税每晚均价({nights}晚拆算)"
    else:
        reported_price = round(best["total_price"], 2)
        mode_label = f"含税总价({nights}晚)" if nights > 1 else "含税总价"

    note_bits = [f"{platform} {mode_label}"]
    if best.get("room_name"):
        note_bits.append(best["room_name"])
    if best.get("has_breakfast"):
        note_bits.append("含早")
    if best.get("free_cancellation"):
        note_bits.append("免费取消")
    if (best.get("tax_added") or 0) > 0:
        note_bits.append(f"已加+{best['tax_added']:g}税费")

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

        total_price = round(base_price + tax_added, 2)
        row_text = " ".join(tr.get_text(" ", strip=True).split())
        has_bf = _row_has_breakfast(row_text)
        has_fc = _row_has_free_cancellation(row_text)

        offer = {
            "room_name": current_room_name,
            "base_price": base_price,
            "tax_added": tax_added,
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

        # Trigger on Agoda's price unit marker line ("含税单价", "每晚含税", "含税总价", "per night", "total")
        is_per_night_marker = bool(re.search(r"(?:含税单价|每晚|per\s*night)", ln, re.IGNORECASE))
        is_total_marker = bool(re.search(r"(?:含税总价|总价|total\s+for\s+\d+\s+night)", ln, re.IGNORECASE))
        if is_per_night_marker or is_total_marker:
            # Look back 1..3 lines for the actual discounted price (skipping "原价" & "已减")
            found_val: float | None = None
            found_curr = default_curr
            for back in range(1, 4):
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
                if val is not None and val >= 50:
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

                total_stay = round(found_val * nights, 2) if (is_per_night_marker and not is_total_marker) else round(found_val, 2)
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
        if val is None or val < 100:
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
    if "booking.com" in host:
        return _parse_booking_room_table(pg.html, watch, dated_url, "Playwright")
    if "agoda.com" in host:
        res = _parse_agoda_room_page(pg.html, pg.visible_text, watch, dated_url, "Playwright")
        if res is not None:
            return res
    if "trip.com" in host:
        # Strict structured parser only (never fall back to generic regex which could match "Up to CNY 80 off" promo codes!)
        return _parse_trip_hotel_page(pg.visible_text, watch, dated_url, "Playwright")

    # Trip.com / Ctrip / Official hotel pages: strip strikethrough prices first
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
            pn = per_night.get("extracted_lowest") or per_night.get("extracted_before_taxes_fees")
            if isinstance(pn, (int, float)) and pn > 0:
                return round(float(pn) * nights, 2)
            tot_pre = total_rate.get("extracted_before_taxes_fees")
            if isinstance(tot_pre, (int, float)) and tot_pre > 0:
                return float(tot_pre)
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
            for prop in data.get("properties") or []:
                val = _extract_serpapi_price(prop)
                if val is not None:
                    link = str(prop.get("link") or watch.target_url or "")
                    plat_name, code = _infer_platform_from_url(link)
                    entry = (val, plat_name if plat_name != "官网" else "Google Hotels", code, link, str(prop.get("name") or ""))
                    all_offers.append(entry)
                    matched_offers.append(entry)
                    break

        if not all_offers:
            raise NoMatchingInventoryError(f"Google Hotels 未找到「{query}」在所选日期的可用房型报价")

        if has_strict_filters and not matched_offers:
            filter_desc = _describe_hotel_filters(extra) or "指定筛选条件"
            raise NoMatchingInventoryError(
                f"Google Hotels 有房但无符合筛选条件（{filter_desc}）的报价，可能已售罄。"
            )

        pool = sorted(matched_offers if matched_offers else all_offers, key=lambda o: o[0])
        lowest_val, win_plat, win_code, win_url, _ = pool[0]
        mode_label = "含税每晚均价" if price_mode == "per_night" else (f"含税总价({nights}晚)" if nights > 1 else "含税总价")

        # Deduplicate per platform for clean multi-OTA comparison strip
        seen_plats: set[str] = set()
        platform_quotes: list[dict[str, Any]] = []
        for idx, (v, p_name, p_code, p_url, _) in enumerate(pool):
            if p_name in seen_plats:
                continue
            seen_plats.add(p_name)
            platform_quotes.append(
                {
                    "platform": p_name,
                    "platform_code": p_code,
                    "price": round(v, 2),
                    "currency": target_curr,
                    "orig_price": round(v, 2),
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

    async def _fetch_multi_ota_direct(self, watch: PriceWatch, sources: list[dict[str, str]]) -> ProviderResult:
        target_curr = (watch.currency or "CNY").upper()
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

        use_auth_override = (watch.extra_params or {}).get("use_authenticated_profile") is True
        ota_targets: list[tuple[str, str]] = []
        guest_targets: list[tuple[str, str]] = []
        for k, u in targets:
            if use_auth_override or is_authenticated_ota_url(u):
                ota_targets.append((k, u))
            else:
                guest_targets.append((k, u))

        rendered: dict[str, RenderedPage] = {}
        if ota_targets:
            rendered.update(await render_urls_in_persistent_browser(ota_targets, wait_ms=3000))
        if guest_targets:
            rendered.update(await render_urls_in_ephemeral_browser(guest_targets, wait_ms=3000))

        ok_quotes: list[dict[str, Any]] = []
        non_ok_quotes: list[dict[str, Any]] = []
        best_result_by_key: dict[str, ProviderResult] = {}

        for key, info in meta_by_key.items():
            pg = rendered.get(key)
            plat_name = info["platform"]
            plat_code = info["platform_code"]
            dated_url = info["dated_url"]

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
                        "note": f"{plat_name} 触发风控/验证（可先登录会话或手动打开）",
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
                        "note": f"需登录 {plat_name} 查看房型价（可让 Agent 打开浏览器登录一次）",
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
                        "note": "页面未识别出可用房型价格",
                        "is_lowest": False,
                    }
                )
                continue

            # Normalize to watch.currency via daily live FX for fair cross-platform comparison
            orig_price = float(res.price)
            orig_curr = (res.currency or target_curr).upper()
            norm_price = orig_price
            if orig_curr != target_curr:
                rate, _, _ = get_live_rate(orig_curr, target_curr)
                if rate is None or rate <= 0:
                    non_ok_quotes.append(
                        {
                            "platform": plat_name,
                            "platform_code": plat_code,
                            "price": None,
                            "currency": target_curr,
                            "url": dated_url,
                            "status": "error",
                            "note": f"暂缺 {orig_curr}→{target_curr} 汇率，已跳过假换算",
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

        ok_quotes.sort(key=lambda q: float(q["price"]))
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
        if not sources:
            raise ValueError(
                "请由 Agent 绑定多平台酒店链接（如 Booking + Agoda + Trip.com），或在 .env 配置 SERPAPI_API_KEY 启用 Google Hotels 全平台比价。"
            )
        return await self._fetch_multi_ota_direct(watch, sources)
