"""cflow v2 on the daemon's surfaces (docs/cflow-v2.md sections 9-10).

The workflow list carries both formats told apart by ``version`` (v1 marked
deprecated, v2 procedures left out); the spawn path starts a v2 workflow on
the cflow2 runtime when the name is v2-only, when the request says
``workflow_version: 2``, or when the path is a ``.cflow2/generated`` file;
the run page reads ``/api/cflow2/run``; the person answers a user choice and
a loop limit through ``/api/cflow2/select`` and ``/api/cflow2/extend``; a
v2 parent pairs its child through its chart's ``default_child_cflow``.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from claude_launcher import cli_cflow, wizard
from claude_launcher.cflow import state as cflow_state
from claude_launcher.cflow2 import layers, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import api as api_mod, cflow2_web, onboard
from claude_launcher.daemon.manager import SessionManager

V1_DEMO = (
    "name: demo\ndescription: the v1 one\nsteps:\n"
    "  one:\n    instructions: do one\n"
)

V2_DEMO = """\
cflow: 2
name: demo
description: the v2 one with the same name
nodes:
  only: {title: Only, prompt: do it}
body: only
"""

PICK = """\
cflow: 2
name: pick
description: a user choice, then a bounded loop
default_child_cflow: kid
nodes:
  a: {title: Step A, prompt: do a}
  b: {title: Step B, prompt: do b}
  c: {title: Step C, prompt: do c, executor: [subagent, inline]}
body:
  seq:
    - choose:
        prompt: which way?
        chooser: user
        options:
          left: {then: a}
          right: {then: b}
    - loop: {while: "true", max: 1, do: c}
