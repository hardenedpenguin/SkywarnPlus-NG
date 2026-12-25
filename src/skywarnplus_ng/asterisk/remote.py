"""
SSH client for nodes on remote ASL3 hosts running the skywarnplus-ng-remote agent.

Each remote host runs a forced-command agent behind a restricted SSH key. Alert audio is
uploaded once per host (keyed by content hash) and played with ``rpt localplay`` on that
host, so playback stays on the remote node's local transmitter.
"""

import asyncio
import hashlib
import itertools
import json
import logging
import os
import shlex
import socket
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..core.config import RemoteHostConfig

logger = logging.getLogger(__name__)

SSH_BINARY = "/usr/bin/ssh"
SSH_KEY_NAME = "id_ed25519"

# Seconds to reuse a host's ``rpt localnodes`` result.
REMOTE_LOCAL_NODES_CACHE_SECONDS = 60.0
# Seconds an uploaded alert is assumed to still exist on the host (the agent prunes
# uploads older than its retention, 2 hours by default).
REMOTE_UPLOAD_CACHE_SECONDS = 3600.0
# Seconds before cached tail/tone/ID state is revalidated by pushing again; bounds how long
# a reinstalled host (or one whose asset files were lost) can stay without them.
REMOTE_ASSET_CACHE_SECONDS = 900.0
# Seconds allowed for a command after the SSH connection is up.
REMOTE_COMMAND_TIMEOUT_SECONDS = 30.0
REMOTE_UPLOAD_TIMEOUT_SECONDS = 120.0
# Seconds the agent holds a ``wait-request`` call open before answering with no requests.
REMOTE_REQUEST_WAIT_SECONDS = 25.0

# Unix socket paths are limited to 108 bytes; %C expands to 40 hex characters.
_MAX_CONTROL_DIR_LENGTH = 100 - len("/ctl-") - 40

# ssh exits 255 for its own errors (connection refused, auth failure, host key mismatch).
SSH_TRANSPORT_ERROR = 255

# Asset-state generations are unique across clients so a replaced client never matches.
_asset_generations = itertools.count(1)


