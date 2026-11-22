"""Per-mesh role sets: scenario-derived tests.

Scenario matrix, derived from docs/mesh-design.md "Roles":

A. The vocabulary
   A1 the packaged set carries interconnect's roles AND their aliases, so a
      handle like `coder1` resolves to worker instead of a dead label
   A2 an unlabelled handle defaults to free-role (no role's powers, but
      free to carry out the task its creator gave it)
   A3 an explicit --role is normalised through the aliases; an unknown one
      is refused rather than silently stored

B. Overriding
   B1 a role named in an upload replaces that role whole; roles left
      unmentioned keep their packaged definition
   B2 `<name>: null` deletes a packaged role
   B3 `replace: true` makes the upload the entire vocabulary
   B4 a name or alias may only ever mean one role
   B5 a bad upload is refused whole — nothing half-applies
   B6 uploading resets: the override can be cleared back to the default

C. Not retroactive
   C1 an upload never rewrites a member that already joined
   C2 members who join AFTER it resolve through the new vocabulary
   C3 a member holding a role the vocabulary dropped keeps it, is reported
      as an orphan, and simply matches no rule

D. Federation
   D1 the authority owns the vocabulary; a peer's upload is forwarded to it
      and converges back onto every mirror
   D2 a joining guest gets the vocabulary with its grant, not one sync later
   D3 the role set rides a sync only when the peer is behind on it — never
      on the back of an ordinary message flush

E. Behaviour keyed off the role
   E1 stall warnings go to the roles the vocabulary marks stall_watch, not
      to a hardcoded "leader"
   E2 task-poll text comes from the role set, and the mesh's own policy
      body still wins over it

F. Persistence
   F1 an override survives a reload; a mesh without one writes no roles key

G. The wiring rules (`auto_link`), which ride the same document
   G1 the packaged set connects roots to roots and nothing else
   G2 a rule is an unordered pair predicate — either orientation matches
   G3 `within: tree` confines a rule to one spawn tree
   G4 a rule naming a role the vocabulary does not define is refused — the
      payoff for keeping the wiring in the document that defines the roles
   G5 a malformed rule is refused with the offending rule named
   G6 auto_link replaces wholesale, and survives `replace: true` (which is
      about the vocabulary, not the wiring)

H. Exclusive roles (at most one live holder)
   H1 the packaged leader is exclusive: a second leader join is refused
      with the current holder named, whichever join funnel it came through
   H2 a holder whose session exited does not block a successor — the check
      is liveness, not the roster
   H3 not retroactive: a dead holder keeps its role; enforcement guards
      joins, never rewrites members
   H4 the default role may not be exclusive — an upload that tries is
      refused whole
   H5 the flag rides the document round trip (to_dict / yaml / view)
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json

import pytest

from claude_launcher.daemon import mesh_policy, mesh_roles
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_mesh_graph import _dispatch_peer, _register_py_harness, _wire


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _yaml(text: str) -> dict:
    return mesh_roles.parse(text)


# --------------------------------------------------------------------------- #
# A. the vocabulary
# --------------------------------------------------------------------------- #
def test_packaged_vocabulary_resolves_the_handles_people_actually_use():
    rs = mesh_roles.resolve()

    # A1: aliases. The old table had none, so a fleet named coder1..coder5 —
    # exactly what interconnect channels are named — landed every member on
    # "member", a role no policy targeted.
    assert rs.infer("coder1") == "worker"
    assert rs.infer("dev_2") == "worker"
    assert rs.infer("engineer-b") == "worker"
    assert rs.infer("mod") == "leader"
    assert rs.infer("moderator") == "leader"
    assert rs.infer("qa3") == "reviewer"
    assert rs.infer("gatekeeper") == "specialist"
    assert rs.infer("op1") == "operator"
    # An application's one-shot analysis session (gds6 names them job-<id>).
    assert rs.infer("job-8d84811bbe45") == "analyst"
    assert rs.infer("gds-analysis-3") == "analyst"
    assert rs.get("analyst").stance and rs.get("analyst").cflow_reminder
    assert rs.get("analyst").exclusive is False

    # A2: the default is free-role — no role's powers, but free to carry out
    # the task its creator gave it (asking that creator, not the leader,
    # when unsure).
    assert rs.default == "free-role"
    assert rs.infer("alice") == "free-role"
    # It is a real role: an explicit --role lands there, and the all(stance)
    # check below would catch a default that declared no stance. The old
    # "no-role" spelling still resolves, as the alias.
    assert rs.resolve("w1", "free-role") == "free-role"
    assert rs.resolve("w1", "no-role") == "free-role"

    # A3: an explicit role is normalised, and a wrong one is refused.
    assert rs.resolve("w1", "mod") == "leader"
    assert rs.resolve("w1", "WORKER") == "worker"
    with pytest.raises(mesh_roles.RoleError):
        rs.resolve("w1", "boss")

    # Every packaged role says what it is; that text is the whole point.
    assert all(r.stance for r in rs.roles.values())


# --------------------------------------------------------------------------- #
# B. overriding
# --------------------------------------------------------------------------- #
def test_an_upload_replaces_roles_one_at_a_time():
    # B1: worker is replaced whole (its packaged aliases go with it); every
    # other packaged role is untouched.
    rs = mesh_roles.resolve(_yaml("""
        roles:
          worker:
            aliases: [hacker]
            stance: build the thing
    """))
    assert sorted(rs.roles) == [
        "analyst", "free-role", "leader", "local-sync-manager", "merger", "oneshot", "operator", "pm",
        "reviewer", "specialist", "sync-integrator", "unreal", "worker",
    ]
    assert rs.infer("hacker2") == "worker"
    assert rs.get("worker").stance == "build the thing"
    assert rs.infer("coder1") == "free-role"    # the packaged alias went away
    assert rs.get("leader").stall_watch is True  # untouched role kept whole
    assert rs.get("leader").stance

    # B2: a tombstone deletes.
    rs = mesh_roles.resolve(_yaml("roles: {specialist: null, operator: null}"))
    assert sorted(rs.roles) == [
        "analyst", "free-role", "leader", "local-sync-manager", "merger", "oneshot", "pm", "reviewer",
        "sync-integrator", "unreal", "worker",
    ]

    # B3: replace:true is the whole vocabulary.
    rs = mesh_roles.resolve(_yaml("""
        replace: true
        default: hand
        roles:
          hand: {aliases: [h], stance: do it}
          boss: {stall_watch: true, stance: decide it}
    """))
    assert sorted(rs.roles) == ["boss", "hand"]
    assert rs.default == "hand" and rs.stall_watchers() == ["boss"]
    assert rs.infer("h7") == "hand" and rs.infer("nobody") == "hand"


def test_a_bad_upload_is_refused_whole():
    # B4: one word, one role — otherwise a handle's meaning depends on dict
    # order, which is exactly the kind of bug nobody finds. The message names
    # the usual cause: a document meant as a whole vocabulary that merged.
    with pytest.raises(mesh_roles.RoleError, match="resolves to both") as exc:
        mesh_roles.resolve(_yaml("roles: {mycoder: {aliases: [coder]}}"))
    assert "replace: true" in str(exc.value)
    # ...and does NOT suggest it when the author already said so.
    with pytest.raises(mesh_roles.RoleError, match="resolves to both") as exc:
        mesh_roles.resolve(_yaml(
            "replace: true\ndefault: a\nroles: {a: {aliases: [x]}, c: {aliases: [x]}}"
        ))
    assert "replace: true" not in str(exc.value)

    # A replacing set with no default used to fail as "default role '' is not
    # defined", which describes the symptom rather than the mistake.
    with pytest.raises(mesh_roles.RoleError, match="must name its 'default:'"):
        mesh_roles.resolve(_yaml("replace: true\nroles: {a: {}}"))
    # Tombstoning the role that IS the default is caught too.
    with pytest.raises(mesh_roles.RoleError, match="not defined"):
        mesh_roles.resolve(_yaml("roles: {free-role: null}"))

    # B5: every other way to get it wrong, refused at parse/resolve rather
    # than half-applied.
    for bad, match in [
        ("roles: {worker: {stanze: x}}", "unknown key"),
        ("version: 99", "unsupported"),
        ("default: nope", "not defined"),
        ("stances: {}", "unknown top-level"),
        ("roles: {'bad name!': {}}", "invalid role name"),
        ("", "empty"),
        ("- a\n- b", "must be a mapping"),
    ]:
        with pytest.raises(mesh_roles.RoleError, match=match):
            mesh_roles.resolve(mesh_roles.parse(bad))

    # Caps are enforced, so a role set can never grow past what a sync should
    # carry.
    with pytest.raises(mesh_roles.RoleError, match="over the"):
        mesh_roles.parse({"roles": {"w": {"stance": "x" * (mesh_roles.MAX_STANCE + 1)}}})

    # A document that is unreadable even leniently (this one says 'roles' is
    # a string) is dropped with a warning, not raised — the mesh keeps working
    # on the packaged vocabulary. An unknown KEY is no longer that case; see
    # test_a_newer_daemons_document_keeps_the_roles_this_build_can_read.
    assert mesh_roles.load_override({"roles": "not a mapping"}) is None
    assert mesh_roles.load_override(None) is None


def test_a_newer_daemons_document_keeps_the_roles_this_build_can_read():
    # claunch-7leu. The role set federates, so a document reaches daemons of
    # other builds. Refusing it over one unknown key does not make the mesh
    # stricter -- load_override falls back to the PACKAGED vocabulary, so
    # every custom role stops resolving, including the ones this build reads
    # perfectly well. The unknown key is the only part it cannot honour, so
    # that is the only part it drops.
    doc = {
        "version": 1,
        "roles": {
            "sentry": {
                "aliases": ["sentry2"],
                "stance": "check things",
                "cflow_reminder_from_the_future": "not a key this build knows",
            },
            "scribe": {"stance": "build things"},
        },
    }
    loaded = mesh_roles.load_override(doc)
    assert loaded is not None, "one unknown key must not cost the vocabulary"
    rs = mesh_roles.resolve(loaded)
    # The role survives, minus the key, and the SIBLING role is untouched --
    # that sibling is what the old behaviour silently threw away.
    assert rs.roles["sentry"].stance == "check things"
    assert rs.roles["sentry"].aliases == ["sentry2"]
    assert rs.roles["scribe"].stance == "build things"
    assert "cflow_reminder_from_the_future" not in loaded["roles"]["sentry"]
    # Packaged roles the document did not mention still merge in as before.
    assert rs.canonical("lead") == "leader"

    # The same leniency reaches the nested shapes, not just a role body.
    nested = mesh_roles.load_override({
        "roles": {"w": {"stance": "x"}},
        "auto_link": {
            "rules": [{"between": [{"role": "w"}, {"tier": "root"}],
                       "unless": "a key from a newer build"}],
            "ordering": "also newer",
        },
    })
    assert nested is not None
    assert nested["auto_link"]["rules"][0]["between"][0] == {"role": "w"}

    # A LATER schema version is the same situation and is read as far as this
    # build goes; an EARLIER one has never existed, so it stays refused.
    assert mesh_roles.load_override(
        {"version": mesh_roles.SCHEMA_VERSION + 1, "roles": {"w": {"stance": "x"}}}
    ) is not None
    assert mesh_roles.load_override(
        {"version": 0, "roles": {"w": {"stance": "x"}}}
    ) is None

    # The UPLOAD path is untouched: a person typing 'stanze' still gets told,
    # because there the unknown key is a typo rather than a newer build.
    with pytest.raises(mesh_roles.RoleError, match="unknown key"):
        mesh_roles.parse({"roles": {"w": {"stanze": "x"}}})
    with pytest.raises(mesh_roles.RoleError, match="unknown top-level"):
        mesh_roles.parse({"stances": {}})
    with pytest.raises(mesh_roles.RoleError, match="unsupported"):
        mesh_roles.parse({"version": mesh_roles.SCHEMA_VERSION + 1, "roles": {}})


def test_cflow_reminder_is_a_capped_line_that_rides_the_document():
    # claunch-2l3f. It is a LINE, so it is folded to one the way task_poll is
    # — a role that wants prose wants `stance`, which the session already
    # carries. Every packaged role that has one keeps it under the cap.
    rs = mesh_roles.resolve()
    for name, role in rs.roles.items():
        assert "\n" not in role.cflow_reminder, name
        assert len(role.cflow_reminder) <= mesh_roles.MAX_CFLOW_REMINDER, name
    assert rs.get("worker").cflow_reminder, "the packaged worker carries one"

    # An upload sets it, folds it, and it survives the document round trip.
    doc = _yaml("""
        roles:
          worker:
            stance: build it
            cflow_reminder: >-
              first half
              second half
    """)
    assert doc["roles"]["worker"]["cflow_reminder"] == "first half second half"
    again = mesh_roles.resolve(mesh_roles.parse(mesh_roles.to_yaml(doc)))
    assert again.get("worker").cflow_reminder == "first half second half"
    # A role without one says nothing rather than an empty key.
    assert "cflow_reminder" not in mesh_roles.Role(name="w").to_dict()

    with pytest.raises(mesh_roles.RoleError, match="over the"):
        mesh_roles.parse({
            "roles": {
                "w": {"cflow_reminder": "x" * (mesh_roles.MAX_CFLOW_REMINDER + 1)}
            }
        })


def test_the_yaml_view_round_trips_back_into_an_upload():
    doc = _yaml("roles: {worker: {aliases: [hacker], stance: build it}}")
    again = mesh_roles.parse(mesh_roles.to_yaml(doc))
    assert again == doc
    # And the packaged set is expressible as a document too, which is what
    # `mesh roles --yaml` prints for a mesh that has no override yet.
    rendered = mesh_roles.to_yaml(mesh_roles.resolve().to_doc())
    assert mesh_roles.resolve(mesh_roles.parse(rendered)).roles.keys() == \
        mesh_roles.resolve().roles.keys()


# --------------------------------------------------------------------------- #
# C. not retroactive
# --------------------------------------------------------------------------- #
def test_uploading_a_role_set_does_not_rewrite_the_members_already_there(
    home, tmp_path
):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        for s in ("s1", "s2"):
            mgr.create(SessionDef(name=s, harness="py", cwd=str(tmp_path)))
        mm.create("m")
        await mm.join("m", "s1", handle="coder1")
        mesh = mm.get("m")
        assert mesh.members["coder1"].role == "worker"

        # Swap the vocabulary out from under a running mesh.
        await mm.set_roles("m", """
            replace: true
            default: crew
            roles:
              crew: {aliases: [coder], stance: crew stance}
              boss: {stall_watch: true, stance: boss stance}
        """)

        # C1: the member that was already there is untouched.
        assert mesh.members["coder1"].role == "worker"

        # C2: a member joining now resolves through the NEW vocabulary.
        await mm.join("m", "s2", handle="coder2")
        assert mesh.members["coder2"].role == "crew"

        # C3: the old role is reported as an orphan and matches no rule —
        # which needs no code at all, and is why this stays simple.
        view = mm.roles_view("m")
        assert view["orphans"] == ["worker"]
        assert [r["name"] for r in view["roles"]] == ["boss", "crew"]
        assert mesh.roleset.get("worker") is None
        assert mesh.roleset.stall_watchers() == ["boss"]

        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# D. federation
# --------------------------------------------------------------------------- #
def test_the_authority_owns_the_vocabulary_and_a_peer_upload_is_forwarded(
    home, tmp_path
):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mms = {
            name: MeshManager(mgr, settle=0.05, root=tmp_path / ("mesh" + name))
            for name in ("pcA", "pcB")
        }
        _wire(mms)
        for s in ("sa", "sb"):
            mgr.create(SessionDef(name=s, harness="py", cwd=str(tmp_path)))
        mms["pcA"].create("m")
        await mms["pcA"].join("m", "sa", handle="alice")
        await mms["pcB"].join(
            "m@pcA", "sb", handle="bob", code=mms["pcA"].invite("m")["code"]
        )
        a, b = mms["pcA"].get("m"), mms["pcB"].get("m")

        # D2: the grant carried the vocabulary, so the guest reads the roster
        # correctly from its first render rather than one sync later.
        assert b.roleset.default == "free-role"
        assert b.roles_version == a.roles_version

        # D1: the MIRROR uploads. It is forwarded to the authority, adopted
        # there, and pushed back out — the dashboard a user happens to have
        # open should not have to be the authority's. So a mirror reports
        # is_authority=False and is still perfectly able to edit.
        assert mms["pcB"].roles_view("m")["is_authority"] is False
        assert mms["pcA"].roles_view("m")["is_authority"] is True
        await mms["pcB"].set_roles("m", "roles: {worker: {aliases: [smith]}}")
        assert a.roles_doc is not None
        assert a.roleset.infer("smith1") == "worker"
        await mms["pcA"]._flush_guest(a, "pcB")
        assert b.roles_doc == a.roles_doc
        assert b.roles_version == a.roles_version
        assert b.roleset.infer("smith1") == "worker"

        # B6: clearing it converges too — "back to the packaged set" is a
        # change like any other, not an absent field.
        await mms["pcB"].set_roles("m", None)
        await mms["pcA"]._flush_guest(a, "pcB")
        assert a.roles_doc is None and b.roles_doc is None
        assert b.roleset.infer("coder1") == "worker"

        await mgr.shutdown_all()

    asyncio.run(run())


def test_the_role_set_rides_a_sync_only_when_the_peer_is_behind(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mms = {
            name: MeshManager(mgr, settle=0.05, root=tmp_path / ("mesh" + name))
            for name in ("pcA", "pcB")
        }
        sent: list = []

        async def call(machine, path, body):
            if path == "/peer/mesh/sync":
                sent.append(body)
            return _dispatch_peer(mms[machine], path, body)

        for name, mm in mms.items():
            mm.machine = name
            mm.peer_transport = call
            mm.relay_connected = lambda: True
        for s in ("sa", "sb"):
            mgr.create(SessionDef(name=s, harness="py", cwd=str(tmp_path)))
        mms["pcA"].create("m")
        await mms["pcA"].join("m", "sa", handle="alice")
        await mms["pcB"].join(
            "m@pcA", "sb", handle="bob", code=mms["pcA"].invite("m")["code"]
        )
        a = mms["pcA"].get("m")

        # D3: ordinary traffic must not drag the stance prose along with it.
        sent.clear()
        for i in range(3):
            await mms["pcA"].send("m", "alice", ["bob"], f"hello {i}")
            await mms["pcA"]._flush_guest(a, "pcB")
        assert sent, "no sync happened, so the assertion below proves nothing"
        assert not any("roles" in body for body in sent)

        # Only a real change carries it, and only once.
        sent.clear()
        await mms["pcA"].set_roles("m", "roles: {worker: {aliases: [smith]}}")
        await mms["pcA"]._flush_guest(a, "pcB")
        assert sum("roles" in body for body in sent) == 1

        sent.clear()
        await mms["pcA"].send("m", "alice", ["bob"], "after")
        await mms["pcA"]._flush_guest(a, "pcB")
        assert not any("roles" in body for body in sent)

        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# E. behaviour keyed off the role
# --------------------------------------------------------------------------- #
def test_stall_warnings_follow_the_vocabulary_not_a_hardcoded_leader(
    home, tmp_path
):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        for s in ("s1", "s2"):
            mgr.create(SessionDef(name=s, harness="py", cwd=str(tmp_path)))
        mm.create("m")
        mesh = mm.get("m")

        # A mesh that names its lead role something else still gets warned.
        await mm.set_roles("m", """
            replace: true
            default: crew
            roles:
              crew: {stance: do the work}
              captain: {stall_watch: true, stance: steer}
        """)
        await mm.join("m", "s1", handle="captain1")
        await mm.join("m", "s2", handle="crew1")
        assert mesh.members["captain1"].role == "captain"
        assert mesh.roleset.stall_watchers() == ["captain"]

        # E1: the tick's recipient list is derived, not literal.
        watching = set(mesh.roleset.stall_watchers())
        assert sorted(
            h for h, m in mesh.members.items() if m.role in watching
        ) == ["captain1"]

        await mgr.shutdown_all()

    asyncio.run(run())


def test_task_poll_text_comes_from_the_role_then_the_policy_override(
    home, tmp_path
):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        mm.create("m")
        mesh = mm.get("m")
        tp = mesh.policy["task_poll"]

        # E2: with nothing set here, the text is the ROLE's — so a mesh that
        # defines its own roles gets matching bodies without a second edit.
        assert tp["bodies"] == {}
        body = mesh_policy.task_poll_body(mesh, tp, "worker")
        assert body == mesh.roleset.get("worker").task_poll
        assert "ask the leader to assign one" in body

        # A role with no task_poll of its own falls back to the generic line.
        assert "work for a reviewer" in mesh_policy.task_poll_body(
            mesh, tp, "reviewer"
        )
        # As does a role the vocabulary no longer has.
        assert "work for a ghost" in mesh_policy.task_poll_body(mesh, tp, "ghost")

        # The mesh's own policy body still wins — it is the more specific edit.
        mm.set_policy("m", {"task_poll": {"bodies": {"worker": "pull a task"}}})
        assert mesh_policy.task_poll_body(
            mesh, mesh.policy["task_poll"], "worker"
        ) == "pull a task"

        await mgr.shutdown_all()

    asyncio.run(run())


def test_the_join_briefing_pastes_and_names_every_local_stance(
    home, tmp_path
):
    """Every harness receives the same text+id opening and recall path."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
        mm.create("m")
        mesh = mm.get("m")
        await mm.join("m", "s1", handle="coder1")
        member = mesh.members["coder1"]

        # The prose and its pointer to the current definition arrive together.
        lines = mm._stance_lines(mesh, member)
        assert "stance: run 'claunch mesh stance m' now" in lines
        assert "You are a PRODUCER" in lines
        assert "binding [text id:" in lines

        # A legacy SessionDef role no longer changes the delivery.
        held = mgr.get("s1")
        held.sdef = replace(held.sdef, role="worker")
        legacy = mm._stance_lines(mesh, member)
        assert legacy == lines

        # A long uploaded stance is capped in the briefing while its id and
        # rebrief/recall route still name the whole current text.
        await mm.set_roles("m", {"roles": {"worker": {"stance": "x" * 5000}}})
        pasted = mm._stance_lines(mesh, member)
        assert "xxx" in pasted and "[...]" in pasted
        assert len(pasted) < 5000

        # A role with no stance adds nothing at all, rather than pointing at
        # a command that would print nothing.
        await mm.set_roles("m", {"roles": {"worker": {}}})
        assert mm._stance_lines(mesh, member) == ""

        await mgr.shutdown_all()

    asyncio.run(run())


