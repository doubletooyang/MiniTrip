from __future__ import annotations

import base64
import hashlib
import html as _html
import json
import re
import threading
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import SessionLocal, init_db
from app.mcp_schemas import OfflineSyncPayloadModel
from app.models import Expense, PriceWatch, Trip, TripDay
from app.services.affiliate import build_booking_url, enrich_platform_quotes_for_egress
from app.services.bricks import is_zh_language, load_bricks_config
from app.services.currency import infer_local_currency
from app.services.fx_live import get_trip_fx_reference
from app.services.ledger_service import create_expense_record

SNAPSHOT_PREFIX = "v1."
MAX_DECOMPRESSED_BYTES = 5 * 1024 * 1024  # 5 MiB safety cap


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def encode_offline_snapshot(payload: dict[str, Any]) -> str:
    """Compress a trip snapshot JSON into a URL-fragment-safe token (`v1.<b64url-deflate-raw>`).
    Uses raw deflate (`wbits=-15`) so modern mobile browsers (iOS Safari 16.4+, Chrome, Edge,
    Firefox) decode it natively with `DecompressionStream('deflate-raw')` and ZERO JS libraries!
    """
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    comp = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15)
    compressed = comp.compress(raw_json) + comp.flush()
    return f"{SNAPSHOT_PREFIX}{_b64url_encode(compressed)}"


def decode_offline_snapshot(token: str) -> dict[str, Any]:
    """Decode a `v1.<b64url>` offline snapshot token back into a dict with zip-bomb protection."""
    cleaned = (token or "").strip()
    if cleaned.startswith("#"):
        cleaned = cleaned[1:]
    if cleaned.startswith("s="):
        cleaned = cleaned[2:]
    if not cleaned.startswith(SNAPSHOT_PREFIX):
        raise ValueError("不支持的离线快照格式（需要 v1. 开头）")
    raw_compressed = _b64url_decode(cleaned[len(SNAPSHOT_PREFIX) :])
    decomp = zlib.decompressobj(wbits=-15)
    raw_bytes = decomp.decompress(raw_compressed, MAX_DECOMPRESSED_BYTES + 1)
    if len(raw_bytes) > MAX_DECOMPRESSED_BYTES or decomp.unconsumed_tail:
        raise ValueError("离线快照超出安全大小限制")
    parsed = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("离线快照内容无效")
    return parsed


def _compute_trip_fingerprint(trip: Trip) -> str:
    created = trip.created_at.isoformat() if trip.created_at else ""
    raw = f"{trip.id}|{created}|{trip.destination or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _fmt_minute_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%MZ")


def _prune_empty(obj: dict[str, Any]) -> dict[str, Any]:
    """Drop None, empty string, and empty dict/list entries to keep URL `#s=` tokens compact."""
    out: dict[str, Any] = {}
    for k, v in obj.items():
        if v is None or v == "" or v == {} or v == []:
            continue
        out[k] = v
    return out


def _is_default_bricks(cfg: dict[str, Any]) -> bool:
    if not isinstance(cfg, dict):
        return False
    app_cfg = cfg.get("app") if isinstance(cfg.get("app"), dict) else {}
    if str(app_cfg.get("language") or "en").strip().lower() != "en":
        return False
    if str(app_cfg.get("name") or "MiniTrip").strip() != "MiniTrip":
        return False
    if str(app_cfg.get("icon_url") or "").strip():
        return False
    if str(app_cfg.get("default_currency") or "USD").strip().upper() != "USD":
        return False
    bricks = cfg.get("bricks")
    if not isinstance(bricks, dict):
        return False
    expected_labels = {
        "itinerary": "Itinerary",
        "map": "Map",
        "monitor": "Monitor",
        "ledger": "Ledger",
    }
    return all(
        isinstance(bricks.get(k), dict)
        and bricks[k].get("enabled", True) is True
        and str(bricks[k].get("label") or default_lbl) == default_lbl
        for k, default_lbl in expected_labels.items()
    )


