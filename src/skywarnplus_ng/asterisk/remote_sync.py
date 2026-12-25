"""
Per-host remote synchronization for tail messages, WX courtesy tones, and WX ID swaps.

Each remote host receives assets computed from the active alerts matching ONLY the union of
counties/forecast zones monitored by nodes on that host, pushed over SSH via
``RemoteHostClient.put_asset`` / ``rm_tail`` with hash and mode caching so unchanged poll
cycles make zero SSH transfers.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import logging
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from ..core.models import WeatherAlert
from .remote import RemoteHostError

if TYPE_CHECKING:
    from ..audio.tail_message import TailMessageManager
    from ..core.config import AppConfig
    from ..location.mobile_counties import MobileCountyService
    from .manager import AsteriskManager

logger = logging.getLogger(__name__)


def alerts_match_patterns(alerts: list[WeatherAlert], patterns: list[str]) -> bool:
    """True if any alert's event name matches any glob pattern in ``patterns``."""
    if not alerts or not patterns:
        return False
    events = {alert.event for alert in alerts}
    for event in events:
        for pattern in patterns:
            if fnmatch.fnmatch(event, pattern):
                return True
    return False


def filter_alerts_for_host(
    alerts: list[WeatherAlert],
    host_name: str,
    config: AppConfig,
    mobile_service: MobileCountyService | None = None,
) -> list[WeatherAlert]:
    """
    Filter ``alerts`` to those overlapping the areas monitored by nodes on ``host_name``.

    - If at least one node on ``host_name`` monitors all enabled counties, returns ``alerts``.
    - If ``host_name`` has nodes configured and their effective county union is empty (e.g. a
      GPS-only node with no fix), returns ``[]``.
    - If no nodes in ``asterisk.nodes`` reference ``host_name`` (a standalone target), returns
      ``alerts``.
    """
    if not alerts:
        return []

    has_host_nodes = any(
        (nc := config.asterisk.get_node_config(n)) is not None and nc.host == host_name
        for n in config.asterisk.get_nodes_list()
    )
    if not has_host_nodes:
        return list(alerts)

    if mobile_service is not None:
        allowed = mobile_service.get_effective_counties_for_host(host_name)
    else:
        allowed_set: set[str] = set()
        enabled = {c.code for c in config.counties if c.enabled}
        monitors_all = False
        for node_num in config.asterisk.get_nodes_list():
            nc = config.asterisk.get_node_config(node_num)
            if nc is None or nc.host != host_name:
                continue
            if nc.counties:
                allowed_set.update(set(nc.counties) & enabled)
            elif not nc.gps_controlled and not nc.gps_only:
                monitors_all = True
                break
        allowed = None if monitors_all else allowed_set

    if allowed is None:
        return list(alerts)
    if not allowed:
        return []
    return [alert for alert in alerts if set(alert.county_codes) & allowed]


def _render_tail(
    tail_mgr: TailMessageManager, alerts: list[WeatherAlert], out_file: Path
) -> tuple[bool, bool]:
    """Build a tail file; returns ``(ok, complete)`` read on the building thread."""
    ok = tail_mgr.build_tail_message(alerts, out_file)
    return bool(ok), bool(tail_mgr.last_render_complete)


def _remote_dir_join(remote_dir: Path, filename: str) -> str:
    """Join ``filename`` onto ``remote_dir`` (or pass bare ``filename`` when ``remote_dir`` is '.')."""
    raw = str(remote_dir).strip()
    if not raw or raw == ".":
        return filename
    return str(PurePosixPath(raw) / filename)


