from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import urllib.request
from dataclasses import dataclass
from typing import Any

from app.config import settings
from app.services.url_guard import UnsafeUrlError, validate_outbound_url_async

logger = logging.getLogger(__name__)

_BROWSER_LOCK = asyncio.Lock()

PLATFORM_LOGIN_URLS: dict[str, str] = {
    "booking": "https://www.booking.com/",
    "trip": "https://www.trip.com/",
    "agoda": "https://www.agoda.com/zh-cn/",
    "ctrip": "https://www.ctrip.com/",
    "fliggy": "https://www.fliggy.com/",
    "qunar": "https://www.qunar.com/",
    "google": "https://www.google.com/travel/",
}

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
    "安全验证",
)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def resolve_proxy_url() -> str | None:
    """Resolve HTTP/HTTPS proxy from:
    1) `.env` `HTTP_PROXY_URL`,
    2) standard proxy environment variables,
    3) OS system proxy settings (Windows Internet Settings / macOS System Proxy).
    """
    candidates: list[str | None] = [
        settings.http_proxy_url,
        os.environ.get("HTTPS_PROXY"),
        os.environ.get("https_proxy"),
        os.environ.get("HTTP_PROXY"),
        os.environ.get("http_proxy"),
        os.environ.get("ALL_PROXY"),
        os.environ.get("all_proxy"),
    ]
    try:
        sys_proxies = urllib.request.getproxies()
        candidates.extend([sys_proxies.get("https"), sys_proxies.get("http"), sys_proxies.get("all")])
    except Exception:
        pass

    for raw in candidates:
        if not raw:
            continue
        val = str(raw).strip()
        if not val:
            continue
        if "://" not in val:
            val = f"http://{val}"
        return val
    return None


def detect_verification_page(html: str, status_code: int) -> bool:
    if status_code in (403, 429, 503):
        lowered = html.lower()
        if any(m in lowered for m in VERIFICATION_MARKERS):
            return True
    lowered = html[:12000].lower()
    return any(m in lowered for m in VERIFICATION_MARKERS)


@dataclass
class RenderedPage:
    key: str
    url: str
    final_url: str = ""
    status: int = 0
    html: str = ""
    visible_text: str = ""
    title: str = ""
    verification_required: bool = False
    error: str | None = None


async def _guard_playwright_route(
    route,
    *,
    has_proxy: bool,
    host_cache: dict[str, bool],
    nav_state: dict[str, int] | None = None,
) -> None:
    """Inspect Playwright requests AND server-side 3xx redirect hops BEFORE Chromium follows them,
    blocking SSRF to `file://`, loopback, private LAN, or cloud metadata endpoints.
    """
    from urllib.parse import urlsplit
    import httpx

    req_url = route.request.url or ""
    parsed = urlsplit(req_url)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("data", "blob", "about"):
        await route.continue_()
        return
    if scheme not in ("http", "https"):
        await route.abort("blockedbyclient")
        return

    host_key = f"{scheme}://{(parsed.hostname or '').lower()}:{parsed.port or ''}"
    allowed = host_cache.get(host_key)
    if allowed is None:
        try:
            await validate_outbound_url_async(req_url, has_proxy=has_proxy)
            allowed = True
        except UnsafeUrlError:
            allowed = False
        host_cache[host_key] = allowed
    if not allowed:
        await route.abort("blockedbyclient")
        return

    # For navigation requests, manually fetch with `max_redirects=0` so HTTP 301/302/303/307/308
    # redirect targets are SSRF-validated BEFORE Chromium sends any request to the redirect destination.
    if route.request.is_navigation_request():
        if nav_state is not None:
            nav_state["hops"] = nav_state.get("hops", 0) + 1
            if nav_state["hops"] > 10:
                await route.abort("blockedbyclient")
                return
        try:
            resp = await route.fetch(max_redirects=0)
        except Exception:
            await route.abort("failed")
            return
        if resp.status in (301, 302, 303, 307, 308):
            headers_lower = {k.lower(): v for k, v in (resp.headers or {}).items()}
            loc = headers_lower.get("location")
            if loc:
                next_url = str(httpx.URL(req_url).join(loc))
                try:
                    await validate_outbound_url_async(next_url, has_proxy=has_proxy)
                except UnsafeUrlError:
                    await route.abort("blockedbyclient")
                    return
        await route.fulfill(response=resp)
        return

    await route.continue_()