def build_trip_offline_snapshot_dict(
    trip: Trip,
    *,
    include_watches: bool = True,
    include_expenses: bool = True,
    cache_only_fx: bool = False,
) -> dict[str, Any]:
    """Build a compact, self-contained portable snapshot dict for zero-backend static PWA viewing.
    Omits null/empty defaults, truncates timestamps to minute precision, and deduplicates URLs
    to shrink `#s=v1.` tokens by ~35–55% while preserving 100% compatibility with `snapshotCodec.ts`.
    """
    ordered_days = sorted(trip.days, key=lambda d: (1 if d.is_completed else 0, d.day_number))
    local_curr = infer_local_currency(trip.destination, trip.title, explicit_local=trip.local_currency)
    fx_ref = get_trip_fx_reference(trip.base_currency, local_curr, cache_only=cache_only_fx)

    days_data = [
        _prune_empty(
            {
                "id": d.id,
                "day_number": d.day_number,
                "date_str": d.date_str,
                "title": d.title,
                "summary": d.summary or "",
                "content_md": d.content_md or "",
                "map_provider": d.map_provider,
                "map_url": d.map_url,
                "is_completed": True if d.is_completed else None,
                "updated_at": _fmt_minute_iso(d.updated_at),
            }
        )
        for d in ordered_days
    ]

    watches_data: list[dict[str, Any]] = []
    if include_watches:
        for w in sorted(trip.price_watches, key=lambda x: (not x.is_active, x.id)):
            snaps = sorted(w.snapshots, key=lambda s: s.captured_at)[-12:]
            extra = dict(w.extra_params or {})
            raw_best = w.last_platform_url or w.lowest_platform_url or w.target_url
            booking_u = build_booking_url(raw_best, w.last_platform_code, source="pwa")
            clean_extra = {k: v for k, v in extra.items() if k not in ("last_platform_quotes", "last_alerted_price")}
            w_item = _prune_empty(
                {
                    "id": w.id,
                    "day_number": w.day_number,
                    "category": w.category,
                    "watch_mode": w.watch_mode if w.watch_mode != "price" else None,
                    "provider": w.provider,
                    "name": w.name,
                    "city_or_route": w.city_or_route or "",
                    "check_in": w.check_in,
                    "check_out": w.check_out,
                    "currency": w.currency,
                    "baseline_price": w.baseline_price,
                    "target_price": w.target_price,
                    "last_price": w.last_price,
                    "lowest_price": w.lowest_price,
                    "last_platform": w.last_platform,
                    "last_platform_code": w.last_platform_code,
                    "last_platform_url": w.last_platform_url if w.last_platform_url != booking_u else None,
                    "booking_url": booking_u,
                    "status": w.status if w.status != "ok" else None,
                    "last_error": w.last_error,
                    "is_active": False if not w.is_active else None,
                    "is_available": w.is_available,
                    "last_state_text": w.last_state_text,
                    "extra_params": clean_extra,
                    "platform_quotes": enrich_platform_quotes_for_egress(
                        extra.get("last_platform_quotes"),
                        source="pwa",
                        replace_url=False,
                    ),
                    "snapshots": [
                        _prune_empty(
                            {
                                "id": s.id,
                                "price": s.price,
                                "currency": s.currency if s.currency != w.currency else None,
                                "source_platform": s.source_platform,
                                "platform_code": s.platform_code,
                                "is_anomaly": True if s.is_anomaly else None,
                                "note": s.note or "",
                                "captured_at": _fmt_minute_iso(s.captured_at),
                            }
                        )
                        for s in snaps
                    ],
                }
            )
            watches_data.append(w_item)

    expenses_data: list[dict[str, Any]] = []
    if include_expenses:
        for e in sorted(trip.expenses, key=lambda x: x.id, reverse=True)[:120]:
            expenses_data.append(
                _prune_empty(
                    {
                        "id": e.id,
                        "day_number": e.day_number,
                        "category": e.category,
                        "title": e.title,
                        "amount": e.amount,
                        "currency": e.currency,
                        "paid_by": e.paid_by,
                        "split_between": e.split_between or [e.paid_by],
                        "split_shares": e.split_shares or {},
                        "is_booked": False if not e.is_booked else None,
                        "notes": e.notes or "",
                        "created_at": _fmt_minute_iso(e.created_at),
                    }
                )
            )

    bricks_cfg = load_bricks_config()
    trip_obj = _prune_empty(
        {
            "id": trip.id,
            "title": trip.title,
            "destination": trip.destination or "",
            "start_date": trip.start_date,
            "end_date": trip.end_date,
            "base_currency": trip.base_currency,
            "local_currency": local_curr,
            "total_budget": trip.total_budget,
            "summary_md": trip.summary_md or "",
            "map_provider": trip.map_provider or "google",
            "map_url": trip.map_url,
            "members": list(trip.members or (["我"] if is_zh_language(bricks_cfg) else ["Me"])),
        }
    )
    snap: dict[str, Any] = {
        "schema": "minitrip_snap_v1",
        "exported_at": _fmt_minute_iso(datetime.now(timezone.utc)),
        "trip_fingerprint": _compute_trip_fingerprint(trip),
        "trip": trip_obj,
        "days": days_data,
        "watches": watches_data,
        "expenses": expenses_data,
    }
    if not _is_default_bricks(bricks_cfg):
        snap["bricks"] = bricks_cfg
    if fx_ref:
        snap["fx_ref"] = fx_ref
    return snap


