"""The session rail's cflow v2 line (``GET /api/cflow2/rail``).

Each registered session whose own directory holds a v2 run under the session's own
name gets one entry, keyed by the session: the workflow, where the run stands
and -- the part the rail exists for -- whether a person owes it something
(``gated``) and what (``owed``). A user choice and a loop limit are owed; a
running task is not. Sessions without a run are left out, and an entry is
recomputed only when the run's state or chart file changed.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import executors, layers, runtime
from claude_launcher.cflow2 import store as cflow2_store
from claude_launcher.daemon import api as api_mod, cflow2_approve, cflow2_web, gate_registry
from claude_launcher.daemon.manager import ManagerError, SessionManager

PICK = """\
cflow: 2
name: pick
description: a user choice, then a bounded loop
nodes:
  a: {title: Step A, prompt: do a}
  b: {title: Step B, prompt: do b}
  c: {title: Step C, prompt: do c}
body:
  seq:
    - choose:
        prompt: which way?
        chooser: user
        options:
          left: {then: a}
          right: {then: b}
    - loop: {while: "true", max: 1, do: c}
"""

ASKME = """\
cflow: 2
name: askme
description: an ask nobody is routed to, so it falls to a person
nodes:
  a: {title: Step A, prompt: do a, ask: {prompt: "may I a?"}}
  b: {title: Step B, prompt: do b}
body:
  try: [a, b]
  catch:
    declined: b
"""


#: A brief ask (format ``pick``) whose options, recommendation and
#: require_reason come from the question the previous task wrote, not from
#: the rail's defaults; ``otherwise: human`` lets it fall to a person.
ASKBRIEF = """cflow: 2
name: askbrief
description: a brief ask with declared options that falls to a person
question_types:
  pick:
    description: pick one
    options: options
    recommendation: rec
    fields:
      problem: {type: text, required: true, label: problem}
      options:
        type: list
        required: true
        min: 2
        label: options
        item:
          name: {type: name, required: true, label: name}
          summary: {type: str, required: true, label: summary}
      rec: {type: ref, of: options, required: true, label: recommendation}
nodes:
  frame:
    title: Frame
    prompt: frame
    returns: {ok: {brief: "question:pick"}}
  pose:
    title: Pose
    prompt: pose
    ask: {brief: "${result['frame'].value.brief}", format: pick, require_reason: true,
          otherwise: human}
body: [frame, pose]
"""

#: An ask whose prompt is markdown (claunch-ns4kd): the card renders it, so
#: the rail must carry it unjoined.
ASKMD = """\
cflow: 2
name: askmd
description: an ask whose prompt is markdown
nodes:
  a:
    title: Step A
    prompt: do a
    ask:
      prompt: |
        ## 일감

        - `app.js:63882` 를 고친다
        - 목록은 목록으로 보인다
  b: {title: Step B, prompt: do b}
body:
  try: [a, b]
  catch:
    declined: b
"""

BRIEF = {
    "problem": "how wide?",
    "options": [{"name": "narrow", "summary": "keep it small"},
                {"name": "full", "summary": "cover everything"}],
    "rec": "NARROW",
}


#: A round that stops until the plan's decisions are taken (claunch-rzepk):
#: the wait's probe is the ``plan-waiting`` gate, which is what the rail
#: matches on. No runner is given in a test, so the probe answers "could not
#: tell" and the wait stays open, which is the state under test.
PLANWAIT = """\
cflow: 2
name: planwait
description: a round that stops until the plan owes the user nothing
nodes:
  a: {title: Step A, prompt: do a}
body:
  seq:
    - a
    - id: plan-wait-before-gate
      wait:
        probe: [claunch, gate, plan-waiting, --scope, start]
        poll: 30
        describe: plan 미결정이 해소되기를 기다린다
      on:
        undecidable: []
"""


#: The same gate before settlement (claunch-kjh99): no ``--scope`` on the
#: probe (its default counts closure items too) and a ``seconds`` deadline,
#: as improv-worker-v2's ``settle/closure-wait-timed`` declares it.
CLOSUREWAIT = """\
cflow: 2
name: closurewait
description: a settlement that waits a bounded time on the plan's closure
nodes:
  a: {title: Step A, prompt: do a}
body:
  seq:
    - a
    - id: closure-wait-timed
      wait:
        probe: [claunch, gate, plan-waiting, --notify]
        poll: 30
        seconds: 300
        describe: 계획 패널의 미결이 해소되기를 5분 기다린다
      on:
        timeout: []
        undecidable: []
"""


#: A stop button nobody has to press (claunch-hbmhk): the user choice races
#: the task loop under ``settle: race``, so the engine cancels the door the
#: moment the loop finishes. Every surface that drew it like a gate the run
#: was stopped on made the reader think a round was waiting on them.
RACEOPT = """\
cflow: 2
name: raceopt
description: an optional stop button racing a task loop
nodes:
  work: {title: Work, prompt: do work}
  skipped: {title: Skipped, prompt: record the skip}
body:
  concurrent:
    settle: race
    branches:
      tests:
        id: tests
        loop:
          while: "true"
          max: 3
          do: work
      gate:
        id: stop-gate
        choose:
          chooser: user
          prompt: stop the tests?
          options:
            skip: {then: skipped}
"""


@pytest.fixture
def proj(home, tmp_path, monkeypatch):
    d = tmp_path / "proj"
    v2 = d / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "pick.yaml").write_text(PICK, encoding="utf-8")
    (v2 / "askme.yaml").write_text(ASKME, encoding="utf-8")
    (v2 / "askbrief.yaml").write_text(ASKBRIEF, encoding="utf-8")
    (v2 / "askmd.yaml").write_text(ASKMD, encoding="utf-8")
    (v2 / "planwait.yaml").write_text(PLANWAIT, encoding="utf-8")
    (v2 / "closurewait.yaml").write_text(CLOSUREWAIT, encoding="utf-8")
    (v2 / "raceopt.yaml").write_text(RACEOPT, encoding="utf-8")
    monkeypatch.setattr(layers, "package_dir", lambda: tmp_path / "no-package-v2")
    monkeypatch.setattr(cflow2_web, "_RAIL", {})
    monkeypatch.setattr(cflow2_web, "_RAIL_LIGHT", set())
    monkeypatch.setattr(cflow2_web, "_RAIL_OWED", {})
    monkeypatch.setattr(cflow2_web, "_RAIL_OWED_STATS",
                        {"filled_at": None, "drained_at": None, "peak": 0,
                         "polls": 0, "added": 0})
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.chdir(d)
    return d


def _rail(cwd, *names):
    return cflow2_web.rail_entries([(n, cwd) for n in names])


TYPED = """\
cflow: 2
name: typed
description: declares start inputs
inputs:
  goal: {type: text, default: ""}
  relation: {type: enum, choices: [stacked, independent], default: stacked}
  max_rounds: {type: int, required: false}
  scope: {type: list, default: []}
nodes:
  w: {title: W, prompt: work}
