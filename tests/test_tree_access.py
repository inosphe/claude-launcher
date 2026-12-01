"""Tree ownership, session ro/rw and the cflow2 start check (claunch-fnu6g.1).

A: the daemon records a linked worktree's owner and a session's location
(never inferred from the transcript), and backfills both at boot.
B: a session is ro or rw; only a dashboard login changes it.
C: a v2 run whose nodes write the working tree needs an rw driver, decided
by the session the daemon vouches for -- never by a name in CLAUNCH_SESSION.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import mcp_forward, request_context
from claude_launcher.cflow2 import access_gate, ir, layers, runtime
from claude_launcher.cflow2.frontend import FrontendError, compile_text
from claude_launcher.daemon import actors, paths, tree_access
from claude_launcher.daemon.harness import SessionDef


def _chart(body: str, top: str = ""):
    return compile_text("cflow: 2\nname: t\n" + top + "nodes:\n" + body + "body: a\n",
                        resolve_include=lambda n: None)


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(tree_access, "STATE", tree_access._State())
    monkeypatch.setattr(access_gate, "PROVIDER", None)


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "master")
    _git(main, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", "init")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "side", str(wt))
    return main, wt


# ---------------------------------------------------------------- C: ir


def test_tree_write_effects_and_outside_scopes():
    assert ir.TREE_WRITE_EFFECTS == {"fs.write", "git.commit", "git.branch", "git.rebase",
                                     "git.merge", "git.push"}
    assert ir.writes_tree("fs.write")
    assert ir.writes_tree("git.commit")
    assert not ir.writes_tree("fs.write:reports")
    assert not ir.writes_tree("fs.write:scratch")
    assert ir.writes_tree("fs.write:src")
    assert not ir.writes_tree("git.worktree")
    assert not ir.writes_tree("fs.read")


def test_required_access_reads_node_effects():
    ro = _chart("  a: {prompt: x, effects: [fs.read, 'fs.write:reports']}\n")
    assert ir.required_access(ro)["access"] == "ro"
    rw = _chart("  a: {prompt: x, effects: [fs.write]}\n")
    need = ir.required_access(rw)
    assert need["access"] == "rw"
    assert need["by"][0]["effects"] == ["fs.write"]


def test_requires_overrides_effects_on_a_node_and_on_the_workflow():
    node = _chart("  a: {prompt: x, effects: [fs.write], requires: ro}\n")
    assert ir.required_access(node)["access"] == "ro"
    node_rw = _chart("  a: {prompt: x, requires: rw}\n")
    assert ir.required_access(node_rw)["access"] == "rw"
    top = _chart("  a: {prompt: x, effects: [fs.write]}\n", top="requires: ro\n")
    need = ir.required_access(top)
    assert need["access"] == "ro" and need["declared"] == "ro"


def test_a_bad_requires_is_a_compile_error():
    with pytest.raises(FrontendError, match="requires"):
        _chart("  a: {prompt: x, requires: write}\n")
    with pytest.raises(FrontendError, match="requires"):
        _chart("  a: {prompt: x}\n", top="requires: yes-please\n")


# ---------------------------------------------------------------- A: records


def test_session_def_keeps_location_and_access():
    sdef = SessionDef(name="a", location={"path": "/x", "source": "created", "at": "t"},
                      access={"value": "ro", "by": "user", "at": "t"})
    back = SessionDef.from_dict(sdef.to_dict())
    assert back.location == sdef.location and back.access == sdef.access
    plain = SessionDef(name="b").to_dict()
    assert "location" not in plain and "access" not in plain
    bad = SessionDef.from_dict({"name": "c", "access": {"value": "admin"}})
    assert bad.access is None


def test_owner_is_recorded_for_a_linked_worktree_only(home, repo):
    main, wt = repo
    rec, outcome = tree_access.record_owner(str(wt), "w1", source="created",
                                            base_branch="master", base_commit="abc")
    assert outcome == "recorded" and rec["owner"] == "w1" and rec["base_branch"] == "master"
    assert tree_access.record_owner(str(wt / "."), "w1", source="created")[1] == "same"
    rec2, outcome = tree_access.record_owner(str(wt), "w2", source="created")
    assert outcome == "held" and rec2["owner"] == "w1"
    assert tree_access.record_owner(str(main), "lead", source="created") == (None, "main")
    assert tree_access.tree_of(str(main)) is None
    assert tree_access.tree_of(str(wt))["owner"] == "w1"
    # the file is under the (isolated) daemon dir and is valid JSON
    assert tree_access.trees_path().parent == paths.daemon_dir()
    assert tree_access.release_owner("w1") == [tree_access.tree_root(str(wt))]
    assert tree_access.tree_of(str(wt)) is None


def test_an_exited_owner_keeps_its_tree_record_until_a_person_recovers_it(home, repo):
    """D3 (claunch-fnu6g E): an owner that ran and exited leaves the record in
    place. A later session is held, not made owner; the person's ``take over``
    changes whose the tree is, and an explicit release removes it."""
    main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    assert tree_access.tree_of(str(wt))["owner"] == "w1"
    _, outcome = tree_access.record_owner(str(wt), "w2", source="created")
    assert outcome == "held"
    rec = tree_access.take_over(str(wt), "w2", by="user")
    assert rec["owner"] == "w2" and rec["taken_over_from"] == "w1"
    assert tree_access.release_owner("w2") == [tree_access.tree_root(str(wt))]
    assert tree_access.tree_of(str(wt)) is None


def test_discard_does_not_release_an_exited_owners_tree(home, repo):
    """The one exit-adjacent place that touches ownership is ``discard``, for
    a staged session that never started. A session that ran (has an exit
    code) keeps its record (D3)."""
    from claude_launcher.daemon.manager import SessionManager

    main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mgr._sessions["w1"] = SimpleNamespace(
        sdef=SimpleNamespace(name="w1"), pty=None, exit_code=0)
    mgr.discard("w1")
    assert tree_access.tree_of(str(wt))["owner"] == "w1"

    # a session that never started gives its tree back: it cannot have written.
    mgr._sessions["w2"] = SimpleNamespace(
        sdef=SimpleNamespace(name="w2"), pty=None, exit_code=None)
    tree_access.take_over(str(wt), "w2", by="user")
    mgr.discard("w2")
    assert tree_access.tree_of(str(wt)) is None


def test_default_access_rule():
    loc = {"path": "/x", "source": "created"}
    assert tree_access.default_access(quick_fork_of="p", roles=[], location=loc)[0] == "ro"
    assert tree_access.default_access(quick_fork_of=None, roles=["reviewer"],
                                      location=loc)[0] == "ro"
    assert tree_access.default_access(quick_fork_of=None, roles=["pm"], location=loc)[0] == "ro"
    assert tree_access.default_access(quick_fork_of=None, roles=["leader", "worker"],
                                      location=loc)[0] == "rw"
    assert tree_access.default_access(quick_fork_of=None, roles=[], location=None) == (
        "ro", "no location record")


def test_explicit_access_wins_over_the_default():
    sdef = SimpleNamespace(quick_fork_of=None, location={"path": "/x"},
                           access={"value": "ro", "by": "user", "at": "t"})
    info = tree_access.resolve_access(sdef, ["worker"])
    assert info["access"] == "ro" and info["source"] == "explicit" and info["default"] == "rw"


def test_backfill_fills_locations_and_owners_and_reports(home, repo, tmp_path):
    main, wt = repo
    sessions = [
        SimpleNamespace(sdef=SessionDef(name="lead", cwd=str(main))),
        SimpleNamespace(sdef=SessionDef(name="w1", cwd=str(wt))),
        SimpleNamespace(sdef=SessionDef(name="rev", cwd=str(wt))),
        SimpleNamespace(sdef=SessionDef(name="gone", cwd=str(tmp_path / "nope"))),
    ]
    set_calls = {}
    roles = {"rev": ["reviewer"]}
    assert not tree_access.STATE.enforced
    report = tree_access.backfill(sessions, roles_of=lambda n: roles.get(n, []),
                                  set_location=lambda n, loc: set_calls.__setitem__(n, loc))
    assert set(set_calls) == {"lead", "w1", "rev"}
    assert set_calls["w1"]["source"] == "backfill"
    assert report["counts"]["owners"] == 1 and report["owners"][0]["session"] == "w1"
    reasons = {r["session"]: r["reason"] for r in report["unfilled"]}
    assert "gone" in reasons["gone"] and "owned by w1" in reasons["rev"]
    assert {r["session"] for r in report["read_only"]} == {"rev", "gone"}
    assert tree_access.STATE.enforced
    assert tree_access.backfill_path().is_file()
    assert "1 tree owner(s)" in tree_access.report_text(report)


def test_a_marker_file_from_an_earlier_boot_does_not_enforce(home):
    tree_access.backfill_path().parent.mkdir(parents=True, exist_ok=True)
    tree_access.backfill_path().write_text('{"counts": {}}', encoding="utf-8")
    assert not tree_access.STATE.enforced


# ---------------------------------------------------------------- B: API


BEARER = {"Authorization": "Bearer sekrit"}


def _with_client(body, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                        mesh=MeshManager(mgr, root=paths.daemon_dir() / "mesh-test"))
        client = TestClient(TestServer(app))
        await client.start_server()
        app["cookie_sessions"].add("dash-cookie")
        browser = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        try:
            await body(client, browser, mgr)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _register_wait():
    import sys

    from claude_launcher import lineage, profile, store

    child = "import sys\nfor line in sys.stdin:\n    pass\n"
    store.update(lambda doc: doc.setdefault("harnesses", {}).update(
        {"w": {"command": [sys.executable, "-u", "-c", child]}}))
    if not profile.resolve("w").exists():
        lineage.set_harness(profile.create("w"), "w")


def test_access_is_changed_from_the_dashboard_only(home, tmp_path):
    _register_wait()

    async def body(client, browser, mgr):
        mgr.create(SessionDef(name="a", harness="w", profile="w", cwd=str(tmp_path)))
        assert mgr.get("a").sdef.location["source"] == "created"
        resp = await client.get("/api/sessions/a/access", headers=BEARER)
        data = await resp.json()
        assert resp.status == 200 and data["access"] == "rw" and data["source"] == "default"
        assert data["enforced"] is False

        # a session's own token cannot grant or drop write access
        for headers in (BEARER, {**BEARER, actors.HEADER: "agent:a"},
                        {**BEARER, actors.HEADER: "user"}):
            resp = await client.post("/api/sessions/a/access", json={"access": "ro"},
                                     headers=headers)
            assert resp.status == 403, headers
        assert mgr.get("a").sdef.access is None
        # a dashboard login that declares an agent is refused too
        resp = await client.post("/api/sessions/a/access", json={"access": "ro"},
                                 headers={**browser, actors.HEADER: "agent:a"})
        assert resp.status == 403

        resp = await client.post("/api/sessions/a/access", json={"access": "ro"},
                                 headers=browser)
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["access"] == "ro"
        assert mgr.get("a").sdef.access["value"] == "ro"
        resp = await client.post("/api/sessions/a/access", json={"access": "admin"},
                                 headers=browser)
        assert resp.status == 400
        resp = await client.post("/api/sessions/a/access", json={"access": None},
                                 headers=browser)
        assert (await resp.json())["source"] == "default"
        resp = await client.post("/api/sessions/zz/access", json={"access": "rw"},
                                 headers=browser)
        assert resp.status == 404

    _with_client(body, tmp_path)


# ---------------------------------------------------------------- C: start check


RW_CHART = "  a: {prompt: x, effects: [fs.write, git.commit]}\n"


def _info(access, *, enforced=True, reason="mesh role reviewer"):
    return {"access": access, "source": "default", "reason": reason, "enforced": enforced,
            "change": tree_access.CHANGE_HOW}


def _daemon_lookup(monkeypatch, table):
    monkeypatch.setattr(access_gate, "lookup",
                        lambda name: (table.get(name), "test") if name in table
                        else (None, "no such session"))


def test_not_enforced_yet_is_a_warning_only(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _daemon_lookup(monkeypatch, {"rev": _info("ro", enforced=False)})
    note = access_gate.check_start(_chart(RW_CHART), driver="rev", caller="user")
    assert "not enforced" in note
    _daemon_lookup(monkeypatch, {})
    assert "skipped" in access_gate.check_start(_chart(RW_CHART), driver="rev", caller="user")


def test_ro_chart_never_asks(monkeypatch):
    called = []
    monkeypatch.setattr(access_gate, "lookup", lambda n: called.append(n) or (None, ""))
    assert access_gate.check_start(_chart("  a: {prompt: x}\n"), driver="rev",
                                   caller="agent") is None
    assert called == []


def _as_session(monkeypatch, name, *, token=True, key="k" * 32):
    monkeypatch.setattr(access_gate, "_daemon_key", lambda: key)
    monkeypatch.setenv("CLAUNCH_SESSION", name)
    if token:
        monkeypatch.setenv(mcp_forward.TOKEN_ENV, mcp_forward.session_token(key, name))
    else:
        monkeypatch.delenv(mcp_forward.TOKEN_ENV, raising=False)


def test_an_ro_session_is_refused_with_how_to_change_it(monkeypatch):
    _as_session(monkeypatch, "rev")
    _daemon_lookup(monkeypatch, {"rev": _info("ro")})
    with pytest.raises(access_gate.AccessRefused) as err:
        access_gate.check_start(_chart(RW_CHART), driver="rev", caller="agent")
    text = str(err.value)
    assert "rev is read-only" in text and "mesh role reviewer" in text  # current, why
    assert "fs.write" in text and "git.commit" in text                  # needed, by what
    assert "dashboard" in text and "ro/rw toggle" in text               # how to change


def test_an_rw_session_passes(monkeypatch):
    _as_session(monkeypatch, "w1")
    _daemon_lookup(monkeypatch, {"w1": _info("rw")})
    assert access_gate.check_start(_chart(RW_CHART), driver="w1", caller="agent") is None


def test_renaming_claunch_session_does_not_borrow_access(monkeypatch):
    """CLAUNCH_SESSION isolation: an ro session that names an rw one."""
    _daemon_lookup(monkeypatch, {"rev": _info("ro"), "w1": _info("rw")})
    # its own token, another session's name
    key = "k" * 32
    monkeypatch.setattr(access_gate, "_daemon_key", lambda: key)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    monkeypatch.setenv(mcp_forward.TOKEN_ENV, mcp_forward.session_token(key, "rev"))
    with pytest.raises(access_gate.AccessRefused, match="could not be identified"):
        access_gate.check_start(_chart(RW_CHART), driver="w1", caller="agent")
    # no token at all
    _as_session(monkeypatch, "w1", token=False)
    with pytest.raises(access_gate.AccessRefused, match="could not be identified"):
        access_gate.check_start(_chart(RW_CHART), driver="w1", caller="agent")


def test_unsetting_claunch_session_keeps_the_token_deciding(monkeypatch):
    """A session's shell that drops CLAUNCH_SESSION but keeps its token is
    judged by the token, not read as a person's terminal (review m-a254bd49)."""
    _daemon_lookup(monkeypatch, {"rev": _info("ro"), "w1": _info("rw")})
    key = "k" * 32
    monkeypatch.setattr(access_gate, "_daemon_key", lambda: key)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    # its own token, another (rw) session named as the driver: refused
    monkeypatch.setenv(mcp_forward.TOKEN_ENV, mcp_forward.session_token(key, "rev"))
    with pytest.raises(access_gate.AccessRefused, match="could not be identified"):
        access_gate.check_start(_chart(RW_CHART), driver="w1", caller="agent")
    # its own token naming itself: judged as itself (ro), refused by access
    with pytest.raises(access_gate.AccessRefused, match="rev is read-only"):
        access_gate.check_start(_chart(RW_CHART), driver="rev", caller="agent")
    # the rw session's own token naming it: passes
    monkeypatch.setenv(mcp_forward.TOKEN_ENV, mcp_forward.session_token(key, "w1"))
    assert access_gate.check_start(_chart(RW_CHART), driver="w1", caller="agent") is None


