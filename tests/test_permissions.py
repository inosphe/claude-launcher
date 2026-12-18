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
        "milestone.verify.waive": "deny",
        "milestone.export": "deny",
        "milestone.decision.answer": "deny",
        "milestone.run.stop.agent": "allow",
        "milestone.decision.new": "deny",
        "milestone.reject": "deny",
    }
    assert permissions.table({}) == permissions.DEFAULTS


MALFORMED_ROWS = {
    # every shape :func:`permissions.problems` reports, one per key
    "value is not one of allow/deny": {"agent": "alow"},
    "value is not a string": {"agent": True},
    "value is null": {"agent": None},
    "the row is not a mapping": "deny",
    "the axis name is a typo": {"agents": "deny"},
}


def _allow_defaulted():
    """The actions whose *shipped* default is ``allow``.

    The cell below is only measured on these: an action that defaults to
    ``deny`` answers ``False`` for a malformed row whichever way the code
    decides, so a test written against one cannot tell the two apart. That is
    exactly how the defect (claunch-8v7or) stayed green — the old test used
    ``spec.import``.
    """
    return sorted(a for a, v in permissions.DEFAULTS.items() if v == "allow")


def test_a_malformed_entry_reads_as_deny_whatever_the_action_defaults_to():
    """A typo must not open anything, and the answer must not depend on what
    the action would have defaulted to.

    Loops over :data:`permissions.DEFAULTS` rather than naming one action, so
    the cell stays measured if a default is later flipped to ``allow`` — the
    assertion is about *malformed*, and which actions ship open is a separate
    decision this test should survive.
    """
    open_by_default = _allow_defaulted()
    assert open_by_default, (
        "no action defaults to allow, so this test would pass vacuously; "
        "either the defaults changed or this cell needs another witness")

    for action in open_by_default:
        # The unmarked case first, so a failure reads as "the default opened"
        # rather than "the malformed row was ignored".
        allowed, why = permissions.allows(action, AGENT, _doc())
        assert allowed is True, (action, why)

        for label, row in MALFORMED_ROWS.items():
            doc = _doc(**{action: row})
            allowed, why = permissions.allows(action, AGENT, doc)
            assert allowed is False, (action, label, why)
            # The refusal says why, so an operator reading the log knows it is
            # their typo rather than a deliberate deny.
            assert "not one of allow, deny" in why or "not one of" in why, why
            # ...and the two conclusions agree: what refuses is what reports.
            assert permissions.problems(doc), (action, label)
            # ``table()`` is the other reader of the same block and must not
            # disagree with ``allows`` — this is the second site the defect
            # had (claunch-8v7or).
            assert permissions.table(doc)[action] == "deny", (action, label)


def test_a_malformed_block_is_not_a_crash_and_not_a_deny_everywhere():
    """A block that is not a mapping at all is not a crash either, and an
    absent block still answers the shipped defaults."""
    allowed, _ = permissions.allows(
        "spec.import", AGENT, {"permissions": "nope"})
    assert allowed is False
    assert permissions.problems({"permissions": "nope"}) == []
    assert permissions.table({"permissions": "nope"}) == permissions.DEFAULTS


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