body: w
"""


def test_rail_entry_carries_the_start_inputs(proj):
    """``inputs`` (claunch-76iqh): the values the run was launched with, so
    "Spawn same setup" can seed a child's form from the rail row instead of
    the schema defaults."""
    cwd = str(proj)
    v2 = proj / ".claunch" / "workflows" / "v2"
    (v2 / "typed.yaml").write_text(TYPED, encoding="utf-8")
    runtime.start(layers.load("typed", cwd), cwd=cwd, scope="s1", caps={},
                  inputs={"goal": "carry the variables", "relation": "stacked",
                          "max_rounds": 5, "scope": ["src/a"]})
    r = _rail(cwd, "s1")["s1"]
    assert r["inputs"]["goal"] == "carry the variables"
    assert r["inputs"]["relation"] == "stacked"
    assert r["inputs"]["max_rounds"] == 5
    assert r["inputs"]["scope"] == ["src/a"]

    # A run started with nothing left out comes back as its schema default,
    # not as an absent key -- the child's box shows where the value stands.
    runtime.start(layers.load("typed", cwd), cwd=cwd, scope="s2", caps={})
    r = _rail(cwd, "s2")["s2"]
    assert r["inputs"]["relation"] == "stacked" and r["inputs"]["scope"] == []

    # A workflow that declares no inputs carries none.
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s3", caps={})
    assert _rail(cwd, "s3")["s3"]["inputs"] is None


def test_rail_entry_follows_the_run_and_flags_what_a_person_owes(proj):
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})

    rows = _rail(cwd, "s1", "s2")
    assert set(rows) == {"s1"}  # s2 has no run here
    r = rows["s1"]
    assert r["workflow"] == "pick" and r["status"] == "running"
    assert r["scope"] == "s1@main" and r["cwd"] == str(runtime.RunStore(cwd, "s1").cwd)
    assert r["gated"] is True and len(r["owed"]) == 1
    assert r["owed"][0].startswith("choose: ")
    # A choice the run is stopped on is the blocking half, and nothing else
    # is optional here (claunch-hbmhk).
    assert r["blocking"] is True and r["optional"] == []

    runtime.select(None, "left", cwd=cwd, scope="s1", caller=runtime.CALLER_USER)
    r = _rail(cwd, "s1")["s1"]
    assert r["gated"] is False and r["owed"] == []
    assert r["current"] == ["Step A"]

    task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
    runtime.report(task, cwd=cwd, scope="s1")
    task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
    runtime.report(task, cwd=cwd, scope="s1")
    r = _rail(cwd, "s1")["s1"]
    assert r["status"] == "waiting_approval"
    assert r["gated"] is True
    assert any(o.startswith("loop_limit: ") for o in r["owed"])


def test_rail_entry_keeps_an_optional_choice_out_of_what_blocks_the_run(proj):
    """A choice the run is not stopped on is still the person's, and is not
    ``owed`` (claunch-hbmhk).

    ``test-continue-gate`` races the targeted-test loop under ``settle: race``
    (as ``test-skip-gate`` did until claunch-az237.8.1; the fixture keeps
    that shape as ``stop-gate``):
    the engine cancels the door when the loop finishes, so leaving it alone
    costs nothing. The rail used to carry it in ``owed``, which made the row
    amber and the card say "waits on your pick" -- true of no moment of that
    run. It stays answerable (``gated``, and its ``answers`` entry with the
    press), it just does not read as a stop."""
    cwd = str(proj)
    runtime.start(layers.load("raceopt", cwd), cwd=cwd, scope="s1", caps={})

    r = _rail(cwd, "s1")["s1"]
    assert r["status"] == "running"
    assert r["gated"] is True        # the person can still answer it
    assert r["blocking"] is False    # ... and the run is not held on it
    assert r["owed"] == []
    assert r["optional"] == ["optional: stop-gate"]
    [answer] = r["answers"]
    assert answer["kind"] == "choose" and answer["instance"]
    assert answer["optional"] is True
    assert [o["name"] for o in answer["options"]] == ["skip"]

    # Taking the door does what the engine always did with it: the skip
    # branch runs and, once it finishes, the racing loop is cancelled.
    runtime.select(None, "skip", cwd=cwd, scope="s1", caller=runtime.CALLER_USER)
    r = _rail(cwd, "s1")["s1"]
    assert r["gated"] is False and r["blocking"] is False
    assert r["owed"] == [] and r["optional"] == []
    skip = [t for t in runtime.status(cwd=cwd, scope="s1")["tasks"]
            if t["label"] == "skipped"]
    runtime.report(skip[0]["instance"], cwd=cwd, scope="s1")
    r = _rail(cwd, "s1")["s1"]
    # The skip branch settled the race, so the loop -- still running its
    # task -- was cancelled: the run is over, and no work task is left.
    assert r["current"] == []
    assert r["status"] == "done"


def test_rail_entry_flags_a_run_stopped_on_the_plan_gate(proj):
    """A wait on the plan-waiting gate is owed to a person (claunch-rzepk).

    The round is stopped until the user decides in the plan panel, and no
    route on the run page releases it. Without the entry the rail shows the
    session as ungated and the dashboard raises no card, so the person never
    learns that a round is waiting on a panel they have not opened."""
    cwd = str(proj)
    runtime.start(layers.load("planwait", cwd), cwd=cwd, scope="s1", caps={})
    # Step A completes; the sequence then enters the wait.
    task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
    runtime.report(task, cwd=cwd, scope="s1")

    r = _rail(cwd, "s1")["s1"]
    assert r["gated"] is True
    assert "plan: plan-wait-before-gate" in r["owed"]
    [answer] = r["answers"]
    assert answer["kind"] == "plan-wait"
    assert answer["instance"] and answer["label"] == "plan"
    # The work-start gate (``--scope start``) keeps the words it had, and a
    # wait with no ``seconds`` has no clock to show (claunch-kjh99).
    assert answer["gate"] == "start"
    assert "closes_at" not in answer
    assert answer["prompt"] == "plan 미결정이 해소되기를 기다린다"

    # The gate passes: the same wait node is no longer a plan wait, so it is
    # not owed. Matched on the probe, not the id.
    assert cflow2_web._is_plan_wait({"probe": ["claunch", "gate", "landed-check"]}) is False
    assert cflow2_web._is_plan_wait(
        {"probe": "claunch gate plan-waiting --json"}) is True


def test_rail_entry_tells_the_closure_gate_from_the_start_gate(proj):
    """The plan gate before settlement is not labelled as the work-start
    gate (claunch-kjh99), and carries its deadline (claunch-kjh99.1).

    Both waits poll ``claunch gate plan-waiting`` and both used to ride the
    rail as ``label: plan``, so the strip read ``plan — plan-wait`` while the
    timer line read ``settle/closure-wait-timed``. The probe's ``--scope``
    tells them apart; ``kind`` stays ``plan-wait`` because the card's
    behaviour (open the plan pane, no press) is the same for both."""
    cwd = str(proj)
    runtime.start(layers.load("closurewait", cwd), cwd=cwd, scope="s1", caps={})
    task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
    runtime.report(task, cwd=cwd, scope="s1")

    [wait] = runtime.status(cwd=cwd, scope="s1", tick=False)["waits"]
    r = _rail(cwd, "s1")["s1"]
    assert r["gated"] is True
    assert "plan: closure-wait-timed" in r["owed"]
    [answer] = r["answers"]
    assert answer["kind"] == "plan-wait"
    assert answer["label"] == "closure" and answer["gate"] == "closure"
    # The wait's own deadline, as epoch seconds: what the card counts down to.
    assert answer["closes_at"] == pytest.approx(float(wait["due"]))
    assert answer["closes_at"] > 0

    gate = cflow2_web._plan_wait_gate
    assert gate({"probe": ["claunch", "gate", "plan-waiting", "--notify"]}) == "closure"
    assert gate({"probe": "claunch gate plan-waiting --scope settle"}) == "closure"
    assert gate({"probe": "claunch gate plan-waiting --scope start --notify"}) == "start"
    assert gate({"probe": ["claunch", "gate", "plan-waiting", "--scope=start"]}) == "start"


def test_rail_entry_carries_the_run_clocks(proj, monkeypatch):
    """``started``/``updated``/``entered_at`` (claunch-c2emv): the Chart page
    reads them to tell a run that is still moving from one that has sat in
    the same task, which ``current`` alone cannot show.

    The stamps are handed in rather than read from the wall clock. ``r.now``
    is ``time.time()`` (``runtime.RunState.now``), so a clock that steps back
    between the two moves below stamps the second instance *before* the
    first and ``entered_at > first`` fails on a run that did nothing wrong
    (claunch-6hv7n; observed once in a gate run and not reproduced since).
    The assertion is about the rail carrying the run's own stamps, not about
    the machine's clock behaving, so the test supplies them: ``start`` and
    ``select`` both take ``now``.
    """
    cwd = str(proj)
    # ``updated`` is the store's own stamp (``store.utcnow``, wall clock cut to
    # seconds), so it is set here as well: one second per reading. A host
    # step back of 0.55-0.61 s (claunch-gkdp7) across a second boundary
    # stamped the second commit a second before the first.
    readings = []

    def set_utcnow():
        readings.append(f"2026-11-27T05:00:{len(readings):02d}+00:00")
        return readings[-1]

    monkeypatch.setattr(cflow2_store, "utcnow", set_utcnow)
    t0 = 1_792_930_095.2870767
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={}, now=t0)
    r = _rail(cwd, "s1")["s1"]
    state = runtime.RunStore(cwd, "s1").load_state()
    (active,) = state["active"]
    assert r["started"] == state["started"]
    assert r["updated"] == state["updated"]
    assert r["entered_at"] == pytest.approx(state["inst"][active]["entered_at"])
    # The rail reports the stamp the run was given, not one it read itself.
    assert r["entered_at"] == pytest.approx(t0)
    first = r["entered_at"]

    # Moving the run into a task replaces the active instance, so the stamp
    # moves with it -- that is what "still moving" means to the chart. The
    # second stamp is later than the first by construction, which is the
    # property the chart depends on.
    later = t0 + 0.4002784
    runtime.select(None, "left", cwd=cwd, scope="s1", caller=runtime.CALLER_USER, now=later)
    r = _rail(cwd, "s1")["s1"]
    assert r["current"] == ["Step A"]
    assert r["entered_at"] == pytest.approx(later)
    assert r["entered_at"] > first
    moved = runtime.RunStore(cwd, "s1").load_state()
    assert r["updated"] == moved["updated"]
    assert r["updated"] > state["updated"]
    assert {state["updated"], moved["updated"]} <= set(readings)

    # A run that cannot be read still answers with the clock keys, as None,
    # so a client never has to tell "absent" from "no clock".
    def boom(self):
        raise RuntimeError("damaged slot")

    monkeypatch.setattr(cflow2_web.store2.RunStore, "load_state", boom)
    err = cflow2_web.rail_entry(cwd, "s1")
    assert err["status"] == "error"
    assert err["started"] is None and err["updated"] is None and err["entered_at"] is None


LOOPY = """\
cflow: 2
name: loopy
description: one task repeated by a while loop the run drives itself
nodes:
  a: {title: Step A, prompt: do a}
body:
  loop: {while: "$visits.a == null or $visits.a < 3", max: 10, do: a, rounds: true}
"""

#: The same shape without the declaration (claunch-oxmso.1). A loop is not a
#: round because of where it sits in the tree; only ``rounds: true`` says so.
PLAIN_LOOPY = """\
cflow: 2
name: plain-loopy
description: a while loop the definition did not mark as rounds
nodes:
  a: {title: Step A, prompt: do a}
body:
  loop: {while: "$visits.a == null or $visits.a < 3", max: 10, do: a}
"""

RECURRING = """\
cflow: 2
name: recurring
description: a workflow that ends its run each round
recur: true
nodes:
  a: {title: Step A, prompt: do a}
