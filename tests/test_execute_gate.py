"""An agent's request to run a person's action waits for a person, with no
deadline, and an approved one is run by the daemon (claunch-8p9oy).

What these pin (the issue's (a)-(g) and the plan's additions):

* filing runs nothing and leaves the request pending, with the command it
  would run fixed now; time never approves it;
* approve runs the executor once with the fixed argv and types one result
  block (exit, stdout/stderr, file path and sha256) into the asker; reject
  runs nothing and tells the asker;
* the arguments cannot be changed after filing: a key outside the action's
  fields is refused, the output path is the daemon's, and a second ask is a
  new request (or the same one, never an edit of it);
* the same session + action + normalised args while pending, or the same
  request_id, returns the existing request;
* the run limit ends the process group and the request fails (timeout);
* a pending request survives a reload; a running one comes back lost and the
  asker is told;
* the command runs as the person: its environment has no session variables,
  and the real ``permissions.allows`` reads that as a person, while an agent
  actor marked ``via: execute-gate`` is still refused;
* the routes: an agent files (202), a person answers, an agent's answer is
  refused; the CLI and the MCP tool file as the calling session.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time

import pytest

from claude_launcher import permissions
from claude_launcher.daemon import actors, execute_actions, execute_gate
from claude_launcher.daemon.execute_gate import Action, ExecuteGate, GateRefused

from test_daemon_wedge import _stub_connect


# --------------------------------------------------------------------------- #
# a test action and a fake runner
# --------------------------------------------------------------------------- #
def _check(args):
    if not str(args.get("name") or "").strip():
        raise GateRefused(400, "name is required")
    return {"name": str(args["name"]).strip(), "loud": bool(args.get("loud"))}


def _command(args, board, out_dir):
    argv = ["tool", "make", args["name"], f"--out={out_dir / 'made.txt'}"]
    if args["loud"]:
        argv.append("--loud")
    return argv


TEST_ACTION = Action(id="test.make", title="make a thing", effects="writes made.txt",
                     fields=("name", "loud"), check=_check, command=_command,
                     timeout=5.0, outputs=("made.txt",))


@pytest.fixture(autouse=True)
def _registered():
    execute_gate.register(TEST_ACTION)
    yield
    execute_gate._ACTIONS.pop(TEST_ACTION.id, None)


class Runner:
    """Records each call; writes the output file the command names."""

    def __init__(self, code=0, out="made it\n", err="", timed_out=False):
        self.calls = []
        self.code, self.out, self.err, self.timed_out = code, out, err, timed_out

    async def __call__(self, argv, cwd, env, timeout):
        self.calls.append({"argv": list(argv), "cwd": cwd, "env": dict(env),
                           "timeout": timeout})
        for a in argv:
            if a.startswith("--out="):
                with open(a[len("--out="):], "w", encoding="utf-8") as fh:
                    fh.write("the product\n")
        return self.code, self.out, self.err, self.timed_out


def _gate(tmp_path, runner=None, env=None):
    told = []
    gate = ExecuteGate(path=tmp_path / execute_gate.FILE,
                       notify=lambda to, msg: told.append((to, msg)) or True,
                       runner=runner or Runner(), env=env)
    return gate, told


def _file(gate, **kw):
    kw.setdefault("session", "w1")
    kw.setdefault("action_id", "test.make")
    kw.setdefault("args", {"name": "box"})
    kw.setdefault("reason", "the box is needed")
    return gate.submit(**kw)


def _approve(gate, rid):
    async def run():
        rec = gate.approve(rid, decided_by="web")
        await gate.wait()
        return rec
    return asyncio.run(run())


# --------------------------------------------------------------------------- #
# the gate
# --------------------------------------------------------------------------- #
def test_filing_is_pending_and_runs_nothing(home, tmp_path):
    runner = Runner()
    gate, told = _gate(tmp_path, runner)
    rec = _file(gate)
    assert rec["status"] == "pending"
    assert rec["argv"][:3] == ["tool", "make", "box"]
    assert rec["command"] == execute_gate.command_line(rec["argv"])
    assert rec["command"].startswith("tool make box ")
    assert "deadline" not in rec
    assert runner.calls == [] and told == []
    reply = execute_gate.pending_reply(rec)
    assert reply["pending"] is True and "do not poll" in reply["note"]


def test_time_never_approves(home, tmp_path, monkeypatch):
    runner = Runner()
    gate, told = _gate(tmp_path, runner)
    rid = _file(gate)["id"]
    later = time.time() + 30 * 24 * 3600
    monkeypatch.setattr(time, "time", lambda: later)
    gate.list()
    gate.retell()
    reloaded, _ = _gate(tmp_path, runner)
    assert reloaded.get(rid)["status"] == "pending"
    assert runner.calls == [] and told == []


def test_approve_runs_once_and_tells_one_block(home, tmp_path):
    runner = Runner(out="x" * 3000, err="warn\n")
    gate, told = _gate(tmp_path, runner)
    rec = _file(gate)
    _approve(gate, rec["id"])
    assert len(runner.calls) == 1
    assert runner.calls[0]["argv"] == rec["argv"]
    done = gate.get(rec["id"])
    assert done["status"] == "done" and done["exit"] == 0
    assert done["ran_as"] == {"kind": "user", "via": "execute-gate", "name": "web"}
    assert len(told) == 1 and told[0][0] == "w1"
    block = told[0][1]
    assert block.startswith(f"[claunch execute-request {rec['id']}] test.make done")
    assert "exit: 0" in block
    product = os.path.join(rec["out_dir"], "made.txt")
    digest = hashlib.sha256(open(product, "rb").read()).hexdigest()
    assert f"file: {product} sha256 {digest}" in block
    # head and tail of a long stream, the whole in a file
    assert "characters cut" in block and f"full: {done['stdout_path']}" in block
    assert open(done["stdout_path"], encoding="utf-8").read() == "x" * 3000
    # a second press finds nothing pending
    assert gate.approve(rec["id"]) is None
    assert len(runner.calls) == 1


def test_reject_runs_nothing_and_tells_the_asker(home, tmp_path):
    runner = Runner()
    gate, told = _gate(tmp_path, runner)
    rec = _file(gate)
    out = gate.reject(rec["id"], decided_by="web")
    assert out["status"] == "rejected"
    assert runner.calls == []
    assert len(told) == 1
    assert told[0][1].startswith(f"[claunch execute-request {rec['id']}] test.make rejected")
    assert _approve(gate, rec["id"]) is None and runner.calls == []


def test_a_failed_run_is_failed(home, tmp_path):
    gate, told = _gate(tmp_path, Runner(code=3, err="boom"))
    rec = _file(gate)
    _approve(gate, rec["id"])
    assert gate.get(rec["id"])["status"] == "failed"
    assert "exit: 3" in told[0][1] and "boom" in told[0][1]


def test_arguments_cannot_be_tampered_with(home, tmp_path):
    runner = Runner()
    gate, _ = _gate(tmp_path, runner)
    # a key the action does not declare, the output path among them
    with pytest.raises(GateRefused) as err:
        _file(gate, args={"name": "box", "out": "/etc/passwd"})
    assert err.value.status == 400 and "out" in str(err.value)
    with pytest.raises(GateRefused):
        _file(gate, args="--out=/etc/passwd")
    rec = _file(gate)
    # the record handed out is a copy: changing it changes nothing that runs
    rec["argv"].append("--evil")
    rec["args"]["name"] = "other"
    _approve(gate, rec["id"])
    assert runner.calls[0]["argv"] == gate.get(rec["id"])["argv"]
    assert "--evil" not in runner.calls[0]["argv"]
    assert runner.calls[0]["argv"][2] == "box"
    # the output path is the daemon's
    assert gate.get(rec["id"])["out_dir"].startswith(str(tmp_path / execute_gate.RESULTS))


def test_the_same_ask_returns_the_pending_request(home, tmp_path):
    gate, _ = _gate(tmp_path)
    first = _file(gate, args={"name": "box", "loud": False})
    again = _file(gate, args={"name": " box "})
    assert again["id"] == first["id"] and again["existing"] is True
    other = _file(gate, args={"name": "box", "loud": True})
    assert other["id"] != first["id"]
    elsewhere = _file(gate, session="w2")
    assert elsewhere["id"] != first["id"]


def test_request_id_ties_retries(home, tmp_path):
    gate, _ = _gate(tmp_path)
    first = _file(gate, request_id="ask-1")
    gate.reject(first["id"])
    # settled or not, the same request_id is the same request
    again = _file(gate, request_id="ask-1", args={"name": "else"})
    assert again["id"] == first["id"] and again["status"] == "rejected"
    with pytest.raises(GateRefused):
        _file(gate, request_id="bad id!")


def test_unknown_action_is_refused(home, tmp_path):
    gate, _ = _gate(tmp_path)
    with pytest.raises(GateRefused) as err:
        _file(gate, action_id="no.such")
    assert err.value.status == 404 and "test.make" in str(err.value)


def test_pending_survives_a_reload(home, tmp_path):
    gate, _ = _gate(tmp_path)
    rid = _file(gate)["id"]
    reloaded, told = _gate(tmp_path)
    rec = reloaded.get(rid)
    assert rec["status"] == "pending" and rec["argv"][:3] == ["tool", "make", "box"]
    assert told == []


def test_a_running_request_comes_back_lost_and_the_asker_is_told(home, tmp_path):
    gate, _ = _gate(tmp_path)
    rid = _file(gate)["id"]
    gate.records[rid]["status"] = "running"
    gate._save()
    reloaded, told = _gate(tmp_path)
    assert reloaded.records[rid]["status"] == "lost"
    reloaded.list()
    assert len(told) == 1 and "lost" in told[0][1] and "not run again" in told[0][1]
    reloaded.list()
    assert len(told) == 1


def test_only_the_asker_withdraws(home, tmp_path):
    runner = Runner()
    gate, _ = _gate(tmp_path, runner)
    rid = _file(gate)["id"]
    with pytest.raises(GateRefused) as err:
        gate.withdraw(rid, session="w2")
    assert err.value.status == 403
    assert gate.withdraw(rid, session="w1")["status"] == "withdrawn"
    assert _approve(gate, rid) is None and runner.calls == []


def test_settled_records_are_trimmed_pending_kept(home, tmp_path):
    gate, _ = _gate(tmp_path)
    keep = _file(gate, args={"name": "keep"})["id"]
    for i in range(execute_gate.KEEP_SETTLED + 5):
        rid = _file(gate, args={"name": f"n{i}"})["id"]
        gate.reject(rid)
    settled = [r for r in gate.records.values() if r["status"] == "rejected"]
    assert len(settled) == execute_gate.KEEP_SETTLED
    assert gate.records[keep]["status"] == "pending"


# --------------------------------------------------------------------------- #
# the real runner: time limit and process group
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX")
def test_the_run_limit_ends_the_process_group(home, tmp_path):
    marker = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(marker)!r}, 'w').write(str(p.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )

    async def run():
        return await execute_gate.run_command(
            [sys.executable, "-c", script], str(tmp_path), dict(os.environ), 1.5)

    started = time.monotonic()
    code, out, _err, timed_out = asyncio.run(run())
    assert timed_out is True and code != 0 and "started" in out
    assert time.monotonic() - started < 30
    pid = int(marker.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the grandchild outlived the run limit")


def test_a_timed_out_run_fails_with_timeout(home, tmp_path):
    gate, told = _gate(tmp_path, Runner(code=-15, timed_out=True))
    rec = _file(gate)
    _approve(gate, rec["id"])
    done = gate.get(rec["id"])
    assert done["status"] == "failed" and done["timed_out"] is True
    assert "failed (timeout after 5s" in told[0][1]


# --------------------------------------------------------------------------- #
# the command runs as the person
# --------------------------------------------------------------------------- #
SESSION_ENV = {"CLAUNCH_SESSION": "w1", "CLAUNCH_SCRATCH": "/s", "CLAUNCH_TEST_DIR": "/t",
               "CLAUNCH_MCP_TOKEN": "tok", "PATH": "/bin"}


def test_the_command_env_has_no_session_and_reads_as_a_person(home, tmp_path):
    runner = Runner()
    gate, _ = _gate(tmp_path, runner, env=SESSION_ENV)
    _approve(gate, _file(gate)["id"])
    env = runner.calls[0]["env"]
    assert env == {"PATH": "/bin"}
    # what the CLI under it declares (cli_spec._actor): nothing, so the
    # daemon reads it as the person, and the real table lets a person through
    assert actors.env_header(env) is None
    person = {"kind": "user", "via": "cli"}
    assert permissions.allows("milestone.export", person)[0] is True
    # with the session still in the env it would be the agent, refused
    assert actors.parse_header(actors.env_header(SESSION_ENV))["kind"] == "agent"
    agent = actors.parse_header(actors.env_header(SESSION_ENV))
    assert permissions.allows("milestone.export", agent)[0] is False


def test_the_execute_gate_mark_grants_nothing(home):
    marked = actors.make("agent", "w1", via=execute_gate.VIA)
    assert permissions.allows("milestone.export", marked)[0] is False


# --------------------------------------------------------------------------- #
# milestone.export
# --------------------------------------------------------------------------- #
def test_milestone_export_is_registered_with_its_five_fields(home, tmp_path):
    act = execute_gate.action("milestone.export")
    assert act is execute_actions.MILESTONE_EXPORT
    assert tuple(act.fields) == ("spec", "milestone", "server", "frames", "drop_unincluded")
    assert act.timeout == 300.0
    args = execute_gate.normalise(act, {"spec": "m1", "milestone": "M2",
                                        "server": "http://gds6:8080", "frames": ["a", "b"],
                                        "drop_unincluded": "true"})
    argv = act.command(args, "/repo", tmp_path / "x1")
    assert argv[:6] == [sys.executable, "-m", "claude_launcher.cli", "milestone", "gds6",
                        "export"]
    assert argv[6:] == ["--spec=m1", "--board=/repo", "--milestone=M2",
                        "--server=http://gds6:8080", "--frames=a,b", "--drop-unincluded",
                        f"--out={tmp_path / 'x1' / 'spec.yaml'}"]


@pytest.mark.parametrize("args", [
    {"spec": "m1", "out": "/tmp/x"},
    {"spec": ""},
    {"spec": "--board=/etc"},
    {"spec": "m1", "server": "http://user:pw@gds6"},
    {"spec": "m1", "server": "file:///etc/passwd"},
    {"spec": "m1", "frames": "a,-x"},
    {"spec": "m1", "drop_unincluded": "maybe"},
])
def test_milestone_export_refuses(home, args):
    with pytest.raises(GateRefused) as err:
        execute_gate.normalise(execute_gate.action("milestone.export"), args)
    assert err.value.status == 400


# --------------------------------------------------------------------------- #
# the routes
# --------------------------------------------------------------------------- #
BEARER = {"Authorization": "Bearer sekrit"}


def test_the_routes(home, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        runner = Runner()
        told = []
        gate = app["execute_gate"]
        gate._runner = runner
        gate._notify = lambda to, msg: told.append((to, msg)) or True
        gate.manager = None
        client = TestClient(TestServer(app))
        await client.start_server()
        agent = {**BEARER, actors.HEADER: "agent:w1"}
        try:
            body = {"action": "test.make", "args": {"name": "box"}, "reason": "needed"}
            resp = await client.post("/api/execute-requests", json=body, headers=agent)
            assert resp.status == 202, await resp.text()
            out = await resp.json()
            rid = out["execute_request"]
            assert out["pending"] is True and out["request"]["session"] == "w1"
            again = await client.post("/api/execute-requests", json=body, headers=agent)
            assert again.status == 200 and (await again.json())["execute_request"] == rid

            # a person's shell has nothing to ask
            resp = await client.post("/api/execute-requests", json=body, headers=BEARER)
            assert resp.status == 400
            # an unknown key
            resp = await client.post("/api/execute-requests", headers=agent,
                                     json={"action": "test.make",
                                           "args": {"name": "b", "out": "/x"}})
            assert resp.status == 400

            listed = await (await client.get("/api/execute-requests", headers=BEARER)).json()
            assert [(r["id"], r["status"]) for r in listed["requests"]] == [(rid, "pending")]
            assert "test.make" in [a["id"] for a in listed["actions"]]

            # an agent (or a workflow) cannot answer
            for who in ("agent:w2", "cflow"):
                resp = await client.post(f"/api/execute-requests/{rid}/approve",
                                         headers={**BEARER, actors.HEADER: who})
                assert resp.status == 403
            resp = await client.post(f"/api/execute-requests/{rid}/reject",
                                     headers={**BEARER, actors.HEADER: "agent:w1"})
            assert resp.status == 403
            assert runner.calls == []

            resp = await client.post(f"/api/execute-requests/{rid}/approve", headers=BEARER)
            assert resp.status == 200, await resp.text()
            await gate.wait()
            assert len(runner.calls) == 1 and [t for t, _ in told] == ["w1"]
            got = await (await client.get(f"/api/execute-requests/{rid}",
                                          headers=BEARER)).json()
            assert got["request"]["status"] == "done"
            resp = await client.post(f"/api/execute-requests/{rid}/approve", headers=BEARER)
            assert resp.status == 409

            # withdraw: the asker only
            body2 = {"action": "test.make", "args": {"name": "two"}}
            rid2 = (await (await client.post("/api/execute-requests", json=body2,
                                             headers=agent)).json())["execute_request"]
            resp = await client.post(f"/api/execute-requests/{rid2}/withdraw", json={},
                                     headers={**BEARER, actors.HEADER: "agent:w2"})
            assert resp.status == 403
            resp = await client.post(f"/api/execute-requests/{rid2}/withdraw", json={},
                                     headers=agent)
            assert resp.status == 200
            assert len(runner.calls) == 1
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the CLI and the MCP tool file as the calling session
# --------------------------------------------------------------------------- #
def test_the_tool_files_as_the_caller(home, monkeypatch):
    from claude_launcher import execute_mcp

    posted = []

    class Client:
        def post(self, path, body, **kw):
            posted.append((path, body))
            return {"pending": True, "execute_request": "abc"}

    _stub_connect(monkeypatch, execute_mcp.daemon_client, Client)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    out = execute_mcp.call_tool("execute_request", {
        "action": "milestone.export", "args": {"spec": "m1"}, "reason": "r",
        "request_id": "k"})
    assert out["pending"] is True
    assert posted == [("/api/execute-requests", {
        "action": "milestone.export", "args": {"spec": "m1"}, "reason": "r",
        "request_id": "k"})]
    with pytest.raises(execute_mcp.ExecuteRequestError):
        execute_mcp.call_tool("execute_request", {})
    monkeypatch.delenv("CLAUNCH_SESSION")
    with pytest.raises(execute_mcp.ExecuteRequestError):
        execute_mcp.call_tool("execute_request", {"action": "milestone.export"})
    tool = execute_mcp.TOOLS[0]
    assert "no deadline" in tool["description"]


def test_the_cli_files_and_does_not_wait(home, monkeypatch, capsys):
    from claude_launcher import cli, cli_execute

    posted = []

    class Client:
        def post(self, path, body):
            posted.append((path, body))
            return {"pending": True, "execute_request": "abc", "note": "do not poll",
                    "request": {"id": "abc", "status": "pending", "command": "c"}}

    monkeypatch.setattr(cli_execute, "_client", lambda: Client())
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    code = cli.main(["execute-request", "milestone.export", "--arg", "spec=m1",
                     "--arg", "drop_unincluded=true", "--reason", "r"])
    assert code == 0
    assert posted == [("/api/execute-requests", {
        "action": "milestone.export", "args": {"spec": "m1", "drop_unincluded": "true"},
        "reason": "r", "request_id": ""})]
    assert "filed: execute request abc" in capsys.readouterr().out
    # a person's shell: run the action directly
    monkeypatch.delenv("CLAUNCH_SESSION")
    assert cli.main(["execute-request", "milestone.export", "--arg", "spec=m1"]) == 64
    assert len(posted) == 1
    assert "directly" in capsys.readouterr().err


def test_milestone_export_argv_parses_with_the_real_cli(home, tmp_path):
    """The argv the daemon runs is one the CLI's own parser takes, with every
    field landing on its option (the executor is never faked here)."""
    from claude_launcher import cli

    act = execute_gate.action("milestone.export")
    args = execute_gate.normalise(act, {"spec": "m1", "milestone": "M2",
                                        "server": "http://gds6:8080", "frames": "a,b",
                                        "drop_unincluded": True})
    argv = act.command(args, str(tmp_path), tmp_path / "x1")
    assert argv[1:3] == ["-m", "claude_launcher.cli"]
    parser = cli.build_parser(argv[3:])
    # TODO(claunch-8p9oy): drop once this branch is rebased on claunch-y1m97,
    # which adds `milestone gds6 export`; this branch lands after it.
    try:
        parser.parse_args(["milestone", "gds6", "export", "--spec=m1"])
    except SystemExit:
        pytest.skip("this base has no `milestone gds6 export` yet (claunch-y1m97)")
    try:
        ns = parser.parse_args(argv[3:])
    except SystemExit:
        pytest.fail(f"the CLI refused {argv[3:]}")
    assert (ns.op, ns.spec, ns.board, ns.milestone, ns.server, ns.frames,
            ns.drop_unincluded, ns.out) == (
        "export", "m1", str(tmp_path), "M2", "http://gds6:8080", "a,b", True,
        str(tmp_path / "x1" / "spec.yaml"))
