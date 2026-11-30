"""Regression tests for bugs, security fixes, and optimizations from full codebase audit."""

from __future__ import annotations

import asyncio
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from skywarnplus_ng.api.nws_client import NWSClient
from skywarnplus_ng.asterisk.manager import AsteriskManager
from skywarnplus_ng.audio.audio_utils import AudioSegment
from skywarnplus_ng.core.application import SkywarnPlusApplication
from skywarnplus_ng.core.config import AppConfig, AsteriskConfig, NWSApiConfig
from skywarnplus_ng.core.models import (
    AlertCategory,
    AlertCertainty,
    AlertSeverity,
    AlertStatus,
    AlertUrgency,
    WeatherAlert,
)
from skywarnplus_ng.core.state import ApplicationState
from skywarnplus_ng.database.manager import DatabaseManager
from skywarnplus_ng.notifications.manager import NotificationConfig, NotificationManager
from skywarnplus_ng.notifications.sms import SmsConfig, SmsNotifier
from skywarnplus_ng.notifications.webhook import WebhookConfig, WebhookNotifier, WebhookProvider
from skywarnplus_ng.web.handlers.websocket_handlers import WebsocketHandlersMixin
from skywarnplus_ng.web.server import WebDashboard


def _sample_alert(
    alert_id: str = "urn:oid:test:1",
    counties: list[str] | None = None,
) -> WeatherAlert:
    now = datetime.now(UTC)
    return WeatherAlert(
        id=alert_id,
        event="Severe Thunderstorm Warning",
        description="Severe thunderstorm moving east.",
        sent=now,
        effective=now,
        expires=now + timedelta(hours=1),
        area_desc="Brazoria County",
        county_codes=counties or ["TXC039"],
        severity=AlertSeverity.SEVERE,
        urgency=AlertUrgency.IMMEDIATE,
        certainty=AlertCertainty.OBSERVED,
        category=AlertCategory.MET,
        status=AlertStatus.ACTUAL,
        sender="w-nws.webmaster@noaa.gov",
        sender_name="NWS Houston/Galveston TX",
    )


def test_cleanup_old_alerts_keeps_active_alerts(tmp_path: Path) -> None:
    sm = ApplicationState(tmp_path / "state.json")
    state = sm.load_state()
    old_ts = (datetime.now(UTC) - timedelta(hours=36)).isoformat()
    state["active_alerts"] = ["active-old"]
    state["last_alerts"] = {
        "active-old": {"event": "Flood Warning", "added_at": old_ts},
        "expired-old": {"event": "Wind Advisory", "added_at": old_ts},
    }
    state["last_sayalert"] = ["active-old", "expired-old"]

    sm.cleanup_old_alerts(state, max_age_hours=24)

    assert "active-old" in state["last_alerts"]
    assert "expired-old" not in state["last_alerts"]
    assert "expired-old" not in state["last_sayalert"]
    assert "active-old" in state["last_sayalert"]


@pytest.mark.asyncio
async def test_say_alerts_changed_reannounces_already_announced_alert(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path)
    cfg.alerts.say_alert = True
    app = SkywarnPlusApplication(cfg)
    app.state = app.state_manager.load_state()
    alert = _sample_alert("alert-changed", ["TXC039", "TXC201"])
    app.state_manager.mark_alert_announced(app.state, alert.id)

    app._announce_alert = AsyncMock(return_value=[1999])
    app._store_announcement_result = AsyncMock()

    await app._handle_alerts_with_changes([alert])

    app._announce_alert.assert_awaited_once_with(alert)


