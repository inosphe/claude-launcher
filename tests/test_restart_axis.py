"""The restart axis: why a row is not running when a daemon restart is why
(claunch-fa83c.1, design claunch-fa83c).

A daemon restart with the PTY host off ends every live session on the way
down (``shutdown_all(reason="restart")``) and brings them back on the next
boot. Between those two moments a record is an *ended* one by every reading
``session_category`` gives, and the rail drew "killed by daemon [restart]"
for a session that was on its way back. The axis below answers that second
question without changing the first one's words: nothing it reports is
stored, so a boot that dies before it restores a record cannot leave a stale
"restarting" behind.

Two halves are pinned here:

* :func:`session.restart_state` / :func:`session.restart_axis` -- the
  judgment over the six state fields plus the three daemon-life facts;
* ``GET /api/sessions`` -- every projection carries this boot's reading
  (``boot``) and says ``partial`` while the fleet is still being restored,
  and rows on the axis carry ``restart`` in the rail and listing cuts.
"""

from __future__ import annotations

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.session import (
    DeadSession,
    RESTART_DRAINING,
    RESTART_FAILED,
    RESTART_NONE,
    RESTART_QUEUED,
    RESTART_STATES,
    RESTART_WAKING,
    restart_axis,
    restart_state,
    session_category,
)
from test_daemon_e2e import _manager

T0 = "2026-11-01T00:00:00+00:00"
RESTART_ACTOR = {"kind": "daemon", "reason": "restart"}


class _Record:
    """The six state fields plus the definition, as the judgment reads them.

    A hand-built stand-in, because the table below is the contract: a record
    built through ``DeadSession`` would tie the table to the constructor's
    argument list rather than to the fields the function reads.
    """

    def __init__(self, *, exited=False, archived_at=None, paused_at=None,
                 held_at=None, delayed_at=None, failed_at=None, ended_by=None,
                 restore=True):
        self.exited = exited
        self.archived_at = archived_at
        self.paused_at = paused_at
        self.held_at = held_at
        self.delayed_at = delayed_at
        self.failed_at = failed_at
        self.ended_by = ended_by
        self.sdef = SessionDef(name="s1", harness="claude", restore=restore)


