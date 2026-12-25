"""Review follow-ups for the central side of remote hosts: caches, sync, config, GPS."""

from __future__ import annotations

import asyncio
import io
import wave
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from test_announcement_retry import _make_app

from skywarnplus_ng.asterisk.manager import AsteriskManager
from skywarnplus_ng.asterisk.remote import (
    REMOTE_ASSET_CACHE_SECONDS,
    RemoteHostClient,
    RemoteHostError,
)
from skywarnplus_ng.asterisk.remote_sync import RemoteAssetSyncer
from skywarnplus_ng.audio.manager import AudioManager
from skywarnplus_ng.audio.tail_message import TailMessageManager
from skywarnplus_ng.core.application import SkywarnPlusApplication
from skywarnplus_ng.core.config import (
    AlertConfig,
    AppConfig,
    AsteriskConfig,
    AudioConfig,
    CountyConfig,
    CourtesyToneConfig,
    FilteringConfig,
    GpsdConfig,
    IDChangeConfig,
    NodeConfig,
    RemoteGpsdConfig,
    RemoteHostConfig,
)
from skywarnplus_ng.core.models import (
    AlertCategory,
    AlertCertainty,
    AlertSeverity,
    AlertStatus,
    AlertUrgency,
    WeatherAlert,
)
from skywarnplus_ng.location.gpsd import GpsFix
from skywarnplus_ng.location.mobile_counties import MobileCountyService

TAIL_DEST = "/var/lib/skywarnplus-remote/tail/wx-tail.wav"
TONE_DIR = Path("/var/lib/skywarnplus-remote/tones")
ID_DIR = Path("/var/lib/skywarnplus-remote/id")


def _wav_bytes(frames: int = 160) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def _alert(alert_id: str, event: str, counties: list[str]) -> WeatherAlert:
    now = datetime.now(UTC)
    return WeatherAlert(
        id=alert_id,
        event=event,
        headline=f"{event} in effect",
        description=f"{event} details",
        area_desc=", ".join(counties),
        severity=AlertSeverity.SEVERE,
        urgency=AlertUrgency.IMMEDIATE,
        certainty=AlertCertainty.OBSERVED,
        status=AlertStatus.ACTUAL,
        category=AlertCategory.MET,
        sent=now - timedelta(minutes=6),
        effective=now - timedelta(minutes=5),
        expires=now + timedelta(hours=1),
        sender="w-nws.webmaster@noaa.gov",
        sender_name="NWS Houston/Galveston TX",
        county_codes=counties,
    )


