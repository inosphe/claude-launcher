"""Replacing a live v2 run's definition without losing its callstack
(claunch-f1og0).

A run's chart is a snapshot taken at start, so a definition edited on disk
never reached a run already in flight -- only the next round did. An operator
who adds a permission gate or a step should not have to wait for a boundary
that may be hours away, so a person can apply the new definition to a live run.

The constraint the user set: the live callstack is kept, and the update is
refused when it cannot be kept. Matching is by node id, parent chain and node
type -- a task's id is its author name, so editing prompts, adding a gate or
adding a step leaves the ids alone, while renaming a task changes them.

    match_instances   the three axes, and which one failed
    definition_check  differs / same / mismatch / unreadable, read-only
    update_definition apply, keeping every frame's seat
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

# A small shape with two steps under a seq. `gate` is added mid-run by the
# tests to stand for a permission gate arriving in a definition edit.
BASE = """
cflow: 2
name: defupd
nodes:
  intake: {prompt: I}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  seq:
    - intake
    - work
    - wrap
"""

# The same shape with a step inserted BEFORE `work`. Every task id survives;
# only the seq's positional index moves. This is the case id matching alone
# does not protect (claunch-f1og0).
WITH_GATE = """
cflow: 2
name: defupd
nodes:
  intake: {prompt: I}
  gate: {prompt: G, ask: {prompt: "allow this?"}}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  seq:
    - intake
    - gate
    - work
    - wrap
"""

# Every prompt rewritten, ids and structure untouched. A task already under
# way must keep the text it was started with; the one entered after the
# replacement reads the new text (claunch-f1og0).
REWORDED = """
cflow: 2
name: defupd
nodes:
  intake: {prompt: I2}
  work: {prompt: W2}
  wrap: {prompt: X2}
body:
  seq:
    - intake
    - work
    - wrap
"""

# `work` renamed `labour`: its node id changes, so the live frame has no seat.
RENAMED = """
cflow: 2
name: defupd
nodes:
  intake: {prompt: I}
  labour: {prompt: W}
  wrap: {prompt: X}
body:
  seq:
    - intake
    - labour
    - wrap
"""


# `work` asks and therefore never shows in ``status["tasks"]`` -- its prompt
# reaches the reader only through the ask row, the second path `_describe_ask`
# renders (claunch-f1og0).
GATED = """
cflow: 2
name: defupd
nodes:
  intake: {prompt: I}
  work: {prompt: W, ask: {prompt: "ask G?"}}
  wrap: {prompt: X}
body:
  seq:
    - intake
    - work
    - wrap
"""

# The same shape with every piece of text rewritten, asking task included.
GATED_REWORDED = """
cflow: 2
name: defupd
nodes:
  intake: {prompt: I2}
  work: {prompt: W2, ask: {prompt: "ask G2?"}}
  wrap: {prompt: X2}
body:
  seq:
    - intake
    - work
    - wrap
"""


# `work` carries a conditional rule whose *text* is what the replacement
# rewrites. The rule id is unchanged, so id matching gives the update a seat;
# what must not move is the text appended to the running task's prompt
# (docs 2.5, claunch-f1og0).
RULED = """
cflow: 2
name: defupd
inputs:
  on: {type: bool, default: true, set_by: [user]}
rules:
  guard: {text: RULE-TEXT-ONE, when: "$data.inputs.on == true", deliver: [work, wrap]}
nodes:
  intake: {prompt: I}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  seq:
    - intake
    - work
    - wrap
"""

RULED_REWORDED = RULED.replace("RULE-TEXT-ONE", "RULE-TEXT-TWO")

# The *set* of rules a node carries, changed by the replacement: one more rule
# delivered to `work`, then no rule at all. Freezing the text of a rule is not
# enough when the list itself moves -- the prompt is rendered from the ids that
# were frozen at entry, so a row listing the live ids describes a prompt the
# task never received (claunch-kivuk, found by peer review on `07a315d84`).
RULED_PLUS_ONE = RULED.replace(
    "  guard: {text: RULE-TEXT-ONE, when: \"$data.inputs.on == true\", deliver: [work, wrap]}",
    "  guard: {text: RULE-TEXT-ONE, when: \"$data.inputs.on == true\", deliver: [work, wrap]}\n"
    "  extra: {text: EXTRA-RULE-TEXT, when: \"$data.inputs.on == true\", deliver: [work]}")

RULED_MINUS_ALL = """
cflow: 2
name: defupd
inputs:
  on: {type: bool, default: true, set_by: [user]}
