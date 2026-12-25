"""
WebSocket handlers mixin for the web dashboard.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.web import Request, Response
from websockets.exceptions import ConnectionClosed

from ..alert_payload import build_active_alerts_payload

logger = logging.getLogger(__name__)


class WebsocketHandlersMixin:
    # Cap concurrent websocket clients (dashboard tabs); prevents connection exhaustion
    MAX_WEBSOCKET_CLIENTS = 50

    async def websocket_handler(self, request: Request) -> Response:
        """Handle WebSocket connections."""
        if len(self.websocket_clients) >= self.MAX_WEBSOCKET_CLIENTS:
            logger.warning(
                "Rejecting WebSocket connection: %s clients already connected",
                len(self.websocket_clients),
            )
            return web.Response(status=503, text="Too many WebSocket connections")

        # Protocol-level PING/PONG (browser answers automatically) so reverse proxies
        # (nginx default read timeouts, etc.) see regular upstream traffic. JSON app pings
        # from the client can be throttled when the tab is backgrounded.
        ws = web.WebSocketResponse(
            receive_timeout=None,
            heartbeat=20.0,
            autoping=True,
        )
        await ws.prepare(request)
        self.websocket_clients.add(ws)
        logger.info(f"WebSocket client connected. Total clients: {len(self.websocket_clients)}")

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError as e:
                        logger.warning("WebSocket invalid JSON from client: %s", e)
                        continue
                    if not isinstance(data, dict):
                        logger.warning("WebSocket message body is not an object, ignoring")
                        continue
                    await self._handle_websocket_message(ws, data)
                elif msg.type == WSMsgType.ERROR:
                    logger.error(f"WebSocket error: {ws.exception()}")
        except asyncio.CancelledError:
            raise
        except ConnectionClosed:
            pass
        except Exception as e:
            # aiohttp may raise other errors on disconnect; avoid noisy tracebacks
            logger.debug("WebSocket session ended: %s", e)
        finally:
            self.websocket_clients.discard(ws)
            logger.info(
                f"WebSocket client disconnected. Total clients: {len(self.websocket_clients)}"
            )

        return ws

    async def _handle_websocket_message(self, ws, data: dict[str, Any]) -> None:
        """Handle WebSocket messages."""
        message_type = data.get("type")

        if message_type == "ping":
            await ws.send_str(json.dumps({"type": "pong"}))
        elif message_type == "subscribe":
            # Handle subscription to specific data types
            subscription = data.get("subscription")
            if subscription == "alerts":
                # Send current alerts
                alerts = await self._get_current_alerts()
                await ws.send_str(json.dumps({"type": "alerts_update", "data": alerts}))
        # Add more message types as needed

    async def _get_current_alerts(self) -> list[dict[str, Any]]:
        """Get current alerts for WebSocket updates."""
        try:
            config = self.config if hasattr(self, "config") else None
            return build_active_alerts_payload(self.app.state, config)
        except Exception as e:
            logger.error(f"Error getting current alerts: {e}")
            return []

    async def broadcast_update(self, update_type: str, data: Any) -> None:
        """Broadcast update to all WebSocket clients."""
        if not self.websocket_clients:
            return

        # Ensure status_update payload is JSON-serializable (same as API response)
        payload = data
        if update_type == "status_update" and isinstance(data, dict):
            payload = dict(data)
            if "asterisk_nodes" in payload:
                payload["asterisk_nodes"] = self._serialize_asterisk_nodes(
                    payload.get("asterisk_nodes", [])
                )
            build_nodes_meta = getattr(self, "_build_nodes_meta", None)
            if callable(build_nodes_meta):
                try:
                    payload["nodes_meta"] = build_nodes_meta()
                except Exception as e:
                    logger.debug("Could not build per-node status for WebSocket: %s", e)

        # Helper function to serialize datetime and path-like objects
        def json_serializer(obj):
            if isinstance(obj, datetime):
                return obj.isoformat()
            if hasattr(obj, "__fspath__"):
                return str(obj)
            if hasattr(obj, "model_dump"):
                return obj.model_dump()
            raise TypeError(f"Type {type(obj)} not serializable")

        try:
            message = json.dumps(
                {
                    "type": update_type,
                    "data": payload,
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                default=json_serializer,
            )
        except (TypeError, ValueError) as e:
            logger.error(f"Failed to serialize WebSocket message: {e}")
            logger.debug(f"Data type: {type(data)}, Data: {data}")
            return  # Skip sending if we can't serialize

        # Snapshot client set to avoid RuntimeError if clients connect/disconnect mid-broadcast,
        # and send concurrently with a per-client timeout so slow peers cannot stall broadcast.
        clients = list(self.websocket_clients)
        if not clients:
            return

        async def _send_one(ws: Any) -> Any | None:
            try:
                await asyncio.wait_for(ws.send_str(message), timeout=5.0)
                return None
            except ConnectionClosed:
                return ws
            except TimeoutError:
                logger.debug("WebSocket send timed out, closing and removing client")
                try:
                    await asyncio.wait_for(ws.close(), timeout=2.0)
                except Exception:
                    # Graceful close can time out while a handler is still blocked;
                    # abort the transport so the peer cannot linger past the client cap.
                    try:
                        transport = getattr(getattr(ws, "_req", None), "transport", None)
                        if transport is not None and not transport.is_closing():
                            transport.abort()
                    except Exception:
                        pass
                return ws
            except Exception as e:
                logger.debug("WebSocket send failed, removing client: %s", e)
                return ws

        results = await asyncio.gather(*(_send_one(ws) for ws in clients))
        disconnected = {ws for ws in results if ws is not None}
        if disconnected:
            self.websocket_clients -= disconnected

    async def broadcast_poll_updates(self, status: dict[str, Any]) -> None:
        """After a successful NWS poll: status plus full alert list for live dashboard cards."""
        await self.broadcast_update("status_update", status)
        alerts = await self._get_current_alerts()
        await self.broadcast_update("alerts_update", alerts)