body: a
"""


def test_rail_entry_shows_the_round_the_run_is_in(proj):
    """``round_now`` (claunch-oxmso): a workflow that does not recur runs its
    rounds as iterations of a loop inside the same run, so ``state["round"]``
    stays 1 and the rail used to name round 1 for a run on its third.

    The display value is the loop iteration while the loop is live, the run
    round for a recurring workflow, and absent -- not invented -- when there
    is no loop to read (the run has left it). ``round`` keeps its meaning.
    The loop has to be the one the definition declared ``rounds: true``
    (claunch-oxmso.1): test_rail_entry_does_not_count_a_loop_it_did_not_mark
    covers the other direction.
    """
    cwd = str(proj)
    v2 = proj / ".claunch" / "workflows" / "v2"
    (v2 / "loopy.yaml").write_text(LOOPY, encoding="utf-8")
    (v2 / "recurring.yaml").write_text(RECURRING, encoding="utf-8")

    runtime.start(layers.load("loopy", cwd), cwd=cwd, scope="s1", caps={})
    r = _rail(cwd, "s1")["s1"]
    assert (r["round"], r["round_now"]) == (1, 1)
    for _ in range(2):
        task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s1")
    r = _rail(cwd, "s1")["s1"]
    assert r["round"] == 1 and r["round_now"] == 3
    # The same value on the payload the driver and the run page read.
    assert runtime.status(cwd=cwd, scope="s1")["round_now"] == 3

    # The third report satisfies the guard, so the loop (and the run) ends.
    # Nothing is live to read a round from: the rail says null and the driver
    # payload leaves the key out rather than showing a number that would be
    # wrong.
    task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
    runtime.report(task, cwd=cwd, scope="s1")
    r = _rail(cwd, "s1")["s1"]
    assert r["status"] == "done" and r["round_now"] is None
    assert "round_now" not in runtime.status(cwd=cwd, scope="s1")

    # A recurring workflow counts its round per run; the display value is
    # that same number, so nothing about recur changes.
    runtime.start(layers.load("recurring", cwd), cwd=cwd, scope="s2", caps={})
    r = _rail(cwd, "s2")["s2"]
    assert (r["round"], r["round_now"]) == (1, 1)
    assert runtime.status(cwd=cwd, scope="s2")["round_now"] == 1


def test_rail_entry_does_not_count_a_loop_it_did_not_mark(proj):
    """The other direction of ``round_now`` (claunch-oxmso.1): a live while
    loop is not a round just because it is the outermost loop.

    The first rule here was "the outermost live while/until loop", so
    ``operator-v2``'s ``service`` loop -- which only polls ``claunch operators
    watch`` -- made a session's rail report its polling passes as rounds.
    A loop counts only when the definition marks it ``rounds: true``; an
    unmarked one leaves the display on the slot's ``round``.
    """
    cwd = str(proj)
    v2 = proj / ".claunch" / "workflows" / "v2"
    (v2 / "plain-loopy.yaml").write_text(PLAIN_LOOPY, encoding="utf-8")

    runtime.start(layers.load("plain-loopy", cwd), cwd=cwd, scope="s3", caps={})
    r = _rail(cwd, "s3")["s3"]
    assert r["status"] == "running" and r["round"] == 1
    assert r["round_now"] is None
    assert "round_now" not in runtime.status(cwd=cwd, scope="s3")
    # ...and it stays absent as the loop turns: this is not "absent until the
    # second iteration" but "never a round".
    for _ in range(2):
        task = runtime.status(cwd=cwd, scope="s3")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s3")
    r = _rail(cwd, "s3")["s3"]
    assert r["status"] == "running" and (r["round"], r["round_now"]) == (1, None)


def test_rail_answers_carry_when_each_gate_opened(proj):
    """``opened_at`` (claunch-l9znm.1): every owed item the run can date
    carries the epoch second at which the run started waiting on a person.

    The dashboard's notice counts a gate card's age from this instead of from
    when that browser first saw the card, so a request that has stood an hour
    says so the first time someone opens the page, and a card whose history
    row is written again reads the same age rather than restarting at 0s.
    Epoch seconds, not the ISO string the state stores, so the page never
    parses one; a kind the run cannot date carries no field at all and the
    card falls back to its arrival.

    The stamps are handed in rather than read from the wall clock
    (claunch-6l6tq.1, the same move claunch-6hv7n made for ``entered_at``):
    ``r.now`` is ``time.time()``, and comparing it with a ``time.time()``
    the test read itself fails whenever the machine's clock steps back
    between the two reads -- observed once under load, the loop limit
    stamped 0.61 s before the test's own start. Each move here gets its own
    ``now``, so the assertion can name which move's stamp each gate carries
    instead of only bounding it from below.
    """
    cwd = str(proj)
    t0 = 1_795_674_134.9238002
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={}, now=t0)

    # A user choice: stamped when the node was entered, i.e. by the start.
    (c,) = _rail(cwd, "s1")["s1"]["answers"]
    assert c["kind"] == "choose"
    assert isinstance(c["opened_at"], float) and c["opened_at"] == pytest.approx(t0)

    runtime.select(c["instance"], "left", cwd=cwd, scope="s1", caller=runtime.CALLER_USER,
                   now=t0 + 1)
    moves = [t0 + 2, t0 + 3]
    for at in moves:
        task = runtime.status(cwd=cwd, scope="s1", now=at)["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s1", now=at)
    (lim,) = _rail(cwd, "s1")["s1"]["answers"]
    assert lim["kind"] == "loop_limit"
    # Stamped by the report that ran the loop into its max -- the last move
    # -- and by none of the earlier ones.
    assert isinstance(lim["opened_at"], float) and lim["opened_at"] == pytest.approx(moves[-1])
    # It is the moment the run started waiting, not the poll that read it: a
    # second poll a moment later must report the same stamp.
    assert _rail(cwd, "s1")["s1"]["answers"][0]["opened_at"] == lim["opened_at"]


def test_rail_ask_carries_the_stamp_the_run_opened_it_with(proj):
    """An ask's own ``opened_at`` (claunch-l9znm.1) is the run's record of
    when it opened, carried through to the rail unchanged; a run whose state
    predates the stamp has none, and the rail leaves the field out rather
    than inventing one."""
    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope="s1", caps={})
        (a,) = _rail(cwd, "s1")["s1"]["answers"]
        assert a["kind"] == "ask" and isinstance(a["opened_at"], float)

        st = runtime.RunStore(cwd, "s1")
        state = st.load_state()
        (rec,) = state["asks"].values()
        assert a["opened_at"] == pytest.approx(rec["opened_at"])
        # A state written before the field existed.
        del rec["opened_at"]
        st.save_state(state)
        cflow2_web._RAIL.clear()      # the row is cached per run file
        (a2,) = _rail(cwd, "s1")["s1"]["answers"]
        assert "opened_at" not in a2
    finally:
        executors.register(None)


CRITERIA_ASK = """\
cflow: 2
name: critask
description: an ask that declares the criteria of its own notice
nodes:
  a:
    title: Step A
    prompt: do a
    ask: {prompt: "may I a?", criteria: [deferrable], otherwise: human}
  b: {title: Step B, prompt: do b}
body:
  try: [a, b]
  catch:
    declined: b
"""


def test_ask_criteria_reaches_the_status_the_rail_and_the_nudge(proj):
    """A step's ``ask.criteria`` (thread th-3b3470) is carried on three hops,
    and each one is asserted here because a dashboard that loses any of them
    folds the wrong requests and nothing else fails: the run's ask record and
    the status payload built from it (``_open_ask``/``_describe_ask``), the
    rail's answer row (``cflow2_web._rail_answers``), and the gate row the
    dashboard draws (``flow_nudge.v2_gates``).

    s1389-rev's review of fc2aeb22 deleted each hop in turn and the 104-module
    sweep stayed green -- the declaration was tested, the transport was not."""
    from claude_launcher.daemon import flow_nudge

    executors.register(None)
    cwd = str(proj)
    v2 = proj / ".claunch" / "workflows" / "v2"
    (v2 / "critask.yaml").write_text(CRITERIA_ASK, encoding="utf-8")
    try:
        runtime.start(layers.load("critask", cwd), cwd=cwd, scope="s1", caps={})

        # Hop 1: the record _open_ask wrote, and what _describe_ask makes of it.
        state = runtime.RunStore(cwd, "s1").load_state()
        (rec,) = state["asks"].values()
        assert rec["criteria"] == ["deferrable"]
        (ask,) = runtime.status(cwd=cwd, scope="s1")["asks"]
        assert ask["criteria"] == ["deferrable"]

        # Hop 2: the rail's answer row.
        (ans,) = _rail(cwd, "s1")["s1"]["answers"]
        assert ans["kind"] == "ask" and ans["criteria"] == ["deferrable"]

        # Hop 3: the gate row the dashboard draws it from.
        (gate,) = flow_nudge.v2_gates(_rail(cwd, "s1")["s1"])
        assert gate["kind"] == "ask" and gate["criteria"] == ["deferrable"]
    finally:
        executors.register(None)


CRITERIA_CHOOSE = """\
cflow: 2
name: critchoose
description: a user choice that says where its own notice belongs
nodes:
  a: {title: Step A, prompt: do a}
  b: {title: Step B, prompt: do b}
body:
  seq:
    - choose:
        prompt: skip the tests?
        chooser: user
        criteria: [history-only]
        options:
          skip: {then: a}
          keep: {then: b}
"""


def test_choice_criteria_reaches_the_status_the_rail_and_the_nudge(proj):
    """``choose.criteria`` (claunch-o1ubj) is the ask's vocabulary applied to
    a choice a person takes: the step says where its notice belongs
    (``history-only``, ``silent``) and the dashboard acts on it. The same
    three hops are asserted as for an ask -- the status payload, the rail's
    answer row and the gate row -- because a word that reaches only the
    chart changes nothing on the page."""
    from claude_launcher.daemon import flow_nudge

    executors.register(None)
    cwd = str(proj)
    v2 = proj / ".claunch" / "workflows" / "v2"
    (v2 / "critchoose.yaml").write_text(CRITERIA_CHOOSE, encoding="utf-8")
    try:
        runtime.start(layers.load("critchoose", cwd), cwd=cwd, scope="s1", caps={})

        # Hop 1: the status payload the run page and the rail read.
        (choice,) = runtime.status(cwd=cwd, scope="s1")["choices"]
        assert choice["chooser"] == "user"
        assert choice["criteria"] == ["history-only"]

        # Hop 2: the rail's answer row.
        (ans,) = _rail(cwd, "s1")["s1"]["answers"]
        assert ans["kind"] == "choose" and ans["criteria"] == ["history-only"]

        # Hop 3: the gate row the dashboard draws it from.
        (gate,) = flow_nudge.v2_gates(_rail(cwd, "s1")["s1"])
        assert gate["kind"] == "choose" and gate["criteria"] == ["history-only"]
    finally:
        executors.register(None)


def test_rail_answers_carry_what_the_terminal_strip_posts(proj):
    """``answers`` (claunch-bpziz): each owed item with the instance and
    options the run page posts, so the terminal strip's press -- the same
    body -- moves the run."""
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})

    (a,) = _rail(cwd, "s1")["s1"]["answers"]
    assert a["kind"] == "choose" and a["prompt"] == "which way?"
    assert [o["name"] for o in a["options"]] == ["left", "right"]
    assert a["require_reason"] is False
    runtime.select(a["instance"], "left", cwd=cwd, scope="s1", caller=runtime.CALLER_USER)
    assert _rail(cwd, "s1")["s1"]["answers"] == []

    for _ in range(2):
        task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s1")
    (lim,) = _rail(cwd, "s1")["s1"]["answers"]
    assert lim["kind"] == "loop_limit" and lim["max"] == 1
    runtime.extend_loop(lim["instance"], 0, stop=True, cwd=cwd, scope="s1")
    r = _rail(cwd, "s1")["s1"]
    assert r["gated"] is False and r["answers"] == []


@pytest.mark.parametrize("decision, then", [("approve", "Step A"), ("decline", "Step B")])
def test_rail_ask_answer_names_the_instance_the_approve_handler_takes(
        proj, decision, then):
    """The ``ask`` answer (claunch-uebgg): an ask that fell to a person
    rides the rail with its instance, question and the default
    approve/decline presses, and the strip's body -- ``node`` = that
    instance, ``decision`` = the pressed option -- moves the run through the
    same handler as ``/api/cflow2/approve``."""
    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope="s1", caps={})
        r = _rail(cwd, "s1")["s1"]
        assert r["status"] == "waiting_approval" and r["gated"] is True
        (a,) = r["answers"]
        assert a["kind"] == "ask" and a["prompt"] == "may I a?"
        assert a["instance"] and a["label"] == "a"
        assert [o["name"] for o in a["options"]] == [runtime.ASK_APPROVE, runtime.ASK_DECLINE]
        assert a["require_reason"] is False and a["recommended"] is None

        cflow2_approve.approve(r["cwd"], r["scope"],
                               {"node": a["instance"], "decision": decision, "reason": ""},
                               nudge_fn=lambda *x: None)
        r = _rail(cwd, "s1")["s1"]
        assert r["gated"] is False and r["answers"] == []
        assert r["status"] == "running" and r["current"] == [then]
    finally:
        executors.register(None)



URGENT = """\
cflow: 2
name: urgent
description: an urgent ask routed to a reviewer first, then a plain ask
nodes:
  a: {title: Step A, prompt: do a,
      ask: {prompt: "start now?", urgent: true, from: [{role: reviewer}]}}
  b: {title: Step B, prompt: do b, ask: {prompt: "may I b?"}}
