"""Regression tests for web_availability, generic_web, and google_flights hardening."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models import PriceWatch
from app.providers.base import NoMatchingInventoryError, VerificationRequiredError
from app.providers.generic_web import (
    _extract_jsonld_offer,
    _extract_price_from_document,
    _parse_price_snippet,
)
from app.providers.google_flights import (
    _AMADEUS_TOKEN_CACHE,
    GoogleFlightsProvider,
    _looks_like_airline_label,
    _parse_trip_flight_page,
    _resolve_trip_yen_currency,
)
from app.providers.web_availability import (
    WebAvailabilityProvider,
    _keyword_present,
    _looks_like_soft_error_page,
    _normalize_for_digest,
)


def _watch(**kw) -> PriceWatch:
    return PriceWatch(
        id=kw.get("id", 9001),
        trip_id=kw.get("trip_id", 1),
        name=kw.get("name", "Test Watch"),
        category=kw.get("category", "flight"),
        watch_mode=kw.get("watch_mode", "price"),
        provider=kw.get("provider", "google_flights"),
        city_or_route=kw.get("city_or_route", "PVG -> NRT"),
        check_in=kw.get("check_in", "2027-05-10"),
        check_out=kw.get("check_out"),
        currency=kw.get("currency", "CNY"),
        target_url=kw.get("target_url", "https://example.com/item"),
        selector_hint=kw.get("selector_hint"),
        watch_keyword=kw.get("watch_keyword"),
        trigger_when=kw.get("trigger_when"),
        extra_params=kw.get("extra_params", {}),
    )


# ---------------------------------------------------------------------------
# web_availability.py
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kw", "text", "expected"),
    [
        ("available", "Currently Unavailable for this date", False),
        ("available", "Not available right now", False),
        ("available", "No longer available", False),
        ("available", "Tables available for dinner!", True),
        ("available", "Unavailable at lunch, available at dinner", True),
        ("可预约", "暂不可预约，请稍后重试", False),
        ("可预约", "不可预约", False),
        ("可预约", "现可预约 18:00 场次", True),
        ("可预约", "午市不可预约，晚市可预约", True),
        ("售罄", "当前未售罄，余票充足", False),
        ("售罄", "本场次已售罄", True),
        ("sold out", "This date is not sold out yet", False),
        ("sold out", "Sorry, all tickets sold out", True),
    ],
)
def test_availability_keyword_negation_and_boundaries(kw, text, expected):
    assert _keyword_present(kw, text) is expected


def test_availability_digest_normalization_ignores_volatile_tokens():
    t1 = "Booking status: Open · Updated 12:34:56 · 3 minutes ago · 2026-12-20 · 12345 views"
    t2 = "Booking status: Open · Updated 18:09:11 · 15 minutes ago · 2026-12-21 · 99999 views"
    assert _normalize_for_digest(t1) == _normalize_for_digest(t2)

    t3 = "Booking status: Closed · Updated 18:09:11"
    assert _normalize_for_digest(t1) != _normalize_for_digest(t3)


def test_availability_soft_error_guard_bounded():
    assert _looks_like_soft_error_page("Oops " * 100 + "404 Not Found", "404 Not Found") is True
    assert _looks_like_soft_error_page("Service Unavailable " + ("x" * 900), "") is True
    # Long genuine page mentioning "access denied" deep in the footer must NOT false-positive
    long_real = ("Welcome to Sushi Ginza reservation page. " * 120) + "access denied for bots"
    assert _looks_like_soft_error_page(long_real, "Top 500 Restaurants in Tokyo") is False


def test_availability_pre_v2_digest_upgrade_does_not_false_alert():
    html = "<html><body><p>" + ("Open booking calendar details for Sushi Ginza. " * 6) + "</p></body></html>"
    fake_resp = MagicMock(status_code=200, url="https://example.com/book", text=html)
    w = _watch(
        category="dining",
        watch_mode="availability",
        provider="web_availability",
        target_url="https://example.com/book",
        trigger_when="changed",
        extra_params={"last_digest": "legacy123456"},  # pre-v2 format
    )
    with patch("app.providers.web_availability.safe_http_get", new=AsyncMock(return_value=fake_resp)):
        res = asyncio.run(WebAvailabilityProvider().fetch_price(w))
    assert res.is_available is False
    assert str(res.raw_meta["digest"]).startswith("v2:")


# ---------------------------------------------------------------------------
# generic_web.py
# ---------------------------------------------------------------------------
def test_generic_web_jsonld_prefers_priced_type_and_flags_all_sold_out():
    from bs4 import BeautifulSoup

    html_all_oos = """
    <html><head>
      <script type="application/ld+json">{"@type": "Organization", "name": "Demo"}</script>
      <script type="application/ld+json">{
        "@type": "Product",
        "offers": [
          {"price": 200, "priceCurrency": "USD", "availability": "https://schema.org/OutOfStock"},
          {"price": 250, "priceCurrency": "USD", "availability": "https://schema.org/SoldOut"}
        ]
      }</script>
      <meta property="product:price:amount" content="200" />
    </head><body><span>$200</span></body></html>
    """
    price, curr, sold_out = _extract_jsonld_offer(BeautifulSoup(html_all_oos, "html.parser"))
    assert price is None and sold_out is True

    w = _watch(category="ticket", provider="generic_web", currency="USD")
    with pytest.raises(NoMatchingInventoryError):
        _extract_price_from_document(html_all_oos, None, w, "官网", "official", "HTTP")


def test_generic_web_jsonld_pricerange_ignores_symbolic_dollars():
    from bs4 import BeautifulSoup

    html_sym = """<html><head><script type="application/ld+json">
    {"@type": "Hotel", "name": "Fancy", "priceRange": "$$$"}
    </script></head><body></body></html>"""
    assert _extract_jsonld_offer(BeautifulSoup(html_sym, "html.parser")) == (None, None, False)

    html_real = """<html><head><script type="application/ld+json">
    {"@type": "Hotel", "name": "Fancy", "priceRange": "¥1,200 - ¥3,000"}
    </script></head><body></body></html>"""
    val, _, sold = _extract_jsonld_offer(BeautifulSoup(html_real, "html.parser"))
    assert val == 1200.0 and sold is False


def test_generic_web_snippet_and_visible_text_skip_noise_and_anchor_currency():
    assert _parse_price_snippet("2 nights ¥1,200") == (1200.0, "YEN_OR_CNY")
    assert _parse_price_snippet("2 nights 1200") == (None, None)
    assert _parse_price_snippet("1,200") == (1200.0, None)
    assert _parse_price_snippet("Was $300 Now $200") == (200.0, "USD")

    w = _watch(category="ticket", provider="generic_web", currency="CNY", selector_hint=".box")
    html = "<html><body><div class='box'>2 nights · 原价 ¥1,800 · 现价 ¥1,280 · 返现 ¥50</div></body></html>"
    res = _extract_price_from_document(html, None, w, "官网", "official", "HTTP")
    assert res is not None and res.price == 1280.0

    # Page-wide text fallback skips original/reward prices ("¥980 返现 ¥30" must NOT skip ¥980!)
    w2 = _watch(category="ticket", provider="generic_web", currency="CNY")
    html2 = "<html><body><p>立减 ¥200 原价 ¥1,500 售价 ¥980 返现 ¥30</p></body></html>"
    res2 = _extract_price_from_document(html2, None, w2, "官网", "official", "HTTP")
    assert res2 is not None and res2.price == 980.0
    # Whereas "¥30返现" IS a cashback amount and must be skipped
    assert _parse_price_snippet("¥30返现 售价 ¥980") == (980.0, "YEN_OR_CNY")


# ---------------------------------------------------------------------------
# google_flights.py
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("route", "name", "expected"),
    [
        ("ANA PVG NRT", "全日空机票", ("PVG", "NRT")),
        ("PVG -> HND", "JAL 东京往返", ("PVG", "HND")),
        ("", "KLM AMS-CDG 特价", ("AMS", "CDG")),
        ("USD 900 PVG to NRT", "机票", ("PVG", "NRT")),
        ("SHA至KIX", "东航直飞", ("SHA", "KIX")),
    ],
)
def test_flight_parse_route_avoids_airlines_and_filler_words(route, name, expected):
    prov = GoogleFlightsProvider()
    assert prov._parse_route(_watch(city_or_route=route, name=name)) == expected


def test_trip_visible_text_rejects_non_airline_buckets_and_resolves_yen():
    assert _looks_like_airline_label("Cathay Pacific") is True
    assert _looks_like_airline_label("MU5101") is True
    assert _looks_like_airline_label("Nonstop") is False
    assert _looks_like_airline_label("Mar 18") is False
    assert _looks_like_airline_label("Morning") is False

    assert _resolve_trip_yen_currency("https://www.trip.com/flights/?curr=JPY", "¥12,000", "USD") == "JPY"
    assert _resolve_trip_yen_currency("https://www.trip.com/flights/?curr=USD", "¥1,200", "USD") == "CNY"
    assert _resolve_trip_yen_currency("https://www.trip.com/flights/", "12,000円", "USD") == "JPY"

    # Non-airline sidebar bucket ("Nonstop (12)" -> CNY 999) must NOT be treated as an airline quote
    w = _watch(check_in="2027-03-01", currency="CNY")
    text = "Nonstop (12)\nCNY 999\nMar 18\nCNY 1,111\nCathay Pacific (5)\nCNY 2,400\n"
    res = _parse_trip_flight_page(text, w, "PVG", "NRT", "https://www.trip.com/flights/")
    assert res is not None
    assert res.price == 2400.0  # Neither Nonstop(12)=999 nor Mar 18=1111 (watch is Mar 1!)


def test_fli_unmapped_airline_is_surfaced_and_429_is_transient_not_verification():
    from fli.search.exceptions import SearchHTTPError

    class _FakeSeg:
        price = 1900.0
        currency = "CNY"
        primary_airline_name = "DemoAir"
        stops = 0
        legs = []
        mixed_cabin = False
        self_transfer = False

    class _FakeSearcher:
        sparse_passenger_mix = False

        def search(self, *args, **kwargs):
            return [_FakeSeg()]

    w = _watch(extra_params={"airlines": ["99"]})
    with patch("fli.search.SearchFlights", return_value=_FakeSearcher()):
        res = asyncio.run(GoogleFlightsProvider()._fetch_via_fli(w, "PVG", "NRT"))
    assert any("航司筛选" in u and "99" in u for u in res.raw_meta["unverified_filters"])
    assert "未核验" in res.note

    # 429 -> transient RuntimeError (NOT VerificationRequiredError)
    class _RateLimitSearcher:
        def search(self, *args, **kwargs):
            err = SearchHTTPError("Too Many Requests")
            err.status_code = 429
            raise err

    with patch("fli.search.SearchFlights", return_value=_RateLimitSearcher()):
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(GoogleFlightsProvider()._fetch_via_fli(_watch(), "PVG", "NRT"))
        assert not isinstance(exc_info.value, VerificationRequiredError)

    # 403 -> VerificationRequiredError
    class _ForbiddenSearcher:
        def search(self, *args, **kwargs):
            err = SearchHTTPError("Forbidden")
            err.status_code = 403
            raise err

    with patch("fli.search.SearchFlights", return_value=_ForbiddenSearcher()):
        with pytest.raises(VerificationRequiredError):
            asyncio.run(GoogleFlightsProvider()._fetch_via_fli(_watch(), "PVG", "NRT"))


def test_amadeus_caches_oauth_token_requests_50_and_postfilters():
    _AMADEUS_TOKEN_CACHE.clear()
    post_calls = 0
    seen_params: list[dict] = []

    class _FakeResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    offers_payload = {
        "data": [
            {
                "price": {"grandTotal": "1500.00", "currency": "CNY"},
                "validatingAirlineCodes": ["MU"],
                "itineraries": [{"duration": "PT3H", "segments": [{"departure": {"at": "2027-05-10T09:00:00"}}, {}, {}]}],  # 2 stops -> filtered
                "travelerPricings": [{"fareDetailsBySegment": [{"brandedFare": "STANDARD", "includedCheckedBags": {"quantity": 1}}]}],
            },
            {
                "price": {"grandTotal": "1650.00", "currency": "CNY"},
                "validatingAirlineCodes": ["MU"],
                "itineraries": [{"duration": "PT3H", "segments": [{"departure": {"at": "2027-05-10T09:00:00"}}]}],
                "travelerPricings": [{"fareDetailsBySegment": [{"brandedFare": "BASIC_ECO", "includedCheckedBags": {"quantity": 1}}]}],  # basic -> filtered
            },
            {
                "price": {"grandTotal": "2100.00", "currency": "CNY"},
                "validatingAirlineCodes": ["NH"],
                "itineraries": [{"duration": "PT3H10M", "segments": [{"departure": {"at": "2027-05-10T09:30:00"}}]}],
                "travelerPricings": [{"fareDetailsBySegment": [{"brandedFare": "STANDARD", "includedCheckedBags": {"quantity": 1}}]}],
            },
        ]
    }

    class _FakeClient:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            nonlocal post_calls
            post_calls += 1
            return _FakeResp({"access_token": f"tok-{post_calls}", "expires_in": 1799})

        async def get(self, url, **kw):
            seen_params.append(dict(kw.get("params") or {}))
            return _FakeResp(offers_payload)

    w = _watch(extra_params={"max_stops": 1, "checked_bags": 1, "exclude_basic_economy": True})
    prov = GoogleFlightsProvider()
    with (
        patch("app.providers.google_flights.httpx.AsyncClient", _FakeClient),
        patch("app.providers.google_flights.settings.amadeus_client_id", "cid"),
        patch("app.providers.google_flights.settings.amadeus_client_secret", "csec"),
    ):
        r1 = asyncio.run(prov._fetch_via_amadeus(w, "PVG", "NRT"))
        r2 = asyncio.run(prov._fetch_via_amadeus(w, "PVG", "NRT"))

    assert post_calls == 1  # OAuth token cached across calls
    assert seen_params[0]["max"] == 50
    assert r1.price == 2100.0 and r2.price == 2100.0
    assert r1.raw_meta["unverified_filters"] == []
    _AMADEUS_TOKEN_CACHE.clear()
