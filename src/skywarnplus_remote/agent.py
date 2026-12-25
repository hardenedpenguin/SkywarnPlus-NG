"""
Forced-command SSH agent for the ``skywarn`` user on a remote ASL3 node.

``sshd`` runs this for the central skywarnplus-ng key (``command=...,restrict`` in
authorized_keys). The requested command comes from ``SSH_ORIGINAL_COMMAND`` and is split
with :func:`shlex.split`; nothing is passed to a shell. Every reply is one JSON line:
``{"ok": true, ...}`` or ``{"ok": false, "error": "...", "code": "..."}`` (exit status 1).

Commands::

    ping                         agent version and nodes hosted by this Asterisk
    localnodes                   rpt localnodes
    nodestatus <node>            rpt show <node>
    put-alert <name>             store stdin as an alert file (WAV/ulaw/gsm)
    play <local|global> <node> <name>
                                 rpt localplay (or rpt playback) of a stored alert
    stop <node>                  rpt stop <node>
    put-asset <tail|tone|id> <dest>
                                 write stdin into the permitted asset directory
    rm-tail [dest]               remove tail message file(s) from permitted tail_dir
    wait-request [seconds]       wait for DTMF SkyDescribe requests queued by describe-request
                                 and return (and delete) them: {"requests": [...]}
"""

import configparser
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from . import __version__, describe_queue, safefs
from .paths import (
    AGENT_CONF_PATH,
    ALERT_NAME_RE,
    ALERTS_DIR,
    ASSET_KINDS,
    ASTERISK_CTL_PATH,
    ASTERISK_USER,
    DEFAULT_ID_DIR,
    DEFAULT_TAIL_DIR,
    DEFAULT_TONE_DIR,
    NODE_RE,
    PLAYBACK_MODES,
    REQUESTS_DIR,
)

DEFAULT_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
DEFAULT_RETENTION_SECONDS = 2 * 3600
CTL_TIMEOUT_SECONDS = 20
DEFAULT_WAIT_SECONDS = 25
MAX_WAIT_SECONDS = 55
WAIT_POLL_SECONDS = 0.5
WAV_RATES = (8000, 16000)
GSM_FRAME_BYTES = 33