"""

KID = """\
cflow: 2
name: kid
nodes:
  k: {title: Kid, prompt: do the kid's work}
body: k
"""

HELPER = """\
cflow: 2
name: helper
kind: procedure
nodes:
  x: {title: X, prompt: x}
body: x
"""

PAIRS_DEMO = PICK.replace("name: pick", "name: pairs-demo").replace(
    "default_child_cflow: kid", "default_child_cflow: demo")


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    d = tmp_path / "proj"
    v1 = d / ".claunch" / "workflows"
    v2 = v1 / "v2"
    v2.mkdir(parents=True)
    (v1 / "demo.yaml").write_text(V1_DEMO, encoding="utf-8")
    for name, text in (("demo", V2_DEMO), ("pick", PICK), ("kid", KID),
                       ("helper", HELPER), ("pairs-demo", PAIRS_DEMO)):
        (v2 / f"{name}.yaml").write_text(text, encoding="utf-8")
    # Only this test's layers: the package's v2 definitions are another
    # session's work in progress, and their compile state is not this test's.
    monkeypatch.setattr(layers, "package_dir", lambda: tmp_path / "no-package-v2")
    monkeypatch.setattr(cflow2_web, "_LISTS", {})
    monkeypatch.setattr(cflow2_web, "_DEFS", {})
    monkeypatch.setattr(api_mod, "_WORKFLOW_LISTS", {})
    monkeypatch.setattr(api_mod, "_WORKFLOW_BASES", {})
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.chdir(d)
    return d


def _http(fn):
    """Run ``fn(client, bearer)`` against a real app with no sessions."""
    from aiohttp.test_utils import TestClient, TestServer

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


def test_callstack_detail_and_user_step_out(proj):
    from claude_launcher.cflow2 import frontend

    cwd, scope = str(proj), "stack"
    chart = frontend.compile_text("""cflow: 2
name: stack
nodes:
  a: {prompt: A}
  b: {prompt: B}
body: {seq: [{id: frame, seq: [a]}, b]}
""")
    runtime.start(chart, cwd=cwd, scope=scope, caps={})

    async def go(client, bearer):
        detail = await (await client.get(f"/api/cflow2/run?cwd={cwd}&scope={scope}",
                                        headers=bearer)).json()
        frames = detail["instances"]
        frame = next(i for i in frames if i["node"] == "frame")
        assert frame["parent"] and frame["frame"] == {"idx": 0}
        assert frame["can_step_out"] is True
        assert frame["returns"] == {"ok": {}}
        task = next(i for i in frames if i["node"].endswith("a"))
        assert task["parent"] == frame["instance"] and not task["can_step_out"]
        body = {"cwd": cwd, "scope": scope, "instance": frame["instance"],
                "run": detail["run"]["run"], "outcome": "ok"}
        assert (await client.post("/api/cflow2/step-out", json=body)).status == 401
        for patch in ({"instance": "old@1"}, {"run": "old-run"}, {"outcome": "unknown"}):
            resp = await client.post("/api/cflow2/step-out", json={**body, **patch}, headers=bearer)
            assert resp.status == 400
        resp = await client.post("/api/cflow2/step-out", json=body, headers=bearer)
        assert resp.status == 200
        result = await resp.json()
        assert [t["label"] for t in result["tasks"]] == ["b"]
        assert "nudge_scheduled_sessions" in result
        assert (await client.post("/api/cflow2/step-out", json=body, headers=bearer)).status == 400

    _http(go)


def _preflight(body, cwd, **kw):
    return onboard.preflight(body, mesh_mgr=None, session_name="w1", cwd=cwd,
                             harness="claude", **kw)


# --------------------------------------------------------------------------- #
# the list: both versions, version/deprecated on every entry, no procedures
# --------------------------------------------------------------------------- #
def test_the_workflow_list_carries_both_versions(proj):
    async def go(client, bearer):
        resp = await client.get(f"/api/cflow/workflows?cwd={proj}", headers=bearer)
        assert resp.status == 200
        return (await resp.json())["workflows"]

    flows = _http(go)
    v1 = [w for w in flows if w["version"] == 1]
    v2 = {w["name"]: w for w in flows if w["version"] == 2}
    assert all(w["deprecated"] is True for w in v1)
    assert all(w["deprecated_note"] == cflow2_web.DEPRECATED_NOTE for w in v1)
    demo1 = next(w for w in v1 if w["name"] == "demo")
    # The v1 fields are unchanged beside the new ones.
    for key in ("name", "path", "origin", "shadowed", "description", "steps", "recur",
                "default_role", "default_child_cflow", "priority", "filter_roles"):
        assert key in demo1
    # Both formats' "demo" are listed; the procedure is not startable.
    assert set(v2) == {"demo", "pick", "kid", "pairs-demo"}
    pick = v2["pick"]
    assert pick["deprecated"] is False
    assert pick["origin"] == layers.LAYER_PROJECT
    assert pick["kind"] == "workflow"
    assert pick["steps"] == 3
    assert pick["delegations"] == 1
    assert pick["default_child_cflow"] == "kid"
    for key in ("description", "default_role", "priority", "filter_roles", "path"):
        assert key in pick
    # v1 first: a picker taking the first match by name keeps v1.
    names = [(w["name"], w["version"]) for w in flows]
    assert names.index(("demo", 1)) < names.index(("demo", 2))


def test_the_v2_list_is_cached_and_follows_an_edit(proj):
    first = cflow2_web.startable(str(proj))
    assert cflow2_web.startable(str(proj)) is first
    (proj / ".claunch" / "workflows" / "v2" / "kid.yaml").write_text(
        KID.replace("name: kid", "name: kid\ndescription: edited later"), encoding="utf-8")
    after = {w["name"]: w for w in cflow2_web.startable(str(proj))}
    assert after["kid"]["description"] == "edited later"


def test_a_broken_v2_file_is_listed_with_its_error(proj):
    (proj / ".claunch" / "workflows" / "v2" / "bad.yaml").write_text(
        "cflow: 2\nname: bad\nbody: [nope\n", encoding="utf-8")
    bad = next(w for w in cflow2_web.startable(str(proj)) if w["name"] == "bad")
    assert bad["version"] == 2 and bad["error"]


# --------------------------------------------------------------------------- #
# which runtime a request means
# --------------------------------------------------------------------------- #
def test_a_shared_name_stays_v1_unless_v2_is_asked_for(proj):
    cwd = str(proj)
    assert cflow2_web.choose("demo", cwd=cwd) is None
    assert cflow2_web.choose("demo", 1, cwd=cwd) is None
    ref, chart = cflow2_web.choose("demo", 2, cwd=cwd)
    assert (ref, chart.name, chart.description) == ("demo", "demo",
                                                    "the v2 one with the same name")
    assert cflow2_web.choose("v2:demo", cwd=cwd)[0] == "demo"
    # A v2-only name needs neither.
    assert cflow2_web.choose("pick", cwd=cwd)[0] == "pick"
    with pytest.raises(cflow2_web.ChoiceError, match="no v2 workflow"):
        cflow2_web.choose("ghost", 2, cwd=cwd)
    with pytest.raises(cflow2_web.ChoiceError, match="workflow_version"):
        cflow2_web.choose("demo", 3, cwd=cwd)


# --------------------------------------------------------------------------- #
# the spawn path: preflight + arrange start a v2 run scoped to the session
# --------------------------------------------------------------------------- #
def test_preflight_and_arrange_start_a_v2_workflow_by_name(proj):
    plan = _preflight({"workflow": "pick", "task": "go"}, str(proj))
    assert (plan.workflow, plan.workflow_version) == ("pick", 2)
    assert "cflow v2 run of workflow 'pick'" in plan.identity
    report, opening = asyncio.run(onboard.arrange(plan, name="w1", cwd=str(proj),
                                                  mesh_mgr=None))
    assert report["workflow"]["ok"] is True and report["workflow"]["version"] == 2
    assert "flow_status" in opening and "cflow v2" in opening
    assert RunStore(str(proj), "w1").exists()
    # nothing on the v1 side
    assert not (cflow_state.cflow_dir(str(proj)) / "runs" / "w1" / "state.json").exists()
    # unwind undoes the v2 run like the v1 one
    asyncio.run(onboard.unwind(report, name="w1", cwd=str(proj), mesh_mgr=None))
    assert runtime.status(cwd=str(proj), scope="w1", tick=False)["status"] == "aborted"


def test_a_spawned_v2_run_keeps_the_mesh_its_session_was_enrolled_in(proj):
    """claunch-5itbf: the run's asks route in that mesh even after the session
    joins a second one."""
    import dataclasses

    plan = _preflight({"workflow": "pick", "task": "go"}, str(proj))
    started = asyncio.run(onboard._start_v2(dataclasses.replace(plan, mesh="team"),
                                            name="w2", cwd=str(proj)))
    assert started["ok"] is True
    assert RunStore(str(proj), "w2").load_state()["mesh"] == "team"
    assert runtime.status(cwd=str(proj), scope="w2", tick=False)["mesh"] == "team"


def test_run_page_actions_take_the_scope_the_run_page_names(proj):
    """The run page posts back the scope its payload carries -- since the slot
    names its daemon that is 's1@main', which the v1 scope check refused with
    a 400 on every button (claunch-nrm7u)."""
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})

    async def go(client, bearer):
        page = await (await client.get(f"/api/cflow2/run?cwd={cwd}&scope=s1",
                                       headers=bearer)).json()
        out = {"scope": page["scope"]}
        q = f"cwd={cwd}&scope={page['scope']}"
        resp = await client.get(f"/api/cflow/run?{q}", headers=bearer)
        out["v1"] = (resp.status, await resp.json())
        resp = await client.get(f"/api/cflow?{q}", headers=bearer)
        out["v1_runs"] = (resp.status, await resp.json())
        resp = await client.post("/api/cflow2/abort", headers=bearer,
                                 json={"cwd": cwd, "scope": page["scope"], "reason": "end"})
        out["abort"] = (resp.status, await resp.json())
        resp = await client.post("/api/cflow2/abort", headers=bearer,
                                 json={"cwd": cwd, "scope": "../s1@main"})
        out["bad"] = resp.status
        return out

    out = _http(go)
    assert out["scope"] == "s1@main"
    # the v1 endpoint the views ask first points them at the v2 run
    status, payload = out["v1"]
    assert status == 200 and payload["status"] == "idle" and payload["v2"] is True
    status, payload = out["v1_runs"]
    assert status == 200 and payload["runs"] == []
    status, payload = out["abort"]
    assert status == 200, payload
    assert payload["status"] == "aborted"
    assert out["bad"] == 400


def test_preflight_keeps_v1_on_a_shared_name_and_takes_v2_when_asked(proj):
    assert _preflight({"workflow": "demo"}, str(proj)).workflow_version == 1
    assert _preflight({"workflow": "demo", "workflow_version": 2},
                      str(proj)).workflow_version == 2
    # A procedure is not startable: it is not among the v2 workflows.
    with pytest.raises(onboard.OnboardError, match="no v2 workflow named 'helper'"):
        _preflight({"workflow": "helper", "workflow_version": 2}, str(proj))


def _break(proj, name, text):
    """Rewrite ``name`` with a key the compiler refuses -- the shape of a
    definition on disk that is newer than the daemon's loaded compiler
    (claunch-qjgfr)."""
    (proj / ".claunch" / "workflows" / "v2" / f"{name}.yaml").write_text(
        text.replace("nodes:", "not_a_key: 1\nnodes:", 1), encoding="utf-8")


def test_a_v2_definition_that_does_not_compile_is_refused_with_its_error(proj):
    cwd = str(proj)
    _break(proj, "pick", PICK)
    _break(proj, "demo", V2_DEMO)
    error = cflow2_web.v2_error("pick", cwd)
    assert error and "not_a_key" in error
    assert "pick" not in cflow2_web.v2_names(cwd)
    assert cflow2_web.v2_error("kid", cwd) is None
    assert cflow2_web.v2_error("ghost", cwd) is None
    # Named plainly or as v2, the refusal carries the compile error rather
    # than "no v2 workflow named 'pick'".
    for args in (("pick",), ("pick", 2), ("v2:pick",)):
        with pytest.raises(cflow2_web.ChoiceError, match="does not compile.*not_a_key"):
            cflow2_web.choose(*args, cwd=cwd)
    with pytest.raises(onboard.OnboardError, match="'pick'.*does not compile.*not_a_key"):
        _preflight({"workflow": "pick"}, cwd)
    # A name v1 also declares still falls back to v1 when not asked for v2.
    assert cflow2_web.choose("demo", cwd=cwd) is None
    with pytest.raises(cflow2_web.ChoiceError, match="does not compile.*not_a_key"):
        cflow2_web.choose("demo", 2, cwd=cwd)


def test_a_paired_child_that_does_not_compile_is_logged_with_its_error(proj, caplog):
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="pm", caps={})
    _break(proj, "kid", KID)
    with caplog.at_level("WARNING"):
        assert onboard.paired_child_workflow(parent="pm", parent_cwd=cwd, cwd=cwd) == ""
    assert "does not compile" in caplog.text and "not_a_key" in caplog.text


def test_preflight_admits_a_generated_v2_file_and_refuses_one_elsewhere(proj, tmp_path):
    gen = proj / ".cflow2" / "generated"
    gen.mkdir(parents=True)
    (gen / "child-1.yaml").write_text(KID.replace("name: kid", "name: child-1"),
                                      encoding="utf-8")
    plan = _preflight({"workflow": ".cflow2/generated/child-1.yaml"}, str(proj))
    assert plan.workflow_version == 2
    assert plan.workflow == str((gen / "child-1.yaml").resolve())

    # A v2 file outside the generated directory is refused -- by name a spawn
    # may reach the layers, by path only the generated directory.
    elsewhere = proj / ".claunch" / "workflows" / "v2" / "kid.yaml"
    with pytest.raises(onboard.OnboardError, match="outside the generated"):
        _preflight({"workflow": str(elsewhere)}, str(proj))
    with pytest.raises(onboard.OnboardError, match="outside the generated"):
        _preflight({"workflow": "../escape.yaml", "workflow_version": 2}, str(proj))

    # A `cflow: 2` file in v1's generated directory is v2 too.
    v1gen = cflow_state.generated_workflows_dir(str(proj))
    v1gen.mkdir(parents=True)
    (v1gen / "child-2.yaml").write_text(KID.replace("name: kid", "name: child-2"),
                                        encoding="utf-8")
    assert _preflight({"workflow": ".cflow/generated/child-2.yaml"},
                      str(proj)).workflow_version == 2

    # The spawning session's directory is the second root, as for v1.
    child = tmp_path / "wt"
    child.mkdir()
    plan = _preflight({"workflow": str(gen / "child-1.yaml")}, str(child),
                      parent="pm1", parent_cwd=str(proj))
    assert plan.workflow_version == 2


def test_preflight_checks_v2_params_before_anything_exists(proj):
    needs = PICK.replace("name: pick", "name: needs").replace(
        "nodes:", "params:\n  goal: {type: str, required: true}\nnodes:")
    (proj / ".claunch" / "workflows" / "v2" / "needs.yaml").write_text(needs, encoding="utf-8")
    with pytest.raises(onboard.OnboardError, match="goal"):
        _preflight({"workflow": "needs"}, str(proj))
    plan = _preflight({"workflow": "needs", "workflow_params": {"goal": "x"}}, str(proj))
    assert plan.workflow_params == {"goal": "x"}


# --------------------------------------------------------------------------- #
# pairing: a v2 parent's chart names its child's workflow
# --------------------------------------------------------------------------- #
def test_a_v2_parent_pairs_its_child_from_its_chart(proj):
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="pm", caps={})
    assert onboard.paired_child_workflow(parent="pm", parent_cwd=cwd, cwd=cwd) == "kid"
    body = {}
    onboard.inherit_workflow(body, parent="pm", parent_cwd=cwd, cwd=cwd)
    assert body == {"workflow": "kid", "workflow_version": 2}

    # A pair both formats declare is the v2 one when a v2 parent named it.
    runtime.start(layers.load("pairs-demo", cwd), cwd=cwd, scope="pm2", caps={})
    body = {}
    onboard.inherit_workflow(body, parent="pm2", parent_cwd=cwd, cwd=cwd)
    assert body == {"workflow": "demo", "workflow_version": 2}

    # No run, no pair.
    assert onboard.paired_child_workflow(parent="nobody", parent_cwd=cwd, cwd=cwd) == ""


def test_the_pair_is_read_from_the_chart_once_until_it_is_rewritten(proj, monkeypatch):
    """claunch-0ephi.26: the spawn-requests list reads every asker's pair on
    every poll; the chart is megabytes of JSON, so its answer is kept until the
    file changes."""
    import json
    from pathlib import Path

    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="pm", caps={})
    reads = []
    real = Path.read_text

    def counting(self, *a, **k):
        if self.name == "chart.json":
            reads.append(str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", counting)
    assert cflow2_web.paired_child(cwd, "pm") == "kid"
    assert cflow2_web.paired_child(cwd, "pm") == "kid"
    assert len(reads) == 1

    chart = Path(reads[0])
    raw = json.loads(real(chart, encoding="utf-8"))
    raw["meta"]["default_child_cflow"] = "demo"
    chart.write_text(json.dumps(raw) + "\n", encoding="utf-8")
    assert cflow2_web.paired_child(cwd, "pm") == "demo"
    assert len(reads) == 2


# --------------------------------------------------------------------------- #
# the run page and the person's answers
# --------------------------------------------------------------------------- #
def test_run_detail_and_the_users_answers(proj):
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})

    async def go(client, bearer):
        q = f"cwd={cwd}&scope=s1"
        out = {}
        out["v1"] = await (await client.get(f"/api/cflow/run?{q}", headers=bearer)).json()
        out["unauth"] = (await client.get(f"/api/cflow2/run?{q}")).status
        out["detail"] = await (await client.get(f"/api/cflow2/run?{q}", headers=bearer)).json()
        out["prompts"] = await (await client.get(
            f"/api/cflow2/run?{q}&prompts=1", headers=bearer)).json()
        out["runs"] = await (await client.get(
            f"/api/cflow2/runs?cwd={cwd}", headers=bearer)).json()
        body = {"cwd": cwd, "scope": "s1", "option": "left"}
        out["select_unauth"] = (await client.post("/api/cflow2/select", json=body)).status
        resp = await client.post("/api/cflow2/select", json=body, headers=bearer)
        out["select"] = (resp.status, await resp.json())
        task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s1")
        # the loop's single iteration runs c (delegated: subagent, else inline)
        st = runtime.status(cwd=cwd, scope="s1")
        if st.get("delegations"):
            open_ = [d for d in st["delegations"] if d["status"] == "pending"]
            runtime.delegate_submit(open_[0]["id"], "ok", None, cwd=cwd, scope="s1")
        else:
            runtime.report(st["tasks"][0]["instance"], cwd=cwd, scope="s1")
        out["held"] = await (await client.get(f"/api/cflow2/run?{q}", headers=bearer)).json()
        resp = await client.post("/api/cflow2/extend", headers=bearer,
                                 json={"cwd": cwd, "scope": "s1", "stop": True})
        out["extend"] = (resp.status, await resp.json())
        resp = await client.post("/api/cflow2/select", headers=bearer,
                                 json={"cwd": cwd, "scope": "s1", "option": "left"})
        out["late"] = (resp.status, await resp.json())
        return out

    out = _http(go)
    assert out["v1"]["status"] == "idle" and out["v1"]["v2"] is True
    assert out["unauth"] == 401 and out["select_unauth"] == 401

    d = out["detail"]
    assert set(d) >= {"run", "chart", "journal", "delegations", "instances", "visits"}
    assert d["run"]["workflow"] == "pick" and d["status"] == "running"
    chart = d["chart"]
    root = chart["nodes"][chart["root"]]
    assert root["type"] == "seq" and len(root["children"]) == 2
    for node in chart["nodes"].values():
        assert {"id", "type", "children"} <= set(node)
        assert "prompt" not in node
    assert any(n.get("prompt") for n in out["prompts"]["chart"]["nodes"].values())
    choose = next(n for n in chart["nodes"].values() if n["type"] == "choose")
    assert choose["chooser"] == "user" and choose["options"] == ["left", "right"]
    assert any(i["await"] == "choose" for i in d["instances"])
    assert d["run"]["choices"][0]["chooser"] == "user"
    assert d["journal"][0]["event"] == "started"

    runs = out["runs"]["runs"]
    # the slot names its daemon; ``session`` is what the page links (claunch-9jmdz)
    assert [(r["scope"], r["session"], r["workflow"], r["version"]) for r in runs] == \
        [("s1@main", "s1", "pick", 2)]
    assert runs[0]["current"]  # the open choice, by its node id (it has no label)

    status, payload = out["select"]
    assert status == 200 and payload["status"] == "running"
    assert payload["nudge_scheduled_sessions"] == []

    held = out["held"]
    assert held["status"] == "waiting_approval"
    assert held["run"]["loop_limits"][0]["max"] == 1
    status, payload = out["extend"]
    assert status == 200 and payload["status"] in ("done", "failed")
    status, payload = out["late"]
    assert status == 400 and "error" in payload


def test_the_agent_still_cannot_take_the_users_choice(proj):
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s2", caps={})
    with pytest.raises(runtime.FlowError, match="user"):
        runtime.select(None, "left", cwd=cwd, scope="s2")


def test_definition_view_and_the_editor_list(proj):
    cwd = str(proj)

    async def go(client, bearer):
        ok = await client.get(f"/api/cflow2/definition?cwd={cwd}&name=pick", headers=bearer)
        missing = await client.get(f"/api/cflow2/definition?cwd={cwd}&name=ghost",
                                   headers=bearer)
        defs = await client.get(f"/api/cflow/definitions?cwd={cwd}", headers=bearer)
        return (ok.status, await ok.json()), missing.status, await defs.json()

    (status, doc), missing, defs = _http(go)
    assert status == 200
    assert doc["chart"]["name"] == "pick" and doc["text"].startswith("cflow: 2")
    assert isinstance(doc["findings"], list) and doc["delegations"]
    assert missing == 404
    assert {d["name"] for d in defs["definitions_v2"]} >= {"pick", "helper"}
    rows = {d["name"]: d for d in defs["definitions_v2"]}
    assert rows["pick"]["kind"] == "workflow"
    assert rows["pick"]["description"] == "a user choice, then a bounded loop"
    assert rows["helper"]["kind"] == "procedure"
    assert defs["deprecated_note"] == cflow2_web.DEPRECATED_NOTE


def test_invalid_procedure_keeps_catalog_metadata(proj):
    path = proj / ".claunch/workflows/v2/broken.yaml"
    path.write_text("cflow: 2\nkind: procedure\nname: broken\n"
                    "description: Inspect this procedure\nbody: missing-task\n")
    rows = {row["name"]: row for row in cflow2_web.definitions(str(proj))}
    assert rows["broken"]["kind"] == "procedure"
    assert rows["broken"]["description"] == "Inspect this procedure"
    assert rows["broken"]["error"]


def test_the_dashboard_start_runs_a_v2_workflow(proj):
    cwd = str(proj)

    async def go(client, bearer):
        resp = await client.post("/api/cflow/start", headers=bearer, json={
            "cwd": cwd, "scope": "s3", "workflow": "demo", "workflow_version": 2})
        first = (resp.status, await resp.json())
        resp = await client.post("/api/cflow/request", headers=bearer, json={
            "cwd": cwd, "scope": "s4", "workflow": "kid"})
        second = (resp.status, await resp.json())
        resp = await client.post("/api/cflow/start", headers=bearer, json={
            "cwd": cwd, "scope": "s3", "workflow": "demo", "workflow_version": 2})
        third = (resp.status, await resp.json())
        return first, second, third

    first, second, third = _http(go)
    assert first[0] == 200 and first[1]["version"] == 2 and first[1]["workflow"] == "demo"
    assert second[0] == 200 and second[1]["workflow"] == "kid"
    assert third[0] == 400 and "still" in third[1]["error"]
    # The v1 "demo" was not started anywhere.
    assert not (cflow_state.cflow_dir(cwd) / "runs" / "s3" / "state.json").exists()


# --------------------------------------------------------------------------- #
# CLI and wizard
# --------------------------------------------------------------------------- #
def test_cflow_ls_and_show_say_v1_is_deprecated(proj, capsys):
    assert cli_cflow._cmd_ls(SimpleNamespace()) == 0
    err = capsys.readouterr().err
    assert "deprecated" in err and "claunch cflow2" in err
    assert cli_cflow._cmd_show(SimpleNamespace(workflow="demo")) == 0
    assert "deprecated" in capsys.readouterr().err


def test_the_wizard_marks_versions_and_keeps_v1_as_the_auto_pick():
    raw = [
        {"name": "improv-worker", "default_role": "worker", "version": 1, "deprecated": True},
        {"name": "improv-worker", "default_role": "worker", "version": 2},
        {"name": "solo-v2", "version": 2},
        {"name": "old"},  # an older daemon: no version at all
    ]
    entries = [wizard._workflow_entry(w) for w in raw]
    opts = wizard._workflow_options(entries, "worker")
    got = [(o.label, o.value) for o in opts]
    assert ("improv-worker [v1, deprecated]", "improv-worker") in got
    assert ("improv-worker [v2]", "v2:improv-worker") in got
    assert ("solo-v2 [v2]", "solo-v2") in got
    assert ("old", "old") in got
    # v1 ranks before v2 inside the role's band, and is the auto pick.
    assert got.index(("improv-worker [v1, deprecated]", "improv-worker")) < \
        got.index(("improv-worker [v2]", "v2:improv-worker"))
    assert wizard._workflow_default(entries, "worker") == "improv-worker"


# --------------------------------------------------------------------------- #
# approvals: a task's ask answered from the dashboard
# --------------------------------------------------------------------------- #
GATED = """\
cflow: 2
name: gated
nodes:
  ship:
    title: ship it
    prompt: ship
    ask: {prompt: "ship now?"}
body: [ship]
"""


def test_the_user_answers_an_ask_from_the_dashboard(proj):
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "v2" / "gated.yaml").write_text(GATED, encoding="utf-8")
    runtime.start(layers.load("gated", cwd), cwd=cwd, scope="g1", caps={})

    async def go(client, bearer):
        q = f"cwd={cwd}&scope=g1"
        out = {"asks": await (await client.get(f"/api/cflow2/asks?{q}", headers=bearer)).json()}
        body = {"cwd": cwd, "scope": "g1", "decision": "approve"}
        out["unauth"] = (await client.post("/api/cflow2/approve", json=body)).status
        resp = await client.post("/api/cflow2/approve", json=body, headers=bearer)
        out["approve"] = (resp.status, await resp.json())
        resp = await client.post("/api/cflow2/approve", json=body, headers=bearer)
        out["again"] = resp.status
        return out

    out = _http(go)
    assert out["unauth"] == 401
    assert out["approve"][0] == 200
    st = runtime.status(cwd=cwd, scope="g1")
    assert not st.get("asks") and st["tasks"][0]["label"] == "ship"
    assert out["again"] == 400   # nothing left to approve


# --------------------------------------------------------------------------- #
# typed start inputs (docs/cflow-v2.md 2.6), the definition by name only,
# a v2 problem that must not refuse a v1 spawn, the visit-limit answer
# --------------------------------------------------------------------------- #
INPUTS_DEF = """\
cflow: 2
name: asks-inputs
inputs:
  goal: {type: text, required: true, label: Goal}
  rounds: {type: int}
  invariants: {type: invariants}
nodes:
  w: {title: W, prompt: "goal ${data.inputs.goal}"}
body: w
"""


@pytest.fixture
def with_inputs(proj):
    (proj / ".claunch" / "workflows" / "v2" / "asks-inputs.yaml").write_text(
        INPUTS_DEF, encoding="utf-8")
    return proj


def test_the_list_and_definition_carry_the_inputs_schema(with_inputs):
    cwd = str(with_inputs)
    entry = next(w for w in cflow2_web.startable(cwd) if w["name"] == "asks-inputs")
    assert [f["name"] for f in entry["inputs"]] == ["goal", "rounds", "invariants"]
    assert entry["inputs"][0]["required"] is True and entry["inputs"][0]["label"] == "Goal"
    doc = cflow2_web.definition_view("asks-inputs", cwd)
    assert doc["inputs"] == entry["inputs"]
    assert cflow2_web.definition_view("pick", cwd)["inputs"] == []


def test_preflight_validates_cflow_inputs_per_field(with_inputs):
    cwd = str(with_inputs)
    with pytest.raises(onboard.OnboardError) as info:
        _preflight({"workflow": "asks-inputs", "cflow_inputs": {"rounds": "x", "nope": 1}}, cwd)
    assert set(info.value.errors) == {"goal", "rounds", "nope"}
    assert onboard.error_body(info.value)["errors"] == info.value.errors
    with pytest.raises(onboard.OnboardError, match="cflow_inputs"):
        _preflight({"workflow": "demo", "cflow_inputs": {"goal": "g"}}, cwd)  # v1
    plan = _preflight({"workflow": "asks-inputs", "cflow_inputs": {
        "goal": "ship it", "rounds": "2",
        "invariants": [{"text": "master unmoved", "probe": "git diff --quiet master"}]}}, cwd)
    assert plan.cflow_inputs["rounds"] == 2
    report, _ = asyncio.run(onboard.arrange(plan, name="w9", cwd=cwd, mesh_mgr=None))
    assert report["workflow"]["ok"] is True, report
    st = RunStore(cwd, "w9")
    assert st.load_state()["data"]["inputs"]["goal"] == "ship it"
    chart = st.load_chart()
    assert "input-invariant-1" in chart.rules
    assert chart.spec["monitors"]["input-invariant-1"]["probe"] == {
        "input_invariant_1": "git diff --quiet master"}


def test_the_dashboard_start_returns_field_errors(with_inputs):
    cwd = str(with_inputs)

    async def go(client, bearer):
        bad = await client.post("/api/cflow/start", headers=bearer, json={
            "cwd": cwd, "scope": "i1", "workflow": "asks-inputs",
            "cflow_inputs": {"rounds": "many"}})
        good = await client.post("/api/cflow/start", headers=bearer, json={
            "cwd": cwd, "scope": "i1", "workflow": "asks-inputs",
            "cflow_inputs": {"goal": "g"}})
        return (bad.status, await bad.json()), good.status

    (status, doc), good = _http(go)
    assert status == 400 and set(doc["errors"]) == {"goal", "rounds"}
    assert good == 200
    assert RunStore(cwd, "i1").load_state()["data"]["inputs"] == {
        "goal": "g", "rounds": None, "invariants": []}


def test_inputs_check_answers_constraints_without_starting(proj):
    (proj / ".claunch" / "workflows" / "v2" / "pair.yaml").write_text(
        "cflow: 2\nname: pair\ninputs: {a: {type: bool}, b: {type: bool}}\n"
        "input_constraints:\n  - {assert: 'not ($inputs.a and $inputs.b)', message: not both}\n"
        "nodes: {w: {prompt: w}}\nbody: w\n", encoding="utf-8")
    cwd = str(proj)
    entry = next(w for w in cflow2_web.startable(cwd) if w["name"] == "pair")
    assert entry["input_constraints"][0]["fields"] == ["a", "b"]

    async def go(client, bearer):
        out = []
        for raw in ({"a": True, "b": True}, {"a": True}):
            r = await client.post("/api/cflow2/inputs/check", headers=bearer, json={
                "cwd": cwd, "workflow": "pair", "workflow_version": 2, "cflow_inputs": raw})
            out.append((r.status, await r.json()))
        r = await client.post("/api/cflow2/inputs/check", headers=bearer,
                              json={"cwd": cwd, "workflow": "no-such", "workflow_version": 2})
        out.append((r.status, None))
        r = await client.post("/api/cflow/start", headers=bearer, json={
            "cwd": cwd, "scope": "p1", "workflow": "pair", "cflow_inputs": {"a": True, "b": True}})
        out.append((r.status, await r.json()))
        return out

    (s1, bad), (s2, good), (s3, _), (s4, start) = _http(go)
    assert s1 == 200 and bad["ok"] is False and bad["errors"] == {"a": "not both", "b": "not both"}
    assert s2 == 200 and good["ok"] is True and good["values"] == {"a": True, "b": False}
    assert s3 == 404
    assert s4 == 400 and set(start["errors"]) == {"a", "b"}


def test_inputs_check_uses_the_create_forms_harness(proj):
    (proj / ".claunch/workflows/v2/fork-input.yaml").write_text(
        "cflow: 2\nname: fork-input\n"
        "inputs: {bookkeeping_fork: {type: bool, default: false, precheck: fork}}\n"
        "nodes: {w: {prompt: w}}\nbody: w\n", encoding="utf-8")

    async def go(client, bearer):
        results = []
        for harness in ("claude", "codex", "pi", "unknown"):
            r = await client.post("/api/cflow2/inputs/check", headers=bearer, json={
                "cwd": str(proj), "workflow": "fork-input", "workflow_version": 2,
                "harness": harness, "cflow_inputs": {"bookkeeping_fork": True}})
            assert r.status == 200
            results.append(await r.json())
        return results

    claude, codex, pi, unknown = _http(go)
    assert claude["ok"] and codex["ok"]
    assert set(pi["errors"]) == set(unknown["errors"]) == {"bookkeeping_fork"}


@pytest.mark.parametrize("name", ["../../etc/passwd", "/etc/passwd", "pick.yaml", "a/b"])
def test_the_definition_endpoint_takes_a_name_only(proj, name):
    from urllib.parse import quote

    async def go(client, bearer):
        resp = await client.get(f"/api/cflow2/definition?cwd={proj}&name={quote(name)}",
                                headers=bearer)
        return resp.status, await resp.json()

    status, doc = _http(go)
    assert status == 400 and "not a path" in doc["error"]
    with pytest.raises(cflow2_web.ChoiceError, match="not a definition name"):
        cflow2_web.definition_view(name, str(proj))


def test_a_broken_v2_layer_does_not_refuse_a_v1_spawn(proj, monkeypatch, caplog):
    def boom(cwd):
        raise RuntimeError("v2 layer exploded")

    monkeypatch.setattr(cflow2_web, "v2_names", boom)
    with caplog.at_level("WARNING"):
        assert cflow2_web.choose("demo", cwd=str(proj)) is None
    assert "treating it as v1" in caplog.text
    plan = _preflight({"workflow": "demo"}, str(proj))
    assert plan.workflow_version == 1
    # asked for v2 explicitly, the problem is still the answer
    with pytest.raises(RuntimeError):
        cflow2_web.choose("demo", 2, cwd=str(proj))


def test_definitions_are_cached_by_layer_stamp(proj, monkeypatch):
    calls = []
    real = layers.list_definitions
    monkeypatch.setattr(layers, "list_definitions",
                        lambda cwd=None: calls.append(cwd) or real(cwd))
    first = cflow2_web.definitions(str(proj))
    assert cflow2_web.definitions(str(proj)) == first and len(calls) == 1
    (proj / ".claunch" / "workflows" / "v2" / "new.yaml").write_text(KID.replace(
        "name: kid", "name: new"), encoding="utf-8")
    assert "new" in {d["name"] for d in cflow2_web.definitions(str(proj))}
    assert len(calls) == 2


def test_extend_with_visits_answers_a_visit_limit(proj, monkeypatch):
    seen = {}

    def fake(node, by, *, stop=False, cwd=None, scope=None):
        seen.update(node=node, by=by, stop=stop, scope=scope)
        return {"status": "running"}

    monkeypatch.setattr(runtime, "extend_visits", fake)
    monkeypatch.setattr(runtime, "extend_loop",
                        lambda *a, **k: pytest.fail("loop answer used for a visit limit"))

    async def go(client, bearer):
        resp = await client.post("/api/cflow2/extend", headers=bearer, json={
            "cwd": str(proj), "scope": "v1s", "node": "x@3", "by": 2, "visits": True})
        return resp.status

    assert _http(go) == 200
    assert seen == {"node": "x@3", "by": 2, "stop": False, "scope": "v1s"}


def test_extend_reset_answers_a_loop_limit(proj, monkeypatch):
    seen = {}

    def fake(node, by, *, stop=False, reset=False, cwd=None, scope=None):
        seen.update(node=node, stop=stop, reset=reset)
        return {"status": "running"}

    monkeypatch.setattr(runtime, "extend_loop", fake)

    async def go(client, bearer):
        ok = await client.post("/api/cflow2/extend", headers=bearer, json={
            "cwd": str(proj), "scope": "v1s", "node": "x@3", "reset": True})
        bad = await client.post("/api/cflow2/extend", headers=bearer, json={
            "cwd": str(proj), "scope": "v1s", "node": "x@3", "reset": True, "visits": True})
        return ok.status, bad.status

    assert _http(go) == (200, 400)
    assert seen == {"node": "x@3", "stop": False, "reset": True}


# --------------------------------------------------------------------------- #
# collections and trigger lines on the run page (docs/cflow-v2.md 2.7, 2.8)
# --------------------------------------------------------------------------- #
COLLECTED = """\
cflow: 2
name: collected
collections:
  landing:
    kind: queue
    key: issue
    item: {issue: str, tip: str}
    status: {values: [requested, landed], initial: requested, settled: [landed]}
    access: {push: [daemon], set: [driver, person], remove: [driver]}
nodes:
  a: {title: A, prompt: do a, triggers: [{do: checks, at: leave}]}
  b: {title: B, prompt: do b}
body: {seq: [a, b]}
"""


def test_the_run_page_carries_collections_and_trigger_lines(proj):
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "v2" / "collected.yaml").write_text(
        COLLECTED, encoding="utf-8")
    runtime.start(layers.load("collected", cwd), cwd=cwd, scope="c1", caps={}, driver="c1")
    runtime.collection_op("push", "landing", cwd=cwd, scope="c1", principal="daemon",
                          item={"issue": "x-1", "tip": "abc"})
    runtime.report("a", cwd=cwd, scope="c1")
    [trig] = runtime.claim_triggers(cwd, "c1")
    runtime.complete_trigger(cwd, "c1", trig["id"], False, "no enabled status checks")

    async def go(client, bearer):
        q = f"cwd={cwd}&scope=c1"
        out = {"detail": await (await client.get(f"/api/cflow2/run?{q}", headers=bearer)).json()}
        resp = await client.post("/api/cflow2/collection", headers=bearer, json={
            "cwd": cwd, "scope": "c1", "op": "set", "collection": "landing", "key": "x-1",
            "fields": {"status": "landed"}})
        out["set"] = (resp.status, await resp.json())
        resp = await client.post("/api/cflow2/collection", headers=bearer, json={
            "cwd": cwd, "scope": "c1", "op": "remove", "collection": "landing", "key": "x-1"})
        out["remove"] = resp.status
        resp = await client.post("/api/cflow2/collection", headers=bearer, json={
            "cwd": cwd, "scope": "c1", "op": "push", "collection": "landing", "key": "x-1"})
        out["push"] = resp.status
        return out

    out = _http(go)
    col = out["detail"]["collections"]["landing"]
    assert col["kind"] == "queue" and col["status_values"] == ["requested", "landed"]
    assert [i["issue"] for i in col["items"]] == ["x-1"]
    events = [(e["event"], e.get("trigger")) for e in out["detail"]["trigger_events"]]
    assert events == [("trigger_queued", trig["id"]), ("trigger_skipped", trig["id"])]
    assert out["set"][0] == 200
    assert out["set"][1]["collections"]["landing"]["items"][0]["status"] == "landed"
    assert out["remove"] == 400   # remove is the driver's (access), not the person's
    assert out["push"] == 400


MOVE = """\
cflow: 2
name: move
nodes:
  a: {title: A, prompt: do a, force_target: true}
  b: {title: B, prompt: do b, returns: {ok: {n: int}, blocked: {}}}
  c: {title: C, prompt: do c, force_target: true}
body:
  try: {seq: [a, b, c]}
  catch: {blocked: a}
"""


def test_the_person_moves_reports_aborts_and_archives_a_v2_run(proj):
    """The run page's presses on a v2 run (docs 2.11): nudge, a forced move to
    a force_target node, a forced task outcome, abort, archive."""
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "v2" / "move.yaml").write_text(MOVE, encoding="utf-8")
    runtime.start(layers.load("move", cwd), cwd=cwd, scope="s3", caps={})

    async def go(client, bearer):
        out = {}
        slot = {"cwd": cwd, "scope": "s3"}

        async def post(path, **body):
            resp = await client.post(path, headers=bearer, json={**slot, **body})
            return resp.status, await resp.json()

        out["unauth"] = (await client.post("/api/cflow2/move", json={**slot, "node": "c"})).status
        out["detail"] = await (await client.get(
            f"/api/cflow2/run?cwd={cwd}&scope=s3", headers=bearer)).json()
        out["nudge"] = await post("/api/cflow2/nudge")
        out["unmarked"] = await post("/api/cflow2/move", node="b")
        out["move"] = await post("/api/cflow2/move", node="c", reason="a and b are done")
        out["back"] = await post("/api/cflow2/move", node="a")
        task = runtime.status(cwd=cwd, scope="s3")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s3")  # a -> b
        task = runtime.status(cwd=cwd, scope="s3")["tasks"][0]["instance"]
        out["bad_value"] = await post("/api/cflow2/report", node=task, outcome="ok", value={})
        out["report"] = await post("/api/cflow2/report", node=task, outcome="blocked",
                                   reason="waiting on a review")
        out["early_archive"] = await post("/api/cflow2/archive")
        out["abort"] = await post("/api/cflow2/abort", reason="enough")
        out["archive"] = await post("/api/cflow2/archive")
        return out

    out = _http(go)
    assert out["unauth"] == 401
    marked = sorted(n.get("label") for n in out["detail"]["chart"]["nodes"].values()
                    if n.get("force_target"))
    assert marked == ["a", "c"]
    assert out["nudge"] == (200, {"ok": True, "nudge_scheduled_sessions": []})
    status, payload = out["unmarked"]
    assert status == 400 and "not a force target" in payload["error"]
    status, payload = out["move"]
    assert status == 200 and [t["label"] for t in payload["tasks"]] == ["c"]
    assert payload["forced"]["left"] and payload["nudge_scheduled_sessions"] == []
    assert [t["label"] for t in out["back"][1]["tasks"]] == ["a"]
    status, payload = out["bad_value"]
    assert status == 400 and "n" in payload["error"]
    status, payload = out["report"]
    assert status == 200 and [t["label"] for t in payload["tasks"]] == ["a"]  # the catch
    assert out["early_archive"][0] == 400
    assert out["abort"][0] == 200 and out["abort"][1]["status"] == "aborted"
    assert out["archive"] == (200, {**out["archive"][1], "status": "idle"})
    assert not RunStore(cwd, "s3").exists()
    events = [e for e in RunStore(cwd, "s3").archived()[0].joinpath("journal.jsonl")
              .read_text(encoding="utf-8").splitlines()]
    assert any('"forced"' in e and '"by": "user"' in e for e in events)
    assert any('"reported"' in e and '"by": "user"' in e for e in events)


def test_the_node_pane_reads_one_node_in_full(proj):
    """GET /api/cflow2/node: the run page's node pane (claunch-wm67r) -- the
    definition's fields, what the type does, children with roles, the live
    instance, the last result and the node's journal lines."""
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "v2" / "move.yaml").write_text(MOVE, encoding="utf-8")
    runtime.start(layers.load("move", cwd), cwd=cwd, scope="s4", caps={})
    chart = RunStore(cwd, "s4").load_chart()
    ids = {n.label: n.id for n in chart.nodes.values() if n.label}
    task = runtime.status(cwd=cwd, scope="s4")["tasks"][0]["instance"]
    runtime.report(task, "ok", None, "a is done", cwd=cwd, scope="s4")  # a -> b

    async def go(client, bearer):
        q = f"cwd={cwd}&scope=s4"
        return {
            "unauth": (await client.get(f"/api/cflow2/node?{q}&node={ids['b']}")).status,
            "a": await (await client.get(f"/api/cflow2/node?{q}&node={ids['a']}", headers=bearer)).json(),
            "b": await (await client.get(f"/api/cflow2/node?{q}&node={ids['b']}", headers=bearer)).json(),
            "root": await (await client.get(f"/api/cflow2/node?{q}&node={chart.root}",
                                            headers=bearer)).json(),
            "none": (await client.get(f"/api/cflow2/node?{q}&node=zzz", headers=bearer)).status,
        }

    out = _http(go)
    assert out["unauth"] == 401 and out["none"] == 404
    b = out["b"]
    assert b["fields"]["prompt"] == "do b" and b["fields"]["returns"] == {"ok": {"n": "int"}, "blocked": {}}
    assert "flow_report" in b["how"]
    assert [i["await"] for i in b["instances"]] == ["task"]
    a = out["a"]
    assert a["node"]["force_target"] is True and a["visits"] == 1
    assert a["result"]["outcome"] == "ok"
    assert [e["event"] for e in a["journal"]][:1] == ["entered"]
    assert [c["role"] for c in out["root"]["children"]][:2] == ["try", "catch blocked"]


