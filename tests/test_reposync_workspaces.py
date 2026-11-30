"""The Workspaces page's Sync panel routes (claunch-tqm2e).

One workspace's status (remotes, peers sharing an address, the plan), the
sync of the plan that was shown (refused when it moved underneath), and
publishing / receiving a work branch -- all against real git clones of one
bare remote. Every push waits behind the reposync approval gate: a POST
without an approved card, which any holder of the daemon token could send,
files the card and pushes nothing. Peers come from a stand-in relay: an
unreadable peer narrows the answer and never stops the plan.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
import sys
from pathlib import Path

import pytest

from claude_launcher import workspaces
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

AUTH = {"Authorization": "Bearer sekrit"}


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr}"
    return done.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD")


def _clone(remote: Path, where: Path, remote_name: str) -> Path:
    subprocess.run(["git", "clone", "-q", "-o", remote_name, str(remote), str(where)], check=True)
    _git(where, "config", "user.email", "t@example.com")
    _git(where, "config", "user.name", "t")
    _git(where, "config", "commit.gpgsign", "false")
    return where


def _build_world(root: Path) -> None:
    """``seed`` (one commit on master), its bare ``shared.git``, and two
    clones ``a`` and ``b`` with ``origin`` pointing at it."""
    seed = root / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "master")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    _git(seed, "config", "commit.gpgsign", "false")
    _commit(seed, "base.txt")
    remote = root / "shared.git"
    cloned = subprocess.run(
        ["git", "clone", "-q", "--bare", str(seed), str(remote)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert cloned.returncode == 0, (
        f"git clone --bare {seed} {remote}: exit {cloned.returncode}\n"
        f"stdout: {cloned.stdout}\nstderr: {cloned.stderr}"
    )
    _clone(remote, root / "a", "origin")
    _clone(remote, root / "b", "origin")


@pytest.fixture
def world(home, tmp_path, repo_template):
    """Built once per worker (``repo_template``) and copied: the build is
    about sixteen git processes. The clones' ``origin`` is the one absolute
    path in the copy, so it is pointed at this test's ``shared.git``.

    The template is copied straight into ``tmp_path``: copying it aside and
    renaming the entries out failed on Windows with WinError 5
    (claunch-5xqhd.3.4.2.1.2)."""
    repo_template("reposync-world", _build_world, tmp_path, exist_ok=True)
    remote = tmp_path / "shared.git"
    a, b = tmp_path / "a", tmp_path / "b"
    for clone in (a, b):
        _git(clone, "remote", "set-url", "origin", str(remote))
    workspaces.add(str(a), "proj")
    return {"remote": remote, "a": a, "b": b}


@pytest.fixture
def fake(home, tmp_path, monkeypatch):
    """The same two clones of one remote as ``world``, held by the git fake
    (``tests/_reposync_fake.py``, claunch-cyglq) instead of real repositories.
    For the tests whose subject is a decision the routes take from what git
    reports -- the approval card, a stale plan, the history line -- not git
    itself. Each such decision keeps one real-clone test beside it."""
    import _reposync_fake as reposync_fake

    git = reposync_fake.install(monkeypatch)
    remote = git.remote(str(tmp_path / "shared.git"))
    a = git.clone(remote, str(tmp_path / "a"))
    b = git.clone(remote, str(tmp_path / "b"))
    workspaces.add(a.path, "proj")
    return {"git": git, "remote": remote, "a": a, "b": b}


def _with_app(fn, *, peers=None, me="pc-a"):
    """``peers``: machine -> repos list, or an Exception the stand-in relay
    raises for that machine."""
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                        relay_state=lambda: {"name": me})
        if peers is not None:
            mm = app["mesh"]

            async def lister():
                return [me, *peers]

            async def transport(machine, path, body):
                assert path == "/peer/repos"
                got = peers[machine]
                if isinstance(got, Exception):
                    raise got
                return {"repos": got}

            mm.peer_lister, mm.peer_transport = lister, transport
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await fn(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_status_plans_without_any_peer(fake):
    git, a, b = fake["git"], fake["a"], fake["b"]
    b.commit()
    b.push()

    async def body(client):
        resp = await client.get("/api/reposync/workspaces/proj/status", headers=AUTH)
        assert resp.status == 200
        doc = await resp.json()
        assert doc["workspace"] == "proj" and doc["machine"] == "pc-a"
        assert doc["peers"] == []
        assert doc["problems"] == ["relay uplink is not running -- peers not consulted"]
        assert doc["plan"]["action"] == "ff" and doc["plan"]["behind"] == 1
        assert "master" in doc["branches"]

    _with_app(body)
    # with no peer to name a remote, the plan stands on the clone's only one
    assert [c[2] for c in git.ran("plan")] == ["origin"]


def test_status_lists_peers_sharing_the_address_and_survives_an_unreadable_one(fake):
    git, a = fake["git"], fake["a"]
    a.add_remote("gh", git.unreachable("https://git.example/Org/Proj.git"), fetch=False)
    peers = {
        "pc-b": [{"workspace": "proj", "remotes": [{"name": "up", "key": "git.example/org/proj"}],
                  "branches": {"master": "c" * 40}}],
        "pc-c": [{"workspace": "other", "remotes": [{"name": "o", "key": "git.example/org/x"}]}],
        "pc-old": RuntimeError("404"),
    }

    async def body(client):
        resp = await client.get("/api/reposync/workspaces/proj/status?remote=origin", headers=AUTH)
        doc = await resp.json()
        assert [(r["machine"], r["local_remote"], r["peer_remote"]) for r in doc["peers"]] == [
            ("pc-b", "gh", "up")]
        assert len(doc["problems"]) == 1 and doc["problems"][0].startswith("pc-old:")
        # the plan still stands on the remote that was named
        assert doc["plan"]["remote"] == "origin"

    _with_app(body, peers=peers)
    assert [c[2] for c in git.ran("plan")] == ["origin"], "the shared gh is not planned"


def test_status_of_an_unknown_workspace_is_404(world):
    async def body(client):
        resp = await client.get("/api/reposync/workspaces/nope/status?peers=0", headers=AUTH)
        assert resp.status == 404

    _with_app(body)


def _shown(plan, **extra):
    return {**{k: plan[k] for k in ("remote", "branch", "local", "upstream")}, **extra}


async def _status_plan(client):
    doc = await (await client.get("/api/reposync/workspaces/proj/status?peers=0",
                                  headers=AUTH)).json()
    return doc["plan"]


def _agent_parent(client, world, monkeypatch):
    """Real child staging/worktree creation, with only process onboarding replaced."""
    from claude_launcher import lineage, profile, store
    from claude_launcher.daemon import api
    from claude_launcher.daemon.harness import SessionDef

    store.update(lambda doc: doc.update({
        "harnesses": {"sync-test": {"command": [sys.executable, "-c", "pass"]}},
    }))
    lineage.set_harness(profile.create("sync-test"), "sync-test")
    manager = client.app["manager"]
    repo = world["a"]
    cwd = str(getattr(repo, "path", repo))      # a real clone, or the git fake's checkout
    parent = manager.stage(SessionDef(name="sync-parent", profile="sync-test", cwd=cwd))
    assignments = []

    async def onboard(request, child, body, *, parent):
        assignments.append((child, body, parent))
        return {"test_onboarding": True}

    monkeypatch.setattr(api, "_onboard_and_launch", onboard)
    return parent, assignments


def test_agent_parents_carry_mesh_and_role(fake, monkeypatch):
    """The parent picker labels each candidate with its meshes and roles
    (claunch-7ez8s); a session in no mesh carries an empty list."""
    async def body(client):
        parent, _ = _agent_parent(client, fake, monkeypatch)
        url = "/api/reposync/workspaces/proj/status?peers=0&fetch=0"
        status = await (await client.get(url, headers=AUTH)).json()
        row = next(p for p in status["agent_parents"] if p["name"] == parent.sdef.name)
        assert row["meshes"] == []
        mm = client.app["mesh"]
        mm.create("team")
        await mm.join("team", parent.sdef.name, handle="lead", role="leader")
        status = await (await client.get(url, headers=AUTH)).json()
        row = next(p for p in status["agent_parents"] if p["name"] == parent.sdef.name)
        assert row["meshes"] == [{"mesh": "team", "role": "leader"}]

    _with_app(body)
    assert fake["git"].ran("fetch") == [], "fetch=0 fetches nothing"


def test_sync_agent_a_stages_isolated_child_without_executing_or_pushing(world, monkeypatch):
    from claude_launcher.daemon import api, reposync_agent

    mine = _commit(world["a"], "mine.txt")
    before = _git(world["remote"], "rev-parse", "master")
    monkeypatch.setattr(api, "_ws_execute", lambda *_: pytest.fail("A must not execute sync"))

    async def body(client):
        parent, assignments = _agent_parent(client, world, monkeypatch)
        plan = await _status_plan(client)
        req = _shown(plan, agent_mode="agent", agent_parent=parent.sdef.name)
        # Preview reads the shown refs without fetch, staging or execution.
        from claude_launcher import reposync
        with monkeypatch.context() as preview_patch:
            preview_patch.setattr(reposync, "fetch", lambda *_: pytest.fail("preview must not fetch"))
            resp = await client.post("/api/reposync/workspaces/proj/agent-preview",
                                     json={**_shown(plan), "kind": "sync"}, headers=AUTH)
            assert resp.status == 200
            preview = await resp.json()
        assert not assignments
        assert "Whenever rebasing, use git rebase --rebase-merges" in preview["prompt"]
        # Concurrent double-clicks must stage only one child.
        responses = await asyncio.gather(*[
            client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
            for _ in range(2)
        ])
        assert [r.status for r in responses] == [202, 202]
        docs = [await r.json() for r in responses]
        assert docs[0]["agent"]["session"] == docs[1]["agent"]["session"]
        assert len(assignments) == 1
        child, assignment, spawned_parent = assignments[0]
        assert preview["prompt"] == assignment["task"] == child.sdef.task
        assert docs[0]["agent"]["prompt"] == child.sdef.task
        assert spawned_parent == parent.sdef.name == child.sdef.parent
        assert child.sdef.profile == parent.sdef.profile
        assert Path(child.sdef.cwd) != world["a"]
        assert _git(Path(child.sdef.cwd), "rev-parse", "HEAD") == mine
        # the spawn field's reserved word, not a boolean (claunch-ouvjx)
        assert assignment["worktree"] == "auto"
        assert assignment["branch_from"] == mine and assignment["workflow"] == "reposync-merge-push-v2"
        assert '"remote": "origin"' in child.sdef.task
        assert "Delegation does not approve a push" in child.sdef.task
        assert _git(world["remote"], "rev-parse", "master") == before
        assert _git(world["a"], "rev-parse", "master") == mine
        assert not (await (await client.get("/api/reposync/requests", headers=AUTH)).json())["requests"]
        status = await (await client.get("/api/reposync/workspaces/proj/status?peers=0&fetch=0",
                                        headers=AUTH)).json()
        assert status["agent"]["session"] == child.sdef.name
        assert status["agent"]["prompt"] == child.sdef.task
        assert parent.sdef.name in [p["name"] for p in status["agent_parents"]]
        # The persisted task alone identifies ownership after a restore.
        assert reposync_agent.active(client.app["manager"], str(world["a"])) is child
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=_shown(plan), headers=AUTH)
        assert resp.status == 409 and "already assigned" in (await resp.json())["error"]
        child.exited = True
        assert reposync_agent.active(client.app["manager"], str(world["a"])) is None

    _with_app(body)


def test_sync_agent_a_held_parent_is_offered_and_woken_before_staging(world, monkeypatch):
    """A held session is asleep, not gone (claunch-8tvq7): the Sync panel
    offers it as a parent, and delegating to it wakes it before the child is
    staged under it. A killed one stays off the list and is refused."""
    _commit(world["a"], "mine.txt")

    async def body(client):
        parent, assignments = _agent_parent(client, world, monkeypatch)
        manager = client.app["manager"]
        parent.exited, parent.held_at = True, "2026-10-13T00:00:00+00:00"
        woken = []

        async def wake(name, *, by=""):
            woken.append((name, by))
            parent.exited, parent.held_at = False, None
            return parent

        monkeypatch.setattr(manager, "wake_async", wake)
        status = await (await client.get("/api/reposync/workspaces/proj/status?peers=0",
                                        headers=AUTH)).json()
        rows = {p["name"]: p for p in status["agent_parents"]}
        assert rows[parent.sdef.name]["held"] is True
        req = _shown(status["plan"], agent_mode="agent", agent_parent=parent.sdef.name)
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
        assert resp.status == 202, await resp.json()
        assert woken == [(parent.sdef.name, "workspace-sync")]
        assert len(assignments) == 1 and assignments[0][2] == parent.sdef.name

        # Killed: not offered, and naming it anyway is refused.
        reposync_child = assignments[0][0]
        reposync_child.exited = True
        parent.exited, parent.held_at = True, None
        status = await (await client.get("/api/reposync/workspaces/proj/status?peers=0&fetch=0",
                                        headers=AUTH)).json()
        assert parent.sdef.name not in [p["name"] for p in status["agent_parents"]]
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
        assert resp.status == 400 and "live agent parent" in (await resp.json())["error"]

    _with_app(body)


def test_a_failed_command_sync_is_handed_to_an_agent_by_hand(world, monkeypatch):
    """B ("Run commands, agent on failure") was removed (claunch-w1aml): a real
    conflict in commands mode only reports the error and spawns nothing. The
    user then switches to agent mode and sends the same plan; the child gets
    the plan and no failure output."""
    for repo, content in [(world["a"], "ours\n"), (world["b"], "theirs\n")]:
        (repo / "base.txt").write_text(content)
        _git(repo, "commit", "-qam", "edit base")
    _git(world["b"], "push", "-q", "origin", "master")
    before = _git(world["remote"], "rev-parse", "master")

    async def body(client):
        parent, assignments = _agent_parent(client, world, monkeypatch)
        plan = await _status_plan(client)
        req = _shown(plan, agent_mode="commands")
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
        assert resp.status == 202 and not assignments
        rid = (await resp.json())["request"]
        await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json={**req, "request": rid}, headers=AUTH)
        doc = await resp.json()
        assert resp.status == 409, doc
        assert not assignments and "base.txt" in doc["error"]
        assert "operation_error" not in doc
        assert _git(world["a"], "rev-parse", "master") == plan["local"]
        assert _git(world["remote"], "rev-parse", "master") == before
        # the same plan, now delegated by hand
        resp = await client.post(
            "/api/reposync/workspaces/proj/sync", headers=AUTH,
            json=_shown(plan, agent_mode="agent", agent_parent=parent.sdef.name))
        doc = await resp.json()
        assert resp.status == 202 and doc["status"] == "delegated", doc
        [(child, assignment, _parent)] = assignments
        assert assignment["workflow"] == "reposync-merge-push-v2"
        assert assignment["role"] == "sync-integrator"
        assert set(assignment["cflow_inputs"]) == {"assignment"}
        card = json.loads(assignment["cflow_inputs"]["assignment"])
        assert (card["local"], card["upstream"]) == (plan["local"], plan["upstream"])
        assert "base.txt" not in child.sdef.task and "operation_error" not in doc

    _with_app(body)


def test_sync_commands_success_rejection_and_stale_plan_do_not_spawn(fake, monkeypatch):
    git, a, remote = fake["git"], fake["a"], fake["remote"]
    mine = a.commit()

    async def body(client):
        parent, assignments = _agent_parent(client, fake, monkeypatch)
        plan = await _status_plan(client)
        req = _shown(plan, agent_mode="commands")
        # No delegation on a stale plan, in either mode.
        for mode in ("agent", "commands"):
            resp = await client.post("/api/reposync/workspaces/proj/sync",
                                     json={**req, "local": "0" * 40, "agent_mode": mode,
                                           "agent_parent": parent.sdef.name}, headers=AUTH)
            assert resp.status == 409 and (await resp.json())["stale"]
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
        rid = (await resp.json())["request"]
        await client.post(f"/api/reposync/requests/{rid}/reject", headers=AUTH)
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json={**req, "request": rid}, headers=AUTH)
        assert resp.status == 409 and not assignments
        assert git.ran("execute") == [], "neither a stale plan nor a refused card ran"
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
        rid = (await resp.json())["request"]
        await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json={**req, "request": rid}, headers=AUTH)
        assert resp.status == 200 and (await resp.json())["pushed"]
        assert not assignments and remote.heads["master"] == mine

    _with_app(body)
    assert [c[4] for c in git.ran("execute")] == ["push"]


def test_sync_agent_publish_preserves_destination(world, monkeypatch):
    from claude_launcher import reposync, reposync_flow

    _git(world["a"], "branch", "work")
    monkeypatch.setattr(reposync_flow, "approval_mode", lambda: reposync_flow.AUTO)
    monkeypatch.setattr(reposync, "publish_branch",
                        lambda *a, **k: pytest.fail("agent mode must not attempt a push"))

    async def body(client):
        parent, assignments = _agent_parent(client, world, monkeypatch)
        resp = await client.post("/api/reposync/workspaces/proj/agent-preview", headers=AUTH, json={
            "kind": "push", "branch": "work", "remote": "origin",
        })
        assert resp.status == 200 and not assignments
        preview = await resp.json()
        resp = await client.post("/api/reposync/workspaces/proj/branch-push", headers=AUTH, json={
            "branch": "work", "remote": "origin", "agent_mode": "agent",
            "agent_parent": parent.sdef.name,
        })
        doc = await resp.json()
        assert resp.status == 202, doc
        task = assignments[0][0].sdef.task
        assert '"source": "work"' in task and '"branch": "pc-a/work"' in task
        assert task == preview["prompt"] and "operation_error" not in doc

    _with_app(body)


def test_sync_agent_preview_refuses_stale_or_invalid_request(fake):
    async def body(client):
        plan = await _status_plan(client)
        resp = await client.post("/api/reposync/workspaces/proj/agent-preview", headers=AUTH,
                                 json={**_shown(plan), "kind": "sync", "local": "0" * 40})
        assert resp.status == 409 and (await resp.json())["stale"]
        resp = await client.post("/api/reposync/workspaces/proj/agent-preview", headers=AUTH,
                                 json={"kind": "unknown"})
        assert resp.status == 400
        resp = await client.post("/api/reposync/workspaces/proj/agent-preview", json={"kind": "sync"})
        assert resp.status == 401
        resp = await client.post("/api/reposync/workspaces/proj/agent-preview", headers=AUTH,
                                 json={**_shown(plan), "kind": "sync", "agent_mode": "on_failure"})
        assert resp.status == 400
        assert "was removed" in (await resp.json())["error"]

    _with_app(body)
    assert fake["git"].ran("execute") == []


@pytest.mark.parametrize("failure", ["policy", "onboarding"])
def test_sync_agent_spawn_denial_reports_the_creation_error(world, monkeypatch, failure):
    from claude_launcher import spawn
    from claude_launcher.daemon import api

    _commit(world["a"], "mine.txt")
    monkeypatch.setattr(api, "_ws_execute", lambda *a: pytest.fail("agent mode must not execute"))

    async def denied(*args, **kwargs):
        raise spawn.SpawnDenied("spawn disabled")

    async def body(client):
        parent, assignments = _agent_parent(client, world, monkeypatch)
        if failure == "policy":
            monkeypatch.setattr(client.app["manager"], "stage_child_async", denied)
        else:
            async def no_launch(*args, **kwargs):
                raise OSError("spawn disabled at launch")
            monkeypatch.setattr(api, "_onboard_and_launch", no_launch)
        plan = await _status_plan(client)
        resp = await client.post("/api/reposync/workspaces/proj/sync", headers=AUTH,
                                 json=_shown(plan, agent_mode="agent", agent_parent=parent.sdef.name))
        doc = await resp.json()
        assert resp.status == 409 and not assignments
        assert "spawn disabled" in doc["agent_error"]
        assert doc["error"].startswith("Could not start sync agent")
        assert [s.sdef.name for s in client.app["manager"].list()] == [parent.sdef.name]

    _with_app(body)


def test_sync_agent_invalid_options_do_not_execute(world, monkeypatch):
    from claude_launcher.daemon import api

    monkeypatch.setattr(api, "_ws_plan", lambda *_: pytest.fail("invalid options must not execute"))

    async def body(client):
        for options in ({"agent_mode": "invalid"}, {"agent_mode": "agent"},
                        {"agent_mode": "agent", "agent_parent": "absent"}):
            resp = await client.post("/api/reposync/workspaces/proj/sync", headers=AUTH, json=options)
            assert resp.status == 400

    _with_app(body)


@pytest.mark.parametrize("path", ["sync", "branch-push"])
def test_the_removed_on_failure_mode_gets_a_400_naming_the_remaining_modes(world, monkeypatch, path):
    """An old tab may still send B's agent_mode (claunch-w1aml): it is refused
    before anything runs, and the answer names what to send instead."""
    from claude_launcher.daemon import api

    monkeypatch.setattr(api, "_ws_plan", lambda *_: pytest.fail("a refused mode must not plan"))
    monkeypatch.setattr(api, "_ws_execute", lambda *_: pytest.fail("a refused mode must not execute"))

    async def body(client):
        parent, assignments = _agent_parent(client, world, monkeypatch)
        resp = await client.post(f"/api/reposync/workspaces/proj/{path}", headers=AUTH, json={
            "agent_mode": "on_failure", "agent_parent": parent.sdef.name,
            "branch": "master", "remote": "origin"})
        assert resp.status == 400
        error = (await resp.json())["error"]
        assert "on_failure" in error and "was removed" in error
        assert "agent_mode agent" in error and "commands" in error
        assert not assignments

    _with_app(body)


def test_a_push_without_an_approval_files_a_card_and_pushes_nothing(fake):
    """s469's decline of d641c8fe: a direct POST with the daemon token -- what
    any session could send -- must not push. It files the approval card."""
    git, a, b, remote = fake["git"], fake["a"], fake["b"], fake["remote"]
    b.commit()
    b.push()
    a.commit()
    before = remote.heads["master"]

    async def body(client):
        plan = await _status_plan(client)
        assert plan["action"] == "rebase"
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=_shown(plan),
                                 headers=AUTH)
        assert resp.status == 202, await resp.text()
        doc = await resp.json()
        assert doc["status"] == "waiting_approval" and doc["request"]
        assert remote.heads["master"] == before
        assert a.heads["master"] == plan["local"], "nothing moved locally either"
        # the card is on the gate, bound to the tips that were shown
        listed = await (await client.get("/api/reposync/requests", headers=AUTH)).json()
        [card] = listed["requests"]
        assert card["id"] == doc["request"] and card["status"] == "pending"
        assert (card["plan"]["local"], card["plan"]["upstream"]) == (plan["local"], plan["upstream"])
        # asking again with the pending id still pushes nothing
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json=_shown(plan, request=doc["request"]), headers=AUTH)
        assert resp.status == 202
        assert remote.heads["master"] == before

    _with_app(body)
    # the status planned the default branch; each sync re-planned the branch
    # it was shown, fetching first; none of them ran anything
    assert [c[1:] for c in git.ran("plan")] == [
        (a.path, "origin", None, True)] + [(a.path, "origin", "master", True)] * 2
    assert git.ran("fetch") == [("fetch", a.path, "origin")] * 3
    assert git.ran("execute") == []


def test_sync_runs_once_a_person_approved_the_card(world):
    a, b = world["a"], world["b"]
    _commit(b, "theirs.txt")
    _git(b, "push", "-q", "origin", "master")
    mine = _commit(a, "mine.txt")

    async def body(client):
        plan = await _status_plan(client)
        assert plan["action"] == "rebase" and plan["local"] == mine
        rid = (await (await client.post("/api/reposync/workspaces/proj/sync",
                                        json=_shown(plan), headers=AUTH)).json())["request"]
        resp = await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        assert resp.status == 200
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json=_shown(plan, request=rid), headers=AUTH)
        assert resp.status == 200, await resp.text()
        done = await resp.json()
        assert done["pushed"] is True
        assert _git(world["remote"], "rev-parse", "master") == done["new"]
        assert _git(a, "config", "--get", "claunch.reposync.remote") == "origin"

    _with_app(body)


@pytest.mark.parametrize("answer", ["reject", "expire"])
def test_a_refused_or_expired_card_pushes_nothing(fake, answer):
    git, a, remote = fake["git"], fake["a"], fake["remote"]
    a.commit()
    before = remote.heads["master"]

    async def body(client):
        plan = await _status_plan(client)
        assert plan["action"] == "push"
        rid = (await (await client.post("/api/reposync/workspaces/proj/sync",
                                        json=_shown(plan), headers=AUTH)).json())["request"]
        if answer == "reject":
            await client.post(f"/api/reposync/requests/{rid}/reject", headers=AUTH)
        else:
            client.app["reposync_gate"]._requests[rid]["deadline"] = "2000-01-01T00:00:00+00:00"
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json=_shown(plan, request=rid), headers=AUTH)
        assert resp.status == 409
        doc = await resp.json()
        assert doc["status"] == ("rejected" if answer == "reject" else "expired")
        assert remote.heads["master"] == before

    _with_app(body)
    assert git.ran("execute") == []


def test_an_approval_does_not_cover_a_plan_that_moved_after_it(fake):
    git, a, b, remote = fake["git"], fake["a"], fake["b"], fake["remote"]
    a.commit()

    async def body(client):
        plan = await _status_plan(client)
        rid = (await (await client.post("/api/reposync/workspaces/proj/sync",
                                        json=_shown(plan), headers=AUTH)).json())["request"]
        await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        # the remote moves after the approval; the caller re-reads the plan
        # and sends its new tips with the old id
        b.commit()
        b.push()
        moved = await _status_plan(client)
        assert moved["upstream"] == b.heads["master"] != plan["upstream"]
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json=_shown(moved, request=rid), headers=AUTH)
        assert resp.status == 409
        assert (await resp.json())["status"] == "stale_approval"
        assert remote.heads["master"] == b.heads["master"]

    _with_app(body)
    assert git.ran("execute") == []


def test_a_fast_forward_pushes_nothing_and_needs_no_card(fake):
    git, a, b = fake["git"], fake["a"], fake["b"]
    base = a.heads["master"]
    tip = b.commit()
    b.push()

    async def body(client):
        plan = await _status_plan(client)
        assert plan["action"] == "ff"
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=_shown(plan),
                                 headers=AUTH)
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["pushed"] is False
        assert a.heads["master"] == tip
        listed = await (await client.get("/api/reposync/requests", headers=AUTH)).json()
        assert listed["requests"] == []

    _with_app(body)
    # the plan that ran is the one shown, and the remote it ran through is
    # what the next CLI/MCP call finds
    [ran] = git.ran("execute")
    assert ran[1:] == (a.path, "origin", "master", "ff", base, tip)
    assert a.config["claunch.reposync.remote"] == "origin"


def test_auto_mode_lifts_the_card(fake, monkeypatch):
    from claude_launcher import reposync_flow
    monkeypatch.setattr(reposync_flow, "approval_mode", lambda: reposync_flow.AUTO)
    git, a, remote = fake["git"], fake["a"], fake["remote"]
    mine = a.commit()

    async def body(client):
        plan = await _status_plan(client)
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=_shown(plan),
                                 headers=AUTH)
        assert resp.status == 200, await resp.text()
        assert remote.heads["master"] == mine

    _with_app(body)
    assert [c[4] for c in git.ran("execute")] == ["push"]


def test_sync_refuses_a_plan_that_moved_since_it_was_shown(fake):
    git, a, b, remote = fake["git"], fake["a"], fake["b"], fake["remote"]
    a.commit()

    async def body(client):
        plan = await _status_plan(client)
        assert plan["action"] == "push"
        # someone else pushes before the button is pressed
        b.commit()
        b.push()
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=_shown(plan),
                                 headers=AUTH)
        assert resp.status == 409
        doc = await resp.json()
        assert doc["stale"] is True and doc["plan"]["action"] == "rebase"
        assert remote.heads["master"] == b.heads["master"]
        listed = await (await client.get("/api/reposync/requests", headers=AUTH)).json()
        assert listed["requests"] == [], "a stale plan files no card"

    _with_app(body)
    assert git.ran("execute") == []


def test_branch_push_waits_for_the_card_then_pull_on_the_other_machine(world):
    a, b = world["a"], world["b"]
    _git(a, "switch", "-q", "-c", "s1-work")
    tip = _commit(a, "work.txt")
    workspaces.add(str(b), "proj-b")

    def published():
        return _git(world["remote"], "for-each-ref", "--format=%(objectname)",
                    "refs/heads/pc-a/s1-work")

    async def push(client):
        resp = await client.post("/api/reposync/workspaces/proj/branch-push",
                                 json={"branch": "s1-work"}, headers=AUTH)
        assert resp.status == 202, await resp.text()
        rid = (await resp.json())["request"]
        assert published() == "", "no approval, no branch on the remote"
        await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        # an approval of a plain push does not cover a force-with-lease
        resp = await client.post("/api/reposync/workspaces/proj/branch-push",
                                 json={"branch": "s1-work", "force_with_lease": True,
                                       "request": rid}, headers=AUTH)
        assert resp.status == 409 and (await resp.json())["status"] == "stale_approval"
        assert published() == ""
        resp = await client.post("/api/reposync/workspaces/proj/branch-push",
                                 json={"branch": "s1-work", "request": rid}, headers=AUTH)
        assert resp.status == 200, await resp.text()
        doc = await resp.json()
        assert (doc["ref"], doc["sha"]) == ("pc-a/s1-work", tip)
        assert published() == tip

    async def pull(client):
        resp = await client.post("/api/reposync/workspaces/proj-b/branch-pull",
                                 json={"machine": "pc-a", "branch": "s1-work"}, headers=AUTH)
        assert resp.status == 200, await resp.text()
        doc = await resp.json()
        assert (doc["branch"], doc["sha"]) == ("pc-a/s1-work", tip)
        resp = await client.post("/api/reposync/workspaces/proj-b/branch-pull",
                                 json={"machine": "pc-a"}, headers=AUTH)
        assert resp.status == 400

    _with_app(push, me="pc-a")
    _with_app(pull, me="pc-b")


def test_routes_need_the_token(world):
    async def body(client):
        resp = await client.get("/api/reposync/workspaces/proj/status")
        assert resp.status == 401
        resp = await client.post("/api/reposync/workspaces/proj/sync", json={})
        assert resp.status == 401

    _with_app(body)


# --- Row badges (claunch-gax44) -------------------------------------------


def test_summary_reads_branch_ahead_behind_and_changed_files(world, tmp_path):
    a, b = world["a"], world["b"]
    _commit(b, "theirs.txt")
    _git(b, "push", "-q", "origin", "master")
    _git(a, "fetch", "-q", "origin")          # the summary itself never fetches
    _commit(a, "mine1.txt")
    _commit(a, "mine2.txt")
    (a / "base.txt").write_text("edited", encoding="utf-8")
    (a / "untracked.txt").write_text("new", encoding="utf-8")
    plain = tmp_path / "plain"
    plain.mkdir()
    workspaces.add(str(plain), "plain")
    gone = tmp_path / "gone"
    gone.mkdir()
    workspaces.add(str(gone), "gone")
    gone.rmdir()                              # a removable drive that is unplugged

    async def body(client):
        resp = await client.get("/api/reposync/workspaces/summary", headers=AUTH)
        assert resp.status == 200
        docs = (await resp.json())["workspaces"]
        proj = docs["proj"]
        assert proj["branch"] == "master" and proj["detached"] is False
        assert proj["upstream"] == "origin/master"
        assert (proj["ahead"], proj["behind"]) == (2, 1)
        assert proj["changed"] == 1               # untracked.txt is not counted
        assert "not a git repository" in docs["plain"]["error"]
        assert "gone" not in docs                 # a missing workspace is left out

    _with_app(body)


def test_summary_without_upstream_and_detached(world):
    a = world["a"]
    _git(a, "switch", "-q", "-c", "local-only")
    from claude_launcher import reposync_flow

    doc = reposync_flow.git_summary(str(a))
    assert doc["branch"] == "local-only" and doc["upstream"] is None
    assert doc["ahead"] is None and doc["behind"] is None and doc["changed"] == 0

    _git(a, "switch", "-q", "--detach", "HEAD")
    doc = reposync_flow.git_summary(str(a))
    assert doc["detached"] is True and doc["branch"] is None


def test_summary_needs_the_token(world):
    async def body(client):
        resp = await client.get("/api/reposync/workspaces/summary")
        assert resp.status == 401

    _with_app(body)


# --- Shared branches (claunch-tamel) --------------------------------------


def test_status_lists_branches_other_machines_published(world):
    a, b = world["a"], world["b"]
    base = _git(a, "rev-parse", "HEAD")
    _git(b, "switch", "-q", "-c", "s2-y")
    theirs = _commit(b, "theirs.txt")
    for ref in ("pc-b/s2-y", "pc-b/old", "pc-b/div", "Feature/z"):
        _git(b, "push", "-q", "origin", f"{theirs}:refs/heads/{ref}")
    _git(b, "push", "-q", "origin", f"{base}:refs/heads/pc-b/same")
    _git(b, "push", "-q", "origin", f"{theirs}:refs/heads/pc-a/mine")   # this machine's own
    _git(a, "branch", "pc-b/same", base)
    _git(a, "branch", "pc-b/old", base)
    _git(a, "switch", "-q", "-c", "pc-b/div")
    _commit(a, "mine.txt")
    _git(a, "switch", "-q", "master")
    _git(a, "remote", "add", "gh", "https://git.example/Org/Proj.git")
    peers = {"pc-b": [{"workspace": "proj", "remotes": [{"name": "up", "key": "git.example/org/proj"}]}]}

    async def body(client):
        resp = await client.get("/api/reposync/workspaces/proj/status?remote=origin", headers=AUTH)
        assert resp.status == 200, await resp.text()
        shared = {r["ref"]: r for r in (await resp.json())["shared"]}
        assert set(shared) == {"pc-b/s2-y", "pc-b/old", "pc-b/div", "pc-b/same", "Feature/z"}
        assert {k: r["state"] for k, r in shared.items()} == {
            "pc-b/s2-y": "new", "pc-b/old": "behind", "pc-b/div": "diverged",
            "pc-b/same": "same", "Feature/z": "new"}
        row = shared["pc-b/s2-y"]
        assert (row["machine"], row["branch"], row["sha"]) == ("pc-b", "s2-y", theirs)
        assert row["subject"] == "add theirs.txt" and row["local"] is None
        assert row["peer"] is True and shared["Feature/z"]["peer"] is False

        # the row's Pull is the existing branch pull, fast-forward only
        resp = await client.post("/api/reposync/workspaces/proj/branch-pull",
                                 json={"machine": "pc-b", "branch": "old", "remote": "origin"},
                                 headers=AUTH)
        assert resp.status == 200, await resp.text()
        resp = await client.get("/api/reposync/workspaces/proj/status?remote=origin&fetch=0",
                                headers=AUTH)
        shared = {r["ref"]: r for r in (await resp.json())["shared"]}
        assert shared["pc-b/old"]["state"] == "same"

    _with_app(body, peers=peers, me="pc-a")


# --- Branches waiting to land (claunch-6p7ri) -----------------------------


def test_status_lists_local_branches_the_remote_master_does_not_hold(world):
    a = world["a"]
    _git(a, "switch", "-q", "-c", "s1-landed")
    _commit(a, "landed.txt")
    _git(a, "push", "-q", "origin", "s1-landed:master")       # landed on the shared master
    _git(a, "switch", "-q", "-c", "s1-open", "master")
    (a / "open.txt").write_text("open", encoding="utf-8")
    _git(a, "add", "open.txt")
    _git(a, "commit", "-q", "-m", "open work\n\nClaunch-Session: s42\nClaunch-Worktree: wt-x")
    _commit(a, "open2.txt")
    _git(a, "commit", "-q", "--allow-empty", "-m", "tip\n\nClaunch-Session: s43")
    _git(a, "switch", "-q", "-c", "plain", "master")
    plain = _commit(a, "plain.txt")
    _git(a, "switch", "-q", "master")

    async def body(client):
        resp = await client.get("/api/reposync/workspaces/proj/status", headers=AUTH)
        assert resp.status == 200, await resp.text()
        doc = await resp.json()
        rows = {r["branch"]: r for r in doc["unmerged"]}
        # s1-landed is on the remote's master though the local master is behind
        assert set(rows) == {"s1-open", "plain"}
        assert (rows["s1-open"]["ahead"], rows["s1-open"]["session"]) == (3, "s43")
        assert (rows["plain"]["ahead"], rows["plain"]["session"]) == (1, None)
        assert rows["plain"]["sha"] == plain and rows["plain"]["subject"] == "add plain.txt"
        assert rows["plain"]["date"]

    _with_app(body)


# --- Peer comparison table (claunch-gjjdp) --------------------------------


def test_status_measures_each_peer_master_against_ours(fake):
    git, a, b = fake["git"], fake["a"], fake["b"]
    ours = a.heads["master"]
    theirs = b.commit()
    b.push()                                       # reaches this clone with the status fetch
    a.add_remote("gh", git.unreachable("https://git.example/Org/Proj.git"), fetch=False)
    shared = [{"name": "up", "key": "git.example/org/proj"}]

    def peer(sha):
        return [{"workspace": "proj", "remotes": shared,
                 "branches": {"master": {"sha": sha, "tracking": []}}}]

    peers = {
        "pc-same": peer(ours),
        "pc-ahead": peer(theirs),
        "pc-far": peer("f" * 40),                  # never reached the shared remote
        "pc-legacy": [{"workspace": "proj", "remotes": shared, "branches": {"master": ours}}],
        "pc-old": RuntimeError("404"),
    }

    async def body(client):
        resp = await client.get("/api/reposync/workspaces/proj/status?remote=origin", headers=AUTH)
        assert resp.status == 200, await resp.text()
        doc = await resp.json()
        got = {r["machine"]: r["distance"] for r in doc["peers"]}
        assert got["pc-same"] == {"state": "same", "theirs_only": 0, "ours_only": 0}
        assert got["pc-ahead"] == {"state": "ahead", "theirs_only": 1, "ours_only": 0}
        assert got["pc-far"]["state"] == "unknown"
        assert got["pc-legacy"]["state"] == "same"
        assert doc["unreadable"] == ["pc-old"]

    _with_app(body, peers=peers)
    # a tip this clone lacks is looked up and not counted; a known one is counted
    looked = [c[4] for c in git.ran("ok") if c[2] == "cat-file"]
    assert f"{'f' * 40}^{{commit}}" in looked
    counted = [c[5] for c in git.ran("git") if c[2:4] == ("rev-list", "--left-right")]
    assert counted == [f"{theirs}...{ours}"]


def test_peer_distance_behind_and_diverged(world):
    from claude_launcher import reposync_flow

    a = world["a"]
    base = _git(a, "rev-parse", "HEAD")
    mine = _commit(a, "mine.txt")
    _git(a, "switch", "-q", "-c", "side", base)
    side = _commit(a, "side.txt")
    assert reposync_flow.peer_distance(str(a), mine, base) == {
        "state": "behind", "theirs_only": 0, "ours_only": 1}
    assert reposync_flow.peer_distance(str(a), mine, side) == {
        "state": "diverged", "theirs_only": 1, "ours_only": 1}
    assert reposync_flow.peer_distance(str(a), mine, None)["state"] == "unknown"


# --- The same facts from the CLI and the MCP status (claunch-1cvq4) -------


def _status_world(fake, monkeypatch):
    """pc-b pushed a master commit and published pc-b/s2-y; this clone has an
    unlanded, stamped branch. The relay is stood in for at the flow's seams."""
    from claude_launcher import reposync_flow

    git, a, b = fake["git"], fake["a"], fake["b"]
    theirs = b.commit()
    b.push()
    pub = b.commit("s2-y")
    b.push("s2-y", ref="pc-b/s2-y")
    a.commit("s1-open", "open work", session="s42")
    a.add_remote("gh", git.unreachable("https://git.example/Org/Proj.git"), fetch=False)
    shared = [{"name": "up", "key": "git.example/org/proj"}]
    peers = {"pc-b": [{"workspace": "proj", "remotes": shared,
                       "branches": {"master": {"sha": theirs, "tracking": []}}}]}
    monkeypatch.setattr(reposync_flow, "client", lambda: object())
    monkeypatch.setattr(reposync_flow, "relay_identity", lambda c: ("pc-a", ["pc-b"]))
    monkeypatch.setattr(reposync_flow, "peer_repos", lambda c, machine: peers[machine])
    return theirs, pub


