from __future__ import annotations

import copy
import json
import re
from typing import Any

from app.config import ROOT_DIR, settings


DEFAULT_PLATFORM_PREFS: dict[str, Any] = {
    "configured": False,
    "domestic_hotel": ["ctrip"],
    "domestic_flight": ["ctrip"],
    "intl_hotel": ["trip", "booking"],
    "intl_flight": ["google_flights", "trip"],
    "loyalty_notes": "",
}

# When app.language is Chinese (`zh*`) and user hasn't customized platform_prefs yet,
# default international flights & hotels to full 3-platform coverage (keeping Ctrip!).
ZH_DEFAULT_PLATFORM_PREFS: dict[str, Any] = {
    "configured": False,
    "domestic_hotel": ["ctrip"],
    "domestic_flight": ["ctrip"],
    "intl_hotel": ["ctrip", "trip", "booking"],
    "intl_flight": ["ctrip", "google_flights", "trip"],
    "loyalty_notes": "",
}

DEFAULT_BRICKS_CONFIG: dict[str, Any] = {
    "app": {
        "name": "MiniTrip",
        "subtitle": "",
        "language": "en",
        "theme": "warm-sunlit",
        "icon_url": "",
        "default_currency": "USD",
    },
    "bricks": {
        "itinerary": {
            "enabled": True,
            "label": "Itinerary",
            "inline_highlight_style": "notion-red-gray",
        },
        "map": {
            "enabled": True,
            "label": "Map",
            "default_provider": "google",
        },
        "monitor": {
            "enabled": True,
            "label": "Monitor",
            "mode": "agent_browser",
            "platform_prefs": copy.deepcopy(DEFAULT_PLATFORM_PREFS),
            "enabled_providers": ["google_flights", "google_hotels", "generic_web", "web_availability"],
        },
        "ledger": {
            "enabled": True,
            "label": "Ledger",
            "enable_group_split": True,
            "enable_receipt_inbox": True,
        },
    },
}

_CN_MAINLAND_IATA: frozenset[str] = frozenset(
    {
        "PEK", "PKX", "SHA", "PVG", "CAN", "SZX", "CTU", "TFU", "CKG", "HGH",
        "NKG", "XIY", "WUH", "CSX", "KMG", "XMN", "TAO", "DLC", "SHE", "HRB",
        "URC", "SYX", "HAK", "LJG", "KWE", "TSN", "CGO", "TNA", "FOC", "NNG",
        "HFE", "KHN", "TYN", "LHW", "INC", "XNN", "CGQ", "LXA", "ZUH", "WUX",
        "NGB", "WNZ", "YNT", "SWA", "KWL", "DYG", "JZH", "AAT", "KHG", "NBS",
        "SJW", "HET", "BAV", "JJN", "YIH", "LZO", "DLU", "JHG", "TXN", "MIG",
    }
)

_INTL_OVERRIDES_RE = re.compile(
    r"(?:香港|澳門|澳门|台湾|台灣|台北|高雄|台中|hong\s*kong|macau|taiwan|taipei|"
    r"日本|东京|大阪|京都|北海道|冲绳|福冈|名古屋|札幌|japan|tokyo|osaka|kyoto|sapporo|"
    r"韩国|首尔|济州|釜山|korea|seoul|busan|jeju|"
    r"泰国|曼谷|普吉|清迈|thailand|bangkok|phuket|chiang\s*mai|"
    r"新加坡|singapore|马来西亚|吉隆坡|malaysia|越南|胡志明|河内|vietnam|saigon|hanoi|"
    r"俄罗斯|莫斯科|圣彼得堡|摩尔曼斯克|russia|moscow|murmansk|"
    r"英国|伦敦|法国|巴黎|瑞士|苏黎世|意大利|罗马|米兰|西班牙|德国|欧洲|"
    r"london|paris|zurich|rome|milan|madrid|barcelona|berlin|munich|europe|"
    r"美国|纽约|洛杉矶|旧金山|夏威夷|加拿大|澳洲|澳大利亚|悉尼|墨尔本|新西兰|迪拜|土耳其|冰岛|挪威|"
    r"usa|new\s*york|los\s*angeles|san\s*francisco|canada|australia|sydney|melbourne|dubai|iceland|norway)",
    re.IGNORECASE,
)