#: ``(label, kwargs, daemon-life kwargs, expected state)``. Every branch of
#: :func:`restart_state`, in the order it tests them.
TABLE = [
    ("running", {}, {}, RESTART_NONE),
    ("a person's kill", {"exited": True, "ended_by": {"kind": "user"}}, {}, RESTART_NONE),
    ("a plain kill", {"exited": True}, {}, RESTART_NONE),
    ("the drain, no restore owed yet",
     {"exited": True, "ended_by": RESTART_ACTOR}, {}, RESTART_NONE),
    ("the drain, while this boot restores",
     {"exited": True, "ended_by": RESTART_ACTOR}, {"boot_restoring": True},
     RESTART_DRAINING),
    ("the drain of a session that keeps no conversation",
     {"exited": True, "ended_by": RESTART_ACTOR, "restore": False},
     {"boot_restoring": True}, RESTART_NONE),
    ("waiting in the restore queue",
     {"exited": True, "held_at": T0, "delayed_at": T0, "ended_by": RESTART_ACTOR},
     {"boot_restoring": True}, RESTART_QUEUED),
    ("a relaunch in flight",
     {"exited": True, "held_at": T0, "delayed_at": T0, "ended_by": RESTART_ACTOR},
     {"boot_restoring": True, "waking": True}, RESTART_WAKING),
    ("a queued relaunch that failed",
     {"exited": True, "held_at": T0, "failed_at": T0}, {"boot_restoring": True},
     RESTART_NONE),
    ("a queued relaunch this boot failed",
     {"exited": True, "held_at": T0, "failed_at": T0},
     {"boot_restoring": True, "boot_failed": True}, RESTART_FAILED),
    ("a boot that gave up on the relaunch",
     {"exited": True, "ended_by": RESTART_ACTOR},
     {"boot_restoring": True, "boot_failed": True}, RESTART_FAILED),
    ("an archived record", {"exited": True, "archived_at": T0,
                            "ended_by": RESTART_ACTOR},
     {"boot_restoring": True}, RESTART_NONE),
    ("a person's hold", {"exited": True, "held_at": T0, "ended_by": RESTART_ACTOR},
     {"boot_restoring": True}, RESTART_NONE),
    # -- the negative cases a review of claunch-fa83c.1 found (s7531-a) --
    # None of these has a restart behind it, so none may be drawn as one:
    # an ordinary crash read as "restore failed", a hand wake read as
    # "restoring", an archived row losing its archived mark.
    ("a crash nobody asked for, ended by a person",
     {"exited": True, "failed_at": T0, "ended_by": {"kind": "user"}},
     {"boot_restoring": True}, RESTART_NONE),
    ("a crash nobody asked for, no ender recorded",
     {"exited": True, "failed_at": T0}, {"boot_restoring": True}, RESTART_NONE),
    ("an archived crash", {"exited": True, "failed_at": T0, "archived_at": T0},
     {"boot_restoring": True}, RESTART_NONE),
    ("a plain hold woken by hand",
     {"exited": True, "held_at": T0, "ended_by": {"kind": "user"}},
     {"boot_restoring": True, "waking": True}, RESTART_NONE),
    ("a live session in a boot's failed list",
     {"exited": False}, {"boot_restoring": True, "boot_failed": True},
     RESTART_NONE),
    # -- an ending beats a pending relaunch (second review of s7531-a) --
    # The pass retired a record it could not relaunch and kept the
    # registry's delayed_at: it must read failed, not "still queued".
    ("a queued record this boot could not relaunch",
     {"exited": True, "held_at": T0, "delayed_at": T0, "ended_by": RESTART_ACTOR},
     {"boot_restoring": True, "boot_failed": True}, RESTART_FAILED),
    # fail_delayed clears delayed_at but keeps ended_by=daemon/restart: that
    # record failed its relaunch and must not promise one, restoring or not.
    ("a queued relaunch that raised, while this boot restores",
     {"exited": True, "failed_at": T0, "ended_by": dict(RESTART_ACTOR)},
     {"boot_restoring": True}, RESTART_FAILED),
    ("a queued relaunch that raised, after the boot is ready",
     {"exited": True, "failed_at": T0, "ended_by": dict(RESTART_ACTOR)},
     {}, RESTART_FAILED),
    # -- a stale name from this boot's failed list (third review, s7531-a) --
    # ``restore_failed`` is only cleared when the pass starts again, so a
    # name it failed an hour ago -- revived since -- is still on it. Once
    # the boot is ready that list no longer means "this boot owes it".
    ("a stale failed name whose session crashed later",
     {"exited": True, "failed_at": T0}, {"boot_failed": True}, RESTART_NONE),
    ("a stale failed name a person put on hold",
     {"exited": True, "held_at": T0}, {"boot_failed": True}, RESTART_NONE),
    ("a stale failed name, while this boot still restores",
     {"exited": True}, {"boot_restoring": True, "boot_failed": True},
     RESTART_FAILED),
    # -- an inline restore that raised (fourth review, s7531-a) --
    # With `restore_stagger` off, a relaunch that raises is retired WITH the
    # registry's delayed_at and never re-queued: nothing will ever start it,
    # so its queue place is a promise nobody keeps. The pass's failure list
    # is the truth even after the boot is ready.
    ("an inline restore that raised, while this boot restores",
     {"exited": True, "held_at": T0, "delayed_at": T0},
     {"boot_restoring": True, "boot_failed": True}, RESTART_FAILED),
    ("an inline restore that raised, after the boot is ready",
     {"exited": True, "held_at": T0, "delayed_at": T0},
     {"boot_failed": True}, RESTART_FAILED),
    # A live session that is merely being woken is running, and nothing on
    # this axis may say otherwise.
    ("a live session with a wake in flight", {"exited": False}, {"waking": True},
     RESTART_NONE),
]


@pytest.mark.parametrize("label,kwargs,life,expected", TABLE,
                         ids=[row[0] for row in TABLE])
def test_restart_state_table(label, kwargs, life, expected):
    state = kwargs.pop("restore", None)
    record = _Record(**kwargs)
    if state is not None:
        record.sdef = SessionDef(name="s1", harness="claude", restore=state)
    assert restart_state(record, **life) == expected, label
    assert expected in RESTART_STATES


def test_the_axis_is_absent_off_the_states_and_a_boolean_on_them():
    # Off the axis the key is not written at all, so a row that is not on it
    # carries the same bytes it always did.
    assert restart_axis(_Record()) is None
    # On it, `restarting` is the operator's boolean -- derived, never stored.
    axis = restart_axis(_Record(exited=True, ended_by=RESTART_ACTOR),
                        boot_restoring=True)
    assert axis == {"state": RESTART_DRAINING, "restarting": True,
                    "will_restore": True}
    # A caller that knows why says so; the reason is carried, not invented.
    with_reason = restart_axis(_Record(exited=True, ended_by=RESTART_ACTOR),
                               boot_restoring=True, reason="the daemon restarted")
    assert with_reason["reason"] == "the daemon restarted"


def test_the_partition_keeps_its_own_words():
    """The axis adds a question; it does not re-file a record (design R2)."""
    drain = _Record(exited=True, ended_by=RESTART_ACTOR)
    queued = _Record(exited=True, held_at=T0, delayed_at=T0, ended_by=RESTART_ACTOR)
    assert session_category(drain) == "killed"
    assert session_category(queued) == "delayed"
    # ...and the axis is what tells them apart.
    assert restart_state(drain, boot_restoring=True) == RESTART_DRAINING
    assert restart_state(queued, boot_restoring=True) == RESTART_QUEUED