body: [a, b]
"""


def test_rail_urgent_asks_follow_an_urgent_ask_until_it_is_answered(proj, monkeypatch):
    """``urgent_asks`` (claunch-x76l8.1): the run's ``urgent: true`` asks,
    open and settled, so the dashboard puts one on its notification channel
    only while its resolution is ``human`` and records how it ended. A plain
    ask never appears there, and its rail answer stays unflagged."""
    executors.register(None)
    cwd = str(proj)
    v2 = proj / ".claunch" / "workflows" / "v2"
    (v2 / "urgent.yaml").write_text(URGENT, encoding="utf-8")
    try:
        runtime.start(layers.load("urgent", cwd), cwd=cwd, scope="s1", caps={})
        r = _rail(cwd, "s1")["s1"]
        (u,) = r["urgent_asks"]
        # still routed to the reviewer role: not the person's yet, and the
        # rail owes nothing -- the dashboard leaves it alone
        assert u["status"] == "open" and u["resolution"] != "human"
        assert u["label"] == "a" and r["answers"] == []

        st = runtime.RunStore(cwd, "s1")
        state = st.load_state()
        state["asks"][u["id"]]["resolution"] = runtime.RES_HUMAN
        for ap in state["approvals"]:
            ap["resolution"] = runtime.RES_HUMAN
        state["status"] = runtime.ST_WAITING
        st.save_state(state)
        r = _rail(cwd, "s1")["s1"]
        (u,) = r["urgent_asks"]
        assert u["resolution"] == "human"
        (a,) = r["answers"]
        assert a["kind"] == "ask" and a["ask"] == u["id"] and a["urgent"] is True

        cflow2_approve.approve(r["cwd"], r["scope"],
                               {"node": a["instance"], "decision": "approve", "reason": ""},
                               nudge_fn=lambda *x: None)
        r = _rail(cwd, "s1")["s1"]
        (u,) = r["urgent_asks"]
        assert u["status"] == "answered" and u["decision"] == "approve" and u["by"]

        task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s1")
        r = _rail(cwd, "s1")["s1"]
        assert [x["id"] for x in r["urgent_asks"]] == [u["id"]]  # b is not urgent
        (b,) = r["answers"]
        assert b["kind"] == "ask" and b["urgent"] is False
    finally:
        executors.register(None)


def test_rail_ask_answer_carries_the_briefs_options_recommendation_and_reason(proj):
    """The ask answer maps what the question declares (claunch-uebgg review):
    the brief's option names, its recommendation (read from the nested
    ``question``) and ``require_reason`` -- and the strip's body with a
    reason moves the run on the picked option."""
    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("askbrief", cwd), cwd=cwd, scope="s1", caps={})
        task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
        runtime.report(task, value={"brief": BRIEF}, cwd=cwd, scope="s1")
        r = _rail(cwd, "s1")["s1"]
        assert r["gated"] is True
        (a,) = r["answers"]
        assert a["kind"] == "ask" and a["label"] == "pose"
        names = [o["name"] for o in a["options"]]
        assert names[:2] == ["narrow", "full"]
        assert runtime.ASK_APPROVE not in names
        assert a["require_reason"] is True
        assert a["recommended"] == "narrow"

        cflow2_approve.approve(r["cwd"], r["scope"],
                               {"node": a["instance"], "decision": "full",
                                "reason": "the whole surface"},
                               nudge_fn=lambda *x: None)
        st = runtime.RunStore(cwd, "s1").load_state()
        assert st["result"]["pose"]["value"]["decision"] == "full"
        assert _rail(cwd, "s1")["s1"]["answers"] == []
    finally:
        executors.register(None)

def test_rail_prompt_is_one_bounded_line():
    flat = cflow2_web._rail_prompt("a\n  b\tc")
    assert flat == "a b c"
    long = cflow2_web._rail_prompt("x" * 1000)
    assert len(long) == cflow2_web.RAIL_PROMPT_MAX and long.endswith("…")


def test_rail_prompt_takes_markdown_markers_off():
    """The terminal strip and the operator gate draw `prompt` as plain text,
    so the markdown a card renders has to reach them as prose
    (claunch-ns4kd.1, claunch-edhbu). Every marker below is one the v2 ask
    prompts use."""
    text = "\n".join([
        "## 일감",
        "",
        "- `app.js:63882` 를 고친다",
        "- **굵게** 와 *기울임*",
        "1. 순서 있는 목록",
        "> 인용",
        "```",
        "const x = 1;",
        "```",
        "---",
        "[문서](https://example.test/x) 와 ![그림](https://example.test/i.png)",
        "***굵게기울임***",
        "| 왼쪽 | 오른쪽 |",
        "| --- | --- |",
        "| 1 | 2 |",
        "~~지운 글~~ 와 H~2~O",
    ])
    flat = cflow2_web._rail_prompt(text)
    for marker in ("##", "**", "```", "> ", "[", "](", "![", "~~", "|", "~"):
        assert marker not in flat, (marker, flat)
    assert flat.startswith("일감 app.js:63882")
    assert "const x = 1;" in flat
    assert "문서 와 그림" in flat
    assert "굵게기울임" in flat
    assert "왼쪽 오른쪽 1 2" in flat
    assert "지운 글 와 H2O" in flat
    assert "\n" not in flat
    # Exactly — the paired-marker rule alone would leave "*굵게기울임*", which
    # the marker loop above cannot see (no "**" survives in the flattened line).
    assert cflow2_web._rail_prompt("***굵게기울임***") == "굵게기울임"
    assert cflow2_web._rail_prompt("___굵게기울임___") == "굵게기울임"
    assert cflow2_web._rail_prompt("~~지운 글~~") == "지운 글"
    assert cflow2_web._rail_prompt("H~2~O") == "H2O"
    # A one-column table's delimiter row has a single cell (claunch-edhbu.1).
    # The two-cell form above would pass even if only the multi-cell
    # delimiter matched, so each shape is asserted exactly.
    assert cflow2_web._rail_prompt("| a |\n|---|\n| 1 |") == "a 1"
    assert cflow2_web._rail_prompt("| a |\n| :---: |\n| 1 |") == "a 1"
    assert cflow2_web._rail_prompt("| a | b |\n|---|---|\n| 1 | 2 |") == "a b 1 2"


def test_rail_prompt_leaves_text_that_only_looks_like_markdown():
    """A file name, a date, arithmetic, a path and a stray pipe are not
    markers: only what a line can be recognised by is matched, and only at
    its start (claunch-ns4kd.1, claunch-edhbu)."""
    text = "a_b_c 2*3 2026-11-02 x #12"
    assert cflow2_web._rail_prompt(text) == text
    assert cflow2_web._rail_prompt("2026. 11. 2. 회의") == "2026. 11. 2. 회의"
    assert cflow2_web._rail_prompt("~/.config/claunch 경로") == "~/.config/claunch 경로"
    assert cflow2_web._rail_prompt("10~20개 범위") == "10~20개 범위"
    assert cflow2_web._rail_prompt("a | b 중 하나") == "a | b 중 하나"


def test_rail_markdown_keeps_the_line_structure_and_is_bounded():
    """``prompt_md`` (claunch-ns4kd) is the same question with its lines
    kept: the dashboard's ask card renders it as markdown, so joining its
    lines — what ``_rail_prompt`` does for the one-line strip — would hand
    the card a paragraph where the ask wrote a heading and a list."""
    assert (cflow2_web._rail_markdown("## 계획\n\n- 하나  \n- 둘\n")
            == "## 계획\n\n- 하나\n- 둘")
    assert cflow2_web._rail_markdown("\r\n하나\r\n둘\r\n") == "하나\n둘"
    long = cflow2_web._rail_markdown("x" * 5000)
    assert len(long) == cflow2_web.RAIL_PROMPT_MD_MAX and long.endswith("…")
    assert cflow2_web.RAIL_PROMPT_MD_MAX > cflow2_web.RAIL_PROMPT_MAX


def test_rail_ask_carries_the_prompt_as_the_ask_wrote_it(proj):
    """The ask answer carries the markdown beside the one-line prompt: the
    card draws ``prompt_md`` (unchanged lines), the terminal strip keeps
    reading ``prompt`` (one line, bounded, markers off) — claunch-ns4kd,
    claunch-ns4kd.1."""
    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("askmd", cwd), cwd=cwd, scope="s1", caps={})
        (a,) = _rail(cwd, "s1")["s1"]["answers"]
        assert a["kind"] == "ask"
        assert a["prompt_md"] == ("## 일감\n\n- `app.js:63882` 를 고친다\n"
                                  "- 목록은 목록으로 보인다")
        assert "\n" not in a["prompt"]
        for marker in ("##", "`"):
            assert marker not in a["prompt"], a["prompt"]
        assert a["prompt"] == "일감 app.js:63882 를 고친다 목록은 목록으로 보인다"
        assert len(a["prompt"]) <= cflow2_web.RAIL_PROMPT_MAX
    finally:
        executors.register(None)


def test_rail_entry_is_recomputed_only_when_the_run_files_change(proj, monkeypatch):
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})
    calls = []
    real = cflow2_web.rail_entry
    monkeypatch.setattr(cflow2_web, "rail_entry",
                        lambda c, s: calls.append(s) or real(c, s))
    first = _rail(cwd, "s1")
    assert _rail(cwd, "s1") == first and calls == ["s1"]
    runtime.select(None, "left", cwd=cwd, scope="s1", caller=runtime.CALLER_USER)
    assert _rail(cwd, "s1")["s1"]["gated"] is False and calls == ["s1", "s1"]


@pytest.mark.parametrize("markers", [
    {"exited": False},
    {"exited": True},
    {"exited": True, "held_at": "2026-10-12T00:00:00+00:00"},
    {"exited": True, "paused_at": "2026-10-12T00:00:00+00:00"},
    {"exited": True, "archived_at": "2026-10-12T00:00:00+00:00"},
], ids=["live", "killed", "hold", "paused", "archived"])
def test_rail_endpoint_keys_entries_by_registered_session(proj, monkeypatch, markers):
    from aiohttp.test_utils import TestClient, TestServer

    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})
    sessions = [SimpleNamespace(sdef=SimpleNamespace(name=n, cwd=c),
                                status=lambda: "idle", **markers)
                for n, c in (("s1", cwd), ("s2", cwd), ("s3", ""))]

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        monkeypatch.setattr(mgr, "list", lambda *a, **k: sessions)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        # The gates already open when the registry came in are recorded once
        # at daemon start (claunch-6vq2m.1): an ended session is read only
        # while it holds one.
        gate_registry.backfill(app["gates"], sessions)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            unauth = (await client.get("/api/cflow2/rail")).status
            resp = await client.get("/api/cflow2/rail",
                                    headers={"Authorization": "Bearer sekrit"})
            every = await client.get("/api/cflow2/rail?include=all",
                                     headers={"Authorization": "Bearer sekrit"})
            return unauth, resp.status, await resp.json(), await every.json()
        finally:
            await client.close()

    unauth, status, body, every = asyncio.run(run())
    assert unauth == 401 and status == 200
    if markers.get("archived_at"):
        # An archived session's line is left out of the poll's answer
        # (claunch-1e560) and still shows on request -- "Spawn same setup"
        # seeds the workflow from it -- but its run raises no card: its gates
        # closed with the record (here, the backfill never recorded them),
        # and reading it does not open them again.
        assert body["rows"] == {}
        body = every
        assert set(body["rows"]) == {"s1"}
        assert body["rows"]["s1"]["workflow"] == "pick"
        assert body["rows"]["s1"]["answers"] == []
        assert body["rows"]["s1"]["session_category"] == "archived"
        return
    assert set(body["rows"]) == {"s1"}
    whole = every["rows"]["s1"]
    assert whole["workflow"] == "pick"
    assert whole["gated"] is True
    # The daemon's own clock rides the answer, not the rows (claunch-l9znm.1):
    # a gate's `opened_at` is a daemon stamp, and a page whose clock differs
    # corrects with this before it counts an age. Rows are cached per run
    # file; this must not be.
    assert isinstance(body["now"], (int, float)) and body["now"] > 0
    assert isinstance(whole["answers"][0]["opened_at"], float)
    # Every row says what its session is now (claunch-6vq2m): a killed,
    # held or paused session's waiting run keeps its row while the registry
    # holds its gate, and the dashboard shows the word beside the name.
    assert isinstance(whole["answers"][0]["gate_id"], int)
    category = {(False, None): "running", (True, "held_at"): "hold",
                (True, "paused_at"): "paused", (True, None): "killed"}[
        (markers["exited"], next((k for k in markers if k != "exited"), None))]
    for row in (body["rows"]["s1"], whole):
        assert row["session_category"] == category
        assert row["session_status"] == ("exited" if markers["exited"] else "idle")
    # An ended session's row is a pointer in the poll's answer
    # (claunch-dkqvr): the key and the four words, no body. `?include=all`
    # still answers the whole row, which is where a screen opens the detail.
    if markers["exited"]:
        assert set(body["rows"]["s1"]) == set(api_mod.RAIL_EXITED_FIELDS)
        assert "answers" not in body["rows"]["s1"]
        assert "owed" not in body["rows"]["s1"]
    else:
        assert body["rows"]["s1"]["answers"], "a live row keeps its gates"
        assert body["rows"]["s1"] == whole


def test_the_poll_answers_an_ended_row_as_a_pointer(proj, monkeypatch):
    """claunch-dkqvr: the poll's answer carries an ended session's row as a
    pointer -- ``RAIL_EXITED_FIELDS`` and nothing else -- while the row and
    its key stay, a live row is untouched, and ``?include=all&session=`` and
    ``?session=`` alone answer the whole row (what a screen opens the detail
    with; the narrowing marks itself ``everything``, claunch-dkqvr.2). The four
    words are a fraction of the row's bytes; the row is what the rail was
    spending 91.6% of its answer on."""
    import json

    from aiohttp.test_utils import TestClient, TestServer

    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope="asking", caps={})
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope="live", caps={})
        sessions = [
            SimpleNamespace(sdef=SimpleNamespace(name=n, cwd=cwd),
                            status=lambda: "idle", exited=(n == "asking"))
            for n in ("live", "asking")
        ]
        auth = {"Authorization": "Bearer sekrit"}

        async def run():
            mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
            monkeypatch.setattr(mgr, "list", lambda *a, **k: sessions)
            # `?names=` looks each name up in the registry (manager.get), so
            # the named read needs the sessions registered, not just listed.
            by_name = {s.sdef.name: s for s in sessions}

            def get(name):
                if name in by_name:
                    return by_name[name]
                raise ManagerError(name)

            monkeypatch.setattr(mgr, "get", get)
            app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
            gate_registry.backfill(app["gates"], sessions)
            cflow2_web._RAIL.clear()
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                out = {}
                for key, path in (("poll", "/api/cflow2/rail"),
                                  ("detail", "/api/cflow2/rail?include=all&session=asking"),
                                  ("only", "/api/cflow2/rail?session=asking"),
                                  ("named", "/api/cflow2/rail?names=asking")):
                    resp = await client.get(path, headers=auth)
                    out[key] = (resp.status, await resp.json())
                return out
            finally:
                await client.close()

        got = asyncio.run(run())
        for status, _ in got.values():
            assert status == 200
        poll, detail, named = got["poll"][1], got["detail"][1], got["named"][1]
        # The row count and the keys do not change: only the row's bytes.
        assert set(poll["rows"]) == {"live", "asking"}
        assert set(named["rows"]) == {"asking"}

        stub = poll["rows"]["asking"]
        assert set(stub) == set(api_mod.RAIL_EXITED_FIELDS)
        assert stub["scope"].split("@")[0] == "asking"
        assert stub["session_status"] == "exited"
        assert stub["status"] == "waiting_approval" and stub["session_category"] == "killed"
        for gone in ("owed", "answers", "current", "inputs", "slots",
                     "urgent_asks", "cwd", "gated", "blocking"):
            assert gone not in stub, gone

        whole = detail["rows"]["asking"]
        assert whole["cwd"] == cwd
        assert [a["kind"] for a in whole["answers"]] == ["ask"]
        assert whole["gated"] is True and whole["owed"]
        # A narrowed read is a read somebody asked for, not the poll, and
        # `?names=` is one of them: the handler marks the named branch
        # `everything` ("an ended session that was asked for is answered"),
        # so the detail read the page makes with `?names=` gets whole rows.
        # Without this line the page's lazy read would silently receive
        # pointers, refuse them as failed and never fill the row
        # (claunch-dkqvr).
        assert named["rows"]["asking"] == whole
        assert "owed" in named["rows"]["asking"]
        # `?session=` alone is that same narrowed read (claunch-dkqvr.2):
        # the handler sets `everything` in the `only` branch too, so the row
        # comes back whole instead of as the poll's pointer -- the docstring
        # has always said a narrowed read is never stubbed.
        assert got["only"][0] == 200
        assert got["only"][1]["rows"]["asking"] == whole

        # A live row is never a pointer.
        assert poll["rows"]["live"]["answers"]
        assert "cwd" in poll["rows"]["live"]

        stub_bytes = len(json.dumps(stub, ensure_ascii=False).encode())
        row_bytes = len(json.dumps(whole, ensure_ascii=False).encode())
        assert stub_bytes * 2 < row_bytes, (stub_bytes, row_bytes)
    finally:
        executors.register(None)


def test_a_session_read_answers_whole_but_does_not_unlock_paging(proj, monkeypatch):
    """claunch-dkqvr.2: ``?session=NAME`` sets ``everything`` in the ``only``
    branch, and that line sits *after* the ``limit``/``cursor`` guard. So the
    narrowing answers the row whole while paging still needs ``include=all``:
    ``?session=NAME&limit=5`` and ``?session=NAME&cursor=x`` stay 400. Pin
    the order -- moving the line above the guard would open paging through a
    one-session read and no other test would notice."""
    from aiohttp.test_utils import TestClient, TestServer

    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope="asking", caps={})
        sessions = [SimpleNamespace(sdef=SimpleNamespace(name="asking", cwd=cwd),
                                    status=lambda: "idle", exited=True)]
        auth = {"Authorization": "Bearer sekrit"}

        async def run():
            mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
            monkeypatch.setattr(mgr, "list", lambda *a, **k: sessions)
            app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
            gate_registry.backfill(app["gates"], sessions)
            cflow2_web._RAIL.clear()
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                out = {}
                for key, path in (
                        ("plain", "/api/cflow2/rail?session=asking"),
                        ("limit", "/api/cflow2/rail?session=asking&limit=5"),
                        ("cursor", "/api/cflow2/rail?session=asking&cursor=eA")):
                    resp = await client.get(path, headers=auth)
                    out[key] = (resp.status, await resp.json())
                return out
            finally:
                await client.close()

        got = asyncio.run(run())
        assert got["plain"][0] == 200
        assert [a["kind"] for a in got["plain"][1]["rows"]["asking"]["answers"]] == ["ask"]
        assert got["limit"][0] == 400
        assert got["cursor"][0] == 400
        assert "limit and cursor page the include=all answer only" in \
            json.dumps(got["limit"][1])
    finally:
        executors.register(None)


def test_the_default_rail_leaves_out_ended_sessions_with_nothing_open(proj, monkeypatch):
    """claunch-1e560: the poll's answer leaves out a session that has exited
    and holds no open gate in the registry -- killed after its choice was
    answered, or archived -- without reading its run or its category. An
    exited session whose run still waits on an ask stays. ``?include=all``
    answers every row as before, and ``?session=`` narrows to one and
    answers it whole, left-out and archived sessions included
    (claunch-dkqvr.2)."""
    from aiohttp.test_utils import TestClient, TestServer

    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("pick", cwd), cwd=cwd, scope="live", caps={})
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope="asking", caps={})
        runtime.start(layers.load("pick", cwd), cwd=cwd, scope="done", caps={})
        runtime.select(None, "left", cwd=cwd, scope="done", caller=runtime.CALLER_USER)
        runtime.start(layers.load("pick", cwd), cwd=cwd, scope="filed", caps={})
        sessions = [
            SimpleNamespace(sdef=SimpleNamespace(name=n, cwd=cwd), status=lambda: "idle",
                            exited=n != "live",
                            **({"archived_at": "2026-10-29T00:00:00+00:00"}
                               if n == "filed" else {}))
            for n in ("live", "asking", "done", "filed")
        ]
        read = []
        real = cflow2_web._rail_stamp
        monkeypatch.setattr(cflow2_web, "_rail_stamp",
                            lambda c, s: read.append(s) or real(c, s))
        # Only the handler's own calls: the app's background tasks categorise
        # every session on their own clock while the requests run.
        categorised = []
        real_category = api_mod.session_mod.session_category

        def category(s):
            if sys._getframe(1).f_code.co_name == "h_cflow2_rail":
                categorised.append(s.sdef.name)
            return real_category(s)

        monkeypatch.setattr(api_mod.session_mod, "session_category", category)
        auth = {"Authorization": "Bearer sekrit"}

        async def run():
            mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
            monkeypatch.setattr(mgr, "list", lambda *a, **k: sessions)
            app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
            gate_registry.backfill(app["gates"], sessions)
            cflow2_web._RAIL.clear()
            read.clear()
            categorised.clear()
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                out = []
                for path in ("/api/cflow2/rail", "/api/cflow2/rail?include=all",
                             "/api/cflow2/rail?include=all&session=done",
                             "/api/cflow2/rail?session=done",
                             "/api/cflow2/rail?session=filed",
                             "/api/cflow2/rail?include=everything"):
                    seen = (list(read), list(categorised))
                    resp = await client.get(path, headers=auth)
                    out.append((resp.status, await resp.json(),
                                read[len(seen[0]):], categorised[len(seen[1]):]))
                return out
            finally:
                await client.close()

        ((s1, default, read1, cat1), (s2, every, _, _), (s3, one, _, _),
         (s3b, only_done, _, _), (s3c, only_filed, _, _), (s4, _, _, _)) = (
            asyncio.run(run()))
        assert s1 == s2 == s3 == s3b == s3c == 200 and s4 == 400
        # The poll: the live run and the ended session that still waits on
        # its ask; the settled and the archived one are neither read nor
        # categorised.
        assert set(default["rows"]) == {"live", "asking"}
        assert sorted(read1) == ["asking", "live"]
        assert sorted(cat1) == ["asking", "live"]
        asking = default["rows"]["asking"]
        assert asking["session_status"] == "exited" and asking["session_category"] == "killed"
        # The poll's ended row is a pointer, not the row (claunch-dkqvr): its
        # ask lives on the whole row, which `?include=all` answers.
        assert set(asking) == set(api_mod.RAIL_EXITED_FIELDS)
        assert [a["kind"] for a in every["rows"]["asking"]["answers"]] == ["ask"]
        assert default["rows"]["live"]["answers"], "a live row keeps its gates"
        # On request, every row as before: the settled ones with no answers.
        assert set(every["rows"]) == {"live", "asking", "done", "filed"}
        assert every["rows"]["done"]["answers"] == []
        assert every["rows"]["filed"]["workflow"] == "pick"
        assert every["rows"]["filed"]["session_category"] == "archived"
        assert set(one["rows"]) == {"done"}
        # `?session=` alone answers a settled or archived session too, not
        # only one a gate holds open (claunch-dkqvr.2): the narrowing sets
        # `everything`, so the poll's left-out filter does not apply to a
        # read a screen named. Same row `?include=all` gives.
        assert set(only_done["rows"]) == {"done"}
        assert only_done["rows"]["done"]["answers"] == []
        assert set(only_filed["rows"]) == {"filed"}
        assert only_filed["rows"]["filed"]["session_category"] == "archived"
    finally:
        executors.register(None)


def test_the_default_rail_keeps_a_pointer_row_for_a_held_session(proj, monkeypatch):
    """claunch-0f88e.1: a hold is not the end of a session -- its program is
    down, its run is not. The poll answers a held session's row (delayed
    holds too, a done run too) as a pointer with no gate open, so the rail
    card's run line and the run light stay; a killed, paused or archived
    session with nothing open is still left out, and a held session that was
    archived is archived first."""
    from aiohttp.test_utils import TestClient, TestServer

    executors.register(None)
    cwd = str(proj)
    stamp = "2026-12-03T00:00:00+00:00"
    markers = {
        "live": {"exited": False},
        "hold": {"exited": True, "held_at": stamp},
        "hold_done": {"exited": True, "held_at": stamp},
        "delayed": {"exited": True, "held_at": stamp, "delayed_at": stamp},
        "killed": {"exited": True},
        "paused": {"exited": True, "paused_at": stamp},
        "filed_hold": {"exited": True, "held_at": stamp, "archived_at": stamp},
    }
    try:
        # A run on a task opens no gate: the poll's filter alone decides.
        (proj / ".claunch" / "workflows" / "v2" / "oneshot.yaml").write_text(
            "cflow: 2\nname: oneshot\ndescription: one task\nnodes:\n"
            "  a: {title: Step A, prompt: do a}\nbody:\n  seq: [a]\n",
            encoding="utf-8")
        for name in markers:
            chart = "oneshot" if name == "hold_done" else "closurewait"
            runtime.start(layers.load(chart, cwd), cwd=cwd, scope=name, caps={})
        task = runtime.status(cwd=cwd, scope="hold_done")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="hold_done")
        sessions = [SimpleNamespace(sdef=SimpleNamespace(name=n, cwd=cwd),
                                    status=lambda: "idle", **m)
                    for n, m in markers.items()]
        auth = {"Authorization": "Bearer sekrit"}

        async def run():
            mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
            monkeypatch.setattr(mgr, "list", lambda *a, **k: sessions)
            monkeypatch.setattr(mgr, "get", lambda n: next(
                s for s in sessions if s.sdef.name == n))
            app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
            gate_registry.backfill(app["gates"], sessions)
            cflow2_web._RAIL.clear()
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                out = []
                for path in ("/api/cflow2/rail", "/api/cflow2/rail?names=hold,killed"):
                    resp = await client.get(path, headers=auth)
                    out.append((resp.status, await resp.json()))
                return out
            finally:
                await client.close()

        (s1, default), (s2, named) = asyncio.run(run())
        assert s1 == s2 == 200
        assert set(default["rows"]) == {"live", "hold", "hold_done", "delayed"}
        for name in ("hold", "hold_done", "delayed"):
            row = default["rows"][name]
            assert set(row) <= set(api_mod.RAIL_EXITED_FIELDS), name
            assert row["scope"].startswith(name), name
        assert default["rows"]["hold"]["session_category"] == "hold"
        assert default["rows"]["delayed"]["session_category"] == "delayed"
        assert default["rows"]["hold"]["status"] == "running"
        assert default["rows"]["hold_done"]["status"] == "done"
        # The page reads the whole row of a pointer through ``?names=``.
        assert set(named["rows"]) == {"hold", "killed"}
        assert named["rows"]["hold"]["workflow"] == "closurewait"
        assert "answers" in named["rows"]["hold"]
    finally:
        executors.register(None)


def test_the_include_all_answer_is_paged_by_a_cursor(proj, monkeypatch):
    """claunch-1e560: ``?include=all`` answers a page of ``limit`` sessions
    in creation order, with ``next_cursor`` naming the page's last session.
    A walk returns every session's row once, in order, while sessions are
    made, ended and removed between pages -- the cursor's own session
    included: the next page resumes by the cursor's key; a page reads only
    its own sessions (and their outer slots); a bad ``limit`` or a cursor
    that does not decode is 400, as is paging the default answer."""
    from aiohttp.test_utils import TestClient, TestServer

    cwd = str(proj)
    other = proj.parent / "other"
    other.mkdir()
    names = [f"p{i}" for i in range(5)]
    chart = layers.load("pick", cwd)
    for name in names + ["late"]:
        runtime.start(chart, cwd=cwd, scope=name, caps={})
    # p1 also drives a run in another checkout (claunch-gwxi6).
    runtime.start(chart, cwd=str(other), scope="p1", caps={})

    def record(name, stamp):
        return SimpleNamespace(sdef=SimpleNamespace(name=name, cwd=cwd), exited=False,
                               status=lambda: "idle",
                               created_at=f"2026-11-30T00:00:{stamp:02d}+00:00")

    # p2 and p1 share a stamp and are registered in that order; a page takes
    # a run of equal stamps in name order, and page 1 ends inside it.
    sessions = [record("p0", 1), record("p2", 2), record("p1", 2), record("p3", 3),
                record("p4", 4)]
    by_name = {s.sdef.name: s for s in sessions}

    class StubClock:
        def slot_pairs(self, names):
            return [("p1", str(other))]

    read = []
    real = cflow2_web._rail_stamp
    monkeypatch.setattr(cflow2_web, "_rail_stamp",
                        lambda c, s: read.append(s) or real(c, s))
    auth = {"Authorization": "Bearer sekrit"}

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        monkeypatch.setattr(mgr, "list", lambda *a, **k: list(sessions))
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        app["cflow2_clock"] = StubClock()
        client = TestClient(TestServer(app))
        await client.start_server()

        async def get(path):
            resp = await client.get(path, headers=auth)
            return resp.status, await resp.json()

        try:
            pages, reads = [], []
            cursor = None
            while True:
                read.clear()
                path = "/api/cflow2/rail?include=all&limit=2"
                if cursor:
                    path += f"&cursor={cursor}"
                status, body = await get(path)
                assert status == 200, body
                pages.append(body)
                reads.append(sorted(set(read)))
                cursor = body["next_cursor"]
                if len(pages) == 1:
                    # Between pages: a session is made, one on the next page
                    # ends, one already walked past ends, and the cursor's
                    # own session is removed.
                    sessions.append(record("late", 9))
                    by_name["p2"].exited = True
                    by_name["p0"].exited = True
                    sessions.remove(by_name["p1"])
                if cursor is None:
                    break
            bad = {}
            for path in ("/api/cflow2/rail?include=all&limit=x",
                         "/api/cflow2/rail?include=all&limit=0",
                         "/api/cflow2/rail?include=all&limit=501",
                         "/api/cflow2/rail?include=all&cursor=bm90IGEgY3Vyc29y",
                         "/api/cflow2/rail?include=all&cursor=%%%",
                         "/api/cflow2/rail?include=all&cursor=WyJhIl0",
                         "/api/cflow2/rail?limit=2",
                         "/api/cflow2/rail?cursor=x"):
                bad[path] = (await get(path))[0]
            whole = (await get("/api/cflow2/rail?include=all"))[1]
            default = (await get("/api/cflow2/rail"))[1]
            return pages, reads, bad, whole, default
        finally:
            await client.close()

    pages, reads, bad, whole, default = asyncio.run(run())
    walked = [name for page in pages for name in page["rows"]]
    assert walked == ["p0", "p1", "p2", "p3", "p4", "late"]
    assert len(pages) == 3 and pages[-1]["next_cursor"] is None
    # Each page read its own two sessions, and p1's outer slot rode its page.
    assert reads == [["p0", "p1"], ["p2", "p3"], ["late", "p4"]]
    assert [s["cwd"] for s in pages[0]["rows"]["p1"]["slots"]] == [cwd, str(other)]
    assert pages[1]["rows"]["p2"]["session_status"] == "exited"
    assert set(bad.values()) == {400}, bad
    # The default page size covers this fleet in one page; the default
    # answer is not paged and carries no cursor.
    assert list(whole["rows"]) == ["p0", "p2", "p3", "p4", "late"]
    assert whole["next_cursor"] is None
    assert "next_cursor" not in default


def test_the_names_selector_reads_only_the_named_sessions(proj, monkeypatch):
    """claunch-5nndb: ``?names=a,b`` answers the named sessions -- an ended
    one too, as ``include=all`` would -- in the order given, looks each up
    by name instead of walking the fleet, and reads only their runs (and
    their outer slots). An unknown name has no row. An empty list, more
    than ``RAIL_NAMES_MAX`` names, or ``names`` beside ``session``,
    ``limit`` or ``cursor`` is 400."""
    from aiohttp.test_utils import TestClient, TestServer

    cwd = str(proj)
    other = proj.parent / "other"
    other.mkdir()
    names = [f"p{i}" for i in range(5)]
    chart = layers.load("pick", cwd)
    for name in names:
        runtime.start(chart, cwd=cwd, scope=name, caps={})
    runtime.start(chart, cwd=str(other), scope="p3", caps={})

    def record(name, stamp, exited=False):
        return SimpleNamespace(sdef=SimpleNamespace(name=name, cwd=cwd), exited=exited,
                               status=lambda: "idle",
                               created_at=f"2026-11-30T00:00:{stamp:02d}+00:00")

    sessions = [record("p0", 1), record("p1", 2), record("p2", 3, exited=True),
                record("p3", 4), record("p4", 5)]
    by_name = {s.sdef.name: s for s in sessions}

    class StubClock:
        def slot_pairs(self, names):
            return [("p3", str(other)), ("p0", str(other))]

    read = []
    real = cflow2_web._rail_stamp
    monkeypatch.setattr(cflow2_web, "_rail_stamp",
                        lambda c, s: read.append(s) or real(c, s))
    auth = {"Authorization": "Bearer sekrit"}
    walked = []

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)

        def listing(*a, **k):
            # Only the handler's own walk counts: background tasks list too.
            if sys._getframe(1).f_code.co_name == "h_cflow2_rail":
                walked.append(True)
            return list(sessions)

        def get(name):
            if name not in by_name:
                raise ManagerError(f"no session named {name!r}")
            return by_name[name]

        monkeypatch.setattr(mgr, "list", listing)
        monkeypatch.setattr(mgr, "get", get)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        app["cflow2_clock"] = StubClock()
        client = TestClient(TestServer(app))
        await client.start_server()

        async def fetch(path):
            resp = await client.get(path, headers=auth)
            return resp.status, await resp.json()

        try:
            read.clear()
            walked.clear()
            status, body = await fetch("/api/cflow2/rail?names=p3,nobody,p2,p3")
            assert status == 200, body
            got = (body, sorted(set(read)), bool(walked))
            read.clear()
            also = (await fetch("/api/cflow2/rail?include=all&names=p1"))[1]
            also_read = sorted(set(read))
            many = ",".join(f"n{i}" for i in range(api_mod.RAIL_NAMES_MAX + 1))
            bad = {}
            for path in ("/api/cflow2/rail?names=",
                         "/api/cflow2/rail?names=,%20,",
                         f"/api/cflow2/rail?names={many}",
                         "/api/cflow2/rail?names=p1&session=p1",
                         "/api/cflow2/rail?names=p1&limit=2",
                         "/api/cflow2/rail?include=all&names=p1&cursor=x"):
                bad[path] = (await fetch(path))[0]
            return got, also, also_read, bad
        finally:
            await client.close()

    (body, reads, did_walk), also, also_read, bad = asyncio.run(run())
    assert list(body["rows"]) == ["p3", "p2"]
    assert body["rows"]["p2"]["session_status"] == "exited"
    assert [s["cwd"] for s in body["rows"]["p3"]["slots"]] == [cwd, str(other)]
    assert "next_cursor" not in body
    # Only p3 (both slots) and p2 were read; p0's outer slot was not.
    assert reads == ["p2", "p3"]
    assert not did_walk
    assert list(also["rows"]) == ["p1"] and also_read == ["p1"]
    assert "next_cursor" not in also
    assert set(bad.values()) == {400}, bad


def _live(name, cwd, exited=False):
    return SimpleNamespace(sdef=SimpleNamespace(name=name, cwd=cwd), exited=exited)


def test_operator_gates_carry_a_v2_ask_that_fell_to_a_person(proj):
    """claunch-whm4e.1.1: the Operator's gate list (``_operator_gates``)
    reads a v2 run too -- an ask that fell to a person rides it with
    ``version: 2`` and the strip's presses, and the approve press's body
    moves the run through the same handler as ``/api/cflow2/approve``."""
    executors.register(None)
    cwd = str(proj)
    try:
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope="s1", caps={})
        (g,) = api_mod._operator_gates([_live("s1", cwd), _live("s2", cwd),
                                        _live("s1", cwd, exited=True)])
        assert g["session"] == "s1" and g["version"] == 2 and g["kind"] == "ask"
        assert g["workflow"] == "askme" and g["status"] == "waiting_approval"
        assert g["prompt"] == "may I a?" and g["title"] == "a" and g["step_id"]
        assert [p["label"] for p in g["presses"]] == [runtime.ASK_APPROVE, runtime.ASK_DECLINE]
        press = g["presses"][0]
        assert press["path"] == "/api/cflow2/approve"
        assert press["body"] == {"cwd": g["cwd"], "scope": g["scope"], "node": g["step_id"],
                                 "decision": runtime.ASK_APPROVE, "reason": ""}
        cflow2_approve.approve(press["body"]["cwd"], press["body"]["scope"], press["body"],
                               nudge_fn=lambda *x: None)
        assert api_mod._operator_gates([_live("s1", cwd)]) == []
    finally:
        executors.register(None)


def test_operator_gates_carry_a_v2_user_choice_and_a_loop_limit(proj):
    """A ``chooser: user`` choice carries ``/api/cflow2/select`` presses and
    a loop limit ``/api/cflow2/extend`` ones; each press's body settles its
    gate."""
    cwd = str(proj)
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})
    (g,) = api_mod._operator_gates([_live("s1", cwd)])
    assert g["version"] == 2 and g["kind"] == "choose" and g["prompt"] == "which way?"
    assert [o["name"] for o in g["options"]] == ["left", "right"]
    left = g["presses"][0]
    assert left["path"] == "/api/cflow2/select" and left["body"]["option"] == "left"
    runtime.select(left["body"]["node"], left["body"]["option"], cwd=cwd, scope="s1",
                   caller=runtime.CALLER_USER)
    assert api_mod._operator_gates([_live("s1", cwd)]) == []

    for _ in range(2):
        task = runtime.status(cwd=cwd, scope="s1")["tasks"][0]["instance"]
        runtime.report(task, cwd=cwd, scope="s1")
    (g,) = api_mod._operator_gates([_live("s1", cwd)])
    assert g["kind"] == "loop_limit" and g["prompt"] == "loop reached its max (1/1)"
    # the raises scale with the loop's max (claunch-gpgw1): a 1-max loop gets
    # 1 and 2, a 25-max loop keeps 5 and 15, the await-landing loop at 5 gets
    # 1 and 3 -- see test_a_loop_limit_raises_scale_with_the_loops_max
    assert [p["label"] for p in g["presses"]] == ["Allow 1 more", "Allow 2 more",
                                                  "Stop the loop"]
    assert all(p["path"] == "/api/cflow2/extend" for p in g["presses"])
    stop = g["presses"][-1]["body"]
    runtime.extend_loop(stop["node"], 0, stop=stop["stop"], cwd=cwd, scope="s1")
    assert api_mod._operator_gates([_live("s1", cwd)]) == []


def test_a_loop_limit_raises_scale_with_the_loops_max():
    """The two raise presses are a fifth and three fifths of the loop's max
    (claunch-gpgw1): the 25-max loops keep the 5 / 15 the card has offered
    since claunch-n6ms0, and the await-landing loop, cut to 5, offers 1 / 3
    -- letting a person add 15 to a 5-max loop would open three times the
    ceiling the cut set. Never zero, never the same twice; a payload without
    a max keeps the old pair."""
    from claude_launcher.daemon import flow_nudge

    assert flow_nudge.loop_raise_steps(25) == (5, 15)
    assert flow_nudge.loop_raise_steps(5) == (1, 3)
    assert flow_nudge.loop_raise_steps(1) == (1, 2)
    assert flow_nudge.loop_raise_steps(10) == (2, 6)
    for bad in (None, "", "x", 0, -3):
        assert flow_nudge.loop_raise_steps(bad) == flow_nudge.LOOP_RAISE_FALLBACK

    def labels(max_n, **extra):
        row = {"cwd": "/w", "scope": "s1", "gated": True, "answers": [
            {"kind": "loop_limit", "instance": "i1", "label": "await", "max": max_n,
             **extra}]}
        (gate,) = flow_nudge.v2_gates(row)
        return [(p["label"], p["body"].get("by")) for p in gate["presses"]]

    assert labels(25) == [("Allow 5 more", 5), ("Allow 15 more", 15), ("Stop the loop", None)]
    assert labels(5) == [("Allow 1 more", 1), ("Allow 3 more", 3), ("Stop the loop", None)]
    assert labels(None) == [("Allow 5 more", 5), ("Allow 15 more", 15), ("Stop the loop", None)]


def test_v2_presses_for_a_move_request_and_a_halt():
    """The driver's move request answers through ``/api/cflow2/move/resolve``
    (approve, or a refusal whose reason the driver reads); a halt has no
    press -- the dashboard has no endpoint for it -- and still is a gate."""
    from claude_launcher.daemon import flow_nudge

    row = {"cwd": "/w", "scope": "s1", "gated": True, "answers": [
        {"kind": "move", "request": "mv-1", "node": "n", "label": "rebase",
         "prompt": "s1 asks to move the run to rebase"},
        {"kind": "halt", "label": "mon", "prompt": "halted by monitor mon"},
    ]}
    move, halt = flow_nudge.v2_gates(row)
    assert move["request"] == "mv-1" and move["label"] == "rebase"
    assert [(p["label"], p["body"]["decision"]) for p in move["presses"]] == [
        ("Move to 'rebase'", "approve"), ("Refuse", "deny")]
    assert all(p["path"] == "/api/cflow2/move/resolve" and p["body"]["scope"] == "s1"
               for p in move["presses"])
    assert halt["kind"] == "halt" and halt["presses"] == []
    assert flow_nudge.v2_gates({**row, "gated": False}) == []


def test_v2_presses_ask_a_person_for_text_only_on_reframe():
    """require_reason binds the agent; a person answers without it (docs 2.11,
    runtime ``_ask_need_reason``), so only reframe needs text -- as on the strip."""
    from claude_launcher.daemon import flow_nudge

    row = {"cwd": "/w", "scope": "s1", "gated": True}
    ask = {"kind": "ask", "instance": "i1", "require_reason": True, "recommended": "full",
           "options": [{"name": "narrow"}, {"name": "full"}, {"name": "reframe"}]}
    narrow, full, reframe = flow_nudge.v2_presses(row, ask)
    assert "reason_required" not in narrow and "reason_required" not in full
    assert full["recommended"] and reframe["reason_required"]
    choice = {"kind": "choose", "instance": "c1", "require_reason": True,
              "options": [{"name": "end"}, {"name": "continue"}]}
    assert not any(p.get("reason_required") for p in flow_nudge.v2_presses(row, choice))


def test_rail_entry_carries_the_session_run_number(proj):
    """``session_run`` (claunch-m2fcu): the run's number among its slot's
    runs, any workflow, for the rail's ``run #N`` before everything else."""
    cwd = str(proj)
    v2 = proj / ".claunch" / "workflows" / "v2"
    (v2 / "loopy.yaml").write_text(LOOPY, encoding="utf-8")
    runtime.start(layers.load("pick", cwd), cwd=cwd, scope="s1", caps={})
    assert _rail(cwd, "s1")["s1"]["session_run"] == 1
    runtime.abort("again", cwd=cwd, scope="s1")
    runtime.start(layers.load("loopy", cwd), cwd=cwd, scope="s1", caps={})
    r = _rail(cwd, "s1")["s1"]
    assert (r["workflow"], r["session_run"]) == ("loopy", 2)


