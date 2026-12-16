"""Session reminder delivery, its cflow source, and the API doors.

The clock's contract: a run sitting on the same agent-actionable position for
its interval gets that position's instructions typed into its session, and a
run that moves hears nothing. The first reminder at a position restates the
step; a repeat at that same position is delivered only while the session's
meaningful screen activity shows it is still working, and a terminal that has
not moved since the last reminder is re-armed instead. Configuration is
layered — machine defaults in the config file (read live), one run's override
in its own state — and both layers are exercised here.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import time

import pytest

from claude_launcher import profile, store
from claude_launcher.cflow import engine as cflow_engine
from claude_launcher.cflow.engine import CflowError
from claude_launcher.cflow2 import store as cflow2_store
from claude_launcher.daemon import cflow_clock, mesh_roles, rebrief, session_reminder, wallclock
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}

LINEAR = """
name: linear
steps:
  one:
    instructions: do one
    next: two
  two:
    instructions: do two
"""


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    """An isolated project with the linear workflow declared."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "proj"
    (d / ".claunch" / "workflows").mkdir(parents=True)
    (d / ".claunch" / "workflows" / "linear.yaml").write_text(
        LINEAR, encoding="utf-8"
    )
    return d


class _FakeSession:
    def __init__(self, name: str, cwd: str) -> None:
        self.exited = False
        self.sdef = SessionDef(name=name, cwd=cwd)
        self.delivered: list = []
        self.status_value = "busy"  # an agent mid-work, the reminder's audience

    def status(self, threshold=None):
        return self.status_value

    async def deliver(self, text: str) -> bool:
        self.delivered.append(text)
        return True

    def reminders_paused(self) -> bool:
        return self.sdef.reminder_paused

    def set_reminder_pause(self, paused: bool) -> bool:
        self.sdef = dataclasses.replace(self.sdef, reminder_paused=bool(paused))
        return self.sdef.reminder_paused


class _ActivitySession(_FakeSession):
    def __init__(self, name: str, cwd: str) -> None:
        super().__init__(name, cwd)
        self.activity = "first"

    def last_activity_at(self):
        return self.activity


class _FakeManager:
    def __init__(self, sessions: dict) -> None:
        self._sessions = sessions

    def get(self, name: str):
        if name not in self._sessions:
            raise KeyError(name)
        return self._sessions[name]

    def list(self):
        return list(self._sessions.values())

    def persist(self):
        return None


# --------------------------------------------------------------------------- #
# the per-run override (engine)
# --------------------------------------------------------------------------- #
def test_role_source_has_its_own_machine_policy():
    cfg = store.daemon_config()
    assert session_reminder.role_reminder_policy(cfg) == (True, 600.0)
    assert session_reminder.role_reminder_policy({
        "role_reminder": False, "role_reminder_interval": 60,
    }) == (False, 60.0)


def test_set_reminder_merges_clears_and_validates(proj):
    cwd = str(proj)
    with pytest.raises(CflowError, match="no active cflow run"):
        cflow_engine.set_reminder(True, None, cwd=cwd, scope="w1")
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    out = cflow_engine.set_reminder(None, 60, cwd=cwd, scope="w1")
    assert out["reminder"] == {"interval": 60.0}
    # a later partial set merges over the earlier one
    out = cflow_engine.set_reminder(False, None, cwd=cwd, scope="w1")
    assert out["reminder"] == {"interval": 60.0, "enabled": False}
    # the override rides on status, so the clock and the dashboard see it
    assert cflow_engine.status(cwd, scope="w1")["reminder"] == {
        "interval": 60.0, "enabled": False,
    }
    with pytest.raises(CflowError, match="at least"):
        cflow_engine.set_reminder(None, 5, cwd=cwd, scope="w1")
    # both None clears it: back on the machine defaults
    out = cflow_engine.set_reminder(None, None, cwd=cwd, scope="w1")
    assert out["reminder"] is None
    assert "reminder" not in cflow_engine.status(cwd, scope="w1")


# --------------------------------------------------------------------------- #
# the clock's scan
# --------------------------------------------------------------------------- #
def test_no_screen_progress_suppresses_the_repeat(proj):
    """First sight arms; the interval fires; a still screen stays quiet.

    The run is stalled at the same position, so the first reminder fires —
    but with the session's meaningful screen marker unchanged, the next
    interval re-arms instead of repeating. Only screen progress or a
    position move lets the timer speak again.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _ActivitySession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    assert clock.scan(t) == []                      # armed, not fired
    assert clock.scan(t + 599) == []                # default 600 not yet up
    due = clock.scan(t + 601)
    assert [(c, s) for c, s, _, _ in due] == [(cwd, "w1")]
    assert "do one" in due[0][2]                    # the step's instructions
    assert "step 'one'" in due[0][2]
    asyncio.run(clock._deliver(*due[0]))            # the first reminder lands
    assert len(sess.delivered) == 1

    # neither the run nor its screen has moved: nothing repeats
    assert clock.scan(t + 1202) == []

    # meaningful screen progress re-activates the timer
    sess.activity = "second"
    due = clock.scan(t + 1803)
    assert [(c, s) for c, s, _, _ in due] == [(cwd, "w1")]

    # and the run moving re-arms the next position fresh
    cflow_engine.report("did one", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    assert clock.scan(t + 1900) == []
    due = clock.scan(t + 1900 + 601)
    assert [(c, s) for c, s, _, _ in due] == [(cwd, "w1")]
    assert "do two" in due[0][2]


def test_defaults_and_override_layering(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    clock = cflow_clock.ReminderClock(_FakeManager({}))
    # machine default off silences every unconfigured run
    store.set_daemon_field("cflow_reminder", False)
    clock.scan(1000.0)
    assert clock.scan(5000.0) == []
    # a run's own override wins over the default, in both directions
    cflow_engine.set_reminder(True, 60, cwd=cwd, scope="w1")
    clock.scan(1000.0)                              # arm under the override
    assert clock.scan(1000.0 + 59) == []
    assert len(clock.scan(1000.0 + 61)) == 1
    cflow_engine.set_reminder(False, None, cwd=cwd, scope="w1")
    assert clock.scan(9000.0) == []


def test_only_agent_actionable_positions_remind(proj):
    """A run parked on a human's gate must not have step instructions typed
    at the agent — it is not allowed to enter the step."""
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "gated.yaml").write_text(
        "name: gated\n"
        "steps:\n"
        "  ship:\n"
        "    gate: human review\n"
        "    instructions: ship it\n",
        encoding="utf-8",
    )
    cflow_engine.start("gated", cwd=cwd, scope="w1")
    assert cflow_engine.status(cwd, scope="w1")["status"] == "waiting_approval"
    clock = cflow_clock.ReminderClock(_FakeManager({}))
    clock.scan(1000.0)
    assert clock.scan(99999.0) == []


def test_reminder_block_restates_done_when():
    payload = {
        "status": "step", "workflow": "linear", "step_id": "impl",
        "visit": 1, "instructions": "implement it",
    }
    without = cflow_clock.reminder_block(payload, 180)
    assert "done when:" not in without
    assert "line is the test" not in without
    block = cflow_clock.reminder_block(
        {**payload, "done_when": "the diff is committed"}, 180
    )
    assert "done when: the diff is committed" in block
    assert "(the 'done when' line is the test)" in block


def test_reminder_block_for_a_branch_choice():
    block = cflow_clock.reminder_block(
        {
            "status": "select", "workflow": "linear", "step_id": "triage",
            "visit": 1, "prompt": "pick a path",
            "options": [{"name": "a", "description": "path a"}],
        },
        180,
    )
    assert "branch choice at step 'triage'" in block
    assert "pick a path" in block
    assert "- a: path a" in block
    assert "'select' tool" in block


def test_delivery_goes_to_the_scope_session_in_the_same_cwd(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    right = _FakeSession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": right}))
    t = time.monotonic()
    clock.scan(t)
    due = clock.scan(t + 601)
    assert due
    asyncio.run(clock._deliver(*due[0]))
    assert len(right.delivered) == 1
    # a successful delivery re-arms (at the real clock, which _deliver reads):
    # well within one interval of the delivery, nothing is due again
    assert clock.scan(time.monotonic() + 100) == []

    # the same name in another directory is somebody else's session
    elsewhere = _FakeSession("w1", str(proj.parent))
    clock2 = cflow_clock.ReminderClock(_FakeManager({"w1": elsewhere}))
    assert clock2._session_for(cwd, "w1") is None
    elsewhere.exited = True
    assert clock2._session_for(str(proj.parent), "w1") is None


def test_only_a_working_session_is_reminded(proj):
    """A reminder held during an idle turn starts a fresh interval on resume."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    sess.status_value = "idle"                   # nobody is working here
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)
    due = clock.scan(t + 601)
    assert due                                   # the debt is due...
    asyncio.run(clock._deliver(*due[0]))
    assert sess.delivered == []                  # ...but nothing is typed

    due = clock.scan(time.monotonic() + 700)
    assert due                                   # held, so still due next poll
    sess.status_value = "busy"                   # the agent starts working
    asyncio.run(clock._deliver(*due[0]))
    assert sess.delivered == []                  # resume does not replay it

    # The next reminder is measured from the resumed turn, not from the old
    # due time while the session was idle.
    assert clock.scan(time.monotonic() + 100) == []
    resumed_due = clock.scan(time.monotonic() + 601)
    assert resumed_due
    asyncio.run(clock._deliver(*resumed_due[0]))
    assert len(sess.delivered) == 1


