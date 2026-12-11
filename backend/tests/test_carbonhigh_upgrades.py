from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models import PriceSnapshot, PriceWatch, Trip, TripDay
from app.providers.base import NoMatchingInventoryError, ProviderResult
from app.providers.generic_web import _extract_price_from_document
from app.providers.google_flights import (
    GoogleFlightsProvider,
    _compute_trip_visible_text_filter_status,
    _parse_duration_minutes,
    _parse_structured_flight_xhr,
)
from app.providers.google_hotels import (
    _parse_agoda_room_page,
    _parse_booking_room_table,
    _parse_ctrip_hotel_json,
    _parse_google_hotels_http_html,
    _parse_trip_hotel_json,
)
from app.providers.web_availability import WebAvailabilityProvider
from app.services.anomaly import evaluate_price_change
from app.services.calendar_ics import _fold_ics_line, export_trip_to_ics
from app.services.currency import infer_local_currency
from app.services.fx_live import _FX_CACHE, get_live_rate
from app.services.notifier import _send_via_apprise
from app.services.scheduler import record_verified_quote, run_price_check
from app.services.snapshot_link import build_offline_pwa_link
import mcp_server


@pytest.fixture()
def upgrade_client():
    init_db(force=True)
    return TestClient(app)


def test_multi_pax_flight_and_multi_room_hotel_total_alignment():
    # 1. Flight XHR: adults=2 with explicit per-adult price -> multiplied by 2 cleanly
    w_2pax = PriceWatch(
        id=8001,
        trip_id=1,
        name="PVG-NRT 双人机票",
        category="flight",
        provider="google_flights",
        city_or_route="PVG -> NRT",
        check_in="2027-06-01",
        check_out="2027-06-05",
        currency="CNY",
        extra_params={
            "adults": 2,
            "non_stop": True,
            "airlines_exclude": "9C",
            "departure_time_window": "08:00-12:00",
            "max_duration_minutes": 210,
            "exclude_basic_economy": True,
        },
    )

    xhr_payloads = [
        {
            "url": "https://www.trip.com/restapi/batchSearch",
            "data": {
                "flightItineraryList": [
                    # Bad 1: Return segment has 1 stop (outbound is direct) -> MUST be rejected!
                    {
                        "flightSegments": [
                            {
                                "transferCount": 0,
                                "duration": "3h 05m",
                                "flightList": [{"airlineCode": "NH", "flightNo": "NH920", "departureDateTime": "2027-06-01 09:30"}],
                            },
                            {
                                "transferCount": 1,
                                "duration": "5h 10m",
                                "flightList": [{"airlineCode": "NH", "flightNo": "NH921"}],
                            },
                        ],
                        "priceList": [{"adultPrice": 1100, "adultTax": 300, "checkedBaggage": 1}],
                    },
                    # Bad 2: Return leg is excluded LCC 9C -> MUST be rejected!
                    {
                        "flightSegments": [
                            {
                                "transferCount": 0,
                                "duration": "PT3H10M",
                                "flightList": [{"airlineCode": "NH", "flightNo": "NH920", "departureDateTime": "2027-06-01 09:30"}],
                            },
                            {
                                "transferCount": 0,
                                "duration": "PT3H10M",
                                "flightList": [{"airlineCode": "9C", "flightNo": "9C8516"}],
                            },
                        ],
                        "priceList": [{"adultPrice": 1200, "adultTax": 300, "checkedBaggage": 1}],
                    },
                    # Bad 3: Departure at 12:55 violates minute-precision 08:00-12:00 window!
                    {
                        "flightSegments": [
                            {
                                "transferCount": 0,
                                "duration": "3小时10分",
                                "flightList": [{"airlineCode": "JL", "flightNo": "JL876", "departureDateTime": "2027-06-01 12:55"}],
                            },
                        ],
                        "priceList": [{"adultPrice": 1300, "adultTax": 300, "checkedBaggage": 1}],
                    },
                    # Good: Direct both ways, NH both ways, 11:50 dep, 3h 15m (195m <= 210m)
                    {
                        "flightSegments": [
                            {
                                "transferCount": 0,
                                "duration": "3h 15m",
                                "flightList": [{"airlineCode": "NH", "flightNo": "NH922", "departureDateTime": "2027-06-01 11:50"}],
                            },
                            {
                                "transferCount": 0,
                                "duration": "3小时20分",
                                "flightList": [{"airlineCode": "NH", "flightNo": "NH923"}],
                            },
                        ],
                        "priceList": [{"adultPrice": 1500, "adultTax": 400, "checkedBaggage": 1}],
                    },
                ]
            },
        }
    ]

    res = _parse_structured_flight_xhr(
        xhr_payloads,
        w_2pax,
        "PVG",
        "NRT",
        platform="Trip.com",
        platform_code="trip",
        source_url="https://www.trip.com/flights/showfarefirst",
    )
    assert res is not None
    assert res.price == 3800.0  # (1500 + 400) * 2 adults!
    assert res.raw_meta["unverified_filters"] == []

    # Duration parser handles multiple formats
    assert _parse_duration_minutes("3h 20m") == 200
    assert _parse_duration_minutes("PT3H45M") == 225
    assert _parse_duration_minutes("3小时15分") == 195
    assert _parse_duration_minutes("2:50") == 170

    # Visible text fallback MUST flag multi-pax and max_stops > 0 as unverified
    verified_t, unverified_t = _compute_trip_visible_text_filter_status({"adults": 2, "max_stops": 1})
    assert any("多人" in u for u in unverified_t)
    assert "中转次数" in unverified_t
    assert "2成人" not in verified_t

    # 2. Ambiguous per-person totalPrice for adults=2 MUST NOT beat verified Google Flights 2-adult total
    ambig_xhr = [
        {
            "url": "https://www.trip.com/restapi/batchSearch",
            "data": {
                "flightItineraryList": [
                    {
                        "flightSegments": [
                            {"transferCount": 0, "duration": 180, "flightList": [{"airlineCode": "NH", "departureDateTime": "2027-06-01 10:00"}]}
                        ],
                        "priceList": [{"totalPrice": 1900, "checkedBaggage": 1}],
                    }
                ]
            },
        }
    ]
    ambig_res = _parse_structured_flight_xhr(
        ambig_xhr,
        w_2pax,
        "PVG",
        "NRT",
        platform="Trip.com",
        platform_code="trip",
        source_url="https://www.trip.com/flights/showfarefirst",
    )
    assert ambig_res is not None
    assert "多人总价口径" in ambig_res.raw_meta["unverified_filters"]

    prov = GoogleFlightsProvider()
    verified_gf = ProviderResult(
        price=3600.0,
        currency="CNY",
        source_platform="Google Flights",
        platform_code="google_flights",
        source_url="https://www.google.com/travel/flights",
        note="PVG↔NRT · 含税总价",
        raw_meta={"unverified_filters": []},
    )
    prov._fetch_via_trip_flights = AsyncMock(return_value=ambig_res)  # type: ignore[method-assign]
    prov._fetch_via_fli = AsyncMock(return_value=verified_gf)  # type: ignore[method-assign]
    won = asyncio.run(prov.fetch_price(w_2pax))
    assert won.source_platform == "Google Flights"
    assert won.price == 3600.0

    # 3. fli mixed_cabin & self_transfer handling
    class _FakeSeg:
        def __init__(self, price: float, mixed: bool = False, self_x: bool = False):
            self.price = price
            self.currency = "CNY"
            self.primary_airline_name = "ANA"
            self.stops = 1
            self.legs = []
            self.mixed_cabin = mixed
            self.self_transfer = self_x

    class _FakeFliSearcher:
        sparse_passenger_mix = False

        def search(self, *args, **kwargs):
            return [
                _FakeSeg(6000.0, mixed=True, self_x=False),
                _FakeSeg(7200.0, mixed=False, self_x=True),
            ]

    w_biz = PriceWatch(
        id=8002,
        trip_id=1,
        name="商务舱测试",
        category="flight",
        provider="google_flights",
        city_or_route="PVG -> NRT",
        check_in="2027-06-01",
        currency="CNY",
        extra_params={"seat": "business"},
    )
    with patch("fli.search.SearchFlights", return_value=_FakeFliSearcher()):
        biz_res = asyncio.run(GoogleFlightsProvider()._fetch_via_fli(w_biz, "PVG", "NRT"))
    assert biz_res.price == 7200.0  # Preferred pure business over cheaper mixed-cabin!
    assert "非联程" in biz_res.note

    # 4. Hotel rooms=2 scaling on Booking table & Trip/Ctrip JSON
    w_2rooms = PriceWatch(
        id=8003,
        trip_id=1,
        name="东京双间测试",
        category="hotel",
        provider="google_hotels",
        check_in="2027-05-01",
        check_out="2027-05-03",
        currency="CNY",
        extra_params={"rooms": 2, "adults": 4},
    )
    booking_html = """
    <table id="hprt-table"><tbody>
      <tr data-block-id="r1">
        <td><span class="hprt-roomtype-icon-link">豪华双床房</span></td>
        <td><div class="bui-price-display__value">¥1,000</div><div class="prd-taxes-and-fees-under-price">+¥150 税费</div></td>
      </tr>
    </tbody></table>
    """
    bk_res = _parse_booking_room_table(booking_html, w_2rooms, "https://www.booking.com/hotel/jp/test.html", "HTTP")
    assert bk_res is not None
    assert bk_res.price == 2300.0  # (1000 + 150) * 2 rooms

    trip_json = [{"roomInfoList": [{"roomName": "高级双床房", "totalPriceWithTax": 1200}]}]
    tr_res = _parse_trip_hotel_json(trip_json, "", w_2rooms, "https://www.trip.com/hotels/detail/?hotelId=1", "HTTP")
    assert tr_res is not None
    assert tr_res.price == 2400.0  # 1200 * 2 rooms

    trip_json_all = [{"roomInfoList": [{"roomName": "高级双床房", "totalPriceWithTax": 2400, "isAllRoomsTotal": True}]}]
    tr_all = _parse_trip_hotel_json(trip_json_all, "", w_2rooms, "https://www.trip.com/hotels/detail/?hotelId=1", "HTTP")
    assert tr_all is not None
    assert tr_all.price == 2400.0  # Already all-rooms total -> NOT double multiplied!


