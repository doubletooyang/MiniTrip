from __future__ import annotations

import json
import logging
import re
import regex
from bs4 import BeautifulSoup

from app.config import settings
from app.models import PriceWatch
from app.providers.base import BasePriceProvider, ProviderResult, VerificationRequiredError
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
    (r"(?:JPY|JP¥)\s*" + _NUM, "JPY"),
    (_NUM + r"\s*(?:円|日元)", "JPY"),
    (r"(?:CNY|RMB)\s*" + _NUM, "CNY"),
    (_NUM + r"\s*元", "CNY"),
    (r"(?:HKD|HK\$)\s*" + _NUM, "HKD"),
    (r"(?:TWD|NT\$)\s*" + _NUM, "TWD"),
    (r"(?:SGD|S\$)\s*" + _NUM, "SGD"),
    (r"(?:USD|US\$)\s*" + _NUM, "USD"),
    (r"(?:EUR|€)\s*" + _NUM, "EUR"),
    (r"(?:GBP|£)\s*" + _NUM, "GBP"),
    (r"(?:KRW|₩)\s*" + _NUM, "KRW"),
    (r"(?:THB|฿)\s*" + _NUM, "THB"),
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


def _extract_jsonld_price(soup: BeautifulSoup) -> tuple[float | None, str | None]:
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        raw_items = data if isinstance(data, list) else [data]
        candidates: list[dict] = []
        for obj in raw_items:
            if not isinstance(obj, dict):
                continue
            candidates.append(obj)
            if isinstance(obj.get("@graph"), list):
                candidates.extend(x for x in obj["@graph"] if isinstance(x, dict))
        for obj in candidates:
            offers = obj.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict):
                raw_price = offers.get("price") or offers.get("lowPrice")
                if raw_price is None and isinstance(offers.get("priceSpecification"), dict):
                    raw_price = offers["priceSpecification"].get("price")
                currency = offers.get("priceCurrency")
                if raw_price is not None:
                    try:
                        val = float(str(raw_price).replace(",", ""))
                        if val > 0:
                            return val, str(currency or "")
                    except ValueError:
                        pass
            price_range = obj.get("priceRange")
            if isinstance(price_range, str):
                m = re.search(r"([0-9]{2,6}(?:,[0-9]{3})*)", price_range)
                if m:
                    return float(m.group(1).replace(",", "")), None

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
                return val, str(meta_curr["content"]) if meta_curr and meta_curr.get("content") else None
        except ValueError:
            pass
    return None, None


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


def _extract_price_from_document(
    html: str,
    visible_text: str | None,
    watch: PriceWatch,
    plat_name: str,
    plat_code: str,
    source_tag: str,
) -> ProviderResult | None:
    soup = BeautifulSoup(html, "html.parser")
    text = visible_text if visible_text is not None else soup.get_text(" ", strip=True)

    # 1. Explicit CSS selector or regex hint (`regex:<pattern>`)
    if watch.selector_hint:
        hint = watch.selector_hint.strip()
        if hint.startswith("regex:"):
            pattern = hint[len("regex:") :].strip()
            m = _safe_user_regex_search(pattern, html) or _safe_user_regex_search(pattern, text)
            if m:
                val = float(m.group(1 if m.groups() else 0).replace(",", ""))
                return ProviderResult(
                    price=val,
                    currency=(watch.currency or "CNY").upper(),
                    source_platform=plat_name,
                    platform_code=plat_code,
                    source_url=watch.target_url,
                    typical_low=watch.typical_low,
                    typical_high=watch.typical_high,
                    note=f"{plat_name} 正则提取报价 ({source_tag})",
                )
        else:
            node = soup.select_one(hint)
            if node:
                node_text = node.get_text(" ", strip=True)
                m = re.search(r"([0-9]{1,7}(?:,[0-9]{3})*(?:\.\d{1,2})?)", node_text)
                if m:
                    val = float(m.group(1).replace(",", ""))
                    return ProviderResult(
                        price=val,
                        currency=(watch.currency or "CNY").upper(),
                        source_platform=plat_name,
                        platform_code=plat_code,
                        source_url=watch.target_url,
                        typical_low=watch.typical_low,
                        typical_high=watch.typical_high,
                        note=f"{plat_name} CSS 提取报价 ({source_tag})",
                    )

    # 2. Structured JSON-LD / OpenGraph offer metadata
    j_price, j_curr = _extract_jsonld_price(soup)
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

    # 3. Visible text currency patterns (supports 円/JPY/CNY/元/USD/EUR/GBP/HKD/SGD/TWD/KRW/THB)
    for pattern, detected_curr in CURRENCY_PRICE_PATTERNS:
        matches = re.findall(pattern, text)
        nums: list[float] = []
        for grp in matches:
            whole, frac = grp if isinstance(grp, tuple) else (grp, "")
            num_str = whole.replace(",", "") + (f".{frac}" if frac else "")
            try:
                v = float(num_str)
                min_floor = 500 if detected_curr in ("JPY", "KRW") else 10
                if v >= min_floor:
                    nums.append(v)
            except ValueError:
                continue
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

        # Stage 1: Fast SSRF-safe HTTP fetch (validates every redirect hop)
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
            if _detect_verification(html, resp.status_code):
                raise VerificationRequiredError(
                    f"目标站点返回人机验证提示（HTTP {resp.status_code}），MiniTrip 遵循合规原则不绕过验证，已暂停并通知你人工查看。"
                )
            if resp.status_code < 400:
                extracted = _extract_price_from_document(html, None, watch, plat_name, plat_code, "HTTP")
                if extracted is not None:
                    return extracted
        except (VerificationRequiredError, UnsafeUrlError, ValueError):
            raise
        except Exception as exc:
            http_failed_err = str(exc)
            logger.info("HTTP fast-path did not yield price for %s (%s); trying Playwright...", watch.target_url, exc)

        # Stage 2: Automatic Playwright Headless Chromium JS Fallback (isolated guest context for non-OTA URLs)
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