def _status_args(**kw):
    import argparse
    base = dict(workspace="proj", remote="origin", branch=None, peer=None,
                no_fetch=False, json=False)
    return argparse.Namespace(**{**base, **kw})


def test_cli_status_reports_peer_distance_shared_and_unmerged(fake, monkeypatch, capsys):
    import json
    from claude_launcher import cli_reposync

    theirs, pub = _status_world(fake, monkeypatch)
    assert cli_reposync._cmd_status(_status_args(json=True)) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["fetched"] is True and doc["plan"]["action"] == "ff"
    [peer] = doc["peers"]
    assert peer["distance"] == {"state": "ahead", "theirs_only": 1, "ours_only": 0}
    [row] = doc["shared"]
    assert (row["ref"], row["sha"], row["state"], row["peer"]) == ("pc-b/s2-y", pub, "new", True)
    [open_] = doc["unmerged"]
    assert (open_["branch"], open_["ahead"], open_["session"]) == ("s1-open", 1, "s42")

    assert cli_reposync._cmd_status(_status_args()) == 0
    text = capsys.readouterr().out
    assert "peer pc-b master: ahead (+1 theirs, +0 ours)" in text
    assert "shared branches on origin (1):" in text
    assert "pc-b/s2-y" in text and pub[:8] in text
    assert "local branches origin/master does not hold (1):" in text
    assert "s1-open" in text and "[s42]" in text
    git = fake["git"]
    assert [c[1:] for c in git.ran("plan")] == [(fake["a"].path, "origin", None, True)] * 2


