"""Phase 2 & Phase 3 unit tests for remote ASL3 host support."""

from __future__ import annotations

import io
import json
import os
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from skywarnplus_ng.asterisk.manager import AsteriskManager
from skywarnplus_ng.asterisk.remote import RemoteHostClient, RemoteHostError, ensure_ssh_keypair
from skywarnplus_ng.asterisk.remote_sync import RemoteAssetSyncer, filter_alerts_for_host
from skywarnplus_ng.cli import skycontrol
from skywarnplus_ng.core.config import (
    AlertConfig,
    AppConfig,
    AsteriskConfig,
    AudioConfig,
    CountyConfig,
    CourtesyToneConfig,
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
from skywarnplus_ng.web.config_merge import merge_config_update
from skywarnplus_ng.web.handlers.api_hosts import HostsApiMixin, prepare_test_chime_wav
from skywarnplus_ng.web.handlers.api_status import StatusApiMixin
from skywarnplus_remote import agent, asterisk_ctl


def _make_wav_bytes(rate: int = 8000, channels: int = 1, sampwidth: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * 160)
    return buf.getvalue()


def _make_alert(
    alert_id: str,
    event: str,
    counties: list[str],
    severity: AlertSeverity = AlertSeverity.SEVERE,
) -> WeatherAlert:
    now = datetime.now(UTC)
    return WeatherAlert(
        id=alert_id,
        event=event,
        headline=f"{event} in effect",
        description=f"{event} details",
        area_desc=", ".join(counties),
        severity=severity,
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


# ---------------------------------------------------------------------------
# Phase 2: Remote agent put-asset & rm-tail + asterisk-ctl security
# ---------------------------------------------------------------------------


def _write_agent_conf(
    path: Path, alerts_dir: Path, tail_dir: Path, tone_dir: Path, id_dir: Path
) -> Path:
    alerts_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"[agent]\ntail_dir = {tail_dir}\ntone_dir = {tone_dir}\nid_dir = {id_dir}\n",
        encoding="utf-8",
    )
    return path


def _run_agent(
    cmd: str,
    conf: Path,
    alerts_dir: Path,
    payload: bytes = b"",
    ctl: Any = None,
) -> tuple[int, dict[str, Any]]:
    settings = agent.load_settings(str(conf))
    settings.alerts_dir = alerts_dir
    inst = agent.Agent(settings, ctl=ctl) if ctl is not None else agent.Agent(settings)
    out = io.StringIO()
    rc = agent.main(
        environ={"SSH_ORIGINAL_COMMAND": cmd},
        stdin=io.BytesIO(payload),
        stdout=out,
        agent=inst,
    )
    return rc, json.loads(out.getvalue())


def test_agent_put_asset_and_rm_tail_in_permitted_dirs(tmp_path: Path) -> None:
    alerts_dir = tmp_path / "alerts"
    tail_dir = tmp_path / "tail"
    tone_dir = tmp_path / "tones"
    id_dir = tmp_path / "id"
    conf = _write_agent_conf(tmp_path / "agent.conf", alerts_dir, tail_dir, tone_dir, id_dir)

    wav_data = _make_wav_bytes(8000)
    tail_dest = tail_dir / "wx-tail.wav"
    rc, resp = _run_agent(f"put-asset tail {tail_dest}", conf, alerts_dir, wav_data)
    assert rc == 0 and resp["ok"] is True
    assert tail_dest.read_bytes() == wav_data

    # Upload ulaw courtesy tone and ID
    tone_dest = tone_dir / "ct1.ulaw"
    rc, resp = _run_agent(f"put-asset tone {tone_dest}", conf, alerts_dir, b"\xff" * 800)
    assert rc == 0 and resp["ok"] is True
    assert tone_dest.read_bytes() == b"\xff" * 800

    id_dest = id_dir / "RPTID.ulaw"
    rc, resp = _run_agent(f"put-asset id {id_dest}", conf, alerts_dir, b"\x7f" * 800)
    assert rc == 0 and resp["ok"] is True
    assert id_dest.read_bytes() == b"\x7f" * 800

    # rm-tail removes existing file, then succeeds idempotently when already absent
    rc, resp = _run_agent(f"rm-tail {tail_dest}", conf, alerts_dir)
    assert rc == 0
    assert resp == {"ok": True, "removed": ["wx-tail.wav"]}
    assert not tail_dest.exists()

    rc, resp = _run_agent(f"rm-tail {tail_dest}", conf, alerts_dir)
    assert rc == 0
    assert resp == {"ok": True, "removed": []}


@pytest.mark.parametrize(
    "bad_cmd",
    [
        "put-asset tail /etc/passwd",
        "put-asset tail {tail}/../outside.wav",
        "put-asset tone {tail}/wrong_dir.ulaw",
        "put-asset id {id}/bad.exe",
        "rm-tail /etc/passwd",
        "rm-tail {tone}/ct1.ulaw",
    ],
)
def test_agent_rejects_unpermitted_asset_paths(tmp_path: Path, bad_cmd: str) -> None:
    alerts_dir = tmp_path / "alerts"
    tail_dir = tmp_path / "tail"
    tone_dir = tmp_path / "tones"
    id_dir = tmp_path / "id"
    for d in (tail_dir, tone_dir, id_dir):
        d.mkdir(parents=True, exist_ok=True)
    conf = _write_agent_conf(tmp_path / "agent.conf", alerts_dir, tail_dir, tone_dir, id_dir)

    formatted = bad_cmd.format(tail=tail_dir, tone=tone_dir, id=id_dir)
    rc, resp = _run_agent(formatted, conf, alerts_dir, _make_wav_bytes(8000))
    assert rc == 1
    assert resp["ok"] is False


def test_agent_rejects_symlink_asset_dir(tmp_path: Path) -> None:
    alerts_dir = tmp_path / "alerts"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    link_dir = tmp_path / "tail"
    link_dir.symlink_to(outside_dir)
    conf = _write_agent_conf(
        tmp_path / "agent.conf", alerts_dir, link_dir, tmp_path / "t", tmp_path / "i"
    )

    rc, resp = _run_agent(
        f"put-asset tail {link_dir / 'wx-tail.wav'}",
        conf,
        alerts_dir,
        _make_wav_bytes(8000),
    )
    assert rc == 1
    assert resp["ok"] is False


def test_agent_falls_back_to_asterisk_ctl_on_permission_error(tmp_path: Path) -> None:
    alerts_dir = tmp_path / "alerts"
    tail_dir = tmp_path / "ast_tail"
    tail_dir.mkdir()
    conf = _write_agent_conf(
        tmp_path / "agent.conf", alerts_dir, tail_dir, tmp_path / "t", tmp_path / "i"
    )
    dest = tail_dir / "wx-tail.wav"
    ctl_calls: list[tuple[str, ...]] = []

    def fake_ctl(args: list[str] | tuple[str, ...]) -> agent.CtlResult:
        ctl_calls.append(tuple(args))
        assert args[0] == "install-asset"
        assert args[1] == "tail"
        assert Path(args[2]).is_file()
        assert args[3] == "wx-tail.wav"
        return agent.CtlResult(returncode=0, stdout="", stderr="")

    with patch("skywarnplus_remote.agent.tempfile.mkstemp", side_effect=PermissionError("denied")):
        # Allow staging in alerts_dir while mkstemp inside tail_dir raises PermissionError
        pass

    orig_mkstemp = agent.tempfile.mkstemp

    def selective_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        if kwargs.get("dir") == tail_dir:
            raise PermissionError("asterisk-owned dir")
        return orig_mkstemp(*args, **kwargs)

    with patch("skywarnplus_remote.agent.tempfile.mkstemp", side_effect=selective_mkstemp):
        rc, resp = _run_agent(
            f"put-asset tail {dest}",
            conf,
            alerts_dir,
            _make_wav_bytes(8000),
            ctl=fake_ctl,
        )
    assert rc == 0 and resp["ok"] is True
    assert len(ctl_calls) == 1


def test_asterisk_ctl_ignores_non_root_or_writable_agent_conf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_dir = tmp_path / "custom_tail"
    custom_dir.mkdir()
    conf = tmp_path / "agent.conf"
    conf.write_text(f"[agent]\ntail_dir = {custom_dir}\n", encoding="utf-8")

    real_lstat = os.lstat

    def fake_nonroot_lstat(p: os.PathLike[str] | str) -> os.stat_result:
        st = real_lstat(p)
        if Path(p) == conf:
            vals = list(st)
            vals[4] = 1000  # st_uid != 0
            return os.stat_result(vals)
        return st

    monkeypatch.setattr(asterisk_ctl.os, "lstat", fake_nonroot_lstat)
    dirs = asterisk_ctl.load_trusted_asset_dirs(str(conf))
    assert dirs["tail"] != custom_dir


# ---------------------------------------------------------------------------
# Phase 2: RemoteHostClient caching & RemoteAssetSyncer per-host sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remote_client_put_asset_and_rm_tail_deduplicate_uploads(tmp_path: Path) -> None:
    _, _ = ensure_ssh_keypair(tmp_path)
    ssh_dir = tmp_path / "ssh"
    client = RemoteHostClient(
        "uno",
        RemoteHostConfig(address="10.44.0.2"),
        ssh_dir,
        identity_file=ssh_dir / "id_ed25519",
    )
    calls: list[tuple[str, ...]] = []

    async def fake_call(
        *args: str,
        stdin_bytes: bytes | None = None,
        stdin_path: Path | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        del stdin_bytes, stdin_path, timeout
        calls.append(args)
        return {"ok": True, "path": args[-1] if args else ""}

    client.call = fake_call  # type: ignore[method-assign]

    wav_file = tmp_path / "tail.wav"
    wav_file.write_bytes(_make_wav_bytes(8000))
    remote_dest = Path("/var/lib/skywarnplus-remote/tail/wx-tail.wav")

    # First upload sends SSH command; second identical upload hits sha256 cache
    await client.put_asset("tail", wav_file, remote_dest)
    await client.put_asset("tail", wav_file, remote_dest)
    assert len(calls) == 1

    # Modifying file content invalidates sha256 cache and uploads again
    wav_file.write_bytes(_make_wav_bytes(16000))
    await client.put_asset("tail", wav_file, remote_dest)
    assert len(calls) == 2

    # rm_tail clears once, then skips duplicate SSH calls while already cleared
    await client.rm_tail(remote_dest)
    await client.rm_tail(remote_dest)
    assert len(calls) == 3

    # Re-uploading after rm_tail sends put-asset again even for same bytes
    await client.put_asset("tail", wav_file, remote_dest)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_remote_asset_syncer_per_host_tail_ct_id_and_offline_isolation(
    tmp_path: Path,
) -> None:
    tone_dir = tmp_path / "tones"
    id_dir = tmp_path / "ids"
    tone_dir.mkdir()
    id_dir.mkdir()
    (tone_dir / "norm.ulaw").write_bytes(b"\x11" * 160)
    (tone_dir / "wx.ulaw").write_bytes(b"\x22" * 160)
    (id_dir / "NORM.ulaw").write_bytes(b"\x33" * 160)
    (id_dir / "WX.ulaw").write_bytes(b"\x44" * 160)

    config = AppConfig(
        data_dir=tmp_path / "data",
        counties=[
            CountyConfig(code="TXC039", name="Brazoria", enabled=True),
            CountyConfig(code="TXC201", name="Galveston", enabled=True),
        ],
        hosts={
            "uno": RemoteHostConfig(address="10.44.0.2"),
            "dos": RemoteHostConfig(address="10.44.0.3"),
            "down": RemoteHostConfig(address="10.44.0.9"),
        },
        asterisk=AsteriskConfig(
            enabled=True,
            nodes=[
                NodeConfig(number=546054, host="uno", counties=["TXC039"]),
                NodeConfig(number=546055, host="dos", counties=["TXC201"]),
                NodeConfig(number=546056, host="down", counties=["TXC039"]),
            ],
            courtesy_tones=CourtesyToneConfig(
                enabled=True,
                tone_dir=tone_dir,
                ct_alerts=["Tornado Warning"],
                tones={"ct1": {"Normal": "norm.ulaw", "WX": "wx.ulaw"}},
                targets={
                    "uno": Path("/var/lib/skywarnplus-remote/tones"),
                    "dos": Path("/var/lib/skywarnplus-remote/tones"),
                },
            ),
            id_change=IDChangeConfig(
                enabled=True,
                id_dir=id_dir,
                normal_id="NORM.ulaw",
                wx_id="WX.ulaw",
                rpt_id="RPTID.ulaw",
                id_alerts=["Tornado Warning"],
                targets={
                    "uno": Path("/var/lib/skywarnplus-remote/id"),
                    "dos": Path("/var/lib/skywarnplus-remote/id"),
                },
            ),
        ),
        alerts=AlertConfig(
            tail_message=True,
            tail_message_targets={
                "uno": Path("/var/lib/skywarnplus-remote/tail/wx-tail.wav"),
                "dos": Path("/var/lib/skywarnplus-remote/tail/wx-tail.wav"),
                "down": Path("/var/lib/skywarnplus-remote/tail/wx-tail.wav"),
            },
        ),
        audio=AudioConfig(temp_dir=tmp_path / "tmp"),
    )

    manager = AsteriskManager(
        config.asterisk,
        hosts=config.hosts,
        data_dir=config.data_dir,
        validate_local=False,
    )

    pushed: list[tuple[str, str, bytes, str]] = []
    removed: list[tuple[str, str]] = []

    for hname in ("uno", "dos", "down"):
        c = manager.get_remote_client(hname)
        if hname == "down":
            c.put_asset = AsyncMock(side_effect=RemoteHostError("Host down unreachable"))  # type: ignore[method-assign]
            c.rm_tail = AsyncMock(side_effect=RemoteHostError("Host down unreachable"))  # type: ignore[method-assign]
        else:

            async def _put(
                kind: str,
                local_path: Path,
                remote_dest: Path,
                *,
                force: bool = False,
                _h: str = hname,
            ) -> str:
                del force
                pushed.append((_h, kind, local_path.read_bytes(), str(remote_dest)))
                return str(remote_dest)

            async def _rm(
                remote_dest: Path,
                *,
                force: bool = False,
                _h: str = hname,
            ) -> bool:
                del force
                removed.append((_h, str(remote_dest)))
                return True

            c.put_asset = _put  # type: ignore[method-assign]
            c.rm_tail = _rm  # type: ignore[method-assign]

    render_count = 0

    def fake_build_tail(alerts_subset: list[WeatherAlert], output_path: Path | None = None) -> Path:
        nonlocal render_count
        render_count += 1
        assert output_path is not None
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(_make_wav_bytes(8000))
        return output_path

    tail_mgr = MagicMock()
    tail_mgr.filter_included_alerts.side_effect = lambda a: list(a)
    tail_mgr.build_tail_message.side_effect = fake_build_tail

    syncer = RemoteAssetSyncer(
        config=config,
        asterisk_manager=manager,
        mobile_county_service=None,
        tail_message_manager=tail_mgr,
    )

    # Alert only in TXC039 -> uno & down match (1 shared TTS render!); dos has 0 alerts!
    tor_txc039 = _make_alert("a1", "Tornado Warning", ["TXC039"])
    assert filter_alerts_for_host([tor_txc039], "uno", config, None) == [tor_txc039]
    assert filter_alerts_for_host([tor_txc039], "dos", config, None) == []

    await syncer.sync_all([tor_txc039])

    # Single TTS render reused for both uno and down!
    assert render_count == 1
    # uno got tail + WX tone + WX ID; dos got rm-tail + normal tone + normal ID!
    uno_kinds = {(k, data) for h, k, data, _ in pushed if h == "uno"}
    dos_kinds = {(k, data) for h, k, data, _ in pushed if h == "dos"}
    assert ("tone", b"\x22" * 160) in uno_kinds
    assert ("id", b"\x44" * 160) in uno_kinds
    assert any(h == "uno" and k == "tail" for h, k, _, _ in pushed)
    assert ("dos", "/var/lib/skywarnplus-remote/tail/wx-tail.wav") in removed
    assert ("tone", b"\x11" * 160) in dos_kinds
    assert ("id", b"\x33" * 160) in dos_kinds
    id_dests = {(h, dest) for h, k, _, dest in pushed if k == "id"}
    assert id_dests == {
        ("uno", "/var/lib/skywarnplus-remote/id/RPTID.ulaw"),
        ("dos", "/var/lib/skywarnplus-remote/id/RPTID.ulaw"),
    }


# ---------------------------------------------------------------------------
# Phase 3.1: Web config merge & API endpoints
# ---------------------------------------------------------------------------


def test_merge_config_update_preserves_and_edits_remote_fields(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path,
        counties=[CountyConfig(code="TXC039", name="Brazoria", enabled=True)],
        hosts={
            "uno": RemoteHostConfig(
                address="10.44.0.2",
                ssh_key=tmp_path / "custom_key",
                gpsd=RemoteGpsdConfig(enabled=True, hysteresis_polls=4),
            ),
            "old": RemoteHostConfig(address="10.44.0.99"),
        },
        asterisk=AsteriskConfig(
            enabled=True,
            nodes=[
                NodeConfig(
                    number=546054,
                    host="uno",
                    playback_mode="global",
                    counties=["TXC039"],
                )
            ],
            courtesy_tones=CourtesyToneConfig(
                targets={"uno": Path("/var/lib/skywarnplus-remote/tones")}
            ),
            id_change=IDChangeConfig(
                targets={"uno": Path("/var/lib/skywarnplus-remote/id/RPTID.ulaw")}
            ),
        ),
        alerts=AlertConfig(
            tail_message_targets={"uno": Path("/var/lib/skywarnplus-remote/tail/wx-tail.wav")}
        ),
    )

    # 1) Partial browser/API payload omitting hosts, targets, and node.host/playback_mode
    merged1 = merge_config_update(
        cfg,
        {"asterisk": {"nodes": [{"number": 546054, "counties": ["TXC039"]}]}},
    )
    validated1 = AppConfig(**merged1)
    assert set(validated1.hosts) == {"uno", "old"}
    assert validated1.asterisk.get_host_for_node(546054) == "uno"
    assert validated1.asterisk.get_playback_mode_for_node(546054) == "global"
    assert "uno" in validated1.alerts.tail_message_targets
    assert "uno" in validated1.asterisk.courtesy_tones.targets
    assert "uno" in validated1.asterisk.id_change.targets

    # 2) UI payload deleting 'old' host, updating 'uno' address (preserving ssh_key & hysteresis_polls),
    #    and clearing node host to local ("")
    merged2 = merge_config_update(
        cfg,
        {
            "hosts": {"uno": {"address": "10.44.0.22"}},
            "asterisk": {"nodes": [{"number": 546054, "host": "", "playback_mode": ""}]},
            "alerts": {
                "tail_message_targets": {"uno": "/var/lib/skywarnplus-remote/tail/wx-tail.wav"}
            },
            "asterisk_extra_ignored": None,
        },
    )
    merged2.pop("asterisk_extra_ignored", None)
    validated2 = AppConfig(**merged2)
    assert set(validated2.hosts) == {"uno"}
    assert validated2.hosts["uno"].address == "10.44.0.22"
    assert validated2.hosts["uno"].ssh_key == tmp_path / "custom_key"
    assert validated2.hosts["uno"].gpsd is not None
    assert validated2.hosts["uno"].gpsd.hysteresis_polls == 4
    assert validated2.asterisk.get_host_for_node(546054) is None
    assert validated2.asterisk.get_playback_mode_for_node(546054) == "local"


class _DummyDashboard(HostsApiMixin, StatusApiMixin):
    def __init__(self, app: Any, config: AppConfig) -> None:
        self.app = app
        self.config = config

    @staticmethod
    def _verify_password(plain: str, hashed: str) -> bool:
        del plain, hashed
        return False

    @staticmethod
    def _serialize_asterisk_nodes(raw_nodes: list[Any]) -> list[Any]:
        return [n.model_dump() if hasattr(n, "model_dump") else n for n in raw_nodes]


@pytest.mark.asyncio
async def test_hosts_and_nodes_api_endpoints_and_status(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path / "data",
        audio=AudioConfig(temp_dir=tmp_path / "tmp"),
        counties=[CountyConfig(code="TXC039", name="Brazoria", enabled=True)],
        hosts={"uno": RemoteHostConfig(address="10.44.0.2")},
        asterisk=AsteriskConfig(
            enabled=True,
            nodes=[NodeConfig(number=546054, host="uno", playback_mode="global")],
        ),
    )
    mgr = AsteriskManager(
        cfg.asterisk,
        hosts=cfg.hosts,
        data_dir=cfg.data_dir,
        validate_local=False,
    )
    mgr.probe_remote_host = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "ok": True,
            "host": "uno",
            "reachable": True,
            "version": "1.6.12",
            "local_nodes": [546054],
            "configured_nodes": [546054],
            "missing_nodes": [],
            "asterisk_error": None,
            "error": None,
        }
    )
    mgr.play_audio_on_node = AsyncMock(return_value=True)  # type: ignore[method-assign]

    fake_app = SimpleNamespace(
        config=cfg,
        asterisk_manager=mgr,
        mobile_county_service=None,
        state={
            "active_alerts": [],
            "last_alerts": {},
            "node_delivery": {
                "546054": {
                    "last_success_at": "2026-12-25T12:00:00+00:00",
                    "consecutive_failures": 0,
                }
            },
        },
        get_status=lambda: {
            "running": True,
            "initialized": True,
            "asterisk_enabled": True,
            "asterisk_nodes": cfg.asterisk.nodes,
            "hosts": mgr.get_hosts_status(),
            "node_delivery": {"546054": {"consecutive_failures": 0}},
        },
    )

    dash = _DummyDashboard(fake_app, cfg)
    webapp = web.Application()
    webapp.router.add_get("/api/hosts/ssh-key", dash.api_hosts_ssh_key_handler)
    webapp.router.add_post("/api/hosts/{name}/test", dash.api_hosts_test_handler)
    webapp.router.add_post("/api/nodes/{node}/test-audio", dash.api_nodes_test_audio_handler)
    webapp.router.add_get("/api/status", dash.api_status_handler)

    async with TestClient(TestServer(webapp)) as client:
        # 1) SSH key endpoint
        r_key = await client.get("/api/hosts/ssh-key")
        assert r_key.status == 200
        key_json = await r_key.json()
        assert key_json["public_key"].startswith("ssh-ed25519 ")
        assert key_json["authorize_command"].startswith("sudo skywarnplus-remote-authorize '")

        # 2) Host test endpoint (known vs unknown)
        r_host = await client.post("/api/hosts/uno/test")
        assert r_host.status == 200
        host_json = await r_host.json()
        assert host_json["ok"] is True
        assert host_json["local_nodes"] == [546054]

        r_missing = await client.post("/api/hosts/nope/test")
        assert r_missing.status == 404

        # 3) Node test-audio endpoint (resamples Boop.wav to 8kHz mono!)
        r_audio = await client.post("/api/nodes/546054/test-audio")
        assert r_audio.status == 200
        audio_json = await r_audio.json()
        assert audio_json == {
            "ok": True,
            "node": 546054,
            "host": "uno",
            "playback_mode": "global",
            "error": None,
        }
        chime_arg = mgr.play_audio_on_node.await_args.args[1]
        with wave.open(str(chime_arg), "rb") as wf:
            assert wf.getframerate() == 8000
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2

        assert (await client.post("/api/nodes/999999/test-audio")).status == 404
        assert (await client.post("/api/nodes/notanumber/test-audio")).status == 400

        # 4) Status endpoint exposes hosts + per-node host & delivery
        r_status = await client.get("/api/status")
        assert r_status.status == 200
        status_json = await r_status.json()
        assert "uno" in status_json["hosts"]
        node_status = status_json["alerts_by_node"]["546054"]
        assert node_status["host"] == "uno"
        assert node_status["playback_mode"] == "global"
        assert node_status["delivery"]["consecutive_failures"] == 0


