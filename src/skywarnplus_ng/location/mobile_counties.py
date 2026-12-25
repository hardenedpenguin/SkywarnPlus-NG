"""Mobile zone resolution using gpsd (local and per-remote-host) and NWS point lookup."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .gpsd import GpsFix, poll_gpsd_fix

if TYPE_CHECKING:
    from ..api.nws_client import NWSClient
    from ..core.config import AppConfig, NodeConfig, RemoteHostConfig

logger = logging.getLogger(__name__)

LOCAL_GPS_SOURCE = "__local__"


def host_gps_source(host_name: str) -> str:
    """GPS source key for a remote host with its own gpsd/static position config."""
    return f"host:{host_name}"


def _valid_gps_fix_with_thresholds(
    fix: GpsFix, stale_seconds: int, min_accuracy_meters: float | None
) -> bool:
    age_seconds = (datetime.now(UTC) - fix.fix_time).total_seconds()
    if age_seconds > stale_seconds:
        return False
    if (
        min_accuracy_meters is not None
        and fix.accuracy_m is not None
        and fix.accuracy_m > min_accuracy_meters
    ):
        return False
    return True


def _valid_gps_fix(fix: GpsFix, config: AppConfig) -> bool:
    return _valid_gps_fix_with_thresholds(
        fix, config.gpsd.stale_seconds, config.gpsd.min_accuracy_meters
    )


@dataclass
class _GpsSourceState:
    """Tracked fix, staleness, and hysteresis state for a single GPS source."""

    active_zone: str | None = None
    active_zone_name: str | None = None
    candidate_zone: str | None = None
    candidate_polls: int = 0
    last_fix: GpsFix | None = None
    last_refresh_at: datetime | None = None
    gps_active: bool = False
    inactive_reason: str | None = None
    position_source: str | None = None

    def effective_zone(self) -> str | None:
        """Forecast zone used for polling; active zone, or candidate while switching."""
        if self.active_zone:
            return self.active_zone
        return self.candidate_zone


class MobileCountyService:
    """Resolve effective NWS zones for GPS-controlled nodes (local and per-host)."""

    def __init__(self, config: AppConfig, nws_client: NWSClient) -> None:
        self.config = config
        self.nws_client = nws_client
        self._sources: dict[str, _GpsSourceState] = {LOCAL_GPS_SOURCE: _GpsSourceState()}
        self._last_refresh_at: datetime | None = None

    def _source_state(self, source_key: str) -> _GpsSourceState:
        return self._sources.setdefault(source_key, _GpsSourceState())

    @property
    def _last_fix(self) -> GpsFix | None:
        return self._source_state(LOCAL_GPS_SOURCE).last_fix

    @_last_fix.setter
    def _last_fix(self, value: GpsFix | None) -> None:
        self._source_state(LOCAL_GPS_SOURCE).last_fix = value

    def _primary_source_key(self) -> str:
        nodes_by_source = self._controlled_nodes_by_source()
        if LOCAL_GPS_SOURCE in nodes_by_source or not nodes_by_source:
            return LOCAL_GPS_SOURCE
        return next(iter(nodes_by_source))

    @property
    def active_gps_county_code(self) -> str | None:
        """Active GPS zone code for the primary GPS source."""
        return self._source_state(self._primary_source_key()).active_zone

    @property
    def active_gps_county_name(self) -> str | None:
        return self._source_state(self._primary_source_key()).active_zone_name

    def is_gps_active(self, source_key: str | None = None) -> bool:
        if source_key is not None:
            return self._source_state(source_key).gps_active
        return any(state.gps_active for state in self._sources.values())

    def has_any_gpsd_enabled(self) -> bool:
        """True when local gpsd or any remote host's gpsd is enabled."""
        if self.config.gpsd.enabled:
            return True
        return any(
            bool(host_cfg.gpsd and host_cfg.gpsd.enabled) for host_cfg in self.config.hosts.values()
        )

    def get_position(self, source_key: str = LOCAL_GPS_SOURCE) -> tuple[float, float] | None:
        """Return lat/lon from a fresh gpsd fix for ``source_key`` when available."""
        state = self._source_state(source_key)
        if not state.last_fix:
            return None
        stale_seconds, min_acc, _ = self._thresholds_for_source(source_key)
        if not _valid_gps_fix_with_thresholds(state.last_fix, stale_seconds, min_acc):
            return None
        return state.last_fix.latitude, state.last_fix.longitude

    def _static_position(self, source_key: str = LOCAL_GPS_SOURCE) -> tuple[float, float] | None:
        if source_key.startswith("host:"):
            host_name = source_key.removeprefix("host:")
            host_cfg = self.config.hosts.get(host_name)
            if (
                host_cfg is not None
                and host_cfg.gpsd is not None
                and host_cfg.gpsd.static_lat is not None
                and host_cfg.gpsd.static_lon is not None
            ):
                return float(host_cfg.gpsd.static_lat), float(host_cfg.gpsd.static_lon)
            return None
        pos = self.config.geo_hazard_position
        if pos.static_lat is not None and pos.static_lon is not None:
            return float(pos.static_lat), float(pos.static_lon)
        return None

    def _host_has_dedicated_gps_source(self, host_cfg: RemoteHostConfig | None) -> bool:
        if host_cfg is None or host_cfg.gpsd is None:
            return False
        if host_cfg.gpsd.enabled:
            return True
        return host_cfg.gpsd.static_lat is not None and host_cfg.gpsd.static_lon is not None

    def get_source_key_for_node(self, node_number: int) -> str:
        """
        GPS source key for ``node_number``.

        Uses ``host:<name>`` when the node's remote host configures its own gpsd (or
        host-specific static coordinates); otherwise falls back to ``"__local__"``.
        """
        node_config = self.config.asterisk.get_node_config(node_number)
        if node_config is not None and node_config.host:
            host_cfg = self.config.hosts.get(node_config.host)
            if self._host_has_dedicated_gps_source(host_cfg):
                return host_gps_source(node_config.host)
        return LOCAL_GPS_SOURCE

    def _thresholds_for_source(self, source_key: str) -> tuple[int, float | None, int]:
        """Return ``(stale_seconds, min_accuracy_meters, hysteresis_polls)`` for a source."""
        stale = self.config.gpsd.stale_seconds
        min_acc = self.config.gpsd.min_accuracy_meters
        hyst = max(1, int(self.config.gpsd.hysteresis_polls))
        if source_key.startswith("host:"):
            host_cfg = self.config.hosts.get(source_key.removeprefix("host:"))
            if host_cfg is not None and host_cfg.gpsd is not None:
                if host_cfg.gpsd.stale_seconds is not None:
                    stale = host_cfg.gpsd.stale_seconds
                if host_cfg.gpsd.min_accuracy_meters is not None:
                    min_acc = host_cfg.gpsd.min_accuracy_meters
                if host_cfg.gpsd.hysteresis_polls is not None:
                    hyst = max(1, int(host_cfg.gpsd.hysteresis_polls))
        return stale, min_acc, hyst

    def _source_monitoring_configured(self, source_key: str) -> bool:
        if source_key.startswith("host:"):
            host_cfg = self.config.hosts.get(source_key.removeprefix("host:"))
            return self._host_has_dedicated_gps_source(host_cfg)
        pos = self.config.geo_hazard_position
        if self.config.gpsd.enabled and pos.use_gps_position:
            return True
        return self._static_position(LOCAL_GPS_SOURCE) is not None

    def _position_monitoring_configured(self) -> bool:
        """True when at least one GPS-controlled node can resolve an NWS forecast zone."""
        nodes_by_source = self._controlled_nodes_by_source()
        if not nodes_by_source:
            return False
        return any(self._source_monitoring_configured(key) for key in nodes_by_source)

    def is_position_monitoring_configured(self) -> bool:
        """Public check for whether position-based NWS zone monitoring is configured."""
        return self._position_monitoring_configured()

    async def _resolve_source_coordinates(
        self, source_key: str
    ) -> tuple[tuple[float, float, str] | None, str | None]:
        """
        Resolve coordinates for NWS forecast zone lookup on ``source_key``.

        Prefers a fresh gpsd fix when enabled; falls back to static latitude/longitude.
        Returns ``(coords, inactive_reason)``.
        """
        state = self._source_state(source_key)
        stale_seconds, min_accuracy_m, _ = self._thresholds_for_source(source_key)
        static = self._static_position(source_key)

        gpsd_enabled = False
        gpsd_host = self.config.gpsd.host
        gpsd_port = self.config.gpsd.port
        connect_timeout = float(self.config.gpsd.connect_timeout_seconds)

        if source_key.startswith("host:"):
            host_name = source_key.removeprefix("host:")
            host_cfg = self.config.hosts.get(host_name)
            if host_cfg is not None and host_cfg.gpsd is not None and host_cfg.gpsd.enabled:
                gpsd_enabled = True
                gpsd_host = host_cfg.gpsd.host or host_cfg.address
                gpsd_port = host_cfg.gpsd.port
                if host_cfg.gpsd.connect_timeout_seconds is not None:
                    connect_timeout = float(host_cfg.gpsd.connect_timeout_seconds)
        else:
            pos_cfg = self.config.geo_hazard_position
            gpsd_enabled = bool(self.config.gpsd.enabled and pos_cfg.use_gps_position)

        if gpsd_enabled:
            try:
                fix = await poll_gpsd_fix(
                    host=gpsd_host,
                    port=gpsd_port,
                    timeout=connect_timeout,
                )
            except (OSError, EOFError, TimeoutError, ValueError) as exc:
                # e.g. the connection resets after it was established
                logger.warning(
                    "gpsd poll failed for %s (%s:%s): %s", source_key, gpsd_host, gpsd_port, exc
                )
                fix = None
            if fix is None:
                if static:
                    return (static[0], static[1], "static"), None
                return None, "no_fix"

            if (datetime.now(UTC) - fix.fix_time).total_seconds() > stale_seconds:
                if static:
                    return (static[0], static[1], "static"), None
                return None, "stale"

            if (
                min_accuracy_m is not None
                and fix.accuracy_m is not None
                and fix.accuracy_m > min_accuracy_m
            ):
                if static:
                    return (static[0], static[1], "static"), None
                return None, "low_accuracy"

            state.last_fix = fix
            return (fix.latitude, fix.longitude, "gpsd"), None

        if static:
            return (static[0], static[1], "static"), None
        return None, "no_position"

    def _iter_node_configs(self) -> list[NodeConfig]:
        from ..core.config import NodeConfig as NodeCfg

        out: list[NodeConfig] = []
        for node in self.config.asterisk.nodes:
            if isinstance(node, int):
                continue
            if hasattr(node, "gps_controlled"):
                out.append(node)
            elif isinstance(node, dict):
                out.append(NodeCfg(**node))
        return out

    def get_gps_controlled_nodes(self) -> list[int]:
        """Return all node numbers marked ``gps_controlled``."""
        return [nc.number for nc in self._iter_node_configs() if nc.gps_controlled]

    def get_gps_controlled_node(self) -> int | None:
        """Return the first node number marked ``gps_controlled``, if any."""
        nodes = self.get_gps_controlled_nodes()
        return nodes[0] if nodes else None

    def _controlled_nodes_by_source(self) -> dict[str, list[int]]:
        grouped: dict[str, list[int]] = {}
        for nc in self._iter_node_configs():
            if nc.gps_controlled:
                key = self.get_source_key_for_node(nc.number)
                grouped.setdefault(key, []).append(nc.number)
        return grouped

    async def refresh(self) -> None:
        """Update active NWS forecast zones for all configured GPS sources."""
        now = datetime.now(UTC)
        self._last_refresh_at = now
        nodes_by_source = self._controlled_nodes_by_source()

        if not nodes_by_source:
            for key in list(self._sources):
                self._set_source_inactive(key, "no_gps_node", [])
            return

        for key in list(self._sources):
            if key not in nodes_by_source:
                self._set_source_inactive(key, "no_gps_node", [])

        await asyncio.gather(
            *(
                self._refresh_source_isolated(key, nodes, now)
                for key, nodes in nodes_by_source.items()
            )
        )

    async def _refresh_source_isolated(
        self, source_key: str, controlled_nodes: list[int], now: datetime
    ) -> None:
        """Refresh one source; a failure falls back to inactive without affecting others."""
        try:
            await self._refresh_source(source_key, controlled_nodes, now)
        except Exception as exc:
            logger.warning("GPS source %s refresh failed: %s", source_key, exc, exc_info=True)
            self._set_source_inactive(source_key, "error", controlled_nodes)

    async def _refresh_source(
        self, source_key: str, controlled_nodes: list[int], now: datetime
    ) -> None:
        state = self._source_state(source_key)
        state.last_refresh_at = now

        if not self._source_monitoring_configured(source_key):
            self._set_source_inactive(source_key, "disabled", controlled_nodes)
            return

        resolved_coords, inactive_reason = await self._resolve_source_coordinates(source_key)
        if not resolved_coords:
            self._set_source_inactive(
                source_key, inactive_reason or "no_position", controlled_nodes
            )
            return

        latitude, longitude, position_source = resolved_coords
        state.position_source = position_source
        zone_resolved = await self.nws_client.resolve_forecast_zone_from_coordinates(
            latitude, longitude
        )
        if not zone_resolved:
            self._set_source_inactive(source_key, "zone_unresolved", controlled_nodes)
            return

        zone_code, zone_name = zone_resolved
        _, _, threshold = self._thresholds_for_source(source_key)
        self._apply_hysteresis(source_key, state, zone_code, zone_name, threshold)
        effective = state.effective_zone()
        if effective:
            state.gps_active = True
            if (
                state.candidate_zone
                and state.active_zone
                and state.candidate_zone != state.active_zone
            ):
                state.inactive_reason = "hysteresis_pending"
            else:
                state.inactive_reason = None
        else:
            state.gps_active = False
            state.inactive_reason = "hysteresis_pending"

    def _apply_hysteresis(
        self,
        source_key: str,
        state: _GpsSourceState,
        zone_code: str,
        zone_name: str,
        threshold: int,
    ) -> None:
        source_label = "" if source_key == LOCAL_GPS_SOURCE else f" [{source_key}]"
        # First acquisition: lock immediately (hysteresis is for zone switches while moving)
        if state.active_zone is None:
            state.active_zone = zone_code
            state.active_zone_name = zone_name
            state.candidate_zone = zone_code
            state.candidate_polls = threshold
            logger.info("GPS forecast zone acquired%s: %s (%s)", source_label, zone_code, zone_name)
            return

        if zone_code == state.active_zone:
            state.candidate_zone = zone_code
            state.candidate_polls = threshold
            state.active_zone_name = zone_name
            return

        if zone_code == state.candidate_zone:
            state.candidate_polls += 1
        else:
            state.candidate_zone = zone_code
            state.candidate_polls = 1

        if state.candidate_polls >= threshold:
            if state.active_zone != zone_code:
                logger.info(
                    "GPS forecast zone changed%s: %s -> %s (%s)",
                    source_label,
                    state.active_zone,
                    zone_code,
                    zone_name,
                )
            state.active_zone = zone_code
            state.active_zone_name = zone_name

    def _set_source_inactive(
        self, source_key: str, reason: str, controlled_nodes: list[int]
    ) -> None:
        state = self._source_state(source_key)
        if state.gps_active:
            logger.info(
                "GPS mobile county inactive (%s) for source %s (nodes %s)",
                reason,
                source_key,
                controlled_nodes,
            )
        state.gps_active = False
        state.inactive_reason = reason
        state.active_zone = None
        state.active_zone_name = None
        state.candidate_zone = None
        state.candidate_polls = 0
        state.position_source = None

    def _enabled_county_codes(self) -> set[str]:
        return {county.code for county in self.config.counties if county.enabled}

    def _node_is_gps_controlled(self, node_number: int) -> bool:
        node_config = self.config.asterisk.get_node_config(node_number)
        return bool(node_config and node_config.gps_controlled)

    def is_gps_only_node(self, node_number: int) -> bool:
        """True when the node uses GPS exclusively with no static county fallback."""
        return self._is_gps_only_node(node_number)

    def _is_gps_only_node(self, node_number: int) -> bool:
        """True when the node uses GPS exclusively with no static county fallback."""
        node_config = self.config.asterisk.get_node_config(node_number)
        if not node_config or not node_config.gps_controlled:
            return False
        if node_config.gps_only:
            return True
        return not node_config.counties

    def _static_counties_for_node(self, node_number: int) -> set[str] | None:
        """Static county set for a node. None means all enabled counties."""
        if self._is_gps_only_node(node_number):
            return set()
        static = self.config.asterisk.get_counties_for_node(node_number)
        enabled = self._enabled_county_codes()
        if static:
            return set(static) & enabled
        if enabled:
            return None
        return set()

    def get_fetch_counties(self) -> list[str]:
        """Zone/county codes to poll from NWS this cycle."""
        fetch: set[str] = set()
        enabled = self._enabled_county_codes()

        for node_number in self.config.asterisk.get_nodes_list():
            if self._node_is_gps_controlled(node_number):
                source_key = self.get_source_key_for_node(node_number)
                state = self._source_state(source_key)
                if state.gps_active:
                    effective = state.effective_zone()
                    if effective:
                        fetch.add(effective)
                    continue

            static = self._static_counties_for_node(node_number)
            if static is None:
                fetch.update(enabled)
            else:
                fetch.update(static)

        return sorted(fetch)

    def get_effective_counties_for_node(self, node_number: int) -> set[str] | None:
        """
        Counties used for per-node alert display and announcements.

        Returns None when the node monitors all enabled counties (non-GPS mode).
        """
        if self._node_is_gps_controlled(node_number):
            source_key = self.get_source_key_for_node(node_number)
            state = self._source_state(source_key)
            if state.gps_active:
                effective = state.effective_zone()
                if effective:
                    return {effective}
        return self._static_counties_for_node(node_number)

    def get_effective_counties_for_host(self, host_name: str) -> set[str] | None:
        """
        Union of effective county/zone codes monitored by nodes on ``host_name``.

        Returns ``None`` when at least one node on ``host_name`` monitors all enabled counties,
        or an empty set when no nodes use ``host_name`` (or all of its GPS-only nodes are
        currently inactive).
        """
        host_nodes: list[int] = []
        for node_number in self.config.asterisk.get_nodes_list():
            nc = self.config.asterisk.get_node_config(node_number)
            if nc is not None and nc.host == host_name:
                host_nodes.append(node_number)
        if not host_nodes:
            return set()
        union: set[str] = set()
        for node_number in host_nodes:
            effective = self.get_effective_counties_for_node(node_number)
            if effective is None:
                return None
            union.update(effective)
        return union

    def get_nodes_for_counties(self, alert_county_codes: list[str]) -> list[int]:
        """Determine target nodes for an alert, honoring per-source GPS forecast zone overrides."""
        if not alert_county_codes:
            return []

        alert_set = set(alert_county_codes)
        result: list[int] = []

        for node in self.config.asterisk.nodes:
            if isinstance(node, int):
                result.append(node)
                continue

            if hasattr(node, "number"):
                node_number = node.number
                node_counties = node.counties
                gps_controlled = bool(getattr(node, "gps_controlled", False))
            elif isinstance(node, dict):
                node_number = int(node.get("number", 0))
                node_counties = node.get("counties")
                gps_controlled = bool(node.get("gps_controlled", False))
            else:
                continue

            if gps_controlled:
                source_key = self.get_source_key_for_node(node_number)
                state = self._source_state(source_key)
                effective = state.effective_zone()
                if state.gps_active and effective:
                    if effective in alert_set:
                        result.append(node_number)
                elif self._is_gps_only_node(node_number):
                    continue
                elif node_counties:
                    if any(code in node_counties for code in alert_set):
                        result.append(node_number)
                else:
                    result.append(node_number)
            elif node_counties:
                if any(code in node_counties for code in alert_set):
                    result.append(node_number)
            else:
                result.append(node_number)

        return sorted(set(result))

    def get_active_gps_zones(self) -> dict[str, str | None]:
        """Mapping of active GPS zone codes to zone names across all GPS sources."""
        zones: dict[str, str | None] = {}
        for state in self._sources.values():
            effective = state.effective_zone()
            if state.gps_active and effective:
                zones[effective] = state.active_zone_name
        return zones

    def get_monitored_county_codes(self) -> set[str]:
        """All zone/county codes currently in use for alert filtering."""
        monitored = self._enabled_county_codes()
        monitored.update(self.get_active_gps_zones().keys())
        return monitored

    def get_node_gps_status(self, node_number: int) -> dict[str, Any] | None:
        """Per-node GPS status dictionary, or ``None`` when the node is not GPS-controlled."""
        if not self._node_is_gps_controlled(node_number):
            return None
        source_key = self.get_source_key_for_node(node_number)
        state = self._source_state(source_key)
        return {
            "active": state.gps_active,
            "source": source_key,
            "county_code": state.active_zone,
            "county_name": state.active_zone_name,
            "gps_only": self._is_gps_only_node(node_number),
        }

    def _source_status_dict(self, source_key: str, controlled_nodes: list[int]) -> dict[str, Any]:
        state = self._source_state(source_key)
        _, _, threshold = self._thresholds_for_source(source_key)
        effective_zone = state.effective_zone()
        info: dict[str, Any] = {
            "source": source_key,
            "enabled": self._source_monitoring_configured(source_key),
            "controlled_nodes": list(controlled_nodes),
            "active": state.gps_active,
            "reason": state.inactive_reason,
            "position_source": state.position_source,
            "zone_code": effective_zone,
            "zone_name": state.active_zone_name,
            "county_code": effective_zone,
            "county_name": state.active_zone_name,
            "candidate_zone": state.candidate_zone,
            "candidate_polls": state.candidate_polls,
            "hysteresis_threshold": threshold,
            "last_refresh_at": (
                state.last_refresh_at.isoformat() if state.last_refresh_at else None
            ),
        }
        if state.last_fix:
            info.update(
                {
                    "last_fix_at": state.last_fix.fix_time.isoformat(),
                    "latitude": state.last_fix.latitude,
                    "longitude": state.last_fix.longitude,
                    "accuracy_m": state.last_fix.accuracy_m,
                    "mode": state.last_fix.mode,
                }
            )
        elif state.position_source == "static":
            static = self._static_position(source_key)
            if static:
                info.update({"latitude": static[0], "longitude": static[1]})
        return info

    def get_status(self) -> dict[str, Any]:
        """GPS state for dashboard and API consumers."""
        nodes_by_source = self._controlled_nodes_by_source()
        primary_key = self._primary_source_key()
        primary_nodes = nodes_by_source.get(primary_key, [])
        primary = self._source_status_dict(primary_key, primary_nodes)
        primary_node = primary_nodes[0] if primary_nodes else None

        status: dict[str, Any] = {
            "enabled": self._position_monitoring_configured(),
            "poll_counties": self.get_fetch_counties(),
            "controlled_node": primary_node,
            "controlled_nodes": self.get_gps_controlled_nodes(),
            "active": primary["active"],
            "reason": primary["reason"],
            "position_source": primary["position_source"],
            "zone_code": primary["zone_code"],
            "zone_name": primary["zone_name"],
            # Backward-compatible keys; values are forecast zones when GPS is active.
            "county_code": primary["county_code"],
            "county_name": primary["county_name"],
            "candidate_zone": primary["candidate_zone"],
            "candidate_polls": primary["candidate_polls"],
            "hysteresis_threshold": primary["hysteresis_threshold"],
            "last_refresh_at": (
                self._last_refresh_at.isoformat() if self._last_refresh_at else None
            ),
            "sources": {
                key: self._source_status_dict(key, nodes) for key, nodes in nodes_by_source.items()
            },
        }
        for coord_key in ("last_fix_at", "latitude", "longitude", "accuracy_m", "mode"):
            if coord_key in primary:
                status[coord_key] = primary[coord_key]
        if primary_node is not None:
            effective = self.get_effective_counties_for_node(primary_node)
            status["gps_only"] = self._is_gps_only_node(primary_node)
            status["effective_counties"] = sorted(effective) if effective is not None else None
        return status
