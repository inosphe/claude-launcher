"""The ``permissions`` table (``claude_launcher.permissions``) and the routes
that consult it (``daemon/spec_api.py``, ``daemon/fleet_api.py``).

The grid is deliberately three cells, in one table, on one axis:

* **A** an action the table does not name, an agent asking → deny
  (:data:`permissions.UNLISTED`).
* **B** an action the table names ``allow``, an agent asking → allowed.
  ``spec.plan`` is the shipped one; without this cell an implementation that
  denies everything would pass A and prove nothing about reading the table.
* **C** a person asking, an action the table does not name → allowed. The
  table governs the ``agent`` axis alone, so a person is never refused by it.

Each cell has a mutation that must turn it (and only it) red; the tests that
do that are named at the bottom. A cell with no mutation is a cell nobody
has shown to be measured.
"""

from __future__ import annotations

import asyncio

import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import permissions, store, workspaces
from claude_launcher.daemon import fleet_api, spec_api
from test_workspec_import import EXAMPLE, FakeBackend

TEXT = EXAMPLE.read_text(encoding="utf-8")

AGENT = {"kind": "agent", "name": "s1"}
PERSON = {"kind": "user", "via": "web"}


def _doc(**permissions_block) -> dict:
    """A store document whose ``permissions`` block is what the test wrote."""
    return {"permissions": permissions_block} if permissions_block else {}


# --------------------------------------------------------------------------- #
# the table itself: the three cells
# --------------------------------------------------------------------------- #

def test_a_an_action_the_table_does_not_name_is_denied_to_an_agent():
    """Cell A — the fail-closed default. An entry point added later starts
    closed: nothing decided about it reads as ``deny``."""
    allowed, why = permissions.allows("spec.import", AGENT, _doc())
    assert allowed is False
    assert "deny" in why and "permissions.spec.import" in why
    # An action this module has never heard of is denied the same way, and
    # the message names the key that would open it.
    allowed, why = permissions.allows("brand.new", AGENT, _doc())
    assert allowed is False
    assert "not in the permissions table" in why
    assert permissions.UNLISTED == "deny"


def test_b_an_action_the_table_allows_passes_an_agent():
    """Cell B — the table is read, not ignored. ``spec.plan`` ships as
    ``allow`` because a plan is a dry run; the cell is what an
    ``always-deny`` implementation would fail."""
    allowed, why = permissions.allows("spec.plan", AGENT, _doc())
    assert allowed is True, why
    # And the same action can be closed by config, which is the whole point
    # of putting it in a table: the shipped default is not hardcoded.
    allowed, _ = permissions.allows(
        "spec.plan", AGENT, _doc(**{"spec.plan": {"agent": "deny"}}))
    assert allowed is False
    # The inverse override: an action denied by default, opened on purpose.
    allowed, _ = permissions.allows(
        "spec.import", AGENT, _doc(**{"spec.import": {"agent": "allow"}}))
    assert allowed is True


def test_c_a_person_passes_whatever_the_table_says():
    """Cell C — the table governs ``agent`` only. A person's click is what an
    agent's request is escalated to, so no config value can lock the person
    out of their own daemon."""
    for action in (*permissions.ACTIONS, "brand.new"):
        allowed, why = permissions.allows(action, PERSON, _doc())
        assert allowed is True, (action, why)
    # Even with the action explicitly denied for agents, a person passes.
    allowed, _ = permissions.allows(
        "spec.import", PERSON, _doc(**{"spec.import": {"agent": "deny"}}))
    assert allowed is True


def test_the_defaults_are_narrower_than_the_behaviour_they_replace():
    """The three work doors start closed and the dry run starts open — the
    documented default, asserted as a value so a later edit that widens one
    has to say so here too."""
    assert permissions.DEFAULTS == {
        "spec.import": "deny",
        "spec.plan": "allow",
        "fleet.launch": "deny",
        "workspace.register": "deny",
    }
    assert permissions.table({}) == permissions.DEFAULTS


def test_a_malformed_entry_reads_as_deny_and_is_reported():
    """A typo must not open anything (allow is the dangerous direction) and
    :func:`problems` must be able to name it."""
    doc = _doc(**{"spec.import": {"agent": "maybe"}})
    allowed, _ = permissions.allows("spec.import", AGENT, doc)
    assert allowed is False
    assert any("spec.import.agent" in p for p in permissions.problems(doc))
    # A block that is not a mapping at all is not a crash either.
    allowed, _ = permissions.allows(
        "spec.import", AGENT, {"permissions": "nope"})
    assert allowed is False
    assert permissions.problems({"permissions": "nope"}) == []