def test_the_person_answers_the_drivers_move_request(proj):
    """The run page's Move / Refuse on a v2 driver's move request
    (flow_request_move, claunch-kgfr5): the rail owes it, approve moves the
    run, deny hands the refusal back, and nothing pending is a 400."""
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "v2" / "move.yaml").write_text(MOVE, encoding="utf-8")
    runtime.start(layers.load("move", cwd), cwd=cwd, scope="s4", caps={})
    task = runtime.status(cwd=cwd, scope="s4")["tasks"][0]["instance"]
    runtime.report(task, cwd=cwd, scope="s4")  # a -> b
    runtime.request_move("c", "b is moot now", by="s4", cwd=cwd, scope="s4")
    rail = cflow2_web.rail_entry(cwd, "s4")

    async def go(client, bearer):
        out = {}
        slot = {"cwd": cwd, "scope": "s4"}

        async def post(path, **body):
            resp = await client.post(path, headers=bearer, json={**slot, **body})
            return resp.status, await resp.json()

        out["bad"] = await post("/api/cflow2/move/resolve", decision="maybe")
        out["deny"] = await post("/api/cflow2/move/resolve", decision="deny",
                                 reason="finish b")
        out["none"] = await post("/api/cflow2/move/resolve", decision="approve")
        runtime.request_move("c", "b is moot, really", by="s4", cwd=cwd, scope="s4")
        out["approve"] = await post("/api/cflow2/move/resolve", decision="approve")
        return out

    out = _http(go)
    assert rail["gated"] and any(o.startswith("move:") for o in rail["owed"])
    move = [a for a in rail["answers"] if a["kind"] == "move"][0]
    assert move["node"] == "c" and move["reason"] == "b is moot now"
    assert out["bad"][0] == 400
    status, payload = out["deny"]
    assert status == 200 and payload["move_request"]["decision"] == "denied"
    assert [t["label"] for t in payload["tasks"]] == ["b"]
    assert out["none"][0] == 400 and "no pending move request" in out["none"][1]["error"]
    status, payload = out["approve"]
    assert status == 200 and [t["label"] for t in payload["tasks"]] == ["c"]
    assert payload["move_request"]["decision"] == "approved"


