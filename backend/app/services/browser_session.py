"""Host Real-Browser Session & Cookie Helper for Antigravity & Codex.

MiniTrip v0.9.0 retired headless OTA scrapers. This module provides lightweight,
policy-compliant helpers for desktop real-browser workflows:
  - Detecting system-installed Google Chrome / Microsoft Edge (zero 800 MB Chromium download).
  - Launching a visible real browser with MiniTrip's persistent profile (`open_browser_for_login`)
    so users can voluntarily sign in for member/Black Diamond/Genius rates.
  - Opening pre-compiled deep-link URLs in the host's real Chrome/Edge (`open_urls_in_host_browser`)
    as a clean fallback for CLI agents like Codex when no built-in browser or browser MCP is attached.
  - Lightweight JSON cookie jar (`data/ota_cookies.json`) for optional Cookie-Editor imports.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.config import settings
from app.providers.base import BrowserUnavailableError
from app.services.url_guard import is_authenticated_ota_url, validate_outbound_url_async

logger = logging.getLogger(__name__)

PLATFORM_LOGIN_URLS: dict[str, str] = {
    "ctrip": "https://www.ctrip.com/",
    "trip": "https://www.trip.com/",
    "booking": "https://www.booking.com/",
    "agoda": "https://www.agoda.com/zh-cn/",
    "fliggy": "https://www.fliggy.com/",
    "qunar": "https://www.qunar.com/",
    "google": "https://www.google.com/travel/",
    "google_flights": "https://www.google.com/travel/flights",
}

_LOCAL_BROWSER_AVAILABLE: bool | None = None
_LOCAL_BROWSER_CHANNEL: str | None = None
_LOCAL_BROWSER_CHECKED_AT: float = 0.0
_NEG_CACHE_TTL_SECONDS = 60.0


def reset_browser_availability_cache() -> None:
    global _LOCAL_BROWSER_AVAILABLE, _LOCAL_BROWSER_CHANNEL, _LOCAL_BROWSER_CHECKED_AT
    _LOCAL_BROWSER_AVAILABLE = None
    _LOCAL_BROWSER_CHANNEL = None
    _LOCAL_BROWSER_CHECKED_AT = 0.0


def resolve_proxy_url() -> str | None:
    raw = (
        settings.http_proxy_url
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or ""
    ).strip()
    return raw or None


def has_graphical_display() -> bool:
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def detect_system_browser_binary() -> tuple[str | None, str | None]:
    """Return `(channel, executable_path)` for system Google Chrome or Microsoft Edge."""
    if sys.platform == "win32":
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", "")
        chrome_bins = [
            Path(prog) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(prog86) / "Google" / "Chrome" / "Application" / "chrome.exe",
            *([Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"] if local_app else []),
        ]
        for p in chrome_bins:
            if p.is_file():
                return "chrome", str(p)
        edge_bins = [
            Path(prog86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(prog) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
        for p in edge_bins:
            if p.is_file():
                return "msedge", str(p)
        return None, None
    if sys.platform == "darwin":
        mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if mac_chrome.is_file():
            return "chrome", str(mac_chrome)
        mac_edge = Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")
        if mac_edge.is_file():
            return "msedge", str(mac_edge)
        return None, None
    for cand in ("google-chrome", "google-chrome-stable"):
        found = shutil.which(cand)
        if found:
            return "chrome", found
    for cand in ("microsoft-edge", "microsoft-edge-stable"):
        found = shutil.which(cand)
        if found:
            return "msedge", found
    return None, None


def _detect_system_browser_channel() -> str | None:
    channel, _ = detect_system_browser_binary()
    return channel


def _preferred_playwright_channel() -> str | None:
    is_local_browser_available()
    return _LOCAL_BROWSER_CHANNEL


def is_local_browser_available() -> bool:
    """0ms cached probe checking whether optional `playwright` + Chromium or Chrome/Edge exist."""
    global _LOCAL_BROWSER_AVAILABLE, _LOCAL_BROWSER_CHANNEL, _LOCAL_BROWSER_CHECKED_AT
    now_mono = time.monotonic()
    if _LOCAL_BROWSER_AVAILABLE is True:
        return True
    if _LOCAL_BROWSER_AVAILABLE is False and (now_mono - _LOCAL_BROWSER_CHECKED_AT) < _NEG_CACHE_TTL_SECONDS:
        return False

    spec = importlib.util.find_spec("playwright")
    if spec is None:
        _LOCAL_BROWSER_AVAILABLE = False
        _LOCAL_BROWSER_CHANNEL = None
        _LOCAL_BROWSER_CHECKED_AT = now_mono
        return False

    channel = _detect_system_browser_channel()
    if channel:
        _LOCAL_BROWSER_AVAILABLE = True
        _LOCAL_BROWSER_CHANNEL = channel
        _LOCAL_BROWSER_CHECKED_AT = now_mono
        return True

    home = Path.home()
    search_dirs: list[Path] = []
    env_path = (os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if env_path and env_path != "0":
        search_dirs.append(Path(env_path))
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            search_dirs.append(Path(local_app) / "ms-playwright")
        search_dirs.append(home / "AppData" / "Local" / "ms-playwright")
    elif sys.platform == "darwin":
        search_dirs.append(home / "Library" / "Caches" / "ms-playwright")
    else:
        search_dirs.append(home / ".cache" / "ms-playwright")

    found = False
    for d in search_dirs:
        try:
            if d.is_dir() and any(p.is_dir() and p.name.startswith("chromium") for p in d.iterdir()):
                found = True
                break
        except Exception:
            continue

    _LOCAL_BROWSER_AVAILABLE = found
    _LOCAL_BROWSER_CHANNEL = None
    _LOCAL_BROWSER_CHECKED_AT = now_mono
    return found


# ---------------------------------------------------------------------------
# Lightweight OTA Cookie Jar (`data/ota_cookies.json`)
# ---------------------------------------------------------------------------

def _domain_matches(host: str, cookie_domain: str) -> bool:
    h = host.lower().rstrip(".")
    cd = cookie_domain.lower().lstrip(".").rstrip(".")
    if not h or not cd:
        return False
    return h == cd or h.endswith(f".{cd}")


def save_ota_cookies(normalized_cookies: list[dict[str, Any]]) -> list[str]:
    """Persist normalized OTA cookies into `data/ota_cookies.json`."""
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


def normalize_playwright_cookies(raw_items: Any, default_domain: str = "") -> list[dict[str, Any]]:
    """Normalize Cookie-Editor / EditThisCookie / Playwright JSON cookie objects."""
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
    """Import exported browser cookies into `data/ota_cookies.json`."""
    try:
        parsed = json.loads(cookies_json)
    except Exception as exc:
        raise ValueError(f"无法解析 Cookie JSON：{exc}") from exc

    cookies = normalize_playwright_cookies(parsed, default_domain=default_domain)
    if not cookies:
        raise ValueError("未在 JSON 中找到有效的 Cookie 项（需至少包含 name、value 与 domain）。")

    save_ota_cookies(cookies)
    domains = sorted({c["domain"].lstrip(".") for c in cookies})
    return {
        "status": "ok",
        "imported_count": len(cookies),
        "domains": domains,
        "profile_dir": str(settings.resolved_browser_profile_dir),
        "cookies_jar_path": str(settings.resolved_ota_cookies_path),
        "synced_chromium": False,
        "message": f"已成功导入 {len(cookies)} 条 Cookie（覆盖域名：{', '.join(domains[:6])}）。",
    }


async def open_urls_in_host_browser(
    urls: list[str],
    *,
    cdp_port: int | None = None,
) -> dict[str, Any]:
    """Open pre-compiled OTA URLs directly in the user's real desktop Chrome/Edge.
    Useful for Codex / CLI Agents that do not ship a built-in browser: opens the real
    desktop browser (optionally exposing a localhost CDP debugging port so Chrome DevTools
    MCP or Playwright MCP can attach to the live tabs without headless bot detection).
    """
    if not has_graphical_display():
        return {
            "status": "headless_server",
            "message": "当前环境无桌面图形界面，无法拉起宿主真浏览器。请改用支持内置浏览器或远程 CDP 的宿主。",
        }
    clean_urls: list[str] = []
    proxy = resolve_proxy_url()
    for raw in urls[:6]:
        u = str(raw or "").strip()
        if not u:
            continue
        if "://" not in u:
            u = f"https://{u}"
        await validate_outbound_url_async(u, has_proxy=bool(proxy))
        clean_urls.append(u)
    if not clean_urls:
        raise ValueError("至少需要提供 1 个有效的 http/https 链接。")

    channel, bin_path = detect_system_browser_binary()
    if not bin_path:
        raise BrowserUnavailableError("未检测到本机 Chrome 或 Edge 浏览器，请先安装 Google Chrome 或 Microsoft Edge。")

    cmd = [bin_path]
    if cdp_port is not None and 1024 <= int(cdp_port) <= 65535:
        profile_dir = str(settings.resolved_browser_profile_dir)
        cmd.extend([f"--remote-debugging-port={int(cdp_port)}", f"--user-data-dir={profile_dir}"])
    cmd.extend(clean_urls)

    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(sys.platform != "win32"),
    )
    return {
        "status": "ok",
        "browser": channel,
        "binary": bin_path,
        "urls": clean_urls,
        "cdp_endpoint": f"http://127.0.0.1:{int(cdp_port)}" if cdp_port else None,
        "message": f"已在宿主真实 {channel} 浏览器中打开 {len(clean_urls)} 个查价页面。",
    }


async def open_browser_for_login(platform_or_url: str, wait_seconds: int = 120) -> dict:
    """Launch the user's visible real Chrome/Edge sharing MiniTrip's persistent profile
    (`data/browser_profile/`) so the user can sign in once for member/Black Diamond/Genius rates.
    Uses Playwright when installed, or falls back directly to spawning the system Chrome/Edge binary.
    """
    if not has_graphical_display():
        return {
            "status": "headless_server",
            "profile_dir": str(settings.resolved_browser_profile_dir),
            "message": (
                "当前运行在无桌面图形界面环境，无法弹出本地浏览器窗口。"
                "如需复用会员态，可用 `session_notify(action=\"import_cookies\")` 导入 Cookie JSON。"
            ),
        }

    raw = (platform_or_url or "ctrip").strip()
    if raw.lower() in PLATFORM_LOGIN_URLS:
        target_url = PLATFORM_LOGIN_URLS[raw.lower()]
    else:
        target_url = raw if "://" in raw else f"https://{raw}"
        await validate_outbound_url_async(target_url, has_proxy=bool(resolve_proxy_url()))

    profile_dir = str(settings.resolved_browser_profile_dir)
    try:
        from playwright.async_api import async_playwright

        channel = _preferred_playwright_channel()
        proxy_url = resolve_proxy_url()
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": profile_dir,
            "headless": False,
            "locale": "zh-CN",
            "viewport": {"width": 1280, "height": 860},
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if channel:
            launch_kwargs["channel"] = channel
        if proxy_url:
            launch_kwargs["proxy"] = {"server": proxy_url}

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
                "已保存本地真实浏览器会话（后续浏览器核价可复用登录态与会员价）。"
                if closed_by_user
                else f"已等待 {wait_seconds} 秒并保存当前浏览器会话。"
            ),
        }
    except ImportError:
        opened = await open_urls_in_host_browser([target_url], cdp_port=9222)
        return {
            "status": "ok",
            "url": target_url,
            "profile_dir": profile_dir,
            "closed_by_user": False,
            "cdp_endpoint": opened.get("cdp_endpoint"),
            "message": "已直接用本机真实浏览器打开登录页（开启 9222 本地调试端口供 Codex / Chrome DevTools MCP 复用）。",
        }
