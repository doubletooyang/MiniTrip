from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from app.config import settings
from app.services.url_guard import (
    UnsafeUrlError,
    is_authenticated_ota_url,
    safe_http_get,
    validate_outbound_url_async,
)

logger = logging.getLogger(__name__)

DEFAULT_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,ja;q=0.7",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

_GOOGLE_PROBE_CACHE: dict[str, tuple[float, bool]] = {}
_GOOGLE_PROBE_TTL_SECONDS = 300.0


@dataclass
class HttpResponse:
    url: str
    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)


def _domain_matches(host: str, cookie_domain: str) -> bool:
    h = host.lower().rstrip(".")
    cd = cookie_domain.lower().lstrip(".").rstrip(".")
    if not h or not cd:
        return False
    return h == cd or h.endswith(f".{cd}")


def save_ota_cookies(normalized_cookies: list[dict[str, Any]]) -> list[str]:
    """Persist normalized OTA cookies into a lightweight JSON store (`data/ota_cookies.json`)
    so zero-browser `curl_cffi` HTTP fast-path and remote CDP sessions can reuse member sessions
    without ever launching a local Chromium binary.
    """
    path = settings.resolved_ota_cookies_path
    existing: list[dict[str, Any]] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                existing = [c for c in raw if isinstance(c, dict)]
        except Exception:
            existing = []

    now = time.time()
    merged_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in existing + normalized_cookies:
        name = str(item.get("name") or "").strip()
        domain = str(item.get("domain") or "").strip().lower()
        cpath = str(item.get("path") or "/")
        if not name or not domain:
            continue
        exp = item.get("expires")
        if isinstance(exp, (int, float)) and 0 < exp < now:
            continue
        merged_by_key[(domain, cpath, name)] = dict(item)

    final_list = list(merged_by_key.values())
    path.write_text(json.dumps(final_list, ensure_ascii=False, indent=2), encoding="utf-8")
    return sorted({c["domain"].lstrip(".") for c in final_list})


def load_ota_cookies_for_url(url: str) -> dict[str, str]:
    """Return unexpired `{name: value}` cookies matching `url` strictly for trusted OTA domains."""
    if not is_authenticated_ota_url(url):
        return {}
    path = settings.resolved_ota_cookies_path
    if not path.is_file():
        return {}
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        req_path = parsed.path or "/"
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return {}
    except Exception:
        return {}

    now = time.time()
    out: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        domain = str(item.get("domain") or "").strip()
        cpath = str(item.get("path") or "/")
        if not name or not domain:
            continue
        exp = item.get("expires")
        if isinstance(exp, (int, float)) and 0 < exp < now:
            continue
        if _domain_matches(host, domain) and req_path.startswith(cpath):
            out[name] = str(item.get("value") if item.get("value") is not None else "")
    return out


def load_all_ota_cookies_playwright() -> list[dict[str, Any]]:
    """Return all unexpired saved OTA cookies in Playwright `context.add_cookies()` format."""
    path = settings.resolved_ota_cookies_path
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
    except Exception:
        return []
    now = time.time()
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        exp = item.get("expires")
        if isinstance(exp, (int, float)) and 0 < exp < now:
            continue
        if item.get("name") and item.get("domain"):
            out.append(item)
    return out


