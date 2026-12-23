"""Regression tests for:
  (1) the shared anti-false-alert gate on the SCRIPTED scraper path (anchor floor + suspicious-drop
      re-fetch confirmation), and
  (2) the DOM distiller's repeated-sibling card boundary (no merging of sibling rooms / rates).

Uses an isolated in-memory SQLite DB so it never touches real data regardless of test ordering.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import Base, PriceSnapshot, PriceWatch, Trip
from app.providers.base import ProviderResult
from app.services import scheduler as sched


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def mem_db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    with Session(eng) as db:
        yield db
    eng.dispose()


def _mk_watch(db: Session, **kw) -> PriceWatch:
    trip = Trip(title="gate test", destination="Tokyo")
    db.add(trip)
    db.commit()
    w = PriceWatch(
        trip_id=trip.id,
        name=kw.get("name", "Hilton Tokyo"),
        category=kw.get("category", "hotel"),
        provider="google_hotels",
        currency="CNY",
        check_in=kw.get("check_in", "2027-01-10"),
        check_out=kw.get("check_out", "2027-01-11"),
        baseline_price=kw.get("baseline_price", 3000.0),
        last_price=kw.get("last_price", 3000.0),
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


def _result(price: float) -> ProviderResult:
    return ProviderResult(
        price=price,
        currency="CNY",
        source_platform="Booking",
        platform_code="booking",
        source_url="https://www.booking.com/hotel/jp/hilton-tokyo.html",
    )


def _arun(coro):
    """Run a coroutine in a fresh thread (Playwright's sync API keeps a loop alive on the main thread)."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


def _run(db: Session, watch: PriceWatch, price: float, now: datetime | None = None):
    fake_prov = MagicMock()
    fake_prov.fetch_price = AsyncMock(return_value=_result(price))
    alert = AsyncMock()
    patches = [
        patch.object(sched, "get_provider", return_value=fake_prov),
        patch.object(sched, "dispatch_alert_async", new=alert),
        patch.object(sched, "emit_agent_webhook_async", new=AsyncMock()),
        patch.object(sched, "build_host_verification_request", return_value={"watch_id": watch.id, "urls": []}),
    ]
    if now is not None:

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: D401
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


def _snapshots(db: Session, watch: PriceWatch) -> list[float]:
    return [float(p) for p in db.scalars(select(PriceSnapshot.price).where(PriceSnapshot.watch_id == watch.id))]


# ---------------------------------------------------------------------------
# (1) Scripted-path gates
# ---------------------------------------------------------------------------
def test_scripted_price_below_anchor_floor_is_rejected(mem_db):
    w = _mk_watch(mem_db)
    out, alert = _run(mem_db, w, 500.0)  # < 25% of 3000
    assert out["status"] == "error"
    assert out["reason_code"] == "below_anchor_floor"
    assert out["alert_triggered"] is False
    assert alert.await_count == 0
    assert w.last_price == 3000.0
    assert _snapshots(mem_db, w) == []


def test_scripted_sudden_drop_is_held_then_confirmed_by_refetch(mem_db):
    w = _mk_watch(mem_db)
    t0 = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)

    out1, alert1 = _run(mem_db, w, 1800.0, now=t0)  # -40%
    assert out1["status"] == "needs_double_check"
    assert out1["reason_code"] == "sudden_drop_over_30pct"
    assert out1["alert_triggered"] is False and alert1.await_count == 0
    assert "host_verification_request" in out1
    assert w.last_price == 3000.0  # not persisted yet
    assert _snapshots(mem_db, w) == []
    pending = (w.extra_params or {}).get("pending_scripted_drop")
    assert pending and pending["price"] == 1800.0

    # Becomes due for a re-fetch after the recheck delay even though interval is 240 minutes
    assert not sched._pending_recheck_due(w, t0 + timedelta(minutes=5))
    assert sched._pending_recheck_due(w, t0 + timedelta(minutes=sched._SCRIPTED_RECHECK_MINUTES))

    out2, alert2 = _run(mem_db, w, 1820.0, now=t0 + timedelta(minutes=12))  # same price within 3%
    assert out2["status"] == "ok"
    assert out2["alert_triggered"] is True and alert2.await_count == 1
    assert w.last_price == 1820.0
    assert "pending_scripted_drop" not in (w.extra_params or {})
    assert _snapshots(mem_db, w) == [1820.0]


def test_scripted_pending_drop_not_confirmed_by_different_price(mem_db):
    w = _mk_watch(mem_db)
    t0 = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
    _run(mem_db, w, 1800.0, now=t0)
    out, alert = _run(mem_db, w, 1500.0, now=t0 + timedelta(minutes=12))  # still suspicious, differs >3%
    assert out["status"] == "needs_double_check"
    assert alert.await_count == 0
    assert w.extra_params["pending_scripted_drop"]["price"] == 1500.0
    assert w.last_price == 3000.0