@pytest.mark.asyncio
async def test_session_cookie_flags_applied_and_api_401_under_base_path(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path)
    config_file = tmp_path / "config.yaml"
    config_file.write_text("monitoring:\n  http_server:\n    auth:\n      enabled: true\n")
    cfg.config_file = config_file
    cfg.monitoring.http_server.base_path = "/skywarnplus-ng"
    cfg.monitoring.http_server.auth.enabled = True
    cfg.monitoring.http_server.auth.username = "admin"
    cfg.monitoring.http_server.auth.password = "secret-pass"
    cfg.monitoring.http_server.auth.cookie_secure_auto = True

    app = SkywarnPlusApplication(cfg)
    app.state = app.state_manager.load_state()
    dashboard = WebDashboard(app, cfg)
    web_app = dashboard.create_app()

    async with TestClient(TestServer(web_app)) as client:
        # Unauthenticated API call under base_path must return 401 JSON (not 302 redirect)
        resp = await client.post("/skywarnplus-ng/api/config", json={})
        assert resp.status == 401

        # Login over HTTP still sets SameSite=Lax on session cookie
        login_http = await client.post(
            "/skywarnplus-ng/api/auth/login",
            json={"username": "admin", "password": "secret-pass"},
        )
        assert login_http.status == 200

        def _cookie_attr_flags(header: str) -> tuple[bool, bool]:
            attrs = [part.strip().lower() for part in header.split(";")[1:]]
            has_secure = any(a == "secure" or a.startswith("secure=") for a in attrs)
            has_samesite = any(a == "samesite" or a.startswith("samesite=") for a in attrs)
            return has_secure, has_samesite

        http_cookies = login_http.headers.getall("Set-Cookie", [])
        assert any(_cookie_attr_flags(c)[1] for c in http_cookies)
        assert not any(_cookie_attr_flags(c)[0] for c in http_cookies)

        # Login over HTTPS proxy sets both Secure and SameSite=Lax
        login_https = await client.post(
            "/skywarnplus-ng/api/auth/login",
            json={"username": "admin", "password": "secret-pass"},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert login_https.status == 200
        https_cookies = login_https.headers.getall("Set-Cookie", [])
        assert any(all(_cookie_attr_flags(c)) for c in https_cookies)


@pytest.mark.asyncio
async def test_sms_notifier_concurrent_contexts_share_session() -> None:
    cfg = SmsConfig(account_sid="AC123", auth_token="tok", from_number="+15550001111")
    notifier = SmsNotifier(cfg)
    seen_sessions: list[object] = []

    async def worker(delay: float) -> None:
        async with notifier as sms:
            assert sms.session is not None
            assert not sms.session.closed
            seen_sessions.append(sms.session)
            await asyncio.sleep(delay)
            assert sms.session is not None
            assert not sms.session.closed

    await asyncio.gather(worker(0.02), worker(0.05))
    assert len(seen_sessions) == 2
    assert seen_sessions[0] is seen_sessions[1]
    assert notifier.session is None


@pytest.mark.asyncio
async def test_sqlite_optimize_and_backup_with_rotation(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path)
    db = DatabaseManager(cfg)
    await db.initialize()
    try:
        stats = await db.optimize_database()
        assert "size_before_bytes" in stats
        assert "size_after_bytes" in stats

        # Create backup and verify it is a valid SQLite database
        backup1 = await db.backup_database(max_backups=2)
        assert backup1.exists()
        with sqlite3.connect(str(backup1)) as conn:
            tables = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        assert "alerts" in tables

        # Verify rotation keeps at most max_backups
        backup_dir = tmp_path / "backups"
        for idx in range(4):
            p = backup_dir / f"skywarnplus_ng_backup_2025010{idx}_000000.db"
            p.write_bytes(b"old")
        await db.backup_database(max_backups=2)
        remaining = list(backup_dir.glob("skywarnplus_ng_backup_*.db"))
        assert len(remaining) <= 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_webhook_disables_redirects_and_closes_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "skywarnplus_ng.notifications.webhook.validate_public_https_webhook_url",
        lambda url: (True, ""),
    )
    cfg = WebhookConfig(
        provider=WebhookProvider.GENERIC,
        webhook_url="https://hooks.example.com/test",
        retry_count=0,
    )
    notifier = WebhookNotifier(cfg)
    mock_resp = MagicMock()
    mock_resp.status = 204
    mock_ctx = AsyncMock()
    mock_ctx.__aenter__.return_value = mock_resp
    mock_ctx.__aexit__.return_value = False

    mock_session = MagicMock()
    mock_session.closed = False
    mock_session.post = MagicMock(return_value=mock_ctx)
    mock_session.close = AsyncMock()
    notifier.session = mock_session

    res = await notifier._send_webhook({"hello": "world"})
    assert res["status_code"] == 204
    _, kwargs = mock_session.post.call_args
    assert kwargs["allow_redirects"] is False

    mgr = NotificationManager(
        NotificationConfig(
            subscriber_file=tmp_path / "subscribers.json",
            template_storage_path=tmp_path / "templates.json",
            delivery_queue_enabled=False,
        )
    )
    mgr.webhook_notifiers.append(notifier)
    await mgr.close()
    mock_session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_runtime_config_updates_asterisk_and_closes_old_pushover(
    tmp_path: Path,
) -> None:
    cfg = AppConfig(data_dir=tmp_path)
    app = SkywarnPlusApplication(cfg)
    app.state = app.state_manager.load_state()
    app.asterisk_manager = AsteriskManager.__new__(AsteriskManager)
    app.asterisk_manager.config = cfg.asterisk

    old_pushover = MagicMock()
    old_pushover.__aexit__ = AsyncMock()
    app._pushover_notifier = old_pushover

    new_cfg = AppConfig(data_dir=tmp_path)
    new_cfg.asterisk = AsteriskConfig(enabled=True, playback_mode="playback", audio_delay=250)
    app.apply_runtime_config(new_cfg)

    assert app.asterisk_manager.config is new_cfg.asterisk
    assert app._pushover_notifier is None
    if app._background_tasks:
        await asyncio.gather(*list(app._background_tasks), return_exceptions=True)
    old_pushover.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_alert_notifications_respects_skip_webhooks_for_global(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path)
    app = SkywarnPlusApplication(cfg)
    app.state = app.state_manager.load_state()
    alert = _sample_alert("alert-wh-1")
    app.state_manager.mark_alert_webhook_sent(app.state, alert.id)

    nm = MagicMock()
    nm.send_alert_notifications = AsyncMock(
        return_value={"total_notifications": 0, "webhook_success": False}
    )
    nm.send_global_webhook_notifications = AsyncMock(
        return_value={"success": True, "sent_count": 1}
    )
    app.notification_manager = nm

    await app._send_alert_notifications(alert)

    nm.send_alert_notifications.assert_awaited_once_with(alert, skip_webhooks=True)
    nm.send_global_webhook_notifications.assert_not_awaited()


