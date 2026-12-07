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
os.environ["DATABASE_PATH"] = str(TEST_DB)
os.environ["RECEIPTS_DIR"] = str(TEST_RECEIPTS)
os.environ["SCHEDULER_ENABLED"] = "false"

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
    with TestClient(app) as c:
        yield c
    engine.dispose()
    if TEST_DB.exists():
        TEST_DB.unlink()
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
            title="关东 3 日测试行程",
            destination="Japan Tokyo",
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
        title="Day 1｜抵达东京",
        content_md="- [ ] **13:00 ｜ `上海浦东 (PVG) T2` 飞往成田**\n\nhttps://www.google.com/maps/d/edit?mid=testmap123\n",
    )
    mcp_server.upsert_day_itinerary(
        trip_id=tid,
        day_number=2,
        date_str="2027-03-19",
        title="Day 2｜镰仓看海",
        content_md="- [ ] **09:00 ｜ 镰仓高校前**\n",
    )
    mcp_server.upsert_day_itinerary(
        trip_id=tid,
        day_number=3,
        date_str="2027-03-20",
        title="Day 3｜返程",
        content_md="- [ ] **14:00 ｜ Skyliner 去机场**\n",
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
        name="新宿酒店测试",
        category="hotel",
        check_in="2027-03-18",
        check_out="2027-03-20",
        target_url="https://www.booking.com/hotel/jp/tokyu-stay-shinjuku.html",
        currency="CNY",
        day_number=1,
    )
    mcp_server.add_price_watch(
        trip_id=tid,
        name="PVG -> NRT 往返",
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
    assert "`上海浦东 (PVG) T2`" in detail["days"][0]["content_md"]


def test_strip_bare_map_links_moves_url_to_map_module():
    raw = "抵达东京。\n\nhttps://www.google.com/maps/d/edit?mid=abc123&usp=sharing\n\n- [ ] 吃拉面"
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
    assert "行前" in guide and "日历" in guide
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
        assert "import_platform_cookies" in headless_res["message"]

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
    with patch("app.providers.google_hotels.render_urls_in_persistent_browser", new=AsyncMock(return_value=fake_pages)):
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
    assert len(ao_c) == 5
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
    assert len(html) > 50_000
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

    def fake_post(url, json=None, headers=None, **kwargs):
        webhook_calls.append({"url": url, "json": json, "headers": headers})
        return SimpleNamespace(status_code=200)

    orig_url = settings.agent_webhook_url
    orig_tok = settings.agent_webhook_token
    try:
        settings.agent_webhook_url = "https://agent-hub.example.com/hooks/minitrip"
        settings.agent_webhook_token = "hook-secret-777"
        with (
            patch("app.services.scheduler.get_provider", return_value=fake_provider),
            patch("app.services.notifier.httpx.post", side_effect=fake_post),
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
    assert cur == "0.6.1"

    # 1. Same version -> update_level="none"
    same = evaluate_manifest_against_current("0.6.1", {"latest_version": "0.6.1", "min_required_version": "0.6.0", "update_level": "optional"})
    assert same["has_update"] is False and same["update_required"] is False and same["update_level"] == "none"

    # 2. Minor optional update -> optional, NOT required
    opt = evaluate_manifest_against_current(
        "0.6.1",
        {"latest_version": "0.6.2", "min_required_version": "0.6.0", "update_level": "optional", "summary": "细微排版优化"},
    )
    assert opt["has_update"] is True and opt["update_required"] is False and opt["update_level"] == "optional"
    assert opt["summary"] == "细微排版优化"

    # 3. Major required update via `update_level="required"` OR `current < min_required_version`
    req_by_flag = evaluate_manifest_against_current(
        "0.6.1",
        {"latest_version": "0.7.0", "min_required_version": "0.6.0", "update_level": "required", "summary": "新增 Trip.com/Agoda 预订支持"},
    )
    assert req_by_flag["has_update"] is True and req_by_flag["update_required"] is True and req_by_flag["update_level"] == "required"

    req_by_min = evaluate_manifest_against_current(
        "0.6.1",
        {"latest_version": "0.7.0", "min_required_version": "0.7.0", "update_level": "optional", "summary": "核心协议升级"},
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
            "latest_version": "0.7.0",
            "min_required_version": "0.7.0",
            "update_level": "required",
            "summary": "Trip.com 与 Agoda 已解锁",
        }
        reset_update_cache()
        with patch("app.services.updater._fetch_remote_manifest", return_value=fake_req):
            v_req = client.get("/api/version?force=true").json()
            assert v_req["update_required"] is True and v_req["update_level"] == "required"

            srv_c, _ = mcp_server.build_mcp_server(profile="compact")
            open_res = asyncio.run(srv_c.call_tool("open_minitrip", {}))
            assert "重要更新提醒" in open_res.content[0].text
            assert open_res.structured_content["update_info"]["update_level"] == "required"

            assert cli.main(["version"]) == 0
            cli_ver = json.loads(capsys.readouterr().out)
            assert cli_ver["update_level"] == "required" and cli_ver["latest_version"] == "0.7.0"

        # 6. Optional update -> quiet in `open_minitrip` text (no nagging), still visible in `structured_content.update_info`
        fake_opt = {
            "latest_version": "0.6.2",
            "min_required_version": "0.6.0",
            "update_level": "optional",
            "summary": "小图标微调",
        }
        reset_update_cache()
        with patch("app.services.updater._fetch_remote_manifest", return_value=fake_opt):
            _ = check_for_updates(force=True)
            srv_c, _ = mcp_server.build_mcp_server(profile="compact")
            open_opt = asyncio.run(srv_c.call_tool("open_minitrip", {}))
            assert "重要更新提醒" not in open_opt.content[0].text
            assert open_opt.structured_content["update_info"]["update_level"] == "optional"

        # 7. Disabled via UPDATE_CHECK_ENABLED=False
        settings.update_check_enabled = False
        reset_update_cache()
        assert check_for_updates(force=True)["update_level"] == "none"
    finally:
        settings.update_check_enabled = orig_enabled
        reset_update_cache()
