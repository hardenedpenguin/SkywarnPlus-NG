"""
Helpers for dashboard configuration load/save (merge, paths, API redaction).
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, NodeConfig


def resolve_config_path(config: AppConfig) -> Path:
    """Resolve the on-disk config file path (matches skycontrol / api save)."""
    config_path = config.config_file
    if not config_path.is_absolute():
        config_path = Path("/etc/skywarnplus-ng") / config_path
    return config_path


def model_dump_for_merge(config: AppConfig) -> dict[str, Any]:
    """JSON-friendly model dump for deep merge (Path -> str)."""

    def convert_paths(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: convert_paths(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [convert_paths(item) for item in obj]
        if hasattr(obj, "__fspath__"):
            return str(obj)
        return obj

    result: dict[str, Any] = convert_paths(config.model_dump())
    return result


def deep_merge_dict(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge overlay into base; overlay values win at leaves."""
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge_dict(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def merge_config_update(config: AppConfig, overlay: dict[str, Any]) -> dict[str, Any]:
    """Merge an incoming dashboard/API update onto ``config`` while preserving remote fields.

    Behavior:
    - Omitted ``hosts``, ``alerts.tail_message_targets``, ``asterisk.courtesy_tones.targets``,
      and ``asterisk.id_change.targets`` are preserved from ``config``.
    - When ``hosts`` IS provided as a dict, its key-set is authoritative (allowing host
      deletion from the UI), while each remaining host dict is deep-merged onto its
      existing ``RemoteHostConfig`` so unexposed fields (e.g. ``ssh_key`` or advanced
      ``gpsd`` tuning) are preserved.
    - When ``asterisk.nodes`` IS provided as a list, per-node ``host`` and ``playback_mode``
      are preserved from ``config`` whenever a node dict omits those keys, and empty
      strings ``""`` are normalized to ``None`` so clearing a host in the UI works cleanly.
    """
    base = model_dump_for_merge(config)
    merged = deep_merge_dict(base, overlay)

    if isinstance(overlay.get("hosts"), dict):
        raw_base_hosts = base.get("hosts")
        base_hosts: dict[str, Any] = raw_base_hosts if isinstance(raw_base_hosts, dict) else {}
        new_hosts: dict[str, Any] = {}
        for host_name, host_patch in overlay["hosts"].items():
            key_str = str(host_name).strip()
            if not key_str:
                continue
            existing_host = base_hosts.get(key_str)
            if isinstance(existing_host, dict) and isinstance(host_patch, dict):
                new_hosts[key_str] = deep_merge_dict(existing_host, host_patch)
            else:
                new_hosts[key_str] = copy.deepcopy(host_patch)
        merged["hosts"] = new_hosts

    # Allow explicit replacement of remote target maps when provided, while keeping
    # base maps untouched when omitted.
    if isinstance(overlay.get("alerts"), dict) and "tail_message_targets" in overlay["alerts"]:
        val = overlay["alerts"]["tail_message_targets"]
        if isinstance(val, dict):
            merged.setdefault("alerts", {})["tail_message_targets"] = copy.deepcopy(val)

    overlay_ast = overlay.get("asterisk")
    if isinstance(overlay_ast, dict):
        overlay_ct = overlay_ast.get("courtesy_tones")
        if isinstance(overlay_ct, dict) and "targets" in overlay_ct:
            if isinstance(overlay_ct["targets"], dict):
                merged.setdefault("asterisk", {}).setdefault("courtesy_tones", {})["targets"] = (
                    copy.deepcopy(overlay_ct["targets"])
                )
        overlay_id = overlay_ast.get("id_change")
        if isinstance(overlay_id, dict) and "targets" in overlay_id:
            if isinstance(overlay_id["targets"], dict):
                merged.setdefault("asterisk", {}).setdefault("id_change", {})["targets"] = (
                    copy.deepcopy(overlay_id["targets"])
                )

        if isinstance(overlay_ast.get("nodes"), list):
            existing_by_num: dict[int, NodeConfig] = {}
            for existing_node in config.asterisk.nodes:
                if isinstance(existing_node, NodeConfig):
                    existing_by_num[existing_node.number] = existing_node

            patched_nodes: list[Any] = []
            for raw_node in merged.get("asterisk", {}).get("nodes", []):
                if not isinstance(raw_node, dict):
                    patched_nodes.append(raw_node)
                    continue
                node_copy = dict(raw_node)
                num_val = node_copy.get("number")
                existing_cfg: NodeConfig | None = None
                try:
                    if num_val is not None and str(num_val).strip() != "":
                        existing_cfg = existing_by_num.get(int(num_val))
                except (TypeError, ValueError):
                    existing_cfg = None

                if "host" not in node_copy:
                    if existing_cfg is not None and existing_cfg.host is not None:
                        node_copy["host"] = existing_cfg.host
                elif isinstance(node_copy["host"], str) and node_copy["host"].strip() == "":
                    node_copy["host"] = None

                if "playback_mode" not in node_copy:
                    if existing_cfg is not None and existing_cfg.playback_mode is not None:
                        node_copy["playback_mode"] = existing_cfg.playback_mode
                elif (
                    isinstance(node_copy["playback_mode"], str)
                    and node_copy["playback_mode"].strip() == ""
                ):
                    node_copy["playback_mode"] = None

                patched_nodes.append(node_copy)
            merged.setdefault("asterisk", {})["nodes"] = patched_nodes

    return merged


def is_blank_secret(value: Any) -> bool:
    """True when a secret field is missing or empty (UI redaction / leave-blank)."""
    return value is None or (isinstance(value, str) and value.strip() == "")


def preserve_blank_notification_secrets(data: dict[str, Any], config: AppConfig) -> None:
    """Keep stored notification secrets when the browser sends blank values.

    Secrets are redacted to empty strings in GET /api/config. Without this,
    a save after load would wipe email/SMS/FCM credentials on disk.
    """
    notifications = data.get("notifications")
    if not isinstance(notifications, dict):
        return

    email = notifications.get("email")
    if isinstance(email, dict) and "password" in email and is_blank_secret(email.get("password")):
        email["password"] = config.notifications.email.password

    push = notifications.get("push")
    if (
        isinstance(push, dict)
        and "fcm_server_key" in push
        and is_blank_secret(push.get("fcm_server_key"))
    ):
        push["fcm_server_key"] = config.notifications.push.fcm_server_key

    sms = notifications.get("sms")
    if isinstance(sms, dict) and "auth_token" in sms and is_blank_secret(sms.get("auth_token")):
        sms["auth_token"] = config.notifications.sms.auth_token


def redact_config_for_api(config_dict: dict[str, Any]) -> dict[str, Any]:
    """Remove secrets from config dict returned to the browser."""
    out = copy.deepcopy(config_dict)
    try:
        mon = out.get("monitoring")
        if isinstance(mon, dict):
            http = mon.get("http_server")
            if isinstance(http, dict):
                auth = http.get("auth")
                if isinstance(auth, dict):
                    if auth.get("password"):
                        auth["password"] = ""
                    if auth.get("secret_key"):
                        auth["secret_key"] = ""
    except Exception:
        pass
    try:
        push = out.get("pushover")
        if isinstance(push, dict):
            if push.get("api_token"):
                push["api_token"] = ""
            if push.get("user_key"):
                push["user_key"] = ""
    except Exception:
        pass
    try:
        notifications = out.get("notifications")
        if isinstance(notifications, dict):
            email = notifications.get("email")
            if isinstance(email, dict) and email.get("password"):
                email["password"] = ""
            push_cfg = notifications.get("push")
            if isinstance(push_cfg, dict) and push_cfg.get("fcm_server_key"):
                push_cfg["fcm_server_key"] = ""
            sms_cfg = notifications.get("sms")
            if isinstance(sms_cfg, dict) and sms_cfg.get("auth_token"):
                sms_cfg["auth_token"] = ""
    except Exception:
        pass
    return out