def resolve_static_pwa_base_url(override: str | None = None) -> str:
    from app.services.url_guard import UnsafeUrlError, validate_url_scheme_only

    raw = (override or "").strip()
    if raw:
        try:
            return validate_url_scheme_only(raw).rstrip("/")
        except UnsafeUrlError as exc:
            raise ValueError(f"无效的静态 PWA 基础链接（仅允许 http/https）：{exc}") from exc
    pub = (settings.public_base_url or "").strip()
    if pub:
        try:
            return validate_url_scheme_only(pub).rstrip("/")
        except UnsafeUrlError:
            pass
    default_u = (settings.static_pwa_url or "https://doubletooyang.github.io/MiniTrip").strip()
    return validate_url_scheme_only(default_u).rstrip("/")


def write_offline_pocket_html(
    trip_id: int,
    title: str,
    offline_url: str,
    *,
    days_count: int = 0,
    watches_count: int = 0,
    expenses_count: int = 0,
) -> tuple[Path, int]:
    """Generate a tiny (<15 KB) self-redirecting HTML pocket card file so mobile Personal Agents
    can send it as a chat attachment with ZERO Base64 output tokens in the LLM reply!
    Strictly enforces `http://`/`https://` URL scheme to prevent `javascript:` XSS.
    """
    from app.services.url_guard import UnsafeUrlError, validate_url_scheme_only

    try:
        safe_offline_url = validate_url_scheme_only(offline_url)
    except UnsafeUrlError as exc:
        raise ValueError(f"离线口袋卡仅允许安全的 http/https 链接：{exc}") from exc

    export_dir = settings.resolved_database_path.parent / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    out_path = export_dir / f"minitrip_trip_{int(trip_id)}.html"
    safe_title = _html.escape(title or f"MiniTrip #{trip_id}")
    safe_href = _html.escape(safe_offline_url, quote=True)
    safe_js_url = json.dumps(safe_offline_url).replace("</", "<\\/")
    zh = is_zh_language()
    html_lang = "zh-CN" if zh else "en"
    page_title = f"{safe_title} · MiniTrip 离线口袋卡" if zh else f"{safe_title} · MiniTrip Offline Pocket Card"
    desc_text = (
        f"包含 {days_count} 天行程 · {watches_count} 条监控 · {expenses_count} 笔账单。数据仅保存在链接锚点中，永不上传服务器。"
        if zh
        else f"Includes {days_count} days · {watches_count} watches · {expenses_count} expenses. Stored strictly in the URL fragment and never uploaded to any server."
    )
    btn_text = "打开 MiniTrip 离线口袋版" if zh else "Open MiniTrip Offline Pocket"
    html_doc = (
        f"<!doctype html><html lang='{html_lang}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{page_title}</title>"
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#FAF7F2;color:#2E2A25;font-family:-apple-system,BlinkMacSystemFont,'Inter','PingFang SC',sans-serif;padding:20px}"
        ".c{max-width:420px;width:100%;background:#fff;border:1px solid #EAE2D6;border-radius:18px;padding:22px;box-shadow:0 8px 24px rgba(46,42,37,.06)}"
        "h1{margin:0 0 8px;font-size:19px}p{margin:0 0 16px;font-size:13px;color:#6B5F54;line-height:1.5}"
        "a.btn{display:block;text-align:center;background:#2F6F5E;color:#fff;text-decoration:none;padding:12px 16px;border-radius:12px;font-weight:600;font-size:14px}"
        "</style></head><body><div class='c'>"
        f"<h1>🧳 {safe_title}</h1>"
        f"<p>{desc_text}</p>"
        f"<a class='btn' href=\"{safe_href}\">{btn_text}</a>"
        "</div>"
        f"<script>try{{window.location.replace({safe_js_url});}}catch(_e){{}}</script>"
        "</body></html>"
    )
    raw_bytes = html_doc.encode("utf-8")
    out_path.write_bytes(raw_bytes)
    return out_path, len(raw_bytes)


