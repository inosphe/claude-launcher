"""An agent's request for a session, gated on a person (claunch-iw5i8.15).

The user's decisions (thread th-d9e343, 2026-10-18):

1. a request for a new session waits 5 minutes; no answer counts as approval;
2. a request to resume an exited session waits 5 minutes; no answer means it
   is NOT resumed and a new session is asked for instead;
5. the card's answers are approve / manual / reject, with the time left and
   an extension.

What these pin:

* filing creates nothing; approve creates through the create path and tells
  the asker the new name; a failed create settles ``failed``;
* reject creates nothing; manual leaves the request pending with the clock
  paused (claunch-uzo40), the form's create links its session back and ends
  it, and approve / reject / withdraw still answer a held request;
  the deadline counts as approval;
* extend moves the deadline out and keeps the request pending, as often as
  pressed;
* resume: approve respawns; "spawn instead" and the deadline file the
  fallback as a spawn request and leave the target exited; reject does
  neither; a target back by other means closes it as moot;
* pending requests survive a daemon restart and are re-armed with a grace;
* the HTTP routes carry all of it.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest

from claude_launcher.daemon import spawn_gate
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

AUTH = {"Authorization": "Bearer sekrit"}
SPEC = {"profile": "p", "project": "alpha", "task": "do the thing",
        "workflow": "improv-worker-v2", "worktree": ""}


class _FakeSession:
    def __init__(self, name: str, *, exited: bool = False):
        self.sdef = SessionDef(name=name, harness="py", cwd=f"/w/{name}")
        self.created_at = "2020-01-01T00:00:00+00:00"
        self.exited = exited
        self.exit_code = 0 if exited else None
        self.pid = None
        self.last_output_at = None
        self.last_visited_at = None
        self.last_input_at = None
        self.exited_at = "2026-10-18T00:00:00+00:00" if exited else None
        self.archived_at = None
        self.held_at = None
        self.delivered = []

    def status(self):
        return "exited" if self.exited else "idle"

    def delivery_held(self):
        return False

    def queue_delivery(self, message):
        self.delivered.append(message)
        return True

    async def shutdown(self):
        self.exited = True


def _manager(*sessions) -> SessionManager:
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    for i, session in enumerate(sessions):
        session.created_at = "2020-01-01T00:00:%02d+00:00" % i
        mgr._sessions[session.sdef.name] = session
    return mgr


class _World:
    def __init__(self, tmp_path, *, timeout=spawn_gate.GATE_TIMEOUT, fail="", path=True):
        self.mgr = _manager(_FakeSession("op"), _FakeSession("old", exited=True))
        self.created = []
        self.respawned = []
        self.notes = []
        self.settled = []
        self.fail = fail

        async def create(spec, asker, record):
            self.created.append((spec, asker, record["id"]))
            if self.fail:
                return 400, {"error": self.fail}
            return 201, {"name": f"new{len(self.created)}"}

        async def respawn_async(name):
            self.respawned.append(name)
            self.mgr._sessions[name].exited = False

        self.mgr.respawn_async = respawn_async
        self.path = tmp_path / spawn_gate.FILE if path else None
        self.gate = spawn_gate.SpawnGate(
            manager=self.mgr, path=self.path, create=create, timeout=timeout,
            notify=lambda name, message: self.notes.append((name, message)) or True,
            on_settle=self.settled.append)


def _spawn(world, **kw):
    return world.gate.submit_spawn(session="op", spec=dict(SPEC), reason="no one does it",
                                   basis={"operator": "abc"}, **kw)


# --------------------------------------------------------------------------- #
# spawn
# --------------------------------------------------------------------------- #
def test_filing_creates_nothing_and_sets_a_five_minute_deadline(home, tmp_path):
    world = _World(tmp_path)
    record = _spawn(world)
    assert record["status"] == "pending" and record["kind"] == "spawn"
    asked = datetime.fromisoformat(record["requested_at"])
    assert datetime.fromisoformat(record["deadline"]) - asked == timedelta(seconds=300)
    assert world.created == [] and world.notes == []


def test_the_deadline_keeps_the_fraction_of_a_sub_second_timeout(home, tmp_path,
                                                                 monkeypatch):
    """A timeout below a second is honored to the millisecond (claunch-wkju9).

    The clock is pinned to a whole second and the gate's timeout is 2.5 s, so
    a seconds-truncated deadline is 2.0 s away (red) and a millisecond one is
    exactly 2.5 s (green), wherever in the second the run lands.
    """
    from datetime import datetime, timezone

    fixed = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(spawn_gate, "_now", lambda: fixed)
    world = _World(tmp_path, timeout=2.5)
    record = _spawn(world)
    asked = datetime.fromisoformat(record["requested_at"])
    deadline = datetime.fromisoformat(record["deadline"])
    assert (deadline - asked).total_seconds() >= 2.5 - 0.05, (
        "the deadline lost the gate's 2.5 s timeout: "
        f"requested {record['requested_at']}, deadline {record['deadline']}")


@pytest.mark.parametrize("spec,reason", [({}, "r"), (SPEC, ""), (SPEC, "   ")])
def test_a_request_needs_a_spec_and_a_reason(home, tmp_path, spec, reason):
    world = _World(tmp_path)
    with pytest.raises(spawn_gate.GateRefused) as err:
        world.gate.submit_spawn(session="op", spec=spec, reason=reason)
    assert err.value.status == 400


def test_approve_creates_and_tells_the_asker(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    record = asyncio.run(world.gate.approve(rid, decided_by="web"))
    assert record["status"] == "approved" and record["created"] == "new1"
    assert world.created == [(SPEC, "op", rid)]
    assert world.notes and world.notes[0][0] == "op" and "new1" in world.notes[0][1]
    assert [r["id"] for r in world.settled] == [rid]
    with pytest.raises(spawn_gate.GateRefused):
        asyncio.run(world.gate.approve(rid))   # nothing pending any more
    assert len(world.created) == 1


def test_a_failed_create_is_reported_as_failed(home, tmp_path):
    world = _World(tmp_path, fail="a session needs profile")
    rid = _spawn(world)["id"]
    record = asyncio.run(world.gate.approve(rid))
    assert record["status"] == "failed" and record["error"] == "a session needs profile"
    assert "create failed" in world.notes[0][1]


def test_a_failed_create_can_be_retried(home, tmp_path):
    """claunch-kt9tq: a failed create is not final -- Retry creates again."""
    world = _World(tmp_path, fail="no session named 's7073'")
    rid = _spawn(world)["id"]
    asyncio.run(world.gate.approve(rid))
    again = asyncio.run(world.gate.retry(rid))
    assert again["status"] == "failed" and len(world.created) == 2
    assert [f["error"] for f in again["failures"]] == ["no session named 's7073'"]
    world.fail = ""
    done = asyncio.run(world.gate.retry(rid))
    assert done["status"] == "approved" and done["created"] == "new3"
    assert "error" not in done and len(done["failures"]) == 2
    assert "new3" in world.notes[-1][1]
    with pytest.raises(spawn_gate.GateRefused) as err:
        asyncio.run(world.gate.retry(rid))     # only a failed request retries
    assert err.value.status == 409


def test_a_retry_creates_where_the_failed_create_aimed(home, tmp_path):
    """A root ask the deadline made as the asker's child is retried as one."""
    world = _World(tmp_path, fail="boom")
    rid = _spawn(world, child_spec={"task": "as a child"})["id"]
    row = world.gate.records[rid]
    asyncio.run(world.gate._create_from(row, "timeout", as_child=True,
                                        setup=spawn_gate.SETUP_AGENT))
    world.fail = ""
    done = asyncio.run(world.gate.retry(rid))
    assert done["created_as"] == "child" and world.created[-1][0] == {"task": "as a child"}


def test_a_failed_create_can_be_taken_over_by_hand(home, tmp_path):
    """Manual on a failed request reopens it held; the form links back."""
    world = _World(tmp_path, fail="boom")
    rid = _spawn(world)["id"]
    asyncio.run(world.gate.approve(rid))
    held = world.gate.manual(rid)
    assert held["status"] == "pending" and held["hold"] == "manual"
    assert "error" not in held and held["failures"][0]["error"] == "boom"
    assert "taken over by hand" in world.notes[-1][1]
    linked = world.gate.link(rid, "by-hand", "root")
    assert linked["status"] == "approved" and linked["created"] == "by-hand"


