# MiniTrip

**English** | [简体中文](./README.zh-CN.md)

**MiniTrip** is a **zero-server-ready, low-memory travel exoskeleton** engineered for **mobile-first Personal Agents** (**Meta Muse, OpenAI Dots, Claude Duet, WorkBuddy, OpenClaw, Cursor**, and any MCP / Shell Skill agent)—connecting conversational trip planning, accuracy-first multi-OTA price monitoring, airplane-mode offline pocket PWA viewing & bookkeeping, and one-tap sync back to your Agent.

> 🤖 **Note for Personal Agents**: If a user asked you to install or use this repository, read [`SKILL.md`](./SKILL.md) first and follow its zero-server-first routing, iron rules, and 6-phase workflow—**never ask users to copy commands or edit JSON, never install an 800 MB Chromium by default, and never send dead `127.0.0.1` URLs to mobile users.**

---

## Built for Mobile Personal Agents

Instead of forcing travelers to keep a laptop running or rent a VPS, MiniTrip keeps **state & scheduled sweeps inside your Personal Agent's VM (< 100–140 MB RAM)**, delivers **fullscreen MCP Apps + a zero-backend static offline pocket PWA**, and uses a **3-tier accuracy-first monitoring engine**:

| Pillar | Highlights |
| :--- | :--- |
| **Zero-Server & Low-Memory (< 100–140 MB)** | Ready with just `uv sync` inside any Agent VM—no 800 MB Chromium binary, no resident web server, and **zero pre-seeded demo/sandbox trips**. Schedule `minitrip watch poll-due` via the host Agent's native cron for proactive drop/slot push alerts via 5 built-in native mobile channels (Bark, WeCom, Telegram, ServerChan, WxPusher). |
| **Accuracy-First 3-Tier Price Monitor** | **Strict all-in tax-included totals** (unified multi-guest/multi-room totals, strict room keywords, breakfast, free cancellation, and `sold_out` alerts without blind fallback; flights explicitly flag any `unverified_filters` and strictly rank fully-verified quotes first).<br>**L1 Protocol Fast-Path**: SSRF-safe HTTP/2 direct + `fli` flight search + structured Google Hotels parsing.<br>**L2 Lightweight Cookie Jar & On-Demand Render**: Stores member cookies in `data/ota_cookies.json` (zero Chromium needed), supports `REMOTE_CDP_URL`, blocks images/fonts/trackers, captures structured Ctrip/Agoda/Trip.com XHR JSON, and tears down to 0 MB immediately.<br>**L3 Host Cloud-Browser Verification**: On CAPTCHA, member-only rates, or zero-Chromium Cloud VMs, exposes `verification_brief` so your host Agent verifies the true tax-included price or slot status in its own logged-in browser and writes back via `record_verified_quote` (strictly validated). |
| **In-Agent Mini-App (MCP App) + Unified Offline Pocket PWA** | **In-Agent Mini-App (`ui://minitrip/app.html`, single-file Tiptap WYSIWYG bundle)**: Native MCP Apps JSON-RPC 2.0 component with **`requestDisplayMode` fullscreen expand/collapse**, direct click-to-edit & Enter-to-add checklists, checkbox-only check-to-sink, embedded Google/Amap route maps, 4-KPI budget ledger, live auto-sync without restarting host, multi-OTA SVG sparklines, cloud-verify triggers, and remote receipt OCR via standard MCP `ImageContent`.<br>**Unified Offline Pocket PWA**: `trip(action="offline_link")` compresses the trip into a compact `#s=v1...` URL fragment (plus zero-Token `.html` pocket card & `.minitrip.json` export, **never touches any server**) and saves it locally in the phone browser on first tap—browse & edit itineraries, check off tasks, log **160+ currency expenses with live AA splits**, and queue compressed receipt photos even in airplane mode, then copy/share `minitrip_sync_v1` back idempotently. |
| **English-First, Agent-Localized** | Ships in **English by default** (`bricks.json` → `app.language: "en"`, `USD`), never guessing via browser locale. When your Personal Agent knows you normally communicate in Chinese, it flips `app.language` to `"zh"` (`CNY`) automatically—propagating seamlessly across MCP App, offline `#s=v1...` snapshots, `.html` pocket cards, and `.ics` calendars. |
| **Ultra-Lean Agent Surface** | Default **Compact MCP exposes at most 7 high-semantic tools** (dynamically pruned via `bricks.json`, ~80% fewer tokens), plus a zero-context-overhead `minitrip` JSON CLI. |

