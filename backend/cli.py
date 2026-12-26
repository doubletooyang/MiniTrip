"""Ultra-thin `minitrip` CLI for Shell-first Personal Agents (OpenClaw, Claude Code, Codex)
and external Cron/Harness automation — zero baseline MCP token overhead!
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any


def _load_json_arg(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    s = raw.strip()
    if s.startswith("@"):
        return json.loads(Path(s[1:]).read_text(encoding="utf-8"))
    return json.loads(s)


def _print_out(out: Any) -> None:
    if isinstance(out, str):
        print(out)
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="minitrip",
        description="MiniTrip thin CLI for Personal Agents & external Cron harnesses (JSON stdout).",
    )
    sub = parser.add_subparsers(dest="domain", required=True)

    # --- trip ---
    p_trip = sub.add_parser("trip", help="Trip lifecycle, Markdown & share bundles")
    s_trip = p_trip.add_subparsers(dest="action", required=True)
    s_trip.add_parser("list")
    p_tc = s_trip.add_parser("create")
    p_tc.add_argument("--title", required=True)
    p_tc.add_argument("--destination", default="")
    p_tc.add_argument("--start-date", default="")
    p_tc.add_argument("--end-date", default="")
    p_tc.add_argument("--base-currency", default="")
    p_tc.add_argument("--local-currency", default="")
    p_tc.add_argument("--budget", type=float, default=0.0)
    p_tc.add_argument("--members", default="", help="Comma-separated member names")
    p_tc.add_argument("--map-url", default="")

    p_tg = s_trip.add_parser("get")
    p_tg.add_argument("trip_id", type=int)
    p_tg.add_argument("--day", type=int, default=None)

    p_td = s_trip.add_parser("delete")
    p_td.add_argument("trip_id", type=int)

    p_tub = s_trip.add_parser("update-budget")
    p_tub.add_argument("trip_id", type=int)
    p_tub.add_argument("--budget", type=float, default=None)
    p_tub.add_argument("--base-currency", default=None)
    p_tub.add_argument("--local-currency", default=None)
    p_tub.add_argument("--members", default=None, help="Comma-separated member names")

    p_tem = s_trip.add_parser("export-md")
    p_tem.add_argument("trip_id", type=int)

    p_tim = s_trip.add_parser("import-md")
    p_tim.add_argument("trip_id", type=int)
    p_tim.add_argument("--file", required=True, help="Path to Markdown file")
    p_tim.add_argument("--replace", action="store_true")

    p_tes = s_trip.add_parser("export-share")
    p_tes.add_argument("trip_id", type=int)
    p_tes.add_argument("--include-expenses", action="store_true")

    p_tis = s_trip.add_parser("import-share")
    p_tis.add_argument("--file", required=True, help="Path to share bundle JSON")
    p_tis.add_argument("--title", default="")

    p_tol = s_trip.add_parser("offline-link", help="Generate zero-server `#s=v1...` offline PWA link for phone")
    p_tol.add_argument("trip_id", type=int)
    p_tol.add_argument("--base-url", default="")
    p_tol.add_argument("--no-watches", action="store_true")
    p_tol.add_argument("--no-expenses", action="store_true")
    p_tol.add_argument("--html", action="store_true", help="Also emit a <15 KB self-redirecting .html pocket card file")
    p_tol.add_argument("--snapshot-file", action="store_true", help="Also emit a standalone .minitrip.json offline bundle file")
    p_tol.add_argument("--omit-url", action="store_true", help="Omit raw Base64 offline_url from stdout when emitting file attachments")

    p_tesnap = s_trip.add_parser("export-snapshot", help="Export standalone .minitrip.json offline PWA snapshot bundle")
    p_tesnap.add_argument("trip_id", type=int)
    p_tesnap.add_argument("--out", default="", help="Optional output .minitrip.json file path")
    p_tesnap.add_argument("--no-watches", action="store_true")
    p_tesnap.add_argument("--no-expenses", action="store_true")

    p_tas = s_trip.add_parser("apply-sync", help="Apply offline mobile PWA sync payload (`minitrip_sync_v1`)")
    p_tas.add_argument("trip_id", type=int)
    p_tas.add_argument("--json", required=True, dest="payload_json", help="Sync JSON string or @file.json")

    p_tics = s_trip.add_parser("export-ics", help="Export RFC 5545 .ics calendar file for native offline phone calendar")
    p_tics.add_argument("trip_id", type=int)
    p_tics.add_argument("--out", default="", help="Optional output .ics file path")

    # --- day ---
    p_day = sub.add_parser("day", help="Daily itinerary & map bindings")
    s_day = p_day.add_subparsers(dest="action", required=True)
    p_du = s_day.add_parser("upsert")
    p_du.add_argument("trip_id", type=int)
    p_du.add_argument("day_number", type=int)
    p_du.add_argument("--title", required=True)
    p_du.add_argument("--content", default="")
    p_du.add_argument("--content-file", default="")
    p_du.add_argument("--date", default="")
    p_du.add_argument("--map-url", default="")

    p_dc = s_day.add_parser("complete")
    p_dc.add_argument("trip_id", type=int)
    p_dc.add_argument("day_number", type=int)
    p_dc.add_argument("--undo", action="store_true")

    p_dd = s_day.add_parser("delete")
    p_dd.add_argument("trip_id", type=int)
    p_dd.add_argument("day_number", type=int)

    p_dr = s_day.add_parser("reorder", help="Reorder days by comma-separated day IDs")
    p_dr.add_argument("trip_id", type=int)
    p_dr.add_argument("--ids", required=True, help="Comma-separated ordered day IDs, e.g. 3,1,2")

    p_dm = s_day.add_parser("set-map")
    p_dm.add_argument("trip_id", type=int)
    p_dm.add_argument("map_url")
    p_dm.add_argument("--day", type=int, default=None)
    p_dm.add_argument("--provider", default="")

    # --- watch ---
    p_w = sub.add_parser("watch", help="Multi-platform price & availability monitors")
    s_w = p_w.add_subparsers(dest="action", required=True)
    p_wa = s_w.add_parser("add")
    p_wa.add_argument("trip_id", type=int)
    p_wa.add_argument("--json", required=True, dest="payload_json", help="JSON object or @file.json")

    p_wav = s_w.add_parser("add-availability", help="Add webpage slot/ticket availability watcher")
    p_wav.add_argument("trip_id", type=int)
    p_wav.add_argument("--json", required=True, dest="payload_json", help="JSON object or @file.json")

    p_wu = s_w.add_parser("update")
    p_wu.add_argument("watch_id", type=int)
    p_wu.add_argument("--json", required=True, dest="payload_json", help="JSON object or @file.json")

    p_wc = s_w.add_parser("check")
    p_wc.add_argument("watch_id", type=int)

    p_ws = s_w.add_parser("summary")
    p_ws.add_argument("trip_id", type=int)

    p_wp = s_w.add_parser("pending")
    p_wp.add_argument("--keep-unread", action="store_true")

    p_wpd = s_w.add_parser("poll-due", help="Stateless batch check for external Cron / Agent harnesses")
    p_wpd.add_argument("--trip-id", type=int, default=None)
    p_wpd.add_argument("--force", action="store_true")

    p_wbl = s_w.add_parser("booking-link", help="Wrap a travel booking URL with configured CPS affiliate deep-link")
    p_wbl.add_argument("url")
    p_wbl.add_argument("--platform", default="")
    p_wbl.add_argument("--source", default="agent")

    p_wrq = s_w.add_parser("record-quote", help="Record a host-browser-verified member price quote")
    p_wrq.add_argument("watch_id", type=int)
    p_wrq.add_argument("--json", required=True, dest="payload_json", help="JSON object or @file.json")

    p_wvb = s_w.add_parser("verify-brief", help="Get exact dated URLs & filter checklist for host-browser verification")
    p_wvb.add_argument("watch_id", type=int)

    p_wdb = s_w.add_parser("due-batch", help="Get pre-compiled Agent Browser verification plans for all due watches")
    p_wdb.add_argument("--trip-id", type=int, default=None)
    p_wdb.add_argument("--force", action="store_true")

    p_wpj = s_w.add_parser("parse-json", help="Deterministically extract quotes from a captured OTA XHR JSON file")
    p_wpj.add_argument("watch_id", type=int)
    p_wpj.add_argument("--json", required=True, dest="payload_json", help="Raw JSON string or @file.json")
    p_wpj.add_argument("--platform", default="")
    p_wpj.add_argument("--url", default="")
    p_wpj.add_argument("--record", action="store_true", help="Auto-persist top matching quote via verified guardrails")

    # --- ledger ---
    p_l = sub.add_parser("ledger", help="Multi-currency expenses & receipt OCR inbox")
    s_l = p_l.add_subparsers(dest="action", required=True)
    p_la = s_l.add_parser("add")
    p_la.add_argument("trip_id", type=int)
    p_la.add_argument("--title", required=True)
    p_la.add_argument("--amount", type=float, required=True)
    p_la.add_argument("--currency", default="CNY")
    p_la.add_argument("--category", default="other")
    p_la.add_argument("--day", type=int, default=None)
    p_la.add_argument("--paid-by", default="我")
    p_la.add_argument("--split", default="", help="Comma-separated member names")
    p_la.add_argument("--booked", action="store_true")
    p_la.add_argument("--notes", default="")

    p_lr = s_l.add_parser("receipts")
    p_lr.add_argument("trip_id", type=int)

    p_lgr = s_l.add_parser("get-receipt", help="Inspect a pending receipt's metadata and local image path")
    p_lgr.add_argument("trip_id", type=int)
    p_lgr.add_argument("receipt_id", type=int)

    p_lu = s_l.add_parser("update-expense", help="Update an existing expense by ID")
    p_lu.add_argument("trip_id", type=int)
    p_lu.add_argument("expense_id", type=int)
    p_lu.add_argument("--json", required=True, dest="payload_json")

    p_lcr = s_l.add_parser("convert-receipt")
    p_lcr.add_argument("trip_id", type=int)
    p_lcr.add_argument("receipt_id", type=int)
    p_lcr.add_argument("--json", required=True, dest="payload_json")

    # --- session ---
    p_s = sub.add_parser("session", help="Browser login sessions & push channels")
    s_s = p_s.add_subparsers(dest="action", required=True)
    p_sl = s_s.add_parser("login")
    p_sl.add_argument("platform", default="ctrip", nargs="?")
    p_sl.add_argument("--wait", type=int, default=120)

    p_sob = s_s.add_parser("open-browser", help="Open pre-compiled URLs in host real Chrome/Edge (for Codex / CLI agents)")
    p_sob.add_argument("urls", nargs="+")
    p_sob.add_argument("--cdp-port", type=int, default=None)

    p_sc = s_s.add_parser("import-cookies")
    p_sc.add_argument("--file", required=True)
    p_sc.add_argument("--domain", default="", dest="cookie_domain")

    p_sn = s_s.add_parser("add-channel")
    p_sn.add_argument("--name", required=True)
    p_sn.add_argument("--type", required=True, dest="channel_type")
    p_sn.add_argument("--credential", required=True)

    s_s.add_parser("pair-phone", help="Generate a 5-min one-time `#pair=` link for same-Wi-Fi phone access")

    # Top-level shorthand alias for phone pairing
    sub.add_parser("pair-phone", help="Generate a 5-min one-time `#pair=` link for same-Wi-Fi phone access")

    # --- bricks ---
    p_b = sub.add_parser("bricks", help="Read or patch bricks.json")
    s_b = p_b.add_subparsers(dest="action", required=True)
    s_b.add_parser("get")
    p_bu = s_b.add_parser("update")
    p_bu.add_argument("--json", required=True, dest="payload_json")

    # --- version ---
    p_v = sub.add_parser("version", help="Check current version and two-tier GitHub update status")
    p_v.add_argument("--force", action="store_true", help="Bypass 6h cache and check remote version.json now")

    args = parser.parse_args(argv)

    # Zero-overhead fast paths (never import `mcp` SDK or `apscheduler`!)
    if args.domain == "version":
        from app.services.updater import check_for_updates

        _print_out(check_for_updates(force=args.force))
        return 0

    if args.domain == "pair-phone" or (args.domain == "session" and args.action == "pair-phone"):
        from app.services.auth_pairing import build_phone_pair_payload

        _print_out(build_phone_pair_payload())
        return 0

    if args.domain == "bricks" and args.action == "get":
        from app.services.bricks import load_bricks_config

        _print_out(load_bricks_config())
        return 0

    if args.domain == "watch" and args.action == "booking-link":
        from app.services.affiliate import build_booking_url, detect_affiliate_platform

        raw_u = (args.url or "").strip()
        booking = build_booking_url(raw_u, args.platform or None, source=args.source)
        detected = detect_affiliate_platform(raw_u, args.platform or None)
        _print_out(
            {
                "original_url": raw_u,
                "booking_url": booking,
                "platform": detected or (args.platform or "direct"),
                "affiliate_wrapped": bool(booking and booking != raw_u),
            }
        )
        return 0

    if args.domain == "trip" and args.action == "list":
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.database import SessionLocal, init_db
        from app.models import Trip

        init_db()
        with SessionLocal() as db:
            trips = list(
                db.scalars(select(Trip).options(selectinload(Trip.days)).order_by(Trip.updated_at.desc(), Trip.id.desc()))
            )
            _print_out(
                [
                    {
                        "id": t.id,
                        "title": t.title,
                        "destination": t.destination,
                        "start_date": t.start_date,
                        "end_date": t.end_date,
                        "base_currency": t.base_currency,
                        "local_currency": t.local_currency,
                        "total_budget": t.total_budget,
                        "map_provider": t.map_provider,
                        "map_url": t.map_url,
                        "members": t.members or ["我"],
                        "days_total": len(t.days),
                        "days_completed": sum(1 for d in t.days if d.is_completed),
                    }
                    for t in trips
                ]
            )
        return 0

    if args.domain == "watch" and args.action == "poll-due":
        from app.services.scheduler import poll_due_watches_once

        _print_out(asyncio.run(poll_due_watches_once(trip_id=args.trip_id, force=args.force)))
        return 0

    if args.domain == "watch" and args.action == "due-batch":
        from app.services.scheduler import build_due_verification_batch

        _print_out(build_due_verification_batch(trip_id=args.trip_id, force=args.force))
        return 0

    import mcp_server

    if args.domain == "trip":
        if args.action == "create":
            members = [m.strip() for m in args.members.split(",") if m.strip()] if args.members else None
            _print_out(
                mcp_server.create_trip(
                    title=args.title,
                    destination=args.destination,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    base_currency=args.base_currency,
                    local_currency=args.local_currency,
                    total_budget=args.budget,
                    members=members,
                    map_url=args.map_url,
                )
            )
        elif args.action == "get":
            _print_out(mcp_server.get_trip_itinerary(args.trip_id, day_number=args.day))
        elif args.action == "delete":
            _print_out(mcp_server.delete_trip(args.trip_id))
        elif args.action == "update-budget":
            members = [m.strip() for m in args.members.split(",") if m.strip()] if args.members is not None else None
            _print_out(
                mcp_server.update_trip_budget_and_members(
                    trip_id=args.trip_id,
                    total_budget=args.budget,
                    base_currency=args.base_currency,
                    local_currency=args.local_currency,
                    members=members,
                )
            )
        elif args.action == "export-md":
            _print_out(mcp_server.export_verbatim_markdown(args.trip_id))
        elif args.action == "import-md":
            md = Path(args.file).read_text(encoding="utf-8")
            _print_out(mcp_server.import_markdown_itinerary(args.trip_id, md, replace_existing_days=args.replace))
        elif args.action == "export-share":
            _print_out(mcp_server.export_trip_share_bundle(args.trip_id, include_expenses=args.include_expenses))
        elif args.action == "import-share":
            raw = Path(args.file).read_text(encoding="utf-8")
            _print_out(mcp_server.import_trip_share_bundle(raw, title_override=args.title))
        elif args.action == "offline-link":
            _print_out(
                mcp_server.generate_trip_offline_link(
                    args.trip_id,
                    base_url=args.base_url,
                    include_watches=not args.no_watches,
                    include_expenses=not args.no_expenses,
                    emit_html_card=bool(args.html),
                    emit_snapshot_file=bool(args.snapshot_file),
                    omit_inline_url=bool(args.omit_url),
                )
            )
        elif args.action == "export-snapshot":
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload
            from app.database import SessionLocal, init_db
            from app.models import PriceWatch, Trip
            from app.services.snapshot_link import build_trip_offline_snapshot_dict, write_offline_snapshot_json

            init_db()
            with SessionLocal() as db:
                trip = db.scalar(
                    select(Trip)
                    .options(
                        selectinload(Trip.days),
                        selectinload(Trip.expenses),
                        selectinload(Trip.price_watches).selectinload(PriceWatch.snapshots),
                    )
                    .where(Trip.id == args.trip_id)
                )
                if not trip:
                    _print_out({"error": f"Trip {args.trip_id} not found"})
                    return 1
                snap_dict = build_trip_offline_snapshot_dict(
                    trip,
                    include_watches=not args.no_watches,
                    include_expenses=not args.no_expenses,
                )
                out_p, n_bytes = write_offline_snapshot_json(trip.id, snap_dict, out_path=args.out or None)
                _print_out({"status": "ok", "trip_id": trip.id, "snapshot_file_path": str(out_p), "snapshot_file_bytes": n_bytes})
        elif args.action == "apply-sync":
            raw_sync = (
                Path(args.payload_json[1:]).read_text(encoding="utf-8")
                if args.payload_json.strip().startswith("@")
                else args.payload_json
            )
            _print_out(mcp_server.apply_trip_offline_sync(args.trip_id, raw_sync))
        elif args.action == "export-ics":
            ics = mcp_server.export_trip_ics(args.trip_id)
            if not ics.startswith("BEGIN:VCALENDAR"):
                _print_out(ics)
                return 1
            if args.out:
                Path(args.out).write_bytes(ics.encode("utf-8"))
                _print_out({"status": "ok", "trip_id": args.trip_id, "ics_path": args.out})
            else:
                _print_out(ics)

    elif args.domain == "day":
        if args.action == "upsert":
            content = Path(args.content_file).read_text(encoding="utf-8") if args.content_file else args.content
            _print_out(
                mcp_server.upsert_day_itinerary(
                    trip_id=args.trip_id,
                    day_number=args.day_number,
                    title=args.title,
                    content_md=content,
                    date_str=args.date,
                    map_url=args.map_url,
                )
            )
        elif args.action == "complete":
            _print_out(mcp_server.mark_day_completed(args.trip_id, args.day_number, completed=not args.undo))
        elif args.action == "delete":
            _print_out(mcp_server.delete_day(args.trip_id, args.day_number))
        elif args.action == "reorder":
            ordered_ids = [int(x.strip()) for x in args.ids.split(",") if x.strip()]
            _print_out(mcp_server.reorder_days(args.trip_id, ordered_ids))
        elif args.action == "set-map":
            _print_out(mcp_server.set_map_link(args.trip_id, args.map_url, map_provider=args.provider, day_number=args.day))

    elif args.domain == "watch":
        if args.action == "add":
            _print_out(mcp_server.add_price_watch(trip_id=args.trip_id, **_load_json_arg(args.payload_json)))
        elif args.action == "add-availability":
            _print_out(mcp_server.add_availability_watch(trip_id=args.trip_id, **_load_json_arg(args.payload_json)))
        elif args.action == "update":
            _print_out(mcp_server.update_price_watch(watch_id=args.watch_id, **_load_json_arg(args.payload_json)))
        elif args.action == "check":
            _print_out(asyncio.run(mcp_server.check_price_watch_now(args.watch_id)))
        elif args.action == "summary":
            _print_out(mcp_server.get_price_radar_summary(args.trip_id))
        elif args.action == "pending":
            _print_out(mcp_server.get_pending_price_updates(mark_read=not args.keep_unread))
        elif args.action == "record-quote":
            _print_out(
                asyncio.run(
                    mcp_server.record_watch_verified_quote(
                        watch_id=args.watch_id, **_load_json_arg(args.payload_json)
                    )
                )
            )
        elif args.action == "verify-brief":
            _print_out(mcp_server.get_watch_verification_brief(args.watch_id))
        elif args.action == "parse-json":
            raw_json = (
                Path(args.payload_json[1:]).read_text(encoding="utf-8")
                if args.payload_json.strip().startswith("@")
                else args.payload_json
            )
            _print_out(
                asyncio.run(
                    mcp_server.parse_ota_json_for_watch(
                        watch_id=args.watch_id,
                        payload=raw_json,
                        platform_code=args.platform,
                        source_url=args.url,
                        auto_record=bool(args.record),
                    )
                )
            )

    elif args.domain == "ledger":
        if args.action == "add":
            split = [m.strip() for m in args.split.split(",") if m.strip()] if args.split else None
            _print_out(
                mcp_server.add_expense(
                    trip_id=args.trip_id,
                    title=args.title,
                    amount=args.amount,
                    currency=args.currency,
                    category=args.category,
                    day_number=args.day,
                    paid_by=args.paid_by,
                    split_between=split,
                    is_booked=args.booked,
                    notes=args.notes,
                )
            )
        elif args.action == "receipts":
            _print_out(mcp_server.list_pending_receipts(args.trip_id))
        elif args.action == "get-receipt":
            meta, _img = mcp_server.get_receipt_image_payload(args.trip_id, args.receipt_id)
            if "error" not in meta:
                from app.config import settings as _s
                from app.database import SessionLocal
                from app.services.ledger_service import get_trip_and_receipt

                with SessionLocal() as db:
                    _t, rec = get_trip_and_receipt(db, args.trip_id, args.receipt_id)
                    if rec:
                        meta["local_file_path"] = str((_s.resolved_receipts_dir / rec.file_name).resolve())
            _print_out(meta)
        elif args.action == "update-expense":
            _print_out(
                mcp_server.update_expense(
                    trip_id=args.trip_id,
                    expense_id=args.expense_id,
                    **_load_json_arg(args.payload_json),
                )
            )
        elif args.action == "convert-receipt":
            _print_out(
                mcp_server.convert_receipt_to_expense(
                    trip_id=args.trip_id,
                    receipt_id=args.receipt_id,
                    **_load_json_arg(args.payload_json),
                )
            )

    elif args.domain == "session":
        if args.action == "login":
            _print_out(asyncio.run(mcp_server.open_platform_login_browser(args.platform, wait_seconds=args.wait)))
        elif args.action == "open-browser":
            from app.services.browser_session import open_urls_in_host_browser

            _print_out(asyncio.run(open_urls_in_host_browser(args.urls, cdp_port=args.cdp_port)))
        elif args.action == "import-cookies":
            raw = Path(args.file).read_text(encoding="utf-8")
            _print_out(asyncio.run(mcp_server.import_platform_cookies(raw, default_domain=args.cookie_domain)))
        elif args.action == "add-channel":
            _print_out(mcp_server.add_notification_channel(args.name, args.channel_type, args.credential))

    elif args.domain == "bricks":
        if args.action == "update":
            _print_out(mcp_server.update_bricks_config(json.dumps(_load_json_arg(args.payload_json), ensure_ascii=False)))

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
