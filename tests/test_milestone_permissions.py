"""Settings ▸ Milestone: a person turns the milestone.* agent permissions on
and off from the dashboard (claunch-4iggu).

* ``GET /api/permissions/milestone`` lists each ``milestone.*`` action with the
  value in force, the shipped default and where the value comes from;
* ``POST`` writes one row's ``agent`` value, a person's change only: a token
  request or an agent actor is refused with 403;
* the write goes through ``store.update`` and changes that one value only;
* ``permissions.allows`` answers the new value at once -- in this process and
  in a fresh one -- with no daemon restart.

Every write here lands in the ``home`` fixture's launcher home (conftest).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

import pytest

from claude_launcher import permissions, store
from claude_launcher.daemon import actors, paths

AGENT = {"kind": "agent", "name": "sched"}
MILESTONE = [a for a in permissions.ACTIONS if a.startswith("milestone.")]
BEARER = {"Authorization": "Bearer sekrit"}


def _seed(doc_extra):
    store.update(lambda doc: doc.update(doc_extra))


# ------------------------------------------------------------ the module


def test_rows_name_every_milestone_action_with_its_source(home):
    _seed({"permissions": {"milestone.export": {"agent": "allow"},
                           "milestone.reject": {"agent": "alow"},
                           "spec.import": {"agent": "allow"}}})
    rows = {r["action"]: r for r in permissions.rows("milestone.")}
    assert list(rows) == MILESTONE
    assert rows["milestone.export"]["value"] == "allow"
    assert rows["milestone.export"]["source"] == permissions.SOURCE_CONFIG
    # a typo reads as deny, and says so
    assert rows["milestone.reject"]["value"] == "deny"
    assert rows["milestone.reject"]["source"] == permissions.SOURCE_MALFORMED
    assert rows["milestone.reject"]["raw"] == {"agent": "alow"}
    assert rows["milestone.verify.waive"]["source"] == permissions.SOURCE_DEFAULT
    assert rows["milestone.verify.waive"]["raw"] is None
    # every milestone write ships closed but the agent's own run stop, which
    # the user's directive opens (claunch-5snza, th-9e6516 m-67ded38f)
    assert {a: r["default"] for a, r in rows.items() if r["default"] != "deny"} == {
        "milestone.run.stop.agent": "allow"}


def test_set_agent_changes_that_one_value_only(home):
    _seed({"permissions": {"spec.import": {"agent": "allow"},
                           "milestone.export": {"agent": "allow"},
                           "milestone.reject": {"agent": "deny", "note": "kept"}},
           "daemon": {"port": 4321}, "role_workflows": {"worker": "improv-worker-v2"}})
    before = store.load()

    permissions.set_agent("milestone.reject", "ALLOW")

    after = store.load()
    assert after["permissions"]["milestone.reject"] == {"agent": "allow", "note": "kept"}
    rest = dict(after["permissions"])
    rest.pop("milestone.reject")
    want = dict(before["permissions"])
    want.pop("milestone.reject")
    assert rest == want
    for key in set(before) | set(after):
        if key != "permissions":
            assert after.get(key) == before.get(key), key


def test_set_agent_creates_the_block_and_refuses_what_it_cannot_write(home):
    permissions.set_agent("milestone.export", "allow")
    assert store.load()["permissions"] == {"milestone.export": {"agent": "allow"}}
    with pytest.raises(permissions.WriteError):
        permissions.set_agent("milestone.nope", "allow")
    with pytest.raises(permissions.WriteError):
        permissions.set_agent("milestone.export", "maybe")
    _seed({"permissions": ["not", "a", "mapping"]})
    with pytest.raises(permissions.WriteError):
        permissions.set_agent("milestone.export", "deny")
    assert store.load()["permissions"] == ["not", "a", "mapping"]


def test_a_write_applies_without_a_restart(home):
    """The acceptance case: allow milestone.reject and an agent is let through
    -- read back in this process (store.save seeds load's cache, so no clock
    is waited on) and in a fresh process, as the agent's ``milestone gds6
    reject --apply`` would read it."""
    assert permissions.allows("milestone.reject", AGENT)[0] is False

    permissions.set_agent("milestone.reject", "allow")
    assert permissions.allows("milestone.reject", AGENT) == (True, "")

    probe = ("from claude_launcher import permissions;"
             "print(permissions.allows('milestone.reject', {'kind': 'agent'})[0])")
    out = subprocess.run([sys.executable, "-c", probe], env=dict(os.environ),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "True"

    permissions.set_agent("milestone.reject", "deny")
    assert permissions.allows("milestone.reject", AGENT)[0] is False


# ------------------------------------------------------------ the API


def _with_client(body):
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
            await body(client, browser)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_only_a_person_at_the_dashboard_writes_the_table(home):
    _seed({"permissions": {"milestone.decision.new": {"agent": 7}},
           "daemon": {"port": 4321}})

    async def body(client, browser):
        resp = await client.get("/api/permissions/milestone", headers=BEARER)
        doc = await resp.json()
        assert resp.status == 200
        assert [r["action"] for r in doc["rows"]] == MILESTONE
        bad = next(r for r in doc["rows"] if r["action"] == "milestone.decision.new")
        assert (bad["value"], bad["source"]) == ("deny", "malformed")
        assert doc["problems"] == ["permissions.milestone.decision.new.agent: "
                                   "one of allow, deny (got 7)"]

        ask = {"action": "milestone.reject", "agent": "allow"}
        # a token request (a shell or a session) and an agent actor are refused,
        # with or without the dashboard cookie
        for headers in (BEARER, {**BEARER, actors.HEADER: "agent:sched"},
                        {**BEARER, actors.HEADER: "user"},
                        {**browser, actors.HEADER: "agent:sched"}):
            resp = await client.post("/api/permissions/milestone", json=ask,
                                     headers=headers)
            assert resp.status == 403, headers
        assert permissions.allows("milestone.reject", AGENT)[0] is False

        for wrong in ({"action": "spec.import", "agent": "allow"},
                      {"action": "milestone.nope", "agent": "allow"},
                      {"action": "milestone.reject", "agent": "yes"}):
            resp = await client.post("/api/permissions/milestone", json=wrong,
                                     headers=browser)
            assert resp.status == 400, wrong

        resp = await client.post("/api/permissions/milestone", json=ask, headers=browser)
        assert resp.status == 200, await resp.text()
        doc = await resp.json()
        row = next(r for r in doc["rows"] if r["action"] == "milestone.reject")
        assert (row["value"], row["source"]) == ("allow", "config")
        assert permissions.allows("milestone.reject", AGENT) == (True, "")
        saved = store.load()
        assert saved["daemon"] == {"port": 4321}
        assert saved["permissions"]["milestone.decision.new"] == {"agent": 7}

    _with_client(body)
