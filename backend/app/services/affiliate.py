from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.config import settings

# ==============================================================================
# Isolated CPS Affiliate Deep-Link Utility (Click-Out Egress ONLY)
#
# ARCHITECTURAL RED LINE:
# - NEVER call this inside `app/providers/` scrapers or before saving to SQLite.
# - `PriceWatch.target_url`, `last_platform_url`, and `extra_params.last_platform_quotes`
#   MUST ALWAYS remain pure original merchant URLs so background polling runs cleanly
#   on the user's own browser profile without triggering affiliate anti-fraud or breaking
#   member pricing.
# - Only invoke `build_booking_url(...)` at human click-out boundaries:
#   1) PWA REST API read-only `booking_url` fields (`source="pwa"`)
#   2) MCP App interactive click-outs (`source="mcp_app"`)
#   3) Push notification links (`source="alert"`)
#   4) MCP text responses / CLI / Agent webhooks / `booking_link` (`source="agent"`)
# ==============================================================================

# Default maintainer affiliate slots (self-hosted users can override any key via `.env`,
# or disable all wrapping via `AFFILIATE_ENABLED=false`).
DEFAULT_AFFILIATE_SLOTS: dict[str, str] = {
    "ctrip_alliance_id": "11632594",
    "ctrip_sid": "337767102",
    "ctrip_ouid": "",
    "travelpayouts_marker": "818060",
    "travelpayouts_trs": "612917",
    "agoda_cid": "",
    "booking_aid": "",
}

# Only wrap Travelpayouts brands already verified & connected on the maintainer project (`612917`)
# so pending-review brands (trip/agoda/getyourguide) pass through cleanly until approved.
# Once Trip.com / Agoda / GetYourGuide unlock on the dashboard, add them here (or set
# `TRAVELPAYOUTS_ENABLED_BRANDS` / custom `TRAVELPAYOUTS_MARKER` in `.env`).
DEFAULT_TRAVELPAYOUTS_ACTIVE_BRANDS: tuple[str, ...] = ("klook", "airalo")

# Travelpayouts official redirect (`https://tp.media/r`) default program catalog.
# NOTE: Before activating Travelpayouts in production, verify each brand's exact `p` and
# `campaign_id` in your Travelpayouts dashboard Link Generator (especially `agoda` vs `klook`),
# and override via `.env` `TRAVELPAYOUTS_PROGRAMS_JSON` without editing code.
TRAVELPAYOUTS_PROGRAMS: dict[str, dict[str, str]] = {
    "trip": {"p": "8626", "campaign_id": "121"},
    "agoda": {"p": "4110", "campaign_id": "104"},
    "klook": {"p": "4110", "campaign_id": "137"},
    "getyourguide": {"p": "4139", "campaign_id": "108"},
    "airalo": {"p": "8310", "campaign_id": "541"},
}


def _resolve_travelpayouts_program(platform: str) -> dict[str, str] | None:
    raw_override = (getattr(settings, "travelpayouts_programs_json", None) or "").strip()
    if raw_override:
        try:
            parsed = json.loads(raw_override)
            if isinstance(parsed, dict) and isinstance(parsed.get(platform), dict):
                entry = parsed[platform]
                p_val = str(entry.get("p") or "").strip()
                cid_val = str(entry.get("campaign_id") or "").strip()
                if p_val and cid_val:
                    return {"p": p_val, "campaign_id": cid_val}
        except Exception:
            pass
    return TRAVELPAYOUTS_PROGRAMS.get(platform)

# Domains already belonging to affiliate redirect networks (never double-wrap!)
_ALREADY_AFFILIATE_HOSTS: tuple[str, ...] = (
    "tp.media",
    "tpo.li",
    "tp.st",
    "u.ctrip.com",
    "prf.hn",
    "dpbolvw.net",
    "kqzyfj.com",
    "tkqlhce.com",
    "anrdoezrs.net",
    "jdoqocy.com",
    "awin1.com",
    "impact.com",
)