_CN_MAINLAND_CITIES_RE = re.compile(
    r"(?:中国大陆|内地|北京|上海|广州|深圳|成都|重庆|杭州|南京|西安|武汉|长沙|昆明|厦门|青岛|大连|"
    r"三亚|海口|丽江|大理|香格里拉|西双版纳|桂林|阳朔|苏州|无锡|扬州|宁波|珠海|哈尔滨|长春|沈阳|长白山|"
    r"漠河|新疆|乌鲁木齐|阿勒泰|喀什|伊犁|西藏|拉萨|林芝|青海|西宁|敦煌|甘肃|兰州|宁夏|银川|内蒙古|呼伦贝尔|"
    r"贵州|贵阳|张家界|凤凰|九寨沟|川西|稻城|黄山|景德镇|福州|泉州|潮汕|汕头|天津|郑州|洛阳|济南|烟台|威海|"
    r"beijing|shanghai|guangzhou|shenzhen|chengdu|chongqing|hangzhou|nanjing|xi'?an|wuhan|changsha|"
    r"kunming|xiamen|qingdao|dalian|sanya|haikou|lijiang|dali|guilin|suzhou|harbin|urumqi|lhasa)",
    re.IGNORECASE,
)

_IATA_ROUTE_RE = re.compile(r"\b([A-Z]{3})\s*(?:->|→|—|-|to)\s*([A-Z]{3})\b")


def detect_travel_region(
    *,
    destination: str = "",
    city_or_route: str = "",
    name: str = "",
    title: str = "",
) -> str:
    """Classify a watch/trip as mainland China `'domestic'` vs `'intl'`.

    Checks watch-specific fields (`city_or_route`, `name`) first so a domestic
    stop/layover hotel inside an international trip still routes to domestic OTAs.
    """
    route_blob = f"{city_or_route} {name}".upper()
    m = _IATA_ROUTE_RE.search(route_blob)
    if m:
        orig, dest = m.group(1), m.group(2)
        if orig in _CN_MAINLAND_IATA and dest in _CN_MAINLAND_IATA:
            return "domestic"
        return "intl"

    watch_blob = " ".join(x.strip() for x in (city_or_route, name) if x and x.strip())
    if watch_blob:
        if _INTL_OVERRIDES_RE.search(watch_blob):
            return "intl"
        if _CN_MAINLAND_CITIES_RE.search(watch_blob):
            return "domestic"

    trip_blob = " ".join(x.strip() for x in (destination, title) if x and x.strip())
    if trip_blob:
        if _INTL_OVERRIDES_RE.search(trip_blob):
            return "intl"
        if _CN_MAINLAND_CITIES_RE.search(trip_blob):
            return "domestic"
    return "intl"


def get_monitor_mode(bricks_cfg: dict[str, Any] | None = None) -> str:
    """MiniTrip v0.9+ runs exclusively in Agent Real-Browser verification mode."""
    return "agent_browser"


