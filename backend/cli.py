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

from app.services.scheduler import poll_due_watches_once
from app.services.updater import check_for_updates
import mcp_server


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
    p_tc.add_argument("--base-currency", default="CNY")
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

    p_lcr = s_l.add_parser("convert-receipt")
    p_lcr.add_argument("trip_id", type=int)
    p_lcr.add_argument("receipt_id", type=int)
    p_lcr.add_argument("--json", required=True, dest="payload_json")

    # --- session ---
    p_s = sub.add_parser("session", help="Browser login sessions & push channels")
    s_s = p_s.add_subparsers(dest="action", required=True)
    p_sl = s_s.add_parser("login")
    p_sl.add_argument("platform", default="booking", nargs="?")
    p_sl.add_argument("--wait", type=int, default=120)

    p_sc = s_s.add_parser("import-cookies")
    p_sc.add_argument("--file", required=True)
    p_sc.add_argument("--domain", default="")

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

    if args.domain == "trip":
        if args.action == "list":
            _print_out(mcp_server.list_trips())
        elif args.action == "create":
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
        elif args.action == "poll-due":
            _print_out(asyncio.run(poll_due_watches_once(trip_id=args.trip_id, force=args.force)))
        elif args.action == "booking-link":
            _print_out(mcp_server.generate_booking_link(args.url, platform=args.platform, source=args.source))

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
        elif args.action == "import-cookies":
            raw = Path(args.file).read_text(encoding="utf-8")
            _print_out(asyncio.run(mcp_server.import_platform_cookies(raw, default_domain=args.domain)))
        elif args.action == "add-channel":
            _print_out(mcp_server.add_notification_channel(args.name, args.channel_type, args.credential))
        elif args.action == "pair-phone":
            from app.services.auth_pairing import build_phone_pair_payload

            _print_out(build_phone_pair_payload())

    elif args.domain == "pair-phone":
        from app.services.auth_pairing import build_phone_pair_payload

        _print_out(build_phone_pair_payload())

    elif args.domain == "bricks":
        if args.action == "get":
            _print_out(mcp_server.get_bricks_config())
        elif args.action == "update":
            _print_out(mcp_server.update_bricks_config(json.dumps(_load_json_arg(args.payload_json), ensure_ascii=False)))

    elif args.domain == "version":
        _print_out(check_for_updates(force=args.force))

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