def test_hotel_json_blacklist_blocks_daily_coupon_and_nearby_hotels():
    w = PriceWatch(
        id=8010,
        trip_id=1,
        name="京都酒店 JSON 抗噪测试",
        category="hotel",
        provider="google_hotels",
        check_in="2027-05-01",
        check_out="2027-05-04",  # 3 nights
        currency="CNY",
        extra_params={"rooms": 1},
    )
    noisy_payload = [
        {
            "recommendHotels": [
                {"roomName": "周边青旅床位", "totalPriceWithTax": 180},
            ],
            "saleRoomMap": {
                "r1": {
                    "roomName": "豪华大床房",
                    "totalPriceWithTax": 2100,
                    "dailyPrices": [
                        {"date": "2027-05-01", "pricePerNight": 400},
                        {"date": "2027-05-02", "pricePerNight": 800},
                        {"date": "2027-05-03", "pricePerNight": 900},
                    ],
                    "couponInfo": {"title": "立减优惠", "totalAmount": 50},
                    "promotions": [{"title": "新客满减", "totalPrice": 60}],
                }
            },
        }
    ]
    res = _parse_ctrip_hotel_json(noisy_payload, "", w, "https://hotels.ctrip.com/hotels/detail/?hotelId=1", "HTTP")
    assert res is not None
    assert res.price == 2100.0

    # Agoda visible text MUST reject pre-tax / before-tax lines
    agoda_pretax = "豪华双床房\n免费取消\n每晚 不含税 ¥500\n税费另计"
    assert _parse_agoda_room_page("", agoda_pretax, w, "https://www.agoda.com/test.html", "Playwright") is None

    agoda_tax_incl = "豪华双床房\n免费取消\n含税总价 ¥2,100\n已含税费与服务费"
    ag_ok = _parse_agoda_room_page("", agoda_tax_incl, w, "https://www.agoda.com/test.html", "Playwright")
    assert ag_ok is not None
    assert ag_ok.price == 2100.0


def test_google_hotels_http_foreign_currency_and_strict_fx_no_fallback(tmp_path: Path):
    w = PriceWatch(
        id=8020,
        trip_id=1,
        name="海外酒店外币测试",
        category="hotel",
        provider="google_hotels",
        check_in="2027-05-01",
        check_out="2027-05-03",
        currency="CNY",
    )
    fake_html = (
        '<script>AF_initDataCallback({key: "ds:1", data:[["Booking.com", "https://www.booking.com/hotel/us/test.html", "$200 total"]], sideChannel: {}});</script>'
    )

    # 1. When live FX is unavailable, NEVER mislabel 200 USD as 200 CNY — keep TRUE currency "USD"!
    with patch("app.providers.google_hotels.get_live_rate", return_value=(None, "", "unavailable")):
        res_usd = _parse_google_hotels_http_html(fake_html, w, "https://www.google.com/travel/hotels")
    assert res_usd is not None
    assert res_usd.price == 200.0
    assert res_usd.currency == "USD"

    # 2. When live FX returns 7.2, converts cleanly to 1440.0 CNY
    with patch("app.providers.google_hotels.get_live_rate", return_value=(7.2, "2027-05-01", "live")):
        res_cny = _parse_google_hotels_http_html(fake_html, w, "https://www.google.com/travel/hotels")
    assert res_cny is not None
    assert res_cny.price == 1440.0
    assert res_cny.currency == "CNY"

    # 3. `get_live_rate(..., allow_fallback=False)` MUST refuse static fallback when offline + no disk cache
    orig_db = settings.database_path
    try:
        settings.database_path = str(tmp_path / "fx_test.db")
        _FX_CACHE.clear()
        with patch("httpx.Client.get", side_effect=RuntimeError("offline")):
            r_strict, _, src_strict = get_live_rate("USD", "CNY", allow_fallback=False)
            assert r_strict is None and src_strict == "unavailable"
            r_ui, _, src_ui = get_live_rate("USD", "CNY", allow_fallback=True)
            assert r_ui is not None and r_ui > 0 and src_ui == "fallback"
    finally:
        settings.database_path = orig_db
        _FX_CACHE.clear()


