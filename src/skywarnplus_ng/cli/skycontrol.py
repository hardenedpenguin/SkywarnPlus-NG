#!/usr/bin/env python3
"""
SkyControl CLI for SkywarnPlus-NG

A command-line script to control SkywarnPlus-NG features without editing config.yaml.
Provides spoken feedback when commands execute.

Usage: skycontrol <command> [value]
Examples:
  skycontrol enable true
  skycontrol sayalert toggle
  skycontrol changect normal
  skycontrol changeid wx
"""

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..asterisk.manager import AsteriskManager
from ..asterisk.remote import ensure_ssh_keypair
from ..audio.audio_utils import AudioSegment
from ..core.config import AppConfig

# Setup logging
logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)


# Define valid commands and their configuration paths
VALID_COMMANDS: dict[str, dict[str, Any]] = {
    "enable": {
        "config_path": "enabled",
        "true_file": "SWP_137.wav",
        "false_file": "SWP_138.wav",
        "description": "Enable/disable entire SkywarnPlus",
    },
    "sayalert": {
        "config_path": "alerts.say_alert",
        "true_file": "SWP_139.wav",
        "false_file": "SWP_140.wav",
        "description": "Toggle alert announcements",
    },
    "sayallclear": {
        "config_path": "alerts.say_all_clear",
        "true_file": "SWP_141.wav",
        "false_file": "SWP_142.wav",
        "description": "Toggle all-clear announcements",
    },
    "tailmessage": {
        "config_path": "alerts.tail_message",
        "true_file": "SWP_143.wav",
        "false_file": "SWP_144.wav",
        "description": "Toggle tail messages",
    },
    "courtesytone": {
        "config_path": "asterisk.courtesy_tones.enabled",
        "true_file": "SWP_145.wav",
        "false_file": "SWP_146.wav",
        "description": "Toggle courtesy tone changes",
    },
    "idchange": {
        "config_path": "asterisk.id_change.enabled",
        "true_file": "SWP_135.wav",
        "false_file": "SWP_136.wav",
        "description": "Toggle ID changes",
    },
    "alertscript": {
        "config_path": "scripts.enabled",
        "true_file": "SWP_133.wav",
        "false_file": "SWP_134.wav",
        "description": "Toggle AlertScript execution",
    },
    "changect": {
        "config_path": None,  # Special command, not a config toggle
        "true_file": "SWP_131.wav",
        "false_file": "SWP_132.wav",
        "available_values": ["wx", "normal"],
        "description": "Force CT mode (normal or wx)",
    },
    "changeid": {
        "config_path": None,  # Special command, not a config toggle
        "true_file": "SWP_129.wav",
        "false_file": "SWP_130.wav",
        "available_values": ["wx", "normal"],
        "description": "Force ID mode (normal or wx)",
    },
    "hosts": {
        "config_path": None,
        "available_values": ["pubkey", "list", "test"],
        "description": "Manage/test remote ASL3 hosts (pubkey | list | test [name])",
    },
}


