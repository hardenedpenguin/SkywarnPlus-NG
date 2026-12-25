"""
Asterisk manager for SkywarnPlus-NG on ASL3.
"""

import asyncio
import logging
import os
import time
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.config import AsteriskConfig, NodeConfig, RemoteHostConfig
from .remote import RemoteHostClient, RemoteHostError, ensure_ssh_keypair, ssh_dir_for

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = Path("/var/lib/skywarnplus-ng/data")

# Seconds to wait for ``asterisk -rx "rpt localplay ..."`` to return.
PLAYBACK_COMMAND_TIMEOUT_SECONDS = 15.0

# Seconds to reuse the ``rpt localnodes`` list before asking Asterisk again.
LOCAL_NODES_CACHE_SECONDS = 60.0

# CLI output that means Asterisk did not queue the playback even though the exit code is 0.
_PLAYBACK_CLI_ERRORS = (
    "no such command",
    "unable to connect",
    "not found",
    "unknown node",
    "usage:",
)


def _playback_cli_error(stdout: str, stderr: str) -> str | None:
    """Return the first line of Asterisk CLI output that reports a playback error."""
    for line in f"{stdout}\n{stderr}".splitlines():
        text = line.strip()
        if text and any(marker in text.lower() for marker in _PLAYBACK_CLI_ERRORS):
            return text
    return None


class AsteriskError(Exception):
    """Asterisk manager error."""


# Asterisk's format_wav only reads 16-bit mono PCM at 8 kHz or 16 kHz. Anything else
# fails inside Asterisk ("Unable to open ... (format (slin))") while "rpt localplay"
# still exits 0, so playback would be reported as accepted with nothing on air.
ASTERISK_WAV_RATES = (8000, 16000)


def _asterisk_wav_problem(audio_path: Path) -> str | None:
    """Return why Asterisk cannot play a WAV file, or None if it looks playable."""
    if audio_path.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(audio_path), "rb") as wav:
            rate, channels, width = wav.getframerate(), wav.getnchannels(), wav.getsampwidth()
    except (wave.Error, EOFError, OSError) as e:
        # Non-PCM WAVs (e.g. WAV49/GSM) are not readable by the wave module; let Asterisk try.
        logger.debug("Could not inspect WAV header of %s: %s", audio_path, e)
        return None
    if rate not in ASTERISK_WAV_RATES or channels != 1 or width != 2:
        return (
            f"WAV is {rate} Hz, {channels} channel(s), {width * 8}-bit; Asterisk needs "
            "16-bit mono at 8000 or 16000 Hz (convert it, e.g. "
            "sox in.wav -r 8000 -c 1 -b 16 out.wav)"
        )
    return None


