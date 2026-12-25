"""
Remote ASL3 host & per-node test API handlers mixin.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import struct
import wave
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web
from aiohttp.web import Request, Response

from ...asterisk.manager import AsteriskError, AsteriskManager
from ...asterisk.remote import ensure_ssh_keypair
from ...audio.audio_utils import AudioSegment
from ...core.config import AppConfig

if TYPE_CHECKING:
    from ...core.application import SkywarnPlusApplication

logger = logging.getLogger(__name__)

_REPO_SOUNDS_DIR = Path(__file__).resolve().parents[4] / "SOUNDS"
_PKG_SOUNDS_DIR = Path("/usr/share/skywarnplus-ng/SOUNDS")


def format_authorize_command(public_key_line: str) -> str:
    """Build a shell-safe ``sudo skywarnplus-remote-authorize '...'`` command."""
    escaped = public_key_line.strip().replace("'", "'\"'\"'")
    return f"sudo skywarnplus-remote-authorize '{escaped}'"


def prepare_test_chime_wav(config: AppConfig) -> Path:
    """Return an 8 kHz 16-bit mono PCM WAV path suitable for local & remote Asterisk playback.

    Prefers ``<audio.sounds_path>/Boop.wav`` (falling back to packaged/repo ``SOUNDS/Boop.wav``),
    resampled to 8 kHz mono inside ``config.audio.temp_dir``. Synthesizes a short 880 Hz tone
    if no ``Boop.wav`` is present on disk (e.g. isolated unit tests).
    """
    temp_dir = Path(config.audio.temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(temp_dir, 0o755)
    except OSError:
        pass

    out_path = temp_dir / "swp_test_boop_8k.wav"
    candidates = [
        Path(config.audio.sounds_path) / "Boop.wav",
        _PKG_SOUNDS_DIR / "Boop.wav",
        _REPO_SOUNDS_DIR / "Boop.wav",
    ]
    src_path = next((p for p in candidates if p.is_file()), None)

    if src_path is not None:
        try:
            if out_path.is_file() and out_path.stat().st_mtime >= src_path.stat().st_mtime:
                return out_path
        except OSError:
            pass
        seg = AudioSegment.from_wav(str(src_path)).set_channels(1).set_frame_rate(8000)
        seg.export(str(out_path), format="wav")
        try:
            os.chmod(out_path, 0o644)
        except OSError:
            pass
        return out_path

    if not out_path.is_file():
        sample_rate = 8000
        duration_s = 0.18
        num_samples = int(sample_rate * duration_s)
        frames = bytearray()
        for i in range(num_samples):
            sample = int(12000.0 * math.sin(2.0 * math.pi * 880.0 * (i / sample_rate)))
            frames.extend(struct.pack("<h", sample))
        with wave.open(str(out_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(bytes(frames))
        try:
            os.chmod(out_path, 0o644)
        except OSError:
            pass
    return out_path


class HostsApiMixin:
    """Dashboard API endpoints for remote host key setup, connectivity probes, and node test audio."""

    app: SkywarnPlusApplication
    config: AppConfig

    def _get_or_build_asterisk_manager(self, *, validate_local: bool = True) -> AsteriskManager:
        app_mgr = getattr(self.app, "asterisk_manager", None) if self.app else None
        if isinstance(app_mgr, AsteriskManager):
            app_mgr.config = self.config.asterisk
            app_mgr.set_hosts(self.config.hosts, data_dir=self.config.data_dir)
            return app_mgr
        return AsteriskManager(
            self.config.asterisk,
            hosts=self.config.hosts,
            data_dir=self.config.data_dir,
            validate_local=validate_local,
        )

    async def api_hosts_ssh_key_handler(self, request: Request) -> Response:
        """GET /api/hosts/ssh-key -> central SSH Ed25519 public key and authorize command."""
        del request
        try:
            priv_path, public_line = await asyncio.to_thread(
                ensure_ssh_keypair, self.config.data_dir
            )
            return web.json_response(
                {
                    "public_key": public_line,
                    "key_path": str(priv_path),
                    "public_key_path": f"{priv_path}.pub",
                    "authorize_command": format_authorize_command(public_line),
                }
            )
        except Exception as exc:
            logger.error("Failed to load or generate SSH keypair: %s", exc, exc_info=True)
            return web.json_response(
                {"error": f"Failed to load SSH keypair: {exc}"},
                status=500,
            )

    async def api_hosts_test_handler(self, request: Request) -> Response:
        """POST /api/hosts/{name}/test -> probe remote host via SSH agent."""
        host_name = (request.match_info.get("name") or "").strip()
        if not host_name:
            return web.json_response({"ok": False, "error": "Missing host name"}, status=400)
        if host_name not in self.config.hosts:
            return web.json_response(
                {"ok": False, "error": f"Unknown remote host: {host_name}"},
                status=404,
            )

        try:
            manager = self._get_or_build_asterisk_manager(validate_local=False)
            probe = await manager.probe_remote_host(host_name)
            return web.json_response(probe)
        except Exception as exc:
            logger.error("Error probing remote host %s: %s", host_name, exc, exc_info=True)
            return web.json_response(
                {"ok": False, "host": host_name, "reachable": False, "error": str(exc)},
                status=500,
            )

    async def api_nodes_test_audio_handler(self, request: Request) -> Response:
        """POST /api/nodes/{node}/test-audio -> play Boop chime on a single local or remote node."""
        node_raw = (request.match_info.get("node") or "").strip()
        try:
            node_num = int(node_raw)
            if node_num <= 0:
                raise ValueError("Node number must be positive")
        except ValueError:
            return web.json_response(
                {"ok": False, "error": f"Invalid node number: {node_raw!r}"},
                status=400,
            )

        configured_nodes = self.config.asterisk.get_nodes_list()
        if node_num not in configured_nodes:
            return web.json_response(
                {"ok": False, "error": f"Node {node_num} is not configured in asterisk.nodes"},
                status=404,
            )

        host_name = self.config.asterisk.get_host_for_node(node_num)
        playback_mode = self.config.asterisk.get_playback_mode_for_node(node_num)

        try:
            chime_path = await asyncio.to_thread(prepare_test_chime_wav, self.config)
            manager = self._get_or_build_asterisk_manager()
            played = await manager.play_audio_on_node(node_num, chime_path)
            return web.json_response(
                {
                    "ok": bool(played),
                    "node": node_num,
                    "host": host_name,
                    "playback_mode": playback_mode,
                    "error": None if played else f"Playback failed on node {node_num}",
                }
            )
        except AsteriskError as exc:
            return web.json_response(
                {
                    "ok": False,
                    "node": node_num,
                    "host": host_name,
                    "playback_mode": playback_mode,
                    "error": str(exc),
                }
            )
        except Exception as exc:
            logger.error("Error testing audio on node %s: %s", node_num, exc, exc_info=True)
            return web.json_response(
                {
                    "ok": False,
                    "node": node_num,
                    "host": host_name,
                    "playback_mode": playback_mode,
                    "error": str(exc),
                },
                status=500,
            )