def test_skip_lets_one_reminder_go_by_and_keeps_the_clock(proj):
    """The narrow verb beside the switch: re-arm once, change nothing.

    Its whole claim is that it is NOT a pause — so the two halves worth
    pinning are that the reminder about to be typed is not typed, and that a
    full interval later the next one is, with no override written anywhere.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)                                # arrival arms the timer
    assert clock.scan(t + 601)                   # ...and an interval later it is due

    assert clock.skip(cwd, "w1") is True         # let that one go by
    assert clock.scan(time.monotonic() + 100) == []   # nothing is due now

    # The clock is not off, only re-armed: a full interval from the skip the
    # next reminder is due exactly as it would have been.
    assert clock.scan(time.monotonic() + 601)

    # And nothing was written. A pause stores an override on the run (and is
    # archived with it); this stores nothing, which is the difference the
    # button in the header is offering.
    assert "reminder" not in cflow_engine.status(cwd, scope="w1")
    assert store.daemon_config().get("cflow_reminder") is not False


def test_skip_drops_a_reminder_held_for_a_stopped_session(proj):
    """The state a skip is worth the most in, and the one it is easiest to
    get wrong: a held reminder is due and retried EVERY poll, so re-arming
    without clearing the hold would land the very reminder just skipped, the
    moment the agent starts its next turn."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    sess.status_value = "idle"                   # nobody working: it will hold
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)
    due = clock.scan(t + 601)
    assert due
    asyncio.run(clock._deliver(*due[0]))
    assert sess.delivered == []
    key = (cwd, "w1")
    assert clock.timers()[key]["held_ago"] is not None   # the debt is stamped

    assert clock.skip(cwd, "w1") is True
    assert clock.timers()[key]["held_ago"] is None       # ...and dropped

    sess.status_value = "busy"                   # the agent starts working
    assert clock.scan(time.monotonic() + 100) == []
    assert sess.delivered == []                  # the held reminder never lands


def test_skip_reports_when_there_was_nothing_to_skip(proj):
    """`False` is the answer whenever this clock keeps no timer for the run —
    and the two ways that happens are worth separating from a failure, because
    in both of them no reminder was coming for a skip to have stopped."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    clock = cflow_clock.ReminderClock(_FakeManager({}))
    # Never scanned: the table is empty, so there is nothing armed.
    assert clock.skip(cwd, "w1") is False

    # A position the clock stays out of (a human gate) drops the entry on the
    # pass that sees it — same answer, and for the better reason.
    (proj / ".claunch" / "workflows" / "gated.yaml").write_text(
        "name: gated\nsteps:\n  one:\n    gate: human review\n"
        "    instructions: ship it\n",
        encoding="utf-8",
    )
    cflow_engine.start("gated", cwd=cwd, scope="w2")
    clock.scan(time.monotonic())
    # One pass, two runs in the same directory: the working one keeps a timer
    # a skip can re-arm, the gated one is dropped from the table entirely.
    assert clock.skip(cwd, "w1") is True
    assert clock.skip(cwd, "w2") is False


# --------------------------------------------------------------------------- #
# the API doors
# --------------------------------------------------------------------------- #
def test_the_api_edits_defaults_and_per_run_overrides(proj):
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        mm = MeshManager(mgr)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/cflow/reminder", headers=BEARER)
            defs = (await resp.json())["defaults"]
            assert defs == {"enabled": True, "interval": 600.0}

            resp = await client.put(
                "/api/cflow/reminder", headers=BEARER,
                json={"enabled": False, "interval": 240},
            )
            assert (await resp.json())["defaults"] == {
                "enabled": False, "interval": 240.0,
            }
            # persisted where the clock (and the CLI) read it, live
            assert store.daemon_config()["cflow_reminder"] is False

            resp = await client.put(
                "/api/cflow/reminder", headers=BEARER, json={"interval": 5},
            )
            assert resp.status == 400

            resp = await client.post(
                "/api/cflow/reminder", headers=BEARER,
                json={"cwd": cwd, "scope": "w1", "interval": 60},
            )
            body = await resp.json()
            assert resp.status == 200, body
            assert body["reminder"] == {"interval": 60.0}
            assert body["defaults"]["interval"] == 240.0

            resp = await client.get(
                f"/api/cflow/run?cwd={cwd}&scope=w1", headers=BEARER,
            )
            detail = await resp.json()
            assert detail["run"]["reminder"] == {"interval": 60.0}
            assert detail["reminder_defaults"]["interval"] == 240.0

            resp = await client.post(
                "/api/cflow/reminder", headers=BEARER,
                json={"cwd": cwd, "scope": "w1", "clear": True},
            )
            assert (await resp.json())["reminder"] is None

            resp = await client.post(
                "/api/cflow/reminder", headers=BEARER,
                json={"cwd": cwd, "scope": "w1"},
            )
            assert resp.status == 400  # nothing to set
        finally:
            await client.close()

    asyncio.run(scenario())


def test_the_api_takes_enabled_alone_and_keeps_the_runs_interval(proj):
    """`enabled` with no interval: the shape the terminal header's chip sends.

    It is its own case because the chip has nothing to put in `interval` and
    must not invent one. Sending the effective value back would look harmless
    and would quietly convert a run that was FOLLOWING the machine default
    into one that has pinned today's value — the next change to the default
    would then skip that run, for a reason nobody could see. So the chip
    sends the one field it is actually changing, and this pins the two
    properties it relies on: the door accepts that shape, and the merge keeps
    the interval the run already had.
    """
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        mm = MeshManager(mgr)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            # A run that has tuned its own interval, as the run page allows.
            resp = await client.post(
                "/api/cflow/reminder", headers=BEARER,
                json={"cwd": cwd, "scope": "w1", "interval": 90},
            )
            assert (await resp.json())["reminder"] == {"interval": 90.0}

            # Pause, the chip's way: one field, no interval.
            resp = await client.post(
                "/api/cflow/reminder", headers=BEARER,
                json={"cwd": cwd, "scope": "w1", "enabled": False},
            )
            body = await resp.json()
            assert resp.status == 200, body
            assert body["reminder"] == {"interval": 90.0, "enabled": False}

            # And the stored override reads as "off, still every 90s" through
            # the very function the clock and the dashboard both consult —
            # reminder_policy takes the run's `reminder` and nothing else, so
            # feeding it what was just persisted is what the clock will do on
            # its next pass. A pause that silently reset the interval would
            # pass every assertion above and fail here.
            enabled, interval = cflow_clock.reminder_policy(
                {"reminder": body["reminder"]}, store.daemon_config()
            )
            assert (enabled, interval) == (False, 90.0)

            # Resume puts it back without having had to remember the 90.
            resp = await client.post(
                "/api/cflow/reminder", headers=BEARER,
                json={"cwd": cwd, "scope": "w1", "enabled": True},
            )
            assert (await resp.json())["reminder"] == {
                "interval": 90.0, "enabled": True,
            }
        finally:
            await client.close()

    asyncio.run(scenario())


def test_the_skip_door_re_arms_the_clock_and_writes_nothing(proj):
    """`POST /api/cflow/reminder/skip` — the header chip's other press.

    Three properties, and the third is the one that makes it worth a door of
    its own: it re-arms the live clock, it answers honestly when there was
    nothing armed to re-arm, and it leaves the run's override alone. A skip
    that quietly wrote `enabled: false` would pass any test that only looked
    at whether the next reminder fired.
    """
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        mm = MeshManager(mgr)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            # No clock on this daemon at all: reported, not answered
            # `skipped: false` — "nothing is coming from here, ever" and
            # "nothing was due just now" are different facts.
            resp = await client.post(
                "/api/cflow/reminder/skip", headers=BEARER,
                json={"cwd": cwd, "scope": "w1"},
            )
            assert resp.status == 503, await resp.json()

            app["cflow_clocks"] = {"reminder": clock, "ping": None}

            # Armed but never scanned into the table yet: nothing to skip.
            resp = await client.post(
                "/api/cflow/reminder/skip", headers=BEARER,
                json={"cwd": cwd, "scope": "w1"},
            )
            body = await resp.json()
            assert resp.status == 200, body
            assert body["skipped"] is False

            t = time.monotonic()
            clock.scan(t)
            assert clock.scan(t + 601)           # the reminder is due

            resp = await client.post(
                "/api/cflow/reminder/skip", headers=BEARER,
                json={"cwd": cwd, "scope": "w1"},
            )
            body = await resp.json()
            assert resp.status == 200, body
            assert body["skipped"] is True
            assert clock.scan(time.monotonic() + 100) == []

            # The switch is untouched: the run still carries no override, and
            # the policy the clock consults still says on, at the default.
            detail = await (await client.get(
                f"/api/cflow/run?cwd={cwd}&scope=w1", headers=BEARER,
            )).json()
            assert "reminder" not in detail["run"]
            assert cflow_clock.reminder_policy(
                detail["run"], store.daemon_config()
            ) == (True, 600.0)

            # A path that is not there is a bad request, refused before
            # anything takes the slot's lock -- as it is for every other
            # action door, the ten POSTs that share `_cflow_action_cwd`.
            #
            # Not to be read as "no run here". That case is a directory
            # that exists, so it passes `is_dir()`, reaches the handler,
            # and answers 200 with `skipped: false` -- the assertion
            # above under "Armed but never scanned into the table yet".
            # The 400 below is about the path, not about the run.
            resp = await client.post(
                "/api/cflow/reminder/skip", headers=BEARER,
                json={"cwd": str(proj / "nope"), "scope": "w1"},
            )
            assert resp.status == 400
        finally:
            await client.close()

    asyncio.run(scenario())


def test_session_reminder_header_doors_pause_resume_and_skip_both_sources(proj):
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    cwd = str(proj)
    profile.create("work")

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        session = mgr.stage(SessionDef(name="w1", profile="work", cwd=cwd))
        mm = MeshManager(mgr)
        mm.create("m")
        await mm.join("m", "w1", handle="w1", role="worker")
        cflow_engine.start("linear", cwd=cwd, scope="w1")
        service = session_reminder.SessionReminderService(mgr, mm)
        service.start()
        service.scan(1000.0)
        service.scan_roles(
            1000.0, {"role_reminder": True, "role_reminder_interval": 600.0}
        )

        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        app["session_reminder"] = service
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/sessions/w1/reminder", headers=BEARER, json={"paused": True}
            )
            body = await resp.json()
            assert resp.status == 200, body
            assert body["paused"] is True
            assert body["role"]["state"] == "paused"
            assert session.sdef.reminder_paused is True

            listed = await (await client.get("/api/sessions", headers=BEARER)).json()
            row = next(s for s in listed["sessions"] if s["name"] == "w1")
            assert row["session_reminder"]["paused"] is True

            resp = await client.post(
                "/api/sessions/w1/reminder/skip", headers=BEARER, json={}
            )
            assert (await resp.json())["skipped"] is False

            resp = await client.post(
                "/api/sessions/w1/reminder", headers=BEARER, json={"paused": False}
            )
            assert (await resp.json())["paused"] is False
            resp = await client.post(
                "/api/sessions/w1/reminder/skip", headers=BEARER, json={}
            )
            body = await resp.json()
            assert body["skipped"] is True
            assert body["sources"] == ["cflow", "role"]
        finally:
            await client.close()
            await service.shutdown()
            mgr.discard("w1")

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# the two forms: full once, short after
# --------------------------------------------------------------------------- #
#: A step whose instructions are the length real workflows write — the case
#: the short form exists for. The toy ``linear`` steps above are a line each,
#: and against those the pointer is the bigger block (see the inversion test).
WORDY = """
name: wordy
steps:
  one:
    instructions: >
      {body}
    done_when: the diff is committed
    next: two
  two:
    instructions: do two
