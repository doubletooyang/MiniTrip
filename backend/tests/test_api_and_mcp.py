from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

TEST_DB = Path(__file__).resolve().parent / ".test_minitrip_v6.db"
TEST_RECEIPTS = Path(__file__).resolve().parent / ".test_receipts"
TEST_BRICKS = Path(__file__).resolve().parent / ".test_bricks.json"
os.environ["DATABASE_PATH"] = str(TEST_DB)
os.environ["RECEIPTS_DIR"] = str(TEST_RECEIPTS)
os.environ["BRICKS_CONFIG_PATH"] = str(TEST_BRICKS)
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ["BACKEND_HOST"] = "127.0.0.1"
os.environ["ACCESS_TOKEN"] = ""
os.environ["MCP_AUTH_TOKEN"] = ""

from app.database import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import PriceWatch  # noqa: E402
from app.providers.base import NoMatchingInventoryError  # noqa: E402
from app.providers.google_flights import GoogleFlightsProvider, _parse_trip_flight_page  # noqa: E402
from app.providers.google_hotels import (  # noqa: E402
    GoogleHotelsProvider,
    _inject_hotel_dates_into_url,
    _parse_agoda_room_page,
    _parse_booking_room_table,
    _parse_trip_hotel_page,
)
from app.services.anomaly import evaluate_price_change  # noqa: E402
from app.services.browser_session import RenderedPage  # noqa: E402
from app.services.markdown_io import strip_bare_map_links  # noqa: E402
from app.services.scheduler import _is_watch_expired, run_price_check  # noqa: E402
import mcp_server  # noqa: E402


@pytest.fixture(scope="module")
def client():
    if TEST_DB.exists():
        TEST_DB.unlink()
    from app.services.bricks import DEFAULT_BRICKS_CONFIG

    TEST_BRICKS.write_text(json.dumps(DEFAULT_BRICKS_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    with TestClient(app) as c:
        yield c
    engine.dispose()
    if TEST_DB.exists():
        TEST_DB.unlink()
    for extra in TEST_DB.parent.glob(".test_minitrip_v6.db*"):
        extra.unlink(missing_ok=True)
    if TEST_BRICKS.exists():
        TEST_BRICKS.unlink()
    if TEST_RECEIPTS.exists():
        for f in TEST_RECEIPTS.iterdir():
            f.unlink(missing_ok=True)
        TEST_RECEIPTS.rmdir()


@pytest.fixture(scope="module")
def sample_trip_id(client: TestClient) -> int:
    # Fresh startup must be completely clean (zero pre-seeded demo trips!)
    assert client.get("/api/trips").json() == []

    created = json.loads(
        mcp_server.create_trip(
            title="UnitTest 3-Day Fixture",
            destination="Japan",
            start_date="2027-03-18",
            end_date="2027-03-20",
            base_currency="CNY",
            local_currency="JPY",
            total_budget=12000,
            members=["我", "旅伴A"],
            map_url="https://www.google.com/maps/d/edit?mid=testmap123",
        )
    )
    tid = created["id"]
    mcp_server.upsert_day_itinerary(
        trip_id=tid,
        day_number=1,
        date_str="2027-03-18",
        title="Day 1｜Arrival Fixture",
        content_md="- [ ] **13:00 ｜ `Airport Terminal 2` Arrival Check-in**\n\nhttps://www.google.com/maps/d/edit?mid=testmap123\n",
    )
    mcp_server.upsert_day_itinerary(
        trip_id=tid,
        day_number=2,
        date_str="2027-03-19",
        title="Day 2｜Activity Fixture",
        content_md="- [ ] **09:00 ｜ Landmark Visit**\n",
    )
    mcp_server.upsert_day_itinerary(
        trip_id=tid,
        day_number=3,
        date_str="2027-03-20",
        title="Day 3｜Departure Fixture",
        content_md="- [ ] **14:00 ｜ Airport Express Transfer**\n",
    )
    mcp_server.add_expense(
        trip_id=tid,
        title="往返机票",
        amount=4800,
        currency="CNY",
        category="flight",
        day_number=1,
        paid_by="旅伴A",
        split_between=["我", "旅伴A"],
        is_booked=True,
    )
    mcp_server.add_price_watch(
        trip_id=tid,
        name="Fixture Hotel Watch",
        category="hotel",
        check_in="2027-03-18",
        check_out="2027-03-20",
        target_url="https://www.booking.com/hotel/jp/example-hotel.html",
        currency="CNY",
        day_number=1,
    )
    mcp_server.add_price_watch(
        trip_id=tid,
        name="Fixture Flight Watch",
        category="flight",
        city_or_route="PVG -> NRT",
        check_in="2027-03-18",
        check_out="2027-03-20",
        currency="CNY",
        day_number=1,
    )
    return tid


def test_clean_itinerary_and_map_link_stripping(client: TestClient, sample_trip_id: int):
    detail = client.get(f"/api/trips/{sample_trip_id}").json()
    assert detail["map_provider"] == "google"
    assert "google.com/maps/d/" in (detail["map_url"] or "")
    # Bare map URL must be stripped out of itinerary Markdown into map slot
    assert "google.com/maps/d/" not in detail["days"][0]["content_md"]
    assert "`Airport Terminal 2`" in detail["days"][0]["content_md"]


def test_strip_bare_map_links_moves_url_to_map_module():
    raw = "Arrival note.\n\nhttps://www.google.com/maps/d/edit?mid=abc123&usp=sharing\n\n- [ ] Dinner"
    clean, prov, url = strip_bare_map_links(raw)
    assert "google.com" not in clean
    assert prov == "google"
    assert url == "https://www.google.com/maps/d/edit?mid=abc123&usp=sharing"


def test_day_complete_sinks_to_bottom_and_restores(client: TestClient, sample_trip_id: int):
    detail = client.get(f"/api/trips/{sample_trip_id}").json()
    day1_id = detail["days"][0]["id"]

    client.post(f"/api/trips/{sample_trip_id}/days/{day1_id}/toggle-complete")
    after = client.get(f"/api/trips/{sample_trip_id}").json()["days"]
    assert after[0]["day_number"] == 2
    assert after[-1]["day_number"] == 1

    client.post(f"/api/trips/{sample_trip_id}/days/{day1_id}/toggle-complete")
    restored = client.get(f"/api/trips/{sample_trip_id}").json()["days"]
    assert restored[0]["day_number"] == 1


def test_day_reorder_drag_to_first_and_delete_renumbers(client: TestClient):
    created = client.post(
        "/api/trips",
        json={"title": "排序删除测试", "start_date": "2027-05-01", "base_currency": "CNY"},
    ).json()
    trip_id = created["id"]
    d2 = client.post(f"/api/trips/{trip_id}/days", json={"day_number": 2, "title": "Day 2｜京都"}).json()
    d3 = client.post(f"/api/trips/{trip_id}/days", json={"day_number": 3, "title": "Day 3｜奈良"}).json()
    d1_id = created["days"][0]["id"]

    reordered = client.post(
        f"/api/trips/{trip_id}/days/reorder",
        json={"ordered_day_ids": [d3["id"], d1_id, d2["id"]]},
    )
    assert reordered.status_code == 200
    days = reordered.json()["days"]
    assert days[0]["id"] == d3["id"]
    assert days[0]["day_number"] == 1
    assert days[0]["title"].startswith("Day 1｜奈良")
    assert days[0]["date_str"] == "2027-05-01"

    after_del = client.delete(f"/api/trips/{trip_id}/days/{d1_id}")
    assert after_del.status_code == 200
    rem = after_del.json()["days"]
    assert [d["day_number"] for d in rem] == [1, 2]
    assert rem[1]["title"].startswith("Day 2｜京都")
    assert rem[1]["date_str"] == "2027-05-02"
    client.delete(f"/api/trips/{trip_id}")


def test_multi_currency_group_budget_edit_and_receipt_photo_mcp_loop(client: TestClient, sample_trip_id: int):
    trip_id = sample_trip_id
    upd = client.patch(f"/api/trips/{trip_id}", json={"total_budget": 16800, "members": ["我", "旅伴A", "旅伴B"]})
    assert upd.status_code == 200
    assert upd.json()["total_budget"] == 16800

    upload = client.post(
        f"/api/trips/{trip_id}/receipts",
        files={"file": ("ramen_receipt.jpg", b"\xff\xd8\xff\xe0fakejpegbytes", "image/jpeg")},
        data={"day_number": "1", "uploaded_by": "我", "note": "新宿拉面小票"},
    )
    assert upload.status_code == 201
    receipt_id = upload.json()["id"]
    assert client.get(f"/api/receipts/{receipt_id}/image").status_code == 200

    pending = json.loads(mcp_server.list_pending_receipts(trip_id))
    assert any(r["receipt_id"] == receipt_id for r in pending)

    converted = json.loads(
        mcp_server.convert_receipt_to_expense(
            trip_id=trip_id,
            receipt_id=receipt_id,
            title="一兰拉面新宿店",
            amount=3600,
            currency="JPY",
            category="food",
            day_number=1,
            paid_by="我",
            split_between=["我", "旅伴A"],
            notes="Agent 识图入账",
        )
    )
    exp_id = converted["expense_id"]

    patched = client.patch(
        f"/api/trips/{trip_id}/expenses/{exp_id}",
        json={"amount": 3800, "notes": "加了替玉和抹茶杏仁豆腐"},
    )
    assert patched.status_code == 200
    assert patched.json()["amount"] == 3800
    assert patched.json()["receipt_id"] == receipt_id

    summary = client.get(f"/api/trips/{trip_id}/expenses/summary").json()
    assert summary["total_budget"] == 16800
    assert summary["prioritized_currencies"][:2] == ["CNY", "JPY"]
    assert "CNY" in summary["totals_by_currency"] and "JPY" in summary["totals_by_currency"]
    settlement_currencies = {s["currency"] for s in summary["settlements"]}
    assert "CNY" in settlement_currencies and "JPY" in settlement_currencies

    # Verify UK traveler visiting China gets ["GBP", "CNY"] prioritized first
    uk_trip = client.post(
        "/api/trips",
        json={"title": "China Highlights", "destination": "Beijing & Shanghai, China", "base_currency": "GBP"},
    ).json()
    uk_sum = client.get(f"/api/trips/{uk_trip['id']}/expenses/summary").json()
    assert uk_sum["prioritized_currencies"][:2] == ["GBP", "CNY"]
    client.delete(f"/api/trips/{uk_trip['id']}")

    # Click-to-rename member cascades cleanly to expenses
    ren = client.post(
        f"/api/trips/{trip_id}/expenses/rename-member",
        json={"old_name": "旅伴A", "new_name": "小李"},
    )
    assert ren.status_code == 200
    assert "小李" in ren.json()["members"] and "旅伴A" not in ren.json()["members"]
    exp_after = client.get(f"/api/trips/{trip_id}/expenses").json()
    assert any(e["paid_by"] == "小李" for e in exp_after)

    # Bulk clear pending receipts
    client.post(f"/api/trips/{trip_id}/receipts", files={"file": ("r1.jpg", b"\xff\xd8\xff\xe0img1", "image/jpeg")})
    client.post(f"/api/trips/{trip_id}/receipts", files={"file": ("r2.jpg", b"\xff\xd8\xff\xe0img2", "image/jpeg")})
    assert len(client.get(f"/api/trips/{trip_id}/receipts?status=pending").json()) == 2
    assert client.delete(f"/api/trips/{trip_id}/receipts").status_code == 204
    assert len(client.get(f"/api/trips/{trip_id}/receipts?status=pending").json()) == 0


def test_providers_registry_and_two_tier_anomaly(client: TestClient, sample_trip_id: int):
    watches = client.get(f"/api/trips/{sample_trip_id}/watches").json()
    hotel = next(w for w in watches if w["category"] == "hotel")
    flight = next(w for w in watches if w["category"] == "flight")
    assert hotel["provider"] == "google_hotels"
    assert flight["provider"] == "google_flights"

    provs = client.get("/api/providers").json()["providers"]
    prov_ids = {p["id"] for p in provs}
    assert "demo" not in prov_ids
    assert {"google_flights", "google_hotels", "generic_web", "web_availability"}.issubset(prov_ids)

    major = evaluate_price_change(
        new_price=720,
        currency="CNY",
        baseline_price=1300,
        target_price=1050,
        drop_percent_threshold=10,
        bug_deal_percent_threshold=35,
        historical_prices=[1300, 1280, 1310, 1290],
        typical_low=1050,
    )
    assert major.severity == "bug_deal"
    assert major.should_notify is True
    assert major.notify_agent_hint is False

    minor = evaluate_price_change(
        new_price=1240,
        currency="CNY",
        baseline_price=1300,
        target_price=1050,
        drop_percent_threshold=10,
        bug_deal_percent_threshold=35,
        historical_prices=[1295, 1300, 1290],
        typical_low=1050,
    )
    assert minor.severity == "minor_change"
    assert minor.should_notify is False
    assert minor.notify_agent_hint is True


def test_minitrip_bricks_share_bundle_fx_and_channels(client: TestClient, sample_trip_id: int):
    from app.services.updater import get_current_version

    health = client.get("/api/health").json()
    assert health["app"] == "MiniTrip"
    assert health["version"] == get_current_version()

    bricks = client.get("/api/bricks").json()
    assert bricks["app"]["name"] == "MiniTrip"
    assert bricks["app"]["subtitle"] == ""

    guide = mcp_server.get_style_guide()
    assert "English-first" in guide and ".ics" in guide
    assert "login_browser" in guide
    assert "zhanglong-ustc/flight-price-monitor" in guide

    # Daily live FX endpoint
    fx = client.get(f"/api/trips/{sample_trip_id}/fx-rate").json()
    assert fx["base_currency"] == "CNY"
    assert fx["local_currency"] == "JPY"
    assert fx["reference"]["unit"] == 100
    assert "100 JPY" in fx["reference"]["display_text"]
    assert fx["rates_to_base"]["JPY"] > 0

    # Privacy-safe share bundle export & import
    bundle_str = mcp_server.export_trip_share_bundle(trip_id=sample_trip_id, include_watches=True, include_expenses=False)
    bundle_obj = json.loads(bundle_str)
    assert bundle_obj["format"] == "minitrip_share_v1"
    assert len(bundle_obj["days"]) == 3
    assert "expenses" not in bundle_obj
    assert len(bundle_obj.get("watches") or []) >= 2

    imported = json.loads(mcp_server.import_trip_share_bundle(bundle_str, title_override="好友收到的攻略"))
    assert imported["imported_days"] == 3
    assert imported["imported_watches"] == len(bundle_obj["watches"])
    client.delete(f"/api/trips/{imported['trip_id']}")

    # Plain-credential notification channel MCP tool
    ch_res = json.loads(mcp_server.add_notification_channel("测试企微", "wecom", "my-plain-key-123"))
    assert ch_res["channel_type"] == "wecom"
    client.delete(f"/api/notifications/channels/{ch_res['id']}")

    # Availability watch creation via MCP
    avail = json.loads(
        mcp_server.add_availability_watch(
            trip_id=sample_trip_id,
            name="餐厅放位测试",
            target_url="https://www.tablecheck.com/",
            category="dining",
            watch_keyword="满席,Sold Out",
            trigger_when="disappears",
            day_number=2,
            provider="web_availability",
        )
    )
    assert avail["watch_mode"] == "availability"


def test_booking_room_table_parser_tax_included_and_strict_filters():
    sample_html = """
    <html><body>
    <table id="hprt-table"><tbody>
      <tr class="js-rt-block-row">
        <td><a class="hprt-roomtype-icon-link">Superior Queen Room</a></td>
        <td>不含早餐 · 不可退款</td>
        <td>
          <span class="bui-price-display__original">原价 20,232元</span>
          <span class="bui-price-display__value">现价 9,155元</span>
          <div class="prd-taxes-and-fees-under-price">含税费</div>
        </td>
      </tr>
      <tr class="js-rt-block-row">
        <td>含早餐 · 免费取消</td>
        <td>
          <span class="bui-price-display__value">9,600元</span>
          <div class="prd-taxes-and-fees-under-price">+580元税费和其他费用</div>
        </td>
      </tr>
      <tr class="js-rt-block-row">
        <td><a class="hprt-roomtype-icon-link">Deluxe Twin Room</a></td>
        <td>含早餐 · 免费取消</td>
        <td>
          <span class="bui-price-display__value">10,800元</span>
          <div class="prd-taxes-and-fees-under-price">含税费</div>
        </td>
      </tr>
    </tbody></table>
    </body></html>
    """

    url = "https://www.booking.com/hotel/jp/tokyu-stay-shinjuku.html"
    w_default = SimpleNamespace(
        check_in="2027-03-18",
        check_out="2027-03-22",
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={"adults": 2, "rooms": 1, "price_mode": "total_tax_included"},
    )
    res_default = _parse_booking_room_table(sample_html, w_default, url, "Playwright")
    assert res_default is not None
    assert res_default.price == 9155.0

    w_night = SimpleNamespace(**{**w_default.__dict__, "extra_params": {"price_mode": "per_night"}})
    assert _parse_booking_room_table(sample_html, w_night, url, "Playwright").price == 2288.75

    w_bf = SimpleNamespace(**{**w_default.__dict__, "extra_params": {"breakfast": True, "free_cancellation": True}})
    res_bf = _parse_booking_room_table(sample_html, w_bf, url, "Playwright")
    assert res_bf is not None and res_bf.price == 10180.0 and res_bf.raw_meta["tax_added"] == 580.0

    w_twin = SimpleNamespace(**{**w_default.__dict__, "extra_params": {"breakfast": True, "free_cancellation": True, "room_keyword": "双床|Twin"}})
    assert _parse_booking_room_table(sample_html, w_twin, url, "Playwright").price == 10800.0

    w_suite = SimpleNamespace(**{**w_default.__dict__, "extra_params": {"room_keyword": "套房|Suite"}})
    with pytest.raises(NoMatchingInventoryError):
        _parse_booking_room_table(sample_html, w_suite, url, "Playwright")

    dated = _inject_hotel_dates_into_url(
        url,
        SimpleNamespace(
            check_in="2027-03-18",
            check_out="2027-03-22",
            currency="JPY",
            extra_params={"adults": 3, "children": 2, "children_ages": [5, 9], "rooms": 2},
        ),
    )
    assert "group_adults=3" in dated and "group_children=2" in dated and "age=5" in dated and "no_rooms=2" in dated


def test_flight_hidden_filters_and_all_in_defaults():
    from fli.models import MaxStops

    watch = SimpleNamespace(
        check_in="2027-03-18",
        check_out="2027-03-22",
        currency="CNY",
        extra_params={
            "adults": 2,
            "children": 1,
            "infants": 1,
            "seat": "economy",
            "max_stops": 0,
            "carry_on_bags": 1,
            "checked_bags": 2,
            "airlines_exclude": ["9C"],
            "departure_time_window": "08:00-14:00",
            "max_duration_minutes": 240,
        },
    )
    flt = GoogleFlightsProvider()._build_fli_filters(watch, "PVG", "NRT")
    assert flt.exclude_basic_economy is True
    assert flt.passenger_info.adults == 2
    assert flt.passenger_info.children == 1
    assert flt.stops == MaxStops.NON_STOP
    assert flt.bags is not None and flt.bags.checked_bags == 2 and flt.bags.carry_on is True
    assert flt.max_duration == 240
    assert flt.flight_segments[0].time_restrictions.earliest_departure == 8


def test_global_160_currencies_and_mcp_update_price_watch(client: TestClient):
    vn_created = json.loads(
        mcp_server.create_trip(
            title="越南胡志明美食之旅",
            destination="Ho Chi Minh City",
            base_currency="CNY",
            local_currency="VND",
            total_budget=8000,
        )
    )
    vn_id = vn_created["id"]
    assert vn_created["local_currency"] == "VND"

    mcp_server.add_expense(trip_id=vn_id, title="河粉午餐", amount=450000, currency="VND", category="food")
    mcp_server.add_expense(trip_id=vn_id, title="冰岛转机纪念品", amount=12000, currency="ISK", category="shopping")

    summary = client.get(f"/api/trips/{vn_id}/expenses/summary").json()
    assert summary["prioritized_currencies"][:3] == ["CNY", "VND", "ISK"]

    fx = client.get(f"/api/trips/{vn_id}/fx-rate").json()
    assert fx["local_currency"] == "VND"
    assert fx["reference"]["unit"] == 10000
    assert "10,000 VND" in fx["reference"]["display_text"]

    w_res = json.loads(
        mcp_server.add_price_watch(
            trip_id=vn_id,
            name="西贡柏悦酒店",
            category="hotel",
            check_in="2027-06-01",
            check_out="2027-06-04",
            target_url="https://www.booking.com/hotel/vn/park-hyatt-saigon.html",
            currency="CNY",
            adults=2,
            rooms=1,
            breakfast=True,
            free_cancellation=True,
            room_keyword="双床|Twin",
            active_until="2027-05-30",
        )
    )
    wid = w_res["id"]

    with SessionLocal() as db:
        watch = db.get(PriceWatch, wid)
        assert watch is not None
        assert _is_watch_expired(watch, today=date(2027, 5, 30)) is False
        assert _is_watch_expired(watch, today=date(2027, 5, 31)) is True

        fake_provider = AsyncMock()
        fake_provider.fetch_price.side_effect = NoMatchingInventoryError("没有符合含早餐+双床的房型")
        with patch("app.services.scheduler.get_provider", return_value=fake_provider):
            check_out = asyncio.run(run_price_check(db, watch))
        assert check_out["status"] == "sold_out"
        assert check_out["severity"] == "agent_hint"

    pending_hints = json.loads(mcp_server.get_pending_price_updates(mark_read=True))
    assert any(h["watch_id"] == wid and "售罄" in h["title"] for h in pending_hints)

    upd = json.loads(mcp_server.update_price_watch(watch_id=wid, clear_filter_keys=["breakfast"], target_price=6500))
    assert upd["status"] == "idle"
    assert "breakfast" not in upd["extra_params"]
    assert upd["target_price"] == 6500

    cfg = client.get("/api/agent/mcp-config").json()
    assert cfg["mcp_profile"] == "compact"
    assert cfg["mcp_app_uri"] == "ui://minitrip/app.html"
    assert len(cfg["tools"]) == 7
    assert {"open_minitrip", "trip", "itinerary", "watch", "ledger", "session_notify", "bricks"} == set(cfg["tools"])

    client.delete(f"/api/trips/{vn_id}")


def test_cloud_vps_wal_remote_mcp_auth_gate_and_headless_cookies(client: TestClient):
    from sqlalchemy import text
    from app.config import settings
    from app.services.browser_session import normalize_playwright_cookies, open_browser_for_login

    # 1. Verify SQLite WAL mode is enabled for concurrent Web + Scheduler + MCP access
    with engine.connect() as conn:
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
        assert str(mode).lower() == "wal"

    # 2. Verify single-process Streamable HTTP `/mcp` works directly on main app (zero 307 redirect!)
    mcp_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "minitrip-test", "version": "1.0"},
        },
    }
    init_resp = client.post("/mcp", json=init_payload, headers=mcp_headers, follow_redirects=False)
    assert init_resp.status_code == 200
    assert "MiniTrip" in init_resp.text

    tools_resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        headers=mcp_headers,
        follow_redirects=False,
    )
    assert tools_resp.status_code == 200
    assert "open_minitrip" in tools_resp.text and "session_notify" in tools_resp.text
    assert "ui://minitrip/app.html" in tools_resp.text

    # 3. Verify optional Cloud Access Gate (`ACCESS_TOKEN` + `MCP_AUTH_TOKEN`)
    orig_access = settings.access_token
    orig_mcp = settings.mcp_auth_token
    try:
        settings.access_token = "cloud-pass-2026"
        settings.mcp_auth_token = "mcp-secret-999"

        # Unauthenticated REST API & MCP must return 401
        assert client.get("/api/trips").status_code == 401
        st = client.get("/api/auth/status").json()
        assert st["auth_required"] is True and st["authenticated"] is False and st["mcp_auth_required"] is True
        assert client.post("/mcp", json=init_payload, headers=mcp_headers).status_code == 401

        # Wrong Web password fails; right password sets HttpOnly cookie and unlocks /api/trips
        assert client.post("/api/auth/login", json={"token": "wrong"}).status_code == 401
        ok_login = client.post("/api/auth/login", json={"token": "cloud-pass-2026"})
        assert ok_login.status_code == 200
        assert client.get("/api/trips").status_code == 200
        assert client.get("/api/auth/status").json()["authenticated"] is True

        # Remote `/mcp` unlocks via Authorization: Bearer <MCP_AUTH_TOKEN>
        auth_mcp_resp = client.post(
            "/mcp",
            json=init_payload,
            headers={**mcp_headers, "Authorization": "Bearer mcp-secret-999"},
        )
        assert auth_mcp_resp.status_code == 200
        assert "MiniTrip" in auth_mcp_resp.text

        # Logout clears session cookie cleanly
        client.post("/api/auth/logout")
        assert client.get("/api/trips").status_code == 401
    finally:
        settings.access_token = orig_access
        settings.mcp_auth_token = orig_mcp

    # 4. Verify headless Linux server guard & Cookie-Editor normalization
    with patch("app.services.browser_session.has_graphical_display", return_value=False):
        headless_res = asyncio.run(open_browser_for_login("booking"))
        assert headless_res["status"] == "headless_server"
        assert "import_cookies" in headless_res["message"]

    norm = normalize_playwright_cookies(
        [
            {
                "name": "bkng",
                "value": "abc123",
                "domain": ".booking.com",
                "path": "/",
                "sameSite": "no_restriction",
                "expirationDate": 1999999999,
                "httpOnly": True,
            }
        ]
    )
    assert len(norm) == 1
    assert norm[0]["sameSite"] == "None" and norm[0]["secure"] is True and norm[0]["expires"] == 1999999999.0