def test_scripted_pending_expires_after_window(mem_db):
    w = _mk_watch(mem_db)
    t0 = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
    _run(mem_db, w, 1800.0, now=t0)
    out, _ = _run(mem_db, w, 1800.0, now=t0 + timedelta(days=2))  # too old to count as confirmation
    assert out["status"] == "needs_double_check"


def test_scripted_normal_price_clears_pending(mem_db):
    w = _mk_watch(mem_db)
    t0 = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
    _run(mem_db, w, 1800.0, now=t0)
    out, _ = _run(mem_db, w, 2900.0, now=t0 + timedelta(minutes=12))
    assert out["status"] == "ok"
    assert w.last_price == 2900.0
    assert "pending_scripted_drop" not in (w.extra_params or {})


def test_scripted_nightly_rate_misread_is_held(mem_db):
    w = _mk_watch(mem_db, check_out="2027-01-13")  # 3 nights, last total 3000
    out, alert = _run(mem_db, w, 1000.0)
    assert out["status"] == "needs_double_check"
    assert out["reason_code"] == "suspected_nightly_rate"
    assert alert.await_count == 0


def test_scripted_small_drop_still_flows_normally(mem_db):
    w = _mk_watch(mem_db, target_price=2850.0)
    out, alert = _run(mem_db, w, 2800.0)
    assert out["status"] == "ok"
    assert out["alert_triggered"] is True  # target hit, no gate involved
    assert alert.await_count == 1
    assert _snapshots(mem_db, w) == [2800.0]


# ---------------------------------------------------------------------------
# (2) DOM distiller card boundaries (headless Chromium; skipped if unavailable)
# ---------------------------------------------------------------------------
_CSS = """<style>
 body{font-family:Arial;margin:0;padding:16px;width:1100px}
 .room-card{display:flex;gap:16px;border:1px solid #ccc;margin:12px 0;padding:12px;min-height:90px}
 .room-left{width:300px}.room-right{flex:1}.rate{border-top:1px solid #eee;padding:8px;min-height:60px}
 .card{border:1px solid #ccc;padding:12px;margin:10px 0;width:900px;min-height:80px}
 table{width:1000px;border-collapse:collapse} td,th{border:1px solid #ccc;padding:10px;height:60px}
</style>"""

_TRIP_TWO_ROOMS = _CSS + """
<div class="room-list">
 <div class="room-card"><div class="room-left"><h3 class="roomName">Deluxe King Room</h3></div>
  <div class="room-right"><div class="rate"><div>Breakfast for 2 · Free cancellation</div>
   <div>CNY 902 avg/night</div><div>Total CNY 3,608 (4 nights, incl. taxes &amp; fees)</div></div></div></div>
 <div class="room-card"><div class="room-left"><h3 class="roomName">Superior Twin Room</h3></div>
  <div class="room-right"><div class="rate"><div>No breakfast · Non-refundable</div>
   <div>CNY 700 avg/night</div><div>Total CNY 2,800 (4 nights, incl. taxes &amp; fees)</div></div></div></div>
</div>"""

_TRIP_MULTI_RATE = _CSS + """
<div class="room-list">
 <div class="room-card"><div class="room-left"><h3 class="roomName">Deluxe King Room</h3><div>1 king bed · 32 m²</div></div>
  <div class="room-right">
   <div class="rate"><div>No breakfast · Non-refundable</div><div>Total CNY 3,200 (4 nights, incl. taxes &amp; fees)</div></div>
   <div class="rate"><div>Breakfast for 2 · Free cancellation</div><div>Total CNY 3,608 (4 nights, incl. taxes &amp; fees)</div></div>
  </div></div>
 <div class="room-card"><div class="room-left"><h3 class="roomName">Superior Twin Room</h3></div>
  <div class="room-right"><div class="rate"><div>Breakfast for 2 · Free cancellation</div><div>Total CNY 2,900 (4 nights, incl. taxes &amp; fees)</div></div></div></div>
</div>"""

_SINGLE_CARD = _CSS + """<div class="card"><h3 class="room-name">Premier Room City View</h3>
 <div>¥ 980 per night</div><div>Total ¥ 3,309 incl. taxes</div><div>Pay at hotel</div></div>"""