async def safe_impersonated_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    timeout: float = 18.0,
    proxy_url: str | None = None,
    max_redirects: int = 5,
    allow_private: bool | None = None,
    use_ota_cookies: bool = False,
    impersonate: str = "chrome",
) -> HttpResponse:
    """Perform an SSRF-safe async HTTP GET with real Chrome TLS/HTTP2 fingerprint impersonation
    via `curl_cffi`, manually validating the initial URL and EVERY 3xx redirect hop.
    Falls back cleanly to `safe_http_get` if `curl_cffi` is unavailable.
    """
    current_url = await validate_outbound_url_async(
        url, allow_private=allow_private, has_proxy=bool(proxy_url)
    )
    req_headers = dict(DEFAULT_BROWSER_HEADERS)
    if headers:
        req_headers.update(headers)

    try:
        from curl_cffi import CurlOpt
        from curl_cffi.requests import AsyncSession, Session as SyncSession
    except ImportError:
        resp = await safe_http_get(
            current_url,
            headers=req_headers,
            timeout=timeout,
            proxy_url=proxy_url,
            max_redirects=max_redirects,
            allow_private=allow_private,
        )
        return HttpResponse(
            url=str(resp.url),
            status_code=int(resp.status_code),
            text=resp.text,
            headers={k.lower(): v for k, v in resp.headers.items()},
        )

    session_kwargs: dict[str, Any] = {"impersonate": impersonate, "timeout": timeout}
    if proxy_url:
        session_kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
    # On Windows, libcurl/BoringSSL fails with `curl: (77)` when `certifi.where()` lives under a
    # non-ASCII directory (e.g. `D:\旅游工具\...`). `CURLSSLOPT_NATIVE_CA` (16) uses the native
    # Windows root certificate store directly with zero path-encoding failures!
    if sys.platform == "win32":
        session_kwargs["curl_options"] = {CurlOpt.SSL_OPTIONS: 16}

    # On Windows ProactorEventLoop, `curl_cffi.AsyncSession` emits warnings and spawns an extra selector
    # thread; run each validated hop cleanly via `asyncio.to_thread` using `SyncSession` on win32.
    if sys.platform == "win32":
        def _sync_hop(target_u: str, hop_cookies: dict[str, str] | None):
            with SyncSession(**session_kwargs) as sess:
                r = sess.get(
                    target_u,
                    headers=req_headers,
                    cookies=hop_cookies or None,
                    allow_redirects=False,
                    timeout=timeout,
                )
                return str(r.url or target_u), int(r.status_code), r.text, {str(k).lower(): str(v) for k, v in (r.headers or {}).items()}

        for _ in range(max_redirects + 1):
            hop_cookies: dict[str, str] = {}
            if use_ota_cookies and is_authenticated_ota_url(current_url):
                hop_cookies.update(load_ota_cookies_for_url(current_url))
            if cookies:
                hop_cookies.update(cookies)
            final_u, status, text, hdrs = await asyncio.to_thread(_sync_hop, current_url, hop_cookies or None)
            if status in (301, 302, 303, 307, 308):
                loc = hdrs.get("location")
                if not loc:
                    return HttpResponse(url=final_u, status_code=status, text=text, headers=hdrs)
                next_url = urljoin(current_url, loc)
                current_url = await validate_outbound_url_async(
                    next_url, allow_private=allow_private, has_proxy=bool(proxy_url)
                )
                continue
            return HttpResponse(url=final_u, status_code=status, text=text, headers=hdrs)
        raise UnsafeUrlError(f"重定向次数过多（超过 {max_redirects} 次），已终止抓取。")

    async with AsyncSession(**session_kwargs) as session:
        for _ in range(max_redirects + 1):
            hop_cookies: dict[str, str] = {}
            if use_ota_cookies and is_authenticated_ota_url(current_url):
                hop_cookies.update(load_ota_cookies_for_url(current_url))
            if cookies:
                hop_cookies.update(cookies)

            resp = await session.get(
                current_url,
                headers=req_headers,
                cookies=hop_cookies or None,
                allow_redirects=False,
                timeout=timeout,
            )
            hdrs = {str(k).lower(): str(v) for k, v in (resp.headers or {}).items()}
            status = int(resp.status_code)
            if status in (301, 302, 303, 307, 308):
                loc = hdrs.get("location")
                if not loc:
                    return HttpResponse(url=str(resp.url or current_url), status_code=status, text=resp.text, headers=hdrs)
                next_url = urljoin(current_url, loc)
                current_url = await validate_outbound_url_async(
                    next_url, allow_private=allow_private, has_proxy=bool(proxy_url)
                )
                continue
            return HttpResponse(
                url=str(resp.url or current_url),
                status_code=status,
                text=resp.text,
                headers=hdrs,
            )

    raise UnsafeUrlError(f"重定向次数过多（超过 {max_redirects} 次），已终止抓取。")


async def probe_google_reachable(proxy_url: str | None = None, *, timeout: float = 2.5) -> bool:
    """Fast TTL-cached check of whether `www.google.com` is reachable from the current network
    (distinguishes overseas cloud Agent VMs like Meta Muse / Dots / Duet vs mainland China direct networks).
    """
    cache_key = proxy_url or "__direct__"
    now = time.monotonic()
    cached = _GOOGLE_PROBE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _GOOGLE_PROBE_TTL_SECONDS:
        return cached[1]

    ok = False
    try:
        resp = await safe_impersonated_get(
            "https://www.google.com/generate_204",
            timeout=timeout,
            proxy_url=proxy_url,
            max_redirects=1,
        )
        ok = resp.status_code in (200, 204, 301, 302)
    except Exception:
        ok = False

    _GOOGLE_PROBE_CACHE[cache_key] = (now, ok)
    return ok