@pytest.mark.asyncio
async def test_websocket_broadcast_handles_concurrent_set_mutation() -> None:
    class DummyHub(WebsocketHandlersMixin):
        def __init__(self) -> None:
            self.websocket_clients: set[object] = set()

    hub = DummyHub()

    class PeerWS:
        async def send_str(self, message: str) -> None:
            return None

    class MutatingWS:
        async def send_str(self, message: str) -> None:
            # Simulate a new client connecting mid-broadcast
            hub.websocket_clients.add(PeerWS())

    hub.websocket_clients.add(MutatingWS())
    await hub.broadcast_update("status_update", {"ok": True})
    assert len(hub.websocket_clients) == 2


@pytest.mark.asyncio
async def test_asterisk_get_local_nodes_coalesces_concurrent_calls() -> None:
    mgr = AsteriskManager.__new__(AsteriskManager)
    mgr._local_nodes_cache = None
    calls = 0

    async def slow_cmd(command: str, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return 0, "1999\n2000\n", ""

    mgr._run_asterisk_command = slow_cmd  # type: ignore[method-assign]
    r1, r2, r3 = await asyncio.gather(
        mgr.get_local_nodes(),
        mgr.get_local_nodes(),
        mgr.get_local_nodes(),
    )
    assert r1 == {1999, 2000}
    assert r2 == {1999, 2000}
    assert r3 == {1999, 2000}
    assert calls == 1


@pytest.mark.asyncio
async def test_nws_client_batching_etag_and_bounded_point_cache() -> None:
    requests_seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url.raw_path, "utf-8")
        if_none_match = request.headers.get("If-None-Match")
        requests_seen.append((url_str, if_none_match))
        if if_none_match == '"etag-1"':
            return httpx.Response(304, headers={"ETag": '"etag-1"'})
        return httpx.Response(
            200,
            json={"features": []},
            headers={"ETag": '"etag-1"'},
        )

    client = NWSClient(NWSApiConfig())
    client.client = httpx.AsyncClient(
        base_url="https://api.weather.gov",
        transport=httpx.MockTransport(handler),
    )
    try:
        alerts1, failed1 = await client.fetch_alerts_for_zones(["TXC039", "TXC201", "TXC167"])
        assert alerts1 == []
        assert failed1 == []
        assert len(requests_seen) == 1
        assert requests_seen[0][0] == "/alerts/active?zone=TXC039,TXC201,TXC167"

        # Second call sends If-None-Match and handles 304 seamlessly
        alerts2, failed2 = await client.fetch_alerts_for_zones(["TXC039", "TXC201", "TXC167"])
        assert alerts2 == []
        assert failed2 == []
        assert requests_seen[1][1] == '"etag-1"'
    finally:
        await client.close()


def test_audio_segment_empty_does_not_raise() -> None:
    empty = AudioSegment.empty()
    assert len(empty.data) == 1
    assert empty.sample_rate == 8000


@pytest.mark.asyncio
async def test_alerts_history_invalid_query_returns_400(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path)
    app = SkywarnPlusApplication(cfg)
    app.state = app.state_manager.load_state()
    app.database_manager = MagicMock()
    app.database_manager.get_recent_alerts = AsyncMock(return_value=[])
    dashboard = WebDashboard(app, cfg)
    web_app = dashboard.create_app()

    async with TestClient(TestServer(web_app)) as client:
        resp = await client.get("/api/alerts/history?limit=abc")
        assert resp.status == 400


