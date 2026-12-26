"""Regression tests for browser_session, url_guard, and notifier hardening.

Zero real network calls and isolated in-memory SQLite DB only.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import AlertLog, Base, NotificationChannel
from app.services import browser_session as bs
from app.services import notifier as nf
from app.services import url_guard as ug


# ---------------------------------------------------------------------------
# browser_session.py (host real-browser detection & cookie store)
# ---------------------------------------------------------------------------
def test_local_browser_falls_back_to_system_chrome_channel(monkeypatch, tmp_path):
    bs.reset_browser_availability_cache()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "empty_pw"))
    with (
        patch("app.services.browser_session.importlib.util.find_spec", return_value=SimpleNamespace(submodule_search_locations=[])),
        patch("app.services.browser_session.Path.home", return_value=tmp_path),
        patch.dict("os.environ", {"LOCALAPPDATA": str(tmp_path)}, clear=False),
        patch("app.services.browser_session._detect_system_browser_channel", return_value="chrome"),
    ):
        assert bs.is_local_browser_available() is True
        assert bs._preferred_playwright_channel() == "chrome"
    bs.reset_browser_availability_cache()


def test_open_urls_in_host_browser_blocks_private_ssrf_and_launches_real_chrome():
    with (
        patch("app.services.browser_session.has_graphical_display", return_value=True),
        patch("app.services.browser_session.detect_system_browser_binary", return_value=("chrome", "/usr/bin/chrome")),
        patch("app.services.browser_session.subprocess.Popen") as mock_popen,
    ):
        with pytest.raises(ug.UnsafeUrlError):
            asyncio.run(bs.open_urls_in_host_browser(["http://127.0.0.1:8000/secret"]))
        mock_popen.assert_not_called()

        with patch("app.services.browser_session.validate_outbound_url_async", new=AsyncMock(side_effect=lambda u, **k: u)):
            res = asyncio.run(bs.open_urls_in_host_browser(["https://flights.ctrip.com/online/list/oneway-svo-pvg"], cdp_port=9222))
        assert res["status"] == "ok"
        assert res["browser"] == "chrome"
        assert res["cdp_endpoint"] == "http://127.0.0.1:9222"
        mock_popen.assert_called_once()
        cmd = mock_popen.call_args.args[0]
        assert "--remote-debugging-port=9222" in cmd
        assert "https://flights.ctrip.com/online/list/oneway-svo-pvg" in cmd


# ---------------------------------------------------------------------------
# url_guard.py
# ---------------------------------------------------------------------------
def test_peer_ip_check_blocks_rebinding_when_direct_and_allows_via_proxy():
    with pytest.raises(ug.UnsafeUrlError):
        ug.assert_peer_ip_allowed("127.0.0.1", "https://rebind.example/", allow_private=False, has_proxy=False)
    with pytest.raises(ug.UnsafeUrlError):
        ug.assert_peer_ip_allowed("169.254.169.254", "https://rebind.example/", allow_private=False, has_proxy=False)
    ug.assert_peer_ip_allowed("93.184.216.34", "https://example.com/", allow_private=False, has_proxy=False)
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