# -- the roster answer -----------------------------------------------------

def _dead(mgr, name, **kw):
    sdef_kw = {k: kw.pop(k) for k in ("parent", "project", "cwd") if k in kw}
    sdef_kw.setdefault("cwd", "/w")
    mgr._sessions[name] = DeadSession(
        SessionDef(name=name, harness="claude", **sdef_kw), exit_code=0, **kw)


def _drained(mgr, name, **kw):
    """A record the previous daemon ended for a restart."""
    _dead(mgr, name, **kw)
    mgr._sessions[name].ended_by = dict(RESTART_ACTOR)


def _by_name(doc):
    return {r["name"]: r for r in doc["sessions"]}


def _run_with_boot(boot_phase):
    """Read the roster through an app whose boot is in ``boot_phase``."""

    async def run():
        mgr = _manager()
        _dead(mgr, "ended")
        _drained(mgr, "drain")
        try:
            app = build_app(mgr, "sekrit", started_at=0.0)
            if boot_phase != "ready":
                app["boot"] = {"phase": boot_phase, "done": 1, "total": 2}
            client = TestClient(TestServer(app))
            await client.start_server()

            async def get(path):
                response = await client.get(
                    path, headers={"Authorization": "Bearer sekrit"})
                assert response.status == 200, (path, response.status)
                return await response.json()
            try:
                rail = await get("/api/sessions?view=rail&state=all")
                listing = await get("/api/sessions")
                preset = await get("/api/sessions?fields=timeline&state=all")
                return rail, listing, preset
            finally:
                await client.close()
        finally:
            await mgr.shutdown_all()

    return asyncio.run(run())


def test_every_projection_carries_the_boot_reading(home):
    """``boot`` on the rail, the listing and a preset alike (claunch-fa83c.1).

    A caller of any projection needs the same "this answer is not the whole
    fleet yet" fact -- the roster poll is the one the rail acts on.
    """
    rail, listing, preset = _run_with_boot("ready")
    for doc in (rail, listing, preset):
        assert doc["boot"] == {"phase": "ready", "done": 0, "total": 0}
        assert "partial" not in doc


def test_a_restoring_boot_says_partial(home):
    rail, listing, preset = _run_with_boot("restoring")
    for doc in (rail, listing, preset):
        assert doc["partial"] is True
        assert doc["boot"]["phase"] == "restoring"


def test_rows_on_the_axis_carry_it_and_others_do_not(home):
    rail, listing, preset = _run_with_boot("restoring")
    for doc in (rail, listing):
        rows = _by_name(doc)
        assert rows["drain"]["restart"] == {
            "state": RESTART_DRAINING, "restarting": True, "will_restore": True}
        # A record the axis does not cover keeps the row it always had.
        assert "restart" not in rows["ended"]
    # A preset cuts to its keys, so the axis is not on it -- but the boot
    # reading is, because it is per answer (above).
    assert "restart" not in _by_name(preset)["drain"]


def test_the_rail_whitelist_names_the_axis(home):
    """A field left out of RAIL_FIELDS never reaches the dashboard."""
    assert "restart" in api.RAIL_FIELDS


def test_the_roster_boot_reading_does_not_move_on_its_own(home):
    """``elapsed`` is left out of the roster's ``boot`` (claunch-fa83c.1).

    The roster answers a two-second poll whose bytes are its collection
    version and whose rows are cut by digest; a field that moves on every
    call would make every poll a new version. ``/api/health`` keeps it.
    """

    async def run():
        mgr = _manager()
        try:
            app = build_app(mgr, "sekrit", started_at=0.0)
            app["boot"] = {"phase": "restoring", "done": 1, "total": 3,
                           "started": 0.0}
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                response = await client.get(
                    "/api/sessions?view=rail&state=all",
                    headers={"Authorization": "Bearer sekrit"})
                return await response.json()
            finally:
                await client.close()
        finally:
            await mgr.shutdown_all()

    doc = asyncio.run(run())
    assert doc["boot"] == {"phase": "restoring", "done": 1, "total": 3}


def test_the_drain_draws_through_the_restart_mark(home, monkeypatch):
    """The row's ``restart`` is what the rail reads; the words are the page's.

    This half pins the daemon's side of the contract the page uses
    (``restartLabel`` in app.js): a drain carries no ``restart_queue`` place
    and ``state: draining``, which is what turns "killed by daemon [restart]"
    into "restoring -- restarting the daemon".
    """
    rail, _, _ = _run_with_boot("restoring")
    row = _by_name(rail)["drain"]
    assert row["restart"]["state"] == RESTART_DRAINING
    assert "restore_queue" not in row