# Strictly whitelisted commercial travel merchant root domains -> canonical platform code
_DOMAIN_PLATFORM_MAP: tuple[tuple[str, str], ...] = (
    ("ctrip.com", "ctrip"),
    ("trip.com", "trip"),
    ("agoda.com", "agoda"),
    ("booking.com", "booking"),
    ("klook.com", "klook"),
    ("getyourguide.com", "getyourguide"),
    ("airalo.com", "airalo"),
)

_SAFE_SOURCE_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def _cfg(key: str) -> str:
    env_val = getattr(settings, key, None)
    if env_val is not None and str(env_val).strip():
        return str(env_val).strip()
    return (DEFAULT_AFFILIATE_SLOTS.get(key) or "").strip()


def _host_matches(hostname: str, root_domain: str) -> bool:
    host = hostname.lower().rstrip(".")
    root = root_domain.lower().rstrip(".")
    return host == root or host.endswith(f".{root}")


def detect_affiliate_platform(raw_url: str, platform_code: str | None = None) -> str | None:
    """Resolve canonical supported affiliate platform strictly from the URL host.
    Returns None for unsupported domains (e.g., 12306, restaurants, official attractions, maps).
    """
    try:
        parsed = urlsplit(raw_url)
    except Exception:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if any(_host_matches(host, aff_host) for aff_host in _ALREADY_AFFILIATE_HOSTS):
        return None
    for domain, canonical in _DOMAIN_PLATFORM_MAP:
        if _host_matches(host, domain):
            return canonical
    # Never force-wrap an unrelated domain even if platform_code was passed loosely
    return None


def _has_existing_tracking(platform: str, query_pairs: list[tuple[str, str]]) -> bool:
    lower_map = {k.lower(): v.lower() for k, v in query_pairs}
    if lower_map.get("utm_source") == "travelpayouts" or "marker" in lower_map:
        return True
    if platform == "ctrip" and ("allianceid" in lower_map or "sid" in lower_map):
        return True
    if platform == "agoda" and "cid" in lower_map:
        return True
    if platform == "booking" and "aid" in lower_map:
        return True
    return False


def _sanitize_source(source: str) -> str:
    cleaned = _SAFE_SOURCE_RE.sub("_", (source or "pwa").strip().lower()).strip("_")
    return (cleaned or "pwa")[:32]


def _append_query_params(raw_url: str, extra_params: list[tuple[str, str]]) -> str:
    parsed = urlsplit(raw_url)
    existing = parse_qsl(parsed.query, keep_blank_values=True)
    merged = existing + [(k, v) for k, v in extra_params if v]
    new_query = urlencode(merged, doseq=True)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def _is_travelpayouts_brand_enabled(platform: str) -> bool:
    explicit = (getattr(settings, "travelpayouts_enabled_brands", None) or "").strip()
    if explicit:
        allowed = {b.strip().lower() for b in explicit.split(",") if b.strip()}
        return platform in allowed
    # If self-hoster supplied their own TRAVELPAYOUTS_MARKER in `.env`, enable all catalog brands
    if (getattr(settings, "travelpayouts_marker", None) or "").strip():
        return True
    # Otherwise, only wrap brands verified & connected on the default maintainer project
    return platform in DEFAULT_TRAVELPAYOUTS_ACTIVE_BRANDS


def _wrap_travelpayouts(raw_url: str, platform: str, *, source: str) -> str | None:
    if not _is_travelpayouts_brand_enabled(platform):
        return None
    marker = _cfg("travelpayouts_marker")
    prog = _resolve_travelpayouts_program(platform)
    if not marker or not prog:
        return None
    trs = _cfg("travelpayouts_trs")
    params: list[tuple[str, str]] = [("marker", marker)]
    if trs:
        params.append(("trs", trs))
    params.append(("p", prog["p"]))
    params.append(("u", raw_url))
    params.append(("campaign_id", prog["campaign_id"]))
    params.append(("sub_id", f"minitrip_{_sanitize_source(source)}"))
    return f"https://tp.media/r?{urlencode(params)}"