def test_the_person_grants_the_drivers_report_request(proj):
    """A report request (flow_request_move with outcome, claunch-vwmoj): the
    rail owes 'report: <task>' with the outcome on its answer row, and the
    run page's Report press reports the task as the driver asked."""
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "v2" / "move.yaml").write_text(MOVE, encoding="utf-8")
    runtime.start(layers.load("move", cwd), cwd=cwd, scope="s5", caps={})
    task = runtime.status(cwd=cwd, scope="s5")["tasks"][0]["instance"]
    runtime.report(task, cwd=cwd, scope="s5")  # a -> b
    runtime.request_move("b", "only the user can count it", by="s5", cwd=cwd, scope="s5",
                         outcome="ok", value={"n": 3})
    rail = cflow2_web.rail_entry(cwd, "s5")

    async def go(client, bearer):
        resp = await client.post("/api/cflow2/move/resolve", headers=bearer,
                                 json={"cwd": cwd, "scope": "s5", "decision": "approve"})
        return resp.status, await resp.json()

    status, payload = _http(go)
    assert "report: B" in rail["owed"]
    row = [a for a in rail["answers"] if a["kind"] == "move"][0]
    assert row["report"] is True and row["outcome"] == "ok"
    assert status == 200 and payload["move_request"]["decision"] == "approved"
    assert [t["label"] for t in payload["tasks"]] == ["c"]