def write_offline_snapshot_json(
    trip_id: int,
    snap_dict: dict[str, Any],
    *,
    out_path: str | Path | None = None,
) -> tuple[Path, int]:
    """Write a standalone `minitrip_snap_v1` `.minitrip.json` offline bundle file for mobile
    PWA import (zero Base64 LLM output tokens; handles arbitrarily long multi-week trips cleanly).
    """
    if out_path:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        export_dir = settings.resolved_database_path.parent / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        target = export_dir / f"minitrip_trip_{int(trip_id)}.minitrip.json"
    raw_bytes = json.dumps(snap_dict, ensure_ascii=False, indent=2).encode("utf-8")
    target.write_bytes(raw_bytes)
    return target, len(raw_bytes)


def build_offline_pwa_link(
    trip_id: int,
    *,
    base_url: str | None = None,
    include_watches: bool = True,
    include_expenses: bool = True,
    emit_html_card: bool = False,
    emit_snapshot_file: bool = False,
    omit_inline_url: bool = False,
    cache_only_fx: bool = False,
) -> dict[str, Any]:
    """Generate a zero-server `#s=v1.<compressed>` full-screen offline PWA link for mobile Personal Agents.
    Optionally writes a `<15 KB` `.html` redirect pocket card (`emit_html_card=True`) and/or a
    `.minitrip.json` offline snapshot bundle (`emit_snapshot_file=True`, also emitted automatically
    when token exceeds 24,000 chars) so mobile chat agents can attach files directly with zero
    Base64 LLM output tokens.
    """
    resolved_base = resolve_static_pwa_base_url(base_url)
    init_db()
    with SessionLocal() as db:
        trip = db.scalar(
            select(Trip)
            .options(
                selectinload(Trip.days),
                selectinload(Trip.expenses),
                selectinload(Trip.price_watches).selectinload(PriceWatch.snapshots),
            )
            .where(Trip.id == trip_id)
        )
        if not trip:
            return {"error": f"Trip {trip_id} not found"}

        snap_dict = build_trip_offline_snapshot_dict(
            trip,
            include_watches=include_watches,
            include_expenses=include_expenses,
            cache_only_fx=cache_only_fx,
        )
        token = encode_offline_snapshot(snap_dict)
        offline_url = f"{resolved_base}/#s={token}"
        should_emit_snap = bool(emit_snapshot_file) or len(token) > 24_000
        out: dict[str, Any] = {
            "schema": "minitrip_offline_link_v1",
            "trip_id": trip.id,
            "title": trip.title,
            "token_chars": len(token),
            "days_count": len(snap_dict["days"]),
            "watches_count": len(snap_dict["watches"]),
            "expenses_count": len(snap_dict["expenses"]),
            "privacy_note": "数据压缩存放在 URL `#s=` 锚点或本地离线包中，永不上传任何服务器；手机点开后自动写入本地 IndexedDB，断网也可全屏查看、打钩与记账。",
        }
        if not (omit_inline_url and (emit_html_card or should_emit_snap)):
            out["offline_url"] = offline_url
        else:
            out["offline_url_omitted"] = True
            out["pwa_base_url"] = resolved_base
        if emit_html_card:
            card_path, card_bytes = write_offline_pocket_html(
                trip.id,
                trip.title,
                offline_url,
                days_count=len(snap_dict["days"]),
                watches_count=len(snap_dict["watches"]),
                expenses_count=len(snap_dict["expenses"]),
            )
            out["html_card_path"] = str(card_path)
            out["html_card_bytes"] = card_bytes
        if should_emit_snap:
            snap_path, snap_bytes = write_offline_snapshot_json(trip.id, snap_dict)
            out["snapshot_file_path"] = str(snap_path)
            out["snapshot_file_bytes"] = snap_bytes
        if len(token) > 24_000:
            out["warning"] = (
                "该行程内容较长，已自动导出 `.minitrip.json` 离线包文件（可发给用户在静态 PWA 点「导入离线包」一键载入，避免聊天软件截断超长链接）。"
                if is_zh_language()
                else "This trip is large; a `.minitrip.json` offline bundle file was automatically exported so the user can import it in the static PWA without chat URL truncation."
            )
        return out


