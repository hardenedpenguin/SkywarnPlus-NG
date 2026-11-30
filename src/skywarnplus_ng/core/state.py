"""
State management for SkywarnPlus-NG.
"""

import json
import logging
import os
import tempfile
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import WeatherAlert

logger = logging.getLogger(__name__)

TRACKING_LIST_MAX = 2000

# Voice announcement retry policy for delivery failures (TTS, audio file, Asterisk).
ANNOUNCEMENT_RETRY_MAX_ATTEMPTS = 5
ANNOUNCEMENT_RETRY_BASE_SECONDS = 30
ANNOUNCEMENT_RETRY_MAX_SECONDS = 600

# Announcement outcome reason codes (stored in state/DB, rendered by the dashboard).
SKIP_VOICE_DISABLED = "voice_disabled"
SKIP_ALREADY_ANNOUNCED = "already_announced"
SKIP_GEO_HAZARD_TSUNAMI = "geo_hazard_tsunami"
SKIP_BLOCKED_EVENT = "blocked_event"
SKIP_QUIET_HOURS = "quiet_hours"
SKIP_EXPIRED = "expired"
FAIL_DELIVERY_NOT_CONFIGURED = "delivery_not_configured"
FAIL_NO_MATCHING_NODE = "no_matching_node"
FAIL_AUDIO = "audio_failed"
FAIL_PLAYBACK = "playback_failed"
FAIL_ERROR = "announce_error"