def test_cli_status_without_fetch_plans_on_the_refs_as_they_are(fake, monkeypatch, capsys):
    import json
    from claude_launcher import cli_reposync

    _status_world(fake, monkeypatch)
    assert cli_reposync._cmd_status(_status_args(no_fetch=True, json=True)) == 0
    doc = json.loads(capsys.readouterr().out)
    # nothing fetched: the push and the published branch are not here yet
    assert doc["fetched"] is False and doc["plan"]["action"] == "up-to-date"
    assert doc["peers"][0]["distance"]["state"] == "unknown"
    assert doc["shared"] == []
    assert [r["branch"] for r in doc["unmerged"]] == ["s1-open"]
    assert cli_reposync._cmd_status(_status_args(no_fetch=True)) == 0
    assert "(as of the last fetch)" in capsys.readouterr().out
    git = fake["git"]
    assert git.ran("fetch") == [], "--no-fetch fetches nothing"
    assert {c[4] for c in git.ran("plan")} == {False}


def test_mcp_status_carries_the_same_facts_without_fetching(fake, monkeypatch):
    from claude_launcher import reposync_mcp

    theirs, pub = _status_world(fake, monkeypatch)
    fake["a"].fetch()                                # status itself does not fetch
    doc = reposync_mcp.call_tool("repo_sync", {"action": "status", "workspace": "proj",
                                               "remote": "origin"})
    assert doc["fetched"] is False and doc["plan"]["action"] == "ff"
    assert doc["peers"][0]["distance"]["state"] == "ahead"
    assert [r["ref"] for r in doc["shared"]] == ["pc-b/s2-y"]
    assert [(r["branch"], r["session"]) for r in doc["unmerged"]] == [("s1-open", "s42")]
    assert fake["git"].ran("fetch") == []


