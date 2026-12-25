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
import os
import pwd
import re
import struct
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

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
    fields = line.split()
    for index, value in enumerate(fields[:-1]):
        if value == KEY_TYPE:
            return fields[index + 1]
    return None


def authorize_key(key_text: str, authorized_keys: Path) -> bool:
    """
    Add the key restricted to the agent.

    Returns:
        False when the key was already authorized (the file is left unchanged).
    """
    blob, comment = parse_public_key(key_text)
    existing = authorized_keys.read_text().splitlines() if authorized_keys.exists() else []
    if any(_line_blob(line) == blob for line in existing):
        return False
    lines = [*existing, authorized_line(blob, comment)]
    _write_authorized_keys(authorized_keys, lines)
    return True


def _write_authorized_keys(path: Path, lines: list[str]) -> None:
    owner = None
    if os.geteuid() == 0:
        owner = pwd.getpwnam(SERVICE_USER)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if owner is not None:
        os.chown(path.parent, owner.pw_uid, owner.pw_gid)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".authorized_keys-")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(lines) + "\n")
        os.chmod(tmp_name, 0o600)
        if owner is not None:
            os.chown(tmp_name, owner.pw_uid, owner.pw_gid)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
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
        added = authorize_key(" ".join(args.key), args.authorized_keys)
    except (AuthorizeError, KeyError, OSError) as e:
        print(f"skywarnplus-remote-authorize: {e}", file=sys.stderr)
        return 1
    if added:
        print(f"Authorized key for the {SERVICE_USER} agent in {args.authorized_keys}")
    else:
        print(f"Key already authorized in {args.authorized_keys}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