class AsteriskManager:
    """Manages Asterisk integration for radio repeater control."""

    def __init__(
        self,
        config: AsteriskConfig,
        hosts: dict[str, RemoteHostConfig] | None = None,
        data_dir: Path | None = None,
        *,
        validate_local: bool = True,
    ):
        """
        Initialize Asterisk manager.

        Args:
            config: Asterisk configuration
            hosts: Remote hosts that nodes may reference with ``host:``
            data_dir: Application data directory (holds the SSH key for remote hosts)
            validate_local: Whether to verify local ``/usr/sbin/asterisk`` at init time
        """
        self.config = config
        self.hosts: dict[str, RemoteHostConfig] = dict(hosts or {})
        self.data_dir = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
        self.asterisk_path = Path("/usr/sbin/asterisk")
        # Optional callback(attempted_nodes, successful_nodes) after each multi-node playback
        self.delivery_observer: Callable[[list[int], list[int]], None] | None = None
        self._local_nodes_cache: tuple[float, set[int]] | None = None
        self._local_nodes_inflight: asyncio.Future[set[int] | None] | None = None
        self._is_asterisk_user: bool | None = None
        self._remote_clients: dict[str, RemoteHostClient] = {}
        self._default_ssh_key: Path | None = None
        if validate_local:
            self._validate_asterisk()

    def set_hosts(
        self,
        hosts: dict[str, RemoteHostConfig],
        *,
        data_dir: Path | None = None,
    ) -> None:
        """Apply a reloaded ``hosts`` section; clients for changed hosts are rebuilt."""
        current_dir = getattr(self, "data_dir", DEFAULT_DATA_DIR)
        if data_dir is not None and Path(data_dir) != current_dir:
            self.data_dir = Path(data_dir)
            self._default_ssh_key = None
            self._remote_clients = {}
        elif not hasattr(self, "data_dir"):
            self.data_dir = DEFAULT_DATA_DIR
        self.hosts = dict(hosts or {})
        clients: dict[str, RemoteHostClient] = getattr(self, "_remote_clients", {})
        self._remote_clients = {
            name: client
            for name, client in clients.items()
            if self.hosts.get(name) == client.config
        }

    def _node_config(self, node_number: int) -> NodeConfig | None:
        get_node_config = getattr(self.config, "get_node_config", None)
        return get_node_config(node_number) if get_node_config is not None else None

    def _node_host(self, node_number: int) -> str | None:
        """Remote host name for a node, or ``None`` for a node on this machine."""
        node_config = self._node_config(node_number)
        return node_config.host if node_config is not None else None

    def _playback_mode_for(self, node_number: int) -> str:
        node_config = self._node_config(node_number)
        mode = node_config.playback_mode if node_config is not None else None
        mode = mode or getattr(self.config, "playback_mode", "local") or "local"
        return "global" if str(mode).lower() == "global" else "local"

    def _has_local_nodes(self) -> bool:
        nodes = self.config.get_nodes_list()
        return not nodes or any(self._node_host(node) is None for node in nodes)

    def _remote_hosts_in_use(self) -> list[str]:
        names = {self._node_host(node) for node in self.config.get_nodes_list()}
        return sorted(name for name in names if name is not None)

    def remote_hosts_in_use(self) -> list[str]:
        """Names of remote hosts that at least one configured node uses."""
        return self._remote_hosts_in_use()

    def _get_default_ssh_key(self) -> Path:
        if self._default_ssh_key is None:
            private_path, public_line = ensure_ssh_keypair(self.data_dir)
            logger.info("SSH public key for remote hosts: %s", public_line)
            self._default_ssh_key = private_path
        return self._default_ssh_key

    def _remote_client(self, host_name: str) -> RemoteHostClient:
        """
        SSH client for a configured remote host.

        Raises:
            RemoteHostError: The host is not configured or the SSH key cannot be created.
        """
        client = self._remote_clients.get(host_name)
        if client is not None:
            return client
        host_config = self.hosts.get(host_name)
        if host_config is None:
            raise RemoteHostError(f"Remote host {host_name!r} is not defined under 'hosts'")
        try:
            identity = host_config.ssh_key or self._get_default_ssh_key()
        except (OSError, ValueError) as e:
            raise RemoteHostError(
                f"Cannot create SSH key in {ssh_dir_for(self.data_dir)}: {e}"
            ) from e
        client = RemoteHostClient(
            host_name,
            host_config,
            ssh_dir_for(self.data_dir),
            identity_file=identity,
        )
        self._remote_clients[host_name] = client
        return client

    def get_remote_client(self, host_name: str) -> RemoteHostClient:
        """Public accessor for the cached SSH client of ``host_name``."""
        return self._remote_client(host_name)

    def _validate_asterisk(self) -> None:
        """Validate that Asterisk is available (only required for nodes on this machine)."""
        if not self._has_local_nodes():
            if not self.asterisk_path.exists():
                logger.info(
                    "Asterisk not found at %s; all nodes are on remote hosts (%s)",
                    self.asterisk_path,
                    ", ".join(self._remote_hosts_in_use()),
                )
            return

        if not self.asterisk_path.exists():
            raise AsteriskError(f"Asterisk not found at {self.asterisk_path}")

        if not self.asterisk_path.is_file():
            raise AsteriskError(f"Asterisk path is not a file: {self.asterisk_path}")

        if not self.asterisk_path.stat().st_mode & 0o111:  # Check if executable
            raise AsteriskError(f"Asterisk is not executable: {self.asterisk_path}")

        logger.info(f"Asterisk found at {self.asterisk_path}")

    async def _run_asterisk_command(
        self,
        command: str,
        *,
        cwd: Path | None = None,
        wait: bool = True,
        timeout: float | None = 15.0,
    ) -> tuple[int, str, str]:
        """
        Run an Asterisk CLI command.

        Args:
            command: Asterisk CLI command to run
            cwd: Working directory for the subprocess
            wait: When false, start the command and return without blocking
            timeout: Seconds to wait for the command; on timeout it is killed and
                ``(-1, "", "timed out")`` is returned

        Returns:
            Tuple of (return_code, stdout, stderr)
        """
        try:
            logger.debug(f"Running Asterisk command: {command}")

            work_dir = str(cwd) if cwd else "/var/lib/skywarnplus-ng"

            is_asterisk_user = getattr(self, "_is_asterisk_user", None)
            if is_asterisk_user is None:
                try:
                    import pwd

                    asterisk_uid = pwd.getpwnam("asterisk").pw_uid
                    is_asterisk_user = os.geteuid() == asterisk_uid
                except (ImportError, KeyError):
                    is_asterisk_user = os.getenv("USER") == "asterisk"
                self._is_asterisk_user = is_asterisk_user

            if is_asterisk_user:
                command_args = [str(self.asterisk_path), "-rx", command]
                logger.debug(f"Running command directly as asterisk user: {command_args}")
            else:
                command_args = [
                    "sudo",
                    "-n",
                    "-u",
                    "asterisk",
                    str(self.asterisk_path),
                    "-rx",
                    command,
                ]
                logger.debug(f"Running command via sudo: {command_args}")

            if not wait:
                await asyncio.create_subprocess_exec(
                    *command_args,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    cwd=work_dir,
                )
                return 0, "", ""

            process = await asyncio.create_subprocess_exec(
                *command_args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=work_dir,
            )

            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
            except TimeoutError:
                process.kill()
                await process.wait()
                logger.error("Asterisk command timed out after %ss: %s", timeout, command)
                return -1, "", "timed out"

            return_code = process.returncode if process.returncode is not None else -1
            stdout_str = stdout.decode("utf-8", errors="replace")
            stderr_str = stderr.decode("utf-8", errors="replace")

            logger.debug(f"Asterisk command result: code={return_code}")
            if stderr_str and return_code != 0:
                logger.warning(f"Asterisk stderr: {stderr_str}")

            if return_code != 0:
                logger.error(f"Asterisk command failed: {command}")
                logger.error(f"Return code: {return_code}")
                logger.error(f"Stdout: {stdout_str}")
                logger.error(f"Stderr: {stderr_str}")

            return return_code, stdout_str, stderr_str

        except Exception as e:
            logger.error(f"Failed to run Asterisk command '{command}': {e}")
            raise AsteriskError(f"Command execution failed: {e}") from e

    async def test_connection(self) -> bool:
        """
        Test the local Asterisk CLI (when nodes run here) and every remote host in use.

        Returns:
            True if every checked Asterisk is responding, False otherwise
        """
        checks = []
        if self._has_local_nodes():
            checks.append(self._test_local_connection())
        checks.extend(self.test_remote_host(name) for name in self._remote_hosts_in_use())
        results = await asyncio.gather(*checks)
        return all(results)

    async def probe_remote_host(self, host_name: str) -> dict[str, Any]:
        """
        Ping ``host_name`` and verify its Asterisk hosts the nodes configured for it.

        Returns a structured dictionary suitable for CLI and API diagnostics.
        """
        host_cfg = self.hosts.get(host_name)
        configured_nodes = [
            node for node in self.config.get_nodes_list() if self._node_host(node) == host_name
        ]
        base: dict[str, Any] = {
            "host": host_name,
            "address": host_cfg.address if host_cfg is not None else None,
            "port": host_cfg.port if host_cfg is not None else None,
            "user": host_cfg.user if host_cfg is not None else None,
            "configured_nodes": configured_nodes,
            "ok": False,
            "reachable": False,
            "version": None,
            "local_nodes": None,
            "missing_nodes": [],
            "asterisk_error": None,
            "error": None,
        }
        try:
            client = self._remote_client(host_name)
            reply = await client.ping()
        except RemoteHostError as e:
            base["error"] = str(e)
            return base

        base["reachable"] = True
        base["version"] = reply.get("version")
        raw_nodes = reply.get("local_nodes")
        local_nodes = (
            sorted({int(n) for n in raw_nodes if str(n).isdigit()})
            if isinstance(raw_nodes, list)
            else None
        )
        base["local_nodes"] = local_nodes
        if reply.get("asterisk_error"):
            base["asterisk_error"] = str(reply["asterisk_error"])
            base["error"] = base["asterisk_error"]
            return base
        if local_nodes is not None:
            missing = [n for n in configured_nodes if n not in local_nodes]
            base["missing_nodes"] = missing
            if missing:
                base["error"] = (
                    f"Node(s) {missing} are not hosted on {host_name} (rpt localnodes: {local_nodes})"
                )
                return base
        base["ok"] = True
        return base

    async def test_remote_host(self, host_name: str) -> bool:
        """Ping a remote host's agent and check that its Asterisk answers."""
        probe = await self.probe_remote_host(host_name)
        if not probe["reachable"]:
            logger.warning("Remote host connection test failed: %s", probe["error"])
            return False
        if probe["asterisk_error"]:
            logger.warning(
                "Remote host %s: agent %s reachable but Asterisk is not: %s",
                host_name,
                probe["version"],
                probe["asterisk_error"],
            )
            return False
        if probe["missing_nodes"]:
            logger.warning("Remote host %s: %s", host_name, probe["error"])
            return False
        logger.info(
            "Remote host %s connection test successful (agent %s, nodes %s)",
            host_name,
            probe["version"],
            probe["local_nodes"],
        )
        return True

    async def _test_local_connection(self) -> bool:
        try:
            return_code, stdout, stderr = await self._run_asterisk_command("core show version")

            if return_code == 0 and "Asterisk" in stdout:
                logger.info("Asterisk CLI connection test successful")
                return True
            else:
                logger.warning(f"Asterisk CLI connection test failed: {stdout}")
                return False

        except Exception as e:
            logger.error(f"Asterisk CLI connection test error: {e}")
            return False

    async def get_node_status(self, node_number: int) -> dict[str, Any]:
        """
        Get status of a specific node.

        Args:
            node_number: Node number to check

        Returns:
            Dictionary with node status information
        """
        host_name = self._node_host(node_number)
        try:
            if host_name is None:
                return_code, stdout, stderr = await self._run_asterisk_command(
                    f"rpt show {node_number}"
                )
            else:
                reply = await self._remote_client(host_name).get_node_status(node_number)
                return_code = int(reply.get("returncode", -1))
                stdout = str(reply.get("stdout") or "")
                stderr = str(reply.get("stderr") or "")

            status: dict[str, Any] = {
                "node": node_number,
                "online": False,
                "connected": False,
                "error": None,
                "raw_output": stdout,
            }
            if host_name is not None:
                status["host"] = host_name

            if return_code == 0:
                # Parse node status from output
                if "Node is online" in stdout or "Node is connected" in stdout:
                    status["online"] = True
                if "Node is connected" in stdout:
                    status["connected"] = True
            else:
                status["error"] = stderr or "Unknown error"

            logger.debug(f"Node {node_number} status: {status}")
            return status

        except Exception as e:
            logger.error(f"Failed to get status for node {node_number}: {e}")
            status = {
                "node": node_number,
                "online": False,
                "connected": False,
                "error": str(e),
                "raw_output": "",
            }
            if host_name is not None:
                status["host"] = host_name
            return status

    async def get_all_nodes_status(self) -> list[dict[str, Any]]:
        """
        Get status of all configured nodes.

        Returns:
            List of node status dictionaries
        """
        if not self.config.nodes:
            logger.warning("No nodes configured")
            return []

        tasks = [self.get_node_status(node) for node in self.config.get_nodes_list()]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        node_statuses = []
        for result in results:
            if isinstance(result, BaseException):
                logger.error(f"Error getting node status: {result}")
                continue
            node_statuses.append(result)

        return node_statuses

    async def get_local_nodes(self) -> set[int] | None:
        """
        Node numbers app_rpt hosts on this Asterisk (``rpt localnodes``), cached briefly.

        Returns:
            The node set, or ``None`` when it cannot be determined (callers then skip
            the check rather than block playback).
        """
        now = time.monotonic()
        cache = self._local_nodes_cache
        if cache and now - cache[0] < LOCAL_NODES_CACHE_SECONDS:
            return cache[1]

        inflight: asyncio.Future[set[int] | None] | None = getattr(
            self, "_local_nodes_inflight", None
        )
        if inflight is not None and not inflight.done():
            return await asyncio.shield(inflight)

        loop = asyncio.get_running_loop()
        inflight = loop.create_future()
        self._local_nodes_inflight = inflight
        try:
            result: set[int] | None = None
            try:
                return_code, stdout, _ = await self._run_asterisk_command(
                    "rpt localnodes", timeout=PLAYBACK_COMMAND_TIMEOUT_SECONDS
                )
            except AsteriskError:
                return_code, stdout = 1, ""

            if return_code == 0:
                nodes = {
                    int(line.strip()) for line in stdout.splitlines() if line.strip().isdigit()
                }
                if nodes:
                    self._local_nodes_cache = (time.monotonic(), nodes)
                    result = nodes

            if not inflight.done():
                inflight.set_result(result)
            return result
        finally:
            if not inflight.done():
                inflight.set_result(None)
            if getattr(self, "_local_nodes_inflight", None) is inflight:
                self._local_nodes_inflight = None

    async def play_audio_on_node(self, node_number: int, audio_path: Path) -> bool:
        """
        Play audio file on a specific node.

        Args:
            node_number: Node number to play audio on
            audio_path: Path to audio file (can be anywhere, including /tmp)

        Returns:
            True if Asterisk accepted the playback command, False otherwise
        """
        if not audio_path.exists():
            logger.error(f"Audio file does not exist: {audio_path}")
            return False

        # Verify file is not empty
        if audio_path.stat().st_size == 0:
            logger.error(f"Audio file is empty: {audio_path}")
            return False

        wav_problem = _asterisk_wav_problem(audio_path)
        if wav_problem:
            logger.error("Asterisk cannot play %s: %s", audio_path, wav_problem)
            return False

        host_name = self._node_host(node_number)
        if host_name is not None:
            return await self._play_on_remote_node(host_name, node_number, audio_path)

        # app_rpt silently ignores "rpt localplay" for a node it does not host (exit 0, no
        # output), so check the node exists before reporting playback as started.
        local_nodes = await self.get_local_nodes()
        if local_nodes is not None and int(node_number) not in local_nodes:
            logger.error(
                "Node %s is not hosted by this Asterisk (rpt localnodes: %s); not playing",
                node_number,
                sorted(local_nodes),
            )
            return False

        # Log file extension for debugging
        file_ext = audio_path.suffix.lower()
        if file_ext not in [".ulaw", ".ul", ".wav", ".gsm"]:
            logger.warning(
                f"Audio file has unexpected extension {file_ext}, may cause playback issues"
            )

        try:
            # Use full path for playback (Asterisk can play from /tmp or anywhere)
            # Remove file extension for rpt playback command (Asterisk doesn't need it)
            playback_path = str(audio_path.resolve())  # Use resolve() to get absolute path

            # Remove extension - Asterisk auto-detects format from the file
            if playback_path.endswith((".wav", ".mp3", ".gsm", ".ulaw", ".ul")):
                playback_path = playback_path.rsplit(".", 1)[0]

            # Log what we're doing
            file_extension = audio_path.suffix.lower() if audio_path.suffix else None
            logger.debug(
                f"Audio file extension: {file_extension}, playback path (no ext): {playback_path}"
            )

            # Build the rpt playback command
            # Format: rpt localplay <node> <filename> for local playback
            # Format: rpt playback <node> <filename> for global playback
            playback_mode = self._playback_mode_for(node_number)
            if playback_mode == "global":
                command = f"rpt playback {node_number} {playback_path}"
            else:
                command = f"rpt localplay {node_number} {playback_path}"

            # Verify readability from the service user when already running as asterisk
            try:
                actual_file_path = str(audio_path.resolve())
                if os.geteuid() == 0 or os.getenv("USER") == "asterisk":
                    if not os.access(actual_file_path, os.R_OK):
                        logger.warning(
                            "Asterisk user may not be able to read file: %s",
                            actual_file_path,
                        )
            except Exception as e:
                logger.debug(f"Could not verify file accessibility: {e}")

            logger.debug(
                "Playing audio on node %s (mode: %s): %s",
                node_number,
                playback_mode,
                playback_path,
            )

            playback_cwd = (
                audio_path.parent if audio_path.parent.exists() else Path("/var/lib/skywarnplus-ng")
            )
            # Wait for the CLI call so a sudo failure, an unreachable Asterisk, or an
            # unknown node is reported as a failure instead of "playing" (the command
            # only queues playback, so this returns quickly).
            return_code, stdout, stderr = await self._run_asterisk_command(
                command,
                cwd=playback_cwd,
                timeout=PLAYBACK_COMMAND_TIMEOUT_SECONDS,
            )
            cli_error = _playback_cli_error(stdout, stderr) if return_code == 0 else None
            if cli_error:
                logger.error("Asterisk rejected playback on node %s: %s", node_number, cli_error)
                return False

            if return_code == 0:
                logger.info(f"Started audio playback on node {node_number}: {playback_path}")
                return True
            else:
                logger.error(f"Failed to play audio on node {node_number}")
                logger.error(f"Return code: {return_code}")
                logger.error(f"Stdout: {stdout}")
                logger.error(f"Stderr: {stderr}")
                return False

        except Exception as e:
            logger.error(f"Error playing audio on node {node_number}: {e}", exc_info=True)
            return False

    async def _play_on_remote_node(
        self, host_name: str, node_number: int, audio_path: Path
    ) -> bool:
        """Upload an alert to a remote host (once per file) and queue it on the node."""
        mode = self._playback_mode_for(node_number)
        try:
            client = self._remote_client(host_name)
            remote_nodes = await client.get_local_nodes()
            if remote_nodes is not None and int(node_number) not in remote_nodes:
                logger.error(
                    "Node %s is not hosted by %s (rpt localnodes: %s); not playing",
                    node_number,
                    host_name,
                    sorted(remote_nodes),
                )
                return False
            reply = await client.play_file(audio_path, node_number, mode)
        except RemoteHostError as e:
            logger.error("Playback on node %s via %s failed: %s", node_number, host_name, e)
            return False
        except Exception as e:
            logger.error(
                "Error playing audio on node %s via %s: %s",
                node_number,
                host_name,
                e,
                exc_info=True,
            )
            return False

        cli_error = _playback_cli_error(
            str(reply.get("stdout") or ""), str(reply.get("stderr") or "")
        )
        if cli_error:
            logger.error(
                "Asterisk on %s rejected playback on node %s: %s",
                host_name,
                node_number,
                cli_error,
            )
            return False
        logger.info(
            "Started audio playback on node %s via %s (mode: %s): %s",
            node_number,
            host_name,
            mode,
            audio_path.name,
        )
        return True

    async def play_audio_on_all_nodes(self, audio_path: Path) -> list[int]:
        """
        Play audio file on all configured nodes.

        Args:
            audio_path: Path to audio file

        Returns:
            List of node numbers where playback started successfully
        """
        # Get all node numbers (handles both int and NodeConfig formats)
        all_nodes = self.config.get_nodes_list()
        return await self.play_audio_on_nodes(audio_path, all_nodes)

    async def play_audio_on_nodes(self, audio_path: Path, node_numbers: list[int]) -> list[int]:
        """
        Play audio file on specific nodes.

        Args:
            audio_path: Path to audio file
            node_numbers: List of node numbers to play audio on

        Returns:
            List of node numbers where playback started successfully
        """
        if not node_numbers:
            logger.warning("No nodes specified for audio playback")
            return []

        logger.info(f"Playing audio on {len(node_numbers)} nodes: {audio_path}")

        # Play audio on specified nodes concurrently
        tasks = [self.play_audio_on_node(node, audio_path) for node in node_numbers]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        successful_nodes = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"Error playing audio on node {node_numbers[i]}: {result}")
            elif result:
                successful_nodes.append(node_numbers[i])

        logger.info(f"Audio playback started on {len(successful_nodes)}/{len(node_numbers)} nodes")
        if self.delivery_observer:
            try:
                self.delivery_observer(list(node_numbers), list(successful_nodes))
            except Exception as e:
                logger.warning("Playback delivery observer failed: %s", e)
        return successful_nodes

    async def stop_audio_on_node(self, node_number: int) -> bool:
        """
        Stop audio playback on a specific node.

        Args:
            node_number: Node number to stop audio on

        Returns:
            True if stop command was sent successfully, False otherwise
        """
        host_name = self._node_host(node_number)
        if host_name is not None:
            try:
                await self._remote_client(host_name).stop(node_number)
            except RemoteHostError as e:
                logger.warning("Failed to stop audio on node %s: %s", node_number, e)
                return False
            logger.info("Stopped audio playback on node %s via %s", node_number, host_name)
            return True

        try:
            # Use rpt stop command
            command = f"rpt stop {node_number}"
            return_code, stdout, stderr = await self._run_asterisk_command(command)

            if return_code == 0:
                logger.info(f"Stopped audio playback on node {node_number}")
                return True
            else:
                logger.warning(f"Failed to stop audio on node {node_number}: {stderr}")
                return False

        except Exception as e:
            logger.error(f"Error stopping audio on node {node_number}: {e}")
            return False

    async def stop_audio_on_all_nodes(self) -> list[int]:
        """
        Stop audio playback on all configured nodes.

        Returns:
            List of node numbers where stop command was sent successfully
        """
        if not self.config.get_nodes_list():
            return []

        node_numbers = self.config.get_nodes_list()
        logger.info(f"Stopping audio on {len(node_numbers)} nodes")

        tasks = [self.stop_audio_on_node(node) for node in node_numbers]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        successful_nodes = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"Error stopping audio on node {node_numbers[i]}: {result}")
            elif result:
                successful_nodes.append(node_numbers[i])

        logger.info(f"Audio stopped on {len(successful_nodes)}/{len(node_numbers)} nodes")
        return successful_nodes

    async def key_node(self, node_number: int) -> bool:
        """
        Key (transmit) a specific node.

        Args:
            node_number: Node number to key

        Returns:
            True if key command was sent successfully, False otherwise
        """
        if self._node_host(node_number) is not None:
            logger.warning("Keying is not supported for remote node %s", node_number)
            return False
        try:
            command = f"rpt key {node_number}"
            return_code, stdout, stderr = await self._run_asterisk_command(command)

            if return_code == 0:
                logger.info(f"Keyed node {node_number}")
                return True
            else:
                logger.warning(f"Failed to key node {node_number}: {stderr}")
                return False

        except Exception as e:
            logger.error(f"Error keying node {node_number}: {e}")
            return False

    async def unkey_node(self, node_number: int) -> bool:
        """
        Unkey (stop transmitting) a specific node.

        Args:
            node_number: Node number to unkey

        Returns:
            True if unkey command was sent successfully, False otherwise
        """
        if self._node_host(node_number) is not None:
            logger.warning("Unkeying is not supported for remote node %s", node_number)
            return False
        try:
            command = f"rpt unkey {node_number}"
            return_code, stdout, stderr = await self._run_asterisk_command(command)

            if return_code == 0:
                logger.info(f"Unkeyed node {node_number}")
                return True
            else:
                logger.warning(f"Failed to unkey node {node_number}: {stderr}")
                return False

        except Exception as e:
            logger.error(f"Error unkeying node {node_number}: {e}")
            return False

    def get_hosts_status(self) -> dict[str, dict[str, Any]]:
        """Summary of configured remote hosts and their last known reachability."""
        hosts: dict[str, Any] = getattr(self, "hosts", {}) or {}
        clients: dict[str, RemoteHostClient] = getattr(self, "_remote_clients", {}) or {}
        all_nodes = self.config.get_nodes_list()
        out: dict[str, dict[str, Any]] = {}
        for name, cfg in hosts.items():
            host_nodes = [n for n in all_nodes if self._node_host(n) == name]
            client = clients.get(name)
            reach = client.last_reachability if client is not None else None
            out[name] = {
                "name": name,
                "address": cfg.address,
                "port": cfg.port,
                "user": cfg.user,
                "gpsd_enabled": bool(cfg.gpsd and cfg.gpsd.enabled),
                "nodes": host_nodes,
                "reachable": reach.get("reachable") if reach else None,
                "checked_at": reach.get("checked_at") if reach else None,
                "version": reach.get("version") if reach else None,
                "local_nodes": reach.get("local_nodes") if reach else None,
                "asterisk_error": reach.get("asterisk_error") if reach else None,
                "error": (reach.get("error") or reach.get("asterisk_error")) if reach else None,
            }
        return out

    def get_status(self) -> dict[str, Any]:
        """
        Get Asterisk manager status.

        Returns:
            Status dictionary
        """
        return {
            "enabled": self.config.enabled,
            "nodes": self.config.nodes,
            "audio_delay": self.config.audio_delay,
            "asterisk_path": str(self.asterisk_path),
            "asterisk_exists": self.asterisk_path.exists(),
            "remote_hosts": self._remote_hosts_in_use(),
            "hosts": self.get_hosts_status(),
        }