""".format(body="implement the thing carefully and completely. " * 20)


def test_the_step_is_restated_once_then_pointed_at(proj):
    """The load-bearing half of the push/pull split.

    The first reminder at a position pastes the step; every repeat there says
    the short thing and names the two pulls instead. Progress puts the full
    form back, because a new step has never been restated.
    """
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "wordy.yaml").write_text(
        WORDY, encoding="utf-8"
    )
    cflow_engine.start("wordy", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)

    first = clock.scan(t + 601)[0][2]
    assert "implement the thing carefully" in first   # the step itself
    assert "rebrief" not in first
    asyncio.run(clock._deliver(*clock.scan(t + 601)[0]))

    second = clock.scan(time.monotonic() + 601)[0][2]
    assert "implement the thing carefully" not in second   # not said twice
    assert "short form" in second
    assert "'recall' tool with id" in second         # the pull is offered here
    assert "done when: the diff is committed" in second    # the test survives
    assert len(second) < len(first)

    # progress re-arms AND re-earns the full restatement
    cflow_engine.report("did one", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    t2 = time.monotonic()
    clock.scan(t2)
    assert "do two" in clock.scan(t2 + 601)[0][2]


def test_a_step_too_small_to_shrink_keeps_its_restatement(proj):
    """The short form is taken only when it is actually shorter.

    Its protocol paragraph is a fixed cost, so against a one-line step the
    pointer is the bigger block — and paying more to be told less is the
    opposite of the point. The clock compares and keeps the full one.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")   # 'do one', one line
    sess = _FakeSession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)
    asyncio.run(clock._deliver(*clock.scan(t + 601)[0]))
    repeat = clock.scan(time.monotonic() + 601)[0][2]
    assert "do one" in repeat                       # still the restatement
    assert "short form" not in repeat


def test_a_reminder_that_was_never_typed_does_not_spend_the_restatement(proj):
    """The flag is stamped on delivery, not on composition.

    A reminder held for a stopped session (:func:`ReminderClock._deliver`) is
    one the agent never saw. Counting it would hand that agent the short form
    first, pointing it at a restatement it was never given.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    sess.status_value = "idle"
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)
    asyncio.run(clock._deliver(*clock.scan(t + 601)[0]))
    assert sess.delivered == []                     # held, never typed

    sess.status_value = "busy"
    due = clock.scan(time.monotonic() + 700)
    asyncio.run(clock._deliver(*due[0]))
    assert sess.delivered == []                     # resume re-arms, not replays

    # The re-armed interval elapses while the session keeps working. The
    # first reminder actually typed is still the full form: the held one was
    # never delivered, so it spent nothing.
    later = clock.scan(time.monotonic() + 700 + 601)
    asyncio.run(clock._deliver(*later[0]))
    assert "do one" in sess.delivered[0]            # still the full form


#: An ask on a later step, so a run has somewhere to be forced FROM.
ORPHAN = """
name: orphan
steps:
  one:
    instructions: do one
    next: two
  two:
    instructions: do two
    ask:
      prompt: may it land?
      from: [{role: leader}]
"""


def test_a_decision_that_reached_nobody_never_shrinks(proj):
    """The one position whose block is news, not a restatement.

    A run forced onto a delegated ask with ``goto`` reports waiting_answer
    while nobody holds the question. The block's whole content is that fact —
    nothing the agent already has, so nothing a pointer can stand in for.
    """
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "orphan.yaml").write_text(
        ORPHAN, encoding="utf-8"
    )
    cflow_engine.start("orphan", cwd=cwd, scope="w1")
    cflow_engine.goto("two", cwd=cwd, scope="w1")
    assert cflow_clock._ask_reached_nobody(
        cflow_engine.status(cwd, scope="w1")
    )

    sess = _FakeSession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)
    asyncio.run(clock._deliver(*clock.scan(t + 601)[0]))
    repeat = clock.scan(time.monotonic() + 601)[0][2]
    assert "never actually put to anyone" in repeat  # the diagnosis, again
    assert "short form" not in repeat


def test_repeat_block_keeps_the_completion_test_and_names_the_pull():
    payload = {
        "status": "step", "workflow": "linear", "step_id": "impl", "visit": 2,
        "instructions": "implement it", "done_when": "the diff is committed",
        "digest": "abc123abc123",
    }
    block = cflow_clock.repeat_block(payload, 300, 1500.0)
    assert "implement it" not in block              # the point of the form
    assert "done when: the diff is committed" in block
    assert "step 'impl' (visit 2), unmoved for ~25 min" in block
    assert "step text id: abc123abc123" in block
    assert "Look for abc123abc123 in this conversation" in block
    assert "'recall' tool with id abc123abc123" in block
    assert "'report' then 'next'" in block


def test_repeat_block_without_an_id_falls_back_to_status():
    """A position with no instructional content to name (a bare ask) has no
    id, and then there is no predicate to offer -- so the block says the one
    thing that is still true instead of quoting an id it does not have."""
    block = cflow_clock.repeat_block(
        {"status": "step", "workflow": "linear", "step_id": "impl", "visit": 1},
        300, 900.0,
    )
    assert "step text id" not in block
    assert "recall" not in block
    assert "'status' tool restates this step in full" in block


def test_repeat_block_for_a_branch_choice_points_at_select():
    block = cflow_clock.repeat_block(
        {
            "status": "select", "workflow": "linear", "step_id": "triage",
            "visit": 1, "prompt": "pick a path",
            "options": [{"name": "a", "description": "path a"}],
        },
        300, 900.0,
    )
    assert "branch choice at step 'triage', unmoved for ~15 min" in block
    assert "pick a path" not in block               # 'status' serves it
    assert "restates this choice and its options" in block
    assert "'select' is what moves it" in block


def test_timers_report_which_form_comes_next(proj):
    """The readout says which block the next fire is, not only when.

    A reader watching this countdown is deciding whether to let the clock
    speak, and "due in 40s" means a different thing at 1.5k characters than
    at 0.6k.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    clock.scan(t)
    assert clock.timers()[(cwd, "w1")]["restated"] is False
    asyncio.run(clock._deliver(*clock.scan(t + 601)[0]))
    assert clock.timers()[(cwd, "w1")]["restated"] is True


# --------------------------------------------------------------------------- #
# the content id: quoted instead of pasted, and pulled back by 'recall'
# --------------------------------------------------------------------------- #
def test_the_digest_names_content_and_ignores_framing():
    """It must survive the things that move on every fire, and only those."""
    base = {"status": "step", "instructions": "do it", "done_when": "it is done",
            "verify": "make test"}
    d = cflow_engine.step_digest(base)
    assert d and len(d) == cflow_engine.DIGEST_CHARS
    # framing moves, the id does not
    assert cflow_engine.step_digest(
        {**base, "visit": 9, "workflow": "other", "step_id": "elsewhere"}
    ) == d
    # content moves, the id does
    for key in ("instructions", "done_when", "verify"):
        assert cflow_engine.step_digest({**base, key: base[key] + "!"}) != d
    # a chooser is named by what the chooser reads
    sel = {"status": "select", "prompt": "pick", "options": [{"name": "a",
                                                             "description": "A"}]}
    assert cflow_engine.step_digest(sel)
    assert cflow_engine.step_digest(
        {**sel, "options": [{"name": "a", "description": "B"}]}
    ) != cflow_engine.step_digest(sel)
    # nothing instructional to name
    assert cflow_engine.step_digest({"status": "waiting_approval"}) == ""


def test_every_door_that_hands_over_a_position_carries_its_id(proj):
    """``next`` and ``status`` must agree, or the agent cannot match the id it
    was reminded of against the text it was originally given."""
    cwd = str(proj)
    first = cflow_engine.start("linear", cwd=cwd, scope="w1")
    assert first["digest"]
    assert cflow_engine.status(cwd, scope="w1")["digest"] == first["digest"]
    cflow_engine.report("did one", cwd=cwd, scope="w1")
    second = cflow_engine.next_step(cwd=cwd, scope="w1")
    assert second["digest"] and second["digest"] != first["digest"]


