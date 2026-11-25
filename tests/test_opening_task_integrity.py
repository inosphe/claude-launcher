"""The opening task has to survive every step between the request and the
session's first turn, and an empty one has to be visible as empty.

``SessionDef.task`` is a *record*: the live copy goes in once, on the first
spawn, and a restore does not replay it (see :mod:`daemon.rebrief`, which is
what restates it). So the record is the only thing that can tell a later
reader — a re-briefing after a compaction, a person opening the detail panel,
the session itself after a restart into an empty terminal — what the session
was asked to do. If it is dropped anywhere between the request and the
registry, nothing downstream can tell that from a session that was never
given a task at all (claunch-1g84z).

These tests pin the three places that answer that:

* the record survives the round trip the registry uses (``to_dict`` ->
  ``from_dict``), and the relaunch normalisation a restore applies;
* a task made only of whitespace cannot masquerade as a task — the
  definition stores ``None`` for it, exactly as it stores ``None`` for an
  absent one (``harness.SessionDef.from_dict``), the plan does not count it
  as what the session was asked to do (``Plan.wanted``), and ``arrange``
  does not report it as queued (claunch-1g84z.1);
* what ``onboard.arrange`` composes is what :mod:`daemon.session_opening`
  records — and a blank composition is recorded as nothing rather than as an
  opening that carries an empty instruction.
"""

from __future__ import annotations

import asyncio
import sys

from claude_launcher import store
from claude_launcher.daemon import harness, onboard, session_opening
from claude_launcher.daemon.harness import SessionDef


def _py_harness() -> None:
    # The command must resolve on PATH on every platform the sweep runs on:
    # ``true`` is not there when Windows runs the venv's python directly
    # (claunch-0vtm9.3), the running interpreter always is.
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable]}}}
        )
    )


def test_the_record_survives_the_registry_round_trip(home):
    """``persist`` writes ``sdef.to_dict()`` and a boot reads it back through
    ``SessionDef.from_dict``. A task lost here is lost for every session the
    daemon ever restarts, and no error is raised anywhere."""
    original = SessionDef(name="w1", harness="py", task="count the beans")
    entry = {"def": original.to_dict(), "was_running": True}
    assert SessionDef.from_dict(entry["def"]).task == "count the beans"


def test_the_record_survives_the_relaunch_normalisation(home, tmp_path):
    """A restore rebuilds the definition through ``normalize`` before the
    command is built. Nothing replays the opening on that path, so the record
    is what the session can still be re-briefed from — it must come through
    unchanged."""
    _py_harness()
    sdef = harness.normalize(
        SessionDef(name="w1", harness="py", cwd=str(tmp_path), task="count the beans")
    )
    restored = harness.normalize(
        SessionDef.from_dict(sdef.to_dict()), restoring=True
    )
    assert restored.task == "count the beans"


def test_a_whitespace_task_is_stored_as_no_task(home):
    """The daemon mints the opening from this field, so a box holding only
    spaces must not read as an instruction. ``from_dict`` strips it, which is
    the same answer an absent task gets."""
    assert SessionDef.from_dict(
        {"name": "w1", "harness": "py", "task": "   \n\t "}
    ).task is None
    assert SessionDef.from_dict({"name": "w1", "harness": "py"}).task is None


def test_arrange_composes_the_task_last_and_records_what_it_composed(home):
    """The task is the last section of the opening on purpose (it is what the
    session acts on first), and the record is that same block verbatim — the
    two must not drift, or "Re-inject opening" would hand over a different
    text than the session first received."""
    async def scenario():
        plan = onboard.Plan(task="count the beans")
        report, block = await onboard.arrange(plan, name="w1", cwd="", mesh_mgr=None)
        return plan, report, block

    plan, report, block = asyncio.run(scenario())
    assert plan.wanted is True
    assert report["task"] == {"ok": True, "queued": True}
    assert block.endswith("count the beans")

    assert session_opening.record("w1", block) is True
    found = session_opening.read("w1")
    assert found is not None and found["text"].endswith("count the beans")


def test_a_blank_opening_is_not_recorded_even_when_a_plan_asked_for_one(home):
    """A blank task must not be recorded as an opening: an opening record that
    says "here is what you were asked" and then holds whitespace would make
    the detail panel and a re-briefing both report an instruction that was
    never given."""
    async def scenario():
        plan = onboard.Plan(task="   \n\t ")
        return plan, await onboard.arrange(plan, name="w2", cwd="", mesh_mgr=None)

    plan, (report, block) = asyncio.run(scenario())
    # A task of spaces is not a task: the plan does not count it as the one
    # thing the session was asked to do, and the report does not claim it was
    # queued (claunch-1g84z.1).
    assert plan.wanted is False
    assert "task" not in report
    # The record refuses the blank block, so a reader is told nothing was
    # given rather than being handed whitespace as the opening.
    assert block.strip() == ""
    assert session_opening.record("w2", block) is False
    assert session_opening.read("w2") is None
    assert session_opening.view("w2", SessionDef(name="w2", harness="py")).get(
        "source") == session_opening.NONE


def test_a_blank_task_is_not_reported_as_queued(home):
    """The bug this round fixes (claunch-1g84z.1): ``arrange`` reported
    ``{"ok": True, "queued": True}`` for a task of spaces, while the definition
    (``from_dict``) and the opening record both held nothing. A caller read
    success and got a session with no instruction in it.

    The report is the axis that was missing: ``from_dict`` is pinned above, and
    the record is pinned above; this is the answer the *caller* gets.
    """
    async def scenario():
        plan = onboard.Plan(task="   \n\t ")
        report, block = await onboard.arrange(plan, name="w3", cwd="", mesh_mgr=None)
        return plan, report, block

    plan, report, block = asyncio.run(scenario())
    assert plan.wanted is False
    assert report.get("task") is None, (
        "a task of spaces was reported as queued: the caller believes an "
        f"instruction was delivered, and none was. report={report!r}"
    )
    assert block.strip() == ""


def test_an_ordinary_task_still_reports_queued(home):
    """The fix above must not turn a real task into silence. A task whose only
    sin is surrounding whitespace is still a task: it is reported, appended,
    and recorded. Only the *judgement* about emptiness moved — what gets
    appended is the caller's text verbatim, as it was before this round, so
    the opening a session receives is the one the caller wrote."""
    async def scenario():
        plan = onboard.Plan(task="  count the beans  ")
        report, block = await onboard.arrange(plan, name="w4", cwd="", mesh_mgr=None)
        return plan, report, block

    plan, report, block = asyncio.run(scenario())
    assert plan.wanted is True
    assert report["task"] == {"ok": True, "queued": True}
    assert block.rstrip().endswith("count the beans")
