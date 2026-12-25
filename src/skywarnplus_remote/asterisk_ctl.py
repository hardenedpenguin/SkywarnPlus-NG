"""
Argument-validating wrapper around ``asterisk -rx`` and permitted asset directories
(run as ``asterisk`` through sudo).

Only a fixed set of app_rpt commands is accepted, node numbers must be numeric, playback
paths must name a file in the agent's alerts directory, and asset writes/removals are
restricted to directories approved by root-owned ``/etc/skywarnplus-remote/agent.conf``.
"""

import configparser
import errno
import os
import pwd
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from . import safefs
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
    SERVICE_USER,
    STAGED_ASSET_RE,
)

CLI_TIMEOUT_SECONDS = 15
EXIT_USAGE = 2
# Matches the agent's largest accepted upload (max_upload_mib = 100).
MAX_STAGED_BYTES = 100 * 1024 * 1024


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


def _open_dir(directory: str | Path, action: str) -> int:
    try:
        return safefs.open_dir(directory)
    except OSError as e:
        if safefs.is_refused_link(e):
            raise CtlError(f"refusing to {action} symlink or non-directory: {directory}") from e
        raise


def _open_staged(alerts_dir: str, name: str, owner_uid: int) -> int:
    """Open the staged upload without following symlinks and verify the opened file."""
    alerts_fd = _open_dir(alerts_dir, "read from")
    try:
        try:
            fd = os.open(name, safefs.READ_FLAGS, dir_fd=alerts_fd)
        except FileNotFoundError as e:
            raise CtlError(f"staged file is missing: {name!r}") from e
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise CtlError(f"staged file is a symlink: {name!r}") from e
            raise
    finally:
        os.close(alerts_fd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != owner_uid or st.st_size > MAX_STAGED_BYTES:
        os.close(fd)
        raise CtlError(f"staged file is not a regular {SERVICE_USER} upload: {name!r}")
    return fd


def _copy_into(src_fd: int, dir_fd: int, dest_filename: str) -> None:
    try:
        existing = os.lstat(dest_filename, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(existing.st_mode):
            raise CtlError(f"refusing to overwrite symlink: {dest_filename}")

    tmp_fd, tmp_name = safefs.create_temp(dir_fd, ".ctl-asset-", 0o644)
    try:
        with open(tmp_fd, "wb") as out:
            copied = 0
            while chunk := os.read(src_fd, 65536):
                copied += len(chunk)
                if copied > MAX_STAGED_BYTES:
                    raise CtlError(f"staged file exceeds {MAX_STAGED_BYTES} bytes")
                out.write(chunk)
            os.fchmod(out.fileno(), 0o644)
        os.replace(tmp_name, dest_filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        safefs.unlink_quietly(tmp_name, dir_fd)
        raise


def install_staged_asset(
    kind: str,
    staged_file: str,
    dest_filename: str,
    *,
    alerts_dir: str = ALERTS_DIR,
    asset_dirs: Mapping[str, Path] | None = None,
    staged_owner_uid: int | None = None,
) -> Path:
    """
    Copy a validated staged asset from ``alerts_dir`` into the permitted ``kind`` dir.

    Both directories are opened without following symlinks and every later step works on
    those descriptors, so swapping a path for a symlink after validation has no effect.
    """
    if kind not in ASSET_KINDS:
        raise CtlError(f"invalid asset kind: {kind!r}")
    if not ALERT_NAME_RE.match(dest_filename):
        raise CtlError(f"invalid asset filename: {dest_filename!r}")

    staged_dir, _, staged_name = staged_file.rpartition("/")
    if staged_dir != alerts_dir or not STAGED_ASSET_RE.match(staged_name):
        raise CtlError(f"staged file must be in {alerts_dir}: {staged_file!r}")
    if staged_owner_uid is None:
        staged_owner_uid = pwd.getpwnam(SERVICE_USER).pw_uid

    dirs = dict(asset_dirs) if asset_dirs is not None else load_trusted_asset_dirs()
    target_dir = dirs[kind]
    src_fd = _open_staged(alerts_dir, staged_name, staged_owner_uid)
    try:
        try:
            target_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        except FileExistsError:
            pass
        dir_fd = _open_dir(target_dir, "write into")
        try:
            _copy_into(src_fd, dir_fd, dest_filename)
        finally:
            os.close(dir_fd)
    finally:
        os.close(src_fd)
    return target_dir / dest_filename


def remove_tail_assets(
    dest_filename: str | None = None,
    *,
    asset_dirs: Mapping[str, Path] | None = None,
) -> list[str]:
    """Remove one or all tail message audio files from the permitted ``tail_dir``."""
    if dest_filename is not None and not ALERT_NAME_RE.match(dest_filename):
        raise CtlError(f"invalid tail filename: {dest_filename!r}")
    dirs = dict(asset_dirs) if asset_dirs is not None else load_trusted_asset_dirs()
    tail_dir = dirs["tail"]
    try:
        dir_fd = _open_dir(tail_dir, "remove from")
    except FileNotFoundError:
        return []
    try:
        if dest_filename is not None:
            try:
                st = os.lstat(dest_filename, dir_fd=dir_fd)
            except FileNotFoundError:
                return []
            if stat.S_ISLNK(st.st_mode):
                raise CtlError(f"refusing to remove symlink: {tail_dir / dest_filename}")
            if not stat.S_ISREG(st.st_mode):
                return []
            os.unlink(dest_filename, dir_fd=dir_fd)
            return [dest_filename]

        with os.scandir(dir_fd) as entries:
            names = [
                entry.name
                for entry in entries
                if entry.is_file(follow_symlinks=False) and ALERT_NAME_RE.match(entry.name)
            ]
        for name in names:
            os.unlink(name, dir_fd=dir_fd)
        return sorted(names)
    finally:
        os.close(dir_fd)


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
        except (CtlError, OSError, KeyError) as e:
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