class RemoteHostError(Exception):
    """A remote host could not be reached or the agent reported an error."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def ssh_dir_for(data_dir: Path) -> Path:
    """Directory holding the central SSH key, known_hosts, and control sockets."""
    return Path(data_dir) / "ssh"


def ensure_ssh_keypair(data_dir: Path) -> tuple[Path, str]:
    """
    Create the central Ed25519 key pair under ``<data_dir>/ssh`` if it does not exist.

    Returns:
        ``(private_key_path, public_key_openssh)``
    """
    ssh_dir = ssh_dir_for(data_dir)
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(ssh_dir, 0o700)
    private_path = ssh_dir / SSH_KEY_NAME
    public_path = ssh_dir / f"{SSH_KEY_NAME}.pub"
    comment = f"skywarnplus-ng@{socket.gethostname()}"

    if private_path.exists():
        loaded = serialization.load_ssh_private_key(private_path.read_bytes(), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise RemoteHostError(f"{private_path} is not an Ed25519 key")
        private_key = loaded
    else:
        private_key = Ed25519PrivateKey.generate()
        private_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )
        _write_new_file(private_path, private_bytes, 0o600)
        logger.info("Generated SSH key for remote hosts: %s", private_path)

    public_openssh = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode("ascii")
    )
    public_line = f"{public_openssh} {comment}"
    if not public_path.exists() or public_path.read_text().split()[:2] != public_line.split()[:2]:
        tmp_path = public_path.with_name(f".{public_path.name}.tmp")
        tmp_path.unlink(missing_ok=True)
        _write_new_file(tmp_path, f"{public_line}\n".encode("ascii"), 0o644)
        os.replace(tmp_path, public_path)
    return private_path, public_line


def _write_new_file(path: Path, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(path, mode)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remote_alert_name(audio_path: Path, sha256: str) -> str:
    """Content-addressed file name used for an alert on the remote host."""
    return f"swp-{sha256[:24]}{audio_path.suffix.lower()}"


class RemoteHostClient:
    """Runs agent commands on one remote host over ``/usr/bin/ssh``."""

    def __init__(
        self,
        name: str,
        config: RemoteHostConfig,
        ssh_dir: Path,
        *,
        identity_file: Path,
        ssh_binary: str | None = None,
    ):
        self.name = name
        self.config = config
        self.ssh_dir = Path(ssh_dir)
        self.identity_file = Path(identity_file)
        self.ssh_binary = ssh_binary or SSH_BINARY
        self._local_nodes_cache: tuple[float, set[int] | None] | None = None
        self._local_nodes_lock = asyncio.Lock()
        self._uploaded: dict[str, float] = {}
        self._upload_locks: dict[str, asyncio.Lock] = {}
        self._pushed_assets: dict[tuple[str, str], str] = {}
        self._tail_absent: set[str] = set()
        self._asset_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._asset_generation = next(_asset_generations)
        self._asset_cache_started = time.monotonic()
        self._control_dir_path: Path | None = None
        self.last_reachability: dict[str, Any] | None = None

    def asset_state_generation(self) -> int:
        """
        Identifier of the remote asset state the tail/tone/ID caches describe.

        Changes when the caches are reset: after :data:`REMOTE_ASSET_CACHE_SECONDS`, when the
        host answers again after a failure, or when its agent version changes. Callers that
        skip pushes based on their own records must include it in those records.
        """
        if time.monotonic() - self._asset_cache_started >= REMOTE_ASSET_CACHE_SECONDS:
            self.reset_asset_state()
        return self._asset_generation

    def reset_asset_state(self) -> None:
        """Forget which tail/tone/ID files the host is believed to have."""
        self._pushed_assets.clear()
        self._tail_absent.clear()
        self._asset_generation = next(_asset_generations)
        self._asset_cache_started = time.monotonic()

    def _control_dir(self) -> Path | None:
        if self._control_dir_path is not None:
            return self._control_dir_path
        control_dir = self.ssh_dir / "ctl"
        try:
            if len(str(control_dir)) > _MAX_CONTROL_DIR_LENGTH:
                control_dir = Path(tempfile.mkdtemp(prefix="swp-ssh-"))
            else:
                control_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as e:
            logger.debug("SSH connection sharing disabled (%s): %s", control_dir, e)
            return None
        if len(str(control_dir)) > _MAX_CONTROL_DIR_LENGTH:
            return None
        self._control_dir_path = control_dir
        return control_dir

    def build_ssh_args(self, remote_args: list[str]) -> list[str]:
        """Full ssh argv for running ``remote_args`` through the remote agent."""
        cfg = self.config
        options = [
            "-F",
            "/dev/null",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            f"ConnectTimeout={cfg.connect_timeout_seconds}",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            f"StrictHostKeyChecking={cfg.strict_host_key_checking}",
            "-o",
            f"UserKnownHostsFile={self.ssh_dir / 'known_hosts'}",
            "-o",
            "LogLevel=ERROR",
            "-i",
            str(self.identity_file),
            "-p",
            str(cfg.port),
            "-l",
            cfg.user,
        ]
        control_dir = self._control_dir()
        if control_dir is not None:
            options += [
                "-o",
                "ControlMaster=auto",
                "-o",
                f"ControlPath={control_dir}/ctl-%C",
                "-o",
                "ControlPersist=60s",
            ]
        return [self.ssh_binary, *options, "--", cfg.address, shlex.join(remote_args)]

    async def call(
        self,
        *remote_args: str,
        stdin_path: Path | None = None,
        timeout: float = REMOTE_COMMAND_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """
        Run one agent command and return its JSON reply.

        Raises:
            RemoteHostError: SSH failed, the reply was not JSON, or the agent returned
                ``{"ok": false}`` (``code`` is the agent's error code, or ``"ssh"``).
        """
        args = self.build_ssh_args(list(remote_args))
        total_timeout = timeout + self.config.connect_timeout_seconds
        stdin_handle = open(stdin_path, "rb") if stdin_path is not None else None
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdin=stdin_handle if stdin_handle is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), total_timeout)
            except TimeoutError:
                process.kill()
                await process.wait()
                err_msg = f"{self.name}: '{remote_args[0]}' timed out after {total_timeout:.0f}s"
                self._record_reachability(False, error=err_msg)
                raise RemoteHostError(err_msg, code="timeout") from None
            except asyncio.CancelledError:
                if process.returncode is None:
                    process.kill()
                raise
        except OSError as e:
            err_msg = f"{self.name}: cannot run ssh: {e}"
            self._record_reachability(False, error=err_msg)
            raise RemoteHostError(err_msg, code="ssh") from e
        finally:
            if stdin_handle is not None:
                stdin_handle.close()

        stdout_text = stdout.decode("utf-8", errors="replace").strip()
        stderr_text = stderr.decode("utf-8", errors="replace").strip()
        if process.returncode == SSH_TRANSPORT_ERROR:
            err_msg = (
                f"{self.name}: ssh {self.config.user}@{self.config.address} failed: "
                f"{stderr_text or 'connection error'}"
            )
            self._record_reachability(False, error=err_msg)
            raise RemoteHostError(err_msg, code="ssh")

        reply: Any = None
        last_line = stdout_text.splitlines()[-1] if stdout_text else ""
        try:
            reply = json.loads(last_line)
        except json.JSONDecodeError:
            pass
        if not isinstance(reply, dict):
            detail = stderr_text or stdout_text or f"exit {process.returncode}"
            hint = "is skywarnplus-ng-remote installed and the key authorized?"
            if "Destination address required" in detail or detail.startswith("ping:"):
                hint = (
                    "the remote shell ran ping, so this key is not restricted to the "
                    "agent (re-run skywarnplus-remote-authorize) or Tailscale SSH is "
                    "answering on port 22"
                )
            err_msg = f"{self.name}: unexpected reply to '{remote_args[0]}' ({hint}): {detail}"
            self._record_reachability(False, error=err_msg)
            raise RemoteHostError(err_msg, code="protocol")
        if not reply.get("ok"):
            raise RemoteHostError(
                f"{self.name}: {reply.get('error') or 'agent error'}",
                code=str(reply.get("code") or "agent"),
            )
        self._record_reachability(
            True,
            version=reply.get("version"),
            local_nodes=reply.get("local_nodes") if "local_nodes" in reply else reply.get("nodes"),
            asterisk_error=reply.get("asterisk_error"),
        )
        return reply

    def _record_reachability(
        self,
        reachable: bool,
        *,
        version: Any = None,
        local_nodes: Any = None,
        asterisk_error: Any = None,
        error: str | None = None,
    ) -> None:
        prev = self.last_reachability or {}
        if reachable and (
            prev.get("reachable") is False
            or (
                version is not None
                and prev.get("version") is not None
                and str(version) != prev.get("version")
            )
        ):
            # The host may have been reinstalled or lost files while unreachable.
            self.reset_asset_state()
        self.last_reachability = {
            "reachable": reachable,
            "checked_at": datetime.now(UTC).isoformat(),
            "version": str(version) if version is not None else prev.get("version"),
            "local_nodes": (
                [int(n) for n in local_nodes if str(n).isdigit()]
                if isinstance(local_nodes, list)
                else prev.get("local_nodes")
            ),
            "asterisk_error": str(asterisk_error) if asterisk_error else None,
            "error": error,
        }

    async def ping(self) -> dict[str, Any]:
        """Agent version and the node numbers its Asterisk hosts."""
        return await self.call("ping")

    async def get_local_nodes(self) -> set[int] | None:
        """
        Nodes app_rpt hosts on the remote Asterisk, cached for a minute.

        Returns ``None`` when the agent answers but Asterisk cannot list nodes, and an empty
        set when Asterisk lists no nodes.

        Raises:
            RemoteHostError: The host or agent is unreachable.
        """
        async with self._local_nodes_lock:
            cache = self._local_nodes_cache
            if cache and time.monotonic() - cache[0] < REMOTE_LOCAL_NODES_CACHE_SECONDS:
                return cache[1]
            try:
                reply = await self.call("localnodes")
            except RemoteHostError as e:
                if e.code in ("ssh", "timeout", "protocol"):
                    raise
                logger.warning("%s", e)
                return None
            raw_nodes = reply.get("nodes")
            if not isinstance(raw_nodes, list):
                logger.warning("%s: localnodes reply has no node list", self.name)
                return None
            nodes = {int(n) for n in raw_nodes if str(n).isdigit()}
            self._local_nodes_cache = (time.monotonic(), nodes)
            return nodes

    async def get_node_status(self, node_number: int) -> dict[str, Any]:
        """``rpt show <node>`` output (``returncode``, ``stdout``, ``stderr``)."""
        return await self.call("nodestatus", str(int(node_number)))

    async def upload_alert(self, audio_path: Path) -> str:
        """
        Copy an alert file to the host once per content hash.

        Returns:
            The file name to pass to :meth:`play`.
        """
        sha256 = await asyncio.to_thread(_sha256_file, audio_path)
        remote_name = remote_alert_name(audio_path, sha256)
        self._prune_upload_state()
        lock = self._upload_locks.setdefault(remote_name, asyncio.Lock())
        async with lock:
            uploaded_at = self._uploaded.get(remote_name)
            if uploaded_at is not None and (
                time.monotonic() - uploaded_at < REMOTE_UPLOAD_CACHE_SECONDS
            ):
                return remote_name
            await self.call(
                "put-alert",
                remote_name,
                stdin_path=audio_path,
                timeout=REMOTE_UPLOAD_TIMEOUT_SECONDS,
            )
            self._uploaded[remote_name] = time.monotonic()
            logger.debug("Uploaded %s to %s as %s", audio_path, self.name, remote_name)
            return remote_name

    def _prune_upload_state(self) -> None:
        now = time.monotonic()
        for name, uploaded_at in list(self._uploaded.items()):
            if now - uploaded_at >= REMOTE_UPLOAD_CACHE_SECONDS:
                del self._uploaded[name]
        for name, lock in list(self._upload_locks.items()):
            if name not in self._uploaded and not lock.locked():
                del self._upload_locks[name]

    def forget_upload(self, remote_name: str) -> None:
        """Drop the upload cache entry so the next play uploads the file again."""
        self._uploaded.pop(remote_name, None)

    async def play(self, node_number: int, remote_name: str, mode: str) -> dict[str, Any]:
        """Queue an uploaded alert with ``rpt localplay`` (or ``rpt playback`` for global)."""
        return await self.call("play", mode, str(int(node_number)), remote_name)

    async def play_file(self, audio_path: Path, node_number: int, mode: str) -> dict[str, Any]:
        """Upload ``audio_path`` if needed and play it on ``node_number``."""
        remote_name = await self.upload_alert(audio_path)
        try:
            return await self.play(node_number, remote_name, mode)
        except RemoteHostError as e:
            if e.code != "missing":
                raise
            # The agent pruned the file (or the host was reinstalled); upload again.
            self.forget_upload(remote_name)
            remote_name = await self.upload_alert(audio_path)
            return await self.play(node_number, remote_name, mode)

    async def wait_requests(
        self, wait_seconds: float = REMOTE_REQUEST_WAIT_SECONDS
    ) -> list[dict[str, Any]]:
        """
        Wait for DTMF SkyDescribe requests queued on the host (long poll).

        Returns a list of ``{"node", "index", "age_seconds", "id"}`` dicts, empty when none
        arrived within ``wait_seconds``.

        Raises:
            RemoteHostError: SSH failed, or the agent is too old to know ``wait-request``
                (``code`` ``"usage"`` and ``"unknown command"`` in the message).
        """
        seconds = max(0, int(wait_seconds))
        reply = await self.call(
            "wait-request",
            str(seconds),
            timeout=seconds + REMOTE_COMMAND_TIMEOUT_SECONDS,
        )
        requests = reply.get("requests")
        if not isinstance(requests, list):
            return []
        return [item for item in requests if isinstance(item, dict)]

    async def stop(self, node_number: int) -> dict[str, Any]:
        """``rpt stop <node>`` on the remote host."""
        return await self.call("stop", str(int(node_number)))

    async def put_asset(
        self,
        kind: Literal["tail", "tone", "id"],
        local_path: Path,
        remote_dest: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """
        Push a tail message, courtesy tone, or ID file when its content hash changed.

        Returns the agent reply, or ``{"ok": True, "cached": True}`` when unchanged.
        """
        sha256 = await asyncio.to_thread(_sha256_file, local_path)
        cache_key = (kind, remote_dest)
        lock = self._asset_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            self.asset_state_generation()
            if not force and self._pushed_assets.get(cache_key) == sha256:
                return {"ok": True, "cached": True, "kind": kind, "path": remote_dest}
            # A failed call may still have changed the remote file, so forget what we knew
            # before trying and record the new state only once the agent confirms it.
            self._pushed_assets.pop(cache_key, None)
            if kind == "tail":
                self._tail_absent.discard(remote_dest)
                self._tail_absent.discard("*")
            reply = await self.call(
                "put-asset",
                kind,
                remote_dest,
                stdin_path=local_path,
                timeout=REMOTE_UPLOAD_TIMEOUT_SECONDS,
            )
            self._pushed_assets[cache_key] = sha256
            return reply

    async def rm_tail(
        self, remote_dest: str | None = None, *, force: bool = False
    ) -> dict[str, Any]:
        """Remove remote tail message file(s), skipping SSH when already removed."""
        absent_key = remote_dest or "*"
        lock = self._asset_locks.setdefault(("tail", absent_key), asyncio.Lock())
        async with lock:
            self.asset_state_generation()
            if not force and absent_key in self._tail_absent:
                return {"ok": True, "cached": True, "removed": []}
            self._tail_absent.discard(absent_key)
            if remote_dest:
                self._pushed_assets.pop(("tail", remote_dest), None)
            else:
                for key in [k for k in self._pushed_assets if k[0] == "tail"]:
                    del self._pushed_assets[key]
            args = ["rm-tail", remote_dest] if remote_dest else ["rm-tail"]
            reply = await self.call(*args)
            self._tail_absent.add(absent_key)
            return reply