def test_no_session_environment_at_all_is_judged_by_the_driver(monkeypatch):
    """No CLAUNCH_SESSION and no token: a person's terminal, and the driver's
    own access decides (a session that removes both is the A5 limit)."""
    _daemon_lookup(monkeypatch, {"rev": _info("ro"), "w1": _info("rw")})
    monkeypatch.setattr(access_gate, "_daemon_key", lambda: "k" * 32)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv(mcp_forward.TOKEN_ENV, raising=False)
    with pytest.raises(access_gate.AccessRefused, match="rev is read-only"):
        access_gate.check_start(_chart(RW_CHART), driver="rev", caller="user")
    assert access_gate.check_start(_chart(RW_CHART), driver="w1", caller="user") is None


def test_in_the_daemon_the_envelope_session_decides(monkeypatch):
    """A forwarded call is judged as the envelope's session, whatever its
    env snapshot or the slot's driver says."""
    monkeypatch.setattr(request_context, "_mode", request_context.DAEMON)
    table = {"rev": _info("ro"), "w1": _info("rw")}
    monkeypatch.setattr(access_gate, "PROVIDER", lambda name: table.get(name))
    ctx = request_context.RequestContext(session="rev", cwd="/",
                                         env={"CLAUNCH_SESSION": "w1"})
    with request_context.call_scope(), request_context.bind(ctx):
        with pytest.raises(access_gate.AccessRefused, match="rev is read-only"):
            access_gate.check_start(_chart(RW_CHART), driver="w1", caller="agent")
    # the daemon starting a run for a session (the dashboard) names it itself
    assert access_gate.check_start(_chart(RW_CHART), driver="w1", caller="user",
                                   trusted=True) is None