async def _attach_ssrf_route_guard(page, has_proxy: bool) -> None:
    """Attach `_guard_playwright_route` to all outbound requests & navigation redirects on a page."""
    host_cache: dict[str, bool] = {}
    nav_state: dict[str, int] = {"hops": 0}
    await page.route(
        "**/*",
        lambda route: _guard_playwright_route(
            route, has_proxy=has_proxy, host_cache=host_cache, nav_state=nav_state
        ),
    )


async def _fetch_one_in_context(
    ctx,
    key: str,
    url: str,
    *,
    wait_ms: int,
    timeout_ms: int,
    has_proxy: bool,
) -> RenderedPage:
    try:
        validated_url = await validate_outbound_url_async(url, has_proxy=has_proxy)
    except UnsafeUrlError as exc:
        return RenderedPage(key=key, url=url, error=str(exc))

    page = await ctx.new_page()
    try:
        await _attach_ssrf_route_guard(page, has_proxy=has_proxy)
        resp = await page.goto(validated_url, wait_until="domcontentloaded", timeout=timeout_ms)
        status = resp.status if resp else 200
        try:
            await page.wait_for_load_state("networkidle", timeout=7000)
        except Exception:
            pass
        if wait_ms > 0:
            await page.wait_for_timeout(wait_ms)
        # Some OTA room tables (e.g., Agoda) lazy-hydrate room pricing on initial scroll
        if "agoda.com" in (page.url or "").lower():
            try:
                await page.evaluate("window.scrollTo(0, 1400)")
                await page.wait_for_timeout(2200)
            except Exception:
                pass
        final_url = page.url
        if final_url and not final_url.startswith("about:"):
            await validate_outbound_url_async(final_url, has_proxy=has_proxy)
        html = await page.content()
        title = await page.title()
        if detect_verification_page(html, status):
            return RenderedPage(
                key=key,
                url=url,
                final_url=final_url,
                status=status,
                title=title,
                verification_required=True,
                error=f"目标站点返回人机验证提示（HTTP {status}），MiniTrip 遵循合规原则不绕过验证。",
            )
        visible_text = await page.inner_text("body")
        return RenderedPage(
            key=key,
            url=url,
            final_url=final_url,
            status=status,
            html=html,
            visible_text=visible_text,
            title=title,
        )
    except Exception as exc:
        return RenderedPage(key=key, url=url, error=str(exc))
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def render_urls_in_persistent_browser(
    targets: list[tuple[str, str]],
    *,
    wait_ms: int = 3000,
    timeout_ms: int = 28000,
    locale: str = "zh-CN",
) -> dict[str, RenderedPage]:
    """Render one or multiple trusted OTA URLs concurrently as tabs inside MiniTrip's
    persistent Chromium profile (`data/browser_profile/`).
    - Reuses saved session cookies / optional user logins (Booking Genius, Agoda VIP, Ctrip/Trip.com)
      to prevent anonymous A/B price inflation.
    - Immediately closes the browser after scraping so steady-state RAM stays near zero.
    - Enforces SSRF URL & redirect protection; NEVER bypasses CAPTCHAs.
    """
    if not targets:
        return {}

    proxy_url = resolve_proxy_url()
    has_proxy = bool(proxy_url)

    # Pre-validate every target URL before even launching Chromium
    for _k, target_url in targets:
        await validate_outbound_url_async(target_url, has_proxy=has_proxy)

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "未安装 Playwright。运行 `uv add playwright && uv run playwright install chromium` 即可开启网页渲染查价。"
        ) from exc

    profile_dir = str(settings.resolved_browser_profile_dir)
    launch_kwargs: dict = {
        "user_data_dir": profile_dir,
        "headless": True,
        "user_agent": DEFAULT_UA,
        "locale": locale,
        "viewport": {"width": 1280, "height": 860},
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if proxy_url:
        launch_kwargs["proxy"] = {"server": proxy_url}

    async with _BROWSER_LOCK:
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(**launch_kwargs)
            try:
                pages = await asyncio.gather(
                    *(
                        _fetch_one_in_context(
                            ctx, k, u, wait_ms=wait_ms, timeout_ms=timeout_ms, has_proxy=has_proxy
                        )
                        for k, u in targets
                    )
                )
            finally:
                try:
                    await ctx.close()
                except Exception:
                    pass

    return {pg.key: pg for pg in pages}


async def render_urls_in_ephemeral_browser(
    targets: list[tuple[str, str]],
    *,
    wait_ms: int = 2500,
    timeout_ms: int = 28000,
    locale: str = "zh-CN",
) -> dict[str, RenderedPage]:
    """Render arbitrary non-OTA URLs (restaurants, museum ticket pages, custom sites) inside
    a clean, cookie-free ephemeral Chromium context so persistent OTA cookies in
    `data/browser_profile/` are NEVER exposed to third-party pages.
    """
    if not targets:
        return {}

    proxy_url = resolve_proxy_url()
    has_proxy = bool(proxy_url)

    # Pre-validate every target URL before launching Chromium
    for _k, target_url in targets:
        await validate_outbound_url_async(target_url, has_proxy=has_proxy)

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "未安装 Playwright。运行 `uv add playwright && uv run playwright install chromium` 即可开启网页渲染查价。"
        ) from exc

    launch_kwargs: dict = {
        "headless": True,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if proxy_url:
        launch_kwargs["proxy"] = {"server": proxy_url}

    async with _BROWSER_LOCK:
        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch_kwargs)
            try:
                ctx = await browser.new_context(
                    user_agent=DEFAULT_UA,
                    locale=locale,
                    viewport={"width": 1280, "height": 860},
                )
                try:
                    pages = await asyncio.gather(
                        *(
                            _fetch_one_in_context(
                                ctx, k, u, wait_ms=wait_ms, timeout_ms=timeout_ms, has_proxy=has_proxy
                            )
                            for k, u in targets
                        )
                    )
                finally:
                    try:
                        await ctx.close()
                    except Exception:
                        pass
            finally:
                try:
                    await browser.close()
                except Exception:
                    pass

    return {pg.key: pg for pg in pages}