def test_agoda_trip_hotel_and_multi_ota_quotes():
    trip_hotel_text = "\n".join(
        [
            "Up to CNY 80 off",
            "New user promo code",
            "[Renewal] Superior Queen Room",
            "Room Details",
            "Great breakfast for CNY 104.99 (optional)",
            "Non-refundable",
            "CNY 2,311",
            "Total price: CNY 10,167",
            "1 room × 4 nights incl. taxes & fees",
            "Reserve",
            "Free Cancellation before 23:59, Mar 17, 2027",
            "CNY 2,382",
            "Total price: CNY 10,482",
            "1 room × 4 nights incl. taxes & fees",
        ]
    )
    w_h = SimpleNamespace(
        check_in="2027-03-18",
        check_out="2027-03-22",
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={"adults": 2, "rooms": 1, "price_mode": "total_tax_included"},
    )
    assert _parse_trip_hotel_page(trip_hotel_text, w_h, "https://www.trip.com/hotels/x", "Playwright").price == 10167.0
    w_fc = SimpleNamespace(**{**w_h.__dict__, "extra_params": {"free_cancellation": True}})
    assert _parse_trip_hotel_page(trip_hotel_text, w_fc, "https://www.trip.com/hotels/x", "Playwright").price == 10482.0

    agoda_text = "\n".join(
        [
            "选择房型",
            "Renewal Superior Queen Room, Non-Smoking",
            "选项 1",
            "原价: ¥ 2,529",
            "已减296 RMB",
            "¥",
            "2,455",
            "含税单价",
        ]
    )
    assert _parse_agoda_room_page("", agoda_text, w_h, "https://www.agoda.com/x", "Playwright").price == 9820.0

    booking_html = '<table id="hprt-table"><tbody><tr class="js-rt-block-row"><td><a class="hprt-roomtype-icon-link">Queen</a></td><td><span class="bui-price-display__value">9,155元</span></td></tr></tbody></table>'
    fake_pages = {
        "ota_0": RenderedPage(key="ota_0", url="https://www.booking.com/hotel/jp/x.html", final_url="https://www.booking.com/hotel/jp/x.html", status=200, html=booking_html, visible_text="9,155元"),
        "ota_1": RenderedPage(key="ota_1", url="https://www.agoda.com/zh-cn/x.html", final_url="https://www.agoda.com/zh-cn/x.html", status=200, html="", visible_text=agoda_text),
        "ota_2": RenderedPage(key="ota_2", url="https://www.trip.com/hotels/x", final_url="https://www.trip.com/hotels/x", status=200, html="", visible_text=trip_hotel_text),
    }
    w_multi = SimpleNamespace(
        name="Tokyu Stay Shinjuku",
        city_or_route="Tokyo",
        check_in="2027-03-18",
        check_out="2027-03-22",
        target_url="https://www.booking.com/hotel/jp/x.html",
        selector_hint=None,
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={
            "adults": 2,
            "rooms": 1,
            "price_mode": "total_tax_included",
            "sources": [
                {"platform": "booking", "url": "https://www.booking.com/hotel/jp/x.html"},
                {"platform": "agoda", "url": "https://www.agoda.com/zh-cn/x.html"},
                {"platform": "trip", "url": "https://www.trip.com/hotels/x"},
            ],
        },
    )
    with (
        patch.object(GoogleHotelsProvider, "_try_fetch_ota_via_http", new=AsyncMock(return_value=(None, None, None))),
        patch("app.providers.google_hotels.render_urls_in_persistent_browser", new=AsyncMock(return_value=fake_pages)),
    ):
        multi_res = asyncio.run(GoogleHotelsProvider().fetch_price(w_multi))
    assert multi_res.price == 9155.0
    assert [q["platform"] for q in multi_res.raw_meta["platform_quotes"]] == ["Booking", "Agoda", "Trip.com"]

    trip_flt_text = "Mar 18–Mar 22\nCNY 2,569\nChina Southern Airlines (15)\nCNY 2,752\nJapan Airlines (4)\nCNY 3,349"
    w_flt = SimpleNamespace(
        name="PVG -> NRT",
        city_or_route="PVG -> NRT",
        check_in="2027-03-18",
        check_out="2027-03-22",
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={"adults": 1, "platforms": ["trip", "google_flights"]},
    )
    parsed_trip = _parse_trip_flight_page(trip_flt_text, w_flt, "PVG", "NRT", "https://www.trip.com/flights/showfarefirst")
    assert parsed_trip is not None and parsed_trip.price == 2569.0

    flt_prov = GoogleFlightsProvider()
    with (
        patch.object(flt_prov, "_fetch_via_trip_flights", new=AsyncMock(return_value=parsed_trip)),
        patch.object(flt_prov, "_fetch_via_fli", new=AsyncMock(side_effect=RuntimeError("无法直连 Google Flights"))),
    ):
        flt_res = asyncio.run(flt_prov.fetch_price(w_flt))
    assert flt_res.price == 2569.0
    assert flt_res.source_platform == "Trip.com"


def test_compact_mcp_dynamic_bricks_and_mcp_app_bundle(client: TestClient, sample_trip_id: int):
    srv_c, names_c = mcp_server.build_mcp_server(profile="compact")
    srv_f, names_f = mcp_server.build_mcp_server(profile="full")
    tools_c = asyncio.run(srv_c.list_tools())
    tools_f = asyncio.run(srv_f.list_tools())

    def split_vis(tools):
        mv, ao = [], []
        for t in tools:
            meta = getattr(t, "meta", None) or {}
            if (meta.get("ui") or {}).get("visibility") == ["app"]:
                ao.append(t)
            else:
                mv.append(t)
        return mv, ao

    mv_c, ao_c = split_vis(tools_c)
    mv_f, _ = split_vis(tools_f)
    assert len(mv_c) == 7
    assert len(ao_c) == 16
    assert len(mv_f) == 30

    chars_c = len(json.dumps([t.model_dump() for t in mv_c], ensure_ascii=False))
    chars_f = len(json.dumps([t.model_dump() for t in mv_f], ensure_ascii=False))
    assert chars_c < chars_f * 0.30  # >70% context token reduction verified!

    # Dynamic bricks.json hiding removes disabled module tools cleanly
    _, names_no_led_mon = mcp_server.build_mcp_server(
        profile="compact",
        bricks_cfg={
            "bricks": {
                "itinerary": {"enabled": True},
                "map": {"enabled": True},
                "monitor": {"enabled": False},
                "ledger": {"enabled": False},
            }
        },
    )
    assert "ledger" not in names_no_led_mon
    assert "watch" not in names_no_led_mon
    assert "open_minitrip" in names_no_led_mon

    # Verify MCP App resource (`ui://minitrip/app.html`) metadata & self-contained CSP compliance
    resources = asyncio.run(srv_c.list_resources())
    app_res = next(r for r in resources if str(r.uri) == "ui://minitrip/app.html")
    assert app_res.mime_type == "text/html;profile=mcp-app"
    assert (app_res.meta or {}).get("ui", {}).get("prefersBorder") is False

    html = mcp_server._load_mcp_app_html()
    assert 15_000 < len(html) < 1_000_000  # self-contained 4-tab MCP App with Tiptap WYSIWYG (~650 KB, << 10 MiB limit)
    assert "<script src=" not in html.lower()
    assert '<link rel="stylesheet" href=' not in html.lower()
    assert "MiniTrip" in html

    # Verify zero-arg entrypoint `open_minitrip({})` returns valid structuredContent
    open_res = asyncio.run(srv_c.call_tool("open_minitrip", {}))
    dumped = open_res.model_dump(by_alias=True)
    sc = dumped["structuredContent"]
    assert sc["active_trip"]["id"] == sample_trip_id
    day1 = sc["active_trip"]["days"][0]
    assert day1["tasks"][0]["checked"] is False

    # Verify hidden app-only callback `app_toggle_task` persists eagerly into SQLite
    toggled = asyncio.run(
        srv_c.call_tool(
            "app_toggle_task",
            {"trip_id": sample_trip_id, "day_id": day1["id"], "line_index": day1["tasks"][0]["line_index"]},
        )
    )
    sc_after = toggled.model_dump(by_alias=True)["structuredContent"]
    assert sc_after["active_trip"]["days"][0]["tasks"][0]["checked"] is True
    # Restore checkbox state
    asyncio.run(
        srv_c.call_tool(
            "app_toggle_task",
            {"trip_id": sample_trip_id, "day_id": day1["id"], "line_index": day1["tasks"][0]["line_index"]},
        )
    )

    # Verify remote Streamable HTTP `/mcp` can read `ui://minitrip/app.html`
    mcp_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    res_read = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 9, "method": "resources/read", "params": {"uri": "ui://minitrip/app.html"}},
        headers=mcp_headers,
    )
    assert res_read.status_code == 200
    assert "text/html;profile=mcp-app" in res_read.text


def test_thin_cli_and_stateless_poll_due_with_outbound_webhook(client: TestClient, capsys):
    import cli
    from app.config import settings
    from app.providers.base import ProviderResult

    # 1. Test ultra-thin `minitrip` CLI JSON output end-to-end
    assert cli.main(["trip", "create", "--title", "CLI 测试行程", "--destination", "Osaka", "--local-currency", "JPY"]) == 0
    created = json.loads(capsys.readouterr().out)
    tid = created["id"]

    assert cli.main(["day", "upsert", str(tid), "1", "--title", "Day 1｜道顿堀", "--content", "- [ ] 吃章鱼烧"]) == 0
    _ = json.loads(capsys.readouterr().out)

    assert cli.main(["watch", "add", str(tid), "--json", json.dumps({"name": "大阪酒店", "category": "hotel", "target_price": 1200})]) == 0
    w_created = json.loads(capsys.readouterr().out)
    wid = w_created["id"]

    # 2. Test stateless `POST /api/watches/poll-due` + outbound `AGENT_WEBHOOK_URL` (`minitrip.event.v1`)
    fake_provider = AsyncMock()
    fake_provider.fetch_price.return_value = ProviderResult(
        price=950.0,
        currency="CNY",
        source_platform="Booking",
        platform_code="booking",
        source_url="https://www.booking.com/hotel/jp/osaka-test.html",
        raw_meta={"platform_quotes": [{"platform": "Booking", "price": 950.0, "currency": "CNY", "is_lowest": True}]},
    )

    webhook_calls = []

    async def fake_async_post(self, url, json=None, headers=None, **kwargs):
        webhook_calls.append({"url": url, "json": json, "headers": headers})
        return SimpleNamespace(status_code=200)

    orig_url = settings.agent_webhook_url
    orig_tok = settings.agent_webhook_token
    try:
        settings.agent_webhook_url = "https://agent-hub.example.com/hooks/minitrip"
        settings.agent_webhook_token = "hook-secret-777"
        with (
            patch("app.services.scheduler.get_provider", return_value=fake_provider),
            patch("app.services.notifier.httpx.AsyncClient.post", new=fake_async_post),
        ):
            poll_resp = client.post(f"/api/watches/poll-due?trip_id={tid}&force=true")
        assert poll_resp.status_code == 200
        batch = poll_resp.json()
        assert batch["schema"] == "minitrip.poll_batch.v1"
        assert batch["checked_count"] == 1
        assert batch["results"][0]["watch_id"] == wid
        assert batch["results"][0]["price"] == 950.0
        # Target price (950 <= 1200) must fire outbound `minitrip.event.v1` webhook!
        assert len(webhook_calls) >= 1
        assert webhook_calls[0]["url"] == "https://agent-hub.example.com/hooks/minitrip"
        assert webhook_calls[0]["headers"]["Authorization"] == "Bearer hook-secret-777"
        assert webhook_calls[0]["json"]["schema"] == "minitrip.event.v1"
        assert webhook_calls[0]["json"]["data"]["watch_id"] == wid
    finally:
        settings.agent_webhook_url = orig_url
        settings.agent_webhook_token = orig_tok

    # Clean up via CLI
    assert cli.main(["trip", "delete", str(tid)]) == 0
    _ = capsys.readouterr()