def test_a_failed_resume_can_be_retried_or_spawned_instead(home, tmp_path):
    world = _World(tmp_path)

    async def broken(name):
        raise RuntimeError("pty gone")

    good = world.mgr.respawn_async
    world.mgr.respawn_async = broken
    rid = _resume(world)["id"]
    assert asyncio.run(world.gate.approve(rid))["status"] == "failed"
    assert asyncio.run(world.gate.retry(rid))["status"] == "failed"
    world.mgr.respawn_async = good
    assert asyncio.run(world.gate.retry(rid))["status"] == "approved"

    world.mgr._sessions["old"].exited = True
    world.mgr.respawn_async = broken
    two = _resume(world)["id"]
    asyncio.run(world.gate.approve(two))
    with pytest.raises(spawn_gate.GateRefused):
        world.gate.manual(two)                 # manual is for spawn requests
    moved = world.gate.spawn_instead(two)
    assert moved["status"] == "spawned" and world.gate.get(moved["followup"])["kind"] == "spawn"


def test_a_retried_resume_whose_target_came_back_is_moot(home, tmp_path):
    # Review of claunch-kt9tq: the target was relaunched by hand after its
    # resume failed, and Retry answered 409 "no pending spawn request" because
    # approve() reconciled the reopened row moot under it.
    world = _World(tmp_path)

    async def broken(name):
        raise RuntimeError("pty gone")

    world.mgr.respawn_async = broken
    rid = _resume(world)["id"]
    assert asyncio.run(world.gate.approve(rid))["status"] == "failed"
    world.mgr._sessions["old"].exited = False          # back by another hand
    record = asyncio.run(world.gate.retry(rid))
    assert record["status"] == "moot" and "running again" in record["note"]
    assert world.gate.get(rid)["status"] == "moot"


def test_a_failed_request_can_be_rejected(home, tmp_path):
    # A failed request waits on the person until it is retried, taken by hand
    # or dropped (claunch-kt9tq); Reject is the drop.
    world = _World(tmp_path, fail="no session named 's7073'")
    rid = _spawn(world)["id"]
    assert asyncio.run(world.gate.approve(rid))["status"] == "failed"
    record = world.gate.reject(rid)
    assert record["status"] == "rejected" and len(record["failures"]) == 1
    with pytest.raises(spawn_gate.GateRefused):
        world.gate.reject(rid)                 # settled now: nothing to drop


