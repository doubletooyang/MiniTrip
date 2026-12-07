# MiniTrip

**English** | [简体中文](./README.zh-CN.md)

**MiniTrip** is a lightweight, self-hosted **Personal Agent travel exoskeleton** built for **OpenClaw, Claude, Google Antigravity, Cursor, WorkBuddy**, and any agent supporting **MCP / MCP Apps** or **Shell Skills**.

> 🤖 **Note for Personal Agents**: If a user asked you to install or set up this repository, read [`SKILL.md`](./SKILL.md) directly and follow its automated setup, localization, and guided trip-planning workflow—no need to ask the user to manually edit JSON or run terminal commands.

**Philosophy: Plan trips naturally in chat without wrestling with configs, JSON, or scrapers. Once your itinerary looks good, sync it into MiniTrip in one click—view interactive cards right inside your Agent (MCP Apps) or take the full-screen offline mobile PWA on the road.**

---

## Key Capabilities

| Module | Highlights |
| :--- | :--- |
| **In-Agent Mini-Program + Offline Mobile PWA** | **MCP Apps (`ui://minitrip/app.html`)**: Built on the official `@modelcontextprotocol/ext-apps` spec for inline chat cards, side panes, and full-page sidebars—check off itinerary items, inspect multi-platform price trend charts, trigger live checks, and confirm receipts without leaving your Agent.<br>**Offline Companion PWA**: Served by the same single Python process with **Service Worker + `localStorage` dual offline caching**, so your loaded itinerary, maps, and expense ledger remain readable on flights and subways with zero signal. |
| **Low-Overhead Agent Interfaces (Compact MCP + CLI)** | **Compact Dynamic MCP** *(default)*: Consolidates 29 granular CRUD actions into at most **7 high-semantic tools** (`open_minitrip`, `trip`, `itinerary`, `watch`, `ledger`, `session_notify`, `bricks`), dynamically pruned via `bricks.json` (**~80% fewer schema tokens**). Interactive UI callbacks use `visibility: ["app"]` (0 LLM tokens). Set `MCP_TOOL_PROFILE=full` for legacy flat tools.<br>**Thin `minitrip` CLI**: Zero-context-overhead JSON CLI designed for shell-first agents (OpenClaw, Claude Code, Codex) and external cron harnesses. |
| **Markdown Itinerary & Maps** | Standard Markdown source of truth for agents, live-rendered with auto-save; checked tasks sink cleanly to the bottom without popping up mobile keyboards; drag-to-reorder days, one-click trip share bundles (private ledger stripped), and native binding to **Google Maps, Amap (高德), and Baidu Maps**. |
| **Multi-OTA Price Monitor & Pre-Trip Booking** | **Hotels**: Parallel tax-included total-stay price comparison across **Booking.com, Agoda, Trip.com, and Ctrip** (plus optional SerpApi Google Hotels), with hidden backend filters (guests, children ages, rooms, breakfast, free cancellation, room keywords) and strict sold-out alerts.<br>**Flights**: Parallel comparison across **Trip.com + Google Flights (`fli`)** (plus optional Ctrip / SerpApi / Amadeus), all-in fares with Basic Economy excluded by default.<br>**Pre-Trip Essentials & Availability Watch**: Organize attraction tickets (theme parks, museums via Klook/Trip.com/Ctrip), travel eSIMs (Airalo), and airport transfers into direct one-click booking lists, plus webpage slot-release watchers for hard-to-book restaurants and tickets.<br>**Two-Tier Alerts & Stateless Harness Events**: Built-in APScheduler plus stateless triggers (`POST /api/watches/poll-due`, `minitrip watch poll-due`, `watch(action="poll_due")`) and outbound **`AGENT_WEBHOOK_URL`** (`minitrip.event.v1`). |
| **Multi-Currency AA Ledger & Receipt Inbox** | Supports **160+ global ISO 4217 currencies** with daily live reference FX rates; tracks true per-currency totals and multi-person AA settlements without fake exchange-rate conversions; includes a multi-photo **Receipt Inbox** for batch Agent OCR bookkeeping. |
| **Modular & Multilingual Ready** | Edit [`bricks.json`](./bricks.json) via natural language to toggle modules, switch default map providers, or localize labels to the user's language; includes lightweight two-tier GitHub version checking (`version.json`) for one-sentence lossless Agent self-upgrades. |