class RemoteAssetSyncer:
    """Pushes per-host tail messages, courtesy tones, and ID files to remote ASL3 hosts."""

    def __init__(
        self,
        config: AppConfig,
        asterisk_manager: AsteriskManager,
        mobile_county_service: MobileCountyService | None = None,
        tail_message_manager: TailMessageManager | None = None,
    ) -> None:
        self.config = config
        self.asterisk_manager = asterisk_manager
        self.mobile_county_service = mobile_county_service
        self.tail_message_manager = tail_message_manager
        # Mode records start with the host client's asset-state generation, so a replaced
        # client (changed host config) or a reset remote state never matches an old record.
        self._ct_modes: dict[
            str, tuple[int | None, str, Path, tuple[tuple[str, str, str], ...]]
        ] = {}
        self._id_modes: dict[str, tuple[int | None, str, Path, str, str, str]] = {}
        self._tail_cache: dict[str, Path] = {}

    def _client_generation(self, host_name: str) -> int | None:
        """Asset-state generation of ``host_name``'s client, or ``None`` if unavailable."""
        try:
            client = self.asterisk_manager.get_remote_client(host_name)
        except RemoteHostError:
            return None
        return client.asset_state_generation()

    def _cache_dir(self) -> Path:
        path = Path(self.config.data_dir) / "remote-tail-cache"
        path.mkdir(mode=0o755, parents=True, exist_ok=True)
        return path

    def _ensure_tail_manager(self) -> TailMessageManager | None:
        if self.tail_message_manager is not None:
            return self.tail_message_manager
        if not self.config.alerts.tail_message:
            return None
        from ..audio.tail_message import TailMessageManager as TailMgr

        tail_path = self.config.alerts.tail_message_path or (
            Path(self.config.data_dir) / "wx-tail.wav"
        )
        try:
            self.tail_message_manager = TailMgr(
                audio_config=self.config.audio,
                alert_config=self.config.alerts,
                filtering_config=self.config.filtering,
                tail_message_path=tail_path,
                audio_delay_ms=self.config.asterisk.audio_delay,
                with_county_names=self.config.alerts.tail_message_counties,
                suffix_file=self.config.alerts.tail_message_suffix,
            )
        except Exception as e:
            logger.error("Failed to initialize tail message builder for remote targets: %s", e)
            return None
        return self.tail_message_manager

    def _tail_signature(self, alerts: list[WeatherAlert]) -> str:
        digest = hashlib.sha256()
        cfg = self.config
        settings_part = (
            f"counties={cfg.alerts.tail_message_counties}|"
            f"suffix={cfg.alerts.tail_message_suffix}|"
            f"delay={cfg.asterisk.audio_delay}|"
            f"engine={cfg.audio.tts.engine}|voice={cfg.audio.tts.voice}|"
            f"speed={cfg.audio.tts.speed}|rate={cfg.audio.tts.sample_rate}"
        )
        digest.update(settings_part.encode())
        for alert in sorted(alerts, key=lambda a: a.id):
            digest.update(f"|{alert.id}:{alert.event}:{alert.area_desc or ''}".encode())
        return digest.hexdigest()[:24]

    async def sync_all(self, current_alerts: list[WeatherAlert]) -> None:
        """Synchronize remote tail messages, courtesy tones, and IDs concurrently."""
        await asyncio.gather(
            self.sync_tail_messages(current_alerts),
            self.sync_courtesy_tones(current_alerts),
            self.sync_ids(current_alerts),
        )

    async def sync_tail_messages(self, current_alerts: list[WeatherAlert]) -> None:
        targets = self.config.alerts.tail_message_targets
        if not targets:
            return

        if not self.config.alerts.tail_message:
            await asyncio.gather(
                *(
                    self._rm_host_tail(host_name, str(dest_path))
                    for host_name, dest_path in targets.items()
                )
            )
            return

        tail_mgr = self._ensure_tail_manager()
        if tail_mgr is None:
            return

        rendered_by_sig: dict[str, Path] = {}
        render_tasks: dict[str, tuple[list[WeatherAlert], Path]] = {}
        host_plan: list[tuple[str, str, str | None]] = []

        for host_name, dest_path in targets.items():
            host_alerts = filter_alerts_for_host(
                current_alerts, host_name, self.config, self.mobile_county_service
            )
            included = tail_mgr.filter_included_alerts(host_alerts)
            remote_dest = str(dest_path)
            if not included:
                host_plan.append((host_name, remote_dest, None))
                continue
            sig = self._tail_signature(included)
            cached = self._tail_cache.get(sig)
            if cached is not None and cached.is_file():
                rendered_by_sig[sig] = cached
            elif sig not in render_tasks:
                out_file = self._cache_dir() / f"tail-{sig}.wav"
                render_tasks[sig] = (included, out_file)
            host_plan.append((host_name, remote_dest, sig))

        incomplete: list[Path] = []
        for sig, (included_alerts, out_file) in render_tasks.items():
            ok, complete = await asyncio.to_thread(
                _render_tail, tail_mgr, included_alerts, out_file
            )
            if not ok or not out_file.is_file():
                continue
            rendered_by_sig[sig] = out_file
            if complete:
                self._tail_cache[sig] = out_file
                self._prune_tail_cache(keep=set(rendered_by_sig.keys()))
            else:
                # Push what was rendered, but render again next poll so TTS can recover.
                logger.warning(
                    "Remote tail message is missing alert audio; it will be rebuilt next poll"
                )
                incomplete.append(out_file)

        push_coros = []
        for host_name, remote_dest, plan_sig in host_plan:
            if plan_sig is None:
                push_coros.append(self._rm_host_tail(host_name, remote_dest))
            elif plan_sig in rendered_by_sig:
                push_coros.append(
                    self._push_host_asset(host_name, "tail", rendered_by_sig[plan_sig], remote_dest)
                )
        if push_coros:
            await asyncio.gather(*push_coros)
        for path in incomplete:
            path.unlink(missing_ok=True)

    def _prune_tail_cache(self, keep: set[str]) -> None:
        for sig in [s for s in self._tail_cache if s not in keep]:
            path = self._tail_cache.pop(sig, None)
            if path is not None:
                path.unlink(missing_ok=True)

    async def sync_courtesy_tones(
        self, current_alerts: list[WeatherAlert], *, force_mode: str | None = None
    ) -> None:
        ct_cfg = self.config.asterisk.courtesy_tones
        if not ct_cfg.enabled or not ct_cfg.targets or not ct_cfg.tones:
            return

        tones_fingerprint = tuple(
            sorted(
                (ct_key, str(tones.get("Normal") or ""), str(tones.get("WX") or ""))
                for ct_key, tones in ct_cfg.tones.items()
            )
        )
        coros = []
        for host_name, remote_dir in ct_cfg.targets.items():
            if force_mode is not None:
                mode = force_mode.lower()
            else:
                host_alerts = filter_alerts_for_host(
                    current_alerts, host_name, self.config, self.mobile_county_service
                )
                mode = "wx" if alerts_match_patterns(host_alerts, ct_cfg.ct_alerts) else "normal"
            generation = self._client_generation(host_name)
            state_sig = (generation, mode, remote_dir, tones_fingerprint)
            if force_mode is None and self._ct_modes.get(host_name) == state_sig:
                continue
            coros.append(
                self._sync_host_courtesy_tones(
                    host_name, remote_dir, mode, state_sig, force=force_mode is not None
                )
            )
        if coros:
            await asyncio.gather(*coros)

    async def _sync_host_courtesy_tones(
        self,
        host_name: str,
        remote_dir: Path,
        mode: str,
        state_sig: tuple[int | None, str, Path, tuple[tuple[str, str, str], ...]],
        *,
        force: bool,
    ) -> None:
        ct_cfg = self.config.asterisk.courtesy_tones
        mode_key = "Normal" if mode == "normal" else "WX"
        # A partial transition leaves the remote tones in an unknown mixed state.
        self._ct_modes.pop(host_name, None)
        all_ok = True
        for ct_key, tone_settings in ct_cfg.tones.items():
            target_tone = tone_settings.get(mode_key)
            if not target_tone:
                continue
            source_file = Path(ct_cfg.tone_dir) / target_tone
            if not source_file.is_file():
                logger.error("Remote CT source tone missing for %s: %s", ct_key, source_file)
                all_ok = False
                continue
            dest_ext = source_file.suffix if source_file.suffix else ".ulaw"
            remote_dest = _remote_dir_join(remote_dir, f"{ct_key}{dest_ext}")
            ok = await self._push_host_asset(
                host_name, "tone", source_file, remote_dest, force=force
            )
            all_ok = all_ok and ok
        if all_ok:
            self._ct_modes[host_name] = state_sig
            logger.info("Remote courtesy tones on %s set to %s mode", host_name, mode)

    async def sync_ids(
        self, current_alerts: list[WeatherAlert], *, force_mode: str | None = None
    ) -> None:
        id_cfg = self.config.asterisk.id_change
        if not id_cfg.enabled or not id_cfg.targets:
            return

        coros = []
        for host_name, remote_dir in id_cfg.targets.items():
            if force_mode is not None:
                mode = force_mode.upper()
            else:
                host_alerts = filter_alerts_for_host(
                    current_alerts, host_name, self.config, self.mobile_county_service
                )
                mode = "WX" if alerts_match_patterns(host_alerts, id_cfg.id_alerts) else "NORMAL"
            state_sig = (
                self._client_generation(host_name),
                mode,
                remote_dir,
                id_cfg.normal_id,
                id_cfg.wx_id,
                id_cfg.rpt_id,
            )
            if force_mode is None and self._id_modes.get(host_name) == state_sig:
                continue
            coros.append(
                self._sync_host_id(
                    host_name, remote_dir, mode, state_sig, force=force_mode is not None
                )
            )
        if coros:
            await asyncio.gather(*coros)

    async def _sync_host_id(
        self,
        host_name: str,
        remote_dir: Path,
        mode: str,
        state_sig: tuple[int | None, str, Path, str, str, str],
        *,
        force: bool,
    ) -> None:
        # The install can complete even when its reply is lost; the old mode is no longer known.
        self._id_modes.pop(host_name, None)
        id_cfg = self.config.asterisk.id_change
        source_name = id_cfg.wx_id if mode == "WX" else id_cfg.normal_id
        source_file = Path(id_cfg.id_dir) / source_name
        if not source_file.is_file():
            logger.error("Remote ID source file missing (%s): %s", mode, source_file)
            return
        remote_dest = _remote_dir_join(remote_dir, id_cfg.rpt_id)
        if await self._push_host_asset(host_name, "id", source_file, remote_dest, force=force):
            self._id_modes[host_name] = state_sig
            logger.info("Remote ID on %s set to %s mode", host_name, mode)

    async def _push_host_asset(
        self,
        host_name: str,
        kind: str,
        local_path: Path,
        remote_dest: str,
        *,
        force: bool = False,
    ) -> bool:
        try:
            client = self.asterisk_manager.get_remote_client(host_name)
            if kind == "tail":
                await client.put_asset("tail", local_path, remote_dest, force=force)
            elif kind == "tone":
                await client.put_asset("tone", local_path, remote_dest, force=force)
            elif kind == "id":
                await client.put_asset("id", local_path, remote_dest, force=force)
            else:
                raise ValueError(f"Unknown asset kind: {kind}")
            return True
        except RemoteHostError as e:
            logger.error("Failed to push %s asset to %s (%s): %s", kind, host_name, remote_dest, e)
            return False
        except Exception as e:
            logger.error(
                "Unexpected error pushing %s asset to %s: %s",
                kind,
                host_name,
                e,
                exc_info=True,
            )
            return False

    async def _rm_host_tail(self, host_name: str, remote_dest: str) -> bool:
        try:
            client = self.asterisk_manager.get_remote_client(host_name)
            await client.rm_tail(remote_dest)
            return True
        except RemoteHostError as e:
            logger.error("Failed to remove tail message on %s (%s): %s", host_name, remote_dest, e)
            return False
        except Exception as e:
            logger.error("Unexpected error removing tail message on %s: %s", host_name, e)
            return False