def _ended_askers(cwd, n):
    """``n`` runs that each still owe an ask a person must answer."""
    names = [f"ended{i}" for i in range(n)]
    for name in names:
        runtime.start(layers.load("askme", cwd), cwd=cwd, scope=name, caps={})
    return names


def test_an_ended_pointer_is_read_from_its_state_first_and_in_full_later(
        proj, tmp_path, monkeypatch):
    """claunch-lrt95.14: the default poll draws an ended session as a stub, so
    its first read in this process is the state file alone -- no chart, no
    registry comparison. The full entries are owed and computed by later
    polls, at least one per poll within ``RAIL_UPGRADE_BUDGET_S``, each
    compared with the registry as the first read was before: after enough
    polls every owed ask is recorded."""
    executors.register(None)
    cwd = str(proj)
    try:
        names = _ended_askers(cwd, 3)
        registry = gate_registry.GateRegistry(tmp_path / "gates.db")
        full_reads = []
        real_entry = cflow2_web.rail_entry
        monkeypatch.setattr(cflow2_web, "rail_entry",
                            lambda c, s: full_reads.append(s) or real_entry(c, s))
        monkeypatch.setattr(cflow2_web, "RAIL_UPGRADE_BUDGET_S", 0.0)
        pointers = [(n, cwd) for n in names]

        first = cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        # Every row answered, one full entry computed (the budget's floor).
        assert set(first) == set(names)
        assert len(full_reads) == 1
        assert {r["status"] for r in first.values()} == {"waiting_approval"}
        for row in first.values():
            assert row["scope"].split("@")[0] in names and row["workflow"] == "askme"
        assert len(registry.open_gates()) == 1

        for _ in range(2):
            cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        assert sorted(full_reads) == sorted(names)
        assert set(registry.open_sessions()) == set(names)
        # Nothing owed any more: an unchanged poll reads no run in full.
        cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        assert len(full_reads) == 3
    finally:
        executors.register(None)