def test_a_dashboard_pick_carries_the_users_note_to_the_driver(proj, monkeypatch):
    """claunch-e437w: the note a person types with a pick is their
    instruction; the nudge names the option and carries the note, and
    flow_status keeps both in person_picks."""
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})
    sent = []

    async def fake_nudge(manager, cwd_, scope, message):
        sent.append((scope, message))
        return [scope]

    monkeypatch.setattr(api_mod, "_nudge_sessions", fake_nudge)

    async def go(client, bearer):
        resp = await client.post("/api/cflow2/select", headers=bearer, json={
            "cwd": cwd, "scope": "s1", "option": "left",
            "reason": "fix the workflow yaml in claunch"})
        return resp.status, await resp.json()

    status, payload = _http(go)
    assert status == 200
    assert sent == [("s1", api_mod.NUDGE_CFLOW2_PICKED.format(
        option="left", label=payload["person_picks"][0]["label"],
        note=" -- their note: fix the workflow yaml in claunch"))]
    assert "'left'" in sent[0][1] and "fix the workflow yaml in claunch" in sent[0][1]
    pick = runtime.status(cwd=cwd, scope="s1")["person_picks"][0]
    assert pick["option"] == "left" and pick["reason"] == "fix the workflow yaml in claunch"


# --------------------------------------------------------------------------- #
# claunch-2yiij / claunch-2whs1: a run the daemon starts is driven by the
# session its scope names, whatever CLAUNCH_SESSION the daemon's own
# environment carries (it once carried s609's for a day: every run a new
# session was created with, and every delegated session's oneshot run, was
# recorded as s609's and refused to its own session).
# --------------------------------------------------------------------------- #
def test_the_run_a_session_is_created_with_is_driven_by_that_session(proj, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s609")
    plan = _preflight({"workflow": "pick", "task": "go"}, str(proj))
    report, _opening = asyncio.run(onboard.arrange(plan, name="w1", cwd=str(proj),
                                                   mesh_mgr=None))
    assert report["workflow"]["ok"] is True
    assert RunStore(str(proj), "w1").load_state()["driver"] == "w1"


def test_a_delegated_sessions_oneshot_run_is_driven_by_the_child(proj, monkeypatch):
    """The session executor creates its child with ``workflow`` and
    ``workflow_version: 2`` (cflow2_exec.spawn_body); the child's run starts
    through the same onboarding, in the daemon."""
    monkeypatch.setenv("CLAUNCH_SESSION", "s609")
    plan = onboard.preflight({"workflow": "kid", "workflow_version": 2, "task": "go"},
                             mesh_mgr=None, session_name="s610", cwd=str(proj),
                             harness="claude")
    started = asyncio.run(onboard._start_v2(plan, name="s610", cwd=str(proj)))
    assert started["ok"] is True
    assert RunStore(str(proj), "s610").load_state()["driver"] == "s610"
    # ... so the child may operate it, and the session in the env may not.
    runtime.authorize(cwd=str(proj), scope="s610", session="s610")
    with pytest.raises(runtime.FlowError):
        runtime.authorize(cwd=str(proj), scope="s610", session="s609")


def test_the_dashboard_start_is_driven_by_the_scopes_session(proj, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s609")
    cwd = str(proj)

    async def go(client, bearer):
        out = []
        for scope in ("s3", "default"):
            resp = await client.post("/api/cflow/start", headers=bearer, json={
                "cwd": cwd, "scope": scope, "workflow": "demo", "workflow_version": 2})
            out.append(resp.status)
        return out

    assert _http(go) == [200, 200]
    assert RunStore(cwd, "s3").load_state()["driver"] == "s3"
    assert RunStore(cwd, "default").load_state()["driver"] == ""


def test_an_explicit_driver_still_wins_in_start_run(proj, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s609")
    cwd = str(proj)
    cflow2_web.start_run(layers.load("demo", cwd), cwd=cwd, scope="s7", caps={},
                         driver="s8")
    assert RunStore(cwd, "s7").load_state()["driver"] == "s8"


# --------------------------------------------------------------------------- #
# the leader landing queue on the rail row (claunch-h1gi4.3)
# --------------------------------------------------------------------------- #
LEADERQ = """\
cflow: 2
name: leaderq
collections:
  landing:
    kind: queue
    key: issue
    item: {issue: str, branch: str, tip: str, requested_by: str, note: "str?"}
    status: {values: [requested, waiting, deferred, landed, rejected],
             initial: requested, settled: [landed, rejected]}
    access: {push: [driver, daemon], set: [driver], set.landed: [daemon], remove: [driver]}
nodes:
  a: {title: A, prompt: do a}
  b: {title: B, prompt: do b}
body: {seq: [a, b]}
"""


def test_the_rail_row_carries_the_leader_landing_queue(proj):
    """The header's landing queue line (claunch-h1gi4.3) reads the run's
    ``landing`` collection off the rail row, which already answers for every
    live session -- no second request for the same files.

    What the row must carry: the count of every request, the counts by status
    in the declaration's order, the OLDEST UNSETTLED ``at`` (a landed or
    rejected request is not something the leader still waits on), and the
    items' identifying fields for the tooltip. A run that declares no landing
    collection (a worker) gets no ``landing_queue`` key at all, so the header
    line has nothing to draw there."""
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "v2" / "leaderq.yaml").write_text(LEADERQ, encoding="utf-8")
    runtime.start(layers.load("leaderq", cwd), cwd=cwd, scope="lead", caps={}, driver="lead")
    # `at` is a reserved field the runtime writes from the clock it is given,
    # so each push carries its own `now` rather than an `at` in the item.
    runtime.collection_op("push", "landing", cwd=cwd, scope="lead", principal="driver",
                          now=100.0,
                          item={"issue": "w-1", "branch": "s1-a", "tip": "aaa",
                                "requested_by": "s1"})
    runtime.collection_op("push", "landing", cwd=cwd, scope="lead", principal="driver",
                          now=50.0,
                          item={"issue": "w-2", "branch": "s2-b", "tip": "bbb",
                                "requested_by": "s2"})
    runtime.collection_op("push", "landing", cwd=cwd, scope="lead", principal="driver",
                          now=10.0,
                          item={"issue": "w-3", "branch": "s3-c", "tip": "ccc",
                                "requested_by": "s3"})
    # `landed` is the daemon's to set (access.set.landed), not the driver's:
    # the tip's arrival in TARGET is measured by the watch, and this test
    # stands in for that measurement.
    runtime.collection_op("set", "landing", cwd=cwd, scope="lead", principal="daemon",
                          key="w-3", fields={"status": "landed"})

    row = cflow2_web.rail_entry(cwd, "lead")
    q = row["landing_queue"]
    assert q["count"] == 3
    # the declaration's order first, whatever order the records arrived in
    assert list(q["statuses"]) == ["requested", "landed"], q["statuses"]
    assert q["statuses"]["requested"] == 2 and q["statuses"]["landed"] == 1
    # the oldest UNSETTLED request: w-3 (at=10) landed, so w-2 (at=50) is it
    assert q["oldest_at"] == 50.0, q["oldest_at"]
    by_issue = {it["issue"]: it for it in q["items"]}
    assert by_issue["w-1"]["branch"] == "s1-a"
    assert by_issue["w-1"]["requested_by"] == "s1"
    assert by_issue["w-3"]["status"] == "landed"

    # settled-only: no unsettled request, so there is no age to report
    runtime.collection_op("set", "landing", cwd=cwd, scope="lead", principal="daemon",
                          key="w-1", fields={"status": "landed"})
    runtime.collection_op("set", "landing", cwd=cwd, scope="lead", principal="daemon",
                          key="w-2", fields={"status": "landed"})
    assert cflow2_web.rail_entry(cwd, "lead")["landing_queue"]["oldest_at"] is None


def test_a_run_without_a_landing_collection_has_no_landing_queue_field(proj):
    """A worker's run declares no ``landing`` collection, so its rail row must
    not carry the field: the header line keys off its absence and stays
    hidden. This is the acceptance criterion that the line is a leader's
    only."""
    cwd = str(proj)
    runtime.start(layers.load("demo", cwd), cwd=cwd, scope="worker", caps={}, driver="worker")
    row = cflow2_web.rail_entry(cwd, "worker")
    assert "landing_queue" not in row


# --------------------------------------------------------------------------- #
# claunch-s9f1t: the context a person types with a dashboard start reaches the
# driver -- typed into its session with the started nudge, and kept on the run
# so flow_status returns it -- whether or not the chart declares a ``context``
# param (no packaged v2 workflow does).
# --------------------------------------------------------------------------- #
def test_the_dashboard_start_context_reaches_the_nudge_and_flow_status(proj, monkeypatch):
    cwd = str(proj)
    sent = []

    def fake_schedule(app, cwd_, scope, message, *, force=False):
        sent.append((scope, message))
        return [scope]

    monkeypatch.setattr(api_mod, "_schedule_cflow_nudges", fake_schedule)

    async def go(client, bearer):
        out = []
        for path, scope in (("/api/cflow/start", "s3"), ("/api/cflow/request", "s4")):
            resp = await client.post(path, headers=bearer, json={
                "cwd": cwd, "scope": scope, "workflow": "demo", "workflow_version": 2,
                "context": "  look at claunch-abc first\nthen the web form  "})
            out.append(resp.status)
        return out

    assert _http(go) == [200, 200]
    text = "look at claunch-abc first\nthen the web form"
    for scope in ("s3", "s4"):
        assert RunStore(cwd, scope).load_state()["context"] == text
        assert runtime.status(cwd=cwd, scope=scope)["context"] == text
    assert [s for s, _ in sent] == ["s3", "s4"]
    for _, message in sent:
        assert message.startswith(api_mod.NUDGE_CFLOW2_STARTED)
        assert message.endswith(text)
        assert "'context'" in message


def test_a_dashboard_start_without_context_keeps_the_plain_nudge(proj, monkeypatch):
    cwd = str(proj)
    sent = []
    monkeypatch.setattr(api_mod, "_schedule_cflow_nudges",
                        lambda app, cwd_, scope, message, *, force=False:
                        sent.append(message) or [scope])

    async def go(client, bearer):
        resp = await client.post("/api/cflow/start", headers=bearer, json={
            "cwd": cwd, "scope": "s3", "workflow": "demo", "workflow_version": 2,
            "context": "   "})
        return resp.status

    assert _http(go) == 200
    assert sent == [api_mod.NUDGE_CFLOW2_STARTED]
    assert "context" not in RunStore(cwd, "s3").load_state()
    assert "context" not in runtime.status(cwd=cwd, scope="s3")


def test_the_run_a_session_is_created_with_keeps_its_context(proj):
    plan = _preflight({"workflow": "pick", "task": "go", "context": "use branch x"},
                      str(proj))
    report, _opening = asyncio.run(onboard.arrange(plan, name="w2", cwd=str(proj),
                                                   mesh_mgr=None))
    assert report["workflow"]["ok"] is True
    assert runtime.status(cwd=str(proj), scope="w2")["context"] == "use branch x"


def test_the_slot_index_answers_where_a_named_run_lives(tmp_path):
    """claunch-q5pmp: a CLI command pointed at a scope from a directory that
    holds no run asks the daemon where that run lives. The index reads the
    directories the clock scans, keeps only this daemon's slot of that name,
    and reads a state only for the rows it keeps."""
    from claude_launcher.cflow2 import frontend, store as store2

    a = tmp_path / "elsewhere"
    b = tmp_path / "other"
    a.mkdir()
    b.mkdir()
    runtime.start(frontend.compile_text(
        "cflow: 2\nname: slot-demo\nnodes:\n  only: {prompt: do it}\nbody: only\n"),
        cwd=str(a), scope="s7")
    runtime.start(frontend.compile_text(
        "cflow: 2\nname: other-demo\nnodes:\n  only: {prompt: do it}\nbody: only\n"),
        cwd=str(b), scope="s8")
    clock = SimpleNamespace(cwds=lambda: [str(a), str(b)])

    answer = api_mod._slots_answer({"cflow2_clock": clock}, store2.normalize_scope("s7"))
    assert answer["scope_name"] == "s7"
    assert [row["cwd"] for row in answer["slots"]] == [str(a)]
    row = answer["slots"][0]
    assert row["workflow"] == "slot-demo" and row["status"] == "running"
    assert row["run"]

    # a scope no directory holds is an empty answer, not an error
    assert api_mod._slots_answer({"cflow2_clock": clock},
                                 store2.normalize_scope("nobody"))["slots"] == []