def test_web_availability_guards_and_generic_web_clean_parsing():
    # 1. Missing CSS selector MUST raise (never fall back to full page!)
    fake_resp = MagicMock(status_code=200, url="https://example.com/reserve", text="<html><body><div>Welcome open booking page with plenty of text to exceed 120 chars easily so static path runs cleanly without SPA fallback needed here at all.</div></body></html>")
    w_sel = PriceWatch(
        id=8030,
        trip_id=1,
        name="餐厅放位",
        category="dining",
        watch_mode="availability",
        provider="web_availability",
        target_url="https://example.com/reserve",
        selector_hint="#slot-box",
        watch_keyword="满席",
        trigger_when="disappears",
    )
    with (
        patch("app.providers.web_availability.safe_http_get", new=AsyncMock(return_value=fake_resp)),
        patch(
            "app.providers.web_availability.render_html_with_playwright",
            new=AsyncMock(return_value=("<html><body><div>Still no slot-box</div></body></html>", "Still no slot-box")),
        ),
    ):
        with pytest.raises(RuntimeError, match="CSS 选择器"):
            asyncio.run(WebAvailabilityProvider().fetch_price(w_sel))

    # 2. SPA shell where Playwright fails MUST raise (never false-alert on `disappears`!)
    spa_resp = MagicMock(status_code=200, url="https://example.com/spa", text="<html><body><div id='root'></div></body></html>")
    w_spa = PriceWatch(
        id=8031,
        trip_id=1,
        name="SPA 放位",
        category="dining",
        watch_mode="availability",
        provider="web_availability",
        target_url="https://example.com/spa",
        watch_keyword="Sold Out",
        trigger_when="disappears",
    )
    with (
        patch("app.providers.web_availability.safe_http_get", new=AsyncMock(return_value=spa_resp)),
        patch("app.providers.web_availability.render_html_with_playwright", new=AsyncMock(side_effect=RuntimeError("no chromium"))),
    ):
        with pytest.raises(RuntimeError, match="Playwright"):
            asyncio.run(WebAvailabilityProvider().fetch_price(w_spa))

    # 3. GenericWeb strips `<script>` and `<del>`, detects real currency in CSS selector, skips OutOfStock JSON-LD
    w_gen = PriceWatch(id=8032, trip_id=1, name="门票", category="ticket", provider="generic_web", target_url="https://example.com/t", currency="CNY")
    html_del = "<html><body><script>var p='¥99';</script><del>¥1,200</del><span>现价 ¥880</span></body></html>"
    r_del = _extract_price_from_document(html_del, None, w_gen, "官网", "official", "HTTP")
    assert r_del is not None and r_del.price == 880.0

    w_css = PriceWatch(
        id=8033,
        trip_id=1,
        name="美元门票",
        category="ticket",
        provider="generic_web",
        target_url="https://example.com/t",
        selector_hint=".live-price",
        currency="CNY",
    )
    html_css = "<html><body><div class='live-price'><del>$300</del><span>$200</span></div></body></html>"
    r_css = _extract_price_from_document(html_css, None, w_css, "官网", "official", "HTTP")
    assert r_css is not None and r_css.price == 200.0 and r_css.currency == "USD"

    html_jld = """
    <html><head><script type="application/ld+json">
    {"@type": "Product", "offers": [
      {"price": 100, "priceCurrency": "USD", "availability": "https://schema.org/OutOfStock"},
      {"price": 350, "priceCurrency": "USD", "availability": "https://schema.org/InStock"}
    ]}
    </script></head><body></body></html>
    """
    r_jld = _extract_price_from_document(html_jld, None, w_gen, "官网", "official", "HTTP")
    assert r_jld is not None and r_jld.price == 350.0 and r_jld.currency == "USD"


def test_currency_word_boundary_alert_dedup_and_verification_recovery(upgrade_client: TestClient):
    # 1. Word-boundary currency inference
    assert infer_local_currency("Phuket", "普吉岛度假") == "THB"
    assert infer_local_currency("Fukuoka", "Fukuoka Food Trip") == "JPY"
    assert infer_local_currency("Bukchon Hanok Village") == "KRW"
    assert infer_local_currency("London, UK") == "GBP"

    # 2. Alert dedup hysteresis in anomaly.py
    d1 = evaluate_price_change(
        new_price=2400,
        currency="CNY",
        baseline_price=3000,
        target_price=2500,
        drop_percent_threshold=10,
        bug_deal_percent_threshold=35,
        historical_prices=[3000],
        last_alerted_price=None,
    )
    assert d1.should_notify is True

    # Flat repeat poll -> suppressed!
    d2 = evaluate_price_change(
        new_price=2400,
        currency="CNY",
        baseline_price=3000,
        target_price=2500,
        drop_percent_threshold=10,
        bug_deal_percent_threshold=35,
        historical_prices=[2400, 3000],
        last_alerted_price=2400,
    )
    assert d2.should_notify is False

    # Further >=3% drop (2250 < 2400 * 0.97) -> notifies again!
    d3 = evaluate_price_change(
        new_price=2250,
        currency="CNY",
        baseline_price=3000,
        target_price=2500,
        drop_percent_threshold=10,
        bug_deal_percent_threshold=35,
        historical_prices=[2400, 3000],
        last_alerted_price=2400,
    )
    assert d3.should_notify is True

    # 3. `paused_verification` recovery + strict room_keyword & flight tax checks
    t_resp = upgrade_client.post("/api/trips", json={"title": "核验恢复测试", "destination": "Tokyo", "base_currency": "CNY"})
    tid = t_resp.json()["id"]
    w_resp = upgrade_client.post(
        f"/api/trips/{tid}/watches",
        json={
            "name": "东京酒店",
            "category": "hotel",
            "provider": "google_hotels",
            "currency": "CNY",
            "target_price": 2600,
            "extra_params": {"room_keyword": "双床|Twin"},
        },
    )
    wid = w_resp.json()["id"]
    try:
        with SessionLocal() as db:
            w_db = db.get(PriceWatch, wid)
            assert w_db is not None
            w_db.baseline_price = 3200.0
            w_db.status = "paused_verification"
            w_db.is_active = False
            db.commit()

            # Wrong room_keyword rejected
            with pytest.raises(ValueError, match="房型关键词"):
                asyncio.run(
                    record_verified_quote(
                        db,
                        w_db,
                        price=2400.0,
                        currency="CNY",
                        source_url="https://www.booking.com/hotel/jp/t.html",
                        room_name="经济大床房",
                        tax_included=True,
                    )
                )

            # Valid room_keyword on `paused_verification` watch clears status -> "ok" AND dispatches alert!
            with patch("app.services.scheduler.dispatch_alert_async", new=AsyncMock()) as mock_push:
                res = asyncio.run(
                    record_verified_quote(
                        db,
                        w_db,
                        price=2400.0,
                        currency="CNY",
                        source_url="https://www.booking.com/hotel/jp/t.html",
                        room_name="豪华双床房",
                        tax_included=True,
                        notify=True,
                    )
                )
            assert res["status"] == "ok"
            assert res["alert_triggered"] is True
            assert mock_push.await_count == 1
            db.refresh(w_db)
            assert w_db.status == "ok"
            assert (w_db.extra_params or {}).get("last_alerted_price") == 2400.0
    finally:
        upgrade_client.delete(f"/api/trips/{tid}")


