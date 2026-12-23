from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import urllib.request
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import settings

logger = logging.getLogger(__name__)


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
    """Return True only for known travel OTA domains (or user-configured allowlist).
    Rejects backslash authority confusion (`https://evil.com\\.booking.com`) and userinfo tricks.
    """
    raw = (url or "").strip()
    if not raw or "\\" in raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False
    try:
        parsed = urlsplit(raw)
        if parsed.username is not None or parsed.password is not None:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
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
    """Fast synchronous check that a URL uses http/https with a valid hostname and no backslashes."""
    raw = (url or "").strip()
    if not raw or "\\" in raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise UnsafeUrlError("无效的监控链接：URL 为空或包含非法控制字符/反斜杠。")
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError(f"出于安全限制，监控链接仅允许 http/https 协议，已拒绝 `{scheme or 'empty'}://`。")
    if not parsed.hostname:
        raise UnsafeUrlError("无效的监控链接：缺少有效域名或主机名。")
    return raw


def _strip_common_web_prefix(host: str) -> str:
    h = (host or "").strip().lower().rstrip(".")
    for prefix in ("www.", "m.", "mobile."):
        if h.startswith(prefix) and h.count(".") >= 2:
            return h[len(prefix) :]
    return h


def validate_verified_quote_source_url(
    url: str,
    *,
    allowed_urls: list[str | None] | None = None,
    allow_known_ota: bool = True,
) -> str:
    """Strictly validate a host-verified quote `source_url` to prevent phishing link injection:
    - Must be valid http/https without backslashes, control characters, or `@` userinfo tricks.
    - Must not target loopback/private/internal hosts or literal IP addresses.
    - Hostname must strictly match an authorized host already associated with the watch
      (exact host, `www.`/`m.` twin, or subdomain of the watch's exact host — NEVER collapsing
      public suffixes like `.github.io` or `.com.br`), OR (for standard travel categories)
      a trusted OTA domain (`google.com` restricted strictly to `/travel/` paths).
    """
    raw = validate_url_scheme_only(url)
    parsed = urlsplit(raw)
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeUrlError("核验报价链接禁止包含用户名/密码凭据（防止伪装域名钓鱼）。")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    path = (parsed.path or "").lower()
    if not settings.allow_private_watch_urls:
        if host in _BLOCKED_HOSTNAMES or any(host.endswith(suf) for suf in _BLOCKED_SUFFIXES):
            raise UnsafeUrlError(f"核验报价链接指向受限本机/内网域名 `{host}`，已拒绝。")
        try:
            literal_ip = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            raise UnsafeUrlError(f"核验报价链接禁止直接使用 IP 地址 `{host}`，请使用正规平台域名链接。")

    allowed_hosts: set[str] = set()
    allowed_twins: set[str] = set()
    for candidate in allowed_urls or []:
        if not candidate or not isinstance(candidate, str) or "\\" in candidate:
            continue
        try:
            c_parsed = urlsplit(candidate.strip())
            if c_parsed.username is not None or c_parsed.password is not None:
                continue
            c_host = (c_parsed.hostname or "").strip().lower().rstrip(".")
        except Exception:
            c_host = ""
        if c_host:
            allowed_hosts.add(c_host)
            allowed_twins.add(_strip_common_web_prefix(c_host))

    host_twin = _strip_common_web_prefix(host)
    if (
        host in allowed_hosts
        or host_twin in allowed_twins
        or any(host.endswith(f".{ah}") for ah in allowed_hosts)
    ):
        # Even if `google.com` appeared in `allowed_urls`, still forbid Google redirector / Sites phishing
        if host == "google.com" or host.endswith(".google.com"):
            if host not in ("google.com", "www.google.com") or not path.startswith("/travel/"):
                raise UnsafeUrlError("Google 核验链接仅允许 `google.com/travel/...` 路径，已拒绝重定向或非旅行页面。")
        return raw

    if allow_known_ota and is_authenticated_ota_url(raw):
        if host == "google.com" or host.endswith(".google.com"):
            if host not in ("google.com", "www.google.com") or not path.startswith("/travel/"):
                raise UnsafeUrlError("Google 核验链接仅允许 `google.com/travel/...` 路径，已拒绝重定向或非旅行页面。")
        return raw

    raise UnsafeUrlError(
        f"核验报价链接域名 `{host}` 不在该监控目标站点或可信 OTA 平台白名单内，已拒绝写入以防钓鱼链接注入。"
    )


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


# ---------------------------------------------------------------------------
# DNS-rebinding (TOCTOU) defence
# ---------------------------------------------------------------------------
# `validate_outbound_url` resolves the hostname, but the HTTP client later resolves it AGAIN when it
# connects. A malicious DNS server can answer the first lookup with a public IP and the second one
# with 127.0.0.1 / 169.254.169.254 ("DNS rebinding"). We close that window in two layers:
#   1. `safe_http_get` (httpx) pins the connection: a wrapped httpcore network backend resolves the
#      host itself, rejects any disallowed address, and connects to the validated IP literal
#      (TLS SNI / certificate verification still use the original hostname).
#   2. After every response we check the actual connected peer address (httpx `network_stream`
#      extension, curl_cffi `primary_ip`) with `assert_peer_ip_allowed` and discard the response
#      when it points at a private/loopback/metadata address.
# Both layers are skipped when an HTTP proxy is in use (the proxy performs DNS and the peer is the
# proxy itself) or when ALLOW_PRIVATE_WATCH_URLS is enabled.


