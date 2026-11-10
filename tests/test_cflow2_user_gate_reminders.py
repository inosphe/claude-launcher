"""Repeating reminders are held while a v2 run waits on a person.

The person asked (claunch-7s4sr, 2026-11-09) that a session sitting on a
user gate look held without being held: no source is typed into it while the
run is stopped on somebody a reminder cannot move, and the moment the gate
opens the clocks resume rather than paying out the waiting time at once.

Two questions are tested here and they are separate on purpose:

* Which positions are the person's (:func:`cflow2_web.waits_on_person`) --
  the same judgement the session rail draws its ``blocking`` flag from.
* What the reminder service does with a source that came due at one: it
  stamps ``held_at`` and delivers nothing, exactly as the idle path does.
  That stamp is what makes the next due pass after the gate a re-arm
  instead of a burst.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.daemon import cflow2_pause, cflow2_web, session_reminder
from claude_launcher.daemon.harness import SessionDef


def _run(tmp_path, monkeypatch, body, *, scope="s1"):
    """Start a compiled v2 run in ``tmp_path`` and answer with its (cwd, scope)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    flow = {"cflow": 2, "name": "gates", "returns": {"ok": {}},
            "nodes": {
                "work": {"prompt": "do it"},
                "askme": {"ask": {"prompt": "approve?", "otherwise": "human"}},
            },
            "body": body}
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    kw = {"cwd": str(tmp_path), "scope": scope}
    runtime.start(chart, caps={}, now=1_000.0, **kw)
    return kw


#: A choice only the agent can take.
AGENT_PICK = {"id": "agentpick", "choose": {
    "chooser": "agent", "prompt": "pick", "options": {"a": {"then": [{"return": "ok"}]}}}}
#: A choice only a person can take.
USER_PICK = {"id": "pickme", "choose": {
    "chooser": "user", "prompt": "which?", "options": {"a": {"then": [{"return": "ok"}]}}}}
#: The gate the round stops on until the plan panel is answered.
PLAN_WAIT = {"id": "planwait", "wait": {
    "probe": ["claunch", "gate", "plan-waiting", "--notify"], "poll": 30}}


# -- which positions are the person's ---------------------------------------


@pytest.mark.parametrize("body,expected", [
    # a task is the agent's: nothing to hold
    (["work"], False),
    # an agent's own choice is its work, too
    ([AGENT_PICK], False),
    # an ask that fell to a human
    (["askme"], True),
    # a chooser: user choice
    ([USER_PICK], True),
    # a wait on the plan-waiting gate -- the round is stopped until the
    # person decides in the plan panel
    ([PLAN_WAIT], True),
])
def test_waits_on_person_reads_the_runs_gates(tmp_path, monkeypatch, body, expected):
    kw = _run(tmp_path, monkeypatch, body)
    assert cflow2_web.waits_on_person(kw["cwd"], kw["scope"]) is expected
    assert cflow2_pause.scope_on_user_gate(kw["cwd"], kw["scope"]) is expected


def test_an_unreadable_run_is_not_a_person_gate(tmp_path):
    """A run that cannot be read has not shown that a person owes it
    anything; holding reminders for that would silence a session for the
    wrong reason."""
    assert cflow2_web.waits_on_person(str(tmp_path), "nosuch") is False
    assert cflow2_pause.scope_on_user_gate("", "s1") is False


def test_the_plan_pause_is_still_read_as_a_pause(tmp_path, monkeypatch):
    """``scope_paused`` stays the narrow question plan answers are deferred
    on: the pause node alone. The plan gate's plain wait is a person's gate
    for reminders but not a pause."""
    kw = _run(tmp_path, monkeypatch, [PLAN_WAIT])
    assert cflow2_pause.scope_paused(kw["cwd"], kw["scope"]) is False
    assert cflow2_pause.scope_on_user_gate(kw["cwd"], kw["scope"]) is True


# -- what the reminder service does at one ----------------------------------


class _FakeSession:
    def __init__(self, name: str, cwd: str, packs=()) -> None:
        self.exited = False
        self.sdef = SessionDef(name=name, cwd=cwd, prompt_packs=packs)
        self.delivered: list = []

    def status(self, threshold=None):
        return "busy"

    async def deliver(self, text: str) -> bool:
        self.delivered.append(text)
        return True

    def reminders_paused(self) -> bool:
        return False


class _FakeManager:
    def __init__(self, sessions: dict) -> None:
        self.sessions = sessions

    def get(self, name: str):
        return self.sessions[name]

    def list(self):
        return list(self.sessions.values())

    def persist(self) -> None:
        return None


PACK = {"id": "pk-1", "text": "pack text", "source": "workspace"}


def _clock(tmp_path, monkeypatch, body):
    """A reminder service with one session whose prompt pack came due."""
    kw = _run(tmp_path, monkeypatch, body, scope="s1")
    session = _FakeSession("s1", kw["cwd"], packs=(PACK,))
    service = session_reminder.SessionReminderService(_FakeManager({"s1": session}))
    now = 1_000.0
    # Arm the pack source, then age it: the next pass is due (600 s).
    asyncio.run(service.tick(now))
    entry = service._packs["s1"]
    entry["at"] = now - 601
    return service, session, kw, entry


def test_a_due_reminder_is_held_at_a_person_gate(tmp_path, monkeypatch):
    service, session, _kw, entry = _clock(tmp_path, monkeypatch, ["askme"])
    asyncio.run(service.tick(2_000.0))
    assert session.delivered == [], "the person's gate took a reminder"
    assert entry["held_at"] == 2_000.0


def test_the_same_reminder_is_delivered_when_the_run_is_the_agents(tmp_path, monkeypatch):
    """The control: the hold is the gate's, not the source's."""
    service, session, _kw, entry = _clock(tmp_path, monkeypatch, ["work"])
    asyncio.run(service.tick(2_000.0))
    assert session.delivered, "a due pack was not delivered at the agent's task"
    assert entry["held_at"] is None


def test_the_held_reminder_rearms_after_the_gate_opens(tmp_path, monkeypatch):
    """Leaving the gate does not pay out the waiting time as a burst: the
    first due pass re-arms, the one after it speaks."""
    service, session, kw, entry = _clock(tmp_path, monkeypatch, ["askme"])
    asyncio.run(service.tick(2_000.0))
    assert session.delivered == []
    # the person answers: the run leaves the ask and stands on its task
    [ask] = runtime.status(cwd=kw["cwd"], scope=kw["scope"], tick=False)["asks"]
    runtime.approve(ask["instance"], decision="approve", **kw)
    assert cflow2_web.waits_on_person(kw["cwd"], kw["scope"]) is False

    asyncio.run(service.tick(2_100.0))
    assert session.delivered == [], "the held reminder landed as a burst"
    assert entry["held_at"] is None and entry["at"] == 2_100.0
    asyncio.run(service.tick(2_800.0))          # one full interval later
    assert session.delivered, "the source never resumed after the gate"