def has_graphical_display() -> bool:
    """Returns True on Windows/macOS desktops or Linux with X11/Wayland display;
    False on headless Linux cloud servers/Docker containers.
    """
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def normalize_playwright_cookies(raw_items: Any, default_domain: str = "") -> list[dict[str, Any]]:
    """Normalize Cookie-Editor / EditThisCookie / Playwright JSON cookie objects
    into Playwright `context.add_cookies()` format.
    """
    if isinstance(raw_items, dict) and isinstance(raw_items.get("cookies"), list):
        items = raw_items["cookies"]
    elif isinstance(raw_items, list):
        items = raw_items
    else:
        raise ValueError("Cookie 数据格式无效，请传入标准 Cookie JSON 数组（例如 Cookie-Editor 导出结果）。")

    same_site_map = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "no_restriction": "None",
        "unspecified": "Lax",
    }
    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") if item.get("value") is not None else "")
        domain = str(item.get("domain") or default_domain or "").strip()
        if not name or not domain:
            continue
        path = str(item.get("path") or "/")
        cookie: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path,
            "httpOnly": bool(item.get("httpOnly", False)),
            "secure": bool(item.get("secure", False)),
        }
        raw_ss = str(item.get("sameSite") or "").strip().lower()
        if raw_ss in same_site_map:
            cookie["sameSite"] = same_site_map[raw_ss]
            if cookie["sameSite"] == "None":
                cookie["secure"] = True
        exp = item.get("expires") if item.get("expires") is not None else item.get("expirationDate")
        if isinstance(exp, (int, float)) and exp > 0:
            cookie["expires"] = float(exp)
        normalized.append(cookie)
    return normalized


