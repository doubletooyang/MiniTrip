from __future__ import annotations

import hashlib
import re

from bs4 import BeautifulSoup

from app.models import PriceWatch
from app.providers.base import BasePriceProvider, ProviderResult, VerificationRequiredError
from app.providers.generic_web import _detect_verification, _infer_platform_from_url, render_html_with_playwright
from app.services.browser_session import resolve_proxy_url
from app.services.url_guard import UnsafeUrlError, safe_http_get

# Negations immediately preceding a keyword occurrence ("不可预约" / "未售罄" / "not available" / "isn't sold out").
_CJK_NEGATIONS = ("没有", "暂无", "暂不", "暂未", "尚未", "不", "无", "没", "未", "非")
_EN_NEGATION_RE = re.compile(
    r"(?:\b(?:not|no|never|non|no\s+longer)(?:\s+(?:yet|currently))?[\s-]+|n['’]t\s+(?:yet\s+|currently\s+)?)$"
)


def _is_negated(prefix: str) -> bool:
    tail = prefix[-24:]
    if _EN_NEGATION_RE.search(tail):
        return True
    cjk_tail = re.sub(r"\s+", "", tail)[-3:]
    return any(cjk_tail.endswith(neg) for neg in _CJK_NEGATIONS)


def _keyword_present(keyword: str, text: str) -> bool:
    """True only if `keyword` occurs in `text` at least once WITHOUT an immediately preceding negation.
    Latin keywords additionally require word boundaries, so "available" never matches "Unavailable".
    """
    kw = (keyword or "").strip().lower()
    low = (text or "").lower()
    if not kw or not low:
        return False
    pattern = re.escape(kw)
    if re.search(r"[a-z0-9]", kw):
        if re.match(r"[a-z0-9]", kw):
            pattern = r"(?<![a-z0-9])" + pattern
        if re.search(r"[a-z0-9]$", kw):
            pattern += r"(?![a-z0-9])"
    return any(not _is_negated(low[: m.start()]) for m in re.finditer(pattern, low))