def test_prepare_test_chime_synthesizes_when_boop_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import skywarnplus_ng.web.handlers.api_hosts as api_hosts_mod

    monkeypatch.setattr(api_hosts_mod, "_REPO_SOUNDS_DIR", tmp_path / "empty1")
    monkeypatch.setattr(api_hosts_mod, "_PKG_SOUNDS_DIR", tmp_path / "empty2")
    cfg = AppConfig(
        audio=AudioConfig(sounds_path=tmp_path / "empty3", temp_dir=tmp_path / "tmp"),
    )
    out = prepare_test_chime_wav(cfg)
    assert out.is_file()
    with wave.open(str(out), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, 8000)


# ---------------------------------------------------------------------------
# Phase 3.2: skycontrol hosts CLI
# ---------------------------------------------------------------------------


def test_skycontrol_hosts_pubkey_list_and_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.yaml"
    data_dir = tmp_path / "data"
    cfg_file.write_text(
        f"""
data_dir: "{data_dir}"
hosts:
  uno:
    address: "10.44.0.2"
    port: 22
    user: "skywarn"
    gpsd:
      enabled: false
      static_lat: 29.05
      static_lon: -95.45
asterisk:
  enabled: true
  nodes:
    - number: 546054
      host: uno
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("SKYWARNPLUS_CONFIG", str(cfg_file))
    monkeypatch.setattr(skycontrol.os, "geteuid", lambda: 1000)

    # pubkey
    assert skycontrol.handle_hosts_command(["pubkey"]) == 0
    pub_out = capsys.readouterr().out
    assert "ssh-ed25519 " in pub_out
    assert "sudo skywarnplus-remote-authorize '" in pub_out

    # list
    assert skycontrol.handle_hosts_command(["list"]) == 0
    list_out = capsys.readouterr().out
    assert "uno" in list_out
    assert "skywarn@10.44.0.2:22" in list_out
    assert "546054" in list_out
    assert "static (29.05, -95.45)" in list_out

    # test unknown host -> exit 1
    assert skycontrol.handle_hosts_command(["test", "missing"]) == 1
    capsys.readouterr()

    # test healthy host -> exit 0
    with patch.object(
        AsteriskManager,
        "probe_remote_host",
        new=AsyncMock(
            return_value={
                "ok": True,
                "host": "uno",
                "user": "skywarn",
                "address": "10.44.0.2",
                "port": 22,
                "version": "1.6.12",
                "local_nodes": [546054],
                "configured_nodes": [546054],
                "error": None,
            }
        ),
    ):
        assert skycontrol.handle_hosts_command(["test", "uno"]) == 0
        test_out = capsys.readouterr().out
        assert "[OK] uno" in test_out

    # test failing host -> exit 1
    with patch.object(
        AsteriskManager,
        "probe_remote_host",
        new=AsyncMock(
            return_value={
                "ok": False,
                "host": "uno",
                "user": "skywarn",
                "address": "10.44.0.2",
                "port": 22,
                "version": None,
                "local_nodes": None,
                "configured_nodes": [546054],
                "error": "Connection refused",
            }
        ),
    ):
        assert skycontrol.handle_hosts_command(["test"]) == 1
        fail_out = capsys.readouterr().out
        assert "[FAIL] uno" in fail_out