_BOOKING_TABLE = _CSS + """<table id="hprt-table"><tbody>
<tr><th rowspan="2" class="hprt-roomtype-icon-link">Deluxe Double Room</th><td><span>CNY 3,200</span></td><td>Non-refundable</td></tr>
<tr><td><span>CNY 3,600</span></td><td>Breakfast included · Free cancellation</td></tr>
<tr><th rowspan="1" class="hprt-roomtype-icon-link">Superior Twin Room</th><td><span>CNY 2,900</span></td><td>Free cancellation</td></tr>
</tbody></table>"""


@pytest.fixture(scope="module")
def chromium_page():
    pw_mod = pytest.importorskip("playwright.sync_api")
    try:
        pw = pw_mod.sync_playwright().start()
        browser = pw.chromium.launch()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"Chromium unavailable: {exc}")
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    yield page
    browser.close()
    pw.stop()


def _distill(page, html: str, keywords: list[str]) -> dict:
    from app.services.price_distiller import build_price_distiller_js

    page.set_content(f"<html><body>{html}</body></html>")
    return page.evaluate(build_price_distiller_js(category="hotel", keywords=keywords, max_cards=10))


def _badges_conflict(card: dict) -> bool:
    b = " | ".join(card.get("badges") or [])
    return "Free cancellation" in b and "Non-refundable" in b


def test_distiller_does_not_merge_sibling_rooms(chromium_page):
    out = _distill(chromium_page, _TRIP_TWO_ROOMS, ["Deluxe King"])
    cards = out["cards"]
    assert len(cards) == 2
    assert "Deluxe King" in cards[0]["title"] and cards[0]["total_prices"] == ["CNY 3,608"]
    assert any("Superior Twin" in c["title"] and c["total_prices"] == ["CNY 2,800"] for c in cards)
    assert not any(_badges_conflict(c) for c in cards)


def test_distiller_splits_rate_rows_and_inherits_room_title(chromium_page):
    out = _distill(chromium_page, _TRIP_MULTI_RATE, ["Deluxe King"])
    cards = out["cards"]
    assert len(cards) == 3
    king = [c for c in cards if "Deluxe King" in c["title"]]
    assert sorted(c["total_prices"][0] for c in king) == ["CNY 3,200", "CNY 3,608"]
    assert all(len(c.get("total_prices") or []) == 1 for c in cards)
    assert not any(_badges_conflict(c) for c in cards)


def test_distiller_single_card_and_booking_table_unchanged(chromium_page):
    single = _distill(chromium_page, _SINGLE_CARD, ["Premier Room"])
    assert len(single["cards"]) == 1
    assert single["cards"][0]["total_prices"] == ["¥ 3,309"]

    table = _distill(chromium_page, _BOOKING_TABLE, ["Deluxe Double"])
    titles = [c["title"] for c in table["cards"]]
    assert len(titles) == 3
    assert titles.count("Deluxe Double Room") == 2 and "Superior Twin Room" in titles


# ---------------------------------------------------------------------------
# (3) Self-healing cache: selector validation, fingerprint relocation, staleness
# ---------------------------------------------------------------------------
_TRIP_TWO_ROOMS_REORDERED = _CSS + """
<div class="room-list">
 <div class="room-card"><div class="room-left"><h3 class="roomName">Superior Twin Room</h3></div>
  <div class="room-right"><div class="rate"><div>Total CNY 2,800 (4 nights, incl. taxes &amp; fees)</div></div></div></div>
 <div class="room-card"><div class="room-left"><h3 class="roomName">Deluxe King Room</h3></div>
  <div class="room-right"><div class="rate"><div>Total CNY 3,608 (4 nights, incl. taxes &amp; fees)</div></div></div></div>
</div>"""


def _distill_hint(page, html: str, keywords: list[str], hint: dict) -> dict:
    from app.services.price_distiller import build_price_distiller_js

    page.set_content(f"<html><body>{html}</body></html>")
    return page.evaluate(build_price_distiller_js(category="hotel", keywords=keywords, max_cards=10, extraction_hint=hint))


def test_cache_selector_trusted_when_anchor_still_matches(chromium_page):
    out = _distill_hint(
        chromium_page,
        _TRIP_TWO_ROOMS_REORDERED,
        [],
        {"card_selector": "div.room-card:nth-of-type(2)", "room_anchor": "Deluxe King Room"},
    )
    assert out["cache_hit"] is True and out["cache_mode"] == "selector"
    assert not out.get("cache_stale")
    assert out["cards"][0]["title"] == "Deluxe King Room" and out["cards"][0]["cache_hit"] is True
    assert out["summary_lines"][0].startswith("[c0 ★CACHE]")