def _extract_sync_json(raw_sync: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw_sync, dict):
        return raw_sync
    text = str(raw_sync or "").strip()
    if not text:
        raise ValueError("同步内容为空")

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []

    # 1. Try greedy code-fence extraction first (safe even if content_md inside JSON contains ```)
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                if obj.get("schema") == "minitrip_sync_v1":
                    return obj
                candidates.append(obj)
        except Exception:
            pass

    # 2. Scan every `{` position with raw_decode (survives preamble text like `{东京}`!)
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                if obj.get("schema") == "minitrip_sync_v1":
                    return obj
                candidates.append(obj)
            pos = max(idx + 1, end)
        except Exception:
            pos = idx + 1

    if candidates:
        return candidates[0]
    raise ValueError("无法从内容中解析出有效的 `minitrip_sync_v1` JSON 数据")


_SYNC_LOCKS_GUARD = threading.Lock()
_TRIP_SYNC_LOCKS: dict[int, threading.Lock] = {}


def _get_trip_sync_lock(trip_id: int) -> threading.Lock:
    with _SYNC_LOCKS_GUARD:
        lock = _TRIP_SYNC_LOCKS.get(trip_id)
        if lock is None:
            lock = threading.Lock()
            _TRIP_SYNC_LOCKS[trip_id] = lock
        return lock


