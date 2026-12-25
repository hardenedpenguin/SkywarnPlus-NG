"""DTMF SkyDescribe from remote nodes: request queue, agent, rpt.conf, central listener."""

import asyncio
import io
import json
import stat
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from skywarnplus_ng.asterisk import remote_describe
from skywarnplus_ng.asterisk.remote import RemoteHostClient, RemoteHostError
from skywarnplus_ng.asterisk.remote_describe import (
    RemoteDescribeListener,
    RemoteDescribeService,
    alerts_by_title_for_node,
    is_unsupported_agent_error,
)
from skywarnplus_ng.core.config import AsteriskConfig, NodeConfig, RemoteHostConfig
from skywarnplus_remote import describe_queue, describe_request, dtmf_conf
from skywarnplus_remote.agent import Agent, AgentSettings, CtlResult, main
from skywarnplus_remote.describe_queue import (
    MAX_PENDING_REQUESTS,
    QueueError,
    enqueue_request,
    take_requests,
)

# --- request queue (remote side) ------------------------------------------------------


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    path = tmp_path / "requests"
    path.mkdir()
    return path


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def test_enqueue_writes_small_world_readable_json(queue_dir: Path) -> None:
    name = enqueue_request(queue_dir, "546054", "3", now=lambda: 1_700_000_000)
    assert name.startswith("req-1700000000-") and name.endswith(".json")
    path = queue_dir / name
    assert json.loads(path.read_text()) == {"node": 546054, "index": 3, "ts": 1_700_000_000}
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert _names(queue_dir) == [name]  # no temp file left behind


@pytest.mark.parametrize(
    "node, index",
    [
        ("0", "1"),
        ("54605x", "1"),
        ("", "1"),
        ("../1", "1"),
        ("546054", "0"),
        ("546054", "10"),
        ("546054", "-1"),
        ("546054", "1.5"),
        ("546054", ""),
        ("546054", "٣"),  # non-ASCII digit
    ],
)
def test_enqueue_rejects_bad_arguments(queue_dir: Path, node: str, index: str) -> None:
    with pytest.raises(QueueError):
        enqueue_request(queue_dir, node, index)
    assert _names(queue_dir) == []


def test_enqueue_refuses_missing_and_symlinked_directory(tmp_path: Path) -> None:
    with pytest.raises(QueueError, match="does not exist"):
        enqueue_request(tmp_path / "nope", "546054", "1")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(QueueError, match="symlink"):
        enqueue_request(link, "546054", "1")
    assert list(real.iterdir()) == []


def test_enqueue_stops_when_queue_is_full(queue_dir: Path) -> None:
    for i in range(MAX_PENDING_REQUESTS):
        (queue_dir / f"req-1700000000-{i:08x}.json").write_text("{}")
    with pytest.raises(QueueError, match="already waiting"):
        enqueue_request(queue_dir, "546054", "1")


def test_take_requests_returns_oldest_first_and_deletes(queue_dir: Path) -> None:
    enqueue_request(queue_dir, "546054", "2", now=lambda: 1_700_000_005)
    enqueue_request(queue_dir, "546055", "1", now=lambda: 1_700_000_001)
    taken = take_requests(queue_dir, now=lambda: 1_700_000_010)
    assert [(r["node"], r["index"], r["age_seconds"]) for r in taken] == [
        (546055, 1, 9.0),
        (546054, 2, 5.0),
    ]
    assert _names(queue_dir) == []
    assert take_requests(queue_dir, now=lambda: 1_700_000_010) == []


def test_take_requests_discards_junk_and_ignores_foreign_names(queue_dir: Path, tmp_path: Path):
    good = enqueue_request(queue_dir, "546054", "1", now=lambda: 1_700_000_000)
    (queue_dir / "req-1700000001-aaaaaaaa.json").write_text("not json")
    (queue_dir / "req-1700000002-bbbbbbbb.json").write_text(
        '{"node": "546054", "index": 1, "ts": 1}'
    )
    (queue_dir / "req-1700000003-cccccccc.json").write_text("x" * 5000)
    (queue_dir / "req-1700000004-dddddddd.json").write_text(
        '{"node": 1, "index": 99, "ts": 1700000004}'
    )
    secret = tmp_path / "secret.json"
    secret.write_text('{"node": 546054, "index": 1, "ts": 1700000000}')
    (queue_dir / "req-1700000005-eeeeeeee.json").symlink_to(secret)
    (queue_dir / "notes.txt").write_text("keep me")

    taken = take_requests(queue_dir, now=lambda: 1_700_000_010)
    assert [r["id"] for r in taken] == [good]
    # Junk and the symlink are removed (the link, never its target); other names untouched.
    assert _names(queue_dir) == ["notes.txt"]
    assert secret.exists()


