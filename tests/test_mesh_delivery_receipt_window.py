"""Mesh delivery strategies ``window`` and ``receipt`` (claunch-2ybw3.6).

Two strategies the resolver already accepted are applied here, each switched
by one policy key:

* ``delivery.strategies.<type>.mode=window`` holds a recipient's block until
  its oldest message has waited ``window_secs``;
* ``delivery.strategies.ack.mode=receipt`` replaces acknowledgements with the
  daemon's record that a message reached its recipient's terminal.

The first thing held on to is the default: with neither key set, a mesh
delivers and classifies exactly as before.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from claude_launcher import mesh_install
from claude_launcher.daemon import delivery_strategy as ds
from claude_launcher.daemon import loops
from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon import session as session_mod
from claude_launcher.daemon.mesh import (
    INTENT_TYPES, Member, MeshError, MeshManager, expects_reply, format_delivery,
)

from test_mesh import _manager

WINDOW = {"delivery": {"strategies": {"say": {"mode": "window", "window_secs": 60}}}}
RECEIPT = {"delivery": {"strategies": {"ack": {"mode": "receipt"}}}}


@pytest.fixture(autouse=True)
def _fresh_state():
    ds.reset_cache()
    ds.ESTIMATOR.reset()
    yield
    ds.reset_cache()
    ds.ESTIMATOR.reset()


class FakeSession:
    """A terminal that takes a paste at once and records it the way
    ``Session.deliver`` does (resolve in the caller's context, then log)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.exited = False
        self.busy = False
        self.held = False
        self.blocks: list = []

    def status(self, threshold=None):
        return "busy" if self.busy else session_mod.STATUS_IDLE

    def keyboard_busy(self) -> bool:
        return False

    def delivery_held(self) -> bool:
        return self.held

    async def deliver(self, block, force: bool = False) -> bool:
        res = ds.resolve_current(block, "mesh")
        ds.record(self.name, res, text=block, started=time.time(), wake="mesh")
        self.blocks.append(block)
        return True


def _team(tmp_path, policy=None):
    mgr = _manager()
    sessions = {name: FakeSession(name) for name in ("s1", "s2", "s3")}
    mgr.get = lambda name: sessions[name]
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    mesh = mm.create("team")
    mesh.members = {
        "lead": Member("lead", "s1", role="leader"),
        "w1": Member("w1", "s2", role="worker"),
        "w2": Member("w2", "s3", role="worker"),
    }
    mm._persist_def(mesh)
    mm.set_policy("team", {"backpressure": {"enabled": False, "min_gap": 0.0}})
    if policy:
        mm.set_policy("team", policy)
    return mm, mesh, sessions


def _age(mesh, handle: str, secs: float) -> None:
    """Make ``handle``'s oldest pending message ``secs`` older."""
    mesh._first_pending[handle] -= secs


def _rows(kind: str = "delivery") -> list:
    return [r for r in ds.read_log(0.0) if r.get("type") == kind and r.get("source") == "mesh"]


async def _tick(mm, mesh, handle: str, **kw) -> None:
    await mm._deliver_to(mesh, mesh.members[handle], **kw)


# --------------------------------------------------------------------- #
# the default: nothing changes until a key is set
# --------------------------------------------------------------------- #
def test_the_default_policy_classifies_and_delivers_as_before(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path)
        for kind in sorted(INTENT_TYPES) + ["made-up"]:
            assert expects_reply(kind, mesh.policy) == expects_reply(kind), kind
        assert not ds.receipt_on(mesh.policy)
        sent = await mm.send("team", "w1", "lead", "one")
        assert sent["expects_reply"] is True
        await mm.send("team", "w1", "lead", "noted", type="ack")
        await _tick(mm, mesh, "lead")
        (block,) = sessions["s1"].blocks
        assert block == format_delivery(
            "team", "lead", [m for m in mesh.messages if m["from"] == "w1"],
            origins=mm._delivery_origins(mesh, mesh.messages))
        assert "--type ack" in block and "do not send an ack" not in block
        (row,) = _rows()
        assert row["strategy"] == "immediate" and row["applied"] == "immediate"
        assert "window_wait" not in row and row["cap_hit"] is False
        assert _rows("receipt") == []
        assert mesh.receipts == {}
        assert all(w.get("kind") != "receipt" for w in mesh.response_watches.values())
        # Nothing persisted says a receipt: read it the way a restart does.
        fresh = MeshManager(_manager(), root=tmp_path / "mesh")
        fresh.load_all()
        assert fresh.get("team").receipts == {}

    asyncio.run(run())


def test_an_ack_only_block_is_typed_in_by_default(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path)
        await mm.send("team", "w1", "lead", "noted", type="ack")
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1

    asyncio.run(run())


# --------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------- #
def test_window_and_ack_receipt_are_applied_modes_on_the_mesh():
    warnings: list = []
    ds.normalize_mesh_delivery({"strategies": {
        "say": {"mode": "window", "window_secs": 120}, "ack": "receipt"},
        "by_role": {"leader": {"fyi": "window", "ack": "receipt"}}}, warnings)
    assert warnings == []


def test_the_default_entry_is_judged_by_the_kinds_it_stands_in_for():
    """claunch-2ybw3.6 (review CHANGES REQUESTED @ 3edeba961): ``receipt``
    under ``strategies.default`` is carried out for the ack its fallback
    reaches, so it draws no "not applied yet" warning -- before, only the
    literal key ``ack`` was consulted and the warning fired on a receipt that
    was on."""
    warnings: list = []
    ds.normalize_mesh_delivery({"strategies": {"default": {"mode": "receipt"}}}, warnings)
    assert warnings == []
    policy = {"delivery": {"strategies": {"default": {"mode": "receipt"}}}}
    assert ds.receipt_on(policy) is True
    assert (ds.resolve_mesh(policy, ["ack"]).applied, ds.resolve_mesh(policy, ["ack"]).fallback) \
        == ("receipt", False)
    # The default's own entry, on the per-role table too.
    warnings = []
    ds.normalize_mesh_delivery(
        {"by_role": {"leader": {"default": {"mode": "receipt"}}}}, warnings)
    assert warnings == []
    # An ack entry of its own takes ack out of the default's reach: receipt
    # is then carried out nowhere and the warning comes back.
    warnings = []
    ds.normalize_mesh_delivery(
        {"strategies": {"default": {"mode": "receipt"}, "ack": "immediate"}}, warnings)
    assert len(warnings) == 1 and "receipt is not applied yet" in warnings[0]
    # And the non-receipt modes are judged where they always were.
    warnings = []
    ds.normalize_mesh_delivery({"strategies": {"say": "receipt"}}, warnings)
    assert len(warnings) == 1 and "not applied yet" in warnings[0]


def test_what_is_still_not_applied_keeps_its_warning():
    warnings: list = []
    ds.normalize_mesh_delivery({"strategies": {"say": "receipt", "fyi": "attach"}}, warnings)
    assert len(warnings) == 2 and all("not applied yet" in w for w in warnings)
    notice: list = []
    ds.normalize_notice_delivery({"kinds": {"timer": "window"}}, notice)
    assert len(notice) == 1 and "window is not applied yet" in notice[0]


def test_a_question_or_a_decision_cannot_be_given_a_window():
    for kind in ("ask", "decide"):
        with pytest.raises(ds.StrategyError):
            ds.normalize_mesh_delivery({"strategies": {kind: "window"}})


def test_the_resolver_says_what_the_mesh_applies():
    policy = {"delivery": {"strategies": {
        "say": {"mode": "window", "window_secs": 120},
        "fyi": {"mode": "window", "window_secs": 30}, "ack": "receipt"}}}
    res = ds.resolve_mesh(policy, ["say", "fyi"])
    assert (res.applied, res.window_secs, res.fallback) == ("window", 30.0, False)
    res = ds.resolve_mesh(policy, ["ack", "ack"])
    assert (res.strategy, res.applied, res.fallback) == ("receipt", "receipt", False)
    # ack rides along with whatever else is in the block
    res = ds.resolve_mesh(policy, ["ack", "say"])
    assert (res.strategy, res.applied) == ("window", "window")
    res = ds.resolve_mesh(policy, ["say", "ask"])
    assert (res.applied, res.forced) == ("immediate", True)
    # receipt on another type is configuration the mesh does not carry out
    res = ds.resolve_mesh({"delivery": {"strategies": {"say": "receipt"}}}, ["say"])
    assert (res.applied, res.fallback) == ("immediate", True)
    off = {"delivery": {"enabled": False, "strategies": policy["delivery"]["strategies"]}}
    assert ds.resolve_mesh(off, ["say"]).applied == "immediate"
    assert not ds.receipt_on(off)


# --------------------------------------------------------------------- #
# window
# --------------------------------------------------------------------- #
def test_a_window_holds_a_recipients_block_and_delivers_it_as_one(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        await mm.send("team", "w1", "lead", "one")
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == []
        await mm.send("team", "w2", "lead", "two")
        _age(mesh, "lead", 30)
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == [] and len(mesh.pending("lead")) == 2
        _age(mesh, "lead", 31)
        await _tick(mm, mesh, "lead")
        (block,) = sessions["s1"].blocks
        assert "messages: 2" in block and mesh.pending("lead") == []
        (row,) = _rows()
        assert row["strategy"] == "window" and row["applied"] == "window"
        assert row["fallback"] is False and row["messages"] == 2
        assert row["release"] == "window" and row["cap_hit"] is False
        assert row["window_secs"] == 60.0 and 61 <= row["window_wait"] < 63
        assert row["delay"] >= row["window_wait"]

    asyncio.run(run())


def test_the_window_is_one_key_and_turning_it_off_restores_delivery(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        await mm.send("team", "w1", "lead", "one")
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == []
        mm.set_policy("team", {"delivery": {"strategies": {"say": {"mode": "immediate"}}}})
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1
        assert _rows()[0]["applied"] == "immediate"

    asyncio.run(run())


def test_a_question_in_the_block_is_not_held(tmp_path, home):
    async def run():
        policy = {"delivery": {"strategies": {"default": {"mode": "window"}}}}
        mm, mesh, sessions = _team(tmp_path, policy)
        await mm.send("team", "w1", "lead", "one")
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == []
        await mm.send("team", "w2", "lead", "which one?", type="ask")
        await _tick(mm, mesh, "lead")
        (block,) = sessions["s1"].blocks
        assert "messages: 2" in block
        assert _rows()[0]["forced"] is True and "window_wait" not in _rows()[0]

    asyncio.run(run())


def test_a_decide_is_not_held(tmp_path, home):
    async def run():
        policy = {"delivery": {"strategies": {"default": {"mode": "window"}}}}
        mm, mesh, sessions = _team(tmp_path, policy)
        await mm.send("team", "w1", "lead", "approve?", type="decide")
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1

    asyncio.run(run())


def test_the_answer_to_a_recipients_own_question_is_not_held(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        asked = await mm.send("team", "lead", "w1", "which one?", type="ask")
        await _tick(mm, mesh, "w1")
        await mm.send("team", "w1", "lead", "the second", reply_to=asked["id"])
        await _tick(mm, mesh, "lead")
        (block,) = sessions["s1"].blocks
        assert "the second" in block
        row = [r for r in _rows() if r["session"] == "s1"][0]
        assert row["applied"] == "window" and row["release"] == "reply"
        assert row["window_wait"] < 5 and row["cap_hit"] is False

    asyncio.run(run())


def test_a_reply_to_something_that_was_not_a_question_waits(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        said = await mm.send("team", "lead", "w1", "status?", type="fyi")
        other = await mm.send("team", "w2", "w1", "which one?", type="ask")
        await mm.send("team", "w1", "lead", "fine", reply_to=said["id"])
        await mm.send("team", "w1", "lead", "also", reply_to=other["id"])
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == []

    asyncio.run(run())


def test_the_window_ends_before_the_door_would_refuse_senders(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        mm.set_policy("team", {"backpressure": {"enabled": True, "inbox_max": 4}})
        for body in ("one", "two"):
            await mm.send("team", "w1", "lead", body)
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == []
        await mm.send("team", "w2", "lead", "three")
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1
        (row,) = _rows()
        assert row["release"] == "cap" and row["cap_hit"] is True and row["messages"] == 3
        # until is given: a row's ``t`` is ``round(now, 3)`` and can sit up to
        # 0.5ms ahead of the ``time.time()`` that overview would take as its
        # own upper bound, which drops the row about once in 20 runs.
        assert ds.overview(0.0, until=time.time() + 1)["strategies"]["window"]["cap_hits"] == 1

    asyncio.run(run())


def test_deliver_now_does_not_wait_for_the_window(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        await mm.send("team", "w1", "lead", "one")
        await _tick(mm, mesh, "lead", force=True)
        assert len(sessions["s1"].blocks) == 1
        assert _rows()[0]["release"] == "force"

    asyncio.run(run())


def test_an_urgent_send_does_not_wait_for_the_window(tmp_path, home):
    async def run():
        policy = {"delivery": {"strategies": {"default": {"mode": "window"}}}}
        mm, mesh, sessions = _team(tmp_path, policy)
        mm._send_core(mesh, "urgent:s9", "lead", "production is down", external=True,
                      type="fyi", ref={mesh_mod.URGENT_REF_KEY: {"reason": "outage now"}})
        await _tick(mm, mesh, "lead")
        (block,) = sessions["s1"].blocks
        assert "production is down" in block
        assert _rows()[0]["release"] == "urgent"

    asyncio.run(run())


def test_a_nudge_from_the_dashboard_does_not_go_through_the_window(tmp_path, home, monkeypatch):
    """``MeshManager.nudge`` (the emergency nudge's delivery) hands its text to
    the policy dispatcher with ``force`` and never queues a mesh message, so
    there is nothing for a window to hold."""
    from claude_launcher.daemon import mesh_policy
    seen = []

    async def dispatch(mm, mesh, member, session, kind, handle, body, *, force=False):
        seen.append((kind, handle, force))
        return True

    monkeypatch.setattr(mesh_policy, "dispatch", dispatch)

    async def run():
        policy = {"delivery": {"strategies": {"default": {"mode": "window"}}}}
        mm, mesh, sessions = _team(tmp_path, policy)
        await mm.nudge("team", "lead", "look at the board")
        assert seen == [("nudge", "lead", True)]
        assert mesh.pending("lead") == []

    asyncio.run(run())


def test_the_idle_wait_starts_when_the_window_ends(tmp_path, home):
    """``busy_hold`` bounds how long a deliverable block waits for a running
    turn. A block the window held for longer than that is not typed into a
    running turn the moment the window ends."""
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        assert mm.busy_hold < 3600
        sessions["s1"].busy = True
        await mm.send("team", "w1", "lead", "one")
        _age(mesh, "lead", 3600)
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == []
        sessions["s1"].busy = False
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1
        row = _rows()[0]
        assert row["release"] == "window" and 3600 <= row["window_wait"] < 3605

    asyncio.run(run())


def test_messages_a_window_was_holding_survive_a_restart(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, WINDOW)
        await mm.send("team", "w1", "lead", "one")
        await mm.send("team", "w2", "lead", "two")
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == []

        again = MeshManager(mm.manager, root=tmp_path / "mesh")
        again.load_all()
        mesh2 = again.get("team")
        assert [m["body"] for m in mesh2.pending("lead")] == ["one", "two"]
        assert "lead" in mesh2._first_pending
        await _tick(again, mesh2, "lead")
        assert sessions["s1"].blocks == [], "the window starts over, it is not skipped"
        _age(mesh2, "lead", 61)
        await _tick(again, mesh2, "lead")
        (block,) = sessions["s1"].blocks
        assert "messages: 2" in block and mesh2.pending("lead") == []

    asyncio.run(run())


# --------------------------------------------------------------------- #
# receipt
# --------------------------------------------------------------------- #
def test_receipt_makes_a_reply_something_only_a_question_owes(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        assert ds.receipt_on(mesh.policy)
        assert expects_reply("say", mesh.policy) is False
        assert expects_reply("ask", mesh.policy) is True
        assert expects_reply("decide", mesh.policy) is False
        assert expects_reply("made-up", mesh.policy) is True
        sent = await mm.send("team", "lead", "w1", "please rebase")
        assert sent["expects_reply"] is False
        await _tick(mm, mesh, "w1")
        (block,) = sessions["s2"].blocks
        assert "needs_reply: false" in block
        assert "do not send an ack" in block and "--type say" in block
        assert "act on anything here" in block
        assert mesh.owed("w1") == []
        assert "last_asked" not in mesh.activity["w1"]

        asked = await mm.send("team", "lead", "w1", "which one?", type="ask")
        assert asked["expects_reply"] is True
        await _tick(mm, mesh, "w1")
        block = sessions["s2"].blocks[-1]
        assert "needs_reply: true" in block and "do not send an ack" in block
        assert [m["id"] for m in mesh.owed("w1")] == [asked["id"]]

    asyncio.run(run())


def test_the_note_keeps_its_wording_when_receipt_is_off():
    msgs = [{"id": "m1", "from": "a", "to": "b", "type": "say", "body": "x"}]
    plain = format_delivery("m", "b", msgs)
    assert format_delivery("m", "b", msgs, policy={}) == plain
    assert format_delivery("m", "b", msgs, policy=RECEIPT) != plain
    decide = [{"id": "m2", "from": "a", "to": "b", "type": "decide", "body": "x"}]
    block = format_delivery("m", "b", decide, policy=RECEIPT)
    assert "needs_action: true" in block and "action required" in block


def test_reply_optional_in_the_policy_is_what_expects_reply_reads():
    policy = {"reply": {"optional": ["ack", "fyi", "status"]}}
    assert expects_reply("status", policy) is False
    assert expects_reply("ping", policy) is True
    assert expects_reply("ask", {"reply": {"optional": ["ask"]}}) is True


def test_a_sender_can_read_that_a_message_was_received_without_an_ack(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        sent = await mm.send("team", "lead", ["w1", "w2"], "please rebase")
        key = f"{sent['id']}|w1"
        assert mesh.response_watches[key]["kind"] == "receipt"
        states = {r["to"]: r["state"] for r in mm.receipts("team", message_id=sent["id"])}
        assert states == {"w1": "pending", "w2": "pending"}

        await _tick(mm, mesh, "w1")
        assert key not in mesh.response_watches
        rows = {r["to"]: r for r in mm.receipts("team", sender="lead")}
        assert rows["w1"]["state"] == "received" and rows["w1"]["received_at"]
        assert rows["w2"]["state"] == "pending" and rows["w2"]["received_at"] is None
        assert [m for m in mesh.messages if m.get("type") == "ack"] == []

        again = MeshManager(mm.manager, root=tmp_path / "mesh")
        again.load_all()
        kept = {r["to"]: r["state"] for r in again.receipts("team", message_id=sent["id"])}
        assert kept == {"w1": "received", "w2": "pending"}
        assert f"{sent['id']}|w2" in again.get("team").response_watches

    asyncio.run(run())


def test_receipts_names_a_message_it_cannot_find(tmp_path, home):
    mm, mesh, _ = _team(tmp_path, RECEIPT)
    with pytest.raises(mesh_mod.MeshError):
        mm.receipts("team", message_id="msg-nope")
    with pytest.raises(mesh_mod.MeshError):
        mm.receipts("team")


def test_the_timeout_warning_is_about_receipt_not_about_an_ack(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        sent = await mm.send("team", "lead", "w1", "please rebase")
        sessions["s2"].held = True      # the message cannot be typed in
        await _tick(mm, mesh, "w1")
        mm._response_watch_tick(mesh)
        assert [m for m in mesh.messages if m["from"] == "policy"] == []

        # the recipient speaking does not make an unreceived message received
        await mm.send("team", "w1", "w2", "unrelated", type="fyi")
        assert f"{sent['id']}|w1" in mesh.response_watches
        assert loops.reply_waits("s1", mm) == []

        watch = mesh.response_watches[f"{sent['id']}|w1"]
        watch["sent_at"] = (
            datetime.now(timezone.utc) - timedelta(minutes=11)
        ).isoformat(timespec="seconds")
        mm._response_watch_tick(mesh)
        mm._response_watch_tick(mesh)
        notices = [m for m in mesh.messages if m["from"] == "policy"]
        assert len(notices) == 1 and notices[0]["to"] == "lead"
        assert "has not reached w1's terminal" in notices[0]["body"]
        assert "no ack" not in notices[0]["body"]

    asyncio.run(run())


def test_a_received_message_draws_no_warning_however_long_nobody_acks(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        await mm.send("team", "lead", "w1", "please rebase")
        await _tick(mm, mesh, "w1")
        assert mesh.response_watches == {}
        mm._response_watch_tick(mesh)
        assert [m for m in mesh.messages if m["from"] == "policy"] == []

    asyncio.run(run())


def test_an_ack_only_block_is_recorded_and_not_typed_in(tmp_path, home):
    async def run():
        # The send-time rule refuses an ack on a receipt mesh (claunch-uob9j),
        # so acks already on the record are put there under the default policy
        # and the mesh turns to receipt before delivery. The delivery-side
        # behaviour this test measures is unchanged.
        mm, mesh, sessions = _team(tmp_path)
        await mm.send("team", "w1", "lead", "noted", type="ack")
        await mm.send("team", "w2", "lead", "ok", type="ack")
        mm.set_policy("team", RECEIPT)
        await _tick(mm, mesh, "lead")
        assert sessions["s1"].blocks == [] and mesh.pending("lead") == []
        assert _rows() == []
        (row,) = _rows("receipt")
        assert row["session"] == "s1" and row["messages"] == 2
        assert row["from"] == ["w1", "w2"] and row["applied"] == "receipt"
        assert "last_delivered" not in mesh.activity.get("lead", {})
        # until is given for the same reason as in the cap test above: the
        # receipt row's ``t`` may sit 0.5ms ahead of overview's own upper bound.
        view = ds.overview(0.0, until=time.time() + 1)
        assert view["deliveries"] == 0
        assert view["receipts"] == {"blocks": 1, "messages": 2, "sessions": 1}
        # still on the record for anyone who asks
        assert [m["body"] for m in mesh.messages if m.get("type") == "ack"] == ["noted", "ok"]

    asyncio.run(run())


def test_an_ack_beside_something_else_is_typed_in_with_it(tmp_path, home):
    async def run():
        # Sends happen under the default policy for the same reason as above:
        # an ack addressed to a receipt mesh is refused at send now.
        mm, mesh, sessions = _team(tmp_path)
        await mm.send("team", "w1", "lead", "noted", type="ack")
        await mm.send("team", "w2", "lead", "done: abc123", type="fyi")
        mm.set_policy("team", RECEIPT)
        await _tick(mm, mesh, "lead")
        (block,) = sessions["s1"].blocks
        assert "noted" in block and "done: abc123" in block
        assert _rows("receipt") == []

    asyncio.run(run())


def test_receipt_is_one_key_and_a_role_can_keep_its_acks(tmp_path, home):
    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        mm.set_policy("team", {"delivery": {"by_role": {"leader": {"ack": "immediate"}}}})
        # The leader's role keeps acks immediate, so w1's ack is delivered.
        await mm.send("team", "w1", "lead", "noted", type="ack")
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1
        # w1 has no such override: an ack addressed to it would be recorded,
        # never typed in, so the send is refused (claunch-uob9j).
        with pytest.raises(MeshError):
            await mm.send("team", "lead", "w1", "thanks", type="ack")

        mm.set_policy("team", {"delivery": {"strategies": {"ack": {"mode": "immediate"}}}})
        assert not ds.receipt_on(mesh.policy)
        assert expects_reply("say", mesh.policy) is True
        await mm.send("team", "lead", "w1", "thanks again", type="ack")
        await _tick(mm, mesh, "w1")
        assert len(sessions["s2"].blocks) == 1

    asyncio.run(run())


def test_an_ack_does_not_wake_a_sleeping_member(tmp_path, home):
    async def run():
        # The ack is put on the record before the mesh turns to receipts: a
        # fresh ack addressed to a receipt mesh is refused at send now
        # (claunch-uob9j). The delivery-side rule this test measures is
        # unchanged.
        mm, mesh, sessions = _team(tmp_path)
        sessions["s1"].exited = True
        mm._asleep = lambda name: True
        woken = []
        mm.manager.wake_soon = lambda name, by="": woken.append(name)
        await mm.send("team", "w1", "lead", "noted", type="ack")
        mm.set_policy("team", RECEIPT)
        await _tick(mm, mesh, "lead")
        assert woken == [] and mesh.pending("lead") == []
        await mm.send("team", "w1", "lead", "real news")
        await _tick(mm, mesh, "lead")
        assert woken == ["s1"]

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the two together, and the third trial left as a measurement
# --------------------------------------------------------------------- #
def test_window_receipt_and_an_observed_fyi_side_by_side(tmp_path, home):
    """Trial 3 (delayed fyi) is not applied: ``observe`` records what attach
    would have done and the fyi is typed in at once."""
    async def run():
        policy = {"delivery": {"strategies": {
            "say": {"mode": "window", "window_secs": 60}, "ack": "receipt",
            "fyi": {"mode": "observe", "as": "attach"}}}}
        mm, mesh, sessions = _team(tmp_path, policy)
        await mm.send("team", "w1", "lead", "merged", type="fyi")
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1
        (row,) = _rows()
        assert row["strategy"] == "observe" and row["applied"] == "immediate"
        assert row["observe"][0]["as"] == "attach"

        # An ack already on the record (a wire forward: ``msg_id`` set) is what
        # the delivery-side receipt rule still absorbs; a fresh local ack is
        # refused at send on a receipt mesh now (claunch-uob9j).
        mm._send_core(mesh, "w1", "lead", "noted", type="ack", msg_id="msg-wire-1")
        await _tick(mm, mesh, "lead")
        await mm.send("team", "w1", "lead", "one")
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 1
        _age(mesh, "lead", 61)
        await _tick(mm, mesh, "lead")
        assert len(sessions["s1"].blocks) == 2
        assert len(_rows("receipt")) == 1

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the ack rule travels with the target (claunch-uob9j)
# --------------------------------------------------------------------- #
def test_send_reports_the_target_meshs_ack_rule(tmp_path, home):
    """The sender learns the rule from the send result, not from the note it
    last read on some other mesh (the s7458 mix-up)."""
    async def run():
        mm, mesh, sessions = _team(tmp_path)
        plain = await mm.send("team", "w1", "lead", "one")
        assert plain["ack"] == "immediate"
        mm.set_policy("team", RECEIPT)
        recorded = await mm.send("team", "w1", "lead", "two", type="say")
        assert recorded["ack"] == "receipt"

    asyncio.run(run())


def test_an_ack_is_refused_on_a_receipt_mesh_and_the_text_as_say_arrives(
    tmp_path, home,
):
    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        with pytest.raises(MeshError) as caught:
            await mm.send("team", "w1", "lead", "taking it", type="ack")
        message = str(caught.value)
        assert "receipt" in message and "--type say" in message
        # Refused before the append: nothing was recorded behind the sender.
        assert all(m.get("type") != "ack" for m in mesh.messages)
        # The guidance works: the same text as a say is delivered.
        sent = await mm.send("team", "w1", "lead", "taking it", type="say")
        await _tick(mm, mesh, "lead")
        assert "taking it" in sessions["s1"].blocks[-1]
        assert sent["ack"] == "receipt"

    asyncio.run(run())


def test_a_long_ack_is_delivered_on_an_immediate_mesh_with_a_warning(
    tmp_path, home,
):
    async def run():
        mm, mesh, sessions = _team(tmp_path)
        body = "x" * mesh_mod.ACK_LONG_CHARS
        sent = await mm.send("team", "w1", "lead", body, type="ack")
        assert sent["ack"] == "immediate"
        assert sent["ack_warning"]
        assert str(mesh_mod.ACK_LONG_CHARS) in sent["ack_warning"]
        await _tick(mm, mesh, "lead")
        assert body in sessions["s1"].blocks[-1]
        short = await mm.send("team", "w1", "lead", "ok", type="ack")
        assert short["ack_warning"] is None

    asyncio.run(run())


def test_the_receipt_note_names_the_mesh_it_is_about():
    """A note carried from one mesh must not read as the rule elsewhere."""
    msgs = [{"id": "m1", "from": "a", "to": "b", "type": "say", "body": "x"}]
    first = yaml.safe_load(format_delivery("alpha-mesh", "b", msgs, policy=RECEIPT))
    second = yaml.safe_load(format_delivery("beta-mesh", "b", msgs, policy=RECEIPT))
    assert "alpha-mesh" in first["note"] and "beta-mesh" not in first["note"]
    assert "beta-mesh" in second["note"] and "alpha-mesh" not in second["note"]


def test_fyi_decide_and_say_classification_is_unchanged_by_the_ack_rule(
    tmp_path, home,
):
    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        assert expects_reply("say", mesh.policy) is False
        assert expects_reply("fyi", mesh.policy) is False
        assert expects_reply("decide", mesh.policy) is False
        assert expects_reply("ask", mesh.policy) is True
        fyi = await mm.send("team", "lead", "w1", "status", type="fyi")
        assert fyi["expects_reply"] is False
        decide = await mm.send("team", "lead", "w1", "pick one", type="decide")
        assert decide["expects_reply"] is False
        asked = await mm.send("team", "lead", "w1", "which?", type="ask")
        assert asked["expects_reply"] is True
        # Only acks are folded into the receipt record; the rest is typed in.
        await _tick(mm, mesh, "w1")
        assert "status" in sessions["s2"].blocks[-1]

    asyncio.run(run())
def test_the_skill_defers_the_ack_rule_to_the_blocks_note():
    text = mesh_install.SKILL_MD
    assert "delivery.strategies.ack.mode=receipt" in text
    assert "claunch mesh receipts MESH <msgid>" in text
    assert "The block's `note` is the ack rule for that mesh" in text


def test_the_cli_has_the_receipts_command():
    import argparse
    from claude_launcher import cli_mesh
    assert callable(cli_mesh._cmd_receipts)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    cli_mesh.register(sub)
    args = parser.parse_args(["mesh", "receipts", "team", "msg-1"])
    assert args.func is cli_mesh._cmd_receipts and args.id == "msg-1"


def test_the_receipts_route_reports_per_recipient_state(tmp_path, home, monkeypatch):
    from aiohttp.test_utils import make_mocked_request
    from aiohttp import web
    from claude_launcher.daemon import api

    async def run():
        mm, mesh, sessions = _team(tmp_path, RECEIPT)
        monkeypatch.setattr(api, "_mesh_mgr", lambda request: mm)
        sent = await mm.send("team", "lead", "w1", "please rebase")
        await _tick(mm, mesh, "w1")
        app = web.Application()

        def get(query):
            req = make_mocked_request(
                "GET", f"/api/mesh/team/receipts?{query}", app=app,
                match_info={"mesh": "team"})
            return api.h_mesh_receipts(req)

        ok = await get(f"id={sent['id']}")
        body = json.loads(ok.text)
        assert ok.status == 200 and body["receipt"] is True
        assert [(r["to"], r["state"]) for r in body["receipts"]] == [("w1", "received")]
        assert (await get("id=msg-nope")).status == 404
        assert (await get("")).status == 400

    asyncio.run(run())
