# MiniTrip

**English** | [简体中文](./README.zh-CN.md)

**MiniTrip** is a **lightweight, zero-scraper local travel workspace** engineered for high-capability AI coding & desktop agents — **Antigravity** and **Codex** (and also compatible with Claude Code & Cursor).

It connects **conversational itinerary planning**, **100% Real-Browser hotel/flight/slot verification** (zero brittle headless scrapers), **embedded MCP App + local web workspace**, **multi-currency AA ledger**, and a **zero-server offline mobile pocket PWA (`#s=v1...`)** that works in airplane mode.

> 🤖 **Note for Agents (Antigravity / Codex)**: Read [`SKILL.md`](./SKILL.md) first. Never run brittle headless scrapers, never install 800 MB Chromium by default, never seed demo trips, and never open a blank UI before planning the user's real itinerary in chat.

---

## Core Architecture (v0.9.0 · Zero-Scraper, Real-Browser Only)

| Pillar | Highlights |
| :--- | :--- |
| **100% Browser-Only Price & Slot Verification** | **Retired all fragile headless OTA scrapers** (`fli`, `curl_cffi`, headless HTML parsers). All hotel, flight, and timed ticket/restaurant availability watches run via:<br>1. **Host Built-in Browser** (e.g., Antigravity's built-in `browser` subagent — zero setup, zero CAPTCHA loops)<br>2. **Host Real Chrome / Edge** (for **Codex** / Claude Code / unattended schedules: Chrome DevTools MCP, Playwright MCP, or `session_notify(action="open_browser")` with real desktop Chrome/Edge)<br>3. **Mobile App Screenshot** (`source_type="app_screenshot"` for App-only member coupons & CAPTCHA walls).<br>MiniTrip acts as the deterministic **URL Deep-Link Compiler** (Google Flights `tfs` protobuf, Trip.com, Ctrip, Booking, Agoda), **DOM Distiller** (~95% fewer tokens), **Passive XHR JSON Extractor**, and **Anti-False-Alert Verifier** (math check `base + tax == total`, per-platform history delta, nights/breakfast/cancel guards, + 1-click official 24×7 Google Flights / Ctrip alert backup links when your PC is asleep). |
| **Region & Language-Aware Platforms** | Ships **English-first** (`bricks.json` → `app.language: "en"`, `USD`; intl defaults: `Google Flights + Trip.com` / `Trip.com + Booking`). When switched to **Chinese (`zh`)**, international checks automatically cover **all 3 platforms**: **携程 (`ctrip`) + Google Flights + Trip.com** for flights, and **携程 (`ctrip`) + Trip.com + Booking** for hotels — never dropping Ctrip on overseas routes. |
| **Native MCP App + Zero-Server Offline Pocket PWA** | **In-Agent Mini-App (`ui://minitrip/app.html`)**: Single-file Tiptap WYSIWYG itinerary editor, fullscreen expand/collapse, embedded Google/Amap route maps, multi-platform price sparklines, and 4-KPI multi-currency AA ledger.<br>**Offline Mobile Pocket PWA (`#s=v1...` / `.html` pocket card)**: Works on your phone in airplane mode with zero backend server, then syncs offline edits & expenses back idempotently via `minitrip_sync_v1`. |
| **Ultra-Lean Core (8 Python Deps)** | Fast `uv sync` with zero `flights`/`curl-cffi`/`beautifulsoup4`/`apscheduler` bloat; Compact MCP exposes just **7 high-semantic tools** plus a fast JSON CLI (`minitrip`). |

---

## Setup for Antigravity & Codex

### Option 1 · Antigravity *(Recommended — Sidebar Native Plugin + Built-in Browser)*
Ships ready-to-discover `plugin.json`, `mcp_config.json`, `assets/logo.svg`, and `skills/minitrip/SKILL.md`:

```bash
git clone https://github.com/doubletooyang/MiniTrip.git ~/.gemini/config/plugins/minitrip
cd ~/.gemini/config/plugins/minitrip/backend && uv sync
```
> Already cloned elsewhere? Run `python scripts/install_antigravity_plugin.py --sync` to link `~/.gemini/config/plugins/minitrip` to your existing workspace without moving `data/`.

- **Interactive checks**: Uses Antigravity's built-in `browser` subagent directly on pre-compiled deep links.
- **Periodic checks while PC is on**: Use Antigravity's `/schedule` (with Chrome DevTools MCP for unattended background sweeps, or interactive browser) calling `watch(action="due_verification_batch")` + Bark/WeCom/Telegram push alerts.

### Option 2 · Codex *(MCP + `SKILL.md` + Host Real Chrome/Edge)*
1. Clone & install the lean backend:
   ```bash
   git clone https://github.com/doubletooyang/MiniTrip.git ~/MiniTrip
   cd ~/MiniTrip/backend && uv sync
   ```
2. Register MiniTrip (and optionally `chrome-devtools` MCP for real-Chrome price checks) in `~/.codex/config.toml`:
   ```toml
   [mcp_servers.minitrip]
   command = "uv"
   args = ["--directory", "/absolute/path/to/MiniTrip/backend", "run", "python", "mcp_server.py"]

   [mcp_servers.chrome-devtools]
   command = "npx"
   args = ["-y", "chrome-devtools-mcp@latest"]
   ```
   > No `chrome-devtools` MCP? MiniTrip's `session_notify(action="open_browser")` (or `uv run minitrip session open-browser <urls...> --cdp-port 9222`) launches the user's real Chrome/Edge directly.
3. Optional local Web UI (`http://127.0.0.1:8000`): run `start.bat` (Windows) or `uv run uvicorn app.main:app --host 127.0.0.1 --port 8000`.

---

## Privacy & Compliance
- All itineraries, ledgers, receipt photos, and optional cookies remain strictly local in git-ignored `data/`. Offline `#s=v1...` links decode only inside the user's phone browser.
- Monitoring is **100% read-only**: never asks for plaintext passwords, never clicks pay/checkout, and immediately pauses on CAPTCHA or login walls without bypassing them.

## License
[MIT](./LICENSE)
