from __future__ import annotations

import copy
import json
from typing import Any

from app.config import ROOT_DIR, settings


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


def load_bricks_config() -> dict[str, Any]:
    path = settings.resolved_bricks_config_path
    if not path.exists():
        # Fall back to repo-root template `bricks.json` when using a custom writable data path (e.g. Docker `/data/bricks.json`)
        fallback = ROOT_DIR / "bricks.json"
        if fallback != path and fallback.exists():
            path = fallback
        else:
            return copy.deepcopy(DEFAULT_BRICKS_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return _deep_merge(DEFAULT_BRICKS_CONFIG, raw)
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_BRICKS_CONFIG)


def save_bricks_config(patch: dict[str, Any]) -> dict[str, Any]:
    merged = _deep_merge(load_bricks_config(), patch)
    path = settings.resolved_bricks_config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return merged
