"""
``skywarnplus-remote-authorize``: allow a central skywarnplus-ng key to run the agent.

Adds the key to the ``skywarn`` user's authorized_keys restricted to the agent::

    command="/usr/libexec/skywarnplus-remote/agent",restrict ssh-ed25519 AAAA... comment

Run as root on the remote node with the line from the central host's
``<data_dir>/ssh/id_ed25519.pub``.
"""

import argparse
import base64
import binascii
import errno
import os
import pwd
import re
import stat
import struct
import sys
from collections.abc import Sequence
from pathlib import Path

from . import safefs
from .paths import AGENT_PATH, AUTHORIZED_KEYS_PATH, SERVICE_USER

KEY_TYPE = "ssh-ed25519"
_COMMENT_UNSAFE = re.compile(r"[^A-Za-z0-9@._+-]")


class AuthorizeError(Exception):
    """Invalid key or unusable authorized_keys file."""


def parse_public_key(text: str) -> tuple[str, str]:
    """
    Validate an OpenSSH Ed25519 public key line.

    Returns:
        ``(base64_blob, comment)`` where the comment is reduced to safe characters.
    """
    parts = text.strip().split()
    if len(parts) < 2 or parts[0] != KEY_TYPE:
        raise AuthorizeError(f"expected an '{KEY_TYPE} AAAA...' public key")
    blob = parts[1]
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError) as e:
        raise AuthorizeError("public key is not valid base64") from e
    name = KEY_TYPE.encode("ascii")
    expected_prefix = struct.pack(">I", len(name)) + name + struct.pack(">I", 32)
    if len(raw) != len(expected_prefix) + 32 or not raw.startswith(expected_prefix):
        raise AuthorizeError("public key is not a valid Ed25519 key")
    comment = _COMMENT_UNSAFE.sub("", "_".join(parts[2:]))[:64]
    return blob, comment


def authorized_line(blob: str, comment: str) -> str:
    line = f'command="{AGENT_PATH}",restrict {KEY_TYPE} {blob}'
    return f"{line} {comment}" if comment else line


def _line_blob(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    fields = stripped.split()
    for index, value in enumerate(fields[:-1]):
        if value == KEY_TYPE:
            return fields[index + 1]
    return None


def _agent_restriction() -> str:
    return f'command="{AGENT_PATH}",restrict'


def _line_is_restricted(line: str) -> bool:
    """True when this key line can run only the agent."""
    return line.strip().startswith(_agent_restriction() + " ")


def authorize_key(key_text: str, authorized_keys: Path) -> str:
    """
    Add the key restricted to the agent, or repair a line that lacks that restriction.

    As root the ``.ssh`` directory and file end up ``root:skywarn`` (0750/0640) so the
    agent account cannot rewrite its own keys; sshd StrictModes accepts root-owned paths.
    ``.ssh`` and ``authorized_keys`` are never followed through symlinks.

    A key added earlier with ``ssh-copy-id`` or by hand is rewritten to the restricted
    line. A line that already has the agent restriction is left unchanged.

    Returns:
        ``"added"``, ``"updated"``, or ``"unchanged"``.
    """
    blob, comment = parse_public_key(key_text)
    path = Path(os.path.abspath(authorized_keys))
    owner = pwd.getpwnam(SERVICE_USER) if os.geteuid() == 0 else None
    dir_fd = _open_key_dir(path.parent, owner)
    try:
        existing = _read_lines(dir_fd, path)
        kept: list[str] = []
        seen = False
        changed = False
        for line in existing:
            if _line_blob(line) != blob:
                kept.append(line)
                continue
            if seen:
                changed = True
                continue
            seen = True
            if _line_is_restricted(line):
                kept.append(line)
            else:
                kept.append(authorized_line(blob, comment))
                changed = True
        if not seen:
            kept.append(authorized_line(blob, comment))
            _write_authorized_keys(dir_fd, path.name, kept, owner)
            return "added"
        if changed:
            _write_authorized_keys(dir_fd, path.name, kept, owner)
            return "updated"
    finally:
        os.close(dir_fd)
    return "unchanged"


def _open_key_dir(directory: Path, owner: pwd.struct_passwd | None) -> int:
    parent_fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            os.mkdir(directory.name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        try:
            fd = safefs.open_dir(directory.name, dir_fd=parent_fd)
        except OSError as e:
            if safefs.is_refused_link(e):
                raise AuthorizeError(f"refusing to use {directory}: not a real directory") from e
            raise
    finally:
        os.close(parent_fd)
    allowed = {0, owner.pw_uid} if owner is not None else {os.geteuid()}
    if os.fstat(fd).st_uid not in allowed:
        os.close(fd)
        raise AuthorizeError(f"refusing to use {directory}: unexpected owner")
    return fd


def _read_lines(dir_fd: int, path: Path) -> list[str]:
    try:
        fd = os.open(path.name, safefs.READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return []
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise AuthorizeError(f"refusing to follow symlink {path}") from e
        raise
    with open(fd, encoding="utf-8", errors="surrogateescape") as handle:
        st = os.fstat(handle.fileno())
        # A hard link could expose another file's contents in the rewritten copy.
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise AuthorizeError(f"refusing to use {path}: not a single-link regular file")
        return handle.read().splitlines()


def _write_authorized_keys(
    dir_fd: int, name: str, lines: list[str], owner: pwd.struct_passwd | None
) -> None:
    os.fchmod(dir_fd, 0o750 if owner is not None else 0o700)
    if owner is not None:
        os.fchown(dir_fd, 0, owner.pw_gid)
    fd, tmp_name = safefs.create_temp(dir_fd, ".authorized_keys-")
    try:
        with open(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
            handle.write("\n".join(lines) + "\n")
            os.fchmod(handle.fileno(), 0o640 if owner is not None else 0o600)
            if owner is not None:
                os.fchown(handle.fileno(), 0, owner.pw_gid)
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        safefs.unlink_quietly(tmp_name, dir_fd)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="skywarnplus-remote-authorize",
        description="Allow a central skywarnplus-ng SSH key to drive this node's agent.",
    )
    parser.add_argument(
        "key",
        nargs="+",
        help="Contents of the central host's id_ed25519.pub (quote it, or pass the words)",
    )
    parser.add_argument(
        "--authorized-keys",
        type=Path,
        default=Path(AUTHORIZED_KEYS_PATH),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    if args.authorized_keys == Path(AUTHORIZED_KEYS_PATH) and os.geteuid() != 0:
        print("skywarnplus-remote-authorize: run as root (sudo)", file=sys.stderr)
        return 1
    try:
        result = authorize_key(" ".join(args.key), args.authorized_keys)
    except (AuthorizeError, KeyError, OSError) as e:
        print(f"skywarnplus-remote-authorize: {e}", file=sys.stderr)
        return 1
    if result == "added":
        print(f"Authorized key for the {SERVICE_USER} agent in {args.authorized_keys}")
    elif result == "updated":
        print(
            f"Updated key for the {SERVICE_USER} agent in {args.authorized_keys}: "
            "it is now restricted to the agent"
        )
    else:
        print(f"Key already authorized in {args.authorized_keys}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
