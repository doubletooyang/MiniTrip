from __future__ import annotations

import hashlib
from bs4 import BeautifulSoup

from app.models import PriceWatch
from app.providers.base import BasePriceProvider, ProviderResult, VerificationRequiredError
from app.providers.generic_web import _detect_verification, _infer_platform_from_url, render_html_with_playwright
from app.services.browser_session import resolve_proxy_url
from app.services.url_guard import UnsafeUrlError, safe_http_get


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

        html = resp.text
        if _detect_verification(html, resp.status_code):
            raise VerificationRequiredError(
                f"预约页返回验证提示（HTTP {resp.status_code}），MiniTrip 遵循合规原则不绕过验证，已暂停并提醒你人工查看。"
            )
        resp.raise_for_status()

        soup = BeautifulSoup(html, "html.parser")
        target_node = soup.select_one(watch.selector_hint.strip()) if watch.selector_hint else soup
        text = (target_node or soup).get_text(" ", strip=True)

        # If static HTML is a JS-rendered SPA shell (very little visible text), auto-render with Playwright
        # Non-OTA sites default to a clean cookie-free guest context unless explicitly opted in.
        if len(text) < 120:
            try:
                html, pw_text = await render_html_with_playwright(
                    effective_url,
                    use_persistent_profile=use_auth_profile,
                )
                soup = BeautifulSoup(html, "html.parser")
                target_node = soup.select_one(watch.selector_hint.strip()) if watch.selector_hint else None
                text = target_node.get_text(" ", strip=True) if target_node else pw_text
            except (VerificationRequiredError, UnsafeUrlError):
                raise
            except Exception:
                pass
        excerpt = text[:220]
        digest = hashlib.sha256(text[:4000].encode("utf-8", errors="ignore")).hexdigest()[:12]

        plat_name, plat_code = _infer_platform_from_url(watch.target_url)
        keywords = [k.strip() for k in (watch.watch_keyword or "").split(",") if k.strip()]
        rule = (watch.trigger_when or "disappears").lower()

        lower_text = text.lower()
        matched_kw = [k for k in keywords if k.lower() in lower_text]

        if rule == "appears" and keywords:
            available = len(matched_kw) > 0
            state_text = (
                f"检测到放位关键词：{', '.join(matched_kw)}"
                if available
                else f"暂未出现关键词：{', '.join(keywords)}"
            )
        elif rule == "disappears" and keywords:
            available = len(matched_kw) == 0
            state_text = (
                f"原售罄/满席词（{', '.join(keywords)}）已消失，疑似已放位！"
                if available
                else f"当前仍显示：{', '.join(matched_kw)}"
            )
        else:
            prev_digest = (watch.extra_params or {}).get("last_digest")
            changed = bool(prev_digest and prev_digest != digest)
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
            raw_meta={"digest": digest},
        )
