"""
Argument-validating wrapper around ``asterisk -rx`` and permitted asset directories
(run as ``asterisk`` through sudo).

Only a fixed set of app_rpt commands is accepted, node numbers must be numeric, playback
paths must name a file in the agent's alerts directory, and asset writes/removals are
restricted to directories approved by root-owned ``/etc/skywarnplus-remote/agent.conf``.
"""

import configparser
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from .paths import (
    AGENT_CONF_PATH,
    ALERT_NAME_RE,
    ALERT_STEM_RE,
    ALERTS_DIR,
    ASSET_KINDS,
    ASTERISK_BINARY,
    AUDIO_EXTENSIONS,
    DEFAULT_ID_DIR,
    DEFAULT_TAIL_DIR,
    DEFAULT_TONE_DIR,
    NODE_RE,
    PLAYBACK_MODES,
    STAGED_ASSET_RE,
)

CLI_TIMEOUT_SECONDS = 15
EXIT_USAGE = 2


class CtlError(Exception):
    """Rejected arguments."""


def _node(value: str) -> str:
    if not NODE_RE.match(value):
        raise CtlError(f"invalid node number: {value!r}")
    return value


def _alert_path(value: str, alerts_dir: str) -> str:
    directory, _, stem = value.rpartition("/")
    if directory != alerts_dir or not ALERT_STEM_RE.match(stem):
        raise CtlError(f"playback path must be a file in {alerts_dir}: {value!r}")
    if not any(os.path.isfile(f"{value}.{ext}") for ext in AUDIO_EXTENSIONS):
        raise CtlError(f"no audio file for {value!r}")
    return value


def load_trusted_asset_dirs(conf_path: str = AGENT_CONF_PATH) -> dict[str, Path]:
    """
    Load permitted asset directories from ``agent.conf`` only when it is root-owned and
    not group/world-writable.
    """
    dirs: dict[str, Path] = {
        "tail": Path(DEFAULT_TAIL_DIR),
        "tone": Path(DEFAULT_TONE_DIR),
        "id": Path(DEFAULT_ID_DIR),
    }
    try:
        st = os.lstat(conf_path)
    except OSError:
        return dirs
    if stat.S_ISLNK(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o022) != 0:
        return dirs

    parser = configparser.ConfigParser()
    try:
        parser.read(conf_path)
    except configparser.Error:
        return dirs
    if not parser.has_section("agent"):
        return dirs
    section = parser["agent"]
    for kind in ASSET_KINDS:
        raw = section.get(f"{kind}_dir", "").strip()
        if raw.startswith("/") and ".." not in Path(raw).parts:
            dirs[kind] = Path(raw)
    return dirs


def build_cli_command(args: Sequence[str], alerts_dir: str = ALERTS_DIR) -> str:
    """Translate wrapper arguments into one Asterisk CLI command."""
    if not args:
        raise CtlError("missing command")
    verb, rest = args[0], list(args[1:])
    if verb == "localnodes" and not rest:
        return "rpt localnodes"
    if verb == "version" and not rest:
        return "core show version"
    if verb == "show" and len(rest) == 1:
        return f"rpt show {_node(rest[0])}"
    if verb == "stop" and len(rest) == 1:
        return f"rpt stop {_node(rest[0])}"
    if verb == "play" and len(rest) == 3:
        mode, node, path = rest
        if mode not in PLAYBACK_MODES:
            raise CtlError(f"invalid playback mode: {mode!r}")
        rpt_verb = "playback" if mode == "global" else "localplay"
        return f"rpt {rpt_verb} {_node(node)} {_alert_path(path, alerts_dir)}"
    raise CtlError(f"unsupported command: {' '.join(args)!r}")