def test_the_first_fire_carries_the_id_with_the_text_and_repeats_quote_it(proj):
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "wordy.yaml").write_text(WORDY, encoding="utf-8")
    cflow_engine.start("wordy", cwd=cwd, scope="w1")
    payload = cflow_engine.status(cwd, scope="w1")
    d = payload["digest"]
    full = cflow_clock.reminder_block(payload, 300.0)
    short = cflow_clock.repeat_block(payload, 300.0, 1500.0)
    # the id arrives ATTACHED to what it names -- otherwise there is nothing
    # for the agent to have matched it against later
    assert f"step text id: {d}" in full
    assert "implement the thing carefully" in full
    # ...and the repeat quotes the id in place of the body
    assert f"step text id: {d}" in short
    assert "implement the thing carefully" not in short
    assert f"'recall' tool with id {d}" in short
    assert f"Look for {d} in this conversation" in short


def test_recall_hands_the_text_back_and_refuses_a_stale_id(proj):
    """The middle answer is the one that makes this more than 'status'."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    d = cflow_engine.status(cwd, scope="w1")["digest"]

    got = cflow_engine.recall(d, cwd=cwd, scope="w1")
    assert got["status"] == "recalled"
    assert got["id"] == d and got["step_id"] == "one"
    assert got["instructions"] == "do one"

    stale = cflow_engine.recall("0" * 12, cwd=cwd, scope="w1")
    assert stale["status"] == "stale_id"
    assert stale["current_id"] == d
    assert "instructions" not in stale          # never serve the wrong step

    # the run moves: the id the agent still holds is now the wrong one, and
    # answering it with text would put the agent back on a step it has left
    cflow_engine.report("did one", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    after = cflow_engine.recall(d, cwd=cwd, scope="w1")
    assert after["status"] == "stale_id"
    assert after["step_id"] == "two"
    assert "instructions" not in after


def test_recall_is_read_only_about_an_idle_slot_and_needs_an_id(proj):
    cwd = str(proj)
    assert cflow_engine.recall("abc", cwd=cwd, scope="w1")["status"] == "idle"
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    with pytest.raises(CflowError):
        cflow_engine.recall("", cwd=cwd, scope="w1")
    # and it does not deliver the step or open anything: the position is
    # untouched by having been recalled
    before = cflow_engine.status(cwd, scope="w1")
    cflow_engine.recall(before["digest"], cwd=cwd, scope="w1")
    after = cflow_engine.status(cwd, scope="w1")
    assert (before["status"], before["visit"]) == (after["status"], after["visit"])


# --------------------------------------------------------------------------- #
# the volatile half: pushed in full, because no id could stay true for it
# --------------------------------------------------------------------------- #
class _KinManager(_FakeManager):
    """A manager that also answers the kin questions the situation asks."""

    def __init__(self, sessions: dict, *, children=(), parent_exited=None) -> None:
        super().__init__(sessions)
        self._children = list(children)
        self._parent_exited = parent_exited

    def live_children(self, name: str):
        return list(self._children)

    def get(self, name: str):
        if self._parent_exited is not None and name == self._parent_exited:
            gone = _FakeSession(name, "")
            gone.exited = True
            return gone
        return super().get(name)


class _FakeMesh:
    def __init__(self, name, owed, roleset=None):
        self.name = name
        self._owed = owed
        # The vocabulary in force on this mesh. Defaults to the packaged one
        # so a test that only cares about `owed` needs to say nothing.
        self.roleset = roleset if roleset is not None else mesh_roles.resolve()

    def owed(self, handle):
        return self._owed


class _FakeMeshMgr:
    def __init__(self, mesh, handle="w1", role="worker"):
        self._mesh = mesh
        self._handle = handle
        self._role = role

    def meshes_for_session(self, name):
        return [{"mesh": self._mesh.name}]

    def get(self, name):
        return self._mesh

    def member_for_session(self, mesh, name):
        return type("M", (), {"handle": self._handle, "role": self._role})()


def test_a_quiet_session_adds_nothing(proj):
    """The ordinary case, and the one the measured size depends on."""
    sess = _FakeSession("w1", str(proj))
    mgr = _KinManager({"w1": sess})
    assert session_reminder.situation_lines("w1", mgr, None, 0) == []


def test_the_situation_states_owed_asks_children_and_a_dead_parent(proj):
    sess = _FakeSession("w1", str(proj))
    sess.sdef = SessionDef(name="w1", cwd=str(proj), parent="lead")
    mgr = _KinManager({"w1": sess}, children=["c1", "c2"], parent_exited="lead")
    mm = _FakeMeshMgr(_FakeMesh("m0", [{"id": "a"}, {"id": "b"}]))
    lines = session_reminder.situation_lines("w1", mgr, mm, 3)
    joined = "\n".join(lines)
    assert "there is no id that could stay true for it" in lines[0]
    assert "asks: 3 delegated decision(s)" in joined
    assert "owed: 2 delivered message(s) on mesh m0" in joined
    assert "children: c1, c2 still running" in joined
    assert "parent: lead has exited" in joined


def test_a_broken_roster_never_sinks_the_reminder(proj):
    """Decoration must not cost a delivery."""
    class _Exploding:
        def meshes_for_session(self, name):
            raise RuntimeError("mesh registry mid-write")

    sess = _FakeSession("w1", str(proj))
    mgr = _KinManager({"w1": sess}, children=["c1"])
    lines = session_reminder.situation_lines("w1", mgr, _Exploding(), 0)
    assert any("children: c1" in ln for ln in lines)   # the rest still stands


def test_the_reminder_carries_the_situation_when_delivered(proj):
    """It rides the block that actually lands, composed on the loop."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    mgr = _KinManager({"w1": sess}, children=["c1"])
    clock = cflow_clock.ReminderClock(mgr, _FakeMeshMgr(_FakeMesh("m0", [{"id": "a"}])))
    t = time.monotonic()
    clock.scan(t)
    due = clock.scan(t + 601)
    assert "children:" not in due[0][2]          # not composed in the thread
    asyncio.run(clock._deliver(*due[0]))
    landed = sess.delivered[0]
    assert "children: c1 still running" in landed
    assert "owed: 1 delivered message(s) on mesh m0" in landed
    assert landed.splitlines()[-1] == "---"      # and it is still one block


def test_the_session_ids_ride_the_full_form_and_not_the_repeat(proj):
    """Where the session-level ids are named, and why only there.

    The full form is the fire that hands over text; naming the other blocks
    the agent was handed belongs beside it. The repeat is 777 characters
    against the full block's 1545, and that gap is the product -- a
    reference line on every repeat would spend a third of it on a question
    the hook has usually just answered by re-delivering those blocks.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    sess.sdef = SessionDef(name="w1", cwd=cwd, task="count the beans")
    clock = cflow_clock.ReminderClock(_KinManager({"w1": sess}))
    ident = rebrief.block_digest("count the beans")

    t = time.monotonic()
    clock.scan(t)
    asyncio.run(clock._deliver(*clock.scan(t + 601)[0]))
    first = sess.delivered[0]
    assert f"session text ids: {ident} (task)" in first
    assert "## Context" in first
    assert "attached text" in first          # the bare mention does not count
    assert first.splitlines()[-1] == "---"   # one session-level fence

    asyncio.run(clock._deliver(*clock.scan(time.monotonic() + 601)[0]))
    repeat = sess.delivered[1]
    assert "session text ids:" not in repeat
    assert ident not in repeat


def test_a_session_with_nothing_addressable_says_nothing(proj):
    """A task-less, mesh-less session has no ids, so the line is absent
    rather than empty -- the reminder's size is the reason."""
    sess = _FakeSession("w1", str(proj))
    assert session_reminder.context_id_lines(
        "w1", _KinManager({"w1": sess}), None
    ) == []


def test_a_broken_roster_never_costs_the_ids_a_delivery(proj):
    """Same trade as the situation lines: decoration must not sink a send."""
    class _Exploding:
        def meshes_for_session(self, name):
            raise RuntimeError("mesh registry mid-write")

    sess = _FakeSession("w1", str(proj))
    sess.sdef = SessionDef(name="w1", cwd=str(proj), task="count the beans")
    mgr = _KinManager({"w1": sess})
    lines = session_reminder.context_id_lines("w1", mgr, _Exploding())
    assert lines and "(task)" in lines[0]     # the task id still stands


def test_role_and_cflow_are_peer_sections_in_every_step_reminder(proj):
    """The role identity remains visible while its long correction stays
    priced at one fire per cflow position.

    The measurement this is priced on: the full block cuts the step's own
    instructions at _INSTRUCTIONS_LIMIT, so it is already over budget. A
    worker stance pasted whole would add 36% to it and a leader stance 156%,
    which is why what rides here is the role's cflow_reminder line and never
    the stance.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    sess.sdef = SessionDef(name="w1", cwd=cwd, task="count the beans")
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    clock = cflow_clock.ReminderClock(_KinManager({"w1": sess}), mesh_mgr)
    worker = mesh_roles.resolve().get("worker")

    t = time.monotonic()
    clock.scan(t)
    asyncio.run(clock._deliver(*clock.scan(t + 601)[0]))
    first = sess.delivered[0]
    assert "## Role" in first and "## Cflow" in first
    assert first.index("## Role") < first.index("## Cflow")
    assert "role: worker on m" in first
    assert "stance text id:" in first
    assert worker.cflow_reminder in first
    # The STANCE is what this deliberately does not send.
    assert worker.stance.split("\n")[0].strip() not in first
    assert first.splitlines()[-1] == "---"      # spliced inside the fence

    asyncio.run(clock._deliver(*clock.scan(time.monotonic() + 601)[0]))
    repeat = sess.delivered[1]
    assert "## Role" in repeat and "## Cflow" in repeat
    assert "role: worker on m" in repeat
    assert "stance text id:" in repeat
    assert worker.cflow_reminder not in repeat


def test_role_source_reminds_a_session_with_no_cflow_run(proj):
    """Role recovery has its own key and does not require a run to exist."""
    sess = _FakeSession("w1", str(proj))
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)

    asyncio.run(service.tick(1000.0))       # first sight arms the role source
    assert sess.delivered == []
    asyncio.run(service.tick(1601.0))

    assert len(sess.delivered) == 1
    block = sess.delivered[0]
    assert "# claunch session: reminder" in block
    assert "## Role" in block
    assert "role: worker on m" in block
    assert "## Cflow" not in block


#: `improv-worker-v2`가 `pause`에서 들어가는 자리(settle/closure-pause-wait).
#: 노드 id를 pause 판정(`cflow2_pause.PAUSE_NODE`)이 읽고, 프로브가
#: plan-waiting 게이트를 폴링하므로 「사람이 풀어야 하는 자리」로도 읽힌다.
PAUSE_WAIT = """
cflow: 2
name: pause
returns: {ok: {}}
body:
  - id: closure-pause-wait
    wait:
      probe: [claunch, gate, plan-waiting, --notify]
      poll: 30
