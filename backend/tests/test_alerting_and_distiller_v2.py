"""Regression tests for the second hardening batch:
  - anomaly.py: outlier baseline fallback, min-sample median, MAD robust-z confirmation for bug deals
  - scheduler.py: alert cooldown, unverified-scope hold, platform-switch hold, honest confidence, quote TTL
  - price_distiller.py: tax-add prices, visible-only captcha wall, loading state, big DOM, class segments
  - ota_json_extractor.py: spaced thousands near currency, Cyrillic / CE suffix currencies, percent values
Uses an isolated in-memory SQLite DB (never touches real data).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import Base, PriceWatch, Trip
from app.providers.base import ProviderResult
from app.services import scheduler as sched
from app.services.anomaly import evaluate_price_change
from app.services.ota_json_extractor import _parse_amount_str


def _arun(coro):
    with ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


# ---------------------------------------------------------------------------
# anomaly.py
# ---------------------------------------------------------------------------
def _eval(new, history, baseline=3000.0, target=None, last_alerted=None, typical_low=None):
    return evaluate_price_change(
        new_price=new,
        currency="CNY",
        baseline_price=baseline,
        target_price=target,
        drop_percent_threshold=10,
        bug_deal_percent_threshold=35,
        historical_prices=history,
        typical_low=typical_low,
        last_alerted_price=last_alerted,
    )


def test_outlier_first_baseline_falls_back_to_rolling_median():
    # First-ever price was a 5000 spike; the real level is ~3000 -> 2950 is NOT a 41% "drop".
    d = _eval(2950, [3000, 3010, 2990, 3005, 2995], baseline=5000)
    assert d.should_notify is False
    assert d.drop_percent_vs_baseline is not None and d.drop_percent_vs_baseline < 10


def test_normal_baseline_still_drives_drop_alerts():
    d = _eval(2600, [3000, 3010, 2990, 3005, 2995], baseline=3000)
    assert d.should_notify is True and d.severity == "drop"


def test_median_needs_five_samples():
    # Only 3 samples: median not used, baseline (3000) is the reference
    d = _eval(1900, [1950, 1960, 1940], baseline=3000)
    assert d.drop_percent_vs_median == pytest.approx(36.67, abs=0.01)


def test_volatile_series_requires_robust_z_for_bug_deal():
    volatile = [3000, 2400, 3300, 2100, 2900, 2600, 3500, 2200, 2800]
    d = _eval(1600, volatile, baseline=None)  # 35%+ below median but within normal swings
    assert d.severity != "bug_deal"
    stable = [3000, 3010, 2990, 3005, 2995, 3000, 3002, 2998]
    d2 = _eval(1600, stable, baseline=None)
    assert d2.severity == "bug_deal" and d2.robust_z is not None and d2.robust_z >= 3


# ---------------------------------------------------------------------------
# scheduler.py (in-memory DB)
# ---------------------------------------------------------------------------
@pytest.fixture()
def mem_db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    with Session(eng) as db:
        yield db
    eng.dispose()


def _mk_watch(db: Session, **kw) -> PriceWatch:
    trip = Trip(title="batch2", destination="Tokyo")
    db.add(trip)
    db.commit()
    w = PriceWatch(
        trip_id=trip.id,
        name="Hilton Tokyo",
        category="hotel",
        provider="google_hotels",
        currency="CNY",
        check_in="2027-01-10",
        check_out="2027-01-11",
        baseline_price=kw.get("baseline_price", 3000.0),
        last_price=kw.get("last_price", 3000.0),
        last_platform=kw.get("last_platform"),
        last_platform_code=kw.get("last_platform_code"),
        target_price=kw.get("target_price"),
        drop_percent_threshold=10.0,
        bug_deal_percent_threshold=35.0,
        interval_minutes=240,
        extra_params=kw.get("extra_params", {}),
    )
    db.add(w)
    db.commit()
    db.refresh(w)
    return w


def _run(db, watch, result: ProviderResult, now: datetime | None = None):
    fake_prov = MagicMock()
    fake_prov.fetch_price = AsyncMock(return_value=result)
    alert = AsyncMock()
    patches = [
        patch.object(sched, "get_provider", return_value=fake_prov),
        patch.object(sched, "dispatch_alert_async", new=alert),
        patch.object(sched, "emit_agent_webhook_async", new=AsyncMock()),
        patch.object(sched, "build_host_verification_request", return_value={"watch_id": watch.id}),
    ]
    if now is not None:

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz else now.replace(tzinfo=None)

        patches.append(patch.object(sched, "datetime", _FrozenDT))
    for p in patches:
        p.start()
    try:
        out = _arun(sched.run_price_check(db, watch))
    finally:
        for p in reversed(patches):
            p.stop()
    db.refresh(watch)
    return out, alert


def _res(price, code="booking", name="Booking", quotes=None, unverified=None):
    meta = {}
    if quotes is not None:
        meta["platform_quotes"] = quotes
    if unverified is not None:
        meta["unverified_filters"] = unverified
    return ProviderResult(
        price=price,
        currency="CNY",
        source_platform=name,
        platform_code=code,
        source_url=f"https://www.{code}.com/hotel/jp/hilton-tokyo.html",
        raw_meta=meta,
    )


def test_alert_cooldown_blocks_flapping_reentry(mem_db):
    w = _mk_watch(mem_db, target_price=2700.0)
    t0 = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
    out1, a1 = _run(mem_db, w, _res(2650), now=t0)
    assert out1["alert_triggered"] is True and a1.await_count == 1
    _run(mem_db, w, _res(2800), now=t0 + timedelta(hours=1))  # leaves alert zone
    assert w.extra_params.get("last_alerted_price") == 2650  # kept during cooldown
    out3, a3 = _run(mem_db, w, _res(2660), now=t0 + timedelta(hours=2))  # re-enters, similar price
    assert out3["alert_triggered"] is False and a3.await_count == 0
    # After the cooldown, leaving the zone clears memory and a later re-entry alerts again
    _run(mem_db, w, _res(2800), now=t0 + timedelta(hours=14))
    assert "last_alerted_price" not in (w.extra_params or {})
    out5, a5 = _run(mem_db, w, _res(2660), now=t0 + timedelta(hours=15))
    assert out5["alert_triggered"] is True and a5.await_count == 1


def test_unverified_tax_scope_never_pushes_or_sets_lowest(mem_db):
    w = _mk_watch(mem_db, target_price=2700.0)
    out, alert = _run(mem_db, w, _res(2650, unverified=["含税口径"]))
    assert out["alert_triggered"] is False and alert.await_count == 0
    assert w.last_price == 2650.0
    assert w.lowest_price is None
    assert "未核验" in out["message"]


def test_platform_switch_after_previous_winner_failed_is_held(mem_db):
    w = _mk_watch(mem_db, target_price=2700.0, last_platform="Agoda", last_platform_code="agoda")
    quotes = [
        {"platform": "Booking", "platform_code": "booking", "price": 2650.0, "status": "ok"},
        {"platform": "Agoda", "platform_code": "agoda", "status": "error"},
    ]
    out, alert = _run(mem_db, w, _res(2650, quotes=quotes))
    assert out["alert_triggered"] is False and alert.await_count == 0
    assert "切换" in out["message"]


def test_platform_switch_with_both_quoted_is_a_fair_comparison(mem_db):
    w = _mk_watch(mem_db, target_price=2700.0, last_platform="Agoda", last_platform_code="agoda")
    quotes = [
        {"platform": "Booking", "platform_code": "booking", "price": 2650.0, "status": "ok"},
        {"platform": "Agoda", "platform_code": "agoda", "price": 2990.0, "status": "ok"},
    ]
    out, alert = _run(mem_db, w, _res(2650, quotes=quotes))
    assert out["alert_triggered"] is True and alert.await_count == 1


def test_verified_confidence_requires_evidence_matching_price(mem_db):
    w = _mk_watch(mem_db)
    url = "https://www.booking.com/hotel/jp/hilton-tokyo.html"
    with patch.object(sched, "dispatch_alert_async", new=AsyncMock()):
        r1 = _arun(
            sched.record_verified_quote(
                mem_db, w, price=2950.0, currency="CNY", platform_code="booking", source_url=url, nights=1,
                evidence_snippet="Total: CNY 2,950 incl. taxes",
            )
        )
        r2 = _arun(
            sched.record_verified_quote(
                mem_db, w, price=2940.0, currency="CNY", platform_code="booking", source_url=url, nights=1,
                evidence_snippet="Great location, free wifi",
            )
        )
    assert r1["verification_confidence"] == "high"
    assert r2["verification_confidence"] == "medium"
    q = next(q for q in w.extra_params["last_platform_quotes"] if q["platform_code"] == "booking")
    assert q.get("evidence_price_mismatch") is True


def test_verified_quotes_dedupe_by_code_and_expire(mem_db):
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    w = _mk_watch(
        mem_db,
        extra_params={
            "last_platform_quotes": [
                {"platform": "Agoda", "platform_code": "agoda", "price": 1000.0, "captured_at": old},
                {"platform": "Booking.com", "platform_code": "booking", "price": 2800.0},
                {"platform": "Trip.com", "platform_code": "trip", "price": 2990.0},
            ]
        },
    )
    with patch.object(sched, "dispatch_alert_async", new=AsyncMock()):
        _arun(
            sched.record_verified_quote(
                mem_db, w, price=2950.0, currency="CNY", platform="Booking", platform_code="booking",
                source_url="https://www.booking.com/hotel/jp/hilton-tokyo.html", nights=1,
            )
        )
    quotes = w.extra_params["last_platform_quotes"]
    codes = [q["platform_code"] for q in quotes]
    assert codes.count("booking") == 1  # "Booking.com" legacy entry deduped by code
    assert "agoda" not in codes  # 3-day-old stale cheaper quote dropped
    assert next(q for q in quotes if q["is_lowest"])["platform_code"] == "booking"


# ---------------------------------------------------------------------------
# ota_json_extractor amount parsing
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2 390 €", 2390.0),
        ("5 833,00 €", 5833.0),
        ("CNY 1 200", 1200.0),
        ("75 000 руб.", 75000.0),
        ("6 300 Р", 6300.0),
        ("1 995,00 Kč", 1995.0),
        ("3,49 zł 1,75 zł", 3.49),
        ("40% OFF", None),
        ("¥1,200 3晚", 1200.0),
        ("5 870", None),  # bare spaced number stays ambiguous
    ],
)
def test_amount_parser_batch2(raw, expected):
    assert _parse_amount_str(raw) == expected


# ---------------------------------------------------------------------------
# price_distiller (headless Chromium; skipped if unavailable)
# ---------------------------------------------------------------------------
_CSS = """<style>body{font-family:Arial;margin:0;padding:16px;width:1100px}
.card{border:1px solid #ccc;padding:12px;margin:10px 0;width:900px;min-height:80px}
table{width:1000px;border-collapse:collapse} td,th{border:1px solid #ccc;padding:10px;height:60px}</style>"""


@pytest.fixture(scope="module")
def chromium_page():
    pw_mod = pytest.importorskip("playwright.sync_api")
    try:
        pw = pw_mod.sync_playwright().start()
        browser = pw.chromium.launch()
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"Chromium unavailable: {exc}")
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    yield page
    browser.close()
    pw.stop()


def _distill(page, html, keywords):
    from app.services.price_distiller import build_price_distiller_js

    page.set_content(f"<html><body>{html}</body></html>")
    return page.evaluate(build_price_distiller_js(category="hotel", keywords=keywords, max_cards=10))


def test_booking_tax_add_prices_are_separated(chromium_page):
    html = _CSS + """<table id="hprt-table"><tbody>
<tr><th rowspan="1" class="hprt-roomtype-icon-link">Deluxe Double Room</th>
<td><span>CNY 3,200</span><div>+CNY 420 taxes and fees</div></td><td>Free cancellation</td></tr></tbody></table>"""
    out = _distill(chromium_page, html, ["Deluxe Double"])
    top = out["cards"][0]
    assert top["active_prices"] == ["CNY 3,200"]
    assert top["tax_add_prices"] == ["CNY 420"]
    assert "+tax: CNY 420" in out["summary_lines"][0]


def test_visible_recaptcha_badge_is_not_a_wall_but_challenge_is(chromium_page):
    badge = _CSS + """<iframe src="https://www.google.com/recaptcha/api2/anchor" style="width:256px;height:60px"></iframe>
<p>Welcome back. Choose your room below. Prices shown are for your selected dates and include all taxes and fees.</p>
<div class="card"><h3>Deluxe Double Room</h3><div>Total CNY 3,620 incl. taxes</div></div>"""
    res_badge = _distill(chromium_page, badge, [])
    assert res_badge["captcha_or_login_wall"] is False, res_badge.get("wall_hint")
    challenge = _CSS + """<div class="geetest_panel" style="width:320px;height:200px">请完成验证</div>
<div class="card"><h3>Deluxe Double Room</h3><div>Total CNY 3,620 incl. taxes</div></div>"""
    out = _distill(chromium_page, challenge, [])
    assert out["captcha_or_login_wall"] is True and out["wall_hint"] == "captcha_element_detected"


def test_rub_spaced_price_and_large_dom(chromium_page):
    html = _CSS + "<div>" + ("<div><span>filler</span></div>" * 5000) + "</div>" + """
<div class="card"><h3>Стандартный номер</h3><div>Итого 12 500 ₽ total for 2 nights</div></div>"""
    out = _distill(chromium_page, html, ["Стандартный"])
    assert out["cards"], "room card beyond 8000 raw nodes must still be found"
    assert "12 500 ₽" in (out["cards"][0].get("total_prices") or [])


def test_class_segment_skip_rules(chromium_page):
    keep = _CSS + """<div class="rooms-preview"><div class="card"><h3>Deluxe Double Room</h3><div>Total CNY 3,620 incl. taxes</div></div></div>"""
    assert _distill(chromium_page, keep, [])["cards"]
    skip = _CSS + """<div class="guest-reviews"><div class="card"><h3>Great stay</h3><div>Paid CNY 3,620 total</div></div></div>"""
    assert not _distill(chromium_page, skip, [])["cards"]


# ---------------------------------------------------------------------------
# Per-platform hints, due-batch scripts, agent queue de-dupe
# ---------------------------------------------------------------------------
def test_distiller_embeds_host_keyed_hints():
    import json as _json

    from app.services.price_distiller import build_price_distiller_js

    js = build_price_distiller_js(
        extraction_hint={"room_anchor": "Fallback"},
        hints_by_platform={
            "booking": {"card_selector": "tr.x", "room_anchor": "Deluxe Double"},
            "trip": {"room_anchor": "Deluxe King", "rate_breakfast": True},
            "unknown_site": {"room_anchor": "ignored"},
        },
    )
    cfg = _json.loads(js.split("const CFG = ", 1)[1].split(";\n", 1)[0])
    assert cfg["hostHints"]["booking.com"]["card_selector"] == "tr.x"
    assert cfg["hostHints"]["trip.com"]["rate_breakfast"] is True
    assert len(cfg["hostHints"]) == 2
    assert cfg["hint"]["room_anchor"] == "Fallback"


def test_brief_passes_all_platform_hints_with_strict_filters(mem_db):
    from app.services.bricks import DEFAULT_BRICKS_CONFIG

    w = _mk_watch(
        mem_db,
        extra_params={
            "breakfast": True,
            "platforms": ["booking", "trip"],
            "extraction_hints": {
                "booking": {"card_selector": "tr.a", "room_anchor": "Deluxe Double"},
                "trip": {"card_selector": "div.b", "room_anchor": "Deluxe King"},
            },
        },
    )
    with patch.object(sched, "load_bricks_config", return_value=DEFAULT_BRICKS_CONFIG):
        brief = sched.build_host_verification_request(w)
    script = brief["distill_script"]
    assert '"booking.com"' in script and '"trip.com"' in script
    assert script.count('"rate_breakfast": true') >= 2  # strict filter applied to every platform hint


def test_agent_first_queue_is_not_repeated_every_poll(mem_db):
    w = _mk_watch(mem_db, extra_params={"execution_mode": "agent_browser"})
    w.watch_mode = "price"
    mem_db.commit()

    class _SL:
        def __call__(self):
            return self

        def __enter__(self):
            return mem_db

        def __exit__(self, *a):
            return False

    with (
        patch.object(sched, "SessionLocal", _SL()),
        patch.object(sched, "build_host_verification_request", return_value={"watch_id": w.id}),
    ):
        first = _arun(sched.poll_due_watches_once(agent_first=True))
        second = _arun(sched.poll_due_watches_once(agent_first=True))
        forced = _arun(sched.poll_due_watches_once(agent_first=True, force=True))
    assert first["agent_verification_count"] == 1
    assert second["agent_verification_count"] == 0
    assert forced["agent_verification_count"] == 1


# ---------------------------------------------------------------------------
# Deep-audit fixes: price=None guard, clearing pending/queued flags, bricks mode,
# same-platform history, verified hotel ranking, detected_currency
# ---------------------------------------------------------------------------
def test_price_mode_watch_with_none_price_errors_instead_of_availability_branch(mem_db):
    from sqlalchemy import select
    from app.models import PriceSnapshot

    w = _mk_watch(mem_db)
    none_res = ProviderResult(price=None, currency="CNY", source_platform="官网", platform_code="official", note="空报价")
    out, alert = _run(mem_db, w, none_res)
    assert out["status"] == "error" and alert.await_count == 0
    assert list(mem_db.scalars(select(PriceSnapshot).where(PriceSnapshot.watch_id == w.id))) == []


def test_record_verified_quote_clears_pending_scripted_drop_and_agent_queued_at(mem_db):
    w = _mk_watch(
        mem_db,
        extra_params={
            "pending_scripted_drop": {"price": 1800.0, "currency": "CNY", "first_seen_at": "2027-01-01T08:00:00+00:00"},
            "agent_queued_at": "2027-01-01T08:00:00+00:00",
        },
    )
    with patch.object(sched, "dispatch_alert_async", new=AsyncMock()):
        _arun(
            sched.record_verified_quote(
                mem_db, w, price=2950.0, currency="CNY", platform_code="booking",
                source_url="https://www.booking.com/hotel/jp/hilton-tokyo.html", nights=1,
            )
        )
    assert "pending_scripted_drop" not in (w.extra_params or {})
    assert "agent_queued_at" not in (w.extra_params or {})


def test_poll_agent_first_respects_bricks_script_mode(mem_db):
    w = _mk_watch(mem_db, extra_params={})  # no per-watch execution_mode
    w.watch_mode = "price"
    mem_db.commit()

    class _SL:
        def __call__(self):
            return self

        def __enter__(self):
            return mem_db

        def __exit__(self, *a):
            return False

    fake_bricks = {"bricks": {"monitor": {"mode": "script"}}}
    with (
        patch.object(sched, "SessionLocal", _SL()),
        patch.object(sched, "load_bricks_config", return_value=fake_bricks),
        patch.object(sched, "run_price_check", new=AsyncMock(return_value={"watch_id": w.id, "status": "ok", "price": 2950.0})) as mock_run,
    ):
        batch = _arun(sched.poll_due_watches_once(agent_first=True, force=True))
    assert batch["agent_verification_count"] == 0
    assert batch["checked_count"] == 1 and mock_run.await_count == 1


def test_hotel_verified_offer_outranks_cheaper_unverified_offer():
    from app.providers.google_hotels import _select_best_hotel_offer

    w = PriceWatch(id=99, trip_id=1, name="Hilton", category="hotel", currency="CNY", check_in="2027-01-10", check_out="2027-01-12", extra_params={})
    offers = [
        {"room_name": "King Bare", "base_price": 1800, "tax_added": 0, "total_price": 1800, "currency": "CNY", "tax_unverified": True, "nights_unverified": False},
        {"room_name": "King Tax Incl", "base_price": 2100, "tax_added": 200, "total_price": 2300, "currency": "CNY", "tax_unverified": False, "nights_unverified": False},
    ]
    res = _select_best_hotel_offer(
        platform="Trip.com", platform_code="trip", all_offers=offers, matched_offers=offers,
        watch=w, dated_url="https://www.trip.com/hotels/detail/?hotelId=1", source_tag="XHR",
    )
    assert res.price == 2300.0
    assert "unverified_filters" not in res.raw_meta


def test_distiller_detects_page_currency_from_meta(chromium_page):
    html = (
        '<meta itemprop="priceCurrency" content="JPY">'
        + _CSS
        + '<div class="card"><h3>Deluxe Double Room</h3><div>Total ¥18,000 incl. taxes</div></div>'
    )
    out = _distill(chromium_page, html, ["Deluxe Double"])
    assert out.get("detected_currency") == "JPY"
