"""Regression tests for browser_session, http_client, url_guard, and notifier hardening.

Zero real network calls and isolated in-memory SQLite DB only.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import AlertLog, Base, NotificationChannel
from app.services import browser_session as bs
from app.services import http_client as hc
from app.services import notifier as nf
from app.services import url_guard as ug


# ---------------------------------------------------------------------------
# browser_session.py
# ---------------------------------------------------------------------------
def test_detect_verification_page_ignores_script_and_hidden_markers():
    normal_with_script = (
        "<html><head><title>Hilton Tokyo</title>"
        "<script src='https://www.google.com/recaptcha/api.js'>var captcha='ok';</script></head>"
        "<body><div id='px-captcha' style='display:none'></div>"
        "<p>Deluxe King Room CNY 3,200 total including taxes and fees.</p></body></html>"
    )
    assert bs.detect_verification_page(normal_with_script, 200) is False

    long_page_mentioning_captcha = (
        "<html><body><p>" + ("Great hotel near Shinjuku station. " * 120) + " No captcha needed.</p></body></html>"
    )
    assert bs.detect_verification_page(long_page_mentioning_captcha, 200) is False
    assert bs.detect_verification_page(long_page_mentioning_captcha, 403) is True

    visible_widget = "<html><body><div class='geetest_panel'>请拖动滑块</div></body></html>"
    assert bs.detect_verification_page(visible_widget, 200) is True

    short_challenge = "<html><head><title>Just a moment</title></head><body>Verify you are human</body></html>"
    assert bs.detect_verification_page(short_challenge, 200) is True


def test_politeness_staggers_same_host_but_not_different_hosts():
    bs._HOST_NEXT_SLOT.clear()
    d1 = bs._reserve_host_slot("https://www.booking.com/a", now=100.0, interval=3.0)
    d2 = bs._reserve_host_slot("https://booking.com/b", now=100.5, interval=3.0)
    d3 = bs._reserve_host_slot("https://www.agoda.com/a", now=100.5, interval=3.0)
    assert d1 == 0.0
    assert d2 == pytest.approx(2.5)
    assert d3 == 0.0
    bs._HOST_NEXT_SLOT.clear()


def test_adaptive_wait_exits_early_when_content_ready():
    page = MagicMock()
    page.wait_for_function = AsyncMock(return_value=True)
    page.wait_for_timeout = AsyncMock()
    asyncio.run(bs._adaptive_wait_for_content(page, 4000))
    assert page.wait_for_function.await_count == 1
    page.wait_for_timeout.assert_awaited_once_with(350)


def test_browser_slot_concurrency_and_persistent_serialization(monkeypatch):
    monkeypatch.setenv(bs.BROWSER_CONCURRENCY_ENV, "2")
    bs._loop_primitives.clear()

    async def _run():
        active = 0
        peak_ephemeral = 0

        async def _ephemeral():
            nonlocal active, peak_ephemeral
            async with bs._browser_slot(uses_persistent_profile=False):
                active += 1
                peak_ephemeral = max(peak_ephemeral, active)
                await asyncio.sleep(0.03)
                active -= 1

        await asyncio.gather(_ephemeral(), _ephemeral())

        p_active = 0
        peak_persistent = 0

        async def _persistent():
            nonlocal p_active, peak_persistent
            async with bs._browser_slot(uses_persistent_profile=True):
                p_active += 1
                peak_persistent = max(peak_persistent, p_active)
                await asyncio.sleep(0.03)
                p_active -= 1

        await asyncio.gather(_persistent(), _persistent())
        return peak_ephemeral, peak_persistent

    eph, pers = asyncio.run(_run())
    assert eph == 2
    assert pers == 1


# ---------------------------------------------------------------------------
# url_guard.py
# ---------------------------------------------------------------------------
def test_peer_ip_check_blocks_rebinding_when_direct_and_allows_via_proxy():
    with pytest.raises(ug.UnsafeUrlError):
        ug.assert_peer_ip_allowed("127.0.0.1", "https://rebind.example/", allow_private=False, has_proxy=False)
    with pytest.raises(ug.UnsafeUrlError):
        ug.assert_peer_ip_allowed("169.254.169.254", "https://rebind.example/", allow_private=False, has_proxy=False)
    # Public IP passes
    ug.assert_peer_ip_allowed("93.184.216.34", "https://example.com/", allow_private=False, has_proxy=False)
    # Local proxy peer passes when proxy is configured
    ug.assert_peer_ip_allowed("127.0.0.1", "https://example.com/", allow_private=False, has_proxy=True)


def test_pinned_dns_backend_connects_to_validated_ip_and_blocks_private():
    inner = MagicMock()
    inner.connect_tcp = AsyncMock(return_value="stream")
    backend = ug._PinnedDNSBackend(inner)

    fake_pub = [(2, 1, 6, "", ("93.184.216.34", 443))]
    with patch("app.services.url_guard.socket.getaddrinfo", return_value=fake_pub):
        res = asyncio.run(backend.connect_tcp("example.com", 443))
    assert res == "stream"
    assert inner.connect_tcp.call_args.args[0] == "93.184.216.34"

    fake_priv = [(2, 1, 6, "", ("127.0.0.1", 443))]
    with patch("app.services.url_guard.socket.getaddrinfo", return_value=fake_priv):
        with pytest.raises(ug.UnsafeUrlError):
            asyncio.run(backend.connect_tcp("rebind.example", 443))


# ---------------------------------------------------------------------------
# http_client.py
# ---------------------------------------------------------------------------
def test_http_client_retry_policy_and_body_cap():
    assert hc._retry_delay_for_status(503, {}, "Upstream busy", 0) is not None
    assert hc._retry_delay_for_status(429, {"retry-after": "2"}, "Slow down", 0) >= 2.0
    assert hc._retry_delay_for_status(429, {"retry-after": "3600"}, "Slow down", 0) is None
    assert hc._retry_delay_for_status(404, {}, "Not found", 0) is None
    assert hc._retry_delay_for_status(503, {"cf-mitigated": "challenge"}, "Checking browser", 0) is None

    # Size cap enforced
    big = SimpleNamespace(url="https://example.com/", status_code=200, text="x", content=b"x" * 100, headers={})
    with pytest.raises(hc.ResponseTooLargeError):
        hc._response_tuple(big, "https://example.com/", cap=50)


def test_safe_impersonated_get_reuses_one_session_across_redirects_and_retries():
    created_sessions: list[object] = []

    class _FakeResp:
        def __init__(self, url, status, text="", headers=None, primary_ip="93.184.216.34"):
            self.url = url
            self.status_code = status
            self.text = text
            self.content = text.encode("utf-8")
            self.headers = headers or {}
            self.primary_ip = primary_ip

    class _FakeSess:
        def __init__(self, **kw):
            self.calls: list[str] = []
            self.closed = False
            created_sessions.append(self)

        def get(self, url, **kw):
            self.calls.append(url)
            if len(self.calls) == 1:
                return _FakeResp(url, 302, headers={"Location": "https://example.com/step2"})
            if len(self.calls) == 2:
                return _FakeResp(url, 503, text="temporary outage")
            return _FakeResp(url, 200, text="OK price CNY 1200")

        def close(self):
            self.closed = True

        async def aclose(self):
            self.closed = True

    class _FakeAsyncSess(_FakeSess):
        async def get(self, url, **kw):
            return super().get(url, **kw)

        async def close(self):
            self.closed = True

    with (
        patch("curl_cffi.requests.Session", _FakeSess),
        patch("curl_cffi.requests.AsyncSession", _FakeAsyncSess),
        patch("app.services.http_client.validate_outbound_url_async", new=AsyncMock(side_effect=lambda u, **k: u)),
        patch("app.services.http_client.system_proxy_configured", return_value=False),
        patch("app.services.http_client.asyncio.sleep", new=AsyncMock()),
    ):
        resp = asyncio.run(hc.safe_impersonated_get("https://example.com/step1"))

    assert resp.status_code == 200 and "1200" in resp.text
    assert len(created_sessions) == 1  # ONE session reused across redirect hops (cookies persist!)
    assert created_sessions[0].closed is True
    assert len(created_sessions[0].calls) == 3  # hop1 302 -> hop2 503 -> retry 200


# ---------------------------------------------------------------------------
# notifier.py (isolated in-memory SQLite DB)
# ---------------------------------------------------------------------------
@pytest.fixture()
def notif_db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    with Session(eng) as db:
        db.add(
            NotificationChannel(
                name="TestChan",
                channel_type="bark",
                apprise_url="bark://devkey@api.day.app",
                is_enabled=True,
                notify_on_drop=True,
                notify_on_bug_deal=True,
                notify_on_verification=True,
            )
        )
        db.commit()
        yield db
    eng.dispose()
    nf.reset_notifier_dedupe_cache()


def test_notifier_post_with_retry_retries_503_but_not_400(monkeypatch):
    monkeypatch.setenv(nf.NOTIFY_MAX_RETRIES_ENV, "2")
    calls = 0

    class _FakeClient:
        def post(self, url, **kw):
            nonlocal calls
            calls += 1
            return SimpleNamespace(status_code=503 if calls < 3 else 200)

    with patch("app.services.notifier.time.sleep"):
        resp = nf._post_with_retry(_FakeClient(), "https://api.example/push")
    assert resp.status_code == 200 and calls == 3

    calls_400 = 0

    class _FakeClient400:
        def post(self, url, **kw):
            nonlocal calls_400
            calls_400 += 1
            return SimpleNamespace(status_code=400)

    with patch("app.services.notifier.time.sleep"):
        resp2 = nf._post_with_retry(_FakeClient400(), "https://api.example/push")
    assert resp2.status_code == 400 and calls_400 == 1


def test_notifier_dedupe_suppresses_identical_recent_alert(notif_db, monkeypatch):
    nf.reset_notifier_dedupe_cache()
    monkeypatch.setenv(nf.NOTIFY_DEDUPE_MINUTES_ENV, "30")
    monkeypatch.delenv(nf.NOTIFY_QUIET_HOURS_ENV, raising=False)

    with (
        patch("app.services.notifier._send_via_apprise", return_value=True) as mock_send,
        patch("app.services.notifier.emit_agent_webhook"),
    ):
        a1 = nf.dispatch_alert(notif_db, "drop", "📉 Hilton 降价", "body 1", watch_id=42)
        a2 = nf.dispatch_alert(notif_db, "drop", "📉 Hilton 降价", "body 2", watch_id=42)
        # Simulate process restart: clear in-memory cache; DB AlertLog must still dedupe!
        nf.reset_notifier_dedupe_cache()
        a2b = nf.dispatch_alert(notif_db, "drop", "📉 Hilton 降价", "body 2b", watch_id=42)
        a3 = nf.dispatch_alert(notif_db, "drop", "📉 Hilton 再降价", "body 3", watch_id=42)

    assert a1.delivered is True
    assert a2.delivered is False and "去重" in a2.channels_sent
    assert a2b.delivered is False and "去重" in a2b.channels_sent
    assert a3.delivered is True
    assert mock_send.call_count == 2


def test_notifier_quiet_hours_blocks_normal_drop_but_allows_bug_deal_and_availability(notif_db, monkeypatch):
    nf.reset_notifier_dedupe_cache()
    monkeypatch.setenv(nf.NOTIFY_QUIET_HOURS_ENV, "23:00-07:00")
    monkeypatch.setenv(nf.NOTIFY_DEDUPE_MINUTES_ENV, "0")

    assert nf._is_in_quiet_hours(now=datetime(2026, 12, 20, 23, 30)) is True
    assert nf._is_in_quiet_hours(now=datetime(2026, 12, 20, 2, 15)) is True
    assert nf._is_in_quiet_hours(now=datetime(2026, 12, 20, 10, 0)) is False

    with (
        patch("app.services.notifier._is_in_quiet_hours", return_value=True),
        patch("app.services.notifier._send_via_apprise", return_value=True) as mock_send,
        patch("app.services.notifier.emit_agent_webhook"),
    ):
        drop_log = nf.dispatch_alert(notif_db, "drop", "📉 普通降价", "msg", watch_id=1)
        bug_log = nf.dispatch_alert(notif_db, "bug_deal", "🔥 Bug 价", "msg", watch_id=2)
        avail_title_log = nf.dispatch_alert(notif_db, "drop", "🎉 [放位/预约提醒] 寿司之神", "msg", watch_id=3)
        avail_sev_log = nf.dispatch_alert(notif_db, "availability", "放位了", "msg", watch_id=4)

    assert drop_log.delivered is False and "免打扰" in drop_log.channels_sent
    assert bug_log.delivered is True
    assert avail_title_log.delivered is True
    assert avail_sev_log.delivered is True
    assert mock_send.call_count == 3
    assert len(list(notif_db.scalars(select(AlertLog)))) == 4