def test_reject_creates_nothing(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    assert world.gate.reject(rid)["status"] == "rejected"
    assert world.created == [] and "rejected" in world.notes[0][1]


def test_model_permission_timeout_cancels_and_allows_corrected_retry(home, tmp_path):
    world = _World(tmp_path)
    row = world.gate.submit_spawn(session="op", spec=SPEC, reason="work",
                                  permission_reason="The default model requires approval.")
    result = asyncio.run(world.gate.expire(row["id"]))
    assert result["status"] == "expired"
    assert not world.created
    note = world.notes[0][1]
    # Everything this sentence offers has to work under spawn.DEFAULTS, and
    # under those the model gate is shut: a retry naming small or large ends
    # in SpawnDenied (claunch-1x549.2; test_spawn_api measures that path). So
    # the sentence offers the person's approval, and names the key for
    # whoever wants the other route.
    # The sentence starts a new clause, so it is capitalised: match the middle
    # of the phrase, not its first word (an earlier version of this test read
    # "ask the person" and went red on the real wording, claunch-1x549.1).
    assert "person to approve the original request" in note
    assert "spawn.allow_args" in note
    assert "small or large" not in note


def test_model_permission_timeout_spells_out_the_retry_when_models_are_open(home, tmp_path):
    # claunch-ie4cv: agents told only "needs approval" sat on the cancellation.
    # With spawn.allow_args open the block names the corrected request -- the
    # same fields plus model large/small -- and says it is not a duplicate.
    from claude_launcher import store
    store.update(lambda doc: doc.update({"spawn": {"allow_args": True}}))
    world = _World(tmp_path)
    row = world.gate.submit_spawn(session="op", spec=SPEC, reason="work",
                                  scope=spawn_gate.CHILD,
                                  permission_reason="The default model requires approval.")
    asyncio.run(world.gate.expire(row["id"]))
    note = world.notes[0][1]
    assert "cancelled" in note
    assert "call spawn again with the same fields plus 'model'" in note
    assert "'large'" in note and "'small'" in note
    assert "not a duplicate" in note
    assert "spawn.allow_args" not in note


def test_model_retry_hint_drops_root_when_models_are_open(home):
    from claude_launcher import store
    store.update(lambda doc: doc.update({"spawn": {"allow_args": True}}))
    hint = spawn_gate.model_retry_hint(spawn_gate.ROOT)
    assert "WITHOUT 'root'" in hint and "'large'" in hint


def test_model_retry_hint_offers_only_approval_when_models_are_shut(home):
    hint = spawn_gate.model_retry_hint(spawn_gate.CHILD)
    assert "person to approve the original request" in hint
    assert "spawn.allow_args" in hint
    assert "call spawn again" not in hint


def test_model_permission_person_can_approve(home, tmp_path):
    world = _World(tmp_path)
    row = world.gate.submit_spawn(session="op", spec=SPEC, reason="work",
                                  permission_reason="The default model requires approval.")
    result = asyncio.run(world.gate.approve(row["id"]))
    assert result["status"] == "approved"
    assert len(world.created) == 1


@pytest.mark.parametrize("model,allowed", [
    (None, False), ("default", False), ("xlarge", False),
    ("small", True), ("large", True), ("unknown-model", False),
])
def test_spawn_model_permission_presets(home, model, allowed):
    from claude_launcher.daemon.api import _spawn_model_permission
    manager = _manager(_FakeSession("op"))
    assert bool(_spawn_model_permission(manager, "op", {"model": model})) is not allowed


@pytest.mark.parametrize("body", [
    {},                                       # the s7388 request: no model key
    {"handle": "worker-x", "role": "worker"},
    {"model": None},
    {"model": ""},
])
def test_a_request_naming_no_model_is_blocked_though_the_parent_is_fable(home, body):
    """The reported shape (claunch-1x549): a spawn body with no ``model`` key
    inherits the parent's selection at create time (``spawn.validate``:
    ``child["model"] = parent.get("model")``). With a fable parent that is an
    xlarge session nobody chose. The empty-model branch covers it — this test
    names that branch, so deleting the inheritance path's guard goes red."""
    from claude_launcher.daemon.api import _spawn_model_permission
    manager = _manager(_FakeSession("op"))
    manager.get("op").sdef = SessionDef(name="op", harness="claude", cwd="/w/op",
                                        profile="nc:claude", model="fable")
    assert _spawn_model_permission(manager, "op", body)


def test_spawn_model_permission_resolves_profile_ids(home, monkeypatch):
    from claude_launcher.daemon import api
    from claude_launcher.provider_spec import ProviderSpec
    manager = _manager(_FakeSession("op"))
    manager.get("op").sdef = SessionDef(name="op", harness="py", cwd="/w/op", profile="p")
    monkeypatch.setattr(api.profile_mod, "require_selector", lambda name: name)
    monkeypatch.setattr(api.providers, "launch_spec", lambda *args, **kwargs: ProviderSpec(
        models={"small": "cheap", "large": "shared", "xlarge": "shared",
                "subagent": "default"}))
    assert api._spawn_model_permission(manager, "op", {"model": "shared"}) == ""
    assert api._spawn_model_permission(manager, "op", {"model": "xlarge"})
    assert "default model" in api._spawn_model_permission(manager, "op", {"model": "default"})
    assert api._spawn_model_permission(manager, "op", {"model": "subagent"})
    assert api._spawn_model_permission(manager, "op", {"model": "unknown"})
    assert api._spawn_model_permission(manager, "op", {"model": "opus"})


def test_model_permission_rechecked_at_timeout(home, tmp_path):
    world = _World(tmp_path)
    world.gate._model_permission = lambda session, spec: "Model now requires approval."
    row = world.gate.submit_spawn(session="op", spec=SPEC, reason="work",
                                  check_model_permission=True)
    result = asyncio.run(world.gate.expire(row["id"]))
    assert result["status"] == "expired"
    assert world.created == []


def test_manual_holds_the_request_open_until_the_form_links_its_session(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    record = world.gate.manual(rid)
    # The bug (claunch-uzo40): pressing Manual used to settle the request, so
    # a form closed without creating anything left no way back.
    assert record["status"] == "pending" and record["hold"] == "manual"
    assert record["spec"] == SPEC and record["setup"] == "custom"
    assert world.created == [] and world.settled == []
    assert "stays open" in world.notes[-1][1] and "by hand (web)" in world.notes[-1][1]
    assert [r["id"] for r in world.gate.list() if r["status"] == "pending"] == [rid]

    linked = world.gate.link(rid, "hand-made")
    assert linked["status"] == "approved" and linked["setup"] == "custom"
    assert linked["created"] == "hand-made" and "hand-made" in world.notes[-1][1]
    assert "hold" not in linked and world.settled[-1]["id"] == rid
    with pytest.raises(spawn_gate.GateRefused):
        world.gate.link(rid, "again")


def test_manual_again_hands_the_same_spec_back(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    world.gate.manual(rid)
    told = len(world.notes)
    again = world.gate.manual(rid)
    assert again["status"] == "pending" and again["spec"] == SPEC
    assert len(world.notes) == told, "a second press does not tell the asker again"


def test_a_held_request_has_no_clock(home, tmp_path):
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = _spawn(world)["id"]
        world.gate.manual(rid)
        held_deadline = world.gate.get(rid)["deadline"]
        await asyncio.sleep(0.3)
        return world, rid, held_deadline

    world, rid, held_deadline = asyncio.run(run())
    record = world.gate.get(rid)
    assert record["status"] == "pending" and record["hold"] == "manual"
    assert record["deadline"] == held_deadline, "the deadline is only where it stopped"
    assert world.created == [] and rid not in world.gate._timers


def test_extend_restarts_a_paused_clock(home, tmp_path):
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = _spawn(world)["id"]
        world.gate.manual(rid)
        await asyncio.sleep(0.2)
        again = world.gate.extend(rid)
        armed = rid in world.gate._timers
        await world.gate.cancel()
        return again, armed

    again, armed = asyncio.run(run())
    assert "hold" not in again and again["status"] == "pending"
    assert armed is True, "the countdown is running again"
    assert datetime.fromisoformat(again["deadline"]) > datetime.now(timezone.utc)


def test_approve_after_manual_creates_as_asked(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    world.gate.manual(rid)
    record = asyncio.run(world.gate.approve(rid))
    assert record["status"] == "approved" and record["setup"] == "approved"
    assert record["created"] == "new1" and world.created[0][2] == rid
    assert "hold" not in record


def test_reject_and_withdraw_end_a_held_request(home, tmp_path):
    world = _World(tmp_path)
    one = _spawn(world)["id"]
    world.gate.manual(one)
    assert world.gate.reject(one)["status"] == "rejected"
    two = _spawn(world)["id"]
    world.gate.manual(two)
    assert world.gate.withdraw(two, session="op")["status"] == "withdrawn"
    assert world.created == []


def test_a_held_request_still_counts_against_the_asker(home, tmp_path):
    world = _World(tmp_path)
    for _ in range(spawn_gate.MAX_PENDING_PER_ASKER):
        world.gate.manual(_spawn(world)["id"])
    with pytest.raises(spawn_gate.GateRefused) as err:
        _spawn(world)
    assert err.value.status == 409


def test_a_form_stays_linkable_after_extend_restarts_the_clock(home, tmp_path):
    """`+5 min` on a request whose form is open answers the CLOCK, not the
    form. While it cleared the hold (claunch-uzo40) the two paths raced: the
    link was refused 409 and the deadline went on to create a second session
    beside the one the form made (claunch-uzo40.1)."""
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = _spawn(world)["id"]
        world.gate.manual(rid)
        world.gate.extend(rid)
        assert rid in world.gate._timers, "the countdown is running again"
        linked = world.gate.link(rid, "hand-made")
        await world.gate.cancel()
        return world, rid, linked

    world, rid, linked = asyncio.run(run())
    assert linked["status"] == "approved" and linked["setup"] == "custom"
    assert linked["created"] == "hand-made"
    assert world.created == [], "the extension did not create a session either"
    assert rid not in world.gate._timers, "the answer took the timer with it"
    with pytest.raises(spawn_gate.GateRefused):
        world.gate.link(rid, "again")


def test_extend_does_not_make_a_request_linkable(home, tmp_path):
    """The other direction: extend is not a take-over, so a request nobody
    ever opened in a form is still refused (claunch-uzo40.1)."""
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = _spawn(world)["id"]
        world.gate.extend(rid)
        with pytest.raises(spawn_gate.GateRefused) as err:
            world.gate.link(rid, "hand-made")
        await world.gate.cancel()
        return err

    err = asyncio.run(run())
    assert err.value.status == 409


def test_link_refuses_a_request_nobody_took_over(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    with pytest.raises(spawn_gate.GateRefused):
        world.gate.link(rid, "hand-made")


def test_the_deadline_counts_as_approval(home, tmp_path):
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = _spawn(world)["id"]
        await asyncio.sleep(0.3)
        return world, rid

    world, rid = asyncio.run(run())
    record = world.gate.get(rid)
    assert record["status"] == "approved" and record["decided_by"] == "timeout"
    assert record["created"] == "new1"


def test_extend_moves_the_deadline_and_keeps_it_pending(home, tmp_path):
    async def run():
        world = _World(tmp_path, timeout=0.1)
        record = _spawn(world)
        first = datetime.fromisoformat(record["deadline"])
        once = world.gate.extend(record["id"])
        twice = world.gate.extend(record["id"])
        await asyncio.sleep(0.3)
        return world, record["id"], first, once, twice

    world, rid, first, once, twice = asyncio.run(run())
    assert twice["extensions"] == 2
    assert datetime.fromisoformat(twice["deadline"]) - first >= timedelta(seconds=599)
    assert world.gate.get(rid)["status"] == "pending"     # the old timer did not fire
    assert world.created == []


def test_only_the_asker_withdraws(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    with pytest.raises(spawn_gate.GateRefused) as err:
        world.gate.withdraw(rid, session="someone")
    assert err.value.status == 403
    assert world.gate.withdraw(rid, session="op")["status"] == "withdrawn"


def test_one_asker_holds_a_bounded_number(home, tmp_path):
    world = _World(tmp_path)
    for _ in range(spawn_gate.MAX_PENDING_PER_ASKER):
        _spawn(world)
    with pytest.raises(spawn_gate.GateRefused) as err:
        _spawn(world)
    assert err.value.status == 409


# --------------------------------------------------------------------------- #
# resume
# --------------------------------------------------------------------------- #
def _resume(world, fallback=SPEC):
    return world.gate.submit_resume(session="op", target="old", reason="it did this work",
                                    fallback=dict(fallback) if fallback else None,
                                    basis={"operator": "abc"})


def test_resume_approve_respawns(home, tmp_path):
    world = _World(tmp_path)
    rid = _resume(world)["id"]
    record = asyncio.run(world.gate.approve(rid))
    assert record["status"] == "approved" and world.respawned == ["old"]
    assert world.created == []


def test_resume_refuses_a_running_or_unknown_target_and_a_second_ask(home, tmp_path):
    world = _World(tmp_path)
    for target, status in (("op", 409), ("nope", 400)):
        with pytest.raises(spawn_gate.GateRefused) as err:
            world.gate.submit_resume(session="op", target=target, reason="r", fallback=SPEC)
        assert err.value.status == status
    _resume(world)
    with pytest.raises(spawn_gate.GateRefused) as err:
        _resume(world)
    assert err.value.status == 409


def test_resume_spawn_instead_files_the_fallback(home, tmp_path):
    world = _World(tmp_path)
    rid = _resume(world)["id"]
    record = world.gate.spawn_instead(rid)
    assert record["status"] == "spawned" and world.respawned == []
    follow = world.gate.get(record["followup"])
    assert follow["kind"] == "spawn" and follow["status"] == "pending"
    assert follow["spec"] == SPEC and follow["origin"] == rid
    assert follow["basis"] == {"operator": "abc"}


def test_resume_deadline_does_not_resume_and_asks_for_a_new_session(home, tmp_path):
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = _resume(world)["id"]
        await asyncio.sleep(0.2)
        await asyncio.sleep(0.2)     # the follow-up spawn has its own deadline
        mid = world.gate.get(rid)
        return world, mid, world.gate.get(mid["followup"])

    world, resume, follow = asyncio.run(run())
    assert resume["status"] == "expired" and resume["decided_by"] == "timeout"
    assert world.respawned == [] and world.mgr._sessions["old"].exited
    assert follow["kind"] == "spawn" and follow["origin"] == resume["id"]
    assert follow["status"] == "approved" and follow["created"] == "new1"


def test_resume_reject_does_neither(home, tmp_path):
    world = _World(tmp_path)
    rid = _resume(world)["id"]
    assert world.gate.reject(rid)["status"] == "rejected"
    assert world.respawned == [] and world.created == []
    assert len(world.gate.list()) == 1


def test_resume_target_back_by_other_means_is_moot(home, tmp_path):
    world = _World(tmp_path)
    rid = _resume(world)["id"]
    world.mgr._sessions["old"].exited = False
    assert world.gate.get(rid)["status"] == "moot"
    assert "running again" in world.notes[-1][1]


def test_manual_is_for_spawn_requests_only(home, tmp_path):
    world = _World(tmp_path)
    rid = _resume(world)["id"]
    with pytest.raises(spawn_gate.GateRefused):
        world.gate.manual(rid)


# --------------------------------------------------------------------------- #
# a daemon restart
# --------------------------------------------------------------------------- #
def test_a_pending_request_outlives_the_daemon_and_gets_a_grace(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    # The deadline passed while the daemon was down.
    world.gate.records[rid]["deadline"] = (
        datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds")
    world.gate._save()
    again = _World(tmp_path)
    assert again.gate.get(rid)["status"] == "pending"

    async def run():
        await again.gate.start()
        armed = rid in again.gate._timers
        await again.gate.cancel()
        return armed

    assert asyncio.run(run()) is True
    deadline = datetime.fromisoformat(again.gate.get(rid)["deadline"])
    assert deadline - datetime.now(timezone.utc) > timedelta(seconds=spawn_gate.BOOT_GRACE - 5)
    assert again.created == []


def test_a_held_request_outlives_the_daemon_without_a_clock(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    world.gate.manual(rid)
    held_deadline = world.gate.get(rid)["deadline"]
    again = _World(tmp_path)
    assert again.gate.get(rid)["hold"] == "manual"

    async def run():
        await again.gate.start()
        armed = rid in again.gate._timers
        await again.gate.cancel()
        return armed

    assert asyncio.run(run()) is False, "the paused clock is not re-armed"
    assert again.gate.get(rid)["deadline"] == held_deadline
    assert again.created == []


# --------------------------------------------------------------------------- #
# the HTTP surface
# --------------------------------------------------------------------------- #
async def _client(app):
    from aiohttp.test_utils import TestClient, TestServer

    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_the_routes_list_extend_and_settle(home, tmp_path):
    async def run():
        op = _FakeSession("op")
        mgr = _manager(op, _FakeSession("old", exited=True))
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        gate = app["spawn_gate"]
        made = []

        async def create(spec, asker, record):
            made.append(asker)
            return 201, {"name": "fresh"}

        gate._create = create
        gate.on_settle = None
        client = await _client(app)
        try:
            assert (await client.get("/api/spawn-requests")).status == 401
            one = gate.submit_spawn(session="op", spec=dict(SPEC), reason="r")["id"]
            two = gate.submit_spawn(session="op", spec=dict(SPEC), reason="r")["id"]

            rows = (await (await client.get("/api/spawn-requests", headers=AUTH)).json())["requests"]
            assert {r["id"] for r in rows} == {one, two}
            # the card's rows ride on the listing, resolved against the asker
            assert rows[0]["facts"]["profile"] == {"value": "p", "inherited": False}
            # the directory and its checkout are two rows (claunch-8x6v2):
            # here a root record, whose empty worktree is a new checkout
            assert rows[0]["facts"]["workspace"] == {"value": "/w/op",
                                                     "inherited": True}
            assert rows[0]["facts"]["worktree"] == {"value": "new (generated name)",
                                                    "inherited": False}
            got = await (await client.get(f"/api/spawn-requests/{one}", headers=AUTH)).json()
            assert got["request"]["facts"]["workflow"]["value"] == "improv-worker-v2"
            assert "facts" not in gate.get(one), "the stored record keeps the spec only"

            resp = await client.post(f"/api/spawn-requests/{one}/extend", headers=AUTH)
            assert resp.status == 200 and (await resp.json())["request"]["extensions"] == 1

            resp = await client.post(f"/api/spawn-requests/{one}/approve", headers=AUTH)
            body = await resp.json()
            assert body["ok"] is True and body["request"]["created"] == "fresh"
            assert made == ["op"]
            assert any(f"spawn-request {one}" in m for m in op.delivered)

            resp = await client.post(f"/api/spawn-requests/{two}/manual", headers=AUTH)
            held = (await resp.json())["request"]
            assert held["spec"] == SPEC
            # Manual is not an answer: the card stays, the clock is paused
            # (claunch-uzo40) and the routes still settle it.
            assert held["status"] == "pending" and held["hold"] == "manual"
            rows = (await (await client.get("/api/spawn-requests", headers=AUTH)).json())["requests"]
            assert two in {r["id"] for r in rows if r["status"] == "pending"}
            resp = await client.post(f"/api/spawn-requests/{two}/created",
                                     json={"session": "by-hand", "created_as": "child"},
                                     headers=AUTH)
            linked = (await resp.json())["request"]
            assert linked["created"] == "by-hand"
            # the form's tab, not the root scope it was asked as (claunch-oaxni)
            assert linked["created_as"] == "child"
            assert linked["status"] == "approved" and linked["setup"] == "custom"
            assert "hold" not in linked

            assert (await client.post(f"/api/spawn-requests/{one}/reject",
                                      headers=AUTH)).status == 409
            # retry answers only a failed request (claunch-kt9tq)
            assert (await client.post(f"/api/spawn-requests/{one}/retry",
                                      headers=AUTH)).status == 409
            # an agent cannot answer, not even the asker; it may withdraw its own
            three = gate.submit_spawn(session="op", spec=dict(SPEC), reason="r")["id"]
            agent = {**AUTH, "X-Claunch-Actor": "agent:op"}
            for verb in ("approve", "extend", "manual", "reject", "retry"):
                assert (await client.post(f"/api/spawn-requests/{three}/{verb}",
                                          headers=agent)).status == 403
            resp = await client.post(f"/api/spawn-requests/{three}/withdraw",
                                     json={"session": "op"}, headers=agent)
            assert (await resp.json())["request"]["status"] == "withdrawn"
            assert (await client.get("/api/spawn-requests/nope", headers=AUTH)).status == 404
        finally:
            await gate.cancel()
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_gate_request_carries_the_asker_as_creator(home):
    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import _GateRequest

    request = _GateRequest({"manager": None}, "op")
    assert actors.from_request(request) == actors.make(actors.AGENT, "op")


# --------------------------------------------------------------------------- #
# claunch-iw5i8.16: child and root requests (th-d9e343 extended, th-715f44,
# th-17c48c, 2026-10-19)
#
# * an agent's child spawn waits on the card too; unanswered, it is created
#   as asked, set up by the agent;
# * a root (top-level) ask, unanswered, makes no top-level session: the same
#   session is created as the asker's child instead (an operator's ask is a
#   root ask);
# * ``setup`` tells the agent's own setup (``agent``) from the person's
#   approval (``approved``) and the person's form (``custom``);
# * a reviewer child is not gated.
# --------------------------------------------------------------------------- #
CHILD = {"task": "review the branch", "project": "alpha", "workflow": "improv-worker-v2"}


def test_a_root_ask_unanswered_is_created_as_the_askers_child(home, tmp_path):
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = _spawn(world, child_spec=dict(CHILD))["id"]
        await asyncio.sleep(0.3)
        return world, rid

    world, rid = asyncio.run(run())
    record = world.gate.get(rid)
    assert record["scope"] == "root" and record["status"] == "approved"
    assert record["decided_by"] == "timeout"
    assert record["created_as"] == "child" and record["setup"] == "agent"
    assert world.created == [(CHILD, "op", rid)]   # the child spec, not the root one
    assert "no top-level session" in world.notes[-1][1]


def test_a_root_ask_without_a_child_spec_falls_back_on_its_own_spec(home, tmp_path):
    world = _World(tmp_path)
    record = _spawn(world)
    assert record["scope"] == "root" and record["child_spec"] == SPEC


def test_a_root_ask_approved_is_top_level(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world, child_spec=dict(CHILD))["id"]
    record = asyncio.run(world.gate.approve(rid))
    assert record["created_as"] == "root" and record["setup"] == "approved"
    assert world.created == [(SPEC, "op", rid)]
    assert "top-level" in world.notes[-1][1]


def test_a_child_ask_unanswered_is_created_as_asked(home, tmp_path):
    async def run():
        world = _World(tmp_path, timeout=0.05)
        rid = world.gate.submit_spawn(session="op", spec=dict(CHILD), reason="r",
                                      scope="child")["id"]
        await asyncio.sleep(0.3)
        return world, rid

    world, rid = asyncio.run(run())
    record = world.gate.get(rid)
    assert "child_spec" not in record
    assert record["status"] == "approved" and record["decided_by"] == "timeout"
    assert record["created_as"] == "child" and record["setup"] == "agent"
    assert world.created == [(CHILD, "op", rid)]
    assert "created as your child" in world.notes[-1][1]


def test_a_child_ask_approved_or_taken_by_hand(home, tmp_path):
    world = _World(tmp_path)
    one = world.gate.submit_spawn(session="op", spec=dict(CHILD), reason="r", scope="child")["id"]
    record = asyncio.run(world.gate.approve(one))
    assert record["created_as"] == "child" and record["setup"] == "approved"
    two = world.gate.submit_spawn(session="op", spec=dict(CHILD), reason="r", scope="child")["id"]
    record = world.gate.manual(two)
    assert record["setup"] == "custom" and "spawn child form" in world.notes[-1][1]


# claunch-oaxni: the Manual form offers both tabs whatever the request's
# scope, and the link says which one the person created it from.
def test_a_child_ask_taken_by_hand_can_be_made_top_level(home, tmp_path):
    world = _World(tmp_path)
    rid = world.gate.submit_spawn(session="op", spec=dict(CHILD), reason="r", scope="child")["id"]
    assert world.gate.manual(rid)["created_as"] == "child"   # the scope's guess
    linked = world.gate.link(rid, "solo", "root")
    assert linked["status"] == "approved" and linked["setup"] == "custom"
    assert linked["created_as"] == "root" and linked["scope"] == "child"
    note = world.notes[-1][1]
    assert "solo" in note and "top-level, not as your child" in note
    assert world.created == [], "the form made it; the gate created nothing"


def test_a_root_ask_taken_by_hand_can_be_put_under_the_asker(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    world.gate.manual(rid)
    linked = world.gate.link(rid, "kid", "child")
    assert linked["created_as"] == "child"
    assert "as your child, not top-level" in world.notes[-1][1]


def test_a_link_without_created_as_keeps_the_scopes_answer(home, tmp_path):
    world = _World(tmp_path)
    rid = world.gate.submit_spawn(session="op", spec=dict(CHILD), reason="r", scope="child")["id"]
    world.gate.manual(rid)
    assert world.gate.link(rid, "kid")["created_as"] == "child"
    assert world.notes[-1][1].endswith("(web), as your child.")


def test_a_link_refuses_an_unknown_created_as(home, tmp_path):
    world = _World(tmp_path)
    rid = _spawn(world)["id"]
    world.gate.manual(rid)
    with pytest.raises(spawn_gate.GateRefused) as err:
        world.gate.link(rid, "kid", "sideways")
    assert err.value.status == 400
    assert world.gate.get(rid)["status"] == "pending", "a refused link settles nothing"


@pytest.mark.parametrize("kw", [{"scope": "sideways"}, {"child_spec": "x"}])
def test_a_spawn_ask_refuses_a_bad_scope_or_child_spec(home, tmp_path, kw):
    with pytest.raises(spawn_gate.GateRefused) as err:
        _spawn(_World(tmp_path), **kw)
    assert err.value.status == 400


def test_a_resume_fallback_carries_its_child_spec(home, tmp_path):
    world = _World(tmp_path)
    rid = world.gate.submit_resume(session="op", target="old", reason="r",
                                   fallback=dict(SPEC), fallback_child=dict(CHILD))["id"]
    record = world.gate.spawn_instead(rid)
    follow = world.gate.get(record["followup"])
    assert follow["scope"] == "root" and follow["child_spec"] == CHILD


def test_the_operator_child_spec_drops_profile_and_directory(home):
    from claude_launcher.daemon.operators_v2 import OperatorsV2

    spec = {**SPEC, "cwd": "/w/alpha", "name": "w1", "issue": "x-1"}
    assert OperatorsV2.child_spec(spec) == {
        "name": "w1", "project": "alpha", "task": "do the thing",
        "workflow": "improv-worker-v2", "issue": "x-1"}


def test_an_agents_spawn_files_a_request_and_a_reviewer_does_not(home, tmp_path, monkeypatch):
    from claude_launcher.daemon import api

    made = []

    async def spawn_child(request, parent, body, *, created_by):
        made.append((parent, dict(body), created_by))
        return 201, {"name": "kid", "session": {"name": "kid"}, "parent": parent}

    monkeypatch.setattr(api, "_spawn_child", spawn_child)

    async def run():
        op = _FakeSession("op")
        op.sdef = SessionDef(name="op", harness="py", cwd="/w/op", profile="p")
        mgr = _manager(op)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        gate = app["spawn_gate"]
        gate.path = tmp_path / spawn_gate.FILE
        client = await _client(app)
        agent = {**AUTH, "X-Claunch-Actor": "agent:op"}
        try:
            resp = await client.post("/api/sessions/check", headers=agent,
                                     json={"parent": "op", "model": "default"})
            checked = await resp.json()
            assert checked["model_permission"]["requires_user_approval"] is True
            # an agent's child spawn: a pending request, nothing made
            resp = await client.post("/api/sessions/op/children", headers=agent,
                                     json={"task": "fix it\nin detail", "name": "kid"})
            body = await resp.json()
            assert resp.status == 202 and body["pending"] is True
            record = body["request"]
            assert record["scope"] == "child" and record["session"] == "op"
            assert record["spec"] == {"task": "fix it\nin detail", "name": "kid"}
            assert record["reason"] == "fix it" and made == []
            expired = await gate.expire(record["id"])
            assert expired["status"] == "expired" and not made

            # a root ask: the top-level spec from the asker, the body as the child
            resp = await client.post("/api/sessions/op/children", headers=agent,
                                     json={"task": "new line of work", "root": True,
                                           "reason": "nobody does it"})
            record = (await resp.json())["request"]
            assert resp.status == 202 and record["scope"] == "root"
            assert record["reason"] == "nobody does it"
            assert record["spec"] == {"task": "new line of work", "profile": "p",
                                      "cwd": "/w/op", "worktree": ""}
            assert record["child_spec"] == {"task": "new line of work"}

            # A reviewer with a permitted model keeps the gate exemption.
            resp = await client.post("/api/sessions/op/children", headers=agent,
                                     json={"role": "reviewer", "handle": "op-rev", "model": "large"})
            assert resp.status == 201 and made[0][0] == "op"
            assert made[0][2] == {"kind": "agent", "name": "op"}

            # Default still requires a person's approval for a reviewer.
            resp = await client.post("/api/sessions/op/children", headers=agent,
                                     json={"role": "reviewer", "handle": "op-rev2"})
            assert resp.status == 202
            assert (await resp.json())["request"]["permission_reason"]

            # a person's spawn is not gated; a person cannot ask for 'root' here
            resp = await client.post("/api/sessions/op/children", headers=AUTH,
                                     json={"task": "t"})
            assert resp.status == 201 and len(made) == 2
            resp = await client.post("/api/sessions/op/children", headers=AUTH,
                                     json={"task": "t", "root": True})
            assert resp.status == 400
            assert len([r for r in gate.list() if r["status"] == "pending"]) == 2
        finally:
            await gate.cancel()
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_gate_creates_a_child_or_a_root_with_its_setup(home, monkeypatch):
    from claude_launcher.daemon import api

    calls = []

    async def spawn_child(request, parent, body, *, created_by):
        calls.append(("child", parent, body, created_by))
        return 201, {"name": "kid"}

    async def create_session(request, body, **extra):
        calls.append(("root", body, request.gate_actor, extra))
        return 201, {"name": "top"}

    monkeypatch.setattr(api, "_spawn_child", spawn_child)
    monkeypatch.setattr(api, "_create_session", create_session)
    asyncio.run(api._spawn_gate_create({}, dict(CHILD), "op",
                                       {"created_as": "child", "setup": "agent"}))
    asyncio.run(api._spawn_gate_create({}, dict(SPEC), "op",
                                       {"created_as": "root", "setup": "approved"}))
    assert calls[0] == ("child", "op", CHILD, {"kind": "agent", "name": "op",
                                               "via": "spawn-gate", "reason": "setup:agent"})
    # The person's approval is the memory guard's permission (claunch-gdy6i,
    # a1b805a92): the root create carries the override, and the record id is
    # absent here, so no wait record is named.
    assert calls[1] == ("root", SPEC, {"kind": "agent", "name": "op",
                                       "via": "spawn-gate", "reason": "setup:approved"},
                        {"memory_override": True})


# --- the card's facts rows (claunch-mgope) ----------------------------------


def test_card_facts_fill_a_childs_blanks_from_its_asker(home, tmp_path):
    from claude_launcher import workspaces

    (tmp_path / "repo").mkdir()
    workspaces.add(str(tmp_path / "repo"), "repo")
    asker = {"profile": "work", "model": "opus",
             "cwd": str(tmp_path / "repo" / ".claude" / "worktrees" / "w1"),
             "project": "alpha"}
    facts = spawn_gate.card_facts({"role": "worker", "workflow": "improv-worker-v2",
                                   "worktree": "w1-kid"}, asker)
    assert list(facts) == list(spawn_gate.CARD_FIELDS)
    assert facts["project"] == {"value": "alpha", "inherited": True}
    assert facts["profile"] == {"value": "work", "inherited": True}
    # A child that names no model runs on its asker's (claunch-1x549.1):
    # the row says which model that is, not where the profile defaults.
    assert facts["model"] == {"value": "opus", "inherited": True}
    # the workspace is the DIRECTORY the child would run in; the checkout it
    # asked for is its own row (claunch-8x6v2)
    assert facts["workspace"] == {"value": "repo/.claude/worktrees/w1",
                                  "inherited": True}
    assert facts["worktree"] == {"value": "w1-kid", "inherited": False}
    assert facts["role"] == {"value": "worker", "inherited": False}
    assert facts["workflow"] == {"value": "improv-worker-v2", "inherited": False}


def test_card_facts_name_the_model_a_request_asks_for(home, tmp_path):
    from claude_launcher import workspaces

    (tmp_path / "repo").mkdir()
    workspaces.add(str(tmp_path / "repo"), "repo")
    asker = {"profile": "work", "model": "opus", "cwd": str(tmp_path / "repo")}
    facts = spawn_gate.card_facts({"model": "small"}, asker)
    assert facts["model"] == {"value": "small", "inherited": False}
    # An asker with no model of its own leaves the row empty, and the empty
    # says WHICH empty (claunch-8fvr5): the profile's own model, not a dash
    # the daemon lost.
    bare = spawn_gate.card_facts({}, {"profile": "work", "cwd": str(tmp_path / "repo")})
    assert bare["model"] == {"value": "", "inherited": False,
                             "note": "the profile's own model"}
    # A top-level request is not this inheritance: `api._root_spec` carries
    # the asker's profile over and nothing about its model, so an unnamed
    # model there really is the profile's own.
    top = spawn_gate.card_facts({}, asker, top_level=True)
    assert top["model"] == {"value": "", "inherited": False,
                            "note": "the profile's own model"}
    named_top = spawn_gate.card_facts({"model": "large"}, asker, top_level=True)
    assert named_top["model"] == {"value": "large", "inherited": False}


def test_card_facts_keep_what_the_spec_names(home, tmp_path):
    from claude_launcher import projects, workspaces

    (tmp_path / "hq").mkdir()
    workspaces.add(str(tmp_path / "hq"), "hq")
    projects.add("beta", default_workspace="hq")
    asker = {"profile": "work", "cwd": "/elsewhere"}
    facts = spawn_gate.card_facts({"project": "beta", "profile": "p2", "workflow": "-"}, asker)
    assert facts["project"] == {"value": "beta", "inherited": False}
    assert facts["profile"] == {"value": "p2", "inherited": False}
    # a named project with no directory starts in its default workspace
    assert facts["workspace"] == {"value": "hq", "inherited": False}
    # a declined workflow and a missing role read as none — and the card says
    # WHICH none, so a dash is not read as "the daemon lost it" (claunch-8fvr5)
    assert facts["workflow"] == {"value": "", "inherited": False, "note": "no run"}
    assert facts["role"] == {"value": "", "inherited": False,
                             "note": "from the handle, else free-role"}
    assert facts["model"] == {"value": "", "inherited": False,
                              "note": "the profile's own model"}
    named = spawn_gate.card_facts({"workspace": "hq"}, asker)["workspace"]
    assert named == {"value": "hq", "inherited": False}


def test_card_facts_show_the_workflow_a_child_inherits(home):
    # A child spec naming no workflow is given its asker's pair at create
    # time (onboard.inherit_workflow): the row says so instead of "none"
    # (claunch-1pfnx).
    asker = {"profile": "work", "cwd": "/w/op"}
    facts = spawn_gate.card_facts({"role": "worker"}, asker,
                                  paired_workflow="improv-worker-v2")
    assert facts["workflow"] == {"value": "improv-worker-v2", "inherited": True}
    # the spec's own answer wins, and "-" declines the pair
    named = spawn_gate.card_facts({"workflow": "other"}, asker,
                                  paired_workflow="improv-worker-v2")
    assert named["workflow"] == {"value": "other", "inherited": False}
    declined = spawn_gate.card_facts({"workflow": "-"}, asker,
                                     paired_workflow="improv-worker-v2")
    assert declined["workflow"] == {"value": "", "inherited": False, "note": "no run"}
    # no pair: still none
    assert spawn_gate.card_facts({}, asker)["workflow"] == {
        "value": "", "inherited": False, "note": "no run"}


def test_the_card_route_reads_the_pair_for_a_child_request(home, tmp_path, monkeypatch):
    from claude_launcher.daemon import onboard

    asked = []

    def paired(*, parent, parent_cwd, cwd):
        asked.append((parent, parent_cwd, cwd))
        return "improv-worker-v2"

    monkeypatch.setattr(onboard, "paired_child_workflow", paired)

    async def run():
        mgr = _manager(_FakeSession("op"))
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        gate = app["spawn_gate"]
        gate.on_settle = None
        client = await _client(app)
        try:
            kid = gate.submit_spawn(session="op", spec={"role": "worker", "task": "t"},
                                    reason="r", scope="child")["id"]
            named = gate.submit_spawn(session="op", spec={"role": "worker", "task": "t",
                                                          "workflow": "-"},
                                      reason="r", scope="child")["id"]
            rows = (await (await client.get("/api/spawn-requests", headers=AUTH)).json())["requests"]
            by_id = {r["id"]: r for r in rows}
            got = await (await client.get(f"/api/spawn-requests/{kid}", headers=AUTH)).json()
            return by_id, got, kid, named
        finally:
            await client.close()

    by_id, got, kid, named = asyncio.run(run())
    want = {"value": "improv-worker-v2", "inherited": True}
    assert by_id[kid]["facts"]["workflow"] == want
    assert got["request"]["facts"]["workflow"] == want
    # a declined pair is not looked up and reads as none
    assert by_id[named]["facts"]["workflow"] == {"value": "", "inherited": False,
                                                 "note": "no run"}
    assert set(asked) == {("op", "/w/op", "/w/op")}


def test_the_list_reads_each_askers_pair_once(home, tmp_path, monkeypatch):
    # Each reading of the pair parses the asker's whole run chart; one list
    # answer reads it once per asker and place, not once per request
    # (claunch-1jy63.5).
    from claude_launcher.daemon import onboard

    asked = []

    def paired(*, parent, parent_cwd, cwd):
        asked.append((parent, parent_cwd, cwd))
        return f"pair-of-{parent}@{cwd}"

    monkeypatch.setattr(onboard, "paired_child_workflow", paired)

    async def run():
        mgr = _manager(_FakeSession("op"), _FakeSession("lead"))
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        gate = app["spawn_gate"]
        gate.on_settle = None
        client = await _client(app)
        try:
            ids = {}
            for n in range(3):
                ids[gate.submit_spawn(session="op", spec={"role": "worker", "task": f"t{n}"},
                                      reason="r", scope="child")["id"]] = "pair-of-op@/w/op"
            ids[gate.submit_spawn(session="op", spec={"role": "worker", "task": "elsewhere",
                                                      "cwd": "/w/other"},
                                  reason="r", scope="child")["id"]] = "pair-of-op@/w/other"
            for n in range(2):
                ids[gate.submit_spawn(session="lead", spec={"role": "worker", "task": f"l{n}"},
                                      reason="r", scope="child")["id"]] = "pair-of-lead@/w/lead"
            rows = (await (await client.get("/api/spawn-requests", headers=AUTH)).json())["requests"]
            return ids, {r["id"]: r for r in rows}
        finally:
            await client.close()

    ids, by_id = asyncio.run(run())
    for rid, want in ids.items():
        assert by_id[rid]["facts"]["workflow"] == {"value": want, "inherited": True}
    assert sorted(asked) == sorted([("op", "/w/op", "/w/op"), ("op", "/w/op", "/w/other"),
                                    ("lead", "/w/lead", "/w/lead")])


def test_card_facts_without_an_asker_show_the_spec_alone(home):
    facts = spawn_gate.card_facts({"cwd": "/not/registered"}, None)
    assert facts["project"] == {"value": "default", "inherited": False}
    assert facts["profile"] == {"value": "", "inherited": False}
    assert facts["workspace"] == {"value": "/not/registered", "inherited": False}


def test_card_facts_read_a_top_level_body(home, tmp_path):
    asker = {"profile": "work", "cwd": "/w/op", "project": "alpha"}
    # _root_spec's completion: profile, project and directory copied from the
    # asker, and worktree "" -- a new checkout with the generated name
    spec = {"profile": "work", "project": "alpha", "cwd": "/w/op", "worktree": "",
            "task": "t"}
    facts = spawn_gate.card_facts(spec, asker, top_level=True, asked={"task": "t"})
    assert facts["workspace"] == {"value": "/w/op", "inherited": True}
    # a top-level body's present-but-empty worktree is a new checkout; the
    # asker did not name one, so the daemon's own answer reads as inherited
    assert facts["worktree"] == {"value": "new (generated name)", "inherited": True}
    assert facts["profile"] == {"value": "work", "inherited": True}
    assert facts["project"] == {"value": "alpha", "inherited": True}
    # what the agent named stays its own
    named = spawn_gate.card_facts(spec, asker, top_level=True,
                                  asked={"task": "t", "project": "alpha",
                                         "worktree": ""})
    assert named["project"] == {"value": "alpha", "inherited": False}
    assert named["workspace"]["inherited"] is False
    assert named["worktree"] == {"value": "new (generated name)", "inherited": False}
    # a child body's `none` is no worktree of its own — it runs in the
    # asker's working copy (not a second directory). Its empty string, which
    # used to mean the same, is refused by the spawn (claunch-ouvjx).
    child = spawn_gate.card_facts({"worktree": "none"}, asker)
    assert child["workspace"] == {"value": "/w/op", "inherited": True}
    assert child["worktree"] == {"value": "", "inherited": False}
    assert spawn_gate.card_facts({"worktree": ""}, asker)["worktree"]["value"] \
        .startswith("invalid:")


def test_card_facts_read_the_checkout_a_child_was_given(home, tmp_path):
    from claude_launcher import workspaces

    (tmp_path / "repo").mkdir()
    workspaces.add(str(tmp_path / "repo"), "repo")
    asker = {"profile": "work", "cwd": str(tmp_path / "repo"), "project": "alpha"}
    # A named checkout with the branch it starts from: one row, each half of
    # the answer visible (claunch-8x6v2).
    facts = spawn_gate.card_facts({"workspace": "repo", "worktree": "kid-1",
                                   "branch_from": "master"}, asker)
    assert facts["workspace"] == {"value": "repo", "inherited": False}
    assert facts["worktree"] == {"value": "kid-1 from master", "inherited": False}
    # A reuse that is rebased: the other qualifier, never both from the
    # daemon's point of view, but the row still says which is which.
    reuse = spawn_gate.card_facts({"worktree": "old-1", "rebase_onto": "master"},
                                  asker)
    assert reuse["worktree"] == {"value": "old-1 rebased onto master",
                                 "inherited": False}
    # `auto` is the generated name, which a child body can ask for before it
    # has a name to build one from; `none` is no checkout of its own
    # (claunch-ouvjx).
    auto = spawn_gate.card_facts({"worktree": "auto"}, asker)
    assert auto["worktree"] == {"value": "new (generated name)", "inherited": False}
    none = spawn_gate.card_facts({"worktree": "none"}, asker)
    assert none["worktree"] == {"value": "", "inherited": False}
    # A value the spawn refuses is shown as refused, not as a name or as the
    # generated name it used to read as.
    for bad, shown in ((True, "true"), ("true", "'true'"), ("", "''"),
                       (False, "false")):
        row = spawn_gate.card_facts({"worktree": bad}, asker)["worktree"]
        assert row == {"value": f"invalid: {shown} (use auto or none)",
                       "inherited": False}, bad
    # A top-level body keeps its own spelling: "" is a new checkout.
    top = spawn_gate.card_facts({"worktree": ""}, asker, top_level=True)
    assert top["worktree"]["value"] == "new (generated name)"


def test_an_agents_spawn_with_a_boolean_worktree_is_refused_before_the_card(
        home, tmp_path, monkeypatch):
    """claunch-ouvjx: `worktree: "true"` used to be filed, approved and then
    read as a NAME. The request is refused at once (400) with the right
    values named, no card is filed, and the two-step check grades it."""
    from claude_launcher.daemon import api

    made = []

    async def spawn_child(request, parent, body, *, created_by):
        made.append(dict(body))
        return 201, {"name": "kid", "session": {"name": "kid"}, "parent": parent}

    monkeypatch.setattr(api, "_spawn_child", spawn_child)

    async def run():
        op = _FakeSession("op")
        op.sdef = SessionDef(name="op", harness="py", cwd="/w/op", profile="p")
        mgr = _manager(op)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        gate = app["spawn_gate"]
        gate.path = tmp_path / spawn_gate.FILE
        client = await _client(app)
        agent = {**AUTH, "X-Claunch-Actor": "agent:op"}
        try:
            for bad in ("true", "True", "false", "", True, False):
                resp = await client.post("/api/sessions/op/children", headers=agent,
                                         json={"task": "t", "worktree": bad})
                assert resp.status == 400, bad
                error = (await resp.json())["error"]
                assert "'auto'" in error and "'none'" in error, error
                checked = await (await client.post(
                    "/api/sessions/check", headers=agent,
                    json={"parent": "op", "worktree": bad})).json()
                assert checked["ok"] is False and any(
                    "'auto'" in e for e in checked["errors"]), checked
            assert gate.list() == [] and made == []

            resp = await client.post("/api/sessions/op/children", headers=agent,
                                     json={"task": "t", "worktree": "auto"})
            assert resp.status == 202
            assert (await resp.json())["request"]["spec"]["worktree"] == "auto"
        finally:
            await client.close()

    asyncio.run(run())


def test_card_facts_resolve_a_harness_selector_and_a_shut_workspace_gate(home, tmp_path):
    from claude_launcher import projects, workspaces

    (tmp_path / "hq").mkdir()
    workspaces.add(str(tmp_path / "hq"), "hq")
    projects.add("beta", default_workspace="hq")
    asker = {"profile": "work:claude", "cwd": "/w/op"}
    facts = spawn_gate.card_facts({"profile": ":codex", "project": "beta"}, asker,
                                  project_home=False)
    assert facts["profile"] == {"value": "work:codex", "inherited": False}
    # spawn.allow_workspace off: the child stays in the asker's directory
    assert facts["workspace"] == {"value": "/w/op", "inherited": True}


# --- the checkout row shows the start the daemon will derive (claunch-lf9ks.1)


def _git(path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(path), *args], check=True,
                          capture_output=True, text=True)
    return done.stdout.strip()


def _repo_with_parent(tmp_path):
    """A repository, plus a linked worktree of it checked out on ``p-work``
    — the checkout a session with its own branch stands in."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init")
    parent_tree = repo / "wt" / "p-work"
    _git(repo, "worktree", "add", "-q", "-b", "p-work", str(parent_tree))
    return repo, parent_tree


def test_card_facts_show_the_start_the_daemon_derives(home, tmp_path):
    """A child request that says ``relation: stacked`` and names no start
    shows the base the daemon will cut from, not a blank: the asker stands in
    its own worktree on ``p-work``, so the tree record will carry
    ``base_branch: p-work`` and the person sees it while approving."""
    _repo, parent_tree = _repo_with_parent(tmp_path)
    asker = {"name": "p", "profile": "work", "cwd": str(parent_tree)}
    assert spawn_gate.card_facts(
        {"worktree": "kid-1", "cflow_inputs": {"relation": "stacked"}},
        asker)["worktree"] == {"value": "kid-1 from p-work", "inherited": False}


def test_card_facts_show_no_start_for_an_empty_relation(home, tmp_path):
    """claunch-7l7z7: an absent or empty relation records no base, so the card
    must not show one either — a derived row here would approve a landing
    target the run decides at goal setting, and the record would not carry
    it. Both shapes are pinned: the key absent, and the key empty."""
    _repo, parent_tree = _repo_with_parent(tmp_path)
    asker = {"name": "p", "profile": "work", "cwd": str(parent_tree)}

    absent = spawn_gate.card_facts({"worktree": "kid-1"}, asker)["worktree"]
    empty = spawn_gate.card_facts(
        {"worktree": "kid-1", "cflow_inputs": {"relation": ""}},
        asker)["worktree"]

    assert absent == {"value": "kid-1", "inherited": False}
    assert empty == {"value": "kid-1", "inherited": False}


def test_the_card_shows_what_spawn_records_as_the_base(home, tmp_path):
    """The display and the create path must agree (the review that approved
    this round asked for exactly this measure): the row's ``from X`` is the
    ``base_branch`` ``spawn.make_worktree`` records for the same request.

    The arrival checkout is a different branch on purpose — the base is read
    in the asker's checkout (claunch-lf9ks.5), so a card that read the arrival
    would show ``b-arrival`` here while the record says ``p-work``."""
    from claude_launcher import spawn

    repo, parent_tree = _repo_with_parent(tmp_path)
    arrival = repo / "wt" / "arrival"
    _git(repo, "worktree", "add", "-q", "-b", "b-arrival", str(arrival))
    asker = {"name": "p", "profile": "work", "cwd": str(parent_tree)}
    request = {"worktree": "kid-1", "cwd": str(arrival),
               "cflow_inputs": {"relation": "stacked"}}

    shown = spawn_gate.card_facts(request, asker)["worktree"]["value"]

    child = spawn.make_worktree(
        {"cwd": str(arrival), "worktree": "kid-1"}, request,
        parent="p", name="p-a", parent_cwd=str(parent_tree))
    recorded = child["location"]["base_branch"]

    assert recorded == "p-work"
    assert shown == f"kid-1 from {recorded}"


def test_a_reused_checkout_shows_no_derived_base_and_records_none(home, tmp_path):
    """claunch-lf9ks.1.1: the display and the record stay tied together. A
    request that names an existing checkout reuses it — ``cut_from`` is
    ignored — so the row shows no derived start and the record carries no
    ``base_branch``."""
    from claude_launcher import spawn

    repo, parent_tree = _repo_with_parent(tmp_path)
    existing = repo / ".claude" / "worktrees" / "kid-old"
    _git(repo, "worktree", "add", "-q", "-b", "kid-old", str(existing))
    asker = {"name": "p", "cwd": str(parent_tree)}
    request = {"worktree": "kid-old"}

    row = spawn_gate.card_facts(request, asker)["worktree"]
    child = spawn.make_worktree(
        {"cwd": str(parent_tree), "worktree": "kid-old"}, request,
        parent="p", name="p-a", parent_cwd=str(parent_tree))

    assert row == {"value": "kid-old", "inherited": False}
    assert child["cwd"] == str(existing)
    assert "base_branch" not in child["location"]


def test_a_new_checkout_still_shows_and_records_the_derived_base(home, tmp_path):
    """Regression companion: a name nothing exists for yet is still cut from
    the asker's branch, and the card still shows that start."""
    from claude_launcher import spawn

    _repo, parent_tree = _repo_with_parent(tmp_path)
    asker = {"name": "p", "cwd": str(parent_tree)}
    request = {"worktree": "kid-fresh",
               "cflow_inputs": {"relation": "stacked"}}

    row = spawn_gate.card_facts(request, asker)["worktree"]
    child = spawn.make_worktree(
        {"cwd": str(parent_tree), "worktree": "kid-fresh"}, request,
        parent="p", name="p-a", parent_cwd=str(parent_tree))

    assert row == {"value": "kid-fresh from p-work", "inherited": False}
    assert child["location"]["base_branch"] == "p-work"


def test_card_facts_do_not_derive_over_a_named_start(home, tmp_path):
    """What the request names still wins, in both spellings — and an
    ``independent`` relation records no base at all, so the card derives none
    either."""
    repo, parent_tree = _repo_with_parent(tmp_path)
    _git(repo, "branch", "release", "master")
    asker = {"name": "p", "cwd": str(parent_tree)}

    from_start = spawn_gate.card_facts(
        {"worktree": "kid-1", "branch_from": "release"}, asker)["worktree"]
    assert from_start == {"value": "kid-1 from release", "inherited": False}

    onto = spawn_gate.card_facts(
        {"worktree": "kid-1", "rebase_onto": "release"}, asker)["worktree"]
    assert onto == {"value": "kid-1 rebased onto release", "inherited": False}

    independent = spawn_gate.card_facts(
        {"worktree": "kid-1", "cflow_inputs": {"relation": "independent"}},
        asker)["worktree"]
    assert independent == {"value": "kid-1", "inherited": False}


def test_card_facts_show_no_start_when_there_is_nothing_to_derive(home, tmp_path):
    """The asker in the main checkout has no branch of its own to stack on;
    the row reads as before and carries no note."""
    repo, _parent_tree = _repo_with_parent(tmp_path)
    asker = {"name": "p", "cwd": str(repo)}
    assert spawn_gate.card_facts({"worktree": "kid-1"}, asker)["worktree"] == {
        "value": "kid-1", "inherited": False}


def test_a_top_level_body_carries_no_derived_start(home, tmp_path):
    """A root create resolves its checkout without a start; the daemon
    records no base, so the card must not invent one even for an asker that
    stands in its own worktree."""
    _repo, parent_tree = _repo_with_parent(tmp_path)
    asker = {"name": "p", "cwd": str(parent_tree)}
    top = spawn_gate.card_facts({"worktree": ""}, asker, top_level=True)
    assert top["worktree"]["value"] == "new (generated name)"


def test_card_facts_note_a_start_they_could_not_derive(home, tmp_path, monkeypatch):
    """A failed read never takes the card down: the row reads as before and
    says why the start is missing, for a workspace that cannot be resolved
    and for a git read that raises."""
    from claude_launcher import spawn as spawn_mod

    _repo, parent_tree = _repo_with_parent(tmp_path)
    asker = {"name": "p", "cwd": str(parent_tree)}

    unresolved = spawn_gate.card_facts(
        {"worktree": "kid-1", "workspace": "no-such-workspace"}, asker)["worktree"]
    assert unresolved["value"] == "kid-1"
    assert unresolved["note"].startswith("derived start unavailable:")

    def boom(*_args, **_kwargs):
        raise RuntimeError("git read failed")

    monkeypatch.setattr(spawn_mod, "stack_base", boom)
    row = spawn_gate.card_facts({"worktree": "kid-1"}, asker)["worktree"]
    assert row == {"value": "kid-1", "inherited": False,
                   "note": "derived start unavailable: git read failed"}


def test_the_cards_checkout_question_reads_the_repository_root_once(tmp_path, monkeypatch):
    """claunch-0ephi.26: ``cuts_new_branch`` is asked for every card on every
    spawn-requests poll and each answer started a git process. The root is
    kept per directory while the directory and the root's ``.git`` remain;
    a directory with no repository is asked again."""
    from claude_launcher import worktree

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    plain = tmp_path / "plain"
    plain.mkdir()
    calls = []

    def root(cwd):
        calls.append(cwd)
        return repo if cwd == str(repo) else None

    monkeypatch.setattr(worktree, "repo_root", root)
    monkeypatch.setattr(worktree, "_KNOWN_ROOTS", {})
    monkeypatch.setattr(worktree, "_branch_exists", lambda _root, _name: False)
    assert worktree.cuts_new_branch(str(repo), "fresh") is True
    assert worktree.cuts_new_branch(str(repo), "fresh") is True
    assert calls == [str(repo)]

    assert worktree.cuts_new_branch(str(plain), "fresh") is False
    assert worktree.cuts_new_branch(str(plain), "fresh") is False
    assert calls == [str(repo), str(plain), str(plain)]

    (repo / ".git").rmdir()
    assert worktree.cuts_new_branch(str(repo), "fresh") is True
    assert calls[-1] == str(repo) and len(calls) == 4
