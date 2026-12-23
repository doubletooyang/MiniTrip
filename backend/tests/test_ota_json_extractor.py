"""Regression tests for the passive OTA XHR/JSON extractor (evidence-only invariants)."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.models import PriceWatch
from app.services.ota_json_extractor import (
    _count_stops,
    _normalize_flight_no,
    _num,
    extract_quotes_from_ota_json,
)
from app.services.price_distiller import extract_target_keywords


def _watch(**kw) -> PriceWatch:
    w = PriceWatch()
    w.id = kw.get("id", 1)
    w.category = kw.get("category", "hotel")
    w.name = kw.get("name", "Hilton Tokyo")
    w.city_or_route = kw.get("city", "Tokyo")
    w.room_or_cabin = kw.get("room", "")
    w.currency = kw.get("currency", "CNY")
    w.check_in = kw.get("ci", "2027-01-10")
    w.check_out = kw.get("co", "2027-01-13")
    w.extra_params = kw.get("extra", {})
    w.last_price = kw.get("last_price")
    w.baseline_price = kw.get("baseline_price")
    w.last_platform_code = ""
    w.last_platform = ""
    w.last_platform_url = kw.get("last_platform_url", "")
    w.lowest_platform_url = ""
    w.target_url = kw.get("target_url", "")
    return w


# --- #2 amount parsing -------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("¥1,580", 1580.0),
        ("共2晚 ¥1,580", 1580.0),
        ("3 nights CNY 1200", 1200.0),
        ("1200 CNY 3 nights", 1200.0),
        ("1580元/晚", 1580.0),
        ("1.234,56", 1234.56),
        ("1,234.56", 1234.56),
        ("12.500", 12500.0),
        ("1580.00", 1580.0),
        ("12/20 ¥800", 800.0),
        ("-120", None),
        ("¥-120", None),
        ("2027-01-10", None),
        ("2 rooms 1580", None),
        ("", None),
    ],
)
def test_num_parses_one_complete_amount(raw, expected):
    assert _num(raw) == expected


def test_num_numeric_and_dict():
    assert _num(1580) == 1580.0
    assert _num(-5) is None
    assert _num(True) is None
    assert _num({"amount": "CNY 1,200"}) == 1200.0


# --- #1 currency inheritance -------------------------------------------------
def test_hotel_currency_inherited_from_parent_node():
    payload = {"currency": "USD", "rooms": [{"roomName": "Deluxe King Room", "totalPriceWithTax": 450}]}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["best_quote"]["currency"] == "USD"
    assert res["best_quote"]["currency_source"] == "payload"


def test_hotel_currency_from_price_object():
    payload = {"rooms": [{"roomName": "Deluxe King Room", "totalPriceWithTax": {"amount": 380, "currency": "EUR"}}]}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["best_quote"]["currency"] == "EUR"


def test_flight_currency_inherited_from_parent_node():
    payload = {"currencyCode": "USD", "flights": [{"flightNo": "MU5101", "basePrice": 300, "tax": 60}]}
    res = extract_quotes_from_ota_json(payload, _watch(category="flight", name="MU5101", city="SHA-PEK", co=None))
    assert res["best_quote"]["currency"] == "USD"


def test_rmb_alias_normalized():
    payload = {"currency": "RMB", "rooms": [{"roomName": "Deluxe King Room", "totalPriceWithTax": 1450}]}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["best_quote"]["currency"] == "CNY"


# --- #3 hotel identity filter ------------------------------------------------
def test_list_page_payload_filters_other_hotels_by_name():
    payload = {
        "hotelList": [
            {"hotelName": "Hilton Tokyo", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 3600}]},
            {"hotelName": "Cheap Capsule Inn Tokyo", "rooms": [{"roomName": "Capsule Room", "totalPriceWithTax": 420}]},
        ]
    }
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["status"] == "ok"
    assert res["best_quote"]["price"] == 3600.0
    assert res["best_quote"]["hotel_name"] == "Hilton Tokyo"
    assert res["excluded_other_hotels"] == 1
    assert "Cheap Capsule Inn Tokyo" in res["other_hotels_sample"]


def test_list_page_prefers_best_name_match_over_sub_brand():
    payload = {
        "hotelList": [
            {"hotelName": "DoubleTree by Hilton Tokyo", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 2100}]},
            {"hotelName": "Hilton Tokyo", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 3600}]},
        ]
    }
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["best_quote"]["hotel_name"] == "Hilton Tokyo"


def test_list_page_filters_by_hotel_id_from_watch_url():
    payload = {
        "hotelList": [
            {"hotelId": 111, "hotelName": "Some Hotel A", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 900}]},
            {"hotelId": 10506934, "hotelName": "Some Hotel B", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 3100}]},
        ]
    }
    w = _watch(name="巴厘岛万丽酒店", city="Bali", target_url="https://www.trip.com/hotels/detail/?hotelId=10506934")
    res = extract_quotes_from_ota_json(payload, w)
    assert res["best_quote"]["price"] == 3100.0
    assert res["best_quote"]["hotel_match"] == "hotel_id"


def test_cjk_hotel_name_match():
    payload = {
        "hotelList": [
            {"hotelName": "东京柏悦酒店", "rooms": [{"roomName": "豪华大床房", "totalPriceWithTax": 5200}]},
            {"hotelName": "东京希尔顿酒店", "rooms": [{"roomName": "豪华大床房", "totalPriceWithTax": 3300}]},
        ]
    }
    res = extract_quotes_from_ota_json(payload, _watch(name="东京希尔顿酒店", city="东京"))
    assert res["best_quote"]["hotel_name"] == "东京希尔顿酒店"


def test_multi_hotel_unverifiable_names_excluded_but_single_hotel_kept():
    multi = {
        "hotelList": [
            {"hotelName": "Hotel Alpha", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 900}]},
            {"hotelName": "Hotel Beta", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 1900}]},
        ]
    }
    res = extract_quotes_from_ota_json(multi, _watch(name="巴厘岛万丽酒店", city="Bali"))
    assert res["status"] == "no_matching_offers"

    single = {"hotelName": "Renaissance Bali", "rooms": [{"roomName": "King Room", "totalPriceWithTax": 1900}]}
    res2 = extract_quotes_from_ota_json(single, _watch(name="巴厘岛万丽酒店", city="Bali"))
    assert res2["best_quote"]["price"] == 1900.0
    assert res2["best_quote"]["hotel_match"] == "unverified_single_hotel"


def test_hotel_level_name_not_used_as_room_name():
    payload = {"hotelId": 1, "name": "Hilton Tokyo", "price": 300}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["status"] == "no_matching_offers"


# --- #4 nights / full-stay / tax evidence ------------------------------------
def test_per_night_without_unit_flag_needs_confirmation():
    payload = {"roomName": "Deluxe Twin Room", "price": 980, "tax": 120}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["status"] == "needs_confirmation"
    assert res["best_quote"] is None
    cand = res["candidates"][0]
    assert cand["nights"] is None
    assert cand["is_full_stay_total"] is None
    assert "full_stay_total_unknown" in cand["needs_confirmation"]


def test_unknown_basis_resolved_by_consistent_history():
    payload = {"roomName": "Deluxe Twin Room", "basePrice": 2900, "taxAndFees": 400}
    res = extract_quotes_from_ota_json(payload, _watch(last_price=3400.0))
    assert res["status"] == "ok"
    assert res["best_quote"]["price_basis"] == "inferred_total_vs_history"
    assert res["best_quote"]["nights"] == 3


def test_suspected_per_night_vs_history_is_flagged_not_multiplied():
    payload = {"roomName": "Deluxe Twin Room", "basePrice": 1000, "taxAndFees": 130}
    res = extract_quotes_from_ota_json(payload, _watch(last_price=3400.0))
    assert res["status"] == "needs_confirmation"
    cand = res["candidates"][0]
    assert cand["price"] == 1130.0
    assert cand["price_basis"] == "suspected_per_night"
    assert cand["suggested_full_stay_total"] == 3390.0
    assert "suspected_per_night" in cand["needs_confirmation"]


def test_plain_total_without_tax_evidence_needs_confirmation():
    payload = {"roomName": "Deluxe King Room", "totalPrice": 3300}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["status"] == "needs_confirmation"
    cand = res["candidates"][0]
    assert cand["tax_included"] is None
    assert cand["is_full_stay_total"] is True
    assert "tax_unknown" in cand["needs_confirmation"]


def test_explicit_pre_tax_text_flags_tax_excluded():
    payload = {"roomName": "Deluxe King Room", "totalPrice": 3000, "priceDesc": "不含税"}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["candidates"][0]["tax_included"] is False
    assert "tax_excluded" in res["candidates"][0]["needs_confirmation"]


def test_json_nights_mismatch_flagged():
    payload = {"roomName": "Deluxe King Room", "totalPriceWithTax": 1200, "nights": 1}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert "nights_mismatch" in res["candidates"][0]["needs_confirmation"]


def test_booking_excluded_charges_added_to_total():
    payload = {"roomName": "Deluxe King Room", "totalPrice": 3000, "excludedCharges": 300}
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["best_quote"]["price"] == 3300.0
    assert res["best_quote"]["tax_included"] is True


def test_verified_offer_outranks_cheaper_unverified_offer():
    payload = {
        "rooms": [
            {"roomName": "Deluxe King Room", "totalPrice": 1100},
            {"roomName": "Deluxe Twin Room", "totalPriceWithTax": 3300},
        ]
    }
    res = extract_quotes_from_ota_json(payload, _watch())
    assert res["best_quote"]["price"] == 3300.0


# --- #5 flight passenger totals ----------------------------------------------
def test_flight_multi_adult_per_person_price_needs_confirmation():
    payload = {"flights": [{"flightNo": "MU5101", "basePrice": 750, "tax": 150, "currency": "CNY"}]}
    res = extract_quotes_from_ota_json(payload, _watch(category="flight", name="MU5101", extra={"adults": 2}, co=None))
    assert res["status"] == "needs_confirmation"
    cand = res["candidates"][0]
    assert cand["per_person_price"] == 900.0
    assert cand["price"] == 1800.0
    assert cand["is_full_stay_total"] is None
    assert "pax_total_unverified" in cand["needs_confirmation"]


def test_flight_grand_total_is_all_pax_total():
    payload = {"flights": [{"flightNo": "MU5101", "grandTotal": 1810, "tax": 150, "currency": "CNY"}]}
    res = extract_quotes_from_ota_json(payload, _watch(category="flight", name="MU5101", extra={"adults": 2}, co=None))
    assert res["status"] == "ok"
    assert res["best_quote"]["price"] == 1810.0
    assert res["best_quote"]["base_price"] is None


def test_flight_plain_price_without_tax_needs_confirmation():
    payload = {"flights": [{"flightNo": "MU5101", "price": 900, "currency": "CNY"}]}
    res = extract_quotes_from_ota_json(payload, _watch(category="flight", name="MU5101", co=None))
    assert res["status"] == "needs_confirmation"
    assert "tax_unknown" in res["candidates"][0]["needs_confirmation"]


# --- #6 letter-digit carrier codes -------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("3U8888", "3U8888"), ("3u 8888", "3U8888"), ("MU0592", "MU592"), ("mu592", "MU592"), ("G54321", "G54321")],
)
def test_normalize_flight_no(raw, expected):
    assert _normalize_flight_no(raw) == expected


def test_flight_letter_digit_code_filters_other_flights():
    payload = {
        "flights": [
            {"flightNo": "MU5101", "totalPrice": 700, "tax": 100, "currency": "CNY"},
            {"flightNo": "3U8888", "totalPrice": 900, "tax": 120, "currency": "CNY"},
        ]
    }
    res = extract_quotes_from_ota_json(payload, _watch(category="flight", name="川航 3U8888 成都-上海", city="CTU-SHA", co=None))
    assert res["matched_count"] == 1
    assert res["best_quote"]["flight_no"] == "3U8888"


def test_distiller_keywords_include_letter_digit_codes():
    kws = extract_target_keywords(name="川航3U8888 成都-上海")
    assert "3U8888" in kws


# --- #7 malformed stops ------------------------------------------------------
@pytest.mark.parametrize(("raw", "expected"), [(0, 0), ("1", 1), ([{"airport": "PVG"}], 1), ({"x": 1}, None), (None, None), (True, None)])
def test_count_stops(raw, expected):
    assert _count_stops(raw) == expected


def test_flight_stops_as_list_does_not_crash_and_is_filtered():
    payload = {
        "flights": [
            {"flightNo": "MU5101", "totalPrice": 1500, "tax": 200, "stops": [{"airport": "PVG"}]},
            {"flightNo": "MU5101", "totalPrice": 1700, "tax": 200, "stops": "abc"},
        ]
    }
    res = extract_quotes_from_ota_json(payload, _watch(category="flight", name="MU5101", extra={"max_stops": 0}, co=None))
    # list-of-1 stop is filtered by max_stops=0; junk stops value is unknown -> not filtered
    assert [c["price"] for c in res["candidates"]] == [1700.0]


def test_mcp_wrapper_never_raises_on_unexpected_errors(monkeypatch):
    import mcp_server
    from app.services import ota_json_extractor

    class _FakeDb:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, _model, _wid):
            return _watch()

    def _boom(*_a, **_kw):
        raise TypeError("unexpected payload shape")

    monkeypatch.setattr(mcp_server, "init_db", lambda: None)
    monkeypatch.setattr(mcp_server, "SessionLocal", lambda: _FakeDb())
    monkeypatch.setattr(ota_json_extractor, "extract_quotes_from_ota_json", _boom)
    out = json.loads(asyncio.run(mcp_server.parse_ota_json_for_watch(watch_id=1, payload={"a": 1})))
    assert "TypeError" in out["error"]