def test_the_http_surface_uploads_reads_and_resets_the_role_set(home, tmp_path):
    """The surface the CLI and the web panel both drive."""
    _register_py_harness()
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        auth = {"Authorization": "Bearer sekrit"}
        try:
            await client.post("/api/mesh", json={"name": "web"}, headers=auth)
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(tmp_path)))
            resp = await client.post(
                "/api/mesh/web/members",
                json={"session": "w1", "handle": "coder1"}, headers=auth,
            )
            assert (await resp.json())["role"] == "worker"

            resp = await client.get("/api/mesh/web/roles", headers=auth)
            doc = await resp.json()
            assert resp.status == 200 and doc["custom"] is False
            assert doc["default"] == "free-role"
            assert [r["name"] for r in doc["roles"]] == [
                "analyst", "free-role", "leader", "local-sync-manager", "merger", "oneshot",
                "operator", "pm", "reviewer", "specialist", "sync-integrator", "unreal", "worker",
            ]
            # The roster is where the vocabulary meets reality.
            assert next(
                r for r in doc["roles"] if r["name"] == "worker"
            )["members"] == ["w1"]  # claunch-exo1o: handle 'coder1' is dropped
            # What --yaml prints is what --file takes back.
            assert "aliases" in doc["yaml"]

            resp = await client.put(
                "/api/mesh/web/roles",
                json={"yaml": "roles: {worker: {aliases: [smith]}}"},
                headers=auth,
            )
            doc = await resp.json()
            assert resp.status == 200 and doc["custom"] is True
            assert mm.get("web").roleset.infer("smith2") == "worker"

            # A bad upload is a 400 that names the problem, and changes nothing.
            before = mm.get("web").roles_version
            resp = await client.put(
                "/api/mesh/web/roles", json={"yaml": "roles: {w: {stanze: 1}}"},
                headers=auth,
            )
            assert resp.status == 400
            assert "unknown key" in (await resp.json())["error"]
            assert mm.get("web").roles_version == before

            # An emptied editor means reset, not "a set with no roles".
            resp = await client.put(
                "/api/mesh/web/roles", json={"yaml": "   "}, headers=auth
            )
            assert resp.status == 200 and (await resp.json())["custom"] is False
            assert mm.get("web").roles_doc is None

            # The mesh view carries the summary, never the stance prose — the
            # dashboard polls it every 2 seconds.
            resp = await client.get("/api/mesh/web", headers=auth)
            summary = (await resp.json())["roles"]
            assert summary["names"] and "stance" not in str(summary)
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# F. persistence
# --------------------------------------------------------------------------- #
def test_an_override_survives_a_reload_and_costs_nothing_when_unused(
    home, tmp_path
):
    _register_py_harness()

    async def run():
        mgr = _manager()
        root = tmp_path / "mesh"
        mm = MeshManager(mgr, settle=0.05, root=root)
        mm.create("plain")
        mm.create("custom")
        await mm.set_roles("custom", "roles: {worker: {aliases: [smith]}}")

        # F1: a mesh that never touches this writes no roles key at all, so
        # mesh.json stays exactly as small as it always was.
        plain_doc = json.loads((root / "plain" / "mesh.json").read_text("utf-8"))
        assert "roles" not in plain_doc and "roles_version" not in plain_doc

        fresh = MeshManager(mgr, settle=0.05, root=root)
        fresh.load_all()
        assert fresh.get("plain").roles_doc is None
        assert fresh.get("plain").roleset.infer("coder1") == "worker"
        reloaded = fresh.get("custom")
        assert reloaded.roles_doc is not None
        assert reloaded.roles_version == mm.get("custom").roles_version
        assert reloaded.roleset.infer("smith1") == "worker"

        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# G. the wiring rules