def test_step2_and_step3_pocket_html_native_push_ics_utf8_and_slimming(upgrade_client: TestClient):
    # 1. RFC 5545 strict <= 75 UTF-8 byte line folding (never splits Chinese chars)
    long_zh = "SUMMARY:" + "京都清水寺二年坂三年坂和服体验与锦市场抹茶甜品打卡行程" * 4
    folded = _fold_ics_line(long_zh)
    for part in folded.split("\r\n"):
        assert len(part.encode("utf-8")) <= 75
    unfolded = folded.replace("\r\n ", "")
    assert unfolded == long_zh

    # Undated trip refuses silent empty `.ics`
    undated = Trip(id=999, title="未定日期行程", destination="Tokyo", base_currency="CNY")
    undated.days = [TripDay(id=1, trip_id=999, day_number=1, title="Day 1", content_md="test")]
    with pytest.raises(ValueError, match="出发日期"):
        export_trip_to_ics(undated)

    # 2. Pocket HTML card (< 15 KB) & lean headless MCP `watch` actions
    t_resp = upgrade_client.post(
        "/api/trips",
        json={"title": "口袋卡测试 <script>x</script>", "destination": "Osaka", "start_date": "2027-08-01"},
    )
    tid = t_resp.json()["id"]
    try:
        link_info = build_offline_pwa_link(tid, emit_html_card=True)
        assert link_info["html_card_bytes"] < 15_000
        card_path = Path(link_info["html_card_path"])
        assert card_path.is_file()
        card_html = card_path.read_text(encoding="utf-8")
        assert "<script>x</script>" not in card_html  # Properly HTML-escaped!
        assert "location.replace(" in card_html
        card_path.unlink(missing_ok=True)

        # Headless `watch(action="booking_link")` omits heavy workspace `structuredContent`
        srv_c, _ = mcp_server.build_mcp_server(profile="compact")
        bl_res = asyncio.run(
            srv_c.call_tool("watch", {"action": "booking_link", "data": {"url": "https://www.klook.com/activity/123"}})
        )
        assert bl_res.structured_content is None
    finally:
        upgrade_client.delete(f"/api/trips/{tid}")

    # 3. Native httpx push for core 5 mobile channels works without importing `apprise`
    def _fake_post(url: str, **kwargs):
        resp = MagicMock(status_code=200, content=b"{}")
        if "wxpusher" in url:
            resp.json.return_value = {"code": 1000}
        elif "ftqq" in url or "ft07" in url:
            resp.json.return_value = {"code": 0}
        elif "day.app" in url:
            resp.json.return_value = {"code": 200}
        else:
            resp.json.return_value = {"ok": True, "errcode": 0}
        return resp

    with patch("httpx.Client.post", side_effect=_fake_post) as mock_post:
        assert _send_via_apprise(["tgram://123456:AAH_test_token_123/999"], "降价", "测试") is True
        assert _send_via_apprise(["tgram://bot123456:AAH_test_token_123/999"], "降价", "测试") is True
        assert _send_via_apprise(["wecom://test-key-1234"], "降价", "测试") is True
        assert _send_via_apprise(["bark://devkey@api.day.app"], "降价", "测试") is True
        assert _send_via_apprise(["schan://SCT12345"], "降价", "测试") is True
        assert _send_via_apprise(["wxpusher://AT_abc123/UID_123"], "降价", "测试") is True
        # Telegram payload MUST disable link previews and never double-prefix `bot`
        tg_call = mock_post.call_args_list[0]
        assert tg_call.kwargs["json"]["disable_web_page_preview"] is True
        tg_bot_call = mock_post.call_args_list[1]
        assert "/bot123456:AAH_test_token_123/" in tg_bot_call.args[0]
        assert "/botbot" not in tg_bot_call.args[0]

    # 4. Verify self-contained 4-tab MCP App with Tiptap WYSIWYG (< 1 MiB) & frontend removed echarts
    app_html = mcp_server._load_mcp_app_html()
    assert 15_000 < len(app_html.encode("utf-8")) < 1_000_000
    fe_pkg = json.loads((Path(__file__).resolve().parents[2] / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert "echarts" not in (fe_pkg.get("dependencies") or {})


def test_round3_red_team_security_and_edge_case_fixes(upgrade_client: TestClient, tmp_path: Path):
    from app.providers.generic_web import GenericWebPriceProvider
    from app.providers.google_hotels import _detect_currency_from_price_text
    from app.services.notifier import _send_native_httpx, validate_apprise_url
    import cli as cli_mod

    # 1. CRITICAL #1: Reject `#` / SSRF host injection & parameter injection in native httpx pushers
    with pytest.raises(ValueError):
        validate_apprise_url("schan://sctp127.0.0.1:8000#t")
    with pytest.raises(ValueError):
        validate_apprise_url("schan://sctp127.0.0.1:8000%23t")
    with patch("httpx.Client.post") as mock_post:
        assert _send_native_httpx("schan://sctp127.0.0.1:8000#t", "t", "b") is False
        assert _send_native_httpx("wecom://validkey&extra=1", "t", "b") is False
        assert _send_native_httpx("bark://devkey@127.0.0.1:8080", "t", "b") is False
        assert mock_post.call_count == 0

    # `bark://devkey@api.day.app:443` MUST remain https://
    fake_bark_resp = MagicMock(status_code=200, content=b'{"code":200}')
    fake_bark_resp.json.return_value = {"code": 200}
    with patch("httpx.Client.post", return_value=fake_bark_resp) as mock_bark:
        assert _send_native_httpx("bark://devkey@api.day.app:443", "t", "b") is True
        assert mock_bark.call_args.args[0].startswith("https://api.day.app:443/push")

    # 2. CRITICAL #2: Block `javascript:` XSS in `build_offline_pwa_link` & `write_offline_pocket_html`
    t_resp = upgrade_client.post("/api/trips", json={"title": "红队测试行程", "destination": "中国香港"})
    tid = t_resp.json()["id"]
    try:
        with pytest.raises(ValueError):
            build_offline_pwa_link(tid, base_url="javascript:alert(1)//", emit_html_card=True)

        # 3. MEDIUM #22: HK/MO/TW currency precedence over "中国"
        assert infer_local_currency("中国香港") == "HKD"
        assert infer_local_currency("中国澳门") == "MOP"
        assert infer_local_currency("中国台湾") == "TWD"
        assert infer_local_currency("中国北京") == "CNY"

        # 4. HIGH #3: Never mistake English words "PER" / "FOR" / "TAX" as ISO currencies; match AU$/CA$/US$ unambiguously
        assert _detect_currency_from_price_text("¥ 2,455 per night (tax included)", "CNY") == "CNY"
        assert _detect_currency_from_price_text("AU$ 200 total", "CNY") == "AUD"
        assert _detect_currency_from_price_text("CA$ 350 for 2 nights", "CNY") == "CAD"
        assert _detect_currency_from_price_text("US$ 180 total", "CNY") == "USD"
        assert _detect_currency_from_price_text("S$ 220 total", "CNY") == "SGD"

        # 5. HIGH #4: Bug-deal hysteresis on `typical_low` sets `in_alert_zone=True` so Poll 2+ never flip-flop
        d_bug1 = evaluate_price_change(
            new_price=1800,
            currency="CNY",
            baseline_price=1900,
            target_price=None,
            typical_low=3000,
            drop_percent_threshold=10,
            bug_deal_percent_threshold=35,
            historical_prices=[1900],
            last_alerted_price=None,
        )
        assert d_bug1.should_notify is True
        assert d_bug1.in_alert_zone is True

        d_bug2 = evaluate_price_change(
            new_price=1800,
            currency="CNY",
            baseline_price=1900,
            target_price=None,
            typical_low=3000,
            drop_percent_threshold=10,
            bug_deal_percent_threshold=35,
            historical_prices=[1800, 1900],
            last_alerted_price=1800,
        )
        assert d_bug2.should_notify is False
        assert d_bug2.in_alert_zone is True  # Keeps `last_alerted_price` intact -> no Poll 3 spam!

        # 6. HIGH #5: `cli.py session import-cookies --domain` doesn't collide with top-level `domain`
        cookie_file = tmp_path / "cookies.json"
        cookie_file.write_text('[{"name": "sid", "value": "ok"}]', encoding="utf-8")
        with patch(
            "app.services.browser_session.import_platform_cookies",
            new=AsyncMock(return_value={"imported": 1, "domain": ".ctrip.com"}),
        ) as mock_imp:
            rc = cli_mod.main(["session", "import-cookies", "--file", str(cookie_file), "--domain", ".ctrip.com"])
            assert rc == 0
            assert mock_imp.await_count == 1
            assert mock_imp.call_args.kwargs.get("default_domain") == ".ctrip.com"

        # 7. HIGH #8: GenericWeb Playwright path strips `<del>` AND refuses fallback when `selector_hint` misses
        w_sel_miss = PriceWatch(
            id=8091,
            trip_id=tid,
            name="精确选择器测试",
            category="ticket",
            provider="generic_web",
            target_url="https://example.com/p",
            selector_hint=".missing-price-box",
            currency="CNY",
        )
        r_miss = _extract_price_from_document(
            "<html><body><del>¥999</del><div class='other'>¥888</div></body></html>",
            "¥999 ¥888",
            w_sel_miss,
            "官网",
            "official",
            "Playwright",
        )
        assert r_miss is None  # Explicit selector missed -> MUST NOT fall back to `¥888`!

        w_pw_del = PriceWatch(
            id=8092,
            trip_id=tid,
            name="划线价剔除测试",
            category="ticket",
            provider="generic_web",
            target_url="https://example.com/p",
            currency="CNY",
        )
        r_pw = _extract_price_from_document(
            "<html><body><del>¥1,500</del><span>现价 ¥980</span></body></html>",
            "¥1,500 现价 ¥980",
            w_pw_del,
            "官网",
            "official",
            "Playwright",
        )
        assert r_pw is not None and r_pw.price == 980.0

        # 8. HIGH #9 & MEDIUM #13: Multi-pax unverified fallback refused by scheduler + currency change resets baselines
        w_resp = upgrade_client.post(
            f"/api/trips/{tid}/watches",
            json={
                "name": "双人机票防污染测试",
                "category": "flight",
                "provider": "google_flights",
                "city_or_route": "PVG -> NRT",
                "check_in": "2027-07-01",
                "currency": "CNY",
                "target_price": 4000,
                "extra_params": {"adults": 2},
            },
        )
        wid = w_resp.json()["id"]

        fake_unverified = ProviderResult(
            price=2100.0,
            currency="CNY",
            source_platform="Trip.com",
            platform_code="trip",
            source_url="https://www.trip.com/flights/",
            note="单人回退价",
            raw_meta={"unverified_filters": ["多人总价口径"]},
        )
        fake_prov = MagicMock()
        fake_prov.fetch_price = AsyncMock(return_value=fake_unverified)
        with (
            patch("app.services.scheduler.get_provider", return_value=fake_prov),
            patch("app.services.scheduler.dispatch_alert_async", new=AsyncMock()) as mock_alert,
        ):
            with SessionLocal() as db:
                w_db = db.get(PriceWatch, wid)
                assert w_db is not None
                out = asyncio.run(run_price_check(db, w_db))
                assert out["status"] == "error"
                assert out["alert_triggered"] is False
                assert mock_alert.await_count == 0
                db.refresh(w_db)
                assert w_db.lowest_price is None  # Never poisoned by single-adult fallback!

                # Seed baseline/lowest in CNY, then PATCH currency -> USD: baselines MUST reset!
                w_db.baseline_price = 5000.0
                w_db.lowest_price = 4500.0
                w_db.last_price = 4600.0
                w_db.extra_params = {**(w_db.extra_params or {}), "last_alerted_price": 4500.0}
                db.commit()

        patch_resp = upgrade_client.patch(f"/api/watches/{wid}", json={"currency": "USD"})
        assert patch_resp.status_code == 200
        patched = patch_resp.json()
        assert patched["currency"] == "USD"
        assert patched["baseline_price"] is None
        assert patched["lowest_price"] is None
        assert patched["last_price"] is None
        assert "last_alerted_price" not in (patched.get("extra_params") or {})
    finally:
        upgrade_client.delete(f"/api/trips/{tid}")


def test_cloud_vm_round4_all_14_fixes(upgrade_client: TestClient, tmp_path: Path):
    import builtins
    from app.models import ReceiptPhoto
    from app.providers.base import BrowserUnavailableError, VerificationRequiredError
    from app.providers.google_hotels import GoogleHotelsProvider
    from app.services.notifier import validate_apprise_url
    from app.services.scheduler import build_host_verification_request
    from app.services.snapshot_link import _extract_sync_json
    import cli as cli_mod

    # C1: Multi-OTA hotel watch in zero-Chromium Cloud VM preserves L1 Booking quote instead of crashing!
    w_multi = PriceWatch(
        id=9101,
        trip_id=1,
        name="多平台云VM酒店",
        category="hotel",
        provider="google_hotels",
        check_in="2027-07-10",
        check_out="2027-07-12",
        currency="CNY",
        extra_params={
            "sources": [
                {"platform": "Booking", "url": "https://www.booking.com/hotel/jp/demo.html"},
                {"platform": "Agoda", "url": "https://www.agoda.com/demo/hotel/tokyo-jp.html"},
            ]
        },
    )
    booking_l1 = ProviderResult(
        price=2180.0,
        currency="CNY",
        source_platform="Booking",
        platform_code="booking",
        source_url="https://www.booking.com/hotel/jp/demo.html",
        note="含税总价",
    )

    async def _fake_http(self, key, dated_url, plat_name, plat_code, watch):
        if "booking.com" in dated_url:
            return booking_l1, None, None
        return None, None, None

    with (
        patch.object(GoogleHotelsProvider, "_try_fetch_ota_via_http", new=_fake_http),
        patch(
            "app.providers.google_hotels.render_urls_in_persistent_browser",
            new=AsyncMock(side_effect=BrowserUnavailableError("no chromium")),
        ),
    ):
        res_l1 = asyncio.run(GoogleHotelsProvider().fetch_price(w_multi))
        assert res_l1.price == 2180.0
        assert res_l1.source_platform == "Booking"
        pq = res_l1.raw_meta["platform_quotes"]
        assert any(q["platform"] == "Agoda" and q["status"] == "verification_required" for q in pq)

    # C1b: Browser-only OTA (Ctrip) in zero-Chromium VM raises VerificationRequiredError cleanly
    w_ctrip = PriceWatch(
        id=9102,
        trip_id=1,
        name="携程单平台",
        category="hotel",
        provider="google_hotels",
        check_in="2027-07-10",
        check_out="2027-07-12",
        currency="CNY",
        target_url="https://hotels.ctrip.com/hotels/12345.html",
    )
    with patch(
        "app.providers.google_hotels.render_urls_in_persistent_browser",
        new=AsyncMock(side_effect=BrowserUnavailableError("no chromium")),
    ):
        with pytest.raises(VerificationRequiredError):
            asyncio.run(GoogleHotelsProvider().fetch_price(w_ctrip))

    # C2: Flight `verification_brief` returns populated pre-dated URLs (NOT empty [])
    w_flt = PriceWatch(
        id=9103,
        trip_id=1,
        name="机票L3测试",
        category="flight",
        provider="google_flights",
        city_or_route="PVG -> NRT",
        check_in="2027-07-10",
        check_out="2027-07-15",
        currency="CNY",
        extra_params={"platforms": ["trip", "google_flights"], "adults": 2},
    )
    brief = build_host_verification_request(w_flt)
    assert len(brief["urls"]) == 2
    assert any("trip.com/flights" in u["url"] for u in brief["urls"])
    assert any("google.com/travel/flights" in u["url"] for u in brief["urls"])

    # C3a: Domestic China flights (`ctrip`+`trip`) without Chromium raise VerificationRequiredError -> L3
    w_dom = PriceWatch(
        id=9104,
        trip_id=1,
        name="国内航线",
        category="flight",
        provider="google_flights",
        city_or_route="SHA -> PEK",
        check_in="2027-07-10",
        currency="CNY",
        extra_params={"platforms": ["ctrip", "trip"]},
    )
    with patch(
        "app.providers.google_flights.render_urls_in_persistent_browser",
        new=AsyncMock(side_effect=BrowserUnavailableError("no chromium")),
    ):
        with pytest.raises(VerificationRequiredError):
            asyncio.run(GoogleFlightsProvider().fetch_price(w_dom))

    # C3b: SPA `web_availability` without Chromium raises VerificationRequiredError -> L3
    spa_resp = MagicMock(status_code=200, url="https://example.com/res", text="<html><body><div id='app'></div></body></html>")
    w_avail_spa = PriceWatch(
        id=9105,
        trip_id=1,
        name="米其林放位",
        category="dining",
        watch_mode="availability",
        provider="web_availability",
        target_url="https://example.com/res",
        watch_keyword="Sold Out",
        trigger_when="disappears",
    )
    with (
        patch("app.providers.web_availability.safe_http_get", new=AsyncMock(return_value=spa_resp)),
        patch(
            "app.providers.web_availability.render_html_with_playwright",
            new=AsyncMock(side_effect=BrowserUnavailableError("no chromium")),
        ),
    ):
        with pytest.raises(VerificationRequiredError):
            asyncio.run(WebAvailabilityProvider().fetch_price(w_avail_spa))

    # M4: Google Hotels HTTP rejects strict breakfast/room_keyword BEFORE probing network
    w_strict_gh = PriceWatch(
        id=9106,
        trip_id=1,
        name="Strict Hotel",
        city_or_route="Osaka",
        category="hotel",
        provider="google_hotels",
        check_in="2027-07-10",
        check_out="2027-07-12",
        extra_params={"breakfast": True},
    )
    with patch("app.providers.google_hotels.probe_google_reachable", new=AsyncMock()) as mock_probe:
        with pytest.raises(ValueError, match="含早"):
            asyncio.run(GoogleHotelsProvider()._fetch_via_google_hotels_http(w_strict_gh))
        assert mock_probe.await_count == 0

    # M1: `_extract_sync_json` handles `{City}` preamble AND ``` inside content_md
    msg_preamble = '这是我在 {目的地} 改的:\n{"schema":"minitrip_sync_v1","trip_id":1,"day_edits":[],"new_expenses":[]}'
    assert _extract_sync_json(msg_preamble)["schema"] == "minitrip_sync_v1"
    msg_fence = '请同步：\n```json\n{"schema":"minitrip_sync_v1","trip_id":1,"day_edits":[{"day_number":1,"content_md":"tip }``` end"}],"new_expenses":[]}\n```'
    assert _extract_sync_json(msg_fence)["day_edits"][0]["content_md"] == "tip }``` end"

    # H5: Non-native Apprise URL fails fast with actionable message when `apprise` is missing
    real_import = builtins.__import__

    def _block_apprise(name, *a, **kw):
        if name == "apprise":
            raise ImportError("No module named 'apprise'")
        return real_import(name, *a, **kw)

    with patch.object(builtins, "__import__", side_effect=_block_apprise):
        with pytest.raises(ValueError, match="notify-extra"):
            validate_apprise_url("mailto://user:pass@gmail.com")

    # End-to-end DB + MCP + REST checks (C3c availability writeback, C4 snapshot/ics files, H1, H4, H6, M2, M3)
    t_resp = upgrade_client.post(
        "/api/trips",
        json={"title": "CloudVM 回归行程", "destination": "Osaka", "start_date": "2027-09-01", "base_currency": "CNY"},
    )
    tid = t_resp.json()["id"]
    upgrade_client.post(f"/api/trips/{tid}/days", json={"day_number": 1, "title": "Day 1", "content_md": "- [ ] Check-in"})
    try:
        srv_c, _ = mcp_server.build_mcp_server(profile="compact")

        # C4: `trip(action="export_snapshot")` & `trip(action="export_ics")` write files & omit workspace structured_content
        snap_res = asyncio.run(srv_c.call_tool("trip", {"action": "export_snapshot", "trip_id": tid}))
        assert snap_res.structured_content is None
        snap_obj = json.loads(snap_res.content[0].text)
        assert snap_obj["offline_url_omitted"] is True
        snap_file = Path(snap_obj["snapshot_file_path"])
        assert snap_file.is_file() and snap_file.name.endswith(".minitrip.json")
        snap_file.unlink(missing_ok=True)

        ics_res = asyncio.run(srv_c.call_tool("trip", {"action": "export_ics", "trip_id": tid}))
        assert ics_res.structured_content is None
        ics_obj = json.loads(ics_res.content[0].text)
        ics_file = Path(ics_obj["ics_path"])
        assert ics_file.is_file() and ics_file.read_text(encoding="utf-8").startswith("BEGIN:VCALENDAR")
        ics_file.unlink(missing_ok=True)

        # C3c + H6: `add_availability` persists `active_until`, and `record_verified_quote` writes back `is_available` without `price`!
        av_res = asyncio.run(
            srv_c.call_tool(
                "watch",
                {
                    "action": "add_availability",
                    "trip_id": tid,
                    "data": {
                        "name": "放位L3回写测试",
                        "target_url": "https://example.com/slots",
                        "active_until": "2027-08-31",
                    },
                },
            )
        )
        av_id = json.loads(av_res.content[0].text)["id"]
        with SessionLocal() as db:
            w_av = db.get(PriceWatch, av_id)
            assert w_av is not None
            assert (w_av.extra_params or {}).get("active_until") == "2027-08-31"
            w_av.status = "paused_verification"
            w_av.is_active = False
            db.commit()

        with patch("app.services.scheduler.dispatch_alert_async", new=AsyncMock()) as mock_av_alert:
            wb_res = asyncio.run(
                srv_c.call_tool(
                    "watch",
                    {
                        "action": "record_verified_quote",
                        "watch_id": av_id,
                        "data": {
                            "is_available": True,
                            "state_text": "18:00 放出了 2 位",
                            "url": "https://example.com/slots",
                            "notify": True,
                        },
                    },
                )
            )
            wb_obj = json.loads(wb_res.content[0].text)
            assert wb_obj["status"] == "ok"
            assert wb_obj["is_available"] is True
            assert wb_obj["alert_triggered"] is True
            assert mock_av_alert.await_count == 1

        # H6: `interval_minutes=5` rejected (`ge=15`) and `bricks(action="update", data={...})` works!
        bad_iv = asyncio.run(
            srv_c.call_tool(
                "watch",
                {"action": "add_price", "trip_id": tid, "data": {"name": "TooFast", "interval_minutes": 5}},
            )
        )
        assert "参数校验失败" in bad_iv.content[0].text
        brk_res = asyncio.run(srv_c.call_tool("bricks", {"action": "update", "data": {"app": {"name": "MiniTrip"}}}))
        assert "MiniTrip" in brk_res.content[0].text

        # H1 + M2 + H4: `ledger(action="get_receipt")` works WITHOUT `trip_id` & omits workspace snapshot; `convert_receipt` is idempotent & supports `split_shares`
        up = upgrade_client.post(
            f"/api/trips/{tid}/receipts",
            files={"file": ("r4.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIFfake", "image/jpeg")},
            data={"day_number": "1", "uploaded_by": "我", "note": "午餐"},
        )
        assert up.status_code == 201
        rid = up.json()["id"]

        gr_res = asyncio.run(srv_c.call_tool("ledger", {"action": "get_receipt", "data": {"receipt_id": rid}}))
        assert gr_res.structured_content is None
        assert any(getattr(c, "type", None) == "image" for c in gr_res.content)

        conv1 = json.loads(
            asyncio.run(
                srv_c.call_tool(
                    "ledger",
                    {
                        "action": "convert_receipt",
                        "trip_id": tid,
                        "data": {
                            "receipt_id": rid,
                            "title": "拉面",
                            "amount": 300,
                            "currency": "CNY",
                            "split_between": ["我", "Alex"],
                            "split_shares": {"我": 200, "Alex": 100},
                            "is_booked": True,
                        },
                    },
                )
            ).content[0].text
        )
        conv2 = json.loads(
            asyncio.run(
                srv_c.call_tool(
                    "ledger",
                    {
                        "action": "convert_receipt",
                        "trip_id": tid,
                        "data": {"receipt_id": rid, "title": "拉面", "amount": 300, "currency": "CNY"},
                    },
                )
            ).content[0].text
        )
        assert conv1["expense_id"] == conv2["expense_id"]  # Idempotent! No duplicate expense!

        # H4b: REST `POST /expenses` deduplicates by `client_sync_id`
        e1 = upgrade_client.post(
            f"/api/trips/{tid}/expenses",
            json={"title": "地铁卡", "amount": 50, "currency": "CNY", "client_sync_id": "exp_retry_99"},
        )
        e2 = upgrade_client.post(
            f"/api/trips/{tid}/expenses",
            json={"title": "地铁卡", "amount": 50, "currency": "CNY", "client_sync_id": "exp_retry_99"},
        )
        assert e1.status_code == 201 and e2.status_code == 201
        assert e1.json()["id"] == e2.json()["id"]

        # M3: `GET /api/receipts/{id}/image` blocks path traversal
        with SessionLocal() as db:
            bad_rec = ReceiptPhoto(
                trip_id=tid,
                file_name="../minitrip.db",
                original_filename="evil.jpg",
                mime_type="image/jpeg",
                uploaded_by="我",
                status="pending",
            )
            db.add(bad_rec)
            db.commit()
            bad_rid = bad_rec.id
        trav_resp = upgrade_client.get(f"/api/receipts/{bad_rid}/image")
        assert trav_resp.status_code == 400

        # H6: CLI new subcommands execute cleanly
        snap_out = tmp_path / "cli_snap.minitrip.json"
        assert cli_mod.main(["trip", "export-snapshot", str(tid), "--out", str(snap_out)]) == 0
        assert snap_out.is_file()
        assert cli_mod.main(["ledger", "get-receipt", str(tid), str(rid)]) == 0
    finally:
        upgrade_client.delete(f"/api/trips/{tid}")


def test_english_first_default_and_agent_chinese_switch(upgrade_client: TestClient, tmp_path: Path):
    import base64
    import zlib
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from app.models import Trip
    from app.services.bricks import (
        DEFAULT_BRICKS_CONFIG,
        is_zh_language,
        load_bricks_config,
        save_bricks_config,
    )
    from app.services.calendar_ics import export_trip_to_ics
    from app.services.snapshot_link import build_offline_pwa_link

    orig_bricks = load_bricks_config()
    en_tid: int | None = None
    zh_tid: int | None = None
    try:
        # 1. Verify English-first defaults (bricks + SKILL.md)
        save_bricks_config(DEFAULT_BRICKS_CONFIG)
        cfg = load_bricks_config()
        assert cfg["app"]["language"] == "en"
        assert cfg["app"]["default_currency"] == "USD"
        assert cfg["bricks"]["itinerary"]["label"] == "Itinerary"
        assert is_zh_language(cfg) is False

        skill_text = (Path(__file__).resolve().parents[2] / "SKILL.md").read_text(encoding="utf-8")
        assert "English-first" in skill_text
        assert '"language": "zh"' in skill_text

        # 2. Default trip creation uses English currency/members/day title
        en_resp = upgrade_client.post(
            "/api/trips",
            json={"title": "Lisbon Weekend", "destination": "Lisbon", "start_date": "2027-09-10"},
        )
        assert en_resp.status_code == 201
        en_trip = en_resp.json()
        en_tid = en_trip["id"]
        assert en_trip["base_currency"] == "USD"
        assert en_trip["members"] == ["Me"]
        assert en_trip["days"][0]["title"] == "Day 1 · Departure & Arrival"

        # 3. English offline pocket HTML + compact #s= omits default English bricks + English .ics
        en_link = build_offline_pwa_link(en_tid, emit_html_card=True)
        en_html_path = Path(en_link["html_card_path"])
        en_html = en_html_path.read_text(encoding="utf-8")
        assert "<html lang='en'>" in en_html
        assert "Offline Pocket Card" in en_html
        en_html_path.unlink(missing_ok=True)

        en_token = en_link["offline_url"].split("#s=v1.", 1)[1]
        en_pad = "=" * ((4 - len(en_token) % 4) % 4)
        en_snap = json.loads(zlib.decompress(base64.urlsafe_b64decode(en_token + en_pad), -15))
        assert "bricks" not in en_snap  # Default English bricks omitted for compactness

        with SessionLocal() as db:
            trip_en_orm = db.scalar(
                select(Trip)
                .where(Trip.id == en_tid)
                .options(selectinload(Trip.days), selectinload(Trip.price_watches))
            )
            assert trip_en_orm is not None
            en_ics = export_trip_to_ics(trip_en_orm)
        assert "PRODID:-//MiniTrip//Personal Agent Travel Companion//EN" in en_ics

        # 4. Agent switches language to Chinese via MCP `bricks(action="update", ...)`
        srv_c, _ = mcp_server.build_mcp_server(profile="compact")
        upd = json.loads(
            asyncio.run(
                srv_c.call_tool(
                    "bricks",
                    {
                        "action": "update",
                        "data": {
                            "app": {"language": "zh", "default_currency": "CNY"},
                            "bricks": {
                                "itinerary": {"label": "行程"},
                                "map": {"label": "地图"},
                                "monitor": {"label": "监控"},
                                "ledger": {"label": "账本"},
                            },
                        },
                    },
                )
            ).content[0].text
        )
        assert upd["app"]["language"] == "zh"
        assert is_zh_language() is True

        # 5. Chinese trip defaults + snapshot MUST preserve `bricks.app.language == "zh"` + Chinese HTML & .ics
        zh_resp = upgrade_client.post(
            "/api/trips",
            json={"title": "京都秋日慢游", "destination": "京都", "start_date": "2027-11-10"},
        )
        assert zh_resp.status_code == 201
        zh_trip = zh_resp.json()
        zh_tid = zh_trip["id"]
        assert zh_trip["base_currency"] == "CNY"
        assert zh_trip["members"] == ["我"]
        assert zh_trip["days"][0]["title"] == "Day 1｜出发与抵达"

        zh_link = build_offline_pwa_link(zh_tid, emit_html_card=True)
        zh_html_path = Path(zh_link["html_card_path"])
        zh_html = zh_html_path.read_text(encoding="utf-8")
        assert "<html lang='zh-CN'>" in zh_html
        assert "离线口袋卡" in zh_html
        zh_html_path.unlink(missing_ok=True)

        zh_token = zh_link["offline_url"].split("#s=v1.", 1)[1]
        zh_pad = "=" * ((4 - len(zh_token) % 4) % 4)
        zh_snap = json.loads(zlib.decompress(base64.urlsafe_b64decode(zh_token + zh_pad), -15))
        assert zh_snap.get("bricks", {}).get("app", {}).get("language") == "zh"
        assert zh_snap["bricks"]["bricks"]["itinerary"]["label"] == "行程"

        with SessionLocal() as db:
            trip_zh_orm = db.scalar(
                select(Trip)
                .where(Trip.id == zh_tid)
                .options(selectinload(Trip.days), selectinload(Trip.price_watches))
            )
            assert trip_zh_orm is not None
            zh_ics = export_trip_to_ics(trip_zh_orm)
        assert "PRODID:-//MiniTrip//Personal Agent Travel Companion//ZH" in zh_ics
    finally:
        save_bricks_config(orig_bricks)
        if en_tid is not None:
            upgrade_client.delete(f"/api/trips/{en_tid}")
        if zh_tid is not None:
            upgrade_client.delete(f"/api/trips/{zh_tid}")