"""


def test_a_session_paused_in_the_plan_gate_hears_no_reminder(proj):
    """라운드 막바지 plan 게이트의 pause 동안에는 리마인더를 타이핑하지 않는다.

    pause는 런이 들고 있다(`cflow2_pause`) — 세션 상태(사람의 pause·hold)를
    건드리지 않으므로 깨어나면 저절로 풀린다. 이 테스트가 덮는 것은 그 판정을
    부르는 `session_reminder.tick`의 억제 호출부다(claunch-umf88.1.1): 런을
    손으로 쓴 state가 아니라 **컴파일한 런**으로 세우고, 두 독자가 같은 자리를
    어떻게 읽는지 함께 고정한다 — plan 답변 전달을 미루는 좁은 판정
    (`cflow2_pause.scope_paused`, 노드 이름)과 리마인더를 held로 두는 넓은 판정
    (`waits_on_person`, 프로브).
    """
    from claude_launcher.daemon import cflow2_pause

    cwd = str(proj)
    _start_v2(cwd, PAUSE_WAIT)
    sess = _FakeSession("w1", cwd)
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)

    assert cflow2_pause.scope_paused(cwd, "w1") is True   # plan 답변을 미루는 독자
    assert service.waits_on_person("w1") is True          # 리마인더를 held로 두는 독자

    asyncio.run(service.tick(1000.0))      # first sight arms the role source
    asyncio.run(service.tick(1601.0))      # due, and held: nothing is typed
    assert sess.delivered == []
    assert service._roles["w1"]["held_at"] == 1601.0

    # pause가 끝나면(런 슬롯이 사라지면) 기다린 시간을 한꺼번에 토해내지 않고
    # 한 번 re-arm한 뒤 다음 간격에 말한다. state.json만 지우면 체크포인트가
    # 같은 상태를 다시 읽으므로(`RunStore.load_state`) 슬롯을 통째로 지운다.
    import shutil

    shutil.rmtree(cflow2_store.RunStore(cwd, "w1").dir)
    assert service.waits_on_person("w1") is False
    asyncio.run(service.tick(2202.0))
    assert sess.delivered == [] and service._roles["w1"]["held_at"] is None
    asyncio.run(service.tick(2900.0))
    assert len(sess.delivered) == 1
    assert "## Role" in sess.delivered[0]


class _StillScreenSession(_FakeSession):
    """Busy, with a screen that has drawn nothing new for a long time.

    This is the shape the rollback in claunch-pumne.1 is about: a turn
    waiting on a long command, a long reasoning block, a streaming reply
    that rewrites its own rows. The session is working, so nothing about
    the screen's stillness may suppress a reminder it is due.
    """

    def __init__(self, name: str, cwd: str, still: float = 3600.0) -> None:
        super().__init__(name, cwd)
        self.still = still

    def screen_idle_for(self):
        return self.still

    def idle_since(self):
        return self.still


class _RunningTask:
    """Stands in for the service's task loop so `running` reads true.

    `status()` answers "stopped" before it looks at anything else, so a test
    that never starts the loop reads that value whatever the rest of the
    code does -- an assertion against it can never fail.
    """

    def done(self) -> bool:
        return False


def test_a_still_screen_does_not_hold_a_due_reminder(proj):
    """claunch-pumne.1: the screen-stillness hold is gone.

    Raising the reminder on "the screen has not moved for N seconds" reads
    ordinary work as a parked turn -- 15 quiet seconds happen inside any
    long command -- so it was rolled back. The session here is busy and has
    drawn nothing for an hour; the reminder it is due must be delivered.
    The header half of the same rule is the next test -- kept separate so
    this assertion cannot fire first and hide it.
    """
    sess = _StillScreenSession("w1", str(proj))
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}

    asyncio.run(service.tick(1000.0))       # first sight arms the role source
    asyncio.run(service.tick(1601.0))
    assert len(sess.delivered) == 1


def test_a_still_screen_never_reads_as_a_stalled_header(proj):
    """claunch-pumne.1: `stalled` is not a state the header can report.

    The reading is taken one interval after the delivery, where a busy
    session reads "due" -- and where the removed hold used to read
    "stalled". The service's task loop is not started here, so it is stood
    in for: `status()` answers "stopped" before anything else otherwise,
    and the assertion below could never fail (review on 4e58909b).
    """
    sess = _StillScreenSession("w1", str(proj))
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}

    asyncio.run(service.tick(1000.0))       # first sight arms the role source
    asyncio.run(service.tick(1601.0))
    service._task = _RunningTask()
    state = service.status("w1", now=2201.0, cfg=cfg)["role"]["state"]
    assert state == "due"


def test_role_source_skips_repeats_when_session_has_not_moved(proj):
    sess = _ActivitySession("w1", str(proj))
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}

    base = time.monotonic()
    asyncio.run(service.tick(base))
    asyncio.run(service.tick(base + 601.0))
    assert len(sess.delivered) == 1

    # The timer reaches its next interval, but the terminal's meaningful
    # screen marker is unchanged, so no second pending reminder is produced.
    asyncio.run(service.tick(base + 1202.0))
    assert len(sess.delivered) == 1

    sess.activity = "second"
    asyncio.run(service.tick(base + 1803.0))
    assert len(sess.delivered) == 2


def test_cflow_source_skips_repeats_when_session_has_not_moved(proj):
    """The cflow reminder applies the same no-progress rule as Role.

    A session stalled at the same position hears the first reminder, but a
    static screen is re-armed rather than typed into every interval; the
    timer speaks again only once the screen moves.
    """
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _ActivitySession("w1", cwd)
    service = session_reminder.SessionReminderService(_KinManager({"w1": sess}))

    base = time.monotonic()
    asyncio.run(service.tick(base))
    asyncio.run(service.tick(base + 601.0))
    assert len(sess.delivered) == 1

    # The interval elapses again, but the meaningful screen marker is
    # unchanged, so no second pending reminder is produced.
    asyncio.run(service.tick(base + 1202.0))
    assert len(sess.delivered) == 1

    sess.activity = "second"
    asyncio.run(service.tick(base + 1803.0))
    assert len(sess.delivered) == 2


def test_due_role_and_cflow_sources_share_one_delivery(proj):
    """Independent timers are batched at the terminal boundary."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)

    asyncio.run(service.tick(1000.0))
    asyncio.run(service.tick(1601.0))

    assert len(sess.delivered) == 1
    assert sess.delivered[0].count("# claunch session: reminder") == 1
    assert "## Role" in sess.delivered[0]
    assert "## Cflow" in sess.delivered[0]


def test_session_pause_holds_both_sources_and_resume_starts_fresh(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)

    asyncio.run(service.tick(1000.0))
    assert service.set_paused("w1", True, now=1001.0) is True
    asyncio.run(service.tick(1602.0))
    assert sess.delivered == []

    assert service.set_paused("w1", False, now=1602.0) is False
    asyncio.run(service.tick(2201.0))
    assert sess.delivered == []
    asyncio.run(service.tick(2203.0))
    assert len(sess.delivered) == 1
    assert "## Role" in sess.delivered[0]
    assert "## Cflow" in sess.delivered[0]


class _FaultedSession(_FakeSession):
    """A session whose harness painted a session fault (claunch-ijot0)."""

    def __init__(self, name: str, cwd: str) -> None:
        super().__init__(name, cwd)
        self.fault_record = {"kind": "usage_limit", "active": True}

    def fault(self):
        return self.fault_record


