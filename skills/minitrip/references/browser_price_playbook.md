# MiniTrip Real-Browser Price & Slot Verification Playbook

> Load this playbook on demand whenever verifying hotel, flight, or timed-slot availability in **Antigravity** (built-in browser / Chrome DevTools MCP) or **Codex** (Chrome DevTools MCP / Playwright MCP / host real Chrome) — or recording a user mobile App screenshot (`source_type = "app_screenshot"`).

---

## 1. Core 3-Step Real-Browser Verification Loop (Zero Headless Scrapers)

1. **Open Pre-Compiled Deep Links Directly (Zero Homepage Browsing)**
   - Start from `watch(action="verification_brief", watch_id=...)` (single watch) or `watch(action="due_verification_batch")` (scheduled sweep).
   - Navigate directly to each `urls[].url` — dates, nights, guests, rooms, currency, nonstop/airline (`tfs` protobuf on Google Flights, `showfarefirst` on Trip.com, `online/list` on Ctrip) are already pre-filled.
   - **Chinese users (`app.language == "zh"`):** international flights check all 3 platforms (**携程 `ctrip` + Google Flights + Trip.com**); international hotels check **携程 `ctrip` + Trip.com + Booking**.

2. **Extract Cleanly (Distill Script / Passive XHR JSON / Direct Visual Read)**
   - **When JS evaluation is available** (`chrome-devtools-mcp` `evaluate_script`, Playwright `page.evaluate`, `agent-browser eval`): run the read-only `distill_script` from `verification_brief` (~5 ms, ~90–97% fewer tokens, hard 3,600-char ceiling).
     - `captcha_or_login_wall: true` → Stop immediately; never bypass CAPTCHA. Ask the user to log in or send 1 mobile App screenshot.
     - `page_loading: true` → Wait 2–3 s for SPA hydration and re-run `distill_script`.
     - `page_error: true` → Reload once; if still failing, skip that platform without recording stale numbers.
     - **Price watches**: Read `summary_lines[]` first (`c0 ★CACHE` when Stagehand-style self-healing cache hits; pass fresh `css_selector` + `fp` back when `cache_healed: true`). If `tax_add_prices` is present (e.g., Booking `+CNY 420 taxes and fees`), add it to get the true all-in total. If `has_any_font_risk` is true (or taxes are ambiguous), grab the OTA XHR response via `get_network_request` and pass it to `watch(action="parse_ota_json", ...)` OR take 1 screenshot.
     - **Availability watches** (`watch_mode == "availability"`): `distill_script` checks `watch_keywords` against `trigger_when` (`appears` / `disappears`) and returns `suggested_is_available` + visible `excerpt`.
   - **When using a built-in GUI browser without JS eval** (e.g., Antigravity interactive `browser` subagent): rely directly on MiniTrip's 1-click deep links (`tfs=` booking URL, `midpolicyid=`, Ctrip direct flight list, canonical hotel detail URL), widen viewport to ≥1280px if needed (e.g., Ctrip flight fare list), and read the visible tax-included total & fare rules directly.

3. **Write Back Each Platform Separately (Code Does the Math & Per-Platform Comparison)**
   - **Strictly read-only:** NEVER click Checkout, Pay, Confirm Booking, or Cancel.
   - Call `watch(action="record_verified_quote", watch_id=..., data={...})` once per verified platform:
     - Pass exact `platform` & `platform_code` (`ctrip` | `google_flights` | `trip` | `booking` | `agoda`) so each platform tracks its own delta and displays its own comparison chip cleanly.
     - Pass `price` (all-in tax-included full-stay total), optional `base_price` + `tax_and_fees` (backend verifies arithmetic!), `nights`, `is_full_stay_total: true`, `tax_included: true`, `room_name`, `has_breakfast`, `free_cancellation`, `member_tier`, `tax_text`, `evidence_snippet`, `card_selector`, `card_fingerprint`, `url` (canonical detail URL), and `source_type` (`"agent_browser"` | `"network_json"` | `"app_screenshot"`).
     - For **availability watches**: pass `is_available: true|false`, `state_text`, `url`, and `notify: true` (on scheduled sweeps).
   - **Double-Check Gate (`status == "needs_double_check"`):** If backend flags `suspected_nightly_rate` or `sudden_drop_over_30pct`, double-check the fare/tax breakdown or take 1 screenshot, then re-submit with `confirmed_double_check: true`.

