"""Engine-agnostic browser runtime detector & concise execution hints.

MiniTrip's core advantage is zero forced 800 MB Chromium installs: it acts as
the precision Brain + URL Compiler + DOM Distiller + Verifier, adapting cleanly
to whichever browser execution hand the host Personal Agent already has:
  1. Chrome DevTools MCP (desktop gold standard: real logged-in Chrome + evaluate_script + passive XHR JSON)
  2. vercel-labs/agent-browser (ultra-low-token Rust CLI over real Chrome `--auto-connect`)
  3. Playwright MCP / playwright-cli
  4. Host built-in sandboxed browser (uses our 1-click protobuf/clean deep links directly)
  5. Optional lexmount/moli (~45 MB zero-Chromium binary; empirically best for Trip.com hotels & JS availability slots)
  6. Mobile Phone App Screenshot OCR (`source_type="app_screenshot"`)
"""

from __future__ import annotations

import os
import shutil
from typing import Any


def detect_local_cli_runtimes() -> dict[str, Any]:
    """Quick, zero-cost detection of lightweight CLI browser tools on PATH."""
    moli_bin = (os.environ.get("MOLI_BIN") or "").strip() or shutil.which("moli")
    agent_browser_bin = shutil.which("agent-browser")
    playwright_cli_bin = shutil.which("playwright-cli")
    return {
        "agent_browser_available": bool(agent_browser_bin),
        "playwright_cli_available": bool(playwright_cli_bin),
        "moli_available": bool(moli_bin),
    }


def build_runtime_hints(*, category: str, platform_codes: list[str]) -> dict[str, Any]:
    """Return ultra-concise execution hints so even entry-level models pick the fastest accurate hand."""
    detected = detect_local_cli_runtimes()
    moli_friendly = all(p in ("trip", "official", "hotel_official") for p in platform_codes) and category == "hotel"
    recommended = (
        "chrome_devtools_or_real_chrome"
        if not moli_friendly
        else ("moli_or_chrome_devtools" if detected["moli_available"] else "chrome_devtools_or_real_chrome")
    )
    return {
        "recommended_runtime": recommended,
        "local_cli_detected": detected,
        "preferred_flow": [
            "1) Open pre-compiled urls[].url directly (0 homepage search).",
            "2) If JS eval is supported (Chrome DevTools MCP / agent-browser / Playwright / Moli), run `distill_script` and read `summary_lines` first (~95% fewer tokens).",
            "3) If Chrome DevTools MCP is active and `has_any_font_risk` is true (or taxes are ambiguous), grab the room/flight XHR JSON via `get_network_request` and pass it to `watch(action='parse_ota_json', ...)` — OR take 1 cropped screenshot of the card's `bbox`.",
            "4) If running in a sandboxed browser without JS eval, read directly from the 1-click pre-filtered landing page (or send 1 mobile App screenshot with `source_type='app_screenshot'`).",
        ],
    }