def test_take_requests_prunes_very_old_requests(queue_dir: Path) -> None:
    enqueue_request(queue_dir, "546054", "1", now=lambda: 1_700_000_000)
    assert take_requests(queue_dir, now=lambda: 1_700_000_000 + 3600) == []
    assert _names(queue_dir) == []


def test_take_requests_missing_directory_is_empty(tmp_path: Path) -> None:
    assert take_requests(tmp_path / "missing") == []


def test_take_requests_limits_one_pass(queue_dir: Path) -> None:
    for i in range(30):
        (queue_dir / f"req-1700000000-{i:08x}.json").write_text(
            json.dumps({"node": 546054, "index": 1, "ts": 1_700_000_000})
        )
    first = take_requests(queue_dir, now=lambda: 1_700_000_001)
    assert len(first) == describe_queue.MAX_REQUESTS_PER_PASS
    assert len(take_requests(queue_dir, now=lambda: 1_700_000_001)) == 10


# --- describe-request helper ----------------------------------------------------------


def test_helper_queues_request(queue_dir: Path) -> None:
    assert describe_request.main(["546054", "4"], requests_dir=str(queue_dir)) == 0
    (taken,) = take_requests(queue_dir)
    assert (taken["node"], taken["index"]) == (546054, 4)


@pytest.mark.parametrize("argv", [[], ["546054"], ["546054", "1", "2"]])
def test_helper_usage_error(queue_dir: Path, argv: list[str], capsys) -> None:
    assert describe_request.main(argv, requests_dir=str(queue_dir)) == 2
    assert "usage" in capsys.readouterr().err
    assert _names(queue_dir) == []


def test_helper_reports_failures(queue_dir: Path, tmp_path: Path, capsys) -> None:
    assert describe_request.main(["546054", "10"], requests_dir=str(queue_dir)) == 1
    assert describe_request.main(["546054", "1"], requests_dir=str(tmp_path / "gone")) == 1
    err = capsys.readouterr().err
    assert "invalid alert index" in err and "does not exist" in err


# --- agent wait-request ---------------------------------------------------------------