def install_staged_asset(
    kind: str,
    staged_file: str,
    dest_filename: str,
    *,
    alerts_dir: str = ALERTS_DIR,
    asset_dirs: Mapping[str, Path] | None = None,
) -> Path:
    """Copy a validated staged asset from ``alerts_dir`` into the permitted ``kind`` dir."""
    if kind not in ASSET_KINDS:
        raise CtlError(f"invalid asset kind: {kind!r}")
    if not ALERT_NAME_RE.match(dest_filename):
        raise CtlError(f"invalid asset filename: {dest_filename!r}")

    staged_dir, _, staged_name = staged_file.rpartition("/")
    if staged_dir != alerts_dir or not STAGED_ASSET_RE.match(staged_name):
        raise CtlError(f"staged file must be in {alerts_dir}: {staged_file!r}")
    staged_path = Path(staged_file)
    if staged_path.is_symlink() or not staged_path.is_file():
        raise CtlError(f"staged file is missing or not a regular file: {staged_file!r}")

    dirs = dict(asset_dirs) if asset_dirs is not None else load_trusted_asset_dirs()
    target_dir = dirs[kind]
    if target_dir.is_symlink():
        raise CtlError(f"refusing to write into symlink directory: {target_dir}")
    target_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    resolved_dir = target_dir.resolve()
    target_path = resolved_dir / dest_filename
    if target_path.is_symlink():
        raise CtlError(f"refusing to overwrite symlink: {target_path}")

    fd, tmp_name = tempfile.mkstemp(dir=resolved_dir, prefix=".ctl-asset-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(staged_path, tmp_path)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def remove_tail_assets(
    dest_filename: str | None = None,
    *,
    asset_dirs: Mapping[str, Path] | None = None,
) -> list[str]:
    """Remove one or all tail message audio files from the permitted ``tail_dir``."""
    dirs = dict(asset_dirs) if asset_dirs is not None else load_trusted_asset_dirs()
    tail_dir = dirs["tail"]
    if tail_dir.is_symlink():
        raise CtlError(f"refusing to remove from symlink directory: {tail_dir}")
    if not tail_dir.exists():
        return []
    resolved_dir = tail_dir.resolve()

    if dest_filename is not None:
        if not ALERT_NAME_RE.match(dest_filename):
            raise CtlError(f"invalid tail filename: {dest_filename!r}")
        target = resolved_dir / dest_filename
        if target.is_symlink():
            raise CtlError(f"refusing to remove symlink: {target}")
        if target.is_file():
            target.unlink()
            return [dest_filename]
        return []

    removed: list[str] = []
    for entry in os.scandir(resolved_dir):
        if entry.is_file(follow_symlinks=False) and ALERT_NAME_RE.match(entry.name):
            os.unlink(entry.path)
            removed.append(entry.name)
    return sorted(removed)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "install-asset":
        if len(args) != 4:
            print(
                "asterisk-ctl: usage: install-asset <kind> <staged> <filename>",
                file=sys.stderr,
            )
            return EXIT_USAGE
        try:
            install_staged_asset(args[1], args[2], args[3])
        except (CtlError, OSError) as e:
            print(f"asterisk-ctl: {e}", file=sys.stderr)
            return EXIT_USAGE if isinstance(e, CtlError) else 1
        return 0

    if args and args[0] == "rm-tail":
        if len(args) > 2:
            print("asterisk-ctl: usage: rm-tail [filename]", file=sys.stderr)
            return EXIT_USAGE
        try:
            removed = remove_tail_assets(args[1] if len(args) == 2 else None)
        except (CtlError, OSError) as e:
            print(f"asterisk-ctl: {e}", file=sys.stderr)
            return EXIT_USAGE if isinstance(e, CtlError) else 1
        if removed:
            sys.stdout.write("\n".join(removed) + "\n")
        return 0

    try:
        command = build_cli_command(args)
    except CtlError as e:
        print(f"asterisk-ctl: {e}", file=sys.stderr)
        return EXIT_USAGE
    try:
        result = subprocess.run(
            [ASTERISK_BINARY, "-rx", command],
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"asterisk-ctl: timed out: {command}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"asterisk-ctl: cannot run {ASTERISK_BINARY}: {e}", file=sys.stderr)
        return 1
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
