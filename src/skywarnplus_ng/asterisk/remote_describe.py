"""
DTMF SkyDescribe for nodes on remote ASL3 hosts.

On a remote host, app_rpt runs ``describe-request <node> <1-9>`` for DTMF 841-849. That
queues a small file that the host's agent returns to a ``wait-request`` call, which the
central server keeps open over the existing SSH connection (the remote host holds no
credentials for the central server). The central server then describes the Nth alert
active for that node's areas and plays the audio on that node only.

:class:`RemoteDescribeListener` runs one long-poll loop per remote host.
:class:`RemoteDescribeService` turns one request into audio on the requesting node.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from .remote import REMOTE_REQUEST_WAIT_SECONDS, RemoteHostError

if TYPE_CHECKING:
    from .manager import AsteriskManager

logger = logging.getLogger(__name__)

# Requests the remote host held longer than this are a stale key press; ignore them.
REQUEST_MAX_AGE_SECONDS = 120.0
# Same node and index pressed again within this window is one request (DTMF repeat).
DUPLICATE_WINDOW_SECONDS = 5.0
# A poll that returns nothing faster than this is slowed so a misbehaving agent cannot spin.
MIN_POLL_CYCLE_SECONDS = 1.0
ERROR_BACKOFF_BASE_SECONDS = 5.0
ERROR_BACKOFF_MAX_SECONDS = 60.0
# How often to try again on a host whose agent does not know ``wait-request`` yet.
UNSUPPORTED_RETRY_SECONDS = 600.0

RequestHandler = Callable[[str, int, int, float], Awaitable[Any]]


def is_unsupported_agent_error(error: RemoteHostError) -> bool:
    """True when the agent answered ``unknown command`` (an older skywarnplus-ng-remote)."""
    return error.code == "usage" and "unknown command" in str(error)


def alerts_by_title_for_node(
    state: Mapping[str, Any], allowed_counties: Iterable[str] | None
) -> OrderedDict[str, list[dict[str, Any]]]:
    """
    Active alerts grouped by event title, the layout ``describe_by_index_or_title`` indexes.

    Order follows ``state["last_alerts"]``, as in the dashboard and the local ``describe``
    command. ``allowed_counties`` of ``None`` keeps every active alert; otherwise only alerts
    whose county/zone codes overlap it are kept (a node's own monitored areas).
    """
    active = {str(alert_id) for alert_id in (state.get("active_alerts") or [])}
    last_alerts = state.get("last_alerts") or {}
    allowed = (
        None
        if allowed_counties is None
        else {str(code).strip().upper() for code in allowed_counties}
    )
    grouped: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for alert_id, snapshot in last_alerts.items():
        if str(alert_id) not in active or not isinstance(snapshot, dict):
            continue
        if allowed is not None:
            codes = {
                str(code).strip().upper()
                for code in (snapshot.get("county_codes") or [])
                if isinstance(code, str)
            }
            if not codes & allowed:
                continue
        title = str(snapshot.get("event") or alert_id)
        grouped.setdefault(title, []).append(snapshot)
    return grouped


class RemoteDescribeListener:
    """One long-poll task per remote host, handing each DTMF request to ``handler``."""

    def __init__(
        self,
        manager: AsteriskManager,
        handler: RequestHandler,
        *,
        wait_seconds: float = REMOTE_REQUEST_WAIT_SECONDS,
    ):
        self.manager = manager
        self.handler = handler
        self.wait_seconds = wait_seconds
        self._host_tasks: dict[str, asyncio.Task[None]] = {}
        self._request_tasks: set[asyncio.Task[None]] = set()
        self._recent: dict[tuple[str, int, int], float] = {}

    @property
    def hosts(self) -> list[str]:
        return sorted(self._host_tasks)

    def sync(self, hosts: Iterable[str]) -> None:
        """Poll exactly ``hosts``: start missing loops, cancel the rest. Needs a running loop."""
        wanted = set(hosts)
        for name in list(self._host_tasks):
            if name not in wanted or self._host_tasks[name].done():
                self._host_tasks.pop(name).cancel()
        loop = asyncio.get_running_loop()
        for name in sorted(wanted - set(self._host_tasks)):
            self._host_tasks[name] = loop.create_task(
                self._run_host(name), name=f"remote-describe-{name}"
            )
            logger.info("Listening for DTMF SkyDescribe requests from remote host %s", name)

    async def stop(self) -> None:
        tasks = [*self._host_tasks.values(), *self._request_tasks]
        self._host_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._request_tasks.clear()

    async def _run_host(self, host: str) -> None:
        failures = 0
        warned_unsupported = False
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            try:
                requests = await self.manager.get_remote_client(host).wait_requests(
                    self.wait_seconds
                )
            except asyncio.CancelledError:
                raise
            except RemoteHostError as e:
                if is_unsupported_agent_error(e):
                    if not warned_unsupported:
                        logger.warning(
                            "Remote host %s: its skywarnplus-ng-remote is too old for DTMF "
                            "SkyDescribe; upgrade it (checking again in %d minutes)",
                            host,
                            int(UNSUPPORTED_RETRY_SECONDS // 60),
                        )
                        warned_unsupported = True
                    await asyncio.sleep(UNSUPPORTED_RETRY_SECONDS)
                    continue
                failures += 1
                log = logger.warning if failures == 1 else logger.debug
                log("Remote host %s: DTMF request poll failed: %s", host, e)
                await asyncio.sleep(
                    min(ERROR_BACKOFF_MAX_SECONDS, ERROR_BACKOFF_BASE_SECONDS * 2 ** (failures - 1))
                )
                continue
            except Exception:
                logger.exception("Remote host %s: unexpected error polling DTMF requests", host)
                await asyncio.sleep(ERROR_BACKOFF_MAX_SECONDS)
                continue

            if failures:
                logger.info("Remote host %s: DTMF request polling recovered", host)
            failures = 0
            warned_unsupported = False
            for request in requests:
                self._dispatch(host, request)
            elapsed = loop.time() - started
            if not requests and elapsed < MIN_POLL_CYCLE_SECONDS:
                await asyncio.sleep(MIN_POLL_CYCLE_SECONDS - elapsed)

    def _dispatch(self, host: str, request: Mapping[str, Any]) -> None:
        try:
            node = int(request["node"])
            index = int(request["index"])
            age = float(request.get("age_seconds") or 0.0)
        except (KeyError, TypeError, ValueError):
            logger.warning("Remote host %s: ignoring malformed DTMF request %r", host, request)
            return
        if age > REQUEST_MAX_AGE_SECONDS:
            logger.info(
                "Remote host %s: ignoring stale DTMF request for node %s (%.0fs old)",
                host,
                node,
                age,
            )
            return
        now = time.monotonic()
        self._recent = {k: t for k, t in self._recent.items() if now - t < DUPLICATE_WINDOW_SECONDS}
        key = (host, node, index)
        if key in self._recent:
            logger.debug("Remote host %s: ignoring repeated DTMF request %s", host, key)
            return
        self._recent[key] = now
        task = asyncio.get_running_loop().create_task(self._handle(host, node, index, age))
        self._request_tasks.add(task)
        task.add_done_callback(self._request_tasks.discard)

    async def _handle(self, host: str, node: int, index: int, age: float) -> None:
        try:
            await self.handler(host, node, index, age)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("SkyDescribe request %s from node %s on %s failed", index, node, host)


class RemoteDescribeService:
    """
    Describe an alert for a remote node and play it there.

    ``app`` provides ``config``, ``state``, ``mobile_county_service``, ``audio_manager`` and
    ``asterisk_manager`` (the application object).
    """

    def __init__(self, app: Any):
        self.app = app

    def allowed_counties(self, node: int) -> set[str] | None:
        """County/zone codes the node monitors now; ``None`` means every enabled county."""
        mobile = getattr(self.app, "mobile_county_service", None)
        if mobile is not None:
            effective: set[str] | None = mobile.get_effective_counties_for_node(node)
            return effective
        node_config = self.app.config.asterisk.get_node_config(node)
        if node_config is not None and node_config.counties:
            return set(node_config.counties)
        return None

    async def handle(self, host: str, node: int, index: int, age: float = 0.0) -> bool:
        """Create the description for ``index`` and play it on ``node``; True when it played."""
        app = self.app
        config = app.config
        node_config = config.asterisk.get_node_config(node)
        if node_config is None or node_config.host != host:
            logger.warning(
                "Ignoring SkyDescribe request from %s for node %s: not a node configured on that host",
                host,
                node,
            )
            return False
        if not config.skydescribe.enabled:
            logger.info("SkyDescribe is disabled; ignoring request from node %s", node)
            return False
        if app.asterisk_manager is None or app.audio_manager is None:
            logger.warning(
                "Cannot answer SkyDescribe request for node %s: audio or Asterisk off", node
            )
            return False

        # Imported here: the SkyDescribe manager pulls in the TTS stack.
        from ..skydescribe.manager import SkyDescribeManager

        state = getattr(app, "state", None) or {}
        last_alerts = alerts_by_title_for_node(state, self.allowed_counties(node))
        descriptions_dir = config.skydescribe.descriptions_dir
        safe_host = re.sub(r"[^A-Za-z0-9_-]", "_", host)
        extension = app.audio_manager.config.tts.output_format
        output_path = (
            descriptions_dir / f"describe_{safe_host}_{node}_{uuid.uuid4().hex[:8]}.{extension}"
        )
        logger.info(
            "SkyDescribe request %s from node %s on %s (%.1fs old, %d active alert type(s) for it)",
            index,
            node,
            host,
            age,
            len(last_alerts),
        )

        describer = SkyDescribeManager(
            audio_manager=app.audio_manager,
            descriptions_dir=descriptions_dir,
            max_words=config.skydescribe.max_words,
        )
        audio_file = await asyncio.to_thread(
            describer.describe_by_index_or_title,
            str(index),
            last_alerts,
            asterisk_nodes=None,
            output_path=output_path,
        )
        if audio_file is None:
            logger.error("SkyDescribe could not create audio for node %s request %s", node, index)
            return False
        try:
            return bool(await app.asterisk_manager.play_audio_on_node(node, audio_file))
        finally:
            try:
                audio_file.unlink(missing_ok=True)
            except OSError as e:
                logger.debug("Could not remove %s: %s", audio_file, e)