# Volatile tokens stripped before hashing so clocks / counters / "3 minutes ago" never flip the digest.
_VOLATILE_PATTERNS = [
    re.compile(r"\d+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?)\s+ago"),
    re.compile(r"\d+\s*(?:秒|分钟|小时|天)前"),
    re.compile(r"刚刚|just now"),
    re.compile(r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?"),
    re.compile(r"(?<!\d)\d{1,2}[/-]\d{1,2}[/-]\d{2,4}(?!\d)"),
    re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?"),
    re.compile(r"\d[\d,]*\s*(?:人(?:浏览|看过|关注|在看)|views?|viewers?|people viewing)"),
    re.compile(r"\d{5,}"),
]
_DIGEST_VERSION = "v2:"


def _normalize_for_digest(text: str) -> str:
    norm = (text or "").lower()
    for rx in _VOLATILE_PATTERNS:
        norm = rx.sub(" ", norm)
    return re.sub(r"\s+", " ", norm).strip()


_SOFT_ERROR_TOKENS = (
    "service temporarily unavailable",
    "service unavailable",
    "access denied",
    "page not found",
    "404 not found",
    "error 404",
    "404 error",
    "502 bad gateway",
    "503 service unavailable",
    "system maintenance",
    "under maintenance",
    "系统维护",
    "页面不存在",
    "访问异常",
    "服务不可用",
)
_TITLE_ERROR_RE = re.compile(r"(?<![\d.,])(?:403|404|500|502|503|504)(?![\d.,])")
_TITLE_ERROR_WORDS = ("error", "not found", "forbidden", "bad gateway", "unavailable", "错误", "不存在", "异常")


def _looks_like_soft_error_page(text: str, title: str = "") -> bool:
    """Bounded soft-HTTP-200 error/maintenance page detection (avoids false positives on long, real pages)."""
    low_title = (title or "").lower().strip()
    if low_title:
        if any(tok in low_title for tok in _SOFT_ERROR_TOKENS):
            return True
        # A status code in <title> counts only alongside an error word or as (almost) the whole title,
        # so "Top 500 Restaurants" never trips it.
        if _TITLE_ERROR_RE.search(low_title) and (
            len(low_title) <= 12 or any(w in low_title for w in _TITLE_ERROR_WORDS)
        ):
            return True
    low = (text or "").lower()
    if len(low) < 300:
        return any(tok in low for tok in _SOFT_ERROR_TOKENS)
    return len(low) < 3000 and any(tok in low[:600] for tok in _SOFT_ERROR_TOKENS)


def _page_title(soup: BeautifulSoup) -> str:
    return soup.title.get_text(" ", strip=True) if soup.title is not None else ""


class WebAvailabilityProvider(BasePriceProvider):
    """Universal webpage availability & slot change monitor for Michelin dining
    (TableCheck / OMAKASE / official pages), museum ticket drops, and custom URLs.
    Polite monitoring + instant notification only (never bypasses CAPTCHAs/anti-bot).
    """

    id = "web_availability"
    name = "通用网页放位/预约变动监控（餐厅/门票/官网）"
    categories = ["dining", "ticket", "hotel", "train", "custom"]
    watch_modes = ["availability"]
    recommended_interval_minutes = 60
    description = (
        "粘贴任意米其林订餐页、门票官网或预约页链接，监测指定关键词出现（如“可预约/Available”）、"
        "消失（如“满席/Sold Out”）或指定区域文本变化，一有放位立刻推送提醒。"
    )

    async def fetch_price(self, watch: PriceWatch) -> ProviderResult:
        if not watch.target_url:
            raise ValueError("网页放位监控需要填写目标预约页链接 (target_url)")

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,ja;q=0.7",
        }
        proxy_url = resolve_proxy_url()
        use_auth_profile = True if (watch.extra_params or {}).get("use_authenticated_profile") is True else None

        resp = await safe_http_get(
            watch.target_url,
            headers=headers,
            timeout=20.0,
            proxy_url=proxy_url,
        )
        effective_url = str(resp.url) or watch.target_url
        status_code = int(resp.status_code)
        html = resp.text

        # Compliance invariant: on 403/429 or any verification challenge, back off immediately
        # and hand off to manual/host verification — never spoof TLS fingerprints to retry.
        if _detect_verification(html, status_code) or status_code in (403, 429):
            raise VerificationRequiredError(
                f"预约页返回访问受限/验证提示（HTTP {status_code}），MiniTrip 遵循合规原则不绕过反爬或伪装重试，已退避暂停并提醒你人工查看。"
            )
        if status_code >= 400:
            raise RuntimeError(f"目标预约页返回 HTTP {status_code}")

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        page_title = _page_title(soup)

        hint = (watch.selector_hint or "").strip()
        if hint:
            try:
                target_node = soup.select_one(hint)
            except Exception as exc:
                raise ValueError(f"无效的 CSS 选择器（{hint}）：{exc}") from exc
        else:
            target_node = soup
        text = target_node.get_text(" ", strip=True) if target_node is not None else ""

        # If static HTML is a JS-rendered SPA shell (very little visible text) OR the requested CSS selector
        # hasn't rendered / is an empty hydration shell (`<div id="slot"></div>`), render with Playwright.
        needs_js_render = (bool(hint) and (target_node is None or not text)) or (not hint and len(text) < 120)
        if needs_js_render:
            try:
                html, pw_text = await render_html_with_playwright(
                    effective_url,
                    use_persistent_profile=use_auth_profile,
                )
            except (VerificationRequiredError, UnsafeUrlError):
                raise
            except Exception as pw_exc:
                raise RuntimeError(
                    f"目标预约页需要浏览器动态渲染（{'未命中选择器 ' + hint if hint else '静态页面文本不足'}），"
                    f"但 Playwright 渲染失败（{pw_exc}），已拒绝按空白壳页误报放位。"
                ) from pw_exc

            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "noscript", "template"]):
                tag.decompose()
            page_title = _page_title(soup)
            if hint:
                target_node = soup.select_one(hint)
                if target_node is None:
                    raise RuntimeError(
                        f"动态渲染后仍未找到指定 CSS 选择器（{hint}），已拒绝退回整页扫描以防误报放位。"
                    )
                text = target_node.get_text(" ", strip=True)
            else:
                text = (pw_text or soup.get_text(" ", strip=True)).strip()

        if hint and target_node is None:
            raise RuntimeError(f"页面未找到指定 CSS 选择器（{hint}），已拒绝退回整页扫描以防误报放位。")

        excerpt = text[:220]
        digest = _DIGEST_VERSION + hashlib.sha256(
            _normalize_for_digest(text)[:4000].encode("utf-8", errors="ignore")
        ).hexdigest()[:12]

        plat_name, plat_code = _infer_platform_from_url(watch.target_url)
        keywords = [k.strip() for k in (watch.watch_keyword or "").split(",") if k.strip()]
        rule = (watch.trigger_when or "disappears").lower()

        matched_kw = [k for k in keywords if _keyword_present(k, text)]
        prev_had_baseline = bool((watch.extra_params or {}).get("had_sold_out_baseline"))
        raw_meta: dict[str, object] = {"digest": digest}

        if rule == "appears" and keywords:
            available = len(matched_kw) > 0
            state_text = (
                f"检测到放位关键词：{', '.join(matched_kw)}"
                if available
                else f"暂未出现关键词：{', '.join(keywords)}"
            )
        elif rule == "disappears" and keywords:
            if not text or (not hint and len(text) < 40):
                raise RuntimeError("页面有效文本过短（疑似空白或未加载完成），已拒绝按关键词消失误报放位。")
            if len(matched_kw) > 0:
                available = False
                raw_meta["had_sold_out_baseline"] = True
                state_text = f"当前仍显示：{', '.join(matched_kw)}"
            else:
                # Guard against soft HTTP-200 error pages falsely triggering `disappears`
                if _looks_like_soft_error_page(text, page_title):
                    raise RuntimeError(f"预约页疑似返回错误/维护页（{excerpt[:80]}），已拒绝按关键词消失误报放位。")
                available = True
                if prev_had_baseline:
                    raw_meta["had_sold_out_baseline"] = True
                state_text = f"原售罄/满席词（{', '.join(keywords)}）已消失，疑似已放位！"
        else:
            prev_digest = str((watch.extra_params or {}).get("last_digest") or "")
            if _looks_like_soft_error_page(text, page_title):
                raise RuntimeError(f"预约页疑似返回错误/维护页（{excerpt[:80]}），已拒绝按页面变化误报放位。")
            # Pre-v2 digests hashed raw text; treat them as "no baseline" so the upgrade never fires a false alert.
            changed = bool(prev_digest.startswith(_DIGEST_VERSION) and prev_digest != digest)
            available = changed
            state_text = (
                f"页面内容发生更新（指纹 {digest}）：{excerpt[:90]}"
                if changed
                else f"页面无变化（指纹 {digest}）"
            )

        return ProviderResult(
            price=None,
            currency=watch.currency or "CNY",
            source_platform=plat_name,
            platform_code=plat_code,
            source_url=watch.target_url,
            is_available=available,
            state_text=state_text,
            note=state_text,
            raw_meta=raw_meta,
        )