# --- Worktrees per workspace (claunch-kjjta) ------------------------------


def test_summary_lists_the_linked_worktrees_but_not_the_workspace(world, tmp_path):
    import os

    a = world["a"]
    on_branch = tmp_path / "wt-feature"
    detached = tmp_path / "wt-detached"
    _git(a, "worktree", "add", "-q", "-b", "s7-feature", str(on_branch))
    _git(a, "worktree", "add", "-q", "--detach", str(detached), "HEAD")
    workspaces.add(str(on_branch), "proj-wt")    # a workspace that is itself a worktree

    def norm(p):
        return os.path.normcase(os.path.normpath(str(p)))

    async def body(client):
        resp = await client.get("/api/reposync/workspaces/summary", headers=AUTH)
        assert resp.status == 200
        docs = (await resp.json())["workspaces"]
        rows = {norm(r["path"]): r for r in docs["proj"]["worktrees"]}
        assert set(rows) == {norm(on_branch), norm(detached)}
        assert rows[norm(on_branch)]["branch"] == "s7-feature"
        assert rows[norm(on_branch)]["detached"] is False
        assert rows[norm(detached)]["detached"] is True and rows[norm(detached)]["branch"] is None
        assert rows[norm(detached)]["head"] == _git(a, "rev-parse", "HEAD")
        assert not any(r["main"] for r in rows.values())
        # registered at a linked worktree: the others, never itself -- and the
        # others include the main checkout, marked as such (claunch-k9ddh)
        own = {norm(r["path"]): r for r in docs["proj-wt"]["worktrees"]}
        assert set(own) == {norm(a), norm(detached)}
        assert own[norm(a)]["main"] is True and own[norm(a)]["branch"] == "master"
        assert own[norm(detached)]["main"] is False

    _with_app(body)


