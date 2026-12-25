"""Central side of remote ASL3 nodes: config, SSH key, client, and AsteriskManager routing."""

import json
import os
import stat
import sys
import time
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from skywarnplus_ng.asterisk import remote
from skywarnplus_ng.asterisk.manager import AsteriskError, AsteriskManager
from skywarnplus_ng.asterisk.remote import (
    RemoteHostClient,
    RemoteHostError,
    ensure_ssh_keypair,
)
from skywarnplus_ng.core.config import AppConfig, AsteriskConfig, RemoteHostConfig

SRC_DIR = Path(__file__).resolve().parents[1] / "src"

# Stands in for /usr/bin/ssh: runs the real agent in-process with a fake asterisk-ctl.
# Address "offline" behaves like an unreachable host (ssh exit 255).
FAKE_SSH = """\
import io, json, os, sys
from pathlib import Path
sys.path.insert(0, {src!r})
from skywarnplus_remote.agent import Agent, AgentSettings, CtlResult, main

args = sys.argv[1:]
address, command = args[args.index("--") + 1], args[args.index("--") + 2]
log = Path(os.environ["FAKE_SSH_LOG"])
with log.open("a") as handle:
    handle.write(json.dumps({{"address": address, "command": command}}) + "\\n")
if address == "offline":
    sys.stderr.write("ssh: connect to host offline port 22: Connection refused\\n")
    sys.exit(255)

def ctl(ctl_args):
    if ctl_args[0] == "localnodes":
        return CtlResult(0, os.environ.get("FAKE_NODES", "546054\\n546055\\n"), "")
    if ctl_args[0] == "show":
        return CtlResult(0, "Node is online\\n", "")
    return CtlResult(0, "", "")

agent = Agent(AgentSettings(alerts_dir=Path(os.environ["FAKE_ALERTS_DIR"])), ctl=ctl)
sys.exit(main(environ={{"SSH_ORIGINAL_COMMAND": command}}, agent=agent))
"""


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    script = tmp_path / "fake-ssh"
    script.write_text(f"#!{sys.executable}\n" + FAKE_SSH.format(src=str(SRC_DIR)))
    script.chmod(0o755)
    alerts = tmp_path / "remote-alerts"
    alerts.mkdir()
    log = tmp_path / "ssh.log"
    log.touch()
    monkeypatch.setattr(remote, "SSH_BINARY", str(script))
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.setenv("FAKE_ALERTS_DIR", str(alerts))

    def calls() -> list[dict[str, str]]:
        return [json.loads(line) for line in log.read_text().splitlines()]

    return alerts, calls


def _wav(path: Path, rate: int = 8000) -> Path:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x01" * 800)
    return path


def _manager(tmp_path, nodes, hosts) -> AsteriskManager:
    config = AppConfig(
        data_dir=tmp_path / "data",
        hosts=hosts,
        asterisk={"enabled": True, "nodes": nodes},
    )
    with patch.object(AsteriskManager, "_validate_asterisk", lambda self: None):
        return AsteriskManager(config.asterisk, hosts=config.hosts, data_dir=config.data_dir)


# --- config ---------------------------------------------------------------------------


def test_nodes_reference_defined_hosts():
    config = AppConfig(
        hosts={"uno": {"address": "10.10.2.5"}},
        asterisk={"nodes": [546050, {"number": 546054, "host": "uno"}]},
    )
    node = config.asterisk.get_node_config(546054)
    assert node is not None and node.host == "uno"
    assert config.hosts["uno"].user == "skywarn"
    assert config.hosts["uno"].strict_host_key_checking == "accept-new"

    with pytest.raises(ValidationError, match="not defined under 'hosts'"):
        AppConfig(asterisk={"nodes": [{"number": 1, "host": "missing"}]})


@pytest.mark.parametrize("name", ["bad name", "a/b", "", "x.y"])
def test_invalid_host_names_rejected(name):
    with pytest.raises(ValidationError, match="Invalid host name"):
        AppConfig(hosts={name: {"address": "10.0.0.1"}})


@pytest.mark.parametrize("address", ["-oProxyCommand=sh", "host name", "a;b", ""])
def test_unsafe_addresses_rejected(address):
    with pytest.raises(ValidationError):
        RemoteHostConfig(address=address)


