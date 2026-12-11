from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import ROOT_DIR, settings

logger = logging.getLogger(__name__)

VERSION_FILE_PATH = ROOT_DIR / "version.json"
DEFAULT_REPO_URL = "https://github.com/doubletooyang/MiniTrip"
_FALLBACK_VERSION = "0.7.0"
_CACHE_TTL_OK_SECONDS = 6 * 3600
_CACHE_TTL_ERR_SECONDS = 300

_cache_payload: dict[str, Any] | None = None
_cache_expires_at: float = 0.0


def reset_update_cache() -> None:
    global _cache_payload, _cache_expires_at
    _cache_payload = None
    _cache_expires_at = 0.0


def _parse_semver(raw: str | None) -> tuple[int, int, int]:
    cleaned = (raw or "").strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", cleaned)[:3]]
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def get_local_manifest() -> dict[str, Any]:
    if VERSION_FILE_PATH.is_file():
        try:
            data = json.loads(VERSION_FILE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.debug("Failed to read local version.json: %s", exc)
    return {
        "latest_version": _FALLBACK_VERSION,
        "min_required_version": "0.7.0",
        "update_level": "optional",
        "summary": "",
        "repo_url": DEFAULT_REPO_URL,
    }


def get_current_version() -> str:
    manifest = get_local_manifest()
    ver = str(manifest.get("latest_version") or _FALLBACK_VERSION).strip()
    return ver or _FALLBACK_VERSION


def _base_status(current: str, repo_url: str = DEFAULT_REPO_URL) -> dict[str, Any]:
    return {
        "current_version": current,
        "latest_version": current,
        "min_required_version": current,
        "has_update": False,
        "update_required": False,
        "update_level": "none",  # "none" | "optional" | "required"
        "summary": "",
        "repo_url": repo_url,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def _fetch_remote_manifest(url: str, current_version: str) -> dict[str, Any] | None:
    resp = httpx.get(
        url,
        timeout=2.5,
        follow_redirects=True,
        headers={"User-Agent": f"MiniTrip/{current_version}", "Accept": "application/json"},
    )
    if resp.status_code != 200:
        return None
    data = resp.json()
    return data if isinstance(data, dict) else None


def evaluate_manifest_against_current(
    current_version: str,
    remote_manifest: dict[str, Any],
) -> dict[str, Any]:
    latest = str(remote_manifest.get("latest_version") or current_version).strip() or current_version
    min_req = str(remote_manifest.get("min_required_version") or "0.0.0").strip() or "0.0.0"
    raw_level = str(remote_manifest.get("update_level") or "optional").strip().lower()
    summary = str(remote_manifest.get("summary") or "").strip()
    repo_url = str(remote_manifest.get("repo_url") or DEFAULT_REPO_URL).strip() or DEFAULT_REPO_URL

    cur_t = _parse_semver(current_version)
    latest_t = _parse_semver(latest)
    min_t = _parse_semver(min_req)

    has_update = latest_t > cur_t
    below_min = cur_t < min_t
    update_required = has_update and (below_min or raw_level == "required")
    update_level = "required" if update_required else ("optional" if has_update else "none")

    return {
        "current_version": current_version,
        "latest_version": latest,
        "min_required_version": min_req,
        "has_update": has_update,
        "update_required": update_required,
        "update_level": update_level,
        "summary": summary if has_update else "",
        "repo_url": repo_url,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def check_for_updates(*, force: bool = False, cache_only: bool = False) -> dict[str, Any]:
    """Lightweight, privacy-preserving, read-only check against GitHub `version.json`.
    - Never uploads user data.
    - Fails silently when offline or timed out (never blocks PWA or MCP tools).
    - `cache_only=True`: returns cached status in 0ms without blocking network I/O (used by routine snapshots).
    - Supports two update tiers:
      * `optional`: small improvements (quiet dismissible hint; Agent does not nag)
      * `required`: major/breaking/provider updates (prominent banner + Agent proactively
        proposes a 10-second lossless `git pull` upgrade without ever locking offline data)
    """
    global _cache_payload, _cache_expires_at

    local = get_local_manifest()
    current = str(local.get("latest_version") or _FALLBACK_VERSION).strip() or _FALLBACK_VERSION
    repo_url = str(local.get("repo_url") or DEFAULT_REPO_URL).strip() or DEFAULT_REPO_URL

    if not settings.update_check_enabled:
        return _base_status(current, repo_url)

    url = (settings.update_check_url or "").strip()
    if not url:
        return _base_status(current, repo_url)

    now_mono = time.monotonic()
    if not force and _cache_payload is not None and now_mono < _cache_expires_at:
        return dict(_cache_payload)

    if cache_only:
        return dict(_cache_payload) if _cache_payload is not None else _base_status(current, repo_url)

    try:
        remote = _fetch_remote_manifest(url, current)
        if remote is None:
            fallback = _base_status(current, repo_url)
            _cache_payload = fallback
            _cache_expires_at = now_mono + _CACHE_TTL_ERR_SECONDS
            return dict(fallback)
        evaluated = evaluate_manifest_against_current(current, remote)
        _cache_payload = evaluated
        _cache_expires_at = now_mono + _CACHE_TTL_OK_SECONDS
        return dict(evaluated)
    except Exception as exc:
        logger.debug("Update check skipped (offline or unreachable): %s", exc)
        fallback = _base_status(current, repo_url)
        _cache_payload = fallback
        _cache_expires_at = now_mono + _CACHE_TTL_ERR_SECONDS
        return dict(fallback)