def test_a_session_in_an_active_fault_gets_no_reminder(proj):
    """claunch-ijot0: a harness under a usage limit (any active session
    fault) answers each reminder with the fault line, so neither source is
    typed into it; once the fault's window ends, reminders come again."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FaultedSession("w1", cwd)
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)

    asyncio.run(service.tick(1000.0))
    asyncio.run(service.tick(1602.0))
    asyncio.run(service.tick(2203.0))
    assert sess.delivered == []

    sess.fault_record = {"kind": "usage_limit", "active": False}
    asyncio.run(service.tick(2804.0))
    assert len(sess.delivered) == 1
    assert "## Cflow" in sess.delivered[0]


def test_session_skip_rearms_active_role_and_cflow_sources(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)

    asyncio.run(service.tick(1000.0))
    assert service.skip_session("w1", now=1300.0) == ["cflow", "role"]
    asyncio.run(service.tick(1601.0))
    assert sess.delivered == []
    asyncio.run(service.tick(1901.0))
    assert len(sess.delivered) == 1


def test_role_timer_status_reports_session_pause_without_a_cflow_run(proj):
    class _Running:
        @staticmethod
        def done():
            return False

    sess = _FakeSession("w1", str(proj))
    mgr = _KinManager({"w1": sess})
    service = session_reminder.SessionReminderService(
        mgr, _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    service._task = _Running()
    service.scan_roles(
        1000.0, {"role_reminder": True, "role_reminder_interval": 600.0}
    )

    status = service.status(
        "w1",
        now=1120.0,
        cfg={"role_reminder": True, "role_reminder_interval": 600.0},
    )
    assert status["paused"] is False
    assert status["role"]["state"] == "counting"
    # Armed at 1000 with a 600s interval: due at 1600 on the monotonic clock,
    # published as that instant's wall time so it holds still between polls.
    assert status["role"]["due_at"] == wallclock.wall(1600.0)
    later = service.status(
        "w1",
        now=1125.0,
        cfg={"role_reminder": True, "role_reminder_interval": 600.0},
    )
    assert later == status

    service.set_paused("w1", True, now=1120.0)
    status = service.status(
        "w1",
        now=1120.0,
        cfg={"role_reminder": True, "role_reminder_interval": 600.0},
    )
    assert status["paused"] is True
    assert status["role"]["state"] == "paused"


def test_cflow_progress_does_not_rearm_the_role_source(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}

    service.scan(1000.0)
    service.scan_roles(1000.0, cfg)
    cflow_engine.report("one done", cwd=cwd, scope="w1")
    cflow_engine.next_step(cwd=cwd, scope="w1")
    assert service.scan(1100.0) == []  # cflow source reaches a new position

    due = service.scan_roles(1601.0, cfg)
    assert [name for name, _entries in due] == ["w1"]


class _OpenWindows:
    """The window manager's two calls a reminder makes (claunch-yoqw5)."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.told = []

    def open_window_lines_for(self, name):
        return list(self.lines)

    def open_windows_told(self, name, lines):
        self.told.append((name, list(lines)))
        self.lines = [x for x in self.lines if x not in lines]
        return len(lines)


def test_an_ended_window_is_told_only_by_a_landed_reminder(proj):
    sess = _FakeSession("w1", str(proj))
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    ended = "open window: 0123456789ab 'pytest' done (cancelled) -- told once"
    window = _OpenWindows([ended])
    service = session_reminder.SessionReminderService(mgr, mesh_mgr, window=window)
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}
    assert service.scan_roles(1000.0, cfg) == []
    due = service.scan_roles(1601.0, cfg)
    assert due

    # Nothing due to say (render() is ""): no delivery, the line stays.
    asyncio.run(service._deliver_session("w1", now=1601.0))
    assert window.told == [] and window.lines == [ended]

    async def refuse(_text):
        return False

    sess.deliver = refuse
    asyncio.run(
        service._deliver_session("w1", roles=due[0][1], role_due=True, now=1601.0)
    )
    assert window.told == [] and window.lines == [ended]

    async def accept(text):
        sess.delivered.append(text)
        return True

    sess.deliver = accept
    asyncio.run(
        service._deliver_session("w1", roles=due[0][1], role_due=True, now=1602.0)
    )
    assert ended in sess.delivered[-1]
    assert window.told == [("w1", [ended])] and window.lines == []


def test_role_change_is_due_without_waiting_for_the_old_interval(proj):
    sess = _FakeSession("w1", str(proj))
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}
    assert service.scan_roles(1000.0, cfg) == []

    mesh_mgr._role = "reviewer"
    due = service.scan_roles(1001.0, cfg)
    assert due[0][1][0]["name"] == "reviewer"


def test_role_source_advances_only_after_successful_delivery(proj):
    sess = _FakeSession("w1", str(proj))
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(mgr, mesh_mgr)
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}
    assert service.scan_roles(1000.0, cfg) == []
    due = service.scan_roles(1601.0, cfg)
    assert due
    armed = service._roles["w1"]["at"]

    # Deliveries read the same clock as the scans above.  Left to its own
    # time.monotonic(), a delivery stamps the seconds since the host booted,
    # which is below 1000.0 for the first seventeen minutes of uptime.
    async def refuse(_text):
        return False

    sess.deliver = refuse
    asyncio.run(
        service._deliver_session("w1", roles=due[0][1], role_due=True, now=1601.0)
    )
    assert service._roles["w1"]["at"] == armed

    async def accept(text):
        sess.delivered.append(text)
        return True

    sess.deliver = accept
    asyncio.run(
        service._deliver_session("w1", roles=due[0][1], role_due=True, now=1602.0)
    )
    assert service._roles["w1"]["at"] == 1602.0 > armed


def test_role_source_reads_mesh_then_legacy_compatibility_data(proj):
    sess = _FakeSession("w1", str(proj))
    sess.sdef = SessionDef(name="w1", cwd=str(proj), role="leader")
    mgr = _KinManager({"w1": sess})
    entries = session_reminder.role_entries("w1", mgr, None)
    assert [(e["mesh"], e["name"]) for e in entries] == [("", "leader")]
    assert mesh_roles.resolve().get("leader").cflow_reminder in "\n".join(
        session_reminder.role_section(entries, cflow_guidance=True)
    )

    # Membership data is authoritative when it exists.
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="reviewer")
    entries = session_reminder.role_entries("w1", mgr, mesh_mgr)
    assert [(e["mesh"], e["name"]) for e in entries] == [("m", "reviewer")]


def test_role_identity_survives_an_empty_guidance_line_and_broken_roster(proj):
    quiet = mesh_roles.resolve(
        mesh_roles.parse("roles: {worker: {stance: build it}}")
    )
    sess = _FakeSession("w1", str(proj))
    sess.sdef = SessionDef(name="w1", cwd=str(proj))
    mgr = _KinManager({"w1": sess})
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0, roleset=quiet), role="worker")
    entries = session_reminder.role_entries("w1", mgr, mesh_mgr)
    lines = session_reminder.role_section(entries, cflow_guidance=True)
    assert lines[0] == "role: worker on m"
    assert "at this cflow position:" not in "\n".join(lines)
    # No role at all, no mesh: nothing to say.
    assert session_reminder.role_entries("w1", mgr, None) == []

    class _Exploding:
        def meshes_for_session(self, name):
            raise RuntimeError("mesh registry mid-write")

    sess.sdef = SessionDef(name="w1", cwd=str(proj), role="worker")
    entries = session_reminder.role_entries("w1", mgr, _Exploding())
    assert [(e["mesh"], e["name"]) for e in entries] == [("", "worker")]


def test_recall_is_journalled_so_the_pull_rate_can_be_measured(proj):
    """The design is priced on how often this is called; until it is recorded
    that number is a guess."""
    import json
    from claude_launcher.cflow import state as cflow_state

    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    d = cflow_engine.status(cwd, scope="w1")["digest"]
    cflow_engine.recall(d, cwd=cwd, scope="w1")
    cflow_engine.recall("0" * 12, cwd=cwd, scope="w1")
    entries = [
        json.loads(ln)
        for ln in cflow_state.journal_path(cwd, "w1").read_text(
            encoding="utf-8"
        ).splitlines()
    ]
    recalls = [e for e in entries if e["event"] == "recall"]
    assert [e["hit"] for e in recalls] == [True, False]
    assert recalls[0]["id"] == d and recalls[0]["step"] == "one"


# --------------------------------------------------------------------------- #
# the idle-session loop: a reminder must not keep its own timer alive
# --------------------------------------------------------------------------- #
class _AnsweringSession(_ActivitySession):
    """A terminal that answers a delivery and then does nothing else.

    Models the two things the real :class:`Session` does and the plain fake
    does not.  The screen moves *because of* the delivery — the submit
    repaint and the turn both land after ``deliver()`` has returned, so the
    marker read at the next scan is always later than the one ``_mark_role``
    recorded.  And the screen then stays still, which ``idle_since`` reports
    as a duration that keeps growing.

    Reconstructed from session s602 (2026-09-19): 97 reminders, 0.4–7.2 s of
    turn time each, and no other output between them.
    """

    def __init__(self, name, cwd, *, work: float = 5.0) -> None:
        super().__init__(name, cwd)
        self.work = work          # seconds the terminal moves per delivery
        self.delivered_at: list = []
        self.now = 0.0            # the test's clock, in the same units
        self._pending_paint = False

    async def deliver(self, text):
        ok = await super().deliver(text)
        self.delivered_at.append(self.now)
        # The repaint the delivery causes is observed by the sampler after
        # the write returns, so the value _mark_role reads is still the old
        # one.  The next reader sees the new screen.
        self._pending_paint = True
        return ok

    def last_activity_at(self):
        if self._pending_paint:
            self._pending_paint = False
            return self.activity
        if self.delivered_at:
            self.activity = f"paint-{len(self.delivered_at)}"
        return self.activity

    def idle_since(self):
        if not self.delivered_at:
            return None
        return max(0.0, self.now - self.delivered_at[-1] - self.work)


def test_role_reminder_stops_once_the_session_only_answers_it(proj):
    """The marker moves on every delivery; the idle duration does not lie."""
    sess = _AnsweringSession("w1", str(proj))
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    base = time.monotonic()
    for i in range(12):
        sess.now = base + 601.0 * i
        asyncio.run(service.tick(sess.now))
    # One reminder reaches a terminal that then does nothing but take it in;
    # the timer is re-armed from there rather than typed into every interval.
    assert len(sess.delivered) == 1


def test_role_reminder_repeats_while_the_session_is_actually_working(proj):
    """Real work between two reminders is what the repeat exists for."""
    sess = _AnsweringSession("w1", str(proj), work=400.0)
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    base = time.monotonic()
    for i in range(4):
        sess.now = base + 601.0 * i
        asyncio.run(service.tick(sess.now))
    assert len(sess.delivered) == 3


