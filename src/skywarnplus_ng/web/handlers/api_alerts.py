"""
Alerts API handlers mixin.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import tempfile
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.web import Request, Response

from ..alert_payload import build_active_alerts_payload

logger = logging.getLogger(__name__)


class AlertsApiMixin:
    async def api_alerts_handler(self, request: Request) -> Response:
        """Handle API alerts endpoint."""
        try:
            config = self.app.config if self.app and hasattr(self.app, "config") else None
            alerts_data = build_active_alerts_payload(self.app.state, config)

            return web.json_response(
                {
                    "alerts": alerts_data,
                    "count": len(alerts_data),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        except Exception as e:
            logger.error(f"Error getting alerts: {e}")
            return web.json_response({"error": str(e)}, status=500)

    async def api_alert_audio_handler(self, request: Request) -> Response:
        """Generate and stream TTS audio for a specific alert."""
        try:
            alert_id = request.match_info.get("alert_id")
            if not alert_id:
                return web.json_response({"error": "alert_id is required"}, status=400)

            # Ensure audio subsystem is available
            if not self.app or not self.app.audio_manager:
                return web.json_response({"error": "Audio system not available"}, status=503)

            # Look up alert data from state
            alert_data = self.app.state.get("last_alerts", {}).get(alert_id)
            if not alert_data:
                return web.json_response({"error": "Alert not found or expired"}, status=404)

            # Construct WeatherAlert model defensively
            try:
                from ...core.models import WeatherAlert

                alert_model = WeatherAlert(**alert_data)
            except Exception:
                # Fallback: minimal model using required fields
                from datetime import datetime

                from ...core.models import WeatherAlert

                minimal = {
                    "id": alert_data.get("id", alert_id),
                    "event": alert_data.get("event", "Weather Alert"),
                    "description": alert_data.get("description", alert_data.get("area_desc", "")),
                    "sent": datetime.now(UTC),
                    "effective": datetime.now(UTC),
                    "expires": datetime.now(UTC),
                    "area_desc": alert_data.get("area_desc", ""),
                    "sender": alert_data.get("sender", "NWS"),
                    "sender_name": alert_data.get("sender_name", "National Weather Service"),
                }
                alert_model = WeatherAlert(**minimal)

            cache: OrderedDict[tuple[Any, ...], tuple[str, bytes]] = getattr(
                self, "_alert_audio_preview_cache", None
            )
            if cache is None:
                cache = OrderedDict()
                self._alert_audio_preview_cache = cache

            cache_key = (
                alert_id,
                alert_data.get("updated_at") or alert_data.get("sent") or "",
                bool(self.app.config.alerts.with_county_names),
            )
            cached = cache.get(cache_key)
            if cached is not None:
                cache.move_to_end(cache_key)
                content_type, payload = cached
                return web.Response(body=payload, headers={"Content-Type": content_type})

            locks: dict[str, asyncio.Lock] = getattr(self, "_alert_audio_locks", None)  # type: ignore[assignment]
            if locks is None:
                locks = {}
                self._alert_audio_locks = locks
            key_lock = locks.get(alert_id)
            if key_lock is None:
                key_lock = asyncio.Lock()
                locks[alert_id] = key_lock

            def _build_preview_audio() -> tuple[str, bytes, bool] | None:
                county_audio_files = None
                if self.app.config.alerts.with_county_names:
                    county_codes_list = getattr(alert_model, "county_codes", []) or []
                    area_desc = getattr(alert_model, "area_desc", None)
                    if county_codes_list:
                        county_audio_files = self.app._get_county_audio_files(
                            county_codes_list, area_desc=area_desc
                        )

                audio_path = self.app.audio_manager.generate_alert_audio(
                    alert_model,
                    county_audio_files=county_audio_files,
                    include_cap_description=True,
                )
                if not audio_path or not audio_path.exists():
                    return None

                try:
                    ext = audio_path.suffix.lower()
                    if ext in [".ulaw", ".ul"]:
                        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_wav:
                            temp_wav_path = Path(temp_wav.name)
                        try:
                            subprocess.run(
                                [
                                    "ffmpeg",
                                    "-y",
                                    "-f",
                                    "mulaw",
                                    "-ar",
                                    "8000",
                                    "-ac",
                                    "1",
                                    "-i",
                                    str(audio_path),
                                    str(temp_wav_path),
                                ],
                                check=True,
                                capture_output=True,
                                timeout=30,
                                text=True,
                            )
                            return ("audio/wav", temp_wav_path.read_bytes(), True)
                        except subprocess.CalledProcessError as e:
                            logger.error(
                                "Failed to convert ulaw to WAV: %s",
                                e.stderr if e.stderr else "Unknown error",
                            )
                            return None
                        except Exception as conv_e:
                            logger.error("Error during ulaw conversion: %s", conv_e)
                            return None
                        finally:
                            try:
                                temp_wav_path.unlink(missing_ok=True)
                            except Exception:
                                pass

                    if ext in [".mp3"]:
                        ctype = "audio/mpeg"
                    elif ext in [".wav"]:
                        ctype = "audio/wav"
                    elif ext in [".ogg"]:
                        ctype = "audio/ogg"
                    else:
                        ctype = "application/octet-stream"
                    return (ctype, audio_path.read_bytes(), True)
                finally:
                    # Preview path owns this generated file; remove after reading so
                    # UUID-suffixed cache misses do not accumulate in temp_dir.
                    try:
                        audio_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            async with key_lock:
                cached = cache.get(cache_key)
                if cached is not None:
                    cache.move_to_end(cache_key)
                    content_type, payload = cached
                    return web.Response(body=payload, headers={"Content-Type": content_type})

                built = await asyncio.to_thread(_build_preview_audio)
                if built is None:
                    return web.json_response({"error": "Failed to generate audio"}, status=500)

                content_type, payload, cacheable = built
                if cacheable:
                    cache[cache_key] = (content_type, payload)
                    cache.move_to_end(cache_key)
                    while len(cache) > 32:
                        cache.popitem(last=False)

            if len(locks) > 64:
                for stale_key in [k for k, lk in list(locks.items()) if not lk.locked()]:
                    if stale_key != alert_id:
                        locks.pop(stale_key, None)
                    if len(locks) <= 64:
                        break

            return web.Response(body=payload, headers={"Content-Type": content_type})
        except Exception as e:
            logger.error(f"Error generating alert audio: {e}", exc_info=True)
            return web.json_response({"error": str(e)}, status=500)

    async def api_alerts_history_handler(self, request: Request) -> Response:
        """Handle API alerts history endpoint."""
        try:
            if not self.app.database_manager:
                return web.json_response({"error": "Database not available"}, status=503)

            # Get and validate query parameters
            try:
                limit = int(request.query.get("limit", 100))
                hours = int(request.query.get("hours", 24))
            except ValueError:
                return web.json_response({"error": "limit and hours must be integers"}, status=400)
            limit = max(1, min(limit, 500))
            hours = max(1, min(hours, 8760))

            # Get alerts from database
            alerts = await self.app.database_manager.get_recent_alerts(limit=limit, hours=hours)

            # Convert to dict format
            alerts_data = []
            for alert in alerts:
                # Helper function to safely format datetime
                def format_datetime(dt):
                    if dt is None:
                        return None
                    if hasattr(dt, "isoformat"):
                        return dt.isoformat()
                    # If it's already a string, return as-is
                    return str(dt)

                alerts_data.append(
                    {
                        "id": alert.id,
                        "event": alert.event,
                        "severity": alert.severity,
                        "area_desc": alert.area_desc,
                        "effective_time": format_datetime(alert.effective_time),
                        "expires_time": format_datetime(alert.expires_time),
                        "processed_at": format_datetime(alert.processed_at),
                        "announced": alert.announced,
                        "script_executed": alert.script_executed,
                        "announcement_nodes": alert.announcement_nodes or [],
                        "announcement_outcome": (
                            alert.additional_data.get("announcement_outcome")
                            if isinstance(alert.additional_data, dict)
                            else None
                        ),
                    }
                )

            return web.json_response(
                {
                    "alerts": alerts_data,
                    "count": len(alerts_data),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        except Exception as e:
            logger.error(f"Error getting alerts history: {e}")
            return web.json_response({"error": str(e)}, status=500)
