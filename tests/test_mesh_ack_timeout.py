"""The ack timeout: a clock on mail the mesh had only ever accounted for.

Every ledger in ``mesh.py`` counted; none of them aged. A delivered question
stayed owed until the member answered it or an operator wrote it off by hand,
and a queued message kept weighing on ``backpressure.inbox_max`` until it was
delivered. Both closures need the member's terminal to still be there.

When it is not, neither can ever happen. The delivery worker holds an exited
member's cursor and returns, so its ``pending`` never falls; past the cap,
``_send_core`` refuses every later 1:1 send with :class:`MeshBusy` and queues
nothing. That is a wall, not a gate — it never comes down, and the bounce a
sender reads ("wait about 90s and re-send") is advice that cannot come true.

This was observed, not imagined. On the mesh these tests were written for,
four members sat past a cap of four with their sessions exited; the leader hit
the refusal three times, recorded the cause three different ways, and spent 73
minutes waiting on a report that had no path to arrive.

What the tests below hold on to:

* the door reopens ON ITS OWN once mail ages past ``door_secs``, and the aged
  mail is still queued — the timeout forgives the CAP, it does not drop mail;
* a debt past ``owed_secs`` leaves the ledger, so a question nobody can answer
  stops being counted against a member forever;
* the nudger and the ledger expire together, because a heartbeat chasing a
  debt the dashboard has written off is the disagreement ``Mesh.owed``'s
  docstring exists to forbid;
* a joining member inherits none of the log it arrived after.
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from claude_launcher import store
from claude_launcher.daemon import mesh_policy
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import Member, MeshBusy, MeshManager

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    line = line.strip()\n"
    "    if line == 'quit':\n"
    "        print('BYE')\n"
    "        break\n"
    "    print('echo:' + line)\n"
)


def _register_py_harness() -> None:
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


async def _wait_screen(session, needle: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if needle in "\n".join(session.capture()):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{needle!r} never appeared on screen")


def _age(mesh, handle: str, secs: float) -> None:
    """Backdate everything queued for ``handle`` by ``secs``.

    The clock is read from the message's own ``ts`` rather than a monotonic
    stamp, precisely so that ageing is expressible: the debts this timeout
    exists for outlive daemon restarts, and a monotonic timer would forget
    them at the moment they matter most.
    """
    then = (datetime.now(timezone.utc) - timedelta(seconds=secs)).isoformat(
        timespec="seconds"
    )
    for msg in mesh.pending(handle):
        msg["ts"] = then


# --------------------------------------------------------------------- #
# policy
# --------------------------------------------------------------------- #
def test_the_section_ships_on_because_the_gate_it_releases_does():
    """``backpressure`` is enabled by default; shipping its release valve
    disabled is what turned a pacing gate into a permanent wall.

    Both waits validate as durations, and 0 is the documented "never
    expires" rather than a rejected value — that IS the old behaviour, and a
    mesh must be able to ask for it.
    """
    at = mesh_policy.default_policy()["ack_timeout"]
    assert at["enabled"] is True
    assert at["owed_secs"] > 0 and at["door_secs"] > 0

    base = mesh_policy.default_policy()
    got = mesh_policy.merge_policy(base, {"ack_timeout": {"door_secs": 30.0}})
    assert got["ack_timeout"]["door_secs"] == 30.0
    assert got["ack_timeout"]["enabled"] is True      # untouched keys survive

    off = mesh_policy.merge_policy(
        base, {"ack_timeout": {"owed_secs": 0, "door_secs": 0}}
    )
    assert off["ack_timeout"]["owed_secs"] == 0.0
    assert off["ack_timeout"]["door_secs"] == 0.0

    for bad in ({"owed_secs": "soon"}, {"door_secs": -1}, {"nope": 1}):
        with pytest.raises(mesh_policy.PolicyError):
            mesh_policy.merge_policy(base, {"ack_timeout": bad})

    # A mesh.json from before the section existed still loads, and loads WITH
    # it: an old file must not silently keep the wall.
    old = mesh_policy.load_policy({"backpressure": {"inbox_max": 3}})
    assert old["ack_timeout"] == mesh_policy.default_policy()["ack_timeout"]


def _watched(mm, mesh, *, minutes: float, type: str = "ask"):
    """Send lead -> worker, mark it delivered, and backdate the watch."""
    async def go():
        sent = await mm.send("team", "lead", "worker", "please check", type=type)
        original = next(m for m in mesh.messages if m["id"] == sent["id"])
        mm._watch_delivered_responses(mesh, "worker", [original])
        watch = next(iter(mesh.response_watches.values()))
        watch["delivered_at"] = (
            datetime.now(timezone.utc) - timedelta(minutes=minutes)
        ).isoformat(timespec="seconds")
        return sent
    return go


def _team(tmp_path, name="mesh"):
    mm = MeshManager(_manager(), root=tmp_path / name)
    mesh = mm.create("team")
    mesh.members = {
        "lead": Member("lead", "s1"),
        "worker": Member("worker", "s2"),
    }
    mm._persist_def(mesh)
    mm.set_policy("team", {"backpressure": {"inbox_max": 0}})
    return mm, mesh


def test_the_sender_is_told_once_at_ten_minutes_and_not_again(tmp_path):
    """One notice per unanswered message, and the receipt outlives a restart.

    Four notices at 5/10/15/20 minutes is what this replaced. The ledger is
    cleared by anything the recipient says, so a watch still standing at ten
    minutes is one nobody has spoken to at all, and repeating that does not
    make it more true: one mesh had spent 424 notices on 106 watches.
    """
    async def run():
        mm, mesh = _team(tmp_path)
        sent = await _watched(mm, mesh, minutes=9)()
        mm._persist_cursors(mesh)

        restarted = MeshManager(_manager(), root=tmp_path / "mesh")
        restarted.load_all()
        loaded = restarted.get("team")
        restarted._response_watch_tick(loaded)
        assert [m["id"] for m in loaded.messages if m["from"] == "policy"] == []

        watch = next(iter(loaded.response_watches.values()))
        watch["delivered_at"] = (
            datetime.now(timezone.utc) - timedelta(minutes=11)
        ).isoformat(timespec="seconds")
        restarted._response_watch_tick(loaded)
        notices = [m for m in loaded.messages if m["from"] == "policy"]
        assert [m["id"] for m in notices] == [
            f"response-nudge-{sent['id']}-worker-1"
        ]
        assert "after 10 minutes" in notices[0]["body"]

        for extra in (20, 40, 90):
            watch["delivered_at"] = (
                datetime.now(timezone.utc) - timedelta(minutes=extra)
            ).isoformat(timespec="seconds")
            restarted._response_watch_tick(loaded)
        assert len([m for m in loaded.messages if m["from"] == "policy"]) == 1

    asyncio.run(run())


def test_anything_the_recipient_says_settles_the_watch(tmp_path):
    """The closing rule is ``Mesh.owed``'s, not a threaded reply alone.

    ``owed`` walks back from the newest message and stops at the member's own
    last send, so any message closes everything delivered beforehand. While
    this ledger waited for a ``reply_to`` and ``owed`` accepted anything, the
    two drifted: one mesh read 0 owed and 107 watches on the same roster at
    the same moment, and only the agent could see the 107.
    """
    async def run():
        mm, mesh = _team(tmp_path)
        await _watched(mm, mesh, minutes=1)()
        assert len(mesh.response_watches) == 1
        # No reply_to, a different type, and not even about that message.
        await mm.send("team", "worker", "lead", "on something else", type="say")
        assert not mesh.response_watches

    asyncio.run(run())


def test_a_watch_on_an_exited_recipient_stops_being_carried(tmp_path):
    """An exited session cannot answer, so the wait is over.

    Without this the watch outlives the session it names and keeps its line
    in the sender's rebrief for as long as the mesh exists; one mesh was
    carrying such a watch 18 days after the recipient exited. The sender is
    not told here: ``_report_stranded`` already says who has gone.
    """
    async def run():
        mm, mesh = _team(tmp_path)
        await _watched(mm, mesh, minutes=30)()
        assert len(mesh.response_watches) == 1

        gone = [{"handle": "worker", "session": "s2", "state": "exited"}]
        mm.stranded_recipients = lambda _mesh, _handles: gone
        mm._response_watch_tick(mesh)
        assert not mesh.response_watches
        # Dropped, not announced — the notice would be the second clock.
        assert [m for m in mesh.messages if m["from"] == "policy"] == []

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the door
# --------------------------------------------------------------------- #
def test_an_undelivered_backlog_stops_holding_the_door_shut(home, tmp_path):
    """The deadlock, and its release, for a receiver that is still reading.

    A backlog that is not being delivered held the cap shut for as long as
    it sat there: every later 1:1 send refused, nothing queued, no path
    back. Here the same queue ages past ``door_secs`` and the door opens by
    itself — while the aged mail stays exactly where it was, because it is
    still going to be delivered.

    The session below stays LIVE, which is what this test is now about. The
    aging is for a queue that can still drain; a receiver whose session has
    exited is weighed on its full depth instead
    (``test_an_exited_receiver_stays_shut_after_its_mail_ages_out`` in
    tests/test_mesh_backpressure.py), because nothing consumes that queue
    and the reopening had no end.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        # No delivery worker: everything sent stays pending, which is how an
        # exited member's queue behaves anyway (the worker holds its cursor).
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        for name in ("s1", "s2"):
            mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
        await mm.join("team", "s1", handle="lead")
        await mm.join("team", "s2", handle="w1")
        mm.set_policy("team", {
            "backpressure": {"inbox_max": 2, "retry_after": 45.0},
            "ack_timeout": {"door_secs": 600.0},
        })
        mesh = mm.get("team")

        for n in range(2):
            await mm.send("team", "lead", "w1", f"do task {n}")
        assert len(mesh.pending("w1")) == 2

        # The wall: at the cap, the next send is refused and not queued.
        with pytest.raises(MeshBusy) as caught:
            await mm.send("team", "lead", "w1", "and this one")
        assert caught.value.entries[0]["queued"] == 2
        assert "Nothing was queued" in str(caught.value)
        assert len(mesh.messages) == 2

        # Nothing about that changes on its own while the mail is fresh.
        with pytest.raises(MeshBusy):
            await mm.send("team", "lead", "w1", "still nothing")

        # Age it past the door. Only the CAP forgives — the mail is untouched.
        _age(mesh, "w1", 900.0)
        assert mm.inbox_depth(mesh, "w1") == 2      # still waiting for it
        assert mm.countable_inbox(mesh, "w1") == 0  # but no longer weighed
        assert mm.congested_recipients(mesh, ["w1"]) == []

        got = await mm.send("team", "lead", "w1", "reaches it now")
        assert got["recipients"] == ["w1"]
        # Queued behind the aged mail, in order: the older messages were
        # never dropped, so a respawn still gets all three.
        assert [m["body"] for m in mesh.pending("w1")] == [
            "do task 0", "do task 1", "reaches it now",
        ]

        # And the bucket refills: one fresh message is under a cap of two,
        # two is at it. A live terminal whose queue is not moving takes
        # inbox_max per door_secs.
        await mm.send("team", "lead", "w1", "one more")
        with pytest.raises(MeshBusy):
            await mm.send("team", "lead", "w1", "over again")

        await mgr.shutdown_all()

    asyncio.run(run())