#
# Pure document tests: these ask what the rules MEAN, not what a join does
# with them (that is tests/test_member_graph.py). No sessions, no mesh —
# `resolve` and `decide` are the whole surface.
# --------------------------------------------------------------------------- #
def _facts(role, tier, root):
    return mesh_roles.LinkFacts(role=role, tier=tier, root=root)


def test_the_packaged_rules_connect_roots_and_every_reviewer_to_every_worker():
    """G1: the two standing rules, and the pairs they deliberately leave out.

    The reviewer rule is what makes a shipped workflow's reviewer gate able
    to fire at all: `improv-worker` delegates its review to `{role: reviewer}`
    and `cflow/responders.py` resolves that against the member graph, so
    without a rule the declaration could only ever match where somebody had
    hand-wired that exact pair.
    """
    auto = mesh_roles.resolve().auto_link
    lead, other = _facts("leader", 0, "lead"), _facts("reviewer", 0, "other")
    child = _facts("worker", 1, "lead")
    assert auto.decide(lead, other) is True
    assert auto.decide(lead, child) is False       # the JOIN adds this one
    assert auto.decide(child, _facts("worker", 1, "other")) is False

    # a reviewer reaches a worker across spawn trees and down any depth --
    # `within: any`, because a reviewer is normally a root or a sibling while
    # the workers hang off their own parents
    deep = _facts("worker", 5, "elsewhere")
    assert auto.decide(deep, _facts("reviewer", 0, "here")) is True
    assert auto.decide(_facts("reviewer", 2, "a"), _facts("worker", 3, "b")) is True
    # ...and it is the pair that is named, not the role alone
    assert auto.decide(
        _facts("reviewer", 1, "a"), _facts("reviewer", 1, "b")
    ) is False
    assert auto.decide(_facts("worker", 1, "a"), _facts("leader", 2, "b")) is False

    # free-role (the packaged default) matches no ROLE rule: the reviewer
    # rule names only worker/reviewer, so an unlabelled member is handed no
    # extra edge by a rule — its connections are the parent edge a join
    # always makes, and the root rule below when it is a root.
    assert auto.decide(
        _facts("free-role", 1, "a"), _facts("reviewer", 2, "b")
    ) is False
    assert auto.decide(
        _facts("free-role", 1, "a"), _facts("worker", 3, "b")
    ) is False
    # ...while two free-role ROOTS still reach each other, like any roots.
    assert auto.decide(
        _facts("free-role", 0, "a"), _facts("free-role", 0, "b")
    ) is True