def test_blank_form_values_become_none():
    config = AppConfig(
        hosts={"123": {"address": "h", "ssh_key": ""}},
        asterisk={
            "nodes": [
                {"number": 1, "host": "", "playback_mode": ""},
                {"number": 2, "host": 123, "playback_mode": "Global"},
            ]
        },
    )
    first, second = config.asterisk.nodes[0], config.asterisk.nodes[1]
    assert first.host is None and first.playback_mode is None
    assert second.host == "123" and second.playback_mode == "global"
    assert config.hosts["123"].ssh_key is None
    assert AppConfig(hosts=None).hosts == {}


# --- SSH key and client ---------------------------------------------------------------


def test_ensure_ssh_keypair_creates_once_with_private_permissions(tmp_path):
    private_path, public_line = ensure_ssh_keypair(tmp_path)
    assert public_line.startswith("ssh-ed25519 AAAA")
    assert stat.S_IMODE(private_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(private_path.parent.stat().st_mode) == 0o700
    assert (private_path.parent / "id_ed25519.pub").read_text().strip() == public_line

    again_path, again_line = ensure_ssh_keypair(tmp_path)
    assert again_path == private_path
    assert again_line.split()[:2] == public_line.split()[:2]


def test_ssh_args_end_options_before_host_and_quote_command(tmp_path):
    client = RemoteHostClient(
        "uno",
        RemoteHostConfig(address="10.10.2.5", port=2222),
        tmp_path / "ssh",
        identity_file=tmp_path / "ssh" / "id_ed25519",
    )
    args = client.build_ssh_args(["play", "local", "546054", "a b.wav"])
    assert args[-3:] == ["--", "10.10.2.5", "play local 546054 'a b.wav'"]
    assert "BatchMode=yes" in args and "StrictHostKeyChecking=accept-new" in args
    assert args[args.index("-p") + 1] == "2222"


@pytest.mark.parametrize("dir_name", ["s", "x" * 80])
def test_control_socket_path_fits_unix_limit(tmp_path, dir_name):
    ssh_dir = tmp_path / dir_name
    client = RemoteHostClient(
        "uno", RemoteHostConfig(address="h"), ssh_dir, identity_file=ssh_dir / "k"
    )
    paths = [a for a in client.build_ssh_args(["ping"]) if a.startswith("ControlPath=")]
    assert len(paths) == 1
    control_dir = Path(paths[0].removeprefix("ControlPath=")).parent
    assert stat.S_IMODE(control_dir.stat().st_mode) == 0o700
    assert len(paths[0].removeprefix("ControlPath=").replace("%C", "c" * 40)) < 108


async def test_client_reports_unreachable_host(tmp_path, fake_ssh):
    client = RemoteHostClient(
        "down", RemoteHostConfig(address="offline"), tmp_path / "ssh", identity_file=tmp_path / "k"
    )
    with pytest.raises(RemoteHostError, match="Connection refused") as info:
        await client.ping()
    assert info.value.code == "ssh"


async def test_client_ping_and_local_nodes_cached(tmp_path, fake_ssh):
    _, calls = fake_ssh
    client = RemoteHostClient(
        "uno", RemoteHostConfig(address="uno"), tmp_path / "ssh", identity_file=tmp_path / "k"
    )
    reply = await client.ping()
    assert reply["local_nodes"] == [546054, 546055]
    assert await client.get_local_nodes() == {546054, 546055}
    assert await client.get_local_nodes() == {546054, 546055}
    assert [c["command"] for c in calls()] == ["ping", "localnodes"]


# --- AsteriskManager routing ------------------------------------------------------------


def test_local_asterisk_only_required_for_local_nodes(tmp_path):
    manager = _manager(tmp_path, [{"number": 546054, "host": "uno"}], {"uno": {"address": "uno"}})
    manager.asterisk_path = tmp_path / "no-asterisk"
    manager._validate_asterisk()

    manager.config = AsteriskConfig(nodes=[546050, {"number": 546054, "host": "uno"}])
    with pytest.raises(AsteriskError, match="Asterisk not found"):
        manager._validate_asterisk()
    manager.config = AsteriskConfig(nodes=[])
    with pytest.raises(AsteriskError, match="Asterisk not found"):
        manager._validate_asterisk()


async def test_one_upload_per_host_for_many_nodes(tmp_path, fake_ssh):
    alerts, calls = fake_ssh
    manager = _manager(
        tmp_path,
        [{"number": 546054, "host": "uno"}, {"number": 546055, "host": "uno"}],
        {"uno": {"address": "uno"}},
    )
    audio = _wav(tmp_path / "alert.wav")

    played = await manager.play_audio_on_nodes(audio, [546054, 546055])

    assert played == [546054, 546055]
    commands = [c["command"] for c in calls()]
    assert sum(c.startswith("put-alert ") for c in commands) == 1
    assert sorted(c for c in commands if c.startswith("play ")) == [
        f"play local 546054 {next(alerts.iterdir()).name}",
        f"play local 546055 {next(alerts.iterdir()).name}",
    ]
    stored = next(alerts.iterdir())
    assert stored.read_bytes() == audio.read_bytes()
    assert stat.S_IMODE(stored.stat().st_mode) == 0o644


async def test_mixed_local_and_remote_partial_failure(tmp_path, fake_ssh):
    manager = _manager(
        tmp_path,
        [
            546050,
            {"number": 546054, "host": "uno", "playback_mode": "global"},
            {"number": 546060, "host": "down"},
        ],
        {"uno": {"address": "uno"}, "down": {"address": "offline"}},
    )
    manager._local_nodes_cache = (time.monotonic(), {546050})
    manager._run_asterisk_command = AsyncMock(return_value=(0, "", ""))
    seen = []
    manager.delivery_observer = lambda attempted, ok: seen.append((attempted, ok))
    audio = _wav(tmp_path / "alert.wav")

    played = await manager.play_audio_on_nodes(audio, [546050, 546054, 546060])

    assert played == [546050, 546054]
    assert seen == [([546050, 546054, 546060], [546050, 546054])]
    local_command = manager._run_asterisk_command.await_args.args[0]
    assert local_command.startswith("rpt localplay 546050 ")
    _, calls = fake_ssh
    assert any(c["command"].startswith("play global 546054 ") for c in calls())


async def test_remote_node_not_hosted_is_not_played(tmp_path, fake_ssh, monkeypatch):
    monkeypatch.setenv("FAKE_NODES", "111\n")
    manager = _manager(tmp_path, [{"number": 546054, "host": "uno"}], {"uno": {"address": "uno"}})
    assert not await manager.play_audio_on_node(546054, _wav(tmp_path / "a.wav"))
    _, calls = fake_ssh
    assert not any(c["command"].startswith(("put-alert", "play")) for c in calls())


async def test_pruned_remote_file_is_uploaded_again(tmp_path, fake_ssh):
    alerts, calls = fake_ssh
    manager = _manager(tmp_path, [{"number": 546054, "host": "uno"}], {"uno": {"address": "uno"}})
    audio = _wav(tmp_path / "a.wav")
    assert await manager.play_audio_on_node(546054, audio)
    for stored in alerts.iterdir():
        stored.unlink()
    assert await manager.play_audio_on_node(546054, audio)
    commands = [c["command"] for c in calls()]
    assert sum(c.startswith("put-alert ") for c in commands) == 2


async def test_remote_node_status_and_connection_test(tmp_path, fake_ssh):
    manager = _manager(
        tmp_path,
        [{"number": 546054, "host": "uno"}, {"number": 546060, "host": "down"}],
        {"uno": {"address": "uno"}, "down": {"address": "offline"}},
    )
    status = await manager.get_node_status(546054)
    assert status["online"] is True and status["host"] == "uno"
    down = await manager.get_node_status(546060)
    assert down["online"] is False and "Connection refused" in down["error"]
    assert await manager.test_remote_host("uno") is True
    assert await manager.test_connection() is False


def test_set_hosts_rebuilds_changed_clients(tmp_path):
    manager = _manager(
        tmp_path, [{"number": 546054, "host": "uno"}], {"uno": {"address": "10.0.0.1"}}
    )
    client = manager._remote_client("uno")
    manager.set_hosts({"uno": RemoteHostConfig(address="10.0.0.1")})
    assert manager._remote_client("uno") is client
    manager.set_hosts({"uno": RemoteHostConfig(address="10.0.0.2")})
    assert manager._remote_client("uno") is not client
    manager.set_hosts({})
    with pytest.raises(RemoteHostError, match="not defined"):
        manager._remote_client("uno")
    assert os.path.exists(tmp_path / "data" / "ssh" / "id_ed25519")
