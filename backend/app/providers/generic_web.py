from __future__ import annotations

import json
import logging
import re
import regex
from bs4 import BeautifulSoup

from app.config import settings
from app.models import PriceWatch
from app.providers.base import BasePriceProvider, NoMatchingInventoryError, ProviderResult, VerificationRequiredError
from app.services.browser_session import (
    detect_verification_page,
    render_urls_in_ephemeral_browser,
    render_urls_in_persistent_browser,
    resolve_proxy_url,
)
from app.services.url_guard import (
    UnsafeUrlError,
    is_authenticated_ota_url,
    safe_http_get,
    validate_outbound_url_async,
)

logger = logging.getLogger(__name__)

VERIFICATION_MARKERS = (
    "captcha",
    "verify you are human",
    "are you a robot",
    "cf-challenge",
    "challenge-platform",
    "unusual traffic",
    "security check",
    "滑块验证",
    "人机验证",
)

# Ordered carefully: unambiguous multi-char prefixes/suffixes before bare ¥ / $
# Number capture uses lookbehind (?<![0-9,]) so "1,200円" is NEVER sliced into "200円".
_NUM = r"(?<![0-9,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{2,7})(?:\.(\d{1,2}))?"
CURRENCY_PRICE_PATTERNS: list[tuple[str, str]] = [
    (r"(?<![A-Z])(?:JPY|JP¥|JP￥)\s*" + _NUM, "JPY"),
    (_NUM + r"\s*(?:円|日元)", "JPY"),
    (r"(?<![A-Z])(?:CNY|RMB)\s*" + _NUM, "CNY"),
    (_NUM + r"\s*元", "CNY"),
    (r"(?<![A-Z])(?:HKD|HK\$)\s*" + _NUM, "HKD"),
    (r"(?<![A-Z])(?:TWD|NT\$)\s*" + _NUM, "TWD"),
    (r"(?<![A-Z])(?:AUD|AU\$|A\$)\s*" + _NUM, "AUD"),
    (r"(?<![A-Z])(?:CAD|CA\$|C\$)\s*" + _NUM, "CAD"),
    (r"(?<![A-Z])(?:NZD|NZ\$)\s*" + _NUM, "NZD"),
    (r"(?<![A-Z])(?:SGD|SG\$|S\$)\s*" + _NUM, "SGD"),
    (r"(?<![A-Z])(?:USD|US\$)\s*" + _NUM, "USD"),
    (r"(?<![A-Z])(?:EUR|€)\s*" + _NUM, "EUR"),
    (r"(?<![A-Z])(?:GBP|£)\s*" + _NUM, "GBP"),
    (r"(?<![A-Z])(?:KRW|₩)\s*" + _NUM, "KRW"),
    (r"(?<![A-Z])(?:THB|฿)\s*" + _NUM, "THB"),
    (r"(?:￥|¥)\s*" + _NUM, "YEN_OR_CNY"),
    (r"\$\s*" + _NUM, "USD"),
]


def _detect_verification(html: str, status_code: int) -> bool:
    return detect_verification_page(html, status_code)


async def render_html_with_playwright(
    url: str,
    wait_ms: int = 2500,
    *,
    use_persistent_profile: bool | None = None,
) -> tuple[str, str]:
    """Render a JS-driven webpage via headless Chromium and immediately close the browser.
    - Trusted OTA domains (or explicit opt-in `use_persistent_profile=True`) reuse MiniTrip's
      persistent profile (`data/browser_profile/`).
    - Arbitrary non-OTA URLs default to a clean, cookie-free ephemeral context so OTA cookies
      are never exposed to third-party pages.
    - Always enforces SSRF URL validation before launching Playwright.
    """
    validated_url = await validate_outbound_url_async(url, has_proxy=bool(resolve_proxy_url()))
    use_persistent = (
        is_authenticated_ota_url(validated_url)
        if use_persistent_profile is None
        else bool(use_persistent_profile)
    )
    if use_persistent:
        pages = await render_urls_in_persistent_browser([("target", validated_url)], wait_ms=wait_ms)
    else:
        pages = await render_urls_in_ephemeral_browser([("target", validated_url)], wait_ms=wait_ms)
    pg = pages["target"]
    if pg.verification_required:
        raise VerificationRequiredError(
            pg.error
            or "目标站点返回人机验证提示，MiniTrip 遵循合规原则不绕过验证，已暂停并通知你人工查看。"
        )
    if pg.error:
        raise RuntimeError(pg.error)
    return pg.html, pg.visible_text