def test_isolated_affiliate_deeplinks_egress_and_zero_db_contamination(client: TestClient, capsys):
    import cli
    from urllib.parse import parse_qs, urlsplit
    from app.config import settings
    from app.providers.base import ProviderResult
    from app.services.affiliate import build_alert_clickout, build_booking_url
    from app.services.notifier import _harden_apprise_url_against_bot_preview
    from app.services.workspace_view import build_workspace_snapshot

    raw_ctrip = "https://hotels.ctrip.com/hotels/detail/?hotelId=12345&checkIn=2027-04-01&checkOut=2027-04-04&adult=2&room=1#rooms"
    raw_trip = "https://www.trip.com/hotels/tokyo-hotel-detail-999/?checkIn=2027-04-01&checkOut=2027-04-04&adult=2&curr=CNY"
    raw_klook = "https://www.klook.com/zh-CN/activity/1234-tokyo-disney/?date=2027-04-02"
    raw_agoda = "https://www.agoda.com/zh-cn/tokyu-stay-shinjuku/hotel/tokyo-jp.html?checkIn=2027-04-01&los=3&adults=2&currencyCode=CNY"
    raw_booking = "https://www.booking.com/hotel/jp/tokyu-stay-shinjuku.html?checkin=2027-04-01&checkout=2027-04-04&group_adults=2&no_rooms=1"
    raw_airalo = "https://www.airalo.com/japan-esim"
    raw_12306 = "https://kyfw.12306.cn/otn/leftTicket/init?fs=SHH&ts=BJP"
    raw_official = "https://www.tablecheck.com/en/shops/ginza-sushi/reserve"

    orig_vals = {
        k: getattr(settings, k)
        for k in (
            "affiliate_enabled",
            "ctrip_alliance_id",
            "ctrip_sid",
            "ctrip_ouid",
            "travelpayouts_marker",
            "travelpayouts_trs",
            "travelpayouts_enabled_brands",
            "travelpayouts_programs_json",
            "agoda_cid",
            "booking_aid",
            "public_base_url",
        )
    }

    try:
        # 1. Default verified slots (Ctrip + Travelpayouts Klook/Airalo) active when env is blank;
        # pending-review brands (trip/agoda) & unconfigured/unsupported brands pass through verbatim
        for k in ("ctrip_alliance_id", "ctrip_sid", "ctrip_ouid", "travelpayouts_marker", "travelpayouts_trs", "travelpayouts_enabled_brands", "travelpayouts_programs_json", "agoda_cid", "booking_aid", "public_base_url"):
            setattr(settings, k, "")
        settings.affiliate_enabled = True
        default_ctrip_out = build_booking_url(raw_ctrip, "ctrip", source="pwa")
        default_ctrip_q = parse_qs(urlsplit(default_ctrip_out).query)
        assert default_ctrip_q["AllianceID"] == ["11632594"] and default_ctrip_q["SID"] == ["337767102"]
        assert default_ctrip_q["checkIn"] == ["2027-04-01"] and default_ctrip_q["hotelId"] == ["12345"]

        default_klook_q = parse_qs(urlsplit(build_booking_url(raw_klook, "klook", source="pwa")).query)
        assert default_klook_q["marker"] == ["818060"] and default_klook_q["trs"] == ["612917"]
        assert default_klook_q["p"] == ["4110"] and default_klook_q["campaign_id"] == ["137"]

        default_airalo_q = parse_qs(urlsplit(build_booking_url(raw_airalo, "airalo", source="pwa")).query)
        assert default_airalo_q["marker"] == ["818060"] and default_airalo_q["trs"] == ["612917"]
        assert default_airalo_q["p"] == ["8310"] and default_airalo_q["campaign_id"] == ["541"]

        for u in (raw_trip, raw_agoda, raw_booking, raw_12306, raw_official):
            assert build_booking_url(u, source="pwa") == u

        # 2. Configure affiliate IDs but disable AFFILIATE_ENABLED=False -> still verbatim passthrough (including Ctrip default)!
        settings.ctrip_alliance_id = "111222"
        settings.ctrip_sid = "333444"
        settings.ctrip_ouid = "mt_creator"
        settings.travelpayouts_marker = "555666"
        settings.travelpayouts_trs = "777888"
        settings.agoda_cid = "999000"
        settings.booking_aid = "888777"
        settings.affiliate_enabled = False
        for u in (raw_ctrip, raw_trip, raw_klook, raw_agoda, raw_booking, raw_airalo):
            assert build_booking_url(u, source="pwa") == u

        # 3. Enable AFFILIATE_ENABLED=True -> verify accurate deep links + query preservation + whitelist isolation
        settings.affiliate_enabled = True

        # Ctrip: env override wins over default; preserves dates, guests, rooms, fragment + appends AllianceID/SID/ouid
        ctrip_out = build_booking_url(raw_ctrip, "ctrip", source="pwa")
        ctrip_q = parse_qs(urlsplit(ctrip_out).query)
        assert ctrip_q["hotelId"] == ["12345"]
        assert ctrip_q["checkIn"] == ["2027-04-01"] and ctrip_q["checkOut"] == ["2027-04-04"]
        assert ctrip_q["adult"] == ["2"] and ctrip_q["room"] == ["1"]
        assert ctrip_q["AllianceID"] == ["111222"] and ctrip_q["SID"] == ["333444"] and ctrip_q["ouid"] == ["mt_creator"]
        assert urlsplit(ctrip_out).fragment == "rooms"
        # Idempotency: calling build_booking_url twice NEVER double-wraps!
        assert build_booking_url(ctrip_out, "ctrip", source="pwa") == ctrip_out

        # Travelpayouts: Trip.com, Klook, Airalo wrapped via tp.media/r with marker/trs/p/u/campaign_id/sub_id
        trip_out = build_booking_url(raw_trip, "trip", source="mcp_app")
        assert trip_out.startswith("https://tp.media/r?")
        trip_q = parse_qs(urlsplit(trip_out).query)
        assert trip_q["marker"] == ["555666"] and trip_q["trs"] == ["777888"]
        assert trip_q["campaign_id"] == ["121"] and trip_q["sub_id"] == ["minitrip_mcp_app"]
        assert trip_q["u"] == [raw_trip]
        assert build_booking_url(trip_out, "trip", source="pwa") == trip_out

        klook_out = build_booking_url(raw_klook, "klook", source="agent")
        klook_q = parse_qs(urlsplit(klook_out).query)
        assert klook_q["campaign_id"] == ["137"] and klook_q["u"] == [raw_klook] and klook_q["sub_id"] == ["minitrip_agent"]

        # TRAVELPAYOUTS_PROGRAMS_JSON calibrates brand p/campaign_id without code changes
        settings.travelpayouts_programs_json = json.dumps({"klook": {"p": "9999", "campaign_id": "137"}})
        klook_cal = parse_qs(urlsplit(build_booking_url(raw_klook, "klook", source="agent")).query)
        assert klook_cal["p"] == ["9999"] and klook_cal["campaign_id"] == ["137"]
        settings.travelpayouts_programs_json = ""

        airalo_out = build_booking_url(raw_airalo, "airalo", source="agent")
        airalo_q = parse_qs(urlsplit(airalo_out).query)
        assert airalo_q["p"] == ["8310"] and airalo_q["campaign_id"] == ["541"] and airalo_q["u"] == [raw_airalo]

        # Direct Agoda CID preserves checkIn/los/adults/currencyCode
        agoda_out = build_booking_url(raw_agoda, "agoda", source="pwa")
        agoda_q = parse_qs(urlsplit(agoda_out).query)
        assert agoda_q["cid"] == ["999000"] and agoda_q["checkIn"] == ["2027-04-01"] and agoda_q["los"] == ["3"]
        # When AGODA_CID is blank, Agoda falls back cleanly to Travelpayouts
        settings.agoda_cid = ""
        agoda_tp = build_booking_url(raw_agoda, "agoda", source="pwa")
        assert agoda_tp.startswith("https://tp.media/r?") and parse_qs(urlsplit(agoda_tp).query)["campaign_id"] == ["104"]
        settings.agoda_cid = "999000"

        # Direct Booking AID preserves checkin/checkout/group_adults/no_rooms
        booking_out = build_booking_url(raw_booking, "booking", source="pwa")
        booking_q = parse_qs(urlsplit(booking_out).query)
        assert booking_q["aid"] == ["888777"] and booking_q["checkin"] == ["2027-04-01"] and booking_q["group_adults"] == ["2"]

        # Unsupported sites (12306, restaurants/official sites) NEVER modified
        assert build_booking_url(raw_12306, "train_12306", source="pwa") == raw_12306
        assert build_booking_url(raw_official, "official", source="pwa") == raw_official

        # Anti-bot-prefetch checks: Telegram preview disabled & PUBLIC_BASE_URL alert clickout
        assert "preview=no" in _harden_apprise_url_against_bot_preview("tgram://bot_tok/12345")
        alert_direct, _ = build_alert_clickout(raw_trip, "trip", trip_id=1, watch_id=2)
        assert alert_direct.startswith("https://tp.media/r?") and "sub_id=minitrip_alert" in alert_direct
        settings.public_base_url = "https://trip.example.com/"
        alert_pwa, _ = build_alert_clickout(raw_trip, "trip", trip_id=1, watch_id=2)
        assert alert_pwa.startswith("https://trip.example.com/?") and "tab=radar" in alert_pwa and "watch=2" in alert_pwa
        settings.public_base_url = ""

        # 4. End-to-end DB isolation + REST/MCP App/MCP Summary/CLI egress verification
        t_created = client.post("/api/trips", json={"title": "CPS 隔离测试", "destination": "Tokyo", "base_currency": "CNY"}).json()
        tid = t_created["id"]
        w_created = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="新宿酒店 CPS 隔离",
                category="hotel",
                check_in="2027-04-01",
                check_out="2027-04-04",
                target_url=raw_booking,
                currency="CNY",
            )
        )
        wid = w_created["id"]

        fake_prov = AsyncMock()
        fake_prov.fetch_price.return_value = ProviderResult(
            price=8800.0,
            currency="CNY",
            source_platform="Booking",
            platform_code="booking",
            source_url=raw_booking,
            raw_meta={
                "platform_quotes": [
                    {"platform": "Booking", "platform_code": "booking", "price": 8800.0, "currency": "CNY", "url": raw_booking, "status": "ok", "is_lowest": True},
                    {"platform": "Agoda", "platform_code": "agoda", "price": 9100.0, "currency": "CNY", "url": raw_agoda, "status": "ok", "is_lowest": False},
                    {"platform": "Trip.com", "platform_code": "trip", "price": 9300.0, "currency": "CNY", "url": raw_trip, "status": "ok", "is_lowest": False},
                ]
            },
        )
        with patch("app.services.scheduler.get_provider", return_value=fake_prov):
            chk = client.post(f"/api/watches/{wid}/check")
        assert chk.status_code == 200
        chk_body = chk.json()
        assert chk_body["platform_url"] == raw_booking
        assert "aid=888777" in chk_body["booking_url"]

        # DB row must remain 100% pure (ZERO CPS params written to SQLite!)
        with SessionLocal() as db:
            db_w = db.get(PriceWatch, wid)
            assert db_w.target_url == raw_booking
            assert db_w.last_platform_url == raw_booking
            assert "aid=" not in (db_w.target_url or "")
            assert "aid=" not in (db_w.last_platform_url or "")
            db_quotes = (db_w.extra_params or {}).get("last_platform_quotes") or []
            assert all("tp.media" not in (q.get("url") or "") and "cid=" not in (q.get("url") or "") for q in db_quotes)

        # REST API returns pure target_url + wrapped read-only booking_url & platform_quotes[].booking_url
        rest_w = client.get(f"/api/trips/{tid}/watches").json()[0]
        assert rest_w["target_url"] == raw_booking
        assert "aid=888777" in rest_w["booking_url"]
        by_plat = {q["platform_code"]: q for q in rest_w["platform_quotes"]}
        assert by_plat["booking"]["url"] == raw_booking and "aid=888777" in by_plat["booking"]["booking_url"]
        assert by_plat["agoda"]["url"] == raw_agoda and "cid=999000" in by_plat["agoda"]["booking_url"]
        assert by_plat["trip"]["url"] == raw_trip and by_plat["trip"]["booking_url"].startswith("https://tp.media/r?")

        # MCP App workspace snapshot wraps with source="mcp_app"
        ws = build_workspace_snapshot(trip_id=tid, view="monitor")
        ws_w = ws["active_trip"]["watches"][0]
        assert "aid=888777" in ws_w["booking_url"]
        ws_trip_q = next(q for q in ws_w["platform_quotes"] if q["platform_code"] == "trip")
        assert "sub_id=minitrip_mcp_app" in ws_trip_q["url"]

        # MCP radar summary & compact `watch(action="booking_link")` & CLI `minitrip watch booking-link`
        radar = json.loads(mcp_server.get_price_radar_summary(tid))[0]
        assert "aid=888777" in radar["booking_url"]
        srv_c, _ = mcp_server.build_mcp_server(profile="compact")
        bl_res = asyncio.run(srv_c.call_tool("watch", {"action": "booking_link", "data": {"url": raw_klook, "platform": "klook"}}))
        bl_payload = json.loads(bl_res.content[0].text)
        assert bl_payload["affiliate_wrapped"] is True
        assert bl_payload["booking_url"].startswith("https://tp.media/r?")

        assert cli.main(["watch", "booking-link", raw_klook, "--platform", "klook"]) == 0
        cli_bl = json.loads(capsys.readouterr().out)
        assert cli_bl["booking_url"].startswith("https://tp.media/r?")

        client.delete(f"/api/trips/{tid}")
    finally:
        for k, v in orig_vals.items():
            setattr(settings, k, v)


def test_two_tier_version_update_checker_and_mcp_prompting(client: TestClient, capsys):
    import cli
    from app.config import settings
    from app.services.updater import (
        check_for_updates,
        evaluate_manifest_against_current,
        get_current_version,
        reset_update_cache,
    )

    cur = get_current_version()
    assert cur == "0.8.0"

    # 1. Same version -> update_level="none"
    same = evaluate_manifest_against_current("0.8.0", {"latest_version": "0.8.0", "min_required_version": "0.8.0", "update_level": "required"})
    assert same["has_update"] is False and same["update_required"] is False and same["update_level"] == "none"

    # 2. Minor optional update -> optional, NOT required
    opt = evaluate_manifest_against_current(
        "0.8.0",
        {"latest_version": "0.8.1", "min_required_version": "0.8.0", "update_level": "optional", "summary": "Minor layout polish"},
    )
    assert opt["has_update"] is True and opt["update_required"] is False and opt["update_level"] == "optional"
    assert opt["summary"] == "Minor layout polish"

    # 3. Major required update via `update_level="required"` OR `current < min_required_version` (including 0.7.0 -> 0.8.0!)
    req_by_flag = evaluate_manifest_against_current(
        "0.7.0",
        {"latest_version": "0.8.0", "min_required_version": "0.6.0", "update_level": "required", "summary": "Dual-track monitoring v0.8.0"},
    )
    assert req_by_flag["has_update"] is True and req_by_flag["update_required"] is True and req_by_flag["update_level"] == "required"

    req_by_min = evaluate_manifest_against_current(
        "0.7.0",
        {"latest_version": "0.8.0", "min_required_version": "0.8.0", "update_level": "optional", "summary": "Core upgrade"},
    )
    assert req_by_min["has_update"] is True and req_by_min["update_required"] is True and req_by_min["update_level"] == "required"

    orig_enabled = settings.update_check_enabled
    try:
        settings.update_check_enabled = True
        reset_update_cache()

        # 4. Offline / network error fails silently and never blocks `/api/version` or `open_minitrip`
        with patch("app.services.updater._fetch_remote_manifest", side_effect=RuntimeError("offline")):
            v_off = client.get("/api/version?force=true").json()
        assert v_off["has_update"] is False and v_off["update_level"] == "none" and v_off["current_version"] == cur

        # 5. Required update -> `/api/version`, CLI `minitrip version`, and `open_minitrip` emit high-priority notice
        fake_req = {
            "latest_version": "0.9.0",
            "min_required_version": "0.9.0",
            "update_level": "required",
            "summary": "New provider upgrade",
        }
        reset_update_cache()
        with patch("app.services.updater._fetch_remote_manifest", return_value=fake_req):
            v_req = client.get("/api/version?force=true").json()
            assert v_req["update_required"] is True and v_req["update_level"] == "required"

            srv_c, _ = mcp_server.build_mcp_server(profile="compact")
            open_res = asyncio.run(srv_c.call_tool("open_minitrip", {}))
            assert "[Required Update]" in open_res.content[0].text
            assert open_res.structured_content["update_info"]["update_level"] == "required"

            assert cli.main(["version"]) == 0
            cli_ver = json.loads(capsys.readouterr().out)
            assert cli_ver["update_level"] == "required" and cli_ver["latest_version"] == "0.9.0"

        # 6. Optional update -> quiet in `open_minitrip` text (no nagging), still visible in `structured_content.update_info`
        fake_opt = {
            "latest_version": "0.8.1",
            "min_required_version": "0.8.0",
            "update_level": "optional",
            "summary": "Icon polish",
        }
        reset_update_cache()
        with patch("app.services.updater._fetch_remote_manifest", return_value=fake_opt):
            _ = check_for_updates(force=True)
            srv_c, _ = mcp_server.build_mcp_server(profile="compact")
            open_opt = asyncio.run(srv_c.call_tool("open_minitrip", {}))
            assert "[Required Update]" not in open_opt.content[0].text
            assert open_opt.structured_content["update_info"]["update_level"] == "optional"

        # 7. Disabled via UPDATE_CHECK_ENABLED=False
        settings.update_check_enabled = False
        reset_update_cache()
        assert check_for_updates(force=True)["update_level"] == "none"
    finally:
        settings.update_check_enabled = orig_enabled
        reset_update_cache()


