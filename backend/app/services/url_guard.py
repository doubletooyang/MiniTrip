from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

from app.config import settings


class UnsafeUrlError(ValueError):
    """Raised when an outbound monitoring/scraping URL violates SSRF or scheme policy."""


# Trusted travel OTA domains that may reuse the user's persistent logged-in Chromium profile
# (`data/browser_profile/`) to obtain member/Genius rates. Arbitrary third-party URLs default
# to an isolated, cookie-free ephemeral browser context.
AUTHENTICATED_OTA_DOMAINS: tuple[str, ...] = (
    "booking.com",
    "trip.com",
    "agoda.com",
    "ctrip.com",
    "fliggy.com",
    "qunar.com",
    "klook.com",
    "google.com",
    "expedia.com",
    "hotels.com",
    "airbnb.com",
)

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
}

_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".arpa")

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    return False


def is_authenticated_ota_url(url: str) -> bool:
    """Return True only for known travel OTA domains (or user-configured allowlist)."""
    try:
        host = (urlsplit((url or "").strip()).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    if not host:
        return False

    extra_domains = [
        d.strip().lower().lstrip(".")
        for d in (getattr(settings, "authenticated_browser_domains", "") or "").split(",")
        if d.strip()
    ]
    for dom in (*AUTHENTICATED_OTA_DOMAINS, *extra_domains):
        if host == dom or host.endswith(f".{dom}"):
            return True
    return False


def validate_url_scheme_only(url: str) -> str:
    """Fast synchronous check that a URL uses http/https with a valid hostname."""
    raw = (url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise UnsafeUrlError("无效的监控链接：URL 为空或包含非法控制字符。")
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError(f"出于安全限制，监控链接仅允许 http/https 协议，已拒绝 `{scheme or 'empty'}://`。")
    if not parsed.hostname:
        raise UnsafeUrlError("无效的监控链接：缺少有效域名或主机名。")
    return raw


def validate_outbound_url(
    url: str,
    *,
    allow_private: bool | None = None,
    has_proxy: bool = False,
) -> str:
    """Validate that an outbound URL is http/https and does not resolve to loopback,
    private LAN, link-local, or cloud metadata addresses (SSRF protection).
    """
    raw = validate_url_scheme_only(url)
    allow_priv = settings.allow_private_watch_urls if allow_private is None else allow_private
    if allow_priv:
        return raw

    parsed = urlsplit(raw)
    host = (parsed.hostname or "").strip().lower().rstrip(".")

    if host in _BLOCKED_HOSTNAMES or any(host.endswith(suf) for suf in _BLOCKED_SUFFIXES):
        raise UnsafeUrlError(
            f"出于安全防护（SSRF），已禁止访问本机或内网域名 `{host}`（如需内网测试可设置 ALLOW_PRIVATE_WATCH_URLS=true）。"
        )

    # 1. Check literal IP addresses first (catches 127.0.0.1, 169.254.169.254, [::1], 192.168.x.x, etc.)
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise UnsafeUrlError(
                f"出于安全防护（SSRF），已禁止访问私网/回环/元数据 IP `{host}`。"
            )
        return raw

    # 2. Resolve DNS and verify every returned IP is globally routable
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        # When an explicit HTTP proxy is configured, allow local DNS lookup failure ONLY
        # for explicitly trusted public OTA domains (e.g. Google/Booking behind local DNS pollution).
        # Unknown third-party hostnames ALWAYS fail closed so proxy-internal hosts cannot be probed.
        if has_proxy and is_authenticated_ota_url(raw):
            return raw
        raise UnsafeUrlError(f"无法解析目标域名 `{host}`：{exc}") from exc

    if not infos:
        raise UnsafeUrlError(f"目标域名 `{host}` 未返回有效 IP 地址。")

    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0] if sockaddr else ""
        if not ip_str:
            continue
        # Strip IPv6 zone index if present (e.g. fe80::1%eth0)
        ip_clean = ip_str.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_clean)
        except ValueError:
            continue
        if _is_disallowed_ip(ip_obj):
            raise UnsafeUrlError(
                f"出于安全防护（SSRF），目标域名 `{host}` 解析到了受限内网/回环地址（{ip_clean}），已拦截访问。"
            )

    return raw


async def validate_outbound_url_async(
    url: str,
    *,
    allow_private: bool | None = None,
    has_proxy: bool = False,
) -> str:
    """Async wrapper running DNS lookup in a worker thread so the event loop stays responsive."""
    return await asyncio.to_thread(
        validate_outbound_url,
        url,
        allow_private=allow_private,
        has_proxy=has_proxy,
    )


async def safe_http_get(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float = 20.0,
    proxy_url: str | None = None,
    max_redirects: int = 5,
    allow_private: bool | None = None,
) -> httpx.Response:
    """Perform an async HTTP GET while manually validating the initial URL and EVERY
    3xx redirect hop against SSRF rules before following it.
    """
    current_url = await validate_outbound_url_async(
        url, allow_private=allow_private, has_proxy=bool(proxy_url)
    )
    client_kwargs: dict = {"follow_redirects": False, "timeout": timeout, "headers": headers}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    async with httpx.AsyncClient(**client_kwargs) as client:
        for _ in range(max_redirects + 1):
            resp = await client.get(current_url)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    return resp
                next_url = str(httpx.URL(current_url).join(loc))
                current_url = await validate_outbound_url_async(
                    next_url, allow_private=allow_private, has_proxy=bool(proxy_url)
                )
                continue
            return resp

    raise UnsafeUrlError(f"重定向次数过多（超过 {max_redirects} 次），已终止抓取。")