# --------------------------------------------------------------------------- #
# history (claunch-iaihd)
# --------------------------------------------------------------------------- #
async def _history(client, name="proj"):
    doc = await (await client.get(f"/api/reposync/workspaces/{name}/status?peers=0",
                                  headers=AUTH)).json()
    return doc["history"]


def test_history_records_what_ran_and_under_whose_approval(fake):
    """The approval card is in memory and says nothing about whether the
    push ran; the history keeps one line per operation that did, with the
    card a person answered. A refused card ran nothing and adds nothing."""
    git, a, b = fake["git"], fake["a"], fake["b"]
    mine = a.commit()

    async def body(client):
        assert await _history(client) == []
        plan = await _status_plan(client)
        rid = (await (await client.post("/api/reposync/workspaces/proj/sync",
                                        json=_shown(plan), headers=AUTH)).json())["request"]
        await client.post(f"/api/reposync/requests/{rid}/reject", headers=AUTH)
        await client.post("/api/reposync/workspaces/proj/sync",
                          json=_shown(plan, request=rid), headers=AUTH)
        assert await _history(client) == [], "a refused card ran nothing"
        assert git.ran("execute") == []

        rid = (await (await client.post("/api/reposync/workspaces/proj/sync",
                                        json=_shown(plan), headers=AUTH)).json())["request"]
        await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        resp = await client.post("/api/reposync/workspaces/proj/sync",
                                 json=_shown(plan, request=rid), headers=AUTH)
        assert resp.status == 200, await resp.text()
        [row] = await _history(client)
        assert row["kind"] == "master" and row["workspace"] == "proj" and row["ok"] is True
        assert (row["action"], row["pushed"], row["before"], row["after"]) == (
            "push", True, mine, mine)
        assert row["by"] == "web" and row["remote"] == "origin" and row["branch"] == "master"
        assert row["approval"]["mode"] == "card" and row["approval"]["request"] == rid
        assert row["approval"]["decided_by"] == "web" and row["approval"]["decided_at"]
        assert row["at"]

        # a fast-forward needs no card and says so
        b.pull()
        tip = b.commit()
        b.push()
        plan = await _status_plan(client)
        await client.post("/api/reposync/workspaces/proj/sync", json=_shown(plan), headers=AUTH)
        newest, older = await _history(client)
        assert (newest["action"], newest["pushed"], newest["after"]) == ("ff", False, tip)
        assert newest["approval"] == {"mode": "none"}
        assert older["approval"]["request"] == rid

    _with_app(body)
    assert [c[4] for c in git.ran("execute")] == ["push", "ff"]


def test_history_records_a_branch_push_and_the_pull_on_the_other_side(fake):
    git, a, b = fake["git"], fake["a"], fake["b"]
    tip = a.commit("s1-work")
    workspaces.add(b.path, "proj-b")

    async def push(client):
        rid = (await (await client.post("/api/reposync/workspaces/proj/branch-push",
                                        json={"branch": "s1-work"}, headers=AUTH)).json())["request"]
        assert git.ran("publish") == [], "no approval, no push"
        await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        resp = await client.post("/api/reposync/workspaces/proj/branch-push",
                                 json={"branch": "s1-work", "request": rid}, headers=AUTH)
        assert resp.status == 200, await resp.text()
        [row] = await _history(client)
        assert (row["kind"], row["branch"], row["ref"], row["after"]) == (
            "publish", "s1-work", "pc-a/s1-work", tip)
        assert row["pushed"] is True and row["force"] is False
        assert row["approval"]["request"] == rid
        assert git.ran("publish") == [("publish", a.path, "origin", "s1-work", "pc-a", False)]

    async def pull(client):
        resp = await client.post("/api/reposync/workspaces/proj-b/branch-pull",
                                 json={"machine": "pc-a", "branch": "s1-work"}, headers=AUTH)
        assert resp.status == 200, await resp.text()
        [row] = await _history(client, "proj-b")
        assert (row["kind"], row["ref"], row["after"], row["pushed"]) == (
            "pull", "pc-a/s1-work", tip, False)
        assert row["approval"] == {"mode": "none"}
        # a failed pull is a line too, with git's refusal
        resp = await client.post("/api/reposync/workspaces/proj-b/branch-pull",
                                 json={"machine": "pc-a", "branch": "nope"}, headers=AUTH)
        assert resp.status == 409
        failed, _ = await _history(client, "proj-b")
        assert failed["ok"] is False and failed["error"]
        # each repository has its own history: proj-b's lines are not proj's
        assert all(r["workspace"] == "proj" for r in await _history(client, "proj"))

    _with_app(push, me="pc-a")
    _with_app(pull, me="pc-b")
    assert git.ran("receive") == [("receive", b.path, "origin", "pc-a", "s1-work"),
                                  ("receive", b.path, "origin", "pc-a", "nope")]


