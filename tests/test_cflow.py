"""cflow: graph model validation, engine state machine, gates, loops, MCP."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone

import pytest

from claude_launcher import cli, daemon_client
from claude_launcher.cflow import checkout, engine, mcp, model, responders, state as state_mod
from claude_launcher.cflow.engine import CflowError
from claude_launcher.cflow.model import WorkflowError

from test_daemon_wedge import _stub_connect

LINEAR = """
name: linear
steps:
  one:
    instructions: do one
    next: two
  two:
    instructions: do two
"""

GATED = """
steps:
  work:
    instructions: do work
    next: ship
  ship:
    gate: approve shipping
    instructions: ship it
"""

BRANCHED = """
steps:
  triage:
    select:
      prompt: pick a path
      chooser: agent
      options:
        a: {description: path a, next: a1}
        b: {description: skip straight on, next: common}
  a1:
    instructions: do a1
    next: common
  common:
    instructions: after the branch
"""

USER_BRANCH = """
steps:
  triage:
    select:
      prompt: risky?
      chooser: user
      options:
        auto:  {description: go, next: after}
        human: {description: review, next: after}
  after:
    instructions: continue
"""

REASON_BRANCH = """
steps:
  decide:
    select:
      prompt: decide
      chooser: agent
      require_reason: true
      options:
        run: {description: run, next: done}
        skip: {description: skip, next: done}
  done:
    instructions: done
"""


def test_run_state_cache_is_reused_without_sharing_mutations(
    home, tmp_path, monkeypatch
):
    state_mod.save_state({"status": "step", "nested": {"visit": 1}}, str(tmp_path))
    loads = 0
    real_loads = state_mod.json.loads

    def counted_loads(text):
        nonlocal loads
        loads += 1
        return real_loads(text)

    monkeypatch.setattr(state_mod.json, "loads", counted_loads)
    first = state_mod.load_state(str(tmp_path))
    first["nested"]["visit"] = 99
    second = state_mod.load_state(str(tmp_path))

    assert loads == 1
    assert second["nested"]["visit"] == 1

    state_mod.save_state({"status": "done", "nested": {"visit": 2}}, str(tmp_path))
    assert state_mod.load_state(str(tmp_path))["nested"]["visit"] == 2
    assert loads == 2

LOOP = """
max_visits: 2
steps:
  impl:
    instructions: implement or rework
    next: review
  review:
    select:
      prompt: good enough?
      chooser: agent
      options:
        again: {description: loop back, next: impl}
        done:  {description: finish, next: end}
"""

RECUR = """
name: heartbeat
recur: true
steps:
  a:
    instructions: do a
    next: b
  b:
    instructions: do b
"""

GATED_LOOP = """
steps:
  fix:
    instructions: fix things
    next: review
  review:
    gate: human review required
    instructions: relay the review verdict
    next: decide
  decide:
    select:
      prompt: reviewer satisfied?
      chooser: agent
      options:
        "no":  {description: another pass, next: fix}
        "yes": {description: done, next: end}
"""

ASK_FLOW = """
steps:
  impl:
    instructions: implement
    next: ship
  ship:
    ask:
      prompt: ship it?
      from: [{role: leader}]
      on_decline: impl
    instructions: ship it
"""

ASK_HOLD = """
steps:
  ship:
    ask:
      prompt: ship it?
      from: [{role: leader}]
    instructions: ship it
"""

ASK_TWO_GROUPS = """
steps:
  ship:
    ask:
      prompt: ship it?
      from: [{role: reviewer}, {role: leader}]
    instructions: ship it
"""

#: What the default arrangement needs: `cut` is not an accident here, it is
#: how a spawned worker starts (wired to its parent alone), so without the
#: declaration this group is empty every round.
ASK_CONNECT = """
steps:
  ship:
    ask:
      prompt: ship it?
      from: [{role: reviewer, connect: true}, {role: leader}]
      otherwise: self
    instructions: ship it
"""

ASK_SELF = """
steps:
  ship:
    ask:
      prompt: ship it?
      from: [{role: leader}]
      otherwise: self
    instructions: ship it
"""

ASK_LOOP = """
steps:
  ship:
    ask:
      prompt: ship it?
      from: [{role: leader}]
    instructions: ship it
    next: again
  again:
    select:
      prompt: once more?
      chooser: agent
      options:
        "yes": {description: loop, next: ship}
        "no":  {description: done, next: end}
"""

DELEGATED_BRANCH = """
steps:
  verdict:
    select:
      prompt: ready?
      chooser:
        from: [{role: reviewer}]
      options:
        ready:  {description: ship it, next: end}
        rework: {description: another pass, next: impl}
  impl:
    instructions: rework
    next: verdict
"""

BRANCH_SELF = DELEGATED_BRANCH.replace(
    "from: [{role: reviewer}]", "from: [{role: reviewer}]\n        otherwise: self"
)

#: `self:<option>` — the exhausted select takes the named branch itself, by
#: nobody, where bare `self` would hand the choice back to the driver.
BRANCH_SELF_DEFAULT = DELEGATED_BRANCH.replace(
    "from: [{role: reviewer}]",
    "from: [{role: reviewer}]\n        otherwise: self:ready",
)


@pytest.fixture
def flow_dir(home, tmp_path, monkeypatch):
    """An isolated project cwd with a project workflow dir."""
    proj = tmp_path / "proj"
    (proj / ".claunch" / "workflows").mkdir(parents=True)
    monkeypatch.chdir(proj)
    monkeypatch.delenv(state_mod.SESSION_ENV, raising=False)
    # The MCP fence lives in module state (one server process = one agent);
    # tests share a process, so each starts from a blank one.
    mcp._seen_run = None
    return proj


def _write(proj, name, text):
    path = proj / ".claunch" / "workflows" / f"{name}.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _advance(summary, details=None):
    """The full completion protocol for one executable step: report, then next."""
    engine.report(summary, details)
    return engine.next_step()


def _driving_session(monkeypatch, name="driver"):
    """Run as a managed session, so the run has an identity to delegate FROM."""
    monkeypatch.setenv(state_mod.SESSION_ENV, name)


def test_agent_select_with_required_reason_is_rejected_when_missing(
    flow_dir, monkeypatch
):
    _driving_session(monkeypatch)
    _write(flow_dir, "reason", REASON_BRANCH)
    engine.start("reason")
    with pytest.raises(CflowError, match="requires a reason"):
        engine.select("skip")
    engine.select("skip", "changed files are documentation only")
    event = next(
        e for e in state_mod.read_journal() if e["event"] == "select_confirmed"
    )
    assert event["reason"] == "changed files are documentation only"


def _mesh(monkeypatch, *members, parent=None, cut=(), local=True, patched=None):
    """Stand in for the daemon roster read. ``members`` are (role, session).

    The driving session is handle ``dev1``; each member becomes the handle
    ``role-session``, wired to ``dev1`` unless its handle is in ``cut``. Pass
    ``parent`` to put a handle above the driver, and a third tuple element to
    give a member its own parent (that is how a descendant is built).

    Only the daemon read is faked: the pool, the reach and the matching are the
    real :func:`responders.pool`, so these tests exercise the code that decides
    who may be asked rather than a re-implementation of it.
    """
    roster = [_member("dev1", "driver", "worker", parent=parent)]
    for role, session, *rest in members:
        roster.append(
            _member(
                f"{role}-{session}", session, role,
                parent=(rest[0] if rest else None), local=local,
            )
        )
    known = {m["handle"] for m in roster}
    for handle in [parent] + [m["parent"] for m in roster]:
        # A parent named but not enrolled is a hole in the fixture, not a case:
        # the daemon publishes the nearest *enrolled* ancestor.
        assert handle is None or handle in known, f"unknown parent {handle!r}"
    _roster(
        monkeypatch,
        {
            "name": "team",
            "members": roster,
            "member_links": [
                {"a": "dev1", "b": m["handle"], "enabled": m["handle"] not in cut}
                for m in roster[1:]
            ],
        },
        patched=patched,
    )
    monkeypatch.setattr(responders, "deliver", lambda ask, **kw: None)


# --------------------------------------------------------------------------- #
# model: parsing + graph validation
# --------------------------------------------------------------------------- #
def test_parse_valid_graph():
    wf = model.parse(BRANCHED, default_name="x")
    assert wf.start == "triage"
    assert wf.steps["triage"].is_select
    assert wf.steps["a1"].next == "common"
    assert wf.steps["common"].next is None  # implicit termination
    assert wf.warnings == []


def test_shared_target_needs_no_duplication():
    wf = model.parse(USER_BRANCH)
    opts = wf.steps["triage"].select.options
    assert opts["auto"].next == opts["human"].next == "after"


@pytest.mark.parametrize("bad, missing", [
    pytest.param(
        "steps:\n  a:\n    instructions: x\n    next: nope\n",
        "nope",
        id="unknown_target_rejected",
    ),
    pytest.param(
        """
steps:
  ship:
    ask:
      prompt: ok?
      on_decline: nowhere
    instructions: ship
""",
        "nowhere",
        id="decline_target_must_exist",
    ),
])
def test_an_edge_to_a_step_that_does_not_exist_is_refused(bad, missing):
    """Both spellings of one rule: a route that names no step is refused.

    ``next:`` is a step's own edge; ``on_decline:`` is the route an ``ask``
    opens when the answer is no. One validator answers both, which the pair
    used to hide: disabling its check turned the two old tests red together
    and nothing else (claunch-mzp2z, mutation in that issue). The cases keep
    the old test names as ids, so a failure report still says which spelling
    was being read.
    """
    with pytest.raises(WorkflowError, match=f"unknown step {missing!r}"):
        model.parse(bad)


def test_end_is_reserved():
    bad = "steps:\n  end:\n    instructions: x\n"
    with pytest.raises(WorkflowError, match="reserved"):
        model.parse(bad)


def test_select_step_may_not_have_next():
    bad = """
steps:
  s:
    next: s2
    select:
      prompt: p
      options:
        a: {description: d, next: s2}
  s2:
    instructions: x
"""
    with pytest.raises(WorkflowError, match="'next' is not allowed"):
        model.parse(bad)


def test_cycle_is_warned_not_rejected():
    wf = model.parse(LOOP)
    assert any("cycle" in w for w in wf.warnings)


def test_endless_loop_is_an_error():
    bad = """
steps:
  a:
    instructions: x
    next: b
  b:
    instructions: y
    next: a
"""
    with pytest.raises(WorkflowError, match="no termination is reachable"):
        model.parse(bad)


def test_trapped_and_unreachable_warnings():
    text = """
steps:
  start:
    select:
      prompt: p
      chooser: agent
      options:
        out:  {description: finishes, next: end}
        trap: {description: never returns, next: t1}
  t1:
    instructions: spin
    next: t2
  t2:
    instructions: spin more
    next: t1
  orphan:
    instructions: nobody points here
"""
    wf = model.parse(text)
    assert any("can never reach a termination" in w and "t1" in w for w in wf.warnings)
    assert any("unreachable" in w and "orphan" in w for w in wf.warnings)


def test_bad_chooser_rejected():
    bad = """
steps:
  s:
    select:
      prompt: p
      chooser: nobody
      options:
        a: {description: d}
"""
    with pytest.raises(WorkflowError, match="chooser"):
        model.parse(bad)


DONE_WHEN = """
name: dw
steps:
  design:
    instructions: write the note
    done_when: the note is filed in the report
    next: suite
  suite:
    instructions: run the suite
    verify: "pytest -q"
    next: silent
  silent:
    instructions: nothing states when this is done
"""


def test_done_when_parsed_and_criterionless_steps_collected():
    wf = model.parse(DONE_WHEN)
    assert wf.steps["design"].done_when == "the note is filed in the report"
    assert wf.steps["silent"].done_when is None
    # One aggregated advice line names exactly the steps with no completion
    # criterion: 'design' has done_when, 'suite' has verify, 'silent' neither.
    assert len(wf.advice) == 1
    assert "silent" in wf.advice[0]
    assert "design" not in wf.advice[0]
    assert "suite" not in wf.advice[0]


def test_every_step_covered_means_no_advice():
    wf = model.parse(
        "steps:\n  a:\n    instructions: x\n    done_when: x is true\n"
    )
    assert wf.advice == []


def test_done_when_must_be_a_string():
    bad = "steps:\n  a:\n    instructions: x\n    done_when: [not, prose]\n"
    with pytest.raises(WorkflowError, match="done_when"):
        model.parse(bad)


def test_done_when_rejected_on_select_step():
    bad = """
steps:
  s:
    done_when: chosen
    select:
      prompt: p
      chooser: agent
      options:
        a: {description: d, next: end}
