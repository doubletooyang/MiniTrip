# MiniTrip Browser-First Price Verification Playbook

> Load this playbook on demand whenever verifying hotel or flight prices in the host browser (`execution_mode = "agent_browser"`) or recording a phone App price screenshot (`source_type = "app_screenshot"`).

---

## 1. Core 3-Step Fast, Low-Token, Entry-Level-Model-Proof Loop

1. **Open Pre-Compiled & Pre-Filtered Deep Link (Zero Homepage Browsing)**
   - Always start from `watch(action="verification_brief", watch_id=...)` (single watch) or `watch(action="due_verification_batch")` (scheduled sweep).
   - Navigate directly to each `urls[].url` — dates, nights, guests, rooms, currency, and supported platform filters (`nonstop`, airline, `fc=2` free cancel, `mealplan=1` breakfast) are already pre-filled. **Never browse OTA homepages or manually click calendar widgets.**
   - Stick strictly to the watch's configured 1–2 preferred platforms (respecting the user's loyalty/points ecosystem in `bricks.json`).

2. **Run In-Page Read-Only `distill_script` (~90–97% Fewer Tokens, Self-Healing Cache & Zero Strikethrough Traps)**
   - After the page finishes rendering, evaluate the read-only `distill_script` returned by `verification_brief` (via Chrome DevTools `evaluate_script`, `agent-browser eval`, Playwright `page.evaluate`, or `moli fetch --eval-file`).
   - It runs strictly read-only in ~5 ms and enforces a hard ~900-token ceiling (`maxOutChars: 3600`):
     - **`captcha_or_login_wall: true`** (including `empty_or_anti_bot_challenge` when a headless engine gets an empty HTTP 202 page) → Stop immediately, switch to the user's real Chrome or ask the user to log in / send a Phone App Screenshot.
     - **`summary_lines[]`** → Read this 1-line-per-card aligned table FIRST (`[c0 ★CACHE] Deluxe King | TOTAL: CNY 3,608 | other: CNY 746 | 含早 · Free Cancellation`).
     - **Stagehand-Style Self-Healing Cache**: On repeat sweeps, `extraction_hints` injects your previously verified `card_selector` + `room_anchor` into `distill_script`. The cached selector is only trusted if that card still matches `room_anchor` and the remembered rate (breakfast / free cancellation): then `cache_mode: "selector"` and `c0 ★CACHE` is returned in ~300 tokens. If the rooms were reordered or the DOM changed, the card is relocated by a unique best anchor + rate + fingerprint match (`cache_mode: "relocated"`, `c0 ★RELOCATED`, `cache_stale: true`); if several cards are equally plausible, NO cache card is chosen — pick from `summary_lines` yourself. Whenever `cache_healed: true`, pass the chosen card's fresh `css_selector` + `fp` back.
     - **Passive XHR JSON Fast-Path (Chrome DevTools MCP Gold Standard)**: When using Chrome DevTools MCP on font-obfuscated sites (Ctrip/Fliggy) or complex tax layouts, call `get_network_request` on the room/flight XHR JSON that the real browser already downloaded and pass it to **`watch(action="parse_ota_json", watch_id=..., data={"payload": ..., "platform_code": "...", "auto_record": false})`** (or CLI `minitrip watch parse-json`). MiniTrip parses exact tax-included offers deterministically in Python with 0 font-obfuscation or arithmetic errors! Only fields proven by the JSON are asserted: if the result is `status: "needs_confirmation"` (see each candidate's `needs_confirmation`: `tax_unknown` / `full_stay_total_unknown` / `suspected_per_night` / `pax_total_unverified` / `nights_mismatch`), confirm the full-stay / all-passenger tax-included total on the page before calling `record_verified_quote` — `auto_record` is skipped in that case. List-page payloads are filtered to the watched hotel by hotel id / name.
     - **Search-page 1-hop**: If a hotel card includes `detail_url` (and `is_canonical_detail` was `false`), navigate directly to `detail_url` and run `distill_script` once on the room table, then save that `detail_url` as `source_url` so MiniTrip caches it in `canonical_urls` for 1-step future sweeps.
     - **Add-on taxes & loading state**: If a card has `tax_add_prices` (e.g. Booking `+CNY 420 taxes and fees`), the displayed price EXCLUDES them — add them to get the tax-included total (and pass `base_price` + `tax_and_fees` so the backend verifies the sum). If the result has `page_loading: true`, wait for the page to finish rendering and re-run `distill_script` instead of treating it as a captcha wall.
     - **Zero unnecessary screenshots**: If `has_any_font_risk` is `false` and `total_prices` + `tax_lines` clearly confirm full-stay tax-included total, read straight from `summary_lines[]` / `cards[]` with **0 screenshots**. Only when `font_risk: true` or taxes are ambiguous, take **at most 1 cropped screenshot** of that single card using its `bbox`.
   - **Never quote prices from text web-search snippets** (stale, pre-tax, or single-night).

3. **Fill-in-the-Blank Write-Back & Backend Guardrails (Code Does the Math)**
   - **Read-only always:** NEVER click Checkout, Pay, Confirm Booking, or Cancel.
   - Simply copy what you see into `watch(action="record_verified_quote", ...)`:
     - `price`: **all-in tax-included full-stay total** for all guests and all nights.
     - `base_price` & `tax_and_fees` *(optional but strongly recommended when shown separately)*: backend automatically verifies `base_price + tax_and_fees ≈ price` and rejects arithmetic/missing-tax mistakes!
     - `nights` & `is_full_stay_total: true` & `tax_included: true`: backend rejects mismatched nights or nightly quotes.
     - `has_breakfast` & `free_cancellation`: MUST satisfy the watch's required filters; never substitute a room-only or non-refundable rate when strict criteria are sold out.
     - `room_name`, `card_selector` + `card_fingerprint` *(copy `cards[i].css_selector` and `cards[i].fp` to fuel the self-healing cache!)*, `member_tier` (e.g., `黑钻`, `88VIP`, `Genius L3`), `tax_text`, `evidence_snippet` (verbatim price line), `source_type` (`"agent_browser"` | `"network_json"` | `"app_screenshot"`), and `source_url` (canonical detail URL).
   - **Double-Check Gate (`status == "needs_double_check"`):** If the backend intercepts a quote as `suspected_nightly_rate` or `sudden_drop_over_30pct` (≥30% drop vs previous price), click into the price breakdown / pre-checkout summary (or take 1 card-crop screenshot) to confirm it is truly an all-in full-stay matching fare, then re-call with `confirmed_double_check: true`.

---

## 1.5 Multi-Runtime Execution Matrix (Choose the Best Hand Already on the Host)

| Host / Browser Runtime | Best Use Case | Recommended Workflow |
| :--- | :--- | :--- |
| **Chrome DevTools MCP** *(Desktop Gold Standard)* | All OTAs, member rates, font-obfuscated sites | Open `urls[].url` in user's real Chrome → `evaluate_script(distill_script)` → optional `get_network_request` + `watch(action="parse_ota_json")` |
| **`vercel-labs/agent-browser` / `playwright-cli`** | Low-token CLI coding agents on desktop | Connect real Chrome (`--auto-connect`) → `open <url>` → `eval` distiller |
| **Built-in Sandboxed Browser** *(e.g., Antigravity `webview_browser`, no `eval`)* | Direct visual/text reads on Google Flights, Trip.com, Booking | Rely on MiniTrip's 1-click protobuf `booking?tfs=` / `search?tfs=` / `midpolicyid=` / clean Booking URLs (0 clicks!) |
| **`lexmount/moli`** *(Optional ~45 MB zero-Chromium binary)* | Cloud VMs / VPS Cron for Trip.com hotels, official hotel/airline sites & JS availability drops | `moli fetch --layout --eval-file distiller.js <url>`; if `empty_or_anti_bot_challenge` (common on Booking HTTP 202 / Google Flights), hand off to real Chrome |
| **Mobile Personal Agent** *(Dots / Duet / Muse)* | iOS/Android, app-only coupons, CAPTCHA walls | Ask user for 1 checkout/room screenshot → `record_verified_quote(..., source_type="app_screenshot")` |

---

## 2. Mobile / Phone App Screenshot Capture (`source_type = "app_screenshot"`)

Use this fast path when the user is on a mobile Personal Agent (iOS/Android), when an OTA hides member-only coupons inside its native app (携程/飞猪/美团/航司 App), or when desktop web hits a login/CAPTCHA wall:

1. Ask the user for **1 screenshot** of the room-rate or pre-checkout fare summary screen showing hotel/flight name, dates, room/cabin, and final tax-included total.
2. Visually extract the exact full-stay total, currency, platform, room/cabin name, breakfast/cancellation terms, and member tier badge.
3. Write back via `watch(action="record_verified_quote", watch_id=..., data={...})` with `"source_type": "app_screenshot"` (`source_url` is optional for app screenshots).

---

## 3. Platform-Specific 3-Line SOPs

### Mainland China Domestic Platforms
- **携程 (`ctrip` — Domestic Default):**
  1. Confirm check-in/out dates, nights, and rooms in the top bar; on hotel detail pages look at the exact **含税总价** (or open the price breakdown tooltip) — beware list-page `每晚均价` and post-coupon teaser prices unless logged into the user's account.
  2. For domestic flights, expand the cabin fare to verify **票面价 + 机建燃油费** (airport construction + fuel surcharge) combined total; exclude bundled insurance/VIP vouchers.
  3. Capture member tier (`黄金/铂金/钻石/黑钻`) in `member_tier` and save canonical `hotels.ctrip.com/hotels/detail/?hotelId=...` as `source_url`.
- **飞猪 (`fliggy`):**
  1. Check whether `88VIP` / instant discount is active on the user's logged-in session; never record unowned coupon teasers.
  2. Verify exact room name + `含早` / `免费取消` tags in the room list, and ensure multi-night tax-included total is recorded.
  3. For flights, add `机建燃油费` into `price` and note the breakdown in `tax_text`.
- **去哪儿 (`qunar`) / 同程 (`tongcheng`) / 美团 (`meituan`):**
  1. Always expand into the concrete room-rate or flight-fare drawer to verify real total price without optional insurance add-ons.
  2. Confirm full-stay total (multiply nightly rate only if the checkout breakdown explicitly confirms zero extra taxes/fees, and note it in `tax_text`).
  3. Save the hotel detail URL in `source_url` for direct jump on repeat checks.

### International Platforms
- **Trip.com (`trip` — International Default):**
  1. **Hotels:** Beware the large bold **per-night pre-tax price** (e.g., `CNY 746`) sitting directly above the smaller **`Total price: CNY 3,608 (1 room × 4 nights incl. taxes & fees)`** — always read the explicit `Total price` line (`total_prices[]`) and **ignore yellow cashback lines** like `Earn CNY 180.42 in Trip Coins`. If a bare search URL without `cityId` shows 0 results, pick the hotel from Trip.com's autocomplete dropdown and save the canonical `trip.com/hotels/detail/?hotelId=...` URL in `source_url`.
  2. **Flights:** Pre-compiled `showfarefirst?...&nonstoponly=on` lands directly on filtered results. Because collapsed flight cards hide flight numbers (e.g., `MU592` vs `MU248`), click `View Details` / `Select` to confirm the exact flight number, baggage allowance, and active price (ignoring adjacent struck-through prices), and save the resulting `&midpolicyid=...` URL as `source_url` so repeat sweeps jump straight to the fare drawer.
  3. Match exact `room_keyword`, `breakfast`, and `free_cancellation` badges; note Diamond/Platinum member tier when logged in.
- **Booking.com (`booking` — International Hotel Default):**
  1. From the pre-compiled search link, open the exact property page (`booking.com/hotel/<cc>/<slug>.html`) and save it as `source_url` (avoid `nflt` filters on hotel-name search queries because Booking can demote matching properties into "partial match").
  2. In `#hprt-table` (note room titles span multiple `<tr>` rate rows via `<th rowspan>`), read the `N晚价格` column **and** check whether taxes are already included (`含税费及其他费用`) or listed below (`+ taxes and charges`); sum mandatory taxes into `price`, and record pay-at-property city/resort tax in `tax_text`.
  3. Record `Genius` level (`Genius L2` / `Genius L3`) in `member_tier` when shown.
- **Agoda (`agoda`):**
  1. **Tax trap warning:** Agoda defaults to pre-tax nightly base prices! Switch display to **Total price (including taxes & fees)** or click into the pre-checkout summary (stop before guest/payment details) to verify the real all-in total.
  2. Verify breakfast and free-cancellation date match the watch criteria.
  3. Save the canonical `agoda.com/<slug>/hotel/...html` URL in `source_url`.
- **Google Flights (`google_flights` — International Flight Default):**
  1. Pre-compiled `tfs=` protobuf URLs land directly on exact route, date, nonstop, airline, and currency (or directly on `/flights/booking?tfs=...` when a specific one-way flight number like `MU592` is known). Wait ~2–3 seconds if initial cards briefly show `"Price unavailable"` while async fares load.
  2. When tracking a specific flight number on a search list, expand the matching airline card to verify the exact flight number (`MU 592` vs `MU 248`) and click through to the **Booking options** page showing `"Prices include required taxes + fees"` and baggage info.
  3. Record airline + flight number + baggage notes in `room_name` / `tax_text`, and save the `/travel/flights/booking?tfs=...` URL in `source_url` for 1-step repeat checks.
- **Hotel / Airline Official Sites (`hotel_official` / `airline_official`):**
  1. Select member rate if the user holds status (Marriott Bonvoy, Hilton Honors, Hyatt, ANA, JAL, etc.) and record the tier in `member_tier`.
  2. Advance to the room/fare summary screen (strictly before payment) so VAT, service charge, and fuel surcharges are fully included in `price`.
  3. Save the direct property/booking-search URL in `source_url`.
