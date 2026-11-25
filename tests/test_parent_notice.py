"""The parent-change notice (claunch-v5cav.3).

When a session's parent changes or goes away, the daemon types a block into
the live new parent, the former parent and the moved child. This file pins
each route that changes a parent:

* ``POST /api/sessions/{name}/parent`` as an operator (web, CLI) and with an
  ``actor`` (the MCP ``reparent`` tool);
* ``POST /api/sessions/{name}/detach`` as an operator and with an actor
  (the MCP ``detach`` tool);
* ``DELETE /api/sessions/{name}`` and ``DELETE /api/sessions``, which move
  the removed records' live children up to their own parent;
* an approved adopt request, which adopt_gate already announces -- the
  parent-change notice must not be sent a second time there;

(a quick-fork merge, which tells only the moved children, is pinned beside
the merge in test_handoff.py)

and that a session that has ended is typed into by none of them.
"""

from __future__ import annotations

import asyncio
import functools
import time

from claude_launcher.daemon import api, parent_notice
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_reparent import BEARER, _Fake, _register_py_harness


def _record(monkeypatch):
    """Wrap the daemon's delivery so a test sees who was typed into, with the
    real refusal of an exited session left in place."""
    told = []
    real = api._deliver_to_session

    def deliver(manager, name, message):
        ok = real(manager, name, message)
        told.append((name, message, ok))
        return ok

    monkeypatch.setattr(api, "_deliver_to_session", deliver)
    return told


async def _serve(mgr, mm):
    from aiohttp.test_utils import TestClient, TestServer

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return app, client


async def _team(mgr, mm, tmp_path, tree):
    mm.create("team")
    for name, parent in tree:
        mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path), parent=parent))
        await mm.join("team", name, handle=name)


def _to(told):
    return [name for name, _msg, _ok in told]


def _msg(told, name):
    return next(m for n, m, _ok in told if n == name)


def test_a_reparent_tells_the_new_parent_the_former_parent_and_the_child(
    home, tmp_path, monkeypatch
):
    _register_py_harness()
    told = _record(monkeypatch)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        _app, client = await _serve(mgr, mm)
        try:
            await _team(mgr, mm, tmp_path, (
                ("lead", None), ("mid", "lead"), ("w1", "lead"), ("w2", "lead"),
            ))
            # an operator's move (the web's ↳ move, `claunch sessions reparent`)
            resp = await client.post(
                "/api/sessions/w1/parent", json={"parent": "mid"}, headers=BEARER
            )
            assert resp.status == 200, await resp.text()
            body = await resp.json()
            assert body["told"] == {"parent": True, "previous": True, "child": True}
            assert _to(told) == ["mid", "lead", "w1"]
            assert all(ok for _n, _m, ok in told)
            assert _msg(told, "mid").startswith("[claunch parent-change] session w1")
            assert "is now your child" in _msg(told, "mid")
            assert "under lead" in _msg(told, "mid") and "by an operator" in _msg(told, "mid")
            assert "moved under mid" in _msg(told, "lead")
            assert "no longer your child" in _msg(told, "lead")
            assert "mid is your parent now" in _msg(told, "w1")
            assert "relation and landing target" in _msg(told, "w1")

            # a repeat changes nothing, so nobody is told
            told.clear()
            resp = await client.post(
                "/api/sessions/w1/parent", json={"parent": "mid"}, headers=BEARER
            )
            assert resp.status == 200
            assert (await resp.json())["told"] == {}
            assert told == []

            # the MCP tool's shape: the calling session is the actor
            resp = await client.post(
                "/api/sessions/w2/parent",
                json={"parent": "mid", "actor": "lead"},
                headers=BEARER,
            )
            assert resp.status == 200, await resp.text()
            assert _to(told) == ["mid", "lead", "w2"]
            assert "by lead" in _msg(told, "w2")

            # a refused move tells nobody
            told.clear()
            resp = await client.post(
                "/api/sessions/w2/parent",
                json={"parent": "lead", "actor": "w1"},
                headers=BEARER,
            )
            assert resp.status == 403
            assert told == []
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_detach_tells_the_former_parent_and_the_child(home, tmp_path, monkeypatch):
    _register_py_harness()
    told = _record(monkeypatch)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        _app, client = await _serve(mgr, mm)
        try:
            await _team(mgr, mm, tmp_path, (("lead", None), ("w1", "lead"), ("w2", "lead")))
            # an operator's detach (the web)
            resp = await client.post("/api/sessions/w1/detach", json={}, headers=BEARER)
            assert resp.status == 200, await resp.text()
            body = await resp.json()
            # there is no new parent to tell
            assert body["told"] == {"previous": True, "child": True}
            assert _to(told) == ["lead", "w1"]
            assert "detached and is top-level now" in _msg(told, "lead")
            assert "by an operator" in _msg(told, "lead")
            assert "detached from lead" in _msg(told, "w1")
            assert "no parent to report to" in _msg(told, "w1")

            # the MCP tool's shape: the parent detaches its own child
            told.clear()
            resp = await client.post(
                "/api/sessions/w2/detach", json={"actor": "lead"}, headers=BEARER
            )
            assert resp.status == 200, await resp.text()
            assert _to(told) == ["lead", "w2"]
            assert "by lead" in _msg(told, "w2")

            # a refused detach tells nobody
            told.clear()
            resp = await client.post("/api/sessions/w2/detach", json={}, headers=BEARER)
            assert resp.status == 400
            assert told == []
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


