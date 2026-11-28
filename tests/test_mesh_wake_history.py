"""The message record a wait reads when it is entered (claunch-gbja0).

``wait.wake`` is woken by a delivery that lands while the wait is awaiting.
A message that arrives while the run is still finishing the step that asks for
the answer is typed in before the wait exists; the engine's wait entry looks
it back up in this record instead of the daemon keeping unmatched deliveries
as state.

What the record has to give the engine is what the delivery hook gives it:
one row per message actually addressed to this member, with the type and the
body *this* member experienced (a sectioned batch hands each recipient its own
addendum, and a typed signal lives on the first line of exactly that text).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import MeshManager

from test_spawn_api import _manager, _register_py_harness


def _iso(delta_seconds: float = 0.0) -> str:
    at = datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)
    return at.isoformat(timespec="seconds")


def test_the_record_holds_what_was_typed_into_the_session(home, tmp_path):
    """One row per message addressed to the session, oldest first, in the
    shape delivery handed the engine, and nothing from before the window."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("m")
        for name in ("s7001", "s7002"):
            mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
        try:
            await mm.join("m", "s7001")
            await mm.join("m", "s7002")
            since = _iso(-1)
            mine = await mm.send("m", "s7002", "s7001", "landing: rebase abc1234",
                                 type="say")
            await mm.send("m", "s7002", "s7002", "not addressed to s7001")
            rows = mm.wake_history("s7001", since)
            assert [r["id"] for r in rows] == [mine["id"]]
            assert rows[0]["from"] == "s7002" and rows[0]["type"] == "say"
            assert rows[0]["body"].startswith("landing: rebase")
            # A window after the message reads nothing: the cutoff is honoured.
            assert mm.wake_history("s7001", _iso(60)) == []
            # Nobody's session, nothing to read.
            assert mm.wake_history("", since) == []
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_sectioned_batch_gives_the_session_its_own_text(home, tmp_path):
    """The typed signal is read off the text this recipient got: the shared
    preamble plus its own section, never another member's addendum."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("m")
        for name in ("s7001", "s7002", "s7003"):
            mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
        try:
            for name in ("s7001", "s7002", "s7003"):
                await mm.join("m", name)
            since = _iso(-1)
            await mm.send("m", "s7002", ["s7001", "s7003"], "shared preamble",
                          sections={"s7001": {"text": "landing: remeasure abc",
                                              "type": "say"},
                                    "s7003": {"text": "landing: decline abc",
                                              "type": "fyi"}})
            rows = {r["id"]: r for r in mm.wake_history("s7001", since)}
            assert len(rows) == 1
            row = next(iter(rows.values()))
            assert "landing: remeasure" in row["body"]
            assert "landing: decline" not in row["body"]
            assert row["type"] == "say"
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_an_ack_a_receipt_would_absorb_is_left_out_of_the_record(home, tmp_path):
    """An ack the mesh records instead of typing in never started a turn, so it
    must not end a wait either (claunch-gbja0).

    The rule is per message and errs on the quiet side: an ack that rode in a
    mixed block is typed in whole and a delivery on it does wake today, and
    this still leaves it out of the entry lookup. Its senders are accepted by
    ``wake_matches`` on the ``from`` arm alone, so without the rule an ack from
    the landing owner would wake the wait at entry -- something a delivery
    could never do.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("m")
        for name in ("s7001", "s7002"):
            mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
        try:
            for name in ("s7001", "s7002"):
                await mm.join("m", name)
            since = _iso(-1)
            await mm.send("m", "s7002", "s7001", "ack", type="ack")
            await mm.send("m", "s7002", "s7001", "hello", type="say")
            # The default mesh delivery types every block in, the ack included.
            assert [r["type"] for r in mm.wake_history("s7001", since)] == ["ack", "say"]
            mm.set_policy(
                "m", {"delivery": {"strategies": {"ack": {"mode": "receipt"}}}})
            # With receipts on, the ack is recorded rather than typed: it is no
            # longer something the entry may wake on. The say is untouched.
            assert [r["type"] for r in mm.wake_history("s7001", since)] == ["say"]
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())