async def import_platform_cookies(cookies_json: str, default_domain: str = "") -> dict:
    """Import exported browser cookies (JSON array from Cookie-Editor / EditThisCookie / Playwright)
    into MiniTrip's persistent browser profile (`data/browser_profile/`).
    Ideal for headless Linux cloud servers/VPS where a graphical login browser cannot be popped up.
    """
    try:
        parsed = json.loads(cookies_json)
    except Exception as exc:
        raise ValueError(f"无法解析 Cookie JSON：{exc}") from exc

    cookies = normalize_playwright_cookies(parsed, default_domain=default_domain)
    if not cookies:
        raise ValueError("未在 JSON 中找到有效的 Cookie 项（需至少包含 name、value 与 domain）。")

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError("未安装 Playwright。请先运行 `uv run playwright install chromium`。") from exc

    profile_dir = str(settings.resolved_browser_profile_dir)
    launch_kwargs: dict = {
        "user_data_dir": profile_dir,
        "headless": True,
        "user_agent": DEFAULT_UA,
        "locale": "zh-CN",
        "viewport": {"width": 1280, "height": 860},
        "args": ["--disable-blink-features=AutomationControlled"],
    }

    async with _BROWSER_LOCK:
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(**launch_kwargs)
            try:
                await ctx.add_cookies(cookies)
            finally:
                try:
                    await ctx.close()
                except Exception:
                    pass

    domains = sorted({c["domain"].lstrip(".") for c in cookies})
    return {
        "status": "ok",
        "imported_count": len(cookies),
        "domains": domains,
        "profile_dir": profile_dir,
        "message": f"已成功导入 {len(cookies)} 条 Cookie（覆盖域名：{', '.join(domains[:6])}），后续后台查价将自动复用对应会员会话。",
    }


async def open_browser_for_login(platform_or_url: str, wait_seconds: int = 120) -> dict:
    """Launch a VISIBLE Chromium browser sharing MiniTrip's persistent profile (`data/browser_profile/`)
    so the user can voluntarily sign in to Booking / Trip.com / Agoda / 携程 once to receive their
    own member/Genius rates during future background price checks.
    Waits until the user closes the browser window (or `wait_seconds` elapses).
    """
    if not has_graphical_display():
        return {
            "status": "headless_server",
            "profile_dir": str(settings.resolved_browser_profile_dir),
            "message": (
                "当前 MiniTrip 运行在无图形界面的 Linux 云服务器/容器内，无法弹出桌面浏览器窗口。"
                "如需在云端使用 Booking Genius / 携程会员价，可在本地电脑浏览器用 Cookie-Editor 导出该站点 Cookie JSON，"
                "再交由 Agent 调用 `import_platform_cookies` 一键导入即可。"
            ),
        }

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "未安装 Playwright。请先运行 `uv run playwright install chromium`。"
        ) from exc

    raw = (platform_or_url or "booking").strip()
    if raw.lower() in PLATFORM_LOGIN_URLS:
        target_url = PLATFORM_LOGIN_URLS[raw.lower()]
    else:
        target_url = raw if "://" in raw else f"https://{raw}"
        await validate_outbound_url_async(target_url, has_proxy=bool(resolve_proxy_url()))

    profile_dir = str(settings.resolved_browser_profile_dir)
    proxy_url = resolve_proxy_url()
    launch_kwargs: dict = {
        "user_data_dir": profile_dir,
        "headless": False,
        "user_agent": DEFAULT_UA,
        "locale": "zh-CN",
        "viewport": {"width": 1280, "height": 860},
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if proxy_url:
        launch_kwargs["proxy"] = {"server": proxy_url}

    async with _BROWSER_LOCK:
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(**launch_kwargs)
            closed_event = asyncio.Event()
            ctx.on("close", lambda _c=None: closed_event.set())
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:
                logger.info("Login browser initial goto warning: %s", exc)
            try:
                await asyncio.wait_for(closed_event.wait(), timeout=max(15, min(600, wait_seconds)))
                closed_by_user = True
            except asyncio.TimeoutError:
                closed_by_user = False
            finally:
                try:
                    await ctx.close()
                except Exception:
                    pass

    return {
        "status": "ok",
        "url": target_url,
        "profile_dir": profile_dir,
        "closed_by_user": closed_by_user,
        "message": (
            "已保存本地浏览器会话（后续后台查价将自动复用你的登录态与会员价）。"
            if closed_by_user
            else f"已等待 {wait_seconds} 秒并自动保存当前浏览器会话。"
        ),
    }