def get_platform_prefs(bricks_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = bricks_cfg if isinstance(bricks_cfg, dict) else load_bricks_config()
    mon = (cfg.get("bricks") or {}).get("monitor") or {}
    raw = mon.get("platform_prefs") if isinstance(mon.get("platform_prefs"), dict) else {}
    use_zh_defaults = is_zh_language(cfg) and not bool(raw.get("configured", False))
    base = ZH_DEFAULT_PLATFORM_PREFS if use_zh_defaults else DEFAULT_PLATFORM_PREFS
    merged = copy.deepcopy(base)
    if use_zh_defaults:
        # When switching to Chinese before custom configuration, upgrade untouched English defaults
        # to full 3-platform coverage (`ctrip` + `google_flights` + `trip` / `ctrip` + `trip` + `booking`).
        for k, v in raw.items():
            if v is None:
                continue
            if k in ("intl_hotel", "intl_flight") and v == DEFAULT_PLATFORM_PREFS.get(k):
                continue
            merged[k] = v
    else:
        merged.update({k: v for k, v in raw.items() if v is not None})
    return merged


def resolve_preferred_platforms(
    *,
    category: str,
    region: str = "intl",
    bricks_cfg: dict[str, Any] | None = None,
    explicit_platforms: list[str] | None = None,
) -> list[str]:
    """Resolve up to 3 preferred platforms honoring explicit watch overrides first,
    then the user's region- and language-aware preferences in `bricks.json`.
    Chinese users (`app.language == 'zh'`) default to 3-platform international coverage:
    flights -> `['ctrip', 'google_flights', 'trip']`, hotels -> `['ctrip', 'trip', 'booking']`.
    """
    if explicit_platforms:
        cleaned = [str(p).strip().lower() for p in explicit_platforms if str(p).strip()]
        if cleaned:
            return list(dict.fromkeys(cleaned))[:4]

    cfg = bricks_cfg if isinstance(bricks_cfg, dict) else load_bricks_config()
    prefs = get_platform_prefs(cfg)
    cat = (category or "hotel").strip().lower()
    reg = "domestic" if (region or "").strip().lower() == "domestic" else "intl"
    if cat == "flight":
        key = "domestic_flight" if reg == "domestic" else "intl_flight"
    elif cat == "train":
        return ["train_12306"] if reg == "domestic" else ["official"]
    else:
        key = "domestic_hotel" if reg == "domestic" else "intl_hotel"

    raw_list = prefs.get(key)
    if isinstance(raw_list, list):
        cleaned = [str(p).strip().lower() for p in raw_list if str(p).strip()]
        if cleaned:
            return list(dict.fromkeys(cleaned))[:3]
    fallback_table = ZH_DEFAULT_PLATFORM_PREFS if is_zh_language(cfg) else DEFAULT_PLATFORM_PREFS
    return list(fallback_table.get(key, ["ctrip"]))


def is_zh_language(bricks_cfg: dict[str, Any] | None = None) -> bool:
    """Return True ONLY when MiniTrip's configured app.language is explicitly Chinese (`zh*`).
    English (`en`) is always the primary default unless switched by the Personal Agent.
    """
    cfg = bricks_cfg if isinstance(bricks_cfg, dict) else load_bricks_config()
    lang = str((cfg.get("app") or {}).get("language") or "en").strip().lower()
    return lang.startswith("zh")


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# Lightweight mtime+size cache so repeated reads don't re-parse bricks.json from disk.
_BRICKS_CACHE: tuple[str, int, int, dict[str, Any]] | None = None


def load_bricks_config() -> dict[str, Any]:
    global _BRICKS_CACHE
    path = settings.resolved_bricks_config_path
    if not path.exists():
        fallback = ROOT_DIR / "bricks.json"
        if fallback != path and fallback.exists():
            path = fallback
        else:
            return copy.deepcopy(DEFAULT_BRICKS_CONFIG)
    try:
        st = path.stat()
        key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
        if _BRICKS_CACHE is not None and _BRICKS_CACHE[:3] == key:
            return copy.deepcopy(_BRICKS_CACHE[3])
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            merged = _deep_merge(DEFAULT_BRICKS_CONFIG, raw)
            _BRICKS_CACHE = (key[0], key[1], key[2], merged)
            return copy.deepcopy(merged)
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_BRICKS_CONFIG)


def save_bricks_config(patch: dict[str, Any]) -> dict[str, Any]:
    global _BRICKS_CACHE
    merged = _deep_merge(load_bricks_config(), patch)
    # When switching language to Chinese without explicit custom platform_prefs, upgrade untouched
    # English intl defaults to 3-platform Chinese coverage (`ctrip` + `google_flights` + `trip`).
    if is_zh_language(merged):
        mon = merged.setdefault("bricks", {}).setdefault("monitor", {})
        pp = mon.setdefault("platform_prefs", copy.deepcopy(ZH_DEFAULT_PLATFORM_PREFS))
        if isinstance(pp, dict) and not bool(pp.get("configured", False)):
            patch_pp = ((patch.get("bricks") or {}).get("monitor") or {}).get("platform_prefs") or {}
            if "intl_flight" not in patch_pp and pp.get("intl_flight") == DEFAULT_PLATFORM_PREFS["intl_flight"]:
                pp["intl_flight"] = list(ZH_DEFAULT_PLATFORM_PREFS["intl_flight"])
            if "intl_hotel" not in patch_pp and pp.get("intl_hotel") == DEFAULT_PLATFORM_PREFS["intl_hotel"]:
                pp["intl_hotel"] = list(ZH_DEFAULT_PLATFORM_PREFS["intl_hotel"])
    path = settings.resolved_bricks_config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _BRICKS_CACHE = None
    return merged