class ApplicationState:
    """Manages persistent application state."""

    def __init__(self, state_file: Path):
        """
        Initialize state manager.

        Args:
            state_file: Path to the state file (JSON)
        """
        self.state_file = state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

    def load_state(self) -> dict[str, Any]:
        """
        Load state from file.

        Returns:
            State dictionary with default values if file doesn't exist
        """
        if not self.state_file.exists():
            logger.info(f"State file {self.state_file} not found, creating default state")
            return self._get_default_state()

        try:
            with open(self.state_file, encoding="utf-8") as f:
                state: dict[str, Any] = json.load(f)

            # Ensure required keys exist
            for key, default_value in self._get_default_state().items():
                if key not in state:
                    state[key] = default_value
                    logger.debug(f"Added missing state key: {key}")

            # Convert last_alerts back to OrderedDict to preserve order
            if "last_alerts" in state and isinstance(state["last_alerts"], list):
                state["last_alerts"] = OrderedDict(state["last_alerts"])
            elif "last_alerts" not in state:
                state["last_alerts"] = OrderedDict()

            logger.debug(f"Loaded state from {self.state_file}")
            return state

        except (OSError, json.JSONDecodeError) as e:
            logger.error(f"Failed to load state from {self.state_file}: {e}")
            logger.info("Using default state")
            return self._get_default_state()

    def save_state(self, state: dict[str, Any]) -> None:
        """
        Save state to file atomically.

        Args:
            state: State dictionary to save
        """
        try:
            state_copy = state.copy()

            if "last_alerts" in state_copy and isinstance(state_copy["last_alerts"], OrderedDict):
                state_copy["last_alerts"] = list(state_copy["last_alerts"].items())

            for key, value in state_copy.items():
                if isinstance(value, set):
                    state_copy[key] = list(value)

            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                dir=self.state_file.parent,
                prefix=".state-",
                suffix=".json",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(state_copy, f, indent=2, ensure_ascii=False, default=str)
                    f.flush()
                    # fsync before rename: a crash must not leave an empty/truncated state file
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.state_file)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

            logger.debug(f"Saved state to {self.state_file}")

        except (TypeError, OSError) as e:
            logger.error(f"Failed to save state to {self.state_file}: {e}")

    def _get_default_state(self) -> dict[str, Any]:
        """Get default state values."""
        return {
            "last_alerts": OrderedDict(),  # Alert ID -> Alert data
            "active_alerts": [],  # Currently active alert IDs
            "last_sayalert": [],  # Alerts that were announced
            "alertscript_alerts": [],  # Alerts that triggered scripts
            "webhook_sent_alerts": [],  # Alerts that had webhooks sent
            "last_poll": None,  # Last NWS poll attempt timestamp
            "last_all_clear": None,  # Last all-clear timestamp
            "nws_last_error_at": None,  # When NWS fetch last failed (ISO); None if last fetch OK
            "nws_last_error_message": None,  # Short reason for operators / dashboard
            "nhc_last_error_at": None,  # When NHC poll last failed (ISO); None if last poll OK
            "nhc_last_error_message": None,  # Short reason for operators / dashboard
            "ct": None,  # Current courtesy tone mode ('normal' or 'wx')
            "id": None,  # Current identifier
            "announcement_cooldown": {},  # event|counties signature -> last announce ISO time
            "nhc_announced_advisories": [],  # NHC advisory keys already voiced
            "usgs_history_seeded": False,
            "wildfire_history_seeded": False,
            "usgs_last_error_at": None,
            "usgs_last_error_message": None,
            "usgs_announced_events": [],  # USGS earthquake IDs already voiced
            "wildfire_last_error_at": None,
            "wildfire_last_error_message": None,
            "wildfire_announced_incidents": [],  # WFIGS incident IDs already voiced
            "alert_id_aliases": {},  # collapsed NWS alert id -> canonical active id
            # alert id -> {attempts, next_retry_at, pending_nodes, delivered_nodes}
            "announcement_retries": {},
            # alert id -> last voice announcement outcome (status, reason, per-node results)
            "announcement_outcomes": {},
            # node number (str) -> playback stats (last success/failure, consecutive failures)
            "node_delivery": {},
            # alert id -> {held_at}: NWS alerts held during quiet hours, voiced when they end
            "quiet_hours_held": {},
            # "kind:key" -> geo-hazard speech + nodes that missed playback (retry with backoff)
            "geo_hazard_retries": {},
            "version": "1.0.4",  # State file version
        }

    def update_alert_id_aliases(self, state: dict[str, Any], aliases: dict[str, str]) -> None:
        """Merge NWS deduplication alias map (secondary alert id -> canonical id)."""
        if not aliases:
            return
        stored = state.get("alert_id_aliases")
        if not isinstance(stored, dict):
            stored = {}
        for old_id, new_id in aliases.items():
            stored[old_id] = new_id
            self._migrate_alert_id_references(state, old_id, new_id)
        state["alert_id_aliases"] = stored

    @staticmethod
    def _migrate_alert_id_references(state: dict[str, Any], old_id: str, new_id: str) -> None:
        last = state.get("last_alerts")
        if isinstance(last, dict) and old_id in last and new_id not in last:
            last[new_id] = last.pop(old_id)
        retries = state.get("announcement_retries")
        if isinstance(retries, dict) and old_id in retries:
            alias_entry = retries.pop(old_id)
            canonical = retries.get(new_id)
            if not isinstance(canonical, dict):
                retries[new_id] = alias_entry
            elif isinstance(alias_entry, dict):
                # Keep the canonical schedule/attempts; a node delivered under either ID is
                # done, and any node still pending under either ID stays pending.
                delivered = {
                    int(n)
                    for n in (canonical.get("delivered_nodes") or [])
                    + (alias_entry.get("delivered_nodes") or [])
                }
                pending = {
                    int(n)
                    for n in (canonical.get("pending_nodes") or [])
                    + (alias_entry.get("pending_nodes") or [])
                } - delivered
                canonical["delivered_nodes"] = sorted(delivered)
                canonical["pending_nodes"] = sorted(pending)
        held = state.get("quiet_hours_held")
        if isinstance(held, dict) and old_id in held:
            held.setdefault(new_id, held.pop(old_id))
        outcomes = state.get("announcement_outcomes")
        if isinstance(outcomes, dict) and old_id in outcomes:
            alias_outcome = outcomes.pop(old_id)
            outcomes.setdefault(new_id, alias_outcome)
        for key in ("last_sayalert", "alertscript_alerts", "webhook_sent_alerts", "active_alerts"):
            items = state.get(key)
            if not isinstance(items, list):
                continue
            if old_id in items and new_id not in items:
                state[key] = [new_id if item == old_id else item for item in items]
            elif old_id in items:
                state[key] = [item for item in items if item != old_id]

    @staticmethod
    def resolve_alert_id(state: dict[str, Any], alert_id: str) -> str:
        aliases = state.get("alert_id_aliases") or {}
        seen: set[str] = set()
        current = alert_id
        while isinstance(aliases, dict) and current in aliases and current not in seen:
            seen.add(current)
            current = aliases[current]
        return current

    def _is_still_active_id(
        self, state: dict[str, Any], alert_id: str, current_ids: set[str]
    ) -> bool:
        if alert_id in current_ids:
            return True
        canonical = self.resolve_alert_id(state, alert_id)
        return canonical in current_ids

    def prune_alert_tracking(self, state: dict[str, Any], alert_id: str) -> None:
        """Remove per-alert tracking entries when an alert expires."""
        for key in ("last_sayalert", "alertscript_alerts", "webhook_sent_alerts"):
            items = state.get(key)
            if isinstance(items, list) and alert_id in items:
                state[key] = [item for item in items if item != alert_id]
        for key in ("announcement_retries", "announcement_outcomes", "quiet_hours_held"):
            tracked = state.get(key)
            if isinstance(tracked, dict):
                tracked.pop(alert_id, None)
        aliases = state.get("alert_id_aliases")
        if isinstance(aliases, dict):
            aliases.pop(alert_id, None)
            state["alert_id_aliases"] = {
                src: dst for src, dst in aliases.items() if src != alert_id and dst != alert_id
            }

    @staticmethod
    def _trim_tracking_list(state: dict[str, Any], key: str) -> None:
        items = state.get(key)
        if isinstance(items, list) and len(items) > TRACKING_LIST_MAX:
            state[key] = items[-TRACKING_LIST_MAX:]

    def _bound_tracking_lists(self, state: dict[str, Any]) -> None:
        for key in ("last_sayalert", "alertscript_alerts", "webhook_sent_alerts"):
            self._trim_tracking_list(state, key)
        cooldown = state.get("announcement_cooldown")
        if isinstance(cooldown, dict) and len(cooldown) > TRACKING_LIST_MAX:
            keys = list(cooldown.keys())[-TRACKING_LIST_MAX:]
            state["announcement_cooldown"] = {k: cooldown[k] for k in keys}
        for key in ("announcement_retries", "announcement_outcomes", "quiet_hours_held"):
            tracked = state.get(key)
            if isinstance(tracked, dict) and len(tracked) > TRACKING_LIST_MAX:
                keys = list(tracked.keys())[-TRACKING_LIST_MAX:]
                state[key] = {k: tracked[k] for k in keys}

    def get_alert_ids(self, state: dict[str, Any]) -> set[str]:
        """
        Get set of all alert IDs from state.

        Args:
            state: Current state dictionary

        Returns:
            Set of alert IDs
        """
        return set(state.get("last_alerts", {}).keys())

    def add_alert(self, state: dict[str, Any], alert: WeatherAlert) -> None:
        """
        Add alert to state.

        Args:
            state: Current state dictionary
            alert: Alert to add
        """
        self.upsert_alert(state, alert)

    @staticmethod
    def weather_alert_to_state_dict(
        alert: WeatherAlert, existing: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Serialize a WeatherAlert for persistence in ``last_alerts``."""
        data = alert.model_dump(mode="json")
        data["added_at"] = (
            existing.get("added_at")
            if isinstance(existing, dict) and existing.get("added_at")
            else datetime.now(UTC).isoformat()
        )
        if isinstance(existing, dict) and existing.get("updated_at"):
            data["updated_at"] = existing["updated_at"]
        return data

    @staticmethod
    def _alert_snapshot_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
        compare_keys = (
            "event",
            "headline",
            "description",
            "instruction",
            "severity",
            "urgency",
            "certainty",
            "status",
            "category",
            "area_desc",
            "county_codes",
            "geocode",
            "effective",
            "expires",
            "onset",
            "ends",
            "sent",
            "sender",
            "sender_name",
        )
        for key in compare_keys:
            if old.get(key) != new.get(key):
                return True
        return False

    def upsert_alert(self, state: dict[str, Any], alert: WeatherAlert) -> bool:
        """
        Insert or refresh alert metadata in state.

        NWS may update or extend an alert while keeping the same ``id``. The dashboard
        and API read from ``last_alerts``; without this, ``expires`` / ``ends`` / text
        can stay stuck on the first snapshot.

        Returns:
            True when the stored snapshot changed (new alert or NWS update/extension).
        """
        last = state.get("last_alerts", {})
        existing = last.get(alert.id) if isinstance(last, dict) else None
        alert_data = self.weather_alert_to_state_dict(
            alert, existing if isinstance(existing, dict) else None
        )

        changed = not isinstance(existing, dict) or self._alert_snapshot_changed(
            existing, alert_data
        )
        if changed and isinstance(existing, dict):
            alert_data["updated_at"] = datetime.now(UTC).isoformat()
            logger.info(
                "Alert %s updated from NWS poll (%s): expires=%s ends=%s",
                alert.id,
                alert.event,
                alert_data.get("expires"),
                alert_data.get("ends"),
            )

        state["last_alerts"][alert.id] = alert_data
        logger.debug("Upserted alert %s in state (changed=%s)", alert.id, changed)
        return changed

    def remove_alert(self, state: dict[str, Any], alert_id: str) -> None:
        """
        Remove alert from state.

        Args:
            state: Current state dictionary
            alert_id: ID of alert to remove
        """
        if alert_id in state.get("last_alerts", {}):
            del state["last_alerts"][alert_id]
            logger.debug(f"Removed alert {alert_id} from state")
        self.prune_alert_tracking(state, alert_id)

    def update_active_alerts(self, state: dict[str, Any], active_alert_ids: list[str]) -> None:
        """
        Update the list of currently active alerts.

        Args:
            state: Current state dictionary
            active_alert_ids: List of currently active alert IDs
        """
        state["active_alerts"] = active_alert_ids
        logger.debug(f"Updated active alerts: {len(active_alert_ids)} alerts")

    def get_new_alerts(
        self, state: dict[str, Any], current_alerts: list[WeatherAlert]
    ) -> list[WeatherAlert]:
        """
        Get alerts that are new (not in state).

        Args:
            state: Current state dictionary
            current_alerts: List of current alerts

        Returns:
            List of new alerts
        """
        existing_ids = self.get_alert_ids(state)
        new_alerts = [alert for alert in current_alerts if alert.id not in existing_ids]

        logger.debug(f"Found {len(new_alerts)} new alerts out of {len(current_alerts)} total")
        return new_alerts

    def get_expired_alerts(
        self, state: dict[str, Any], current_alerts: list[WeatherAlert]
    ) -> list[str]:
        """
        Get alert IDs that have expired (not in current alerts).

        Args:
            state: Current state dictionary
            current_alerts: List of current alerts

        Returns:
            List of expired alert IDs
        """
        current_ids = {alert.id for alert in current_alerts}
        existing_ids = self.get_alert_ids(state)
        expired_ids = [
            eid for eid in existing_ids if not self._is_still_active_id(state, eid, current_ids)
        ]

        logger.debug(f"Found {len(expired_ids)} expired alerts")
        return expired_ids

    def detect_county_changes(
        self, state: dict[str, Any], current_alerts: list[WeatherAlert]
    ) -> list[WeatherAlert]:
        """
        Detect alerts where county lists have changed.

        Args:
            state: Current state dictionary
            current_alerts: List of current alerts

        Returns:
            List of alerts with changed county lists
        """
        alerts_with_changes = []
        last_alerts = state.get("last_alerts", {})

        for alert in current_alerts:
            if alert.id not in last_alerts:
                continue  # Skip new alerts (handled separately)

            old_alert_data = last_alerts[alert.id]
            old_county_codes = set(old_alert_data.get("county_codes", []))
            new_county_codes = set(alert.county_codes)

            if old_county_codes != new_county_codes:
                logger.debug(
                    f"County list changed for alert {alert.id} ({alert.event}): "
                    f"old={old_county_codes}, new={new_county_codes}"
                )
                alerts_with_changes.append(alert)

        return alerts_with_changes

    def cleanup_old_alerts(self, state: dict[str, Any], max_age_hours: int = 24) -> None:
        """
        Remove alerts older than specified age.

        Args:
            state: Current state dictionary
            max_age_hours: Maximum age in hours
        """
        if not state.get("last_alerts"):
            return

        cutoff_time = datetime.now(UTC).timestamp() - (max_age_hours * 3600)
        active_alert_ids = set(state.get("active_alerts", []))
        alerts_to_remove = []

        for alert_id, alert_data in state["last_alerts"].items():
            if alert_id in active_alert_ids:
                continue
            try:
                added_at = datetime.fromisoformat(alert_data["added_at"].replace("Z", "+00:00"))
                if added_at.timestamp() < cutoff_time:
                    alerts_to_remove.append(alert_id)
            except (KeyError, ValueError) as e:
                logger.warning(f"Invalid alert data for {alert_id}: {e}")
                alerts_to_remove.append(alert_id)

        for alert_id in alerts_to_remove:
            del state["last_alerts"][alert_id]
            self.prune_alert_tracking(state, alert_id)

        if alerts_to_remove:
            logger.info(f"Cleaned up {len(alerts_to_remove)} old alerts")

    def mark_alert_announced(self, state: dict[str, Any], alert_id: str) -> None:
        """
        Mark an alert as announced.

        Args:
            state: Current state dictionary
            alert_id: ID of alert to mark as announced
        """
        if alert_id not in state.get("last_sayalert", []):
            state.setdefault("last_sayalert", []).append(alert_id)
            self._trim_tracking_list(state, "last_sayalert")
            logger.debug(f"Marked alert {alert_id} as announced")

    def schedule_announcement_retry(
        self,
        state: dict[str, Any],
        alert_id: str,
        pending_nodes: list[int],
        delivered_nodes: list[int] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """
        Record a failed voice delivery so the alert is retried on a later poll.

        Uses exponential backoff (30s, 60s, 120s, ... capped at 10 minutes) and gives up
        after ``ANNOUNCEMENT_RETRY_MAX_ATTEMPTS`` failed attempts.

        Args:
            state: Current state dictionary
            alert_id: Alert whose announcement failed
            pending_nodes: Target nodes that did not start playback
            delivered_nodes: Nodes that have already played this alert
            now: Current time (for tests)

        Returns:
            True if a retry was scheduled, False if the attempt limit was reached
        """
        now = now or datetime.now(UTC)
        retries = state.get("announcement_retries")
        if not isinstance(retries, dict):
            retries = {}
            state["announcement_retries"] = retries
        existing = retries.get(alert_id)
        entry: dict[str, Any] = existing if isinstance(existing, dict) else {}
        attempts = int(entry.get("attempts", 0)) + 1
        delivered = set(entry.get("delivered_nodes") or []) | set(delivered_nodes or [])
        if attempts >= ANNOUNCEMENT_RETRY_MAX_ATTEMPTS:
            retries.pop(alert_id, None)
            logger.warning(
                "Giving up on voice announcement for alert %s after %s attempts "
                "(nodes never reached: %s)",
                alert_id,
                attempts,
                sorted(pending_nodes),
            )
            return False
        delay = min(
            ANNOUNCEMENT_RETRY_BASE_SECONDS * (2 ** (attempts - 1)),
            ANNOUNCEMENT_RETRY_MAX_SECONDS,
        )
        retries[alert_id] = {
            "attempts": attempts,
            "next_retry_at": (now + timedelta(seconds=delay)).isoformat(),
            "pending_nodes": sorted(int(n) for n in pending_nodes),
            "delivered_nodes": sorted(int(n) for n in delivered),
        }
        logger.warning(
            "Voice announcement for alert %s failed on nodes %s; retry %s in %ss",
            alert_id,
            sorted(pending_nodes),
            attempts,
            delay,
        )
        return True

    def clear_announcement_retry(self, state: dict[str, Any], alert_id: str) -> None:
        """Forget any pending announcement retry for an alert, including its outcome metadata."""
        retries = state.get("announcement_retries")
        if isinstance(retries, dict):
            retries.pop(alert_id, None)
        outcomes = state.get("announcement_outcomes")
        outcome = outcomes.get(alert_id) if isinstance(outcomes, dict) else None
        if isinstance(outcome, dict):
            # The dashboard shows "retry N of M" from this block; drop it with the retry.
            outcome.pop("retry", None)

    def get_announcement_retry(self, state: dict[str, Any], alert_id: str) -> dict[str, Any] | None:
        """Return the pending retry entry for an alert, if any."""
        retries = state.get("announcement_retries")
        entry = retries.get(alert_id) if isinstance(retries, dict) else None
        return entry if isinstance(entry, dict) else None

    def get_due_announcement_retries(
        self, state: dict[str, Any], now: datetime | None = None
    ) -> dict[str, dict[str, Any]]:
        """Return retry entries whose backoff has elapsed, keyed by alert id."""
        now = now or datetime.now(UTC)
        retries = state.get("announcement_retries")
        if not isinstance(retries, dict):
            return {}
        due: dict[str, dict[str, Any]] = {}
        for alert_id, entry in retries.items():
            if not isinstance(entry, dict):
                continue
            raw = entry.get("next_retry_at")
            try:
                when = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else now
            except ValueError:
                when = now
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            if when <= now:
                due[alert_id] = entry
        return due

    def hold_for_quiet_hours(
        self, state: dict[str, Any], alert_id: str, now: datetime | None = None
    ) -> None:
        """Remember an alert that was not voiced because quiet hours were active."""
        held = state.get("quiet_hours_held")
        if not isinstance(held, dict):
            held = {}
            state["quiet_hours_held"] = held
        if alert_id not in held:
            held[alert_id] = {"held_at": (now or datetime.now(UTC)).isoformat()}

    def release_quiet_hours_hold(self, state: dict[str, Any], alert_id: str) -> None:
        """Forget a quiet-hours hold (voiced, expired, or no longer eligible)."""
        held = state.get("quiet_hours_held")
        if isinstance(held, dict):
            held.pop(alert_id, None)

    def get_quiet_hours_held(self, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Return alerts held during quiet hours, keyed by alert id (oldest first)."""
        held = state.get("quiet_hours_held")
        if not isinstance(held, dict):
            return {}
        return {k: v for k, v in held.items() if isinstance(v, dict)}

    def set_announcement_outcome(
        self, state: dict[str, Any], alert_id: str, outcome: dict[str, Any]
    ) -> None:
        """Store the latest voice announcement outcome for an alert."""
        outcomes = state.get("announcement_outcomes")
        if not isinstance(outcomes, dict):
            outcomes = {}
            state["announcement_outcomes"] = outcomes
        outcomes[alert_id] = outcome

    def get_announcement_outcome(
        self, state: dict[str, Any], alert_id: str
    ) -> dict[str, Any] | None:
        """Return the latest voice announcement outcome for an alert, if any."""
        outcomes = state.get("announcement_outcomes")
        outcome = outcomes.get(alert_id) if isinstance(outcomes, dict) else None
        return outcome if isinstance(outcome, dict) else None

    def record_node_delivery(
        self,
        state: dict[str, Any],
        attempted_nodes: list[int],
        successful_nodes: list[int],
        now: datetime | None = None,
    ) -> None:
        """
        Update per-node playback stats after an Asterisk playback attempt.

        Args:
            state: Current state dictionary
            attempted_nodes: Nodes playback was requested on
            successful_nodes: Nodes where playback started
            now: Current time (for tests)
        """
        now_iso = (now or datetime.now(UTC)).isoformat()
        delivery = state.get("node_delivery")
        if not isinstance(delivery, dict):
            delivery = {}
            state["node_delivery"] = delivery
        ok = {int(n) for n in successful_nodes}
        for node in attempted_nodes:
            key = str(int(node))
            existing = delivery.get(key)
            entry: dict[str, Any] = existing if isinstance(existing, dict) else {}
            if int(node) in ok:
                entry["last_success_at"] = now_iso
                entry["consecutive_failures"] = 0
                entry["total_success"] = int(entry.get("total_success", 0)) + 1
            else:
                entry["last_failure_at"] = now_iso
                entry["consecutive_failures"] = int(entry.get("consecutive_failures", 0)) + 1
                entry["total_failures"] = int(entry.get("total_failures", 0)) + 1
            delivery[key] = entry

    def mark_alert_script_triggered(self, state: dict[str, Any], alert_id: str) -> None:
        """
        Mark an alert as having triggered a script.

        Args:
            state: Current state dictionary
            alert_id: ID of alert to mark as script-triggered
        """
        if alert_id not in state.get("alertscript_alerts", []):
            state.setdefault("alertscript_alerts", []).append(alert_id)
            self._trim_tracking_list(state, "alertscript_alerts")
            logger.debug(f"Marked alert {alert_id} as script-triggered")

    def has_alert_webhook_sent(self, state: dict[str, Any], alert_id: str) -> bool:
        """
        Check if a webhook has already been sent for an alert.

        Args:
            state: Current state dictionary
            alert_id: ID of alert to check

        Returns:
            True if webhook was already sent, False otherwise
        """
        return alert_id in state.get("webhook_sent_alerts", [])

    def mark_alert_webhook_sent(self, state: dict[str, Any], alert_id: str) -> None:
        """
        Mark an alert as having had a webhook sent.

        Args:
            state: Current state dictionary
            alert_id: ID of alert to mark as webhook-sent
        """
        if alert_id not in state.get("webhook_sent_alerts", []):
            state.setdefault("webhook_sent_alerts", []).append(alert_id)
            self._trim_tracking_list(state, "webhook_sent_alerts")
            logger.debug(f"Marked alert {alert_id} as webhook-sent")

    def update_poll_time(self, state: dict[str, Any]) -> None:
        """
        Update the last poll timestamp.

        Args:
            state: Current state dictionary
        """
        state["last_poll"] = datetime.now(UTC).isoformat()
        logger.debug("Updated last poll time")

    def update_all_clear_time(self, state: dict[str, Any]) -> None:
        """
        Update the last all-clear timestamp.

        Args:
            state: Current state dictionary
        """
        state["last_all_clear"] = datetime.now(UTC).isoformat()
        logger.debug("Updated last all-clear time")

    def clear_state(self) -> None:
        """
        Clear all cached state (for cleanslate mode).
        """
        if self.state_file.exists():
            try:
                self.state_file.unlink()
                logger.info(f"Cleared state file: {self.state_file}")
            except Exception as e:
                logger.error(f"Failed to clear state file: {e}")
