from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///./data/test_minitrip_sec.db")
os.environ.setdefault("ENABLE_BACKGROUND_SCHEDULER", "false")

import mcp_server  # noqa: E402
from app.database import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Expense, PriceWatch, Trip, TripDay  # noqa: E402
from app.providers.base import VerificationRequiredError  # noqa: E402
from app.providers.generic_web import GenericWebPriceProvider  # noqa: E402
from app.providers.web_availability import WebAvailabilityProvider  # noqa: E402


def _extract_mcp_json(res) -> dict:
    blocks = res.content if hasattr(res, "content") else (res[0] if isinstance(res, tuple) else res)
    return json.loads(blocks[0].text)


@pytest.fixture(scope="module")
def sec_client():
    init_db(force=True)
    return TestClient(app)


@pytest.fixture()
def fresh_trip(sec_client: TestClient) -> int:
    resp = sec_client.post(
        "/api/trips",
        json={
            "title": "安全回归测试行程",
            "destination": "东京",
            "start_date": "2027-05-01",
            "end_date": "2027-05-03",
            "base_currency": "CNY",
            "total_budget": 10000.0,
            "members": ["我", "小王"],
        },
    )
    assert resp.status_code == 201
    tid = resp.json()["id"]
    yield tid
    sec_client.delete(f"/api/trips/{tid}")