def test_turning_the_door_clock_off_restores_the_permanent_wall(home, tmp_path):
    """``door_secs: 0`` is the pre-timeout behaviour, and a mesh may ask for
    it — but it must be an explicit choice, not the default it used to be."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        for name in ("s1", "s2"):
            mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
        await mm.join("team", "s1", handle="lead")
        await mm.join("team", "s2", handle="w1")
        mm.set_policy("team", {
            "backpressure": {"inbox_max": 2},
            "ack_timeout": {"door_secs": 0},
        })
        mesh = mm.get("team")

        for n in range(2):
            await mm.send("team", "lead", "w1", f"m{n}")
        _age(mesh, "w1", 86_000.0)  # a day old and still weighed
        assert mm.countable_inbox(mesh, "w1") == 2
        with pytest.raises(MeshBusy):
            await mm.send("team", "lead", "w1", "refused forever")

        await mgr.shutdown_all()

    asyncio.run(run())


def test_undatable_mail_is_never_forgiven_by_either_clock(home, tmp_path):
    """A message the clock cannot date is counted, not expired.

    A timeout that forgave what it could not measure would turn a parsing
    difference (an older daemon, a hand-edited log) into silently dropped
    backpressure — failing open on exactly the evidence it needs.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        for name in ("s1", "s2"):
            mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
        await mm.join("team", "s1", handle="lead")
        await mm.join("team", "s2", handle="w1")
        mm.set_policy("team", {
            "backpressure": {"inbox_max": 2},
            "ack_timeout": {"door_secs": 1.0},
        })
        mesh = mm.get("team")

        for n in range(2):
            await mm.send("team", "lead", "w1", f"m{n}")
        for msg in mesh.pending("w1"):
            msg["ts"] = "not-a-timestamp"
        assert mm.countable_inbox(mesh, "w1") == 2
        with pytest.raises(MeshBusy):
            await mm.send("team", "lead", "w1", "refused")

        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the ledger
