"""A ``session`` delegation outside the main run, ``session_inputs``, and the
person-only start input refused to a managed session (claunch-yunqs).

* The child's parent is the run slot's *session* (``store.session_of``): a
  side run (``own+direct``) and a called procedure's run (``own~c1``) once
  sent their scope as the parent name, the daemon answered 404 and the
  delegation fell to the next executor.
* A procedure merged by a static ``- call:`` keeps its ``routing_slots``, and
  its slot id has the include's form ``<file name>/<slot>``.
* ``session_inputs`` gives the child's ``session_workflow`` run more start
  inputs; a name the workflow does not declare reroutes the delegation.
* ``set_by: [user]``-only inputs are refused to a managed session that
  declares itself (API header, CLI ``CLAUNCH_SESSION``), the driver's parent
  excepted.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import executors, frontend, inputs, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_clock, cflow2_exec

CAPS = {"session.spawn": True, "subagent.spawn": True, "mcp.claunch": True}


class FakeSession:
    def __init__(self, name, cwd):
        self.sdef = SimpleNamespace(name=name, cwd=cwd)
        self.exited = False
        self.delivered = []

    def queue_delivery(self, text):
        self.delivered.append(text)
        return True


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    executors.register(None)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    yield
    executors.register(None)


# -- the four shapes of impl-0's repro -------------------------------------------

SLOTS = """
routing_slots:
  kid:
    label: kid
    default: {model: large}
"""
TASK = """
  t:
    prompt: do it
    returns: {ok: {v: str}}
    executor: [session, subagent]
    routing_slot: kid