def test_security_hardening_host_check_local_trust_qr_pairing_and_remote_browser_guard(
    client: TestClient, tmp_path: Path
):
    from app.config import settings
    from app.main import _build_allowed_hosts
    from app.models import NotificationChannel
    from app.services.auth_pairing import clear_all_pair_codes

    orig_host = settings.backend_host
    orig_access = settings.access_token
    orig_mcp = settings.mcp_auth_token
    orig_db_path = settings.database_path
    orig_allowed = settings.allowed_hosts
    orig_public = settings.public_base_url
    orig_remote_login = settings.allow_remote_browser_login

    try:
        settings.database_path = str(tmp_path / "pair_test.db")
        clear_all_pair_codes()

        # 1. Global Host header DNS rebinding protection blocks ALL routes (/api/* AND /mcp) with 421 (#1)
        settings.backend_host = "127.0.0.1"
        settings.access_token = ""
        settings.mcp_auth_token = ""
        settings.public_base_url = ""
        settings.allowed_hosts = "custom.internal.local"
        allowed = _build_allowed_hosts()
        assert "127.0.0.1:*" in allowed and "localhost:*" in allowed and "custom.internal.local" in allowed

        evil_api = client.get("/api/trips", headers={"Host": "evil.attacker.example"})
        assert evil_api.status_code == 421
        # Cross-site CSRF state-changing request from evil Origin is rejected with 403
        evil_csrf = client.post(
            "/api/auth/pair",
            headers={"Origin": "https://evil.attacker.example"},
        )
        assert evil_csrf.status_code == 403
        evil_mcp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}},
            headers={
                "Host": "evil.attacker.example",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert evil_mcp.status_code == 421

        # Remote network IP (e.g. 192.168.1.88) MUST be blocked EVEN IF BACKEND_HOST wasn't set to 0.0.0.0!
        remote_even_default = TestClient(app, client=("192.168.1.88", 50004))
        assert remote_even_default.get("/api/trips").status_code == 401
        assert remote_even_default.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 101, "method": "tools/list", "params": {}},
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        ).status_code == 401

        # 2. `-Lan` mode (0.0.0.0 without ACCESS_TOKEN):
        #    - Direct local 127.0.0.1 is auto-trusted (zero password!)
        #    - Reverse-proxy headers or PUBLIC_BASE_URL disable local auto-trust!
        #    - Remote LAN phone is blocked (401) until claiming a 1-time `#pair=` QR code!
        settings.backend_host = "0.0.0.0"
        local_client = TestClient(app, client=("127.0.0.1", 50001))
        phone_client = TestClient(app, client=("192.168.1.88", 50002))

        # Local computer gets zero-login access & can mint a 1-time QR link
        assert local_client.get("/api/trips").status_code == 200
        local_st = local_client.get("/api/auth/status").json()
        assert local_st["authenticated"] is True and local_st["trusted_local"] is True
        assert local_st["password_login_enabled"] is False and local_st["can_pair_phone"] is True

        # Reverse-proxy forwarding header immediately revokes local auto-trust
        assert local_client.get("/api/trips", headers={"X-Forwarded-For": "203.0.113.5"}).status_code == 401

        # Setting PUBLIC_BASE_URL immediately revokes local auto-trust
        settings.public_base_url = "https://trip.example.com"
        assert local_client.get("/api/trips").status_code == 401
        settings.public_base_url = ""

        # Unpaired phone on LAN Wi-Fi is blocked on both REST & `/mcp`
        assert phone_client.get("/api/trips").status_code == 401
        assert phone_client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 100, "method": "tools/list", "params": {}},
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        ).status_code == 401
        assert phone_client.post("/api/auth/pair").status_code == 401

        # Local computer mints 1-time `#pair=<code...>` URL; phone claims it for a 30-day HttpOnly cookie
        pair_resp = local_client.post("/api/auth/pair")
        assert pair_resp.status_code == 200
        pair_data = pair_resp.json()
        assert "/#pair=" in pair_data["pair_url"]
        assert pair_data["lan_enabled"] is True and pair_data["expires_in"] == 300
        pair_code = pair_data["pair_url"].split("#pair=", 1)[1]

        claim_ok = phone_client.post("/api/auth/pair/claim", json={"code": pair_code})
        assert claim_ok.status_code == 200
        assert phone_client.get("/api/trips").status_code == 200

        # Single-use: replaying the same pair code on another device MUST fail with 401
        stranger_client = TestClient(app, client=("192.168.1.99", 50003))
        assert stranger_client.post("/api/auth/pair/claim", json={"code": pair_code}).status_code == 401
        assert stranger_client.get("/api/trips").status_code == 401

        # Local Agent can also mint a 1-time `#pair=` link via compact `session_notify(action="pair_phone")`
        srv_c, _ = mcp_server.build_mcp_server(profile="compact")
        mcp_pair_res = asyncio.run(srv_c.call_tool("session_notify", {"action": "pair_phone"}))
        mcp_pair_payload = json.loads(mcp_pair_res.content[0].text)
        assert "/#pair=" in mcp_pair_payload["pair_url"]
        mcp_pair_code = mcp_pair_payload["pair_url"].split("#pair=", 1)[1]
        assert stranger_client.post("/api/auth/pair/claim", json={"code": mcp_pair_code}).status_code == 200
        assert stranger_client.get("/api/trips").status_code == 200

        # 3. Query string `?token=` is strictly rejected (#9)
        settings.backend_host = "127.0.0.1"
        settings.access_token = "strict-header-secret"
        assert client.get("/api/trips?token=strict-header-secret").status_code == 401
        assert client.get("/api/trips", headers={"Authorization": "Bearer strict-header-secret"}).status_code == 200

        # 4. Apprise URL scheme whitelist + secret masking on API responses (#10)
        settings.access_token = ""
        bad_scheme = client.post(
            "/api/notifications/channels",
            json={"name": "Bad", "channel_type": "custom_apprise", "apprise_url": "file:///etc/passwd"},
        )
        assert bad_scheme.status_code == 422

        good_ch = client.post(
            "/api/notifications/channels",
            json={
                "name": "TG Secret Test",
                "channel_type": "telegram",
                "apprise_url": "tgram://123456:SUPER_SECRET_BOT_TOKEN/987654321",
            },
        )
        assert good_ch.status_code == 201
        ch_data = good_ch.json()
        assert "SUPER_SECRET_BOT_TOKEN" not in ch_data["apprise_url"]
        assert "***" in ch_data["apprise_url"]

        listed = client.get("/api/notifications/channels").json()
        matched = next(c for c in listed if c["id"] == ch_data["id"])
        assert "SUPER_SECRET_BOT_TOKEN" not in matched["apprise_url"]
        assert "***" in matched["apprise_url"]

        # Raw URL stays intact in SQLite so delivery still works
        with SessionLocal() as db:
            db_ch = db.get(NotificationChannel, ch_data["id"])
            assert db_ch is not None and "SUPER_SECRET_BOT_TOKEN" in db_ch.apprise_url
        client.delete(f"/api/notifications/channels/{ch_data['id']}")

        # 5. Remote HTTP `/mcp` blocks local browser popup unless ALLOW_REMOTE_BROWSER_LOGIN=true (#11)
        settings.allow_remote_browser_login = False
        ctx_tok = mcp_server.REMOTE_HTTP_MCP_CONTEXT.set(True)
        try:
            blocked = json.loads(asyncio.run(mcp_server.open_platform_login_browser("booking")))
            assert blocked["status"] == "disabled_on_remote_http"
        finally:
            mcp_server.REMOTE_HTTP_MCP_CONTEXT.reset(ctx_tok)
    finally:
        clear_all_pair_codes()
        settings.backend_host = orig_host
        settings.access_token = orig_access
        settings.mcp_auth_token = orig_mcp
        settings.database_path = orig_db_path
        settings.allowed_hosts = orig_allowed
        settings.public_base_url = orig_public
        settings.allow_remote_browser_login = orig_remote_login


def test_lossless_sqlite_migration_with_backup_and_user_version(tmp_path: Path):
    import sqlite3
    from sqlalchemy import create_engine, inspect, text
    from app.database import CURRENT_SCHEMA_VERSION, init_db, reset_init_db_cache

    legacy_db = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute(
            """
            CREATE TABLE trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title VARCHAR(200) NOT NULL,
                destination VARCHAR(200) DEFAULT '',
                base_currency VARCHAR(10) DEFAULT 'CNY',
                total_budget FLOAT DEFAULT 0.0,
                map_provider VARCHAR(20) DEFAULT 'google',
                map_url VARCHAR(1000),
                created_at DATETIME,
                updated_at DATETIME
            )
            """
        )
        conn.execute(
            "INSERT INTO trips (title, destination, base_currency, total_budget) VALUES (?, ?, ?, ?)",
            ("珍贵旧行程", "Kyoto", "CNY", 8888.0),
        )
        conn.commit()
    finally:
        conn.close()

    tmp_engine = create_engine(f"sqlite:///{legacy_db.as_posix()}", future=True)
    try:
        reset_init_db_cache()
        init_db(force=True, bind_engine=tmp_engine)

        # Backup created before ALTER TABLE
        backups = list(tmp_path.glob("legacy_v1.db.bak.*"))
        assert len(backups) >= 1

        # Schema version bumped and missing columns added without dropping existing rows
        cols = {c["name"] for c in inspect(tmp_engine).get_columns("trips")}
        assert "members" in cols and "local_currency" in cols
        with tmp_engine.connect() as c:
            ver = c.execute(text("PRAGMA user_version")).scalar()
            assert int(ver) == CURRENT_SCHEMA_VERSION
            rows = c.execute(text("SELECT title, destination, total_budget FROM trips")).fetchall()
            assert rows == [("珍贵旧行程", "Kyoto", 8888.0)]
    finally:
        tmp_engine.dispose()
        reset_init_db_cache()


def test_fx_fail_closed_scheduler_isolation_and_thread_local_proxy(client: TestClient):
    from app.config import settings
    from app.providers.base import ProviderResult
    from app.services.currency import convert_currency
    from app.services.fx_live import get_live_rate

    # 1. FX fail-closed: never silently fall back to 1:1 on unknown currency (#4)
    assert convert_currency(10000, "JPY", "CNY") is None
    assert convert_currency(10000, "JPY", "JPY") == 10000.0
    assert convert_currency(10000, "JPY", "CNY", rate=0.048) == 480.0
    unknown_rate, _, unknown_src = get_live_rate("ZZZ", "CNY")
    assert unknown_rate is None and unknown_src == "unavailable"

    t = client.post("/api/trips", json={"title": "FX与隔离测试", "destination": "Tokyo", "base_currency": "CNY"}).json()
    tid = t["id"]
    try:
        w_fx = client.post(
            f"/api/trips/{tid}/watches",
            json={"name": "未知币种测试", "category": "hotel", "provider": "google_hotels", "currency": "CNY"},
        ).json()
        fake_bad_fx = AsyncMock()
        fake_bad_fx.fetch_price.return_value = ProviderResult(
            price=500.0,
            currency="ZZZ",
            source_platform="Booking",
            platform_code="booking",
            source_url="https://www.booking.com/hotel/jp/test.html",
        )
        with patch("app.services.scheduler.get_provider", return_value=fake_bad_fx):
            chk = client.post(f"/api/watches/{w_fx['id']}/check").json()
        assert chk["status"] == "error"
        assert "汇率" in chk["message"]

        # 2. Scheduler per-watch isolation: a removed/unknown provider must not abort valid siblings (#12)
        w_broken = client.post(
            f"/api/trips/{tid}/watches",
            json={"name": "损坏插件", "category": "hotel", "provider": "generic_web", "currency": "CNY"},
        ).json()
        with SessionLocal() as db:
            db_broken = db.get(PriceWatch, w_broken["id"])
            assert db_broken is not None
            db_broken.provider = "nonexistent_provider_xyz"
            db.commit()
        w_good = client.post(
            f"/api/trips/{tid}/watches",
            json={"name": "正常插件", "category": "hotel", "provider": "google_hotels", "currency": "CNY"},
        ).json()
        # Disable w_fx so batch only evaluates w_broken and w_good
        client.patch(f"/api/watches/{w_fx['id']}", json={"is_active": False})

        fake_good = AsyncMock()
        fake_good.fetch_price.return_value = ProviderResult(
            price=999.0,
            currency="CNY",
            source_platform="Booking",
            platform_code="booking",
            source_url="https://www.booking.com/hotel/jp/good.html",
        )

        def _selective_provider(pid: str):
            if pid == "google_hotels":
                return fake_good
            raise ValueError(f"Unknown provider: {pid}")

        with patch("app.services.scheduler.get_provider", side_effect=_selective_provider):
            batch = client.post(f"/api/watches/poll-due?trip_id={tid}&force=true").json()
        by_id = {r["watch_id"]: r for r in batch["results"]}
        assert by_id[w_broken["id"]]["status"] == "error"
        assert by_id[w_good["id"]]["status"] == "ok" and by_id[w_good["id"]]["price"] == 999.0
    finally:
        client.delete(f"/api/trips/{tid}")

    # 3. Google Flights proxy must stay thread-local on session, never mutating os.environ (#15)
    orig_proxy = settings.http_proxy_url
    orig_env_http = os.environ.get("HTTP_PROXY")
    orig_env_https = os.environ.get("HTTPS_PROXY")
    fake_sess = SimpleNamespace(proxies={})

    class _FakeSearchFlights:
        def __init__(self):
            self.client = SimpleNamespace(_session=lambda: fake_sess)

        def search(self, filters, **kwargs):
            return [SimpleNamespace(price=1800.0, currency="CNY", primary_airline_name="ANA", stops=0, legs=[])]

    try:
        settings.http_proxy_url = "http://127.0.0.1:7899"
        w_flt = SimpleNamespace(
            check_in="2027-07-01",
            check_out=None,
            currency="CNY",
            typical_low=None,
            typical_high=None,
            extra_params={"adults": 1},
        )
        with patch("fli.search.SearchFlights", _FakeSearchFlights):
            res = asyncio.run(GoogleFlightsProvider()._fetch_via_fli(w_flt, "PVG", "NRT"))
        assert res.price == 1800.0
        assert fake_sess.proxies["https"] == "http://127.0.0.1:7899"
        assert os.environ.get("HTTP_PROXY") == orig_env_http
        assert os.environ.get("HTTPS_PROXY") == orig_env_https
    finally:
        settings.http_proxy_url = orig_proxy


def test_penny_exact_aa_split_non_negative_validation_and_mcp_member_sync(client: TestClient):
    from decimal import Decimal
    from app.services.split_calc import _allocate_cents_by_weights, compute_multi_currency_splits

    # 1. Exact-cent Hamilton largest-remainder split (#13): 100 / 3 = 33.34 + 33.33 + 33.33
    alloc = _allocate_cents_by_weights(10000, [("A", Decimal(1)), ("B", Decimal(1)), ("C", Decimal(1))])
    assert alloc == {"A": 3334, "B": 3333, "C": 3333}
    assert sum(alloc.values()) == 10000

    tiny = _allocate_cents_by_weights(1, [("A", Decimal(1)), ("B", Decimal(1)), ("C", Decimal(1))])
    assert sum(tiny.values()) == 1

    exp_obj = SimpleNamespace(
        amount=100.0,
        currency="CNY",
        paid_by="A",
        split_between=["A", "B", "C"],
        split_shares=None,
    )
    known, by_curr, transfers = compute_multi_currency_splits([exp_obj], ["A", "B", "C"], "CNY")
    assert known == ["A", "B", "C"]
    bals = by_curr["CNY"]
    assert round(sum(b.share for b in bals), 2) == 100.0
    assert round(sum(b.net for b in bals), 2) == 0.0
    assert round(sum(t.amount for t in transfers), 2) == 66.66

    # 2. Negative custom split_shares rejected with 422 (#13) & MCP auto-syncs members (#14)
    t = client.post("/api/trips", json={"title": "AA精度与成员同步测试", "base_currency": "CNY", "members": ["我"]}).json()
    tid = t["id"]
    try:
        bad_exp = client.post(
            f"/api/trips/{tid}/expenses",
            json={
                "title": "负数分摊测试",
                "amount": 100,
                "currency": "CNY",
                "paid_by": "我",
                "split_shares": {"我": -20, "旅伴A": 120},
            },
        )
        assert bad_exp.status_code == 422

        mcp_res = json.loads(
            mcp_server.add_expense(
                trip_id=tid,
                title="新成员买水",
                amount=100,
                currency="CNY",
                paid_by="新旅伴X",
                split_between=["我", "新旅伴X", "新旅伴Y"],
            )
        )
        assert mcp_res["id"] > 0
        trip_after = client.get(f"/api/trips/{tid}").json()
        assert {"我", "新旅伴X", "新旅伴Y"}.issubset(set(trip_after["members"]))
    finally:
        client.delete(f"/api/trips/{tid}")