nodes:
  intake: {prompt: I}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  seq:
    - intake
    - work
    - wrap
"""


# A flat delegation: `scan` is handed to a subagent, so its prompt reaches a
# reader only through the delegation brief. The delegating run enters `scan`
# before the brief is built, so its text is frozen at that moment -- a
# definition replaced while the delegation is open must not reword it
# (claunch-kivuk).
DELEGATED = """
cflow: 2
name: defupd
inputs:
  on: {type: bool, default: true, set_by: [user]}
rules:
  guard: {text: BRIEF-RULE-ONE, when: "$data.inputs.on == true", deliver: [scan]}
nodes:
  intake: {prompt: I}
  scan: {prompt: SCAN-ONE, returns: {ok: {hits: int}}, executor: [subagent, inline]}
  after: {prompt: X}
body:
  seq:
    - intake
    - scan
    - after
"""

DELEGATED_REWORDED = (DELEGATED.replace("SCAN-ONE", "SCAN-TWO")
                             .replace("BRIEF-RULE-ONE", "BRIEF-RULE-TWO"))

# A replacement that adds a rule to `scan` instead of rewording the one it has.
# The brief's `rules` row has to list the rules the delegated task's *prompt*
# carries, so the added id must not appear beside a frozen prompt
# (claunch-kivuk).
DELEGATED_PLUS_ONE = DELEGATED.replace(
    "  guard: {text: BRIEF-RULE-ONE, when: \"$data.inputs.on == true\", deliver: [scan]}",
    "  guard: {text: BRIEF-RULE-ONE, when: \"$data.inputs.on == true\", deliver: [scan]}\n"
    "  extra: {text: BRIEF-EXTRA, when: \"$data.inputs.on == true\", deliver: [scan]}")


# A delegation over a `seq` of two tasks. Neither task has an instance of its
# own in the delegating run -- they exist only in the brief -- so a
# replacement does reach them: the whole point of updating is that work not
# yet started reads the new definition (claunch-kivuk).
DELEGATED_SEQ = """
cflow: 2
name: defupd
nodes:
  intake: {prompt: I}
  a: {prompt: A-ONE}
  b: {prompt: B-ONE}
  after: {prompt: X}
body:
  seq:
    - intake
    - {seq: [a, b], executor: [subagent, inline], id: pair}
    - after
"""

DELEGATED_SEQ_REWORDED = (DELEGATED_SEQ.replace("A-ONE", "A-TWO")
                                       .replace("B-ONE", "B-TWO"))

SUBAGENT_CAPS = {"subagent.spawn": True, "mcp.claunch": True}


def _write_definition(cwd, text):
    target = cwd / ".claunch" / "workflows" / "v2"
    target.mkdir(parents=True, exist_ok=True)
    path = target / "defupd.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


class R:
    """A live run started from ``BASE``, with the project layer in ``cwd``."""

    def __init__(self, tmp_path, src=BASE, caps=None, inputs=None):
        self.cwd = tmp_path
        self.cwd_s = str(tmp_path)
        self.scope = "t"
        _write_definition(tmp_path, src)
        self.chart = frontend.compile_text(textwrap.dedent(src))
        self.st = runtime.start(self.chart, cwd=self.cwd_s, scope=self.scope,
                                caps=caps if caps is not None else {}, now=T0,
                                inputs=inputs)

    def kw(self):
        return {"cwd": self.cwd_s, "scope": self.scope, "now": T0}

    def edit(self, src):
        _write_definition(self.cwd, src)

    def tasks(self):
        return [t["label"] for t in self.st.get("tasks", [])]

    def tasks_detail(self):
        """The live tasks as ``runtime.status`` renders them now -- the path
        the driver and the dashboard actually read a prompt through."""
        return runtime.status(**self.kw(), tick=False)["tasks"]

    def asks_detail(self):
        """The open asks as ``runtime.status`` renders them -- the other path
        that carries a task's prompt."""
        return runtime.status(**self.kw(), tick=False)["asks"]

    def brief(self, delegation=None):
        """An open delegation's brief as ``runtime.status`` renders it -- the
        path a delegate reads its prompts through (claunch-kivuk)."""
        dels = runtime.status(**self.kw(), tick=False)["delegations"]
        if delegation is None:
            assert len(dels) == 1, dels
            return dels[0]["brief"]
        return [d["brief"] for d in dels if d["id"] == delegation][0]

    def do(self, label):
        hit = [t["instance"] for t in self.st["tasks"] if t["label"] == label]
        self.st = runtime.report(hit[0], "ok", None, **self.kw())

    def state(self):
        return RunStore(self.cwd_s, self.scope).load_state()

    def chart_now(self):
        return RunStore(self.cwd_s, self.scope).load_chart()


