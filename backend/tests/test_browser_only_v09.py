"""Regression tests for MiniTrip v0.9.0 Browser-Only Architecture (Antigravity & Codex).

Covers:
  1. `ota_urls.py`: Ctrip vs Trip.com vs Google Flights disambiguation, protobuf tfs, official alert URLs.
  2. `bricks.py`: English-first default preserved; Chinese (`zh`) mode defaults to 3-platform international coverage.
  3. `scheduler.py`: Per-platform delta comparison across 3 platforms, browser-only availability checks,
     zero headless scraping in `run_price_check` and `poll_due_watches_once`.
  4. `browser_runtime.py`: Codex `~/.codex/config.toml` & Antigravity runtime detection.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import Base, PriceWatch, Trip
from app.services import bricks as br
from app.services import browser_runtime as brt
from app.services import ota_urls as ou
from app.services import price_distiller as pd
from app.services import scheduler as sc


def _arun(coro):
    return asyncio.run(coro)


@pytest.fixture()
def mem_db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    with Session(eng) as db:
        t = Trip(title="俄罗斯冬季之旅", destination="莫斯科", base_currency="CNY", local_currency="RUB")
        db.add(t)
        db.commit()
        db.refresh(t)
        yield db, t
    eng.dispose()


# ---------------------------------------------------------------------------
# 1. ota_urls.py — platform disambiguation & deep-link compilation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected_name", "expected_code"),
    [
        ("https://flights.ctrip.com/online/list/oneway-svo-pvg?depdate=2027-02-03", "携程", "ctrip"),
        ("https://hotels.ctrip.com/hotels/detail/?hotelId=12345", "携程", "ctrip"),
        ("https://www.trip.com/flights/showfarefirst?dcity=svo&acity=pvg", "Trip.com", "trip"),
        ("https://www.google.com/travel/flights/booking?tfs=abc&curr=CNY", "Google Flights", "google_flights"),
        ("https://www.google.com/travel/hotels/Tokyo", "Google Hotels", "google_hotels"),
        ("https://www.booking.com/hotel/jp/hilton-tokyo.html", "Booking", "booking"),
        ("https://www.agoda.com/hilton-tokyo/hotel/tokyo-jp.html", "Agoda", "agoda"),
    ],
)
def test_infer_platform_from_url_distinguishes_ctrip_trip_and_google_flights(url, expected_name, expected_code):
    name, code = ou.infer_platform_from_url(url)
    assert (name, code) == (expected_name, expected_code)


def test_normalize_platform_identity_never_collides_ctrip_with_trip():
    assert ou.normalize_platform_identity(platform="ctrip", url="https://flights.ctrip.com/online/list/oneway-svo-pvg") == ("携程", "ctrip")
    assert ou.normalize_platform_identity(platform="google_flights", url="https://www.google.com/travel/flights/booking?tfs=abc") == ("Google Flights", "google_flights")
    assert ou.normalize_platform_identity(platform="trip", url="https://www.trip.com/flights/showfarefirst") == ("Trip.com", "trip")


def test_flight_deep_links_and_official_alert_urls():
    w = PriceWatch(
        category="flight",
        name="东航 MU592 莫斯科→上海",
        city_or_route="SVO -> PVG",
        check_in="2027-02-03",
        currency="CNY",
        extra_params={"adults": 1, "max_stops": 0, "airlines": ["MU"]},
    )
    assert ou.parse_flight_route(w) == ("SVO", "PVG")
    gf = ou.build_google_flights_url("SVO", "PVG", "2027-02-03", None, watch=w)
    assert "/travel/flights/booking?tfs=" in gf and "curr=CNY" in gf
    ctrip = ou.build_ctrip_flights_url(w, "SVO", "PVG")
    assert "flights.ctrip.com/online/list/oneway-svo-pvg?depdate=2027-02-03" in ctrip
    trip = ou.build_trip_flights_url(w, "SVO", "PVG")
    assert "trip.com/flights/showfarefirst" in trip and "nonstoponly=on" in trip

    alerts = ou.build_official_alert_urls(w)
    assert any(a["platform"] == "Google Flights" and "/travel/flights/search?tfs=" in a["url"] for a in alerts)
    assert any(a["platform"] == "携程" and "flights.ctrip.com" in a["url"] for a in alerts)


# ---------------------------------------------------------------------------
# 2. bricks.py — English-first default + 3-platform Chinese intl coverage
# ---------------------------------------------------------------------------
def test_bricks_english_default_vs_chinese_three_platform_intl():
    en_cfg = {
        "app": {"language": "en", "default_currency": "USD"},
        "bricks": {"monitor": {"mode": "agent_browser", "platform_prefs": {"configured": False}}},
    }
    assert br.get_monitor_mode(en_cfg) == "agent_browser"
    assert br.resolve_preferred_platforms(category="flight", region="intl", bricks_cfg=en_cfg) == ["google_flights", "trip"]
    assert br.resolve_preferred_platforms(category="hotel", region="intl", bricks_cfg=en_cfg) == ["trip", "booking"]

    zh_cfg = {
        "app": {"language": "zh", "default_currency": "CNY"},
        "bricks": {
            "monitor": {
                "mode": "agent_browser",
                "platform_prefs": {
                    "configured": False,
                    "intl_flight": ["google_flights", "trip"],
                    "intl_hotel": ["trip", "booking"],
                },
            }
        },
    }
    assert br.resolve_preferred_platforms(category="flight", region="intl", bricks_cfg=zh_cfg) == [
        "ctrip",
        "google_flights",
        "trip",
    ]
    assert br.resolve_preferred_platforms(category="hotel", region="intl", bricks_cfg=zh_cfg) == [
        "ctrip",
        "trip",
        "booking",
    ]
    assert br.resolve_preferred_platforms(category="flight", region="domestic", bricks_cfg=zh_cfg) == ["ctrip"]


def test_save_bricks_config_switches_zh_intl_defaults_to_three_platforms(tmp_path, monkeypatch):
    from app.config import settings

    cfg_file = tmp_path / "bricks.json"
    monkeypatch.setattr(settings, "bricks_config_path", str(cfg_file))
    br._BRICKS_CACHE = None
    saved = br.save_bricks_config({"app": {"language": "zh", "default_currency": "CNY"}})
    pp = saved["bricks"]["monitor"]["platform_prefs"]
    assert pp["intl_flight"] == ["ctrip", "google_flights", "trip"]
    assert pp["intl_hotel"] == ["ctrip", "trip", "booking"]


# ---------------------------------------------------------------------------
# 3. scheduler.py — per-platform comparison + browser-only availability
# ---------------------------------------------------------------------------
def test_three_platform_sequential_quotes_compare_per_platform_and_keep_lowest_winner(mem_db):
    db, trip = mem_db
    w = PriceWatch(
        trip_id=trip.id,
        category="flight",
        watch_mode="price",
        provider="google_flights",
        name="东航 MU592 莫斯科→上海",
        city_or_route="SVO -> PVG",
        check_in="2027-02-03",
        currency="CNY",
        baseline_price=2743.0,
        target_price=2500.0,
        is_active=True,
        extra_params={"platforms": ["ctrip", "google_flights", "trip"], "execution_mode": "agent_browser"},
    )
    db.add(w)
    db.commit()
    db.refresh(w)

    trip_url = "https://www.trip.com/flights/showfarefirst?dcity=svo&acity=pvg&ddate=2027-02-03&midpolicyid=1%3AMOW-SHA%3AMU592"
    gf_url = "https://www.google.com/travel/flights/booking?tfs=CBwQAho_EgoyMDI3LTAyLTAz&curr=CNY"
    ctrip_url = "https://flights.ctrip.com/online/list/oneway-svo-pvg?depdate=2027-02-03&cabin=y_s&adult=1"

    # Sweep 1: record all 3 platforms
    r1_trip = _arun(sc.record_verified_quote(db, w, price=2712, currency="CNY", platform="trip", source_url=trip_url))
    r1_gf = _arun(sc.record_verified_quote(db, w, price=2664, currency="CNY", platform="google_flights", source_url=gf_url))
    r1_ctrip = _arun(sc.record_verified_quote(db, w, price=2729, currency="CNY", platform="ctrip", source_url=ctrip_url))
    assert r1_trip["platform_code"] == "trip"
    assert r1_gf["platform_code"] == "google_flights"
    assert r1_ctrip["platform_code"] == "ctrip"

    # Sweep 2: Trip goes up to 2860, Google Flights stays 2664, Ctrip is 2724
    r2_trip = _arun(sc.record_verified_quote(db, w, price=2860, currency="CNY", platform="trip", source_url=trip_url))
    r2_gf = _arun(sc.record_verified_quote(db, w, price=2664, currency="CNY", platform="google_flights", source_url=gf_url))
    r2_ctrip = _arun(sc.record_verified_quote(db, w, price=2724, currency="CNY", platform="ctrip", source_url=ctrip_url))

    # Google Flights stayed 2664 -> 2664 (MUST compare against GF 2664, NOT falsely say "down 6.8%" vs Trip 2860!)
    assert "2,860" not in r2_gf["message"]
    assert "回落 6.8%" not in r2_gf["message"]
    assert "2,712" in r2_trip["message"] and "2,860" in r2_trip["message"]
    assert "2,860" not in r2_ctrip["message"]

    db.refresh(w)
    quotes = {q["platform_code"]: q for q in (w.extra_params or {}).get("last_platform_quotes", [])}
    assert set(quotes.keys()) == {"ctrip", "google_flights", "trip"}
    assert quotes["google_flights"]["is_lowest"] is True
    assert quotes["ctrip"]["is_lowest"] is False
    assert quotes["trip"]["is_lowest"] is False
    assert w.last_price == 2664.0
    assert w.last_platform_code == "google_flights"


def test_availability_watch_is_100_percent_browser_only(mem_db):
    db, trip = mem_db
    w = PriceWatch(
        trip_id=trip.id,
        category="dining",
        watch_mode="availability",
        provider="web_availability",
        name="东京热门怀石料理放位",
        target_url="https://example.com/reserve",
        watch_keyword="满席,Sold Out",
        trigger_when="disappears",
        is_active=True,
        extra_params={"execution_mode": "agent_browser"},
    )
    db.add(w)
    db.commit()
    db.refresh(w)

    brief = sc.build_host_verification_request(w, trip=trip)
    assert brief["execution_mode"] == "agent_browser"
    assert brief["watch_mode"] == "availability"
    assert brief["urls"][0]["url"] == "https://example.com/reserve"
    assert "distill_script" in brief and "suggested_is_available" in brief["distill_script"]

    check_res = _arun(sc.run_price_check(db, w))
    assert check_res["status"] == "agent_browser_required"
    assert check_res["execution_mode"] == "agent_browser"

    rec = _arun(
        sc.record_verified_quote(
            db,
            w,
            is_available=True,
            state_text="2027-02-01 19:00 已开放 2 位预订",
            source_url="https://example.com/reserve",
            notify=False,
        )
    )
    assert rec["is_available"] is True
    assert rec["watch_mode"] == "availability"
    db.refresh(w)
    assert w.is_available is True


# ---------------------------------------------------------------------------
# 4. browser_runtime.py & price_distiller.py host matching
# ---------------------------------------------------------------------------
def test_codex_config_toml_detection(tmp_path, monkeypatch):
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text('[mcp_servers.chrome-devtools]\ncommand = "npx"\n', encoding="utf-8")
    monkeypatch.setattr(brt.Path, "home", classmethod(lambda cls: tmp_path))
    det = brt.detect_local_cli_runtimes()
    assert det["codex_detected"] is True
    assert det["chrome_devtools_mcp_configured"] is True


def test_distiller_js_places_ctrip_before_trip_and_uses_exact_suffix_match():
    js = pd.build_price_distiller_js(
        category="flight",
        hints_by_platform={
            "trip": {"card_selector": ".trip-card"},
            "ctrip": {"card_selector": ".ctrip-card"},
        },
    )
    assert 'host === frag || host.endsWith("." + frag)' in js
    assert js.index('"ctrip.com"') < js.index('"trip.com"')