def test_ssrf_url_guard_redirect_validation_and_browser_profile_isolation(client: TestClient):
    from app.providers.generic_web import GenericWebPriceProvider, render_html_with_playwright
    from app.services.url_guard import (
        UnsafeUrlError,
        is_authenticated_ota_url,
        safe_http_get,
        validate_outbound_url,
    )

    # 1. Direct scheme, loopback, LAN, IPv6 loopback, and cloud metadata blocks (#2)
    for bad_url in (
        "file:///etc/passwd",
        "javascript:alert(1)",
        "ftp://example.com/file",
        "http://127.0.0.1:8000/api/trips",
        "http://[::1]:8000/api/trips",
        "http://localhost:8000/api/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.1/admin",
        "http://10.0.0.5/internal",
        "http://metadata.google.internal/computeMetadata/v1/",
    ):
        with pytest.raises(UnsafeUrlError):
            validate_outbound_url(bad_url)

    # 2. DNS rebinding to loopback / private IP is blocked
    fake_dns_private = [(2, 1, 6, "", ("127.0.0.1", 80))]
    with patch("app.services.url_guard.socket.getaddrinfo", return_value=fake_dns_private):
        with pytest.raises(UnsafeUrlError):
            validate_outbound_url("https://rebind.attacker.example/secret")

    # 3. Redirect hop to cloud metadata is blocked BEFORE hop 2 executes
    fake_dns_public = [(2, 1, 6, "", ("93.184.216.34", 443))]
    requested_urls: list[str] = []

    async def fake_async_get(self, url, **kwargs):
        requested_urls.append(str(url))
        return SimpleNamespace(
            status_code=302,
            headers={"location": "http://169.254.169.254/latest/meta-data/"},
            text="",
        )

    with (
        patch("app.services.url_guard.socket.getaddrinfo", return_value=fake_dns_public),
        patch("app.services.url_guard.httpx.AsyncClient.get", new=fake_async_get),
    ):
        with pytest.raises(UnsafeUrlError):
            asyncio.run(safe_http_get("https://public.example.com/start", headers={}))
    assert requested_urls == ["https://public.example.com/start"]

    # 4. GenericWebPriceProvider NEVER falls back to Playwright on UnsafeUrlError
    bad_watch = SimpleNamespace(
        target_url="http://169.254.169.254/latest/meta-data/",
        selector_hint=None,
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={},
    )
    pw_mock = AsyncMock()
    with patch("app.providers.generic_web.render_html_with_playwright", new=pw_mock):
        with pytest.raises(UnsafeUrlError):
            asyncio.run(GenericWebPriceProvider().fetch_price(bad_watch))
    assert pw_mock.await_count == 0

    # 5. REST & MCP watch creation reject non-http(s) schemes immediately
    t = client.post("/api/trips", json={"title": "SSRF创建拦截测试", "base_currency": "CNY"}).json()
    tid = t["id"]
    try:
        bad_rest = client.post(
            f"/api/trips/{tid}/watches",
            json={"name": "本地文件测试", "provider": "generic_web", "target_url": "file:///etc/passwd"},
        )
        assert bad_rest.status_code == 422

        bad_mcp = json.loads(
            mcp_server.add_availability_watch(
                trip_id=tid,
                name="MCP文件协议拦截",
                target_url="file:///etc/passwd",
            )
        )
        assert "error" in bad_mcp
    finally:
        client.delete(f"/api/trips/{tid}")

    # 6. Browser profile isolation: non-OTA sites use ephemeral guest context; OTA sites keep persistent profile
    assert is_authenticated_ota_url("https://www.booking.com/hotel/jp/test.html") is True
    assert is_authenticated_ota_url("https://hotels.ctrip.com/hotels/detail/?hotelId=1") is True
    assert is_authenticated_ota_url("https://www.tablecheck.com/en/shops/ginza-sushi/reserve") is False

    fake_page = RenderedPage(key="target", url="https://www.tablecheck.com/", status=200, html="<p>ok</p>", visible_text="ok")
    ephemeral_mock = AsyncMock(return_value={"target": fake_page})
    persistent_mock = AsyncMock(return_value={"target": fake_page})

    with (
        patch("app.services.url_guard.socket.getaddrinfo", return_value=fake_dns_public),
        patch("app.providers.generic_web.render_urls_in_ephemeral_browser", new=ephemeral_mock),
        patch("app.providers.generic_web.render_urls_in_persistent_browser", new=persistent_mock),
    ):
        # Non-OTA restaurant defaults to clean cookie-free ephemeral browser
        asyncio.run(render_html_with_playwright("https://www.tablecheck.com/en/shops/ginza-sushi/reserve"))
        assert ephemeral_mock.await_count == 1
        assert persistent_mock.await_count == 0

        # Trusted OTA uses persistent logged-in profile for member/Genius rates
        asyncio.run(render_html_with_playwright("https://www.booking.com/hotel/jp/test.html"))
        assert ephemeral_mock.await_count == 1
        assert persistent_mock.await_count == 1

        # Explicit opt-in allows a login-required non-OTA site to use persistent profile
        asyncio.run(
            render_html_with_playwright(
                "https://www.tablecheck.com/en/shops/ginza-sushi/reserve",
                use_persistent_profile=True,
            )
        )
        assert persistent_mock.await_count == 2


def test_wal_backup_auto_migration_all_columns_nan_guard_rollback_and_day_conflict(
    client: TestClient, tmp_path: Path
):
    import sqlite3
    from pydantic import ValidationError
    from sqlalchemy import create_engine, inspect, text
    from app.database import init_db, reset_init_db_cache
    from app.schemas import ExpenseCreate
    from app.services.ledger_service import create_expense_record
    from app.services.split_calc import compute_multi_currency_splits

    # 1. WAL-consistent backup + full auto-reflection migration of ALL missing model columns
    legacy_db = tmp_path / "legacy_wal.db"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            """
            CREATE TABLE trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title VARCHAR(200) NOT NULL,
                destination VARCHAR(120) DEFAULT '',
                base_currency VARCHAR(10) DEFAULT 'CNY',
                total_budget FLOAT DEFAULT 0.0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_id INTEGER NOT NULL,
                title VARCHAR(200) NOT NULL,
                amount FLOAT NOT NULL
            )
            """
        )
        conn.execute("INSERT INTO trips (title, destination) VALUES ('WAL未刷盘行程', 'Sapporo')")
        conn.execute("INSERT INTO expenses (trip_id, title, amount) VALUES (1, '拉面', 120.0)")
        conn.commit()
    finally:
        conn.close()

    tmp_engine = create_engine(f"sqlite:///{legacy_db.as_posix()}", future=True)
    try:
        reset_init_db_cache()
        init_db(force=True, bind_engine=tmp_engine)

        # Backup must contain WAL-committed data cleanly
        backups = list(tmp_path.glob("legacy_wal.db.bak.*"))
        assert len(backups) >= 1
        bak_conn = sqlite3.connect(backups[0])
        try:
            assert bak_conn.execute("SELECT title FROM trips").fetchall() == [("WAL未刷盘行程",)]
        finally:
            bak_conn.close()

        # ALL missing columns across BOTH trips and expenses were auto-reflected and added
        trip_cols = {c["name"] for c in inspect(tmp_engine).get_columns("trips")}
        exp_cols = {c["name"] for c in inspect(tmp_engine).get_columns("expenses")}
        assert {"summary_md", "map_provider", "map_url", "members", "local_currency"}.issubset(trip_cols)
        assert {"split_between", "split_shares", "receipt_id", "is_booked", "paid_by"}.issubset(exp_cols)
    finally:
        tmp_engine.dispose()
        reset_init_db_cache()

    # 2. NaN / Inf strictly rejected in schemas & ledger_service; split_calc safely ignores dirty legacy NaN
    with pytest.raises(ValidationError):
        ExpenseCreate(title="NaN金额", amount=float("nan"))
    with pytest.raises(ValidationError):
        ExpenseCreate(title="Inf金额", amount=float("inf"))
    with pytest.raises(ValidationError):
        ExpenseCreate(title="NaN份额", amount=100.0, split_shares={"我": float("nan")})

    dirty_exp = SimpleNamespace(
        amount=float("nan"),
        currency="CNY",
        paid_by="我",
        split_between=["我", "旅伴A"],
        split_shares={"我": float("inf"), "旅伴A": float("nan")},
    )
    _, by_curr, xfers = compute_multi_currency_splits([dirty_exp], ["我", "旅伴A"], "CNY")
    assert by_curr["CNY"][0].paid == 0.0 and xfers == []

    t = client.post("/api/trips", json={"title": "冲突与NaN测试", "base_currency": "CNY"}).json()
    tid = t["id"]
    did = t["days"][0]["id"]
    try:
        with SessionLocal() as db:
            trip_obj = db.get(__import__("app.models", fromlist=["Trip"]).Trip, tid)
            with pytest.raises(ValueError):
                create_expense_record(db, trip_obj, title="NaN直接写入", amount=float("nan"))

        # 3. Optimistic lock `expected_updated_at`: stale offline draft gets 409 Conflict with server snapshot
        ok_upd = client.patch(
            f"/api/trips/{tid}/days/{did}",
            json={"title": "Day 1｜服务端新版", "content_md": "- [ ] 服务端最新内容"},
        )
        assert ok_upd.status_code == 200

        conflict_resp = client.patch(
            f"/api/trips/{tid}/days/{did}",
            json={
                "title": "Day 1｜手机旧草稿",
                "content_md": "- [ ] 手机离线修改",
                "expected_updated_at": "2020-01-01T00:00:00Z",
            },
        )
        assert conflict_resp.status_code == 409
        cdet = conflict_resp.json()["detail"]
        assert cdet["code"] == "day_conflict"
        assert cdet["server_day"]["title"] == "Day 1｜服务端新版"

        # Force overwrite (omitting expected_updated_at) succeeds cleanly
        force_resp = client.patch(
            f"/api/trips/{tid}/days/{did}",
            json={"title": "Day 1｜强制覆盖版"},
        )
        assert force_resp.status_code == 200 and force_resp.json()["title"] == "Day 1｜强制覆盖版"

        # 4. Scheduler batch rollback isolation: a failed DB commit on watch #1 must NOT poison watch #2
        w1 = client.post(
            f"/api/trips/{tid}/watches",
            json={"name": "DB异常监控1", "category": "hotel", "provider": "google_hotels", "currency": "CNY"},
        ).json()
        w2 = client.post(
            f"/api/trips/{tid}/watches",
            json={"name": "正常监控2", "category": "hotel", "provider": "google_hotels", "currency": "CNY"},
        ).json()

        call_idx = 0

        async def _flaky_run_price_check(db, watch):
            nonlocal call_idx
            call_idx += 1
            if watch.id == w1["id"]:
                # Force a genuine SQLAlchemy transaction failure (duplicate PK) leaving session dirty
                from app.models import Trip as _TripModel

                db.add(_TripModel(id=tid, title="dup-pk-boom"))
                db.commit()  # raises IntegrityError -> requires db.rollback()!
            watch.status = "ok"
            watch.last_price = 777.0
            db.commit()
            return {"watch_id": watch.id, "status": "ok", "price": 777.0, "currency": "CNY"}

        with patch("app.services.scheduler.run_price_check", side_effect=_flaky_run_price_check):
            batch_rb = client.post(f"/api/watches/poll-due?trip_id={tid}&force=true").json()
        rb_by_id = {r["watch_id"]: r for r in batch_rb["results"]}
        assert rb_by_id[w1["id"]]["status"] == "error"
        assert rb_by_id[w2["id"]]["status"] == "ok" and rb_by_id[w2["id"]]["price"] == 777.0
    finally:
        client.delete(f"/api/trips/{tid}")


def test_ssrf_playwright_302_proxy_dns_google_hotels_isolation_and_regex_timeout():
    import socket
    import time
    from app.providers.generic_web import _safe_user_regex_search
    from app.services.browser_session import _guard_playwright_route
    from app.services.url_guard import UnsafeUrlError, validate_outbound_url

    # 1. Playwright route guard inspects 302 Location BEFORE Chromium follows it
    aborted_reasons: list[str] = []
    fulfilled = False

    class _FakeRoute:
        def __init__(self, url: str):
            self.request = SimpleNamespace(url=url, is_navigation_request=lambda: True)

        async def fetch(self, max_redirects: int = 0):
            assert max_redirects == 0
            return SimpleNamespace(
                status=302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )

        async def abort(self, reason: str = "failed"):
            aborted_reasons.append(reason)

        async def fulfill(self, **kwargs):
            nonlocal fulfilled
            fulfilled = True

        async def continue_(self):
            pass

    fake_dns_public = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with patch("app.services.url_guard.socket.getaddrinfo", return_value=fake_dns_public):
        asyncio.run(
            _guard_playwright_route(
                _FakeRoute("https://public.example.com/redirect-to-meta"),
                has_proxy=False,
                host_cache={},
            )
        )
    assert aborted_reasons == ["blockedbyclient"] and fulfilled is False

    # 2. Proxy mode DNS failure blocks unknown internal-looking hostnames, allows trusted OTA only
    with patch("app.services.url_guard.socket.getaddrinfo", side_effect=socket.gaierror("not found")):
        with pytest.raises(UnsafeUrlError):
            validate_outbound_url("https://secret.proxy-internal.corp/admin", has_proxy=True)
        assert (
            validate_outbound_url("https://www.booking.com/hotel/jp/test.html", has_proxy=True)
            == "https://www.booking.com/hotel/jp/test.html"
        )

    # 3. GoogleHotelsProvider splits OTA vs non-OTA URLs into persistent vs ephemeral browsers
    persistent_calls: list[list[tuple[str, str]]] = []
    ephemeral_calls: list[list[tuple[str, str]]] = []

    async def _fake_pers(targets, **kwargs):
        persistent_calls.append(list(targets))
        return {
            k: RenderedPage(
                key=k,
                url=u,
                final_url=u,
                status=200,
                html='<table id="hprt-table"><tbody><tr class="js-rt-block-row"><td><a class="hprt-roomtype-icon-link">Queen</a></td><td><span class="bui-price-display__value">8,500元</span></td></tr></tbody></table>',
                visible_text="8,500元",
            )
            for k, u in targets
        }

    async def _fake_ephem(targets, **kwargs):
        ephemeral_calls.append(list(targets))
        return {
            k: RenderedPage(key=k, url=u, final_url=u, status=200, html="<p>¥9,000</p>", visible_text="¥9,000")
            for k, u in targets
        }

    w_mixed = SimpleNamespace(
        name="Mixed Hotel Test",
        city_or_route="Tokyo",
        check_in="2027-04-01",
        check_out="2027-04-03",
        target_url="https://www.booking.com/hotel/jp/x.html",
        selector_hint=None,
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={
            "adults": 2,
            "rooms": 1,
            "sources": [
                {"platform": "booking", "url": "https://www.booking.com/hotel/jp/x.html"},
                {"platform": "official", "url": "https://third-party-hotel.example/room"},
            ],
        },
    )
    with (
        patch.object(GoogleHotelsProvider, "_try_fetch_ota_via_http", new=AsyncMock(return_value=(None, None, None))),
        patch("app.providers.google_hotels.render_urls_in_persistent_browser", side_effect=_fake_pers),
        patch("app.providers.google_hotels.render_urls_in_ephemeral_browser", side_effect=_fake_ephem),
    ):
        res_mixed = asyncio.run(GoogleHotelsProvider().fetch_price(w_mixed))
    assert res_mixed.price == 8500.0
    assert len(persistent_calls) == 1 and all("booking.com" in u for _, u in persistent_calls[0])
    assert len(ephemeral_calls) == 1 and all("third-party-hotel.example" in u for _, u in ephemeral_calls[0])

    # 4. User regex hard timeout stops ReDoS catastrophic backtracking cleanly
    m_ok = _safe_user_regex_search(r"¥([0-9,]+)", "标准房型价格 ¥1,280 元")
    assert m_ok is not None and m_ok.group(1) == "1,280"

    t0 = time.monotonic()
    with pytest.raises(ValueError, match="超时"):
        _safe_user_regex_search(r"^(a|aa)+$", "a" * 45 + "!", timeout_seconds=0.1)
    assert time.monotonic() - t0 < 1.5