# --------------------------------------------------------------------------- #
# the routes: the same three cells over HTTP
# --------------------------------------------------------------------------- #

def _run_api(scenario):
    """Drive the fleet and spec routes on a test server, over a store the
    scenario writes with ``home``'s tmp dir already in place."""

    async def go():
        app = web.Application()
        spec_api.install(app, backend=lambda doc, board: FakeBackend())
        fleet_api.install(app, backend=lambda *a, **k: FakeBackend())
        async with TestClient(TestServer(app)) as client:
            await scenario(client)
    asyncio.run(go())


def _headers(actor, *, person=False):
    from claude_launcher.daemon import actors
    if person:
        return {}
    return {actors.HEADER: actors.header_value(actor["kind"],
                                               actor.get("name"))}


def test_the_fleet_launch_route_reads_the_table_not_a_hardcoded_403(home):
    """``fleet.launch``: deny for an agent by default, and openable by
    config — the route no longer decides the axis itself."""
    async def scenario(client):
        body = {"preset": "improv-coordinator-v2", "launch": {}}
        bad = await client.post("/api/fleet/launch", json=body,
                                headers=_headers(AGENT))
        assert bad.status == 403, await bad.text()
        payload = await bad.json()
        assert payload["permission_action"] == "fleet.launch"
        # Flip the config: the same request now gets past the permission
        # check (it may still fail later for other reasons — a launch needs
        # a workspace — so assert only that the 403 is gone).
        store.update(lambda doc: doc.__setitem__(
            "permissions", {"fleet.launch": {"agent": "allow"}}))
        after = await client.post("/api/fleet/launch", json=body,
                                  headers=_headers(AGENT))
        assert after.status != 403, await after.text()
    _run_api(scenario)


def test_the_spec_import_route_refuses_an_agent_by_default(home, tmp_path):
    """``spec.import``: an agent import is refused before anything is parsed,
    with the key that would open it named in the answer."""
    import os
    d = tmp_path / "ws"
    d.mkdir()
    os.makedirs(d / ".beads", exist_ok=True)
    (d / ".beads" / "beads.db").write_text("", encoding="utf-8")
    workspaces.add(str(d), name="shelter-zero")

    async def scenario(client):
        bad = await client.post("/api/spec/import",
                                json={"yaml": TEXT, "leader": "own"},
                                headers=_headers(AGENT))
        assert bad.status == 403, await bad.text()
        assert (await bad.json())["permission_action"] == "spec.import"
    _run_api(scenario)


def test_the_spec_plan_route_passes_an_agent_and_follows_the_table(home,
                                                                  tmp_path):
    """Cell B over HTTP: ``spec.plan`` is the shipped allow, and a config
    that closes it is obeyed — proving the route consults the table."""
    import os
    d = tmp_path / "ws"
    d.mkdir()
    os.makedirs(d / ".beads", exist_ok=True)
    (d / ".beads" / "beads.db").write_text("", encoding="utf-8")
    workspaces.add(str(d), name="shelter-zero")

    async def scenario(client):
        ok = await client.post("/api/spec/plan",
                               json={"yaml": TEXT, "leader": "own"},
                               headers=_headers(AGENT))
        assert ok.status == 200, await ok.text()
        store.update(lambda doc: doc.__setitem__(
            "permissions", {"spec.plan": {"agent": "deny"}}))
        bad = await client.post("/api/spec/plan",
                                json={"yaml": TEXT, "leader": "own"},
                                headers=_headers(AGENT))
        assert bad.status == 403, await bad.text()
    _run_api(scenario)


def test_a_person_still_gets_to_the_import_route(tmp_path, home):
    """Cell C over HTTP: a request with no actor header is a person, and the
    table does not stand between a person and their own board."""
    import os
    d = tmp_path / "ws"
    d.mkdir()
    os.makedirs(d / ".beads", exist_ok=True)
    (d / ".beads" / "beads.db").write_text("", encoding="utf-8")
    workspaces.add(str(d), name="shelter-zero")

    async def scenario(client):
        ok = await client.post("/api/spec/import",
                               json={"yaml": TEXT, "leader": "own",
                                     "profile": "p"},
                               headers=_headers(PERSON, person=True))
        # Not 403: the person got past the permission gate. Anything after
        # that is the import's own business (it may stop on the fake backend).
        assert ok.status != 403, await ok.text()
    _run_api(scenario)
