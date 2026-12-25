"""
File queue for DTMF SkyDescribe requests going from this node to the central server.

``describe-request`` (run by app_rpt as ``asterisk``) adds one small JSON file per DTMF
press; the agent (run as ``skywarn`` over the central server's SSH session) collects and
deletes them. The directory is ``skywarn:asterisk`` mode ``1770``, so no other local user can
read or add requests. Every access goes through a directory descriptor opened without
following symlinks, and entries that are not small regular files with the expected name
are ignored.
"""

import json
import os
import secrets
import stat
import time
from collections.abc import Callable
from typing import Any

from . import safefs
from .paths import DESCRIBE_INDEX_MAX, DESCRIBE_INDEX_MIN, NODE_RE, REQUEST_NAME_RE

# Files older than this are deleted without being returned.
REQUEST_PRUNE_SECONDS = 600
# Refuse new requests while this many are waiting (the central server is not collecting).
MAX_PENDING_REQUESTS = 50
MAX_REQUEST_BYTES = 1024
# Requests returned by one collection pass.
MAX_REQUESTS_PER_PASS = 20


def _discard(name: str, dir_fd: int) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


class QueueError(Exception):
    """The request directory is missing, unsafe, or full."""


def _open_queue(requests_dir: str | os.PathLike[str]) -> int:
    try:
        return safefs.open_dir(requests_dir)
    except FileNotFoundError as e:
        raise QueueError(f"request directory {requests_dir} does not exist") from e
    except OSError as e:
        if safefs.is_refused_link(e):
            raise QueueError(f"refusing to use symlink or non-directory: {requests_dir}") from e
        raise QueueError(f"cannot open {requests_dir}: {e.strerror or e}") from e


def validate_request(node: str, index: str) -> tuple[int, int]:
    """Return ``(node, index)`` or raise :class:`QueueError` for anything unexpected."""
    if not NODE_RE.match(node):
        raise QueueError(f"invalid node number: {node!r}")
    if (
        not index.isascii()
        or not index.isdigit()
        or not (DESCRIBE_INDEX_MIN <= int(index) <= DESCRIBE_INDEX_MAX)
    ):
        raise QueueError(
            f"invalid alert index: {index!r} (expected {DESCRIBE_INDEX_MIN}-{DESCRIBE_INDEX_MAX})"
        )
    return int(node), int(index)


def enqueue_request(
    requests_dir: str | os.PathLike[str],
    node: str,
    index: str,
    *,
    now: Callable[[], float] = time.time,
) -> str:
    """Queue one request; returns the file name."""
    node_number, alert_index = validate_request(node, index)
    dir_fd = _open_queue(requests_dir)
    try:
        with os.scandir(dir_fd) as entries:
            pending = sum(1 for entry in entries if REQUEST_NAME_RE.match(entry.name))
        if pending >= MAX_PENDING_REQUESTS:
            raise QueueError(f"{pending} requests are already waiting; not adding another")
        timestamp = int(now())
        payload = json.dumps({"node": node_number, "index": alert_index, "ts": timestamp})
        name = f"req-{timestamp:010d}-{secrets.token_hex(4)}.json"
        tmp_fd, tmp_name = safefs.create_temp(dir_fd, ".req-tmp-", 0o644)
        try:
            with os.fdopen(tmp_fd, "w") as out:
                out.write(payload)
                os.fchmod(out.fileno(), 0o644)
            os.rename(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            safefs.unlink_quietly(tmp_name, dir_fd)
            raise
        return name
    finally:
        os.close(dir_fd)


def _read_request(dir_fd: int, name: str) -> dict[str, Any] | None:
    try:
        fd = os.open(name, safefs.READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REQUEST_BYTES:
            return None
        raw = os.read(fd, MAX_REQUEST_BYTES + 1)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    node, index, ts = data.get("node"), data.get("index"), data.get("ts")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (node, index, ts)):
        return None
    try:
        validate_request(str(node), str(index))
    except QueueError:
        return None
    return {"node": node, "index": index, "ts": ts}


def pending_count(requests_dir: str | os.PathLike[str]) -> int:
    """Number of queued request files (0 when the directory is missing or unsafe)."""
    try:
        dir_fd = _open_queue(requests_dir)
    except QueueError:
        return 0
    try:
        with os.scandir(dir_fd) as entries:
            return sum(1 for entry in entries if REQUEST_NAME_RE.match(entry.name))
    finally:
        os.close(dir_fd)


def take_requests(
    requests_dir: str | os.PathLike[str],
    *,
    now: Callable[[], float] = time.time,
) -> list[dict[str, Any]]:
    """
    Collect and delete queued requests, oldest first.

    Each item is ``{"id", "node", "index", "age_seconds"}``. Malformed and expired
    files are deleted and not returned. Returns ``[]`` when the directory is missing.
    """
    try:
        dir_fd = _open_queue(requests_dir)
    except QueueError:
        return []
    taken: list[dict[str, Any]] = []
    try:
        with os.scandir(dir_fd) as entries:
            names = sorted(e.name for e in entries if REQUEST_NAME_RE.match(e.name))
        current = now()
        for name in names:
            request = _read_request(dir_fd, name)
            if request is None:
                # Unreadable or not ours to interpret: remove it so it cannot pile up.
                _discard(name, dir_fd)
                continue
            age = max(0.0, current - request["ts"])
            if age >= REQUEST_PRUNE_SECONDS:
                _discard(name, dir_fd)
                continue
            if len(taken) >= MAX_REQUESTS_PER_PASS:
                break
            _discard(name, dir_fd)
            taken.append(
                {
                    "id": name,
                    "node": request["node"],
                    "index": request["index"],
                    "age_seconds": round(age, 1),
                }
            )
    finally:
        os.close(dir_fd)
    return taken
