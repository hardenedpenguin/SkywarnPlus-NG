"""skywarnplus-ng-remote agent, Asterisk wrapper, and key enrollment."""

import base64
import io
import json
import os
import stat
import struct
import time
import wave
from pathlib import Path

import pytest

from skywarnplus_remote import agent as agent_module
from skywarnplus_remote.agent import (
    Agent,
    AgentError,
    AgentSettings,
    CtlResult,
    load_settings,
    main,
)
from skywarnplus_remote.asterisk_ctl import CtlError, build_cli_command
from skywarnplus_remote.authorize import (
    AuthorizeError,
    authorize_key,
    parse_public_key,
)


def _wav_bytes(rate=8000, channels=1, width=2) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(b"\x00" * width * channels * 400)
    return buffer.getvalue()


class FakeCtl:
    def __init__(self, nodes="546054\n", returncode=0):
        self.calls: list[tuple[str, ...]] = []
        self.nodes = nodes
        self.returncode = returncode

    def __call__(self, args):
        self.calls.append(tuple(args))
        stderr = "" if self.returncode == 0 else "boom"
        if args[0] == "localnodes":
            return CtlResult(self.returncode, self.nodes if not stderr else "", stderr)
        return CtlResult(self.returncode, "", stderr)


@pytest.fixture
def agent(tmp_path):
    alerts = tmp_path / "alerts"
    alerts.mkdir()
    return Agent(AgentSettings(alerts_dir=alerts, max_upload_bytes=4096), ctl=FakeCtl())


def run(agent, command, data=b""):
    out = io.StringIO()
    code = main(
        environ={"SSH_ORIGINAL_COMMAND": command},
        stdin=io.BytesIO(data),
        stdout=out,
        agent=agent,
    )
    return code, json.loads(out.getvalue())


# --- agent ----------------------------------------------------------------------------


def test_ping_reports_version_and_nodes(agent):
    code, reply = run(agent, "ping")
    assert code == 0
    assert reply == {"ok": True, "version": "dev", "local_nodes": [546054]}


def test_ping_reports_asterisk_failure(tmp_path):
    broken = Agent(AgentSettings(alerts_dir=tmp_path), ctl=FakeCtl(returncode=1))
    code, reply = run(broken, "ping")
    assert code == 0 and reply["local_nodes"] is None
    assert "boom" in reply["asterisk_error"]


@pytest.mark.parametrize(
    "command",
    ["", "bash", "ping extra", "nodestatus 0", "nodestatus 12a", "stop ../1", "play x 1 a.wav"],
)
def test_bad_commands_rejected(agent, command):
    code, reply = run(agent, command)
    assert code == 1 and reply["ok"] is False and reply["code"] == "usage"
    assert agent.ctl.calls == []


@pytest.mark.parametrize(
    "name",
    ["../x.wav", "a/b.wav", ".hidden.wav", "x.mp3", "x.wav/..", "x y.wav", "-x.wav"],
)
def test_put_alert_rejects_unsafe_names(agent, name):
    code, reply = run(agent, f"put-alert '{name}'", _wav_bytes())
    assert code == 1 and reply["code"] == "usage"
    assert list(agent.settings.alerts_dir.iterdir()) == []


def test_put_alert_stores_world_readable_file(agent):
    data = _wav_bytes()
    code, reply = run(agent, "put-alert swp-abc.wav", data)
    assert code == 0 and reply == {"ok": True, "name": "swp-abc.wav", "bytes": len(data)}
    stored = agent.settings.alerts_dir / "swp-abc.wav"
    assert stored.read_bytes() == data
    assert stat.S_IMODE(stored.stat().st_mode) == 0o644


@pytest.mark.parametrize(
    "data, code",
    [
        (_wav_bytes(rate=44100), "invalid-audio"),
        (_wav_bytes(channels=2), "invalid-audio"),
        (b"not a wav", "invalid-audio"),
        (b"", "invalid-audio"),
        (_wav_bytes() * 10, "too-large"),
    ],
)
def test_put_alert_rejects_bad_audio_and_leaves_nothing(agent, data, code):
    exit_code, reply = run(agent, "put-alert swp-abc.wav", data)
    assert exit_code == 1 and reply["code"] == code
    assert list(agent.settings.alerts_dir.iterdir()) == []


def test_put_alert_accepts_ulaw_and_checks_gsm_frames(agent):
    assert run(agent, "put-alert a.ulaw", b"\xff" * 100)[0] == 0
    assert run(agent, "put-alert a.gsm", b"\x00" * 66)[0] == 0
    assert run(agent, "put-alert b.gsm", b"\x00" * 65)[1]["code"] == "invalid-audio"