@pytest.mark.asyncio
async def test_nws_client_304_survives_concurrent_etag_eviction() -> None:
    client = NWSClient(NWSApiConfig())
    evict_during_304 = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("If-None-Match") == '"etag-evict"':
            if evict_during_304:
                client._etag_cache.clear()
            return httpx.Response(304, headers={"ETag": '"etag-evict"'})
        return httpx.Response(
            200,
            json={"features": [{"id": "cached-hit"}]},
            headers={"ETag": '"etag-evict"'},
        )

    client.client = httpx.AsyncClient(
        base_url="https://api.weather.gov",
        transport=httpx.MockTransport(handler),
    )
    try:
        first = await client._fetch_with_retry("https://api.weather.gov/alerts/active?zone=TXC201")
        assert first == {"features": [{"id": "cached-hit"}]}

        # 304 without eviction
        second = await client._fetch_with_retry("https://api.weather.gov/alerts/active?zone=TXC201")
        assert second == {"features": [{"id": "cached-hit"}]}

        # 304 where entry was evicted while the conditional request was in flight
        evict_during_304 = True
        third = await client._fetch_with_retry("https://api.weather.gov/alerts/active?zone=TXC201")
        assert third == {"features": [{"id": "cached-hit"}]}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_asterisk_get_local_nodes_shares_inflight_failure_and_retries_later() -> None:
    mgr = AsteriskManager.__new__(AsteriskManager)
    mgr._local_nodes_cache = None
    mgr._local_nodes_inflight = None

    calls = 0

    async def fake_cmd(command: str, timeout: float = 15.0) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        if calls == 1:
            return (1, "", "error")
        return (0, "12345\n", "")

    mgr._run_asterisk_command = fake_cmd  # type: ignore[method-assign]

    r1, r2 = await asyncio.gather(mgr.get_local_nodes(), mgr.get_local_nodes())
    assert r1 is None
    assert r2 is None
    assert calls == 1

    # Subsequent independent call retries discovery
    r3 = await mgr.get_local_nodes()
    assert r3 == {12345}
    assert calls == 2


@pytest.mark.asyncio
async def test_websocket_broadcast_closes_timed_out_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from skywarnplus_ng.web.handlers.websocket_handlers import WebsocketHandlersMixin

    handler = WebsocketHandlersMixin()
    slow_ws = MagicMock()
    slow_ws.close = AsyncMock(side_effect=TimeoutError())
    transport = MagicMock()
    transport.is_closing.return_value = False
    slow_ws._req = MagicMock(transport=transport)

    async def stall(_msg: str) -> None:
        await asyncio.sleep(10)

    slow_ws.send_str = stall
    handler.websocket_clients = {slow_ws}

    real_wait_for = asyncio.wait_for

    async def fast_timeout(coro, timeout=None):
        return await real_wait_for(coro, timeout=0.05)

    monkeypatch.setattr(
        "skywarnplus_ng.web.handlers.websocket_handlers.asyncio.wait_for", fast_timeout
    )
    await handler.broadcast_update("status_update", {"ok": True})
    assert slow_ws not in handler.websocket_clients
    slow_ws.close.assert_awaited_once()
    transport.abort.assert_called_once()


@pytest.mark.asyncio
async def test_fetch_alerts_deduplicate_false_keeps_per_zone_duplicates() -> None:
    client = NWSClient(NWSApiConfig())
    shared = MagicMock()
    shared.id = "urn:shared"

    async def fake_zone(zone_code: str):
        return [shared]

    client.fetch_alerts_for_zone = fake_zone  # type: ignore[method-assign]
    alerts, failed = await client.fetch_alerts_for_zones(["TXC039", "TXC201"], deduplicate=False)
    assert failed == []
    assert len(alerts) == 2
    assert alerts[0] is shared and alerts[1] is shared


def test_persist_dashboard_password_preserves_symlink_and_mode(tmp_path: Path) -> None:
    target = tmp_path / "real-config.yaml"
    target.write_text('monitoring:\n  http_server:\n    auth:\n      password: "plain"\n')
    target.chmod(0o640)
    link = tmp_path / "config.yaml"
    link.symlink_to(target)

    cfg = AppConfig(data_dir=tmp_path / "data")
    cfg.config_file = link
    dash = WebDashboard(SkywarnPlusApplication(cfg), cfg)
    dash._persist_dashboard_auth_password("$2b$12$hashedpasswordvaluexxxxx")

    assert link.is_symlink()
    assert link.resolve() == target.resolve()
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert "hashedpasswordvalue" in target.read_text()