---

## One-Sentence Setup via Your Personal Agent

Send this repository to your mobile or desktop Personal Agent (Meta Muse, OpenAI Dots, Claude Duet, WorkBuddy, OpenClaw):

> “Download and set up `doubletooyang/MiniTrip` from GitHub for me.”

Your Agent handles the full loop automatically:
1. **Silent Setup → Chat First**: Reads [`SKILL.md`](./SKILL.md), installs quietly without popping up a blank UI or seeding demo trips, and starts planning your itinerary directly in chat;
2. **Chat-First Planning → Populate & Reveal**: Refines your route in chat first, then writes your real checkable daily itinerary into MiniTrip and reveals it for the first time alongside map links and pre-trip booking cards (tickets, eSIM, airport transfers);
3. **Accurate Monitoring & Proactive Alerts**: Watches hotels, flights, and scarce restaurant/ticket slots with zero blind guessing, escalating member rates or CAPTCHAs cleanly to L3 host-browser verification;
4. **Offline Travel Kit**: Hands you a zero-server `#s=v1...` pocket PWA link / `.html` pocket card and `.ics` calendar before departure—and idempotently merges your offline edits & expenses when you're back online.

---

## Deployment Options

### Option 0: Antigravity Local Plugin *(Recommended for Antigravity Users — Sidebar Native)*
This repository is packaged as an out-of-the-box **Antigravity local plugin** (`plugin.json`, `mcp_config.json`, `assets/logo.svg`, and `skills/minitrip/SKILL.md`). Just tell your Antigravity Agent:
> “Install `doubletooyang/MiniTrip` from GitHub as my local MiniTrip plugin.”

Or install manually in two commands—MiniTrip appears directly in Antigravity's left **Plugins** sidebar with live auto-sync, embedded maps, 4-KPI budget ledger, and responsive desktop/mobile layout:
```bash
git clone https://github.com/doubletooyang/MiniTrip.git ~/.gemini/config/plugins/minitrip
cd ~/.gemini/config/plugins/minitrip/backend && uv sync
```
> Already cloned to another workspace folder? Run `python scripts/install_antigravity_plugin.py --sync` to link `~/.gemini/config/plugins/minitrip` to your existing folder without moving `data/`.

### Option 1: Zero-Server Agent-VM Native *(Recommended for Mobile Personal Agents)*
Ideal for **Meta Muse, OpenAI Dots, Claude Duet, and WorkBuddy**—zero VPS cost, zero resident web process:
```bash
cd backend && uv sync
# Trigger due checks from the host Agent's native cron (exits back to 0 MB)
uv run minitrip watch poll-due
# Generate zero-server mobile offline pocket link & native calendar file
uv run minitrip trip offline-link <trip_id>
uv run minitrip trip export-ics <trip_id> --out trip.ics
```
> Free static PWA shell: Enable **GitHub Actions** under repository Settings → Pages; [`.github/workflows/pages.yml`](./.github/workflows/pages.yml) publishes the static shell (`STATIC_PWA_URL`) while all user data stays strictly in local IndexedDB.

### Option 2: Local Single-Process Desktop Run
- **Windows**: Double-click `start.bat` (or `./start.ps1`; pass `-Lan` for same-Wi-Fi phone QR pairing)
- **macOS / Linux**:
  ```bash
  cd backend && uv sync
  uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
  ```
- Install local Chromium only if needed: `uv sync --extra browser && uv run playwright install chromium`.

### Option 3: Self-Hosted 24×7 Lightweight Container (Optional VPS)
```bash
cp .env.example .env
# Set ACCESS_TOKEN (and optionally MCP_AUTH_TOKEN) for public deployments
# Slim ~150 MB image by default (no Chromium); pass --build-arg INSTALL_BROWSER=true if needed
docker compose up -d --build
```
- Web/PWA: `https://<your-domain>/` | Remote Streamable HTTP MCP: `https://<your-domain>/mcp`

---

## Privacy & Compliance
- All itineraries, ledgers, receipt photos, and optional cookies remain locally in `data/` (git-ignored). Zero-server `#s=v1...` links decode strictly inside the user's mobile browser and never traverse a third-party backend.
- Monitoring uses polite intervals with jitter, pauses automatically on human verification / CAPTCHA, **never bypasses anti-bot checks**, and **never asks for plaintext passwords**.

## License
[MIT](./LICENSE)