def test_put_alert_prunes_old_files(agent):
    alerts = agent.settings.alerts_dir
    old = alerts / "old.ulaw"
    old.write_bytes(b"\xff")
    stale_upload = alerts / ".upload-abandoned"
    stale_upload.write_bytes(b"x")
    long_ago = time.time() - agent.settings.retention_seconds - 60
    os.utime(old, (long_ago, long_ago))
    os.utime(stale_upload, (long_ago, long_ago))
    assert run(agent, "put-alert new.ulaw", b"\xff")[0] == 0
    assert sorted(p.name for p in alerts.iterdir()) == ["new.ulaw"]


def test_play_uses_stored_file_without_extension(agent):
    run(agent, "put-alert swp-abc.wav", _wav_bytes())
    code, reply = run(agent, "play local 546054 swp-abc.wav")
    assert code == 0 and reply["returncode"] == 0
    stem = str((agent.settings.alerts_dir / "swp-abc").resolve())
    assert agent.ctl.calls == [("play", "local", "546054", stem)]


def test_play_missing_file_is_reported(agent):
    code, reply = run(agent, "play global 546054 swp-none.wav")
    assert code == 1 and reply["code"] == "missing"
    assert agent.ctl.calls == []


def test_play_rejects_symlink_out_of_alerts_dir(agent, tmp_path):
    outside = tmp_path / "secret.wav"
    outside.write_bytes(_wav_bytes())
    (agent.settings.alerts_dir / "link.wav").symlink_to(outside)
    code, reply = run(agent, "play local 546054 link.wav")
    assert code == 1 and reply["code"] == "usage"
    assert agent.ctl.calls == []


def test_asterisk_failure_returns_error(tmp_path):
    failing = Agent(AgentSettings(alerts_dir=tmp_path), ctl=FakeCtl(returncode=1))
    code, reply = run(failing, "stop 546054")
    assert code == 1 and reply["code"] == "asterisk" and "boom" in reply["error"]


def test_load_settings_reads_limits_and_ignores_bad_values(tmp_path):
    conf = tmp_path / "agent.conf"
    conf.write_text("[agent]\nmax_upload_mib = 5\nalert_retention_minutes = 30\n")
    settings = load_settings(str(conf))
    assert settings.max_upload_bytes == 5 * 1024 * 1024
    assert settings.retention_seconds == 30 * 60

    conf.write_text("[agent]\nmax_upload_mib = 0\nalert_retention_minutes = nope\n")
    settings = load_settings(str(conf))
    assert settings.max_upload_bytes == agent_module.DEFAULT_MAX_UPLOAD_BYTES
    assert settings.retention_seconds == agent_module.DEFAULT_RETENTION_SECONDS
    assert load_settings(str(tmp_path / "missing.conf")) == AgentSettings()


def test_agent_error_has_code():
    assert AgentError("x", "missing").code == "missing"


# --- asterisk-ctl -----------------------------------------------------------------------


def test_ctl_builds_fixed_commands(tmp_path):
    alerts = str(tmp_path)
    (tmp_path / "swp-a.ulaw").write_bytes(b"\xff")
    assert build_cli_command(["localnodes"], alerts) == "rpt localnodes"
    assert build_cli_command(["show", "546054"], alerts) == "rpt show 546054"
    assert build_cli_command(["stop", "546054"], alerts) == "rpt stop 546054"
    stem = f"{alerts}/swp-a"
    assert build_cli_command(["play", "local", "1", stem], alerts) == f"rpt localplay 1 {stem}"
    assert build_cli_command(["play", "global", "1", stem], alerts) == f"rpt playback 1 {stem}"


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["core", "restart", "now"],
        ["show", "1;core restart now"],
        ["stop", "0"],
        ["play", "local", "1", "/etc/passwd"],
        ["play", "local", "1", "{alerts}/../swp-a"],
        ["play", "local", "1", "{alerts}/swp-a extra"],
        ["play", "local", "1", "{alerts}/missing"],
        ["play", "loud", "1", "{alerts}/swp-a"],
        ["localnodes", "x"],
    ],
)
def test_ctl_rejects_everything_else(tmp_path, args):
    (tmp_path / "swp-a.ulaw").write_bytes(b"\xff")
    args = [a.replace("{alerts}", str(tmp_path)) for a in args]
    with pytest.raises(CtlError):
        build_cli_command(args, str(tmp_path))