---

## 2. Browser Runtime Priority (Antigravity & Codex)

| Priority | Runtime | Best For | Workflow |
| :--- | :--- | :--- | :--- |
| **1** | **Host Built-in Browser** *(Antigravity `browser` subagent)* | Interactive price & slot checks in Antigravity | Open `urls[].url` directly → verify visible tax-included total → `record_verified_quote` |
| **2** | **Chrome DevTools MCP / Playwright MCP** *(Codex, Claude Code, Antigravity `/schedule` unattended sweeps)* | Codex primary hand & unattended background schedules (works without open IDE GUI) | `new_page(url)` → wait 4–5 s → `evaluate_script(distill_script)` → optional `get_network_request` + `parse_ota_json` / `take_screenshot` → `close_page` |
| **3** | **Host Real Chrome/Edge Launcher** *(Codex fallback when no browser MCP is installed)* | Zero-config real Chrome on desktop | `session_notify(action="open_browser", data={"urls": [...], "cdp_port": 9222})` or `minitrip session open-browser <urls...> --cdp-port 9222` |
| **4** | **Mobile App Screenshot** | App-exclusive member prices (携程黑钻 / 航司 App) or CAPTCHA/login walls | User sends 1 rate/checkout screenshot → `record_verified_quote(..., source_type="app_screenshot")` |

> **Offline Backup:** Every `verification_brief` includes `official_alert_urls` (Google Flights Track Prices & Ctrip direct pages) so users can enable free 24×7 official email/App drop alerts while their computer is asleep.

---

## 3. Platform-Specific Quick SOPs

- **携程 (`ctrip`):**
  1. Flights (`flights.ctrip.com/online/list/...`): ensure viewport width ≥1280px so the right price column isn't clipped; expand the target flight to verify **含税价** (V/L/etc. cabin class), baggage allowance (e.g., 1×23kg checked + 1×8kg carry-on), and refund/change rules.
  2. Hotels (`hotels.ctrip.com`): check exact **含税总价** (not single-night teaser) and member tier (`黄金/铂金/钻石/黑钻`); cache canonical `hotels.ctrip.com/hotels/detail/?hotelId=...` in `url`.
  3. Always record `platform_code: "ctrip"` (distinct from `"trip"`).
- **Google Flights (`google_flights`):**
  1. Pre-compiled `tfs=` protobuf URLs land directly on filtered results or `/flights/booking?tfs=...`. Wait 2–4 s for async `"Getting prices"` to finish.
  2. Verify flight number, baggage notes, and `"Lowest total price"` (`Prices include required taxes + fees`). Save `/travel/flights/booking?tfs=...` in `url` and record `platform_code: "google_flights"`.
- **Trip.com (`trip`):**
  1. **Flights**: Pre-compiled `showfarefirst?...&nonstoponly=on` (or cached `&midpolicyid=...` drawer URL). Expand fare tooltip to capture `Base Fare + Taxes & fees = Total`, ignoring struck-through prices and add-on `TripFlex`.
  2. **Hotels**: Read explicit `Total price (incl. taxes & fees)` (`total_prices[]`), ignoring bold per-night teaser prices and `Trip Coins` cashback lines. Record `platform_code: "trip"`.
- **Booking.com (`booking`):**
  1. Jump from search URL to canonical `booking.com/hotel/<cc>/<slug>.html` and cache it in `url`.
  2. In `#hprt-table`, sum any `+ taxes and charges` into `price` (and pass `base_price` + `tax_and_fees`), note pay-at-property city tax in `tax_text`, and record `Genius` tier when visible.
- **Agoda (`agoda`) / 飞猪 (`fliggy`) / Official Sites:**
  1. Agoda defaults to pre-tax nightly rates — always verify all-in total before checkout (stop before payment).
  2. Fliggy / Meituan App-exclusive coupons → prefer `source_type: "app_screenshot"`.
