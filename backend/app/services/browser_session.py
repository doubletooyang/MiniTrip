from __future__ import annotations

import asyncio
import gc
import html as _html_mod
import importlib.util
import json
import logging
import os
import re
import sys
import time
import urllib.request
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from app.config import settings
from app.providers.base import BrowserUnavailableError
from app.services.http_client import load_all_ota_cookies_playwright, save_ota_cookies
from app.services.url_guard import UnsafeUrlError, validate_outbound_url_async

logger = logging.getLogger(__name__)

_LOCAL_CHROMIUM_AVAILABLE: bool | None = None
_LOCAL_CHROMIUM_CHECKED_AT: float = 0.0
_NEG_BROWSER_CACHE_TTL_SECONDS = 60.0

# --- Browser concurrency & per-host politeness -------------------------------------------------
# Total simultaneous Chromium sessions (default 1 == previous global-lock behaviour). The persistent
# profile directory can only be opened by ONE Chromium at a time, so persistent-profile users
# additionally hold `_PROFILE_LOCK` (always acquired BEFORE the semaphore to avoid deadlocks).
BROWSER_CONCURRENCY_ENV = "MINITRIP_BROWSER_CONCURRENCY"
BROWSER_HOST_INTERVAL_ENV = "MINITRIP_BROWSER_HOST_MIN_INTERVAL"
DEFAULT_BROWSER_HOST_MIN_INTERVAL = 3.0  # seconds between renders of the same host

_loop_primitives: dict[int, tuple[Any, asyncio.Semaphore, asyncio.Lock]] = {}
_HOST_NEXT_SLOT: dict[str, float] = {}  # host -> monotonic time its next render may start