class AgentError(Exception):
    """A request the agent refuses or cannot complete."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


@dataclass
class CtlResult:
    returncode: int
    stdout: str
    stderr: str


CtlRunner = Callable[[Sequence[str]], CtlResult]


def run_asterisk_ctl(args: Sequence[str]) -> CtlResult:
    """Run the privileged wrapper as the asterisk user."""
    command = ["sudo", "-n", "-u", ASTERISK_USER, ASTERISK_CTL_PATH, *args]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=CTL_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return CtlResult(-1, "", f"timed out: {' '.join(args)}")
    except OSError as e:
        return CtlResult(-1, "", f"cannot run sudo: {e}")
    return CtlResult(result.returncode, result.stdout, result.stderr)


@dataclass
class AgentSettings:
    alerts_dir: Path = field(default_factory=lambda: Path(ALERTS_DIR))
    tail_dir: Path = field(default_factory=lambda: Path(DEFAULT_TAIL_DIR))
    tone_dir: Path = field(default_factory=lambda: Path(DEFAULT_TONE_DIR))
    id_dir: Path = field(default_factory=lambda: Path(DEFAULT_ID_DIR))
    requests_dir: Path = field(default_factory=lambda: Path(REQUESTS_DIR))
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    retention_seconds: int = DEFAULT_RETENTION_SECONDS

    def asset_dir(self, kind: str) -> Path:
        if kind == "tail":
            return self.tail_dir
        if kind == "tone":
            return self.tone_dir
        if kind == "id":
            return self.id_dir
        raise AgentError(f"invalid asset kind: {kind!r}", "usage")


def load_settings(conf_path: str = AGENT_CONF_PATH) -> AgentSettings:
    """Read optional limits and permitted directories from agent.conf."""
    settings = AgentSettings()
    parser = configparser.ConfigParser()
    try:
        parser.read(conf_path)
    except configparser.Error:
        return settings
    section = parser["agent"] if parser.has_section("agent") else None
    if section is None:
        return settings
    try:
        mib = section.getint("max_upload_mib", fallback=0)
        if 1 <= mib <= 100:
            settings.max_upload_bytes = mib * 1024 * 1024
        minutes = section.getint("alert_retention_minutes", fallback=0)
        if 5 <= minutes <= 7 * 24 * 60:
            settings.retention_seconds = minutes * 60
    except ValueError:
        pass
    for attr in ("tail_dir", "tone_dir", "id_dir"):
        raw = section.get(attr, "").strip()
        if raw.startswith("/") and ".." not in Path(raw).parts:
            setattr(settings, attr, Path(raw))
    return settings


def _node(value: str) -> str:
    if not NODE_RE.match(value):
        raise AgentError(f"invalid node number: {value!r}", "usage")
    return value


def _alert_name(value: str) -> str:
    if not ALERT_NAME_RE.match(value):
        raise AgentError(f"invalid alert file name: {value!r}", "usage")
    return value


def validate_audio(path: Path, extension: str) -> None:
    """Reject files Asterisk could not play (it reports success and plays nothing)."""
    size = path.stat().st_size
    if size == 0:
        raise AgentError("uploaded file is empty", "invalid-audio")
    if extension == "wav":
        try:
            with wave.open(str(path), "rb") as wav:
                rate, channels, width = (
                    wav.getframerate(),
                    wav.getnchannels(),
                    wav.getsampwidth(),
                )
        except (wave.Error, EOFError) as e:
            raise AgentError(f"not a PCM WAV file: {e}", "invalid-audio") from e
        if rate not in WAV_RATES or channels != 1 or width != 2:
            raise AgentError(
                f"WAV is {rate} Hz, {channels} channel(s), {width * 8}-bit; Asterisk needs "
                "16-bit mono at 8000 or 16000 Hz",
                "invalid-audio",
            )
    elif extension == "gsm" and size % GSM_FRAME_BYTES:
        raise AgentError("GSM file size is not a whole number of frames", "invalid-audio")


class Agent:
    def __init__(
        self,
        settings: AgentSettings | None = None,
        ctl: CtlRunner = run_asterisk_ctl,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings or AgentSettings()
        self.ctl = ctl
        self._sleep = sleep
        self._clock = clock

    def handle(self, command_line: str, stdin: BinaryIO) -> dict[str, Any]:
        try:
            args = shlex.split(command_line)
        except ValueError as e:
            raise AgentError(f"cannot parse command: {e}", "usage") from e
        if not args:
            raise AgentError("no command given (this key only runs the agent)", "usage")
        verb, rest = args[0], args[1:]
        handlers: dict[str, Callable[[list[str], BinaryIO], dict[str, Any]]] = {
            "ping": self.ping,
            "localnodes": self.localnodes,
            "nodestatus": self.nodestatus,
            "put-alert": self.put_alert,
            "play": self.play,
            "stop": self.stop,
            "put-asset": self.put_asset,
            "rm-tail": self.rm_tail,
            "wait-request": self.wait_request,
        }
        handler = handlers.get(verb)
        if handler is None:
            raise AgentError(f"unknown command: {verb!r}", "usage")
        return handler(rest, stdin)

    @staticmethod
    def _expect(rest: list[str], count: int, usage: str) -> None:
        if len(rest) != count:
            raise AgentError(f"usage: {usage}", "usage")

    def _ctl(self, *args: str) -> dict[str, Any]:
        result = self.ctl(args)
        reply = {
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
            raise AgentError(f"asterisk {args[0]} failed: {detail}", "asterisk")
        return reply

    def _local_nodes(self) -> list[int]:
        reply = self._ctl("localnodes")
        return sorted(
            int(line.strip()) for line in reply["stdout"].splitlines() if line.strip().isdigit()
        )

    def ping(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        self._expect(rest, 0, "ping")
        reply: dict[str, Any] = {"version": __version__}
        try:
            reply["local_nodes"] = self._local_nodes()
        except AgentError as e:
            reply["local_nodes"] = None
            reply["asterisk_error"] = str(e)
        return reply

    def localnodes(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        self._expect(rest, 0, "localnodes")
        return {"nodes": self._local_nodes()}

    def nodestatus(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        self._expect(rest, 1, "nodestatus <node>")
        return self._ctl("show", _node(rest[0]))

    def stop(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        self._expect(rest, 1, "stop <node>")
        return self._ctl("stop", _node(rest[0]))

    def play(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        self._expect(rest, 3, "play <local|global> <node> <name>")
        mode, node, name = rest
        if mode not in PLAYBACK_MODES:
            raise AgentError(f"invalid playback mode: {mode!r}", "usage")
        _node(node)
        path = self._alert_path(_alert_name(name))
        if not path.is_file():
            raise AgentError(f"alert file not found: {name}", "missing")
        stem = str(path.with_suffix(""))
        return self._ctl("play", mode, node, stem)

    def _alert_path(self, name: str) -> Path:
        alerts_dir = self.settings.alerts_dir.resolve()
        path = (alerts_dir / name).resolve()
        if not path.is_relative_to(alerts_dir) or path.parent != alerts_dir:
            raise AgentError(f"alert path escapes {alerts_dir}: {name!r}", "usage")
        return path

    def _resolve_asset_target(self, kind: str, dest: str) -> tuple[Path, str]:
        if kind not in ASSET_KINDS:
            raise AgentError(f"invalid asset kind: {kind!r} (expected tail, tone, or id)", "usage")
        if not dest or ".." in Path(dest).parts:
            raise AgentError(f"invalid asset destination: {dest!r}", "usage")

        allowed_dir = self.settings.asset_dir(kind)
        if allowed_dir.is_symlink():
            raise AgentError(f"refusing to use symlinked {kind}_dir: {allowed_dir}", "forbidden")
        if "/" in dest:
            if not dest.startswith("/"):
                raise AgentError(
                    f"asset destination must be a filename or absolute path: {dest!r}", "usage"
                )
            parent_raw = os.path.dirname(dest)
            filename = os.path.basename(dest)
            _alert_name(filename)
            if Path(parent_raw).is_symlink():
                raise AgentError(f"refusing to touch symlink directory: {parent_raw}", "forbidden")
            allowed_resolved = allowed_dir.resolve()
            parent_resolved = Path(parent_raw).resolve()
            if parent_resolved != allowed_resolved:
                raise AgentError(
                    f"destination {dest!r} is outside permitted {kind}_dir {str(allowed_dir)!r}",
                    "forbidden",
                )
        else:
            filename = _alert_name(dest)
            allowed_resolved = allowed_dir.resolve()

        candidate = allowed_resolved / filename
        if candidate.is_symlink():
            raise AgentError(f"refusing to touch symlink: {candidate}", "forbidden")
        return allowed_resolved, filename

    def _read_bounded_stdin_to_temp(
        self, stdin: BinaryIO, target_dir: Path, prefix: str, extension: str
    ) -> tuple[Path, int]:
        limit = self.settings.max_upload_bytes
        fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=prefix)
        tmp_path = Path(tmp_name)
        try:
            size = 0
            with os.fdopen(fd, "wb") as out:
                while chunk := stdin.read(65536):
                    size += len(chunk)
                    if size > limit:
                        raise AgentError(f"upload exceeds {limit} bytes", "too-large")
                    out.write(chunk)
            validate_audio(tmp_path, extension)
            os.chmod(tmp_path, 0o644)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return tmp_path, size

    def put_alert(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        self._expect(rest, 1, "put-alert <name>")
        name = _alert_name(rest[0])
        target = self._alert_path(name)
        ext = name.rsplit(".", 1)[1].lower()
        tmp_path, size = self._read_bounded_stdin_to_temp(stdin, target.parent, ".upload-", ext)
        try:
            os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        self.prune_alerts()
        return {"name": name, "bytes": size}

    def put_asset(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        self._expect(rest, 2, "put-asset <tail|tone|id> <dest>")
        kind, dest = rest
        allowed_dir, filename = self._resolve_asset_target(kind, dest)
        ext = filename.rsplit(".", 1)[1].lower()
        staged_path, size = self._read_bounded_stdin_to_temp(
            stdin, self.settings.alerts_dir, ".asset-", ext
        )
        try:
            target = allowed_dir / filename
            try:
                allowed_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
                fd, dest_tmp_name = tempfile.mkstemp(dir=allowed_dir, prefix=".tmp-")
                os.close(fd)
                dest_tmp = Path(dest_tmp_name)
                try:
                    shutil.copyfile(staged_path, dest_tmp)
                    os.chmod(dest_tmp, 0o644)
                    os.replace(dest_tmp, target)
                except BaseException:
                    dest_tmp.unlink(missing_ok=True)
                    raise
            except PermissionError:
                self._ctl("install-asset", kind, str(staged_path), filename)
        finally:
            staged_path.unlink(missing_ok=True)
        return {"kind": kind, "name": filename, "path": str(allowed_dir / filename), "bytes": size}

    def rm_tail(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        if len(rest) > 1:
            raise AgentError("usage: rm-tail [dest]", "usage")
        if rest:
            tail_dir, filename = self._resolve_asset_target("tail", rest[0])
            target = tail_dir / filename
            if not target.exists():
                return {"removed": []}
            try:
                target.unlink()
                return {"removed": [filename]}
            except PermissionError:
                reply = self._ctl("rm-tail", filename)
                removed = [line for line in reply["stdout"].splitlines() if line.strip()]
                return {"removed": removed}

        try:
            return {"removed": self._remove_all_tail()}
        except PermissionError:
            reply = self._ctl("rm-tail")
            removed = [line for line in reply["stdout"].splitlines() if line.strip()]
            return {"removed": removed}

    def wait_request(self, rest: list[str], stdin: BinaryIO) -> dict[str, Any]:
        """Return DTMF requests queued by ``describe-request``, waiting up to ``seconds``."""
        if len(rest) > 1:
            raise AgentError("usage: wait-request [seconds]", "usage")
        wait = DEFAULT_WAIT_SECONDS
        if rest:
            if not rest[0].isascii() or not rest[0].isdigit() or int(rest[0]) > MAX_WAIT_SECONDS:
                raise AgentError(f"usage: wait-request [seconds 0-{MAX_WAIT_SECONDS}]", "usage")
            wait = int(rest[0])
        deadline = self._clock() + wait
        while True:
            requests = describe_queue.take_requests(self.settings.requests_dir)
            if requests or self._clock() >= deadline:
                return {"requests": requests}
            self._sleep(min(WAIT_POLL_SECONDS, max(0.0, deadline - self._clock())))

    def _remove_all_tail(self) -> list[str]:
        tail_dir = self.settings.tail_dir
        try:
            dir_fd = safefs.open_dir(tail_dir)
        except FileNotFoundError:
            return []
        except OSError as e:
            if safefs.is_refused_link(e):
                raise AgentError(
                    f"refusing to use symlinked tail_dir: {tail_dir}", "forbidden"
                ) from e
            raise
        try:
            removed = []
            with os.scandir(dir_fd) as entries:
                names = [
                    entry.name
                    for entry in entries
                    if entry.is_file(follow_symlinks=False) and ALERT_NAME_RE.match(entry.name)
                ]
            for name in names:
                os.unlink(name, dir_fd=dir_fd)
                removed.append(name)
            return sorted(removed)
        finally:
            os.close(dir_fd)

    def prune_alerts(self) -> int:
        """Delete stored alerts (and abandoned uploads) older than the retention period."""
        cutoff = time.time() - self.settings.retention_seconds
        removed = 0
        try:
            entries = list(os.scandir(self.settings.alerts_dir))
        except OSError:
            return 0
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < cutoff:
                    os.unlink(entry.path)
                    removed += 1
            except OSError:
                continue
        return removed


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    agent: Agent | None = None,
) -> int:
    env = os.environ if environ is None else environ
    out = sys.stdout if stdout is None else stdout
    in_stream = sys.stdin.buffer if stdin is None else stdin
    command_line = env.get("SSH_ORIGINAL_COMMAND")
    if command_line is None:
        args = list(sys.argv[1:] if argv is None else argv)
        command_line = shlex.join(args)
    try:
        reply = (agent or Agent(load_settings())).handle(command_line, in_stream)
        out.write(json.dumps({"ok": True, **reply}) + "\n")
        return 0
    except AgentError as e:
        out.write(json.dumps({"ok": False, "error": str(e), "code": e.code}) + "\n")
        return 1
    except Exception as e:
        out.write(json.dumps({"ok": False, "error": f"internal error: {e}", "code": "internal"}))
        out.write("\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