class _Agent:
    """Stands in for ``RemoteHostClient.call`` on every client."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.fail: Callable[[str, tuple[str, ...]], bool] = lambda address, args: False
        self.replies: dict[str, dict[str, Any]] = {}
        self.version = "1.0"

    def commands(self, verb: str | None = None) -> list[tuple[str, ...]]:
        return [args for _, args in self.calls if verb is None or args[0] == verb]


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> _Agent:
    fake = _Agent()

    async def fake_call(
        self: RemoteHostClient,
        *args: str,
        stdin_path: Path | None = None,
        timeout: float = 0.0,
    ) -> dict[str, Any]:
        del stdin_path, timeout
        fake.calls.append((self.config.address, args))
        if fake.fail(self.config.address, args):
            self._record_reachability(False, error="connection reset")
            raise RemoteHostError(f"{self.name}: connection reset", code="ssh")
        self._record_reachability(True, version=fake.version)
        return {"ok": True, **fake.replies.get(args[0], {})}

    monkeypatch.setattr(RemoteHostClient, "call", fake_call)
    return fake


def _client(tmp_path: Path) -> RemoteHostClient:
    return RemoteHostClient(
        "uno",
        RemoteHostConfig(address="10.44.0.2"),
        tmp_path / "ssh",
        identity_file=tmp_path / "ssh" / "id_ed25519",
    )


def _sync_config(tmp_path: Path, address: str = "10.44.0.2") -> AppConfig:
    tone_dir = tmp_path / "tones"
    id_dir = tmp_path / "ids"
    tone_dir.mkdir(exist_ok=True)
    id_dir.mkdir(exist_ok=True)
    for name, fill in (("n1.ulaw", 1), ("w1.ulaw", 2), ("n2.ulaw", 3), ("w2.ulaw", 4)):
        (tone_dir / name).write_bytes(bytes([fill]) * 160)
    (id_dir / "NORM.ulaw").write_bytes(b"\x33" * 160)
    (id_dir / "WX.ulaw").write_bytes(b"\x44" * 160)
    return AppConfig(
        data_dir=tmp_path / "data",
        counties=[CountyConfig(code="TXC039", name="Brazoria", enabled=True)],
        hosts={"uno": RemoteHostConfig(address=address)},
        asterisk=AsteriskConfig(
            enabled=True,
            nodes=[NodeConfig(number=546054, host="uno", counties=["TXC039"])],
            courtesy_tones=CourtesyToneConfig(
                enabled=True,
                tone_dir=tone_dir,
                ct_alerts=["Tornado Warning"],
                tones={
                    "ct1": {"Normal": "n1.ulaw", "WX": "w1.ulaw"},
                    "ct2": {"Normal": "n2.ulaw", "WX": "w2.ulaw"},
                },
                targets={"uno": TONE_DIR},
            ),
            id_change=IDChangeConfig(
                enabled=True,
                id_dir=id_dir,
                normal_id="NORM.ulaw",
                wx_id="WX.ulaw",
                rpt_id="RPTID.ulaw",
                id_alerts=["Tornado Warning"],
                targets={"uno": ID_DIR},
            ),
        ),
        alerts=AlertConfig(tail_message=True, tail_message_targets={"uno": Path(TAIL_DEST)}),
        audio=AudioConfig(temp_dir=tmp_path / "tmp"),
    )


def _syncer(config: AppConfig, tail_mgr: Any = None) -> tuple[RemoteAssetSyncer, AsteriskManager]:
    manager = AsteriskManager(
        config.asterisk, hosts=config.hosts, data_dir=config.data_dir, validate_local=False
    )
    syncer = RemoteAssetSyncer(config, manager, None, tail_message_manager=tail_mgr)
    return syncer, manager


TORNADO = _alert("a1", "Tornado Warning", ["TXC039"])


# --- [1] host summary ---------------------------------------------------------------------


def test_hosts_status_keeps_asterisk_error_separate(tmp_path: Path) -> None:
    config = _sync_config(tmp_path)
    _, manager = _syncer(config)
    client = manager.get_remote_client("uno")
    client._record_reachability(True, version="1.0", asterisk_error="Asterisk not running")

    status = manager.get_hosts_status()["uno"]

    assert status["reachable"] is True
    assert status["asterisk_error"] == "Asterisk not running"
    assert status["error"] == "Asterisk not running"


# --- [5] empty node list --------------------------------------------------------------------


async def test_empty_local_nodes_reply_blocks_playback(tmp_path: Path, agent: _Agent) -> None:
    config = _sync_config(tmp_path)
    _, manager = _syncer(config)
    agent.replies["localnodes"] = {"nodes": []}
    audio = tmp_path / "alert.wav"
    audio.write_bytes(_wav_bytes())

    assert await manager.get_remote_client("uno").get_local_nodes() == set()
    assert await manager._play_on_remote_node("uno", 546054, audio) is False
    assert agent.commands("put-alert") == []
    assert len(agent.commands("localnodes")) == 1


# --- [7] invalidate before mutating -------------------------------------------------------


async def test_failed_upload_invalidates_cached_tail_absence(tmp_path: Path, agent: _Agent) -> None:
    client = _client(tmp_path)
    wav = tmp_path / "tail.wav"
    wav.write_bytes(_wav_bytes())
    await client.rm_tail(TAIL_DEST)

    agent.fail = lambda address, args: args[0] == "put-asset"
    with pytest.raises(RemoteHostError):
        await client.put_asset("tail", wav, TAIL_DEST)
    agent.fail = lambda address, args: False

    await client.rm_tail(TAIL_DEST)
    assert len(agent.commands("rm-tail")) == 2


async def test_failed_removal_invalidates_cached_upload(tmp_path: Path, agent: _Agent) -> None:
    client = _client(tmp_path)
    wav = tmp_path / "tail.wav"
    wav.write_bytes(_wav_bytes())
    await client.put_asset("tail", wav, TAIL_DEST)

    agent.fail = lambda address, args: args[0] == "rm-tail"
    with pytest.raises(RemoteHostError):
        await client.rm_tail(TAIL_DEST)
    agent.fail = lambda address, args: False

    await client.put_asset("tail", wav, TAIL_DEST)
    assert len(agent.commands("put-asset")) == 2


# --- [6] remote-state revalidation --------------------------------------------------------


async def test_reconnect_resets_asset_cache(tmp_path: Path, agent: _Agent) -> None:
    client = _client(tmp_path)
    wav = tmp_path / "tone.ulaw"
    wav.write_bytes(b"\x11" * 160)
    dest = str(TONE_DIR / "ct1.ulaw")
    await client.put_asset("tone", wav, dest)
    await client.put_asset("tone", wav, dest)
    generation = client.asset_state_generation()
    assert len(agent.commands("put-asset")) == 1

    agent.fail = lambda address, args: args[0] == "ping"
    with pytest.raises(RemoteHostError):
        await client.ping()
    assert client.asset_state_generation() == generation
    agent.fail = lambda address, args: False
    await client.ping()

    assert client.asset_state_generation() != generation
    await client.put_asset("tone", wav, dest)
    assert len(agent.commands("put-asset")) == 2


async def test_agent_version_change_resets_asset_cache(tmp_path: Path, agent: _Agent) -> None:
    client = _client(tmp_path)
    wav = tmp_path / "tone.ulaw"
    wav.write_bytes(b"\x11" * 160)
    dest = str(TONE_DIR / "ct1.ulaw")
    await client.put_asset("tone", wav, dest)
    await client.ping()
    await client.put_asset("tone", wav, dest)
    assert len(agent.commands("put-asset")) == 1

    agent.version = "2.0"
    await client.ping()
    await client.put_asset("tone", wav, dest)
    assert len(agent.commands("put-asset")) == 2


async def test_asset_cache_expires_after_ttl(tmp_path: Path, agent: _Agent) -> None:
    client = _client(tmp_path)
    wav = tmp_path / "tone.ulaw"
    wav.write_bytes(b"\x11" * 160)
    dest = str(TONE_DIR / "ct1.ulaw")
    await client.put_asset("tone", wav, dest)
    await client.rm_tail(TAIL_DEST)
    generation = client.asset_state_generation()

    client._asset_cache_started -= REMOTE_ASSET_CACHE_SECONDS

    assert client.asset_state_generation() != generation
    await client.put_asset("tone", wav, dest)
    await client.rm_tail(TAIL_DEST)
    assert len(agent.commands("put-asset")) == 2
    assert len(agent.commands("rm-tail")) == 2


async def test_mode_caches_follow_remote_state_reset(tmp_path: Path, agent: _Agent) -> None:
    syncer, manager = _syncer(_sync_config(tmp_path))
    await syncer.sync_courtesy_tones([])
    await syncer.sync_ids([])
    await syncer.sync_courtesy_tones([])
    await syncer.sync_ids([])
    assert len(agent.commands("put-asset")) == 3

    manager.get_remote_client("uno").reset_asset_state()
    await syncer.sync_courtesy_tones([])
    await syncer.sync_ids([])
    assert len(agent.commands("put-asset")) == 6


# --- [3] client changes ---------------------------------------------------------------------


async def test_mode_caches_follow_host_config_changes(tmp_path: Path, agent: _Agent) -> None:
    config = _sync_config(tmp_path)
    syncer, manager = _syncer(config)
    await syncer.sync_courtesy_tones([])
    await syncer.sync_ids([])
    assert len(agent.commands("put-asset")) == 3

    manager.set_hosts(dict(config.hosts), data_dir=config.data_dir)
    await syncer.sync_courtesy_tones([])
    await syncer.sync_ids([])
    assert len(agent.commands("put-asset")) == 3

    manager.set_hosts({"uno": RemoteHostConfig(address="10.44.0.20")}, data_dir=config.data_dir)
    await syncer.sync_courtesy_tones([])
    await syncer.sync_ids([])
    moved = [args for address, args in agent.calls if address == "10.44.0.20"]
    assert len(moved) == 3 and all(args[0] == "put-asset" for args in moved)


# --- [4] invalidate mode before transition ------------------------------------------------


async def test_partial_courtesy_tone_transition_is_restored(tmp_path: Path, agent: _Agent) -> None:
    syncer, _ = _syncer(_sync_config(tmp_path))
    await syncer.sync_courtesy_tones([])

    agent.fail = lambda address, args: args[0] == "put-asset" and args[2].endswith("ct2.ulaw")
    await syncer.sync_courtesy_tones([TORNADO])
    agent.fail = lambda address, args: False
    assert "uno" not in syncer._ct_modes

    before = len(agent.calls)
    await syncer.sync_courtesy_tones([])
    restored = [args[2] for _, args in agent.calls[before:] if args[0] == "put-asset"]
    assert str(TONE_DIR / "ct1.ulaw") in restored
    assert syncer._ct_modes["uno"][1] == "normal"


async def test_lost_id_reply_is_retried(tmp_path: Path, agent: _Agent) -> None:
    syncer, _ = _syncer(_sync_config(tmp_path))
    await syncer.sync_ids([])

    agent.fail = lambda address, args: args[0] == "put-asset"
    await syncer.sync_ids([TORNADO])
    agent.fail = lambda address, args: False
    assert "uno" not in syncer._id_modes

    await syncer.sync_ids([])
    assert len(agent.commands("put-asset")) == 3
    assert syncer._id_modes["uno"][1] == "NORMAL"


# --- [2] incomplete tail renders ----------------------------------------------------------


class _FakeTailManager:
    def __init__(self, outcomes: list[bool]) -> None:
        self.outcomes = list(outcomes)
        self.renders = 0
        self.last_render_complete = False

    def filter_included_alerts(self, alerts: list[WeatherAlert]) -> list[WeatherAlert]:
        return list(alerts)

    def build_tail_message(self, alerts: list[WeatherAlert], output_path: Path) -> bool:
        self.renders += 1
        self.last_render_complete = self.outcomes.pop(0)
        output_path.write_bytes(_wav_bytes(160 * self.renders))
        return True


async def test_incomplete_tail_render_is_pushed_but_not_cached(
    tmp_path: Path, agent: _Agent
) -> None:
    tail_mgr = _FakeTailManager([False, True])
    syncer, _ = _syncer(_sync_config(tmp_path), tail_mgr)

    await syncer.sync_tail_messages([TORNADO])
    assert syncer._tail_cache == {}
    assert list((tmp_path / "data" / "remote-tail-cache").iterdir()) == []
    assert len(agent.commands("put-asset")) == 1

    await syncer.sync_tail_messages([TORNADO])
    assert len(syncer._tail_cache) == 1
    await syncer.sync_tail_messages([TORNADO])

    assert tail_mgr.renders == 2
    assert len(agent.commands("put-asset")) == 2


def test_tail_builder_reports_incomplete_render(tmp_path: Path) -> None:
    (tmp_path / "tmp").mkdir()
    failing = {"Tornado Warning"}

    class _Engine:
        def synthesize(self, text: str, path: Path) -> Path | None:
            if text in failing:
                return None
            out = path.with_suffix(".wav")
            out.write_bytes(_wav_bytes())
            return out

    with patch.object(AudioManager, "_create_tts_engine", return_value=_Engine()):
        mgr = TailMessageManager(
            audio_config=AudioConfig(temp_dir=tmp_path / "tmp", sounds_path=tmp_path / "s"),
            alert_config=AlertConfig(tail_message=True),
            filtering_config=FilteringConfig(),
            tail_message_path=tmp_path / "wx-tail.wav",
        )
    alerts = [TORNADO, _alert("a2", "Flood Warning", ["TXC039"])]
    out = tmp_path / "out.wav"

    assert mgr.build_tail_message(alerts, out) is True
    assert out.is_file()
    assert mgr.last_render_complete is False

    failing.clear()
    assert mgr.build_tail_message(alerts, out) is True
    assert mgr.last_render_complete is True


# --- [10] / [11] application gating -------------------------------------------------------


async def test_remote_sync_honors_asterisk_enabled(tmp_path: Path) -> None:
    app = _make_app(tmp_path, [])
    app.remote_asset_syncer = MagicMock(sync_all=AsyncMock())

    app.config.asterisk.enabled = False
    await app._sync_remote_assets([TORNADO])
    app.remote_asset_syncer.sync_all.assert_not_awaited()

    app.config.asterisk.enabled = True
    await app._sync_remote_assets([TORNADO])
    app.remote_asset_syncer.sync_all.assert_awaited_once_with([TORNADO])


def _poll_app(tmp_path: Path, counties: list[str]) -> SkywarnPlusApplication:
    app = _make_app(tmp_path, [])
    app.mobile_county_service = MagicMock()
    app.mobile_county_service.refresh = AsyncMock()
    app.mobile_county_service.get_fetch_counties.return_value = counties
    app._update_geographic_filter = MagicMock()  # type: ignore[method-assign]
    app.web_dashboard = None
    app._run_geo_hazard_feeds = AsyncMock()  # type: ignore[method-assign]
    app._process_alerts = AsyncMock()  # type: ignore[method-assign]
    app.remote_asset_syncer = MagicMock(sync_all=AsyncMock())
    return app


async def test_no_county_poll_clears_remote_assets(tmp_path: Path) -> None:
    app = _poll_app(tmp_path, [])
    await app._poll_cycle()
    app.remote_asset_syncer.sync_all.assert_awaited_once_with([])  # type: ignore[union-attr]


async def test_fetch_failure_does_not_clear_remote_assets(tmp_path: Path) -> None:
    app = _poll_app(tmp_path, ["TXC039"])
    app._fetch_alerts = AsyncMock(return_value=None)  # type: ignore[method-assign]
    await app._poll_cycle()
    app.remote_asset_syncer.sync_all.assert_not_awaited()  # type: ignore[union-attr]


# --- [12] tail builder options on reload --------------------------------------------------


async def test_runtime_config_refreshes_tail_render_options(tmp_path: Path) -> None:
    app = SkywarnPlusApplication(AppConfig(data_dir=tmp_path))
    app.state = app.state_manager.load_state()
    app.tail_message_manager = MagicMock()

    new_cfg = AppConfig(data_dir=tmp_path)
    new_cfg.alerts.tail_message_counties = True
    new_cfg.alerts.tail_message_suffix = "suffix.wav"
    new_cfg.asterisk.audio_delay = 300
    app.apply_runtime_config(new_cfg)
    if app._background_tasks:
        await asyncio.gather(*list(app._background_tasks), return_exceptions=True)

    assert app.tail_message_manager.with_county_names is True
    assert app.tail_message_manager.suffix_file == "suffix.wav"
    assert app.tail_message_manager.audio_delay_ms == 300


# --- [13] tail target validation ----------------------------------------------------------


@pytest.mark.parametrize("dest", ["", "   ", "."])
def test_blank_tail_target_rejected(dest: str) -> None:
    with pytest.raises(ValidationError, match="tail_message_targets"):
        AppConfig(
            hosts={"uno": {"address": "10.44.0.2"}},
            alerts={"tail_message_targets": {"uno": dest}},
        )


def test_dot_directory_targets_still_allowed_for_tones_and_ids() -> None:
    config = AppConfig(
        hosts={"uno": {"address": "10.44.0.2"}},
        asterisk={
            "courtesy_tones": {"targets": {"uno": "."}},
            "id_change": {"targets": {"uno": "."}},
        },
    )
    assert str(config.asterisk.courtesy_tones.targets["uno"]) == "."


# --- [14] per-source GPS failures ---------------------------------------------------------


def _gps_config(static_remote: bool = False) -> AppConfig:
    gpsd = RemoteGpsdConfig(enabled=True, hysteresis_polls=1)
    if static_remote:
        gpsd = RemoteGpsdConfig(
            enabled=True, hysteresis_polls=1, static_lat=30.27, static_lon=-97.7
        )
    return AppConfig(
        counties=[CountyConfig(code="TXC039", name="Brazoria County", enabled=True)],
        hosts={"truck": RemoteHostConfig(address="10.44.0.10", gpsd=gpsd)},
        asterisk={
            "enabled": True,
            "nodes": [
                NodeConfig(number=546051, counties=["TXC039"], gps_controlled=True),
                NodeConfig(number=546055, host="truck", counties=["TXC039"], gps_controlled=True),
            ],
        },
        gpsd=GpsdConfig(enabled=True, host="127.0.0.1", hysteresis_polls=1),
    )


def _gps_fix(lat: float, lon: float) -> GpsFix:
    return GpsFix(latitude=lat, longitude=lon, mode=3, accuracy_m=5.0, fix_time=datetime.now(UTC))


async def _resolve(lat: float, lon: float) -> tuple[str, str]:
    del lon
    return ("TXZ192", "Travis") if lat > 30 else ("TXZ213", "Inland Harris")


async def test_gpsd_reset_after_connect_isolated_to_its_source() -> None:
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(side_effect=_resolve)
    service = MobileCountyService(_gps_config(), nws)

    async def healthy(host: str, port: int, timeout: float = 5.0) -> GpsFix:
        del port, timeout
        return _gps_fix(29.76, -95.37) if host == "127.0.0.1" else _gps_fix(30.27, -97.74)

    with patch("skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", side_effect=healthy):
        await service.refresh()
    assert service.get_effective_counties_for_node(546055) == {"TXZ192"}

    async def remote_resets(host: str, port: int, timeout: float = 5.0) -> GpsFix:
        del port, timeout
        if host == "10.44.0.10":
            raise ConnectionResetError("Connection reset by peer")
        return _gps_fix(29.76, -95.37)

    with patch("skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", side_effect=remote_resets):
        await service.refresh()

    assert service.get_effective_counties_for_node(546051) == {"TXZ213"}
    assert service.get_effective_counties_for_node(546055) == {"TXC039"}
    assert service.is_gps_active("host:truck") is False


async def test_gpsd_reset_uses_source_static_fallback() -> None:
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(side_effect=_resolve)
    service = MobileCountyService(_gps_config(static_remote=True), nws)

    async def remote_resets(host: str, port: int, timeout: float = 5.0) -> GpsFix:
        del port, timeout
        if host == "10.44.0.10":
            raise ConnectionResetError("Connection reset by peer")
        return _gps_fix(29.76, -95.37)

    with patch("skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", side_effect=remote_resets):
        await service.refresh()

    assert service.get_effective_counties_for_node(546055) == {"TXZ192"}
    assert service.get_status()["sources"]["host:truck"]["position_source"] == "static"


async def test_unexpected_source_error_does_not_stop_other_sources() -> None:
    async def resolve(lat: float, lon: float) -> tuple[str, str]:
        if lat > 30:
            raise RuntimeError("zone lookup exploded")
        return await _resolve(lat, lon)

    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(side_effect=resolve)
    service = MobileCountyService(_gps_config(), nws)

    async def healthy(host: str, port: int, timeout: float = 5.0) -> GpsFix:
        del port, timeout
        return _gps_fix(29.76, -95.37) if host == "127.0.0.1" else _gps_fix(30.27, -97.74)

    with patch("skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", side_effect=healthy):
        await service.refresh()

    assert service.get_effective_counties_for_node(546051) == {"TXZ213"}
    assert service.get_effective_counties_for_node(546055) == {"TXC039"}
    assert service.get_status()["sources"]["host:truck"]["reason"] == "error"