# --------------------------------------------------------------------- #
def test_a_joiner_owes_nothing_from_before_it_arrived(home, tmp_path):
    """A member's cursor jumps to the end of the log when it joins, which
    made every earlier message read as "already delivered" to it.

    ``owed_all`` then walked back to the member's own last send — and a
    member that has never spoken has no such floor, so it was charged with
    the entire history it arrived after. Observed as a session fifteen
    minutes old owing seven messages, the oldest sent seven hours before it
    existed. Its join is the floor.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        for name in ("s1", "s2", "s3"):
            mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
        await mm.join("team", "s1", handle="lead")
        await mm.join("team", "s2", handle="w1")
        mesh = mm.get("team")

        # History the newcomer was not here for, broadcast and reply-expecting.
        for n in range(3):
            await mm.send("team", "lead", "*", f"old notice {n}", type="ask")
        old = (
            datetime.now(timezone.utc) - timedelta(seconds=3600)
        ).isoformat(timespec="seconds")
        for msg in mesh.messages:
            msg["ts"] = old

        await mm.join("team", "s3", handle="w2")
        assert mesh.cursors["w2"] == len(mesh.messages)  # the jump itself
        assert mesh.owed("w2") == [], "a joiner inherited the backlog as debt"

        # It does owe what arrives AFTER it joins.
        await mm.send("team", "lead", "w2", "welcome, respond", type="ask")
        mesh.cursors["w2"] = len(mesh.messages)  # as delivery would
        assert [m["body"] for m in mesh.owed("w2")] == ["welcome, respond"]

        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the heartbeat
# --------------------------------------------------------------------- #
def test_the_heartbeat_finally_has_a_condition_under_which_it_gives_up(
    home, tmp_path, monkeypatch
):
    """Before the timeout the heartbeat chased forever.

    It backs off — doubling to ``max_interval`` — but backing off is not
    stopping, and nothing in the loop ever concluded that an answer was not
    coming. The only exits were the member speaking, an operator dismissing
    the mail, or the edge being cut; the first is impossible for a member
    whose session has gone, and the other two need a human. So the nudge
    outlived every debt it was sent about.

    It now stops when the ledger writes the debt off, because ``unanswered``
    is the watermark CONFIRMED against ``Mesh.owed`` rather than the
    watermark alone. That is the same settlement ``_mark_member_edge`` and
    ``dismiss`` perform by hand at their mutation sites — generalised,
    because expiry has no mutation site to hook: it happens by time passing.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        mm.start()
        mm.create("hb")
        a = mgr.create(SessionDef(name="a1", harness="py", cwd=str(tmp_path)))
        b = mgr.create(SessionDef(name="b1", harness="py", cwd=str(tmp_path)))
        await _wait_screen(a, "READY")
        await _wait_screen(b, "READY")
        await mm.join("hb", "a1", handle="leader")
        await mm.join("hb", "b1", handle="worker_b")
        mesh = mm.get("hb")
        mm.set_policy("hb", {
            "heartbeat": {"enabled": True, "interval": 1.0},
            "ack_timeout": {"owed_secs": 600.0},
        })

        fired: list = []
        monkeypatch.setattr(
            mesh_policy, "dispatch",
            lambda *a, **k: fired.append(a[4]) or asyncio.sleep(0),
        )

        await mm.send("hb", "leader", "worker_b", "please reply", type="ask")
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and mesh.pending("worker_b"):
            await asyncio.sleep(0.1)
        assert not mesh.pending("worker_b")
        await mgr.get("b1").wait_for("idle", timeout=20.0, threshold=0.5)

        # The delivery worker runs this same policy tick on its own clock
        # (``_POLL``), so once the member is idle with the debt standing it
        # chases without being asked -- and its dispatches land in ``fired``
        # indistinguishable from the ones below. How many it gets in before
        # this line is a function of how loaded the machine is, which is not
        # something a test may assert on. Stop the workers: from here the
        # only ticks are the ones written out below.
        await mm.shutdown()

        # Shutting the workers down does not undo what the last of their
        # ticks did: a heartbeat they fired an instant earlier was typed into
        # b1, which re-arms that session's activity clock -- so on a loaded
        # machine the member is still "not idle" when the measured tick runs
        # and the tick, which chases idle members only, fires nothing (seen
        # as "the heartbeat never armed" under -n 4/-n 8). Quiet is part of
        # what the measured tick decides on, so wait for it, bounded.
        await mgr.get("b1").wait_for("idle", timeout=20.0, threshold=0.5)

        # Normalise what that worker left behind -- one chase under load,
        # none when the machine was quiet -- so the measured tick starts
        # from the same place either way.
        mesh.activity.setdefault("worker_b", {"anchor": 0.0})["hb_next"] = 0.0
        await mesh_policy.tick(mm, mesh)

        # It chases while the debt stands, and keeps chasing: the nudge is
        # re-armed after each one, so a forced-due tick fires again.
        fired.clear()
        mesh.activity["worker_b"]["hb_next"] = 0.0
        await mesh_policy.tick(mm, mesh)
        assert fired == ["heartbeat"], "the heartbeat never armed"

        # Age the debt past owed_secs. The member still has not spoken, no
        # operator has touched anything, and the edge is intact — the three
        # closures that existed before are all unavailable here.
        mesh.members["worker_b"].joined_at = (
            datetime.now(timezone.utc) - timedelta(seconds=1800)
        ).isoformat(timespec="seconds")
        for msg in mesh.owed_all("worker_b"):
            msg["ts"] = (
                datetime.now(timezone.utc) - timedelta(seconds=900)
            ).isoformat(timespec="seconds")
        assert mesh.owed("worker_b") == []
        # owed_all is deliberately unaged: it is the window a dismissal set
        # is pruned against, and pruning against an expiring view would
        # forget write-offs that are still doing work.
        assert len(mesh.owed_all("worker_b")) == 1
        # The activity report is what the policy engine reads, so the ledger
        # and the nudger are held together there: written off is written off.
        report = mm._activity_report(mesh)["worker_b"]
        assert report["unanswered"] is False and report["owed"] == 0
        fired.clear()
        mesh.activity["worker_b"]["hb_next"] = 0.0
        await mesh_policy.tick(mm, mesh)
        assert fired == [], "the heartbeat outlived the debt it was sent about"

        await mm.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())