def test_a_packaged_rule_this_vocabulary_cannot_express_is_dropped_not_refused():
    """G7: the other half of G4. A rule the UPLOAD wrote naming a role it did
    not define is its author's mistake and refuses the document. A packaged
    rule that merely rode in, because the upload said nothing about wiring,
    has no such author -- refusing there would reject a mesh for a default it
    never wrote, and would quietly make `replace: true` about the wiring too.
    """
    kept = mesh_roles.resolve(mesh_roles.parse(
        "replace: true\ndefault: crew\nroles: {boss: {}, crew: {}}\n"
    )).auto_link
    # the tier rule survives -- it names no role, so every vocabulary has it
    assert kept.decide(_facts("boss", 0, "a"), _facts("crew", 0, "b")) is True
    # ...and the reviewer/worker rule is simply not there to match anything
    assert kept.decide(_facts("crew", 1, "a"), _facts("boss", 2, "b")) is False
    assert len(kept.rules) == 1

    # deleting one END of the packaged rule drops it the same way, and the
    # roles left over keep the rest of the vocabulary
    trimmed = mesh_roles.resolve(mesh_roles.parse("roles: {worker: null}\n"))
    assert "reviewer" in trimmed.roles and "worker" not in trimmed.roles
    assert len(trimmed.auto_link.rules) == 1
    # ...while the SAME rule, stated by the upload that deleted the role, is
    # still refused -- that is G4, and this leniency does not reach it
    with pytest.raises(mesh_roles.RoleError, match="worker"):
        mesh_roles.resolve(mesh_roles.parse(
            "auto_link: {rules: [{between: [{role: worker}, {}]}]}\n"
            "roles: {worker: null}\n"
        ))


