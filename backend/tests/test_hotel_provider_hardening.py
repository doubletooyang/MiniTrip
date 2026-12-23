"""Regression tests for the google_hotels.py scraper hardening (pure-function level, no network / DB)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.models import PriceWatch
from app.providers.base import NoMatchingInventoryError
from app.providers.google_hotels import (
    GoogleHotelsProvider,
    _detect_currency_from_price_text,
    _extract_embedded_json_blobs,
    _extract_offer_from_json_node,
    _min_plausible_price,
    _parse_agoda_room_page,
    _parse_google_hotels_http_html,
    _parse_trip_hotel_json,
    _parse_trip_hotel_page,
    _prewarm_fx_rates,
    _select_best_hotel_offer,
    _serpapi_property_matches_watch,
)

TRIP_URL = "https://www.trip.com/hotels/detail/?hotelId=1"
GH_URL = "https://www.google.com/travel/hotels"


def _watch(currency: str = "CNY", nights_out: str = "2027-05-04", **extra) -> PriceWatch:
    return PriceWatch(
        name="Park Hyatt Tokyo",
        city_or_route="Tokyo",
        category="hotel",
        provider="google_hotels",
        check_in="2027-05-01",
        check_out=nights_out,  # default: 3 nights
        currency=currency,
        extra_params=dict(extra),
    )


def _gh_html(*rows: str) -> str:
    return (
        '<script>AF_initDataCallback({key:"ds:1", data:[' + ",".join(rows) + "], sideChannel:{}});</script>"
    )


# 1. Currency detection order -------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "default", "expected"),
    [
        ("800港元", "CNY", "HKD"),
        ("港币 800", "CNY", "HKD"),
        ("HK$ 800", "CNY", "HKD"),
        ("120美元", "CNY", "USD"),
        ("新台币 3,000", "CNY", "TWD"),
        ("台币3000元", "CNY", "TWD"),
        ("200澳元", "CNY", "AUD"),
        ("180加元", "CNY", "CAD"),
        ("220新加坡元", "CNY", "SGD"),
        ("220新元", "CNY", "SGD"),
        ("300纽元", "CNY", "NZD"),
        ("15,000日元", "CNY", "JPY"),
        ("150,000韩元", "CNY", "KRW"),
        ("1,200元", "USD", "CNY"),
        ("人民币 1200", "USD", "CNY"),
        # Bare `$` follows the watch currency when it is a dollar currency, else USD
        ("$ 120", "HKD", "HKD"),
        ("$120", "SGD", "SGD"),
        ("$120", "CNY", "USD"),
        ("$120", "EUR", "USD"),
        ("US$ 120", "HKD", "USD"),
        # Pre-existing expectations stay intact
        ("¥ 2,455 per night (tax included)", "CNY", "CNY"),
        ("AU$ 200 total", "CNY", "AUD"),
        ("CA$ 350 for 2 nights", "CNY", "CAD"),
        ("US$ 180 total", "CNY", "USD"),
        ("S$ 220 total", "CNY", "SGD"),
    ],
)
def test_currency_detection_specific_names_before_generic_yuan(text: str, default: str, expected: str):
    assert _detect_currency_from_price_text(text, default) == expected


# 2. Currency-aware price floors ------------------------------------------------------------------
def test_min_plausible_price_is_currency_aware():
    assert _min_plausible_price("USD") == 15
    assert _min_plausible_price("eur") == 15
    assert _min_plausible_price("CNY") == 50
    assert _min_plausible_price("JPY") == 1500
    assert _min_plausible_price("VND") == 150000
    assert _min_plausible_price("XXX") == 10
    assert _min_plausible_price(None) == 10


def test_trip_page_keeps_genuine_usd_total_below_100():
    w = _watch("USD", nights_out="2027-05-02")
    text = "Deluxe King Room\nFree cancellation\nTotal price: USD 85\n1 room × 1 night incl. taxes & fees"
    res = _parse_trip_hotel_page(text, w, TRIP_URL, "Playwright")
    assert res is not None and res.price == 85.0 and res.currency == "USD"


def test_agoda_page_keeps_genuine_usd_nightly_below_50():
    w = _watch("USD", nights_out="2027-05-03")  # 2 nights
    text = "\n".join(["选择房型", "Deluxe King Room", "选项 1", "US$", "45", "含税单价"])
    res = _parse_agoda_room_page("", text, w, "https://www.agoda.com/x.html", "Playwright")
    assert res is not None and res.price == 90.0 and res.currency == "USD"


def test_json_floor_keeps_low_eur_total_but_drops_noise():
    kept = _extract_offer_from_json_node(
        {"roomName": "Budget Double", "totalPriceWithTax": 25, "currency": "EUR"}, default_curr="EUR", nights=1
    )
    assert kept is not None and kept["total_price"] == 25.0
    noise = _extract_offer_from_json_node(
        {"roomName": "Budget Double", "totalPriceWithTax": 5, "currency": "USD"}, default_curr="USD", nights=1
    )
    assert noise is None
    cny_noise = _extract_offer_from_json_node(
        {"roomName": "大床房", "totalPriceWithTax": 40, "currency": "CNY"}, default_curr="CNY", nights=1
    )
    assert cny_noise is None


# 3. `refundable` is not free cancellation ------------------------------------------------------------
def test_refundable_true_is_not_free_cancellation():
    base = {"roomName": "Deluxe Twin", "totalPriceWithTax": 1500, "currency": "CNY"}
    assert _extract_offer_from_json_node({**base, "refundable": True}, default_curr="CNY", nights=1)["free_cancellation"] is False
    assert _extract_offer_from_json_node({**base, "refundable": False}, default_curr="CNY", nights=1)["free_cancellation"] is False
    assert _extract_offer_from_json_node({**base, "isFreeCancellation": True}, default_curr="CNY", nights=1)["free_cancellation"] is True
    assert (
        _extract_offer_from_json_node({**base, "refundable": True, "cancelPolicy": "Free cancellation before May 1"}, default_curr="CNY", nights=1)[
            "free_cancellation"
        ]
        is True
    )

    w = _watch(free_cancellation=True)
    with pytest.raises(NoMatchingInventoryError):
        _parse_trip_hotel_json([{"roomInfoList": [{**base, "refundable": True}]}], "", w, TRIP_URL, "HTTP")


# 4. Evidence-based tax / per-night semantics -------------------------------------------------------
def test_json_total_without_tax_evidence_is_flagged_unverified():
    w = _watch()
    res = _parse_trip_hotel_json([{"roomInfoList": [{"roomName": "Superior Twin", "totalPrice": 4150, "currency": "CNY"}]}], "", w, TRIP_URL, "HTTP")
    assert res is not None and res.price == 4150.0
    assert res.raw_meta["unverified_filters"] == ["含税口径"]
    assert "⚠️未核验:含税口径" in res.note


@pytest.mark.parametrize(
    "room",
    [
        {"roomName": "Superior Twin", "totalPriceWithTax": 4150},
        {"roomName": "Superior Twin", "totalPrice": 4150, "priceDesc": "含税总价"},
        {"roomName": "Superior Twin", "totalPrice": 4150, "taxIncluded": True},
        {"roomName": "Superior Twin", "totalPrice": 4000, "tax": 150},
    ],
)
def test_json_total_with_tax_evidence_is_verified(room):
    res = _parse_trip_hotel_json([{"roomInfoList": [room]}], "", _watch(), TRIP_URL, "HTTP")
    assert res is not None and res.price == 4150.0
    assert "unverified_filters" not in res.raw_meta
    assert "未核验" not in res.note


def test_json_explicit_pre_tax_text_without_tax_figure_is_rejected():
    node = {"roomName": "Superior Twin", "totalPrice": 4000, "priceDesc": "不含税"}
    assert _extract_offer_from_json_node(node, default_curr="CNY", nights=3) is None


def test_json_per_night_multiplication_requires_signal():
    # Explicit per-night key -> multiplied, nights verified
    off = _extract_offer_from_json_node({"roomName": "K", "avgPrice": 300, "taxIncluded": True}, default_curr="CNY", nights=3)
    assert off["total_price"] == 900.0 and off["nights_unverified"] is False and off["tax_unverified"] is False
    # Ambiguous key + per-night unit text -> multiplied, verified
    off = _extract_offer_from_json_node({"roomName": "K", "displayPrice": 300, "unit": "每晚", "taxIncluded": True}, default_curr="CNY", nights=3)
    assert off["total_price"] == 900.0 and off["nights_unverified"] is False
    # Ambiguous key + total signal -> NOT multiplied
    off = _extract_offer_from_json_node({"roomName": "K", "price": 900, "priceType": "total", "taxIncluded": True}, default_curr="CNY", nights=3)
    assert off["total_price"] == 900.0 and off["nights_unverified"] is False
    off = _extract_offer_from_json_node({"roomName": "K", "displayPrice": 900, "priceDesc": "3晚总价 含税"}, default_curr="CNY", nights=3)
    assert off["total_price"] == 900.0 and off["tax_unverified"] is False
    # Ambiguous key, no signal -> historical per-night assumption kept but flagged
    off = _extract_offer_from_json_node({"roomName": "K", "price": 300}, default_curr="CNY", nights=3)
    assert off["total_price"] == 900.0 and off["nights_unverified"] is True and off["tax_unverified"] is True
    # Single night: ambiguity is irrelevant
    off = _extract_offer_from_json_node({"roomName": "K", "price": 300}, default_curr="CNY", nights=1)
    assert off["nights_unverified"] is False


def test_ambiguous_nights_marker_propagates_to_result():
    res = _parse_trip_hotel_json([{"roomInfoList": [{"roomName": "K", "displayPrice": 300}]}], "", _watch(), TRIP_URL, "HTTP")
    assert res is not None and res.price == 900.0
    assert res.raw_meta["unverified_filters"] == ["含税口径", "晚数口径"]
    assert "⚠️未核验:含税口径/晚数口径" in res.note


# 5. SerpApi properties fallback must not return another hotel's price ----------------------------------
def test_serpapi_property_name_match():
    w = _watch()
    assert _serpapi_property_matches_watch(w, "Park Hyatt Tokyo") is True
    assert _serpapi_property_matches_watch(w, "パーク ハイアット 東京") is False  # unverifiable -> reject
    assert _serpapi_property_matches_watch(w, "Hyatt Regency Tokyo") is False
    assert _serpapi_property_matches_watch(w, "Shinjuku Washington Hotel") is False
    cn = PriceWatch(name="上海外滩茂悦大酒店", city_or_route="上海", category="hotel", provider="google_hotels", extra_params={})
    assert _serpapi_property_matches_watch(cn, "上海外滩茂悦大酒店") is True
    assert _serpapi_property_matches_watch(cn, "上海浦东香格里拉大酒店") is False


def _run_serpapi(watch: PriceWatch, data: dict):
    class _FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, _url, params=None):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

    with (
        patch("app.providers.google_hotels.httpx.AsyncClient", _FakeClient),
        patch("app.providers.google_hotels.resolve_proxy_url", return_value=None),
    ):
        return asyncio.run(GoogleHotelsProvider()._fetch_via_serpapi(watch))


def test_serpapi_properties_fallback_skips_non_matching_hotels():
    w = _watch()
    data = {
        "properties": [
            {"name": "Hyatt Regency Tokyo", "total_rate": {"extracted_lowest": 1800}, "link": "https://www.hyatt.com/regency"},
            {"name": "Park Hyatt Tokyo", "total_rate": {"extracted_lowest": 5200}, "link": "https://www.hyatt.com/park"},
        ]
    }
    res = _run_serpapi(w, data)
    assert res.price == 5200.0 and res.source_url == "https://www.hyatt.com/park"


def test_serpapi_properties_fallback_raises_when_no_property_matches():
    w = _watch()
    data = {"properties": [{"name": "Hyatt Regency Tokyo", "total_rate": {"extracted_lowest": 1800}}]}
    with pytest.raises(NoMatchingInventoryError, match="不符"):
        _run_serpapi(w, data)


# 6. Google HTML: cheapest offer per OTA, never a crossed-out original ------------------------------------
def test_google_html_keeps_cheapest_offer_per_ota():
    html = _gh_html(
        '["Booking.com", "https://www.booking.com/hotel/jp/a.html", "total incl. taxes", "CNY 3,280"]',
        '["Booking.com", "https://www.booking.com/hotel/jp/a.html?room=2", "total incl. taxes", "CNY 2,900"]',
        '["Agoda", "https://www.agoda.com/a.html", "total incl. taxes", "CNY 3,100"]',
    )
    res = _parse_google_hotels_http_html(html, _watch(), GH_URL)
    assert res is not None and res.price == 2900.0 and res.source_platform == "Booking"
    booking_quotes = [q for q in res.raw_meta["platform_quotes"] if q["platform"] == "Booking"]
    assert len(booking_quotes) == 1 and booking_quotes[0]["price"] == 2900.0


def test_google_html_ignores_crossed_out_original_price():
    html = _gh_html('["Agoda", "https://www.agoda.com/a.html", "total incl. taxes", "Was CNY 4,000", "CNY 3,100"]')
    res = _parse_google_hotels_http_html(html, _watch(), GH_URL)
    assert res is not None and res.price == 3100.0


# 7. Silent excepts now log ------------------------------------------------------------------------------
def test_broken_embedded_json_is_logged_not_silenced(caplog):
    html = '<script id="__NEXT_DATA__">{not json</script><script>window.__INITIAL_STATE__ = {"a": </script>'
    with caplog.at_level(logging.DEBUG, logger="app.providers.google_hotels"):
        assert _extract_embedded_json_blobs(html) == []
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "__NEXT_DATA__" in msgs and "window.__INITIAL_STATE__" in msgs


# 8. Mixed-currency pools drop unconvertible quotes instead of failing the whole watch --------------------
def _offer(price: float, curr: str, name: str) -> dict:
    return {"room_name": name, "base_price": price, "tax_added": 0.0, "total_price": price, "currency": curr,
            "has_breakfast": False, "free_cancellation": False}


def test_select_best_offer_mixed_currency_without_fx_drops_quote():
    w = _watch()
    offers = [_offer(1000, "CNY", "CNY room"), _offer(100, "USD", "USD room")]
    kwargs = dict(platform="Booking", platform_code="booking", all_offers=offers, matched_offers=[],
                  watch=w, dated_url="https://www.booking.com/x", source_tag="T")
    with patch("app.providers.google_hotels.get_live_rate", return_value=(None, "", "unavailable")):
        res = _select_best_hotel_offer(**kwargs)
    assert res.price == 1000.0 and res.currency == "CNY"
    with patch("app.providers.google_hotels.get_live_rate", return_value=(7.0, "2027-05-01", "live")):
        res = _select_best_hotel_offer(**kwargs)
    assert res.price == 100.0 and res.currency == "USD"  # 700 CNY-equivalent wins


def test_google_html_mixed_currency_without_fx_drops_quote():
    html = _gh_html(
        '["Booking.com", "https://www.booking.com/hotel/jp/a.html", "CNY 3,280 total"]',
        '["Agoda", "https://www.agoda.com/a.html", "US$ 300 total"]',
    )
    with patch("app.providers.google_hotels.get_live_rate", return_value=(None, "", "unavailable")):
        res = _parse_google_hotels_http_html(html, _watch(), GH_URL)
    assert res is not None and res.price == 3280.0 and res.currency == "CNY"
    assert [q["platform"] for q in res.raw_meta["platform_quotes"]] == ["Booking"]


def test_prewarm_fx_rates_covers_all_currencies_and_swallows_errors():
    mock = AsyncMock(side_effect=[RuntimeError("down"), (1.0, "", "live")])
    with patch("app.providers.google_hotels.get_live_rate_async", new=mock):
        asyncio.run(_prewarm_fx_rates("CNY", {"USD", "EUR", "CNY"}))
    assert sorted(c.args[0] for c in mock.call_args_list) == ["EUR", "USD"]