---

## One-Sentence Setup via Your Personal Agent

Simply send this repository to your desktop or mobile Personal Agent:

> “Download and set up `doubletooyang/MiniTrip` from GitHub for me.”

Your Agent automatically handles the full loop:
1. **Zero-Friction Setup**: Reads [`SKILL.md`](./SKILL.md), installs dependencies, launches the background service, verifies `/api/health`, and connects MCP or CLI;
2. **Guided Trip Planning**: Proactively asks where you want to go, for how many days, who is traveling, and your pace/budget—chatting in your native language until the itinerary feels right;
3. **One-Click Sync & Monitoring**: With your confirmation, writes checkable daily itineraries + maps into MiniTrip, prepares pre-trip essentials (tickets, eSIM, airport transfers), and optionally sets up multi-platform hotel/flight price monitoring.

---

## Quick Start

### Option 1: Local Single-Process Run (Windows / macOS / Linux)
- **Windows**: Double-click **`start.bat`** (or run `./start.ps1` in PowerShell for safe local `127.0.0.1`; pass `-Lan` for same-Wi-Fi phone QR pairing: `./start.ps1 -Lan`)
- **macOS / Linux**:
  ```bash
  cd frontend && npm ci && npm run build
  cd ../mcp-app && npm ci && npm run build   # Prebuilt bundle included; only rebuild if editing MCP App UI
  cd ../backend && uv sync && uv run playwright install chromium
  # Default safe local-only bind (for same-Wi-Fi phone QR pairing, use BACKEND_HOST=0.0.0.0 --host 0.0.0.0)
  uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
  ```
Runs as **1 lightweight Python process** (SQLite WAL mode):
- Desktop PWA: `http://127.0.0.1:8000` (auto-trusted locally, zero login)
- Mobile PWA (same Wi-Fi with `-Lan`): Click **Phone Open** on desktop to scan a 5-min one-time QR code (30-day passwordless cookie), or ask your Agent (`session_notify(action="pair_phone")` / `minitrip pair-phone`)
- Local Agent MCP (`stdio`): `uv --directory <REPO_PATH>/backend run python mcp_server.py`
- Shell-First Agent CLI: `uv --directory <REPO_PATH>/backend run minitrip --help`

### Option 2: 24×7 Single-Container Cloud Deployment (Recommended for Continuous Monitoring & Mobile Remote MCP)
> Local runs pause background checks when your laptop sleeps. Deploy on any lightweight VPS with **1 container** to serve the offline mobile PWA, remote Streamable HTTP `/mcp` (with MCP Apps), and 24×7 price monitoring on a single port:

```bash
cp .env.example .env
# Strongly recommended for public servers: set ACCESS_TOKEN in .env to protect Web UI, REST API & `/mcp`
# Optional: set SCHEDULER_ENABLED=false and AGENT_WEBHOOK_URL if scheduled by an external Personal Agent hub
docker compose up -d --build
```
- Mobile / Web PWA: `https://<your-domain>/` (enter `ACCESS_TOKEN` once; remembered for 30 days)
- Remote Agent MCP: `https://<your-domain>/mcp` (`Authorization: Bearer <ACCESS_TOKEN>`)

---

## Privacy & Compliance
- All itineraries, expenses, receipt photos, and optional browser login profiles stay locally in `data/` (strictly git-ignored) and are never uploaded to third-party servers.
- Price and slot monitoring uses polite polling intervals with random jitter; if any site requests human verification or CAPTCHA, monitoring pauses automatically and notifies you—**MiniTrip never bypasses CAPTCHAs or anti-bot checks, and never asks for plaintext account passwords**.

## License
[MIT](./LICENSE)