def test_a_rule_matches_a_pair_in_either_orientation():
    """G2: a rule is a predicate over a pair, not an instruction to whoever
    joined second — otherwise the wiring would depend on the order a fleet
    happens to come up in."""
    auto = mesh_roles.resolve(mesh_roles.parse(
        "auto_link: {rules: [{between: [{role: worker}, {role: reviewer}]}]}"
    )).auto_link
    w, r = _facts("worker", 1, "lead"), _facts("reviewer", 2, "lead")
    assert auto.decide(w, r) is True
    assert auto.decide(r, w) is True
    assert auto.decide(w, _facts("worker", 1, "lead")) is False


def test_within_tree_confines_a_rule_to_one_fleet():
    auto = mesh_roles.resolve(mesh_roles.parse(
        "auto_link: {rules: [{between: [{role: worker}, {role: reviewer}], "
        "within: tree}]}"
    )).auto_link
    w = _facts("worker", 1, "leadA")
    # G3
    assert auto.decide(w, _facts("reviewer", 1, "leadA")) is True
    assert auto.decide(w, _facts("reviewer", 1, "leadB")) is False


def test_a_rule_naming_an_undefined_role_is_refused():
    """G4: the reason the wiring lives in the role-set document. Deleting a
    role while a rule still names it is caught here rather than becoming a
    rule that quietly matches nothing for the rest of the mesh's life."""
    with pytest.raises(mesh_roles.RoleError) as exc:
        mesh_roles.resolve(mesh_roles.parse(
            "auto_link: {rules: [{between: [{role: worker}, {}]}]}\n"
            "roles: {worker: null}\n"
        ))
    assert "worker" in str(exc.value)
    # ...and an alias resolves like a handle does, so `coder` is `worker`
    auto = mesh_roles.resolve(mesh_roles.parse(
        "auto_link: {rules: [{between: [{role: coder}, {}]}]}"
    )).auto_link
    assert auto.decide(_facts("worker", 3, "x"), _facts("leader", 0, "y")) is True