# -- the three matching axes -------------------------------------------------


def test_a_matching_definition_is_applied_and_the_callstack_kept(tmp_path):
    r = R(tmp_path)
    r.do("intake")                       # live frame: `work`, under the seq
    assert r.tasks() == ["work"]
    r.edit(WITH_GATE)
    out = runtime.update_definition(**r.kw(), by="user")
    assert out["applied"] is True and out["before"] != out["after"]
    # The frame is still `work` -- not restarted, not moved.
    assert r.tasks() == ["work"]
    state = r.state()
    inst = {v["node"] for v in state["inst"].values() if v.get("await") or v["node"] == "work"}
    assert inst == {"work"}
    # The committed definition is the new one, on disk too.
    assert "gate" in r.chart_now().nodes
    assert "gate" in RunStore(r.cwd_s, r.scope).load_chart().nodes


def test_the_definition_update_is_journaled_with_both_digests(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit(WITH_GATE)
    out = runtime.update_definition(**r.kw(), by="user")
    ev = [e for e in runtime.journal(cwd=r.cwd_s, scope=r.scope)
          if e["event"] == "definition_updated"][-1]
    assert ev["before"] == out["before"] and ev["after"] == out["after"]
    assert ev["by"] == "user" and ev["source"].endswith("defupd.yaml")


def test_a_renamed_task_has_no_seat_and_the_update_is_refused(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit(RENAMED)
    with pytest.raises(runtime.FlowError, match="definition update refused"):
        runtime.update_definition(**r.kw(), by="user")
    # Nothing was written: the run still holds the old definition and place.
    assert r.tasks() == ["work"]
    assert "labour" not in r.chart_now().nodes
    assert not [e for e in runtime.journal(cwd=r.cwd_s, scope=r.scope)
                if e["event"] == "definition_updated"]


def test_a_changed_node_type_has_no_seat(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    # `work` becomes a choose: same id, different type. A combinator's `id:`
    # is written beside the combinator key, not inside its spec.
    r.edit("""
    cflow: 2
    name: defupd
    nodes:
      intake: {prompt: I}
      wrap: {prompt: X}
    body:
      seq:
        - intake
        - id: work
          choose:
            chooser: agent
            options:
              a: {then: []}
        - wrap
    """)
    with pytest.raises(runtime.FlowError, match="node type changed"):
        runtime.update_definition(**r.kw(), by="user")


def test_a_changed_parent_chain_has_no_seat(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    # `work` moves out of the seq into a nested list: same id, same type,
    # different parent chain (the seq is now `body.1`).
    r.edit("""
    cflow: 2
    name: defupd
    nodes:
      intake: {prompt: I}
      work: {prompt: W}
      wrap: {prompt: X}
    body:
      seq:
        - intake
        - seq:
            - work
        - wrap
    """)
    with pytest.raises(runtime.FlowError, match="parent chain changed"):
        runtime.update_definition(**r.kw(), by="user")


def test_a_removed_node_has_no_seat(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit("""
    cflow: 2
    name: defupd
    nodes:
      intake: {prompt: I}
      wrap: {prompt: X}
    body:
      seq:
        - intake
        - wrap
    """)
    with pytest.raises(runtime.FlowError, match="no node with this id"):
        runtime.update_definition(**r.kw(), by="user")


# -- what the check reports ------------------------------------------------


def test_the_check_reports_same_before_any_edit(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    found = runtime.definition_check(**r.kw())
    assert found["state"] == "same" and found["workflow"] == "defupd"


def test_the_check_reports_differs_and_names_no_problems(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit(WITH_GATE)
    found = runtime.definition_check(**r.kw())
    assert found["state"] == "differs" and found["problems"] == []
    assert found["snapshot"] != found["current"]


def test_the_check_reports_mismatch_with_the_blocking_frame(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit(RENAMED)
    found = runtime.definition_check(**r.kw())
    assert found["state"] == "mismatch"
    assert [p["node"] for p in found["problems"]] == ["work"]
    assert "no node with this id" in found["problems"][0]["why"]


def test_the_check_is_read_only(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    before = r.state()
    r.edit(WITH_GATE)
    runtime.definition_check(**r.kw())
    assert r.state() == before
    assert "gate" not in r.chart_now().nodes


def test_a_missing_definition_is_unreadable_not_a_crash(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    (tmp_path / ".claunch" / "workflows" / "v2" / "defupd.yaml").unlink()
    found = runtime.definition_check(**r.kw())
    assert found["state"] == "unreadable" and found["reason"]


def test_the_check_on_an_empty_slot_says_none(tmp_path):
    found = runtime.definition_check(cwd=str(tmp_path), scope="nobody", now=T0)
    assert found["state"] == "none"


# -- applying it ------------------------------------------------------------


def test_applying_twice_reports_already_current(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit(WITH_GATE)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    again = runtime.update_definition(**r.kw(), by="user")
    assert again["applied"] is False and "already runs" in again["reason"]


def test_a_stale_page_is_refused_by_run_id(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit(WITH_GATE)
    with pytest.raises(runtime.FlowError, match="run changed"):
        runtime.update_definition(**r.kw(), expected_run="1-other", by="user")


def test_a_finished_run_cannot_take_an_update(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.do("work")
    r.do("wrap")
    r.edit(WITH_GATE)
    with pytest.raises(runtime.FlowError, match="start a new one"):
        runtime.update_definition(**r.kw(), by="user")


def test_the_seq_index_follows_the_live_child_after_an_insertion(tmp_path):
    """A step inserted BEFORE the live one shifts every later index.

    Id matching says nothing about a seq's ``frame['idx']``, so without the
    re-seat the run would advance from `work` into `gate` -- the wrong
    sibling. This is what `_reseat_frames` exists for.
    """
    r = R(tmp_path)
    r.do("intake")                       # seq is at idx 1 (`work`)
    r.edit(WITH_GATE)                    # `work` is now idx 2
    out = runtime.update_definition(**r.kw(), by="user")
    assert out["applied"] is True and out["reseated"] == 1
    r.do("work")
    # After the live step, the run must go to `wrap`, not back to `gate`.
    assert r.tasks() == ["wrap"]


def test_a_frame_with_no_child_entry_needs_no_reseat(tmp_path):
    r = R(tmp_path)
    r.do("intake")
    r.edit(BASE.replace("prompt: W", "prompt: W2"))
    out = runtime.update_definition(**r.kw(), by="user")
    assert out["applied"] is True and out["reseated"] == 0


def test_the_chart_json_projection_follows_the_replacement(tmp_path):
    """`chart.json` is a projection of the checkpoint; a replacement that left
    it stale would make recovery report a difference and hand a checkpoint-less
    reader the old definition."""
    r = R(tmp_path)
    r.do("intake")
    r.edit(WITH_GATE)
    runtime.update_definition(**r.kw(), by="user")
    text = (tmp_path / ".cflow2" / "runs" / "t@main" / "chart.json")
    if not text.exists():
        text = RunStore(r.cwd_s, r.scope).chart_path
    assert "gate" in text.read_text(encoding="utf-8")


def test_an_ordinary_save_still_refuses_a_changed_chart(tmp_path):
    """The replacement door is the ONLY door, and it has to be asked for.

    ``checkpoint.commit`` keeps refusing different chart text unless the
    caller passes ``replace_chart=True`` -- so the fixity guarantee is not
    weakened for any other writer, and a bug that started passing a new chart
    to a normal commit would still be caught here.
    """
    from claude_launcher.cflow2 import checkpoint
    from claude_launcher.cflow2 import ir

    r = R(tmp_path)
    r.do("intake")
    st = RunStore(r.cwd_s, r.scope)
    committed = st.load_chart()
    other = ir.Chart.from_json(committed.to_json())
    other.name = "different"
    state = checkpoint.encode(st.load_state())
    with pytest.raises(checkpoint.CheckpointError, match="chart changed within a run"):
        checkpoint.commit(st.checkpoint_path, state, other.to_json(), [],
                          legacy=[], receipts={})
    # ...and the same commit with the door asked for goes through.
    checkpoint.commit(st.checkpoint_path, state, other.to_json(), [],
                      legacy=[], receipts={}, replace_chart=True)
    assert st.load_chart().name == "different"


# -- prompt text does not reach a task already under way ---------------------


def test_a_running_task_keeps_the_prompt_it_was_started_with(tmp_path):
    """The replacement changes the definition, not the text of a task that is
    already running.

    ``status`` rendered the prompt from ``r.chart`` on every read, so a
    replacement silently rewrote the prompt of the live task -- the opposite
    of the constraint this feature was asked for ("프롬프트 변경까지 소급해서
    전달할 필요는 없다", claunch-f1og0). Found by peer review on f78c592ef.
    """
    r = R(tmp_path)
    r.do("intake")
    assert [t["prompt"] for t in r.tasks_detail()] == ["W"]
    r.edit(REWORDED)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    assert [t["prompt"] for t in r.tasks_detail()] == ["W"]


def test_a_task_entered_after_the_update_reads_the_new_prompt(tmp_path):
    """The other half: only the entered instance is frozen. The next task the
    run enters reads the definition it now holds, so an edited prompt is not
    lost for the work that has not started."""
    r = R(tmp_path)
    r.do("intake")
    r.edit(REWORDED)
    runtime.update_definition(**r.kw(), by="user")
    r.do("work")
    assert [t["prompt"] for t in r.tasks_detail()] == ["X2"]


def test_an_open_ask_keeps_the_question_it_was_raised_under(tmp_path):
    """``status`` renders the asking task's prompt on two paths -- the task
    row and the ask row. Both must read the frozen source: a person is being
    asked a question, and a definition replacement has no business rewording
    it while they read. Found by checking the surfaces the fix had to reach,
    not by a failing test (claunch-f1og0)."""
    r = R(tmp_path, GATED)
    r.do("intake")                       # `work` enters and asks
    assert [a["task_prompt"] for a in r.asks_detail()] == ["W"]
    r.edit(GATED_REWORDED)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    assert [a["task_prompt"] for a in r.asks_detail()] == ["W"]
    assert [a["prompt"] for a in r.asks_detail()] == ["ask G?"]


# -- a rule's text is part of the prompt it is appended to -------------------


def test_a_rule_reworded_by_the_update_does_not_reach_a_running_task(tmp_path):
    """A conditional rule's text is appended to the prompt (docs 2.5), so
    freezing the prompt but reading rule bodies from the live chart leaves the
    same hole one level down: the replacement rewords the running task.

    Found by peer review on `737a98ba5` (`RULE-TEXT-ONE` -> `RULE-TEXT-TWO`),
    after the prompt itself had already been frozen (claunch-f1og0).
    """
    r = R(tmp_path, RULED)
    r.do("intake")                       # `work` is live, the rule holds
    assert "RULE-TEXT-ONE" in r.tasks_detail()[0]["prompt"]
    r.edit(RULED_REWORDED)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    live = r.tasks_detail()[0]
    assert "RULE-TEXT-ONE" in live["prompt"]
    assert "RULE-TEXT-TWO" not in live["prompt"]
    # The rules row must agree with the prompt beside it -- a row reporting the
    # new text next to a prompt carrying the old one is a row nobody can trust.
    assert [x["text"] for x in live["rules"]] == ["RULE-TEXT-ONE"]


def test_a_task_entered_after_the_update_reads_the_new_rule_text(tmp_path):
    """The other half: only the entered instance is frozen. The next task the
    run enters picks up the reworded rule, so an edit is not lost for work
    that has not started."""
    r = R(tmp_path, RULED)
    r.do("intake")
    r.edit(RULED_REWORDED)
    runtime.update_definition(**r.kw(), by="user")
    r.do("work")
    assert "RULE-TEXT-TWO" in r.tasks_detail()[0]["prompt"]


def test_a_live_input_still_switches_a_frozen_rule_off(tmp_path):
    """What is frozen is the rule *body*, not the decision to apply it. The
    ``when`` is evaluated against ``env`` on every read, so an input written
    during the task still turns the rule off (claunch-cetzf.1)."""
    r = R(tmp_path, RULED)
    r.do("intake")
    assert "RULE-TEXT-ONE" in r.tasks_detail()[0]["prompt"]
    runtime.set_input("on", False, caller=runtime.CALLER_USER, **r.kw())
    live = r.tasks_detail()[0]
    assert "RULE-TEXT-ONE" not in live["prompt"]
    assert [x["active"] for x in live["rules"]] == [False]


def test_a_rule_added_by_the_update_does_not_reach_a_running_task(tmp_path):
    """The id *list* is frozen with the bodies, not just their text.

    A replacement can add a rule to a node already under way. The prompt is
    rendered from the ids frozen at entry, so a row listing the live ids would
    name a rule the prompt never carried -- the prompt and the row beside it
    would describe two different tasks. Found by peer review on `07a315d84`
    (claunch-kivuk), which had frozen the text but still walked the node's
    current rule list."""
    r = R(tmp_path, RULED)
    r.do("intake")                       # `work` is live
    assert [x["id"] for x in r.tasks_detail()[0]["rules"]] == ["guard"]
    r.edit(RULED_PLUS_ONE)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    live = r.tasks_detail()[0]
    assert "EXTRA-RULE-TEXT" not in live["prompt"]
    assert [x["text"] for x in live["rules"]] == ["RULE-TEXT-ONE"]


def test_a_rule_removed_by_the_update_still_reaches_the_row_of_a_running_task(tmp_path):
    """The other direction: the replacement drops the rule entirely. The task
    keeps the prompt it was started with, so its row must keep the rule that
    prompt carries rather than going empty -- an empty row beside a prompt
    that still says `RULE-TEXT-ONE` is the same disagreement mirrored."""
    r = R(tmp_path, RULED)
    r.do("intake")
    assert [x["text"] for x in r.tasks_detail()[0]["rules"]] == ["RULE-TEXT-ONE"]
    r.edit(RULED_MINUS_ALL)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    live = r.tasks_detail()[0]
    assert "RULE-TEXT-ONE" in live["prompt"]
    assert [x["text"] for x in live["rules"]] == ["RULE-TEXT-ONE"]


# -- the delegation brief (claunch-kivuk) ------------------------------------


def test_a_delegated_task_entered_before_the_update_keeps_its_prompt(tmp_path):
    """The brief is the fourth path that renders a task prompt, and it was the
    one path still reading the live chart (claunch-kivuk).

    `scan` carries `executor: [subagent, ...]`, so the delegating run enters it
    and hands the subtree out as a brief. Its prompt and its rule body are
    frozen on the instance at that moment; a replacement while the delegation
    is open must leave both alone -- otherwise a delegate is told to run a
    task the engine started under different text (claunch-f1og0's rule, applied
    to the path that was left out)."""
    r = R(tmp_path, DELEGATED, caps=SUBAGENT_CAPS)
    r.do("intake")
    dl = r.brief()
    assert "SCAN-ONE" in dl["tasks"][0]["prompt"]
    assert "BRIEF-RULE-ONE" in dl["tasks"][0]["prompt"]
    r.edit(DELEGATED_REWORDED)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    after = r.brief()
    assert "SCAN-ONE" in after["tasks"][0]["prompt"]
    assert "SCAN-TWO" not in after["tasks"][0]["prompt"]
    # The rules row must agree with the prompt beside it, the way the task row
    # already does: a row reporting the new text next to a prompt carrying the
    # old one is a row nobody can trust.
    assert [x["text"] for x in after["rules"]] == ["BRIEF-RULE-ONE"]


def test_a_delegated_task_not_yet_entered_reads_the_new_prompt(tmp_path):
    """The other half of the rule, and the reason `brief` must not freeze the
    whole subtree: a task with no instance has not started, so the replacement
    is exactly what it should read. Freezing the subtree wholesale would make
    the update useless for delegated work."""
    r = R(tmp_path, DELEGATED_SEQ, caps=SUBAGENT_CAPS)
    r.do("intake")
    assert [t["prompt"] for t in r.brief()["tasks"]] == ["A-ONE", "B-ONE"]
    r.edit(DELEGATED_SEQ_REWORDED)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    assert [t["prompt"] for t in r.brief()["tasks"]] == ["A-TWO", "B-TWO"]


def test_a_live_input_still_switches_a_frozen_brief_rule_off(tmp_path):
    """What the brief freezes is the rule *body*, not the decision to apply
    it. The ``when`` is evaluated against ``env`` on every read, so an input
    written during the task still turns the rule off -- the half that stays
    live everywhere else (claunch-cetzf.1)."""
    r = R(tmp_path, DELEGATED, caps=SUBAGENT_CAPS)
    r.do("intake")
    assert "BRIEF-RULE-ONE" in r.brief()["tasks"][0]["prompt"]
    runtime.set_input("on", False, caller=runtime.CALLER_USER, **r.kw())
    after = r.brief()
    assert "BRIEF-RULE-ONE" not in after["tasks"][0]["prompt"]
    assert after["rules"] == []


def test_a_rule_added_by_the_update_does_not_join_a_delegated_brief(tmp_path):
    """The brief's `rules` row collects ids from the same place each task's
    prompt was rendered from. When a replacement adds a rule to a delegated
    task that already entered, the added id must not appear in the row: the
    prompt beside it was frozen before the rule existed (claunch-kivuk, the
    brief-side half of the finding on `07a315d84`)."""
    r = R(tmp_path, DELEGATED, caps=SUBAGENT_CAPS)
    r.do("intake")
    assert [x["id"] for x in r.brief()["rules"]] == ["guard"]
    r.edit(DELEGATED_PLUS_ONE)
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is True
    after = r.brief()
    assert "BRIEF-EXTRA" not in after["tasks"][0]["prompt"]
    assert [x["id"] for x in after["rules"]] == ["guard"]
    assert [x["text"] for x in after["rules"]] == ["BRIEF-RULE-ONE"]


# -- inputs a later definition declares (claunch-31aee) ----------------------

# A run started before the definition declared ``mode``: its ``data.inputs``
# has no key for it. ``wrap`` reads the input in its prompt and a rule's
# ``when`` -- the two places an unresolved reference shows.
INPUTS_OLD = """
cflow: 2
name: defupd
inputs:
  goal: {type: string, default: "G0", set_by: [user]}
nodes:
  intake: {prompt: I}
  work: {prompt: W}
  wrap: {prompt: "X goal=${data.inputs.goal}"}
body:
  seq:
    - intake
    - work
    - wrap
"""

INPUTS_NEW = """
cflow: 2
name: defupd
inputs:
  goal: {type: string, default: "G1", set_by: [user]}
  mode: {type: enum, default: "pr", choices: ["off", pr, all], set_by: [user]}
  flag: {type: bool, set_by: [user]}
  picks: {type: list, set_by: [user]}
  held: {type: string, default: "free", set_by: [user],
         lock: {by: mode, in: [pr], value: "locked"}}
rules:
  modal: {text: MODE-RULE, when: "$data.inputs.mode == 'pr'", deliver: [wrap]}
nodes:
  intake: {prompt: I}
  work: {prompt: W}
  wrap: {prompt: "X goal=${data.inputs.goal} mode=${data.inputs.mode}"}
body:
  seq:
    - intake
    - work
    - wrap
"""


def test_an_input_the_new_definition_declares_takes_its_default(tmp_path):
    r = R(tmp_path, INPUTS_OLD)
    r.do("intake")
    assert "mode" not in r.state()["data"]["inputs"]
    r.edit(INPUTS_NEW)
    out = runtime.update_definition(**r.kw(), by="user")
    assert out["applied"] is True
    got = r.state()["data"]["inputs"]
    # default, else the type's empty value; a lock that holds on the result
    assert got["mode"] == "pr"
    assert got["flag"] is False and got["picks"] == []
    assert got["held"] == "locked"
    assert out["inputs_added"] == ["flag", "held", "mode", "picks"]


def test_an_input_the_run_already_holds_keeps_its_value(tmp_path):
    """Only absent keys are filled: a changed default does not reach back
    into a running run, and a person's write survives the update."""
    r = R(tmp_path, INPUTS_OLD)
    runtime.set_input("goal", "MINE", caller=runtime.CALLER_USER, **r.kw())
    r.do("intake")
    r.edit(INPUTS_NEW)
    runtime.update_definition(**r.kw(), by="user")
    assert r.state()["data"]["inputs"]["goal"] == "MINE"


def test_a_task_entered_after_the_update_renders_the_new_input(tmp_path):
    r = R(tmp_path, INPUTS_OLD)
    r.do("intake")
    r.edit(INPUTS_NEW)
    runtime.update_definition(**r.kw(), by="user")
    r.do("work")
    [wrap] = r.tasks_detail()
    assert "mode=pr" in wrap["prompt"] and "${data.inputs" not in wrap["prompt"]
    assert "MODE-RULE" in wrap["prompt"]


def test_the_filled_inputs_are_journaled_and_writable_afterwards(tmp_path):
    r = R(tmp_path, INPUTS_OLD)
    r.do("intake")
    r.edit(INPUTS_NEW)
    runtime.update_definition(**r.kw(), by="user")
    sets = [e for e in runtime.journal(cwd=r.cwd_s, scope=r.scope)
            if e["event"] == "input_set" and e.get("by") == runtime.BY_DEFINITION_UPDATE]
    assert {e["name"]: e["value"] for e in sets}["mode"] == "pr"
    upd = [e for e in runtime.journal(cwd=r.cwd_s, scope=r.scope)
           if e["event"] == "definition_updated"][-1]
    assert upd["inputs_added"] == ["flag", "held", "mode", "picks"]
    # the runtime knob the input exists for: a person changes it mid-run
    runtime.set_input("mode", "off", caller=runtime.CALLER_USER, **r.kw())
    assert r.state()["data"]["inputs"]["mode"] == "off"


def test_an_update_that_adds_no_input_writes_none(tmp_path):
    r = R(tmp_path, INPUTS_OLD)
    r.do("intake")
    r.edit(INPUTS_OLD.replace("prompt: W}", "prompt: W2}"))
    out = runtime.update_definition(**r.kw(), by="user")
    assert out["applied"] is True and out["inputs_added"] == []
    assert not [e for e in runtime.journal(cwd=r.cwd_s, scope=r.scope)
                if e["event"] == "input_set"]


# A run started with the user's check inputs: an invariant with a probe and
# an acceptance item. ``start`` folds them into the snapshot (rules, a
# monitor, ``spec.acceptance``); the definition on disk carries none of them
# (claunch-31aee.1).
CHECKS = """
cflow: 2
name: defupd
inputs:
  invariants: {type: invariants}
  acceptance: {type: acceptance}
nodes:
  intake: {prompt: I}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  seq:
    - intake
    - work
    - wrap
"""

CHECK_VALUES = {"invariants": [{"text": "NEVER-TOUCH-X", "probe": "true"}],
                "acceptance": ["DONE-MEANS-Y"]}


def _checks_run(tmp_path):
    r = R(tmp_path, CHECKS, inputs=CHECK_VALUES)
    [intake] = r.tasks_detail()
    assert "NEVER-TOUCH-X" in intake["prompt"] and "DONE-MEANS-Y" in intake["prompt"]
    return r


def test_an_unedited_definition_with_inputs_reads_same(tmp_path):
    """The snapshot is the folded chart; the reloaded one is folded the same
    way before the digests are compared."""
    r = _checks_run(tmp_path)
    assert runtime.definition_check(cwd=r.cwd_s, scope=r.scope, now=T0)["state"] == "same"
    out = runtime.update_definition(**r.kw(), by="user")
    assert out["applied"] is False


def test_an_update_keeps_the_start_checks_for_the_tasks_entered_after_it(tmp_path):
    r = _checks_run(tmp_path)
    r.edit(CHECKS.replace("prompt: W}", "prompt: W2}"))
    assert runtime.definition_check(cwd=r.cwd_s, scope=r.scope, now=T0)["state"] == "differs"
    out = runtime.update_definition(**r.kw(), by="user")
    assert out["applied"] is True
    # the running task keeps the text it started with
    [intake] = r.tasks_detail()
    assert "NEVER-TOUCH-X" in intake["prompt"]
    r.do("intake")
    [work] = r.tasks_detail()
    assert work["prompt"].startswith("W2")
    assert "NEVER-TOUCH-X" in work["prompt"] and "DONE-MEANS-Y" in work["prompt"]
    chart = r.chart_now()
    assert [a["text"] for a in chart.spec["acceptance"]] == ["DONE-MEANS-Y"]
    assert list(chart.spec["monitors"]) == ["input-invariant-1"]
    # applied once: the next check reads same, and a second update is a no-op
    assert runtime.definition_check(cwd=r.cwd_s, scope=r.scope, now=T0)["state"] == "same"
    assert runtime.update_definition(**r.kw(), by="user")["applied"] is False

