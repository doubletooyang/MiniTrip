"""Read-only in-browser DOM Price Distiller v2 for Browser-First Agent verification.

Synthesizes battle-tested open-source web-agent patterns for MiniTrip:
  - Stagehand-inspired Self-Healing Extraction Cache: accepts cached
    `extraction_hint` (`card_selector`, `room_anchor`, `card_fingerprint`, `rate_breakfast`,
    `rate_free_cancel`). The cached selector is trusted only when the card still matches the room
    anchor and remembered rate attributes (`cache_mode: "selector"`); otherwise the card is relocated
    Scrapling-style by a unique best fingerprint/rate match (`cache_mode: "relocated"`) or reported as
    `cache_stale: true`, and a freshly healed `css_selector` is emitted (`cache_healed: true`).
  - agent-browser / Pinchtab-inspired Ultra-Compact Output: assigns stable card
    IDs (`c0`, `c1`...), emits a 1-line-per-card `summary_lines` table tailored
    for entry-level models (Flash / Mini / Haiku), and enforces a hard output
    character ceiling (`maxOutputChars: 3600`, ~900 tokens max).
  - Live-verified OTA edge-case fixes:
    * Separates `total_prices` (full-stay/all-in) from per-night `active_prices`
      and strips `line-through` anchor prices via leaf-most `getComputedStyle`.
    * Filters cashback/reward/add-on noise (`Earn CNY 180.42 in Trip Coins`,
      `TripFlex`, `返现`, `优惠券`).
    * Inherits room titles across BOTH Booking.com `<th rowspan>` table rows AND
      Trip.com / Agoda sibling-column flex/grid room layouts (fixes `"1 king bed"`).
    * Repairs Trip.com malformed `//hotels/detail/...` protocol-relative URLs.
    * Flags empty / anti-bot challenge pages (`raw_body_chars < 120`, e.g.
      Booking HTTP 202 challenge) as `captcha_or_login_wall: true` immediately.
    * Extracts passive read-only `ld_hints` (Schema.org JSON-LD) at 0 ms cost.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable


# Supports letter-digit IATA carrier codes (3U / 9C / G5 / B6) in addition to two-letter codes.
_FLIGHT_NO_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:[A-Z]{2}(?=\s?\d)|[A-Z][0-9](?=\d)|[0-9][A-Z](?=\d))\s?\d{2,4})(?![0-9A-Za-z])",
    re.IGNORECASE,
)


def extract_target_keywords(
    *,
    name: str = "",
    city_or_route: str = "",
    room_or_cabin: str = "",
    extra_params: dict | None = None,
) -> list[str]:
    """Build compact high-signal keyword hints to rank matching OTA cards first."""
    extra = extra_params or {}
    out: list[str] = []

    def _add(tok: str) -> None:
        clean = tok.strip()
        if len(clean) >= 2 and clean.lower() not in {x.lower() for x in out}:
            out.append(clean)

    for m in _FLIGHT_NO_RE.finditer(f"{name} {city_or_route} {room_or_cabin}"):
        compact = re.sub(r"\s+", "", m.group(1)).upper()
        _add(compact)
        _add(f"{compact[:2]} {compact[2:]}")

    airlines = extra.get("airlines")
    if isinstance(airlines, list):
        for a in airlines[:3]:
            if isinstance(a, str) and a.strip():
                _add(a.strip().upper())

    room_kw = str(extra.get("room_keyword") or room_or_cabin or "").strip()
    if room_kw:
        for part in re.split(r"[|/,，、]+", room_kw):
            _add(part)

    if name:
        _add(name)
        for part in re.split(r"[\s·•\-—–()（）\[\]【】/,，]+", name):
            p = part.strip()
            if len(p) >= 2 and p.lower() not in {"hotel", "resort", "spa", "flight", "直飞", "酒店", "机票", "往返", "单程"}:
                _add(p)

    return out[:8]


_DISTILLER_BODY_TEMPLATE = r"""(() => {
  const CFG = __CFG_JSON__;
  const maxCards = CFG.maxCards || 10;
  const maxOutChars = CFG.maxOutChars || 3600;
  const kws = (CFG.keywords || []).map(k => String(k).toLowerCase()).filter(Boolean);
  const cat = CFG.category || "hotel";
  // Per-platform cache hints are selected by the current hostname, so ONE script serves every platform URL.
  const hostHint = (() => {
    const host = String(location.hostname || "").toLowerCase();
    for (const [frag, h] of Object.entries(CFG.hostHints || {})) {
      if (!frag) continue;
      if (frag.endsWith(".")) {
        if (host.includes(frag)) return h;
      } else if (host === frag || host.endsWith("." + frag)) {
        return h;
      }
    }
    return null;
  })();
  const hint = hostHint || CFG.hint || null;

  // Amount: grouped thousands (1,580 / 1.234,56 / 1 234 ₽ with nbsp/thin/ASCII space) or a plain number.
  // Spaces are only accepted as separators before EXACTLY 3 digits, so "¥1,200 3晚" never becomes "¥1,200 3".
  const AMT_SRC = "(?:\\d{1,3}(?:[.,\\u00a0\\u202f\\u2009 ]\\d{3})+(?:[.,]\\d{1,2})?|\\d+(?:[.,]\\d{1,2})?)(?!\\d)";
  const CUR_PRE_SRC = "(?:US\\$|CA\\$|HK\\$|NT\\$|S\\$|A\\$|C\\$|CN¥|JP¥|¥|￥|\\$|€|£|₽|₩|฿|₫|₹|Rp\\.?|RM|IDR|CNY|RMB|USD|EUR|GBP|JPY|HKD|SGD|THB|RUB|KRW|TWD|AUD|CAD|MYR|VND|INR)";
  const CUR_SUF_SRC = "(?:元|人民币|円|руб\\.?|₽|€|CNY|RMB|USD|EUR|GBP|JPY|IDR|RUB|起)";
  const PRICE_RE = new RegExp(CUR_PRE_SRC + "\\s?" + AMT_SRC + "|" + AMT_SRC + "\\s?" + CUR_SUF_SRC, "gi");
  // Leaf lines that ADD taxes/fees on top of the displayed price (Booking "+CNY 420 taxes and fees", "另付税费")
  const TAX_ADD_RE = /(?:^\s*\+|(?:\+|plus)\s*(?:taxes|tax|fees|税)|税费另付|另付税费|税费另计|excl(?:\.|uding)?\s+tax)/i;
  const TOTAL_LINE_RE = /(?:total\s*price|total\b|one-?way\s*price|round-?trip|incl\.?\s*tax|includes?\s+tax|含税总价|总价|晚价格|晚总价|共\s*\d+\s*晚|\d+\s*nights?)/i;
  const REWARD_NOISE_RE = /(?:earn\b|trip\s*coins|cashback|points\b|reward|voucher|coupon|promo|save\s+|返现|返\s*¥|立减|满减|优惠券|抵扣|积分|省\s*¥|tripflex)/i;
  const FEE_NOISE_RE = /(?:change\s*fee|cancell?ation\s*fee|refund\s*fee|rebooking\s*fee|reschedule\s*fee|baggage\s*fee|luggage\s*fee|seat\s*(?:selection\s*)?fee|upgrade\s*fee|easycancel|insurance|protection|改签费|退票费|变更费|取消手续费|退改费|行李费|托运费|选座费|航意险|延误险|保险)/i;
  const PAGE_ERROR_RE = /(?:oops,?\s*something\s+went\s+wrong|糟糕[！!]?\s*出了点问题|something\s+went\s+wrong|temporarily\s+unavailable|加载失败|please\s+try\s+again\s+later)/i;
  const TAX_RE = /(?:tax|taxes|fee|fees|charge|charges|incl|excl|total|per\s*night|night|nights|stay|含税|税费|税前|服务费|总价|每晚|晚|均价|机建|燃油|城市税|到店|不含税|起)/i;
  const BADGE_RE = /(?:breakfast|free\s*cancel|non-?refund|refundable|pay\s*at|genius|nonstop|direct|stop|stops|carry-?on|checked\s*bag|baggage|economy|business|first\s*class|basic|含早|双早|早餐|不含早|免费取消|不可取消|不可退|可退|到店付|直飞|经停|中转|托运|行李|经济舱|商务舱|头等舱|黑钻|钻石|铂金|黄金|88vip|会员)/i;
  const FLIGHT_RE = /\b(?:[A-Z]{2}\s?\d{2,4}|[A-Z]\d\d{2,4}|\d[A-Z]\d{2,4}|\d{1,2}:\d{2}\s*[–—\-~至]\s*\d{1,2}:\d{2}|\d+\s*(?:hr|hrs|h|小时)\s*\d*\s*(?:min|m|分)?)\b/gi;
  const DATE_RE = /\b(?:202\d[-/.]\d{1,2}[-/.]\d{1,2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}|\d{1,2}月\d{1,2}日)\b/gi;
  const GENERIC_TITLE_RE = /^(?:\d+\s*(?:king|queen|twin|double|single|full)?\s*beds?|\d+\s*(?:adults?|guests?|rooms?)|free\s*wi-?fi|non-?smoking|lowest\s*price|pay\s*at\s*hotel|prepay\s*online|includes?\s+\d|大床|双床|免费取消|含早|可住\d+人)$/i;
  const IGNORE_ANC = "nav,header,footer,aside,script,style,noscript,[role='navigation'],[aria-hidden='true']";
  // Skip review/ads/cookie sections by whole class-name SEGMENT (so "rooms-preview" is not "review").
  const SKIP_SEGMENTS = new Set(["review", "reviews", "comment", "comments", "nearby", "similar", "footer", "breadcrumb", "breadcrumbs", "cookie", "cookies", "consent", "advert", "advertisement", "ads"]);
  const isSkipSection = el => {
    const raw = String(el.getAttribute("class") || "") + " " + String(el.id || "");
    for (const tok of raw.split(/\s+/)) {
      if (!tok) continue;
      const segs = tok.replace(/([a-z0-9])([A-Z])/g, "$1-$2").toLowerCase().split(/[-_:]+/);
      if (segs.some(s => SKIP_SEGMENTS.has(s))) return true;
    }
    return false;
  };
  const STRIKE_CLS_RE = /(?:strike|line-through|origin|old-?price|delete|del-?price|cross|before-?discount|market-?price)/i;
  const OBF_FONT_RE = /(?:ctrip|icon|numfont|pricefont|stone|obfus|crypt|cipher|custom-?num|woff)/i;

  const norm = s => String(s || "").replace(/\s+/g, " ").trim();
  const isVis = el => {
    if (!el || el.nodeType !== 1) return false;
    const st = getComputedStyle(el);
    if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const fixUrl = raw => {
    const u = String(raw || "").trim();
    if (!u) return "";
    const orig = location.origin && location.origin !== "null" ? location.origin : "";
    if (/^\/\/(?:hotels|flights)\//i.test(u) && orig) return orig + u.slice(1);
    try { return new URL(u, location.href).href; } catch (_) { return u; }
  };
  const escId = s => String(s || "").replace(/([!"#$%&'()*+,./:;<=>?@[\\\]^`{|}~])/g, "\\$1");
  const buildSelector = el => {
    if (!el || el.nodeType !== 1) return "";
    if (el.id && /^[a-zA-Z][\w-]{1,48}$/.test(el.id) && !/\d{5,}/.test(el.id)) return "#" + escId(el.id);
    for (const attr of ["data-testid", "data-room-id", "data-hotel-id", "data-block-id"]) {
      const v = el.getAttribute(attr);
      if (v && v.length <= 64) return `${el.tagName.toLowerCase()}[${attr}="${v.replace(/"/g, '\\"')}"]`;
    }
    const segs = [];
    let cur = el;
    for (let d = 0; cur && cur !== document.body && d < 5; d++, cur = cur.parentElement) {
      let s = cur.tagName.toLowerCase();
      if (cur.id && /^[a-zA-Z][\w-]{1,40}$/.test(cur.id) && !/\d{5,}/.test(cur.id)) {
        segs.unshift("#" + escId(cur.id));
        break;
      }
      const p = cur.parentElement;
      if (p) {
        const sibs = Array.from(p.children).filter(x => x.tagName === cur.tagName);
        if (sibs.length > 1) s += `:nth-of-type(${sibs.indexOf(cur) + 1})`;
      }
      segs.unshift(s);
    }
    return segs.join(" > ");
  };

  const bodyText = norm(document.body ? document.body.innerText : "");
  const rawChars = bodyText.length;

  let wall = false, wallHint = "", pageLoading = false;
  const bigEnough = (el, w, h) => { const r = el.getBoundingClientRect(); return r.width >= w && r.height >= h; };
  // Strong challenge widgets count only when VISIBLE; generic captcha iframes/ids (reCAPTCHA v3 badges,
  // hidden placeholders) count only when visible AND large enough to be an actual challenge.
  const strongWall = Array.from(document.querySelectorAll("#nc_1_n1z,.baxia-dialog,.geetest_panel,#px-captcha,#challenge-form,.cf-challenge,[class*='captcha-modal']")).some(isVis);
  const genericWall = Array.from(document.querySelectorAll("iframe[src*='recaptcha'],iframe[src*='hcaptcha'],iframe[src*='turnstile'],iframe[src*='geetest'],[id*='captcha']")).some(el => isVis(el) && bigEnough(el, 250, 150));
  if (strongWall || genericWall) {
    wall = true; wallHint = "captcha_element_detected";
  } else if (rawChars < 120) {
    if (document.readyState === "complete") { wall = true; wallHint = "empty_or_anti_bot_challenge"; }
    else { pageLoading = true; wallHint = "page_still_loading"; }
  } else if (rawChars < 2800 && /(?:verify\s+you\s+are\s+(?:a\s+)?human|unusual\s+traffic|are\s+you\s+a\s+robot|not\s+a\s+robot|滑块验证|安全验证|人机验证|请完成验证|扫码登录|access\s+denied)/i.test(bodyText)) {
    wall = true; wallHint = "verification_or_login_text";
  }

  const dateHints = Array.from(new Set((bodyText.slice(0, 2200).match(DATE_RE) || []).map(norm))).slice(0, 6);
  // Best-effort page currency hint (helps small models disambiguate bare ¥ between CNY and JPY)
  const detectedCurrency = (() => {
    try {
      const qs = new URLSearchParams(location.search || "");
      for (const k of ["curr", "barCurr", "selected_currency", "currencyCode", "currency"]) {
        const v = (qs.get(k) || "").trim().toUpperCase();
        if (/^[A-Z]{3}$/.test(v)) return v === "RMB" ? "CNY" : v;
      }
    } catch (_) {}
    const meta = document.querySelector("meta[itemprop='priceCurrency'],meta[property='product:price:currency']");
    const mv = meta ? String(meta.getAttribute("content") || "").trim().toUpperCase() : "";
    if (/^[A-Z]{3}$/.test(mv)) return mv === "RMB" ? "CNY" : mv;
    return "";
  })();

  // Stagehand-inspired Tier-0 cached selector lookup. The element found here is only a CANDIDATE: it is
  // trusted later only if it still matches the room anchor and the remembered rate attributes.
  let selEl = null;
  if (hint && hint.card_selector) {
    try {
      const q = document.querySelector(hint.card_selector);
      if (q && isVis(q) && PRICE_RE.test(norm(q.innerText || ""))) {
        PRICE_RE.lastIndex = 0;
        selEl = q;
      }
      PRICE_RE.lastIndex = 0;
    } catch (_) {}
  }

  const priceNodes = [];
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_ELEMENT);
  let node, scanned = 0, visited = 0;
  // Cheap digit pre-filter first (textContent, no layout); only digit-bearing small nodes count toward the
  // scan budget, so huge DOMs (Booking 15-30k nodes) no longer hide the room table past a fixed node cap.
  while ((node = walker.nextNode()) && visited < 80000 && scanned < 8000) {
    visited++;
    const tag = node.tagName;
    if (tag === "SCRIPT" || tag === "STYLE" || tag === "SVG" || tag === "PATH" || tag === "META" || tag === "LINK" || tag === "NOSCRIPT") continue;
    if (node.children.length > 6) continue;
    const rawTxt = node.textContent || "";
    if (rawTxt.length > 600 || !/\d/.test(rawTxt)) continue;
    scanned++;
    if (node.closest && node.closest(IGNORE_ANC)) continue;
    const txt = norm(node.innerText || node.textContent || "");
    if (!txt || txt.length > 100 || REWARD_NOISE_RE.test(txt) || FEE_NOISE_RE.test(txt)) continue;
    if (!PRICE_RE.test(txt)) continue;
    PRICE_RE.lastIndex = 0;
    // Reject split-span penalty/ancillary fee traps like `<div>Change fee: from <span>CNY 1,310</span></div>`
    // or `<div>+ <span>CNY 730</span> for TripFlex</div>` where the label sits on the parent element.
    if (txt.length <= 32 && node.parentElement) {
      const pTxt = norm(node.parentElement.innerText || node.parentElement.textContent || "");
      if (pTxt && pTxt.length <= 100 && !TOTAL_LINE_RE.test(pTxt) && (FEE_NOISE_RE.test(pTxt) || REWARD_NOISE_RE.test(pTxt))) {
        const pMatches = pTxt.match(PRICE_RE) || [];
        PRICE_RE.lastIndex = 0;
        if (pMatches.length <= 1) continue;
      }
    }
    let childHasPrice = false;
    for (const ch of Array.from(node.children)) {
      const ct = norm(ch.innerText || ch.textContent || "");
      if (ct && PRICE_RE.test(ct)) { childHasPrice = true; PRICE_RE.lastIndex = 0; break; }
      PRICE_RE.lastIndex = 0;
    }
    if (childHasPrice) continue;
    if (!isVis(node)) continue;
    const st = getComputedStyle(node);
    const cls = String(node.className || "");
    const isStrike = (st.textDecorationLine || st.textDecoration || "").includes("line-through") || Boolean(node.closest("s,del,strike")) || STRIKE_CLS_RE.test(cls);
    const isTotal = TOTAL_LINE_RE.test(txt);
    const isTaxAdd = !isTotal && TAX_ADD_RE.test(txt);
    const fontRisk = /[\uE000-\uF8FF]/.test(txt) || OBF_FONT_RE.test(st.fontFamily || "") || Boolean(node.querySelector("canvas,img"));
    const matches = (txt.match(PRICE_RE) || []).map(norm);
    PRICE_RE.lastIndex = 0;
    priceNodes.push({ el: node, prices: matches, isStrike, isTotal, isTaxAdd, fontRisk });
  }

  const cardMap = new Map();
  // Ancestors of every price leaf, used to detect repeated sibling cards that also carry prices.
  const priceAnc = new Set();
  for (const pn of priceNodes) {
    for (let a = pn.el, d = 0; a && a !== document.body && d < 18; a = a.parentElement, d++) priceAnc.add(a);
  }
  const STATE_CLS_RE = /^(?:active|selected|current|hover|focus|odd|even|first|last|expanded|collapsed|open|closed|is-.+|js-.+)$/i;
  const sigOf = e => {
    const cls = String(e.getAttribute("class") || "").split(/\s+/).map(t => t.replace(/\d+/g, "")).filter(t => t && !STATE_CLS_RE.test(t)).sort().join(".");
    const tid = String(e.getAttribute("data-testid") || "").replace(/\d+/g, "");
    return e.tagName + "|" + cls + "|" + tid;
  };
  const boxQualifies = e => {
    const r = e.getBoundingClientRect();
    const tLen = (e.innerText || "").length;
    return tLen >= 25 && tLen <= 2400 && r.height >= 42 && r.height <= 780 && r.width >= 180;
  };
  // A container is a card boundary when its parent holds >=1 other sibling with the same structural
  // signature that also carries a price and is card-sized (room/rate/flight list items). This stops the
  // upward walk at the innermost repeated unit instead of merging sibling rooms into one giant card.
  const repMemo = new Map();
  const isRepeatedCard = e => {
    if (repMemo.has(e)) return repMemo.get(e);
    let rep = false;
    const p = e.parentElement;
    if (p && p.children.length >= 2) {
      const sig = sigOf(e);
      for (const sib of Array.from(p.children)) {
        if (sib !== e && priceAnc.has(sib) && sigOf(sib) === sig && boxQualifies(sib)) { rep = true; break; }
      }
    }
    repMemo.set(e, rep);
    return rep;
  };
  const findCard = el => {
    let cur = el.parentElement, best = null;
    for (let depth = 0; cur && depth < 12; depth++, cur = cur.parentElement) {
      if (cur === document.body || cur === document.documentElement) break;
      if (SKIP_SEGMENTS.size && isSkipSection(cur)) return null;
      const r = cur.getBoundingClientRect();
      if (r.height > 780 || r.width < 180) continue;
      const tLen = (cur.innerText || "").length;
      if (tLen > 2400) break;
      const role = (cur.getAttribute("role") || "").toLowerCase();
      const semantic = cur.tagName === "TR" || cur.tagName === "LI" || cur.tagName === "ARTICLE" || role === "listitem" || role === "row";
      if (tLen >= 25 && r.height >= 42) {
        if (semantic && r.height >= 55 && tLen >= 40) return cur;
        if (isRepeatedCard(cur)) return cur;
        best = cur;
      }
    }
    return best;
  };

  for (const pn of priceNodes) {
    const card = findCard(pn.el);
    if (!card) continue;
    let rec = cardMap.get(card);
    if (!rec) { rec = { el: card, totals: new Set(), active: new Set(), strike: new Set(), taxAdd: new Set(), fontRisk: false }; cardMap.set(card, rec); }
    for (const p of pn.prices) {
      if (pn.isStrike) rec.strike.add(p);
      else if (pn.isTotal) rec.totals.add(p);
      else if (pn.isTaxAdd) rec.taxAdd.add(p);
      else rec.active.add(p);
    }
    if (pn.fontRisk) rec.fontRisk = true;
  }

  const allCards = Array.from(cardMap.values());
  const tightCards = allCards.filter(c => !allCards.some(o => o !== c && c.el.contains(o.el)));

  const inheritRoomTitle = el => {
    // 1. Booking.com `#hprt-table` <th rowspan> upward sibling walk
    if (el.tagName === "TR") {
      let prev = el.previousElementSibling;
      for (let steps = 0; prev && steps < 8; steps++, prev = prev.previousElementSibling) {
        const th = prev.querySelector("th[rowspan],.hprt-roomtype-icon-link,[data-room-id] h3,td[rowspan]");
        if (th) {
          const t = norm(th.innerText).split("\n")[0];
          if (t && t.length >= 4 && !GENERIC_TITLE_RE.test(t)) return t;
        }
      }
    }
    // 2. Trip.com / Agoda sibling-column room header walk (parent/grandparent left column)
    let cur = el.parentElement;
    for (let up = 0; cur && cur !== document.body && up < 3; up++, cur = cur.parentElement) {
      const h = cur.querySelector("h1,h2,h3,h4,[class*='roomName'],[class*='room-name'],[class*='roomTitle'],[data-testid*='room-name']");
      if (h && !el.contains(h)) {
        const t = norm(h.innerText).split("\n")[0];
        if (t && t.length >= 5 && t.length <= 120 && !GENERIC_TITLE_RE.test(t)) return t;
      }
    }
    return "";
  };

  const anchorLow = hint && hint.room_anchor ? String(hint.room_anchor).toLowerCase() : "";
  const wantBf = hint && typeof hint.rate_breakfast === "boolean" ? hint.rate_breakfast : null;
  const wantFc = hint && typeof hint.rate_free_cancel === "boolean" ? hint.rate_free_cancel : null;
  const BF_NEG_RE = /(?:不含早餐?|无早餐?|早餐另付|收费早餐|no\s+breakfast|room\s+only|breakfast\s+(?:not\s+included|optional|available\s+for))/gi;
  const BF_POS_RE = /(?:含早|双早|单早|含早餐|免费早餐|breakfast\s+(?:included|for)|free\s+breakfast|includes?\s+breakfast)/i;
  const FC_NEG_RE = /(?:不可取消|不可退|不退不改|non-?refundable)/gi;
  const FC_POS_RE = /(?:免费取消|free\s+cancell?ation)/i;
  const triState = (text, negRe, posRe) => {
    const neg = negRe.test(text);
    negRe.lastIndex = 0;
    const pos = posRe.test(text.replace(negRe, " "));
    negRe.lastIndex = 0;
    if (neg && !pos) return false;
    if (pos && !neg) return true;
    return null;
  };
  const parseSig = s => {
    const [tag = "", cls = "", tid = ""] = String(s || "").split("|");
    return { tag, cls: new Set(cls.split(".").filter(Boolean)), tid };
  };
  const hintFp = hint && hint.card_fingerprint ? String(hint.card_fingerprint).split(">") : null;
  const structSim = fp => {
    if (!hintFp) return 0;
    const [a, b] = [parseSig(hintFp[0]), parseSig(fp.split(">")[0])];
    const inter = Array.from(a.cls).filter(x => b.cls.has(x)).length;
    const uni = new Set([...a.cls, ...b.cls]).size;
    const jac = uni ? inter / uni : (a.cls.size === 0 && b.cls.size === 0 ? 1 : 0);
    const parentEq = (hintFp[1] || "") === (fp.split(">")[1] || "") ? 1 : 0;
    return (a.tag === b.tag ? 0.05 : 0) + jac * 0.15 + parentEq * 0.1 + (a.tid && a.tid === b.tid ? 0.05 : 0);
  };
  const scored = tightCards.map(c => {
    const el = c.el;
    const rawLines = String(el.innerText || "").split(/\n+/).map(norm).filter(Boolean);
    const ariaBlob = Array.from(el.querySelectorAll("[aria-label]")).slice(0, 12).map(x => norm(x.getAttribute("aria-label"))).filter(Boolean).join(" | ");
    const fullText = rawLines.join(" | ") + (ariaBlob ? " | " + ariaBlob : "");
    const low = fullText.toLowerCase();

    const hEl = el.querySelector("h1,h2,h3,h4,.hprt-roomtype-icon-link,[class*='roomName'],[class*='room-name'],[data-testid*='title'],[class*='title'],[class*='name'],[class*='airline']");
    let title = hEl ? norm(hEl.innerText) : "";
    if (!title || title.length < 4 || GENERIC_TITLE_RE.test(title)) {
      const inherited = inheritRoomTitle(el);
      if (inherited) title = inherited;
    }
    if (!title || title.length < 3 || GENERIC_TITLE_RE.test(title)) {
      title = rawLines.find(l => l.length >= 5 && !/^[\d,.\s¥￥$€£₽]+$/.test(l) && !REWARD_NOISE_RE.test(l) && !FEE_NOISE_RE.test(l) && !GENERIC_TITLE_RE.test(l)) || title || rawLines[0] || "";
    }
    title = title.slice(0, 110);

    const taxLines = Array.from(new Set(rawLines.filter(l => TAX_RE.test(l) && !REWARD_NOISE_RE.test(l) && l.length <= 110))).slice(0, 3);
    const badgeSet = new Set();
    for (const l of rawLines) { if (l.length <= 70 && BADGE_RE.test(l) && !REWARD_NOISE_RE.test(l)) badgeSet.add(l); }
    if (cat === "flight") {
      for (const m of (fullText.match(FLIGHT_RE) || [])) badgeSet.add(norm(m));
      FLIGHT_RE.lastIndex = 0;
    }

    let detailUrl = "";
    for (const a of Array.from(el.querySelectorAll("a[href]"))) {
      const href = fixUrl(a.getAttribute("href") || a.href || "");
      if (/^https?:\/\//i.test(href) && /(?:hotel|detail|flights|book|room)/i.test(href)) { detailUrl = href.slice(0, 320); break; }
    }

    for (const l of rawLines) {
      if (TOTAL_LINE_RE.test(l) && !REWARD_NOISE_RE.test(l) && !FEE_NOISE_RE.test(l)) {
        for (const m of (l.match(PRICE_RE) || [])) {
          const pm = norm(m);
          if (!c.strike.has(pm)) c.totals.add(pm);
        }
        PRICE_RE.lastIndex = 0;
      }
    }
    const totalPrices = Array.from(c.totals).filter(p => !c.strike.has(p)).slice(0, 3);
    const otherPrices = Array.from(c.active).filter(p => !c.totals.has(p) && !c.strike.has(p) && !c.taxAdd.has(p)).slice(0, 3);
    const strikePrices = Array.from(c.strike).filter(p => !c.totals.has(p) && !c.active.has(p)).slice(0, 2);
    const taxAddPrices = Array.from(c.taxAdd).filter(p => !c.totals.has(p) && !c.strike.has(p)).slice(0, 2);

    const isSelNode = Boolean(selEl && (el === selEl || selEl.contains(el) || el.contains(selEl)));
    const anchorMatch = Boolean(anchorLow && (low.includes(anchorLow) || title.toLowerCase().includes(anchorLow)));
    const bfState = triState(fullText, BF_NEG_RE, BF_POS_RE);
    const fcState = triState(fullText, FC_NEG_RE, FC_POS_RE);
    let rateMatches = 0, rateConflicts = 0;
    for (const [want, got] of [[wantBf, bfState], [wantFc, fcState]]) {
      if (want === null || got === null) continue;
      if (want === got) rateMatches++; else rateConflicts++;
    }
    const fp = sigOf(el) + ">" + (el.parentElement ? sigOf(el.parentElement) : "");
    let kwHits = 0;
    for (const kw of kws) { if (low.includes(kw) || title.toLowerCase().includes(kw)) kwHits++; }
    const r = el.getBoundingClientRect();
    const score =
      (anchorMatch ? 250 : 0) +
      kwHits * 100 +
      rateMatches * 40 -
      rateConflicts * 150 +
      (totalPrices.length > 0 ? 35 : 0) +
      (otherPrices.length > 0 ? 15 : 0) +
      (taxLines.length > 0 ? 5 : 0) -
      Math.min(20, Math.floor(Math.max(0, r.top) / 400));

    return {
      score,
      kwHits,
      isSelNode,
      isCacheNode: false,
      anchorMatch,
      rateMatches,
      rateConflicts,
      fp,
      card: {
        title,
        total_prices: totalPrices.length ? totalPrices : undefined,
        active_prices: otherPrices,
        strike_prices: strikePrices.length ? strikePrices : undefined,
        tax_add_prices: taxAddPrices.length ? taxAddPrices : undefined,
        tax_lines: taxLines,
        badges: Array.from(badgeSet).slice(0, 5),
        detail_url: detailUrl || undefined,
        css_selector: buildSelector(el) || undefined,
        fp,
        font_risk: c.fontRisk || undefined,
        bbox: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      },
    };
  });

  // Cache resolution: (1) selector candidate is trusted only if anchor + rate attributes still match;
  // (2) otherwise relocate by fingerprint among anchor-matching, non-conflicting cards, accepting only a
  // UNIQUE best match (rate attributes + structural similarity); (3) else mark the cache stale.
  const hasPrice = x => (x.card.total_prices && x.card.total_prices.length) || x.card.active_prices.length > 0;
  const validFor = x => hasPrice(x) && (!anchorLow || x.anchorMatch) && x.rateConflicts === 0;
  let cacheMode = "";
  let cacheSim = null;
  const selCand = scored.find(x => x.isSelNode);
  if (selCand && validFor(selCand)) {
    selCand.isCacheNode = true;
    cacheMode = "selector";
  } else if (hint && anchorLow) {
    const pool = scored.filter(validFor).map(x => ({ x, sim: 0.45 + x.rateMatches * 0.1 + structSim(x.fp) }));
    pool.sort((a, b) => b.sim - a.sim);
    if (pool.length && (pool.length === 1 || pool[0].sim - pool[1].sim > 0.02)) {
      pool[0].x.isCacheNode = true;
      cacheMode = "relocated";
      cacheSim = Number(pool[0].sim.toFixed(2));
    }
  }
  const cacheStale = Boolean(selCand && cacheMode !== "selector");
  for (const x of scored) {
    if (!x.isCacheNode) continue;
    x.score += 500;
    x.card.cache_hit = true;
    if (cacheMode === "relocated") x.card.cache_relocated = true;
  }

  scored.sort((a, b) => b.score - a.score);
  const filtered = scored.filter(x => (x.card.total_prices && x.card.total_prices.length) || x.card.active_prices.length > 0 || x.kwHits > 0);
  const cacheHit = Boolean(cacheMode && filtered.some(x => x.isCacheNode));
  const cacheHealed = Boolean(hint && hint.card_selector && cacheMode !== "selector" && filtered.length > 0);

  // Only a VALIDATED cache hit shrinks the output to the top 3 cards (ultra-low tokens!)
  const limit = cacheHit ? Math.min(3, maxCards) : maxCards;
  let topCards = filtered.slice(0, limit).map((x, idx) => ({ id: "c" + idx, i: idx, ...x.card }));

  // Build agent-browser-style 1-line aligned choice table for entry-level models
  const mkSummary = cards =>
    cards.map(c => {
      const tag = c.cache_relocated ? `[${c.id} ★RELOCATED]` : (c.cache_hit ? `[${c.id} ★CACHE]` : `[${c.id}]`);
      const tot = c.total_prices && c.total_prices.length ? `TOTAL: ${c.total_prices.join("/")}` : "";
      const oth = c.active_prices && c.active_prices.length ? `${tot ? "other" : "price"}: ${c.active_prices.join("/")}` : "";
      const tax = c.tax_add_prices && c.tax_add_prices.length ? `+tax: ${c.tax_add_prices.join("/")}` : "";
      const bdg = (c.badges || []).slice(0, 2).join(" · ");
      const fr = c.font_risk ? " ⚠FONT_RISK" : "";
      return [tag, c.title, tot, oth, tax, bdg].filter(Boolean).join(" | ") + fr;
    });

  // Passive read-only JSON-LD hints
  const ldHints = [];
  for (const s of Array.from(document.querySelectorAll("script[type='application/ld+json']")).slice(0, 3)) {
    const txt = norm(s.textContent || "");
    if (/(?:Hotel|Flight|Offer|priceRange|lowPrice)/i.test(txt)) ldHints.push(txt.slice(0, 180));
  }

  const pageError = !wall && !pageLoading && topCards.length === 0 && rawChars < 2800 && PAGE_ERROR_RE.test(bodyText);

  const out = {
    page_title: norm(document.title).slice(0, 120),
    page_url: location.href,
    detected_currency: detectedCurrency || undefined,
    captcha_or_login_wall: wall,
    wall_hint: wallHint || undefined,
    page_loading: pageLoading || undefined,
    page_error: pageError || undefined,
    date_hints: dateHints,
    cache_hit: cacheHit,
    cache_mode: cacheMode || undefined,
    cache_similarity: cacheSim === null ? undefined : cacheSim,
    cache_stale: cacheStale || undefined,
    cache_healed: cacheHealed || undefined,
    has_any_font_risk: topCards.some(c => Boolean(c.font_risk)),
    summary_lines: mkSummary(topCards),
    cards: topCards,
    ld_hints: ldHints.length ? ldHints.slice(0, 2) : undefined,
    stats: { raw_body_chars: rawChars, total_cards_found: tightCards.length, returned_cards: topCards.length },
  };

  // Enforce hard output token budget (Pinchtab-style max-chars ceiling)
  while (out.cards.length > 2 && JSON.stringify(out).length > maxOutChars) {
    out.cards.pop();
    out.summary_lines = mkSummary(out.cards);
    out.stats.returned_cards = out.cards.length;
  }
  out.stats.distilled_chars = JSON.stringify(out).length;
  out.stats.reduction_pct = rawChars > 0 ? Number((100 - (out.stats.distilled_chars / rawChars) * 100).toFixed(1)) : 0;
  return out;
})()"""


def _minify_js(src: str) -> str:
    """Compact JS template safely by stripping full-line comments and leading/trailing line whitespace."""
    lines: list[str] = []
    for raw_line in src.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        lines.append(line)
    return "\n".join(lines)


_PLATFORM_HOST_FRAGMENTS: dict[str, str] = {
    "ctrip": "ctrip.com",
    "trip": "trip.com",
    "booking": "booking.com",
    "agoda": "agoda.",
    "fliggy": "fliggy.com",
    "meituan": "meituan.com",
    "expedia": "expedia.",
    "hotels_com": "hotels.com",
    "google_flights": "google.",
    "google_hotels": "google.",
}


def _clean_extraction_hint(extraction_hint: Any) -> dict[str, Any] | None:
    if not isinstance(extraction_hint, dict):
        return None
    sel = str(extraction_hint.get("card_selector") or "").strip()[:240]
    anc = str(extraction_hint.get("room_anchor") or "").strip()[:120]
    fp = str(extraction_hint.get("card_fingerprint") or "").strip()[:200]
    rate_bf = extraction_hint.get("rate_breakfast")
    rate_fc = extraction_hint.get("rate_free_cancel")
    rate_bf = rate_bf if isinstance(rate_bf, bool) else None
    rate_fc = rate_fc if isinstance(rate_fc, bool) else None
    if not (sel or anc or fp or rate_bf is not None or rate_fc is not None):
        return None
    return {
        "card_selector": sel,
        "room_anchor": anc,
        "card_fingerprint": fp,
        "rate_breakfast": rate_bf,
        "rate_free_cancel": rate_fc,
    }


def build_price_distiller_js(
    *,
    category: str = "hotel",
    keywords: Iterable[str] | None = None,
    max_cards: int = 10,
    extraction_hint: dict[str, Any] | None = None,
    max_out_chars: int = 3600,
    hints_by_platform: dict[str, Any] | None = None,
) -> str:
    """Return a compact, ready-to-evaluate, read-only JS IIFE for Chrome DevTools / Playwright / Moli evaluation.

    `hints_by_platform` (platform_code -> hint) is embedded as hostname-keyed hints so a single script picks
    the right cache hint on every platform; `extraction_hint` is the fallback for unknown hosts.
    """
    clean_hint = _clean_extraction_hint(extraction_hint)
    host_hints: dict[str, Any] = {}
    for p_code, raw_hint in sorted(
        (hints_by_platform or {}).items(),
        key=lambda kv: -len(_PLATFORM_HOST_FRAGMENTS.get(str(kv[0]).lower(), "")),
    ):
        frag = _PLATFORM_HOST_FRAGMENTS.get(str(p_code).lower())
        cleaned = _clean_extraction_hint(raw_hint)
        if frag and cleaned and frag not in host_hints:
            host_hints[frag] = cleaned

    cfg = {
        "category": (category or "hotel").strip().lower(),
        "keywords": [str(k).strip() for k in (keywords or []) if str(k).strip()][:8],
        "maxCards": max(3, min(16, int(max_cards or 10))),
        "maxOutChars": max(1500, min(8000, int(max_out_chars or 3600))),
        "hint": clean_hint,
        "hostHints": host_hints,
    }
    return _minify_js(_DISTILLER_BODY_TEMPLATE).replace("__CFG_JSON__", json.dumps(cfg, ensure_ascii=False))


_AVAIL_DISTILLER_TEMPLATE = r"""(() => {
  const CFG = __CFG_JSON__;
  const norm = s => String(s || "").replace(/\s+/g, " ").trim();
  const scope = CFG.selector ? (document.querySelector(CFG.selector) || document.body) : document.body;
  const fullText = norm(document.body ? document.body.innerText : "");
  const scopeText = norm(scope ? scope.innerText : "");
  const rawChars = fullText.length;
  const isVis = el => {
    if (!el || el.nodeType !== 1) return false;
    const st = getComputedStyle(el);
    if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  let wall = false, wallHint = "", pageLoading = false;
  const strongWall = Array.from(document.querySelectorAll("#nc_1_n1z,.baxia-dialog,.geetest_panel,#px-captcha,#challenge-form,.cf-challenge,[class*='captcha-modal']")).some(isVis);
  if (strongWall) {
    wall = true; wallHint = "captcha_element_detected";
  } else if (rawChars < 80) {
    if (document.readyState === "complete") { wall = true; wallHint = "empty_or_anti_bot_challenge"; }
    else { pageLoading = true; wallHint = "page_still_loading"; }
  } else if (rawChars < 2400 && /(?:verify\s+you\s+are\s+(?:a\s+)?human|unusual\s+traffic|are\s+you\s+a\s+robot|滑块验证|安全验证|人机验证|access\s+denied)/i.test(fullText)) {
    wall = true; wallHint = "verification_or_login_text";
  }
  const lowScope = scopeText.toLowerCase();
  const kws = (CFG.keywords || []).filter(Boolean);
  const matched = kws.filter(k => lowScope.includes(k.toLowerCase()));
  const trig = CFG.triggerWhen || "disappears";
  let suggested = null;
  if (!wall && !pageLoading && kws.length > 0) {
    if (trig === "appears") suggested = matched.length > 0;
    else if (trig === "disappears") suggested = matched.length === 0;
  }
  return {
    url: location.href,
    title: norm(document.title).slice(0, 140),
    captcha_or_login_wall: wall,
    wall_hint: wallHint,
    page_loading: pageLoading,
    trigger_when: trig,
    watch_keywords: kws,
    matched_keywords: matched,
    suggested_is_available: suggested,
    excerpt: scopeText.slice(0, 1400),
    raw_body_chars: rawChars,
  };
})()"""


def build_availability_distiller_js(
    *,
    watch_keyword: str = "",
    trigger_when: str = "disappears",
    selector_hint: str = "",
) -> str:
    """Return a compact, read-only JS IIFE for verifying timed ticket / restaurant slot availability
    inside the host Agent's built-in browser or real Chrome/Edge."""
    kws = [k.strip() for k in re.split(r"[,，|/\n]+", watch_keyword or "") if k.strip()][:12]
    sel = (selector_hint or "").strip()
    if sel.lower().startswith("regex:"):
        sel = ""
    cfg = {
        "keywords": kws,
        "triggerWhen": (trigger_when or "disappears").strip().lower(),
        "selector": sel[:200],
    }
    return _minify_js(_AVAIL_DISTILLER_TEMPLATE).replace("__CFG_JSON__", json.dumps(cfg, ensure_ascii=False))