def test_main_checkout_leader_starts_improv_leader_and_a_reviewer_does_not(
        home, repo, monkeypatch):
    """D9: the main checkout is nobody's tree, and a leader created there has
    a location record, so it is rw; a reviewer there is ro."""
    main, _wt = repo
    chart = layers.load("improv-leader-v2")
    assert ir.required_access(chart)["access"] == "rw"
    lead = SimpleNamespace(quick_fork_of=None, access=None,
                           location=tree_access.location(str(main), "created"))
    rev = SimpleNamespace(quick_fork_of=None, access=None,
                          location=tree_access.location(str(main), "created"))
    table = {"lead": {**tree_access.resolve_access(lead, ["leader"]), "enforced": True},
             "rev": {**tree_access.resolve_access(rev, ["reviewer"]), "enforced": True,
                     "change": tree_access.CHANGE_HOW}}
    _daemon_lookup(monkeypatch, table)
    assert tree_access.tree_of(str(main)) is None
    _as_session(monkeypatch, "lead")
    assert access_gate.check_start(chart, driver="lead", caller="agent") is None
    _as_session(monkeypatch, "rev")
    with pytest.raises(access_gate.AccessRefused, match="rev is read-only"):
        access_gate.check_start(chart, driver="rev", caller="agent")


def test_runtime_start_refuses_and_writes_nothing(tmp_path, monkeypatch):
    _as_session(monkeypatch, "rev")
    _daemon_lookup(monkeypatch, {"rev": _info("ro")})
    with pytest.raises(runtime.FlowError, match="read-only"):
        runtime.start(_chart(RW_CHART), cwd=str(tmp_path), scope="rev", driver="rev",
                      caller=runtime.CALLER_AGENT)
    assert not runtime.RunStore(str(tmp_path), "rev").exists()
    # a warning (not enforced) lets it start and says so
    _daemon_lookup(monkeypatch, {"rev": _info("ro", enforced=False)})
    out = runtime.start(_chart(RW_CHART), cwd=str(tmp_path), scope="rev", driver="rev",
                        caller=runtime.CALLER_AGENT)
    assert "not enforced" in out["access_check"]


# ---------------------------------------------------------------- package workflows


def test_ro_default_roles_drive_ro_workflows_and_writers_need_rw():
    """The workflows the ro-default roles drive (coordinator, review) need ro
    only, so the default never refuses them; the implementing ones need rw."""
    for name in ("improv-coordinator-v2", "review-request-v2"):
        assert ir.required_access(layers.load(name))["access"] == "ro", name
    for name in ("improv-worker-v2", "improv-leader-v2"):
        assert ir.required_access(layers.load(name))["access"] == "rw", name
