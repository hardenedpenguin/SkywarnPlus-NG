"""Regression tests for remote-host web/CLI review fixes (chime cache, key lock, routing)."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import skywarnplus_ng.web.handlers.api_hosts as api_hosts_mod
from skywarnplus_ng.asterisk.manager import AsteriskManager
from skywarnplus_ng.cli import skycontrol
from skywarnplus_ng.core.config import (
    AppConfig,
    AsteriskConfig,
    AudioConfig,
    NodeConfig,
    RemoteHostConfig,
)
from skywarnplus_ng.web.handlers.api_hosts import HostsApiMixin, prepare_test_chime_wav
from skywarnplus_ng.web.handlers.api_status import StatusApiMixin
from skywarnplus_ng.web.handlers.websocket_handlers import WebsocketHandlersMixin


def _write_wav(path: Path, rate: int, frames: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x10\x00" * frames)


def _isolate_sounds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(api_hosts_mod, "_REPO_SOUNDS_DIR", tmp_path / "no_repo_sounds")
    monkeypatch.setattr(api_hosts_mod, "_PKG_SOUNDS_DIR", tmp_path / "no_pkg_sounds")


def _wav_frames(path: Path) -> int:
    with wave.open(str(path), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, 8000)
        return wf.getnframes()


def _leftover_temp_files(temp_dir: Path) -> list[Path]:
    return [p for p in temp_dir.iterdir() if p.name.startswith(".")]


# ---------------------------------------------------------------------------
# prepare_test_chime_wav: source identity in cache + atomic publish
# ---------------------------------------------------------------------------


def test_chime_cache_tracks_selected_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_sounds(monkeypatch, tmp_path)
    dir_a = tmp_path / "sounds_a"
    dir_b = tmp_path / "sounds_b"
    _write_wav(dir_a / "Boop.wav", 16000, 1600)
    _write_wav(dir_b / "Boop.wav", 16000, 3200)
    # Source B is *older* than A: a timestamp-only check would keep serving A's audio.
    os.utime(dir_b / "Boop.wav", ns=(1_000_000_000, 1_000_000_000))
    temp_dir = tmp_path / "tmp"

    cfg_a = AppConfig(audio=AudioConfig(sounds_path=dir_a, temp_dir=temp_dir))
    out_a = prepare_test_chime_wav(cfg_a)
    assert _wav_frames(out_a) == 800
    assert prepare_test_chime_wav(cfg_a) == out_a

    cfg_b = AppConfig(audio=AudioConfig(sounds_path=dir_b, temp_dir=temp_dir))
    out_b = prepare_test_chime_wav(cfg_b)
    assert out_b != out_a
    assert _wav_frames(out_b) == 1600

    # Rewriting the same source path (new size/mtime) invalidates its cached render.
    _write_wav(dir_a / "Boop.wav", 16000, 4800)
    out_a2 = prepare_test_chime_wav(cfg_a)
    assert out_a2 != out_a
    assert _wav_frames(out_a2) == 2400
    assert (out_a2.stat().st_mode & 0o777) == 0o644
    assert _leftover_temp_files(temp_dir) == []


def test_chime_export_failure_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_sounds(monkeypatch, tmp_path)
    sounds = tmp_path / "sounds"
    _write_wav(sounds / "Boop.wav", 16000, 1600)
    temp_dir = tmp_path / "tmp"
    cfg = AppConfig(audio=AudioConfig(sounds_path=sounds, temp_dir=temp_dir))

    class _PartialSegment:
        def set_channels(self, n: int) -> _PartialSegment:
            del n
            return self

        def set_frame_rate(self, r: int) -> _PartialSegment:
            del r
            return self

        def export(self, file_path: str, format: str | None = None) -> None:
            del format
            Path(file_path).write_bytes(b"RIFF\x00\x00")
            raise OSError("disk full")

    real_from_wav = api_hosts_mod.AudioSegment.from_wav
    monkeypatch.setattr(
        api_hosts_mod.AudioSegment, "from_wav", staticmethod(lambda p: _PartialSegment())
    )
    with pytest.raises(OSError, match="disk full"):
        prepare_test_chime_wav(cfg)
    assert list(temp_dir.iterdir()) == []

    monkeypatch.setattr(api_hosts_mod.AudioSegment, "from_wav", staticmethod(real_from_wav))
    out = prepare_test_chime_wav(cfg)
    assert _wav_frames(out) == 800
    assert _leftover_temp_files(temp_dir) == []


def test_chime_synth_failure_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_sounds(monkeypatch, tmp_path)
    temp_dir = tmp_path / "tmp"
    cfg = AppConfig(audio=AudioConfig(sounds_path=tmp_path / "none", temp_dir=temp_dir))

    real_wave_open = api_hosts_mod.wave.open

    def failing_open(path: str, mode: str) -> Any:
        Path(path).write_bytes(b"RIFF")
        raise OSError("write failed")

    monkeypatch.setattr(api_hosts_mod.wave, "open", failing_open)
    with pytest.raises(OSError, match="write failed"):
        prepare_test_chime_wav(cfg)
    assert list(temp_dir.iterdir()) == []

    monkeypatch.setattr(api_hosts_mod.wave, "open", real_wave_open)
    out = prepare_test_chime_wav(cfg)
    assert _wav_frames(out) == 1440
    assert prepare_test_chime_wav(cfg) == out


# ---------------------------------------------------------------------------
# HostsApiMixin: serialized key creation and consistent test-audio routing
# ---------------------------------------------------------------------------


class _Dash(HostsApiMixin, StatusApiMixin, WebsocketHandlersMixin):
    def __init__(self, app: Any, config: AppConfig) -> None:
        self.app = app
        self.config = config
        self.websocket_clients: set[Any] = set()

    @staticmethod
    def _verify_password(plain: str, hashed: str) -> bool:
        del plain, hashed
        return False

    @staticmethod
    def _serialize_asterisk_nodes(raw_nodes: list[Any]) -> list[Any]:
        return [n.model_dump() if hasattr(n, "model_dump") else n for n in raw_nodes]


@pytest.mark.asyncio
async def test_ssh_key_requests_serialize_first_use_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = 0
    peak = 0
    guard = threading.Lock()
    real_ensure = api_hosts_mod.ensure_ssh_keypair

    def tracking_ensure(data_dir: Path) -> tuple[Path, str]:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.02)
            return real_ensure(data_dir)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(api_hosts_mod, "ensure_ssh_keypair", tracking_ensure)
    dash = _Dash(None, AppConfig(data_dir=tmp_path / "data"))
    webapp = web.Application()
    webapp.router.add_get("/api/hosts/ssh-key", dash.api_hosts_ssh_key_handler)

    async with TestClient(TestServer(webapp)) as client:
        responses = await asyncio.gather(*(client.get("/api/hosts/ssh-key") for _ in range(6)))
        bodies = [await r.json() for r in responses]

    assert [r.status for r in responses] == [200] * 6
    assert len({b["public_key"] for b in bodies}) == 1
    assert peak == 1


def _routing_config(tmp_path: Path, host: str | None, mode: str) -> AppConfig:
    return AppConfig(
        data_dir=tmp_path / "data",
        audio=AudioConfig(temp_dir=tmp_path / "tmp"),
        hosts={
            "uno": RemoteHostConfig(address="10.44.0.2"),
            "dos": RemoteHostConfig(address="10.44.0.3"),
        },
        asterisk=AsteriskConfig(
            enabled=True,
            nodes=[NodeConfig(number=546054, host=host, playback_mode=mode)],
        ),
    )


@pytest.mark.asyncio
async def test_test_audio_reports_route_used_after_config_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_cfg = _routing_config(tmp_path, "uno", "local")
    new_cfg = _routing_config(tmp_path, "dos", "global")
    mgr = AsteriskManager(
        old_cfg.asterisk, hosts=old_cfg.hosts, data_dir=old_cfg.data_dir, validate_local=False
    )
    routed_hosts: list[str | None] = []

    async def fake_play(node: int, path: Path) -> bool:
        del path
        routed_hosts.append(mgr.config.get_host_for_node(node))
        return True

    mgr.play_audio_on_node = fake_play  # type: ignore[method-assign]
    dash = _Dash(SimpleNamespace(asterisk_manager=mgr), old_cfg)
    chime = tmp_path / "chime.wav"
    _write_wav(chime, 8000, 160)

    def swap_during_prepare(cfg: AppConfig) -> Path:
        assert cfg is old_cfg
        dash.config = new_cfg
        return chime

    monkeypatch.setattr(api_hosts_mod, "prepare_test_chime_wav", swap_during_prepare)
    webapp = web.Application()
    webapp.router.add_post("/api/nodes/{node}/test-audio", dash.api_nodes_test_audio_handler)

    async with TestClient(TestServer(webapp)) as client:
        resp = await client.post("/api/nodes/546054/test-audio")
        body = await resp.json()

    assert resp.status == 200
    assert body["host"] == "dos" and body["playback_mode"] == "global"
    assert routed_hosts == ["dos"]
    assert mgr.config is new_cfg.asterisk


@pytest.mark.asyncio
async def test_test_audio_uses_single_snapshot_without_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _routing_config(tmp_path, "uno", "global")
    mgr = AsteriskManager(
        cfg.asterisk, hosts=cfg.hosts, data_dir=cfg.data_dir, validate_local=False
    )
    mgr.play_audio_on_node = AsyncMock(return_value=True)  # type: ignore[method-assign]
    dash = _Dash(SimpleNamespace(asterisk_manager=mgr), cfg)
    seen: list[AppConfig] = []
    chime = tmp_path / "chime.wav"
    _write_wav(chime, 8000, 160)

    def record_prepare(c: AppConfig) -> Path:
        seen.append(c)
        return chime

    monkeypatch.setattr(api_hosts_mod, "prepare_test_chime_wav", record_prepare)
    webapp = web.Application()
    webapp.router.add_post("/api/nodes/{node}/test-audio", dash.api_nodes_test_audio_handler)
    async with TestClient(TestServer(webapp)) as client:
        body = await (await client.post("/api/nodes/546054/test-audio")).json()

    assert seen == [cfg]
    assert body == {
        "ok": True,
        "node": 546054,
        "host": "uno",
        "playback_mode": "global",
        "error": None,
    }


# ---------------------------------------------------------------------------
# WebSocket status updates carry per-node GPS metadata
# ---------------------------------------------------------------------------


class _FakeMobile:
    def __init__(self) -> None:
        self.active = True

    def get_node_gps_status(self, node: int) -> dict[str, Any] | None:
        if node != 546055:
            return None
        return {
            "active": self.active,
            "source": "host:dos",
            "county_code": "TXZ213" if self.active else None,
            "county_name": "Brazoria Islands" if self.active else None,
            "gps_only": False,
        }


class _FakeWs:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_str(self, message: str) -> None:
        self.messages.append(json.loads(message))


@pytest.mark.asyncio
async def test_websocket_status_update_includes_node_gps_metadata(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path / "data",
        hosts={"dos": RemoteHostConfig(address="10.44.0.3")},
        asterisk=AsteriskConfig(
            enabled=True,
            nodes=[
                NodeConfig(number=546054),
                NodeConfig(number=546055, host="dos", gps_controlled=True),
            ],
        ),
    )
    mobile = _FakeMobile()
    app = SimpleNamespace(
        config=cfg,
        mobile_county_service=mobile,
        state={"node_delivery": {"546054": {"consecutive_failures": 2}}},
    )
    dash = _Dash(app, cfg)
    ws = _FakeWs()
    dash.websocket_clients.add(ws)

    status = {"asterisk_enabled": True, "asterisk_nodes": cfg.asterisk.nodes}
    await dash.broadcast_update("status_update", status)
    meta = ws.messages[-1]["data"]["nodes_meta"]
    assert meta["546055"]["host"] == "dos"
    assert meta["546055"]["gps"]["active"] is True
    assert meta["546055"]["gps"]["county_code"] == "TXZ213"
    assert "gps" not in meta["546054"]
    assert meta["546054"]["delivery"] == {"consecutive_failures": 2}
    assert "nodes_meta" not in status

    mobile.active = False
    await dash.broadcast_update("status_update", status)
    gps = ws.messages[-1]["data"]["nodes_meta"]["546055"]["gps"]
    assert gps["active"] is False and gps["county_code"] is None


# ---------------------------------------------------------------------------
# skycontrol: hosts pubkey root refusal, local-only CT/ID confirmations
# ---------------------------------------------------------------------------


def _write_cli_config(tmp_path: Path, nodes_yaml: str) -> Path:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
data_dir: "{tmp_path / "data"}"
hosts:
  uno:
    address: "10.44.0.2"
asterisk:
  enabled: true
  nodes:
{nodes_yaml}
""",
        encoding="utf-8",
    )
    return cfg_file