def test_a_pointer_whose_run_moved_is_read_in_full_on_that_poll_alone(
        proj, tmp_path, monkeypatch):
    """A gate of an ended session answered (from the web) while its full entry
    is still owed: the next poll reads that run in full and compares it with
    the registry at once, so neither the rail nor the registry keeps the old
    ask. Only the run that moved is read; the rest stay owed."""
    executors.register(None)
    cwd = str(proj)
    try:
        names = _ended_askers(cwd, 3)
        registry = gate_registry.GateRegistry(tmp_path / "gates.db")
        moved = cflow2_web.rail_entry(cwd, "ended1")
        (ask,) = moved["answers"]
        full_reads = []
        real_entry = cflow2_web.rail_entry
        monkeypatch.setattr(cflow2_web, "rail_entry",
                            lambda c, s: full_reads.append(s) or real_entry(c, s))
        monkeypatch.setattr(cflow2_web, "_work_off_owed", lambda full, stamps: None)
        pointers = [(n, cwd) for n in names]
        cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        assert full_reads == [] and set(cflow2_web._RAIL_OWED) == {(cwd, n) for n in names}

        cflow2_approve.approve(cwd, moved["scope"],
                               {"node": ask["instance"], "decision": runtime.ASK_APPROVE,
                                "reason": ""},
                               nudge_fn=lambda *x: None)
        after = cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        assert full_reads == ["ended1"], "only the run that moved is read in full"
        assert after["ended1"]["status"] == "running"
        assert after["ended1"]["answers"] == []
        assert "ended1" not in registry.open_sessions()
        assert set(cflow2_web._RAIL_OWED) == {(cwd, "ended0"), (cwd, "ended2")}
        assert {after[n]["status"] for n in ("ended0", "ended2")} == {"waiting_approval"}
        # Unchanged runs stay pointers on the next poll as well.
        cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        assert full_reads == ["ended1"]
    finally:
        executors.register(None)