"""
    with pytest.raises(WorkflowError, match="not allowed on a select"):
        model.parse(bad)


# --------------------------------------------------------------------------- #
# engine: linear flow + reports
# --------------------------------------------------------------------------- #
def test_linear_run(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    payload = engine.start("linear", context="the task")
    assert payload["status"] == "step"
    assert payload["step_id"] == "one"
    assert payload["visit"] == 1

    payload = _advance("did one", details="evidence: foo.py touched")
    assert payload["status"] == "step"
    assert payload["step_id"] == "two"

    payload = _advance("did two")
    assert payload["status"] == "done"
    summaries = {e["step"]: e["summary"] for e in payload["journal"]}
    assert summaries == {"one": "did one", "two": "did two"}
    details = {e["step"]: e["details"] for e in payload["journal"]}
    assert details["one"] == "evidence: foo.py touched"


def test_step_payload_carries_done_when(flow_dir):
    _write(flow_dir, "dw", DONE_WHEN)
    payload = engine.start("dw", context="t")
    assert payload["done_when"] == "the note is filed in the report"
    payload = _advance("noted")
    assert payload["step_id"] == "suite"
    # A step that declared none gets no key — silence, not an empty string.
    assert "done_when" not in payload


def test_next_requires_report(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    payload = engine.next_step()
    assert payload["status"] == "report_required"
    assert payload["step_id"] == "one"
    # still stuck on the same step until a report is filed
    assert engine.next_step()["status"] == "report_required"

    payload = engine.report("did one")
    assert payload["status"] == "reported"
    assert engine.next_step()["step_id"] == "two"


def test_report_needs_summary_and_delivery(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    with pytest.raises(CflowError, match="non-empty"):
        engine.report("   ")

    # re-filing overwrites; the completed step carries the latest account
    engine.report("first take")
    engine.report("second take")
    engine.next_step()
    completed = [
        e for e in state_mod.read_journal() if e["event"] == "step_completed"
    ]
    assert completed[0]["summary"] == "second take"
    filed = [e for e in state_mod.read_journal() if e["event"] == "step_report"]
    assert [e["summary"] for e in filed] == ["first take", "second take"]


def test_status_shows_filed_report(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    assert "report" not in engine.status()
    engine.report("one is done")
    assert engine.status()["report"]["summary"] == "one is done"


def test_start_twice_requires_force(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    with pytest.raises(CflowError, match="already active"):
        engine.start("linear")
    with pytest.raises(CflowError, match="archive"):  # guidance in the error
        engine.start("linear")
    payload = engine.start("linear", force=True)
    assert payload["step_id"] == "one"
    # the forced-out run was retired into the archive, not discarded
    archive = flow_dir / ".cflow" / "runs" / "default" / "archive"
    entries = list(archive.iterdir())
    assert len(entries) == 1
    old = json.loads((entries[0] / "state.json").read_text(encoding="utf-8"))
    assert old["status"] == "aborted"
    events = [
        json.loads(line)["event"]
        for line in (entries[0] / "journal.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert events[-2:] == ["aborted", "archived"]


def test_archive_frees_the_slot(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    started = engine.start("linear")
    payload = engine.archive()
    assert payload["status"] == "archived"
    assert payload["was"] == "running"
    assert payload["run"] == started["run"]
    assert not state_mod.has_run()

    # the slot is free: a new run starts cleanly, with a fresh journal
    fresh = engine.start("linear")
    assert fresh["step_id"] == "one"
    assert fresh["run"] != started["run"]
    events = [e["event"] for e in state_mod.read_journal()]
    assert "archived" not in events


def test_archive_without_run_errors(flow_dir):
    with pytest.raises(state_mod.StateError, match="no active cflow run"):
        engine.archive()


def test_start_auto_archives_finished_run(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    _advance("did one")
    assert _advance("did two")["status"] == "done"

    # no error, no force: the finished run is archived out of the way
    payload = engine.start("linear")
    assert payload["step_id"] == "one"
    archive = flow_dir / ".cflow" / "runs" / "default" / "archive"
    entries = list(archive.iterdir())
    assert len(entries) == 1
    old = json.loads((entries[0] / "state.json").read_text(encoding="utf-8"))
    assert old["status"] == "done"  # auto-archive does not rewrite history


def test_status_is_readonly(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    before = state_mod.load_state()
    engine.status()
    assert state_mod.load_state() == before


# --------------------------------------------------------------------------- #
# engine: gates
# --------------------------------------------------------------------------- #
def test_gate_blocks_until_cli_approves(flow_dir):
    _write(flow_dir, "gated", GATED)
    engine.start("gated")
    payload = _advance("worked")
    assert payload["status"] == "waiting_approval"
    assert payload["reason"] == "gate"
    assert "instructions" not in payload  # gated content is withheld

    # the agent hammering next() gets the same wall, and cannot report either
    payload = engine.next_step()
    assert payload["status"] == "waiting_approval"
    with pytest.raises(CflowError, match="not been delivered"):
        engine.report("pretending")

    engine.approve(by="user")
    payload = engine.next_step()
    assert payload["status"] == "step"
    assert payload["step_id"] == "ship"

    payload = _advance("shipped")
    assert payload["status"] == "done"


def test_approve_without_gate_errors(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    with pytest.raises(CflowError, match="nothing waiting"):
        engine.approve(by="user")


def test_gate_reapproves_on_every_visit(flow_dir):
    _write(flow_dir, "gloop", GATED_LOOP)
    engine.start("gloop")
    _advance("fixed round 1")
    assert engine.status()["status"] == "waiting_approval"
    engine.approve(by="user")
    payload = engine.next_step()
    assert payload["step_id"] == "review"
    payload = _advance("relayed verdict")
    assert payload["status"] == "select"
    payload = engine.select("no", "reviewer wants changes", by="agent")
    assert payload["step_id"] == "fix"
    assert payload["visit"] == 2

    # second pass: the gate closes again — one approval is not forever
    payload = _advance("fixed round 2")
    assert payload["status"] == "waiting_approval"
    engine.approve(by="user")
    payload = engine.next_step()
    assert payload["step_id"] == "review"
    assert payload["visit"] == 2


# --------------------------------------------------------------------------- #
# engine: selects
# --------------------------------------------------------------------------- #
def test_agent_select_routes_and_shared_target(flow_dir):
    _write(flow_dir, "branched", BRANCHED)
    payload = engine.start("branched")
    assert payload["status"] == "select"
    assert payload["chooser"] == "agent"

    with pytest.raises(CflowError, match="unknown option"):
        engine.select("zzz", by="agent")

    payload = engine.select("a", "path a fits", by="agent")
    assert (payload["status"], payload["step_id"]) == ("step", "a1")
    payload = _advance("did a1")
    assert payload["step_id"] == "common"
    payload = _advance("done")
    assert payload["status"] == "done"


def test_select_can_jump_straight_to_shared_step(flow_dir):
    _write(flow_dir, "branched", BRANCHED)
    engine.start("branched")
    payload = engine.select("b", "no extra work", by="agent")
    assert (payload["status"], payload["step_id"]) == ("step", "common")


def test_next_on_select_step_redirects(flow_dir):
    _write(flow_dir, "branched", BRANCHED)
    engine.start("branched")
    payload = engine.next_step()
    assert payload["status"] == "select"
    assert "select" in payload["note"]
    # reports have no place at a decision point either
    with pytest.raises(CflowError, match="decision point"):
        engine.report("choosing a")


def test_user_chooser_blocks_agent_selection(flow_dir):
    _write(flow_dir, "ub", USER_BRANCH)
    engine.start("ub")
    payload = engine.select("auto", "looks easy", by="agent")
    assert payload["status"] == "waiting_selection"
    assert payload["proposal"]["option"] == "auto"

    # agent cannot force it through by repeating
    payload = engine.select("auto", by="agent")
    assert payload["status"] == "waiting_selection"

    # the human confirms a DIFFERENT option; agent is not handed the step yet
    payload = engine.select("human", by="user")
    assert payload["status"] == "selected"

    payload = engine.next_step()
    assert (payload["status"], payload["step_id"]) == ("step", "after")
    confirmed = [
        e for e in state_mod.read_journal() if e["event"] == "select_confirmed"
    ]
    assert confirmed[0]["option"] == "human"
    assert confirmed[0]["by"] == "user"


def test_user_chooser_is_one_open_decision_from_presentation(flow_dir):
    """A user-owned select is the reader's move from the moment it is
    presented — not a `select` (agent's move) awaiting a proposal that later
    flips to `waiting_selection`. One status carries the whole decision; the
    agent's recommendation is an annotation recorded into it."""
    _write(flow_dir, "ub", USER_BRANCH)
    payload = engine.start("ub")
    assert payload["status"] == "waiting_selection"
    assert payload["prompt"] == "risky?"
    assert {o["name"] for o in payload["options"]} == {"auto", "human"}
    assert "proposal" not in payload        # no recommendation yet
    assert "select" in payload["note"]      # the driver still records one
    assert "chooser" not in payload         # never presented as an agent move

    # the agent's proposal annotates the same open state — no phase change
    again = engine.status()
    assert again["status"] == "waiting_selection"
    proposed = engine.select("auto", "looks safe", by="agent")
    assert proposed["status"] == "waiting_selection"
    assert proposed["proposal"]["option"] == "auto"
    assert proposed["prompt"] == "risky?"


# --------------------------------------------------------------------------- #
# engine: loops + guard
# --------------------------------------------------------------------------- #
def test_loop_iterates_and_select_exits(flow_dir):
    _write(flow_dir, "loop", LOOP)
    payload = engine.start("loop")
    assert payload.get("workflow_warnings")  # cycle warning surfaced at start
    _advance("round 1")
    payload = engine.select("again", "not good yet", by="agent")
    assert (payload["step_id"], payload["visit"]) == ("impl", 2)
    _advance("round 2")
    payload = engine.select("done", "good now", by="agent")
    assert payload["status"] == "done"


def test_loop_limit_pauses_and_approve_extends(flow_dir):
    _write(flow_dir, "loop", LOOP)  # max_visits: 2
    engine.start("loop")
    _advance("round 1")
    engine.select("again", by="agent")  # impl visit 2
    _advance("round 2")
    payload = engine.select("again", by="agent")  # impl visit 3 > limit
    assert payload["status"] == "waiting_approval"
    assert payload["reason"] == "loop_limit"

    payload = engine.approve(by="user")  # extends the limit
    assert "loop limit extended" in payload["note"]
    payload = engine.next_step()
    assert (payload["status"], payload["step_id"]) == ("step", "impl")
    assert payload["visit"] == 3


# --------------------------------------------------------------------------- #
# engine: verify
# --------------------------------------------------------------------------- #
def _verified_yaml() -> str:
    import yaml

    check = (
        f'"{sys.executable}" -c '
        '"import pathlib,sys; sys.exit(0 if pathlib.Path(\'ok.txt\').exists() else 1)"'
    )
    return yaml.safe_dump(
        {"steps": {"build": {"instructions": "make it pass", "verify": check}}}
    )


def test_verify_blocks_then_passes(flow_dir):
    _write(flow_dir, "verified", _verified_yaml())
    engine.start("verified")

    payload = _advance("claims it works")
    assert payload["status"] == "verify_failed"
    assert payload["exit_code"] == 1

    # the failed verify discarded the report: the fix must be re-reported
    (flow_dir / "ok.txt").write_text("done", encoding="utf-8")
    assert engine.next_step()["status"] == "report_required"
    payload = _advance("now it works")
    assert payload["status"] == "done"
    events = [e["event"] for e in state_mod.read_journal()]
    assert "verify_failed" in events
    assert "verify_passed" in events


def test_verify_runs_in_the_runs_directory_not_the_callers(flow_dir, tmp_path, monkeypatch):
    """A verify runs in the run's directory even when the caller passes no ``cwd``.

    The in-session MCP server calls ``next_step`` with no ``cwd``: the run's
    slot is found from the caller context (``state.resolve_cwd(None)``), and
    the command used to get that ``None`` verbatim. ``subprocess.run`` reads
    ``cwd=None`` as "inherit mine", so under the daemon (``/mcp``;
    ``daemon/mcp_endpoint.caller`` binds the session's directory but the
    process stands where the daemon was started) the child ran in the daemon's
    own working directory -- the user's home on the machine s1433-j measured:
    ``can't open file 'C:\\Users\\yusanghyun\\tools\\changed_tests.py'`` while
    the same command in its worktree exited 0 (claunch-0flua).

    The bound context is the session's directory; the process stands
    elsewhere, exactly as the daemon does. The verify asks for a file only the
    run's directory holds: with the defect the gate is red, with the fix green.
    """
    import os

    import yaml

    from claude_launcher import request_context

    elsewhere = tmp_path / "daemon-home"
    elsewhere.mkdir()
    # The run's own tree is the one the caller context names.
    (flow_dir / "marker.txt").write_text("in the run's tree", encoding="utf-8")
    check = (
        f'"{sys.executable}" -c '
        '"import pathlib,sys; sys.exit(0 if pathlib.Path(\'marker.txt\').exists() else 1)"'
    )
    _write(flow_dir, "located", yaml.safe_dump(
        {"steps": {"build": {"instructions": "make it pass", "verify": check}}}
    ))
    ctx = request_context.RequestContext(session="", cwd=str(flow_dir), env=os.environ)
    with request_context.bind(ctx):
        engine.start("located")
        monkeypatch.chdir(elsewhere)
        payload = _advance("the marker is in the run's directory")
    assert payload["status"] == "done", payload.get("output")


# --------------------------------------------------------------------------- #
# engine: forced state (goto)
# --------------------------------------------------------------------------- #
def test_goto_forces_position_without_delivering(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    payload = engine.goto("two", by="user", reason="one already done elsewhere")
    assert (payload["status"], payload["step_id"]) == ("state_set", "two")

    # not delivered by goto itself: the agent fetches it on its own call
    payload = engine.next_step()
    assert (payload["status"], payload["step_id"]) == ("step", "two")
    forced = [e for e in state_mod.read_journal() if e["event"] == "state_forced"]
    assert forced[0]["from"] == "one"
    assert forced[0]["to"] == "two"


def test_goto_unknown_step_rejected(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    with pytest.raises(WorkflowError, match="unknown step"):
        engine.goto("nope")


def test_goto_regates_and_counts_visits(flow_dir):
    _write(flow_dir, "gated", GATED)
    engine.start("gated")
    _advance("worked")
    engine.approve(by="user")
    engine.next_step()  # ship delivered (visit 1, gate opened)

    payload = engine.goto("ship")
    assert payload["visit"] == 2
    # per-visit semantics survive the override: the gate closes again
    assert engine.next_step()["status"] == "waiting_approval"


def test_goto_end_finishes_and_goto_reopens(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    payload = engine.goto("end")
    assert payload["status"] == "done"
    assert engine.status()["status"] == "done"

    payload = engine.goto("two")  # reopen the finished run
    assert payload["status"] == "state_set"
    assert engine.status()["status"] == "step"


# --------------------------------------------------------------------------- #
# run registry (dashboard discovery)
# --------------------------------------------------------------------------- #
def test_start_registers_run_dir_and_prunes(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    assert (str(flow_dir.resolve()), "default") in state_mod.known_runs()

    # clearing the run state prunes the registry on the next read
    engine.reset()
    assert (str(flow_dir.resolve()), "default") not in state_mod.known_runs()


# --------------------------------------------------------------------------- #
# scopes: one run per session, not per directory
# --------------------------------------------------------------------------- #
def test_scopes_isolate_runs_per_session(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear", scope="s1")
    engine.start("linear", scope="s2")  # no already-active clash across scopes

    engine.report("one done in s1", scope="s1")
    engine.next_step(scope="s1")
    assert engine.status(scope="s1")["step_id"] == "two"
    assert engine.status(scope="s2")["step_id"] == "one"  # untouched
    assert engine.status()["status"] == "idle"  # default scope untouched

    assert set(state_mod.scopes_in()) == {"s1", "s2"}
    runs = state_mod.known_runs()
    assert (str(flow_dir.resolve()), "s1") in runs
    assert (str(flow_dir.resolve()), "s2") in runs


def test_scope_resolves_from_session_env(flow_dir, monkeypatch):
    """The daemon exports CLAUNCH_SESSION; claude's MCP server inherits it,
    so the run keys itself to the session with no explicit plumbing."""
    _write(flow_dir, "linear", LINEAR)
    monkeypatch.setenv(state_mod.SESSION_ENV, "sx")
    engine.start("linear")
    assert (flow_dir / ".cflow" / "runs" / "sx" / "state.json").is_file()
    assert engine.status()["status"] == "step"  # same ambient scope

    monkeypatch.delenv(state_mod.SESSION_ENV)
    assert engine.status()["status"] == "idle"  # a different (default) scope
    assert engine.status(scope="sx")["status"] == "step"  # explicit override


@pytest.mark.parametrize(
    "scope",
    ["../evil", "..", ".", "a/b", "a\\b", "  ", "has space", "sx;rm"],
)
def test_a_scope_that_is_not_a_session_name_is_refused(flow_dir, scope):
    """The scope becomes a directory name, and the web hands one in from the
    query string — so '../..' would read and write run files anywhere.

    (An *absent* scope is not a bad one: no override means the ambient scope,
    which is what every agent-side call passes.)"""
    _write(flow_dir, "linear", LINEAR)
    with pytest.raises(state_mod.StateError):
        engine.start("linear", scope=scope)
    with pytest.raises(state_mod.StateError):
        engine.status(scope=scope)
    assert not (flow_dir.parent / ".cflow").exists()  # nothing escaped upwards


def test_a_bad_scope_in_the_registry_is_dropped_on_read(flow_dir):
    """Written by an older build, or by hand — either way it names no slot."""
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear", scope="s1")
    state_mod._write_registry(
        state_mod._read_registry() + [{"cwd": str(flow_dir), "scope": "../evil"}]
    )
    assert state_mod.known_runs() == [(str(flow_dir.resolve()), "s1")]


def test_agent_and_daemon_reach_one_slot_from_two_spellings(flow_dir):
    """The agent's MCP server passes the cwd it inherited; every daemon entry
    point passes its own resolved copy. Both have to land on the same run."""
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear", cwd=str(flow_dir), scope="s1")  # as the agent has it
    resolved = str(flow_dir.resolve())
    assert engine.status(cwd=resolved, scope="s1")["status"] == "step"
    # ...and the registry the dashboard scans holds one canonical entry
    assert state_mod.known_runs() == [(resolved, "s1")]


def test_legacy_flat_layout_migrates_to_default_scope(flow_dir):
    import shutil

    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    base = flow_dir / ".cflow"
    for name in ("state.json", "workflow.yaml", "journal.jsonl"):
        (base / "runs" / "default" / name).rename(base / name)
    shutil.rmtree(base / "runs")

    assert engine.status()["status"] == "step"  # transparently migrated
    assert (base / "runs" / "default" / "state.json").is_file()
    assert not (base / "state.json").exists()


# --------------------------------------------------------------------------- #
# engine: abort / reset
# --------------------------------------------------------------------------- #
def test_abort_and_reset(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    payload = engine.abort(by="user")
    assert payload["status"] == "aborted"
    assert engine.status()["status"] == "aborted"
    engine.reset()
    assert engine.status()["status"] == "idle"


# --------------------------------------------------------------------------- #
# two writers: start requests, the slot lock, and stale results
# --------------------------------------------------------------------------- #
def test_request_is_recorded_and_the_agent_fulfils_it(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    payload = engine.request_start("linear", "ship the thing", by="web")
    assert payload["status"] == "start_requested"
    assert payload["request"]["workflow"] == "linear"

    # nothing was started: the slot is still idle, but it says what is coming
    assert not state_mod.has_run()
    status = engine.status()
    assert status["status"] == "idle"
    assert status["pending_start"]["context"] == "ship the thing"

    # the agent performs the start itself; the request is consumed by it
    started = engine.start("linear", "ship the thing")
    assert started["step_id"] == "one"
    assert engine.status().get("pending_start") is None
    events = [e["event"] for e in state_mod.read_journal()]
    assert events[:2] == ["start_requested", "started"]
    assert "request_fulfilled" in events


def test_request_refused_while_a_run_is_active(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    with pytest.raises(CflowError, match="already active"):
        engine.request_start("linear")


def test_request_rejects_an_unknown_workflow(flow_dir):
    """Resolved in front of the human who asked, not inside the agent later."""
    with pytest.raises(WorkflowError, match="no workflow named"):
        engine.request_start("nope")
    assert engine.status().get("pending_start") is None


def test_request_keeps_the_slot_visible_and_can_be_withdrawn(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.request_start("linear", by="web")
    # the dashboard finds a slot that holds no run at all
    assert state_mod.scopes_in() == ["default"]
    assert (str(flow_dir.resolve()), "default") in state_mod.known_runs()

    engine.cancel_request(by="user")
    assert engine.status().get("pending_start") is None
    assert state_mod.scopes_in() == []
    with pytest.raises(CflowError, match="no pending start request"):
        engine.cancel_request()


def test_starting_something_else_supersedes_the_request(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    _write(flow_dir, "gated", GATED)
    engine.request_start("gated", by="web")
    engine.start("linear")
    events = [e["event"] for e in state_mod.read_journal()]
    assert "request_superseded" in events
    # consumed either way: it cannot be "fulfilled" a second time
    assert engine.status().get("pending_start") is None


# --------------------------------------------------------------------------- #
# recurrence: service loops that end each round and request the next
# --------------------------------------------------------------------------- #
def test_recur_is_parsed_and_defaults_off():
    assert model.parse(RECUR).recur is True
    assert model.parse(LINEAR).recur is False
    with pytest.raises(WorkflowError, match="'recur' must be true or false"):
        model.parse("recur: always\nsteps:\n  a:\n    instructions: x\n")


def test_recur_still_requires_a_reachable_end():
    bad = """
recur: true
steps:
  a:
    instructions: x
    next: b
  b:
    instructions: y
    next: a
"""
    with pytest.raises(WorkflowError, match="no termination is reachable"):
        model.parse(bad)


def test_a_finished_run_says_a_new_task_needs_a_new_run(flow_dir):
    """Every tool call on a done run funnels through the done payload, so the
    rule arrives with the tool answer itself — an agent handed a fresh task
    after 'done' is told to close out and confirm a new start with the user,
    even when the skill has fallen out of a long context."""
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    _advance("one done")
    payload = _advance("two done")
    assert payload["status"] == "done"
    assert "NEW run" in payload["note"]
    assert "closed" in payload["note"]
    # status after the fact re-serves the same guidance
    assert "NEW run" in engine.status()["note"]


def test_a_requested_start_is_not_bounced_back_at_its_author(flow_dir):
    """With a human's pending_start on the slot, 'confirm with the user'
    would send the request back at the person who filed it — the note points
    at the request instead."""
    _write(flow_dir, "linear", LINEAR)
    engine.start("linear")
    _advance("one done")
    _advance("two done")
    engine.request_start("linear", "next task", by="web")
    note = engine.status()["note"]
    assert "start was requested" in note
    assert "NEW run" not in note


def test_the_skill_states_that_a_new_task_is_a_new_run():
    """The refusal itself is the agent's to make (only it sees the chat), so
    the skill must spell out both halves: refuse to fold a new task into a
    standing run, and route the cleanup through the user."""
    from claude_launcher.cflow import install as cflow_install

    text = " ".join(cflow_install.SKILL_MD.split())
    assert "A new task is a new run" in text
    assert "Refuse explicitly" in text
    assert "claunch cflow archive" in text
    assert "call `start` once the user confirms" in text
    assert "never force on your own initiative" in text


def test_recur_round_finishes_and_requests_the_next(flow_dir):
    _write(flow_dir, "heartbeat", RECUR)
    payload = engine.start("heartbeat", "serve the queue")
    assert "round" not in payload  # round 1 reads like any other run
    _advance("a done")
    payload = _advance("b done")

    # the round really ended, and the loop is a pending start, not a cycle
    assert payload["status"] == "done"
    pending = payload["pending_start"]
    assert pending["by"] == "recur"
    assert pending["round"] == 2
    assert pending["context"] == "serve the queue"
    assert "recurs" in payload["note"]
    events = [e["event"] for e in state_mod.read_journal()]
    assert "recur_requested" in events

    # the agent fulfils it exactly like a human's request; the finished round
    # is auto-archived and the new run knows which pass it is
    payload = engine.start(pending["workflow"], pending["context"])
    assert (payload["step_id"], payload["round"]) == ("a", 2)
    assert engine.status()["round"] == 2
    events = [e["event"] for e in state_mod.read_journal()]
    assert "request_fulfilled" in events

    # every finished round files the next one: round 3 follows round 2
    _advance("a again")
    payload = _advance("b again")
    assert payload["pending_start"]["round"] == 3


def test_recur_abort_does_not_request_another_round(flow_dir):
    _write(flow_dir, "heartbeat", RECUR)
    engine.start("heartbeat")
    payload = engine.abort(by="user")
    assert payload["status"] == "aborted"
    assert "pending_start" not in payload
    assert engine.status().get("pending_start") is None


def test_recur_loop_is_stopped_by_withdrawing_the_request(flow_dir):
    _write(flow_dir, "heartbeat", RECUR)
    engine.start("heartbeat")
    _advance("a done")
    _advance("b done")
    engine.cancel_request(by="user")
    assert engine.status().get("pending_start") is None  # the loop is over


def test_recur_never_overwrites_a_pending_request(flow_dir):
    """A person's declared intent outranks the loop's own next round."""
    _write(flow_dir, "heartbeat", RECUR)
    engine.start("heartbeat")
    _advance("a done")
    theirs = {"id": "req-human", "workflow": "linear", "by": "web",
              "at": state_mod.utcnow()}
    state_mod.write_request(theirs)  # filed while the round was finishing
    payload = _advance("b done")
    assert payload["pending_start"]["id"] == "req-human"


def test_slot_lock_is_exclusive_and_reclaims_a_dead_holder(flow_dir):
    import os
    import time

    with state_mod.run_lock():
        with pytest.raises(state_mod.LockBusy):
            with state_mod.run_lock(timeout=0.05):
                pass
    # released on the way out
    with state_mod.run_lock(timeout=0.05):
        pass

    # a lock left behind by a killed process is not a permanent deadlock
    lock = state_mod.scope_dir() / state_mod.LOCK_FILE
    lock.write_text("999999 crashed", encoding="utf-8")
    old = time.time() - state_mod.LOCK_STALE_AFTER - 60
    os.utime(lock, (old, old))
    with state_mod.run_lock(timeout=0.05):
        pass


def test_concurrent_starts_cannot_interleave(flow_dir):
    """Two processes starting at once must not pair one workflow's snapshot
    with another's cursor — the failure the slot lock exists to prevent."""
    import threading

    _write(flow_dir, "linear", LINEAR)
    _write(flow_dir, "gated", GATED)
    results = []

    def go(name):
        try:
            results.append(engine.start(name)["workflow"])
        except (CflowError, state_mod.StateError) as exc:
            results.append(type(exc).__name__)

    threads = [
        threading.Thread(target=go, args=(name,))
        for name in ("linear", "gated", "linear", "gated")
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    started = [r for r in results if r in ("linear", "gated")]
    assert len(started) == 1  # the rest were refused, not silently applied
    # cursor and snapshot describe the SAME workflow (the interleaving bug
    # pairs one workflow's first step with the other's graph)
    expected_first = {"linear": "one", "gated": "work"}[started[0]]
    assert engine.status()["step_id"] == expected_first
    assert state_mod.load_snapshot().start == expected_first


def test_verify_result_is_discarded_when_the_run_moved(flow_dir, monkeypatch):
    """A verify command runs unlocked (it can take an hour), so its result is
    only committed if the run is still where it was."""
    _write(flow_dir, "verified", _verified_yaml())
    _write(flow_dir, "linear", LINEAR)
    engine.start("verified")
    engine.report("built it")

    def moving_verify(step, cwd, *, scope):
        # a human archives the run and starts another while the build runs
        engine.archive(by="user")
        engine.start("linear")
        return None  # ... and the command would have passed

    monkeypatch.setattr(engine, "_run_verify", moving_verify)
    payload = engine.next_step()
    assert payload["workflow"] == "linear"      # the run that is actually here
    assert payload["step_id"] == "one"          # untouched by the stale pass
    assert "discarded" in payload["note"]
    assert "verify_discarded" in [e["event"] for e in state_mod.read_journal()]


# --------------------------------------------------------------------------- #
# MCP dispatch
# --------------------------------------------------------------------------- #
def _rpc(method, params=None, msg_id=1):
    return mcp._handle({"jsonrpc": "2.0", "id": msg_id, "method": method,
                        "params": params or {}})


def test_mcp_initialize_and_tools():
    resp = _rpc("initialize", {"protocolVersion": "2024-11-05"})
    assert resp["result"]["serverInfo"]["name"] == "cflow"
    assert resp["result"]["instructions"] == mcp.AGENT_AUTHORITY
    resp = _rpc("tools/list")
    for tool in resp["result"]["tools"]:
        assert tool["description"].startswith(mcp.AGENT_AUTHORITY + "\n\n")
    names = {t["name"] for t in resp["result"]["tools"]}
    assert names == {
        # this session's own run
        "start", "report", "next", "select", "status",
        # the pull behind a reminder that names the step by id instead of
        # restating it
        "recall",
        # asking a person for a position the graph declares no route to
        "request_goto",
        # a leader asking the same for a DESCENDANT's run — a request, not a
        # move: the daemon's goto gate holds it for a person (or its
        # deadline), and the daemon checks the subtree authority
        "request_child_goto",
        # decisions other sessions' runs are waiting on it for
        "asks", "answer",
        # the run's own writable state -- only the paths its workflow
        # declares 'by: [agent]'; a person's paths refuse this tool
        "set_state",
        # the children's landing requests a 'landing_queue:' run keeps
        "landing_queue",
    }
    select_tool = next(t for t in resp["result"]["tools"]
                       if t["name"] == "select")
    description = select_tool["description"]
    assert "agent's legitimate, intended execution path" in description
    assert "'claunch cflow select' is the human-facing CLI" in description
    # still no approve, by design: `answer` decides somebody ELSE's run, and
    # a tool that could unblock this one would put the gate back in the hands
    # of the agent it is a gate on. `request_child_goto` is no way around it
    # either: it only ever FILES, the person (or the deadline) settles, and a
    # run this session does not command is refused by the daemon.
    assert "approve" not in names


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("chooser", ["agent", "user"])
def test_mcp_select_preserves_chooser_authority(flow_dir, merged, chooser):
    from claude_launcher import mcp_server

    server = mcp_server.SERVER if merged else mcp.SERVER
    _write(flow_dir, "branch", USER_BRANCH.replace("chooser: user", f"chooser: {chooser}"))
    engine.start("branch")
    response = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "select", "arguments": {
            "option": "auto", "reason": "the workflow permits this option",
        }},
    })["result"]
    assert response["isError"] is False
    payload = json.loads(response["content"][0]["text"])
    if chooser == "user":
        assert payload["status"] == "waiting_selection"
        assert engine.status()["step_id"] == "triage"
    else:
        assert engine.status()["step_id"] == "after"


def test_mcp_tool_call_flow(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    resp = _rpc("tools/call", {"name": "start", "arguments": {"workflow": "linear"}})
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["step_id"] == "one"

    # next without a report is refused; report, then next advances
    resp = _rpc("tools/call", {"name": "next", "arguments": {}})
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["status"] == "report_required"

    resp = _rpc("tools/call", {"name": "report",
                               "arguments": {"summary": "ok", "details": "d"}})
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["status"] == "reported"

    resp = _rpc("tools/call", {"name": "next", "arguments": {}})
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["step_id"] == "two"


def test_mcp_refuses_to_write_into_a_replaced_run(flow_dir):
    """The agent's report must never land in a run it has not read."""
    _write(flow_dir, "linear", LINEAR)
    resp = _rpc("tools/call", {"name": "start", "arguments": {"workflow": "linear"}})
    first = json.loads(resp["result"]["content"][0]["text"])["run"]

    # someone else (the dashboard, another human) replaces the run
    engine.archive(by="web")
    engine.start("linear")

    resp = _rpc("tools/call", {"name": "report", "arguments": {"summary": "done"}})
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert first in text and "not the run here any more" in text
    assert engine.status().get("report") is None  # nothing was applied

    # re-reading the position re-arms the fence, and work resumes
    resp = _rpc("tools/call", {"name": "status", "arguments": {}})
    assert json.loads(resp["result"]["content"][0]["text"])["step_id"] == "one"
    resp = _rpc("tools/call", {"name": "report", "arguments": {"summary": "done"}})
    assert resp["result"]["isError"] is False


def test_mcp_status_surfaces_a_pending_start(flow_dir):
    _write(flow_dir, "linear", LINEAR)
    engine.request_start("linear", "from the dashboard", by="web")
    resp = _rpc("tools/call", {"name": "status", "arguments": {}})
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["pending_start"]["workflow"] == "linear"
    assert "call 'start'" in payload["note"]


def test_mcp_errors_are_soft(flow_dir):
    resp = _rpc("tools/call", {"name": "next", "arguments": {}})
    assert resp["result"]["isError"] is True
    assert "no active cflow run" in resp["result"]["content"][0]["text"]
    resp = _rpc("nonsense")
    assert resp["error"]["code"] == -32601


# --------------------------------------------------------------------------- #
# responders: reading the candidate pool out of the mesh
# --------------------------------------------------------------------------- #
def _member(handle, session, role, parent=None, local=True, orphan_of=None):
    return {
        "handle": handle, "session": session, "role": role,
        "parent": parent, "local": local, "reachability": "idle",
        **({"orphan_of": orphan_of} if orphan_of else {}),
    }


def _roster(monkeypatch, *meshes, fail=None, patched=None, patch_fail=None):
    """Answer `GET /api/mesh` with these mesh_info documents.

    ``patched`` collects any PATCH — the wiring a candidate's ``connect: true``
    does — so a test can assert on the edges a match made as well as on the
    ones it did not.

    A new roster also drops any reading the responder lookup kept: a test
    that swaps the roster mid-way asks the same session against a different
    mesh, and the 2 s TTL would answer the second question with the first
    roster (claunch-9ou8p).
    """
    responders.forget_roster_cache()

    class FakeClient:
        def get(self, path, **kw):
            if fail:
                raise daemon_client.DaemonClientError(fail)
            if path == "/api/mesh" or path.startswith("/api/mesh?view=picker"):
                # ``responders.pool`` reads the shaped picker view since
                # claunch-9ou8p; these documents are already the shape it
                # needs, so both paths answer with them. The URL itself is
                # pinned in tests/test_cflow_responder_cache.py.
                return {"meshes": list(meshes)}
            # Nobody is running here, which is the honest answer and the one
            # a best-effort nudge has to survive. The nudge asks for the run's
            # own session by name, and the daemon says it holds none with a
            # 400 (claunch-pxir7.3); the occupancy check (checkout.inspect)
            # still reads the roster, which is empty.
            if path.startswith("/api/sessions/"):
                raise daemon_client.DaemonClientError(
                    f"GET {path}: no session", status=400)
            assert path == checkout.ROSTER_PATH, path
            return {"sessions": []}

        def post(self, path, body, **kw):
            return {}

        def patch(self, path, body=None, **kw):
            if patched is not None:
                patched.append((path, body))
            if patch_fail:
                raise daemon_client.DaemonClientError(patch_fail)
            return {"enabled": True}

    _stub_connect(monkeypatch, daemon_client, FakeClient)


def _links(*pairs):
    return [{"a": a, "b": b, "enabled": on} for (a, b, on) in pairs]


#: lead1 spawned rev1, which spawned dev1; dev1 also spawned a helper of its
#: own, and is wired to everybody. The awkward shape on purpose: a reviewer
#: that is NOT an ancestor, and a member that dev1 made itself.
TEAM = {
    "name": "team",
    "members": [
        _member("dev1", "dev1", "worker", parent="rev1"),
        _member("rev1", "rev1", "reviewer", parent="lead1"),
        _member("lead1", "lead1", "leader"),
        _member("sib1", "sib1", "reviewer", parent="rev1"),
        _member("kid1", "kid1", "leader", parent="dev1"),
    ],
    "member_links": _links(
        ("dev1", "rev1", True),
        ("dev1", "lead1", True),
        ("dev1", "sib1", True),
        ("dev1", "kid1", True),
    ),
}


def _candidate(role, scope=model.SCOPE_ANY):
    return model.Candidate(role=role, scope=scope)


def test_the_pool_is_the_member_graph_minus_what_this_run_made(monkeypatch):
    _roster(monkeypatch, TEAM)
    found = responders.pool(session="dev1")
    assert found.problem == ""
    assert found.mesh == "team" and found.me == "dev1"
    assert found.ancestors == ["rev1", "lead1"]
    assert found.descendants == {"kid1"}

    # a sibling reviewer answers — it is not an ancestor, and does not have to
    # be: dev1 could not have spawned it, and cannot wire itself to it either
    hit, reason = found.match(_candidate("reviewer"))
    assert reason is None and sorted(r.handle for r in hit) == ["rev1", "sib1"]

    # ...but its own child does not, however the roles line up
    hit, reason = found.match(_candidate("leader"))
    assert [r.handle for r in hit] == ["lead1"]
    assert "kid1" not in [r.handle for r in hit]


def test_a_descendant_is_never_a_candidate(monkeypatch):
    """The one exclusion the whole feature rests on: what a run could make."""
    made_it_all = {
        "name": "team",
        "members": [
            _member("dev1", "dev1", "worker"),
            _member("kid1", "kid1", "leader", parent="dev1"),
            _member("grandkid", "gk", "leader", parent="kid1"),
        ],
        "member_links": _links(("dev1", "kid1", True), ("dev1", "grandkid", True)),
    }
    _roster(monkeypatch, made_it_all)
    found = responders.pool(session="dev1")
    assert found.descendants == {"kid1", "grandkid"}
    hit, reason = found.match(_candidate("leader"))
    assert hit == []
    assert "no member of mesh 'team' holds that role" in reason
    assert "spawned itself are never candidates" in reason


def test_scope_ancestor_narrows_to_the_chain_of_command(monkeypatch):
    _roster(monkeypatch, TEAM)
    found = responders.pool(session="dev1")
    hit, reason = found.match(_candidate("reviewer", model.SCOPE_ANCESTOR))
    assert reason is None and [r.handle for r in hit] == ["rev1"]  # not sib1

    _, reason = found.match(_candidate("worker", model.SCOPE_ANCESTOR))
    assert "no session above dev1" in reason
    assert "rev1 (reviewer), lead1 (leader)" in reason


#: The shape mesh-0826 had when claunch-zgidu was filed. Three roots the
#: operator started (the leader and two workers); the leader spawned a worker
#: and a reviewer; one root worker spawned a reviewer for its own work; the
#: other root worker (me) spawned one too. Everybody is wired to everybody, so
#: reach decides nothing here and the relation alone has to.
FAMILY = {
    "name": "fam",
    "members": [
        _member("lead", "lead", "leader"),
        _member("me", "me", "worker"),
        _member("w749", "w749", "worker"),
        _member("w752", "w752", "worker", parent="lead"),
        _member("rev764", "rev764", "reviewer", parent="lead"),
        _member("rev763", "rev763", "reviewer", parent="w749"),
        _member("kid", "kid", "worker", parent="me"),
        _member("myrev", "myrev", "reviewer", parent="me"),
        _member("grandrev", "grandrev", "reviewer", parent="kid"),
    ],
    "member_links": _links(
        *[
            (a, b, True)
            for i, a in enumerate(
                ["lead", "me", "w749", "w752", "rev764", "rev763", "kid",
                 "myrev", "grandrev"]
            )
            for b in ["lead", "me", "w749", "w752", "rev764", "rev763", "kid",
                      "myrev", "grandrev"][i + 1:]
        ]
    ),
}


def test_every_member_stands_in_one_relation(monkeypatch):
    """Roots share the operator, so they are siblings; a sibling's child, a
    parent's sibling and a cousin are all collateral."""
    _roster(monkeypatch, FAMILY)
    mine = responders.pool(session="me")
    assert mine.siblings == {"lead", "w749"}
    assert mine.descendants == {"kid", "myrev", "grandrev"}
    assert mine.generation == {"kid": 1, "myrev": 1, "grandrev": 2}
    assert {h: mine.relation(h) for h in mine.members} == {
        "lead": "sibling",
        "w749": "sibling",
        "w752": "collateral",
        "rev764": "collateral",
        "rev763": "collateral",
        "kid": "descendant",
        "myrev": "descendant",
        "grandrev": "descendant",
    }
    theirs = responders.pool(session="w752")
    assert theirs.ancestors == ["lead"]
    assert theirs.siblings == {"rev764"}
    assert theirs.relation("me") == "collateral"  # a parent's sibling
    assert theirs.relation("rev763") == "collateral"  # a cousin


def test_a_sibling_scope_never_reaches_another_workers_reviewer(monkeypatch):
    """The misroute that filed claunch-zgidu: w752's review went to rev763,
    which w749 had spawned for its own work."""
    _roster(monkeypatch, FAMILY)
    hit, reason = responders.pool(session="w752").match(
        _candidate("reviewer", model.SCOPE_SIBLING)
    )
    assert reason is None and [r.handle for r in hit] == ["rev764"]

    # a root with no reviewer among the roots finds none, and is told where
    # the role does exist and why that does not count
    _, reason = responders.pool(session="me").match(
        _candidate("reviewer", model.SCOPE_SIBLING)
    )
    assert "no sibling of me in mesh 'fam' holds that role" in reason
    assert "found lead (leader), w749 (worker)" in reason
    assert "rev763 (collateral)" in reason and "rev764 (collateral)" in reason
    assert "myrev (descendant)" in reason


def test_a_descendant_answers_only_where_the_scope_says_so(monkeypatch):
    _roster(monkeypatch, FAMILY)
    found = responders.pool(session="me")
    # nearest generation first
    hit, reason = found.match(_candidate("reviewer", model.SCOPE_DESCENDANT))
    assert reason is None
    assert [r.handle for r in hit] == ["myrev", "grandrev"]
    # every other scope still excludes them
    for scope in (model.SCOPE_ANY, model.SCOPE_SIBLING, model.SCOPE_ANCESTOR):
        hit, _ = found.match(_candidate("reviewer", scope))
        assert not {r.handle for r in hit} & found.descendants, scope

    # and a run that spawned nothing is told so
    _, reason = responders.pool(session="w749").match(
        _candidate("worker", model.SCOPE_DESCENDANT)
    )
    assert "no session w749 spawned in mesh 'fam' holds that role" in reason
    assert "found rev763 (reviewer)" in reason


def test_the_leader_is_an_ancestor_or_a_sibling(monkeypatch):
    """leader: [ancestor, sibling] — a root worker finds the mesh's leader
    among the roots; a worker the leader spawned finds it above."""
    _roster(monkeypatch, FAMILY)
    root = responders.pool(session="me")
    hit, reason = root.match(_candidate("leader", model.SCOPE_ANCESTOR))
    assert hit == [] and "no session above me" in reason
    hit, _ = root.match(_candidate("leader", model.SCOPE_SIBLING))
    assert [r.handle for r in hit] == ["lead"]

    spawned = responders.pool(session="w752")
    hit, _ = spawned.match(_candidate("leader", model.SCOPE_ANCESTOR))
    assert [r.handle for r in hit] == ["lead"]
    hit, _ = spawned.match(_candidate("leader", model.SCOPE_SIBLING))
    assert hit == []  # its sibling is a reviewer, and the leader is above it


def test_a_root_scope_reaches_the_leader_a_parented_run_cannot(monkeypatch):
    """claunch-jdre5: the mesh's leader can be collateral to the asking run.

    ``rev763`` sits under ``w749``, a worker, so the leader the operator
    started is neither above it nor beside it. Both leader groups missed, the
    landing question fell to a person with a leader in the mesh, and the ask
    it fell to has no clock. ``root`` is the group that names the leader
    there.
    """
    _roster(monkeypatch, FAMILY)
    mine = responders.pool(session="rev763")
    assert mine.ancestors == ["w749"] and mine.siblings == set()
    assert mine.roots == {"lead", "me", "w749"}
    assert mine.relation("lead") == "collateral"

    assert mine.match(_candidate("leader", model.SCOPE_ANCESTOR))[0] == []
    assert mine.match(_candidate("leader", model.SCOPE_SIBLING))[0] == []
    hit, reason = mine.match(_candidate("leader", model.SCOPE_ROOT))
    assert reason is None and [r.handle for r in hit] == ["lead"]


def test_a_root_scope_that_finds_no_leader_says_which_roots_it_saw(monkeypatch):
    """The miss names the roots, so a person reads what was actually tried."""
    _roster(monkeypatch, FAMILY)
    _, reason = responders.pool(session="lead").match(
        _candidate("leader", model.SCOPE_ROOT)
    )
    assert "no root session in mesh 'fam' holds that role" in reason
    assert "found me (worker), w749 (worker)" in reason


def test_a_root_scope_leaves_every_other_scope_alone(monkeypatch):
    """Roots stay siblings of a root and collateral to everybody else.

    The new group names the sessions with no parent in the mesh and nothing
    else. That set can include an ancestor (a parent that is itself a root),
    which is the same session ``ancestor`` already reaches; it can never
    include a descendant, which is the one thing a run may have made itself.
    """
    _roster(monkeypatch, FAMILY)
    root = responders.pool(session="me")
    assert root.in_scope(model.SCOPE_ROOT) == ["lead", "w749"]
    assert set(root.in_scope(model.SCOPE_ROOT)) == root.siblings
    assert root.relation("lead") == "sibling"  # unchanged for a root

    for handle in ("lead", "me", "w749", "w752", "rev764", "rev763", "kid",
                   "myrev", "grandrev"):
        found = responders.pool(session=handle)
        named = set(found.in_scope(model.SCOPE_ROOT))
        assert named == found.roots - found.descendants, handle
        assert not named & found.descendants, handle
        assert named <= set(found.in_scope(model.SCOPE_ANY)), handle


def test_an_orphan_is_not_a_root_or_a_sibling(monkeypatch):
    """claunch-u3hmg: a null parent used to mean two different things.

    The roster's default state drops failed and archived members, so a
    reviewer whose spawning lead has exited arrives with ``parent: null`` —
    identical to a session the operator started. ``sibling`` and ``root`` both
    treat a null parent as "the operator's own", so an orphan reviewer was
    handed another run's question. Measured on mesh ``claunch``: 4 of 279
    current members were that shape, and two of them were handed s7358's
    review question.
    """
    orphaned = {
        "name": "fam",
        "members": [
            _member("lead", "lead", "leader"),
            _member("me", "me", "worker"),
            # both spawned by leads that have since left the roster
            _member("rev-a", "rev-a", "reviewer", orphan_of="gone-a"),
            _member("rev-b", "rev-b", "reviewer", orphan_of="gone-b"),
            # ...and two the same departed lead spawned: still siblings
            _member("rev-c", "rev-c", "reviewer", orphan_of="gone-a"),
            _member("mine", "mine", "reviewer", parent="me"),
        ],
        "member_links": _links(
            ("me", "lead", True), ("me", "rev-a", True), ("me", "rev-b", True),
            ("me", "rev-c", True), ("me", "mine", True),
        ),
    }
    _roster(monkeypatch, orphaned)
    mine = responders.pool(session="me")
    assert mine.orphans == {"rev-a", "rev-b", "rev-c"}
    # the operator's roots and the orphans are no longer the same set
    assert mine.siblings == {"lead"}
    assert mine.roots == {"lead"}
    # an orphan is collateral to a root, so no sibling/root group names one.
    # (``mine`` is this run's own child — a descendant — so the sibling and
    # root groups here hold nobody who is a reviewer.)
    assert {mine.relation(h) for h in ("rev-a", "rev-b", "rev-c")} == {"collateral"}
    for scope in (model.SCOPE_SIBLING, model.SCOPE_ROOT):
        hit, _ = mine.match(_candidate("reviewer", scope))
        assert hit == [], scope
    # ...and a group that names collateral DOES reach them — the exclusion is
    # about the relation, not about the session being invisible
    hit, _ = mine.match(_candidate("reviewer", model.SCOPE_ANY))
    assert {r.handle for r in hit} == {"rev-a", "rev-b", "rev-c"}


def test_two_orphans_of_the_same_lost_parent_stay_siblings(monkeypatch):
    """The one relation an orphan keeps: the spawn edge that really existed.

    ``rev-a`` and ``rev-c`` were spawned by the same session, which has left
    the roster. The edge was made, and the parent's departure does not make it
    somebody else's — so a question between them still routes. ``rev-b``, from
    a different lost parent, does not join them.
    """
    orphaned = {
        "name": "fam",
        "members": [
            _member("rev-a", "rev-a", "reviewer", orphan_of="gone-a"),
            _member("rev-b", "rev-b", "reviewer", orphan_of="gone-b"),
            _member("rev-c", "rev-c", "reviewer", orphan_of="gone-a"),
        ],
        "member_links": _links(
            ("rev-a", "rev-b", True), ("rev-a", "rev-c", True),
        ),
    }
    _roster(monkeypatch, orphaned)
    found = responders.pool(session="rev-a")
    assert found.siblings == {"rev-c"}
    assert "rev-b" not in found.siblings
    assert found.roots == set()  # nobody here is a session the operator started


def test_the_orphan_flag_survives_a_roster_without_it(monkeypatch):
    """A roster from a daemon that predates the field reads as before: no
    orphans, and every null parent is an operator root. The change is additive
    on the wire, so an old daemon keeps working.
    """
    _roster(monkeypatch, FAMILY)
    found = responders.pool(session="me")
    assert found.orphans == set()
    assert found.siblings == {"lead", "w749"}
    assert found.roots == {"lead", "w749"}


def test_the_new_scopes_parse():
    for scope in ("sibling", "root", "descendant"):
        cand = model._parse_candidate({"role": "reviewer", "scope": scope}, "x")
        assert cand.scope == scope
        assert cand.describe() == f"reviewer ({scope})"
    with pytest.raises(model.WorkflowError) as err:
        model._parse_candidate({"role": "reviewer", "scope": "cousin"}, "x")
    assert "sibling = the sessions sharing its parent" in str(err.value)
    assert "root = the sessions with no parent in the mesh" in str(err.value)


#: improv-worker's peer-review order, on a flow small enough to read: the
#: question opens on `ship`, so `impl` is where a worker reads who it would
#: reach and spawns a reviewer of its own when nobody is there.
ASK_HIERARCHY = """
steps:
  impl:
    instructions: implement
    next: ship
  ship:
    ask:
      prompt: ship it?
      from:
        - {role: reviewer, scope: descendant}
        - {role: reviewer, scope: sibling, connect: true}
        - {role: reviewer, scope: ancestor}
        - {role: leader, scope: ancestor}
        - {role: leader, scope: sibling}
      otherwise: self
    instructions: ship it
"""


def test_who_answers_reads_a_step_before_its_question_opens(
    flow_dir, monkeypatch, capsys
):
    """No reviewer but another worker's: the reviewer groups reach nobody
    (exit 1), and the leader fallback is not allowed to say otherwise."""
    _driving_session(monkeypatch)
    _mesh(
        monkeypatch,
        ("leader", "boss"),
        ("worker", "w9"),
        ("reviewer", "r9", "worker-w9"),
    )
    _write(flow_dir, "askflow", ASK_HIERARCHY)
    engine.start("askflow")

    only_reviewers = engine.who_answers("ship", role="reviewer")
    assert only_reviewers["resolves"] is False
    assert [g["candidate"] for g in only_reviewers["groups"]] == [
        "reviewer (descendant)", "reviewer (sibling, connect)", "reviewer (ancestor)",
    ]
    assert all(g["asks"] == [] for g in only_reviewers["groups"])
    assert "reviewer-r9 (collateral)" in only_reviewers["groups"][1]["reason"]

    everyone = engine.who_answers("ship")
    assert everyone["resolves"] is True
    leader = everyone["groups"][-1]
    assert leader["asks"] == ["leader-boss"]
    assert leader["relations"] == {"leader-boss": "sibling"}  # both are roots

    assert cli.main(["cflow", "responders", "ship", "--role", "reviewer"]) == 1
    assert "reviewer (sibling, connect): nobody" in capsys.readouterr().out
    assert cli.main(["cflow", "responders", "ship"]) == 0
    assert cli.main(["cflow", "responders", "impl"]) == 2  # delegates nothing


def test_a_reviewer_the_run_spawned_is_asked_first(flow_dir, monkeypatch):
    """The worker spawned its own reviewer: it resolves, and the opened
    question goes to it — not to the collateral reviewer, not to the leader."""
    _driving_session(monkeypatch)
    _mesh(
        monkeypatch,
        ("leader", "boss"),
        ("worker", "w9"),
        ("reviewer", "r9", "worker-w9"),
        ("reviewer", "mine", "dev1"),
    )
    _write(flow_dir, "askflow", ASK_HIERARCHY)
    engine.start("askflow")
    found = engine.who_answers("ship", role="reviewer")
    assert found["resolves"] is True
    assert found["groups"][0]["asks"] == ["reviewer-mine"]
    assert found["groups"][0]["relations"] == {"reviewer-mine": "descendant"}

    _advance("implemented")
    ask = engine.status()["ask"]
    assert [e["handle"] for e in ask["asked"]] == ["reviewer-mine"]
    assert ask["group"] == 0


def test_an_unwired_member_is_named_with_the_command_that_fixes_it(monkeypatch):
    """A spawned member is wired to its parent alone — that is the default."""
    _roster(
        monkeypatch,
        {
            **TEAM,
            "member_links": _links(
                ("dev1", "rev1", True),
                ("dev1", "lead1", False),
                ("dev1", "sib1", False),
                ("dev1", "kid1", True),
            ),
        },
    )
    found = responders.pool(session="dev1")
    assert found.reachable == {"rev1", "kid1"}
    hit, reason = found.match(_candidate("leader"))
    assert hit == []
    assert "lead1 holds it but dev1 is not wired to them" in reason
    assert "claunch mesh connect dev1 lead1" in reason
    # the reviewer above is still reachable, so that group still resolves
    hit, _ = found.match(_candidate("reviewer"))
    assert [r.handle for r in hit] == ["rev1"]


def test_the_pool_needs_an_unambiguous_mesh(monkeypatch):
    other = {"name": "other", "members": [_member("dev1", "dev1", "worker")]}
    _roster(monkeypatch, TEAM, other)
    found = responders.pool(session="dev1")
    assert "several meshes (other, team)" in found.problem
    # a setting, not a fact: it names the meshes and how to choose one
    assert found.ambiguous == ("other", "team") and not found.unreadable
    assert "claunch cflow2 mesh" in found.problem
    # naming one settles it
    picked = responders.pool(session="dev1", mesh="team")
    assert picked.problem == "" and picked.ancestors == ["rev1", "lead1"]
    assert picked.ambiguous == ()


def test_a_parent_channel_is_not_a_second_mesh_to_choose(monkeypatch):
    """A spawned child sits in its team mesh and in the two-member channel to
    its spawner; the channel is set aside, so the team mesh is the one asked."""
    channel = {
        "name": "parent-abc",
        "parent_channel": ["lead1", "dev1"],
        "members": [
            _member("lead1", "lead1", "free-role"),
            _member("dev1", "dev1", "free-role"),
        ],
    }
    _roster(monkeypatch, TEAM, channel)
    found = responders.pool(session="dev1")
    assert found.problem == "" and found.mesh == "team"
    assert found.ancestors == ["rev1", "lead1"]
    # a channel alone is still a mesh the session is in
    _roster(monkeypatch, channel)
    assert responders.pool(session="dev1").mesh == "parent-abc"
    # two real meshes stay ambiguous with or without the channel
    other = {"name": "other", "members": [_member("dev1", "dev1", "worker")]}
    _roster(monkeypatch, TEAM, other, channel)
    assert "several meshes (other, team)" in responders.pool(session="dev1").problem


def test_the_pool_will_not_mistake_a_remote_namesake_for_us(monkeypatch):
    """Session names are unique per machine, so a roster match is not identity."""
    mirrored = {
        "name": "team",
        "members": [
            _member("their-dev", "dev1", "worker", parent="lead1", local=False),
            _member("lead1", "lead1", "leader"),
        ],
    }
    _roster(monkeypatch, mirrored)
    assert "not a member of any mesh" in responders.pool(session="dev1").problem


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"session": ""}, "no mesh identity"),
        ({"session": "dev1", "mesh": "nope"}, "not a member of mesh 'nope'"),
    ],
)
def test_the_pool_reports_rather_than_raises(monkeypatch, kwargs, expected):
    _roster(monkeypatch, TEAM)
    assert expected in responders.pool(**kwargs).problem


def test_a_dead_daemon_is_a_reason_not_a_crash(monkeypatch):
    _stub_connect(monkeypatch, daemon_client, lambda: None)
    assert "daemon is not running" in responders.pool(session="dev1").problem
    _roster(monkeypatch, TEAM, fail="connection refused")
    assert "could not be read" in responders.pool(session="dev1").problem


def test_a_cycle_in_the_lineage_terminates(monkeypatch):
    looped = {
        "name": "team",
        "members": [
            _member("dev1", "dev1", "worker", parent="rev1"),
            _member("rev1", "rev1", "reviewer", parent="dev1"),
        ],
        "member_links": _links(("dev1", "rev1", True)),
    }
    _roster(monkeypatch, looped)
    found = responders.pool(session="dev1")
    assert found.ancestors == ["rev1"]
    # rev1 is both above and below in this (impossible) roster; the descendant
    # test wins, because it is the one that is load-bearing
    assert found.descendants == {"rev1"}
    assert found.match(_candidate("reviewer"))[0] == []


def test_a_remote_match_is_skipped_with_that_reason(monkeypatch):
    _roster(
        monkeypatch,
        {
            "name": "team",
            "members": [
                _member("dev1", "dev1", "worker", parent="lead1"),
                _member("lead1", "lead1", "leader", local=False),
            ],
            "member_links": _links(("dev1", "lead1", True)),
        },
    )
    found = responders.pool(session="dev1")
    hit, reason = found.match(_candidate("leader"))
    assert hit == []
    assert "another daemon has no access to this run's state" in reason


# --------------------------------------------------------------------------- #
# responders: a candidate that wires the edge it is missing
#
# The default arrangement is what this covers: a spawned session is wired to
# its parent and to nobody else, so a worker cannot reach a sibling reviewer
# and its peer-review group is empty every round unless a person wires it by
# hand. `connect: true` is the declaration that makes that edge instead of
# skipping the group.
# --------------------------------------------------------------------------- #
#: dev1 is spawned by lead1; rev1 holds `reviewer` and is NOT wired to dev1.
UNWIRED = {
    "name": "team",
    "members": [
        _member("dev1", "dev1", "worker", parent="lead1"),
        _member("rev1", "rev1", "reviewer", parent="lead1"),
        _member("lead1", "lead1", "leader"),
    ],
    "member_links": _links(("dev1", "lead1", True)),
}


def _connector(role, **kw):
    return model.Candidate(role=role, connect=True, **kw)


def test_a_declared_candidate_wires_the_edge_and_then_matches(monkeypatch):
    """The whole point: the role is held, the edge is missing, and the group
    resolves anyway — with the handle recorded as one the run wired."""
    patched = []
    _roster(monkeypatch, UNWIRED, patched=patched)
    found = responders.pool(session="dev1")
    assert "rev1" not in found.reachable  # the state every round starts in

    hit, reason = found.match(_connector("reviewer"), autowire=True)
    assert reason is None and [r.handle for r in hit] == ["rev1"]
    assert patched == [("/api/mesh/team/members/dev1/links/rev1", {
        "enabled": True, "purpose": "responder", "role": "reviewer", "by": "dev1",
    })]
    # No `actor`: naming one would apply the session-tree check (a worker may
    # only wire what it spawned) that this path exists to stand outside of.
    assert "actor" not in patched[0][1]
    # ...and the run knows which edges it made, because the mesh's own table
    # stores an edge without storing who decided it.
    assert found.wired == ["rev1"]


def test_without_the_declaration_the_missing_edge_is_still_a_skip(monkeypatch):
    """Nothing changes for a candidate that did not ask for this. The skip and
    its hand-wiring advice are what a workflow gets by default."""
    patched = []
    _roster(monkeypatch, UNWIRED, patched=patched)
    hit, reason = responders.pool(session="dev1").match(
        _candidate("reviewer"), autowire=True
    )
    assert hit == [] and patched == []
    assert "rev1 holds it but dev1 is not wired to them" in reason
    assert "claunch mesh connect dev1 rev1" in reason


def test_a_blacklisted_responder_is_named_with_the_reason(monkeypatch):
    """A cut is somebody's decision: the skip names it, with the entry's
    reason, author and time, instead of "not wired" — and wiring does not
    try to overrule it (claunch-noib2)."""
    patched = []
    roster = dict(UNWIRED)
    roster["link_strategy"] = {"name": "default", "whitelist": [], "blacklist": [
        {"a": "dev1", "b": "rev1", "reason": "conflict of interest", "by": "s29",
         "at": 0},
    ]}
    _roster(monkeypatch, roster, patched=patched)
    hit, reason = responders.pool(session="dev1").match(
        _connector("reviewer"), autowire=True
    )
    assert hit == [] and patched == []
    assert ("dev1 cannot message rev1 in mesh team: the pair is blacklisted "
            "(reason: conflict of interest; by s29 at 1970-01-01T00:00:00+00:00)") in reason
    assert "not wired" not in reason


def test_a_preview_says_the_edge_is_coming_without_making_it(monkeypatch):
    """Reading who *would* answer must stay a read.

    `_delegation_preview` runs at start time, possibly an hour before the
    step, and reports the resolution to a person standing there. A report that
    rewired the mesh to make itself come out better is a different thing than
    a report — so the note tells the reader the edge is coming rather than
    sending them to add it by hand.
    """
    patched = []
    _roster(monkeypatch, UNWIRED, patched=patched)
    hit, reason = responders.pool(session="dev1").match(_connector("reviewer"))
    assert hit == [] and patched == []
    assert "the edge is made when the question is actually opened" in reason


def test_wiring_cannot_invent_a_responder(monkeypatch):
    """No member holds the role, so there is nothing to wire to and the
    reason is the one it always was. `connect` closes a gap in reachability,
    never one in the roster."""
    patched = []
    _roster(monkeypatch, UNWIRED, patched=patched)
    hit, reason = responders.pool(session="dev1").match(
        _connector("auditor"), autowire=True
    )
    assert hit == [] and patched == []
    assert "no member of mesh 'team' holds that role" in reason


def test_wiring_never_reaches_a_session_this_run_spawned(monkeypatch):
    """The property the module rests on survives the new key.

    A run can spawn a child and can wire itself to one, so its descendants are
    excluded from the pool before anything here runs. `connect` operates on
    what `eligible` returned, so a candidate whose only holder is the run's own
    child still matches nobody — a run cannot manufacture its approver.
    """
    patched = []
    _roster(
        monkeypatch,
        {
            "name": "team",
            "members": [
                _member("dev1", "dev1", "worker", parent="lead1"),
                _member("kid1", "kid1", "reviewer", parent="dev1"),
                _member("lead1", "lead1", "leader"),
            ],
            "member_links": _links(("dev1", "lead1", True)),
        },
        patched=patched,
    )
    hit, reason = responders.pool(session="dev1").match(
        _connector("reviewer"), autowire=True
    )
    assert hit == [] and patched == []
    assert "sessions this run spawned itself are never candidates" in reason


@pytest.mark.parametrize("overrides", [{"reachability": "exited"}, {"local": False}])
def test_an_unanswerable_holder_is_not_wired_to(monkeypatch, overrides):
    """An edge to a member that cannot answer buys nothing and outlives the
    run that made it, so only the answerable are wired."""
    patched = []
    _roster(
        monkeypatch,
        {
            **UNWIRED,
            "members": [
                _member("dev1", "dev1", "worker", parent="lead1"),
                {**_member("rev1", "rev1", "reviewer", parent="lead1"), **overrides},
                _member("lead1", "lead1", "leader"),
            ],
        },
        patched=patched,
    )
    hit, reason = responders.pool(session="dev1").match(
        _connector("reviewer"), autowire=True
    )
    assert hit == [] and patched == []
    assert "is not wired to them" in reason


def test_a_wiring_that_did_not_take_says_so_in_the_reason(monkeypatch):
    """The failure is the useful half for whoever reads the skip: "add the
    edge by hand" is the wrong instruction when the attempt was made."""
    patched = []
    _roster(monkeypatch, UNWIRED, patched=patched, patch_fail="mesh is read-only")
    hit, reason = responders.pool(session="dev1").match(
        _connector("reviewer"), autowire=True
    )
    assert hit == [] and len(patched) == 1
    assert "the edge could not be made: rev1: mesh is read-only" in reason


def test_the_wiring_is_attempted_once_and_does_not_re_adjudicate(monkeypatch):
    """Bounded by construction: one daemon call per matched member, and no
    path back into `match` from its own result.

    A second group naming the same role finds the member reachable in the
    pool's own updated snapshot rather than calling the daemon again — which
    is also why an ask with two reviewer groups cannot fan out into a loop.
    """
    patched = []
    _roster(monkeypatch, UNWIRED, patched=patched)
    found = responders.pool(session="dev1")
    for _ in range(3):
        hit, reason = found.match(_connector("reviewer"), autowire=True)
        assert reason is None and [r.handle for r in hit] == ["rev1"]
    assert len(patched) == 1
    assert found.wired == ["rev1"]  # recorded once, not once per look


def test_scope_still_decides_who_is_eligible_before_any_wiring(monkeypatch):
    """`scope: ancestor` and `connect` compose without contradicting: the
    scope decides who is eligible, and only then is reachability considered.
    A non-ancestor holder is still nobody, edge or no edge."""
    patched = []
    _roster(monkeypatch, UNWIRED, patched=patched)
    hit, reason = responders.pool(session="dev1").match(
        _connector("reviewer", scope=model.SCOPE_ANCESTOR), autowire=True
    )
    assert hit == [] and patched == []
    assert "no session above dev1" in reason


def test_an_exited_match_is_skipped_as_exited(monkeypatch):
    gone = {
        "name": "team",
        "members": [
            _member("dev1", "dev1", "worker", parent="lead1"),
            {**_member("lead1", "lead1", "leader"), "reachability": "exited"},
        ],
        "member_links": _links(("dev1", "lead1", True)),
    }
    _roster(monkeypatch, gone)
    hit, reason = responders.pool(session="dev1").match(_candidate("leader"))
    assert hit == [] and "the session has exited" in reason


# --------------------------------------------------------------------------- #
# model: delegated decisions
# --------------------------------------------------------------------------- #
def test_ask_parses_a_preference_list():
    wf = model.parse(ASK_TWO_GROUPS)
    ask = wf.steps["ship"].ask
    assert [c.describe() for c in ask.delegate.candidates] == ["reviewer", "leader"]
    assert ask.delegate.otherwise == "human"  # the default, and the safe one
    assert wf.steps["ship"].entry_prompt == "ship it?"
    assert model.parse(ASK_FLOW).steps["ship"].ask.on_decline == "impl"


def test_a_candidate_must_name_a_role():
    """'whoever I happen to be wired to' is not a delegation."""
    bad = """
steps:
  ship:
    ask:
      prompt: ok?
      from: [{scope: ancestor}]
    instructions: ship
"""
    with pytest.raises(WorkflowError, match="needs a 'role'"):
        model.parse(bad)


@pytest.mark.parametrize(
    "entry, match",
    [
        ("boss", "must be a mapping"),              # the bare token is gone
        ("{role: leader, up: 1}", "unknown key"),    # so is the hop range
        ("{role: leader, scope: sideways}", "scope"),
        ("{role: '', scope: any}", "needs a 'role'"),
        # Not coerced: 'connect: no' read as a truthy string would turn the
        # opt-in inside out, and this key adds a mesh edge when it is on.
        ("{role: leader, connect: 'no'}", "'connect' must be true or false"),
        ("{role: leader, connect: 1}", "'connect' must be true or false"),
    ],
)
def test_bad_candidates_are_rejected(entry, match):
    bad = f"""
steps:
  ship:
    ask:
      prompt: ok?
      from: [{entry}]
    instructions: ship
"""
    with pytest.raises(WorkflowError, match=match):
        model.parse(bad)


def test_a_candidate_declares_its_own_wiring():
    """`connect` is per candidate, and off unless the file says otherwise.

    Per candidate because the answer differs per candidate: a peer review
    wants the reviewer reached however the tree happens to be wired, while a
    decision reserved for the chain of command must not manufacture a path to
    somebody it cannot already reach. One key beside `otherwise` could not say
    both.
    """
    text = """
steps:
  ship:
    ask:
      prompt: ok?
      from:
        - {role: reviewer, connect: true}
        - {role: leader, scope: ancestor}
    instructions: ship
"""
    wants, chain = model.parse(text).steps["ship"].ask.delegate.candidates
    assert (wants.role, wants.connect) == ("reviewer", True)
    assert (chain.role, chain.scope, chain.connect) == ("leader", "ancestor", False)
    # `describe` feeds payloads, skip reasons and the dashboard's delegation
    # column, so the declaration has to be visible in the one line they read.
    assert wants.describe() == "reviewer (connect)"
    assert chain.describe() == "leader (ancestor)"
    assert model.Candidate(
        role="leader", scope="ancestor", connect=True
    ).describe() == "leader (ancestor, connect)"
    assert model.Candidate(role="reviewer").describe() == "reviewer"


def test_the_two_axes_are_independent():
    """`from` says who is asked; `otherwise` says what happens if none do."""
    text = """
steps:
  ship:
    ask:
      prompt: ok?
      from: [{role: leader, scope: ancestor}]
      otherwise: self
    instructions: ship
"""
    delegate = model.parse(text).steps["ship"].ask.delegate
    assert delegate.describe() == "leader (ancestor) -> self"
    # and a human is not something you can be asked
    with pytest.raises(WorkflowError, match="must be a mapping"):
        model.parse(text.replace("{role: leader, scope: ancestor}", "human"))
    with pytest.raises(WorkflowError, match="'otherwise' must be one of"):
        model.parse(text.replace("otherwise: self", "otherwise: nobody"))


def test_from_is_optional_and_that_is_a_human_gate():
    text = """
steps:
  ship:
    ask:
      prompt: ok?
    instructions: ship
"""
    delegate = model.parse(text).steps["ship"].ask.delegate
    assert delegate.candidates == [] and delegate.otherwise == "human"


def test_gate_and_ask_cannot_both_guard_a_step():
    bad = """
steps:
  ship:
    gate: approve
    ask:
      prompt: ok?
    instructions: ship
"""
    with pytest.raises(WorkflowError, match="both entry approvals"):
        model.parse(bad)


def test_a_decline_route_is_a_real_edge():
    """A loop whose only exit is a decline still counts as finishable."""
    text = """
steps:
  work:
    ask:
      prompt: again?
      on_decline: end
    instructions: work
    next: work
"""
    wf = model.parse(text)  # no 'no termination is reachable' error
    assert set(wf.steps["work"].successors()) == {None, "work"}


def test_gate_is_deprecated_without_becoming_a_run_warning():
    wf = model.parse(GATED)
    assert wf.warnings == []
    assert len(wf.deprecations) == 1
    assert "'gate:' is deprecated" in wf.deprecations[0]
    assert "ask: {prompt: <the gate message>}" in wf.deprecations[0]
    assert model.parse(ASK_FLOW).deprecations == []


def test_select_chooser_accepts_a_delegation():
    select = model.parse(DELEGATED_BRANCH).steps["verdict"].select
    assert select.chooser == "delegate"
    assert select.delegate.describe() == "reviewer -> human"
    assert model.parse(BRANCH_SELF).steps["verdict"].select.delegate.otherwise == "self"


def test_otherwise_self_option_names_a_real_option():
    delegate = model.parse(BRANCH_SELF_DEFAULT).steps["verdict"].select.delegate
    assert delegate.otherwise == "self"
    assert delegate.default_option == "ready"
    assert delegate.describe() == "reviewer -> self:ready"

    with pytest.raises(WorkflowError, match="names no option"):
        model.parse(BRANCH_SELF_DEFAULT.replace("self:ready", "self:sideways"))
    with pytest.raises(WorkflowError, match="names no option"):
        # a bare trailing colon is not even YAML; the quoted spelling is the
        # one a slip can actually produce
        model.parse(BRANCH_SELF_DEFAULT.replace("self:ready", '"self:"'))
    with pytest.raises(WorkflowError, match="means nothing"):
        model.parse(BRANCH_SELF_DEFAULT.replace("self:ready", "human:ready"))


def test_otherwise_self_option_is_refused_on_an_approval():
    """An approval has no branches to take — bare `self` already covers it."""
    with pytest.raises(WorkflowError, match="no branches"):
        model.parse(ASK_SELF.replace("otherwise: self", "otherwise: self:yes"))


def test_unknown_chooser_names_the_delegation_form():
    bad = """
steps:
  s:
    select:
      prompt: p
      chooser: nobody
      options:
        a: {description: d}
"""
    with pytest.raises(WorkflowError, match="from:"):
        model.parse(bad)


# --------------------------------------------------------------------------- #
# engine: delegated approvals
# --------------------------------------------------------------------------- #
def test_ask_withholds_the_step_until_a_responder_answers(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")

    payload = _advance("implemented")
    assert payload["status"] == "waiting_answer"
    assert payload["reason"] == "approval"
    assert "instructions" not in payload
    assert [e["handle"] for e in payload["ask"]["asked"]] == ["leader-boss"]
    # the driver cannot talk its own way past it
    with pytest.raises(CflowError, match="not been delivered"):
        engine.report("pretending")
    assert engine.next_step()["status"] == "waiting_answer"

    ask_id = payload["ask"]["id"]
    receipt = engine.answer(ask_id, "approve", "diff looks right", by_session="boss")
    assert receipt["status"] == "answered"
    assert receipt["decision"] == "approve"
    assert "instructions" not in receipt  # a responder never gets the step

    payload = engine.next_step()
    assert payload["status"] == "step"
    assert payload["instructions"].strip() == "ship it"


def test_an_ask_wires_itself_to_the_reviewer_it_could_not_reach(
    flow_dir, monkeypatch
):
    """End to end, on the arrangement this exists for.

    A reviewer holds the role and is not wired to the driver — the state a
    spawned worker is in every round unless a person wires it by hand. Without
    the declaration the first group is skipped and the question falls to the
    next one; with it, the edge is made and the reviewer is asked.
    """
    patched = []
    _driving_session(monkeypatch)
    _mesh(
        monkeypatch,
        ("reviewer", "rev"),
        ("leader", "boss"),
        cut=("reviewer-rev",),
        patched=patched,
    )
    _write(flow_dir, "askflow", ASK_CONNECT)
    engine.start("askflow")

    payload = engine.status()
    assert payload["status"] == "waiting_answer"
    ask = payload["ask"]
    assert [e["handle"] for e in ask["asked"]] == ["reviewer-rev"]
    assert not ask["skipped"], "the first group resolved, so nothing was skipped"
    assert ask["group"] == 0, "the leader was never reached for"
    assert patched == [
        ("/api/mesh/team/members/dev1/links/reviewer-rev", {
            "enabled": True, "purpose": "responder", "role": "reviewer", "by": "dev1",
        })
    ]

    # The edge is attributed to the run that made it. The mesh's own table
    # stores an edge without storing who decided it, and a leader who wires
    # reviewers apart on purpose has to be able to tell the two apart.
    assert ask["wired"] == ["reviewer-rev"]
    wired = [e for e in state_mod.read_journal() if e["event"] == "ask_wired"]
    assert len(wired) == 1
    assert wired[0]["to"] == ["reviewer-rev"] and wired[0]["mesh"] == "team"
    assert wired[0]["step"] == "ship" and wired[0]["ask"] == ask["id"]

    # ...and it is a real ask, answerable by the session it reached.
    engine.answer(ask["id"], "approve", "read the diff", by_session="rev")
    assert engine.next_step()["status"] == "step"


def test_the_same_flow_without_the_declaration_falls_to_the_next_group(
    flow_dir, monkeypatch
):
    """The control. Same roster, same cut, `connect` off — the reviewer group
    is skipped for want of an edge and the leader takes the decision, which is
    how the peer-review door came to be answered by the session that also
    receives the landing request."""
    patched = []
    _driving_session(monkeypatch)
    _mesh(
        monkeypatch,
        ("reviewer", "rev"),
        ("leader", "boss"),
        cut=("reviewer-rev",),
        patched=patched,
    )
    _write(flow_dir, "askflow", ASK_TWO_GROUPS)
    engine.start("askflow")

    ask = engine.status()["ask"]
    assert [e["handle"] for e in ask["asked"]] == ["leader-boss"]
    assert ask["group"] == 1
    assert "is not wired to them" in ask["skipped"][0]["reason"]
    assert patched == [] and "wired" not in ask


def test_an_ask_that_could_not_wire_reports_the_failure_it_hit(
    flow_dir, monkeypatch
):
    """A wiring that did not take must not read as "nobody holds the role" or
    as "go and add the edge by hand" — both send the reader somewhere else."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "rev"), ("leader", "boss"), cut=("reviewer-rev",))
    monkeypatch.setattr(
        responders, "wire", lambda mesh, me, other, **kw: "mesh is read-only"
    )
    _write(flow_dir, "askflow", ASK_CONNECT)
    engine.start("askflow")

    ask = engine.status()["ask"]
    assert [e["handle"] for e in ask["asked"]] == ["leader-boss"]
    assert "wired" not in ask
    assert (
        "the edge could not be made: reviewer-rev: mesh is read-only"
        in ask["skipped"][0]["reason"]
    )


def test_a_run_cannot_answer_its_own_ask(flow_dir, monkeypatch):
    _driving_session(monkeypatch, "driver")
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    with pytest.raises(CflowError, match="cannot approve itself"):
        engine.answer(ask_id, "approve", by_session="driver")
    assert engine.status()["status"] == "waiting_answer"


def test_a_session_that_was_not_asked_is_refused(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    with pytest.raises(CflowError, match="was not asked this"):
        engine.answer(ask_id, "approve", by_session="bystander")
    with pytest.raises(CflowError, match="cannot be attributed"):
        engine.answer(ask_id, "approve", by_session="")
    assert engine.status()["status"] == "waiting_answer"


def test_the_decision_set_is_closed(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    for wording in ("lgtm", "yes", "approved!", ""):
        with pytest.raises(CflowError, match="unknown decision"):
            engine.answer(ask_id, wording, by_session="boss")
    assert engine.status()["status"] == "waiting_answer"


def test_an_answer_lands_once(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    engine.answer(ask_id, "approve", by_session="boss")
    with pytest.raises(CflowError, match="not open any more"):
        engine.answer(ask_id, "decline", by_session="boss")


def test_decline_routes_where_the_workflow_declared(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    engine.answer(ask_id, "decline", "the tests do not cover it", by_session="boss")
    payload = engine.status()
    assert payload["step_id"] == "impl"
    assert payload["visit"] == 2
    events = [e["event"] for e in state_mod.read_journal()]
    assert "ask_declined" in events


def test_decline_without_a_route_holds_for_a_human(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "hold", ASK_HOLD)
    engine.start("hold")
    ask_id = engine.status()["ask"]["id"]

    engine.answer(ask_id, "decline", "not yet", by_session="boss")
    payload = engine.status()
    assert payload["status"] == "waiting_approval"
    assert payload["reason"] == "declined"
    assert "not yet" in payload["gate"]
    assert "instructions" not in payload
    # and it does NOT re-ask the same responder in a loop
    assert engine.next_step()["reason"] == "declined"

    engine.approve(by="user")  # a human overrides
    assert engine.next_step()["status"] == "step"


def test_abstain_escalates_to_the_next_group(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "peer"), ("leader", "boss"))
    _write(flow_dir, "two", ASK_TWO_GROUPS)
    engine.start("two")
    payload = engine.status()
    ask_id = payload["ask"]["id"]
    assert [e["handle"] for e in payload["ask"]["asked"]] == ["reviewer-peer"]

    receipt = engine.answer(ask_id, "abstain", "not my call", by_session="peer")
    assert receipt["prompt"] == "ship it?"  # the question comes back with it
    assert receipt["reason"] == "not my call"
    payload = engine.status()
    assert payload["status"] == "waiting_answer"
    assert [e["handle"] for e in payload["ask"]["asked"]] == ["leader-boss"]
    assert payload["ask"]["id"] == ask_id  # the same decision, further along
    assert "not my call" in payload["ask"]["skipped"][-1]["reason"]

    # the group that already passed cannot answer any more
    with pytest.raises(CflowError, match="no longer yours"):
        engine.answer(ask_id, "approve", by_session="peer")
    engine.answer(ask_id, "approve", by_session="boss")
    assert engine.next_step()["status"] == "step"


def test_an_unreachable_group_falls_through_to_the_human(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch)  # nobody to ask at all
    _write(flow_dir, "two", ASK_TWO_GROUPS)
    engine.start("two")
    payload = engine.status()
    assert payload["status"] == "waiting_approval"
    assert payload["reason"] == "ask"
    # nobody is IN the group: `otherwise: human` is the default, so the run
    # holds rather than proceeding, and the CLI settles it as it always has
    assert payload["ask"]["asked"] == []
    assert [s["candidate"] for s in payload["ask"]["skipped"]] == [
        "reviewer",
        "leader",
    ]
    engine.approve(by="user")
    assert engine.next_step()["status"] == "step"


def test_nobody_at_all_still_reaches_a_human(flow_dir, monkeypatch):
    """Nothing resolvable, and no configuration that turns that into approval."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch)
    _write(flow_dir, "hold", ASK_HOLD)
    engine.start("hold")
    payload = engine.status()
    assert payload["status"] == "waiting_approval"
    assert payload["ask"]["asked"] == []
    assert "no candidate could be reached" in payload["note"]
    with pytest.raises(CflowError, match="was not asked this"):
        engine.answer(payload["ask"]["id"], "approve", by_session="boss")
    engine.approve(by="user")
    assert engine.next_step()["status"] == "step"


def test_a_sibling_reviewer_can_approve(flow_dir, monkeypatch):
    """The common shape: two children of one parent, one reviewing the other."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"), ("reviewer", "sib", "leader-boss"),
          parent="leader-boss")
    _write(flow_dir, "two", ASK_TWO_GROUPS)
    engine.start("two")
    payload = engine.status()
    assert [e["handle"] for e in payload["ask"]["asked"]] == ["reviewer-sib"]

    engine.answer(payload["ask"]["id"], "approve", "read the diff", by_session="sib")
    assert engine.next_step()["status"] == "step"


def test_a_run_cannot_approve_itself_through_a_session_it_spawned(
    flow_dir, monkeypatch
):
    """The invariant, end to end: a child holding the role is not a candidate."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "mine", "dev1"))  # spawned by the driver
    _write(flow_dir, "hold", ASK_HOLD)
    engine.start("hold")
    payload = engine.status()
    assert payload["status"] == "waiting_approval"  # a human, not the child
    assert payload["ask"]["asked"] == []
    assert "spawned itself are never candidates" in payload["ask"]["skipped"][0]["reason"]
    with pytest.raises(CflowError, match="was not asked this"):
        engine.answer(payload["ask"]["id"], "approve", by_session="mine")


def test_otherwise_self_proceeds_unapproved_and_says_so(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch)  # no leader to ask
    _write(flow_dir, "solo", ASK_SELF)
    engine.start("solo")
    payload = engine.status()
    assert payload["status"] == "step"  # the run carries on
    assert payload["instructions"].strip() == "ship it"

    events = [e["event"] for e in state_mod.read_journal()]
    assert "ask_unanswered_proceeded" in events
    # ...and NOT as an approval: nothing in the record says anybody approved
    assert "ask_answered" not in events
    entry = next(
        e for e in state_mod.read_journal() if e["event"] == "ask_unanswered_proceeded"
    )
    assert entry["kind"] == "approval"
    assert "no member of mesh" in entry["skipped"][0]


def test_otherwise_self_still_asks_when_there_is_somebody(flow_dir, monkeypatch):
    """`self` is the fallback, not a shortcut past a responder who exists."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "solo", ASK_SELF)
    engine.start("solo")
    assert engine.status()["status"] == "waiting_answer"


def test_otherwise_self_hands_a_branch_back_to_the_driver(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch)  # no reviewer
    _write(flow_dir, "branch", BRANCH_SELF)
    engine.start("branch")
    payload = engine.status()
    assert payload["status"] == "select"
    assert payload["chooser"] == "agent"
    assert "meant to be somebody else's decision" in payload["note"]

    # and the driver may now take it, where a delegated select refuses it
    engine.select("rework", "I judged it myself", by="agent")
    assert engine.status()["step_id"] == "impl"


def test_otherwise_self_option_takes_the_branch_without_the_driver(
    flow_dir, monkeypatch
):
    """The deadlock fix: nobody reachable, and the run never asks the driver."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch)  # no reviewer
    _write(flow_dir, "branch", BRANCH_SELF_DEFAULT)
    engine.start("branch")
    payload = engine.status()
    # `ready` goes to `end`: the run took the declared default itself rather
    # than parking on a select the driver is the wrong party to answer
    assert payload["status"] == "done"

    events = [e["event"] for e in state_mod.read_journal()]
    assert "ask_unanswered_proceeded" in events
    assert "ask_opened" not in events  # nobody was ever asked
    assert "select_presented" not in events  # the driver was never presented it
    confirmed = next(
        e for e in state_mod.read_journal() if e["event"] == "select_confirmed"
    )
    assert confirmed["option"] == "ready"
    assert confirmed["by"] == "unanswered"  # chosen, and chosen by nobody


def test_expiry_takes_the_declared_default_without_anyone(
    flow_dir, monkeypatch
):
    """The daemon path: every group times out, and the run still moves."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "peer"), ("leader", "boss"))
    _write(
        flow_dir, "branch",
        BRANCH_SELF_DEFAULT.replace(
            "from: [{role: reviewer}]",
            "timeout: 60\n        from: [{role: reviewer}, {role: leader}]",
        ),
    )
    engine.start("branch")
    assert engine.status()["status"] == "waiting_answer"

    later = datetime.now(timezone.utc) + timedelta(seconds=61)
    moved = engine.expire_ask(now=later)
    assert moved["now_with"] == ["leader-boss"]  # escalated, still delegated

    far = datetime.now(timezone.utc) + timedelta(seconds=122)
    moved = engine.expire_ask(now=far)
    assert moved["now_with"] == []  # groups exhausted...
    assert moved["moved_to"] == "end"  # ...and the default took it, no stall
    assert engine.status()["status"] == "done"

    events = [e["event"] for e in state_mod.read_journal()]
    assert events.count("ask_escalated") == 2
    confirmed = next(
        e for e in state_mod.read_journal() if e["event"] == "select_confirmed"
    )
    assert confirmed["by"] == "unanswered" and confirmed["option"] == "ready"


def test_a_delegated_branch_falls_through_once_per_visit(flow_dir, monkeypatch):
    """The fall-through is keyed to the visit, so a loop asks again."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch)
    _write(flow_dir, "branch", BRANCH_SELF)
    engine.start("branch")
    engine.select("rework", "nobody about", by="agent")

    # a reviewer has appeared in the meantime; the next pass asks them
    _mesh(monkeypatch, ("reviewer", "peer"))
    payload = _advance("reworked")  # back to verdict, second visit
    assert payload["status"] == "waiting_answer"
    assert [e["handle"] for e in payload["ask"]["asked"]] == ["reviewer-peer"]


def test_start_reports_what_the_delegations_resolve_to(flow_dir, monkeypatch):
    """Never blocking: a leader that has not spawned yet is legitimate."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "peer"))
    _write(flow_dir, "two", ASK_TWO_GROUPS)

    check = engine.request_start("two", by="user")["delegation_check"]
    assert check["steps"] == [
        {
            "step": "ship",
            "decision": "approval",
            "from": "reviewer -> leader",
            "resolves": ["reviewer-peer"],
            "otherwise": "human",
        }
    ]

    _mesh(monkeypatch)  # everybody has gone home
    check = engine.start("two")["delegation_check"]
    assert check["steps"][0]["resolves"] == []
    assert "no member of mesh 'team' holds that role" in check["steps"][0]["reason"]
    assert "would reach a human" in check["note"]


def test_a_workflow_that_delegates_nothing_gets_no_check(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch)
    _write(flow_dir, "linear", LINEAR)
    assert "delegation_check" not in engine.start("linear")


def test_an_ask_closes_again_on_every_visit(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askloop", ASK_LOOP)
    engine.start("askloop")
    first = engine.status()["ask"]["id"]
    engine.answer(first, "approve", by_session="boss")
    # an approval unblocks; the step is still fetched by the agent itself
    assert engine.next_step()["status"] == "step"
    _advance("shipped once")
    engine.select("yes", "round two", by="agent")

    payload = engine.status()
    assert payload["status"] == "waiting_answer"
    assert payload["visit"] == 2
    assert payload["ask"]["id"] != first  # a new decision, not a kept approval


def test_goto_discards_an_open_ask(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    engine.goto("impl", by="user", reason="redo it")
    assert "ask_discarded" in [e["event"] for e in state_mod.read_journal()]
    with pytest.raises(CflowError, match="not open any more"):
        engine.answer(ask_id, "approve", by_session="boss")


# --------------------------------------------------------------------------- #
# engine: delegated branches
# --------------------------------------------------------------------------- #
def test_a_responder_picks_the_branch(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "peer"))
    _write(flow_dir, "branch", DELEGATED_BRANCH)
    engine.start("branch")
    payload = engine.status()
    assert payload["status"] == "waiting_answer"
    assert payload["reason"] == "branch"
    assert {o["name"] for o in payload["ask"]["options"]} == {"ready", "rework"}

    ask_id = payload["ask"]["id"]
    with pytest.raises(CflowError, match="unknown decision"):
        engine.answer(ask_id, "ship", by_session="peer")

    engine.answer(ask_id, "rework", "tests are thin", by_session="peer")
    payload = engine.status()
    assert payload["step_id"] == "impl"
    assert payload["steps_completed"] == 1  # the decision counted as a step


def test_the_driver_cannot_take_a_delegated_branch(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "peer"))
    _write(flow_dir, "branch", DELEGATED_BRANCH)
    engine.start("branch")
    with pytest.raises(CflowError, match="not yours to make"):
        engine.select("ready", "looks fine to me", by="agent")
    assert engine.status()["status"] == "waiting_answer"


def test_a_deadline_moves_the_question_up(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "peer"), ("leader", "boss"))
    _write(flow_dir, "two", ASK_TWO_GROUPS.replace("from:", "timeout: 600\n      from:"))
    engine.start("two")
    payload = engine.status()
    ask_id = payload["ask"]["id"]
    assert payload["ask"]["deadline"]

    # not due yet: the clock is not a nudge to hurry up
    assert engine.expire_ask() is None
    assert [e["handle"] for e in engine.status()["ask"]["asked"]] == ["reviewer-peer"]

    later = datetime.now(timezone.utc) + timedelta(seconds=601)
    moved = engine.expire_ask(now=later)
    assert moved["expired"] == "reviewer-peer"
    assert moved["now_with"] == ["leader-boss"]
    payload = engine.status()
    assert payload["ask"]["id"] == ask_id  # the same decision, further along
    assert "did not answer by" in payload["ask"]["skipped"][-1]["reason"]

    # the group that lapsed cannot answer late
    with pytest.raises(CflowError, match="no longer yours"):
        engine.answer(ask_id, "approve", by_session="peer")


def test_expiry_walks_off_the_end_to_a_human(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "hold", ASK_HOLD.replace("from:", "timeout: 60\n      from:"))
    engine.start("hold")
    later = datetime.now(timezone.utc) + timedelta(seconds=61)
    engine.expire_ask(now=later)

    payload = engine.status()
    assert payload["status"] == "waiting_approval"  # never "proceed anyway"
    assert payload["ask"]["asked"] == []
    assert payload["ask"]["deadline"] is None  # nobody left to run a clock on
    assert engine.expire_ask(now=later) is None


def test_an_unclocked_ask_waits_forever(flow_dir, monkeypatch):
    """No timeout means no timeout — it must not lapse into proceeding."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    _advance("implemented")
    far = datetime.now(timezone.utc) + timedelta(days=365)
    assert engine.expire_ask(now=far) is None
    assert engine.status()["status"] == "waiting_answer"


def test_a_responder_finds_and_answers_by_id_alone(flow_dir, monkeypatch):
    """The responder never learns the asking run's directory or scope."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    waiting = engine.open_asks("boss")
    assert [e["ask"] for e in waiting] == [ask_id]
    assert waiting[0]["from_session"] == "driver"
    assert waiting[0]["prompt"] == "ship it?"
    assert [o["name"] for o in waiting[0]["options"]] == ["approve", "decline"]

    assert engine.open_asks("bystander") == []
    with pytest.raises(CflowError, match="no open request"):
        engine.answer_ask(ask_id, "approve", by_session="bystander")

    engine.answer_ask(ask_id, "approve", "checked it", by_session="boss")
    assert engine.open_asks("boss") == []
    assert engine.next_step()["status"] == "step"


def test_a_failing_nudge_does_not_undo_answer_ask(flow_dir, monkeypatch):
    """The v1 door: the answer is committed before the nudge runs, so a nudge
    that raises only reaches the receipt's note (claunch-pxir7.3)."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    ask_id = _advance("implemented")["ask"]["id"]

    def boom(*_a, **_kw):
        raise TimeoutError("the daemon did not answer")

    monkeypatch.setattr(engine.responders, "nudge", boom)
    receipt = engine.answer_ask(ask_id, "approve", "checked it", by_session="boss")
    assert receipt["nudged"] is None
    assert "could not be nudged" in receipt["note"]
    assert engine.open_asks("boss") == []
    assert engine.next_step()["status"] == "step"


def test_answering_does_not_fence_the_responders_own_run(flow_dir, monkeypatch):
    """`answer` names somebody else's run; adopting that id would wedge ours."""
    _driving_session(monkeypatch, "boss")
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "linear", LINEAR)
    _write(flow_dir, "askflow", ASK_FLOW)

    # the responder is driving its own run in another scope
    engine.start("linear", scope="boss")
    mcp.call_tool("status", {})
    own = mcp._seen_run

    engine.start("askflow", scope="driver")
    engine.report("implemented", scope="driver")
    ask_id = engine.next_step(scope="driver")["ask"]["id"]

    payload = mcp.call_tool("answer", {"ask": ask_id, "decision": "approve"})
    assert payload["status"] == "answered"
    assert mcp._seen_run == own  # still fenced to our own run, not theirs
    assert mcp.call_tool("report", {"summary": "did one"})["status"] == "reported"


def test_asks_is_scoped_to_the_calling_session(flow_dir, monkeypatch):
    _driving_session(monkeypatch, "boss")
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow", scope="driver")
    engine.report("implemented", scope="driver")
    engine.next_step(scope="driver")

    payload = mcp.call_tool("asks", {})
    assert [e["step"] for e in payload["waiting_on_you"]] == ["ship"]
    assert "abstain" in payload["note"]

    monkeypatch.setenv(state_mod.SESSION_ENV, "nobody")
    assert mcp.call_tool("asks", {})["waiting_on_you"] == []


def test_a_human_can_settle_a_delegated_branch(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch)  # no reviewer above us
    _write(flow_dir, "branch", DELEGATED_BRANCH)
    engine.start("branch")
    payload = engine.status()
    assert payload["status"] == "waiting_selection"
    assert payload["prompt"] == "ready?"

    engine.select("ready", "I looked myself", by="user")
    assert engine.status()["status"] == "done"
    events = [e["event"] for e in state_mod.read_journal()]
    assert "ask_answered" in events and "ask_discarded" not in events


def _journal(event):
    return [e for e in state_mod.read_journal() if e["event"] == event]


def test_a_person_answers_over_the_agent_that_is_holding_the_branch(
    flow_dir, monkeypatch
):
    """The second door on a delegated decision, and who wins when both open.

    Delegation takes the decision away from the *run*, never from the user:
    the CLI has always been able to settle an open ask (it is the trusted
    channel by construction — whoever holds it can already ``goto`` the run
    anywhere). What was never pinned is the rule that makes the two doors
    safe to have at once — a person's answer lands over the responder's,
    whether or not the responder was about to answer.
    """
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "rev"))
    _write(flow_dir, "branch", DELEGATED_BRANCH)
    told = []
    monkeypatch.setattr(
        responders, "withdraw", lambda ask, **kw: told.append(kw) or None
    )

    payload = engine.start("branch")
    assert payload["status"] == "waiting_answer"          # out with the reviewer
    ask_id = payload["ask"]["id"]

    engine.select("ready", "not waiting on it", by="user")

    assert engine.status()["status"] == "done"
    answered = _journal("ask_answered")[-1]
    assert answered["by"] == "user" and answered["by_session"] is None
    # `in_group` false and `override` naming the holder: this was not the
    # ask falling to a human, it was a human taking it off one.
    assert answered["in_group"] is False
    assert answered["override"] == ["reviewer-rev"]
    assert "ask_discarded" not in [e["event"] for e in state_mod.read_journal()]

    # ...and the reviewer is told, in the thread the question arrived in,
    # rather than finding out by having a turn's work refused.
    assert told and told[-1]["to"] == ["reviewer-rev"]
    assert told[-1]["decision"] == "ready"

    with pytest.raises(CflowError, match="not open any more"):
        engine.answer(ask_id, "rework", by_session="rev")


def test_a_person_approving_takes_the_gate_off_its_holder_too(
    flow_dir, monkeypatch
):
    """The same rule at the other door: an entry approval, not a branch."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    told = []
    monkeypatch.setattr(
        responders, "withdraw", lambda ask, **kw: told.append(kw) or None
    )
    engine.start("askflow")
    engine.report("implemented")
    assert engine.next_step()["status"] == "waiting_answer"

    engine.approve(by="user")

    answered = _journal("ask_answered")[-1]
    assert answered["in_group"] is False
    assert answered["override"] == ["leader-boss"]
    assert told and told[-1]["to"] == ["leader-boss"]
    assert engine.next_step()["step_id"] == "ship"


def test_an_ask_that_fell_to_a_human_is_not_recorded_as_an_override(
    flow_dir, monkeypatch
):
    """Nobody was holding it, so nobody was overridden — and nobody is told.

    The distinction is the whole reason ``override`` is a separate key: a
    journal that called both cases the same would make "the user took this
    off somebody" unreadable, which is exactly what the entry exists to say.
    """
    _driving_session(monkeypatch)
    _mesh(monkeypatch)  # no reviewer above us: the ask reaches nobody
    _write(flow_dir, "branch", DELEGATED_BRANCH)
    told = []
    monkeypatch.setattr(
        responders, "withdraw", lambda ask, **kw: told.append(kw) or None
    )
    assert engine.start("branch")["status"] == "waiting_selection"

    engine.select("ready", "I looked myself", by="user")

    answered = _journal("ask_answered")[-1]
    assert answered["in_group"] is True and "override" not in answered
    assert told == []


def test_the_delegated_payload_names_the_door_a_person_can_use(
    flow_dir, monkeypatch
):
    """The door existed for as long as the delegation did; nothing said so.

    The payload told the driver "you cannot answer it yourself" and stopped
    there — so the one party who *could* answer it was the only one never
    told, and a run out with a responder read as unreachable from the
    terminal it was started in.
    """
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "rev"))
    _write(flow_dir, "branch", DELEGATED_BRANCH)
    payload = engine.start("branch")

    door = payload["user_door"]
    assert door["command"] == "claunch cflow select <ready|rework>"
    assert door["wins"] is True
    unblock = payload["how_to_unblock"]
    assert "cannot answer it yourself" in unblock      # still not the driver's
    assert door["command"] in unblock
    assert "lands over the responder" in unblock
    # A door, not a gate: the run is not stopped on the user, and the driver
    # must not start standing them up every visit — that cost is the whole
    # reason the decision was delegated in the first place.
    assert "do not stand them up" in unblock
    assert "theirs to take" not in unblock


def test_the_approval_door_names_the_approve_press(flow_dir, monkeypatch):
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("leader", "boss"))
    _write(flow_dir, "askflow", ASK_FLOW)
    engine.start("askflow")
    engine.report("implemented")
    payload = engine.next_step()
    assert payload["user_door"]["command"] == "claunch cflow approve"


def test_status_shows_a_delegated_decision_and_the_press_that_takes_it(
    flow_dir, monkeypatch, capsys
):
    """``claunch cflow status`` is the human channel, and on a delegated ask
    it used to print the status word and nothing else — not the question,
    not the options, not the way in. A person watching a run go quiet could
    not see what it had gone quiet *on*."""
    _driving_session(monkeypatch)
    _mesh(monkeypatch, ("reviewer", "rev"))
    _write(flow_dir, "branch", DELEGATED_BRANCH)
    engine.start("branch")

    assert cli.main(["cflow", "status"]) == 0
    out = capsys.readouterr().out
    assert "ready?" in out                        # the question
    assert "ship it" in out                       # what an option does
    assert "reviewer-rev" in out                  # who is holding it
    assert "claunch cflow select <ready|rework>" in out
    assert "yours lands over theirs" in out


# --------------------------------------------------------------------------- #
# filter_roles: which mesh roles may drive a run
# --------------------------------------------------------------------------- #
WORKER_ONLY = """
name: worker-only
filter_roles:
  type: whitelist
  roles: [Worker]
steps:
  one:
    instructions: do one
"""


def test_role_filter_parses_and_normalizes():
    wf = model.parse(WORKER_ONLY)
    assert wf.filter_roles.type == "whitelist"
    assert wf.filter_roles.roles == ("worker",)  # lower-cased, like the mesh
    assert wf.filter_roles.allows("worker")
    assert not wf.filter_roles.allows("leader")


def test_role_filter_blacklist_admits_everything_else():
    wf = model.parse(WORKER_ONLY.replace("whitelist", "blacklist"))
    assert not wf.filter_roles.allows("worker")
    assert wf.filter_roles.allows("leader")
    assert wf.filter_roles.allows("")  # no role held = not the listed one


def test_role_filter_rejects_a_made_up_type():
    with pytest.raises(WorkflowError, match="whitelist, blacklist"):
        model.parse(WORKER_ONLY.replace("whitelist", "allowlist"))


def test_role_filter_needs_roles():
    bad = "filter_roles:\n  type: whitelist\nsteps:\n  a:\n    instructions: x\n"
    with pytest.raises(WorkflowError, match="non-empty list"):
        model.parse(bad)
    with pytest.raises(WorkflowError, match="non-empty list"):
        model.parse(bad.replace("type: whitelist", "type: whitelist\n  roles: []"))


def test_role_filter_rejects_unknown_keys():
    bad = (
        "filter_roles:\n  type: whitelist\n  roles: [worker]\n  scope: any\n"
        "steps:\n  a:\n    instructions: x\n"
    )
    with pytest.raises(WorkflowError, match="unknown key"):
        model.parse(bad)


def test_default_role_and_priority_parse_and_normalize():
    wf = model.parse(
        "name: w\ndefault_role: Worker\npriority: 7\n"
        "steps:\n  a:\n    instructions: x\n"
    )
    assert wf.default_role == "worker"  # lower-cased, like the mesh
    assert wf.priority == 7


def test_default_role_and_priority_default_to_nothing():
    wf = model.parse("steps:\n  a:\n    instructions: x\n")
    assert wf.default_role is None
    assert wf.priority == 0


def test_default_role_must_be_a_real_name():
    with pytest.raises(WorkflowError, match="non-empty role name"):
        model.parse("default_role: '  '\nsteps:\n  a:\n    instructions: x\n")


def test_priority_must_be_an_integer():
    with pytest.raises(WorkflowError, match="'priority' must be an integer"):
        model.parse("priority: soon\nsteps:\n  a:\n    instructions: x\n")


def test_default_role_its_own_filter_refuses_is_a_contradiction():
    """A default nobody may drive is an authoring mistake, caught at parse."""
    with pytest.raises(WorkflowError, match="turned away"):
        model.parse(WORKER_ONLY + "default_role: leader\n")
    with pytest.raises(WorkflowError, match="turned away"):
        model.parse(
            WORKER_ONLY.replace("whitelist", "blacklist")
            + "default_role: worker\n"
        )
    # the admitted spelling parses, and both fields normalize together
    wf = model.parse(WORKER_ONLY + "default_role: WORKER\n")
    assert wf.default_role == "worker"


def test_default_child_cflow_takes_either_spelling():
    """The canonical key and the dashed one are the same key. Underscore is
    what every other key here uses and what `show` prints; the dash is taken
    too because it is the shape a person writes, and a silently ignored key
    would be a pair that never fires."""
    canonical = model.parse(
        "name: w\ndefault_child_cflow: worker-flow\n"
        "steps:\n  a:\n    instructions: x\n"
    )
    dashed = model.parse(
        "name: w\ndefault-child-cflow: worker-flow\n"
        "steps:\n  a:\n    instructions: x\n"
    )
    assert canonical.default_child_cflow == "worker-flow"
    assert dashed.default_child_cflow == "worker-flow"
    # nothing by default: a workflow pairs with nothing until it says so
    assert model.parse("steps:\n  a:\n    instructions: x\n").default_child_cflow is None


def test_the_two_spellings_may_not_disagree():
    """Two keys saying different things have no reading, and picking one
    would be deciding which of the author's intentions was the typo."""
    with pytest.raises(WorkflowError, match="spelled two ways"):
        model.parse(
            "default_child_cflow: a\ndefault-child-cflow: b\n"
            "steps:\n  s:\n    instructions: x\n"
        )
    # the same value twice is not a disagreement
    wf = model.parse(
        "default_child_cflow: a\ndefault-child-cflow: a\n"
        "steps:\n  s:\n    instructions: x\n"
    )
    assert wf.default_child_cflow == "a"


def test_default_child_cflow_must_name_a_workflow():
    with pytest.raises(WorkflowError, match="must name a workflow"):
        model.parse(
            "default_child_cflow: '  '\nsteps:\n  a:\n    instructions: x\n"
        )


def test_a_pair_naming_an_undeclared_workflow_still_parses():
    """Unresolved on purpose: which workflows exist depends on the directory
    a child will stand in, which the parser cannot see. The spawn settles it,
    where the answer is knowable."""
    wf = model.parse(
        "default_child_cflow: nowhere-flow\nsteps:\n  a:\n    instructions: x\n"
    )
    assert wf.default_child_cflow == "nowhere-flow"


def test_start_admits_a_whitelisted_driver(flow_dir, monkeypatch):
    _write(flow_dir, "worker-only", WORKER_ONLY)
    _driving_session(monkeypatch)
    _mesh(monkeypatch)  # dev1, the driver, holds role 'worker'
    payload = engine.start("worker-only")
    assert "role_filter" not in payload  # enforced and passed: nothing to say
    assert engine.status()["status"] != "idle"  # the run was written


def test_start_refuses_a_driver_outside_the_whitelist(flow_dir, monkeypatch):
    _write(flow_dir, "leader-only", WORKER_ONLY.replace("Worker", "leader"))
    _driving_session(monkeypatch)
    _mesh(monkeypatch)
    with pytest.raises(CflowError, match="holds role 'worker'"):
        engine.start("leader-only")
    assert engine.status()["status"] == "idle"  # nothing was written


def test_start_refuses_a_blacklisted_driver(flow_dir, monkeypatch):
    _write(
        flow_dir, "no-workers", WORKER_ONLY.replace("whitelist", "blacklist")
    )
    _driving_session(monkeypatch)
    _mesh(monkeypatch)
    with pytest.raises(CflowError, match="may not drive"):
        engine.start("no-workers")


def test_start_without_a_mesh_identity_proceeds_and_says_so(flow_dir, monkeypatch):
    """The filter guards a fleet's division of labour; a standalone run has no
    fleet, so it starts — with the unenforced filter on the record."""
    _write(flow_dir, "worker-only", WORKER_ONLY)
    payload = engine.start("worker-only")  # no managed session, no mesh
    assert "could not be enforced" in payload["role_filter"]
    assert engine.status()["status"] != "idle"  # the run was written
    started = [e for e in state_mod.read_journal() if e["event"] == "started"]
    assert "could not be enforced" in started[0]["role_filter"]


def test_request_start_refuses_in_front_of_the_requester(flow_dir, monkeypatch):
    """A request the scope's agent could never start fails at the request."""
    _write(flow_dir, "leader-only", WORKER_ONLY.replace("Worker", "leader"))
    _driving_session(monkeypatch)
    _mesh(monkeypatch)
    with pytest.raises(CflowError, match="may not drive"):
        engine.request_start("leader-only", by="web")


# --------------------------------------------------------------------------- #
# the authoring skill
# --------------------------------------------------------------------------- #
def test_the_authoring_skill_only_shows_yaml_the_parser_accepts(tmp_path):
    """A skill that teaches a spelling the parser rejects is worse than none.

    So its examples are parsed rather than eyeballed — which is the whole
    reason the text lives in a module beside the parser instead of in a loose
    markdown file that nothing reads.
    """
    from claude_launcher.cflow import authoring

    path = authoring.write_skill(tmp_path / "skills")
    text = path.read_text(encoding="utf-8")
    assert path.name == "SKILL.md" and path.parent.name == "cflow-author"
    assert text.startswith("---\nname: cflow-author\n")
    assert "NOT for running one" in text  # it must not trigger on execution

    blocks = re.findall(r"```yaml\n(.*?)```", text, re.S)
    assert blocks, "the skill shows no YAML at all"
    for block in blocks:
        # The fragments are step definitions that route to steps they do not
        # define, so give those somewhere real to land.
        wf = model.parse(
            "steps:\n"
            + "".join(f"  {line}\n" for line in block.splitlines())
            + "  impl:\n    instructions: x\n"
            "  netverify:\n    instructions: x\n"
            "  review:\n    instructions: x\n"
        )
        assert wf.deprecations == [], f"deprecated spelling shown: {wf.deprecations}"


def test_the_authoring_skill_tells_the_author_to_write_a_description():
    """The field every bundled workflow carries and the skill never named.

    An author who is never told to write one ships a workflow that every
    picker can only offer as a bare name -- `cflow ls`, the dashboard's start
    panel, the spawn wizard's Workflow row all read this one field.
    """
    from claude_launcher.cflow import authoring

    text = " ".join(authoring.SKILL_MD.split())
    assert "`name` and `description`" in text
    # ...and what it is FOR, which is the part that decides how it is written
    assert "offered as a bare name" in text


def test_run_details_producers_request_markdown():
    """Both runtime context and authored instructions advertise the UI format."""
    from claude_launcher.cflow import authoring, install, mcp

    start = next(tool for tool in mcp.TOOLS if tool["name"] == "start")
    context = start["inputSchema"]["properties"]["context"]["description"]
    assert "Markdown" in context and "Run details" in context
    assert "`start` tool's `context` as Markdown" in install.SKILL_MD
    text = " ".join(authoring.SKILL_MD.split())
    assert "`description`, step `instructions`, and `select.prompt` as Markdown" in text
    assert "literal (`|`) blocks" in text


def test_the_authoring_skill_states_the_rule_it_exists_for():
    """The incentive rule is the one line here that prevents an incident."""
    from claude_launcher.cflow import authoring

    # Whitespace-normalized: the source is hard-wrapped prose, so a phrase
    # asserted against it must not also be asserting where the line broke.
    text = " ".join(authoring.SKILL_MD.split())
    assert "whose answer lets it skip work" in text
    # ...and the mechanics that make a delegation worth anything, since an
    # author who does not know them will design around them
    assert "descendants are candidates only where a group says `scope: descendant`" in text
    assert "never on one that grants authority" in text
    assert "never as an approval" in text  # what `otherwise: self` records
    assert "never receives the asking step's instructions" in text


# --------------------------------------------------------------------------- #
# The combined payload: this round's `digest` beside s198's `ask["wired"]`
# --------------------------------------------------------------------------- #
# Two rounds added a key to the same position payload, landed apart, and each
# was green on its own. Nothing drew them together -- the shape both changes
# write into is the shared surface, and a shared surface is not covered by two
# harnesses that each stub the other side away (claunch-1nqu).
def test_an_asks_own_keys_cannot_rename_the_step():
    """Adding a key to the payload must not change the step's id.

    The id names the *instructional content* of a position, and an agent
    answers one question with it: "do I already have this text?" If anything
    else in the payload fed the hash, then an ask that wired an edge would
    hand the same step a second id, and a session holding the first would
    conclude its copy was stale and pull text it already had.

    `step_digest` reads a named few keys rather than the payload it is handed,
    so this holds by construction. That is exactly why it is worth pinning:
    the cheap way to write that function is to hash the whole dict, it would
    have passed every test in this round, and it would break the moment any
    other round added a key.
    """
    payload = {
        "status": "step",
        "instructions": "do the thing",
        "done_when": "the thing is done",
        "verify": "run the checker",
    }
    alone = engine.step_digest(payload)
    assert alone  # a position with instructions has an id at all

    # ...now the same position, with an ask that wired an edge for itself.
    payload["ask"] = {
        "id": "ask-1",
        "kind": "branch",
        "asked": [{"handle": "rev1", "role": "reviewer"}],
        "wired": ["rev1"],
    }
    assert engine.step_digest(payload) == alone

    # The two keys are not siblings, so neither can shadow the other however
    # either round evolves: the id names the position, the wiring belongs to
    # the question opened at it.
    payload["digest"] = alone
    assert "wired" not in payload
    assert "digest" not in payload["ask"]

    # Both consumers -- the dashboard and `cflow status` -- read this over
    # JSON, so the combined shape has to survive the trip with both keys.
    round_tripped = json.loads(json.dumps(payload))
    assert round_tripped["digest"] == alone
    assert round_tripped["ask"]["wired"] == ["rev1"]


def test_an_orphan_keeps_the_reviewer_it_spawned_itself(monkeypatch):
    """The reciprocal case the exclusion must not break (claunch-u3hmg).

    An orphan losing its root/sibling standing must not lose what it made: a
    reviewer it spawned is still a *descendant*, and ``descendant`` is the one
    scope a run may staff itself. So an orphan worker with a live child
    reviewer still routes — while a root that never spawned one finds nobody
    and therefore spawns its own, which is the behaviour the user asked for
    (「리뷰어 세션 생성해서 초대하는게 맞았던 것 같아」).
    """
    orphaned = {
        "name": "fam",
        "members": [
            _member("rev-orphan", "rev-orphan", "reviewer", orphan_of="dead-lead"),
            _member("its-kid", "its-kid", "reviewer", parent="rev-orphan"),
            _member("op-root", "op-root", "worker"),
        ],
        "member_links": _links(("rev-orphan", "its-kid", True)),
    }
    _roster(monkeypatch, orphaned)
    mine = responders.pool(session="rev-orphan")
    assert mine.orphans == set()  # the pool drops the asking session itself
    assert mine.siblings == set()
    assert mine.descendants == {"its-kid"}
    hit, reason = mine.match(_candidate("reviewer", model.SCOPE_DESCENDANT))
    assert reason is None and [r.handle for r in hit] == ["its-kid"]

    # the operator's root has no reviewer beside it any more, so a
    # descendant-scoped group finds nothing and reviewer-ensure spawns one
    root = responders.pool(session="op-root")
    assert root.siblings == set() and root.roots == set()
    hit, reason = root.match(_candidate("reviewer", model.SCOPE_DESCENDANT))
    assert hit == [] and "no session op-root spawned" in reason