@pytest.mark.parametrize("doc, needle", [
    ("auto_link: {rules: [{between: [{}]}]}", "exactly two"),
    ("auto_link: {rules: [{between: [{tier: leaf}, {}]}]}", "'root'"),
    ("auto_link: {rules: [{between: [{}, {}], within: sometimes}]}", "within"),
    ("auto_link: {rules: [{beteen: []}]}", "unknown key"),
    ("auto_link: {rules: [{between: [{}, {}]}, {between: [{rank: 1}, {}]}]}",
     "rule 2"),
])
def test_a_malformed_rule_is_refused_and_named(doc, needle):
    # G5: the rule's ORDINAL is in the message — a document with a dozen of
    # them is unusable if the error only says one of them is wrong.
    with pytest.raises(mesh_roles.RoleError) as exc:
        mesh_roles.parse(doc)
    assert needle in str(exc.value)


def test_auto_link_replaces_wholesale_and_outlives_replace():
    """G6: a rule list has no key to merge on, so an upload's rules are the
    rules. But `replace:` is about the VOCABULARY — a mesh bringing its own
    role names does not also, silently, stop connecting its roots."""
    empty = mesh_roles.resolve(mesh_roles.parse("auto_link: {rules: []}")).auto_link
    assert empty.decide(_facts("leader", 0, "a"), _facts("leader", 0, "b")) is False

    kept = mesh_roles.resolve(mesh_roles.parse(
        "replace: true\ndefault: hand\nroles: {hand: {}}\n"
    )).auto_link
    assert kept.decide(_facts("hand", 0, "a"), _facts("hand", 0, "b")) is True