def resolve_cli_config_path() -> Path:
    """Resolve config YAML path from SKYWARNPLUS_CONFIG, /etc/skywarnplus-ng, or repo default."""
    env_cfg = os.environ.get("SKYWARNPLUS_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg)
    etc_cfg = Path("/etc/skywarnplus-ng/config.yaml")
    if etc_cfg.exists():
        return etc_cfg
    return Path("config/default.yaml")


def format_authorize_command(public_key_line: str) -> str:
    """Build a shell-safe ``sudo skywarnplus-remote-authorize '...'`` command."""
    escaped = public_key_line.strip().replace("'", "'\"'\"'")
    return f"sudo skywarnplus-remote-authorize '{escaped}'"


def get_config_file(config: AppConfig) -> Path:
    """Get the path to the config file."""
    config_path = config.config_file
    if not config_path.is_absolute():
        config_path = Path("/etc/skywarnplus-ng") / config_path
    return config_path


def load_config(config_path: Path) -> dict[str, Any]:
    """Load config file using ruamel.yaml to preserve comments."""
    from ruamel.yaml import YAML

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096

    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with open(config_path) as f:
        data: dict[str, Any] = yaml.load(f)
        return data


def save_config(config_path: Path, config_data: dict[str, Any]) -> None:
    """Save config file using ruamel.yaml to preserve comments."""
    from ruamel.yaml import YAML

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.default_flow_style = False

    with open(config_path, "w") as f:
        yaml.dump(config_data, f)


def set_nested_value(config_data: dict[str, Any], path: str, value: Any) -> None:
    """Set a nested value in config using dot notation path."""
    keys = path.split(".")
    current = config_data

    # Navigate to the parent dict
    for key in keys[:-1]:
        if key not in current:
            current[key] = {}
        current = current[key]

    # Set the final value
    current[keys[-1]] = value


def get_nested_value(config_data: dict[str, Any], path: str) -> Any:
    """Get a nested value from config using dot notation path."""
    keys = path.split(".")
    current = config_data

    for key in keys:
        if key not in current:
            return None
        current = current[key]

    return current


def local_nodes(nodes: list[Any]) -> list[Any]:
    """Return raw node entries that are hosted on this machine (no ``host`` set)."""
    return [n for n in nodes if not (isinstance(n, dict) and n.get("host"))]


def play_audio_feedback(
    audio_file: str,
    nodes: list[Any],
    sounds_path: Path,
    asterisk_manager: AsteriskManager | None = None,
    config_data: dict[str, Any] | None = None,
) -> None:
    """
    Play audio feedback on configured nodes (both local and remote when configured).

    Args:
        audio_file: Name of the audio file (e.g., "SWP_137.wav")
        nodes: List of node numbers or NodeConfig dicts
        sounds_path: Path to sounds directory
        asterisk_manager: Optional AsteriskManager instance
        config_data: Optional full configuration dictionary for remote node routing
    """
    if not nodes:
        logger.warning("No nodes configured, cannot play audio feedback")
        return

    audio_path = sounds_path / "ALERTS" / audio_file

    if not audio_path.exists():
        logger.warning(f"Audio file not found: {audio_path}")
        return

    if asterisk_manager is not None:
        node_nums: list[int] = []
        for raw in nodes:
            if isinstance(raw, int):
                node_nums.append(raw)
            elif isinstance(raw, dict) and raw.get("number") is not None:
                node_nums.append(int(raw["number"]))
            elif hasattr(raw, "number"):
                node_nums.append(int(raw.number))
        if node_nums:
            asyncio.run(asterisk_manager.play_audio_on_nodes(audio_path, node_nums))
        return

    # Check whether any configured node targets a remote host
    has_remote = any(isinstance(n, dict) and bool(n.get("host")) for n in nodes)
    if has_remote and config_data is not None:
        try:
            app_cfg = AppConfig(**config_data)
            mgr = AsteriskManager(
                app_cfg.asterisk,
                hosts=app_cfg.hosts,
                data_dir=app_cfg.data_dir,
                validate_local=False,
            )
            asyncio.run(mgr.play_audio_on_all_nodes(audio_path))
            return
        except Exception as e:
            logger.error(f"Failed to play remote audio feedback: {e}")

    # Remove extension for direct local Asterisk playback
    playback_path = str(audio_path).rsplit(".", 1)[0] if "." in audio_path.name else str(audio_path)

    for raw_node in nodes:
        node_num = raw_node.get("number") if isinstance(raw_node, dict) else raw_node
        if node_num is None:
            continue
        try:
            subprocess.run(
                [
                    "sudo",
                    "-n",
                    "-u",
                    "asterisk",
                    "/usr/sbin/asterisk",
                    "-rx",
                    f"rpt playback {node_num} {playback_path}",
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            logger.error(f"Failed to play audio on node {node_num}: {e}")


def create_silent_tailmessage(tailmessage_path: Path) -> None:
    """
    Create a silent tail message file (100ms silence).

    Args:
        tailmessage_path: Path where tail message file should be created
    """
    try:
        tailmessage_path.parent.mkdir(parents=True, exist_ok=True)
        silence = AudioSegment.silent(duration=100)
        converted_silence = silence.set_frame_rate(8000).set_channels(1)
        converted_silence.export(str(tailmessage_path), format="wav")
        logger.info(f"Created silent tail message at {tailmessage_path}")
    except Exception as e:
        logger.error(f"Failed to create silent tail message: {e}")


def handle_changect(config_data: dict[str, Any], mode: str) -> bool:
    """
    Handle changect command - force CT mode.

    Args:
        config_data: Configuration dictionary
        mode: Mode to change to ('normal' or 'wx')

    Returns:
        True if changed to wx mode, False if changed to normal mode
    """
    mode = mode.lower()
    if mode not in ["normal", "wx"]:
        print(f"Invalid CT mode: {mode}. Must be 'normal' or 'wx'.")
        sys.exit(1)

    # Import managers
    from ..asterisk.courtesy_tone import CourtesyToneManager
    from ..core.config import AppConfig
    from ..core.state import ApplicationState

    try:
        # Create a temporary config for CT manager
        app_config = AppConfig(**config_data)

        if not app_config.asterisk.courtesy_tones.enabled:
            print("Courtesy tones are not enabled in configuration.")
            sys.exit(1)

        # Create state manager
        state_manager = ApplicationState(state_file=app_config.data_dir / "state.json")

        # Create CT manager
        ct_manager = CourtesyToneManager(
            enabled=True,
            tone_dir=app_config.asterisk.courtesy_tones.tone_dir,
            tones_config=app_config.asterisk.courtesy_tones.tones,
            ct_alerts=app_config.asterisk.courtesy_tones.ct_alerts,
            state_manager=state_manager,
        )

        # Force the mode
        changed = ct_manager.force_mode(mode)
        if changed:
            print(f"Courtesy tones changed to {mode} mode.")
            return mode == "wx"
        else:
            print(f"Courtesy tones already in {mode} mode.")
            return mode == "wx"

    except Exception as e:
        logger.error(f"Failed to change CT mode: {e}")
        print(f"Error: {e}")
        sys.exit(1)


def handle_changeid(config_data: dict[str, Any], mode: str) -> bool:
    """
    Handle changeid command - force ID mode.

    Args:
        config_data: Configuration dictionary
        mode: Mode to change to ('normal' or 'wx')
        sounds_path: Path to sounds directory

    Returns:
        True if changed to wx mode, False if changed to normal mode
    """
    mode = mode.upper()  # IDChangeManager expects 'NORMAL' or 'WX'
    if mode not in ["NORMAL", "WX"]:
        mode_lower = mode.lower()
        if mode_lower == "normal":
            mode = "NORMAL"
        elif mode_lower == "wx":
            mode = "WX"
        else:
            print(f"Invalid ID mode: {mode}. Must be 'normal' or 'wx'.")
            sys.exit(1)

    # Import managers
    from ..asterisk.id_change import IDChangeManager
    from ..core.config import AppConfig
    from ..core.state import ApplicationState

    try:
        # Create a temporary config for ID manager
        app_config = AppConfig(**config_data)

        if not app_config.asterisk.id_change.enabled:
            print("ID changing is not enabled in configuration.")
            sys.exit(1)

        # Create state manager
        state_manager = ApplicationState(state_file=app_config.data_dir / "state.json")

        # Create ID manager
        id_manager = IDChangeManager(
            enabled=True,
            id_dir=app_config.asterisk.id_change.id_dir,
            normal_id=app_config.asterisk.id_change.normal_id,
            wx_id=app_config.asterisk.id_change.wx_id,
            rpt_id=app_config.asterisk.id_change.rpt_id,
            id_alerts=app_config.asterisk.id_change.id_alerts,
            state_manager=state_manager,
        )

        # Force the mode
        changed = id_manager.force_mode(mode)
        if changed:
            print(f"ID changed to {mode} mode.")
            return mode == "WX"
        else:
            print(f"ID already in {mode} mode.")
            return mode == "WX"

    except Exception as e:
        logger.error(f"Failed to change ID mode: {e}")
        print(f"Error: {e}")
        sys.exit(1)


def _load_app_config_for_hosts() -> AppConfig:
    """Load AppConfig from disk when available, or fall back to default AppConfig."""
    cfg_path = resolve_cli_config_path()
    if cfg_path.exists():
        return AppConfig.from_yaml(cfg_path)
    return AppConfig.model_validate({})


def handle_hosts_command(args: list[str]) -> int:
    """Execute ``skycontrol hosts <pubkey|list|test> [name]`` and return exit code."""
    if not args or args[0] in ("-h", "--help"):
        print("Usage:")
        print("  skycontrol hosts pubkey       Show central SSH public key and authorize command")
        print("  skycontrol hosts list         List configured remote ASL3 hosts")
        print("  skycontrol hosts test [name]  Test SSH + Asterisk connectivity to remote host(s)")
        return 0 if args else 1

    subcmd = args[0].lower()
    if subcmd not in ("pubkey", "list", "test"):
        print(f"Unknown hosts subcommand: {subcmd}")
        print("Expected one of: pubkey, list, test")
        return 1

    if subcmd == "pubkey" and os.geteuid() == 0:
        print(
            "Refusing to run 'hosts pubkey' as root: the SSH key must be owned by the "
            "service user.",
            file=sys.stderr,
        )
        print("Run instead: sudo -u asterisk skycontrol hosts pubkey", file=sys.stderr)
        return 1

    try:
        app_config = _load_app_config_for_hosts()
    except Exception as e:
        print(f"Error loading configuration: {e}")
        return 1

    if subcmd == "pubkey":
        try:
            priv_path, pub_line = ensure_ssh_keypair(app_config.data_dir)
        except Exception as e:
            print(f"Error loading/generating SSH keypair: {e}")
            return 1
        print(f"Key file:   {priv_path}.pub")
        print(f"Public key: {pub_line}")
        print("\nAuthorize on each remote ASL3 host:")
        print(f"  {format_authorize_command(pub_line)}")
        return 0

    if subcmd == "list":
        if not app_config.hosts:
            print("No remote hosts configured.")
            return 0
        all_nodes = app_config.asterisk.get_nodes_list()
        print(f"Configured remote hosts ({len(app_config.hosts)}):")
        for hname, hcfg in sorted(app_config.hosts.items()):
            assigned = [n for n in all_nodes if app_config.asterisk.get_host_for_node(n) == hname]
            nodes_str = ", ".join(str(n) for n in assigned) if assigned else "none"
            gps_info = "off"
            if hcfg.gpsd:
                if hcfg.gpsd.enabled:
                    gh = hcfg.gpsd.host or hcfg.address
                    gps_info = f"gpsd ({gh}:{hcfg.gpsd.port})"
                elif hcfg.gpsd.static_lat is not None and hcfg.gpsd.static_lon is not None:
                    gps_info = f"static ({hcfg.gpsd.static_lat}, {hcfg.gpsd.static_lon})"
            print(
                f"  {hname:16} {hcfg.user}@{hcfg.address}:{hcfg.port}  "
                f"nodes=[{nodes_str}]  gps={gps_info}"
            )
        return 0

    # subcmd == "test"
    target_name = args[1] if len(args) > 1 else None
    if target_name is not None:
        if target_name not in app_config.hosts:
            print(f"Unknown remote host: {target_name}")
            if app_config.hosts:
                print(f"Configured hosts: {', '.join(sorted(app_config.hosts))}")
            return 1
        target_hosts = [target_name]
    else:
        if not app_config.hosts:
            print("No remote hosts configured.")
            return 0
        target_hosts = sorted(app_config.hosts)

    manager = AsteriskManager(
        app_config.asterisk,
        hosts=app_config.hosts,
        data_dir=app_config.data_dir,
        validate_local=False,
    )

    async def _probe_all() -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for h in target_hosts:
            results.append(await manager.probe_remote_host(h))
        return results

    probes = asyncio.run(_probe_all())
    all_ok = True
    for probe in probes:
        hname = probe["host"]
        status_lbl = "OK" if probe["ok"] else "FAIL"
        if not probe["ok"]:
            all_ok = False
        ver = probe.get("version") or "unknown"
        lnodes = probe.get("local_nodes")
        lnodes_str = (
            ", ".join(str(n) for n in lnodes)
            if isinstance(lnodes, list) and lnodes
            else ("none" if isinstance(lnodes, list) else "n/a")
        )
        cfg_nodes = probe.get("configured_nodes") or []
        cfg_str = ", ".join(str(n) for n in cfg_nodes) if cfg_nodes else "none"
        line = (
            f"[{status_lbl}] {hname} ({probe.get('user')}@{probe.get('address')}:{probe.get('port')}): "
            f"agent={ver} localnodes=[{lnodes_str}] configured=[{cfg_str}]"
        )
        if probe.get("error"):
            line += f" — {probe['error']}"
        print(line)

    return 0 if all_ok else 1


def _print_skycontrol_help() -> None:
    """Argparse-style help for skycontrol (stdin is not a TTY-safe)."""
    print("usage: skycontrol [-h] <command> [value]\n")
    print("SkyControl — toggle SkywarnPlus-NG features from the shell / DTMF scripts.\n")
    print("optional arguments:")
    print("  -h, --help     show this help message and exit\n")
    print("commands:")
    for cmd, info in sorted(VALID_COMMANDS.items()):
        desc = info.get("description", "")
        print(f"  {cmd:15}  {desc}")
    print("\nExamples:")
    print("  skycontrol enable true")
    print("  skycontrol sayalert toggle")
    print("  skycontrol changect normal")
    print("  skycontrol changeid wx")
    print("  skycontrol hosts pubkey")
    print("  skycontrol hosts list")
    print("  skycontrol hosts test uno")
    print("\nConfig: /etc/skywarnplus-ng/config.yaml (falls back to config/default.yaml)")


def main() -> None:
    """Main entry point for SkyControl CLI."""
    if len(sys.argv) >= 2 and sys.argv[1] in ("-h", "--help"):
        _print_skycontrol_help()
        sys.exit(0)
    if len(sys.argv) < 2:
        _print_skycontrol_help()
        sys.exit(1)

    command = sys.argv[1].lower()
    if command == "hosts":
        sys.exit(handle_hosts_command(sys.argv[2:]))

    value = sys.argv[2].lower() if len(sys.argv) > 2 else None

    # Validate command
    if command not in VALID_COMMANDS:
        print(f"Unknown command: {command}")
        print("Run 'skycontrol' without arguments to see available commands.")
        sys.exit(1)

    cmd_info = VALID_COMMANDS[command]

    # Handle special commands (changect, changeid)
    if command in ["changect", "changeid"]:
        if value is None:
            print(f"Usage: skycontrol {command} <normal|wx>")
            sys.exit(1)

        if value not in cmd_info.get("available_values", []):
            print(f"Invalid value for {command}. Must be one of: {cmd_info['available_values']}")
            sys.exit(1)

        # Load config
        try:
            config_path = resolve_cli_config_path()
            config_data = load_config(config_path)

            # Get sounds path
            sounds_path = Path(config_data.get("audio", {}).get("sounds_path", "SOUNDS"))
            if not sounds_path.is_absolute():
                sounds_path = config_path.parent / sounds_path

            # Handle the command
            if command == "changect":
                is_wx = handle_changect(config_data, value)
            else:  # changeid
                is_wx = handle_changeid(config_data, value)

            # The forced mode only changes local files, so confirm only on local nodes.
            nodes = local_nodes(config_data.get("asterisk", {}).get("nodes", []))
            audio_file = cmd_info["true_file"] if is_wx else cmd_info["false_file"]
            if nodes:
                play_audio_feedback(audio_file, nodes, sounds_path, config_data=config_data)
            else:
                print("No local nodes configured; skipping confirmation audio.")

        except Exception as e:
            logger.error(f"Error executing {command}: {e}")
            print(f"Error: {e}")
            sys.exit(1)

        sys.exit(0)

    # Handle toggle commands
    if value is None:
        print(f"Usage: skycontrol {command} <true|false|toggle>")
        sys.exit(1)

    if value not in ["true", "false", "toggle"]:
        print(f"Invalid value: {value}. Must be 'true', 'false', or 'toggle'.")
        sys.exit(1)

    # Load config
    try:
        config_path = resolve_cli_config_path()
        config_data = load_config(config_path)

        # Get current value
        config_path_str = cmd_info["config_path"]
        current_value = get_nested_value(config_data, config_path_str)

        if current_value is None:
            print(f"Configuration path '{config_path_str}' not found in config.")
            sys.exit(1)

        # Determine new value
        if value == "toggle":
            new_value = not current_value
        else:
            new_value = value == "true"

        # Special handling for tailmessage/enable disable
        tailmessage_was_enabled = config_data.get("alerts", {}).get("tail_message", False)

        # Update config
        set_nested_value(config_data, config_path_str, new_value)

        # Special handling: create silent tailmessage when disabling
        if command in ["enable", "tailmessage"] and not new_value and tailmessage_was_enabled:
            tailmessage_path = config_data.get("alerts", {}).get("tail_message_path")
            if tailmessage_path:
                create_silent_tailmessage(Path(tailmessage_path))

        # Save config
        save_config(config_path, config_data)

        print(f"{command} set to {new_value}")

        # Play audio feedback
        nodes = config_data.get("asterisk", {}).get("nodes", [])
        audio_file = cmd_info["true_file"] if new_value else cmd_info["false_file"]
        sounds_path = Path(config_data.get("audio", {}).get("sounds_path", "SOUNDS"))
        if not sounds_path.is_absolute():
            sounds_path = config_path.parent / sounds_path

        play_audio_feedback(audio_file, nodes, sounds_path, config_data=config_data)

    except Exception as e:
        logger.error(f"Error executing {command}: {e}")
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
