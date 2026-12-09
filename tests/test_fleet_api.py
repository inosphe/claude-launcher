"""The dashboard's fleet routes (``daemon/fleet_api.py``) over a fake
executor backend: the preset list, the editor's check/save/delete, the
expansion preview and the person-only launch."""

import asyncio

import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import pytest

from claude_launcher import fleet, workspaces
from claude_launcher.daemon import actors, fleet_api
from test_workspec_import import FakeBackend

LAUNCH = {"task": "로그인 개편", "default_profile": "sr", "name": "fleet-t"}


def _run(scenario, made=None):
    def make(doc, board, *, app, loop, actor):
        fake = FakeBackend()
        if made is not None:
            made.append((doc, board, actor, fake))
        return fake

    async def go():
        app = web.Application()
        fleet_api.install(app, backend=make)
        async with TestClient(TestServer(app)) as client:
            async def call(method, path, body=None, status=200, headers=None):
                response = await client.request(method, "/api/fleet/" + path,
                                                json=body, headers=headers)
                assert response.status == status, await response.text()
                return await response.json()
            await scenario(call)
    asyncio.run(go())


def _workspace(tmp_path, name="ws"):
    d = tmp_path / name
    d.mkdir()
    return workspaces.add(str(d), name=name).path


def _short(name, parent, body):
    """A spawned session's name and parent without the ``<mesh>-`` prefix the
    import gives every session (claunch-exo1o)."""
    cut = body["mesh"] + "-"
    return (parent.removeprefix(cut) if parent else parent, name.removeprefix(cut))


def test_the_list_carries_the_builtin_with_its_groups_and_shape(home):
    async def scenario(call):
        out = await call("GET", "presets")
        assert out["default"] == fleet.DEFAULT_NAME
        row = out["presets"][0]
        assert (row["name"], row["source"], row["errors"]) == (fleet.DEFAULT_NAME, "builtin", [])
        assert [g["id"] for g in row["groups"]] == ["coord", "lead", "w"]
        assert len(row["shape"]) == 7
        assert "coordinator" in out["kinds"] and out["issue_modes"] == ["lane", "pending", "none"]
    _run(scenario)


def test_check_save_and_delete_a_preset(home):
    doc = fleet.load(fleet.BUILTIN[fleet.DEFAULT_NAME])
    doc["name"] = "mine"

    async def scenario(call):
        out = await call("POST", "check", {"doc": doc, "params": {"leads": 1, "workers": 1}})
        assert out["errors"] == [] and len(out["shape"]) == 3
        assert yaml.safe_load(out["yaml"])["name"] == "mine"
        bad = {**doc, "root": {**doc["root"], "kind": "reviewer"}}
        assert (await call("POST", "check", {"doc": bad}))["errors"]
        await call("POST", "check", {"yaml": "a: [unclosed"}, 400)
        await call("PUT", "presets/other", {"doc": doc}, 400)       # name vs address
        saved = await call("PUT", "presets/mine", {"doc": doc})
        assert saved["preset"]["source"] == "user"
        names = [p["name"] for p in (await call("GET", "presets"))["presets"]]
        assert "mine" in names
        await call("DELETE", "presets/mine")
        await call("DELETE", "presets/mine", status=404)
    _run(scenario)


def test_expand_previews_the_tree_and_names_the_missing_workspace(home, tmp_path):
    async def scenario(call):
        out = await call("POST", "expand", {"preset": fleet.DEFAULT_NAME, "launch": LAUNCH})
        assert [a["id"] for a in out["agents"]][:2] == ["coord", "lead1"]
        assert out["mesh_mode"] == "new" and out["prefix"] == ""
        assert out["board_error"] and out["lines"]
        _workspace(tmp_path)
        out = await call("POST", "expand", {"preset": fleet.DEFAULT_NAME,
                                            "launch": {**LAUNCH, "workspace": "ws"}})
        assert out["board_error"] == "" and out["board_dir"]
        out = await call("POST", "expand", {"preset": fleet.DEFAULT_NAME,
                                            "launch": {**LAUNCH, "task": ""}}, 400)
        assert out["launch_error"] is True
    _run(scenario)


def test_launch_imports_the_tree_and_refuses_an_agent(home, tmp_path):
    board = _workspace(tmp_path)
    made = []

    async def scenario(call):
        body = {"preset": fleet.DEFAULT_NAME,
                "launch": {**LAUNCH, "workspace": "ws", "params": {"leads": 1, "workers": 1}}}
        agent = {actors.HEADER: actors.header_value(actors.AGENT, "s1")}
        out = await call("POST", "launch", body, 403, headers=agent)
        assert "person" in out["error"]
        await call("POST", "launch", {**body, "launch": LAUNCH}, 400)  # no workspace
        assert made == []
        out = await call("POST", "launch", body)
        assert out["ok"] is True and out["name"] == "fleet-t"
    _run(scenario, made)
    (doc, got_board, actor, fake) = made[0]
    assert got_board == board and actor["kind"] != actors.AGENT
    spawns = [c for c in fake.calls if c[0] == "spawn"]
    assert [_short(b["name"], p, b) for _, p, b in spawns] == [
        (None, "coord"), ("coord", "lead1"), ("lead1", "lead1-w1")]
    assert spawns[0][2]["profile"] == "sr"