def test_cache_selector_pointing_to_wrong_room_is_relocated(chromium_page):
    out = _distill_hint(
        chromium_page,
        _TRIP_TWO_ROOMS_REORDERED,
        [],
        {"card_selector": "div.room-card:nth-of-type(1)", "room_anchor": "Deluxe King Room"},
    )
    assert out["cache_mode"] == "relocated" and out["cache_stale"] is True and out["cache_healed"] is True
    top = out["cards"][0]
    assert top["title"] == "Deluxe King Room" and top["cache_relocated"] is True
    assert top["total_prices"] == ["CNY 3,608"]
    assert top["fp"].startswith("DIV|room-card")
    assert not any(c.get("cache_hit") and "Superior" in c["title"] for c in out["cards"])


def test_cache_relocation_disambiguates_same_room_rates_by_rate_attributes(chromium_page):
    # The cached selector now points at the no-breakfast rate; the remembered rate is breakfast + free cancel.
    out = _distill_hint(
        chromium_page,
        _TRIP_MULTI_RATE,
        [],
        {
            "card_selector": "div.room-card:nth-of-type(1) div.rate:nth-of-type(1)",
            "room_anchor": "Deluxe King Room",
            "rate_breakfast": True,
            "rate_free_cancel": True,
        },
    )
    assert out["cache_mode"] == "relocated" and out["cache_stale"] is True
    top = out["cards"][0]
    assert top["total_prices"] == ["CNY 3,608"] and top["cache_relocated"] is True


def test_ambiguous_relocation_gives_no_cache_hit(chromium_page):
    # Broken selector + two equally plausible same-room rates and no rate info -> refuse to guess.
    out = _distill_hint(
        chromium_page,
        _TRIP_MULTI_RATE,
        [],
        {"card_selector": "#does-not-exist", "room_anchor": "Deluxe King Room"},
    )
    assert out["cache_hit"] is False
    assert not out.get("cache_mode")
    assert not any(c.get("cache_hit") for c in out["cards"])
    assert len(out["cards"]) == 3  # no 3-card shrink beyond what exists; all rates still returned


def test_hint_sanitization_keeps_fingerprint_and_rate_booleans():
    import json as _json

    from app.services.price_distiller import build_price_distiller_js

    js = build_price_distiller_js(
        extraction_hint={"card_fingerprint": "DIV|rate||>DIV|room-right||", "rate_breakfast": True, "rate_free_cancel": "yes"}
    )
    cfg = _json.loads(js.split("const CFG = ", 1)[1].split(";\n", 1)[0])
    assert cfg["hint"]["card_fingerprint"] == "DIV|rate||>DIV|room-right||"
    assert cfg["hint"]["rate_breakfast"] is True
    assert cfg["hint"]["rate_free_cancel"] is None  # non-bool rejected


def test_record_quote_stores_fingerprint_and_rate_and_invalidates_on_new_selector(mem_db):
    w = _mk_watch(mem_db, check_out="2027-01-11")
    url = "https://www.booking.com/hotel/jp/hilton-tokyo.html"
    with patch.object(sched, "dispatch_alert_async", new=AsyncMock()):
        _arun(
            sched.record_verified_quote(
                mem_db,
                w,
                price=2950.0,
                currency="CNY",
                platform_code="booking",
                source_url=url,
                room_name="Deluxe King Room",
                has_breakfast=True,
                free_cancellation=True,
                nights=1,
                card_selector="div.room-card:nth-of-type(2)",
                card_fingerprint="DIV|room-card||>DIV|room-list||",
            )
        )
        hint = w.extra_params["extraction_hints"]["booking"]
        assert hint["card_fingerprint"] == "DIV|room-card||>DIV|room-list||"
        assert hint["rate_breakfast"] is True and hint["rate_free_cancel"] is True

        _arun(
            sched.record_verified_quote(
                mem_db,
                w,
                price=2940.0,
                currency="CNY",
                platform_code="booking",
                source_url=url,
                room_name="Deluxe King Room",
                nights=1,
                card_selector="div.room-card:nth-of-type(1)",
            )
        )
        hint2 = w.extra_params["extraction_hints"]["booking"]
        assert hint2["card_selector"] == "div.room-card:nth-of-type(1)"
        assert "card_fingerprint" not in hint2  # stale fingerprint dropped with the new selector
        assert "rate_breakfast" not in hint2 and "rate_free_cancel" not in hint2  # unknown this time


def test_verification_brief_merges_strict_filters_into_hint(mem_db):
    from app.services.bricks import DEFAULT_BRICKS_CONFIG

    w = _mk_watch(mem_db, extra_params={"breakfast": True, "free_cancellation": True, "platforms": ["booking"]})
    with patch.object(sched, "load_bricks_config", return_value=DEFAULT_BRICKS_CONFIG):
        brief = sched.build_host_verification_request(w)
    assert '"rate_breakfast": true' in brief["distill_script"]
    assert '"rate_free_cancel": true' in brief["distill_script"]