def test_a_pointer_read_is_never_served_to_a_full_read(proj, tmp_path, monkeypatch):
    """A pointer entry holds none of the row's body. A read that answers whole
    rows (``sessions``, ``settled``) right after a pointer read computes the
    full entry -- ``answers`` included -- rather than serve the cached
    pointer."""
    executors.register(None)
    cwd = str(proj)
    try:
        (name,) = _ended_askers(cwd, 1)
        registry = gate_registry.GateRegistry(tmp_path / "gates.db")
        monkeypatch.setattr(cflow2_web, "RAIL_UPGRADE_BUDGET_S", 0.0)
        monkeypatch.setattr(cflow2_web, "_work_off_owed", lambda full, stamps: None)
        light = cflow2_web.rail_entries([], registry=registry, pointers=[(name, cwd)])
        assert light[name]["answers"] == [] and light[name]["owed"] == []
        whole = cflow2_web.rail_entries([(name, cwd)], registry=registry)
        assert [a["kind"] for a in whole[name]["answers"]] == ["ask"]
        assert not cflow2_web._RAIL_OWED, "the full read settled what was owed"
        cflow2_web._RAIL.clear()
        cflow2_web.rail_entries([], registry=registry, pointers=[(name, cwd)])
        settled = cflow2_web.rail_entries([], registry=registry, settled=[(name, cwd)])
        assert settled[name]["workflow"] == "askme" and settled[name]["current"]
    finally:
        executors.register(None)