"""
TASK_NOSLOT = TASK.replace("    routing_slot: kid\n", "")

LAYER = {
    "proc": "cflow: 2\nname: proc\nkind: procedure\n" + SLOTS + "nodes:" + TASK + "body: [t]\n",
    "proc2": "cflow: 2\nname: proc2\nkind: procedure\nnodes:" + TASK_NOSLOT + "body: [t]\n",
    "side-direct": "cflow: 2\nname: side-direct\n" + SLOTS + "nodes:" + TASK + "body: [t]\n",
    "side-call": "cflow: 2\nname: side-call\nbody:\n  - call: proc\n",
    "side-call2": "cflow: 2\nname: side-call2\nbody:\n  - call: proc2\n",
    "mainwf": textwrap.dedent("""\
        cflow: 2
        name: mainwf
        sides: {direct: side-direct, viacall: side-call, viacall2: side-call2}
        """) + SLOTS + "nodes:" + TASK + textwrap.dedent("""\
          hold: {prompt: hold}
          caller: {prompt: call proc, calls: [proc, proc2]}
        body: [caller, hold]
        """),
}


def _project(tmp_path):
    proj = tmp_path / "proj"
    layer = proj / ".claunch" / "workflows" / "v2"
    layer.mkdir(parents=True)
    for name, src in LAYER.items():
        (layer / f"{name}.yaml").write_text(src, encoding="utf-8")
    (proj / ".git").mkdir()
    return proj


def _spawning_clock(proj, tmp_path):
    """A clock whose spawn answers like ``h_session_spawn``: a parent the
    manager does not know is refused (the daemon's 404)."""
    mgr = FakeManager(FakeSession("own", str(proj)))
    calls = []

    def spawn(parent, body):
        calls.append({"parent": parent, "model": body.get("model"),
                      "scope": body.get("task", "")})
        if parent not in mgr.sessions:
            raise cflow2_exec.SpawnRefused(f"404 no session {parent!r}")
        kid = f"kid{len(calls)}"
        mgr.sessions[kid] = FakeSession(kid, str(tmp_path / kid))
        return kid

    clock = cflow2_clock.Cflow2Clock(mgr, poll=5, probe_runner=None, threaded=False,
                                     spawn=spawn)
    clock.scan()
    chart = runtime.load_definition("mainwf", str(proj))
    runtime.start(chart, cwd=str(proj), scope="own", caps=CAPS, driver="own")
    return clock, calls


def _delegation(proj, scope):
    st = runtime.status(cwd=str(proj), scope=scope, tick=False)
    [d] = st["delegations"]
    return d


@pytest.mark.parametrize("side, model", [
    ("direct", "large"),     # a side run declaring the task itself
    ("viacall", "large"),    # a side run's static call, the procedure has the slot
    ("viacall2", None),      # a side run's static call, no slot
])
def test_a_side_runs_session_child_is_spawned_under_the_session(tmp_path, side, model):
    proj = _project(tmp_path)
    clock, calls = _spawning_clock(proj, tmp_path)
    runtime.start_side(side, cwd=str(proj), main="own", caps=CAPS)
    clock.scan()
    [call] = calls
    assert call["parent"] == "own"
    assert call["model"] == model
    d = _delegation(proj, f"own@main+{side}")
    assert d["executor"] == "session" and d["child"] == "kid1" and not d.get("reroutes")


def test_a_called_procedures_session_child_is_spawned_under_the_session(tmp_path):
    """The dynamic call's run is ``own~c1``; its routing slot (``proc/kid``)
    resolves there too."""
    proj = _project(tmp_path)
    clock, calls = _spawning_clock(proj, tmp_path)
    got = runtime.call("proc", "caller", {}, cwd=str(proj), scope="own", mode="inline")
    scope = got["called"]["scope"]
    assert scope.endswith("~c1")
    clock.scan()
    [call] = calls
    assert call["parent"] == "own" and call["model"] == "large"
    d = _delegation(proj, scope)
    assert d["executor"] == "session" and d["child"] == "kid1" and not d.get("reroutes")


# -- a static call keeps the procedure's routing slots ----------------------------

def test_a_statically_called_procedure_keeps_its_routing_slot(tmp_path):
    proj = _project(tmp_path)
    chart = runtime.load_definition("side-call", str(proj))
    [node] = [n.props for n in chart.nodes.values() if n.props.get("routing_slot")]
    # the same form an include gives: <the merged file's name>/<slot>
    assert node["routing_slot_id"] == "proc/kid"
    assert node["routing_slot_decl"]["default"] == {"model": "large"}


# -- session_inputs ----------------------------------------------------------------

JOB = textwrap.dedent("""\
    cflow: 2
    name: job-v2
    inputs:
      delegation: {type: string, default: ""}
      mode: {type: string, default: ""}
      size: {type: int, default: 0}
    nodes:
      w: {prompt: work}
    body: [w]
    """)


def _job_run(tmp_path, session_inputs):
    cwd = tmp_path / "run"
    layer = cwd / ".claunch" / "workflows" / "v2"
    layer.mkdir(parents=True)
    (layer / "job-v2.yaml").write_text(JOB, encoding="utf-8")
    (cwd / ".git").mkdir()
    mgr = FakeManager(FakeSession("own", str(cwd)))
    bodies = []

    def spawn(parent, body):
        bodies.append(body)
        mgr.sessions["kid"] = FakeSession("kid", str(cwd))
        return "kid"

    clock = cflow2_clock.Cflow2Clock(mgr, poll=5, probe_runner=None, threaded=False,
                                     spawn=spawn)
    clock.scan()
    chart = frontend.compile_text(textwrap.dedent(f"""\
        cflow: 2
        name: t
        params: {{m: {{default: quick}}}}
        nodes:
          t: {{prompt: T, returns: {{ok: {{v: str}}}}, executor: [session, subagent],
              session_workflow: job-v2, session_inputs: {session_inputs}}}
        body: [t]
        """))
    runtime.start(chart, cwd=str(cwd), scope="own", caps=CAPS, driver="own")
    clock.scan()
    return cwd, bodies


def test_session_inputs_reach_the_childs_run(tmp_path):
    cwd, bodies = _job_run(tmp_path, '{mode: "$params.m", size: 3}')
    [body] = bodies
    assert body["cflow_inputs"]["mode"] == "quick"     # an expression, evaluated
    assert body["cflow_inputs"]["size"] == 3           # a literal
    assert body["cflow_inputs"]["delegation"] == "d1"  # the engine's own still there


def test_an_undeclared_session_input_reroutes_the_delegation(tmp_path):
    cwd, bodies = _job_run(tmp_path, "{colour: red}")
    assert bodies == []
    d = _delegation(cwd, "own")
    assert d["executor"] == "subagent"
    assert any("'colour' is not declared by job-v2" in e.get("cause", "")
               for e in runtime.journal(cwd=str(cwd), scope="own"))


@pytest.mark.parametrize("task, msg", [
    ("executor: [session], session_inputs: {mode: x}", "session_workflow"),
    ("executor: [session], session_workflow: job-v2, session_inputs: {delegation: d9}",
     "delegation"),
])
def test_session_inputs_compile_errors(task, msg):
    src = f"cflow: 2\nname: t\nnodes:\n  t: {{prompt: T, {task}}}\nbody: [t]\n"
    with pytest.raises(frontend.FrontendError, match=msg):
        frontend.compile_text(src)


# -- a person-only input refused to a managed session ------------------------------

DEF = textwrap.dedent("""\
    cflow: 2
    name: t
    inputs:
      approve: {type: bool, default: false, set_by: [user]}
      both: {type: string, default: "", set_by: [agent, user]}
    nodes:
      a: {prompt: A}
    body: [a]
    """)


def _start(tmp_path):
    runtime.start(frontend.compile_text(DEF), cwd=str(tmp_path), scope="t", caps={},
                  driver="drv", driver_parent="boss")


def _values(tmp_path):
    return RunStore(str(tmp_path), "t").load_state()["data"]["inputs"]


def test_user_only_reads_the_declaration():
    assert inputs.user_only({"set_by": ["user"]})
    assert not inputs.user_only({"set_by": ["agent", "user"]})
    assert not inputs.user_only({}) and not inputs.user_only(None)


def _cli(cwd, *args, session=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env.pop("CLAUNCH_SESSION", None)
    if session:
        env["CLAUNCH_SESSION"] = session
    return subprocess.run([sys.executable, "-c", "import sys; from claude_launcher.cli import "
                           "main; sys.exit(main())", "cflow2", *args], cwd=cwd,
                          env=env, capture_output=True, text=True, timeout=60)


def test_cli_refuses_a_person_only_input_to_a_managed_session(tmp_path):
    _start(tmp_path)
    p = _cli(tmp_path, "input", "approve", "true", "--user", "--scope", "t", session="other")
    assert p.returncode == 1 and "set by a person only" in p.stderr
    assert _values(tmp_path)["approve"] is False
    # an input an agent may also set keeps the user path for that shell
    p = _cli(tmp_path, "input", "both", "y", "--user", "--scope", "t", session="other")
    assert p.returncode == 0, p.stderr
    # the driver's parent answers its child's person gates
    p = _cli(tmp_path, "input", "approve", "true", "--user", "--scope", "t", session="boss")
    assert p.returncode == 0, p.stderr
    # no CLAUNCH_SESSION: the person's terminal
    p = _cli(tmp_path, "input", "approve", "false", "--user", "--scope", "t")
    assert p.returncode == 0, p.stderr
    assert _values(tmp_path) == {"approve": False, "both": "y"}


def _http(fn):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await fn(client, {"Authorization": "Bearer sekrit"})
        finally:
            await client.close()

    return asyncio.run(run())


def test_api_refuses_a_person_only_input_to_a_managed_session(home, tmp_path):
    _start(tmp_path)
    cwd = str(tmp_path)

    async def go(client, bearer):
        out = {}

        async def post(name, value, actor=None, session=None, body_session=None):
            headers = dict(bearer)
            if actor:
                headers["X-Claunch-Actor"] = actor
            if session:
                headers["X-Claunch-Session"] = session
            body = {"cwd": cwd, "scope": "t", "name": name, "value": value}
            if body_session:
                body["session"] = body_session
            resp = await client.post("/api/cflow2/input", headers=headers, json=body)
            return resp.status, await resp.json()

        out["agent"] = await post("approve", True, "agent:other")
        # An agent's direct-HTTP fallback names itself in X-Claunch-Session
        # alone; it is the same declaration (actors.for_request, claunch-lgpaw).
        out["session_only"] = await post("approve", True, session="other")
        out["both"] = await post("both", "y", "agent:other")
        out["parent"] = await post("approve", True, "agent:boss")
        # Both headers and disagreeing: X-Claunch-Actor wins, as everywhere.
        out["actor_wins"] = await post("approve", False, "agent:boss", session="other")
        out["parent_by_session"] = await post("approve", True, session="boss")
        # The body is not read for the writer: a person's request that carries
        # a 'session' field stays the person's.
        out["person_body"] = await post("approve", True, body_session="other")
        out["person"] = await post("approve", False)
        return out

    out = _http(go)
    assert out["agent"][0] == 400 and "set by a person only" in out["agent"][1]["error"]
    assert out["session_only"][0] == 400
    assert "set by a person only" in out["session_only"][1]["error"]
    assert out["both"][0] == 200
    assert out["parent"][0] == 200 and out["parent"][1]["inputs"]["approve"] is True
    assert out["actor_wins"][0] == 200
    assert out["actor_wins"][1]["inputs"]["approve"] is False
    assert out["parent_by_session"][0] == 200
    assert out["person_body"][0] == 200
    assert out["person_body"][1]["inputs"]["approve"] is True
    assert out["person"][0] == 200
    assert _values(tmp_path) == {"approve": False, "both": "y"}