def test_hosts_pubkey_refuses_root_before_creating_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = _write_cli_config(tmp_path, "    - number: 546054\n      host: uno\n")
    monkeypatch.setenv("SKYWARNPLUS_CONFIG", str(cfg_file))
    monkeypatch.setattr(skycontrol.os, "geteuid", lambda: 0)

    def must_not_run(data_dir: Path) -> tuple[Path, str]:
        raise AssertionError(f"key creation attempted in {data_dir}")

    monkeypatch.setattr(skycontrol, "ensure_ssh_keypair", must_not_run)

    assert skycontrol.handle_hosts_command(["pubkey"]) == 1
    err = capsys.readouterr().err
    assert "sudo -u asterisk skycontrol hosts pubkey" in err
    assert not (tmp_path / "data" / "ssh").exists()

    # Other subcommands still work as root.
    assert skycontrol.handle_hosts_command(["list"]) == 0
    assert "uno" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("nodes_yaml", "expected_nodes"),
    [
        ("    - number: 546054\n      host: uno\n", None),
        (
            "    - 546050\n    - number: 546051\n    - number: 546054\n      host: uno\n",
            [546050, {"number": 546051}],
        ),
    ],
)
@pytest.mark.parametrize("command", ["changect", "changeid"])
def test_forced_mode_confirmation_plays_only_on_local_nodes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    nodes_yaml: str,
    expected_nodes: list[Any] | None,
) -> None:
    cfg_file = _write_cli_config(tmp_path, nodes_yaml)
    monkeypatch.setenv("SKYWARNPLUS_CONFIG", str(cfg_file))
    monkeypatch.setattr(skycontrol, "handle_changect", lambda cfg, mode: mode == "wx")
    monkeypatch.setattr(skycontrol, "handle_changeid", lambda cfg, mode: mode == "wx")
    played: list[tuple[str, list[Any]]] = []

    def fake_play(audio_file: str, nodes: list[Any], sounds_path: Path, **kwargs: Any) -> None:
        del sounds_path, kwargs
        played.append((audio_file, [dict(n) if isinstance(n, dict) else n for n in nodes]))

    monkeypatch.setattr(skycontrol, "play_audio_feedback", fake_play)
    monkeypatch.setattr(skycontrol.sys, "argv", ["skycontrol", command, "wx"])

    with pytest.raises(SystemExit) as exc_info:
        skycontrol.main()
    assert exc_info.value.code == 0

    if expected_nodes is None:
        assert played == []
    else:
        assert played == [(skycontrol.VALID_COMMANDS[command]["true_file"], expected_nodes)]