def test_history_from_the_cli_names_the_session_and_its_card(world, monkeypatch):
    """The CLI and the MCP tool run on this machine and write the same file;
    a session's push carries the card it waited on."""
    from claude_launcher import cli_reposync, reposync_flow

    a = world["a"]
    mine = _commit(a, "mine.txt")
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    monkeypatch.setattr(reposync_flow, "client", lambda: None)
    monkeypatch.setattr(reposync_flow, "file_request",
                        lambda c, card: {"id": "r1", "deadline": "later"})
    monkeypatch.setattr(reposync_flow, "wait_request", lambda c, rid: {
        "id": rid, "status": "approved", "decided_by": "web",
        "decided_at": "2026-10-08T10:00:00+00:00"})
    import argparse
    args = argparse.Namespace(workspace="proj", remote="origin", branch=None, peer=None,
                              dry_run=False, yes=False, json=True)
    assert cli_reposync._cmd_master(args) == 0
    [row] = reposync_flow.read_history(str(a))
    assert (row["by"], row["pushed"], row["after"]) == ("s9", True, mine)
    assert row["approval"] == {"mode": "card", "request": "r1", "decided_by": "web",
                               "decided_at": "2026-10-08T10:00:00+00:00"}


def test_history_is_shared_by_the_worktrees_and_trimmed(world, tmp_path, monkeypatch):
    from claude_launcher import reposync_flow

    a = world["a"]
    wt = tmp_path / "wt-x"
    _git(a, "worktree", "add", "-q", "-b", "s2-x", str(wt))
    entry = reposync_flow.history_entry(str(a), kind="pull", workspace="proj", remote="origin",
                                        branch="x", by="terminal", approval={"mode": "none"})
    reposync_flow.record_history({**entry, "ok": True})
    assert len(reposync_flow.read_history(str(wt))) == 1, "one repository, any of its worktrees"
    assert reposync_flow.read_history(str(world["b"])) == []
    # past the size bound the file keeps its newest lines
    # (a one-byte bound trims on every write, whatever the line length)
    monkeypatch.setattr(reposync_flow, "HISTORY_TRIM_BYTES", 1)
    monkeypatch.setattr(reposync_flow, "HISTORY_KEEP", 3)
    for n in range(10):
        reposync_flow.record_history({**entry, "ok": True, "n": n})
    rows = reposync_flow.read_history(str(a))
    assert [r.get("n") for r in rows] == [9, 8, 7]


_HISTORY_WRITER = r"""
import sys
from claude_launcher import reposync_flow
path, tag, count = sys.argv[1], sys.argv[2], int(sys.argv[3])
reposync_flow.history_path = lambda: path
# a one-byte bound trims on every write; KEEP holds every line both writers add
reposync_flow.HISTORY_TRIM_BYTES = 1
reposync_flow.HISTORY_KEEP = 100000
for n in range(count):
    reposync_flow.record_history({"kind": "pull", "repo_id": "r", "w": tag, "n": n})
"""


def test_history_keeps_every_line_two_processes_append_while_trimming(tmp_path):
    """claunch-iaihd.1: the daemon, the CLI and the MCP tool are separate
    processes on one history file, and a trim rewrites the file -- a line
    another process appended between the trim's read and its write was lost.
    Two processes that trim on every write must leave every line behind."""
    import json
    import sys

    path = str(tmp_path / "reposync-history.jsonl")
    count = 150
    procs = [subprocess.Popen([sys.executable, "-c", _HISTORY_WRITER, path, tag, str(count)])
             for tag in ("a", "b")]
    for proc in procs:
        assert proc.wait(timeout=120) == 0
    with open(path, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh.read().splitlines()]
    for tag in ("a", "b"):
        assert [r["n"] for r in rows if r["w"] == tag] == list(range(count)), tag


def test_history_gives_up_the_line_when_the_lock_is_held(tmp_path, monkeypatch):
    """A writer that cannot get the lock loses its line; the operation the line
    describes does not fail and does not hang."""
    from claude_launcher import reposync_flow

    path = str(tmp_path / "reposync-history.jsonl")
    monkeypatch.setattr(reposync_flow, "history_path", lambda: path)
    monkeypatch.setattr(reposync_flow, "HISTORY_LOCK_TIMEOUT", 0.1)
    with reposync_flow._history_lock(path):
        started = time.monotonic()
        # another handle on the lock file: the same process still waits (Windows
        # byte-range locks and flock are both per open file, not per process)
        reposync_flow.record_history({"kind": "pull", "repo_id": "r"})
        assert time.monotonic() - started < 5
    assert not (tmp_path / "reposync-history.jsonl").exists()
    reposync_flow.record_history({"kind": "pull", "repo_id": "r"})
    assert (tmp_path / "reposync-history.jsonl").read_text(encoding="utf-8").count("\n") == 1


def test_history_entry_is_built_off_the_event_loop(fake, monkeypatch):
    """claunch-iaihd.2: history_entry runs git (repo_identity); the Sync
    panel's handlers build it inside the thread they hand to to_thread, so
    no git call blocks the daemon's event loop."""
    import threading

    from claude_launcher import reposync_flow

    a, b = fake["a"], fake["b"]
    real = reposync_flow.history_entry
    threads = []

    def spy(*args, **kw):
        threads.append(threading.get_ident())
        return real(*args, **kw)

    monkeypatch.setattr(reposync_flow, "history_entry", spy)
    b.pull()
    b.commit()
    b.push()
    a.heads["s1-work"] = a.heads["master"]
    workspaces.add(b.path, "proj-b")
    loop_threads = []

    async def body(client):
        loop_threads.append(threading.get_ident())
        # a fast-forward: no card
        plan = await _status_plan(client)
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=_shown(plan),
                                 headers=AUTH)
        assert resp.status == 200, await resp.text()
        rid = (await (await client.post("/api/reposync/workspaces/proj/branch-push",
                                        json={"branch": "s1-work"}, headers=AUTH)).json())["request"]
        await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        resp = await client.post("/api/reposync/workspaces/proj/branch-push",
                                 json={"branch": "s1-work", "request": rid}, headers=AUTH)
        assert resp.status == 200, await resp.text()
        resp = await client.post("/api/reposync/workspaces/proj-b/branch-pull",
                                 json={"machine": "pc-a", "branch": "s1-work"}, headers=AUTH)
        assert resp.status == 200, await resp.text()
        assert [r["kind"] for r in await _history(client)] == ["publish", "master"]

    _with_app(body)
    assert len(threads) == 3, threads
    assert loop_threads[0] not in threads


# --------------------------------------------------------------------------- #
# disk usage (claunch-2oait)
# --------------------------------------------------------------------------- #
def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def test_usage_counts_each_checkout_once(world, tmp_path):
    """The workspace and every linked worktree get a line; a worktree under
    the workspace's directory is not counted in the workspace's line too, so
    the lines add up to the total."""
    import os

    from claude_launcher import workspace_usage

    a = world["a"]
    inner = a / ".claude" / "worktrees" / "wt-in"
    outer = tmp_path / "wt-out"
    _git(a, "worktree", "add", "-q", "-b", "s1-in", str(inner))
    _git(a, "worktree", "add", "-q", "-b", "s1-out", str(outer))
    _write(inner / "big.bin", 100_000)
    _write(outer / "mid.bin", 30_000)
    _write(a / "small.bin", 5_000)

    doc = workspace_usage.measure(str(a))
    by = {os.path.normcase(p["path"]): p for p in doc["parts"]}
    assert set(by) == {os.path.normcase(str(x)) for x in (a, inner, outer)}
    assert by[os.path.normcase(str(a))]["workspace"] is True
    assert by[os.path.normcase(str(inner))]["bytes"] >= 100_000
    assert by[os.path.normcase(str(outer))]["bytes"] >= 30_000
    # the inner worktree's 100 KB is not in the workspace's own line
    assert 5_000 <= by[os.path.normcase(str(a))]["bytes"] < 100_000
    assert doc["bytes"] == sum(p["bytes"] for p in doc["parts"])
    assert doc["files"] == sum(p["files"] for p in doc["parts"])

    # from the linked worktree, the main checkout is one of the lines, and
    # the worktree is still counted once
    doc2 = workspace_usage.measure(str(inner))
    assert doc2["parts"][0]["path"] == str(inner) and doc2["parts"][0]["workspace"]
    assert doc2["bytes"] == doc["bytes"]


def test_usage_does_not_follow_links(tmp_path):
    import os

    from claude_launcher import workspace_usage

    root = tmp_path / "r"
    _write(root / "f.bin", 1_000)
    far = tmp_path / "far"
    _write(far / "huge.bin", 500_000)
    made = []
    try:
        os.symlink(str(far), str(root / "link"), target_is_directory=True)
        made.append("link")
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        # a junction needs no privilege, and is what Windows checkouts carry
        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "junction"), str(far)],
                              capture_output=True)
        if done.returncode == 0:
            made.append("junction")
    if not made:
        pytest.skip("this machine can create neither a directory symlink nor a junction")
    size, files = workspace_usage.walk_size(str(root))
    assert size < 500_000 and files == 1 + len(made)


def _usage(client):
    async def get():
        return (await (await client.get("/api/workspaces/usage", headers=AUTH)).json())["workspaces"]
    return get()


async def _usage_settled(client, name="proj"):
    for _ in range(200):
        row = (await _usage(client)).get(name) or {}
        if row and not row.get("running"):
            return row
        await asyncio.sleep(0.05)
    raise AssertionError("the measurement did not finish")