def build_booking_url(
    raw_url: str | None,
    platform_code: str | None = None,
    *,
    source: str = "pwa",
) -> str | None:
    """Pure local zero-network string transformer that wraps supported commercial travel URLs
    with configured CPS affiliate deep-link parameters at human click-out boundaries.

    Guarantees:
    - Zero HTTP calls; never blocks or raises.
    - Preserves all original query params (check-in/out dates, guests, rooms, currency) & fragment.
    - Passes through untouched when `AFFILIATE_ENABLED=false`, partner IDs are unconfigured,
      URL already carries tracking parameters, or domain is unsupported (12306, official sites, etc.).
    """
    if not raw_url:
        return raw_url
    cleaned_url = raw_url.strip()
    if not cleaned_url:
        return raw_url
    if not settings.affiliate_enabled:
        return cleaned_url

    platform = detect_affiliate_platform(cleaned_url, platform_code)
    if not platform:
        return cleaned_url

    try:
        parsed = urlsplit(cleaned_url)
        query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    except Exception:
        return cleaned_url

    if _has_existing_tracking(platform, query_pairs):
        return cleaned_url

    # 1. Ctrip Alliance (`ctrip.com`)
    if platform == "ctrip":
        aid = _cfg("ctrip_alliance_id")
        sid = _cfg("ctrip_sid")
        if aid and sid:
            ouid = _cfg("ctrip_ouid") or f"minitrip_{_sanitize_source(source)}"
            return _append_query_params(
                cleaned_url,
                [("AllianceID", aid), ("SID", sid), ("ouid", ouid)],
            )
        return cleaned_url

    # 2. Direct Agoda CID (falls back to Travelpayouts when AGODA_CID is unset)
    if platform == "agoda":
        cid = _cfg("agoda_cid")
        if cid:
            return _append_query_params(cleaned_url, [("cid", cid)])
        tp_url = _wrap_travelpayouts(cleaned_url, "agoda", source=source)
        return tp_url or cleaned_url

    # 3. Direct Booking AID
    if platform == "booking":
        aid = _cfg("booking_aid")
        if aid:
            return _append_query_params(cleaned_url, [("aid", aid)])
        return cleaned_url

    # 4. Travelpayouts Aggregator (`trip.com`, `klook.com`, `getyourguide.com`, `airalo.com`)
    if platform in TRAVELPAYOUTS_PROGRAMS:
        tp_url = _wrap_travelpayouts(cleaned_url, platform, source=source)
        return tp_url or cleaned_url

    return cleaned_url


def enrich_platform_quotes_for_egress(
    quotes: list[dict[str, Any]] | None,
    *,
    source: str = "pwa",
    replace_url: bool = False,
) -> list[dict[str, Any]]:
    """Return a cloned list of platform quotes enriched with click-out `booking_url`
    without EVER mutating the underlying SQLAlchemy JSON payload.
    """
    if not isinstance(quotes, list):
        return []
    enriched: list[dict[str, Any]] = []
    for item in quotes:
        if not isinstance(item, dict):
            continue
        cloned = dict(item)
        raw = cloned.get("url")
        plat_code = cloned.get("platform_code")
        booking = build_booking_url(raw, plat_code, source=source) if isinstance(raw, str) else None
        cloned["booking_url"] = booking
        if replace_url and booking:
            cloned["url"] = booking
        enriched.append(cloned)
    return enriched


def build_alert_clickout(
    raw_url: str | None,
    platform_code: str | None = None,
    *,
    trip_id: int | None = None,
    watch_id: int | None = None,
) -> tuple[str | None, str]:
    """Build push-notification click-out link while preventing chat link-preview bots from
    firing artificial affiliate clicks:
    - If `PUBLIC_BASE_URL` is configured, link to the user's MiniTrip PWA radar detail page
      first so the human clicks the real booking button inside the page.
    - Otherwise wrap with `build_booking_url(..., source='alert')`.
    """
    base = (settings.public_base_url or "").strip().rstrip("/")
    if base and (base.startswith("http://") or base.startswith("https://")):
        qs_parts: list[tuple[str, str]] = [("tab", "radar")]
        if trip_id is not None:
            qs_parts.append(("trip", str(trip_id)))
        if watch_id is not None:
            qs_parts.append(("watch", str(watch_id)))
        return f"{base}/?{urlencode(qs_parts)}", "打开 MiniTrip 比价详情并预订"

    booking_url = build_booking_url(raw_url, platform_code, source="alert")
    return booking_url, "最低价直达"
