"""Symlink and descriptor hardening in skywarnplus-ng-remote (agent, wrapper, enrollment)."""

import base64
import io
import json
import os
import shutil
import stat
import struct
import subprocess
from pathlib import Path

import pytest

from skywarnplus_remote.agent import Agent, AgentSettings, CtlResult, main
from skywarnplus_remote.asterisk_ctl import CtlError, install_staged_asset, remove_tail_assets
from skywarnplus_remote.authorize import AuthorizeError, authorize_key

POSTINST = Path(__file__).resolve().parents[1] / "debian" / "skywarnplus-ng-remote.postinst"


def _ed25519_key(seed: int = 1) -> str:
    name = b"ssh-ed25519"
    blob = struct.pack(">I", len(name)) + name + struct.pack(">I", 32) + bytes([seed]) * 32
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} central@host"


# --- skywarnplus-remote-authorize ---------------------------------------------------------


def test_authorize_rejects_symlinked_ssh_dir(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o755)
    (tmp_path / ".ssh").symlink_to(target)
    with pytest.raises(AuthorizeError, match="not a real directory"):
        authorize_key(_ed25519_key(), tmp_path / ".ssh" / "authorized_keys")
    assert list(target.iterdir()) == []
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_authorize_rejects_symlinked_authorized_keys(tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    secret = tmp_path / "secret"
    secret.write_text("private\n")
    (ssh / "authorized_keys").symlink_to(secret)
    with pytest.raises(AuthorizeError, match="symlink"):
        authorize_key(_ed25519_key(), ssh / "authorized_keys")
    assert secret.read_text() == "private\n"
    assert (ssh / "authorized_keys").is_symlink()


def test_authorize_rejects_hard_linked_authorized_keys(tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    other = tmp_path / "other"
    other.write_text("not a key\n")
    os.link(other, ssh / "authorized_keys")
    with pytest.raises(AuthorizeError, match="single-link"):
        authorize_key(_ed25519_key(), ssh / "authorized_keys")


def test_authorize_ignores_commented_and_blank_duplicates(tmp_path):
    keys = tmp_path / "authorized_keys"
    blob = _ed25519_key().split()[1]
    keys.write_text(f"# ssh-ed25519 {blob} disabled\n\n")
    assert authorize_key(_ed25519_key(), keys) == "added"
    lines = keys.read_text().splitlines()
    assert lines[:2] == [f"# ssh-ed25519 {blob} disabled", ""]
    assert lines[2].startswith('command="/usr/libexec/skywarnplus-remote/agent",restrict ')
    assert authorize_key(_ed25519_key(), keys) == "unchanged"


# --- asterisk-ctl -------------------------------------------------------------------------


@pytest.fixture
def ctl_dirs(tmp_path):
    alerts = tmp_path / "alerts"
    tail = tmp_path / "tail"
    tones = tmp_path / "tones"
    for directory in (alerts, tail, tones):
        directory.mkdir()
    return alerts, {"tail": tail, "tone": tones, "id": tmp_path / "id"}


def _install(alerts: Path, dirs, kind="tail", staged=".asset-abc", dest="msg.ulaw"):
    return install_staged_asset(
        kind,
        f"{alerts}/{staged}",
        dest,
        alerts_dir=str(alerts),
        asset_dirs=dirs,
        staged_owner_uid=os.getuid(),
    )


def test_ctl_install_copies_staged_asset(ctl_dirs):
    alerts, dirs = ctl_dirs
    (alerts / ".asset-abc").write_bytes(b"\xff" * 10)
    _install(alerts, dirs)
    installed = dirs["tail"] / "msg.ulaw"
    assert installed.read_bytes() == b"\xff" * 10
    assert stat.S_IMODE(installed.stat().st_mode) == 0o644
    assert [p.name for p in dirs["tail"].iterdir()] == ["msg.ulaw"]


def test_ctl_install_rejects_symlinked_source(ctl_dirs, tmp_path):
    alerts, dirs = ctl_dirs
    secret = tmp_path / "secret"
    secret.write_bytes(b"private")
    (alerts / ".asset-abc").symlink_to(secret)
    with pytest.raises(CtlError, match="symlink"):
        _install(alerts, dirs)
    assert list(dirs["tail"].iterdir()) == []


def test_ctl_install_rejects_foreign_owner(ctl_dirs):
    alerts, dirs = ctl_dirs
    (alerts / ".asset-abc").write_bytes(b"\xff")
    with pytest.raises(CtlError, match="not a regular"):
        install_staged_asset(
            "tail",
            f"{alerts}/.asset-abc",
            "msg.ulaw",
            alerts_dir=str(alerts),
            asset_dirs=dirs,
            staged_owner_uid=os.getuid() + 1,
        )


def test_ctl_install_rejects_symlinked_target_dir(ctl_dirs, tmp_path):
    alerts, dirs = ctl_dirs
    (alerts / ".asset-abc").write_bytes(b"\xff")
    outside = tmp_path / "outside"
    outside.mkdir()
    dirs["id"].symlink_to(outside)
    with pytest.raises(CtlError, match="symlink or non-directory"):
        _install(alerts, dirs, kind="id")
    assert list(outside.iterdir()) == []


def test_ctl_rm_tail_rejects_symlinked_dir(ctl_dirs):
    _, dirs = ctl_dirs
    (dirs["tone"] / "beep.ulaw").write_bytes(b"\xff")
    dirs["tail"].rmdir()
    dirs["tail"].symlink_to(dirs["tone"])
    for name in (None, "beep.ulaw"):
        with pytest.raises(CtlError, match="symlink or non-directory"):
            remove_tail_assets(name, asset_dirs=dirs)
    assert (dirs["tone"] / "beep.ulaw").exists()


def test_ctl_rm_tail_removes_only_regular_audio(ctl_dirs, tmp_path):
    _, dirs = ctl_dirs
    tail = dirs["tail"]
    (tail / "a.ulaw").write_bytes(b"\xff")
    (tail / "notes.txt").write_text("keep")
    keep = tmp_path / "keep.ulaw"
    keep.write_bytes(b"\xff")
    (tail / "link.ulaw").symlink_to(keep)
    assert remove_tail_assets(asset_dirs=dirs) == ["a.ulaw"]
    assert keep.exists() and (tail / "notes.txt").exists()
    with pytest.raises(CtlError, match="symlink"):
        remove_tail_assets("link.ulaw", asset_dirs=dirs)
    assert remove_tail_assets("missing.ulaw", asset_dirs=dirs) == []


# --- agent rm-tail ------------------------------------------------------------------------


def _ctl_never_called(args):
    raise AssertionError(f"unexpected asterisk-ctl call: {args}")


def test_agent_rm_tail_all_rejects_symlinked_tail_dir(tmp_path):
    tones = tmp_path / "tones"
    tones.mkdir()
    (tones / "beep.ulaw").write_bytes(b"\xff")
    (tmp_path / "tail").symlink_to(tones)
    settings = AgentSettings(alerts_dir=tmp_path, tail_dir=tmp_path / "tail", tone_dir=tones)
    out = io.StringIO()
    code = main(
        environ={"SSH_ORIGINAL_COMMAND": "rm-tail"},
        stdin=io.BytesIO(),
        stdout=out,
        agent=Agent(settings, ctl=_ctl_never_called),
    )
    reply = json.loads(out.getvalue())
    assert code == 1 and reply["code"] == "forbidden"
    assert (tones / "beep.ulaw").exists()


def test_agent_rm_tail_all_removes_audio(tmp_path):
    tail = tmp_path / "tail"
    tail.mkdir()
    (tail / "a.wav").write_bytes(b"x")
    (tail / "b.ulaw").write_bytes(b"x")
    (tail / "keep.txt").write_text("x")
    agent = Agent(AgentSettings(alerts_dir=tmp_path, tail_dir=tail), ctl=_ctl_never_called)
    assert agent.handle("rm-tail", io.BytesIO()) == {"removed": ["a.wav", "b.ulaw"]}
    assert agent.handle("rm-tail", io.BytesIO()) == {"removed": []}
    assert [p.name for p in tail.iterdir()] == ["keep.txt"]


def test_agent_rm_tail_missing_dir_is_empty(tmp_path):
    agent = Agent(AgentSettings(alerts_dir=tmp_path, tail_dir=tmp_path / "none"))
    agent.ctl = lambda args: CtlResult(1, "", "unexpected")
    assert agent.handle("rm-tail", io.BytesIO()) == {"removed": []}


# --- postinst -----------------------------------------------------------------------------


def _run_postinst(tmp_path: Path, home: Path) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the postinst against ``home`` with getent/chown/adduser/usermod stubbed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    chown_log = tmp_path / "chown.log"
    stubs = {
        "getent": f'echo "skywarn:x:{os.getuid()}:{os.getgid()}::{home}:/bin/sh"',
        "chown": f'echo "$*" >> "{chown_log}"',
        "adduser": "echo unexpected adduser >&2; exit 1",
        "usermod": "echo unexpected usermod >&2; exit 1",
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    script = POSTINST.read_text()
    original = "AGENT_HOME=/var/lib/skywarnplus-remote\n"
    assert original in script
    patched = tmp_path / "postinst"
    patched.write_text(script.replace(original, f"AGENT_HOME={home}\n", 1))
    result = subprocess.run(
        ["sh", str(patched), "configure"],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        check=False,
    )
    return result, chown_log.read_text() if chown_log.exists() else ""


needs_shell = pytest.mark.skipif(
    shutil.which("sh") is None or shutil.which("stat") is None, reason="needs sh and stat"
)


@needs_shell
def test_postinst_replaces_planted_symlinks_without_following(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir(mode=0o700)
    (home / "alerts").symlink_to(victim)
    (home / ".ssh").symlink_to(victim)
    (home / "tail").mkdir()
    result, chown_log = _run_postinst(tmp_path, home)
    assert result.returncode == 0, result.stderr
    for name in ("alerts", "tail", "tones", "id", ".ssh"):
        assert (home / name).is_dir() and not (home / name).is_symlink()
    assert stat.S_IMODE(victim.stat().st_mode) == 0o700
    assert str(victim) not in chown_log
    assert f"-h root:root {home}\n" in chown_log
    assert f"-h root:skywarn {home}/.ssh\n" in chown_log
    assert stat.S_IMODE((home / ".ssh").stat().st_mode) == 0o750
    assert stat.S_IMODE(home.stat().st_mode) == 0o755


@needs_shell
def test_postinst_migrates_authorized_keys(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    keys = home / ".ssh" / "authorized_keys"
    keys.write_text("key\n")
    keys.chmod(0o600)
    result, chown_log = _run_postinst(tmp_path, home)
    assert result.returncode == 0, result.stderr
    assert f"-h root:skywarn {keys}\n" in chown_log
    assert stat.S_IMODE(keys.stat().st_mode) == 0o640


@needs_shell
def test_postinst_refuses_hard_linked_authorized_keys(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    other = tmp_path / "other"
    other.write_text("secret\n")
    other.chmod(0o600)
    os.link(other, home / ".ssh" / "authorized_keys")
    result, chown_log = _run_postinst(tmp_path, home)
    assert result.returncode != 0 and "hard links" in result.stderr
    assert "authorized_keys" not in chown_log
    assert stat.S_IMODE(other.stat().st_mode) == 0o600


@needs_shell
def test_postinst_refuses_symlinked_home(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    home = tmp_path / "home"
    home.symlink_to(real)
    result, chown_log = _run_postinst(tmp_path, home)
    assert result.returncode != 0 and "must be a real directory" in result.stderr
    assert chown_log == ""
    assert list(real.iterdir()) == []