def test_usage_measures_in_the_background_and_keeps_the_answer(world, monkeypatch):
    import threading

    from claude_launcher import workspace_usage

    real = workspace_usage.measure
    gate = threading.Event()
    runs = []

    def slow(path):
        runs.append(path)
        gate.wait(10)
        return real(path)

    monkeypatch.setattr(workspace_usage, "measure", slow)

    async def body(client):
        assert await _usage(client) == {}
        resp = await client.post("/api/workspaces/proj/usage", headers=AUTH)
        assert resp.status == 202
        assert (await _usage(client))["proj"] == {"running": True}
        # a second press while it runs starts nothing
        resp = await client.post("/api/workspaces/proj/usage", headers=AUTH)
        assert resp.status == 202
        gate.set()
        row = await _usage_settled(client)
        assert len(runs) == 1
        assert row["bytes"] > 0 and row["files"] > 0 and row["at"]
        assert row["parts"][0]["workspace"] is True
        assert (await client.post("/api/workspaces/nope/usage", headers=AUTH)).status == 404

    _with_app(body)

    # the cache outlives the daemon: a new app reads the same answer
    async def again(client):
        row = (await _usage(client))["proj"]
        assert row["bytes"] > 0 and "running" not in row

    _with_app(again)


def test_usage_failure_keeps_the_last_number(world, monkeypatch):
    from claude_launcher import workspace_usage

    async def first(client):
        await client.post("/api/workspaces/proj/usage", headers=AUTH)
        return await _usage_settled(client)

    rows = []

    async def run_first(client):
        rows.append(await first(client))

    _with_app(run_first)

    def broken(path):
        raise OSError("access denied")

    monkeypatch.setattr(workspace_usage, "measure", broken)

    async def second(client):
        await client.post("/api/workspaces/proj/usage", headers=AUTH)
        row = await _usage_settled(client)
        while "error" not in row:
            await asyncio.sleep(0.05)
            row = (await _usage(client))["proj"]
        assert row["error"] == "access denied" and row["failed_at"]
        assert (row["bytes"], row["at"]) == (rows[0]["bytes"], rows[0]["at"])

    _with_app(second)


def test_remote_comparisons_all_names_and_states(fake, monkeypatch):
    from claude_launcher import reposync, reposync_flow
    git, a, b, remote = fake["git"], fake["a"], fake["b"], fake["remote"]
    base = a.heads["master"]
    ours = a.commit()
    theirs = b.commit()
    b.push()
    a.fetch()
    # Aliases of the same URL and filesystem remotes must all remain visible.
    for name in ("ahead", "equal", "behind", "missing", "unrelated"):
        a.add_remote(name, remote, fetch=False)
    later = git.graph.commit(ours)
    a.tracked["unrelated"]["master"] = git.graph.commit(None)
    a.tracked["ahead"]["master"] = base
    a.tracked["equal"]["master"] = ours
    a.tracked["behind"]["master"] = later
    monkeypatch.setattr(reposync, "fetch", lambda *_: pytest.fail("cached view must not fetch"))
    rows = {r["remote"]: r for r in reposync_flow.remote_comparisons(a.path, branch="master", do_fetch=False)}
    assert set(rows) == {"origin", "ahead", "equal", "behind", "missing", "unrelated"}
    assert rows["origin"]["state"] == "diverged"
    assert (rows["origin"]["ahead"], rows["origin"]["behind"]) == (1, 1)
    assert rows["origin"]["upstream"] == theirs
    assert rows["ahead"]["state"] == "ahead"
    assert rows["equal"]["state"] == "up-to-date"
    assert rows["behind"]["state"] == "behind"
    assert rows["missing"]["state"] == "missing-tracking"
    assert rows["unrelated"]["state"] == "unrelated"
    assert rows["missing"]["ahead"] is None
    absent = reposync_flow.remote_comparisons(a.path, branch="absent", do_fetch=False)
    assert all(r["state"] == "missing-local" for r in absent)
    assert all(not r["fetched"] for r in rows.values())
    # diverged and unrelated are told apart by the merge base alone
    bases = [c[3:] for c in git.ran("git") if c[2] == "merge-base"]
    assert sorted(bases) == sorted([(ours, theirs), (ours, a.tracked["unrelated"]["master"])])


def test_remote_comparisons_fetch_failure_and_api(fake, monkeypatch):
    from claude_launcher import reposync
    git, a, remote = fake["git"], fake["a"], fake["remote"]
    a.add_remote("alias", remote)
    a.add_remote("broken", remote)
    original = reposync.fetch
    fetched = []

    def fetch(repo, name):
        fetched.append(name)
        if name == "broken":
            raise reposync.SyncError("fetch failed for broken")
        original(repo, name)

    monkeypatch.setattr(reposync, "fetch", fetch)

    async def body(client):
        response = await client.get("/api/reposync/workspaces/proj/status?remote=origin&peers=0", headers=AUTH)
        doc = await response.json()
        rows = {r["remote"]: r for r in doc["remote_comparisons"]}
        assert doc["plan"]["action"] == "up-to-date"
        assert rows["origin"]["fetched"] and rows["alias"]["fetched"]
        assert rows["alias"]["state"] == "up-to-date"
        assert rows["broken"]["error"] == "fetch failed for broken"
        assert not rows["broken"]["fetched"]
        assert sorted(fetched) == ["alias", "broken", "origin"]

    _with_app(body)


# --------------------------------------------------------------------------- #
# claunch-z6da6: the sync parent is this repository's mesh leader
# --------------------------------------------------------------------------- #
def _extra_session(client, name, cwd):
    from claude_launcher.daemon.harness import SessionDef
    return client.app["manager"].stage(SessionDef(name=name, profile="sync-test", cwd=str(cwd)))


async def _parents(client):
    status = await (await client.get("/api/reposync/workspaces/proj/status?peers=0&fetch=0",
                                    headers=AUTH)).json()
    return status["agent_parents_mode"], {p["name"]: p for p in status["agent_parents"]}


def test_agent_parents_are_only_the_leader_when_the_repository_has_one(world, monkeypatch):
    _commit(world["a"], "mine.txt")

    async def body(client):
        parent, assignments = _agent_parent(client, world, monkeypatch)
        _extra_session(client, "member", world["a"])
        _extra_session(client, "loner", world["a"])
        mm = client.app["mesh"]
        mm.create("team")
        await mm.join("team", parent.sdef.name, handle="lead", role="leader")
        await mm.join("team", "member", handle="w1", role="worker")
        mode, rows = await _parents(client)
        assert mode == "leader" and list(rows) == [parent.sdef.name]
        assert rows[parent.sdef.name]["merge_pause"] is True
        # held: still the leader, still offered
        parent.exited, parent.held_at = True, "2026-10-20T00:00:00+00:00"
        mode, rows = await _parents(client)
        assert mode == "leader" and rows[parent.sdef.name]["held"] is True
        parent.exited, parent.held_at = False, None
        # naming anyone else is refused by the server too
        plan = await _status_plan(client)
        for other in ("member", "loner"):
            req = _shown(plan, agent_mode="agent", agent_parent=other)
            resp = await client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
            assert resp.status == 400 and "mesh leader" in (await resp.json())["error"]
        assert not assignments
        req = _shown(plan, agent_mode="agent", agent_parent=parent.sdef.name)
        resp = await client.post("/api/reposync/workspaces/proj/sync", json=req, headers=AUTH)
        assert resp.status == 202, await resp.json()

    _with_app(body)


def test_agent_parents_without_a_leader_are_sessions_in_no_mesh(fake, monkeypatch):
    async def body(client):
        parent, _ = _agent_parent(client, fake, monkeypatch)
        _extra_session(client, "member", fake["a"].path)
        _extra_session(client, "far-lead", fake["b"].path)  # a leader of another repository
        mm = client.app["mesh"]
        mm.create("team")
        await mm.join("team", "member", handle="w1", role="worker")
        await mm.join("team", "far-lead", handle="lead", role="leader")
        mode, rows = await _parents(client)
        assert mode == "no-leader"
        assert parent.sdef.name in rows and rows[parent.sdef.name]["merge_pause"] is False
        assert "member" not in rows and "far-lead" not in rows

    _with_app(body)
    # the far leader was ruled out by comparing repositories, not by its role alone
    asked = {c[1] for c in fake["git"].ran("common_dir")}
    assert fake["b"].path in asked


def test_pause_route_reports_the_sync_session_holding_the_repository(world, monkeypatch):
    import json as _json
    from claude_launcher.daemon import cflow2_web, reposync_agent

    async def body(client):
        _agent_parent(client, world, monkeypatch)  # creates the sync-test profile
        from claude_launcher.daemon.harness import SessionDef
        client.app["manager"].stage(SessionDef(
            name="sync1", profile="sync-test", cwd=str(world["a"]), issue="claunch-sync",
            task="Synchronize\n\n" + reposync_agent.marker(str(world["a"]))))
        state = {"run_id": "r1", "workflow": "reposync-merge-push-v2", "status": "running",
                 "active": ["execute@5"], "updated": "2099-01-01T00:00:00+00:00",
                 "data": {"inputs": {"assignment": _json.dumps({"local": "a" * 40})}}}
        monkeypatch.setattr(cflow2_web, "live_run",
                            lambda cwd, scope: state if scope == "sync1" else None)
        url = "/api/reposync/pause?repo=" + str(world["a"])
        doc = await (await client.get(url, headers=AUTH)).json()
        assert doc["paused"] and doc["pause"]["session"] == "sync1"
        assert doc["pause"]["local"] == "a" * 40 and doc["pause"]["issue"] == "claunch-sync"
        state["active"] = ["receipt@6"]
        doc = await (await client.get(url, headers=AUTH)).json()
        assert not doc["paused"]
        resp = await client.get("/api/reposync/pause?repo=relative", headers=AUTH)
        assert resp.status == 400

    _with_app(body)


# --------------------------------------------------------------------------- #
# several remotes at once (claunch-y3tuk)
# --------------------------------------------------------------------------- #
def _fake_mirror(fake, tmp_path):
    """A second remote with the same history, added to ``a`` as ``mirror``
    and fetched (``git clone --bare`` + ``remote add`` + ``fetch``)."""
    mirror = fake["git"].mirror(fake["remote"], str(tmp_path / "mirror.git"))
    fake["a"].add_remote("mirror", mirror)
    return mirror