def _env_number(name: str, default: float, *, minimum: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        logger.warning("Ignoring invalid %s=%r (using %s)", name, raw, default)
        return default


def browser_concurrency_limit() -> int:
    return int(_env_number(BROWSER_CONCURRENCY_ENV, 1, minimum=1))


def browser_host_min_interval() -> float:
    return _env_number(BROWSER_HOST_INTERVAL_ENV, DEFAULT_BROWSER_HOST_MIN_INTERVAL, minimum=0.0)


def _browser_primitives() -> tuple[asyncio.Semaphore, asyncio.Lock]:
    """Per-event-loop semaphore/lock (asyncio primitives must not be shared across loops, e.g.
    repeated `asyncio.run()` calls in CLI/tests)."""
    loop = asyncio.get_running_loop()
    entry = _loop_primitives.get(id(loop))
    if entry is None or entry[0] is not loop:
        if len(_loop_primitives) > 16:
            _loop_primitives.clear()
        entry = (loop, asyncio.Semaphore(browser_concurrency_limit()), asyncio.Lock())
        _loop_primitives[id(loop)] = entry
    return entry[1], entry[2]


@asynccontextmanager
async def _browser_slot(*, uses_persistent_profile: bool) -> AsyncIterator[None]:
    """Acquire a global browser slot (and the persistent-profile lock when needed)."""
    sem, profile_lock = _browser_primitives()
    if uses_persistent_profile:
        async with profile_lock:
            async with sem:
                yield
    else:
        async with sem:
            yield


def _politeness_host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _reserve_host_slot(url: str, *, now: float | None = None, interval: float | None = None) -> float:
    """Reserve the next render slot for `url`'s host and return how many seconds to wait first.
    Reservation is synchronous (no await) so concurrent tabs to one host are staggered correctly."""
    gap = browser_host_min_interval() if interval is None else interval
    host = _politeness_host(url)
    if gap <= 0 or not host:
        return 0.0
    t = time.monotonic() if now is None else now
    start = max(t, _HOST_NEXT_SLOT.get(host, 0.0))
    _HOST_NEXT_SLOT[host] = start + gap
    if len(_HOST_NEXT_SLOT) > 512:  # drop stale entries
        for h, slot in list(_HOST_NEXT_SLOT.items()):
            if slot < t:
                _HOST_NEXT_SLOT.pop(h, None)
    return max(0.0, start - t)


async def _wait_for_host_politeness(url: str) -> None:
    delay = _reserve_host_slot(url)
    if delay > 0:
        logger.debug("Politeness delay %.1fs before rendering %s", delay, _politeness_host(url))
        await asyncio.sleep(delay)


def reset_browser_availability_cache() -> None:
    global _LOCAL_CHROMIUM_AVAILABLE, _LOCAL_CHROMIUM_CHECKED_AT
    _LOCAL_CHROMIUM_AVAILABLE = None
    _LOCAL_CHROMIUM_CHECKED_AT = 0.0


def is_local_browser_available() -> bool:
    """0ms cached probe checking whether both `playwright` AND a Playwright Chromium binary exist locally.
    Negative results expire after 60s so installing Chromium at runtime takes effect without restart.
    """
    global _LOCAL_CHROMIUM_AVAILABLE, _LOCAL_CHROMIUM_CHECKED_AT
    now_mono = time.monotonic()
    if _LOCAL_CHROMIUM_AVAILABLE is True:
        return True
    if _LOCAL_CHROMIUM_AVAILABLE is False and (now_mono - _LOCAL_CHROMIUM_CHECKED_AT) < _NEG_BROWSER_CACHE_TTL_SECONDS:
        return False

    spec = importlib.util.find_spec("playwright")
    if spec is None:
        _LOCAL_CHROMIUM_AVAILABLE = False
        _LOCAL_CHROMIUM_CHECKED_AT = now_mono
        return False

    search_dirs: list[Path] = []
    env_path = (os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if env_path == "0" and spec.submodule_search_locations:
        for loc in spec.submodule_search_locations:
            search_dirs.append(Path(loc) / "driver" / "package" / ".local-browsers")
    elif env_path:
        search_dirs.append(Path(env_path))
    home = Path.home()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            search_dirs.append(Path(local_app) / "ms-playwright")
        search_dirs.append(home / "AppData" / "Local" / "ms-playwright")
    elif sys.platform == "darwin":
        search_dirs.append(home / "Library" / "Caches" / "ms-playwright")
    else:
        search_dirs.append(home / ".cache" / "ms-playwright")
        search_dirs.append(Path("/ms-playwright"))

    found = False
    for d in search_dirs:
        try:
            if d.is_dir() and any(p.is_dir() and p.name.startswith("chromium") for p in d.iterdir()):
                found = True
                break
        except Exception:
            continue

    _LOCAL_CHROMIUM_AVAILABLE = found
    _LOCAL_CHROMIUM_CHECKED_AT = now_mono
    return found


def _is_real_playwright_callable(fn: Any) -> bool:
    mod = getattr(fn, "__module__", "") or ""
    return mod.startswith("playwright")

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

LOW_MEMORY_CHROMIUM_ARGS: list[str] = [
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-sync",
    "--metrics-recording-only",
    "--mute-audio",
    "--no-first-run",
    "--js-flags=--max-old-space-size=256",
]

_BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset(
    {"image", "media", "font", "manifest", "beacon", "ping", "cspviolationreport"}
)

_BLOCKED_TRACKER_DOMAINS: tuple[str, ...] = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "googlesyndication.com",
    "adservice.google.com",
    "facebook.net",
    "facebook.com",
    "hotjar.com",
    "clarity.ms",
    "tiktok.com",
    "criteo.com",
    "ads-twitter.com",
    "sentry.io",
    "newrelic.com",
)

_XHR_CAPTURE_OTA_DOMAINS: tuple[str, ...] = (
    "ctrip.com",
    "trip.com",
    "agoda.com",
    "booking.com",
)

_XHR_CAPTURE_URL_HINTS: tuple[str, ...] = (
    "room",
    "hotel",
    "flight",
    "batchsearch",
    "search",
    "price",
    "rate",
    "avail",
    "graphql",
    "property",
    "itinerary",
    "offer",
    "product",
)

MAX_XHR_CAPTURE_COUNT = 24
MAX_XHR_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB per JSON payload cap to protect RAM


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


# Strong DOM markers of an actual challenge widget/container. Matched only against markup with
# <script>/<style>/<noscript>/<template>/comments removed, inside id/class/src/action attributes.
_STRONG_CHALLENGE_TOKENS: tuple[str, ...] = (
    "cf-challenge",
    "challenge-form",
    "challenge-stage",
    "challenge-running",
    "px-captcha",
    "geetest_panel",
    "geetest_holder",
    "nc_1_n1z",
    "nc_1_wrapper",
    "baxia-dialog",
    "captcha-delivery",
)
_NON_VISIBLE_BLOCK_RE = re.compile(
    r"<(script|style|noscript|template)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.IGNORECASE | re.DOTALL
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_STRONG_ATTR_RE = re.compile(
    r"<[a-z][a-z0-9-]*\b[^>]*?\b(?:id|class|src|action)\s*=\s*[\"']?[^\"'>]*?(?:"
    + "|".join(re.escape(t) for t in _STRONG_CHALLENGE_TOKENS)
    + r")[^>]*>",
    re.IGNORECASE,
)
_HIDDEN_TAG_RE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|\shidden(?:[\s>=/]|$)|aria-hidden\s*=\s*[\"']?true",
    re.IGNORECASE,
)
VERIFICATION_SHORT_PAGE_CHARS = 3000


def _strip_non_visible(html: str) -> str:
    return _NON_VISIBLE_BLOCK_RE.sub(" ", _HTML_COMMENT_RE.sub(" ", html or ""))


def _visible_text_from_markup(markup: str) -> str:
    return _WS_RE.sub(" ", _html_mod.unescape(_TAG_RE.sub(" ", markup))).strip()


def _has_strong_challenge_marker(markup: str) -> bool:
    lowered = markup.lower()
    if not any(t in lowered for t in _STRONG_CHALLENGE_TOKENS):  # cheap pre-filter
        return False
    for m in _STRONG_ATTR_RE.finditer(markup):
        if not _HIDDEN_TAG_RE.search(m.group(0)):
            return True
    return False


def detect_verification_page(html: str, status_code: int) -> bool:
    """Return True when the page is an anti-bot / CAPTCHA challenge (MiniTrip never bypasses it).

    Only *visible* content counts: <script>/<style>/<noscript>/comments are stripped first so a
    normal page that merely loads reCAPTCHA/anti-bot JS is NOT flagged.
    - Error statuses (403/429/503): any visible marker or a strong challenge DOM marker.
    - Other statuses: a strong challenge DOM marker, or a visible marker on a short page
      (visible text < VERIFICATION_SHORT_PAGE_CHARS); long content pages are never flagged by words.
    """
    if not html:
        return False
    markup = _strip_non_visible(html)
    if _has_strong_challenge_marker(markup):
        return True
    visible = _visible_text_from_markup(markup)
    title_m = _TITLE_RE.search(html)
    title = _html_mod.unescape(title_m.group(1)).strip() if title_m else ""
    haystack = f"{title} {visible}".lower()
    if not any(m in haystack for m in VERIFICATION_MARKERS):
        return False
    if status_code in (403, 429, 503):
        return True
    return len(visible) < VERIFICATION_SHORT_PAGE_CHARS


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
    xhr_json: list[dict[str, Any]] = field(default_factory=list)


def _is_blocked_tracker_host(hostname: str) -> bool:
    h = (hostname or "").lower().rstrip(".")
    if not h:
        return False
    return any(h == dom or h.endswith(f".{dom}") for dom in _BLOCKED_TRACKER_DOMAINS)


def _should_capture_xhr(page_url: str, resp_url: str, content_type: str) -> bool:
    if "json" not in (content_type or "").lower():
        return False
    page_host = (urlsplit(page_url).hostname or "").lower()
    if not any(page_host == d or page_host.endswith(f".{d}") for d in _XHR_CAPTURE_OTA_DOMAINS):
        return False
    low_u = (resp_url or "").lower()
    return any(h in low_u for h in _XHR_CAPTURE_URL_HINTS)


async def _guard_playwright_route(
    route,
    *,
    has_proxy: bool,
    host_cache: dict[str, bool],
    nav_state: dict[str, int] | None = None,
    block_heavy_assets: bool | None = None,
) -> None:
    """Inspect Playwright requests AND server-side 3xx redirect hops BEFORE Chromium follows them,
    blocking SSRF to `file://`, loopback, private LAN, or cloud metadata endpoints,
    and optionally aborting heavy images/media/fonts/trackers to cut RAM & bandwidth by ~60%.
    """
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

    should_block_heavy = (
        settings.browser_block_heavy_assets if block_heavy_assets is None else bool(block_heavy_assets)
    )
    if should_block_heavy and not route.request.is_navigation_request():
        res_type = str(getattr(route.request, "resource_type", "") or "").lower()
        if res_type in _BLOCKED_RESOURCE_TYPES:
            await route.abort("blockedbyclient")
            return
        if _is_blocked_tracker_host(parsed.hostname or ""):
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


async def _attach_ssrf_route_guard(
    page,
    has_proxy: bool,
    *,
    block_heavy_assets: bool | None = None,
) -> None:
    """Attach `_guard_playwright_route` to all outbound requests & navigation redirects on a page."""
    host_cache: dict[str, bool] = {}
    nav_state: dict[str, int] = {"hops": 0}
    await page.route(
        "**/*",
        lambda route: _guard_playwright_route(
            route,
            has_proxy=has_proxy,
            host_cache=host_cache,
            nav_state=nav_state,
            block_heavy_assets=block_heavy_assets,
        ),
    )


_CONTENT_READY_JS = (
    "() => {"
    " if (document.readyState !== 'complete') return false;"
    " if (document.querySelector('#hprt-table,[data-testid*=\"price\"],[data-element-name*=\"room\"],.room-card')) return true;"
    " const t = (document.body && document.body.innerText) || '';"
    " return /(?:¥|￥|\\$|€|£|₽|₩|฿|CNY|USD|EUR|GBP|JPY|HKD|SGD|THB|TWD)\\s*\\d|\\d{2,}\\s*(?:元|円|руб)/.test(t);"
    "}"
)


async def _adaptive_wait_for_content(page: Any, max_wait_ms: int) -> None:
    """Wait up to `max_wait_ms` for price/room content to finish hydrating; exits early once ready
    (with a brief settle pause so late XHR callbacks still land), never exceeding `max_wait_ms`."""
    if max_wait_ms <= 0:
        return
    wait_fn = getattr(page, "wait_for_function", None)
    if callable(wait_fn):
        try:
            await wait_fn(_CONTENT_READY_JS, timeout=max_wait_ms)
            settle = min(350, max_wait_ms)
            if settle > 0:
                await page.wait_for_timeout(settle)
            return
        except Exception:
            # Timed out or mock without wait_for_function -> we already waited up to max_wait_ms
            return
    await page.wait_for_timeout(max_wait_ms)


async def _fetch_one_in_context(
    ctx,
    key: str,
    url: str,
    *,
    wait_ms: int,
    timeout_ms: int,
    has_proxy: bool,
    tab_sem: asyncio.Semaphore | None = None,
) -> RenderedPage:
    try:
        validated_url = await validate_outbound_url_async(url, has_proxy=has_proxy)
    except UnsafeUrlError as exc:
        return RenderedPage(key=key, url=url, error=str(exc))

    async def _run_tab() -> RenderedPage:
        page = await ctx.new_page()
        captured_xhr: list[dict[str, Any]] = []
        xhr_tasks: list[asyncio.Task[Any]] = []

        async def _collect_json_resp(resp) -> None:
            try:
                if len(captured_xhr) >= MAX_XHR_CAPTURE_COUNT:
                    return
                if resp.status < 200 or resp.status >= 300:
                    return
                ctype = (resp.headers or {}).get("content-type", "")
                if not _should_capture_xhr(validated_url, resp.url, ctype):
                    return
                raw_bytes = await asyncio.wait_for(resp.body(), timeout=3.0)
                if not raw_bytes or len(raw_bytes) > MAX_XHR_BODY_BYTES:
                    return
                parsed_json = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
                if isinstance(parsed_json, (dict, list)):
                    captured_xhr.append({"url": resp.url, "data": parsed_json})
            except Exception as exc:
                logger.debug("XHR body capture skipped for %s: %s", getattr(resp, "url", validated_url), exc)

        def _on_response(resp) -> None:
            if len(captured_xhr) >= MAX_XHR_CAPTURE_COUNT or len(xhr_tasks) >= MAX_XHR_CAPTURE_COUNT * 2:
                return
            try:
                if resp.status < 200 or resp.status >= 300:
                    return
                ctype = (resp.headers or {}).get("content-type", "")
                if not _should_capture_xhr(validated_url, resp.url, ctype):
                    return
            except Exception as exc:
                logger.debug("XHR response inspection skipped for %s: %s", validated_url, exc)
                return
            xhr_tasks.append(asyncio.create_task(_collect_json_resp(resp)))

        page.on("response", _on_response)
        try:
            await _attach_ssrf_route_guard(page, has_proxy=has_proxy)
            await _wait_for_host_politeness(validated_url)
            resp = await page.goto(validated_url, wait_until="domcontentloaded", timeout=timeout_ms)
            status = resp.status if resp else 200
            try:
                await page.wait_for_load_state("networkidle", timeout=7000)
            except Exception as exc:
                logger.debug("networkidle wait timed out for %s: %s", validated_url, exc)
            if wait_ms > 0:
                await _adaptive_wait_for_content(page, wait_ms)
            # Some OTA room tables (e.g., Agoda) lazy-hydrate room pricing on initial scroll
            if "agoda.com" in (page.url or "").lower():
                try:
                    await page.evaluate("window.scrollTo(0, 1400)")
                    await _adaptive_wait_for_content(page, 2000)
                except Exception as exc:
                    logger.debug("Agoda lazy-scroll wait skipped for %s: %s", validated_url, exc)
            if xhr_tasks:
                try:
                    await asyncio.wait_for(asyncio.gather(*xhr_tasks, return_exceptions=True), timeout=4.0)
                except asyncio.TimeoutError:
                    pass
            final_url = page.url
            if final_url and not final_url.startswith("about:"):
                await validate_outbound_url_async(final_url, has_proxy=has_proxy)
            html = (await page.content())[:4_000_000]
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
                    xhr_json=captured_xhr,
                )
            visible_text = (await page.inner_text("body"))[:500_000]
            return RenderedPage(
                key=key,
                url=url,
                final_url=final_url,
                status=status,
                html=html,
                visible_text=visible_text,
                title=title,
                xhr_json=captured_xhr,
            )
        except Exception as exc:
            return RenderedPage(key=key, url=url, error=str(exc), xhr_json=captured_xhr)
        finally:
            for t in xhr_tasks:
                if not t.done():
                    t.cancel()
            if xhr_tasks:
                try:
                    await asyncio.wait_for(asyncio.gather(*xhr_tasks, return_exceptions=True), timeout=4.0)
                except asyncio.TimeoutError:
                    pass
            try:
                await page.close()
            except Exception:
                pass

    if tab_sem is not None:
        async with tab_sem:
            return await _run_tab()
    return await _run_tab()


async def render_urls_in_persistent_browser(
    targets: list[tuple[str, str]],
    *,
    wait_ms: int = 3000,
    timeout_ms: int = 28000,
    locale: str = "zh-CN",
) -> dict[str, RenderedPage]:
    """Render one or multiple trusted OTA URLs with bounded tab concurrency inside MiniTrip's
    persistent Chromium profile (`data/browser_profile/`) or optional `REMOTE_CDP_URL`.
    - Reuses saved session cookies / optional user logins (Booking Genius, Agoda VIP, Ctrip/Trip.com)
      to prevent anonymous A/B price inflation.
    - Blocks heavy images/media/fonts/trackers & captures structured XHR JSON responses.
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
        raise BrowserUnavailableError(
            "未安装可选浏览器依赖 Playwright（已自动转入 L3 宿主云浏览器核验）。如需本地无头浏览器渲染，请运行 `uv sync --extra browser && uv run playwright install chromium` 或配置 `REMOTE_CDP_URL`。"
        ) from exc

    tab_sem = asyncio.Semaphore(max(1, int(settings.browser_max_concurrent_tabs or 2)))
    remote_cdp = (settings.remote_cdp_url or "").strip()
    if not remote_cdp and _is_real_playwright_callable(async_playwright) and not is_local_browser_available():
        raise BrowserUnavailableError(
            "当前运行环境未安装本地 Chromium（0ms 快速跳过并转入 L3 宿主云浏览器核验）。免浏览器协议查价不受影响；如需本地渲染可运行 `uv sync --extra browser && uv run playwright install chromium`。"
        )

    async with _browser_slot(uses_persistent_profile=not bool(remote_cdp)):
        async with async_playwright() as p:
            if remote_cdp:
                browser = await p.chromium.connect_over_cdp(remote_cdp)
                try:
                    ctx = await browser.new_context(
                        user_agent=DEFAULT_UA,
                        locale=locale,
                        viewport={"width": 1280, "height": 860},
                    )
                    saved_cookies = load_all_ota_cookies_playwright()
                    if saved_cookies:
                        try:
                            await ctx.add_cookies(saved_cookies)
                        except Exception:
                            pass
                    try:
                        pages = await asyncio.gather(
                            *(
                                _fetch_one_in_context(
                                    ctx,
                                    k,
                                    u,
                                    wait_ms=wait_ms,
                                    timeout_ms=timeout_ms,
                                    has_proxy=has_proxy,
                                    tab_sem=tab_sem,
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
            else:
                profile_dir = str(settings.resolved_browser_profile_dir)
                launch_kwargs: dict = {
                    "user_data_dir": profile_dir,
                    "headless": True,
                    "user_agent": DEFAULT_UA,
                    "locale": locale,
                    "viewport": {"width": 1280, "height": 860},
                    "args": list(LOW_MEMORY_CHROMIUM_ARGS),
                }
                if proxy_url:
                    launch_kwargs["proxy"] = {"server": proxy_url}
                ctx = await p.chromium.launch_persistent_context(**launch_kwargs)
                saved_cookies = load_all_ota_cookies_playwright()
                if saved_cookies:
                    try:
                        await ctx.add_cookies(saved_cookies)
                    except Exception:
                        pass
                try:
                    pages = await asyncio.gather(
                        *(
                            _fetch_one_in_context(
                                ctx,
                                k,
                                u,
                                wait_ms=wait_ms,
                                timeout_ms=timeout_ms,
                                has_proxy=has_proxy,
                                tab_sem=tab_sem,
                            )
                            for k, u in targets
                        )
                    )
                finally:
                    try:
                        await ctx.close()
                    except Exception:
                        pass

    gc.collect()
    return {pg.key: pg for pg in pages}


async def render_urls_in_ephemeral_browser(
    targets: list[tuple[str, str]],
    *,
    wait_ms: int = 2500,
    timeout_ms: int = 28000,
    locale: str = "zh-CN",
) -> dict[str, RenderedPage]:
    """Render arbitrary non-OTA URLs (restaurants, museum ticket pages, custom sites) inside
    a clean, cookie-free ephemeral Chromium context (or optional `REMOTE_CDP_URL`) so persistent
    OTA cookies in `data/browser_profile/` are NEVER exposed to third-party pages.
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
        raise BrowserUnavailableError(
            "未安装可选浏览器依赖 Playwright（已自动转入 L3 宿主云浏览器核验）。如需本地无头浏览器渲染，请运行 `uv sync --extra browser && uv run playwright install chromium` 或配置 `REMOTE_CDP_URL`。"
        ) from exc

    tab_sem = asyncio.Semaphore(max(1, int(settings.browser_max_concurrent_tabs or 2)))
    remote_cdp = (settings.remote_cdp_url or "").strip()
    if not remote_cdp and _is_real_playwright_callable(async_playwright) and not is_local_browser_available():
        raise BrowserUnavailableError(
            "当前运行环境未安装本地 Chromium（0ms 快速跳过并转入 L3 宿主云浏览器核验）。免浏览器协议查价不受影响；如需本地渲染可运行 `uv sync --extra browser && uv run playwright install chromium`。"
        )

    async with _browser_slot(uses_persistent_profile=False):
        async with async_playwright() as p:
            if remote_cdp:
                browser = await p.chromium.connect_over_cdp(remote_cdp)
            else:
                launch_kwargs: dict = {
                    "headless": True,
                    "args": list(LOW_MEMORY_CHROMIUM_ARGS),
                }
                if proxy_url:
                    launch_kwargs["proxy"] = {"server": proxy_url}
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
                                ctx,
                                k,
                                u,
                                wait_ms=wait_ms,
                                timeout_ms=timeout_ms,
                                has_proxy=has_proxy,
                                tab_sem=tab_sem,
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

    gc.collect()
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
    into MiniTrip's lightweight `data/ota_cookies.json` store (usable directly by zero-browser
    `curl_cffi` HTTP fast-path & remote CDP) AND sync into Playwright's persistent profile when available.
    """
    try:
        parsed = json.loads(cookies_json)
    except Exception as exc:
        raise ValueError(f"无法解析 Cookie JSON：{exc}") from exc

    cookies = normalize_playwright_cookies(parsed, default_domain=default_domain)
    if not cookies:
        raise ValueError("未在 JSON 中找到有效的 Cookie 项（需至少包含 name、value 与 domain）。")

    # 1. Always persist into lightweight JSON jar (0 RAM, works without Chromium!)
    save_ota_cookies(cookies)

    # 2. Best-effort sync into local Chromium profile when Playwright Chromium is installed
    profile_dir = str(settings.resolved_browser_profile_dir)
    synced_chromium = False
    try:
        from playwright.async_api import async_playwright

        if _is_real_playwright_callable(async_playwright) and not is_local_browser_available():
            raise RuntimeError("local chromium unavailable")

        launch_kwargs: dict = {
            "user_data_dir": profile_dir,
            "headless": True,
            "user_agent": DEFAULT_UA,
            "locale": "zh-CN",
            "viewport": {"width": 1280, "height": 860},
            "args": list(LOW_MEMORY_CHROMIUM_ARGS),
        }
        async with _browser_slot(uses_persistent_profile=True):
            async with async_playwright() as p:
                ctx = await p.chromium.launch_persistent_context(**launch_kwargs)
                try:
                    await ctx.add_cookies(cookies)
                    synced_chromium = True
                finally:
                    try:
                        await ctx.close()
                    except Exception:
                        pass
    except Exception as exc:
        logger.info("Skipped local Chromium cookie sync (lightweight cookie jar already updated): %s", exc)

    domains = sorted({c["domain"].lstrip(".") for c in cookies})
    return {
        "status": "ok",
        "imported_count": len(cookies),
        "domains": domains,
        "profile_dir": profile_dir,
        "cookies_jar_path": str(settings.resolved_ota_cookies_path),
        "synced_chromium": synced_chromium,
        "message": f"已成功导入 {len(cookies)} 条 Cookie（覆盖域名：{', '.join(domains[:6])}），后续轻量 HTTP 与浏览器查价将自动复用对应会员会话。",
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
                "再交由 Agent 调用 `session_notify(action=\"import_cookies\")`（或 CLI `minitrip session import-cookies`）一键导入即可。"
            ),
        }

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BrowserUnavailableError(
            "未安装可选浏览器依赖 Playwright。请先运行 `uv sync --extra browser && uv run playwright install chromium`。"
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

    async with _browser_slot(uses_persistent_profile=True):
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