def _is_sold_out_jsonld_offer(offer: dict) -> bool:
    avail = str(offer.get("availability") or "").strip().lower()
    if not avail:
        return False
    return any(tok in avail for tok in ("outofstock", "soldout", "discontinued", "out_of_stock", "sold_out"))


# Schema.org node types that genuinely carry a sellable price (preferred over e.g. Organization/WebPage/BreadcrumbList).
_JSONLD_PRICED_TYPES = {
    "product", "individualproduct", "productmodel", "offer", "aggregateoffer", "hotel", "hotelroom", "room",
    "lodgingbusiness", "resort", "motel", "hostel", "bedandbreakfast", "vacationrental", "event", "touristtrip",
    "trip", "touristattraction", "flight", "traintrip", "bustrip", "service", "ticket",
}
_JSONLD_OFFER_TYPES = {"offer", "aggregateoffer"}


def _jsonld_types(node: dict) -> set[str]:
    raw = node.get("@type")
    items = raw if isinstance(raw, list) else [raw]
    # "http://schema.org/Product" / "schema:Product" -> "product"
    return {re.split(r"[/:#]", str(t))[-1].strip().lower() for t in items if t}


def _jsonld_offer_price(offer: dict) -> float | None:
    raw_price = offer.get("price")
    if raw_price in (None, ""):
        raw_price = offer.get("lowPrice")
    if raw_price in (None, "") and isinstance(offer.get("priceSpecification"), dict):
        raw_price = offer["priceSpecification"].get("price")
    if raw_price in (None, "") or isinstance(raw_price, bool):
        return None
    try:
        val = float(str(raw_price).replace(",", "").strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _jsonld_node_offers(node: dict) -> list[tuple[dict, str | None]]:
    """Collect `(offer_dict, inherited_currency)` from a node's `offers` (dict / list / AggregateOffer.offers),
    plus the node itself when it is an Offer/AggregateOffer carrying a price.
    """
    out: list[tuple[dict, str | None]] = []
    offers_raw = node.get("offers")
    if isinstance(offers_raw, list):
        out.extend((x, None) for x in offers_raw if isinstance(x, dict))
    elif isinstance(offers_raw, dict):
        parent_currency = str(offers_raw.get("priceCurrency") or "") or None
        if isinstance(offers_raw.get("offers"), list):
            out.extend((x, parent_currency) for x in offers_raw["offers"] if isinstance(x, dict))
        out.append((offers_raw, parent_currency))
    if _jsonld_types(node) & _JSONLD_OFFER_TYPES and _jsonld_offer_price(node) is not None:
        out.append((node, None))
    return out


def _collect_jsonld_nodes(soup: BeautifulSoup) -> list[dict]:
    nodes: list[dict] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for obj in data if isinstance(data, list) else [data]:
            if not isinstance(obj, dict):
                continue
            nodes.append(obj)
            if isinstance(obj.get("@graph"), list):
                nodes.extend(x for x in obj["@graph"] if isinstance(x, dict))
    return nodes


def _price_range_amount(price_range: str) -> tuple[float | None, str | None]:
    """Parse `priceRange` ONLY when it carries a real currency amount ("¥1,000-¥3,000" / "JPY 5000");
    symbolic tiers like "$$$" or bare digits never yield a price.
    """
    amounts = _currency_amounts(price_range, _SNIPPET_CURRENCY_PATTERNS)
    if not amounts:
        return None, None
    _, _, val, curr, _ = min(amounts, key=lambda a: (a[0], a[1]))
    return val, (None if curr == "YEN_OR_CNY" else curr)


def _extract_jsonld_offer(soup: BeautifulSoup) -> tuple[float | None, str | None, bool]:
    """Return `(price, currency, all_sold_out)` from JSON-LD / OpenGraph metadata.
    Price-bearing schema types (Product/Offer/Hotel/Event/TouristTrip...) win over arbitrary nodes; the lowest
    InStock/unspecified offer is chosen. `all_sold_out=True` when priced offers exist but every one is sold out.
    """
    nodes = _collect_jsonld_nodes(soup)
    preferred = [n for n in nodes if _jsonld_types(n) & _JSONLD_PRICED_TYPES]
    others = [n for n in nodes if not (_jsonld_types(n) & _JSONLD_PRICED_TYPES)]
    for group in (preferred, others):
        valid: list[tuple[float, str | None]] = []
        sold_out_seen = False
        for node in group:
            for offer, parent_currency in _jsonld_node_offers(node):
                val = _jsonld_offer_price(offer)
                if _is_sold_out_jsonld_offer(offer):
                    sold_out_seen = True
                    continue
                if val is not None:
                    valid.append((val, str(offer.get("priceCurrency") or parent_currency or "") or None))
        if valid:
            best_val, best_curr = min(valid, key=lambda x: x[0])
            return best_val, best_curr, False
        if sold_out_seen:
            return None, None, True
        for node in group:
            if isinstance(node.get("priceRange"), str):
                pr_val, pr_curr = _price_range_amount(node["priceRange"])
                if pr_val is not None:
                    return pr_val, pr_curr, False

    meta_price = (
        soup.find("meta", attrs={"property": "product:price:amount"})
        or soup.find("meta", attrs={"itemprop": "price"})
    )
    if meta_price and meta_price.get("content"):
        try:
            val = float(str(meta_price["content"]).replace(",", ""))
            if val > 0:
                meta_curr = (
                    soup.find("meta", attrs={"property": "product:price:currency"})
                    or soup.find("meta", attrs={"itemprop": "priceCurrency"})
                )
                return val, (str(meta_curr["content"]) if meta_curr and meta_curr.get("content") else None), False
        except ValueError:
            pass
    return None, None, False


def _extract_jsonld_price(soup: BeautifulSoup) -> tuple[float | None, str | None]:
    """Backward-compatible wrapper: `(price, currency)` (sold-out collapses to `(None, None)`)."""
    price, curr, _ = _extract_jsonld_offer(soup)
    return price, curr


def _infer_platform_from_url(url: str) -> tuple[str, str]:
    low = (url or "").lower()
    if "booking.com" in low:
        return "Booking", "booking"
    if "trip.com" in low:
        return "Trip.com", "trip"
    if "agoda.com" in low:
        return "Agoda", "agoda"
    if "ctrip.com" in low:
        return "携程", "ctrip"
    if "fliggy" in low:
        return "飞猪", "fliggy"
    if "klook.com" in low:
        return "Klook", "klook"
    if "12306.cn" in low:
        return "12306", "train_12306"
    return "官网", "official"


def _resolve_yen_or_cny(url: str, text: str, watch_currency: str | None) -> str:
    low_url = (url or "").lower()
    if ".jp" in low_url or "円" in text or "jpy" in text.lower() or "tokyo" in low_url or "shibuya" in low_url or "keisei" in low_url:
        return "JPY"
    if watch_currency and watch_currency.upper() in ("JPY", "CNY"):
        return watch_currency.upper()
    return "CNY"


MAX_USER_REGEX_LEN = 200
MAX_REGEX_SCAN_CHARS = 200_000
USER_REGEX_TIMEOUT_SECONDS = 1.0


def _safe_user_regex_search(pattern: str, text: str, *, timeout_seconds: float = USER_REGEX_TIMEOUT_SECONDS):
    """Execute user-provided `regex:<pattern>` with strict length bounds and native hard timeout
    via the `regex` engine so catastrophic backtracking (ReDoS) can never hang the worker.
    """
    if not pattern:
        raise ValueError("自定义正则表达式不能为空")
    if len(pattern) > MAX_USER_REGEX_LEN:
        raise ValueError(f"自定义正则表达式过长（超过 {MAX_USER_REGEX_LEN} 字符限制）")
    try:
        return regex.search(pattern, text[:MAX_REGEX_SCAN_CHARS], timeout=timeout_seconds)
    except TimeoutError as exc:
        raise ValueError(
            f"自定义正则表达式匹配超时（>{timeout_seconds}s，疑似 ReDoS 回溯），已安全中止。"
        ) from exc
    except regex.error as exc:
        raise ValueError(f"自定义正则表达式语法错误：{exc}") from exc


_SNIPPET_NUM = r"(?<![0-9,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,7})(?:\.(\d{1,2}))?"
_SNIPPET_CURRENCY_PATTERNS: list[tuple[str, str]] = [
    (p.replace(_NUM, _SNIPPET_NUM), c) for p, c in CURRENCY_PRICE_PATTERNS
]


def _detect_currency_from_snippet(snippet: str, url: str, fallback_currency: str | None) -> str:
    """Detect real currency present in a CSS/regex matched text snippet (including single-digit `$5`/`€8`)
    before falling back to watch.currency.
    """
    if snippet:
        for pattern, detected_curr in _SNIPPET_CURRENCY_PATTERNS:
            if re.search(pattern, snippet):
                if detected_curr == "YEN_OR_CNY":
                    return _resolve_yen_or_cny(url, snippet, fallback_currency)
                return detected_curr
    return (fallback_currency or "CNY").upper()


def _snippet_currency(code: str | None, snippet: str, watch: PriceWatch) -> str:
    """Currency of the chosen snippet amount, falling back to scanning the snippet / watch currency."""
    if code == "YEN_OR_CNY":
        return _resolve_yen_or_cny(watch.target_url or "", snippet, watch.currency)
    if code:
        return code
    return _detect_currency_from_snippet(snippet, watch.target_url or "", watch.currency)


# Context words marking an amount as NOT the live selling price (crossed-out/original/reward/discount amounts).
_SKIP_BEFORE_RE = re.compile(
    r"(?:\bwas|\bregular(?:\s+price)?|\blist\s+price|\boriginal(?:\s+price)?|\bsave|\bearn|\breward[s]?|"
    r"原价|市场价|划线价|门市价|参考价|立省|立减|省|返现|积分|抵扣)\s*[:：]?\s*$",
    re.IGNORECASE,
)
_SKIP_AFTER_RE = re.compile(
    r"^\s*(?:off\b|points?\b|pts\b|积分|(?:返现|优惠券|抵用)(?!\s*(?:[¥￥$€£₽₩฿]|CNY|RMB|USD|EUR|GBP|JPY|HKD|\d)))",
    re.IGNORECASE,
)
_BARE_AMOUNT_RE = re.compile(r"(?<![0-9.,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,7})(?:\.(\d{1,2}))?(?![0-9])")


def _currency_amounts(
    text: str, patterns: list[tuple[str, str]] | None = None
) -> list[tuple[int, int, float, str, bool]]:
    """All currency-anchored amounts in `text` as `(pattern_priority, position, value, currency, skipped)`;
    `skipped=True` when adjacent context marks it as an original/strike-through/reward/discount amount.
    """
    out: list[tuple[int, int, float, str, bool]] = []
    for priority, (pattern, curr) in enumerate(patterns or CURRENCY_PRICE_PATTERNS):
        for m in re.finditer(pattern, text or ""):
            whole, frac = m.group(1), m.group(2)
            try:
                val = float(whole.replace(",", "") + (f".{frac}" if frac else ""))
            except (TypeError, ValueError):
                continue
            before = text[max(0, m.start() - 16) : m.start()]
            after = text[m.end() : m.end() + 12]
            skipped = bool(_SKIP_BEFORE_RE.search(before) or _SKIP_AFTER_RE.search(after))
            out.append((priority, m.start(), val, curr, skipped))
    return out


def _parse_price_snippet(snippet: str) -> tuple[float | None, str | None]:
    """Currency-anchored amount from a small snippet ("2 nights ¥1,200" -> (1200, "YEN_OR_CNY")); a bare
    number is accepted only when it is the ONLY number in the snippet ("1,200" -> (1200, None),
    "2 nights 1200" -> (None, None)).
    """
    anchored = [a for a in _currency_amounts(snippet, _SNIPPET_CURRENCY_PATTERNS) if a[2] > 0]
    live = [a for a in anchored if not a[4]]
    if live:
        best = min(live, key=lambda a: (a[1], a[0]))
        return best[2], best[3]
    if anchored:
        return None, None
    bare = _BARE_AMOUNT_RE.findall(snippet or "")
    if len(bare) != 1:
        return None, None
    whole, frac = bare[0]
    val = float(whole.replace(",", "") + (f".{frac}" if frac else ""))
    return (val if val > 0 else None), None


def _extract_price_from_document(
    html: str,
    visible_text: str | None,
    watch: PriceWatch,
    plat_name: str,
    plat_code: str,
    source_tag: str,
) -> ProviderResult | None:
    raw_soup = BeautifulSoup(html, "html.parser")
    # Extract JSON-LD before decomposing `<script>` tags
    j_price, j_curr, j_sold_out = _extract_jsonld_offer(raw_soup)

    # ALWAYS derive visible text from `clean_soup` after stripping `<script>`, `<style>`, `<noscript>`,
    # `<template>`, and strikethrough tags (`<del>`, `<s>`, `<strike>`) — even on the Playwright path —
    # so hidden JS configs and crossed-out retail prices are NEVER misread as the live selling price!
    clean_soup = BeautifulSoup(html, "html.parser")
    for tag in clean_soup(["script", "style", "noscript", "template", "del", "s", "strike"]):
        tag.decompose()
    clean_text = clean_soup.get_text(" ", strip=True)
    text = clean_text if clean_text else (visible_text or "")

    # 1. Explicit CSS selector or regex hint (`regex:<pattern>`)
    # When explicitly configured, NEVER silently fall through to page-wide JSON-LD / `nums[0]` on miss!
    if watch.selector_hint:
        hint = watch.selector_hint.strip()
        if hint.startswith("regex:"):
            pattern = hint[len("regex:") :].strip()
            m = _safe_user_regex_search(pattern, text) or _safe_user_regex_search(pattern, html)
            if m:
                raw_capture = m.group(1 if m.groups() else 0)
                val, snip_curr = _parse_price_snippet(raw_capture)
                if val is None:
                    # Explicit user regex: keep honoring the first number of the user's own capture.
                    m_num = re.search(r"([0-9]{1,7}(?:,[0-9]{3})*(?:\.\d{1,2})?)", raw_capture)
                    val = float(m_num.group(1).replace(",", "")) if m_num else None
                    snip_curr = None
                if val is not None:
                    detected_curr = _snippet_currency(snip_curr, m.group(0), watch)
                    return ProviderResult(
                        price=val,
                        currency=detected_curr,
                        source_platform=plat_name,
                        platform_code=plat_code,
                        source_url=watch.target_url,
                        typical_low=watch.typical_low,
                        typical_high=watch.typical_high,
                        note=f"{plat_name} 正则提取报价 ({source_tag})",
                    )
            return None
        else:
            try:
                node = clean_soup.select_one(hint)
            except Exception as exc:
                raise ValueError(f"无效的 CSS 选择器（{hint}）：{exc}") from exc
            if node:
                node_text = node.get_text(" ", strip=True)
                val, snip_curr = _parse_price_snippet(node_text)
                if val is not None:
                    detected_curr = _snippet_currency(snip_curr, node_text, watch)
                    return ProviderResult(
                        price=val,
                        currency=detected_curr,
                        source_platform=plat_name,
                        platform_code=plat_code,
                        source_url=watch.target_url,
                        typical_low=watch.typical_low,
                        typical_high=watch.typical_high,
                        note=f"{plat_name} CSS 提取报价 ({source_tag})",
                    )
            return None

    # 2. Structured JSON-LD / OpenGraph offer metadata
    if j_price is not None:
        return ProviderResult(
            price=j_price,
            currency=(j_curr or watch.currency or "CNY").upper(),
            source_platform=plat_name,
            platform_code=plat_code,
            source_url=watch.target_url,
            typical_low=watch.typical_low,
            typical_high=watch.typical_high,
            note=f"{plat_name} 结构化报价 ({source_tag})",
        )
    if j_sold_out:
        # Every JSON-LD offer is OutOfStock/SoldOut: report no inventory instead of scraping a stale page price.
        raise NoMatchingInventoryError(f"{plat_name} 页面结构化数据显示全部报价已售罄/无货（{source_tag}）。")

    # 3. Visible text currency patterns (supports 円/JPY/CNY/元/USD/EUR/GBP/HKD/SGD/TWD/KRW/THB).
    # Pattern priority first, then page order; amounts next to "原价/was/save/积分/off" are skipped.
    amounts = _currency_amounts(text)
    for prio, (_pattern, detected_curr) in enumerate(CURRENCY_PRICE_PATTERNS):
        min_floor = 500 if detected_curr in ("JPY", "KRW") else 10
        nums = [a[2] for a in sorted(amounts, key=lambda a: a[1]) if a[0] == prio and not a[4] and a[2] >= min_floor]
        if nums:
            # First prominent fare on the page is typically the standard adult/base rate (avoids picking child/discount noise)
            chosen = nums[0]
            curr = (
                _resolve_yen_or_cny(watch.target_url or "", text, watch.currency)
                if detected_curr == "YEN_OR_CNY"
                else detected_curr
            )
            return ProviderResult(
                price=chosen,
                currency=curr,
                source_platform=plat_name,
                platform_code=plat_code,
                source_url=watch.target_url,
                typical_low=watch.typical_low,
                typical_high=watch.typical_high,
                note=f"{plat_name} 页面实时报价 ({source_tag})",
            )
    return None


class GenericWebPriceProvider(BasePriceProvider):
    """Universal web price extractor (HTTP fast-path + automatic Playwright headless Chromium JS fallback).
    Supports CSS selectors, regex hints, JSON-LD, OpenGraph meta tags, and international currency parsing (円/元/¥/$/€/£).
    """

    id = "generic_web"
    name = "通用网页盯价器 (HTTP + Playwright 动态渲染)"
    categories = ["hotel", "ticket", "flight", "train"]
    watch_modes = ["price"]
    recommended_interval_minutes = 360
    description = "粘贴官网门票/车票/酒店公开页链接，优先极速 HTTP 提取，遇 JS 动态页自动拉起 Playwright 无头浏览器渲染抓价。"

    async def fetch_price(self, watch: PriceWatch) -> ProviderResult:
        if not watch.target_url:
            raise ValueError("通用网页监控需要填写目标页面链接 (target_url)")

        plat_name, plat_code = _infer_platform_from_url(watch.target_url)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
        }
        proxy_url = resolve_proxy_url()
        use_auth_profile = True if (watch.extra_params or {}).get("use_authenticated_profile") is True else None

        # Stage 1: Fast SSRF-safe HTTP fetch (validates every redirect hop).
        # Compliance invariant: if a site responds with 403/429 or any verification challenge,
        # back off immediately and hand off to manual/host verification — NEVER spoof TLS
        # fingerprints or launch a headless browser to bypass anti-bot controls.
        http_failed_err: str | None = None
        effective_url = watch.target_url
        try:
            resp = await safe_http_get(
                watch.target_url,
                headers=headers,
                timeout=20.0,
                proxy_url=proxy_url,
            )
            effective_url = str(resp.url) or watch.target_url
            html = resp.text
            if _detect_verification(html, resp.status_code) or resp.status_code in (403, 429):
                raise VerificationRequiredError(
                    f"目标站点返回访问受限/验证提示（HTTP {resp.status_code}），MiniTrip 遵循合规原则不绕过反爬或伪装重试，已退避暂停并转交人工核验（verification_brief）。"
                )
            if resp.status_code >= 400:
                raise RuntimeError(f"目标网页返回 HTTP {resp.status_code}")
            extracted = _extract_price_from_document(html, None, watch, plat_name, plat_code, "HTTP")
            if extracted is not None:
                return extracted
        except (VerificationRequiredError, UnsafeUrlError, ValueError, RuntimeError):
            raise
        except Exception as exc:
            http_failed_err = str(exc)
            logger.info("HTTP fast-path did not yield price for %s (%s); trying Playwright JS render...", watch.target_url, exc)

        # Stage 2: Playwright Headless Chromium JS Render (only for HTTP < 400 SPA shells where static HTML had no price)
        try:
            rendered_html, visible_text = await render_html_with_playwright(
                effective_url,
                use_persistent_profile=use_auth_profile,
            )
            extracted = _extract_price_from_document(
                rendered_html, visible_text, watch, plat_name, plat_code, "Playwright"
            )
            if extracted is not None:
                return extracted
        except (VerificationRequiredError, UnsafeUrlError, ValueError):
            raise
        except Exception as pw_exc:
            detail = f"Playwright 渲染失败：{pw_exc}"
            if http_failed_err:
                detail = f"HTTP({http_failed_err}) 且 {detail}"
            raise RuntimeError(detail) from pw_exc

        raise RuntimeError(
            "已完成动态页面渲染，但页面未展示可直接读取的价格（例如需要选日期后才出价的酒店页，建议填入含日期的完整链接或配置 SERPAPI_API_KEY）。"
        )