def test_status_plans_each_checked_remote_and_orders_the_basis_first(fake, tmp_path):
    """The checked set is planned one remote at a time; the newest tip is the
    basis and the others follow as pushes (claunch-y3tuk). An unchecked
    remote is neither planned nor fetched into the comparison table."""
    git, a, b = fake["git"], fake["a"], fake["b"]
    _fake_mirror(fake, tmp_path)
    a.add_remote("unused", git.remote("https://git.example/unused/repo"), fetch=False)
    b.commit()
    b.push()

    async def body(client):
        resp = await client.get(
            "/api/reposync/workspaces/proj/status?peers=0&remotes=origin,mirror", headers=AUTH)
        assert resp.status == 200
        doc = await resp.json()
        assert doc["selected_remotes"] == ["origin", "mirror"]
        rows = {r["remote"]: r for r in doc["plans"]}
        assert set(rows) == {"origin", "mirror"}
        assert rows["origin"]["plan"]["action"] == "ff"
        assert rows["mirror"]["plan"]["action"] == "up-to-date"
        assert doc["basis"] == "origin", "the newest tip is the basis"
        assert doc["sync_order"] == ["origin", "mirror"]
        assert doc["incompatible"] == []
        assert doc["plan"]["remote"] == "origin", "the basis plan is the legacy field"
        # an unchecked remote is absent from the comparison table
        assert [r["remote"] for r in doc["remote_comparisons"]] == ["origin", "mirror"]

    _with_app(body)
    # each checked remote is planned once, and the unchecked one is never fetched
    assert [c[2] for c in git.ran("plan")] == ["origin", "mirror"]
    assert {c[2] for c in git.ran("fetch")} == {"origin", "mirror"}


def test_status_names_the_basis_candidates_and_refuses_an_older_pick(fake, tmp_path):
    """The status says which checked remotes may be the basis and, for each
    other one, which candidate holds its tip; a requested basis that is behind
    is refused with the pick echoed back, so the panel can name both remotes
    instead of showing one basis in the picker and another in the order
    (claunch-j1894)."""
    git, a, b = fake["git"], fake["a"], fake["b"]
    _fake_mirror(fake, tmp_path)
    b.commit()
    b.push()

    async def body(client):
        doc = await (await client.get(
            "/api/reposync/workspaces/proj/status?peers=0&remotes=origin,mirror&basis=mirror",
            headers=AUTH)).json()
        assert doc["basis_candidates"] == ["origin"]
        assert doc["basis_behind"] == {"mirror": "origin"}
        assert doc["basis"] == "origin"
        assert doc["basis_requested"] == "mirror"
        assert "behind origin" in doc["basis_error"]
        ok = await (await client.get(
            "/api/reposync/workspaces/proj/status?peers=0&remotes=origin,mirror&basis=origin",
            headers=AUTH)).json()
        assert "basis_error" not in ok and "basis_requested" not in ok
        assert ok["basis_candidates"] == ["origin"]

    _with_app(body)


def test_status_names_remotes_that_are_not_on_one_line(fake, tmp_path):
    git, a, b = fake["git"], fake["a"], fake["b"]
    mirror = _fake_mirror(fake, tmp_path)
    b.commit()
    b.push()
    c = git.clone(mirror, str(tmp_path / "c"))
    c.commit()
    c.push()

    async def body(client):
        doc = await (await client.get(
            "/api/reposync/workspaces/proj/status?peers=0&remotes=origin,mirror",
            headers=AUTH)).json()
        assert doc["incompatible"] == [["origin", "mirror"]]
        assert doc["sync_order"] == [] and doc["basis"] == ""
        assert doc["plan_error"]

    _with_app(body)
    # the refusal is decided from the two tips: neither is an ancestor of the other
    tips = {mirror.heads["master"], fake["remote"].heads["master"]}
    assert any(c[2] == "merge-base" and {c[4], c[5]} == tips for c in git.ran("ok"))
    assert git.ran("execute") == []


def test_checked_remotes_converge_basis_first_then_push(fake, tmp_path, monkeypatch):
    """Run what the panel would run: fast-forward onto the basis, then push
    the same master to the mirror. Both remotes end level."""
    from claude_launcher import reposync_flow

    git, a, b = fake["git"], fake["a"], fake["b"]
    mirror = _fake_mirror(fake, tmp_path)
    b.commit()
    b.push()
    monkeypatch.setattr(reposync_flow, "approval_mode", lambda: reposync_flow.AUTO)

    async def body(client):
        url = "/api/reposync/workspaces/proj/status?peers=0&remotes=origin,mirror"
        doc = await (await client.get(url, headers=AUTH)).json()
        first = next(r["plan"] for r in doc["plans"] if r["remote"] == "origin")
        assert first["action"] == "ff"
        resp = await client.post(
            "/api/reposync/workspaces/proj/sync", headers=AUTH,
            json={**{k: first[k] for k in ("remote", "branch", "local", "upstream")},
                  "basis": "origin"})
        assert resp.status == 200, await resp.text()
        doc = await (await client.get(url, headers=AUTH)).json()
        second = next(r["plan"] for r in doc["plans"] if r["remote"] == "mirror")
        assert second["action"] == "push", "the mirror is behind the synced master"
        resp = await client.post(
            "/api/reposync/workspaces/proj/sync", headers=AUTH,
            json={**{k: second[k] for k in ("remote", "branch", "local", "upstream")},
                  "basis": "origin"})
        assert resp.status == 200, await resp.text()
        doc = await (await client.get(url, headers=AUTH)).json()
        assert all(r["plan"]["action"] == "up-to-date" for r in doc["plans"])
        assert mirror.heads["master"] == fake["remote"].heads["master"] == b.heads["master"]
        assert (a.config["claunch.reposync.remote"]
                == "origin"), "the basis, not the last mirror, is the remembered remote"

    _with_app(body)
    assert [(c[2], c[4]) for c in git.ran("execute")] == [("origin", "ff"), ("mirror", "push")]


def test_agent_preview_carries_the_checked_remotes_and_the_basis(fake, tmp_path):
    git = fake["git"]
    _fake_mirror(fake, tmp_path)

    async def body(client):
        doc = await (await client.get(
            "/api/reposync/workspaces/proj/status?peers=0&remotes=origin,mirror",
            headers=AUTH)).json()
        plans = [{"remote": r["remote"], "local": r["plan"]["local"],
                  "upstream": r["plan"]["upstream"]} for r in doc["plans"]]
        body = {"kind": "sync", "agent_mode": "agent", "remotes": ["origin", "mirror"],
                "basis": "origin", "branch": doc["plan"]["branch"], "plans": plans,
                "local": doc["plan"]["local"], "upstream": doc["plan"]["upstream"],
                "remote": doc["plan"]["remote"]}
        resp = await client.post(
            "/api/reposync/workspaces/proj/agent-preview", headers=AUTH, json=body)
        assert resp.status == 200, await resp.text()
        out = await resp.json()
        assert out["plan"]["basis"] == "origin"
        assert [r["remote"] for r in out["plan"]["remotes"]] == ["origin", "mirror"]
        assert out["plan"]["remotes"][0]["basis"] is True
        assert "Selected remotes, in execution order" in out["prompt"]
        assert "Basis: origin." in out["prompt"]
        assert "mirror" in out["prompt"]

    _with_app(body)
    assert git.ran("execute") == [], "a preview runs nothing"


def test_a_checked_remote_already_level_does_not_read_as_a_stale_plan(fake, tmp_path):
    """Two checked remotes where one is already level is the ordinary case
    (the basis is the newest tip, so once the local branch is on it the basis
    is up to date). The panel sends every checked remote's tips; a remote it
    left out is not evidence that it moved, and a 409's fresh plans must be
    drawable by the same code as the panel's (claunch-y3tuk, CHANGES
    REQUESTED @ 90bf09d4)."""
    git, a, b = fake["git"], fake["a"], fake["b"]
    _fake_mirror(fake, tmp_path)
    b.commit()
    b.push()

    async def body(client):
        doc = await (await client.get(
            "/api/reposync/workspaces/proj/status?peers=0&remotes=origin,mirror",
            headers=AUTH)).json()
        actions = {r["remote"]: r["plan"]["action"] for r in doc["plans"]}
        assert actions == {"origin": "ff", "mirror": "up-to-date"}, actions
        tips = [{"remote": r["remote"], "local": r["plan"]["local"],
                 "upstream": r["plan"]["upstream"]} for r in doc["plans"]]
        base = {"kind": "sync", "agent_mode": "agent", "remotes": ["origin", "mirror"],
                "basis": "origin", "branch": doc["plan"]["branch"],
                "local": doc["plan"]["local"], "upstream": doc["plan"]["upstream"],
                "remote": doc["plan"]["remote"]}
        url = "/api/reposync/workspaces/proj/agent-preview"
        # every checked remote's tips, including the one already level
        resp = await client.post(url, headers=AUTH, json={**base, "plans": tips})
        assert resp.status == 200, await resp.text()
        # a subset (the pending rows only) is not a false stale either
        resp = await client.post(url, headers=AUTH, json={**base, "plans": tips[:1]})
        assert resp.status == 200, await resp.text()
        # a tip that moved is stale, and the fresh plans are status-shaped
        moved = [{**tips[0], "upstream": "0" * 40}, tips[1]]
        resp = await client.post(url, headers=AUTH, json={**base, "plans": moved})
        assert resp.status == 409, await resp.text()
        out = await resp.json()
        rows = out["plans"]
        assert [r["remote"] for r in rows] == ["origin", "mirror"], rows
        assert all(set(r) >= {"remote", "key", "plan"} for r in rows), rows
        assert rows[0]["plan"]["action"] in ("ff", "push", "rebase", "up-to-date"), rows[0]["plan"]
        # every 409 row is drawable the way the panel draws a status row: its
        # plan names the checkout, so the tips become commit links instead of
        # bare hashes (claunch-y3tuk.1)
        assert all(r["plan"]["repo"] == doc["repo"] for r in rows), rows
        assert [r["plan"]["repo"] for r in doc["plans"]] == [doc["repo"], doc["repo"]]

    _with_app(body)
    assert git.ran("execute") == []
