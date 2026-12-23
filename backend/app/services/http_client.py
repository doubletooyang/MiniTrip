from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import sys
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

from app.config import settings
from app.services.url_guard import (
    UnsafeUrlError,
    assert_peer_ip_allowed,
    is_authenticated_ota_url,
    safe_http_get,
    system_proxy_configured,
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

# --- Retry / size-cap policy for `safe_impersonated_get` -------------------------------------
HTTP_MAX_RETRIES = 2  # at most 2 retries (3 attempts) per hop for transient failures
HTTP_RETRY_BASE_DELAY = 0.6  # seconds; exponential backoff base (0.6s, 1.2s) + jitter
HTTP_RETRY_AFTER_CAP = 10.0  # never sleep longer than this for a 429 `Retry-After`
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 502, 503, 504})
DEFAULT_MAX_BODY_BYTES = 8 * 1024 * 1024  # 8 MiB; override via MINITRIP_HTTP_MAX_BODY_BYTES


class ResponseTooLargeError(RuntimeError):
    """Raised when a response body exceeds the configured size cap."""


def _max_body_bytes() -> int:
    raw = (os.environ.get("MINITRIP_HTTP_MAX_BODY_BYTES") or "").strip()
    try:
        val = int(raw) if raw else DEFAULT_MAX_BODY_BYTES
    except ValueError:
        val = DEFAULT_MAX_BODY_BYTES
    return max(64 * 1024, val)


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a `Retry-After` header (delta-seconds or HTTP-date) into seconds."""
    if not value:
        return None
    v = str(value).strip()
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(v)
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return None


def _looks_like_challenge(status: int, headers: dict[str, str], text: str) -> bool:
    """Anti-bot challenge responses (Cloudflare 503/429 etc.) must never be hammered with retries."""
    if (headers.get("cf-mitigated") or "").lower() == "challenge":
        return True
    try:
        from app.services.browser_session import detect_verification_page  # lazy: avoid import cycle

        return detect_verification_page(text or "", status)
    except Exception:
        return False


def _retry_delay_for_status(status: int, headers: dict[str, str], text: str, attempt: int) -> float | None:
    """Return the seconds to wait before retrying this response, or None if it must not be retried.
    Only 429/502/503/504 are retried (never other 4xx); 429 honours `Retry-After` up to the cap."""
    if status not in RETRYABLE_STATUS_CODES or attempt >= HTTP_MAX_RETRIES:
        return None
    if _looks_like_challenge(status, headers, text):
        return None
    backoff = HTTP_RETRY_BASE_DELAY * (2**attempt) + random.uniform(0, 0.3)
    retry_after = _parse_retry_after(headers.get("retry-after"))
    if retry_after is not None:
        if retry_after > HTTP_RETRY_AFTER_CAP:
            return None  # server asks for a long pause: give up politely instead of hammering
        return max(backoff, retry_after)
    return backoff


def _is_transient_exception(exc: BaseException) -> bool:
    """Connection errors / timeouts are transient; TLS, DNS, proxy, SSRF and size errors are not."""
    if isinstance(exc, (UnsafeUrlError, ResponseTooLargeError)):
        return False
    try:
        from curl_cffi.requests import exceptions as cex

        if isinstance(exc, (cex.SSLError, cex.CertificateVerifyError, cex.DNSError, cex.ProxyError)):
            return False
        if isinstance(exc, (cex.Timeout, cex.ConnectionError)):
            return True
    except ImportError:
        pass
    try:
        import httpx

        if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
            return True
    except ImportError:
        pass
    return isinstance(exc, (TimeoutError, ConnectionError))


def _exc_retry_delay(exc: BaseException, attempt: int) -> float | None:
    if attempt >= HTTP_MAX_RETRIES or not _is_transient_exception(exc):
        return None
    return HTTP_RETRY_BASE_DELAY * (2**attempt) + random.uniform(0, 0.3)


def _raise_if_filesize_exceeded(exc: BaseException, cap: int) -> None:
    """Map libcurl `CURLE_FILESIZE_EXCEEDED` (63, triggered by MAXFILESIZE) to ResponseTooLargeError."""
    if getattr(exc, "code", None) == 63 or "maximum file size" in str(exc).lower():
        raise ResponseTooLargeError(f"响应体超过大小上限（{cap} 字节），已中止抓取。") from exc


def _response_tuple(r: Any, fallback_url: str, cap: int) -> tuple[str, int, str, dict[str, str], str | None]:
    content = getattr(r, "content", None)
    if isinstance(content, (bytes, bytearray)) and len(content) > cap:
        raise ResponseTooLargeError(f"响应体超过大小上限（{cap} 字节），已丢弃。")
    hdrs = {str(k).lower(): str(v) for k, v in (getattr(r, "headers", None) or {}).items()}
    peer = getattr(r, "primary_ip", None)
    return (
        str(getattr(r, "url", None) or fallback_url),
        int(r.status_code),
        r.text,
        hdrs,
        str(peer) if isinstance(peer, str) and peer else None,
    )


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
    cap = _max_body_bytes()

    try:
        from curl_cffi import CurlOpt
        from curl_cffi.requests import AsyncSession, Session as SyncSession
    except ImportError:
        return await _fallback_httpx_get_with_retry(
            current_url,
            headers=req_headers,
            timeout=timeout,
            proxy_url=proxy_url,
            max_redirects=max_redirects,
            allow_private=allow_private,
            cap=cap,
        )

    # When ANY proxy is in effect (explicit, env or system), the connected peer is the proxy itself,
    # so the post-connect DNS-rebinding peer check is skipped (the proxy performs DNS).
    peer_check_has_proxy = bool(proxy_url) or system_proxy_configured()

    session_kwargs: dict[str, Any] = {"impersonate": impersonate, "timeout": timeout}
    if proxy_url:
        session_kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
    curl_options: dict[Any, Any] = {}
    # Abort transfers whose body exceeds the cap while downloading (libcurl MAXFILESIZE).
    if hasattr(CurlOpt, "MAXFILESIZE_LARGE"):
        curl_options[CurlOpt.MAXFILESIZE_LARGE] = cap
    # On Windows, libcurl/BoringSSL fails with `curl: (77)` when `certifi.where()` lives under a
    # non-ASCII directory path. `CURLSSLOPT_NATIVE_CA` (16) uses the native
    # Windows root certificate store directly with zero path-encoding failures!
    if sys.platform == "win32":
        curl_options[CurlOpt.SSL_OPTIONS] = 16
    if curl_options:
        session_kwargs["curl_options"] = curl_options

    def _hop_cookies(target_u: str) -> dict[str, str] | None:
        hop_cookies: dict[str, str] = {}
        if use_ota_cookies and is_authenticated_ota_url(target_u):
            hop_cookies.update(load_ota_cookies_for_url(target_u))
        if cookies:
            hop_cookies.update(cookies)
        return hop_cookies or None

    # ONE session is reused for every redirect hop of this logical request so `Set-Cookie` headers
    # returned by redirects (consent walls, geo redirects) are replayed on the next hop.
    # On Windows ProactorEventLoop, `curl_cffi.AsyncSession` emits warnings and spawns an extra selector
    # thread; run each validated hop via `asyncio.to_thread` using a `SyncSession` on win32
    # (single curl handle, used sequentially, never concurrently).
    if sys.platform == "win32":
        try:
            sync_sess = SyncSession(use_thread_local_curl=False, **session_kwargs)
        except TypeError:  # older curl_cffi without `use_thread_local_curl`
            sync_sess = SyncSession(**session_kwargs)

        async def _do_get(target_u: str) -> Any:
            hop_cookies = _hop_cookies(target_u)
            return await asyncio.to_thread(
                lambda: sync_sess.get(
                    target_u,
                    headers=req_headers,
                    cookies=hop_cookies,
                    allow_redirects=False,
                    timeout=timeout,
                )
            )

        async def _close() -> None:
            sync_sess.close()

    else:
        async_sess = AsyncSession(**session_kwargs)

        async def _do_get(target_u: str) -> Any:
            return await async_sess.get(
                target_u,
                headers=req_headers,
                cookies=_hop_cookies(target_u),
                allow_redirects=False,
                timeout=timeout,
            )

        async def _close() -> None:
            await async_sess.close()

    try:
        for _ in range(max_redirects + 1):
            final_u, status, text, hdrs, peer_ip = await _get_with_retry(_do_get, current_url, cap)
            assert_peer_ip_allowed(
                peer_ip, current_url, allow_private=allow_private, has_proxy=peer_check_has_proxy
            )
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
    finally:
        try:
            await _close()
        except Exception as exc:  # pragma: no cover - best effort
            logger.debug("curl_cffi session close failed: %s", exc)

    raise UnsafeUrlError(f"重定向次数过多（超过 {max_redirects} 次），已终止抓取。")


async def _get_with_retry(
    do_get: Any, target_u: str, cap: int
) -> tuple[str, int, str, dict[str, str], str | None]:
    """Run one redirect hop with bounded exponential backoff + jitter for transient failures
    (connection errors, timeouts, HTTP 502/503/504, and 429 honouring `Retry-After` up to a cap)."""
    attempt = 0
    while True:
        try:
            r = await do_get(target_u)
        except Exception as exc:
            _raise_if_filesize_exceeded(exc, cap)
            delay = _exc_retry_delay(exc, attempt)
            if delay is None:
                raise
            logger.info(
                "Transient HTTP error on %s (attempt %d/%d): %s; retrying in %.1fs",
                urlsplit(target_u).hostname, attempt + 1, HTTP_MAX_RETRIES + 1, exc, delay,
            )
            await asyncio.sleep(delay)
            attempt += 1
            continue
        result = _response_tuple(r, target_u, cap)
        delay = _retry_delay_for_status(result[1], result[3], result[2], attempt)
        if delay is None:
            return result
        logger.info(
            "HTTP %d from %s (attempt %d/%d); retrying in %.1fs",
            result[1], urlsplit(target_u).hostname, attempt + 1, HTTP_MAX_RETRIES + 1, delay,
        )
        await asyncio.sleep(delay)
        attempt += 1


async def _fallback_httpx_get_with_retry(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    proxy_url: str | None,
    max_redirects: int,
    allow_private: bool | None,
    cap: int,
) -> HttpResponse:
    """`safe_http_get` fallback (no curl_cffi) with the same retry and size-cap policy."""

    async def _do_get(target_u: str) -> Any:
        return await safe_http_get(
            target_u,
            headers=headers,
            timeout=timeout,
            proxy_url=proxy_url,
            max_redirects=max_redirects,
            allow_private=allow_private,
        )

    final_u, status, text, hdrs, _peer = await _get_with_retry(_do_get, url, cap)
    return HttpResponse(url=final_u, status_code=status, text=text, headers=hdrs)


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