class _Clock:
    """Fake monotonic clock whose sleep advances time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _agent(tmp_path: Path, queue_dir: Path, clock: _Clock | None = None) -> Agent:
    clock = clock or _Clock()
    alerts = tmp_path / "alerts"
    alerts.mkdir(exist_ok=True)
    return Agent(
        AgentSettings(alerts_dir=alerts, requests_dir=queue_dir),
        ctl=lambda args: CtlResult(0, "", ""),
        sleep=clock.sleep,
        clock=clock.clock,
    )


def _run(agent: Agent, command: str) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    code = main(
        environ={"SSH_ORIGINAL_COMMAND": command}, stdin=io.BytesIO(b""), stdout=out, agent=agent
    )
    return code, json.loads(out.getvalue())


def test_wait_request_returns_queued_requests_immediately(tmp_path: Path, queue_dir: Path):
    enqueue_request(queue_dir, "546054", "2")
    clock = _Clock()
    code, reply = _run(_agent(tmp_path, queue_dir, clock), "wait-request 10")
    assert code == 0 and reply["ok"] is True
    (request,) = reply["requests"]
    assert (request["node"], request["index"]) == (546054, 2)
    assert clock.sleeps == []
    assert _names(queue_dir) == []


def test_wait_request_times_out_with_empty_list(tmp_path: Path, queue_dir: Path) -> None:
    clock = _Clock()
    code, reply = _run(_agent(tmp_path, queue_dir, clock), "wait-request 3")
    assert code == 0 and reply == {"ok": True, "requests": []}
    assert clock.now == pytest.approx(3.0)


def test_wait_request_picks_up_request_that_arrives_while_waiting(tmp_path: Path, queue_dir: Path):
    clock = _Clock()
    agent = _agent(tmp_path, queue_dir, clock)
    real_sleep = clock.sleep

    def sleep_then_press(seconds: float) -> None:
        real_sleep(seconds)
        if len(clock.sleeps) == 2:
            enqueue_request(queue_dir, "546055", "9")

    agent._sleep = sleep_then_press
    code, reply = _run(agent, "wait-request 20")
    assert code == 0
    assert [(r["node"], r["index"]) for r in reply["requests"]] == [(546055, 9)]
    assert clock.now < 5


def test_wait_request_defaults_and_zero(tmp_path: Path, queue_dir: Path) -> None:
    clock = _Clock()
    _run(_agent(tmp_path, queue_dir, clock), "wait-request")
    assert clock.now == pytest.approx(25.0)
    clock = _Clock()
    _run(_agent(tmp_path, queue_dir, clock), "wait-request 0")
    assert clock.now == 0


@pytest.mark.parametrize(
    "command", ["wait-request -1", "wait-request 56", "wait-request x", "wait-request 1 2"]
)
def test_wait_request_rejects_bad_arguments(tmp_path: Path, queue_dir: Path, command: str):
    code, reply = _run(_agent(tmp_path, queue_dir), command)
    assert code == 1 and reply["code"] == "usage"


def test_wait_request_missing_directory_is_not_an_error(tmp_path: Path) -> None:
    code, reply = _run(_agent(tmp_path, tmp_path / "missing"), "wait-request 0")
    assert code == 0 and reply["requests"] == []


# --- rpt.conf generator ---------------------------------------------------------------


def test_generate_single_node_defines_plain_and_per_node_templates() -> None:
    text = dtmf_conf.generate(["546054"], command="/x/describe-request")
    assert "[functions-skydescribe](!)" in text  # the name the ASL menu uses
    assert "[functions-skydescribe-546054](!)" in text
    assert ";MENU:skydescribe:functions:" in text
    assert text.count("841 = cmd,/x/describe-request 546054 1") == 2
    assert "849 = cmd,/x/describe-request 546054 9" in text
    assert dtmf_conf.GENERATED_MARKER in text


def test_generate_multiple_nodes_gets_one_template_each() -> None:
    text = dtmf_conf.generate(["546054", "546055"], command="/x/describe-request")
    assert "[functions-skydescribe-546054](!)" in text
    assert "[functions-skydescribe-546055](!)" in text
    assert "841 = cmd,/x/describe-request 546055 1" in text
    assert "[functions-skydescribe](!)" not in text  # ambiguous with several nodes
    assert ";MENU:" not in text


def test_per_node_template_names_survive_adding_a_node() -> None:
    """A stanza inheriting functions-skydescribe-<node> keeps working when a node is added."""
    before = dtmf_conf.generate(["546054"])
    after = dtmf_conf.generate(["546054", "546055"])
    assert "[functions-skydescribe-546054](!)" in before
    assert "[functions-skydescribe-546054](!)" in after


def test_generate_requires_a_node() -> None:
    with pytest.raises(ValueError):
        dtmf_conf.generate([])


def test_write_conf_only_replaces_files_it_generated(tmp_path: Path) -> None:
    path = tmp_path / "custom" / "skydescribe.conf"
    assert dtmf_conf.write_conf(path, "new " + dtmf_conf.GENERATED_MARKER)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644

    assert dtmf_conf.write_conf(path, "second " + dtmf_conf.GENERATED_MARKER)
    assert path.read_text().startswith("second")

    path.write_text('841 = cmd,sh -c "skywarnplus-ng describe --config x 1"')
    assert dtmf_conf.write_conf(path, "migrated " + dtmf_conf.GENERATED_MARKER)

    path.write_text("my own config")
    assert not dtmf_conf.write_conf(path, "x")
    assert path.read_text() == "my own config"
    assert dtmf_conf.write_conf(path, "forced", force=True)
    assert path.read_text() == "forced"


def test_write_conf_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("keep")
    link = tmp_path / "skydescribe.conf"
    link.symlink_to(target)
    with pytest.raises(OSError, match="symlink"):
        dtmf_conf.write_conf(link, "x", force=True)
    assert target.read_text() == "keep"


def test_write_conf_does_not_follow_a_planted_temp_symlink(tmp_path: Path) -> None:
    """The directory may be writable by asterisk: a symlink at the old fixed temp name is inert."""
    victim = tmp_path / "victim"
    victim.write_text("precious")
    victim.chmod(0o600)
    conf_dir = tmp_path / "rpt"
    conf_dir.mkdir()
    (conf_dir / ".skydescribe.conf.tmp").symlink_to(victim)

    path = conf_dir / "skydescribe.conf"
    assert dtmf_conf.write_conf(path, "new " + dtmf_conf.GENERATED_MARKER)
    assert victim.read_text() == "precious"
    assert stat.S_IMODE(victim.stat().st_mode) == 0o600
    assert path.read_text().startswith("new")
    assert not path.is_symlink()


def test_write_conf_leaves_no_temp_files_behind(tmp_path: Path) -> None:
    path = tmp_path / "skydescribe.conf"
    dtmf_conf.write_conf(path, dtmf_conf.GENERATED_MARKER)
    dtmf_conf.write_conf(path, "again " + dtmf_conf.GENERATED_MARKER)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["skydescribe.conf"]


def test_write_conf_cleans_up_when_the_write_fails(tmp_path: Path, monkeypatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(dtmf_conf.os, "rename", boom)
    with pytest.raises(OSError, match="disk full"):
        dtmf_conf.write_conf(tmp_path / "skydescribe.conf", "x")
    assert list(tmp_path.iterdir()) == []


def test_write_conf_refuses_symlinked_directory(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(OSError, match="symlink"):
        dtmf_conf.write_conf(link / "skydescribe.conf", "x")
    assert list(real.iterdir()) == []


def test_write_conf_warns_when_plain_template_disappears(tmp_path: Path, capsys) -> None:
    path = tmp_path / "skydescribe.conf"
    dtmf_conf.write_conf(path, dtmf_conf.generate(["546054"]))
    assert capsys.readouterr().err == ""

    dtmf_conf.write_conf(path, dtmf_conf.generate(["546054", "546055"]))
    err = capsys.readouterr().err
    assert "functions-skydescribe-<node>" in err and "WARNING" in err

    dtmf_conf.write_conf(path, dtmf_conf.generate(["546054", "546055", "546056"]))
    assert capsys.readouterr().err == ""  # nothing left to migrate


def test_conf_main_show_validates_nodes(capsys, monkeypatch) -> None:
    assert dtmf_conf.main(["--show", "--node", "546055", "--node", "546054"]) == 0
    out = capsys.readouterr().out
    assert out.index("546054") < out.index("546055")
    assert dtmf_conf.main(["--show", "--node", "12; rm"]) == 2
    monkeypatch.setattr(dtmf_conf, "local_nodes", list)
    assert dtmf_conf.main(["--show"]) == 1


def test_conf_main_writes_output(tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "skydescribe.conf"
    monkeypatch.setattr(dtmf_conf, "local_nodes", lambda: ["546054"])
    assert dtmf_conf.main(["--output", str(out)]) == 0
    assert "546054 9" in out.read_text()


# --- central: alert selection ---------------------------------------------------------


def _snapshot(event: str, counties: list[str], description: str = "d") -> dict[str, Any]:
    return {"event": event, "county_codes": counties, "description": description}


STATE = {
    "active_alerts": ["a1", "a2", "a3", "a4"],
    "last_alerts": OrderedDict(
        [
            ("expired", _snapshot("Flood Watch", ["TXC039"])),
            ("a1", _snapshot("Tornado Warning", ["TXC039"], "one")),
            ("a2", _snapshot("Flood Watch", ["TXC201"])),
            ("a3", _snapshot("Tornado Warning", ["TXC039"], "two")),
            ("a4", _snapshot("Heat Advisory", ["txc201"])),
        ]
    ),
}


def test_alerts_by_title_all_counties_groups_active_only_in_state_order() -> None:
    grouped = alerts_by_title_for_node(STATE, None)
    assert list(grouped) == ["Tornado Warning", "Flood Watch", "Heat Advisory"]
    assert [a["description"] for a in grouped["Tornado Warning"]] == ["one", "two"]
    assert len(grouped["Flood Watch"]) == 1  # the expired one is excluded


def test_alerts_by_title_filters_to_node_areas_case_insensitively() -> None:
    grouped = alerts_by_title_for_node(STATE, {"TXC201"})
    assert list(grouped) == ["Flood Watch", "Heat Advisory"]
    assert alerts_by_title_for_node(STATE, set()) == OrderedDict()


def test_alerts_by_title_tolerates_missing_state() -> None:
    assert alerts_by_title_for_node({}, None) == OrderedDict()
    assert alerts_by_title_for_node({"active_alerts": ["x"], "last_alerts": {"x": 1}}, None) == {}


# --- central: SSH client --------------------------------------------------------------


def _client(tmp_path: Path) -> RemoteHostClient:
    return RemoteHostClient(
        "uno",
        RemoteHostConfig(address="10.0.0.2"),
        tmp_path,
        identity_file=tmp_path / "id",
    )


async def test_client_wait_requests_calls_agent_with_long_timeout(tmp_path: Path) -> None:
    client = _client(tmp_path)
    calls: list[tuple[Any, ...]] = []

    async def fake_call(*args: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs["timeout"]))
        return {"ok": True, "requests": [{"node": 1, "index": 2}, "junk"]}

    client.call = fake_call  # type: ignore[method-assign]
    assert await client.wait_requests(25) == [{"node": 1, "index": 2}]
    assert calls == [(("wait-request", "25"), 25 + 30)]


async def test_client_wait_requests_tolerates_missing_list(tmp_path: Path) -> None:
    client = _client(tmp_path)

    async def fake_call(*args: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    client.call = fake_call  # type: ignore[method-assign]
    assert await client.wait_requests(0) == []


def test_old_agent_is_recognized() -> None:
    old = RemoteHostError("uno: unknown command: 'wait-request'", code="usage")
    assert is_unsupported_agent_error(old)
    assert not is_unsupported_agent_error(RemoteHostError("uno: usage: x", code="usage"))
    assert not is_unsupported_agent_error(RemoteHostError("unknown command", code="ssh"))


# --- central: listener ----------------------------------------------------------------


class FakeClient:
    def __init__(self, script: list[Any]):
        self.script = list(script)
        self.calls = 0

    async def wait_requests(self, wait_seconds: float) -> list[dict[str, Any]]:
        self.calls += 1
        if not self.script:
            await asyncio.sleep(3600)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeManager:
    def __init__(self, clients: dict[str, FakeClient]):
        self.clients = clients

    def get_remote_client(self, host: str) -> FakeClient:
        return self.clients[host]


@pytest.fixture
def fast(monkeypatch) -> None:
    monkeypatch.setattr(remote_describe, "MIN_POLL_CYCLE_SECONDS", 0.0)
    monkeypatch.setattr(remote_describe, "ERROR_BACKOFF_BASE_SECONDS", 0.01)
    monkeypatch.setattr(remote_describe, "ERROR_BACKOFF_MAX_SECONDS", 0.02)
    monkeypatch.setattr(remote_describe, "UNSUPPORTED_RETRY_SECONDS", 0.01)


async def _until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


async def test_listener_dispatches_requests_per_host(fast) -> None:
    seen: list[tuple[str, int, int, float]] = []

    async def handler(host: str, node: int, index: int, age: float) -> None:
        seen.append((host, node, index, age))

    uno = FakeClient([[{"node": 546054, "index": 1, "age_seconds": 0.4}]])
    cruz = FakeClient([[{"node": 546055, "index": 3, "age_seconds": 1}]])
    listener = RemoteDescribeListener(FakeManager({"uno": uno, "cruz": cruz}), handler)
    listener.sync(["uno", "cruz"])
    try:
        await _until(lambda: len(seen) == 2)
    finally:
        await listener.stop()
    assert sorted(seen) == [("cruz", 546055, 3, 1.0), ("uno", 546054, 1, 0.4)]


async def test_listener_drops_stale_malformed_and_repeated_requests(fast) -> None:
    seen: list[tuple[int, int]] = []

    async def handler(host: str, node: int, index: int, age: float) -> None:
        seen.append((node, index))

    batch = [
        {"node": 1, "index": 1, "age_seconds": 500},  # stale
        {"node": "x", "index": 1},  # malformed
        {"index": 1},  # malformed
        {"node": 2, "index": 1, "age_seconds": 0},
        {"node": 2, "index": 1, "age_seconds": 0},  # DTMF repeat
        {"node": 2, "index": 2, "age_seconds": 0},  # different alert is a new request
    ]
    listener = RemoteDescribeListener(FakeManager({"uno": FakeClient([batch])}), handler)
    listener.sync(["uno"])
    try:
        await _until(lambda: len(seen) == 2)
        await asyncio.sleep(0.05)
    finally:
        await listener.stop()
    assert sorted(seen) == [(2, 1), (2, 2)]


async def test_listener_survives_handler_errors(fast) -> None:
    seen: list[int] = []

    async def handler(host: str, node: int, index: int, age: float) -> None:
        seen.append(node)
        if node == 1:
            raise RuntimeError("tts exploded")

    batch = [{"node": 1, "index": 1}, {"node": 2, "index": 1}]
    listener = RemoteDescribeListener(FakeManager({"uno": FakeClient([batch])}), handler)
    listener.sync(["uno"])
    try:
        await _until(lambda: sorted(seen) == [1, 2])
    finally:
        await listener.stop()


async def test_listener_retries_after_ssh_errors(fast, caplog) -> None:
    seen: list[int] = []

    async def handler(host: str, node: int, index: int, age: float) -> None:
        seen.append(node)

    client = FakeClient(
        [
            RemoteHostError("uno: ssh failed", code="ssh"),
            RemoteHostError("uno: ssh failed", code="ssh"),
            [{"node": 7, "index": 1}],
        ]
    )
    listener = RemoteDescribeListener(FakeManager({"uno": client}), handler)
    with caplog.at_level("INFO"):
        listener.sync(["uno"])
        try:
            await _until(lambda: seen == [7])
        finally:
            await listener.stop()
    warnings = [
        r for r in caplog.records if r.levelname == "WARNING" and "poll failed" in r.message
    ]
    assert len(warnings) == 1  # only the first failure is loud
    assert any("recovered" in r.message for r in caplog.records)


async def test_listener_warns_once_about_old_agent_and_keeps_checking(fast, caplog) -> None:
    seen: list[int] = []

    async def handler(host: str, node: int, index: int, age: float) -> None:
        seen.append(node)

    old = RemoteHostError("uno: unknown command: 'wait-request'", code="usage")
    client = FakeClient([old, old, old, [{"node": 9, "index": 1}]])
    listener = RemoteDescribeListener(FakeManager({"uno": client}), handler)
    with caplog.at_level("WARNING"):
        listener.sync(["uno"])
        try:
            await _until(lambda: seen == [9])
        finally:
            await listener.stop()
    old_warnings = [r for r in caplog.records if "too old" in r.message]
    assert len(old_warnings) == 1


async def test_listener_sync_adds_and_removes_hosts(fast) -> None:
    async def handler(*args: Any) -> None:
        return None

    manager = FakeManager({"a": FakeClient([]), "b": FakeClient([])})
    listener = RemoteDescribeListener(manager, handler)
    listener.sync(["a"])
    assert listener.hosts == ["a"]
    task_a = listener._host_tasks["a"]
    listener.sync(["a", "b"])
    assert listener.hosts == ["a", "b"] and listener._host_tasks["a"] is task_a
    listener.sync(["b"])
    await asyncio.sleep(0)
    assert listener.hosts == ["b"] and task_a.cancelled()
    await listener.stop()
    assert listener.hosts == []


# --- central: service -----------------------------------------------------------------


class FakeAudioManager:
    def __init__(self) -> None:
        self.config = SimpleNamespace(tts=SimpleNamespace(output_format="wav"))


class FakeDescriber:
    instances: list["FakeDescriber"] = []

    def __init__(self, audio_manager: Any, descriptions_dir: Path, max_words: int = 150):
        self.descriptions_dir = descriptions_dir
        descriptions_dir.mkdir(parents=True, exist_ok=True)  # as the real manager does
        self.max_words = max_words
        self.calls: list[dict[str, Any]] = []
        FakeDescriber.instances.append(self)

    def describe_by_index_or_title(self, index_or_title, last_alerts, **kwargs):
        self.calls.append({"index": index_or_title, "alerts": last_alerts, **kwargs})
        path: Path = kwargs["output_path"]
        path.write_bytes(b"audio")
        return path


class FakeAsterisk:
    def __init__(self, result: bool = True) -> None:
        self.played: list[tuple[int, str, bool]] = []
        self.result = result

    async def play_audio_on_node(self, node: int, audio_path: Path) -> bool:
        self.played.append((node, audio_path.name, audio_path.exists()))
        return self.result


class FakeMobile:
    def __init__(self, zones: dict[int, set[str] | None]):
        self.zones = zones

    def get_effective_counties_for_node(self, node: int) -> set[str] | None:
        return self.zones[node]


def _app(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    asterisk = AsteriskConfig(
        nodes=[
            NodeConfig(number=546050),
            NodeConfig(number=546054, host="uno"),
            NodeConfig(number=546055, host="uno", counties=["TXC201"]),
        ]
    )
    config = SimpleNamespace(
        asterisk=asterisk,
        skydescribe=SimpleNamespace(enabled=True, descriptions_dir=tmp_path / "desc", max_words=99),
    )
    app = SimpleNamespace(
        config=config,
        state=STATE,
        mobile_county_service=FakeMobile({546054: None, 546055: {"TXC201"}}),
        audio_manager=FakeAudioManager(),
        asterisk_manager=FakeAsterisk(),
    )
    for key, value in overrides.items():
        setattr(app, key, value)
    return app


@pytest.fixture
def fake_describer(monkeypatch) -> type[FakeDescriber]:
    FakeDescriber.instances = []
    monkeypatch.setattr("skywarnplus_ng.skydescribe.manager.SkyDescribeManager", FakeDescriber)
    return FakeDescriber


async def test_service_describes_for_requesting_node_and_cleans_up(tmp_path, fake_describer):
    app = _app(tmp_path)
    assert await RemoteDescribeService(app).handle("uno", 546055, 2, 0.5) is True

    (describer,) = fake_describer.instances
    (call,) = describer.calls
    assert call["index"] == "2" and call["asterisk_nodes"] is None
    # Node 546055 only monitors TXC201: Flood Watch + Heat Advisory, not the tornado alerts.
    assert list(call["alerts"]) == ["Flood Watch", "Heat Advisory"]
    assert describer.max_words == 99
    ((node, name, existed),) = app.asterisk_manager.played
    assert node == 546055 and existed is True
    assert name.startswith("describe_uno_546055_") and name.endswith(".wav")
    assert not list((tmp_path / "desc").glob("describe_*"))  # temporary audio removed


async def test_service_uses_all_alerts_for_unrestricted_node(tmp_path, fake_describer):
    await RemoteDescribeService(_app(tmp_path)).handle("uno", 546054, 1)
    assert list(fake_describer.instances[0].calls[0]["alerts"]) == [
        "Tornado Warning",
        "Flood Watch",
        "Heat Advisory",
    ]


async def test_service_concurrent_requests_use_distinct_files(tmp_path, fake_describer):
    app = _app(tmp_path)
    service = RemoteDescribeService(app)
    await asyncio.gather(service.handle("uno", 546054, 1), service.handle("uno", 546055, 1))
    names = [name for _, name, _ in app.asterisk_manager.played]
    assert len(set(names)) == 2


async def test_service_falls_back_to_node_counties_without_gps_service(tmp_path, fake_describer):
    app = _app(tmp_path, mobile_county_service=None)
    await RemoteDescribeService(app).handle("uno", 546055, 1)
    assert list(fake_describer.instances[0].calls[0]["alerts"]) == ["Flood Watch", "Heat Advisory"]


@pytest.mark.parametrize(
    "host, node",
    [("uno", 546050), ("other", 546054), ("uno", 999999)],
)
async def test_service_ignores_nodes_not_configured_on_that_host(
    tmp_path, fake_describer, host, node
):
    app = _app(tmp_path)
    assert await RemoteDescribeService(app).handle(host, node, 1) is False
    assert fake_describer.instances == [] and app.asterisk_manager.played == []


async def test_service_respects_disabled_skydescribe_and_missing_components(
    tmp_path, fake_describer
):
    app = _app(tmp_path)
    app.config.skydescribe.enabled = False
    assert await RemoteDescribeService(app).handle("uno", 546054, 1) is False
    assert (
        await RemoteDescribeService(_app(tmp_path, asterisk_manager=None)).handle("uno", 546054, 1)
        is False
    )
    assert (
        await RemoteDescribeService(_app(tmp_path, audio_manager=None)).handle("uno", 546054, 1)
        is False
    )
    assert fake_describer.instances == []


async def test_service_reports_failed_audio_and_failed_playback(tmp_path, monkeypatch):
    class Failing(FakeDescriber):
        def describe_by_index_or_title(self, *args, **kwargs):
            return None

    monkeypatch.setattr("skywarnplus_ng.skydescribe.manager.SkyDescribeManager", Failing)
    app = _app(tmp_path)
    assert await RemoteDescribeService(app).handle("uno", 546054, 1) is False
    assert app.asterisk_manager.played == []

    monkeypatch.setattr("skywarnplus_ng.skydescribe.manager.SkyDescribeManager", FakeDescriber)
    app = _app(tmp_path, asterisk_manager=FakeAsterisk(result=False))
    assert await RemoteDescribeService(app).handle("uno", 546054, 1) is False
    assert not list((tmp_path / "desc").glob("describe_*"))  # still cleaned up


# --- local describe command no longer targets remote nodes ----------------------------


def test_local_describe_only_plays_on_local_nodes(tmp_path, monkeypatch):
    from skywarnplus_ng.cli import handle_describe_command

    captured: dict[str, Any] = {}

    class Manager:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def describe_by_index_or_title(self, **kwargs: Any):
            captured.update(kwargs)
            out = tmp_path / "describe.wav"
            out.write_bytes(b"x")
            return out

    config = SimpleNamespace(
        asterisk=AsteriskConfig(
            nodes=[546050, NodeConfig(number=546051), NodeConfig(number=546054, host="uno")]
        ),
        data_dir=tmp_path,
        audio=None,
        skydescribe=SimpleNamespace(descriptions_dir=tmp_path, max_words=10),
    )
    monkeypatch.setattr("skywarnplus_ng.core.config.AppConfig.from_yaml", lambda path=None: config)
    monkeypatch.setattr("skywarnplus_ng.audio.manager.AudioManager", lambda cfg: object())
    monkeypatch.setattr("skywarnplus_ng.skydescribe.manager.SkyDescribeManager", Manager)
    monkeypatch.setattr(
        "skywarnplus_ng.core.state.ApplicationState.load_state",
        lambda self: {"last_alerts": {"a": {"event": "Tornado Warning"}}},
    )
    with pytest.raises(SystemExit) as exit_info:
        asyncio.run(handle_describe_command("cfg.yaml", "1"))
    assert exit_info.value.code == 0
    assert captured["asterisk_nodes"] == [546050, 546051]


# --- application wiring ---------------------------------------------------------------


class _WiringApp:
    """Just enough of SkywarnPlusApplication for _sync_remote_describe_listener."""

    def __init__(self, hosts: list[str], enabled: bool = True):
        self.asterisk_manager = SimpleNamespace(remote_hosts_in_use=lambda: list(hosts))
        self.config = SimpleNamespace(skydescribe=SimpleNamespace(enabled=enabled))
        self.remote_describe_listener = None
        self.tracked: list[Any] = []

    def _track_background_task(self, coro: Any) -> None:
        self.tracked.append(asyncio.ensure_future(coro))


async def test_app_starts_stops_and_updates_listener(fast) -> None:
    from skywarnplus_ng.core.application import SkywarnPlusApplication

    sync = SkywarnPlusApplication._sync_remote_describe_listener
    app = _WiringApp(["uno"])
    sync(app)
    assert app.remote_describe_listener is not None and app.remote_describe_listener.hosts == [
        "uno"
    ]

    listener = app.remote_describe_listener
    app.asterisk_manager.remote_hosts_in_use = lambda: ["uno", "dos"]
    sync(app)
    assert app.remote_describe_listener is listener and listener.hosts == ["dos", "uno"]

    app.config.skydescribe.enabled = False  # turned off in the dashboard
    sync(app)
    assert app.remote_describe_listener is None
    await asyncio.gather(*app.tracked)
    assert listener.hosts == []


def test_app_listener_needs_a_running_loop() -> None:
    from skywarnplus_ng.core.application import SkywarnPlusApplication

    app = _WiringApp(["uno"])
    SkywarnPlusApplication._sync_remote_describe_listener(app)
    assert app.remote_describe_listener is None


async def test_app_without_remote_nodes_starts_nothing() -> None:
    from skywarnplus_ng.core.application import SkywarnPlusApplication

    app = _WiringApp([])
    SkywarnPlusApplication._sync_remote_describe_listener(app)
    assert app.remote_describe_listener is None