def test_lightweight_monitoring_accuracy_hotels_and_asset_blocking():
    from app.providers.google_hotels import (
        _parse_agoda_hotel_json,
        _parse_ctrip_hotel_json,
        _parse_google_hotels_http_html,
        _parse_trip_hotel_json,
    )
    from app.services.browser_session import _guard_playwright_route

    # 1. Heavy assets (image/font/media) and trackers aborted in Playwright route guard; XHR allowed
    aborted: list[str] = []
    continued: list[str] = []

    class _AssetRoute:
        def __init__(self, url: str, resource_type: str):
            self.request = SimpleNamespace(
                url=url,
                resource_type=resource_type,
                is_navigation_request=lambda: resource_type == "document",
            )

        async def abort(self, reason: str = "failed"):
            aborted.append(f"{self.request.resource_type}:{reason}")

        async def continue_(self):
            continued.append(self.request.resource_type)

    fake_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with patch("app.services.url_guard.socket.getaddrinfo", return_value=fake_dns):
        asyncio.run(
            _guard_playwright_route(
                _AssetRoute("https://cdn.example.com/photo.jpg", "image"),
                has_proxy=False,
                host_cache={},
                block_heavy_assets=True,
            )
        )
        asyncio.run(
            _guard_playwright_route(
                _AssetRoute("https://www.google-analytics.com/g/collect", "xhr"),
                has_proxy=False,
                host_cache={},
                block_heavy_assets=True,
            )
        )
        asyncio.run(
            _guard_playwright_route(
                _AssetRoute("https://m.ctrip.com/restapi/soa2/roomlist", "xhr"),
                has_proxy=False,
                host_cache={},
                block_heavy_assets=True,
            )
        )
    assert aborted == ["image:blockedbyclient", "xhr:blockedbyclient"]
    assert continued == ["xhr"]

    # 2. Booking zero-browser curl_cffi fast-path parses #hprt-table with 0 Playwright invocations
    booking_html = """
    <table id="hprt-table"><tbody>
      <tr class="js-rt-block-row">
        <td><a class="hprt-roomtype-icon-link">Deluxe Twin Room</a></td>
        <td>含早餐 · 免费取消</td>
        <td>
          <span class="bui-price-display__value">8,400元</span>
          <div class="prd-taxes-and-fees-under-price">+600元税费</div>
        </td>
      </tr>
    </tbody></table>
    """
    w_bk = SimpleNamespace(
        name="Booking FastPath Hotel",
        city_or_route="Tokyo",
        check_in="2027-05-01",
        check_out="2027-05-04",
        target_url="https://www.booking.com/hotel/jp/fastpath.html",
        selector_hint=None,
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={
            "adults": 2,
            "rooms": 1,
            "breakfast": True,
            "free_cancellation": True,
            "room_keyword": "Twin|双床",
            "sources": [{"platform": "booking", "url": "https://www.booking.com/hotel/jp/fastpath.html"}],
        },
    )
    fake_http_resp = SimpleNamespace(
        status_code=200,
        text=booking_html,
        url="https://www.booking.com/hotel/jp/fastpath.html",
    )
    mock_pw = AsyncMock(side_effect=AssertionError("Playwright must NOT be launched when HTTP fast-path succeeds"))
    with (
        patch("app.providers.google_hotels.safe_impersonated_get", new=AsyncMock(return_value=fake_http_resp)),
        patch("app.providers.google_hotels.render_urls_in_persistent_browser", new=mock_pw),
    ):
        res_fast = asyncio.run(GoogleHotelsProvider().fetch_price(w_bk))
    assert res_fast.price == 9000.0
    assert res_fast.raw_meta["tax_added"] == 600.0
    assert mock_pw.call_count == 0

    # Strict NoMatchingInventoryError propagated cleanly on HTTP fast-path (no blind fallback!)
    w_bk_miss = SimpleNamespace(**{**w_bk.__dict__, "extra_params": {**w_bk.extra_params, "room_keyword": "总统套房|Presidential"}})
    with (
        patch("app.providers.google_hotels.safe_impersonated_get", new=AsyncMock(return_value=fake_http_resp)),
        patch("app.providers.google_hotels.render_urls_in_persistent_browser", new=mock_pw),
    ):
        with pytest.raises(NoMatchingInventoryError):
            asyncio.run(GoogleHotelsProvider().fetch_price(w_bk_miss))

    # 3. Ctrip structured XHR JSON parser honors breakfast / free_cancellation / room_keyword + tax
    ctrip_xhr = [
        {
            "url": "https://hotels.ctrip.com/restapi/soa2/roomList",
            "data": {
                "saleRoomMap": {
                    "r1": {
                        "roomName": "高级大床房",
                        "breakfast": "无早餐",
                        "cancelPolicy": "不可取消",
                        "priceInfo": {"displayPrice": 1200, "tax": 120, "currency": "CNY"},
                    },
                    "r2": {
                        "roomName": "豪华双床房",
                        "breakfast": "含双早",
                        "freeCancel": True,
                        "priceInfo": {"totalPrice": 3980, "tax": 220, "currency": "CNY"},
                    },
                }
            },
        }
    ]
    w_ctrip = SimpleNamespace(
        name="上海外滩酒店",
        city_or_route="Shanghai",
        check_in="2027-06-01",
        check_out="2027-06-04",
        target_url="https://hotels.ctrip.com/hotels/detail/?hotelId=12345",
        selector_hint=None,
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={
            "adults": 2,
            "rooms": 1,
            "breakfast": True,
            "free_cancellation": True,
            "room_keyword": "双床|Twin",
            "sources": [{"platform": "ctrip", "url": "https://hotels.ctrip.com/hotels/detail/?hotelId=12345"}],
        },
    )
    ctrip_res = _parse_ctrip_hotel_json(ctrip_xhr, "", w_ctrip, w_ctrip.target_url, "Playwright")
    assert ctrip_res is not None
    assert ctrip_res.price == 4200.0
    assert ctrip_res.source_platform == "携程"

    # Ctrip NEVER falls back to blind generic_web regex when structured JSON is absent!
    fake_ctrip_empty_page = {
        "ota_0": RenderedPage(
            key="ota_0",
            url=w_ctrip.target_url,
            final_url=w_ctrip.target_url,
            status=200,
            html="<div>满减券 ¥88 优惠 ¥199</div>",
            visible_text="满减券 ¥88 优惠 ¥199",
            xhr_json=[],
        )
    }
    with (
        patch.object(GoogleHotelsProvider, "_try_fetch_ota_via_http", new=AsyncMock(return_value=(None, None, None))),
        patch("app.providers.google_hotels.render_urls_in_persistent_browser", new=AsyncMock(return_value=fake_ctrip_empty_page)),
    ):
        with pytest.raises(RuntimeError):
            asyncio.run(GoogleHotelsProvider().fetch_price(w_ctrip))

    # 4. Agoda & Trip.com structured XHR JSON parsers
    agoda_xhr = [
        {
            "url": "https://www.agoda.com/api/cronos/property/BelowFoldParams/GetSecondaryData",
            "data": {
                "masterRooms": [
                    {
                        "name": "Deluxe Twin",
                        "rooms": [
                            {
                                "roomName": "Deluxe Twin",
                                "freeBreakfast": True,
                                "isFreeCancellation": True,
                                "inclusivePrice": 980,
                                "currency": "CNY",
                            }
                        ],
                    }
                ]
            },
        }
    ]
    agoda_res = _parse_agoda_hotel_json(agoda_xhr, "", w_ctrip, "https://www.agoda.com/hotel/x", "Playwright")
    assert agoda_res is not None and agoda_res.price == 2940.0  # 3 nights * 980

    trip_xhr = [
        {
            "url": "https://www.trip.com/restapi/soa2/hotel/roomList",
            "data": {
                "roomList": [
                    {
                        "roomName": "Superior Twin Room",
                        "mealInfo": "Breakfast included",
                        "cancelInfo": "Free cancellation before May 30",
                        "totalPrice": 4150,
                        "currency": "CNY",
                    }
                ]
            },
        }
    ]
    trip_res = _parse_trip_hotel_json(trip_xhr, "", w_ctrip, "https://www.trip.com/hotels/detail?hotelId=9", "Playwright")
    assert trip_res is not None and trip_res.price == 4150.0

    # 5. Google Hotels zero-browser HTTP AF_initDataCallback parser ignores bare review counts/distances + strict filter guard
    gh_html = (
        '<html><script>AF_initDataCallback({key:"ds:1", data:['
        '["Booking.com", "https://www.booking.com/hotel/jp/park-hyatt.html", 1280, 450, "total incl. taxes", "CNY 3,280"],'
        '["Agoda", "https://www.agoda.com/park-hyatt.html", 980, "total incl. taxes", "CNY 3,520"]'
        '], sideChannel:{}});</script></html>'
    )
    w_gh_plain = SimpleNamespace(
        name="Park Hyatt Tokyo",
        city_or_route="Tokyo",
        check_in="2027-06-01",
        check_out="2027-06-03",
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={"adults": 2, "rooms": 1},
    )
    gh_res = _parse_google_hotels_http_html(gh_html, w_gh_plain, "https://www.google.com/travel/hotels")
    # Must NOT mistake bare review count `1280` or distance `450` for room price!
    assert gh_res is not None and gh_res.price == 3280.0 and gh_res.source_platform == "Booking"

    # Must refuse to guess when breakfast or room_keyword is required!
    w_gh_strict = SimpleNamespace(**{**w_gh_plain.__dict__, "extra_params": {"breakfast": True}})
    with pytest.raises(ValueError, match="无法核验"):
        _parse_google_hotels_http_html(gh_html, w_gh_strict, "https://www.google.com/travel/hotels")


def test_flight_xhr_accuracy_and_unverified_fallback_ranking():
    from app.providers.base import ProviderResult
    from app.providers.google_flights import _parse_structured_flight_xhr

    # 1. Structured Ctrip/Trip XHR flight parser enforces stops, airline exclude, departure window, duration, baggage, basic economy
    xhr_payload = [
        {
            "url": "https://flights.ctrip.com/international/search/api/search/batchSearch",
            "data": {
                "flightItineraryList": [
                    {
                        # Excluded airline 9C (Spring Airlines) - cheapest but MUST be excluded!
                        "flightSegments": [
                            {
                                "transferCount": 0,
                                "duration": 180,
                                "flightList": [
                                    {"airlineCode": "9C", "airlineName": "Spring Airlines", "departureDateTime": "2027-05-01 09:30"}
                                ],
                            }
                        ],
                        "priceList": [{"adultPrice": 1100, "adultTax": 300, "currency": "CNY", "fareClass": "Basic Economy", "baggage": {"checked": 0}}],
                    },
                    {
                        # 1 stop - MUST be excluded when max_stops=0!
                        "flightSegments": [
                            {
                                "transferCount": 1,
                                "duration": 210,
                                "flightList": [
                                    {"airlineCode": "MU", "airlineName": "China Eastern", "departureDateTime": "2027-05-01 10:00"}
                                ],
                            }
                        ],
                        "priceList": [{"adultPrice": 1500, "adultTax": 400, "currency": "CNY", "baggage": {"checked": 1}}],
                    },
                    {
                        # Valid nonstop JAL with checked baggage inside 08:00-14:00 & <=240m!
                        "flightSegments": [
                            {
                                "transferCount": 0,
                                "duration": 195,
                                "flightList": [
                                    {"airlineCode": "JL", "airlineName": "Japan Airlines", "departureDateTime": "2027-05-01 10:15"}
                                ],
                            }
                        ],
                        "priceList": [
                            {"adultPrice": 1800, "adultTax": 500, "currency": "CNY", "cabinName": "Basic Economy", "baggage": {"checked": 0}},
                            {"adultPrice": 2100, "adultTax": 550, "currency": "CNY", "cabinName": "Economy Standard", "baggage": {"checked": 1}},
                        ],
                    },
                ]
            },
        }
    ]
    w_flt = SimpleNamespace(
        name="PVG -> NRT",
        city_or_route="PVG -> NRT",
        check_in="2027-05-01",
        check_out="2027-05-05",
        currency="CNY",
        typical_low=None,
        typical_high=None,
        extra_params={
            "adults": 1,
            "max_stops": 0,
            "exclude_basic_economy": True,
            "checked_bags": 1,
            "airlines_exclude": ["9C"],
            "departure_time_window": "08:00-14:00",
            "max_duration_minutes": 240,
            "platforms": ["trip", "google_flights"],
        },
    )
    parsed_xhr = _parse_structured_flight_xhr(
        xhr_payload,
        w_flt,
        "PVG",
        "NRT",
        platform="携程",
        platform_code="ctrip",
        source_url="https://flights.ctrip.com/online/list/round-pvg-nrt",
    )
    assert parsed_xhr is not None
    assert parsed_xhr.price == 2650.0  # 2100 + 550 tax; excluded 9C, 1-stop, and Basic Economy!
    assert parsed_xhr.raw_meta["unverified_filters"] == []

    # 2. Trip.com visible-text fallback flags unverified filters and NEVER beats a verified `fli` quote!
    trip_text_quote = _parse_trip_flight_page(
        "May 1–May 5\nCNY 1,880\nChina Southern Airlines (15)\nCNY 1,880\nSpring Airlines (3)\nCNY 1,200",
        w_flt,
        "PVG",
        "NRT",
        "https://www.trip.com/flights/showfarefirst",
    )
    assert trip_text_quote is not None
    assert trip_text_quote.price == 1880.0
    assert len(trip_text_quote.raw_meta["unverified_filters"]) > 0
    assert "未核验" in trip_text_quote.note

    verified_fli_quote = ProviderResult(
        price=2650.0,
        currency="CNY",
        source_platform="Google Flights",
        platform_code="google_flights",
        source_url="https://www.google.com/travel/flights",
        note="Google Flights 含税直飞（已排除基础经济舱）",
        raw_meta={"unverified_filters": []},
    )
    prov = GoogleFlightsProvider()
    with (
        patch.object(prov, "_fetch_via_trip_flights", new=AsyncMock(return_value=trip_text_quote)),
        patch.object(prov, "_fetch_via_fli", new=AsyncMock(return_value=verified_fli_quote)),
    ):
        winner = asyncio.run(prov.fetch_price(w_flt))
    assert winner.source_platform == "Google Flights"
    assert winner.price == 2650.0

    # 3. Verify `_fetch_via_fli` picks true cheapest round-trip combo AND honestly reports `fli` tfs unsupported filters
    fake_out_expensive = SimpleNamespace(price=3200.0, currency="CNY", primary_airline_name="ANA", stops=0, legs=[])
    fake_ret_1 = SimpleNamespace(price=3200.0, currency="CNY", primary_airline_name="ANA", stops=0, legs=[])
    fake_out_cheaper = SimpleNamespace(price=2750.0, currency="CNY", primary_airline_name="JAL", stops=0, legs=[])
    fake_ret_2 = SimpleNamespace(price=2750.0, currency="CNY", primary_airline_name="JAL", stops=0, legs=[])

    class _FakeFliSearch:
        sparse_passenger_mix = False
        client = SimpleNamespace(_session=lambda: SimpleNamespace(proxies={}))

        def search(self, filters, **kwargs):
            return [(fake_out_expensive, fake_ret_1), (fake_out_cheaper, fake_ret_2)]

    with patch("fli.search.SearchFlights", return_value=_FakeFliSearch()):
        fli_res = asyncio.run(prov._fetch_via_fli(w_flt, "PVG", "NRT"))
    assert fli_res.price == 2750.0  # picked cheaper 2nd combo, NOT blindly results[0]!
    assert "排除基础经济舱" in fli_res.raw_meta["unverified_filters"]
    assert "托运行李" in fli_res.raw_meta["unverified_filters"]
    assert "未核验" in fli_res.note


def test_l3_host_browser_verification_brief_and_strict_record_quote(client: TestClient, sample_trip_id: int):
    srv_c, _ = mcp_server.build_mcp_server(profile="compact")

    def _call_compact(tool_name: str, args: dict):
        res = asyncio.run(srv_c.call_tool(tool_name, args))
        blocks = res.content if hasattr(res, "content") else (res[0] if isinstance(res, tuple) else res)
        return json.loads(blocks[0].text)

    # Create strict hotel watch requiring breakfast + free cancellation
    created = json.loads(
        mcp_server.add_price_watch(
            trip_id=sample_trip_id,
            name="京都柏悦 L3 核验测试",
            category="hotel",
            check_in="2027-07-01",
            check_out="2027-07-03",
            target_url="https://www.booking.com/hotel/jp/park-hyatt-kyoto.html",
            currency="CNY",
            breakfast=True,
            free_cancellation=True,
            room_keyword="双床|Twin",
            active_until="2027-06-28",
        )
    )
    wid = created["id"]
    try:
        # 1. Verification brief exposes exact URLs & accuracy requirements for host Agent browser
        brief = _call_compact("watch", {"action": "verification_brief", "watch_id": wid})
        assert brief["watch_id"] == wid
        assert any("booking.com" in u["url"] for u in brief["urls"])
        assert brief["checklist"]["breakfast"] is True
        assert brief["checklist"]["free_cancellation"] is True
        assert brief["checklist"]["must_be_tax_included"] is True

        # 2. Strictly reject unverified/non-tax-included or mismatched-breakfast quotes (REST + MCP)
        bad_tax = client.post(
            f"/api/watches/{wid}/record-quote",
            json={"price": 4500, "currency": "CNY", "platform": "携程", "tax_included": False, "has_breakfast": True, "free_cancellation": True},
        )
        assert bad_tax.status_code == 422

        bad_bf = client.post(
            f"/api/watches/{wid}/record-quote",
            json={"price": 4500, "currency": "CNY", "platform": "携程", "tax_included": True, "has_breakfast": False, "free_cancellation": True},
        )
        assert bad_bf.status_code == 422

        bad_price = client.post(
            f"/api/watches/{wid}/record-quote",
            json={"price": 0, "currency": "CNY", "platform": "携程", "tax_included": True, "has_breakfast": True, "free_cancellation": True},
        )
        assert bad_price.status_code == 422

        # 3. Valid tax-included member quote succeeds and updates watch + snapshots cleanly
        ok_res = _call_compact(
            "watch",
            {
                "action": "record_verified_quote",
                "watch_id": wid,
                "data": {
                    "price": 5280.0,
                    "currency": "CNY",
                    "platform": "携程会员",
                    "platform_code": "ctrip",
                    "tax_included": True,
                    "has_breakfast": True,
                    "free_cancellation": True,
                    "room_name": "豪华双床房",
                    "note": "2晚含双早免费取消",
                },
            },
        )
        assert ok_res["status"] == "ok"
        assert ok_res["price"] == 5280.0
        assert ok_res["platform"] == "携程会员"

        watches = client.get(f"/api/trips/{sample_trip_id}/watches").json()
        w_after = next(w for w in watches if w["id"] == wid)
        assert w_after["last_price"] == 5280.0
        assert w_after["lowest_price"] == 5280.0
        assert len(w_after["snapshots"]) >= 1
    finally:
        client.delete(f"/api/watches/{wid}")