# --- skywarnplus-remote-authorize ---------------------------------------------------------


def _ed25519_key(seed: int = 1, comment: str = "skywarnplus-ng@crazyman") -> str:
    name = b"ssh-ed25519"
    blob = struct.pack(">I", len(name)) + name + struct.pack(">I", 32) + bytes([seed]) * 32
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} {comment}"


def test_authorize_adds_restricted_key_once(tmp_path):
    keys = tmp_path / ".ssh" / "authorized_keys"
    assert authorize_key(_ed25519_key(), keys) == "added"
    assert authorize_key(_ed25519_key(comment="other"), keys) == "unchanged"
    lines = keys.read_text().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(
        'command="/usr/libexec/skywarnplus-remote/agent",restrict ssh-ed25519 AAAA'
    )
    assert lines[0].endswith(" skywarnplus-ng@crazyman")
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    assert stat.S_IMODE(keys.parent.stat().st_mode) == 0o700

    assert authorize_key(_ed25519_key(seed=2), keys) == "added"
    assert len(keys.read_text().splitlines()) == 2


def test_authorize_keeps_existing_lines(tmp_path):
    keys = tmp_path / "authorized_keys"
    keys.write_text("ssh-rsa AAAAB3Nza other@host\n")
    authorize_key(_ed25519_key(), keys)
    assert keys.read_text().splitlines()[0] == "ssh-rsa AAAAB3Nza other@host"


@pytest.mark.parametrize(
    "text",
    [
        "ssh-rsa AAAAB3NzaC1yc2E user@host",
        "ssh-ed25519 not-base64!",
        "ssh-ed25519 " + base64.b64encode(b"short").decode(),
        'ssh-ed25519 AAAA,command="sh"',
        "",
    ],
)
def test_authorize_rejects_invalid_keys(text):
    with pytest.raises(AuthorizeError):
        parse_public_key(text)


def test_authorize_strips_unsafe_comment_characters():
    blob, comment = parse_public_key(_ed25519_key(comment='x" command="sh'))
    assert '"' not in comment and " " not in comment
    assert blob == _ed25519_key().split()[1]


def test_central_key_format_is_accepted(tmp_path):
    from skywarnplus_ng.asterisk.remote import ensure_ssh_keypair

    _, public_line = ensure_ssh_keypair(tmp_path)
    assert authorize_key(public_line, tmp_path / "authorized_keys") == "added"


def test_authorize_restricts_a_key_that_was_added_plain(tmp_path):
    keys = tmp_path / "authorized_keys"
    blob = _ed25519_key().split()[1]
    keys.write_text(f"ssh-ed25519 {blob} copied-by-hand\n")
    assert authorize_key(_ed25519_key(), keys) == "updated"
    lines = keys.read_text().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(
        'command="/usr/libexec/skywarnplus-remote/agent",restrict ssh-ed25519 '
    )
    assert authorize_key(_ed25519_key(), keys) == "unchanged"


def test_authorize_replaces_a_restriction_that_is_not_the_agent(tmp_path):
    keys = tmp_path / "authorized_keys"
    blob = _ed25519_key().split()[1]
    keys.write_text(f'command="/bin/sh",restrict ssh-ed25519 {blob} other\n')
    assert authorize_key(_ed25519_key(), keys) == "updated"
    assert keys.read_text().splitlines() == [
        f'command="/usr/libexec/skywarnplus-remote/agent",restrict ssh-ed25519 {blob} '
        "skywarnplus-ng@crazyman"
    ]


def test_main_requires_root_for_default_path(capsys, monkeypatch):
    from skywarnplus_remote import authorize

    monkeypatch.setattr(authorize.os, "geteuid", lambda: 1000)
    assert authorize.main([_ed25519_key()]) == 1
    assert "run as root" in capsys.readouterr().err


def test_main_joins_unquoted_key_words(tmp_path):
    from skywarnplus_remote import authorize

    keys = tmp_path / "authorized_keys"
    assert authorize.main([*_ed25519_key().split(), "--authorized-keys", str(keys)]) == 0
    assert keys.exists()


def test_sudoers_file_only_allows_the_wrapper():
    sudoers = Path(__file__).resolve().parents[1] / "debian" / "skywarnplus-remote.sudoers"
    rules = [
        line
        for line in sudoers.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert rules[-1] == (
        "skywarn ALL=(asterisk) NOPASSWD: /usr/libexec/skywarnplus-remote/asterisk-ctl"
    )
    assert all("*" not in line for line in rules)