def test_the_poll_stub_is_the_same_from_a_pointer_and_from_a_full_entry(
        proj, monkeypatch):
    """The default answer's stub for an ended session does not change when
    its owed full entry lands: a screen polling the rail cannot see which
    one it was drawn from."""
    from aiohttp.test_utils import TestClient, TestServer

    executors.register(None)
    cwd = str(proj)
    try:
        names = _ended_askers(cwd, 3)
        sessions = [SimpleNamespace(sdef=SimpleNamespace(name=n, cwd=cwd),
                                    status=lambda: "idle", exited=True)
                    for n in names]
        monkeypatch.setattr(cflow2_web, "RAIL_UPGRADE_BUDGET_S", 0.0)

        async def run():
            mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
            monkeypatch.setattr(mgr, "list", lambda *a, **k: sessions)
            app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
            gate_registry.backfill(app["gates"], sessions)
            cflow2_web._RAIL.clear()
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                out = []
                for _ in range(4):
                    resp = await client.get("/api/cflow2/rail",
                                            headers={"Authorization": "Bearer sekrit"})
                    out.append((await resp.json())["rows"])
                return out
            finally:
                await client.close()

        polls = asyncio.run(run())
        assert polls[0] and all(p == polls[0] for p in polls)
        assert set(polls[0]) == set(names)
        for row in polls[0].values():
            assert set(row) == set(api_mod.RAIL_EXITED_FIELDS)
            assert row["status"] == "waiting_approval"
        assert not cflow2_web._RAIL_OWED
    finally:
        executors.register(None)


def test_the_owed_rows_are_counted_until_the_list_drains(proj, tmp_path, monkeypatch, caplog):
    """After a restart the registry comparison of every ended row is owed and
    worked off over several polls. How many are still owed, and when the list
    filled and drained, is readable (claunch-lrt95.14.1.2): the live check of
    how long gates stay out of the registry after a restart reads it."""
    import logging

    executors.register(None)
    cwd = str(proj)
    try:
        names = _ended_askers(cwd, 3)
        registry = gate_registry.GateRegistry(tmp_path / "gates.db")
        monkeypatch.setattr(cflow2_web, "RAIL_UPGRADE_BUDGET_S", 0.0)  # one row a poll
        pointers = [(n, cwd) for n in names]
        assert cflow2_web.rail_owed_status()["owed"] == 0
        cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        first = cflow2_web.rail_owed_status()
        assert first["owed"] == 2 and first["peak"] == 3 and first["added"] == 3
        assert first["polls"] == 1 and first["filled_at"] is not None
        assert first["drained_at"] is None
        with caplog.at_level(logging.INFO, logger=cflow2_web.log.name):
            cflow2_web.rail_entries([], registry=registry, pointers=pointers)
            assert cflow2_web.rail_owed_status()["drained_at"] is None
            cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        done = cflow2_web.rail_owed_status()
        assert done["owed"] == 0 and done["polls"] == 3 and done["peak"] == 3
        assert done["drained_at"] >= done["filled_at"]
        assert "rail owed: drained 3 row(s) in 3 poll(s)" in caplog.text
        # Steady polls owe nothing and log nothing more.
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=cflow2_web.log.name):
            cflow2_web.rail_entries([], registry=registry, pointers=pointers)
        assert "rail owed" not in caplog.text
        assert cflow2_web.rail_owed_status() == done
    finally:
        executors.register(None)


def test_a_refilled_owed_list_counts_only_its_own_rows(monkeypatch):
    """Every stat describes the list since it last filled: after it drained and
    filled again, ``added`` counts the new fill's rows, as ``peak`` and
    ``polls`` do (claunch-lrt95.14.1.2.1)."""
    monkeypatch.setattr(cflow2_web, "_RAIL_OWED", {})
    monkeypatch.setattr(cflow2_web, "_RAIL_OWED_STATS",
                        {"filled_at": None, "drained_at": None,
                         "peak": 0, "polls": 0, "added": 0})
    for n in range(3):
        cflow2_web._owe(("cwd", f"first-{n}"), f"first-{n}")
    assert cflow2_web.rail_owed_status()["added"] == 3
    cflow2_web._RAIL_OWED.clear()
    cflow2_web._note_owed_drained()
    cflow2_web._owe(("cwd", "second"), "second")
    again = cflow2_web.rail_owed_status()
    assert again["owed"] == 1 and again["peak"] == 1
    assert again["added"] == 1 and again["drained_at"] is None