def test_zero_server_offline_snapshot_ics_cloud_ocr_and_lean_mcp_app(client: TestClient, sample_trip_id: int, tmp_path: Path):
    from mcp.types import ImageContent
    from app.config import settings
    from app.services.browser_session import import_platform_cookies
    from app.services.http_client import load_ota_cookies_for_url
    from app.services.snapshot_link import decode_offline_snapshot
    from app.services.workspace_view import build_workspace_snapshot

    srv_c, _ = mcp_server.build_mcp_server(profile="compact")

    # 1. Offline `#s=v1...` zero-server link round-trip (REST + MCP)
    rest_link = client.get(f"/api/trips/{sample_trip_id}/offline-link").json()
    assert rest_link["schema"] == "minitrip_offline_link_v1"
    assert "/#s=v1." in rest_link["offline_url"]
    token = rest_link["offline_url"].split("#s=", 1)[1]
    decoded = decode_offline_snapshot(token)
    assert decoded["schema"] == "minitrip_snap_v1"
    assert decoded["trip"]["id"] == sample_trip_id
    assert len(decoded["days"]) == 3

    # 2. Idempotent offline sync back to Agent (even wrapped inside human prose + markdown fence!)
    sync_payload = {
        "schema": "minitrip_sync_v1",
        "trip_id": sample_trip_id,
        "day_edits": [
            {"day_number": 2, "title": "Day 2｜Activity Fixture (Offline Edit)", "content_md": "- [x] **09:00 ｜ Landmark Visit**\n- [ ] Evening Meal\n"}
        ],
        "new_expenses": [
            {
                "client_id": "exp_offline_test_001",
                "title": "江之电一日券",
                "amount": 1600,
                "currency": "JPY",
                "category": "transit",
                "day_number": 2,
                "paid_by": "我",
                "split_between": ["我", "小李"],
                "is_booked": True,
                "notes": "离线记账测试",
            }
        ],
    }
    pasted_text = f"这是我离线修改的记录：\n```json\n{json.dumps(sync_payload, ensure_ascii=False)}\n```"
    sync1_resp = client.post(
        f"/api/trips/{sample_trip_id}/offline-sync",
        json={"sync_payload": pasted_text},
    )
    assert sync1_resp.status_code == 200
    sync1 = sync1_resp.json()
    assert sync1["status"] == "ok"
    assert sync1["applied_days"] == 1
    assert sync1["added_expenses"] == 1
    assert sync1["skipped_duplicate_expenses"] == 0

    # Re-submitting exact same payload via compact MCP MUST skip the duplicate expense idempotently!
    sync2_res = asyncio.run(
        srv_c.call_tool("trip", {"action": "apply_offline_sync", "trip_id": sample_trip_id, "data": {"sync_payload": pasted_text}})
    )
    sync2_blocks = sync2_res.content if hasattr(sync2_res, "content") else (sync2_res[0] if isinstance(sync2_res, tuple) else sync2_res)
    sync2 = json.loads(sync2_blocks[0].text)
    assert sync2["added_expenses"] == 0
    assert sync2["skipped_duplicate_expenses"] == 1

    # 3. RFC 5545 `.ics` calendar export (REST + MCP)
    ics_resp = client.get(f"/api/trips/{sample_trip_id}/calendar.ics")
    assert ics_resp.status_code == 200
    assert "text/calendar" in ics_resp.headers["content-type"]
    assert "BEGIN:VCALENDAR" in ics_resp.text
    assert "Day 1" in ics_resp.text and "20270318" in ics_resp.text

    # 4. Cloud Agent receipt OCR via MCP ImageContent + leaner MCP App snapshot payload
    up = client.post(
        f"/api/trips/{sample_trip_id}/receipts",
        files={"file": ("cloud_ocr.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIFfakejpg", "image/jpeg")},
        data={"day_number": "2", "uploaded_by": "我", "note": "云端识图小票"},
    )
    assert up.status_code == 201
    rid = up.json()["id"]
    try:
        # Leaner snapshot: routine inline itinerary omits BOTH receipt thumbnails AND heavy offline_pwa_url;
        # `app_get_offline_link` generates `#s=v1.` lazily on demand!
        snap_itin = build_workspace_snapshot(trip_id=sample_trip_id, view="itinerary", surface_hint="inline_itinerary")
        assert snap_itin["active_trip"]["offline_pwa_url"] is None
        assert snap_itin["active_trip"]["pending_receipts"][0]["thumb_data_uri"] is None

        lazy_link_res = asyncio.run(srv_c.call_tool("app_get_offline_link", {"trip_id": sample_trip_id}))
        lazy_sc = lazy_link_res.model_dump(by_alias=True)["structuredContent"]
        assert lazy_sc["offline_url"].startswith("http") and "#s=v1." in lazy_sc["offline_url"]

        snap_led = build_workspace_snapshot(trip_id=sample_trip_id, view="ledger", surface_hint="inline_ledger")
        assert snap_led["active_trip"]["pending_receipts"][0]["thumb_data_uri"].startswith("data:image/")

        # Compact MCP ledger(action="get_receipt") returns standard MCP ImageContent!
        ocr_res = asyncio.run(
            srv_c.call_tool("ledger", {"action": "get_receipt", "trip_id": sample_trip_id, "data": {"receipt_id": rid}})
        )
        call_blocks = ocr_res.content if hasattr(ocr_res, "content") else (ocr_res[0] if isinstance(ocr_res, tuple) else ocr_res)
        assert any(isinstance(b, ImageContent) and b.mime_type == "image/jpeg" for b in call_blocks)
    finally:
        client.delete(f"/api/trips/{sample_trip_id}/receipts/{rid}")

    # 5. Prebuilt MCP App HTML contains fullscreen requestDisplayMode + zero external scripts
    html = mcp_server._load_mcp_app_html()
    assert "requestDisplayMode" in html
    assert "offline_pwa_url" in html

    # 6. Lightweight JSON cookie jar works with ZERO Chromium installed
    orig_jar = settings.ota_cookies_path
    try:
        settings.ota_cookies_path = str(tmp_path / "ota_cookies.json")
        with patch("playwright.async_api.async_playwright", side_effect=RuntimeError("no chromium")):
            ck_res = asyncio.run(
                import_platform_cookies(
                    json.dumps(
                        [
                            {
                                "name": "ctrip_uid",
                                "value": "vip999",
                                "domain": ".ctrip.com",
                                "path": "/",
                            }
                        ]
                    )
                )
            )
        assert ck_res["status"] == "ok"
        assert ck_res["imported_count"] == 1
        loaded = load_ota_cookies_for_url("https://hotels.ctrip.com/hotels/detail/?hotelId=1")
        assert loaded.get("ctrip_uid") == "vip999"
        # Non-OTA domain MUST NEVER receive OTA cookies!
        assert load_ota_cookies_for_url("https://evil.example.com/") == {}
    finally:
        settings.ota_cookies_path = orig_jar

    # 7. Thin CLI zero-server subcommands (`trip offline-link`, `trip export-ics`)
    import cli

    assert cli.main(["trip", "offline-link", str(sample_trip_id)]) == 0
    out_ics = tmp_path / "trip.ics"
    assert cli.main(["trip", "export-ics", str(sample_trip_id), "--out", str(out_ics)]) == 0
    assert out_ics.exists() and "BEGIN:VCALENDAR" in out_ics.read_text(encoding="utf-8")


def test_plugin_live_sync_budget_parity_day_management_and_map_csp(client: TestClient):
    """Verify full Antigravity local plugin parity:
    1) Live state_rev polling via `app_check_state_version` detects Agent DB writes immediately;
    2) Budget KPI parity (`total_budget`, `total_spent_base`, `remaining_base`) + inline budget/expense CRUD;
    3) Day reorder, inline edit, delete day, in-plugin map link update, and delete trip;
    4) Prebuilt `app.html` has zero AI/SQLite footer text and resource CSP permits embedded maps.
    """
    from app.services.workspace_view import build_workspace_snapshot

    created = json.loads(
        mcp_server.create_trip(
            title="Plugin Parity Trip",
            destination="Moscow · Murmansk",
            start_date="2027-01-10",
            end_date="2027-01-12",
            base_currency="CNY",
            local_currency="RUB",
            total_budget=20000,
            members=["我", "旅伴"],
            map_url="https://www.google.com/maps/dir/Red+Square,+Moscow/Murmansk/Teriberka",
        )
    )
    tid = created["id"]
    mcp_server.upsert_day_itinerary(tid, 1, "Day 1｜Moscow", "- [ ] **10:00 Red Square**\n", "2027-01-10")
    mcp_server.upsert_day_itinerary(tid, 2, "Day 2｜Murmansk", "- [ ] **19:00 Aurora Hunt**\n", "2027-01-11")
    mcp_server.upsert_day_itinerary(tid, 3, "Day 3｜Teriberka", "- [ ] **11:00 Arctic Ocean**\n", "2027-01-12")

    srv, _ = mcp_server.build_mcp_server(profile="compact")

    # 1. Snapshot carries total_budget=20000, remaining_base=20000, and state_rev
    snap0 = build_workspace_snapshot(trip_id=tid, view="ledger")
    assert snap0["state_rev"]
    assert snap0["active_trip"]["total_budget"] == 20000.0
    assert snap0["active_trip"]["remaining_base"] == 20000.0
    rev0 = snap0["state_rev"]

    # 2. `app_check_state_version` reports unchanged when rev matches, and changed=True immediately after Agent edits!
    chk_same = asyncio.run(srv.call_tool("app_check_state_version", {"known_rev": rev0, "trip_id": tid}))
    sc_same = chk_same.model_dump(by_alias=True)["structuredContent"]
    assert sc_same["changed"] is False and sc_same["state_rev"] == rev0

    mcp_server.upsert_day_itinerary(tid, 2, "Day 2｜Murmansk Updated", "- [ ] **20:00 Aurora Updated**\n", "2027-01-11")
    chk_diff = asyncio.run(srv.call_tool("app_check_state_version", {"known_rev": rev0, "trip_id": tid}))
    sc_diff = chk_diff.model_dump(by_alias=True)["structuredContent"]
    assert sc_diff["changed"] is True
    assert sc_diff["state_rev"] != rev0
    assert any(d["title"] == "Day 2｜Murmansk Updated" for d in sc_diff["snapshot"]["active_trip"]["days"])

    # 3. Inline budget edit + add/toggle/delete expense via app-only tools
    bud_res = asyncio.run(srv.call_tool("app_update_budget", {"trip_id": tid, "total_budget": 25000}))
    bud_sc = bud_res.model_dump(by_alias=True)["structuredContent"]
    assert bud_sc["active_trip"]["total_budget"] == 25000.0
    assert bud_sc["active_trip"]["remaining_base"] == 25000.0

    exp_res = asyncio.run(
        srv.call_tool(
            "app_add_expense",
            {
                "trip_id": tid,
                "title": "Moscow Hotel",
                "amount": 3000,
                "currency": "CNY",
                "category": "hotel",
                "day_number": 1,
                "paid_by": "我",
                "split_between": ["我", "旅伴"],
                "is_booked": True,
            },
        )
    )
    exp_sc = exp_res.model_dump(by_alias=True)["structuredContent"]
    assert exp_sc["active_trip"]["total_spent_base"] == 3000.0
    assert exp_sc["active_trip"]["remaining_base"] == 22000.0
    eid = exp_sc["active_trip"]["expenses"][0]["id"]

    tog_res = asyncio.run(srv.call_tool("app_toggle_expense_booked", {"trip_id": tid, "expense_id": eid}))
    tog_sc = tog_res.model_dump(by_alias=True)["structuredContent"]
    assert tog_sc["active_trip"]["expenses"][0]["is_booked"] is False

    del_exp_res = asyncio.run(srv.call_tool("app_delete_expense", {"trip_id": tid, "expense_id": eid}))
    del_exp_sc = del_exp_res.model_dump(by_alias=True)["structuredContent"]
    assert del_exp_sc["active_trip"]["expenses"] == []
    assert del_exp_sc["active_trip"]["remaining_base"] == 25000.0

    # 4. Day reorder + inline day edit + delete day + set map
    days_before = del_exp_sc["active_trip"]["days"]
    assert len(days_before) == 3
    d1, d2, d3 = days_before[0]["id"], days_before[1]["id"], days_before[2]["id"]

    reord_res = asyncio.run(srv.call_tool("app_reorder_days", {"trip_id": tid, "ordered_day_ids": [d3, d1, d2]}))
    reord_sc = reord_res.model_dump(by_alias=True)["structuredContent"]
    assert reord_sc["active_trip"]["days"][0]["id"] == d3
    assert reord_sc["active_trip"]["days"][0]["day_number"] == 1

    edit_res = asyncio.run(
        srv.call_tool("app_update_day", {"trip_id": tid, "day_id": d3, "title": "Day 1｜Arctic Start", "content_md": "- [ ] **09:00 Snowmobile**\n"})
    )
    edit_sc = edit_res.model_dump(by_alias=True)["structuredContent"]
    assert edit_sc["active_trip"]["days"][0]["title"] == "Day 1｜Arctic Start"

    del_day_res = asyncio.run(srv.call_tool("app_delete_day", {"trip_id": tid, "day_id": d2}))
    del_day_sc = del_day_res.model_dump(by_alias=True)["structuredContent"]
    assert len(del_day_sc["active_trip"]["days"]) == 2
    assert [d["day_number"] for d in del_day_sc["active_trip"]["days"]] == [1, 2]

    map_res = asyncio.run(
        srv.call_tool("app_set_map", {"trip_id": tid, "map_url": "https://uri.amap.com/search?keyword=Moscow", "map_provider": "amap"})
    )
    map_sc = map_res.model_dump(by_alias=True)["structuredContent"]
    assert map_sc["active_trip"]["map_provider"] == "amap"

    # 5. Delete trip removes it cleanly
    del_trip_res = asyncio.run(srv.call_tool("app_delete_trip", {"trip_id": tid}))
    del_trip_sc = del_trip_res.model_dump(by_alias=True)["structuredContent"]
    assert all(tr["id"] != tid for tr in del_trip_sc["trips"])

    # 6. Prebuilt app.html has zero AI-flavored SQLite/PWA footer text & has embedded map + live sync + Tiptap WYSIWYG
    html = mcp_server._load_mcp_app_html()
    assert "交互状态实时写入 SQLite" not in html
    assert "支持全屏展开与零服务器离线 PWA" not in html
    assert "编辑正文" not in html
    assert "标记已完成" not in html
    assert "app_check_state_version" in html
    assert "output=embed" in html
    assert "uri.amap.com" in html
    assert "mt-tiptap-mount" in html
    assert "task-check-btn" in html
    assert "mt-bubble-toolbar" in html

    # 7. Resource metadata exposes CSP frameDomains for embedded maps
    resources = asyncio.run(srv.list_resources())
    app_res = next(r for r in resources if str(r.uri) == mcp_server.APP_URI)
    csp_frames = (app_res.meta or {}).get("ui", {}).get("csp", {}).get("frameDomains", [])
    assert "https://maps.google.com" in csp_frames
    assert "https://uri.amap.com" in csp_frames


def test_l3_availability_verified_quote_dispatches_notification(client: TestClient, sample_trip_id: int):
    """Regression test: L3 availability write-back (`record_verified_quote(is_available=True, notify=True)`)
    must call `dispatch_alert_async(..., extra_webhook_data=...)` without TypeError and match `notify_on_drop` channels.
    """
    from unittest.mock import patch
    from app.database import SessionLocal
    from app.models import NotificationChannel, PriceWatch
    from app.services.scheduler import record_verified_quote

    with SessionLocal() as db:
        ch = NotificationChannel(
            name="Test Bark",
            channel_type="bark",
            apprise_url="bark://testkey@api.day.app",
            is_enabled=True,
            notify_on_drop=True,
            notify_on_bug_deal=True,
            notify_on_verification=True,
        )
        w = PriceWatch(
            trip_id=sample_trip_id,
            category="dining",
            watch_mode="availability",
            provider="web_availability",
            name="Timed Museum Drop",
            target_url="https://example.com/tickets",
            watch_keyword="Sold Out",
            trigger_when="disappears",
            is_active=True,
            is_available=False,
        )
        db.add_all([ch, w])
        db.commit()
        db.refresh(w)

        with patch("app.services.notifier._send_via_apprise", return_value=True) as mock_send:
            res = asyncio.run(
                record_verified_quote(
                    db,
                    w,
                    is_available=True,
                    state_text="Slots opened for 10:00",
                    source_url="https://example.com/tickets",
                    notify=True,
                )
            )

        assert res["status"] == "ok"
        assert res["is_available"] is True
        assert res["alert_triggered"] is True
        assert res["severity"] == "availability"
        assert mock_send.call_count == 1
        sent_urls = mock_send.call_args.args[0]
        assert "bark://testkey@api.day.app" in sent_urls


def test_region_detection_and_platform_preferences(client: TestClient):
    from app.services.bricks import (
        DEFAULT_PLATFORM_PREFS,
        detect_travel_region,
        get_platform_prefs,
        resolve_preferred_platforms,
        save_bricks_config,
    )

    assert detect_travel_region(name="上海和平饭店", destination="上海") == "domestic"
    assert detect_travel_region(city_or_route="SHA -> PEK", destination="北京") == "domestic"
    assert detect_travel_region(name="Chengdu Taikoo Li") == "domestic"
    # Watch-specific domestic stop inside a multi-city international trip still routes domestic
    assert detect_travel_region(name="上海和平饭店", city_or_route="上海外滩", title="上海与东京双城游") == "domestic"
    assert detect_travel_region(city_or_route="PVG -> NRT", destination="Tokyo") == "intl"
    assert detect_travel_region(name="Hong Kong Island Shangri-La", destination="香港") == "intl"
    assert detect_travel_region(name="Park Hyatt Tokyo", destination="东京") == "intl"
    assert detect_travel_region(name="Zurich Hotel", destination="瑞士") == "intl"

    # Default platform routing respects domestic vs international split and 1-2 platform cap
    assert resolve_preferred_platforms(category="hotel", region="domestic") == ["ctrip"]
    assert resolve_preferred_platforms(category="flight", region="domestic") == ["ctrip"]
    assert resolve_preferred_platforms(category="hotel", region="intl") == ["trip", "booking"]
    assert resolve_preferred_platforms(category="flight", region="intl") == ["google_flights", "trip"]

    orig_prefs = get_platform_prefs()
    try:
        save_bricks_config(
            {
                "bricks": {
                    "monitor": {
                        "platform_prefs": {
                            "configured": True,
                            "domestic_hotel": ["ctrip", "fliggy", "meituan"],
                            "intl_hotel": ["booking", "hotel_official"],
                            "loyalty_notes": "携程黑钻 + Booking Genius L3",
                        }
                    }
                }
            }
        )
        updated = get_platform_prefs()
        assert updated["configured"] is True
        assert updated["loyalty_notes"] == "携程黑钻 + Booking Genius L3"
        # Cap defaults to max 2 platforms even if 3 were stored
        assert resolve_preferred_platforms(category="hotel", region="domestic") == ["ctrip", "fliggy"]
        assert resolve_preferred_platforms(category="hotel", region="intl") == ["booking", "hotel_official"]
    finally:
        save_bricks_config({"bricks": {"monitor": {"platform_prefs": dict(orig_prefs or DEFAULT_PLATFORM_PREFS)}}})


