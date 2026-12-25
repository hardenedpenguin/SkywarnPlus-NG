"""
Status API handler mixin.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from aiohttp import web
from aiohttp.web import Request, Response

from ..setup_status import is_dashboard_configured

logger = logging.getLogger(__name__)


class StatusApiMixin:
    def _build_nodes_meta(self) -> dict[str, dict[str, Any]]:
        """Per-node host/playback/delivery/GPS metadata shared by HTTP status and WebSocket."""
        app = getattr(self, "app", None)
        if not app or not hasattr(app, "config") or not app.config.asterisk.enabled:
            return {}
        state = getattr(app, "state", None)
        state_delivery = state.get("node_delivery", {}) if isinstance(state, dict) else {}
        if not isinstance(state_delivery, dict):
            state_delivery = {}
        mobile_service = getattr(app, "mobile_county_service", None)
        meta: dict[str, dict[str, Any]] = {}
        for node in app.config.asterisk.get_nodes_list():
            raw_del = state_delivery.get(str(node))
            entry: dict[str, Any] = {
                "host": app.config.asterisk.get_host_for_node(node),
                "playback_mode": app.config.asterisk.get_playback_mode_for_node(node),
                "delivery": dict(raw_del) if isinstance(raw_del, dict) else None,
            }
            if mobile_service:
                get_node_gps = getattr(mobile_service, "get_node_gps_status", None)
                if callable(get_node_gps):
                    node_gps = get_node_gps(node)
                    if node_gps is not None:
                        entry["gps"] = node_gps
                elif mobile_service.get_gps_controlled_node() == node:
                    entry["gps"] = {
                        "active": mobile_service.is_gps_active(),
                        "county_code": mobile_service.active_gps_county_code,
                        "county_name": mobile_service.active_gps_county_name,
                        "gps_only": mobile_service.is_gps_only_node(node),
                    }
            meta[str(node)] = entry
        return meta

    async def api_status_handler(self, request: Request) -> Response:
        """Handle API status endpoint."""
        try:
            nhc_service = getattr(self.app, "nhc_service", None)
            if (
                nhc_service
                and self.config.nhc.enabled
                and hasattr(self.app, "state")
                and self.app.state is not None
            ):
                await nhc_service.refresh_tracked_storms_if_stale(self.app.state)

            earthquake_service = getattr(self.app, "earthquake_service", None)
            if (
                earthquake_service
                and self.config.earthquake.enabled
                and hasattr(self.app, "state")
                and self.app.state is not None
            ):
                await earthquake_service.refresh_tracked_events_if_stale(self.app.state)

            wildfire_service = getattr(self.app, "wildfire_service", None)
            if (
                wildfire_service
                and self.config.wildfire.enabled
                and hasattr(self.app, "state")
                and self.app.state is not None
            ):
                await wildfire_service.refresh_tracked_incidents_if_stale(self.app.state)

            tsunami_service = getattr(self.app, "tsunami_service", None)
            if (
                tsunami_service
                and self.config.tsunami.enabled
                and hasattr(self.app, "state")
                and self.app.state is not None
            ):
                await tsunami_service.refresh_tracked_alerts_if_stale(self.app.state)

            space_weather_service = getattr(self.app, "space_weather_service", None)
            if (
                space_weather_service
                and self.config.space_weather.enabled
                and hasattr(self.app, "state")
                and self.app.state is not None
            ):
                await space_weather_service.refresh_tracked_alerts_if_stale(self.app.state)

            volcano_service = getattr(self.app, "volcano_service", None)
            if (
                volcano_service
                and self.config.volcano.enabled
                and hasattr(self.app, "state")
                and self.app.state is not None
            ):
                await volcano_service.refresh_tracked_notices_if_stale(self.app.state)

            status = self.app.get_status()

            # Get active alerts for Supermon compatibility
            active_alerts = self.app.state.get("active_alerts", [])
            alerts_data = []

            # Build county code to name mapping for concise display
            county_code_to_name = {}
            if self.app and hasattr(self.app, "config"):
                county_code_to_name = {
                    county.code: county.name
                    for county in self.app.config.counties
                    if county.enabled and county.name
                }
            mobile_service = getattr(self.app, "mobile_county_service", None)
            if mobile_service and mobile_service.is_gps_active():
                get_zones = getattr(mobile_service, "get_active_gps_zones", None)
                if callable(get_zones):
                    for gps_code, gps_name in get_zones().items():
                        if gps_code and gps_name:
                            county_code_to_name[gps_code] = gps_name
                else:
                    gps_code = mobile_service.active_gps_county_code
                    gps_name = mobile_service.active_gps_county_name
                    if gps_code and gps_name:
                        county_code_to_name[gps_code] = gps_name

            # Build county_name_to_code once (used for area_desc matching)
            county_name_to_code = {}
            if self.app and hasattr(self.app, "config"):
                for county in self.app.config.counties:
                    if county.enabled and county.name:
                        normalized_name = (
                            county.name.replace(" County", "").replace(" county", "").lower()
                        )
                        county_name_to_code[normalized_name] = county.code
                        base_name = re.sub(
                            r"\s+(island|islands|peninsula|beach|beaches)\s*$",
                            "",
                            normalized_name,
                            flags=re.IGNORECASE,
                        )
                        if base_name != normalized_name:
                            county_name_to_code[base_name] = county.code

            def format_event_with_counties(
                event: str, county_codes: list, area_desc: str = None
            ) -> str:
                """Format event name with concise county information."""
                try:
                    if not county_codes or not isinstance(county_codes, list):
                        return event
                    county_names = []
                    for code in county_codes:
                        if not code:
                            continue
                        if county_code_to_name.get(code):
                            name = (
                                str(county_code_to_name[code])
                                .replace(" County", "")
                                .replace(" county", "")
                            )
                            if name:
                                county_names.append(name)
                        else:
                            county_names.append(str(code))
                    if not county_names:
                        return event
                    if len(county_names) == 1:
                        return f"{event} ({county_names[0]})"
                    elif len(county_names) == 2:
                        return f"{event} ({', '.join(county_names)})"
                    elif len(county_names) <= 4:
                        return f"{event} ({', '.join(county_names[:3])}, +{len(county_names) - 3} more)"
                    else:
                        return f"{event} ({len(county_names)} counties)"
                except Exception as e:
                    logger.warning(f"Error formatting event with counties: {e}")
                    return event

            def build_alerts_data(allowed_county_codes: set[str] | None) -> list[dict[str, Any]]:
                """Build alerts list filtered to counties allowed for this context (node or global)."""
                allowed = (
                    allowed_county_codes
                    if allowed_county_codes is not None
                    else set(county_code_to_name.keys())
                )
                result = []
                for alert_id in active_alerts:
                    try:
                        alert_data = self.app.state.get("last_alerts", {}).get(alert_id)
                        if not alert_data:
                            continue
                        all_county_codes = alert_data.get("county_codes", [])
                        if not isinstance(all_county_codes, list):
                            all_county_codes = []
                        county_codes = [c for c in all_county_codes if c in county_code_to_name]
                        area_desc = alert_data.get("area_desc", "")
                        if not county_codes and area_desc and county_name_to_code:
                            area_parts = [p.strip() for p in re.split(r"[;,]", area_desc)]
                            matched_codes = []
                            for area_part in area_parts:
                                normalized_area = (
                                    re.sub(
                                        r"\s+(island|islands|peninsula|beach|beaches|county)\s*$",
                                        "",
                                        area_part,
                                        flags=re.IGNORECASE,
                                    )
                                    .lower()
                                    .strip()
                                )
                                if normalized_area in county_name_to_code:
                                    code = county_name_to_code[normalized_area]
                                    if code not in matched_codes:
                                        matched_codes.append(code)
                                else:
                                    for county_name, code in county_name_to_code.items():
                                        if (
                                            county_name in normalized_area
                                            or normalized_area in county_name
                                        ):
                                            if code not in matched_codes:
                                                matched_codes.append(code)
                            if matched_codes:
                                county_codes = matched_codes
                        # Restrict to allowed counties (per-node or global)
                        overlap = [c for c in county_codes if c in allowed]
                        if not overlap:
                            continue
                        event = alert_data.get("event", "Unknown")
                        formatted_event = format_event_with_counties(event, overlap, area_desc)
                        result.append(
                            {
                                "event": formatted_event,
                                "severity": alert_data.get("severity", "Unknown"),
                                "headline": (
                                    alert_data.get("headline")
                                    or alert_data.get("description")
                                    or "No headline"
                                )[:100],
                            }
                        )
                    except Exception as e:
                        logger.warning(f"Error processing alert {alert_id} for status: {e}")
                        continue
                return result

            # Global alerts (all enabled counties) – backward compatible
            alerts_data = build_alerts_data(None)
            status["has_alerts"] = len(alerts_data) > 0
            status["alerts"] = alerts_data

            # Per-node alerts for Supermon (per-node counties) + host/delivery metadata
            alerts_by_node: dict[str, dict[str, Any]] = {}
            nodes_meta = self._build_nodes_meta()
            if self.app and hasattr(self.app, "config") and self.app.config.asterisk.enabled:
                for node in self.app.config.asterisk.get_nodes_list():
                    if mobile_service:
                        effective = mobile_service.get_effective_counties_for_node(node)
                        allowed = (
                            effective if effective is not None else set(county_code_to_name.keys())
                        )
                    else:
                        node_counties = self.app.config.asterisk.get_counties_for_node(node)
                        allowed = (
                            set(node_counties) if node_counties else set(county_code_to_name.keys())
                        )
                    node_alerts = build_alerts_data(allowed)
                    node_entry: dict[str, Any] = {
                        "has_alerts": len(node_alerts) > 0,
                        "alerts": node_alerts,
                        "effective_counties": sorted(allowed) if allowed else [],
                    }
                    node_entry.update(nodes_meta.get(str(node), {}))
                    alerts_by_node[str(node)] = node_entry

            # Supermon compatibility: ?nodes=546051,546055,546056 requests status for specific nodes.
            # Ensure every requested node has an alerts_by_node entry (use per-node data if available,
            # otherwise global alerts). This fixes "doesn't return properly for all configured nodes".
            nodes_param = request.query.get("nodes", "").strip()
            if nodes_param:
                requested = [
                    str(n).strip() for n in nodes_param.split(",") if n and str(n).strip().isdigit()
                ]
                global_alerts = build_alerts_data(None)
                global_entry = {"has_alerts": len(global_alerts) > 0, "alerts": global_alerts}
                for node_key in requested:
                    if node_key and node_key not in alerts_by_node:
                        alerts_by_node[node_key] = global_entry

            status["alerts_by_node"] = alerts_by_node

            has_any_gpsd = bool(
                mobile_service
                and (
                    self.config.gpsd.enabled
                    or (
                        callable(getattr(mobile_service, "has_any_gpsd_enabled", None))
                        and mobile_service.has_any_gpsd_enabled()
                    )
                )
            )
            if mobile_service and has_any_gpsd:
                status["gps"] = mobile_service.get_status()
            else:
                status.pop("gps", None)

            # Ensure remote host summary is always present when hosts are configured
            ast_mgr = getattr(self.app, "asterisk_manager", None) if self.app else None
            get_hosts_status = getattr(ast_mgr, "get_hosts_status", None)
            if callable(get_hosts_status):
                status["hosts"] = get_hosts_status()
            elif self.config.hosts:
                status["hosts"] = {
                    hname: {
                        "address": hcfg.address,
                        "port": hcfg.port,
                        "user": hcfg.user,
                        "nodes": [
                            nc.number
                            for nc in (
                                self.config.asterisk.get_node_config(n)
                                for n in self.config.asterisk.get_nodes_list()
                            )
                            if nc is not None and nc.host == hname
                        ],
                        "reachable": None,
                        "checked_at": None,
                        "version": None,
                        "local_nodes": None,
                        "asterisk_error": None,
                        "error": None,
                    }
                    for hname, hcfg in self.config.hosts.items()
                }
            else:
                status["hosts"] = {}

            # Ensure asterisk_nodes is JSON-serializable (int | NodeConfig -> int | dict)
            if self.config.asterisk.enabled:
                status["asterisk_nodes"] = self._serialize_asterisk_nodes(
                    status.get("asterisk_nodes", [])
                )
            else:
                status["asterisk_nodes"] = []
                # alerts_by_node may still be filled via ?nodes= for supermon-ng

            # Convert datetime/path in status to JSON-friendly types
            def _json_friendly(obj):
                if hasattr(obj, "isoformat"):
                    return obj.isoformat()
                if hasattr(obj, "__fspath__"):
                    return str(obj)
                return obj

            for key in (
                "last_poll",
                "last_all_clear",
                "nws_last_error_at",
                "nhc_last_error_at",
                "usgs_last_error_at",
                "wildfire_last_error_at",
            ):
                if key in status and status[key] is not None:
                    status[key] = _json_friendly(status[key])

            status["is_configured"] = is_dashboard_configured(self.config, self._verify_password)

            return web.json_response(status)
        except (TypeError, ValueError, KeyError, AttributeError) as e:
            logger.error(f"Error building status response: {e}", exc_info=True)
            return web.json_response({"error": "Failed to build status response"}, status=500)
        except Exception as e:
            logger.error(f"Error getting status: {e}", exc_info=True)
            return web.json_response({"error": "Failed to get status"}, status=500)
