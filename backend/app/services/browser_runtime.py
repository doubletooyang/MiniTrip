"""Browser runtime detector & execution guidance for high-capability Agents (Antigravity & Codex).

MiniTrip v0.9.0 is 100% Browser-Only (zero brittle headless OTA scrapers):
  1. Host Agent's built-in browser (e.g., Antigravity `browser` subagent) — first choice
     for interactive sessions and direct deep-link verification.
  2. Host Real Browser via MCP / CLI (ideal for Codex, Claude Code, Cursor, or unattended
     background schedules): Chrome DevTools MCP (`chrome-devtools-mcp`), Playwright MCP,
     `agent-browser`, or attaching to the user's real Chrome/Edge over CDP.
  3. Mobile App screenshot fallback (`source_type="app_screenshot"`) when prices are
     App-exclusive (e.g., Ctrip Black Diamond / airline app coupons) or behind a login/CAPTCHA wall.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any


def _file_contains_any(path: Path, needles: tuple[str, ...]) -> bool:
    try:
        if not path.is_file():
            return False
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
        return any(n in text for n in needles)
    except Exception:
        return False


def _detect_chrome_devtools_mcp_configured() -> bool:
    """Check common Antigravity, Codex, Claude Code, and Cursor MCP configs for chrome-devtools MCP."""
    home = Path.home()
    if (home / ".gemini" / "antigravity" / "mcp" / "chrome-devtools").is_dir():
        return True
    if (home / ".gemini" / "config" / "plugins" / "chrome-devtools-plugin").is_dir():
        return True
    # Codex config.toml (`~/.codex/config.toml`)
    if _file_contains_any(home / ".codex" / "config.toml", ("chrome-devtools", "chrome_devtools")):
        return True
    json_candidates = [
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".gemini" / "antigravity" / "mcp_config.json",
        home / ".claude.json",
        home / ".cursor" / "mcp.json",
    ]
    for cfg_path in json_candidates:
        try:
            if not cfg_path.is_file():
                continue
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            servers = raw.get("mcpServers") if isinstance(raw, dict) else None
            if isinstance(servers, dict) and any(
                "chrome-devtools" in k.lower() or "chrome_devtools" in k.lower() for k in servers
            ):
                return True
        except Exception:
            continue
    return False


def _detect_playwright_mcp_configured() -> bool:
    home = Path.home()
    if _file_contains_any(home / ".codex" / "config.toml", ("playwright",)):
        return True
    for cfg_path in (home / ".claude.json", home / ".cursor" / "mcp.json"):
        try:
            if not cfg_path.is_file():
                continue
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            servers = raw.get("mcpServers") if isinstance(raw, dict) else None
            if isinstance(servers, dict) and any("playwright" in k.lower() for k in servers):
                return True
        except Exception:
            continue
    return False


def detect_host_real_browser() -> str | None:
    """Return the local desktop Chrome/Edge binary name if installed (for Codex real-browser fallback)."""
    if sys.platform == "win32":
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", "")
        chrome_bins = [
            Path(prog) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(prog86) / "Google" / "Chrome" / "Application" / "chrome.exe",
            *([Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"] if local_app else []),
        ]
        if any(p.is_file() for p in chrome_bins):
            return "chrome"
        edge_bins = [
            Path(prog86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(prog) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
        if any(p.is_file() for p in edge_bins):
            return "msedge"
        return None
    if sys.platform == "darwin":
        if Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file():
            return "chrome"
        if Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge").is_file():
            return "msedge"
        return None
    if shutil.which("google-chrome") or shutil.which("google-chrome-stable"):
        return "chrome"
    if shutil.which("microsoft-edge") or shutil.which("microsoft-edge-stable"):
        return "msedge"
    return None


def detect_local_cli_runtimes() -> dict[str, Any]:
    """Quick, zero-cost detection of host browser MCPs and real desktop browsers."""
    agent_browser_bin = shutil.which("agent-browser")
    playwright_cli_bin = shutil.which("playwright-cli")
    real_browser = detect_host_real_browser()
    return {
        "chrome_devtools_mcp_configured": _detect_chrome_devtools_mcp_configured(),
        "playwright_mcp_configured": _detect_playwright_mcp_configured(),
        "agent_browser_available": bool(agent_browser_bin),
        "playwright_cli_available": bool(playwright_cli_bin),
        "host_real_browser": real_browser,
        "codex_detected": (Path.home() / ".codex").is_dir(),
        "antigravity_detected": (Path.home() / ".gemini" / "antigravity").is_dir(),
    }


def build_runtime_hints(*, category: str, platform_codes: list[str], watch_mode: str = "price") -> dict[str, Any]:
    """Return concise execution hints for built-in browser (Antigravity) & host real browser (Codex)."""
    detected = detect_local_cli_runtimes()
    if detected["antigravity_detected"]:
        recommended = "builtin_browser_or_chrome_devtools_mcp"
    elif detected["chrome_devtools_mcp_configured"]:
        recommended = "chrome_devtools_mcp"
    elif detected["playwright_mcp_configured"] or detected["agent_browser_available"]:
        recommended = "host_real_browser_mcp"
    else:
        recommended = "host_real_browser"

    if watch_mode == "availability":
        preferred_flow = [
            "1) Open urls[0].url directly in the host Agent's built-in browser (Antigravity) or host real Chrome/Edge (Codex via chrome-devtools-mcp / Playwright / visible Chrome).",
            "2) Run `distill_script` (if JS eval is available) or visually inspect the booking calendar/slot status — never bypass CAPTCHA or login walls.",
            "3) Write back via `watch(action='record_verified_quote', watch_id=..., data={is_available: true|false, state_text: '...', url: '...', notify: true})`.",
        ]
    else:
        preferred_flow = [
            "1) Open each pre-compiled urls[].url directly (zero homepage search) using the host built-in browser (Antigravity) or, if none, the host real Chrome/Edge (Codex via chrome-devtools-mcp / Playwright / `session_notify(action='login_browser')`).",
            "2) If JS eval is supported, run `distill_script` and inspect `summary_lines` first (~95% fewer tokens). Pause immediately if `captcha_or_login_wall: true`.",
            "3) If `has_any_font_risk` is true or taxes/fare breakdown remain ambiguous, pass captured XHR JSON to `watch(action='parse_ota_json', ...)` OR take 1 screenshot to confirm exact all-in total, baggage, and refund/change rules.",
            "4) Write back each checked platform separately via `watch(action='record_verified_quote', ...)` with exact `platform` / `platform_code` (`ctrip` | `google_flights` | `trip` | `booking` | `agoda`).",
        ]

    return {
        "recommended_runtime": recommended,
        "browser_priority": [
            "1. Host built-in browser (Antigravity `browser` subagent)",
            "2. Host real Chrome/Edge via Chrome DevTools MCP / Playwright MCP / CDP (Codex / Claude Code / unattended schedules)",
            "3. Mobile App screenshot (`source_type='app_screenshot'`) for App-only member prices or CAPTCHA walls",
        ],
        "local_cli_detected": detected,
        "preferred_flow": preferred_flow,
    }