async def _kill_and_wait(mgr, name: str) -> None:
    mgr.kill(name)
    await mgr.get(name).wait_for("exited", timeout=10.0, threshold=0.5)


def test_removing_a_record_tells_its_children_and_their_new_parent(
    home, tmp_path, monkeypatch
):
    """The removed session was the former parent; it has ended, so it is not
    typed into, and the report says so."""
    _register_py_harness()
    told = _record(monkeypatch)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        _app, client = await _serve(mgr, mm)
        try:
            await _team(mgr, mm, tmp_path, (
                ("lead", None), ("mid", "lead"), ("k1", "mid"), ("k2", "mid"),
            ))
            await _kill_and_wait(mgr, "mid")
            told.clear()
            resp = await client.delete("/api/sessions/mid?force=1", headers=BEARER)
            assert resp.status == 200, await resp.text()
            body = await resp.json()
            assert body["escalated"] == ["k1", "k2"]
            assert body["told"] == {
                "k1": {"parent": True, "previous": False, "child": True},
                "k2": {"parent": True, "previous": False, "child": True},
            }
            assert [(n, ok) for n, _m, ok in told] == [
                ("lead", True), ("mid", False), ("k1", True),
                ("lead", True), ("mid", False), ("k2", True),
            ]
            assert "session k1 (with its subtree) is now your child" in _msg(told, "lead")
            assert "it was under mid" in _msg(told, "lead")
            assert "lead is your parent now" in _msg(told, "k1")
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_removing_a_root_tells_its_children_they_have_no_parent(
    home, tmp_path, monkeypatch
):
    _register_py_harness()
    told = _record(monkeypatch)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        _app, client = await _serve(mgr, mm)
        try:
            await _team(mgr, mm, tmp_path, (("lead", None), ("w1", "lead")))
            await _kill_and_wait(mgr, "lead")
            told.clear()
            resp = await client.delete("/api/sessions/lead?force=1", headers=BEARER)
            assert resp.status == 200, await resp.text()
            assert (await resp.json())["told"] == {
                "w1": {"previous": False, "child": True}
            }
            assert _to(told) == ["lead", "w1"]
            assert "detached from lead" in _msg(told, "w1")
            assert "no parent to report to" in _msg(told, "w1")
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_clear_tells_each_promoted_child_once(home, tmp_path, monkeypatch):
    """A chain of ended records (mid under top, both ended) promotes k twice
    in one clear; it is told once, from where it was to where it ends up.
    A cascade of a removed record's own children moves nobody."""
    _register_py_harness()
    told = _record(monkeypatch)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        _app, client = await _serve(mgr, mm)
        try:
            for name, parent in (
                ("lead", None), ("top", "lead"), ("mid", "top"), ("k", "mid"),
            ):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path), parent=parent))
            await _kill_and_wait(mgr, "mid")
            await _kill_and_wait(mgr, "top")
            told.clear()
            resp = await client.delete("/api/sessions", headers=BEARER)
            assert resp.status == 200, await resp.text()
            body = await resp.json()
            assert sorted(body["removed"]) == ["mid", "top"]
            assert mgr.get("k").sdef.parent == "lead"
            assert body["told"] == {
                "k": {"parent": True, "previous": False, "child": True}
            }
            assert [(n, ok) for n, _m, ok in told] == [
                ("lead", True), ("mid", False), ("k", True),
            ]
            assert "it was under mid" in _msg(told, "lead")
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_an_approved_adopt_is_announced_once(home, tmp_path, monkeypatch):
    """adopt_gate tells the asker, the moved session and its former parent;
    the move it makes goes through the reparent work but not its notice."""
    _register_py_harness()
    told = _record(monkeypatch)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app, client = await _serve(mgr, mm)
        gate_told = []
        app["adopt_gate"]._notify = lambda to, msg: gate_told.append((to, msg)) or True
        try:
            await _team(mgr, mm, tmp_path, (("boss", None), ("lead", None), ("w1", "lead")))
            resp = await client.post(
                "/api/sessions/w1/adopt", json={"session": "boss"}, headers=BEARER
            )
            rid = (await resp.json())["adopt_request"]
            resp = await client.post(f"/api/adopt-requests/{rid}/approve", headers=BEARER)
            assert resp.status == 200, await resp.text()
            assert mgr.get("w1").sdef.parent == "boss"
            assert [t for t, _ in gate_told] == ["boss", "w1", "lead"]
            assert not any("[claunch parent-change]" in m for _n, m, _ok in told)
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_session_that_has_ended_is_not_typed_into(home):
    """The notice goes through the daemon's delivery, which refuses an exited
    session: an ended former parent or child gets nothing, and the report
    says so."""
    mgr = SessionManager(idle_threshold=1.0, scrollback=10, restore_default=False)
    typed = []
    for name, parent, exited in (
        ("lead", None, True), ("mid", None, False), ("w1", "lead", False),
        ("gone", "lead", True),
    ):
        s = _Fake(name, parent, exited=exited)
        s.queue_delivery = lambda msg, _n=name: typed.append(_n) or True
        mgr._sessions[name] = s
    notify = functools.partial(api._deliver_to_session, mgr)

    out = parent_notice.tell(notify, child="w1", parent="mid", previous="lead")
    assert out == {"parent": True, "previous": False, "child": True}
    assert typed == ["mid", "w1"]

    typed.clear()
    out = parent_notice.tell(notify, child="gone", parent=None, previous="lead")
    assert out == {"previous": False, "child": False}
    assert typed == []

    # a missing session is the same as an ended one
    out = parent_notice.tell(notify, child="w1", parent="nobody", previous="mid")
    assert out["parent"] is False and typed == ["mid", "w1"]


def test_a_failing_delivery_does_not_undo_the_report():
    def boom(_to, _msg):
        raise RuntimeError("pty closed")

    out = parent_notice.tell(boom, child="w1", parent="mid", previous="lead")
    assert out == {"parent": False, "previous": False, "child": False}
    # a path that tells the others itself names who is left
    out = parent_notice.tell(
        boom, child="w1", parent="mid", previous="lead", roles=("child",)
    )
    assert out == {"child": False}
    assert parent_notice.tell(None, child="w1", parent="mid", previous="lead") == {}