# --------------------------------------------------------------------------- #
# H. exclusive roles
# --------------------------------------------------------------------------- #
def test_a_second_live_leader_is_refused_and_the_holder_named(home, tmp_path):
    """H1/H2/H3: the packaged leader is exclusive per mesh — against the
    LIVING roster, not the historical one."""
    _register_py_harness()

    async def run():
        from claude_launcher.daemon.mesh import MeshConflict

        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        for s in ("s1", "s2", "s3"):
            mgr.create(SessionDef(name=s, harness="py", cwd=str(tmp_path)))
        mm.create("m")
        await mm.join("m", "s1", handle="lead1")
        mesh = mm.get("m")
        assert mesh.members["lead1"].role == "leader"

        # H1: a second live leader is refused, whichever spelling asks —
        # the alias, the leading word, or an explicit --role.
        with pytest.raises(MeshConflict) as exc:
            await mm.join("m", "s2", handle="mod2")
        assert "lead1" in str(exc.value)
        with pytest.raises(MeshConflict):
            await mm.join("m", "s2", handle="anything", role="leader")

        # The refusal is about that role only: the same session joins fine
        # under a non-exclusive one.
        await mm.join("m", "s2", handle="worker2")
        assert mesh.members["worker2"].role == "worker"

        # H2: succession. The holder's session dies; the next leader join
        # goes through, because the check reads liveness rather than roster.
        # `exited` flips on the PTY's EOF, not on the kill call — wait for it.
        mgr.kill("s1", force=True)
        for _ in range(100):
            if mgr.get("s1").exited:
                break
            await asyncio.sleep(0.05)
        assert mgr.get("s1").exited
        await mm.join("m", "s3", handle="lead3")
        assert mesh.members["lead3"].role == "leader"

        # H3: the dead holder was not rewritten — the roster now holds two
        # leader records, one dead. Enforcement guards joins, not history.
        assert mesh.members["lead1"].role == "leader"

        await mgr.shutdown_all()

    asyncio.run(run())