@pytest.mark.parametrize("exc, resumable", [
    (lambda: __import__("claude_launcher.workspec_import", fromlist=["x"])
     .SpecRefused("issues.W1.fingerprint: differs"), False),
    (lambda: RuntimeError("spawn failed"), True),
])
def test_a_launch_stop_is_resumable_unless_the_rerun_checks_refused(
        home, tmp_path, monkeypatch, exc, resumable):
    """The Spec page's rule (spec_api): a refusal wrote nothing and refuses
    again for the same spec, so the page must not offer to continue it."""
    from claude_launcher import workspec_import
    _workspace(tmp_path)

    def stop(*_a, **_k):
        raise exc()
    monkeypatch.setattr(workspec_import, "execute", stop)

    async def scenario(call):
        out = await call("POST", "launch", {"preset": fleet.DEFAULT_NAME,
                                            "launch": {**LAUNCH, "workspace": "ws"}}, 409)
        assert out["resumable"] is resumable
    _run(scenario)


def test_a_launch_with_a_lazy_group_records_the_roots_delegation(home, tmp_path):
    """claunch-rlta1: the lazy group starts nobody; the root holds a
    delegation for it, written against the launch record."""
    from claude_launcher.daemon import fleet_launches, spawn_delegation
    _workspace(tmp_path)
    made = []
    doc = {"fleet": 1, "name": "lazy", "params": {"workers": {"label": "워커 상한",
                                                              "default": 2, "min": 1, "max": 4}},
           "root": {"id": "coord", "kind": "coordinator", "workflow": "improv-coordinator-v2",
                    "children": [{"id": "w", "kind": "worker", "spawn": "lazy",
                                  "max": "workers", "workflow": "milestone-worker-v2",
                                  "issue": "pending"}]}}

    async def scenario(call):
        launch = {**LAUNCH, "workspace": "ws", "params": {"workers": 3},
                  "profiles": {"w": "glm"}}
        out = await call("POST", "expand", {"doc": doc, "launch": launch})
        assert [a["id"] for a in out["agents"]] == ["coord"]
        assert out["delegations"][0]["max"] == 3 and "최대 3개" in out["delegations"][0]["sentence"]
        out = await call("POST", "launch", {"doc": doc, "launch": launch})
        (d,) = out["delegations"]
        holder = f"{out['mesh']}-coord"
        assert (d["holder"], d["max"], d["workflow"], d["profile"], d["root_workflow"]) == (
            holder, 3, "milestone-worker-v2", "glm", "improv-coordinator-v2")
        assert d["launch"] == fleet_launches.list_records()[0]["id"]
        assert spawn_delegation.of_holder(holder)[0]["id"] == d["id"]
    _run(scenario, made)
    spawns = [c for c in made[0][3].calls if c[0] == "spawn"]
    assert len(spawns) == 1


def test_a_launch_carries_each_nodes_packs_to_the_root_and_the_delegation(home, tmp_path):
    """claunch-po8mi: the preset's node packs ride the launch -- the root's
    spawn body carries them to the daemon's pack choice, and the lazy group's
    delegation row keeps them for the children its holder makes later."""
    from claude_launcher.daemon import spawn_delegation
    _workspace(tmp_path)
    made = []
    doc = {"fleet": 1, "name": "packs", "params": {"workers": {"label": "워커 상한",
                                                               "default": 2, "min": 1, "max": 4}},
           "root": {"id": "coord", "kind": "coordinator", "workflow": "improv-coordinator-v2",
                    "prompt_packs": ["beads"],
                    "children": [{"id": "w", "kind": "worker", "spawn": "lazy",
                                  "max": "workers", "workflow": "milestone-worker-v2",
                                  "issue": "pending", "prompt_packs": ["beads"]}]}}

    async def scenario(call):
        launch = {**LAUNCH, "workspace": "ws", "profiles": {"w": "glm"}}
        out = await call("POST", "launch", {"doc": doc, "launch": launch})
        (d,) = out["delegations"]
        row = spawn_delegation.get(d["id"])
        assert row["prompt_packs"] == ["beads"]
        child = spawn_delegation.child_body(row, {"workflow": "milestone-worker-v2"}, name="w1")
        assert child["prompt_packs"] == ["beads"]
        bad = {**doc, "root": {**doc["root"], "prompt_packs": ["nope"]}}
        out = await call("POST", "launch", {"doc": bad, "launch": launch}, 400)
        assert "unknown prompt pack(s) nope" in str(out)
    _run(scenario, made)
    (spawn,) = [c for c in made[0][3].calls if c[0] == "spawn"]
    assert spawn[2]["prompt_packs"] == ["beads"]