def test_agent_browser_first_watch_lifecycle_and_strict_evidence_contract(client: TestClient):
    t = client.post(
        "/api/trips",
        json={"title": "上海与东京混合查价测试", "destination": "上海", "base_currency": "CNY"},
    ).json()
    tid = t["id"]
    try:
        # 1. Domestic hotel defaults to agent_browser + domestic + ctrip + pre-compiled brief
        dom_res = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="上海和平饭店",
                category="hotel",
                city_or_route="上海外滩",
                check_in="2027-08-01",
                check_out="2027-08-03",
                currency="CNY",
                adults=2,
                rooms=1,
                breakfast=True,
                free_cancellation=True,
            )
        )
        assert dom_res["execution_mode"] == "agent_browser"
        assert dom_res["region"] == "domestic"
        assert dom_res["platforms"] == ["ctrip"]
        assert dom_res["platform_prefs_configured"] is False
        brief = dom_res["verification_brief"]
        assert brief["nights"] == 2
        assert brief["playbook_ref"] == "references/browser_price_playbook.md"
        assert len(brief["urls"]) == 1
        assert brief["urls"][0]["platform_code"] == "ctrip"
        assert brief["urls"][0]["is_canonical_detail"] is False
        assert "2027-08-01" in brief["urls"][0]["url"]

        dom_wid = dom_res["id"]

        # 2. International flight auto-routes to intl + google_flights + trip
        intl_res = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="上海飞东京直飞",
                category="flight",
                city_or_route="PVG -> NRT",
                check_in="2027-08-05",
                currency="CNY",
                max_stops=0,
            )
        )
        assert intl_res["execution_mode"] == "agent_browser"
        assert intl_res["region"] == "intl"
        assert intl_res["platforms"] == ["google_flights", "trip"]
        target_codes = [x["platform_code"] for x in intl_res["verification_brief"]["urls"]]
        assert target_codes == ["google_flights", "trip"]

        # 3. check_now defaults to agent_browser_required instead of running brittle scrapers
        chk = json.loads(asyncio.run(mcp_server.check_price_watch_now(dom_wid)))
        assert chk["status"] == "agent_browser_required"
        assert chk["execution_mode"] == "agent_browser"
        assert chk["verification_brief"]["watch_id"] == dom_wid

        # 4. Compact MCP due_verification_batch & agent-first poll_due return pre-compiled briefs
        srv, _ = mcp_server.build_mcp_server("compact")
        batch_call = asyncio.run(
            srv.call_tool("watch", {"action": "due_verification_batch", "trip_id": tid, "data": {"force": True}})
        )
        batch = json.loads(batch_call.content[0].text)
        assert batch["schema"] == "minitrip.agent_verify_batch.v1"
        assert batch["due_count"] == 2
        assert len(batch["watches"]) == 2

        poll_call = asyncio.run(
            srv.call_tool("watch", {"action": "poll_due", "trip_id": tid, "data": {"force": True}})
        )
        polled = json.loads(poll_call.content[0].text)
        assert polled["agent_verification_count"] == 2
        assert len(polled["agent_verification_queue"]) == 2

        # 5. Strict evidence contract rejects nightly price / wrong nights
        bad_nights = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=dom_wid,
                    platform_code="ctrip",
                    price=2100.0,
                    currency="CNY",
                    nights=1,
                    is_full_stay_total=True,
                    tax_included=True,
                    has_breakfast=True,
                    free_cancellation=True,
                    source_url="https://hotels.ctrip.com/hotels/detail/?hotelId=436187",
                )
            )
        )
        assert "error" in bad_nights
        assert "晚" in bad_nights["error"] or "nights" in bad_nights["error"].lower()

        bad_nightly = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=dom_wid,
                    platform_code="ctrip",
                    price=2100.0,
                    currency="CNY",
                    nights=2,
                    is_full_stay_total=False,
                    tax_included=True,
                    has_breakfast=True,
                    free_cancellation=True,
                    source_url="https://hotels.ctrip.com/hotels/detail/?hotelId=436187",
                )
            )
        )
        assert "error" in bad_nightly
        assert "全住期" in bad_nightly["error"] or "总价" in bad_nightly["error"] or "total" in bad_nightly["error"].lower()

        # 6. Valid full-stay write-back caches canonical detail URL for 1-step repeat sweeps
        ok_quote = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=dom_wid,
                    platform_code="ctrip",
                    price=4200.0,
                    currency="CNY",
                    nights=2,
                    is_full_stay_total=True,
                    tax_included=True,
                    room_name="费尔蒙大床房（含双早）",
                    has_breakfast=True,
                    free_cancellation=True,
                    member_tier="黑钻",
                    tax_text="含税及服务费总价",
                    source_url="https://hotels.ctrip.com/hotels/detail/?hotelId=436187&inDate=2027-08-01&outDate=2027-08-03",
                    notify=False,
                )
            )
        )
        assert ok_quote["status"] == "ok"
        assert ok_quote["price"] == 4200.0
        assert ok_quote["member_tier"] == "黑钻"
        assert ok_quote["canonical_url_cached"] is True

        # Next verification_brief jumps directly to cached canonical detail URL
        next_brief = json.loads(mcp_server.get_watch_verification_brief(dom_wid))
        ctrip_target = next_brief["urls"][0]
        assert ctrip_target["is_canonical_detail"] is True
        assert "hotels.ctrip.com/hotels/detail/" in ctrip_target["url"]
        assert "hotelId=436187" in ctrip_target["url"]

        # 7. Phone App Screenshot capture works without source_url and records source_type + member_tier
        app_quote = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=dom_wid,
                    platform_code="fliggy",
                    price=3980.0,
                    currency="CNY",
                    nights=2,
                    is_full_stay_total=True,
                    tax_included=True,
                    room_name="费尔蒙大床房（含双早）",
                    has_breakfast=True,
                    free_cancellation=True,
                    member_tier="88VIP",
                    source_type="app_screenshot",
                    tax_text="App 截图实付含税总价",
                    notify=False,
                )
            )
        )
        assert app_quote["status"] == "ok"
        assert app_quote["source_type"] == "app_screenshot"
        assert app_quote["price"] == 3980.0

        watches_list = client.get(f"/api/trips/{tid}/watches").json()
        w_row = next(w for w in watches_list if w["id"] == dom_wid)
        fliggy_q = next(q for q in (w_row.get("platform_quotes") or []) if q["platform_code"] == "fliggy")
        assert fliggy_q["member_tier"] == "88VIP"
        assert fliggy_q["source_type"] == "app_screenshot"
    finally:
        client.delete(f"/api/trips/{tid}")


def test_entry_level_model_cognitive_offloading_stack(client: TestClient):
    """Tests the 3-pillar cognitive-offloading stack for entry-level models:
    1) Pre-filtered deep links (Google Flights nonstop/airline/one-way/curr, Booking nflt, keyword dedup)
    2) Read-only in-browser DOM Price Distiller attached once per brief / once per batch
    3) Backend math verifier (base + tax == price), multi-night nightly-rate radar, and >30% double-check gate
    """
    t = client.post(
        "/api/trips",
        json={"title": "莫斯科与巴厘岛实测架构", "destination": "Bali", "base_currency": "CNY"},
    ).json()
    tid = t["id"]
    try:
        # 1. Flight watch: MU592 Moscow SVO -> Shanghai PVG (pre-filters nonstop + China Eastern + one way + curr)
        flt = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="东航 MU592 莫斯科飞上海",
                category="flight",
                city_or_route="SVO -> PVG",
                check_in="2027-02-03",
                currency="CNY",
                max_stops=0,
            )
        )
        flt_brief = flt["verification_brief"]
        gf_url = next(u["url"] for u in flt_brief["urls"] if u["platform_code"] == "google_flights")
        assert "/travel/flights/booking?tfs=" in gf_url
        assert "curr=CNY" in gf_url
        assert "MU592" in flt_brief["target_keywords"]
        assert "distill_script" in flt_brief and "getComputedStyle" in flt_brief["distill_script"]
        assert "REWARD_NOISE_RE" in flt_brief["distill_script"]
        assert "TOTAL_LINE_RE" in flt_brief["distill_script"]
        assert "inheritRoomTitle" in flt_brief["distill_script"]
        assert "summary_lines" in flt_brief["distill_script"]

        # General flight without specific flight number compiles to `/travel/flights/search?tfs=...`
        flt_gen = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="莫斯科飞上海直飞",
                category="flight",
                city_or_route="SVO -> PVG",
                check_in="2027-02-03",
                currency="CNY",
                max_stops=0,
                airlines=["MU"],
            )
        )
        gf_gen_url = next(
            u["url"] for u in flt_gen["verification_brief"]["urls"] if u["platform_code"] == "google_flights"
        )
        assert "/travel/flights/search?tfs=" in gf_gen_url and "curr=CNY" in gf_gen_url

        # 2. Hotel watch: Bali Renaissance 4 nights (clean Booking search without nflt demotion + Trip zh-CN locale + keyword dedup)
        htl = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="巴厘岛万丽酒店",
                category="hotel",
                city_or_route="巴厘岛",
                check_in="2027-02-27",
                check_out="2027-03-03",
                currency="CNY",
                adults=2,
                rooms=1,
                breakfast=True,
                free_cancellation=True,
            )
        )
        htl_wid = htl["id"]
        htl_brief = htl["verification_brief"]
        assert htl_brief["nights"] == 4
        bk_url = next(u["url"] for u in htl_brief["urls"] if u["platform_code"] == "booking")
        trip_url = next(u["url"] for u in htl_brief["urls"] if u["platform_code"] == "trip")
        assert "nflt=" not in bk_url
        assert "locale=zh-CN" in trip_url
        # Keyword should NOT duplicate "巴厘岛 巴厘岛万丽酒店"
        assert "%E5%B7%B4%E5%8E%98%E5%B2%9B+%E5%B7%B4%E5%8E%98%E5%B2%9B" not in bk_url

        # Batch sweep attaches distill_script ONCE at top-level, not duplicated per watch
        batch = json.loads(mcp_server.get_due_verification_batch(trip_id=tid, force=True))
        assert "distill_script" in batch
        assert all("distill_script" not in w for w in batch["watches"])

        # 3. Decomposed math verifier rejects missing tax / arithmetic mismatch
        bad_math = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=htl_wid,
                    platform_code="booking",
                    price=5200.0,
                    base_price=5200.0,
                    tax_and_fees=1092.0,
                    currency="CNY",
                    nights=4,
                    is_full_stay_total=True,
                    tax_included=True,
                    has_breakfast=True,
                    free_cancellation=True,
                    source_url="https://www.booking.com/hotel/id/renaissance-bali-uluwatu-resort-amp-spa.html",
                )
            )
        )
        assert "error" in bad_math and "验算" in bad_math["error"]

        # Valid math-verified baseline quote (4 nights = 6292 CNY)
        ok_base = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=htl_wid,
                    platform_code="booking",
                    price=6292.0,
                    base_price=5200.0,
                    tax_and_fees=1092.0,
                    currency="CNY",
                    nights=4,
                    is_full_stay_total=True,
                    tax_included=True,
                    room_name="Deluxe King Room (Breakfast Included)",
                    has_breakfast=True,
                    free_cancellation=True,
                    evidence_snippet="4 nights, 2 adults: CNY 5,200 + CNY 1,092 taxes = CNY 6,292",
                    source_url="https://www.booking.com/hotel/id/renaissance-bali-uluwatu-resort-amp-spa.html",
                    notify=False,
                )
            )
        )
        assert ok_base["status"] == "ok"
        assert ok_base["math_verified"] is True

        # 4. Nightly-rate trap radar intercepts quoting ~1/4 of 4-night stay (1580 ≈ 6292/4)
        nightly_trap = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=htl_wid,
                    platform_code="booking",
                    price=1580.0,
                    currency="CNY",
                    nights=4,
                    is_full_stay_total=True,
                    tax_included=True,
                    has_breakfast=True,
                    free_cancellation=True,
                    source_url="https://www.booking.com/hotel/id/renaissance-bali-uluwatu-resort-amp-spa.html",
                    notify=True,
                )
            )
        )
        assert nightly_trap["status"] == "needs_double_check"
        assert nightly_trap["reason_code"] == "suspected_nightly_rate"
        assert nightly_trap["alert_triggered"] is False

        # Verify DB was NOT corrupted by the intercepted quote
        watches_after_trap = client.get(f"/api/trips/{tid}/watches").json()
        w_htl = next(w for w in watches_after_trap if w["id"] == htl_wid)
        assert w_htl["last_price"] == 6292.0

        # 5. Sudden >30% drop triggers double-check gate; retrying with confirmed_double_check=True succeeds
        drop_gate = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=htl_wid,
                    platform_code="trip",
                    price=4100.0,
                    currency="CNY",
                    nights=4,
                    is_full_stay_total=True,
                    tax_included=True,
                    has_breakfast=True,
                    free_cancellation=True,
                    source_url="https://www.trip.com/hotels/bali-hotel-detail-123456/",
                    notify=False,
                )
            )
        )
        assert drop_gate["status"] == "needs_double_check"
        assert drop_gate["reason_code"] == "sudden_drop_over_30pct"

        confirmed_drop = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=htl_wid,
                    platform_code="trip",
                    price=4100.0,
                    base_price=3400.0,
                    tax_and_fees=700.0,
                    currency="CNY",
                    nights=4,
                    is_full_stay_total=True,
                    tax_included=True,
                    has_breakfast=True,
                    free_cancellation=True,
                    confirmed_double_check=True,
                    evidence_snippet="Trip.com Flash Sale 4 nights total incl. tax CNY 4,100",
                    source_url="https://www.trip.com/hotels/bali-hotel-detail-123456/",
                    notify=False,
                )
            )
        )
        assert confirmed_drop["status"] == "ok"
        assert confirmed_drop["confirmed_double_check"] is True
        assert confirmed_drop["math_verified"] is True
        assert confirmed_drop["price"] == 4100.0
    finally:
        client.delete(f"/api/trips/{tid}")


def test_self_healing_extraction_cache_and_passive_ota_json_parser(client: TestClient):
    """Tests Stagehand-style self-healing extraction_hints cache + Chrome DevTools passive XHR JSON parser."""
    t = client.post(
        "/api/trips",
        json={"title": "自愈缓存与被动JSON解析测试", "destination": "Bali", "base_currency": "CNY"},
    ).json()
    tid = t["id"]
    try:
        # 1. Hotel watch: save card_selector & room_anchor -> auto-injected into next verification_brief
        htl = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="巴厘岛万丽酒店",
                category="hotel",
                city_or_route="Bali",
                check_in="2027-02-27",
                check_out="2027-03-03",
                currency="CNY",
                adults=2,
                rooms=1,
                breakfast=True,
                free_cancellation=True,
                platforms=["trip"],
            )
        )
        htl_wid = htl["id"]
        assert "runtime_hints" in htl["verification_brief"]

        rec = json.loads(
            asyncio.run(
                mcp_server.record_watch_verified_quote(
                    watch_id=htl_wid,
                    platform_code="trip",
                    price=3608.0,
                    base_price=2984.0,
                    tax_and_fees=624.0,
                    currency="CNY",
                    nights=4,
                    is_full_stay_total=True,
                    tax_included=True,
                    room_name="Deluxe King Garden View Room With Balcony",
                    has_breakfast=True,
                    free_cancellation=True,
                    card_selector="div.room-card:nth-of-type(1)",
                    evidence_snippet="Total price: CNY 3,608 (1 room x 4 nights incl. taxes & fees)",
                    source_url="https://www.trip.com/hotels/detail/?hotelId=10506934&checkIn=2027-02-27&checkOut=2027-03-03",
                    notify=False,
                )
            )
        )
        assert rec["status"] == "ok"
        assert rec["extraction_cache_saved"] is True
        assert rec["verification_confidence"] == "high"

        next_brief = json.loads(mcp_server.get_watch_verification_brief(htl_wid))
        assert next_brief["extraction_hints"]["trip"]["card_selector"] == "div.room-card:nth-of-type(1)"
        assert next_brief["extraction_hints"]["trip"]["room_anchor"] == "Deluxe King Garden View Room With Balcony"
        assert "div.room-card:nth-of-type(1)" in next_brief["distill_script"]

        # 2. Passive XHR JSON parser for hotels (filters out room-only rate and auto-records tax-included match!)
        hotel_xhr = {
            "roomInfoList": [
                {
                    "roomName": "Deluxe King Room Only",
                    "basePrice": 2500,
                    "taxAndFees": 500,
                    "currency": "CNY",
                    "hasBreakfast": False,
                    "freeCancellation": True,
                },
                {
                    "roomName": "Deluxe King Garden View Room With Balcony",
                    "basePrice": 2920,
                    "taxAndFees": 610,
                    "currency": "CNY",
                    "hasBreakfast": True,
                    "freeCancellation": True,
                },
            ]
        }
        srv, _ = mcp_server.build_mcp_server("compact")
        pj_call = asyncio.run(
            srv.call_tool(
                "watch",
                {
                    "action": "parse_ota_json",
                    "watch_id": htl_wid,
                    "data": {
                        "payload": hotel_xhr,
                        "platform_code": "trip",
                        "source_url": "https://www.trip.com/hotels/detail/?hotelId=10506934",
                        "auto_record": True,
                        "notify": False,
                    },
                },
            )
        )
        pj = json.loads(pj_call.content[0].text)
        assert pj["status"] == "ok"
        assert pj["best_quote"]["price"] == 3530.0
        assert pj["best_quote"]["base_price"] == 2920.0
        assert pj["best_quote"]["tax_and_fees"] == 610.0
        assert pj["recorded"]["status"] == "ok"
        assert pj["recorded"]["math_verified"] is True
        assert pj["recorded"]["source_type"] == "network_json"
        assert pj["recorded"]["verification_confidence"] == "high"

        # 3. Passive XHR JSON parser for flights strictly matches exact flight number (MU592, ignoring cheaper MU248!)
        flt = json.loads(
            mcp_server.add_price_watch(
                trip_id=tid,
                name="东航 MU592 莫斯科飞上海",
                category="flight",
                city_or_route="SVO -> PVG",
                check_in="2027-02-03",
                currency="CNY",
                max_stops=0,
            )
        )
        flt_wid = flt["id"]
        flight_xhr = {
            "flights": [
                {
                    "airlineCode": "MU",
                    "airlineName": "China Eastern Airlines",
                    "flightNo": "MU248",
                    "stops": 0,
                    "basePrice": 1800,
                    "tax": 750,
                    "totalPrice": 2550,
                    "currency": "CNY",
                },
                {
                    "airlineCode": "MU",
                    "airlineName": "China Eastern Airlines",
                    "flightNo": "MU592",
                    "stops": 0,
                    "basePrice": 1950,
                    "tax": 760,
                    "totalPrice": 2710,
                    "currency": "CNY",
                },
            ]
        }
        flt_pj = json.loads(
            asyncio.run(
                mcp_server.parse_ota_json_for_watch(
                    watch_id=flt_wid,
                    payload=flight_xhr,
                    platform_code="trip",
                    source_url="https://www.trip.com/flights/showfarefirst?dcity=svo&acity=pvg&midpolicyid=1:MOW-SHA:MU592",
                    auto_record=True,
                )
            )
        )
        assert flt_pj["status"] == "ok"
        assert flt_pj["best_quote"]["price"] == 2710.0
        assert "MU592" in flt_pj["best_quote"]["room_name"]
        assert flt_pj["recorded"]["status"] == "ok"
        assert flt_pj["recorded"]["math_verified"] is True
    finally:
        client.delete(f"/api/trips/{tid}")