def test_cflow_reminder_stops_once_the_session_only_answers_it(proj):
    """The cflow source carries the same rule as Role."""
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _AnsweringSession("w1", cwd)
    service = session_reminder.SessionReminderService(_KinManager({"w1": sess}))
    base = time.monotonic()
    for i in range(12):
        sess.now = base + 601.0 * i
        asyncio.run(service.tick(sess.now))
    assert len(sess.delivered) == 1


class _BusyAnsweringSession(_ActivitySession):
    """The s602 shape: the terminal reads busy, and only the reminder moves it.

    ``status`` is inherited as "busy", which is what the delivered fleet log
    says every one of those 97 reminders saw -- ``_deliver_session`` types
    into a session only in that state.  ``idle_since`` therefore answers
    ``None`` (a busy session has no idle duration), so the duration rule has
    nothing to work with and the baseline is the only thing left to get
    right.

    The marker moves on a delay: what ``_mark_role`` reads the moment
    ``deliver`` returns is still the old screen, because the submit repaint
    and the turn have not been sampled yet.
    """

    def __init__(self, name, cwd) -> None:
        super().__init__(name, cwd)
        self._pending_paint = False
        self._paints = 0
        self.work = 0                      # the test bumps this to do work
        self.pty_frozen = False            # True: the program writes nothing

    async def deliver(self, text):
        ok = await super().deliver(text)
        self._pending_paint = True
        return ok

    def _marker(self):
        return f"paint-{self._paints}/work-{self.work}"

    def last_activity_at(self):
        if self._pending_paint:
            # What _mark_role reads the moment deliver() returns: the sampler
            # has not seen the submit repaint yet.
            self._pending_paint = False
            marker = self._marker()
            self._paints += 1
            return marker
        return self._marker()

    def last_output_at(self):
        if self.pty_frozen:
            return "2026-09-19T08:00:00+00:00"
        return f"out-{self._paints}-{self.work}"

    def idle_since(self):
        return None                        # busy sessions have no idle time


def _poll(service, base, cycles, interval=601.0):
    """Tick the way the daemon does: every REMINDER_POLL, not once a cycle."""
    step = cflow_clock.REMINDER_POLL
    for i in range(cycles):
        start = base + interval * i
        at = start
        while at < start + interval:
            asyncio.run(service.tick(at))
            at += step


def test_role_reminder_stops_on_a_busy_session_that_only_answers_it(proj):
    """The baseline is re-taken after the delivery has landed, so the
    comparison it feeds can actually come out equal."""
    sess = _BusyAnsweringSession("w1", str(proj))
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    _poll(service, time.monotonic(), cycles=6)
    assert len(sess.delivered) == 1


def test_cflow_reminder_stops_on_a_busy_session_that_only_answers_it(proj):
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _BusyAnsweringSession("w1", cwd)
    service = session_reminder.SessionReminderService(_KinManager({"w1": sess}))
    _poll(service, time.monotonic(), cycles=6)
    assert len(sess.delivered) == 1


def test_a_busy_session_that_keeps_working_still_hears_the_repeat(proj):
    """Work between two reminders moves the settled baseline, so it repeats."""
    sess = _BusyAnsweringSession("w1", str(proj))
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    base = time.monotonic()
    step = cflow_clock.REMINDER_POLL
    for i in range(4):
        start = base + 601.0 * i
        at = start
        while at < start + 601.0:
            asyncio.run(service.tick(at))
            sess.work += 1  # the agent is doing its own work, every poll
            at += step
    assert len(sess.delivered) == 4


def test_a_frozen_pty_stops_the_repeat_even_while_the_grid_moves(proj):
    """A resize or an attaching viewer restamps the grid without the program
    writing a byte, and that must not read as progress."""
    sess = _BusyAnsweringSession("w1", str(proj))
    sess.pty_frozen = True
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )
    base = time.monotonic()
    step = cflow_clock.REMINDER_POLL
    for i in range(6):
        start = base + 601.0 * i
        at = start
        while at < start + 601.0:
            asyncio.run(service.tick(at))
            sess.work += 1  # the grid keeps moving; the PTY does not
            at += step
    assert len(sess.delivered) == 1


# --------------------------------------------------------------------------- #
# the firing condition: a repeat has to be earned by a terminal that moved
# --------------------------------------------------------------------------- #
class _ScriptedSession(_FakeSession):
    """Two movement readings the test drives independently.

    ``paints`` stands for the screen marker (animation already filtered out
    by the tracker) and ``bytes_out`` for the PTY stamp.  Moving one without
    the other is exactly the pair of false positives the rule has to reject:
    bytes without a screen change is an animating TUI, a screen change
    without bytes is a resize.
    """

    def __init__(self, name, cwd) -> None:
        super().__init__(name, cwd)
        self.paints = 0
        self.bytes_out = 0

    def last_activity_at(self):
        return f"paint-{self.paints}"

    def last_output_at(self):
        return f"out-{self.bytes_out}"

    def idle_since(self):
        return None                        # reads busy, as the s602 log shows


def _run(service, sess, cycles, *, per_poll, interval=601.0):
    """Tick at the daemon's cadence, letting ``per_poll`` move the session.

    ``per_poll`` is handed the offset inside the current cycle, so a test can
    place the movement well after the settle point rather than before the
    first reminder has even gone out.
    """
    base = time.monotonic()
    step = cflow_clock.REMINDER_POLL
    for i in range(cycles):
        at = base + interval * i
        while at < base + interval * (i + 1):
            asyncio.run(service.tick(at))
            per_poll(sess, at - (base + interval * i))
            at += step


def _service(sess, proj):
    return session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    )


def test_an_animating_terminal_does_not_earn_the_repeat(proj):
    """Bytes keep flowing, no non-animated row changes: that is not work."""
    sess = _ScriptedSession("w1", str(proj))
    service = _service(sess, proj)
    _run(service, sess, 6, per_poll=lambda s, _off: setattr(
        s, "bytes_out", s.bytes_out + 1
    ))
    assert len(sess.delivered) == 1


def test_a_restamped_grid_does_not_earn_the_repeat(proj):
    """A resize moves every row without the program writing a byte."""
    sess = _ScriptedSession("w1", str(proj))
    service = _service(sess, proj)
    _run(service, sess, 6, per_poll=lambda s, _off: setattr(
        s, "paints", s.paints + 1
    ))
    assert len(sess.delivered) == 1


def _both(sess, _off):
    sess.paints += 1
    sess.bytes_out += 1


def test_short_bursts_pace_the_repeat_by_how_much_the_session_moved(proj):
    """Both readings move, well after the settle point, but only briefly.

    This is the case only the firing condition catches: the settled baseline
    was left behind (both readings differ from it) and the session reports no
    idle duration, so neither suppression applies. The timer alone would have
    typed into this terminal once per cycle.

    What the condition does instead is pace the repeat by the work: two scans
    of movement per cycle is 30 s, so REMINDER_MIN_MOVEMENT is reached every
    second cycle and the reminder arrives then. The total carries across
    cycles rather than resetting, because work spread thin is still work.
    """
    assert cflow_clock.REMINDER_MIN_MOVEMENT == 2 * (2 * cflow_clock.REMINDER_POLL)
    sess = _ScriptedSession("w1", str(proj))
    service = _service(sess, proj)
    cycles, burst = 6, 2 * cflow_clock.REMINDER_POLL
    # Movement placed halfway through each cycle: long after the delivery has
    # settled, long before the next one is due.
    _run(service, sess, cycles, per_poll=lambda s, off: (
        _both(s, off) if 300.0 <= off < 300.0 + burst else None
    ))
    # One opening reminder, then one per two cycles of 30 s movement.
    assert len(sess.delivered) == 3
    assert len(sess.delivered) < cycles  # what the bare timer would have sent


def test_a_terminal_that_keeps_moving_earns_every_repeat(proj):
    """Both readings advance on every scan: the session is working."""
    sess = _ScriptedSession("w1", str(proj))
    service = _service(sess, proj)
    _run(service, sess, 4, per_poll=_both)
    assert len(sess.delivered) == 4


def test_a_gap_in_the_scan_loop_does_not_count_as_movement(proj):
    """A look credits one scan, not the whole interval since the last look.

    The daemon log has a gap between 2026-09-19 17:36 and 2026-09-20 01:01.
    Whatever produced it -- a suspended machine, a stalled tick loop -- both
    readings differ on the far side of it, and crediting the elapsed time
    would clear REMINDER_MIN_MOVEMENT from a single observation.
    """
    sess = _ScriptedSession("w1", str(proj))
    entry = {
        "moved_for": 0.0, "seen_at": 1000.0,
        "seen_activity": "paint-0", "seen_output_at": "out-0",
    }
    sess.paints, sess.bytes_out = 1, 1
    cflow_clock.observe_movement(sess, entry, 1000.0 + 7 * 3600)
    assert entry["moved_for"] == cflow_clock.REMINDER_POLL
    assert not cflow_clock.moved_enough(sess, entry)

    # An ordinary scan is unaffected: it credits the real interval.
    sess.paints, sess.bytes_out = 2, 2
    cflow_clock.observe_movement(sess, entry, 1000.0 + 7 * 3600 + 15.0)
    assert entry["moved_for"] == 2 * cflow_clock.REMINDER_POLL


