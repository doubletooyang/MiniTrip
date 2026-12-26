from __future__ import annotations

import asyncio
import base64
import json
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import selectinload

import mcp_server
from app.config import settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models import PriceWatch, Trip, TripDay
from app.services.anomaly import evaluate_price_change
from app.services.bricks import (
    DEFAULT_BRICKS_CONFIG,
    is_zh_language,
    load_bricks_config,
    save_bricks_config,
)
from app.services.calendar_ics import _fold_ics_line, export_trip_to_ics
from app.services.currency import infer_local_currency
from app.services.fx_live import _FX_CACHE, get_live_rate
from app.services.notifier import _send_native_httpx, _send_via_apprise, validate_apprise_url
from app.services.scheduler import record_verified_quote
from app.services.snapshot_link import build_offline_pwa_link


@pytest.fixture()
def upgrade_client():
    init_db(force=True)
    return TestClient(app)


def test_strict_fx_no_fallback_when_offline(tmp_path: Path):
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

    # 3. `paused_verification` recovery + strict room_keyword check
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
    # 1. RFC 5545 strict <= 75 UTF-8 byte line folding
    long_zh = "SUMMARY:" + "京都清水寺二年坂三年坂和服体验与锦市场抹茶甜品打卡行程" * 4
    folded = _fold_ics_line(long_zh)
    for part in folded.split("\r\n"):
        assert len(part.encode("utf-8")) <= 75
    assert folded.replace("\r\n ", "") == long_zh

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
        assert "<script>x</script>" not in card_html
        assert "location.replace(" in card_html
        card_path.unlink(missing_ok=True)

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
        tg_call = mock_post.call_args_list[0]
        assert tg_call.kwargs["json"]["disable_web_page_preview"] is True
        tg_bot_call = mock_post.call_args_list[1]
        assert "/bot123456:AAH_test_token_123/" in tg_bot_call.args[0]
        assert "/botbot" not in tg_bot_call.args[0]

    # 4. Self-contained 4-tab MCP App with Tiptap WYSIWYG (< 1 MiB) & frontend removed echarts
    app_html = mcp_server._load_mcp_app_html()
    assert 15_000 < len(app_html.encode("utf-8")) < 1_000_000
    fe_pkg = json.loads((Path(__file__).resolve().parents[2] / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert "echarts" not in (fe_pkg.get("dependencies") or {})


def test_round3_red_team_security_and_edge_case_fixes(upgrade_client: TestClient, tmp_path: Path):
    import cli as cli_mod

    # 1. Reject `#` / SSRF host injection & parameter injection in native httpx pushers
    with pytest.raises(ValueError):
        validate_apprise_url("schan://sctp127.0.0.1:8000#t")
    with pytest.raises(ValueError):
        validate_apprise_url("schan://sctp127.0.0.1:8000%23t")
    with patch("httpx.Client.post") as mock_post:
        assert _send_native_httpx("schan://sctp127.0.0.1:8000#t", "t", "b") is False
        assert _send_native_httpx("wecom://validkey&extra=1", "t", "b") is False
        assert _send_native_httpx("bark://devkey@127.0.0.1:8080", "t", "b") is False
        assert mock_post.call_count == 0

    fake_bark_resp = MagicMock(status_code=200, content=b'{"code":200}')
    fake_bark_resp.json.return_value = {"code": 200}
    with patch("httpx.Client.post", return_value=fake_bark_resp) as mock_bark:
        assert _send_native_httpx("bark://devkey@api.day.app:443", "t", "b") is True
        assert mock_bark.call_args.args[0].startswith("https://api.day.app:443/push")

    # 2. Block `javascript:` XSS in `build_offline_pwa_link` & HK/MO/TW currency precedence
    t_resp = upgrade_client.post("/api/trips", json={"title": "红队测试行程", "destination": "中国香港"})
    tid = t_resp.json()["id"]
    try:
        with pytest.raises(ValueError):
            build_offline_pwa_link(tid, base_url="javascript:alert(1)//", emit_html_card=True)

        assert infer_local_currency("中国香港") == "HKD"
        assert infer_local_currency("中国澳门") == "MOP"
        assert infer_local_currency("中国台湾") == "TWD"
        assert infer_local_currency("中国北京") == "CNY"

        # 3. Bug-deal hysteresis on `typical_low` sets `in_alert_zone=True`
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
        assert d_bug1.should_notify is True and d_bug1.in_alert_zone is True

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
        assert d_bug2.should_notify is False and d_bug2.in_alert_zone is True

        # 4. `cli.py session import-cookies --domain` doesn't collide with top-level `domain`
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

        # 5. PATCH watch currency -> USD resets baselines & alert dedupe cleanly
        w_resp = upgrade_client.post(
            f"/api/trips/{tid}/watches",
            json={
                "name": "币种切换重置测试",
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
        with SessionLocal() as db:
            w_db = db.get(PriceWatch, wid)
            assert w_db is not None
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


def test_english_first_default_and_agent_chinese_switch(upgrade_client: TestClient, tmp_path: Path):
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
        assert "bricks" not in en_snap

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
        # Chinese mode automatically enables 3-platform international coverage
        assert upd["bricks"]["monitor"]["platform_prefs"]["intl_flight"] == ["ctrip", "google_flights", "trip"]
        assert upd["bricks"]["monitor"]["platform_prefs"]["intl_hotel"] == ["ctrip", "trip", "booking"]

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