def test_an_exclusive_default_role_is_refused_whole():
    # H4: the default is what an unlabelled handle falls into; an exclusive
    # default would refuse the second plain join of the mesh's life.
    with pytest.raises(mesh_roles.RoleError) as exc:
        mesh_roles.resolve(mesh_roles.parse(
            "replace: true\ndefault: boss\n"
            "roles: {boss: {exclusive: true}, crew: {}}\n"
        ))
    assert "exclusive" in str(exc.value)

    # ...but a non-default exclusive role in the same shape is fine.
    rs = mesh_roles.resolve(mesh_roles.parse(
        "replace: true\ndefault: crew\n"
        "roles: {boss: {exclusive: true}, crew: {}}\n"
    ))
    assert rs.roles["boss"].exclusive is True
    assert rs.roles["crew"].exclusive is False


def test_exclusive_rides_the_document_round_trip(home, tmp_path):
    # H5: to_dict keeps the flag, the YAML view re-parses to the same set,
    # and the HTTP-facing roles_view reports it per role.
    rs = mesh_roles.resolve()
    assert rs.roles["leader"].exclusive is True
    assert rs.roles["worker"].exclusive is False
    doc = rs.to_doc()
    assert doc["roles"]["leader"]["exclusive"] is True
    assert "exclusive" not in doc["roles"]["worker"]
    again = mesh_roles.resolve(mesh_roles.parse(mesh_roles.to_yaml(doc)))
    assert again.roles["leader"].exclusive is True

    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
        mm.create("m")
        await mm.join("m", "s1", handle="lead1")
        view = mm.roles_view("m")
        by_name = {r["name"]: r for r in view["roles"]}
        assert by_name["leader"]["exclusive"] is True
        assert by_name["worker"]["exclusive"] is False
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# lossless round trip (claunch-k3vu)
# --------------------------------------------------------------------------- #

def test_a_lenient_parse_records_what_it_dropped_on_the_document():
    # claunch-k3vu. The log line reaches an operator's terminal once; the
    # YAML they download later reaches them never. The dropped keys ride the
    # stored document itself, so the loss is visible at every export.
    doc = {
        "version": 1,
        "roles": {
            "sentry": {"stance": "check", "future_thing": 1},
            "scribe": {"stance": "build"},
        },
    }
    loaded = mesh_roles.load_override(doc)
    rows = loaded["x-dropped-keys"]
    assert {"path": "role 'sentry'", "keys": ["future_thing"]} in rows
    # A downgrade of the version number is part of the same loss.
    future = mesh_roles.load_override({
        "version": 99, "roles": {"sentry": {"stance": "check"}},
    })
    assert {"path": "version", "keys": ["99"]} in future["x-dropped-keys"]


def test_a_clean_document_carries_no_loss_record():
    loaded = mesh_roles.load_override({"roles": {"sentry": {"stance": "x"}}})
    assert "x-dropped-keys" not in loaded
    assert "x-dropped-keys" not in mesh_roles.parse(mesh_roles.DEFAULT_YAML)


def test_the_lossy_copy_announces_itself_in_its_yaml():
    doc = mesh_roles.load_override({
        "roles": {"sentry": {"stance": "x", "future_thing": 1}},
    })
    text = mesh_roles.to_yaml(doc)
    assert text.startswith("# LOSSY COPY")
    assert "x-dropped-keys" in text
    # A clean copy carries no banner.
    clean = mesh_roles.to_yaml({"version": 1, "roles": {}})
    assert not clean.startswith("#")


def test_reuploading_a_lossy_copy_warns_and_does_not_keep_stale_notes():
    # claunch-k3vu. The federation gap: an operator downloads the lossy YAML,
    # tweaks one line, uploads it back — and the newer daemon's fields are
    # gone for good. This build cannot bring them back; it must not stay
    # quiet about it either. The upload (strict) is accepted — the copy has
    # no keys THIS build rejects — but the carried record is consumed with a
    # warning, not stored as if it described this build.
    doc = mesh_roles.load_override({
        "roles": {"sentry": {"stance": "x", "future_thing": 1}},
    })
    text = mesh_roles.to_yaml(doc)
    uploaded = mesh_roles.parse(text)  # strict — the upload path
    assert "x-dropped-keys" not in uploaded
    assert "future_thing" not in (uploaded["roles"]["sentry"] or {})
    # A lenient side (federation) re-records what IT dropped, and only that.
    again = mesh_roles.parse(text, lenient=True)
    own = again.get("x-dropped-keys") or []
    assert all("future_thing" not in str(row) for row in own)


def test_roles_view_flags_a_lossy_vocabulary(home, tmp_path):
    import copy as _copy

    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
        mm.create("m")
        await mm.join("m", "s1", handle="lead1")
        assert mm.roles_view("m")["lossy"] is False
        lossy = mm.roles_view("m").copy()
        doc = mm.roles_view("m")["yaml"]
        parsed = mesh_roles.parse(doc, lenient=True, dropped=[])
        parsed["x-dropped-keys"] = [
            {"path": "role 'worker'", "keys": ["future_thing"]}
        ]
        mesh = mm.get("m")
        mesh.set_roles_doc(parsed)
        lossy = mm.roles_view("m")
        assert lossy["lossy"] is True
        assert lossy["yaml"].startswith("# LOSSY COPY")
        await mgr.shutdown_all()

    asyncio.run(run())