def test_a_stance_change_reaches_a_session_that_never_moved(proj):
    """What the movement rule paces is the repeat, not a state update.

    A changed role or stance is current state the session has not received,
    and scan_roles makes it due at once for that reason.  Whether the
    terminal earned a repeat is a question about the same reminder being
    sent again, so it must not hold back a different one.
    """
    sess = _ScriptedSession("w1", str(proj))
    mesh_mgr = _FakeMeshMgr(_FakeMesh("m", 0), role="worker")
    service = session_reminder.SessionReminderService(
        _KinManager({"w1": sess}), mesh_mgr
    )
    cfg = {"role_reminder": True, "role_reminder_interval": 600.0}
    service.scan_roles(1000.0, cfg)
    due = service.scan_roles(1601.0, cfg)
    assert due
    asyncio.run(
        service._deliver_session("w1", roles=due[0][1], role_due=True, now=1601.0)
    )
    # The session answers nothing and paints nothing from here on.
    for at in (1640.0, 1700.0, 2300.0, 2900.0):
        assert service.scan_roles(at, cfg) == []
    assert len(sess.delivered) == 1

    mesh_mgr._role = "reviewer"
    due = service.scan_roles(2901.0, cfg)
    assert [e["name"] for _name, entries in due for e in entries] == ["reviewer"]


# --------------------------------------------------------------------------- #
# v2 runs (claunch-ccoof): read from each live session's own slot
# --------------------------------------------------------------------------- #
V2_TWO = """cflow: 2
name: v2two
nodes:
  a: {title: Step A, prompt: write the parser}
  b: {title: Step B, prompt: write the docs}
body:
  seq: [a, b]
"""

V2_SUBAGENT = """cflow: 2
name: v2sub
nodes:
  report: {title: Report, prompt: write the report,
           executor: [subagent], returns: {ok: {path: str}}}
body: report
"""

V2_USER_PICK = """cflow: 2
name: v2pick
nodes:
  a: {title: Step A, prompt: do a}
body:
  choose:
    prompt: which way?
    chooser: user
    options:
      go: {then: a}
"""


def _start_v2(cwd, src, scope="w1"):
    from claude_launcher.cflow2 import frontend, runtime
    return runtime.start(frontend.compile_text(src), cwd=cwd, scope=scope, caps={})


def test_a_v2_run_waiting_on_its_driver_is_reminded(proj):
    from claude_launcher.cflow2 import runtime

    cwd = str(proj)
    _start_v2(cwd, V2_TWO)
    sess = _ActivitySession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    assert clock.scan(t) == []                       # armed, not fired
    due = clock.scan(t + 601)
    assert [(c, s, k) for c, s, _, k in due] == [(cwd, "w1", "reminder")]
    first = due[0][2]
    assert "cflow2" in first and "write the parser" in first
    assert "flow_status" in first
    asyncio.run(clock._deliver(*due[0]))
    assert len(sess.delivered) == 1

    # the same position on a still screen stays quiet; a moved one hears
    # the short form, without the task text
    assert clock.scan(t + 1202) == []
    sess.activity = "second"
    second = clock.scan(t + 1803)[0][2]
    assert "short form" in second and "write the parser" not in second

    # the run moving re-arms on the next task, in full
    runtime.report("a", cwd=cwd, scope="w1")
    assert clock.scan(t + 1900) == []
    assert "write the docs" in clock.scan(t + 1900 + 601)[0][2]


def test_a_v2_run_waiting_on_a_subagent_delegation_is_reminded(proj):
    """claunch-7u8as: a sub-agent delegation is neither a task nor a choice,
    but it is the driver's own work -- and the block names it instead of
    printing an empty "waiting on you:" line."""
    from claude_launcher.cflow2 import frontend, runtime

    cwd = str(proj)
    runtime.start(frontend.compile_text(V2_SUBAGENT), cwd=cwd, scope="w1",
                  caps={"subagent.spawn": True, "mcp.claunch": True})
    assert runtime.status(cwd=cwd, scope="w1", tick=False)["delegations"][0]["executor"] \
        == "subagent"
    sess = _ActivitySession("w1", cwd)
    clock = cflow_clock.ReminderClock(_FakeManager({"w1": sess}))
    t = time.monotonic()
    assert clock.scan(t) == []                       # armed, not fired
    due = clock.scan(t + 601)
    assert [(c, s, k) for c, s, _, k in due] == [(cwd, "w1", "reminder")]
    text = due[0][2]
    assert "waiting on you: report" in text
    assert "flow_status" in text


def test_a_v2_run_parked_on_a_users_choice_is_not_reminded(proj):
    cwd = str(proj)
    _start_v2(cwd, V2_USER_PICK)
    clock = cflow_clock.ReminderClock(
        _FakeManager({"w1": _FakeSession("w1", cwd)}))
    clock.scan(1000.0)
    assert clock.scan(99999.0) == []


def test_a_v2_run_without_its_session_is_not_reminded(proj):
    """The slot is found through a live session; an orphaned run's driver
    has nobody to hear it."""
    cwd = str(proj)
    _start_v2(cwd, V2_TWO)
    clock = cflow_clock.ReminderClock(
        _FakeManager({"w2": _FakeSession("w2", cwd)}))
    clock.scan(1000.0)
    assert clock.scan(99999.0) == []


def test_a_slot_with_a_parked_v1_run_reminds_its_live_v2_run(proj):
    """Both clocks' runs in one slot: v1 keeps it while it has the agent's
    position; otherwise the v2 run's timer is not dropped on every pass."""
    cwd = str(proj)
    (proj / ".claunch" / "workflows" / "gated.yaml").write_text(
        "name: gated\nsteps:\n  ship:\n    gate: human review\n"
        "    instructions: ship it\n", encoding="utf-8")
    cflow_engine.start("gated", cwd=cwd, scope="w1")
    _start_v2(cwd, V2_TWO)
    clock = cflow_clock.ReminderClock(
        _FakeManager({"w1": _FakeSession("w1", cwd)}))
    clock.scan(1000.0)
    due = clock.scan(1000.0 + 601)
    assert len(due) == 1 and "write the parser" in due[0][2]


def test_a_v2_run_driven_from_another_session_is_left_out(proj):
    """The reminder goes to the slot's own session; a run whose recorded
    driver is somebody else is not that session's to move."""
    from claude_launcher.cflow2 import store as cstore

    cwd = str(proj)
    _start_v2(cwd, V2_TWO)
    st = cstore.RunStore(cwd, "w1")
    with st.lock():
        state = st.load_state()
        state["driver"] = "w9"
        st.save_state(state)
    clock = cflow_clock.ReminderClock(
        _FakeManager({"w1": _FakeSession("w1", cwd)}))
    clock.scan(1000.0)
    assert clock.scan(99999.0) == []


# --------------------------------------------------------------------------- #
# the opt-in backoff on the cflow source (claunch-2ybw3.2)
# --------------------------------------------------------------------------- #
def test_cflow_backoff_spaces_repeats_and_a_compaction_restores_the_full_step(proj):
    """``cflow_clock`` reads the backed-off interval; a verdict resets it.

    With ``notice_delivery.kinds.session_reminder.backoff`` on, the cflow
    source's repeats at one position double (600, 1200, 2400 s). A
    compaction verdict brings the next repeat back to the base interval and,
    with the reduced body on, restates the step in full once.
    """
    from claude_launcher.daemon import compaction_state

    compaction_state.TRACKER.reset()
    store.update(lambda doc: doc.setdefault("daemon", {}).update({
        "notice_delivery": {"enabled": True, "kinds": {"session_reminder": {
            "mode": "immediate", "backoff": {"factor": 2, "max": 3000}}}},
        "session_reminder_reduce": True,
    }))
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    service = session_reminder.SessionReminderService(_FakeManager({"w1": sess}))

    def fire(start, until):
        times, now = [], start
        while now <= until:
            before = len(sess.delivered)
            asyncio.run(service.tick(now))
            if len(sess.delivered) > before:
                times.append(now)
            now += 60.0
        return times

    try:
        fired = fire(1000.0, 1000.0 + 600 + 1200 + 2400 + 60)
        assert [b - a for a, b in zip(fired, fired[1:])] == [1200.0, 2400.0], fired
        entry = next(e for (c, s), e in service._seen.items() if s == "w1")
        assert entry["backoff"] == 3 and entry["restated"] is True
        last = fired[-1]
        compaction_state.TRACKER.record("w1", "hook", detail="SessionStart:compact")
        # The next pass resets the count and hands the step its full form.
        asyncio.run(service.tick(last + 60.0))
        assert entry["backoff"] == 0 and entry["restated"] is False
        fired = fire(last + 120.0, last + 700.0)
        assert fired == [last + 600.0]
        assert "## Cflow" in sess.delivered[-1]
        assert entry["restated"] is True
    finally:
        compaction_state.TRACKER.reset()


def test_compaction_measure_reads_the_size_without_changing_a_reminder(proj):
    """``compaction.measure`` alone runs the size read; reminders stay fixed."""
    from claude_launcher.daemon import compaction_state

    compaction_state.TRACKER.reset()
    store.update(lambda doc: doc.setdefault("daemon", {}).update({
        "compaction": {"measure": True},
    }))
    cwd = str(proj)
    cflow_engine.start("linear", cwd=cwd, scope="w1")
    sess = _FakeSession("w1", cwd)
    service = session_reminder.SessionReminderService(_FakeManager({"w1": sess}))
    reads = []

    def reader(sdef):
        reads.append(sdef.name)
        return {"tokens": 200_000}

    real = compaction_state._default_reader
    compaction_state._default_reader = reader
    try:
        now, fired = 1000.0, []
        while now <= 1000.0 + 3 * 600 + 60:
            before = len(sess.delivered)
            asyncio.run(service.tick(now))
            if len(sess.delivered) > before:
                fired.append(now)
            now += 60.0
        assert [b - a for a, b in zip(fired, fired[1:])] == [600.0, 600.0], fired
        assert reads and set(reads) == {"w1"}
        entry = next(e for (c, s), e in service._seen.items() if s == "w1")
        assert "backoff" not in entry
    finally:
        compaction_state._default_reader = real
        compaction_state.TRACKER.reset()