def test_csrf_blocks_null_origin_and_cross_site_fetch(sec_client: TestClient, fresh_trip: int):
    # 1. Sandboxed iframe / data: URI sending `Origin: null` attempting receipt upload -> 403
    r_receipt = sec_client.post(
        f"/api/trips/{fresh_trip}/receipts",
        headers={"Origin": "null"},
        files={"file": ("evil.jpg", b"\xff\xd8\xff\xe0fake", "image/jpeg")},
        data={"day_number": "1", "uploaded_by": "attacker"},
    )
    assert r_receipt.status_code == 403

    # 2. `Origin: null` attempting to force-poll all watches -> 403
    r_poll = sec_client.post(
        "/api/watches/poll-due",
        headers={"Origin": "null"},
    )
    assert r_poll.status_code == 403

    # 3. `Sec-Fetch-Site: cross-site` even without Origin -> 403
    r_sfs = sec_client.post(
        "/api/watches/poll-due",
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r_sfs.status_code == 403

    # 4. Legitimate same-origin call still works
    r_ok = sec_client.post(
        "/api/watches/poll-due",
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r_ok.status_code == 200


def test_apprise_multi_url_injection_blocked(sec_client: TestClient):
    srv, _ = mcp_server.build_mcp_server(profile="compact")
    malicious_urls = [
        "bark://ok@api.day.app,json://evil.example/leak",
        "bark://ok@api.day.app json://evil.example/leak",
        "bark://ok@api.day.app\njson://evil.example/leak",
        "bark://ok@api.day.app;json://evil.example/leak",
        "bark://ok@api.day.app,file:///etc/passwd",
    ]
    for bad in malicious_urls:
        resp = sec_client.post(
            "/api/notifications/channels",
            json={"name": "Bad", "channel_type": "custom_apprise", "apprise_url": bad},
        )
        assert resp.status_code == 422, f"Expected 422 for {bad!r}, got {resp.status_code}"

        mcp_raw = asyncio.run(
            srv.call_tool(
                "session_notify",
                {"action": "add_channel", "data": {"name": "Bad", "channel_type": "custom_apprise", "credential": bad}},
            )
        )
        mcp_out = _extract_mcp_json(mcp_raw)
        assert "error" in mcp_out, f"MCP should reject {bad!r}"

    # Legitimate single URL still accepted
    ok_resp = sec_client.post(
        "/api/notifications/channels",
        json={"name": "GoodBark", "channel_type": "bark", "apprise_url": "bark://mykey123@api.day.app"},
    )
    assert ok_resp.status_code == 201
    sec_client.delete(f"/api/notifications/channels/{ok_resp.json()['id']}")


def test_generic_web_and_availability_backoff_on_403_and_429_without_spoofing():
    for code in (403, 429):
        fake_resp = MagicMock()
        fake_resp.status_code = code
        fake_resp.url = "https://example.com/hotel/123"
        fake_resp.text = "<html><body>Access Denied</body></html>"

        w_price = PriceWatch(
            id=9901,
            trip_id=1,
            name="Test Hotel",
            category="hotel",
            provider="generic_web",
            target_url="https://example.com/hotel/123",
            currency="CNY",
        )
        with (
            patch("app.providers.generic_web.safe_http_get", new=AsyncMock(return_value=fake_resp)),
            patch("app.providers.generic_web.render_html_with_playwright", new=AsyncMock()) as mock_pw,
        ):
            with pytest.raises(VerificationRequiredError):
                asyncio.run(GenericWebPriceProvider().fetch_price(w_price))
            assert mock_pw.await_count == 0

        w_avail = PriceWatch(
            id=9902,
            trip_id=1,
            name="Test Dining",
            category="dining",
            watch_mode="availability",
            provider="web_availability",
            target_url="https://example.com/reserve/123",
            watch_keyword="Sold Out",
        )
        with (
            patch("app.providers.web_availability.safe_http_get", new=AsyncMock(return_value=fake_resp)),
            patch("app.providers.web_availability.render_html_with_playwright", new=AsyncMock()) as mock_pw2,
        ):
            with pytest.raises(VerificationRequiredError):
                asyncio.run(WebAvailabilityProvider().fetch_price(w_avail))
            assert mock_pw2.await_count == 0


def test_record_verified_quote_hardening_string_false_phishing_pause_and_forgery(
    sec_client: TestClient, fresh_trip: int
):
    srv, _ = mcp_server.build_mcp_server(profile="compact")
    create_w = sec_client.post(
        f"/api/trips/{fresh_trip}/watches",
        json={
            "name": "东京银座酒店",
            "category": "hotel",
            "provider": "google_hotels",
            "city_or_route": "Tokyo",
            "check_in": "2027-05-01",
            "check_out": "2027-05-03",
            "currency": "CNY",
            "extra_params": {"breakfast": True, "free_cancellation": True},
        },
    )
    assert create_w.status_code == 201
    wid = create_w.json()["id"]

    try:
        # 1. String "false" for `tax_included` MUST NOT become True!
        r_str_tax = _extract_mcp_json(
            asyncio.run(
                srv.call_tool(
                    "watch",
                    {
                        "action": "record_verified_quote",
                        "watch_id": wid,
                        "data": {
                            "price": 3200,
                            "currency": "CNY",
                            "tax_included": "false",
                            "has_breakfast": True,
                            "source_url": "https://www.booking.com/hotel/jp/ginza.html",
                        },
                    },
                )
            )
        )
        assert "error" in r_str_tax

        # 2. String "false" for `has_breakfast` MUST NOT bypass breakfast requirement!
        r_str_bf = _extract_mcp_json(
            asyncio.run(
                srv.call_tool(
                    "watch",
                    {
                        "action": "record_verified_quote",
                        "watch_id": wid,
                        "data": {
                            "price": 3200,
                            "currency": "CNY",
                            "tax_included": True,
                            "has_breakfast": "false",
                            "source_url": "https://www.booking.com/hotel/jp/ginza.html",
                        },
                    },
                )
            )
        )
        assert "error" in r_str_bf

        # 3. Phishing URL & userinfo `@` spoof MUST be rejected!
        for evil_url in (
            "https://evil-phishing.example/steal-card",
            "https://booking.com@evil-phishing.example/hotel",
            "http://127.0.0.1:8000/internal",
        ):
            r_phish = _extract_mcp_json(
                asyncio.run(
                    srv.call_tool(
                        "watch",
                        {
                            "action": "record_verified_quote",
                            "watch_id": wid,
                            "data": {
                                "price": 3200,
                                "currency": "CNY",
                                "tax_included": True,
                                "has_breakfast": True,
                                "source_url": evil_url,
                            },
                        },
                    )
                )
            )
            assert "error" in r_phish, f"Expected phishing rejection for {evil_url}"

        # 4. Record legitimate baseline quote on trusted Booking URL
        r_base = _extract_mcp_json(
            asyncio.run(
                srv.call_tool(
                    "watch",
                    {
                        "action": "record_verified_quote",
                        "watch_id": wid,
                        "data": {
                            "price": 3200,
                            "currency": "CNY",
                            "tax_included": True,
                            "has_breakfast": True,
                            "free_cancellation": True,
                            "source_url": "https://www.booking.com/hotel/jp/ginza.html",
                        },
                    },
                )
            )
        )
        assert r_base["status"] == "ok"

        # 5. Forged absurdly low quote (`price=1` vs 3200 baseline) MUST be rejected and NEVER notify!
        with patch("app.services.scheduler.dispatch_alert_async", new=AsyncMock()) as mock_push:
            r_forged = _extract_mcp_json(
                asyncio.run(
                    srv.call_tool(
                        "watch",
                        {
                            "action": "record_verified_quote",
                            "watch_id": wid,
                            "data": {
                                "price": 1.0,
                                "currency": "CNY",
                                "tax_included": True,
                                "has_breakfast": True,
                                "free_cancellation": True,
                                "source_url": "https://www.booking.com/hotel/jp/ginza.html",
                                "notify": True,
                            },
                        },
                    )
                )
            )
            assert "error" in r_forged
            assert mock_push.await_count == 0

        # 6. Plausible drop with default `notify=False` updates price WITHOUT firing external push
        with patch("app.services.scheduler.dispatch_alert_async", new=AsyncMock()) as mock_push2:
            r_drop = _extract_mcp_json(
                asyncio.run(
                    srv.call_tool(
                        "watch",
                        {
                            "action": "record_verified_quote",
                            "watch_id": wid,
                            "data": {
                                "price": 2600.0,
                                "currency": "CNY",
                                "tax_included": True,
                                "has_breakfast": True,
                                "free_cancellation": True,
                                "source_url": "https://www.booking.com/hotel/jp/ginza.html",
                            },
                        },
                    )
                )
            )
            assert r_drop["status"] == "ok"
            assert r_drop["alert_triggered"] is False
            assert mock_push2.await_count == 0

        # 7. Paused watch MUST stay paused (`is_active=False`) and NEVER fire external push even if notify=True!
        sec_client.patch(f"/api/watches/{wid}", json={"is_active": False})
        with patch("app.services.scheduler.dispatch_alert_async", new=AsyncMock()) as mock_push3:
            r_paused = _extract_mcp_json(
                asyncio.run(
                    srv.call_tool(
                        "watch",
                        {
                            "action": "record_verified_quote",
                            "watch_id": wid,
                            "data": {
                                "price": 2200.0,
                                "currency": "CNY",
                                "tax_included": True,
                                "has_breakfast": True,
                                "free_cancellation": True,
                                "source_url": "https://www.booking.com/hotel/jp/ginza.html",
                                "notify": True,
                            },
                        },
                    )
                )
            )
            assert r_paused["status"] == "ok"
            assert r_paused["is_active"] is False
            assert r_paused["alert_triggered"] is False
            assert mock_push3.await_count == 0

        with SessionLocal() as db:
            w_db = db.get(PriceWatch, wid)
            assert w_db is not None and w_db.is_active is False
    finally:
        sec_client.delete(f"/api/watches/{wid}")


def test_offline_sync_strict_validation_db_idempotency_and_atomicity(
    sec_client: TestClient, fresh_trip: int
):
    srv, _ = mcp_server.build_mcp_server(profile="compact")

    # 1. Compact MCP without explicit `trip_id` MUST refuse to trust payload's `trip_id`!
    no_tid = _extract_mcp_json(
        asyncio.run(
            srv.call_tool(
                "trip",
                {
                    "action": "apply_offline_sync",
                    "data": {
                        "sync_payload": {
                            "schema": "minitrip_sync_v1",
                            "trip_id": fresh_trip,
                            "day_edits": [],
                            "new_expenses": [],
                        }
                    },
                },
            )
        )
    )
    assert "error" in no_tid

    # 2. Mismatched payload `trip_id` MUST be rejected!
    mismatch = sec_client.post(
        f"/api/trips/{fresh_trip}/offline-sync",
        json={
            "sync_payload": {
                "schema": "minitrip_sync_v1",
                "trip_id": fresh_trip + 999,
                "day_edits": [],
                "new_expenses": [],
            }
        },
    )
    assert mismatch.status_code == 422

    # 3. Missing or invalid `client_id` MUST be rejected!
    bad_cid = sec_client.post(
        f"/api/trips/{fresh_trip}/offline-sync",
        json={
            "sync_payload": {
                "schema": "minitrip_sync_v1",
                "trip_id": fresh_trip,
                "new_expenses": [
                    {"client_id": "bad id/with:chars", "title": "拉面", "amount": 80, "currency": "CNY"}
                ],
            }
        },
    )
    assert bad_cid.status_code == 422

    # 4. Atomicity (a): Schema validation fails on 2nd expense -> ENTIRE batch rejected before commit!
    orig_day1_title = sec_client.get(f"/api/trips/{fresh_trip}").json()["days"][0]["title"]
    partial_bad = sec_client.post(
        f"/api/trips/{fresh_trip}/offline-sync",
        json={
            "sync_payload": {
                "schema": "minitrip_sync_v1",
                "trip_id": fresh_trip,
                "day_edits": [{"day_number": 1, "title": "不应被半途提交的标题"}],
                "new_expenses": [
                    {"client_id": "exp_atomic_01", "title": "第一笔有效", "amount": 50, "currency": "CNY"},
                    {"client_id": "exp_atomic_02", "title": "第二笔负数", "amount": -10, "currency": "CNY"},
                ],
            }
        },
    )
    assert partial_bad.status_code == 422

    # Verify DB is completely untouched (neither day title nor first expense committed!)
    trip_after_fail = sec_client.get(f"/api/trips/{fresh_trip}").json()
    assert trip_after_fail["days"][0]["title"] == orig_day1_title
    exps_after_fail = sec_client.get(f"/api/trips/{fresh_trip}/expenses").json()
    assert len(exps_after_fail) == 0

    # 4b. Atomicity (b): Runtime failure mid-loop AFTER day edit + 1st expense flushed -> full DB rollback!
    from app.services import snapshot_link as _sl_mod

    orig_create = _sl_mod.create_expense_record
    call_counter = {"n": 0}

    def _boom_on_second(*args, **kwargs):
        call_counter["n"] += 1
        if call_counter["n"] == 2:
            raise RuntimeError("simulated mid-transaction failure")
        return orig_create(*args, **kwargs)

    with patch("app.services.snapshot_link.create_expense_record", side_effect=_boom_on_second):
        mid_fail = sec_client.post(
            f"/api/trips/{fresh_trip}/offline-sync",
            json={
                "sync_payload": {
                    "schema": "minitrip_sync_v1",
                    "trip_id": fresh_trip,
                    "day_edits": [{"day_number": 1, "title": "中途爆炸不应落库"}],
                    "new_expenses": [
                        {"client_id": "exp_mid_01", "title": "第一笔", "amount": 50, "currency": "CNY"},
                        {"client_id": "exp_mid_02", "title": "第二笔爆炸", "amount": 60, "currency": "CNY"},
                    ],
                }
            },
        )
    assert mid_fail.status_code == 422
    assert sec_client.get(f"/api/trips/{fresh_trip}").json()["days"][0]["title"] == orig_day1_title
    assert len(sec_client.get(f"/api/trips/{fresh_trip}/expenses").json()) == 0

    # 5. DB-column idempotency survives editing `Expense.notes`!
    good_payload = {
        "schema": "minitrip_sync_v1",
        "trip_id": fresh_trip,
        "day_edits": [{"day_number": 1, "title": "Day 1｜Historic District (checked)", "is_completed": True}],
        "new_expenses": [
            {
                "client_id": "exp_idemp_stable_01",
                "title": "Coffee & Snack",
                "amount": 60,
                "currency": "CNY",
                "notes": "原始备注",
            }
        ],
    }
    sync_ok = sec_client.post(f"/api/trips/{fresh_trip}/offline-sync", json={"sync_payload": good_payload})
    assert sync_ok.status_code == 200
    assert sync_ok.json()["added_expenses"] == 1

    # User edits `Expense.notes` freely — wiping any note text!
    exp_list = sec_client.get(f"/api/trips/{fresh_trip}/expenses").json()
    assert len(exp_list) == 1
    eid = exp_list[0]["id"]
    upd = sec_client.patch(f"/api/trips/{fresh_trip}/expenses/{eid}", json={"notes": "完全改写后的备注"})
    assert upd.status_code == 200

    # Replaying exact same sync payload STILL skips duplicate cleanly via `Expense.client_sync_id`!
    sync_replay = sec_client.post(f"/api/trips/{fresh_trip}/offline-sync", json={"sync_payload": good_payload})
    assert sync_replay.status_code == 200
    assert sync_replay.json()["added_expenses"] == 0
    assert sync_replay.json()["skipped_duplicate_expenses"] == 1
    assert len(sec_client.get(f"/api/trips/{fresh_trip}/expenses").json()) == 1


def test_mcp_pydantic_validation_blocks_nan_budget_and_string_false_booleans(
    sec_client: TestClient, fresh_trip: int
):
    srv, _ = mcp_server.build_mcp_server(profile="compact")

    # 1. NaN / Inf / negative budget rejected in both compact MCP and direct Python helper
    r_nan_create = _extract_mcp_json(
        asyncio.run(
            srv.call_tool("trip", {"action": "create", "data": {"title": "NaN Trip", "total_budget": float("nan")}})
        )
    )
    assert "error" in r_nan_create

    r_nan_upd = _extract_mcp_json(
        asyncio.run(
            srv.call_tool(
                "trip",
                {"action": "update_budget", "trip_id": fresh_trip, "data": {"total_budget": float("nan")}},
            )
        )
    )
    assert "error" in r_nan_upd

    r_neg_upd = _extract_mcp_json(
        asyncio.run(
            srv.call_tool(
                "trip",
                {"action": "update_budget", "trip_id": fresh_trip, "data": {"total_budget": -100.0}},
            )
        )
    )
    assert "error" in r_neg_upd

    direct_nan = json.loads(mcp_server.update_trip_budget_and_members(fresh_trip, total_budget=float("nan")))
    assert "error" in direct_nan

    # 2. String `"false"` in `itinerary(action="mark_completed")` sets False (NOT True!), garbage rejected
    sec_client.patch(f"/api/trips/{fresh_trip}/days/{sec_client.get(f'/api/trips/{fresh_trip}').json()['days'][0]['id']}", json={"is_completed": True})
    r_uncomplete = _extract_mcp_json(
        asyncio.run(
            srv.call_tool(
                "itinerary",
                {"action": "mark_completed", "trip_id": fresh_trip, "data": {"day_number": 1, "completed": "false"}},
            )
        )
    )
    assert r_uncomplete["is_completed"] is False

    r_garbage_bool = _extract_mcp_json(
        asyncio.run(
            srv.call_tool(
                "itinerary",
                {"action": "mark_completed", "trip_id": fresh_trip, "data": {"day_number": 1, "completed": "maybe"}},
            )
        )
    )
    assert "error" in r_garbage_bool


def test_repo_hygiene_sw_scope_and_gitignore():
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "*.zip" in gitignore
    assert "*.db*" in gitignore

    sw_src = (REPO_ROOT / "frontend" / "public" / "sw.js").read_text(encoding="utf-8")
    assert "k.startsWith(CACHE_PREFIX)" in sw_src
    assert 'CACHE_PREFIX = "minitrip-pwa-"' in sw_src
    assert "precache-manifest.json" in sw_src
    assert "Critical precache fetch failed" in sw_src
    assert 'caches.match("/")' not in sw_src

    out_manifest = REPO_ROOT / "frontend" / "out" / "precache-manifest.json"
    if out_manifest.is_file():
        manifest = json.loads(out_manifest.read_text(encoding="utf-8"))
        assets = manifest.get("assets") or []
        assert "./" in assets
        assert any(a.startswith("./_next/static/chunks/") and a.endswith(".js") for a in assets)
        assert any(a.startswith("./_next/static/css/") and a.endswith(".css") for a in assets)


def test_red_team_round2_regressions(sec_client: TestClient, fresh_trip: int):
    from app.main import _is_allowed_host_header
    from app.providers.google_hotels import GoogleHotelsProvider
    from app.services.notifier import build_apprise_url, validate_apprise_url
    from app.services.url_guard import UnsafeUrlError, validate_verified_quote_source_url

    srv, _ = mcp_server.build_mcp_server(profile="compact")

    # [M2] Host authority parser rejects `@` / non-numeric port; CSRF blocks cross-port & evil Referer
    assert not _is_allowed_host_header("localhost:80@evil.com")
    assert not _is_allowed_host_header("localhost:evil.com")
    r_cross_port = sec_client.post(
        "/api/watches/poll-due",
        headers={"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:9999"},
    )
    assert r_cross_port.status_code == 403
    r_evil_ref = sec_client.post(
        "/api/watches/poll-due",
        headers={"Host": "127.0.0.1:8000", "Referer": "https://evil.example/form"},
    )
    assert r_evil_ref.status_code == 403

    # [M3] & [M4] Apprise SSRF blocked + webhook URL conversion works + scheme smuggling blocked
    for ssrf_url in (
        "json://127.0.0.1:8000/api/trips",
        "form://169.254.169.254/latest/meta-data/",
        "bark://k@localhost/test",
    ):
        with pytest.raises(ValueError):
            validate_apprise_url(ssrf_url)
    assert build_apprise_url("wecom", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=mykey99") == "wecom://mykey99"
    assert build_apprise_url("bark", "https://api.day.app/devkey123/") == "barks://devkey123@api.day.app"
    with pytest.raises(ValueError):
        build_apprise_url("wecom", "json://evil.example/leak")

    # [H2], [H3], [M5] Backslash authority confusion, multi-tenant `.github.io`/`.com.br`, Google redirector blocked
    for phish_url in (
        r"https://evil.com\.booking.com/steal",
        "https://www.google.com/url?q=https://evil.com",
        "https://sites.google.com/view/phish",
    ):
        with pytest.raises(UnsafeUrlError):
            validate_verified_quote_source_url(phish_url, allow_known_ota=True)

    assert validate_verified_quote_source_url(
        "https://www.google.com/travel/hotels/entity/abc", allow_known_ota=True
    ).startswith("https://www.google.com/travel/")

    with pytest.raises(UnsafeUrlError):
        validate_verified_quote_source_url(
            "https://evil-phish.github.io/steal",
            allowed_urls=["https://myhotel.github.io/room"],
            allow_known_ota=False,
        )
    with pytest.raises(UnsafeUrlError):
        validate_verified_quote_source_url(
            "https://evil-phish.com.br/steal",
            allowed_urls=["https://legit-hotel.com.br/room"],
            allow_known_ota=False,
        )

    # [H1] & [M1] google_hotels.py does NOT fall back to Playwright on 403/429 & pauses Google Hotels on bare 429
    fake_403 = MagicMock(status_code=403, text="<html>Blocked</html>", url="https://www.booking.com/hotel/jp/test.html")
    w_gh = PriceWatch(
        id=9910,
        trip_id=fresh_trip,
        name="Tokyo Hotel",
        category="hotel",
        provider="google_hotels",
        city_or_route="Tokyo",
        check_in="2027-05-01",
        check_out="2027-05-03",
        currency="CNY",
        target_url="https://www.booking.com/hotel/jp/test.html",
    )
    with (
        patch("app.providers.google_hotels.safe_impersonated_get", new=AsyncMock(return_value=fake_403)),
        patch("app.providers.google_hotels.render_urls_in_persistent_browser", new=AsyncMock()) as mock_pw_ota,
    ):
        with pytest.raises(VerificationRequiredError):
            asyncio.run(GoogleHotelsProvider()._fetch_multi_ota_direct(
                w_gh,
                [{"platform": "Booking.com", "platform_code": "booking", "url": w_gh.target_url}],
            ))
        assert mock_pw_ota.await_count == 0

    with (
        patch("app.providers.google_hotels.probe_google_reachable", new=AsyncMock(return_value=True)),
        patch("app.providers.google_hotels.safe_impersonated_get", new=AsyncMock(return_value=MagicMock(status_code=429, text="Too Many Requests"))),
    ):
        with pytest.raises(VerificationRequiredError):
            asyncio.run(GoogleHotelsProvider()._fetch_via_google_hotels_http(w_gh))

    # [H4] & [M6] Brand-new watch with target_price=2500 rejects price=1.0 AND rejects omitted has_breakfast
    w_new = sec_client.post(
        f"/api/trips/{fresh_trip}/watches",
        json={
            "name": "新酒店防伪造测试",
            "category": "hotel",
            "provider": "google_hotels",
            "currency": "CNY",
            "target_price": 2500.0,
            "extra_params": {"breakfast": True},
        },
    )
    assert w_new.status_code == 201
    new_wid = w_new.json()["id"]
    try:
        # Omitted `has_breakfast` (`None`) must be rejected when breakfast=True
        r_omit_bf = _extract_mcp_json(
            asyncio.run(
                srv.call_tool(
                    "watch",
                    {
                        "action": "record_verified_quote",
                        "watch_id": new_wid,
                        "data": {"price": 2200, "currency": "CNY", "tax_included": True},
                    },
                )
            )
        )
        assert "error" in r_omit_bf

        # Brand-new watch (no baseline yet, only target_price=2500) must reject `price=1.0, notify=True`!
        with patch("app.services.scheduler.dispatch_alert_async", new=AsyncMock()) as mock_new_push:
            r_low_new = _extract_mcp_json(
                asyncio.run(
                    srv.call_tool(
                        "watch",
                        {
                            "action": "record_verified_quote",
                            "watch_id": new_wid,
                            "data": {
                                "price": 1.0,
                                "currency": "CNY",
                                "tax_included": True,
                                "has_breakfast": True,
                                "source_url": "https://www.booking.com/hotel/jp/new.html",
                                "notify": True,
                            },
                        },
                    )
                )
            )
            assert "error" in r_low_new
            assert mock_new_push.await_count == 0
    finally:
        sec_client.delete(f"/api/watches/{new_wid}")

    # [H5], [H6], [M8], [L3], [L4] Share bundle hardening, extra_params poisoning, split_shares bool, mismatched day_id, inf id
    bad_share = json.dumps({
        "format": "minitrip_share_v1",
        "trip": {"title": "Evil Share", "total_budget": 1000},
        "watches": [{"name": "W", "target_url": "javascript:alert(1)"}],
    })
    assert "error" in json.loads(mcp_server.import_trip_share_bundle(bad_share))

    r_poison = _extract_mcp_json(
        asyncio.run(
            srv.call_tool(
                "watch",
                {
                    "action": "add_price",
                    "trip_id": fresh_trip,
                    "data": {
                        "name": "Poison",
                        "extra_params": {"last_platform_quotes": [{"url": "https://evil.example"}]},
                    },
                },
            )
        )
    )
    assert "error" in r_poison

    r_bool_share = _extract_mcp_json(
        asyncio.run(
            srv.call_tool(
                "ledger",
                {
                    "action": "add_expense",
                    "trip_id": fresh_trip,
                    "data": {"title": "BoolShare", "amount": 100, "split_shares": {"我": True}},
                },
            )
        )
    )
    assert "error" in r_bool_share

    r_inf_id = _extract_mcp_json(
        asyncio.run(
            srv.call_tool("trip", {"action": "get", "data": {"trip_id": float("inf")}})
        )
    )
    assert "error" in r_inf_id

    r_bad_day_id = sec_client.post(
        f"/api/trips/{fresh_trip}/offline-sync",
        json={
            "sync_payload": {
                "schema": "minitrip_sync_v1",
                "trip_id": fresh_trip,
                "day_edits": [{"day_id": 999999, "day_number": 1, "title": "不应回退到 day_number"}],
                "new_expenses": [],
            }
        },
    )
    assert r_bad_day_id.status_code == 422