def system_proxy_configured() -> bool:
    """True when an env/system HTTP proxy is configured (httpx/urllib/libcurl may route through it)."""
    try:
        return bool(urllib.request.getproxies())
    except Exception:
        return True  # unknown -> assume a proxy so peer-IP checks never block a local proxy


def assert_peer_ip_allowed(
    peer_ip: str | None,
    url: str,
    *,
    allow_private: bool | None = None,
    has_proxy: bool = False,
) -> None:
    """Raise `UnsafeUrlError` if the actually-connected peer IP is loopback/private/metadata.
    No-op when the peer is unknown, a proxy is used, or private targets are explicitly allowed.
    """
    allow_priv = settings.allow_private_watch_urls if allow_private is None else allow_private
    if allow_priv or has_proxy or not peer_ip:
        return
    ip_clean = str(peer_ip).strip().strip("[]").split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(ip_clean)
    except ValueError:
        return
    if _is_disallowed_ip(ip_obj):
        host = (urlsplit(url).hostname or "").lower()
        raise UnsafeUrlError(
            f"出于安全防护（SSRF/DNS 重绑定），目标域名 `{host}` 实际连接到了受限内网/回环地址（{ip_clean}），已丢弃响应。"
        )


def _resolve_safe_ips(host: str, port: int) -> list[str]:
    """Resolve `host` and return its addresses, failing closed if ANY address is disallowed."""
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if _is_disallowed_ip(literal):
            raise UnsafeUrlError(f"出于安全防护（SSRF），已禁止连接私网/回环/元数据 IP `{host}`。")
        return [str(literal)]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeUrlError(f"无法解析目标域名 `{host}`：{exc}") from exc
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = (sockaddr[0] if sockaddr else "") or ""
        ip_clean = ip_str.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_clean)
        except ValueError:
            continue
        if _is_disallowed_ip(ip_obj):
            raise UnsafeUrlError(
                f"出于安全防护（SSRF/DNS 重绑定），目标域名 `{host}` 连接前解析到了受限内网/回环地址（{ip_clean}），已拦截。"
            )
        if ip_clean not in ips:
            ips.append(ip_clean)
    if not ips:
        raise UnsafeUrlError(f"目标域名 `{host}` 未返回有效 IP 地址。")
    return ips


try:  # httpcore ships with httpx; guard anyway so a missing/renamed API never breaks imports
    import httpcore as _httpcore

    class _PinnedDNSBackend(_httpcore.AsyncNetworkBackend):
        """httpcore network backend that resolves + validates the hostname at CONNECT time and
        connects to the validated IP literal, removing the DNS-rebinding window."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            ips = await asyncio.to_thread(_resolve_safe_ips, str(host), int(port))
            last_exc: BaseException | None = None
            for ip in ips:
                try:
                    return await self._inner.connect_tcp(
                        ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                    )
                except Exception as exc:  # try the next validated address (e.g. IPv6 unreachable)
                    last_exc = exc
            assert last_exc is not None
            raise last_exc

        async def connect_unix_socket(self, path, timeout=None, socket_options=None):
            raise UnsafeUrlError("出于安全防护，禁止通过 Unix Socket 发起外部抓取。")

        async def sleep(self, seconds: float) -> None:
            await self._inner.sleep(seconds)

except Exception:  # pragma: no cover - defensive
    _PinnedDNSBackend = None  # type: ignore[assignment,misc]


def _build_pinned_transport() -> httpx.AsyncHTTPTransport | None:
    """Return an httpx transport whose connection pool uses `_PinnedDNSBackend`, or None if the
    installed httpx/httpcore layout is unexpected (callers then fall back to the post-connect check)."""
    if _PinnedDNSBackend is None:
        return None
    try:
        transport = httpx.AsyncHTTPTransport()
        pool = getattr(transport, "_pool", None)
        if pool is None or not hasattr(pool, "_network_backend"):
            return None
        pool._network_backend = _PinnedDNSBackend(pool._network_backend)
        return transport
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("DNS pinning transport unavailable, relying on post-connect peer check: %s", exc)
        return None


def _response_peer_ip(resp: Any) -> str | None:
    """Best-effort extraction of the connected peer IP from an httpx response."""
    try:
        stream = (getattr(resp, "extensions", None) or {}).get("network_stream")
        if stream is None:
            return None
        addr = stream.get_extra_info("server_addr")
        if isinstance(addr, (tuple, list)) and addr:
            return str(addr[0])
    except Exception:
        return None
    return None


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
    allow_priv = settings.allow_private_watch_urls if allow_private is None else allow_private
    client_kwargs: dict = {"follow_redirects": False, "timeout": timeout, "headers": headers}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url
    # Environment/system proxies are honoured by httpx only when no explicit transport is passed,
    # so pin DNS only for genuinely direct connections.
    direct = not proxy_url and not system_proxy_configured()
    if direct and not allow_priv:
        pinned = _build_pinned_transport()
        if pinned is not None:
            client_kwargs["transport"] = pinned

    async with httpx.AsyncClient(**client_kwargs) as client:
        for _ in range(max_redirects + 1):
            resp = await client.get(current_url)
            if direct:
                assert_peer_ip_allowed(_response_peer_ip(resp), current_url, allow_private=allow_private)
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