def apply_offline_sync_payload(trip_id: int | None, raw_sync: str | dict[str, Any]) -> dict[str, Any]:
    """Apply offline mobile PWA edits (`minitrip_sync_v1`: day edits, day completions, and new
    offline expenses) back into the authoritative SQLite DB with strict Pydantic validation,
    explicit target trip verification, DB-column idempotency (`client_sync_id`), per-trip
    concurrency lock + SAVEPOINT duplicate handling, and single-transaction atomicity.
    """
    init_db()
    if trip_id is None or isinstance(trip_id, bool) or int(trip_id) <= 0:
        raise ValueError("必须显式指定有效的目标 trip_id，禁止仅凭粘贴内容自行决定写入哪个行程")
    explicit_tid = int(trip_id)

    raw_dict = _extract_sync_json(raw_sync)
    try:
        parsed = OfflineSyncPayloadModel.model_validate(raw_dict)
    except ValidationError as exc:
        first_err = exc.errors()[0]
        loc = ".".join(str(p) for p in first_err.get("loc", ()))
        msg = first_err.get("msg", "参数格式错误")
        raise ValueError(f"离线同步数据校验失败（{loc or 'payload'}）：{msg}") from exc

    if parsed.trip_id is not None and parsed.trip_id != explicit_tid:
        raise ValueError(
            f"同步数据指向行程 #{parsed.trip_id}，与指定的目标行程 #{explicit_tid} 不一致，已拒绝写入以防串写"
        )

    with _get_trip_sync_lock(explicit_tid):
        with SessionLocal() as db:
            trip = db.scalar(
                select(Trip)
                .options(selectinload(Trip.days), selectinload(Trip.expenses))
                .where(Trip.id == explicit_tid)
            )
            if not trip:
                return {"error": f"Trip {explicit_tid} not found"}

            if parsed.trip_fingerprint:
                expected_fp = _compute_trip_fingerprint(trip)
                if parsed.trip_fingerprint != expected_fp:
                    raise ValueError("同步数据的行程指纹与目标行程不匹配，已拒绝写入以防跨行程串写")

            days_by_id = {d.id: d for d in trip.days}
            days_by_num = {d.day_number: d for d in trip.days}

            # Pre-validate ALL day locators strictly BEFORE mutating anything:
            # if `day_id` is supplied, it MUST belong to this trip (never silently fall back to `day_number`).
            resolved_day_edits: list[tuple[TripDay, Any]] = []
            for idx, de in enumerate(parsed.day_edits):
                target_day: TripDay | None = None
                if de.day_id is not None:
                    target_day = days_by_id.get(de.day_id)
                elif de.day_number is not None:
                    target_day = days_by_num.get(de.day_number)
                if target_day is None:
                    raise ValueError(
                        f"day_edits[{idx}] 找不到对应的行程日程（day_id={de.day_id}, day_number={de.day_number}），已整批中止回滚"
                    )
                resolved_day_edits.append((target_day, de))

            # Deduplicate using immutable DB column `Expense.client_sync_id` (plus legacy notes fallback)
            existing_sync_ids: set[str] = set()
            for ex in trip.expenses:
                if ex.client_sync_id:
                    existing_sync_ids.add(ex.client_sync_id)
                for m in re.findall(r"\[sync:([a-zA-Z0-9_-]+)\]", ex.notes or ""):
                    existing_sync_ids.add(m)

            applied_days = 0
            added_expenses = 0
            skipped_duplicates = 0

            try:
                for target_day, de in resolved_day_edits:
                    changed = False
                    if de.title is not None:
                        target_day.title = de.title.strip()
                        changed = True
                    if de.content_md is not None:
                        target_day.content_md = de.content_md
                        changed = True
                    if de.is_completed is not None:
                        target_day.is_completed = de.is_completed
                        target_day.completed_at = datetime.now(timezone.utc) if de.is_completed else None
                        changed = True
                    if changed:
                        applied_days += 1

                for ne in parsed.new_expenses:
                    cid = ne.client_id
                    if cid in existing_sync_ids:
                        skipped_duplicates += 1
                        continue
                    try:
                        with db.begin_nested():
                            create_expense_record(
                                db,
                                trip,
                                title=ne.title,
                                amount=ne.amount,
                                currency=ne.currency or trip.base_currency,
                                category=ne.category or "other",
                                day_number=ne.day_number,
                                paid_by=ne.paid_by or (trip.members[0] if trip.members else "我"),
                                split_between=ne.split_between,
                                split_shares=ne.split_shares,
                                is_booked=ne.is_booked,
                                client_sync_id=cid,
                                notes=ne.notes.strip(),
                                commit=False,
                            )
                    except IntegrityError:
                        # Concurrent/duplicate unique index hit on `(trip_id, client_sync_id)`: skip idempotently
                        existing_sync_ids.add(cid)
                        skipped_duplicates += 1
                        continue
                    existing_sync_ids.add(cid)
                    added_expenses += 1

                db.commit()
            except Exception as exc:
                db.rollback()
                if isinstance(exc, ValueError):
                    raise
                raise ValueError(f"离线同步事务执行失败并已整批回滚：{exc}") from exc

            return {
                "status": "ok",
                "trip_id": trip.id,
                "title": trip.title,
                "applied_days": applied_days,
                "added_expenses": added_expenses,
                "skipped_duplicate_expenses": skipped_duplicates,
                "errors": [],
                "message": f"已原子同步 {applied_days} 天行程修改、新增 {added_expenses} 笔离线账单（跳过 {skipped_duplicates} 笔重复项）。",
            }
