"""improv-worker-v2: the v2 port of improv-worker.yaml (claunch-yq80p).

The port lives in ``workflows/v2/improv-worker-v2.yaml`` with its shared
fragments, rules and procedures in ``workflows/v2/improv-common.yaml``.
These tests hold the port to four things: it compiles with no check errors,
every v1 step has a named place in v2, its procedures are callable from
another definition, and the beads rule block is the v1 block byte for byte.
"""

from __future__ import annotations

import copy
import functools
import json
import re
import textwrap
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import check, frontend, layers
from claude_launcher.cflow2.frontend import compile_text

WF_DIR = Path(claude_launcher.__file__).parent / "workflows"
V1 = WF_DIR / "improv-worker.yaml"
V2 = WF_DIR / "v2" / "improv-worker-v2.yaml"
WORK = WF_DIR / "v2" / "improv-work-v2.yaml"
# reviewer-ensure's steps are one fragment of review-request-common, shared with
# the pre-review procedure review-request (claunch-72cmk): the node's own prompt
# is the fragment reference.
RRC = WF_DIR / "v2" / "review-request-common.yaml"


def _reviewer_ensure_text() -> str:
    return _safe_yaml(RRC)["fragments"]["reviewer-ensure-steps"]
COMMON = WF_DIR / "v2" / "improv-common.yaml"
SELF_IMPROVE = WF_DIR / "v2" / "self-improve-common.yaml"


@functools.lru_cache(maxsize=None)
def _parsed_yaml(path: str, tracked: bool):
    text = Path(path).read_text(encoding="utf-8")
    if tracked:
        return yaml.load(text, Loader=frontend._Loader)  # noqa: S506 - SafeLoader subclass
    return yaml.safe_load(text)


def _safe_yaml(path: Path):
    """``yaml.safe_load`` of a packaged definition file, parsed once per
    process. ``improv-worker-v2.yaml`` is ~880 KB and took ~0.3 s a parse;
    the module parsed it about a hundred times (claunch-3unew). Each caller
    gets its own deep copy, so a test that edits the document edits only its
    copy."""
    return copy.deepcopy(_parsed_yaml(str(path), False))


def _tracked_yaml(path: Path):
    """The same through ``frontend._Loader`` (line-tracking maps, YAML 1.2
    booleans); the copy keeps the ``line``/``key_lines`` attributes."""
    return copy.deepcopy(_parsed_yaml(str(path), True))

# copied from tests/test_beads_protocol.py (not imported: that module is the
# v1 suite and is not edited by this port)
BLOCK_START = "── beads(br) 규칙 — 공통 ──"
BLOCK_END = "것만은 금지다."

# The findings the checker reports. They are accepted, with these reasons:
#   (the `found` and `slices` groups that used to warn concurrent-write-overlap here
#   moved with the work task into improv-work-v2, claunch-5h24e.2 -- their
#   reasons are kept in tests/test_cflow2_round_mode.py, which checks that
#   definition)
ACCEPTED_WARNINGS = {
                     # claunch-0b8dx: no cap on the number of rounds
                     ("unbounded-visits", None),
                     # claunch-yzwut: the one place a worker may merge master --
                     # merge-by-agent's apply step, once per attempt (the
                     # self-merge procedure tries three times). The ban is the
                     # conditional rule master-merge-effect, so the check warns
                     # instead of failing; a fourth entry here is a second
                     # merging node and must be argued for, not added.
                     ("never-effect-when", "round/land/self-merge-run.try/self-merge-apply"),
                     ("never-effect-when", "round/land/self-merge-run.try/self-merge-apply#2"),
                     ("never-effect-when", "round/land/self-merge-run.try/self-merge-apply#3"),
                     # claunch-u7zh7.2: the three wrapup bookkeeping branches
                     # (category-refresh, knowledge-record, glossary-draft) write
                     # to the board through the wrapup store (sqlite WAL, busy
                     # timeout 30 s) and declare no filesystem paths; the runtime
                     # isolates or serializes writers that declare none.
                     ("concurrent-write-overlap", "round/bookkeeping")}

# Every v1 step id -> the v2 labels that carry it.
V1_TO_V2 = {
    "intake": ["intake", "prior-context", "prior-context-fallback", "intake-issue"],
    "issue-check": ["issue-check"],
    "issue-auto": ["issue-auto"],
    "issue-search": ["issue-search"],
    "issue-decision": ["issue-decision"],
    "issue-adopt": ["issue-adopt"],
    "issue-create": ["issue-create"],
    "workspace-check": ["workspace-check"],
    "workspace-ok": ["workspace-ok"],
    "workspace-gate": ["workspace-brief", "workspace-gate"],
    "branch-setup": ["branch-setup"],
    "work": ["work"],
    "test-decision": ["test-decision"],
    "test-skipped": ["test-skipped"],
    "review": ["review", "targeted-test", "tests"],
    "commit": ["commit"],
    "queue-next": ["queue-next"],
    "item-intake": ["item-intake"],
    "stack-cut": ["stack-cut", "stack-landing"],
    "stack-merge": ["cut-wait", "stack-merge"],
    "landing": ["landing"],
    "landing-review": ["landing-review", "landing-review-leader"],
    "rebase": ["merge-ready", "rebase", "align"],
    "reviewer-ensure": ["reviewer-ensure"],
    "peer-review": ["peer-review"],
    "integration-request": ["integration-request"],
    "await-landing": ["await-landing", "landing-watch-loop", "landing-watch",
                      "landing-signal"],
    "landing-withdraw": ["landing-withdraw"],
    "landing-nudge": ["landing-nudge"],
    "landing-declined": ["landing-declined"],
    "rework-gate": ["rework-budget", "rework-auto", "rework-decision", "rework-gate"],
    "landing-declined-hold": ["landing-declined-hold"],
    "landed": ["landed-wait", "landed"],
    "wrapup": ["wrapup", "round-report"],
    "queue-recheck": ["recheck"],
    "stack-round": ["stack-round"],
    # claunch-qau1c: v1's settle-wait timer and settle-stall judgement are the
    # daemon's settle-probe wait and its route in v2
    "settle-check": ["settle-probe", "settle-route", "settle-check"],
    "settle-wait": ["settle-probe"],
    "settle-stall": ["settle-route"],
    "end-gate": ["end-decision"],
    "end-hold": ["end-hold"],
}

# found-issue left the worker's own IR with the found group: the group runs in
# improv-work-v2 and improv-investigation-v2 (claunch-5h24e.2), which reach the
# procedure through `include: [improv-worker-v2]`.
PROCEDURES = {"resolve-issue", "workspace", "item", "land", "settle",
              "worker-round", "queue-recheck", "confirm-landed", "round-kind-set"}

# prior-context, targeted-test and merge-ready are the driver's (claunch-onbdf):
# a read-only delegate has no shell on the claude harness. round-report left
# this set in claunch-1uvx5.6: it is an engine invoke of a forkable procedure
# now, written by a quick-fork of the driver (test_round_report_flow).
DELEGATED: set = set()
DRIVER_RUN = {"prior-context", "targeted-test", "merge-ready"}


def _block(text: str) -> str:
    """The beads block of ``text``, in words: the markers and the comparison
    read word sequences, so a re-wrapped line is not a difference."""
    text = _words(text)
    start = text.find(_words(BLOCK_START))
    assert start >= 0
    end = text.find(_words(BLOCK_END), start)
    assert end >= 0
    return text[start:end + len(_words(BLOCK_END))]


#: claunch-0b8dx (user decision 2026-10-07, v2 only): the v2 copy of the
#: beads block drops v1's self cap and settles on "every issue closed, or a
#: leader HOLD". Apart from DIVERGENCES below, the v2 copy stays the v1
#: block word for word.
V1_ONLY = """self에는 런 단위 상한이 있다: 이 런의 intake 방문 수
(`claunch cflow status --json`의 `visits.intake`)가 10 이상이면 self
대신 pool로 보낸다 — 엔진의 loop guard(max_visits 25)는 26번째
intake에서 런을 사람의 승인(`loop_limit`)으로 세우는데, 그 전에 범위
판단을 상위에게 넘기기 위해서다. 리더는 거부권을 가진다(`update <id>
--assignee ""` + `UNQUEUED by leader: <이유>`); 거부된 이슈는
pool과 같이 상위의 처분을 따른다. 세션이 만든 활성
이슈가 전부 누군가의 손(살아 있는 세션의 assignee, 또는 리더의
`HOLD:` 코멘트)에 있어야 세션이 끝난다 — 워커의 settle-check가"""
V2_INSTEAD = """self에는 회차 수 상한이 없다(claunch-0b8dx). 리더는
거부권을 가진다(`update <id> --assignee ""` + `UNQUEUED by leader:
<이유>`); 거부된 이슈는 pool과 같이 상위의 처분을 따른다. 세션이
만들었거나 배정받은 일감이 전부 closed여야 세션이 끝난다 — 예외는
리더의 `HOLD:` 코멘트뿐이고, 살아 있는 다른 세션에 배정된 것은 그
세션이 닫을 때까지 기다린다(claunch-0b8dx) — 워커의 settle-check가"""


#: claunch-7r1qr (v2 only): a series of related issues (siblings under one
#: parent, children and follow-ups, issues that depend on one already in the
#: batch) lands as one batch -- one PR -- and the batch cap is 10.
V1_ONLY_BATCH = """상한 5개에 닿으면) 배치의 이슈 전부를 in_review로 올려 착지 요청은 한
번이다."""
V2_INSTEAD_BATCH = """상한 10개에 닿으면) 배치의 이슈 전부를 in_review로 올려 착지 요청은 한
번이다. 같은 연속 작업(같은 parent의 형제, 자식·후속, 배치 안 일감에
의존하는 것)은 영역이 달라도 한 배치에 싣고, 배치 안 일감에만 막힌
의존은 blocked로 세지 않는다 — 연속 작업 하나는 PR(착지 요청) 하나다."""

#: claunch-eyz0s.2 gave v2's landing check 4 the tip-carrying marker form, so
#: the shared marker list had to show it -- and it diverged from v1's tip-less
#: spelling. claunch-eyz0s.2.1 ported check 4 to v1, so the two blocks say the
#: same thing again and that divergence is gone: the marker list is no longer
#: in DIVERGENCES, and a re-introduced difference is a test failure, not a
#: silently allowed one.

#: claunch-qau1c (user decisions d-budget, d-labels, 2026-12-03) replaced
#: v2's recheck turns (3 minutes x 10, claunch-7s4sr) and settle-stall
#: (claunch-2wneb) with the daemon's settle-ready probe; the person's
#: disposition stays at the end decision. v1 still waits on its timer.
V1_ONLY_CADENCE = """그것을 확인하고, 미충족이면 settle-wait가 시계로 기다린다(사람이나
상위에게 묻지 않는다). 타이머가 여섯 번 깨우는 동안에도 안 서면
settle-stall로 사람이 처분한다."""
V2_INSTEAD_CADENCE = """그것을 확인한다: 데몬의 probe(`claunch gate settle-ready`)가 60초마다
보드를 읽고, 워커 세션은 자기가 할 동작이 있을 때만 깨어난다(사람이나
상위에게 묻지 않는다, claunch-qau1c). 옮길 주체가 없거나 사람의
게이트만 남았으면, 또는 30분 안에 안 서면 남은 항목의 처분은 종료
결정에서 사람이 한다."""

#: Every declared v2 divergence from the v1 block, as (v1 text, v2 text).
DIVERGENCES = [(V1_ONLY, V2_INSTEAD), (V1_ONLY_BATCH, V2_INSTEAD_BATCH),
               (V1_ONLY_CADENCE, V2_INSTEAD_CADENCE)]


def _words(text: str) -> str:
    return " ".join(text.split())


def _as_v2(v1_block: str) -> str:
    """The v1 block with the declared v2 divergences applied, in words."""
    words = _words(v1_block)
    for v1_only, v2_instead in DIVERGENCES:
        assert words.count(_words(v1_only)) == 1
        words = words.replace(_words(v1_only), _words(v2_instead))
    return words


def _chart():
    return layers.load("improv-worker-v2")


def _at_settle_probe(st) -> bool:
    """The run has reached settle's probe wait (claunch-qau1c): it waits there,
    or -- when the fixture's probe answered 0 on the same tick -- it has
    already passed it."""
    return (any(str(w.get("node") or "").endswith("settle-probe") for w in st.get("waits") or [])
            or "settle-probe" in (st.get("result") or {}))


def _labels(chart) -> set:
    return {n.label for n in chart.nodes.values() if n.label}


#: The target tip a fixture's entry calculation reports (claunch-dkoie).
TARGET_TIP = "c" * 40


def _fixed_measure(doc, measure):
    """Pin the entry calculation (``tests-measure``) to one answer.

    The real procedure asks git for the branch's upstream and its distance
    from HEAD; a fixture's directory is not a repository, so every fixture
    round would fold to the conservative ``preview``. Runtime tests that need
    the other route replace the procedure here. The calculation itself is
    pinned by its own IR test below.
    """
    doc["procedures"]["tests-measure"] = {
        "params": {"mode": {"type": "str", "default": ""},
                   "base": {"type": "str", "default": "master"}},
        "returns": {"ok": {"measure": "str", "target_ref": "str?",
                           "target_tip": "str?", "ahead": "int?", "code": "int?",
                           "why": "str"}},
        "body": [{"return": "ok",
                  "value": {"measure": measure,
                            "target_ref": "refs/remotes/origin/master",
                            "target_tip": TARGET_TIP,
                            "ahead": 2 if measure == "preview" else 0,
                            "code": 0, "why": "fixture"}}],
    }
    return doc


def _coding_item(tmp_path, monkeypatch, approval, measure="preview"):
    """Run the real item route, replacing only the implementation tasks."""
    import json

    from claude_launcher.cflow2 import frontend, inputs, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    doc["body"] = [{"call": "item"}, {"call": "item"}]
    doc.pop("spec", None)
    _fixed_measure(doc, measure)
    for name in ("work", "test-skipped", "test-skipped-user", "commit"):
        doc["nodes"][name] = {"prompt": name}
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    chart = inputs.apply(chart, {} if approval is None else {
        "require_coding_approval": approval,
    })
    kw = {"cwd": str(tmp_path), "scope": "coding", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    return (_start_work(st, kw) if approval is not True else st), kw


def _plan_clear(st, kw):
    """Let the plan stop pass: the probe answers 0, so the plan owes the user
    nothing and the round goes on (claunch-rzepk).

    A test has no probe runner of its own, so the wait would sit forever.
    The helper asserts the run really is at a plan wait, so a route that
    stopped stopping there is red here rather than silently passing the
    assertion that follows.

    Clearing the stop now opens the 30-second window behind it
    (claunch-y9srj): the round raises ``plan-gate-choice`` and waits for an
    answer or for the window to close. No answer is the normal path, so this
    helper lets the window expire — it is what a person who does not click
    gets. A test that wants the question itself asks ``_window_open``."""
    from claude_launcher.cflow2 import runtime

    waits = [w for w in st.get("waits") or []
             if "plan-wait" in str(w.get("node") or "")]
    assert waits, f"no plan wait to clear (tasks {[t['label'] for t in st['tasks']]})"
    st = runtime.wait_tick(kw["now"], lambda cmd, cwd: (0, ""),
                           cwd=kw["cwd"], scope=kw["scope"])
    return _past_work_base(_window_expire(st, kw), kw)


#: The HEAD the fixture's work starts from (the work-base wait's output).
WORK_BASE = "b" * 40


def _past_work_base(st, kw):
    """Let the work-base wait record the HEAD before work (claunch-az237.13):
    the probe prints the SHA, and the run goes on to work. A run that is not
    standing at that wait is returned unchanged."""
    from claude_launcher.cflow2 import runtime

    if not any("work-base" in str(w.get("node") or "") for w in st.get("waits") or []):
        return st
    return runtime.wait_tick(kw["now"], lambda cmd, cwd: (0, WORK_BASE),
                             cwd=kw["cwd"], scope=kw["scope"])


#: How long the start gate's window stands before it releases the round.
WINDOW_SECONDS = 30


def _window_open(st, kw, now=None):
    """Advance the run to the plan-gate window with its question standing."""
    from claude_launcher.cflow2 import runtime

    at = kw["now"] if now is None else now
    st = runtime.wait_tick(at, lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    return st


def _window_asks(st):
    return [a for a in st.get("asks") or []
            if "plan-gate-choice" in str(a.get("label") or "")]


def _window_expire(st, kw, now=None):
    """Close the window unanswered: the run goes on, as skip does."""
    from claude_launcher.cflow2 import runtime

    if not _window_asks(st):
        return st
    at = kw["now"] if now is None else now
    return runtime.wait_tick(at + WINDOW_SECONDS + 1, None,
                             cwd=kw["cwd"], scope=kw["scope"])


def _start_work(st, kw):
    """The gate-less round start: plan-seed, the plan stop, then work.

    Every path that skipped ``coding-plan`` now writes the plan first and
    waits on it (claunch-rzepk 규칙 1·3), so a test that used to find
    ``work`` here crosses both nodes."""
    from claude_launcher.cflow2 import runtime

    if any(t["label"] == "plan-seed" for t in st["tasks"]):
        st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    return _plan_clear(st, kw)


@pytest.mark.parametrize("approval", [None, False])
def test_coding_approval_disabled_preserves_direct_work(tmp_path, monkeypatch, approval):
    st, _ = _coding_item(tmp_path, monkeypatch, approval)
    assert [t["label"] for t in st["tasks"]] == ["work"]
    assert not st.get("asks")


def _approve_item(st, kw, visit, decision):
    """One item through the plain gate: plan, a person's answer, work, done."""
    from claude_launcher.cflow2 import runtime

    [plan] = st["tasks"]
    assert plan["label"] == "coding-plan"
    brief = f"item {visit}: edit workflow and test true/false routing"
    st = runtime.report(plan["instance"], "ok", {"brief": brief}, **kw)
    # the plan stop sits between the plan and the gate (claunch-rzepk)
    st = _plan_clear(st, kw)
    assert not st["tasks"]
    [ask] = st["asks"]
    assert ask["label"] == "coding-approval"
    assert brief in ask["prompt"]
    # urgent: the dashboard raises it on its notification channel (claunch-x76l8.1)
    assert ask["urgent"] is True and ask["resolution"] == "human"
    # both approvals and the reject are the person's answers (claunch-sxdnc)
    assert [o["name"] for o in ask["options"]][:3] == [
        "approve-once", "approve-always", "reject"]
    with pytest.raises(runtime.FlowError, match="not yours to answer"):
        runtime.approve(None, decision=decision, caller="agent", **kw)
    with pytest.raises(runtime.FlowError):
        runtime.report(ask["instance"], "ok", {}, **kw)
    # Time alone must not release a human gate.
    later = runtime.status(**{**kw, "now": 100000.0})
    assert not later["tasks"] and later["asks"]
    runtime.approve(None, decision=decision, reason="plan accepted", **kw)
    return _work_item(runtime.status(**kw), kw)


def _approval_data(kw):
    """The run's $data.coding_approval, read off its state file."""
    import json

    from claude_launcher.cflow2.store import RunStore

    state = json.loads(RunStore(kw["cwd"], kw["scope"]).state_path.read_text(encoding="utf-8"))
    return state["data"]["coding_approval"]


def _work_item(st, kw):
    from claude_launcher.cflow2 import runtime

    st = _past_work_base(st, kw)
    [work] = st["tasks"]
    assert work["label"] == "work"
    st = runtime.report(work["instance"], "ok", {}, **kw)
    st = runtime.select(st["choices"][0]["instance"], "skip", reason="fixture", **kw)
    for label in ("test-skipped", "commit"):
        [task] = st["tasks"]
        assert task["label"] == label
        st = runtime.report(task["instance"], "ok", {}, **kw)
    return st


def test_coding_approval_once_asks_again_on_the_next_item(tmp_path, monkeypatch):
    st, kw = _coding_item(tmp_path, monkeypatch, True)
    for visit in (1, 2):
        st = _approve_item(st, kw, visit, "approve-once")
    assert st["status"] == "done"
    assert _approval_data(kw)["decision"] == "approve-once"


def test_coding_approval_always_skips_the_gate_for_later_items(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _coding_item(tmp_path, monkeypatch, True)
    st = _approve_item(st, kw, 1, "approve-always")
    assert _approval_data(kw)["decision"] == "approve-always"
    # The second item skips the gate, and still stops on the plan: approve-
    # always turns off the gate, not the plan wait (claunch-rzepk 규칙 4).
    assert not st.get("asks")
    st = _plan_clear(runtime.report(_one(st, "plan-seed"), "ok",
                                    {"plan_waiting": 0}, **kw), kw)
    st = _work_item(st, kw)
    assert st["status"] == "done"


def test_coding_approval_always_holds_after_a_reject(tmp_path, monkeypatch):
    """A reject before the approval does not stand in the way of 'always'."""
    from claude_launcher.cflow2 import runtime

    st, kw = _coding_item(tmp_path, monkeypatch, True)
    [plan] = st["tasks"]
    st = runtime.report(plan["instance"], "ok", {"brief": "first"}, **kw)
    st = _plan_clear(st, kw)
    runtime.approve(None, decision="reject", reason="too broad", **kw)
    st = runtime.status(**kw)
    assert _approval_data(kw)["decision"] == "reject"
    st = _approve_item(st, kw, 1, "approve-always")
    assert not st.get("asks")
    # the next item writes its plan first and still stops on it (규칙 4)
    st = _plan_clear(runtime.report(_one(st, "plan-seed"), "ok",
                                    {"plan_waiting": 0}, **kw), kw)
    assert _work_item(st, kw)["status"] == "done"


def test_coding_approval_is_a_false_by_default_boolean_and_human_only():
    doc = _safe_yaml(V2)
    declaration = doc["inputs"]["require_coding_approval"]
    assert declaration["type"] == "bool"  # shared form renders bool as checkbox
    assert declaration["default"] is False
    ask = doc["nodes"]["coding-approval"]["ask"]
    assert ask["otherwise"] == "human"
    assert "from" not in ask and "timeout" not in ask
    assert ask["urgent"] is True


# --------------------------------------------------------------------------- #
# the plan's own decisions stop the round before the gate (claunch-rzepk)
# --------------------------------------------------------------------------- #
def test_the_plan_wait_is_one_node_on_every_path():
    """One wait after the plan step, whether the plan was written by
    ``coding-plan`` (gate path) or ``plan-seed`` (no gate) -- claunch-r3j1o.2.

    It probes ``claunch gate plan-waiting --scope start`` -- the unchosen
    decisions only, claunch-jw1v2 -- (0 clear, 1 still owed, 2 could
    not tell), poll, and cap undecided reads -- but carry no ``seconds``:
    the confirmed rule has no upper bound on "stop until the user decides",
    and a failed read goes to a person instead of releasing the run
    (docs/plan-coding-approval.md 규칙 1)."""
    chart = _chart()
    # settle's closure gate probes the same command (claunch-5sryb); it is
    # tested on its own below
    waits = [n for n in chart.nodes.values() if n.type == "wait"
             and n.get("probe") == ["claunch", "gate", "plan-waiting", "--scope", "start", "--notify"]
             and "closure-wait" not in n.id]
    # the design·investigation rounds wait on the same probe after their record,
    # in their own branch of round-body (claunch-az237.14, tests/test_cflow2_round_mode.py);
    # the work round still has exactly one
    assert [n.label for n in waits] == ["record-plan-wait", "plan-wait"], [n.id for n in waits]
    for n in waits:
        assert "plan-wait" in n.id
        assert n.get("poll") == 30 and n.get("undecided_max") == 3
        assert n.get("seconds") is None
        assert "undecidable" in n.on


def test_coding_plan_reports_the_count_the_wait_reads():
    """The agent's report and the probe read the same number, so a reader of
    the round can see why it stopped."""
    doc = _safe_yaml(V2)
    plan = doc["nodes"]["coding-plan"]
    assert plan["returns"]["ok"]["plan_waiting"] == "int?"
    assert "plan_waiting" in _words(plan["done_when"])
    assert "summary.waiting" in _words(plan["prompt"])


def test_a_plan_decision_stops_the_round_before_the_gate(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _coding_item(tmp_path, monkeypatch, True)
    [plan] = st["tasks"]
    assert plan["label"] == "coding-plan"
    st = runtime.report(plan["instance"], "ok",
                        {"brief": "b", "plan_waiting": 3}, **kw)
    # the gate does not stand while the plan still owes the user a decision
    assert not st.get("asks")
    [wait] = st["waits"]
    assert "plan-wait" in wait["node"]
    # once the plan is clear, the same item reaches the gate
    st = _plan_clear(st, kw)
    [ask] = st["asks"]
    assert ask["label"] == "coding-approval"


def test_a_plan_decision_stops_the_gate_less_round_too(tmp_path, monkeypatch):
    """approve-always and the routing-only path skip ``coding-plan``; the
    plan is written first (``plan-seed``) and the round stops on it there
    too (claunch-rzepk 규칙 1·3)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    [seed] = st["tasks"]
    assert seed["label"] == "plan-seed"
    st = runtime.report(seed["instance"], "ok", {"plan_waiting": 0}, **kw)
    [wait] = st["waits"]
    assert "plan-wait" in wait["node"]
    st = _plan_clear(st, kw)
    assert [t["label"] for t in st["tasks"]] == ["work"]


# --------------------------------------------------------------------------- #
# plan-wait-unclear's two answers (claunch-az237.14.1)
# --------------------------------------------------------------------------- #
# keep-waiting는 ``ok``이고 proceed는 ``skipped``다. 엔진의 catch는 ok가 아닌
# 결과만 받으므로 ``catch: {ok: ...}``는 한 번도 돌지 않았다 — keep-waiting이
# proceed와 같이 다음으로 넘어갔다. 아래는 네 자리 각각에서 두 답을 잰다.
def _unclear_ticks(st, kw, code, times):
    """``code``로 세 번 답하는 probe: 판정 불가 예산(undecided_max 3)을 쓴다."""
    from claude_launcher.cflow2 import runtime

    for t in times:
        st = runtime.wait_tick(t, lambda cmd, cwd: (code, "cannot tell"),
                               cwd=kw["cwd"], scope=kw["scope"])
    return st


def _unclear_answer(st, kw, decision, now):
    from claude_launcher.cflow2 import runtime

    [ask] = [a for a in st.get("asks") or [] if "plan-wait-unclear" in str(a["label"])]
    return runtime.approve(ask["instance"], decision=decision, reason="r",
                           **dict(kw, now=now))


def _round_plan_wait(tmp_path, monkeypatch):
    """The work round at its plan stop (plan-seed reported, plan-wait standing)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    assert any("plan-wait" in w["node"] for w in st["waits"])
    return st, kw


def _round_unclear(tmp_path, monkeypatch, route):
    """Bring the round's plan-wait to plan-wait-unclear by ``route``:
    ``probe`` — the probe could not tell (exit 2), 규칙 1's person ask;
    ``opener`` — exit 3 sent it to plan-round-open, which answered ``unclear``."""
    from claude_launcher.cflow2 import runtime

    st, kw = _round_plan_wait(tmp_path, monkeypatch)
    st = _unclear_ticks(st, kw, 2 if route == "probe" else 3, (31.0, 61.0, 91.0))
    if route == "opener":
        assert not st.get("asks")
        st = runtime.report(_one(st, "plan-round-open"), "unclear",
                            {"reason": "round not opened"}, **dict(kw, now=95.0))
    assert [a["label"] for a in st["asks"]] == ["plan-wait-unclear"]
    return st, kw


@pytest.mark.parametrize("route", ["probe", "opener"])
def test_plan_wait_keep_waiting_writes_the_plan_again(tmp_path, monkeypatch, route):
    """keep-waiting은 계획(plan-seed)부터 다시 돌아 같은 plan 정지에 다시 선다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _round_unclear(tmp_path, monkeypatch, route)
    st = _unclear_answer(st, kw, "keep-waiting", 100.0)
    assert [t["label"] for t in st["tasks"]] == ["plan-seed"]
    assert not st.get("asks")
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0},
                        **dict(kw, now=110.0))
    assert any("plan-wait" in w["node"] for w in st["waits"])


@pytest.mark.parametrize("route", ["probe", "opener"])
def test_plan_wait_proceed_goes_on_past_the_plan_stop(tmp_path, monkeypatch, route):
    """proceed는 plan 정지를 지나 30초 창(plan-gate-choice)으로 간다."""
    st, kw = _round_unclear(tmp_path, monkeypatch, route)
    st = _unclear_answer(st, kw, "proceed", 100.0)
    assert not st["tasks"] and not st.get("waits")
    assert [a["label"] for a in st["asks"]] == ["plan-gate-choice"]


# --------------------------------------------------------------------------- #
# the 30-second window between the plan stop and the next step (claunch-y9srj)
# --------------------------------------------------------------------------- #
def test_the_window_follows_the_plan_wait_and_wraps_thirty_seconds():
    """plan 미결이 0이 된 직후 30초 창이 선다(사용자 지시 2026-11-16).

    창은 ``plan-wait`` 바로 뒤이고 ``timeout: 30``이 그 전부를 감싼다.
    ``else``는 빈 ``seq``다 — 무응답이면 skip과 같이 진행한다는 뜻이고, else가
    없으면 결과가 ``timeout``(비-ok)이라 잡는 곳이 없어 런이 실패한다."""
    chart = _chart()
    window = chart.nodes["round/item/plan-window-deadline"]
    assert window.type == "timeout"
    assert window.get("seconds") == 30
    # the plan stop is the node right before the window, in the same sequence
    body = chart.nodes["round/item/coding-approval-check.else"]
    ids = list(body.get("children") or [])
    assert ids.index("round/item/plan-window") == ids.index("round/item/plan-wait") + 1
    # the else tree is empty: an unanswered window lets the round through
    empty = [n for nid, n in chart.nodes.items()
             if nid.startswith("round/item/plan-window-deadline.else")]
    assert empty and empty[0].type == "seq" and not (empty[0].get("children") or [])


def test_the_window_asks_skip_pause_reject_on_a_human_ask():
    doc = _safe_yaml(V2)
    task = doc["nodes"]["plan-gate-choice"]
    ask = task["ask"]
    assert ask["otherwise"] == "human"
    # no card: not answering is the normal path, so this ask does not wake the
    # person on the dashboard for every visit
    assert "urgent" not in ask
    # no floating card, but the notification history row stays (claunch-az237.5)
    assert ask["criteria"] == ["history-only"]
    assert list(ask["options"]) == ["skip", "pause", "reject"]
    assert ask["options"]["skip"]["outcome"] == "ok"
    assert ask["options"]["pause"]["outcome"] == "window-pause"
    assert ask["options"]["reject"]["outcome"] == "window-reject"
    # the unbranched second question (after pause) has no pause option
    paused = doc["nodes"]["plan-gate-paused"]["ask"]
    assert paused["otherwise"] == "human"
    assert list(paused["options"]) == ["skip", "reject"]


def test_the_window_branches_live_outside_the_timeout_window():
    """pause·reject 갈래는 창 밖 ``catch``에 있다 — 창 안 갈래는 창이 닫힐 때
    함께 취소된다(closure-gate의 실측과 같은 이유)."""
    chart = _chart()
    catch = {nid: n for nid, n in chart.nodes.items()
             if nid.startswith("round/item/plan-window.catch")}
    assert catch, "the window has no catch"
    outs = chart.nodes["round/item/plan-window"].get("catch") or {}
    assert set(outs) == {"window-pause", "window-reject"}
    # the reject branch returns to the plan step, as coding-approval's reject
    rejects = [n for n in catch.values() if n.type == "control"]
    assert rejects, [nid for nid, n in catch.items()]
    for n in rejects:
        assert n.get("op") == "continue"
        assert n.get("target") == "round/item/plan-work"


def test_an_unanswered_window_lets_the_round_go_on(tmp_path, monkeypatch):
    """무응답은 skip과 같다: 30초가 지나면 다음 단계가 선다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    # the plan stop clears and the window's question stands with the run
    st = _window_open(st, kw)
    assert _window_asks(st), st.get("asks")
    [ask] = _window_asks(st)
    assert [o["name"] for o in ask["options"]] == ["skip", "pause", "reject"]
    # nothing answered: the window closes and work is next
    st = _past_work_base(_window_expire(st, kw), kw)
    assert not _window_asks(st)
    assert [t["label"] for t in st["tasks"]] == ["work"]


def test_answering_skip_goes_on_without_waiting_for_the_window(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    st = _window_open(st, kw)
    [ask] = _window_asks(st)
    st = _past_work_base(runtime.approve(ask["instance"], decision="skip", **kw), kw)
    assert [t["label"] for t in st["tasks"]] == ["work"]


def test_the_window_ask_is_history_only_in_the_chart_and_the_open_ask(tmp_path, monkeypatch):
    """30초 창은 floating card를 세우지 않는다(claunch-az237.5): 컴파일된 ask에
    ``history-only``가 실리고, 열린 ask 레코드가 그것을 그대로 싣는다 — 대시보드
    (``app.js`` noticeGatePlacement)가 읽는 값이 그 레코드의 ``criteria``다."""
    from claude_launcher.cflow2 import runtime

    chart = _chart()
    window = [n for nid, n in chart.nodes.items()
              if nid.endswith("/plan-gate-choice")]
    assert window, "plan-gate-choice is not in the chart"
    assert all(n.props["ask"]["criteria"] == ["history-only"] for n in window)
    paused = [n for nid, n in chart.nodes.items()
              if nid.endswith("/plan-gate-paused")]
    assert paused and all(n.props["ask"]["criteria"] == [] for n in paused)

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    st = _window_open(st, kw)
    [ask] = _window_asks(st)
    assert ask["criteria"] == ["history-only"]


def test_answering_pause_asks_again_without_a_deadline(tmp_path, monkeypatch):
    """pause는 창을 다시 여는 것이 아니라 같은 질문을 기한 없이 여는 것이다.

    이 창이 열리는 시점에 ``plan-wait``의 probe는 이미 0이므로, settle 쪽처럼
    「같은 probe로 다시 기다린다」는 pause가 아무것도 하지 않는다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    st = _window_open(st, kw)
    [ask] = _window_asks(st)
    st = runtime.approve(ask["instance"], decision="pause", reason="잠깐 붙잡아 둘게요", **kw)
    # the window's deadline is gone (its instance left the active set) and the
    # second question stands, with no deadline of its own
    assert not any("plan-window-deadline" in str(i) for i in st.get("active") or []), \
        st.get("active")
    asks = [a for a in st.get("asks") or []
            if str(a.get("label") or "").startswith("plan-gate-paused")]
    assert asks, st.get("asks")
    [paused] = asks
    assert [o["name"] for o in paused["options"]] == ["skip", "reject"]
    # the wait with no deadline keeps its card: only the 30 s window is
    # history-only (claunch-az237.5)
    assert paused["criteria"] == []
    # a day of waiting does not release it: nobody but the person can
    later = runtime.status(**{**kw, "now": 90_000.0})
    assert later.get("asks"), "the pause question must stay open"


def test_the_window_pause_is_held_by_the_run_not_the_session(tmp_path, monkeypatch):
    """pause 동안의 억제는 런이 표시한다 — 세션의 reminder pause를 쓰지 않는다."""
    from claude_launcher.cflow2 import runtime
    from claude_launcher.daemon import cflow2_pause

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    st = _window_open(st, kw)
    assert not cflow2_pause.scope_paused(kw["cwd"], kw["scope"])
    [ask] = _window_asks(st)
    runtime.approve(ask["instance"], decision="pause", reason="잠깐", **kw)
    assert cflow2_pause.scope_paused(kw["cwd"], kw["scope"])


def test_answering_reject_goes_back_to_the_plan_step(tmp_path, monkeypatch):
    """reject는 coding-approval의 reject와 같은 도착지다 — 계획을 다시 쓴다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {})
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    st = _window_open(st, kw)
    [ask] = _window_asks(st)
    st = runtime.approve(ask["instance"], decision="reject",
                         reason="계획이 의도와 다르다", **kw)
    assert [t["label"] for t in st["tasks"]] == ["plan-seed"]


def test_the_window_comes_before_the_coding_approval_gate(tmp_path, monkeypatch):
    """순서는 plan 결정 → 30초 창 → 코딩 승인 게이트 → work다(2절 규칙 3)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _coding_item(tmp_path, monkeypatch, True)
    [plan] = st["tasks"]
    st = runtime.report(plan["instance"], "ok", {"brief": "b", "plan_waiting": 3}, **kw)
    st = _window_open(st, kw)
    # the plan stop cleared; the window's question is up and the gate is not
    assert _window_asks(st)
    assert not [a for a in st.get("asks") or [] if a.get("label") == "coding-approval"]
    st = _window_expire(st, kw)
    [ask] = st["asks"]
    assert ask["label"] == "coding-approval"


def test_pre_approval_summary_thread_opens_whenever_the_gate_stands():
    """승인을 구하는 일감이면 항상 사용자 요약 스레드를 연다(사용자 지시,
    th-275cfa) — 끌 수 있는 스위치(입력)가 없고, coding-plan이 그 thread_id를
    반환한다(claunch-vz15z)."""
    doc = _safe_yaml(V2)
    assert "coding_brief_thread" not in doc["inputs"]
    plan = doc["nodes"]["coding-plan"]
    assert "thread_id" in plan["returns"]["ok"]


def test_merge_approval_is_a_false_by_default_boolean_and_human_only():
    # claunch-boxug: the switch gates the landing request itself — same shape
    # as coding approval (bool off by default, person-only, urgent card).
    doc = _safe_yaml(V2)
    declaration = doc["inputs"]["require_merge_approval"]
    assert declaration["type"] == "bool"  # shared form renders bool as checkbox
    assert declaration["default"] is False
    assert declaration["set_by"] == ["user"]
    node = doc["nodes"]["merge-approval"]
    ask = node["ask"]
    assert ask["otherwise"] == "human"
    assert "from" not in ask and "timeout" not in ask
    assert ask["urgent"] is True
    assert set(ask["options"]) == {"approve", "hold"}
    assert ask["options"]["approve"]["outcome"] == "ok"
    assert ask["options"]["hold"]["outcome"] == "hold"
    assert set(node["returns"]) == {"ok", "hold"}


def test_merge_approval_gate_stands_between_peer_review_and_publish():
    # claunch-boxug: with the switch on, the ask sits in land's submit right
    # before publish (the request); a hold ends the round held (freeze), and
    # the off branch is a pass-through so default runs are unchanged.
    # safe_load parses the YAML 1.1 ``on:`` handler key as boolean True —
    # the frontend loader keeps it the string the engine reads.
    from claude_launcher.cflow2 import frontend
    doc = _tracked_yaml(V2)
    land = doc["procedures"]["land"]
    submit = next(s for s in land["body"]
                  if isinstance(s, dict) and s.get("id") == "submit")
    do = submit["loop"]["do"]
    gate = next(s for s in do if isinstance(s, dict)
                and s.get("id") == "merge-approval-gate")
    publish = next(s for s in do if isinstance(s, dict)
                   and s.get("id") == "publish")
    assert do.index(publish) == do.index(gate) + 1
    peer = next(s for s in do if isinstance(s, dict)
                and s.get("id") == "peer-review-loop")
    assert do.index(peer) < do.index(gate)
    cond = gate["cond"][0]["if"]
    assert "$data.inputs.require_merge_approval == true" in cond
    assert gate["cond"][1] == {"else": []}
    hold = gate["cond"][0]["then"][0]["on"]["hold"]
    assert hold["return"] == "held"
    assert hold["value"]["reason"] == \
        "$result['merge-approval'].value.reason"
    assert gate["cond"][0]["then"][0]["seq"] == ["merge-approval"]


# -- session routing (claunch-yl0to) ----------------------------------------


def _routing_item(tmp_path, monkeypatch, values, data=None, items=1, stub_targeted=True,
                  measure="preview"):
    """The real item route with the implementation tasks stubbed, as above,
    plus delegate-work: the routing decisions are what is under test.
    ``stub_targeted=False`` keeps targeted-test's real returns -- a test that
    reports the fields (``skipped`` and the blank numbers) needs that schema."""
    import json

    from claude_launcher.cflow2 import frontend, inputs, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    doc["body"] = [{"call": "item"}] * items
    doc.pop("spec", None)
    _fixed_measure(doc, measure)
    for name in ("work", "test-skipped", "test-skipped-user", "commit", "review"):
        doc["nodes"][name] = {"prompt": name}
    if stub_targeted:
        doc["nodes"]["targeted-test"] = {"prompt": "measure",
                                         "returns": {"ok": {"failed": "int"}}}
    doc["data"].update(data or {})
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    chart = inputs.apply(chart, values)
    kw = {"cwd": str(tmp_path), "scope": "routing", "now": 1.0}
    return runtime.start(chart, caps={}, **kw), kw


def _active_labels(st):
    """The active tasks' labels as the definition wrote them (a task inside a
    called procedure carries its call path as a prefix)."""
    return [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]]


def _one(st, label):
    [task] = st["tasks"]
    # a node inside a called procedure carries its call path ("tests-route/
    # tests-launch"); the last segment is the label the definition wrote
    assert task["label"].rsplit("/", 1)[-1] == label, (task["label"], label)
    return task["instance"]


DELEGATE = {"mode": "delegate", "profile": "ds4", "model": "small", "difficulty": "easy"}
DIRECT = {"mode": "direct", "difficulty": "hard"}
DONE = {"files": ["a.py"], "summary": "s", "tried": [], "child": "c1", "commits": ["abc"]}


def _finish_skip(st, kw):
    from claude_launcher.cflow2 import runtime

    st = runtime.select(st["choices"][0]["instance"], "skip", reason="fixture", **kw)
    for label in ("test-skipped", "commit"):
        st = runtime.report(_one(st, label), "ok", {}, **kw)
    return st


def test_routing_declares_two_human_inputs_off_by_default():
    chart = _chart()
    sch = chart.meta["inputs"]
    assert sch["session_routing"]["type"] == "bool"
    assert sch["session_routing"]["default"] is False
    for name in ("session_routing", "delegate_route"):
        assert sch[name]["set_by"] == ["user"], name
    assert sch["delegate_route"]["default"] == ""
    # claunch-cvife.1: the delegate slot, its input and its built-in default
    slot = chart.meta["routing_slots"]["delegate"]
    assert slot["input"] == "delegate_route"
    assert slot["default"] == {"profile": "ds4", "model": "small"}
    [prompt] = [n.get("prompt") for nid, n in chart.nodes.items()
                if nid.rsplit("/", 1)[-1] == "route-delegate"]
    assert "${data.inputs.delegate_route}" in prompt


def test_the_reviewer_slot_defaults_to_the_large_tier():
    """claunch-diyqv (사용자 스레드 th-6b3268): reviewer 스폰에 모델 등급 정의를
    넣고, 아무것도 정하지 않은 회차에서는 `large` 등급으로 떨어지게 한다.

    등급만 적는 형태(`{model: large}`)는 profile을 비워 두는 것이 핵심이다 —
    이 세션이 어떤 profile로 돌든 리뷰어는 그 profile을 물려받고 등급만 올라간다.
    """
    chart = _chart()
    slot = chart.meta["routing_slots"]["reviewer"]
    assert slot["default"] == {"model": "large"}
    assert "profile" not in slot["default"]
    # the slot carries a model at all -- `model: false` said the fixed choice
    # had no model to pass, which contradicted the default above
    assert slot["model"] is True
    assert slot["input"] == "reviewer_route"
    # an untouched run falls back to this declaration, so the tier reaches the
    # spawn without anyone setting it
    assert "`large` 등급" in " ".join(slot["help"].split())


def test_routing_without_a_gate_follows_the_plans_recommendation(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {"session_routing": True})
    plan = {"brief": "edit a.py", "difficulty": "easy", "recommend": "delegate", "why": "one file"}
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok", plan, **kw), kw)
    assert not st.get("asks")  # no gate: nobody is asked
    st = runtime.report(_one(st, "route-planned"), "ok", DELEGATE, **kw)
    # the delegate does the work in place of `work`
    st = runtime.report(_one(st, "delegate-work"), "ok", DONE, **kw)
    assert _finish_skip(st, kw)["status"] == "done"


def test_routing_hard_plan_keeps_the_work_here(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {"session_routing": True})
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok",
                    {"brief": "b", "difficulty": "hard", "recommend": "direct"}, **kw), kw)
    st = runtime.report(_one(st, "route-planned"), "ok", DIRECT, **kw)
    st = runtime.report(_one(st := _past_work_base(st, kw), "work"), "ok", {}, **kw)
    assert _finish_skip(st, kw)["status"] == "done"


@pytest.mark.parametrize("answer, route, worker", [
    ("approve-as-planned", "route-planned", "delegate-work"),
    ("approve-no-delegate", "route-direct", "work"),
    ("approve-down-delegate", "route-delegate", "delegate-work"),
    ("approve-always", "route-planned", "delegate-work"),
])
def test_routing_gate_offers_five_answers(tmp_path, monkeypatch, answer, route, worker):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch,
                           {"session_routing": True, "require_coding_approval": True})
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok",
                    {"brief": "b", "difficulty": "easy", "recommend": "delegate"}, **kw), kw)
    [ask] = st["asks"]
    assert ask["label"] == "coding-approval-routing" and ask["urgent"] is True
    assert [o["name"] for o in ask["options"]][:5] == [
        "approve-as-planned", "approve-no-delegate", "approve-down-delegate",
        "approve-always", "reject"]
    with pytest.raises(runtime.FlowError, match="not yours to answer"):
        runtime.approve(None, decision=answer, caller="agent", **kw)
    runtime.approve(None, decision=answer, reason="r", **kw)
    st = runtime.status(**kw)
    value = DIRECT if route == "route-direct" else DELEGATE
    st = runtime.report(_one(st, route), "ok", value, **kw)
    st = runtime.report(_one(st := _past_work_base(st, kw), worker), "ok", DONE, **kw)
    assert _finish_skip(st, kw)["status"] == "done"


def test_routing_gate_always_follows_the_plan_without_asking_again(tmp_path, monkeypatch):
    """approve-always on the routing gate: later items go the plan's way and
    nobody is asked (claunch-sxdnc)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch,
                           {"session_routing": True, "require_coding_approval": True}, items=2)
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok",
                    {"brief": "b", "difficulty": "hard", "recommend": "direct"}, **kw), kw)
    runtime.approve(None, decision="approve-always", reason="r", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-planned"), "ok", DIRECT, **kw)
    st = _finish_skip(runtime.report(_one(st := _past_work_base(st, kw), "work"), "ok", {}, **kw), kw)
    # the second item: the plan is still written (routing needs it), the gate is not
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok",
                    {"brief": "b2", "difficulty": "easy", "recommend": "delegate"}, **kw), kw)
    assert not st.get("asks")
    st = runtime.report(_one(st, "route-planned"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), "ok", DONE, **kw)
    assert _finish_skip(st, kw)["status"] == "done"


@pytest.mark.parametrize("routing", [True, False])
def test_reject_rewrites_the_plan(tmp_path, monkeypatch, routing):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch,
                           {"session_routing": routing, "require_coding_approval": True})
    for visit in (1, 2):
        st = runtime.report(_one(st, "coding-plan"), "ok", {"brief": f"plan {visit}"}, **kw)
        st = _plan_clear(st, kw)
        [ask] = st["asks"]
        assert f"plan {visit}" in ask["prompt"]
        if visit == 1:
            if routing:
                runtime.approve(None, decision="reject", reason="too broad", **kw)
            else:
                # the plain approval's reject is an option too (claunch-sxdnc)
                runtime.approve(None, decision="reject", reason="too broad", **kw)
            st = runtime.status(**kw)
    assert ask["label"] == ("coding-approval-routing" if routing else "coding-approval")


@pytest.mark.parametrize("outcome", ["escalated", "failed"])
def test_a_stopped_delegate_asks_the_person(tmp_path, monkeypatch, outcome):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {"session_routing": True})
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok",
                    {"brief": "b", "difficulty": "easy", "recommend": "delegate"}, **kw), kw)
    st = runtime.report(_one(st, "route-planned"), "ok", DELEGATE, **kw)
    stopped = ({"reason": "needs a design call", "commits": [], "remaining": "all"}
               if outcome == "escalated" else {"reason": "spawn refused"})
    st = runtime.report(_one(st, "delegate-work"), outcome, stopped, **kw)
    [ask] = st["asks"]
    assert ask["label"] == "delegated-rework-approval"
    assert ask["resolution"] == "human" and ask["urgent"] is True
    assert [o["name"] for o in ask["options"]][:3] == ["rework-direct", "rework-delegate", "reject"]
    # rework-delegate: delegate again with the same setting
    runtime.approve(None, decision="rework-delegate", reason="try again", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-delegate"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), outcome, stopped, **kw)
    # rework-direct: this session takes it over
    runtime.approve(None, decision="rework-direct", reason="mine now", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-direct"), "ok", DIRECT, **kw)
    st = runtime.report(_one(st := _past_work_base(st, kw), "work"), "ok", {}, **kw)
    assert _finish_skip(st, kw)["status"] == "done"


def test_a_stopped_delegate_rejected_goes_back_to_the_plan(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {"session_routing": True})
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok", {"brief": "b", "recommend": "delegate"}, **kw), kw)
    st = runtime.report(_one(st, "route-planned"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), "escalated",
                        {"reason": "r", "commits": [], "remaining": "x"}, **kw)
    runtime.approve(None, decision="reject", reason="plan again", **kw)
    # marked direct first, so the plan is rewritten instead of the gate reopening
    st = runtime.report(_one(runtime.status(**kw), "route-direct"), "ok", DIRECT, **kw)
    assert _one(st, "coding-plan")


def test_a_failed_parent_test_on_delegated_work_asks_the_person(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {"session_routing": True})
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok", {"brief": "b", "recommend": "delegate"}, **kw), kw)
    st = runtime.report(_one(st, "route-planned"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), "ok", DONE, **kw)
    st = runtime.select(st["choices"][0]["instance"], "run", reason="fixture", **kw)
    st = _launch(st, kw)
    st = runtime.report(_one(st, "review"), "ok", {}, **kw)
    st = _tests_wait_over(st, kw)
    st = runtime.report(_one(st, "targeted-test"), "ok", {"failed": 2}, **kw)
    [ask] = st["asks"]
    assert ask["label"] == "delegated-rework-approval"
    runtime.approve(None, decision="rework-direct", reason="fix here", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-direct"), "ok", DIRECT, **kw)
    # the test loop goes on with this session: the next failure asks nobody
    st = _launch(st, kw)
    st = runtime.report(_one(st, "review"), "ok", {}, **kw)
    st = _tests_wait_over(st, kw)
    st = runtime.report(_one(st, "targeted-test"), "ok", {"failed": 1}, **kw)
    assert not st.get("asks")
    st = _launch(st, kw)
    st = runtime.report(_one(st, "review"), "ok", {}, **kw)
    st = _tests_wait_over(st, kw)
    st = runtime.report(_one(st, "targeted-test"), "ok", {"failed": 0}, **kw)
    st = runtime.report(_one(st, "commit"), "ok", {}, **kw)
    assert st["status"] == "done"


def _failed_parent_test(tmp_path, monkeypatch):
    """Delegated work whose parent targeted test fails once."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {"session_routing": True})
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok", {"brief": "b", "recommend": "delegate"}, **kw), kw)
    st = runtime.report(_one(st, "route-planned"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), "ok", DONE, **kw)
    st = runtime.select(st["choices"][0]["instance"], "run", reason="fixture", **kw)
    st = _launch(st, kw)
    st = runtime.report(_one(st, "review"), "ok", {}, **kw)
    st = _tests_wait_over(st, kw)
    st = runtime.report(_one(st, "targeted-test"), "ok", {"failed": 2}, **kw)
    return st, kw


@pytest.mark.parametrize("outcome", ["escalated", "failed"])
def test_a_redelegated_child_that_stops_asks_again(tmp_path, monkeypatch, outcome):
    """The test-failure path's rework-delegate: a child that stops again is
    caught by the same gate instead of failing the run (review of fb313ba9)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _failed_parent_test(tmp_path, monkeypatch)
    runtime.approve(None, decision="rework-delegate", reason="again", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-delegate"), "ok", DELEGATE, **kw)
    stopped = ({"reason": "r", "commits": [], "remaining": "x"}
               if outcome == "escalated" else {"reason": "spawn refused"})
    st = runtime.report(_one(st, "delegate-work"), outcome, stopped, **kw)
    assert st["status"] != "failed"
    [ask] = st["asks"]
    assert ask["label"] == "delegated-rework-approval"
    # rework-delegate once more: the loop retries and stops at the gate again
    runtime.approve(None, decision="rework-delegate", reason="again", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-delegate"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), outcome, stopped, **kw)
    # then rework-direct: this session fixes it in the test loop's next review
    runtime.approve(None, decision="rework-direct", reason="mine", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-direct"), "ok", DIRECT, **kw)
    st = _launch(st, kw)
    st = runtime.report(_one(st, "review"), "ok", {}, **kw)
    st = _tests_wait_over(st, kw)
    st = runtime.report(_one(st, "targeted-test"), "ok", {"failed": 0}, **kw)
    st = runtime.report(_one(st, "commit"), "ok", {}, **kw)
    assert st["status"] == "done"


def test_a_redelegated_child_that_finishes_goes_on_testing(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _failed_parent_test(tmp_path, monkeypatch)
    runtime.approve(None, decision="rework-delegate", reason="again", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-delegate"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), "ok", DONE, **kw)
    st = _launch(st, kw)
    st = runtime.report(_one(st, "review"), "ok", {}, **kw)
    st = _tests_wait_over(st, kw)
    st = runtime.report(_one(st, "targeted-test"), "ok", {"failed": 0}, **kw)
    st = runtime.report(_one(st, "commit"), "ok", {}, **kw)
    assert st["status"] == "done"


def test_a_failed_parent_test_rejected_rewrites_the_plan(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _failed_parent_test(tmp_path, monkeypatch)
    runtime.approve(None, decision="reject", reason="plan again", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-direct"), "ok", DIRECT, **kw)
    assert _one(st, "coding-plan")


def test_delegated_work_sent_back_by_review_asks_first(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(
        tmp_path, monkeypatch, {"session_routing": True},
        data={"route": DELEGATE, "land_out": {"reason": "CHANGES REQUESTED", "rework": True}})
    assert not st["tasks"]
    [ask] = st["asks"]
    assert ask["label"] == "delegated-rework-approval"
    assert "CHANGES REQUESTED" in ask["prompt"]
    runtime.approve(None, decision="reject", reason="new plan", **kw)
    st = runtime.report(_one(runtime.status(**kw), "route-direct"), "ok", DIRECT, **kw)
    # rejected: back to the plan, and the gate does not reopen
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok", {"brief": "b2", "recommend": "direct"}, **kw), kw)
    st = runtime.report(_one(st, "route-planned"), "ok", DIRECT, **kw)
    assert _one(st := _past_work_base(st, kw), "work")


def test_routing_off_keeps_todays_path_even_with_a_delegate_route(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {},
                           data={"route": DELEGATE, "land_out": {"rework": True}})
    st = _start_work(st, kw)
    assert [t["label"] for t in st["tasks"]] == ["work"]
    assert not st.get("asks")


# -- compile and check -------------------------------------------------------


def test_compiles_with_no_check_errors_and_only_accepted_warnings():
    findings = check.check(_chart())
    assert [str(f) for f in findings if f.level == "error"] == []
    warned = {(f.code, f.node) for f in findings if f.level == "warning"}
    assert warned <= ACCEPTED_WARNINGS, warned


# -- do: run binding (claunch-s6559.1) ---------------------------------------


def test_remote_setup_binds_the_landing_gates_into_data():
    """remote-setup read two gates by transcribing their output in prose.
    The engine now measures them at the node's entry and leaves the verdict
    in ``data``; the names are read here and in the ``when:`` guards, so a
    rename cannot land in one place only (s7435 plan-accept condition 2).

    The fallback (condition 1) is part of the same shape: every exit code
    the two commands can produce is in ``allow_exit``, so a gate verdict
    never fails the node -- the agent path in the prompt takes over instead.
    """
    node = _chart().by_label("remote-setup")
    assert "process.run" in node.get("effects")
    entries = [op for op in node.get("do") or [] if op.get("op") == "run"]
    shapes = sorted((e["into"], e["select"]["path"], tuple(e["allow_exit"]), e["at"])
                    for e in entries)
    assert shapes == sorted([
        ("landing_target", "base.branch", (0, 1, 2), "enter"),   # --repo <worktree>
        ("landing_target", "base.branch", (0, 1, 2), "enter"),   # no worktree
        ("preflight", "ready", (0, 1), "enter"),                 # --cwd <worktree>
        ("preflight", "ready", (0, 1), "enter"),                 # no worktree
    ])
    # both branches of the work-location guard are covered, so a round with
    # no worktree still measures the same two gates
    assert sorted((e["when"], e["into"]) for e in entries) == [
        ("$data.workspace_move.worktree != null", "landing_target"),
        ("$data.workspace_move.worktree != null", "preflight"),
        ("$data.workspace_move.worktree == null", "landing_target"),
        ("$data.workspace_move.worktree == null", "preflight"),
    ]
    assert [e["parse"] for e in entries] == ["json"] * 4


def test_the_bound_gate_names_are_declared_in_one_place():
    """An ``into`` path that no ``data:`` line declares is a typo the engine
    only finds at run time; and a second declaration is a name defined
    twice."""
    doc = _safe_yaml(V2)
    for name in ("landing_target", "preflight"):
        assert set(doc["data"][name]) == {"code", "stdout", "stderr", "value", "selected"}
    text = V2.read_text(encoding="utf-8")
    for name in ("landing_target", "preflight"):
        assert text.count(f"  {name}: {{code: null") == 1


def test_remote_setup_reads_the_bound_values_and_keeps_the_hand_path():
    prompt = _chart().by_label("remote-setup").get("prompt")
    assert "data.landing_target" in prompt and "data.preflight.value" in prompt
    # the fallback phrase the wired section must carry: an empty record means
    # the agent runs the same commands by hand
    assert "0a." in prompt


def test_meta():
    meta = _chart().meta
    assert meta["default_role"] is None
    assert meta["filter_roles"] == {"type": "whitelist", "roles": ["worker"]}
    assert meta["default_child_cflow"] == "improv-worker-v2"


def test_common_compiles_on_its_own():
    chart = layers.load("improv-common")
    assert [str(f) for f in check.check(chart) if f.level == "error"] == []


# -- v1 coverage -------------------------------------------------------------


def test_every_v1_step_is_mapped():
    v1 = _safe_yaml(V1)
    assert set(v1["steps"]) == set(V1_TO_V2)
    assert len(V1_TO_V2) == 41


def test_every_mapped_label_exists_in_the_ir():
    labels = _labels(_chart())
    missing = {k: [l for l in v if l not in labels] for k, v in V1_TO_V2.items()}
    assert {k: v for k, v in missing.items() if v} == {}


def test_the_mapping_table_in_the_header_names_every_v1_step():
    head = V2.read_text(encoding="utf-8").split("\nparams:", 1)[0]
    for step in V1_TO_V2:
        assert f"#   {step} " in head, step


# -- procedures --------------------------------------------------------------


def test_procedures_are_present_in_the_ir():
    procs = {n.props.get("proc") for n in _chart().nodes.values() if n.type == "scope"}
    assert PROCEDURES <= procs


def test_worker_round_is_callable_from_an_including_definition():
    pm = textwrap.dedent("""\
        cflow: 2
        name: pm-like
        include: [improv-worker-v2]
        body:
          - id: wait-board
            wait:
              probe: "claunch beads list --assignee $CLAUNCH_SESSION --json"
              poll: 300
              describe: 보드에 배정이 생길 때까지 기다린다
          - id: one
            call: worker-round
            with: {verify: "uv run --no-sync python tools/changed_tests.py"}
          - call: settle
        """)
    chart = compile_text(pm, source="pm-like.yaml", resolve_include=layers.resolver())
    assert [str(f) for f in check.check(chart) if f.level == "error"] == []
    procs = {n.props.get("proc") for n in chart.nodes.values() if n.type == "scope"}
    assert {"worker-round", "resolve-issue", "workspace", "item", "land", "settle"} <= procs


def test_land_returns_landed_held_rework():
    doc = _safe_yaml(V2)
    land = doc["procedures"]["land"]
    # blocked is the fourth (claunch-improver-integration-request-blocked-o6paj):
    # "the landing request was not raised because it is blocked" had no
    # declared outcome, so it could only be reported as the engine's fail.
    # pr-submitted is the fifth (claunch-ijkge): auto_merge=false stops at PR
    # submission and the person merges, so that ending needs its own outcome
    # rather than leaving the round as a merge the workflow did not do.
    # tests-pending (claunch-uucld): a header-bar defer closes the round before the request
    assert set(land["returns"]) == {"landed", "held", "rework", "blocked", "pr-submitted",
                                    "tests-pending"}
    assert set(land["params"]) == {"mode", "allow"}


# -- delegation, effects, rules, spec ---------------------------------------


def test_delegation_points():
    chart = _chart()
    delegated = {n.label for n in chart.nodes.values()
                 if n.type == "task" and n.executor == ["session", "subagent", "inline"]}
    assert delegated == DELEGATED
    for n in chart.nodes.values():
        if n.label in DELEGATED:
            assert n.props["returns"], n.label


def test_every_task_declares_effects():
    for n in _chart().nodes.values():
        if n.type == "task":
            # An ask can only wait for an answer and explicitly declare no
            # effects. Missing effects declarations are still rejected.
            if n.props.get("ask") and n.props.get("effects_declared"):
                continue
            assert n.props.get("effects"), n.label


# -- user questions go through ask-user (docs/cflow-v2.md 2.10) -------------

USER_QUESTIONS = {
    "issue-decision": ["adopt", "create", "none"],
    "cut-unreachable-choice": ["confirmed", "held"],
    "landed-unclear-choice": ["confirmed", "held"],
    "rework-decision": ["rework", "hold"],
    "end-decision": ["end", "hold", "new-task", "self-improve", "auto-release"],
    "release-decision": ["end", "hold", "new-task"],
    "self-improve-align": ["register", "revise", "drop"],
}
#: The two PR-medium questions go through the pr-or-local skeleton
#: (claunch-yq80p.11): the label is the skeleton's call, the ask-user calls
#: are inside it.
PR_QUESTIONS = ("medium-blocked", "publish-blocked")

#: Asked of a person, and of the child's parent session too (claunch-rbn72):
#: the end-of-round questions. Without a parent the definition behaves as
#: before -- the ask falls to the person the moment it opens.
PARENT_QUESTIONS = ("end-decision", "release-decision")


def _asked(chart, wrapper):
    """A ``call: ask-user`` with ``cases`` is a seq [call, cond]; the choices
    are the cases keys (docs 2.10, cases)."""
    assert wrapper.type == "seq" and wrapper.get("cases"), wrapper.id
    call = chart.node(wrapper.get("children")[0])
    assert call.type == "scope" and call.get("proc") == "ask-user", wrapper.id
    return wrapper.get("cases"), call.get("with_")


#: The ``chooser: user`` chooses this definition keeps. The decisions listed
#: above go through ask-user (63d53352, claunch-yq80p.8).
#: Named exactly; no pattern or prefix match.
#: (test-skip-gate and integration-test-skip-gate were listed here until
#: claunch-az237.8.1 removed both: a person's skip of a running test is the
#: window verdict from the header bar, read from the run's exit and receipt.
#: browser-skip-gate and integration-browser-skip-gate went with
#: claunch-rq1x6. test-continue-gate (claunch-uucld), the button beside the
#: landing-tree measurement, went with claunch-az237.8.4: the header bar's
#: Defer reaches that measurement now.)
USER_CHOOSE_ALLOWED = frozenset({
                                 # the person's disposition during the 30-minute
                                 # blocked wait (claunch-az237.6)
                                 "blocked-disposition",
                                 # the moment a batch item ends non-ok
                                 # (claunch-fmgx1, user decision): retry that
                                 # item once in this round, or record WORK FAIL
                                 # and send the batch's other commits to the
                                 # landing path. Wrapped in a 300-second
                                 # timeout whose expiry takes the fail branch,
                                 # so an unattended round does not stop here.
                                 "item-fail-gate"})


def _integration_validation_run(tmp_path, *, review_step=False):
    import json
    from claude_launcher.cflow2 import frontend, runtime

    doc = _tracked_yaml(V2)
    loop = _find_id(doc["procedures"]["land"]["body"], "integration-validation-loop")
    before = ["review-sentinel"] if review_step else []
    if review_step:
        doc["nodes"]["review-sentinel"] = {"prompt": "review"}
    doc["body"] = [{"id": "submit", "loop": {"while": "true", "max": 3,
                   "do": [*before, loop, {"break": "submit"}]}}]
    doc.pop("spec", None)
    doc["nodes"]["integration-request"].pop("triggers", None)
    doc["nodes"]["integration-request"].pop("do", None)
    # a moved work location sends merge-measure straight to the merge-ready
    # task these drives report (the probe's routes: test_merge_ready_stale_gate,
    # claunch-1uvx5.5)
    doc["data"]["workspace_move"]["worktree"] = "/elsewhere"
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    kw = {"cwd": str(tmp_path), "scope": "integration-check", "now": 1.0}
    return runtime.start(chart, caps={}, **kw), kw


def _gate(code):
    return {"code": code, "verdict": f"code {code}", "target": "master", "output": ""}


def test_integration_validation_retries_without_a_skip_gate(tmp_path):
    """claunch-ary2g: every pass measures merge_ready first; the validation
    (preview re-measure) runs on 1, and the request leaves only on 0.
    claunch-az237.8.1: no choice opens beside the re-measure -- a person
    skips it from the header bar, and the validation reads that verdict."""
    from claude_launcher.cflow2 import runtime

    st, kw = _integration_validation_run(tmp_path)
    st = runtime.report(_one(st, "merge-ready"), "ok", _gate(1), **kw)
    assert st["choices"] == [], st["choices"]
    evidence = {"tip": "a", "target": "b", "evidence": "re-measured"}
    st = runtime.report(_one(st, "integration-validation"), "ok",
                        {**evidence, "state": "retry"}, **kw)
    st = runtime.report(_one(st, "merge-ready"), "ok", _gate(1), **kw)
    st = runtime.report(_one(st, "integration-validation"), "ok",
                        {**evidence, "state": "ready"}, **kw)
    assert st["choices"] == []
    # ready alone does not send the request: the gate is measured again
    st = runtime.report(_one(st, "merge-ready"), "ok", _gate(0), **kw)
    st = runtime.report(_one(st, "integration-request"), "retry",
                        {"reason": "target changed"}, **kw)
    st = runtime.report(_one(st, "merge-ready"), "ok", _gate(0), **kw)
    st = runtime.report(_one(st, "integration-request"), "ok",
                        {"tip": "a", "issues": ["issue"]}, **kw)
    assert st["status"] == "done"


def test_integration_changed_tip_returns_to_review(tmp_path):
    from claude_launcher.cflow2 import runtime

    st, kw = _integration_validation_run(tmp_path, review_step=True)
    st = runtime.report(_one(st, "review-sentinel"), "ok", {}, **kw)
    st = runtime.report(_one(st, "merge-ready"), "ok", _gate(1), **kw)
    st = runtime.report(_one(st, "integration-validation"), "ok",
                        {"tip": "new", "target": "base", "evidence": "changed",
                         "state": "review"}, **kw)
    assert _one(st, "review-sentinel")


def _is_persons_choose(node):
    """Whether a ``choose`` is a person's, however its chooser is spelled.

    Read through ``ir.chooser_set``: the spelling may be the scalar ``user``
    or the list ``[user, parent]`` (claunch-rbn72.3), and a raw string
    comparison would read the list as "not a person's gate" and let an
    unlisted one through."""
    from claude_launcher.cflow2 import ir

    return node.type == "choose" and ir.CHOOSER_USER in ir.chooser_set(node)


def _unlisted_user_chooses(chart):
    return [n.label or n.id for n in chart.nodes.values()
            if _is_persons_choose(n)
            and (n.label or n.id) not in USER_CHOOSE_ALLOWED]


def test_no_user_choose_is_left():
    chart = _chart()
    assert _unlisted_user_chooses(chart) == []
    # the allowed one is really there (a rename must update the list)
    assert {n.label for n in chart.nodes.values() if _is_persons_choose(n)} == USER_CHOOSE_ALLOWED


def test_a_user_choose_outside_the_allowed_list_is_still_refused():
    """The negative case: any other ``chooser: user`` choose -- including one
    whose name only starts like the allowed one -- is reported."""
    import json

    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    doc["nodes"]["work"] = {"prompt": "work"}
    doc["body"] = [
        {"call": "item"},
        {"id": "test-skip-gate-2", "choose": {
            "chooser": "user", "prompt": "p",
            "options": {"a": {"description": "a", "then": []},
                        "b": {"description": "b", "then": []}}}},
    ]
    doc.pop("spec", None)
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    assert _unlisted_user_chooses(chart) == ["test-skip-gate-2"]


def test_user_questions_call_ask_user_with_fixed_choices_and_reasons():
    chart = _chart()
    labelled = {n.label: n for n in chart.nodes.values() if n.label}
    for label, choices in USER_QUESTIONS.items():
        if label == "end-decision":
            # claunch-vd7ai: the answer's branches stand outside the 300 s
            # window, so this ask carries no `cases` of its own. Its choices
            # stay fixed in `with.choices`, and the branches are the case keys
            # of the `end-route` call that reads the bound answer.
            ask = chart.nodes["settle/end-decision"]
            assert ask.type == "scope" and ask.get("proc") == "ask-user", label
            w = ask.get("with_")
            assert w["choices"] == {"lit": choices}, label
            assert w["require_reason"] == {"lit": True}, label
            assert chart.nodes["settle/end-route"].get("cases") == [*choices, "timeout"], label
        else:
            cases, w = _asked(chart, labelled[label])
            assert cases == choices, label
            assert w["choices"] == {"lit": choices}, label
            assert w["require_reason"] == {"lit": True}, label
        if label in PARENT_QUESTIONS:
            # the two end-of-round questions are also the parent session's
            # (claunch-rbn72): a person who walked away does not hold the
            # child's slot for ever
            assert w["from"] == {"lit": [{"role": "parent"}]}, label
            # hold is the parent's too (claunch-oggj8, user instruction th-451b16)
            assert w["delegate"] == {"lit": {"allow": ["end", "hold", "new-task"]}}, label
        else:
            assert "from" not in w, f"{label}: a user question has no other responder"
    for label in PR_QUESTIONS:
        skeleton = labelled[label]
        assert skeleton.type == "scope" and skeleton.get("proc") == "pr-or-local", label
        inner = [n for n in chart.nodes.values()
                 if n.get("cases") and skeleton.id in chart.ancestors(n.id)]
        assert len(inner) == 2, label  # blocked and failed share the handler
        for wrapper in inner:
            cases, w = _asked(chart, wrapper)
            assert cases == ["retry", "local"] and w["require_reason"] == {"lit": True}
            assert "from" not in w


def test_no_ask_user_is_followed_by_a_hand_written_decision_cond():
    """claunch-yq80p.11: the branch on an answer is cases, so a misspelt
    choice cannot compile."""
    text = V2.read_text(encoding="utf-8")
    assert ".decision ==" not in text


def test_rules_and_master_merge_invariant():
    chart = _chart()
    assert {"no-master-merge", "no-premature-rebase", "scope-discipline"} <= set(chart.rules)
    doc = _safe_yaml(V2)
    rule = doc["rules"]["no-master-merge"]
    assert "claunch-97knp" in rule["why"]
    # claunch-yzwut: the unconditional never_effect invariant could not admit
    # merge-by-agent's merge, so the static ban moved to the conditional rule
    # master-merge-effect. The text everyone reads stays in no-master-merge.
    assert "no-master-merge" not in (chart.spec.get("invariants") or {})
    ban = chart.rules["master-merge-effect"]
    assert ban["effect"] == {"deny": "git.merge", "target": "master"}
    assert ban["when"] == "$data.self_merge.armed != true"
    assert ban["deliver"] == []
    assert "claunch-yzwut" in rule["why"]
    assert chart.spec["paths"]["review-before-self-merge"]["must_pass"] == ["peer-review"]
    assert chart.spec["paths"]["settle-before-end"]["must_pass"] == ["settle"]


# -- allow_work_on_main (claunch-cetzf.2) / require_plan_closure (claunch-5sryb)

MODE = "$result['branch-setup'].value.mode"

def _procedure_run(tmp_path, monkeypatch, body, values, data=None):
    """A run of the real definition with ``body`` replaced and ``values``
    applied as start inputs."""
    import json

    from claude_launcher.cflow2 import frontend, inputs, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    doc["body"] = body
    if data:
        doc.setdefault("data", {}).update(data)
    doc.pop("spec", None)
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    chart = inputs.apply(chart, values)
    kw = {"cwd": str(tmp_path), "scope": "p", "now": 1.0}
    return runtime.start(chart, caps={}, **kw), kw


def _branch_path(mode):
    """The path node result a branch-setup engine task reads (claunch-u7zh7)."""
    return {"branch": "master" if mode == "main" else "s-x", "base": "master",
            "base_hash": "0" * 40, "shared": False, "mode": mode}


def test_allow_work_on_main_is_a_user_input_read_by_the_branch_nodes():
    from claude_launcher.cflow2 import inputs

    chart = _chart()
    decl = chart.meta["inputs"]["allow_work_on_main"]
    assert decl["type"] == "bool" and decl["default"] is False
    assert decl["set_by"] == ["user"]
    # the input decides the branch plan and the in-place step; every node
    # after branch-setup reads the mode the join recorded, so a mid-round
    # change cannot desync the landing
    assert chart.rules["branch-on-main"]["when"] == "$data.inputs.allow_work_on_main == true"
    assert chart.rules["branch-on-main"]["deliver"] == ["branch-plan", "branch-in-place"]
    assert chart.rules["no-master-commit"]["when"] == f"{MODE} != 'main'"
    assert chart.rules["work-on-main"]["when"] == f"{MODE} == 'main'"
    assert "branch-setup" not in chart.rules["no-master-commit"]["deliver"]
    assert "branch-setup" not in chart.rules["work-on-main"]["deliver"]
    # the merge ban's text stays unconditional; its static effect is the
    # conditional rule master-merge-effect (claunch-yzwut), whose condition is
    # the self-merge mark and never the work-on-main mode
    assert "when" not in chart.rules["no-master-merge"]
    assert chart.rules["no-master-merge"].get("effect") is None
    assert chart.rules["master-merge-effect"]["effect"] == {"deny": "git.merge",
                                                           "target": "master"}
    assert MODE not in chart.rules["master-merge-effect"]["when"]
    assert "master 체크아웃 후 커밋" not in chart.rules["no-master-merge"]["text"]
    deps = inputs.dependencies(chart)["allow_work_on_main"]
    assert deps["conditional"] == ["branch-on-main"]
    for label in ("branch-plan", "branch-in-place"):
        node = next(n for n in chart.nodes.values() if n.label == label)
        assert "branch-on-main" in node.get("rules")
        assert not {"no-master-commit", "work-on-main"} & set(node.get("rules"))
        # neither conditional text is baked into the compiled prompt
        assert "이 회차는 master에서 직접 작업한다" not in node.get("prompt")
        assert "master 체크아웃에서 커밋하지 않는다" not in node.get("prompt")
    plan = next(n for n in chart.nodes.values() if n.label == "branch-plan")
    assert plan.get("returns")["ok"]["mode"] == "str"
    setup = next(n for n in chart.nodes.values() if n.label == "branch-setup")
    assert setup.get("returns")["ok"]["mode"] == "str?"


def test_branch_plan_reads_the_rule_matching_the_input():
    from claude_launcher.cflow2 import runtime

    chart = _chart()
    plan = next(n for n in chart.nodes.values() if n.label == "branch-plan")

    class _R:
        pass

    r = _R()
    r.chart = chart
    on = runtime.node_prompt(r, plan, {"data": {"inputs": {"allow_work_on_main": True}}})
    off = runtime.node_prompt(r, plan, {"data": {"inputs": {"allow_work_on_main": False}}})
    head = _rule_head(chart, "branch-on-main")
    assert head in on
    assert head not in off


def _rule_head(chart, name):
    """The first line of rule ``name``'s text, as the definition spells it."""
    return chart.rules[name]["text"].strip().splitlines()[0]


def _mode_env(mode, flag):
    setup = {"outcome": "ok", "value": {"mode": mode}} if mode else None
    return {"data": {"inputs": {"allow_work_on_main": flag}},
            "result": {"branch-setup": setup} if setup else {}}


@pytest.mark.parametrize("mode,flag,on_main", [
    ("main", True, True), ("main", False, True),
    ("new", True, False), ("reuse", False, False), (None, True, False)])
def test_commit_rules_follow_the_recorded_mode_not_the_input(mode, flag, on_main):
    from claude_launcher.cflow2 import runtime

    chart = _chart()
    commit = next(n for n in chart.nodes.values() if n.label == "commit")

    class _R:
        pass

    r = _R()
    r.chart = chart
    text = runtime.node_prompt(r, commit, _mode_env(mode, flag))
    assert (_rule_head(chart, "work-on-main") in text) is on_main
    assert (_rule_head(chart, "no-master-commit") in text) is (not on_main)


def test_land_skips_to_landed_with_the_master_commit_when_working_on_main(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    body = [{"try": ["branch-setup", {"call": "land"}],
             "catch": {"landed": ["wrapup"]}}]
    st, kw = _procedure_run(tmp_path, monkeypatch, body, {"allow_work_on_main": True},
                            data={"branch_setup_path": _branch_path("main")})
    [task] = st["tasks"]
    assert task["label"] == "main-landed"
    st = runtime.report(task["instance"], "ok", {"tip": "abc123", "commits": ["abc123"]}, **kw)
    # landed reached the caller: wrapup is next, no landing choice stood
    assert [t["label"] for t in st["tasks"]] == ["wrapup"]
    assert not st.get("choices")


def _past_already_merged(st, kw):
    """already-merged(claunch-yzwut.2) stands right before landing: a round
    not yet in the target meets the landing it had. It is the engine's probe
    now (claunch-1uvx5.4): no choice stands, and anything but 0 goes on --
    here 2 (this checkout cannot tell), which ends the one-shot wait at once."""
    from claude_launcher.cflow2 import runtime

    assert not st.get("choices"), st["choices"]
    [w] = st["waits"]
    assert "landed-check" in " ".join(w["probe"] if isinstance(w["probe"], list)
                                      else [w["probe"]])
    return runtime.wait_tick(kw["now"] + 1.0, lambda cmd, cwd: (2, "cannot tell"),
                             cwd=kw["cwd"], scope=kw["scope"])


def test_land_is_unchanged_when_the_input_is_off(tmp_path, monkeypatch):
    body = [{"try": [{"call": "land"}], "catch": {"landed": ["wrapup"]}}]
    st, kw = _procedure_run(tmp_path, monkeypatch, body, {})
    assert not st["tasks"]
    st = _past_already_merged(st, kw)
    assert [c["label"] for c in st["choices"]] == ["landing"]


@pytest.mark.parametrize("flag,mode,skips", [
    # the input turned on after a feature branch was cut: a normal landing
    (True, "new", False),
    # the input turned off after the round committed on master: no request
    (False, "main", True)])
def test_land_follows_the_mode_branch_setup_recorded(tmp_path, monkeypatch, flag, mode, skips):
    body = [{"try": ["branch-setup", {"call": "land"}], "catch": {"landed": ["wrapup"]}}]
    st, kw = _procedure_run(tmp_path, monkeypatch, body, {"allow_work_on_main": not flag},
                            data={"branch_setup_path": _branch_path(mode)})
    from claude_launcher.cflow2 import runtime

    runtime.set_input("allow_work_on_main", flag, caller=runtime.CALLER_USER, **kw)
    if skips:
        assert [t["label"] for t in st["tasks"]] == ["main-landed"]
    else:
        assert not st["tasks"]
        st = _past_already_merged(st, kw)
        assert [c["label"] for c in st["choices"]] == ["landing"]


def test_a_stack_only_land_ignores_the_mode_a_past_round_left(tmp_path, monkeypatch):
    """A stack-only round runs no branch-setup, so the mode is a past round's.
    That round lands the children's stack: main-gate stays shut and the stack
    cut is next (review CHANGES REQUESTED @ ea06fa49)."""
    body = [{"try": ["branch-setup", {"call": "land", "with": {"mode": "stack-only"}}],
             "catch": {"landed": ["wrapup"]}}]
    st, kw = _procedure_run(tmp_path, monkeypatch, body, {"allow_work_on_main": True},
                            data={"branch_setup_path": _branch_path("main")})
    labels = [t["label"] for t in st["tasks"]]
    assert "main-landed" not in labels
    assert labels == ["stack-cut"]


def test_settle_waits_for_plan_closure_without_a_deadline_when_required(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _procedure_run(tmp_path, monkeypatch, [{"call": "settle"}],
                            {"require_plan_closure": True})
    [w] = st["waits"]
    assert w["node"].endswith("closure-wait") and w["seconds"] is None
    assert w["probe"] == ["claunch", "gate", "plan-waiting", "--notify"]
    # a day of "still owed" does not release it
    st = runtime.wait_tick(86_400.0, lambda cmd, cwd: (1, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert [x["node"] for x in st["waits"]] == [w["node"]]
    st = runtime.wait_tick(86_500.0, lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert not any("closure" in x["node"] for x in st.get("waits") or [])
    assert _at_settle_probe(st)


def test_settle_asks_pause_skip_reject_when_decisions_remain(tmp_path, monkeypatch):
    """라운드 막바지 plan 게이트(claunch-umf88.1, claunch-kjh99.2): 계획 패널에
    미결이 남아 있으면(프리체크 probe exit 1) pause / skip / reject 질문과 계획
    패널 probe가 같은 5분 창 안에서 함께 선다. 질문은 프리체크의 첫 측정이
    「미결 있음」을 답한 뒤에야 선다 — 종전에는 진입 즉시 섰다(claunch-umf88.2)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _procedure_run(tmp_path, monkeypatch, [{"call": "settle"}], {})
    assert not st["tasks"] and not st.get("asks")
    st = runtime.wait_tick(1.0, lambda cmd, cwd: (1, ""), cwd=kw["cwd"], scope=kw["scope"])
    # 미결 있음이 확인됐어도 창이 닫히기 전에는 경주가 열리지 않는다
    assert not st["tasks"] and not st.get("asks")
    st = runtime.wait_tick(RACE_AT, lambda cmd, cwd: (1, ""), cwd=kw["cwd"], scope=kw["scope"])
    [w] = [x for x in st["waits"] if x["node"].endswith("closure-wait-timed")]
    assert w["seconds"] is None
    assert w["probe"] == ["claunch", "gate", "plan-waiting", "--all-user", "--notify"]
    # 질문은 대기가 끝나기를 기다리지 않고 서 있다 — 정산은 아직 열리지 않았다.
    [frame] = st["tasks"]
    assert frame["label"] == "closure-choice/ask-frame"
    assert not _at_settle_probe(st)
    st = runtime.report(frame["instance"], "ok", {"brief": GATE_BRIEF},
                        **dict(kw, now=RACE_AT))
    [ask] = st["asks"]
    assert ask["label"] == "closure-choice/ask-pose"
    assert [o["name"] for o in ask["options"]] == ["pause", "skip", "reject", "reframe"]
    # 미결이 남아 있는 동안 probe는 질문을 닫지 않는다
    st = runtime.wait_tick(40.0, lambda cmd, cwd: (1, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert [x["node"] for x in st["waits"]] == [w["node"]]
    assert [a["label"] for a in st["asks"]] == ["closure-choice/ask-pose"]


def test_the_plan_gate_passes_without_a_question_when_nothing_is_owed(tmp_path, monkeypatch):
    """미결이 없으면(probe exit 0) 프리체크가 경주를 세우지 않고 정산으로 간다 —
    미결 0인 회차에는 pause/skip/reject 질문도 그 질문을 쓰는 작업도 서지 않는다
    (claunch-umf88.2). 종전에는 질문 작업이 진입 즉시 서서, probe의 첫 tick이
    에이전트의 보고보다 먼저일 때만 게시되지 않았다(claunch-kjh99.3)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _procedure_run(tmp_path, monkeypatch, [{"call": "settle"}], {})
    # 진입에는 프리체크 대기 하나만 선다 — 질문 작업은 없다
    [w] = st["waits"]
    assert w["node"].endswith("closure-gate-precheck-wait")
    assert w["probe"] == ["claunch", "gate", "plan-waiting", "--all-user", "--notify"]
    assert not st["tasks"] and not st.get("asks")
    st = runtime.wait_tick(1.0, lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert not any("closure" in x["node"] for x in st.get("waits") or [])
    assert not any("closure" in t["label"] for t in st.get("tasks") or [])
    assert not st.get("asks")
    assert _at_settle_probe(st)


def test_an_undecidable_precheck_still_opens_the_question(tmp_path, monkeypatch):
    """프리체크가 판정 불가(exit 2)를 받으면 5분 경주로 간다 — 판정 불가를
    「미결 없음」으로 접어 질문을 건너뛰는 갈래는 없다(claunch-umf88.2, 부모
    s7435의 수락 조건)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _procedure_run(tmp_path, monkeypatch, [{"call": "settle"}], {})
    assert not st["tasks"]
    st = runtime.wait_tick(1.0, lambda cmd, cwd: (2, "cannot tell"),
                           cwd=kw["cwd"], scope=kw["scope"])
    [w] = [x for x in st["waits"] if x["node"].endswith("closure-wait-timed")]
    assert w["probe"] == ["claunch", "gate", "plan-waiting", "--all-user", "--notify"]
    [frame] = st["tasks"]
    assert frame["label"] == "closure-choice/ask-frame"
    st = runtime.report(frame["instance"], "ok", {"brief": GATE_BRIEF},
                        **dict(kw, now=RACE_AT))
    assert [a["label"] for a in st["asks"]] == ["closure-choice/ask-pose"]


def test_the_question_is_not_set_up_when_only_the_users_items_remain(tmp_path, monkeypatch):
    """claunch-az237.31: 남은 blocker가 전부 사용자 몫인 회차에는 5분
    pause/skip/reject 질문이 서지 않는다. 이 시험은 가짜 exit 코드가 아니라
    진짜 게이트(`claunch gate plan-waiting --all-user`)를 계획 저장소에 대고
    돌린다 — 판정과 배선이 함께 이 갈래를 만드는지 재기 위한 것이다.

    같은 요약을 종전 판정(플래그 없음)으로 재면 exit 1이다. 그 exit 1이
    질문을 세우던 회차이고(바로 위 시험), 두 판정이 갈리는 자리가 이 변경이다."""
    from claude_launcher.cflow2 import runtime
    from claude_launcher.daemon import paths
    from claude_launcher.gates import plan_waiting as gate
    from claude_launcher.plan import store as plan_store

    monkeypatch.delenv("CFLOW2_RUN", raising=False)
    monkeypatch.delenv("CFLOW2_ROUND", raising=False)
    store = plan_store.PlanStore(paths.daemon_dir() / gate.DB_NAME)
    store.set("az31", "az31", 0, title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "done"}],
              closure=[{"id": "v1", "kind": "verify", "title": "재기동 뒤 화면 확인"}])
    # 이 회차는 종전 판정에서 「사용자 몫 미결」이었다 — 질문이 서던 조건이다
    assert gate.main(["--session", "az31"]) == gate.WAITING

    def probe(cmd, cwd):
        return gate.main(["--session", "az31", "--all-user"]), ""

    st, kw = _procedure_run(tmp_path, monkeypatch, [{"call": "settle"}], {})
    [w] = st["waits"]
    assert w["node"].endswith("closure-gate-precheck-wait")
    st = runtime.wait_tick(1.0, probe, cwd=kw["cwd"], scope=kw["scope"])
    # 경주도 질문 작업도 서지 않고 정산 확인으로 간다
    assert not any("closure" in x["node"] for x in st.get("waits") or [])
    assert not any("closure" in t["label"] for t in st.get("tasks") or [])
    assert not st.get("asks")
    assert _at_settle_probe(st)

    # 세션 몫 step이 남으면 같은 게이트가 1을 답하고 질문이 선다
    store.set("az31", "az31", store.get("az31")["revision"], title="round",
              steps=[{"id": "s1", "kind": "step", "title": "구현", "status": "doing"}],
              closure=[{"id": "v1", "kind": "verify", "title": "재기동 뒤 화면 확인"}])
    assert gate.main(["--session", "az31", "--all-user"]) == gate.WAITING


def test_the_all_user_judgment_is_on_the_settle_closure_probes_only():
    """`--all-user`가 어느 probe에 실리는지 고정한다(claunch-az237.31). 정산
    closure의 프리체크와 경주만 「남은 것이 전부 사용자 몫인가」로 재고,
    require_plan_closure=true의 기한 없는 대기(closure-watch 루프 안의
    `closure-wait`)와 사용자가 pause를 고른 뒤의 대기(closure-pause-wait)는 종전 판정 그대로다 — 그 둘은 사용자
    몫 항목이 해소될 때까지 기다리는 것이 뜻이고, `--all-user`를 실으면 그
    항목이 남아 있는 채로 통과한다."""
    chart = _chart()
    probes = [n for n in chart.nodes.values() if n.type == "wait"
              and (n.get("probe") or [])[:3] == ["claunch", "gate", "plan-waiting"]]
    assert sorted(n.label for n in probes if "--all-user" in n.get("probe")) == [
        "closure-gate-precheck-wait", "closure-wait-timed"]
    assert sorted(n.label for n in probes if "--all-user" not in n.get("probe")) == [
        "closure-pause-wait", "closure-wait", "plan-wait", "record-plan-wait"]


def test_resolving_the_plan_closes_the_open_question(tmp_path, monkeypatch):
    """질문이 게시된 뒤 계획 패널에서 미결을 해소하면 질문이 닫히고 정산으로 간다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _gate_open(tmp_path, monkeypatch)
    assert [a["label"] for a in st["asks"]] == ["closure-choice/ask-pose"]
    st = runtime.wait_tick(90.0, lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert not st.get("asks")
    assert not any("closure" in x["node"] for x in st.get("waits") or [])
    assert _at_settle_probe(st)


def test_the_plan_gate_goes_on_to_settle_after_five_unanswered_minutes(tmp_path, monkeypatch):
    """창은 하나다: 300초 동안 답도 해소도 없으면 skip과 같이 정산으로 간다. 그
    전(299초)에는 질문이 그대로 열려 있다 — 60초 + 300초였던 상한이 300초다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _gate_open(tmp_path, monkeypatch)
    st = runtime.wait_tick(RACE_AT + 299.0, lambda cmd, cwd: (1, ""),
                           cwd=kw["cwd"], scope=kw["scope"])
    assert [a["label"] for a in st["asks"]] == ["closure-choice/ask-pose"]
    assert not _at_settle_probe(st)
    st = runtime.wait_tick(RACE_AT + 301.0, lambda cmd, cwd: (1, ""),
                           cwd=kw["cwd"], scope=kw["scope"])
    assert not st.get("asks")
    assert not any("closure" in x["node"] for x in st.get("waits") or [])
    assert _at_settle_probe(st)


def test_the_closure_gate_has_one_timer_the_outer_timeout(tmp_path, monkeypatch):
    """기한은 바깥 timeout 하나다(claunch-kjh99.4). 질문 카드는 그 마감을
    (`closes_at`) 읽고, probe 갈래의 wait에는 `seconds`가 없어 plan 대기 카드가
    따로 싣는 마감(`due`)이 없다. wait에 `seconds`를 다시 적으면 두 번째 기한이
    생겨 두 값을 맞춰 둬야 한다 — 이 시험이 그것을 막는다. 질문 카드의 마감이
    게이트가 실제로 닫히는 시각(300초)과 같은지도 함께 재서, 바깥 timeout만
    바꿔도 이 시험이 실패한다."""
    from datetime import datetime

    st, kw = _gate_open(tmp_path, monkeypatch)
    [w] = st["waits"]
    [ask] = st["asks"]
    assert w["node"].endswith("closure-wait-timed")
    assert w["seconds"] is None and w["due"] is None
    # 창은 경주가 열린 시각(RACE_AT)에서 300초다 — 프리체크 창(10초)은 그 앞이다.
    assert datetime.fromisoformat(ask["closes_at"]).timestamp() == RACE_AT + 300


def test_an_undecidable_probe_leaves_the_question_open(tmp_path, monkeypatch):
    """판정 불가(exit 2)가 세 번 쌓여도 「미결 없음」으로 읽지 않는다 — 질문은
    열린 채로 남고 정산은 열리지 않는다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _gate_open(tmp_path, monkeypatch)
    for now in (30.0, 60.0, 90.0, 120.0):
        st = runtime.wait_tick(now, lambda cmd, cwd: (2, "?"), cwd=kw["cwd"], scope=kw["scope"])
    assert [a["label"] for a in st["asks"]] == ["closure-choice/ask-pose"]
    assert not _at_settle_probe(st)
    assert not any(x["node"].endswith("closure-wait-timed") for x in st.get("waits") or [])
    # 판정 불가로 서는 wait에도 기한이 없다 — 있으면 「판정 불가 시각 + 300초」가
    # TIMERS 줄(run_timers)에 칩으로 실려 질문의 실제 마감과 어긋난다(claunch-kjh99.4).
    [unclear] = [x for x in st.get("waits") or [] if x["node"].endswith("closure-probe-unclear")]
    assert unclear["seconds"] is None and unclear["due"] is None


def _ask_answer(st, kw, decision, reason=None):
    from claude_launcher.cflow2 import runtime

    [ask] = st["asks"]
    return runtime.approve(ask["instance"], decision=decision, reason=reason, **kw)


#: The plan gate's question, composed as ask-frame must compose it: the cases
#: keys of `closure-choice` are the option names (frontend turns them into
#: ask-user's `choices`).
GATE_BRIEF = {
    "problem": "계획 패널의 미결이 남아 있다",
    "options": [
        {"name": "pause", "summary": "s", "risk": "r", "outcome": "o",
         "reversibility": "reversible"},
        {"name": "skip", "summary": "s", "risk": "r", "outcome": "o",
         "reversibility": "reversible"},
        {"name": "reject", "summary": "s", "risk": "r", "outcome": "o",
         "reversibility": "costly"},
    ],
    "recommendation": "skip",
    "why": "w",
}


#: 정산에 들어선 시각(now 1.0) 뒤 프리체크 창(10초)이 닫히는 시각. 경주와 그
#: 5분 기한은 여기서 시작한다 — 프리체크가 먼저 「미결 있음」을 답해야 질문이
#: 선다(claunch-umf88.2).
RACE_AT = 11.0


def _gate_open(tmp_path, monkeypatch):
    """Drive the real settle to the plan gate's question and return (st, kw).

    프리체크를 지난다: 첫 측정이 exit 1(미결 있음)을 답하고 창(10초)이 닫혀야
    경주가 열려 질문 작업과 probe 대기가 선다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _procedure_run(tmp_path, monkeypatch, [{"call": "settle"}], {})
    st = runtime.wait_tick(1.0, lambda cmd, cwd: (1, ""), cwd=kw["cwd"], scope=kw["scope"])
    st = runtime.wait_tick(RACE_AT, lambda cmd, cwd: (1, ""), cwd=kw["cwd"], scope=kw["scope"])
    [frame] = st["tasks"]
    st = runtime.report(frame["instance"], "ok", {"brief": GATE_BRIEF},
                        **dict(kw, now=RACE_AT))
    return st, kw


def test_pause_keeps_waiting_without_a_deadline(tmp_path, monkeypatch):
    """pause는 기한 없이 다시 기다린다 — 정산으로 넘어가지 않는다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _gate_open(tmp_path, monkeypatch)
    # 답의 결과를 그대로 읽는다 — status()는 probe를 진짜 셸로 재므로 여기서는
    # 쓰지 않는다(테스트에는 `claunch`가 없다).
    st = _ask_answer(st, dict(kw, now=71.0), "pause", "천천히 볼게요")
    [w] = st["waits"]
    assert w["node"].endswith("closure-pause-wait") and w["seconds"] is None
    assert not _at_settle_probe(st)
    # 하루를 기다려도, 미결이 남아 있는 한 정산으로 가지 않는다
    st = runtime.wait_tick(86_400.0, lambda cmd, cwd: (1, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert [x["node"] for x in st["waits"]] == [w["node"]]
    st = runtime.wait_tick(86_500.0, lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert _at_settle_probe(st)


def _closure_unclear(tmp_path, monkeypatch, where):
    """settle's closure wait (``watch``: require_plan_closure) or the pause wait
    (``pause``: the gate answered pause) brought to plan-wait-unclear."""
    if where == "watch":
        st, kw = _procedure_run(tmp_path, monkeypatch, [{"call": "settle"}],
                                {"require_plan_closure": True})
        st = _unclear_ticks(st, kw, 2, (31.0, 61.0, 91.0))
    else:
        st, kw = _gate_open(tmp_path, monkeypatch)
        st = _ask_answer(st, dict(kw, now=71.0), "pause", "p")
        st = _unclear_ticks(st, kw, 2, (101.0, 131.0, 161.0))
    assert [a["label"] for a in st["asks"]] == ["plan-wait-unclear"]
    return st, kw


@pytest.mark.parametrize("where,node", [("watch", "closure-wait"),
                                        ("pause", "closure-pause-wait")])
def test_closure_keep_waiting_waits_again(tmp_path, monkeypatch, where, node):
    """keep-waiting은 같은 대기로 돌아간다(claunch-az237.14.1) — 정산으로 넘어가지 않는다."""
    from claude_launcher.cflow2 import runtime

    st, kw = _closure_unclear(tmp_path, monkeypatch, where)
    st = _unclear_answer(st, kw, "keep-waiting", 200.0)
    assert [w["node"].rsplit("/", 1)[-1] for w in st["waits"]] == [node]
    assert not _at_settle_probe(st)
    # 다시 선 대기는 미결이 0이 되면 정산으로 풀린다
    st = runtime.wait_tick(300.0, lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert _at_settle_probe(st)


@pytest.mark.parametrize("where", ["watch", "pause"])
def test_closure_proceed_goes_on_to_settle_check(tmp_path, monkeypatch, where):
    st, kw = _closure_unclear(tmp_path, monkeypatch, where)
    st = _unclear_answer(st, kw, "proceed", 200.0)
    assert not [w for w in st.get("waits") or [] if "closure" in w["node"]]
    assert _at_settle_probe(st)


def test_skip_goes_on_to_settle_check(tmp_path, monkeypatch):
    st, kw = _gate_open(tmp_path, monkeypatch)
    st = _ask_answer(st, dict(kw, now=71.0), "skip")
    assert not [w for w in st.get("waits") or [] if "closure" in w["node"]]
    assert _at_settle_probe(st)


def test_reject_records_the_reason_and_leaves_settle_for_a_new_run(tmp_path, monkeypatch):
    """reject는 settle을 정산까지 진행시키지 않는다 — 되돌리는 대신 같은 세션의
    새 런이 같은 이슈를 다시 맡는다(settle이 finally라 여기서 회차를 되돌릴 수 없다)."""
    st, kw = _gate_open(tmp_path, monkeypatch)
    st = _ask_answer(st, dict(kw, now=71.0), "reject", "테스트 결과가 의도와 다르다")
    assert [t["label"] for t in st["tasks"]] == ["closure-reject"]
    assert st["data"]["closure_gate"]["decision"] == "reject"
    assert not _at_settle_probe(st)


def test_the_plan_gate_pause_is_read_from_the_run_not_the_session(tmp_path, monkeypatch):
    """pause의 억제는 런이 표시한다 — 세션의 reminder pause(사람의 pause·hold)를
    건드리지 않는다(사용자 지시: 「사람이 pause 한것처럼 처리하면 복구가 안되니까
    다른 경로를 타야해」)."""
    from claude_launcher.cflow2 import runtime
    from claude_launcher.daemon import cflow2_pause

    st, kw = _gate_open(tmp_path, monkeypatch)
    assert not cflow2_pause.scope_paused(kw["cwd"], kw["scope"])
    _ask_answer(st, dict(kw, now=71.0), "pause", "천천히 볼게요")
    assert cflow2_pause.scope_paused(kw["cwd"], kw["scope"])
    runtime.wait_tick(86_500.0, lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    assert not cflow2_pause.scope_paused(kw["cwd"], kw["scope"])


def test_moved_rule_prose_is_not_repeated_in_prompts():
    # the compiler appends delivered rule texts under "── 규칙 ──"; the authored
    # part above it must not repeat them
    chart = _chart()
    phrase = _rule_head(chart, "no-master-merge")
    delivered = 0
    for n in chart.nodes.values():
        if n.type == "task":
            prompt = n.props.get("prompt") or ""
            authored, _, rules = prompt.partition("── 규칙 ──")
            assert phrase not in authored, n.label
            delivered += phrase in rules
    assert delivered >= 5


# -- beads-common ------------------------------------------------------------


def test_beads_common_raw_text_is_the_v1_block():
    assert _words(_block(COMMON.read_text(encoding="utf-8"))) == \
        _as_v2(_block(V1.read_text(encoding="utf-8")))


def test_beads_common_loaded_value_is_the_v1_block():
    v1 = _safe_yaml(V1)
    v1_block = _block(v1["steps"]["intake"]["instructions"])
    common = _safe_yaml(COMMON)
    assert _words(_block(common["fragments"]["beads-common"])) == _as_v2(v1_block)
    chart = _chart()
    intake_issue = next(n for n in chart.nodes.values() if n.label == "intake-issue")
    assert _words(_block(intake_issue.props["prompt"])) == _as_v2(v1_block)
    assert "${frag:beads-common}" in V2.read_text(encoding="utf-8")


# -- triggers (docs/cflow-v2.md 2.8) -----------------------------------------


def _v1_triggers() -> dict:
    """v1 step id -> [(do, at)] as v1's model reads them (bare name = enter)."""
    v1 = _safe_yaml(V1)
    out = {}
    for sid, step in v1["steps"].items():
        raw = (step or {}).get("triggers")
        if not raw:
            continue
        out[sid] = sorted(
            (e, "enter") if isinstance(e, str) else (e["do"], e.get("at", "enter")) for e in raw
        )
    return out


def test_triggers_mirror_v1_at_the_corresponding_tasks():
    v1 = _v1_triggers()
    assert set(v1) == {"work", "commit", "integration-request", "landed", "wrapup"}
    chart = _chart()
    seen = set()
    v2_only = []
    for node in chart.nodes.values():
        # plan-round has no v1 counterpart: v1 has no per-round plan
        # (claunch-r3j1o). It is declared once, at intake.
        # landing-nudge neither: v1's reminder is the agent's landing-nudge
        # step, v2 has the daemon send it after a quiet window (claunch-az237.16)
        v2_only += [(node.label, t["do"]) for t in node.get("triggers") or []
                    if t["do"] in ("plan-round", "landing-nudge")]
        trig = [t for t in node.get("triggers") or []
                if t["do"] not in ("plan-round", "landing-nudge")]
        if not trig:
            continue
        assert node.label in v1, node.id
        # a push to parent:landing is v1's enqueue-landing with more fields
        # (the PR landing fields, claunch-yq80p.5); relation independent sends
        # the same request to leader:landing instead (claunch-yq80p.9) -- one
        # of the two is recorded, so the pair counts as one
        got = sorted({("enqueue-landing" if t["do"] == "push" and (t.get("push") or {}).get("to")
                       in ("parent:landing", "leader:landing") else t["do"], t["at"])
                      for t in trig})
        assert got == v1[node.label], node.id
        seen.add(node.label)
    assert seen == set(v1)
    # the daemon's repeated landing reminder went with the capped wait
    # (claunch-az237.20): the request nudge runs once, as a task, and the
    # long wait tells the person through the clock instead
    assert sorted(v2_only) == [("intake", "plan-round")]


def test_landing_queue_item_records_who_passed_the_review():
    """claunch-n74fs.1: the leader's landing queue row must carry whether the
    peer-review pass was a real review (the responder's handle) or a 0-answer
    take ("unanswered"), so an unanswered pass is never read as reviewed.
    The expression is safe when peer-review never ran: it evaluates to None.
    The field must also be declared in the landing-queue item schema —
    apply_push rejects unknown fields, so a push-side-only change would fail
    every landing request at the leave trigger."""
    chart = _chart()
    node = next(n for n in chart.nodes.values() if n.label == "integration-request")
    pushes = [t for t in node.get("triggers") or []
              if t.get("do") == "push" and (t.get("push") or {}).get("to")
              in ("parent:landing", "leader:landing")]
    assert len(pushes) == 2
    for t in pushes:
        item = (t.get("push") or {}).get("item") or {}
        assert item.get("review") == "$result['peer-review'].value.by"
    # ...and the declared schema accepts it — apply_push rejects unknown
    # fields, so a push-side-only change would fail every landing request.
    from claude_launcher.cflow2 import collections as col_mod
    head = "cflow: 2\nname: t\ninclude: [improv-common]\nnodes:\n  a: {prompt: a}\nbody: a\n"
    resolve = layers.resolver(None)
    chart2 = compile_text(head + "collections:\n  landing: {type: landing-queue, "
                          "env: {TARGET: master}}\n", source="t.yaml",
                          resolve_include=resolve)
    spec = chart2.meta["collections"]["landing"]
    state = {"kind": "queue", "items": [], "seq": 0}
    col_mod.apply_push(state, spec, {"issue": "x-1", "branch": "b", "tip": "t" * 40,
                                     "requested_by": "w", "review": "unanswered"},
                       principal="child", by="w", now=1.0)
    assert state["items"][0]["review"] == "unanswered"


def test_landing_queue_and_signals_types():
    from claude_launcher.cflow2.frontend import FrontendError
    import pytest

    head = "cflow: 2\nname: t\ninclude: [improv-common]\nnodes:\n  a: {prompt: a}\nbody: a\n"
    resolve = layers.resolver(None)
    chart = compile_text(head + "collections:\n  landing: {type: landing-queue, env: {TARGET: master}}\n"
                         "  signals: {type: signals}\n", source="t.yaml", resolve_include=resolve)
    landing = chart.meta["collections"]["landing"]
    assert landing["kind"] == "queue" and landing["env"] == {"TARGET": "master"}
    assert landing["access"]["set.landed"] == ["daemon"]
    assert landing["watch"]["on"] == {"0": {"set": {"status": "landed"}}}
    assert chart.meta["collections"]["signals"]["kind"] == "log"
    with pytest.raises(FrontendError, match="env.TARGET is required"):
        compile_text(head + "collections:\n  landing: {type: landing-queue}\n",
                     source="t.yaml", resolve_include=resolve)


# --------------------------------------------------------------------------- #
# PR landing (claunch-yq80p.5, docs/cflow-v2.md 10a)
# --------------------------------------------------------------------------- #
def _labels(chart):
    return {n.label for n in chart.nodes.values() if n.label}


def test_the_round_decides_its_landing_medium_and_publishes_a_pr():
    chart = layers.load("improv-worker-v2")
    labels = _labels(chart)
    assert {"remote-setup", "pr-open", "medium-blocked", "publish-blocked"} <= labels
    assert chart.data["landing"]["medium"] == "local"
    prs = chart.meta["collections"]["prs"]
    assert prs["key"] == "number" and prs["lifecycle"]["inherit"] is True
    assert set(prs["item"]) >= {"number", "url", "branch", "base", "issues"}
    # the landing push carries the medium and the PR
    req = next(n for n in chart.nodes.values() if n.label == "integration-request")
    pushes = [t["push"] for t in req.get("triggers") if isinstance(t, dict) and t.get("push")]
    assert [p["to"] for p in pushes] == ["parent:landing", "leader:landing"]
    for push in pushes:
        assert {"medium", "pr_url", "pr_number", "base"} <= set(push["item"])
    # the leader's queue type declares them
    common = _safe_yaml(COMMON)
    assert {"medium", "pr_url", "pr_number", "base"} <= set(
        common["collection_types"]["landing-queue"]["item"])


def test_remote_setup_reads_the_preflight_and_the_force_inputs():
    text = V2.read_text(encoding="utf-8")
    doc = _safe_yaml(V2)
    prompt = doc["nodes"]["remote-setup"]["prompt"]
    assert "${data.inputs.force_pr}" in prompt and "${data.inputs.force_no_pr}" in prompt
    assert set(doc["nodes"]["remote-setup"]["returns"]) == {"ok", "blocked"}
    assert set(doc["nodes"]["pr-open"]["returns"]) == {"ok", "failed"}


#: Four answers of ``claunch gate landing-target --json`` the medium decision
#: has to tell apart (claunch-wh20u.1, review of 749f08116). Each entry is the
#: gate's JSON answer plus two markers this test adds, not gate fields
#: (claunch-68v40): ``exit`` is the command's exit code, and ``parent_is_leader``
#: marks case (c) where the destination session is both the parent and the
#: leader. Every one carries an empty ``demoted``: the queue takes a row whether
#: or not anything was demoted, so the discriminator is the destination, never
#: the demotion note.
_LANDING_ANSWERS = {
    # (a) a worker under a worker — the parent can take a local --no-ff merge.
    "parent": {"owner": "s7458", "holder": {"run": "s7458@main"}, "demoted": "",
               "passed": [], "undecidable": False, "exit": 0},
    # (b) the leader, with nothing demoted — still the queue.
    "leader": {"owner": "s29", "holder": {"run": "s29@main"}, "demoted": "",
               "passed": ["parent 's7458' holds no 'merger' role"],
               "undecidable": False, "exit": 0},
    # (c) nested: the destination is both this worker's parent and the leader.
    # The leader branch has to win, or the round goes local on a row nobody can
    # merge — the exact row this issue exists to keep out of the queue.
    "nested": {"owner": "s29", "holder": {"run": "s29@main"}, "demoted": "",
               "passed": [], "parent_is_leader": True, "undecidable": False, "exit": 0},
    # (d) no target at all: exit 1, no owner, no holder — and not undecidable.
    "no-target": {"owner": "", "holder": {}, "demoted": "", "passed": [],
                  "refused": [], "undecidable": False, "exit": 1},
}


def test_remote_setup_reads_the_landing_destination_before_it_chooses_local():
    """The leader landing queue merges only origin-base PRs (#1700+), so a local
    row that goes there is a row nobody can land (claunch-wh20u.1). The medium
    decision therefore reads the destination (``owner``/``holder``) before it
    falls back to local; a leader destination ends the round ``blocked`` to a
    person, and a destination-less answer (exit 1) stays local with the reason
    spelled out."""
    doc = _safe_yaml(V2)
    prompt = doc["nodes"]["remote-setup"]["prompt"]
    assert "claunch gate landing-target --json" in prompt
    assert "`owner`" in prompt and "`holder.run`" in prompt
    # the demotion note explains; it does not decide — all four answers above
    # are empty there, and the leader one still is a queue (b), as is (c).
    assert {a["demoted"] for a in _LANDING_ANSWERS.values()} == {""}
    assert _LANDING_ANSWERS["nested"]["owner"] == _LANDING_ANSWERS["leader"]["owner"]
    assert "`demoted`는 판정에 쓰지" in prompt
    assert "행선지가 메시 리더인 경우가 흔하다" in prompt
    # (c) the leader branch comes first, so a parent that is also the leader is
    # a queue row and not a local one.
    assert "부모이기도 하면" in prompt
    leader_at = prompt.index("행선지가 **메시 리더**면")
    parent_at = prompt.index("그 밖의 **상위**")
    assert leader_at < parent_at
    # (d) a destination-less answer is local with the gate's own exit code in
    # the reason, and it is kept apart from ``undecidable``.
    no_target = _LANDING_ANSWERS["no-target"]
    assert no_target["exit"] == 1 and no_target["undecidable"] is False
    assert not no_target["owner"] and not no_target["holder"]
    assert "착지 행선지를 못 찾았다 — landing-target" in prompt
    assert "exit 1(받을 세션 없음)" in prompt
    # the queue's own condition, and where a queue destination goes
    assert "번호 1700 이상" in prompt
    assert "BLOCKED: remote-setup" in prompt
    assert "undecidable" in prompt
    # a local without a readable destination is not a local
    done = doc["nodes"]["remote-setup"]["done_when"]
    assert "행선지" in done and "claunch-wh20u.1" in done
    assert "landing-target" in done and "exit 1" in done
    assert "메시 리더가 아니라는" in done
    # (d) must be able to complete: the destination clause names the answers
    # that carry a destination (exit 0), and the exit-1 answer is told it is
    # outside that clause with the reason required in its place — read strictly,
    # the earlier wording demanded a parent destination from a local row that
    # has no destination at all (claunch-68v40 item 3).
    assert "행선지가 있는 답" in done and "이 상위 조항의 대상이 아니다" in done
    assert "reason에 그 사실(landing-target" in done
    # the person's own local choice (force_no_pr) stays a local
    assert "force_no_pr" in prompt and "**local**" in prompt


# -- the pr-or-local skeleton at run time (claunch-yq80p.11) --------------------


def _medium_flow(tmp_path, *, verified=False):
    """landing-medium and pr-publish as they are in the definition, with their
    skeleton and the two attempt tasks, in a small workflow."""
    doc = _safe_yaml(V2)
    procs = {k: doc["procedures"][k] for k in ("pr-or-local", "local-landing", "landing-medium", "pr-publish")}
    nodes = {k: {kk: vv for kk, vv in doc["nodes"][k].items() if kk in ("title", "prompt", "returns")}
             for k in ("remote-setup", "pr-open", "local-landing-policy")}
    if verified:
        nodes["local-landing-policy"]["verify"] = doc["nodes"]["local-landing-policy"]["verify"]
    nodes["after"] = {"prompt": "after"}
    flow = {"cflow": 2, "name": "medium-flow", "include": ["ask-common"],
            "params": {"force_pr": {"default": False}},
            "nodes": nodes, "procedures": procs,
            "body": [{"call": "landing-medium", "bind": "landing"},
                     {"call": "pr-publish", "bind": "published",
                      "with": {"landing": "$data.landing", "force_pr": "$params.force_pr"}},
                     "after"]}
    from claude_launcher.cflow2 import frontend
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    return chart


BRIEF = {"problem": "p", "options": [
    {"name": "retry", "summary": "s", "risk": "r", "outcome": "o", "reversibility": "reversible"},
    {"name": "local", "summary": "s", "risk": "r", "outcome": "o", "reversibility": "reversible"}],
    "recommendation": "local", "why": "w"}

#: A landing record's ``at``: the wall clock the step ran at, in the store's
#: own ISO-8601 second-precision form (claunch-ijkge.4.1.3). The PR page
#: groups rows by it, so every landing value carries one; a test cannot
#: predict the second it lands in, so the shape is checked and the value is
#: dropped before the record is compared.
_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$")


def _no_stamp(record):
    out = dict(record)
    # Required, not merely tolerated: a landing record without a stamp is the
    # defect this field was added for, so its absence has to fail here.
    at = out.pop("at", None)
    assert isinstance(at, str) and _STAMP.match(at), record
    # An unknown title is null, which the optional field fills in; a known one
    # is the value the page shows and keeps a test's attention.
    if out.get("title") is None:
        out.pop("title", None)
    return out


def test_pr_or_local_retries_then_falls_back_locally(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    cwd = str(tmp_path)
    kw = {"cwd": cwd, "scope": "m", "now": 1.0}
    st = runtime.start(_medium_flow(tmp_path), caps={}, **kw)

    def report(label, outcome="ok", value=None):
        iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == label)
        return runtime.report(iid, outcome, value, **kw)

    st = report("remote-setup", "blocked", {"reason": "gh not logged in"})
    # landing-medium asks the person: retry re-runs the attempt
    st = report("ask-frame", "ok", {"brief": BRIEF})
    runtime.approve(None, decision="retry", reason="logged in", **kw)
    st = runtime.status(**kw)
    assert [t["label"] for t in st["tasks"]] == ["remote-setup"]
    st = report("remote-setup", "ok", {"medium": "pr", "reason": "gh ok", "remote": "origin",
                                       "repo": "o/r", "base": "master"})
    landing = runtime.RunStore(cwd, "m").load_state()["data"]["landing"]
    # the attempt block's return ended landing-medium; optional fields were filled
    assert _no_stamp(landing) == {"medium": "pr", "reason": "gh ok", "remote": "origin",
                                  "repo": "o/r", "base": "master", "pr_url": None,
                                  "pr_number": None, "worktree": None}
    # pr-publish without force_pr: a failed pr-open falls back to local, no question
    st = report("pr-open", "failed", {"reason": "push refused: stale info"})
    assert st["tasks"][0]["label"].rsplit("/", 1)[-1] == "local-landing-policy"
    st = report("local-landing-policy")
    published = runtime.RunStore(cwd, "m").load_state()["data"]["published"]
    assert published["medium"] == "local" and published["reason"] == "push refused: stale info"
    assert published["pr_url"] is None
    assert [t["label"] for t in st["tasks"]] == ["after"]


def test_pr_or_local_user_local_answer(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_medium_flow(tmp_path), caps={}, **kw)
    iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "remote-setup")
    st = runtime.report(iid, "blocked", {"reason": "no remote"}, **kw)
    iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "ask-frame")
    assert "no remote" in st["tasks"][0]["prompt"]
    runtime.report(iid, "ok", {"brief": BRIEF}, **kw)
    runtime.approve(None, decision="local", reason="this round only", **kw)
    st = runtime.status(**kw)
    assert st["tasks"][0]["label"].rsplit("/", 1)[-1] == "local-landing-policy"
    runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    landing = runtime.RunStore(str(tmp_path), "m").load_state()["data"]["landing"]
    assert landing["medium"] == "local"
    assert landing["reason"] == LOCAL_WHILE_BLOCKED


# The six medium scenarios of REVIEW s88 (claunch-yq80p.11): the pr-or-local
# skeleton drives the same task order and data as the two loops it replaced
# (measured old == new at c28cb8a6 / 577b5cce); pinned here as values.
#: The reason each pr-or-local call records when the person answers local,
#: read from the call's ``with: local_reason`` in the definition.
_PROCS = yaml.safe_load(V2.read_text(encoding="utf-8"))["procedures"]
LOCAL_WHILE_BLOCKED = _PROCS["landing-medium"]["body"]["with"]["local_reason"]
LOCAL_AFTER_PR_OPEN = _PROCS["pr-publish"]["body"]["with"]["local_reason"]
_SETUP = {"medium": "pr", "reason": "gh ok", "remote": "origin", "repo": "o/r", "base": "master"}
_PR = {"url": "u", "number": 7, "branch": "b", "base": "master", "tip": "t", "issues": []}
_LANDED = {**_SETUP, "pr_url": None, "pr_number": None, "worktree": None}
# `worktree` is the field the record carries so a gate need not guess which
# checkout of the repository to ask (gds6-zvwm.3.3.1). These flows have no
# branch-setup step, so the value is null — the key is present because the
# schema names it, which is the claunch-ijkge.4.1.1 shape: a declared optional
# field materializes as null rather than staying absent.
_NONE = {"remote": None, "repo": None, "base": None, "pr_url": None, "pr_number": None,
         "worktree": None}
MEDIUM_SCENARIOS = {
    "landing-ok": (False, [("remote-setup", "ok", _SETUP), ("pr-open", "ok", _PR)],
                   ["remote-setup", "pr-open", "after"],
                   {"landing": _LANDED,
                    # pr-publish stamps the status it knows at that moment
                    # (claunch-ijkge.4.1.1): the PR is open, not merged yet.
                    # ``reissued`` is the declared optional the record carries
                    # so a reject-then-reissue mark survives publish's rewrite
                    # (claunch-wh20u) — null on a round that never re-issued.
                    "published": {**_SETUP, "pr_url": "u", "pr_number": 7, "tip": "t",
                                  "status": "open", "worktree": None,
                                  "reissued": None}}),
    "landing-retry-ok": (False, [("remote-setup", "blocked", {"reason": "R1"}),
                                 ("answer", "retry", None), ("remote-setup", "ok", _SETUP),
                                 ("pr-open", "failed", {"reason": "F1"})],
                         ["remote-setup", "ask-frame", "remote-setup", "pr-open", "local-landing-policy", "after"],
                         {"landing": _LANDED,
                          "published": {"medium": "local", "reason": "F1", **_NONE}}),
    "landing-local": (False, [("remote-setup", "blocked", {"reason": "R1"}),
                              ("answer", "local", None)],
                      ["remote-setup", "ask-frame", "local-landing-policy", "pr-open"],
                      {"landing": {"medium": "local",
                                   "reason": LOCAL_WHILE_BLOCKED, **_NONE}}),
    "force-retry-local": (True, [("remote-setup", "ok", _SETUP),
                                 ("pr-open", "failed", {"reason": "F1"}), ("answer", "retry", None),
                                 ("pr-open", "failed", {"reason": "F2"}), ("answer", "local", None)],
                          ["remote-setup", "pr-open", "ask-frame", "pr-open", "ask-frame", "local-landing-policy", "after"],
                          {"landing": _LANDED,
                           "published": {"medium": "local",
                                         "reason": LOCAL_AFTER_PR_OPEN,
                                         **_NONE}}),
    "force-retry-ok": (True, [("remote-setup", "ok", _SETUP),
                              ("pr-open", "failed", {"reason": "F1"}), ("answer", "retry", None),
                              ("pr-open", "ok", _PR)],
                       ["remote-setup", "pr-open", "ask-frame", "pr-open", "after"],
                       {"landing": _LANDED,
                        "published": {**_SETUP, "pr_url": "u", "pr_number": 7,
                                      "tip": "t", "status": "open", "worktree": None,
                                      "reissued": None}}),
    # a brief spelling 'Local' answers the definition's 'local' (Z2)
    "case-Local": (False, [("remote-setup", "blocked", {"reason": "R1"}),
                           ("answer", "Local", ("retry", "Local"))],
                   ["remote-setup", "ask-frame", "local-landing-policy", "pr-open"],
                   {"landing": {"medium": "local",
                                "reason": LOCAL_WHILE_BLOCKED, **_NONE}}),
}


def _brief2(n1="retry", n2="local"):
    def opt(n):
        return {"name": n, "summary": "s", "risk": "r", "outcome": "o",
                "reversibility": "reversible"}
    return {"problem": "p", "options": [opt(n1), opt(n2)], "recommendation": n2, "why": "w"}


@pytest.mark.parametrize("scen", list(MEDIUM_SCENARIOS))
def test_pr_or_local_scenarios(scen, tmp_path, monkeypatch):
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    force, steps, order, data = MEDIUM_SCENARIOS[scen]
    chart = _medium_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, params={"force_pr": force}, **kw)
    seen = []
    for label, outcome, value in steps:
        seen.append(st["tasks"][0]["label"].rsplit("/", 1)[-1])
        if label == "answer":
            frame = next(t for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "ask-frame")
            runtime.report(frame["instance"], "ok", {"brief": _brief2(*(value or ()))}, **kw)
            runtime.approve(None, decision=outcome, reason="why", **kw)
            st = runtime.status(**kw)
        else:
            iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == label)
            st = runtime.report(iid, outcome, value, **kw)
        if st.get("tasks") and st["tasks"][0]["label"].rsplit("/", 1)[-1] == "local-landing-policy":
            seen.append("local-landing-policy")
            st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    seen.extend(t["label"].rsplit("/", 1)[-1] for t in st.get("tasks") or [])
    assert seen == order
    state = runtime.RunStore(str(tmp_path), "m").load_state()
    got = {k: _no_stamp(v) for k, v in state["data"].items()
           if k in ("landing", "published")}
    assert got == data


def test_pr_publish_keeps_the_title_the_pr_was_opened_with(tmp_path, monkeypatch):
    """``pr-open`` reports the title it opened or updated, and the landing
    record keeps it (claunch-ijkge.4.1.3): the PR page shows that value under
    the row, so it has to travel with the record rather than be looked up
    again."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_medium_flow(tmp_path), caps={}, params={"force_pr": True}, **kw)

    def report(label, outcome="ok", value=None):
        iid = next(t["instance"] for t in st["tasks"]
                   if t["label"].rsplit("/", 1)[-1] == label)
        return runtime.report(iid, outcome, value, **kw)

    st = report("remote-setup", "ok", _SETUP)
    st = report("pr-open", "ok", {**_PR, "title": "Add the PR tab"})
    data = runtime.RunStore(str(tmp_path), "m").load_state()["data"]
    # the medium is chosen before any PR exists: it stamps the time and claims
    # no title (there is none to claim yet)
    assert _STAMP.match(data["landing"]["at"])
    assert data["landing"].get("title") is None
    # the PR step is where the title becomes known, and it carries it
    published = data["published"]
    assert published["title"] == "Add the PR tab"
    assert _STAMP.match(published["at"])


def test_pr_publish_records_the_status_it_knows(tmp_path, monkeypatch):
    """``pr-publish`` stamps the status it knows on the landing record
    (claunch-ijkge.4.1.1): the PR is open and not merged. The record has to
    carry it because ``collections.prs`` drops settled items at finish, and a
    row without a status is what the PR page shows as ``RECORDED``."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_medium_flow(tmp_path), caps={}, params={"force_pr": True}, **kw)

    def report(label, outcome="ok", value=None):
        iid = next(t["instance"] for t in st["tasks"]
                   if t["label"].rsplit("/", 1)[-1] == label)
        return runtime.report(iid, outcome, value, **kw)

    st = report("remote-setup", "ok", _SETUP)
    assert runtime.RunStore(str(tmp_path), "m").load_state()["data"]["landing"].get("status") is None
    st = report("pr-open", "ok", _PR)
    data = runtime.RunStore(str(tmp_path), "m").load_state()["data"]
    # the medium is chosen before any PR exists, so it claims no status; the
    # step that opens the PR is where "open" becomes a fact
    assert data["landing"].get("status") is None
    assert data["published"]["status"] == "open"


def test_the_landing_record_carries_the_worktree_branch_setup_named(tmp_path, monkeypatch):
    """The landing record carries the round's worktree (gds6-zvwm.3.3.1).

    Every step that binds ``landing`` rewrites the map whole, so the field has
    to survive all of them: the medium picks it up from ``branch-setup``, the
    PR step hands it back, and ``landing-status`` hands it back again when the
    landing is confirmed. A gate reading the record can then ask that checkout
    rather than guess which checkout of the repository the round used.
    """
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _safe_yaml(V2)
    procs = {k: doc["procedures"][k]
             for k in ("pr-or-local", "local-landing", "landing-medium",
                       "pr-publish", "landing-status")}
    nodes = {k: {kk: vv for kk, vv in doc["nodes"][k].items() if kk in ("title", "prompt", "returns")}
             for k in ("remote-setup", "pr-open", "local-landing-policy")}
    nodes["branch-setup"] = {"prompt": "branch-setup",
                             "returns": doc["nodes"]["branch-setup"]["returns"]}
    nodes["after"] = {"prompt": "after"}
    flow = {"cflow": 2, "name": "worktree-flow", "include": ["ask-common"],
            "params": {"force_pr": {"default": False}},
            "nodes": nodes, "procedures": procs,
            "body": ["branch-setup",
                     {"call": "landing-medium", "bind": "landing"},
                     {"call": "pr-publish", "bind": "published",
                      "with": {"landing": "$data.landing", "force_pr": "$params.force_pr"}},
                     {"call": "landing-status", "bind": "landing",
                      "with": {"landing": "$data.landing", "status": "merged"}},
                     "after"]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)

    def report(label, outcome="ok", value=None):
        iid = next(t["instance"] for t in st["tasks"]
                   if t["label"].rsplit("/", 1)[-1] == label)
        return runtime.report(iid, outcome, value, **kw)

    worktree = str(tmp_path / "worktrees" / "round-5")
    st = report("branch-setup", "ok", {"base": "master", "base_hash": "abc", "branch": "b",
                                       "shared": False, "worktree": worktree})
    st = report("remote-setup", "ok", _SETUP)
    data = runtime.RunStore(str(tmp_path), "m").load_state()["data"]
    assert data["landing"]["worktree"] == worktree
    st = report("pr-open", "ok", _PR)
    data = runtime.RunStore(str(tmp_path), "m").load_state()["data"]
    assert data["published"]["worktree"] == worktree
    assert data["landing"]["worktree"] == worktree
    assert [t["label"] for t in st["tasks"]] == ["after"]
    state = runtime.RunStore(str(tmp_path), "m").load_state()["data"]
    # landing-status rewrites the record whole; the worktree survives it too
    assert state["landing"]["worktree"] == worktree
    assert state["landing"]["status"] == "merged"


def test_a_local_landing_record_keeps_the_worktree_too(tmp_path, monkeypatch):
    """The local fallback carries the worktree as well (gds6-zvwm.3.3.1).

    ``pr-or-local`` hands its local answer back from the caller's scope, so
    the path travels as a parameter rather than through ``$result`` — without
    that, the very rounds that cannot open a PR would be the ones whose record
    still leaves a gate guessing which checkout to ask.
    """
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _safe_yaml(V2)
    procs = {k: doc["procedures"][k]
             for k in ("pr-or-local", "local-landing", "landing-medium")}
    nodes = {k: {kk: vv for kk, vv in doc["nodes"][k].items() if kk in ("title", "prompt", "returns")}
             for k in ("remote-setup", "local-landing-policy")}
    nodes["branch-setup"] = {"prompt": "branch-setup",
                             "returns": doc["nodes"]["branch-setup"]["returns"]}
    nodes["after"] = {"prompt": "after"}
    flow = {"cflow": 2, "name": "local-worktree-flow", "include": ["ask-common"],
            "nodes": nodes, "procedures": procs,
            "body": ["branch-setup",
                     {"call": "landing-medium", "bind": "landing"},
                     "after"]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)

    def report(label, outcome="ok", value=None):
        iid = next(t["instance"] for t in st["tasks"]
                   if t["label"].rsplit("/", 1)[-1] == label)
        return runtime.report(iid, outcome, value, **kw)

    worktree = str(tmp_path / "worktrees" / "round-5")
    st = report("branch-setup", "ok", {"base": "master", "base_hash": "abc", "branch": "b",
                                       "shared": False, "worktree": worktree})
    st = report("remote-setup", "blocked", {"reason": "gh not logged in"})
    frame = next(t for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "ask-frame")
    runtime.report(frame["instance"], "ok", {"brief": BRIEF}, **kw)
    runtime.approve(None, decision="local", reason="no gh", **kw)
    st = runtime.status(**kw)
    assert st["tasks"][0]["label"].rsplit("/", 1)[-1] == "local-landing-policy"
    st = report("local-landing-policy", "ok", {})
    landing = runtime.RunStore(str(tmp_path), "m").load_state()["data"]["landing"]
    assert landing["medium"] == "local"
    assert landing["worktree"] == worktree
    assert [t["label"] for t in st["tasks"]] == ["after"]


def test_landing_status_rewrites_only_the_status(tmp_path, monkeypatch):
    """``landing-status`` is how a bound map gets one field changed: the
    landing record is bound whole by the medium and PR steps, so the only way
    to update ``status`` is to hand every field back. A record without
    ``title``/``tip`` comes out with nulls rather than an error — the expr
    language reads a missing key as null."""
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    flow = {"cflow": 2, "name": "status-flow",
            "params": {"record": {"default": {"medium": "pr", "reason": "why",
                                              "remote": "origin", "repo": "o/r",
                                              "base": "master", "pr_url": "u",
                                              "pr_number": 7}}},
            "nodes": {"after": {"prompt": "after"}},
            "procedures": {"landing-status": _safe_yaml(V2)["procedures"]["landing-status"]},
            "body": [{"call": "landing-status", "bind": "landing",
                      "with": {"landing": "$params.record", "status": "merged"}},
                     "after"]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    assert [t["label"] for t in st["tasks"]] == ["after"]
    landing = runtime.RunStore(str(tmp_path), "m").load_state()["data"]["landing"]
    # ``merge`` is the newest field of the record (gds6-zvwm.3.1 규격 3): the
    # self-merge branch hands the merge commit it made back through this same
    # procedure, and every other caller leaves it null.
    assert landing == {"medium": "pr", "reason": "why", "remote": "origin",
                       "repo": "o/r", "base": "master", "pr_url": "u",
                       "pr_number": 7, "tip": None, "at": None, "title": None,
                       "status": "merged", "merge": None, "worktree": None}


def _step_lists(node):
    """Every list of steps anywhere in a compiled document."""
    if isinstance(node, list):
        yield node
        for item in node:
            yield from _step_lists(item)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _step_lists(value)


def test_every_branch_that_lands_records_the_merged_status():
    """Every path that ends a round as ``landed`` writes ``status: merged`` into
    the landing record (claunch-ijkge.4.1.1). A branch without it leaves a
    finished session's row showing no status, which is the defect this fixes —
    so the guard is on the shape of the definition, not on one branch.

    자기 착지(self-merge-run) 갈래는 그 쓰기가 ``confirm-landed`` **앞**에
    온다: 프로브가 착지 기록을 ``CFLOW_DATA_LANDING`` 으로 받아 그 안의
    머지 해시를 대상 브랜치와 대조하기 때문이다(gds6-zvwm.3.1 규격 3,
    봉인 없이도 답이 서게 하는 자리). 그래서 불변식은 자리가 아니라 목록
    안의 유일성과 방향이다 — 순서를 한 모양으로 못 박으면 두 요구가
    서로를 밀어낸다."""
    doc = _safe_yaml(V2)
    assert "status" in doc["data"]["landing"], "the landing record declares no status"
    seen = 0
    for seq in _step_lists(doc):
        for i, step in enumerate(seq):
            if not isinstance(step, dict) or step.get("call") != "confirm-landed":
                continue
            seen += 1
            writes = [j for j, s in enumerate(seq)
                      if isinstance(s, dict) and s.get("call") == "landing-status"
                      and (s.get("with") or {}).get("status") == "merged"]
            assert len(writes) == 1, \
                f"confirm-landed at {seq[:i]} sits with {len(writes)} merged writes"
            j = writes[0]
            write = seq[j]
            assert write.get("bind") == "landing"
            if "merge" in (write.get("with") or {}):
                # 프로브가 읽을 값을 쓰는 자리 — 반드시 앞이다.
                assert j == i - 1, \
                    f"the write carrying the merge must precede confirm-landed: {seq[:i]}"
            else:
                assert j == i + 1, \
                    f"confirm-landed at {seq[:i]} is not followed by landing-status: {seq[j]!r}"
    # five from claunch-ijkge.4.1.1, plus claunch-az237.6's
    # landing-target-landed-recheck (the landing-target question's answer is
    # not applied when the commit landed meanwhile), plus claunch-az237.16's
    # landing-watch (the daemon's probe saw the merge) -- minus the two
    # already-merged choices (claunch-yzwut.2, claunch-gukrf), which now call
    # that same recheck instead of carrying their own landed branch
    # (claunch-1uvx5.4).
    assert seen == 6, f"expected the six landed branches, found {seen}"


# -- landing-review asks whoever takes the landing request (claunch-yq80p.12) -


def _review_route(tmp_path, relation, **start):
    """The escalate branch's route as it is in the definition, with the two
    question nodes, run for one relation."""
    import json

    from claude_launcher.cflow2 import frontend, inputs as inputs_mod, runtime

    doc = _tracked_yaml(V2)

    def find(o):
        if isinstance(o, dict):
            if o.get("id") == "landing-review-route":
                return o
            o = list(o.values())
        if isinstance(o, list):
            for v in o:
                hit = find(v)
                if hit:
                    return hit
        return None

    nodes = {k: doc["nodes"][k] for k in ("landing-review", "landing-review-leader")}
    nodes["after"] = {"prompt": "after"}
    flow = {"cflow": 2, "name": "review-route",
            "inputs": {"relation": doc["inputs"]["relation"]},
            "returns": {"held": {"reason": "str?", "rework": "bool"}},
            "data": {"claim": {"issue": "claunch-x"}},
            "procedures": {"landing-review-ready": doc["procedures"]["landing-review-ready"]},
            "nodes": nodes, "body": [find(doc["body"]) or find(doc["procedures"]), "after"]}
    chart = inputs_mod.apply(frontend.compile_text(json.dumps(flow, ensure_ascii=False)),
                             {"relation": relation} if relation else {})
    return runtime.start(chart, cwd=str(tmp_path), scope="m", caps={}, now=1.0, **start)


def _ready_probe(target=0, responders=0, calls=None):
    """A probe runner for landing-review-ready's two checks. ``target`` and
    ``responders`` are the commands' exit codes, or lists of them (one per
    measurement, the last repeated). The target check is a shell wrapper that
    turns 0/1 into 0 and anything else into 1 -- emulated here."""
    calls = calls if calls is not None else []

    def code(v, n):
        return v[min(n, len(v) - 1)] if isinstance(v, list) else v

    def probe(command, *a, **k):
        text = " ".join(command) if isinstance(command, (list, tuple)) else str(command)
        if "landing-target" in text:
            n = sum(1 for c in calls if c == "target")
            calls.append("target")
            return (0 if code(target, n) in (0, 1) else 1, "")
        if "responders" in text:
            n = sum(1 for c in calls if c == "responders")
            calls.append("responders")
            return (code(responders, n), "")
        return (2, "unexpected probe " + text)
    return probe


def _drive_ready(tmp_path, probe, times):
    from claude_launcher.cflow2 import runtime

    for at in times:
        runtime.wait_tick(at, probe_runner=probe, cwd=str(tmp_path), scope="m")
    return runtime.status(cwd=str(tmp_path), scope="m", now=times[-1], tick=False)


@pytest.mark.parametrize("relation,label,first", [
    # claunch-7l7z7: relation이 비어 있으면 independent로 읽는다 — 묻는 상대도
    # 리더부터다(종전에는 else 갈래로 가 부모부터 물었다).
    (None, "landing-review-leader", "leader"),
    ("stacked", "landing-review", "worker"),
    ("independent", "landing-review-leader", "leader"),
])
def test_landing_review_asks_by_relation(tmp_path, monkeypatch, relation, label, first):
    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    st = _review_route(tmp_path, relation)
    # the recheck stands first (claunch-5l7mj); with a leader on the roster
    # its first measurement passes and the question opens at once
    assert not st.get("asks")
    st = _drive_ready(tmp_path, _ready_probe(), [1.5])
    [ask] = st["asks"]
    assert ask["label"] == label
    chart = runtime.load_definition("improv-worker-v2")
    node = next(n for n in chart.nodes.values() if n.label == label)
    assert node.get("ask")["from"][0]["role"] == first
    # the same question either way (shared by anchors)
    other = next(n for n in chart.nodes.values() if n.label == "landing-review")
    assert node.get("ask")["prompt"] == other.get("ask")["prompt"]
    assert node.get("ask")["options"] == other.get("ask")["options"]
    # a hold answer ends the round as held with the reason, from either node
    runtime.approve(None, decision="hold", reason="queue is full",
                    cwd=str(tmp_path), scope="m", now=2.0)
    st = runtime.status(cwd=str(tmp_path), scope="m", now=2.0, tick=False)
    assert st["status"] == "done" and st.get("outcome") == "held", st.get("outcome")


# -- relation: empty at start, written once at intake (claunch-7l7z7) --------


def test_the_relation_input_has_no_default_and_both_setters():
    """The round starts with ``relation`` empty; goal setting (intake) writes
    it once and a person may overwrite it later. A non-empty default would
    make every agent write impossible (check ``set-by-default``) — that is the
    defect this change removes: a child spawned without ``cflow_inputs`` used
    to start ``stacked`` and nobody but a person could correct it."""
    from claude_launcher.cflow2 import inputs as inputs_mod

    doc = _safe_yaml(V2)
    decl = doc["inputs"]["relation"]
    assert "default" not in decl, decl
    assert set(decl["set_by"]) == {"user", "agent"}, decl
    assert decl["choices"] == ["stacked", "independent"]
    chart = _chart()
    ours = [f for f in check.check(chart)
            if f.code in ("set-by-default", "set-by-required", "set-by-unread")]
    assert ours == [], [f.message for f in ours]
    values, errors = inputs_mod.normalize(chart.meta["inputs"], {})
    assert errors == {}
    assert values["relation"] is None


def test_an_agent_writes_the_relation_once_and_a_person_overwrites_it():
    from claude_launcher.cflow2 import inputs as inputs_mod

    chart = _chart()
    schema = chart.meta["inputs"]
    values, errors = inputs_mod.normalize(schema, {})
    assert errors == {}
    values["relation"] = inputs_mod.settle(schema, values, "relation",
                                           "independent", "agent")
    assert values["relation"] == "independent"
    with pytest.raises(inputs_mod.InputsError, match="written only while empty"):
        inputs_mod.settle(schema, values, "relation", "stacked", "agent")
    values["relation"] = inputs_mod.settle(schema, values, "relation",
                                           "stacked", "user")
    assert values["relation"] == "stacked"


def test_a_relation_given_by_the_spawner_is_kept_not_rewritten():
    """The coordinator passes ``cflow_inputs: {relation}``; the child's intake
    must read that refusal as the creator's choice and carry on, not retry or
    fail. The engine half of that contract is here; the intake wording is
    pinned below."""
    from claude_launcher.cflow2 import inputs as inputs_mod

    chart = _chart()
    values, errors = inputs_mod.normalize(chart.meta["inputs"],
                                          {"relation": "independent"})
    assert errors == {}
    assert values["relation"] == "independent"
    with pytest.raises(inputs_mod.InputsError, match="already holds"):
        inputs_mod.settle(chart.meta["inputs"], values, "relation", "stacked", "agent")
    assert values["relation"] == "independent"


def test_intake_writes_the_relation_only_while_it_is_empty():
    node = _safe_yaml(V2)["nodes"]["intake"]
    prompt = node["prompt"]
    assert "flow_input" in prompt
    assert "already holds" in prompt
    assert "재시도하거나 실패로 처리하지 않고" in prompt
    assert "기본 판단은 independent" in prompt
    assert "판단 근거" in prompt
    assert "relation" in node["done_when"]
    assert "이미 값이 있었으면" in node["done_when"]


def test_branch_plan_reads_an_empty_relation_as_independent():
    """The write happens where the base is decided (branch-plan), before the
    path node acts: a value still empty there is recorded as independent so
    landing-target is not asked about an empty relation (exit 2)."""
    node = _safe_yaml(V2)["nodes"]["branch-plan"]
    prompt = node["prompt"]
    assert "relation was empty; read as independent" in prompt
    assert "flow_input" in prompt
    # the old wording made stacked the default; the value now comes from intake
    assert "stacked(기본)" not in prompt


def test_an_empty_relation_routes_the_landing_request_to_the_leader():
    from claude_launcher.cflow2 import expr

    chart = _chart()
    node = next(n for n in chart.nodes.values() if n.label == "integration-request")
    pushes = [t for t in node.get("triggers") or []
              if (t.get("push") or {}).get("to") in ("parent:landing", "leader:landing")]
    assert len(pushes) == 2

    def fired(relation):
        env = {"data": {"inputs": {"relation": relation}}, "outcome": "ok"}
        return [t["push"]["to"] for t in pushes if expr.evaluate(t["when"], env)]

    assert fired(None) == ["leader:landing"]
    assert fired("independent") == ["leader:landing"]
    assert fired("stacked") == ["parent:landing"]


def test_landing_leaders_third_group_is_the_mesh_root():
    """claunch-jdre5: a worker parented under another worker sees the leader
    the operator started as collateral — neither above it nor beside it. Both
    leader groups then miss, the question falls to a person with no clock, and
    the run waits indefinitely. ``root`` is the group that names that leader;
    the order stays nearest first, so it is tried last."""
    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    ask = doc["nodes"]["landing-review-leader"]["ask"]
    assert [(c["role"], c["scope"]) for c in ask["from"]] == [
        ("leader", "ancestor"),
        ("leader", "sibling"),
        ("leader", "root"),
    ]
    # claunch-u7nu3: every group may make the edge to the leader it names.
    assert all(c.get("connect") is True for c in ask["from"])
    assert ask["otherwise"] == "human"
    assert all(c["scope"] != "descendant" for c in ask["from"]), (
        "a run must not stand up a session to answer its own landing question"
    )


def test_stacked_landing_review_reaches_the_leader_like_independent():
    """claunch-0ka8c: a stacked round with nobody in its parent chain to merge
    has its request demoted to the leader's queue, so the question about that
    request must reach the same leaders ``landing-review-leader`` asks --
    after the worker parent, which stays first for a real stack."""
    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    stacked = doc["nodes"]["landing-review"]["ask"]["from"]
    leader = doc["nodes"]["landing-review-leader"]["ask"]["from"]
    assert stacked[0] == {"role": "worker", "scope": "ancestor"}
    assert stacked[1:] == leader
    assert doc["nodes"]["landing-review"]["ask"]["otherwise"] == "human"


def test_landing_leader_ask_wires_an_unwired_root_leader(monkeypatch):
    """claunch-u7nu3: an independent child under another worker is wired to
    its parent only, so the root leader is outside its reachable set. The
    root group's ``connect: true`` makes that one edge and asks the leader
    instead of falling to a person."""
    from claude_launcher.cflow import responders
    from claude_launcher.cflow2 import asks, runtime

    chart = runtime.load_definition("improv-worker-v2")
    node = next(n for n in chart.nodes.values() if n.label == "landing-review-leader")
    spec = runtime._ask_spec(node)
    wired = []
    monkeypatch.setattr(responders, "wire",
                        lambda mesh, me, other, **kw: wired.append((mesh, me, other)))
    lead = responders.Responder(session="s29", handle="s29", role="leader",
                                reachability="idle")
    parent = responders.Responder(session="p", handle="p", role="worker",
                                  reachability="idle")
    pool = responders.Pool(mesh="claunch", me="w", members={"s29": lead, "p": parent},
                           reachable={"p"}, ancestors=["p"], roots={"s29", "p"})
    plan = asks.plan_route({"id": "a1", "from": spec["from"]}, pool)
    assert [m["handle"] for m in plan["asked"]] == ["s29"], plan
    assert plan["group"] == 2 and plan["wired"] == ["s29"]
    assert wired == [("claunch", "w", "s29")]


# -- claunch-106mn: the peer-review question names the round's issue --------


def _batch_collection():
    """The ``batch`` declaration the definition carries (claunch-az237.28).

    Copied from the canon by the tests that build their own chart, so the
    scripts here and the definition cannot drift on the key. The round
    boundary is an effect node in the canon (``batch-clear``), so the
    declaration itself carries no ``lifecycle``.
    """
    spec = {"kind": "queue", "key": "issue", "item": {"issue": "str"},
            "access": {"push": ["driver"], "set": ["driver"], "remove": ["driver"]}}
    return {"batch": spec}


def _peer_review_ask(tmp_path, issue, items=None, workspace_move=None):
    """The peer-review node as it is in the definition, after a stub
    branch-setup, with data.claim set to ``issue``; returns the rendered
    question.

    ``items`` stands for the batch this round carried beyond the claim issue:
    the rendered question reads the ``batch`` collection, so the test seeds it
    with one ``push`` per record from a stub node's ``do:`` (the same effect
    the real ``batch-record`` nodes run). ``[]`` is a single-item round and
    None is a chart that never declares the collection at all.
    """
    import json

    from claude_launcher.cflow2 import frontend, runtime

    doc = _tracked_yaml(V2)
    setup = {k: v for k, v in doc["nodes"]["branch-setup"].items() if k in ("title", "returns")}
    nodes = {"branch-setup": {**setup, "prompt": "branch-setup"},
             "peer-review": doc["nodes"]["peer-review"],
             "after": {"prompt": "after"}}
    body = ["branch-setup", "peer-review", "after"]
    flow = {"cflow": 2, "name": "peer-review-ask",
            "data": {"claim": {"issue": issue, "how": "claimed" if issue else "no-issue-wait"},
                     "workspace_move": workspace_move},
            "nodes": nodes, "body": body}
    if items is not None:
        flow["collections"] = _batch_collection()
        nodes["batch-seed"] = {"prompt": "batch-seed", "do": [
            {"push": {"to": "batch", "item": {"issue": "'%s'" % rec["issue"]}}}
            for rec in items]}
        flow["body"] = ["branch-setup", "batch-seed", "peer-review", "after"]
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    kw = dict(cwd=str(tmp_path), scope="m")
    st = runtime.start(chart, caps={}, now=1.0, **kw)
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"branch": "s1-gist", "base": "master", "base_hash": "0" * 40,
                         "shared": False}, now=2.0, **kw)
    if items is not None:
        st = runtime.report(st["tasks"][0]["instance"], "ok", {}, now=3.0, **kw)
    [ask] = st["asks"]
    assert ask["label"] == "peer-review"
    return ask["prompt"]


def test_peer_review_question_carries_moved_worktree_and_original_board(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    prompt = _peer_review_ask(tmp_path, "claunch-zzz", workspace_move={
        "worktree": "/other/repo/worktree", "board_cwd": "/original/repo"})
    assert "/other/repo/worktree" in prompt
    assert "/original/repo" in prompt
    assert "git -C <worktree>" in prompt
    assert "--board-cwd" in prompt
    assert "abstain" in prompt


def test_peer_review_question_names_the_round_issue_and_branch(tmp_path, monkeypatch):
    """claunch-106mn: the reviewer read "the in_progress item the asker is
    assignee of" off the board. On a re-request after a re-measure the round's
    issue was already in_review and the reviewer judged the session's HOLD
    issue instead (ask2-93b0effa). The question now carries data.claim.issue
    and the branch."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    prompt = _peer_review_ask(tmp_path, "claunch-zzz")
    assert "claunch-zzz" in prompt
    assert "s1-gist" in prompt
    assert "${data.claim.issue}" not in prompt


def test_peer_review_question_without_an_issue_falls_back_to_both_statuses(tmp_path, monkeypatch):
    """A round with no issue leaves the reference as written."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    prompt = _peer_review_ask(tmp_path, None)
    assert "${data.claim.issue}" in prompt


# -- claunch-peer-review-batch-scope-x05sq: the ask names every batched issue -


def test_peer_review_question_lists_every_issue_the_batch_carried(tmp_path, monkeypatch):
    """A batch round commits several issues to one branch (claunch-7r1qr). The
    ask named only ``data.claim.issue``, so on PR #636 the reviewer read two
    of three commits as out of scope and judged them only after the worker
    told it otherwise — the judgement was right, and the question was what
    made it nearly not. The rendered question now carries the loop's own
    report of what else went in."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    prompt = _peer_review_ask(
        tmp_path, "claunch-aaa",
        [{"issue": "claunch-bbb", "n": 2}, {"issue": "claunch-ccc", "n": 3}],
    )
    assert "claunch-aaa" in prompt
    assert '"issue": "claunch-bbb"' in prompt
    assert '"issue": "claunch-ccc"' in prompt


def test_peer_review_question_calls_a_single_item_round_single(tmp_path, monkeypatch):
    """The regression half: a round that carried only its claim issue reads
    the empty list."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    prompt = _peer_review_ask(tmp_path, "claunch-zzz", [])
    assert "${result['items-pass'].value}" not in prompt
    assert "[]" in prompt
    assert "claunch-zzz" in prompt


def test_peer_review_question_says_how_to_read_an_unrendered_item_list(tmp_path, monkeypatch):
    """When the chart declares no ``batch`` collection the reference stays as
    written, and the question's own fallback is what the reader follows
    (claunch-az237.28: the column is a collection now, not a result slot)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    prompt = _peer_review_ask(tmp_path, "claunch-zzz")
    assert "${col.batch}" in prompt


# -- claunch-0adj8: the slot the ask reads belongs to this round ------------


def _batch_step(doc, step_id):
    """The step ``step_id`` of the batch try in ``worker-round``, by id.

    Looked up by id rather than position: the try also opens with
    ``feasibility`` (claunch-101wi), and a guard pinned to an index breaks
    on every step added in front of the one it means.
    """
    # the batch is the work round's body (claunch-5h24e.2: round-body's else)
    # by id: the round opens with round-blocked-reset (claunch-k3p0g)
    [body] = [s for s in doc["procedures"]["worker-round"]["body"]
              if isinstance(s, dict) and s.get("id") == "round-body"]
    [batch] = [s for s in body["cond"][-1]["else"] if s.get("id") == "batch"]
    steps = batch["loop"]["do"]["try"]
    found = [s for s in steps if isinstance(s, dict) and s.get("id") == step_id]
    assert len(found) == 1, [s.get("id") if isinstance(s, dict) else s for s in steps]
    return found[0]


def _batch_column_chart(doc, after="peer-review"):
    """The real ``items-pass`` node from the canon, with its surroundings
    stubbed, called twice: ``full`` (a batch of two) then ``stack-only``.

    The round opens with a stub ``round-blocked-reset`` and the canon's real
    ``batch-clear`` node, so the clearing of the column at a round boundary is
    the definition's own, and the recording node is the real ``batch-record``
    under the ``items`` loop."""
    import json

    from claude_launcher.cflow2 import frontend, runtime

    ip = _batch_step(doc, "items-pass")
    seed = _batch_step(doc, "item-cursor-seed")
    [clear] = [s for s in doc["procedures"]["worker-round"]["body"]
               if isinstance(s, dict) and s.get("id") == "batch-clear"]

    def task_of(name, src, prompt=None):
        keeps = ("title", "returns", "effects")
        return {**{k: v for k, v in src.items() if k in keeps},
                "prompt": name if prompt is None else prompt}

    flow = {
        "cflow": 2, "name": "batch-column",
        "collections": _batch_collection(),
        "data": {"claim": {"issue": "CLAIM-0", "how": "claimed"}},
        "nodes": {"item-intake": task_of("item-intake", doc["nodes"]["item-intake"]),
                  # the brief's own line, so the rendered text is measured through
                  # the engine rather than only the collection's contents
                  "peer-review": task_of("peer-review", doc["nodes"]["peer-review"],
                                         prompt="이 브랜치에 함께 실린 이슈: ${col.batch}"),
                  # claunch-fmgx1: the item pass's fail is caught next to the
                  # call. These two are the canon's own brief and record, with
                  # their prompts stubbed so the test drives their values.
                  "item-fail-brief": task_of("item-fail-brief",
                                             doc["nodes"]["item-fail-brief"]),
                  "item-fail-record": task_of("item-fail-record",
                                              doc["nodes"]["item-fail-record"]),
                  # the step after the items loop in the fail-path tests: the
                  # landing path whose reachability is what claunch-fmgx1 fixes
                  "land-stub": {"prompt": "land",
                                "returns": {"ok": {"landed": "bool"}}},
                  # The item pass's report: the issues the pass carried beyond
                  # the claim issue (the canon asks for exactly this in
                  # ``commit``).
                  "item-task": {"prompt": "item",
                                "returns": {"ok": {"issues": "list?"}}}},
        "procedures": {
            "item": {"params": {"verify": {"type": "str", "default": ""}},
                     "body": ["item-task"]},
            # the canon's own cursor procedure — the fail path reads its value
            "item-cursor": doc["procedures"]["item-cursor"],
            "round-blocked-mark": {
                "params": {"blocked": {"type": "bool", "default": False}},
                "returns": {"ok": {"blocked": "bool"}},
                "body": [{"return": "ok", "value": {"blocked": False}}]},
            "worker-round": {"params": {"mode": {"type": "str", "default": "full"},
                                        "verify": {"type": "str", "default": ""}},
                             "body": [{"id": "round-blocked-reset",
                                       "call": "round-blocked-mark",
                                       "with": {"blocked": False}},
                                      clear, seed, ip, after]},
        },
        "body": [{"id": "round-one", "call": "worker-round", "with": {"mode": "full"}},
                 {"id": "round-two", "call": "worker-round", "with": {"mode": "stack-only"}}],
    }
    return frontend.compile_text(json.dumps(flow, ensure_ascii=False)), runtime


def test_the_batch_column_records_what_the_item_pass_carried(tmp_path, monkeypatch):
    """claunch-az237.28. ``items-pass``'s own value is empty in a batch round
    whose extra issue never went through ``item-intake`` (run
    20261126-054729-7ad08a: the second issue was implemented inside the first
    ``item`` pass). The column the two briefs read is now the ``batch``
    collection, written by the canonical ``batch-record`` node from the item
    procedure's ``issues`` report — so it records what the pass actually
    carried, not what the queue-next option chose."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    doc = _tracked_yaml(V2)
    chart, runtime = _batch_column_chart(doc)
    kw = {"cwd": str(tmp_path), "scope": "bc"}
    t = [1.0]

    def nxt():
        t[0] += 1
        return t[0]

    st = runtime.start(chart, caps={}, **kw, now=nxt())
    # iteration 1: the claim issue alone; nothing to record
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"issues": []}, **kw, now=nxt())
    assert st["collections"]["batch"]["items"] == []
    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "next", reason="a second issue is queued",
                        **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-1", "n": 2}, **kw, now=nxt())
    # iteration 2: this pass carried BATCH-1 beside the claim issue
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issues": ["BATCH-1"]}, **kw, now=nxt())
    [rec] = st["collections"]["batch"]["items"]
    assert rec["issue"] == "BATCH-1"

    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "drained", reason="queue empty", **kw, now=nxt())
    [standing] = st["tasks"]
    assert standing["label"].rsplit("/", 1)[-1] == "peer-review"
    assert '"issue": "BATCH-1"' in standing["prompt"]
    # the column is the issues carried *beyond* the claim issue: the claim
    # issue is printed by its own line, never as a record of the list
    assert '"issue": "CLAIM-0"' not in standing["prompt"]


def test_the_batch_column_is_empty_again_in_the_next_round(tmp_path, monkeypatch):
    """The other half of claunch-0adj8: the column is run state that outlives a
    round unless something clears it. The canon clears it with its own
    ``batch-clear`` node — the round body's second step, right after
    ``round-blocked-reset`` and before the full/stack-only branch, so every
    round passes it — which sweeps the collection by key. The collection
    carries no ``lifecycle``: ``reset_at`` would name a node the callee
    definitions do not have, and ``check()`` refuses that
    (claunch-az237.28, claunch-az237.28.1). A ``stack-only`` round therefore
    prints ``[]`` — a single-item round — instead of the list the previous
    round carried."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    doc = _tracked_yaml(V2)
    chart, runtime = _batch_column_chart(doc)
    kw = {"cwd": str(tmp_path), "scope": "bc2"}
    t = [1.0]

    def nxt():
        t[0] += 1
        return t[0]

    st = runtime.start(chart, caps={}, **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"issues": []}, **kw, now=nxt())
    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "next", reason="a second issue is queued",
                        **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-1", "n": 2}, **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issues": ["BATCH-1"]}, **kw, now=nxt())
    assert [r["issue"] for r in st["collections"]["batch"]["items"]] == ["BATCH-1"]
    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "drained", reason="queue empty", **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"decision": "pass"},
                        **kw, now=nxt())

    # round two is stack-only: the batch loop does not run, and the column was
    # cleared at the round's first node
    assert st["collections"]["batch"]["items"] == []
    [standing] = st["tasks"]
    assert standing["label"].rsplit("/", 1)[-1] == "peer-review"
    assert "BATCH-1" not in standing["prompt"]
    assert "${col.batch}" not in standing["prompt"]
    assert standing["prompt"].rstrip().endswith("[]")


def test_the_batch_column_wiring_in_the_canon():
    """The definition-side contract: one writer (the item procedure's report),
    one reader pair, and a collection that is cleared at the round's first
    node. Static, so a later edit cannot quietly re-point a brief at a value
    nobody records."""
    text = V2.read_text(encoding="utf-8")
    doc = _tracked_yaml(V2)

    spec = doc["collections"]["batch"]
    assert spec["kind"] == "queue" and spec["key"] == "issue"
    assert spec["item"] == {"issue": "str"}
    assert "lifecycle" not in spec

    # the round boundary is the canon's own node, right after the round's first
    # one: a `do:` entry takes collection ops only, so the clear is a node
    body = doc["procedures"]["worker-round"]["body"]
    ids = [s.get("id") if isinstance(s, dict) else s for s in body]
    assert ids.index("batch-clear") == ids.index("round-blocked-reset") + 1, ids
    [clear] = [s for s in body if isinstance(s, dict) and s.get("id") == "batch-clear"]
    sweep = clear["foreach"]
    assert sweep["in"] == "items('batch')" and sweep["as"] == "carried"
    assert sweep["do"][0]["do"][0]["remove"] == {"in": "batch", "key": "$carried.issue"}

    # the item procedure reports the extras; nothing else judges them
    assert doc["nodes"]["commit"]["returns"]["ok"]["issues"] == "list?"

    loop = _batch_step(doc, "items-pass")["cond"][0]["then"]["loop"]
    ids = [s.get("id") if isinstance(s, dict) else s for s in loop["do"]]
    # claunch-fmgx1: the call sits in a try of its own, so the recording node
    # follows that try, not the call
    assert ids.index("batch-record") == ids.index("item-pass") + 1, ids
    [pass_] = [s for s in loop["do"] if isinstance(s, dict) and s.get("id") == "item-pass"]
    [call_] = pass_["try"]
    assert call_.get("id") == "item" and call_.get("call") == "item", call_
    assert list(pass_["catch"]) == ["fail"], pass_["catch"]
    record = next(s for s in loop["do"] if isinstance(s, dict) and s.get("id") == "batch-record")
    foreach = record["cond"][0]["then"]["foreach"]
    assert foreach["in"] == "$result['item'].value.issues"
    push = foreach["do"][0]["do"][0]["push"]
    assert push["to"] == "batch" and push["item"] == {"issue": "$carried"}

    # the old column is gone from every reader, and the pass is only a switch
    assert "result['items-pass'].value" not in text
    # three readers: the pr-submitted brief, the peer-review brief and the
    # item-fail gate (claunch-fmgx1) — none of them a result slot
    assert text.count("${col.batch}") == 3
    assert _batch_step(doc, "items-pass")["cond"][1] == {"else": []}


def test_the_batch_loops_maxima_keep_up_with_the_items_loop():
    """``batch-record`` and ``batch-clear`` bound their ``foreach`` with the same
    number the ``items`` loop uses for its pass count, and nothing in the
    language ties the three together — the expression language has no integer
    constant to read, so raising one leaves the others behind: the recording
    pass stops for approval at ``max + 1``, and the clear stops the same way
    partway through the collection (claunch-az237.28.1).

    What this measures, and the premise under it: the ``items`` loop's ``max``
    counts **passes**, while the collection grows by the sum of each pass's
    report — read literally, the column could hold ``batch-record.max *
    items.loop.max`` records, and this test would still be green. The real
    bound is the batch cap, the number of issues one batch carries (10), and
    that cap is prose: the ``queue-next`` brief counts it (the comment that
    says "배치 상한(10)은 여기서 센다" and the two sentences that cut the batch
    at 10 issues), not code. So this test holds the pass count and the two
    maxima together on the premise that the prose cap is kept; a pass that
    carries more than ``batch-record``'s max in one report is outside what it
    measures."""
    doc = _tracked_yaml(V2)

    loop = _batch_step(doc, "items-pass")["cond"][0]["then"]["loop"]
    passes = loop["max"]
    assert isinstance(passes, int) and passes > 0, passes

    [record] = [s for s in loop["do"]
                if isinstance(s, dict) and s.get("id") == "batch-record"]
    record_max = record["cond"][0]["then"]["foreach"]["max"]

    body = doc["procedures"]["worker-round"]["body"]
    [clear] = [s for s in body if isinstance(s, dict) and s.get("id") == "batch-clear"]
    clear_max = clear["foreach"]["max"]

    assert record_max >= passes, (record_max, passes)
    assert clear_max >= passes, (clear_max, passes)


def test_a_failed_item_pass_records_nothing(tmp_path, monkeypatch):
    """``batch-record`` reads ``$result['item'].value.issues`` — the run-wide
    result table keyed by node label, not a ``$prev`` binding. A pass whose
    outcome is not ``ok`` leaves that call's slot as ``{fail, null}``
    (claunch-fmgx1: the fail is caught next to the call now, and the loop body
    goes on to ``batch-record`` after the handler), so the failed pass records
    nothing and the previous pass's list is not pushed a second time."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    doc = _tracked_yaml(V2)
    chart, runtime = _batch_column_chart(doc)
    kw = {"cwd": str(tmp_path), "scope": "bf"}
    t = [1.0]

    def nxt():
        t[0] += 1
        return t[0]

    st = runtime.start(chart, caps={}, **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"issues": []}, **kw, now=nxt())
    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "next", reason="a second issue is queued",
                        **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-1", "n": 2}, **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issues": ["BATCH-1"]}, **kw, now=nxt())
    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "next", reason="a third issue is queued",
                        **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "n": 3}, **kw, now=nxt())
    assert [r["issue"] for r in st["collections"]["batch"]["items"]] == ["BATCH-1"]

    # the next pass fails: the fail is caught next to the call (claunch-fmgx1),
    # so the brief stands and nothing is recorded for the failed pass
    st = runtime.report(st["tasks"][0]["instance"], "fail",
                        {"reason": "the work did not land"}, **kw, now=nxt())
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["item-fail-brief"], st["tasks"]
    assert [r["issue"] for r in st["collections"]["batch"]["items"]] == ["BATCH-1"]


# -- claunch-fmgx1: one item's fail does not skip the landing path ----------


def _label(st, i=0):
    return st["tasks"][i]["label"].rsplit("/", 1)[-1]


def _to_failed_second_item(runtime, st, nxt, kw):
    """Drive the batch chart to the moment the second item's pass fails:
    pass 1 ok (the claim alone), queue-next -> next (item-intake BATCH-1),
    pass 2 commits and records BATCH-1, queue-next -> next (item-intake
    BATCH-2), pass 3 fails. So the round holds one landed item when the
    failure arrives — the commits claunch-fmgx1 keeps on the landing path."""
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"issues": []}, **kw, now=nxt())
    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "next", reason="a second issue is queued",
                        **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-1", "n": 2}, **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issues": ["BATCH-1"]}, **kw, now=nxt())
    [ch] = st["choices"]
    st = runtime.select(ch["instance"], "next", reason="a third issue is queued",
                        **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "n": 3}, **kw, now=nxt())
    st = runtime.report(st["tasks"][0]["instance"], "fail", None, **kw, now=nxt())
    assert _label(st) == "item-fail-brief", st["tasks"]
    return st


def _failed_item_chart(tmp_path, monkeypatch, scope):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    chart, runtime = _batch_column_chart(doc, after="land-stub")
    kw = {"cwd": str(tmp_path), "scope": scope}
    t = [1.0]

    def nxt():
        t[0] += 1
        return t[0]

    st = runtime.start(chart, caps={}, **kw, now=nxt())
    return doc, runtime, st, kw, nxt, t


def test_a_failed_batch_item_still_reaches_the_landing_path(tmp_path, monkeypatch):
    """claunch-fmgx1 완료 기준 1. The second item's pass reports ``fail``.
    The fail is caught next to that call, the person picks ``fail`` at the
    gate, the item is recorded on the board — and the same batch's other
    item commits still reach the next step of the round (here the landing
    stub), instead of the whole round sequence aborting."""
    doc, runtime, st, kw, nxt, _t = _failed_item_chart(tmp_path, monkeypatch, "fmgx1-fail")

    st = _to_failed_second_item(runtime, st, nxt, kw)
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "reason": "표적 테스트 red"}, **kw, now=nxt())
    [gate] = st["choices"]
    assert gate["label"].rsplit("/", 1)[-1] == "item-fail-gate"
    assert gate["chooser"] == "user"
    # the driver cannot answer it; a person does
    with pytest.raises(runtime.FlowError):
        runtime.select(gate["instance"], "fail", reason="mine", **kw, now=nxt())
    st = runtime.select(gate["instance"], "fail", reason="다음 회차로 넘긴다",
                        caller="user", **kw, now=nxt())
    assert _label(st) == "item-fail-record", st["tasks"]
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "reason": "표적 테스트 red"}, **kw, now=nxt())

    # the landing path stands — the fail did not abort the round's sequence
    assert _label(st) == "land-stub", st["tasks"]
    # the item recorded before the failure is still in the batch column
    assert [r["issue"] for r in st["collections"]["batch"]["items"]] == ["BATCH-1"]
    # the failed item is not picked again in this round: the loop broke, so no
    # third pass and no queue-next choice stands
    assert st["choices"] == []
    journal = runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
    fails = [e for e in journal if e.get("event") == "reported"
             and e.get("outcome") == "fail"]
    assert fails, "the item's fail is on the record"
    recorded = [e for e in journal if e.get("event") == "reported"
                and "item-fail-record" in (e.get("node") or "")]
    assert recorded and recorded[-1]["value"]["issue"] == "BATCH-2", recorded


def test_a_retried_item_runs_once_more_and_then_the_gate_is_skipped(tmp_path, monkeypatch):
    """claunch-fmgx1: retry re-runs that item in the same round. The cursor's
    ``retries`` is 1 after the pick, so a second fail goes straight to the
    record and the landing path — the same failure does not put the person in
    front of the same gate twice."""
    doc, runtime, st, kw, nxt, _t = _failed_item_chart(tmp_path, monkeypatch, "fmgx1-retry")

    st = _to_failed_second_item(runtime, st, nxt, kw)
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "reason": "표적 테스트 red"}, **kw, now=nxt())
    [gate] = st["choices"]
    st = runtime.select(gate["instance"], "retry", reason="고칠 수 있다",
                        caller="user", **kw, now=nxt())

    # the item pass runs again in the same round
    assert _label(st) == "item-task", st["tasks"]
    assert st["data"]["current_item"] == {"issue": "BATCH-2", "retries": 1}
    st = runtime.report(st["tasks"][0]["instance"], "fail", None, **kw, now=nxt())
    assert _label(st) == "item-fail-brief", st["tasks"]
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "reason": "같은 실패"}, **kw, now=nxt())

    # at the cap: no gate, straight to the record and the landing path
    assert _label(st) == "item-fail-record", st["tasks"]
    assert st["choices"] == []
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "reason": "같은 실패"}, **kw, now=nxt())
    assert _label(st) == "land-stub", st["tasks"]


def test_the_fail_gate_expires_into_the_fail_branch(tmp_path, monkeypatch):
    """An unattended round must not stop at the gate: the 300-second timeout
    takes the fail branch (record, then the landing path), never retry."""
    doc, runtime, st, kw, nxt, t = _failed_item_chart(tmp_path, monkeypatch, "fmgx1-window")

    st = _to_failed_second_item(runtime, st, nxt, kw)
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "reason": "표적 테스트 red"}, **kw, now=nxt())
    [gate] = st["choices"]
    assert gate["chooser"] == "user"

    t[0] += 400  # past the timeout's 300 seconds
    runtime.wait_tick(now=t[0], **kw)
    # the gate is gone and the fail branch stands on its own
    assert [c["label"].rsplit("/", 1)[-1] for c in
            runtime.status(cwd=kw["cwd"], scope=kw["scope"])["choices"]] == []
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"])
    assert _label(st) == "item-fail-record", st["tasks"]
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"issue": "BATCH-2", "reason": "표적 테스트 red"}, **kw, now=nxt())
    assert _label(st) == "land-stub", st["tasks"]


def test_the_item_fail_path_is_wired_next_to_the_call_and_leaves_the_batch_catch_alone():
    """The definition-side contract (claunch-fmgx1). The batch try's catch set
    is untouched — a ``fail`` there would send the round somewhere other than
    the landing path — and the narrow try around ``call: item`` catches only
    ``fail``, so blocked/held/tests-pending keep their existing routes."""
    doc = _tracked_yaml(V2)

    body = [s for s in doc["procedures"]["worker-round"]["body"]
            if isinstance(s, dict) and s.get("id") == "round-body"][0]
    [batch] = [s for s in body["cond"][-1]["else"] if s.get("id") == "batch"]
    catch = batch["loop"]["do"]["catch"]
    assert set(catch) == {"rework", "landed", "held", "blocked", "pr-submitted",
                          "tests-pending"}, sorted(catch)

    loop = _batch_step(doc, "items-pass")["cond"][0]["then"]["loop"]
    ids = [s.get("id") if isinstance(s, dict) else s for s in loop["do"]]
    # the cursor is seeded for every pass before the loop opens
    try_steps = [s.get("id") if isinstance(s, dict) else s
                 for s in batch["loop"]["do"]["try"]]
    assert try_steps.index("item-cursor-seed") == try_steps.index("items-pass") - 1
    [seed] = [s for s in batch["loop"]["do"]["try"]
              if isinstance(s, dict) and s.get("id") == "item-cursor-seed"]
    assert seed["call"] == "item-cursor" and seed["bind"] == "current_item"

    cursor = doc["procedures"]["item-cursor"]
    assert cursor["returns"]["ok"] == {"issue": "str", "retries": "int"}

    [pass_] = [s for s in loop["do"] if isinstance(s, dict) and s.get("id") == "item-pass"]
    assert list(pass_["catch"]) == ["fail"]
    handler = pass_["catch"]["fail"]
    assert handler[0] == {"seq": ["item-fail-brief"], "bind": "item_fail"}
    [route] = [s for s in handler if isinstance(s, dict) and s.get("id") == "item-fail-route"]
    [capped, else_] = route["cond"]
    # no arithmetic and no `a or 0` in this language (`or` returns a bool):
    # the retry branch writes exactly 1, and a fresh item's cursor has no
    # `retries` key at all (null), so the cap check is equality with 1
    assert capped["if"] == "$data.current_item.retries == 1"
    assert capped["then"] == ["item-fail-record", {"break": "items"}]
    [window] = else_["else"]
    assert window["id"] == "item-fail-window"
    timeout = window["timeout"]
    assert timeout["seconds"] == 300
    assert timeout["else"] == ["item-fail-record", {"break": "items"}]
    [gate] = timeout["do"]
    assert gate["id"] == "item-fail-gate"
    choose = gate["choose"]
    assert choose["chooser"] == ["user"]
    retry, fail = choose["options"]["retry"], choose["options"]["fail"]
    # retry moves the cursor to retries=1 and goes back to the same body
    assert retry["then"] == [{"call": "item-cursor",
                              "with": {"issue": "$data.item_fail.issue", "retries": 1},
                              "bind": "current_item"},
                             {"continue": "items"}]
    assert fail["then"] == ["item-fail-record", {"break": "items"}]

    # the next item's cursor is bound where item-intake is chosen
    [q] = [s for s in loop["do"] if isinstance(s, dict) and s.get("id") == "queue-next"]
    assert q["choose"]["options"]["next"]["then"] == \
        {"seq": ["item-intake"], "bind": "current_item"}


def test_the_wrapup_carries_each_batch_items_result():
    """claunch-fmgx1 완료 기준 3: the round's final report says, item by item,
    which commits landed and which item ended ``WORK FAIL`` (with the reason
    read back from the board, not from memory)."""
    doc = _tracked_yaml(V2)
    wrapup = doc["nodes"]["wrapup"]
    assert "항목별 결과" in wrapup["prompt"]
    assert "WORK FAIL" in wrapup["prompt"]
    assert "WORK FAIL" in wrapup["done_when"]


# -- claunch-0b8dx: no round cap, end on every issue closed ------------------


def test_the_round_count_is_not_capped():
    """User decision 2026-10-07: a run keeps taking rounds while the queue
    has work. The engine wants a positive loop max, so it is set out of
    reach, and node visits (which grow with rounds) are not capped."""
    chart = _chart()
    assert chart.meta["max_visits"] == 0
    rounds = next(n for n in chart.nodes.values() if n.label == "rounds")
    assert rounds.props["max"] >= 10000
    assert "visits.intake" not in V2.read_text(encoding="utf-8").split("self에는")[-1][:400]
    assert "self 상한" not in V2.read_text(encoding="utf-8")


def test_the_end_decision_brief_carries_the_settle_probe():
    """claunch-2wneb moved the person's disposition of what is left to the end
    decision; claunch-qau1c keeps it there, read from the probe's last
    reading (data.settle_probe) instead of settle-stall's reason."""
    chart = _chart()
    assert chart.data["settle_probe"] == {"exit": None, "output": None}
    end = [n for n in chart.nodes.values() if "data.settle_probe" in str(n.get("with_"))]
    assert [n.id for n in end] and all("end-decision" in n.id for n in end)
    assert not [n for n in chart.nodes.values() if "settle-stall" in str(n.get("with_"))]


def test_wrapup_and_settle_wait_say_the_new_settlement():
    """s88 H2: no prose left claiming the old 'someone holds it' settlement."""
    text = _words(V2.read_text(encoding="utf-8"))
    assert "두 자리가 같은 것을 읽어야 정산의" not in text
    assert "생성 이슈 정산 대기" not in text
    assert "claunch gate settle-ready" in text


# -- claunch-60539: the round's issue is recorded in run data ----------------


def test_the_resolved_issue_is_bound_to_data_claim():
    """User decision 2026-10-07 (option A): what resolve-issue settles is the
    run's record of the round's issue, beside the start input it began with."""
    chart = _chart()
    assert chart.data["claim"] == {"issue": None, "how": None}
    bound = [n for n in chart.nodes.values() if getattr(n, "bind", None) == "claim"]
    # claunch-jx4xx: the second binder is the defensive gate before the landing
    # request, which fills the record when the round reaches it unbound
    assert [n.label for n in bound] == ["resolve", "late-issue"]
    # the record has the procedure's return shape
    assert 'ok: {issue: "str?", how: str}' in V2.read_text(encoding="utf-8")


def _then_nodes(option):
    then = option["then"]
    return then if isinstance(then, list) else [then]


def test_resolve_issue_mints_an_issue_when_none_is_bound():
    """claunch-jx4xx: a round that left resolve-issue without an issue could
    not be queued for landing (NOT queued, claunch-b7bvt). Every branch but
    the user's explicit none now ends with an issue id."""
    doc = _safe_yaml(V2)
    options = doc["procedures"]["resolve-issue"]["body"]["cond"][-1]["else"]["choose"]["options"]
    wait = _then_nodes(options["no-issue-wait"])
    assert wait[0] == "issue-create"
    assert wait[1]["value"]["issue"] == "$result['issue-create'].value.issue"
    claimed = options["claimed"]["then"]["cond"]
    assert claimed[0]["if"] == "$result['intake-issue'].value.issue == null"
    assert "issue-create" in claimed[0]["then"]
    auto = options["no-issue-auto"]["then"]
    assert auto[0] == "issue-auto"
    assert auto[1]["cond"][0]["if"] == "$result['issue-auto'].value.issue == null"
    assert "issue-create" in auto[1]["cond"][0]["then"]
    # the explicit consent path stays issue-less
    none = options["unclaimed"]["then"][-1]["cases"]["none"]
    assert none["value"] == {"how": "none"}


def test_the_landing_request_is_gated_on_a_bound_issue():
    """claunch-jx4xx: the gate runs just before integration-request, only when
    the round has no issue and the user did not say none, and it rebinds claim."""
    doc = _safe_yaml(V2)
    gate = _find_id(doc["procedures"], "issue-gate")
    assert gate["cond"][0]["if"] == "$data.claim.issue == null and $data.claim.how != 'none'"
    late = gate["cond"][0]["then"]
    assert late["call"] == "ensure-issue" and late["bind"] == "claim"
    assert doc["procedures"]["ensure-issue"]["returns"]["ok"] == {"issue": "str", "how": "str"}
    def sequence_with_gate(tree):
        if isinstance(tree, dict):
            tree = list(tree.values())
        if isinstance(tree, list):
            if any(isinstance(n, dict) and n.get("id") == "issue-gate" for n in tree):
                return tree
            for sub in tree:
                got = sequence_with_gate(sub)
                if got is not None:
                    return got
        return None

    seq = sequence_with_gate(doc["procedures"])
    assert seq is not None
    labels = [n.get("id") if isinstance(n, dict) else n for n in seq]
    # claunch-101wi: the landing-channel check stands between the issue gate
    # and the request; nothing else may raise a request there. claunch-ijkge
    # adds pr-submitted-route after the gate: auto_merge=false ends the round
    # at PR submission, so it must not reach the request either — and it runs
    # after the gate so the marker task has the bound issue. claunch-yzwut
    # adds self-merge-route: a round the person sent to merge-by-agent leaves
    # here as landed instead of filing a request, and a round whose receiver
    # appeared meanwhile falls through to the channel check.
    # claunch-ary2g: the validation loop sits inside request-cycle
    between = labels[labels.index("issue-gate") + 1:labels.index("request-cycle")]
    # claunch-1uvx5.5: the channel check is the engine's probe, the agent's
    # choice only where it cannot decide, and one cond that runs the branch
    assert between == ["pr-submitted-route", "self-merge-route", "landing-channel-probe",
                       "landing-channel-decide", "landing-channel-apply"]
    assert _find_id(seq, "integration-validation-loop") is not None


def test_a_pending_start_issue_is_waited_for_then_recorded(tmp_path):
    """claunch-5p2j4, the workflow text only: a session created with "an
    existing issue" and none picked waits in intake for the id, intake-issue
    takes it (and records the start input under its existing flow_input
    clause, pinned by test_cflow2_input_set), and issue-check reads the line
    as claimed rather than as either "no issue" answer. That the daemon
    leaves inputs.issue empty is test_board_input_issue's."""
    from claude_launcher.daemon import beads

    # the line's leading word as the daemon writes it into the opening
    marker = beads.compose_none_note(beads.ISSUE_PENDING).split(":", 1)[0] + ":"
    v2 = _safe_yaml(V2)
    assert marker in v2["nodes"]["intake"]["prompt"]
    assert marker in v2["nodes"]["intake-issue"]["prompt"]
    assert marker in v2["procedures"]["resolve-issue"]["body"]["cond"][-1]["else"]["choose"]["prompt"]
    assert marker in V1.read_text(encoding="utf-8")


def _find_id(tree, wanted):
    if isinstance(tree, dict):
        if tree.get("id") == wanted:
            return tree
        tree = list(tree.values())
    if isinstance(tree, list):
        for sub in tree:
            got = _find_id(sub, wanted)
            if got is not None:
                return got
    return None


def _prior_flow(tmp_path):
    """intake -> the prior-search block as it is in the definition ->
    intake-issue, with the three nodes' prompts and returns (claunch-onbdf)."""
    doc = _safe_yaml(V2)
    block = _find_id(doc["procedures"], "prior-search")
    keep = ("title", "prompt", "returns", "executor", "effects")
    nodes = {k: {kk: vv for kk, vv in doc["nodes"][k].items() if kk in keep}
             for k in ("intake", "prior-context", "prior-context-fallback", "intake-issue")}
    flow = {"cflow": 2, "name": "prior-flow", "include": doc["include"], "nodes": nodes,
            "fragments": doc.get("fragments") or {},
            "data": {"prior": doc["data"]["prior"]},
            "body": ["intake", block, "intake-issue"]}
    from claude_launcher.cflow2 import frontend
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


INTAKE = {"goal": "g", "scope": "s", "branch_gist": "b", "evidence": "e"}


def test_read_only_steps_that_need_a_shell_are_run_by_the_driver():
    chart = _chart()
    got = {n.label: n.executor for n in chart.nodes.values() if n.label in DRIVER_RUN}
    assert got == {label: ["inline"] for label in DRIVER_RUN}


def test_a_failed_prior_context_does_not_end_the_round(tmp_path, monkeypatch):
    """claunch-onbdf: 8 of 9 trial runs lost their round when the read-only
    search delegation failed (a readonly violation, a refused MCP call) and
    went to settle without work, review or landing. The search is not a gate
    (v1 does it inside intake): the driver searches itself and the round goes on."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_prior_flow(tmp_path), caps={}, **kw)
    iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "intake")
    st = runtime.report(iid, "ok", INTAKE, **kw)
    iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "prior-context")
    st = runtime.report(iid, "fail", {"reason": "MCP search refused"}, **kw)
    task = next(t for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "prior-context-fallback")
    assert "MCP search refused" in task["prompt"]
    found = {"query": "q", "summary": "검색 실패로 대체 검색: 없음", "related": [], "duplicate": None}
    st = runtime.report(task["instance"], "ok", found, **kw)
    assert [t["label"] for t in st["tasks"]] == ["intake-issue"]
    assert "검색 실패로 대체 검색: 없음" in st["tasks"][0]["prompt"]
    assert runtime.RunStore(str(tmp_path), "m").load_state()["data"]["prior"] == found


def test_an_ok_prior_context_feeds_intake_issue(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_prior_flow(tmp_path), caps={}, **kw)
    iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "intake")
    st = runtime.report(iid, "ok", INTAKE, **kw)
    iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "prior-context")
    found = {"query": "q", "summary": "선행 맥락 없음(쿼리: q)", "related": [], "duplicate": "claunch-x"}
    st = runtime.report(iid, "ok", found, **kw)
    assert [t["label"] for t in st["tasks"]] == ["intake-issue"]
    assert "선행 맥락 없음(쿼리: q)" in st["tasks"][0]["prompt"]
    assert "claunch-x" in st["tasks"][0]["prompt"]


def _squeezed(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_the_prior_flow_carries_the_definition_fragments(tmp_path):
    """claunch-px9n7: ``_prior_flow`` copies selected nodes out of the real
    definition to compile a mini flow, and it copied ``include``, ``nodes``,
    ``data`` and ``body`` only. When intake-issue's prompt began reading the
    ``issue-claim`` fragment, that mini flow stopped compiling
    (``unknown fragment 'issue-claim'``) and two tests went red on master.
    The fixture now carries the definition's fragments — the same shape
    ``test_cflow2_bookkeeping_procedures`` already uses — and this pins it,
    so a fragment added later is not a silent break here."""
    chart = _prior_flow(tmp_path)
    prompt = next(n.props["prompt"] for n in chart.nodes.values()
                  if n.label == "intake-issue")
    assert "${frag:" not in prompt
    assert "--assignee $CLAUNCH_SESSION" in _squeezed(prompt)


def test_the_claim_rule_lives_once_and_the_four_claim_sites_read_it():
    """claunch-7m40p: a worker run claimed an issue that had no assignee and
    transitioned it to in_progress, so the board's assignee stayed empty and
    the landing router (``bd list --assignee <session> --status in_review``)
    said the session holds nothing in review; the round ended NOT queued twice
    in one day (claunch-fnu6g.3 04:26Z, claunch-lf9ks 09:17Z). The rule was
    already written into issue-auto, issue-adopt and issue-create, and
    intake-issue was the one site that lost it. It now lives in the
    ``issue-claim`` fragment, all four sites read it, and the invariants stay
    what the three already meant (s7435's condition 2): a live holder's
    assignee is never overwritten, the join leaves a JOINED comment, and the
    round-start transition follows the take."""
    v2 = _safe_yaml(V2)
    fragment = _squeezed(v2["fragments"]["issue-claim"])
    assert "비었거나 이미 이 세션 것이거나 그 세션이 종료됐으면" in fragment
    assert "--assignee $CLAUNCH_SESSION" in fragment
    assert "JOINED: $CLAUNCH_SESSION" in fragment

    # one copy in the source: the four sites read the fragment, not a retype
    source = _squeezed(V2.read_text(encoding="utf-8"))
    assert source.count("비었거나 이미 이 세션 것이거나 그 세션이 종료됐으면") == 1

    chart = _chart()
    wanted = ("intake-issue", "issue-auto", "issue-adopt", "issue-create")
    prompts: dict = {}
    for node in chart.nodes.values():
        text = (node.props or {}).get("prompt")
        if node.label in wanted and text:
            prompts.setdefault(node.label, _squeezed(text))
    assert set(prompts) == set(wanted)
    for label in wanted:
        assert "${frag:issue-claim}" in v2["nodes"][label]["prompt"], label
        prompt = prompts[label]
        assert "--assignee $CLAUNCH_SESSION" in prompt, label
        assert "그 assignee를 덮지 않고 join한다" in prompt, label
        assert "JOINED: $CLAUNCH_SESSION" in prompt, label

    # claunch-iz604: the take names the holder it just read. bd refuses an
    # assignee write over another actor's in_progress claim (exit 1, "held
    # by") whether or not the holder took a lease, and it cannot see whether
    # that session is alive — so the branch this rule exists for ("the holder
    # ended") is the branch the bare command refuses. --if-assignee is bd's
    # own holder-aware transfer: it passes (exit 0) and writes nothing on a
    # stale read (exit 13), which the rule turns into a re-read and a new
    # take/join verdict. --force stays out; it also overrides a live claim.
    command = ('--if-assignee "<방금 읽은 assignee — 비었으면 \'\'>"'
               " --assignee $CLAUNCH_SESSION")
    assert command in fragment
    assert "(exit 1, `held by`)" in fragment
    assert "exit 13" in fragment
    assert "다시 읽어 take/join을 재판정한다" in fragment
    assert "이 보증은 보유자의 생존을 확인하지 않는다" in fragment
    assert "보증을 생존 검사로 쓰지 않는다" in fragment
    # claunch-92p15: the verdict reads two inputs — the assignee from
    # `beads show` and that assignee session's survival (`claunch sessions`).
    # The old "only the show result" wording is asserted absent so restoring
    # it fails here instead of only escaping the new-wording assertion.
    assert "`claunch sessions`" in fragment
    assert "두 입력으로 한다" in fragment
    assert "오직 위에서 읽은 show 결과로" not in fragment
    assert "--force는 쓰지 않는다" in fragment
    for label in wanted:
        assert command in prompts[label], label

    # intake-issue: the take precedes the round-start transition, and the
    # prompt says why the assignee has to be on the board at all
    prompt = prompts["intake-issue"]
    join_at = prompt.index("그 assignee를 덮지 않고 join한다")
    assert join_at < prompt.index("--status in_progress --external-ref <run id>/<id>", join_at)
    assert "in_review_probe" in prompt
    assert "assignee" in v2["nodes"]["intake-issue"]["done_when"]

    # the adopted issue is read once: the fragment's show is the only one
    assert prompts["issue-adopt"].count("claunch beads show <id> --json") == 1
    # the create site's done_when holds on the join branch, which transits nothing
    create_done = v2["nodes"]["issue-create"]["done_when"]
    assert "take면 in_progress 전이" in create_done
    assert "join이면 JOINED 코멘트" in create_done


def test_the_round_start_fyi_goes_to_the_parent_not_the_leader():
    """claunch-az237.26 (th-778d94 m-640c244d): the round-start fyi and the
    canonical-rule conflict check went to the leader, and improv-leader-v2 has
    no step that handles them, so every round spent one of the leader's turns
    on a message nobody acted on. Both now go to the session's parent only, and
    a session with no parent sends nothing and records that -- there is no
    fallback to the leader. The deferred form of the same fyi (issue-adopt,
    issue-create) is the same message and follows it."""
    v2 = _safe_yaml(V2)
    node = v2["nodes"]["intake-issue"]
    assert "${session.parent}" in node["prompt"]
    assert "리더에게 fyi" not in node["prompt"]
    assert "리더로 대신 보내지 않는다" in node["prompt"]
    assert "부모 fyi" in node["done_when"]
    assert "parent_fyi" in node["returns"]["ok"]
    for node_id in ("issue-adopt", "issue-create"):
        text = v2["nodes"][node_id]["prompt"]
        assert "${session.parent}" in text, f"{node_id} still guesses the receiver"
        assert "리더로 대신 보내지 않는다" in text
        assert "부모가 없으면 리더" not in text


def test_the_end_question_can_be_posed(tmp_path, monkeypatch):
    """claunch-gpccp: with choices {approve, hold} no brief passed -- the
    question validator refuses an option named approve and the ask refuses
    any other name -- so every finished v2 run failed at end-decision. With
    end/hold the brief is accepted and the question reaches the person.
    claunch-kgfr5 adds new-task: a person's answer that hands the session a
    new task leads to end-new-task, not to work done outside the run."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _safe_yaml(V2)
    decision = _find_id(doc["procedures"], "end-watch")
    flow = {"cflow": 2, "name": "end-flow", "include": ["ask-common", "self-improve-common"],
            "nodes": _end_stubs(), "procedures": _end_procedures(), "body": [decision]}
    from claude_launcher.cflow2 import frontend
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    brief = dict(BRIEF, recommendation="end", options=[
        dict(BRIEF["options"][0], name="end"), dict(BRIEF["options"][1], name="hold"),
        dict(BRIEF["options"][1], name="new-task"),
        dict(BRIEF["options"][1], name="self-improve"),
        dict(BRIEF["options"][1], name="auto-release")])
    # claunch-q4cqy.6: end at the first gate runs the cleanup and finishes the
    # run -- the notice already went out ahead of the gate, and
    # release-decision is not asked.
    for scope, answer, then in (("m", "end", "auto-release"), ("n", "new-task", "end-new-task")):
        kw = {"cwd": str(tmp_path), "scope": scope, "now": 1.0}
        st = runtime.start(chart, caps={}, **kw)
        iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "ask-frame")
        st = runtime.report(iid, "ok", {"brief": brief}, **kw)
        assert st["status"] == "waiting_approval" and [a["node"] for a in st["asks"]]
        runtime.approve(None, decision=answer, reason="done", **kw)
        assert [t["label"] for t in runtime.status(**kw)["tasks"]] == [then]


def test_end_new_task_starts_the_next_run_and_keeps_the_session():
    """claunch-kgfr5: the new-task branch records the task as an issue the
    next run's intake takes and starts that run in the same turn. It no
    longer raises keep-alive around the run's end (claunch-5aysr): lowering
    it again was the step that let a pending kill-on-end land on the new
    run; the daemon re-reads the slot beside the kill instead."""
    doc = _safe_yaml(V2)
    node = doc["nodes"]["end-new-task"]
    assert node["returns"] == {"ok": {"issue": "str", "relation": "str"}}


#: The one line a new-task answer carries to name the next run's relation
#: (claunch-az237.7). The coordinator's assign prompt writes it, the worker's
#: question texts ask for it and end-new-task reads it -- the same spelling in
#: all of them, or one side writes what the other does not read.
RELATION_LINE = "`relation: independent`"


def test_end_new_task_prompt_renders_this_runs_relation(tmp_path, monkeypatch):
    """The fallback is this run's own start input, rendered into the prompt
    the agent reads -- so an independent run hands ``independent`` on even
    when the answer names no relation."""
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _safe_yaml(V2)
    flow = {"cflow": 2, "name": "end-new-task-flow",
            "inputs": {"relation": doc["inputs"]["relation"]},
            "data": {"claim": {"issue": "claunch-x"}},
            "nodes": {"end-new-task": doc["nodes"]["end-new-task"]},
            "body": ["end-new-task"]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    for relation in ("independent", "stacked"):
        kw = {"cwd": str(tmp_path), "scope": relation, "now": 1.0}
        st = runtime.start(chart, caps={}, inputs={"relation": relation}, **kw)
        (task,) = st["tasks"]
        assert f"(지금 {relation})" in _words(task["prompt"])
        st = runtime.report(task["instance"], "ok",
                            {"issue": "claunch-y", "relation": relation}, **kw)
        assert st["status"] == "done"
    # claunch-7l7z7: the input can still be empty; the prompt says to read it
    # as independent (returns declares relation: str, so null is not an answer)
    kw = {"cwd": str(tmp_path), "scope": "empty", "now": 1.0}
    st = runtime.start(chart, caps={}, inputs={}, **kw)
    (task,) = st["tasks"]
    assert "${data.inputs.relation}" in _words(task["prompt"])
    assert "`independent`로 읽어" in _words(task["prompt"])
    st = runtime.report(task["instance"], "ok",
                        {"issue": "claunch-y", "relation": "independent"}, **kw)
    assert st["status"] == "done"


def test_reviewer_is_released_at_auto_release_and_recycled_on_new_task():
    """claunch-phkt1: auto-release may kill the child reviewer still alive;
    end-new-task may resume it, and the next run's reviewer-ensure reads the
    REVIEWER RECYCLE marker the daemon writes (daemon/reviewer_recycle.py,
    claunch-4hpjw)."""
    doc = _safe_yaml(V2)
    nodes = doc["nodes"]
    assert "session.kill" in nodes["auto-release"]["effects"]
    assert "session.spawn" in nodes["end-new-task"]["effects"]
    assert "REVIEWER RECYCLE:" in _words(_reviewer_ensure_text())


def test_the_review_report_thread_is_opened_and_the_reviewer_invited():
    """claunch-ui7wj (사용자 지시) + claunch-u3hmg: 리뷰어의 보고 채널을 요청
    세션의 쓰레드로 옮긴다. 워크플로가 그 쓰레드를 열고(thread_open),
    **답한 리뷰어**를 손님으로 초대하며(thread_invite), peer-review ask가
    그 쓰레드를 보고 자리로 지목한다.

    두 노드가 맡은 자리가 갈린다(claunch-u3hmg): review-report-thread는
    쓰레드를 열기만 하고, review-invite가 peer-review의 답(`by`)을 읽어
    손님을 세운다. 초대를 앞 노드에 두면 손님과 실제 응답자가 갈린다 —
    실측(s7358): 16:34:40에 s6557을 초대했는데 ask는 s6551-rev에게 갔고
    16:34:58에 두 번째 손님이 붙어 쓰레드에 리뷰어가 둘이 됐다.
    """
    doc = _safe_yaml(V2)
    nodes = doc["nodes"]
    open_ = _words(nodes["review-report-thread"]["prompt"])
    invite = _words(nodes["review-invite"]["prompt"])
    # a thread the run already opened is reused, not reopened
    assert "data.review_thread.thread_id" in open_
    # the invite target is the session that ANSWERED peer-review -- read off
    # the answer's `by`, never a guess made before the question opens
    assert "${result['peer-review'].value.by}" in invite
    assert "${result['reviewer-ensure'].value.reviewer}" not in invite
    # the thread to invite into is the run's value, not a placeholder
    # (CHANGES REQUESTED @ 0e43442eb, reviewer s7349)
    assert "${data.review_thread.thread_id}" in invite
    ask = _words(nodes["peer-review"]["ask"]["prompt"])
    assert "data.review_thread.thread_id" in ask
    # the engine invites at routing; review-invite only confirms afterwards
    assert nodes["peer-review"]["ask"]["invite"] == "${data.review_thread.thread_id}"
    # the workflow carries the value between the nodes
    assert doc["data"]["review_thread"] == {"thread_id": None, "reviewer": None,
                                            "invited": False, "why": None}
    assert nodes["review-report-thread"]["returns"]["ok"] == {
        "thread_id": "str?", "why": "str?"}
    assert nodes["review-invite"]["returns"]["ok"] == {
        "reviewer": "str?", "invited": "bool?", "why": "str?"}
    assert nodes["review-report-thread"]["effects"] == ["thread.write"]
    assert nodes["review-invite"]["effects"] == ["thread.write"]


def test_reviewer_ensure_returns_a_session_name_not_a_handle():
    """claunch-u3hmg 축①: reviewer-ensure가 내는 `reviewer` 값은 세션 이름이다.
    핸들은 메시 안에서만 유일하고 thread_invite는 세션 이름만 받으므로,
    핸들을 그대로 넘기면 초대가 404가 된다. 필드는 값 하나다.
    """
    doc = _safe_yaml(V2)
    assert doc["nodes"]["reviewer-ensure"]["returns"]["ok"] == {
        "code": "int", "reviewer": "str?", "profile": "str?",
        # who the ask reaches first and whether it is an orphan (claunch-7yo1g)
        "relation": "str?", "orphan_of": "str?"}


def test_the_review_thread_stands_between_reviewer_ensure_and_peer_review():
    """순서가 계약이다: 초대 대상은 reviewer-ensure의 반환값이고, 그 값을
    싣는 ask는 peer-review의 것이다. 사이에 다른 노드가 끼면 ask가 읽는
    thread_id가 아직 없고, peer-review 뒤에 서면 ask가 이미 나간 뒤다.

    그리고 이 노드는 ``bind: review_thread``로 묶여야 한다 — ask 문안이
    ``${data.review_thread.thread_id}``를 읽는 유일한 경로다.
    """
    chart = _chart()
    submit = next(n for n in chart.nodes.values() if (n.label or "") == "submit")
    seq = chart.node(submit.get("child"))
    order = [chart.node(c).label or chart.node(c).id for c in seq.get("children")]

    def label_of(cid):
        return chart.node(cid).label or chart.node(cid).id

    def first_child_label(cid):
        kids = chart.node(cid).get("children") or []
        return label_of(kids[0]) if kids else None

    # the wrapper seq carries the bind, the task inside it is the node the
    # reviewer-ensure value flows from
    positions = [-1] * 4
    for i, cid in enumerate(seq.get("children")):
        n = chart.node(cid)
        mine = [n.label or n.id, first_child_label(cid)]
        if "reviewer-ensure" in mine:
            positions[0] = i
            assert getattr(n, "bind", None) in (None, "")
        if "review-report-thread" in mine:
            positions[1] = i
            assert getattr(n, "bind", None) == "review_thread", n.props
        if "peer-review-loop" in mine:
            positions[2] = i
        # claunch-u3hmg: the invite reads peer-review's answer, so it can only
        # stand after the ask, never before it
        if (n.label or n.id) == "review-invite":
            positions[3] = i
    assert all(p >= 0 for p in positions), (order, positions)
    assert positions == sorted(positions), (order, positions)


def test_review_invite_does_not_overwrite_the_thread_id():
    """claunch-u3hmg: ``review-invite``가 ``review_thread``에 bind하지 않는다.

    ``bind``는 변수를 통째로 바꾼다. 초대 노드가 ``{reviewer, invited, why}``를
    내는데 그것을 같은 변수에 bind하면 ``thread_id``가 사라지고, **다음 회차**의
    peer-review ask가 그 줄을 값 없이 렌더한다 — 쓰레드는 열려 있는데 리뷰어는
    「쓰레드 없음」으로 읽는다. 그래서 ``review_thread``의 유일한 writer는
    ``review-report-thread``를 감싼 seq 하나다.
    """
    chart = _chart()
    submit = next(n for n in chart.nodes.values() if (n.label or "") == "submit")
    seq = chart.node(submit.get("child"))

    def walk(cid):
        node = chart.node(cid)
        yield node
        for child in node.get("children") or []:
            yield from walk(child)
        child = node.get("child")
        if child:
            yield from walk(child)
        # `on` handlers are separate sub-trees of the node that declares them
        for handler in (node.on or {}).values():
            yield from walk(handler)

    all_nodes = list(walk(seq.id))
    # both invite sites exist: the loop's changes branch and the post-loop one.
    # Missing the `on`-handler half here would make this test green while the
    # rework path lost its invite (claunch-u3hmg).
    invites = [n for n in all_nodes if (n.label or n.id) == "review-invite"]
    assert len(invites) == 2, [n.id for n in invites]
    # exactly one node writes the variable, and it is not either of them
    writers = [n for n in all_nodes if getattr(n, "bind", None) == "review_thread"]
    assert len(writers) == 1, [n.label or n.id for n in writers]
    assert writers[0] not in invites
    inside = [chart.node(c).label or chart.node(c).id
              for c in writers[0].get("children") or []]
    assert inside == ["review-report-thread"], inside

# -- claunch-qmnek: the bind is executed, not just written in the yaml ------


def _review_thread_run(tmp_path, thread_value):
    """``review-report-thread``가 낸 값을 **실제 submit의 항목**으로 흘려
    ``data.review_thread``와 peer-review ask 문안을 함께 낸다.

    두 구조 테스트(위 둘)는 yaml의 글자만 고정한다: ``bind: review_thread``가
    그 자리에 있다는 것까지다. 그것이 실행에서 값을 옮기는지는 따로 재야 한다 —
    엔진이 ``bind``를 무시하거나 항목이 seq 밖(예: par의 갈래)으로 옮겨가면
    글자는 그대로인 채 ask에 ``${data.review_thread.thread_id}``가 날것으로
    실린다(claunch-qmnek, s6535-rev 지적).

    이 회차가 쓰는 항목은 스텁하지 않고 **정본 yaml의 submit 본문에서 그대로
    꺼낸다**. 손으로 옮겨 적으면 정본이 바뀌어도 여기가 따라가지 않는다.
    ``items-pass``는 리뷰 범위가 주 이슈 하나인 회차를 세우는 스텁이다 —
    이 테스트의 판정 대상이 아니다.
    """
    import json

    from claude_launcher.cflow2 import frontend, runtime

    doc = _tracked_yaml(V2)
    submit = _find_id(doc, "submit")
    # The entry is found by the NODE it runs, not by the string "review_thread".
    # A lookup keyed on the bind would die with StopIteration when the bind is
    # deleted, and a crash on the way in is not the assertion biting: the test
    # would go red for the wrong reason. Keyed on the node, a dropped bind
    # still builds the run and the test fails on the value it is about.
    entry = next(el for el in submit["loop"]["do"]
                 if isinstance(el, dict) and "review-report-thread" in
                 json.dumps(el, ensure_ascii=False))
    keep = ("title", "returns")
    flow = {
        "cflow": 2, "name": "review-thread-bind",
        "data": {"claim": {"issue": "claunch-probe", "how": "claimed"},
                 # the definition's own seed value, not a hand-written copy
                 "review_thread": doc["data"]["review_thread"]},
        "nodes": {
            "branch-setup": {k: v for k, v in
                             doc["nodes"]["branch-setup"].items() if k in keep},
            "items-pass": {"prompt": "items-pass"},
            "reviewer-ensure": {k: v for k, v in
                                doc["nodes"]["reviewer-ensure"].items() if k in keep},
            "review-report-thread": doc["nodes"]["review-report-thread"],
            "peer-review": doc["nodes"]["peer-review"],
        },
        "body": ["branch-setup", "items-pass", "reviewer-ensure", entry,
                 "peer-review"],
    }
    for name in ("branch-setup", "items-pass", "reviewer-ensure"):
        flow["nodes"][name]["prompt"] = name
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    kw = {"cwd": str(tmp_path), "scope": "m"}
    st = runtime.start(chart, caps={}, now=1.0, **kw)
    for value, now in (({"branch": "s1-gist", "base": "master",
                         "base_hash": "0" * 40, "shared": False}, 2.0),
                       ([], 3.0),
                       ({"code": 0, "reviewer": "s6535-rev"}, 4.0),
                       (thread_value, 5.0)):
        st = runtime.report(st["tasks"][0]["instance"], "ok", value, now=now, **kw)
    return st, runtime.RunStore(str(tmp_path), "m").load_state()


def _find_id(node, wanted):
    """정본 yaml에서 ``id: <wanted>``인 노드를 찾는다(submit은 land 절차 안)."""
    if isinstance(node, dict):
        if node.get("id") == wanted:
            return node
        for value in node.values():
            found = _find_id(value, wanted)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_id(value, wanted)
            if found:
                return found
    return None


def _report_thread_line(prompt):
    """ask 문안에서 보고 쓰레드 줄의 값만 꺼낸다. 그 줄의 머리는 정본의
    peer-review ask 문안에서 ``${data.review_thread.thread_id}``로 끝나는 줄의
    앞부분이다."""
    ref = "${data.review_thread.thread_id}"
    doc = yaml.safe_load(V2.read_text(encoding="utf-8"))
    [head] = [line.strip()[:-len(ref)] for line in
              doc["nodes"]["peer-review"]["ask"]["prompt"].split("\n")
              if line.strip().endswith(ref)]
    for line in prompt.split("\n"):
        if line.strip().startswith(head):
            return line.strip()[len(head):].strip()
    raise AssertionError(f"peer-review ask에 {head!r} 줄이 없다")


def test_the_submit_bind_really_fills_the_review_thread(tmp_path, monkeypatch):
    """엔진이 submit의 ``bind: review_thread``를 실행해 ``data.review_thread``를
    채우고, 그 값이 peer-review ask 문안에 **해석되어** 실린다.

    이것이 claunch-qmnek이 남긴 축이다: 앞의 두 구조 테스트는 yaml 글자만
    보므로, bind가 실행되지 않아도 green이다. 여기서 보는 것은 셋이다 —
    (1) 상태의 ``data.review_thread``가 노드의 반환값으로 바뀌었다,
    (2) ask 문안의 그 줄이 thread_id다, (3) ask 문안에 ``${...}``가 남지 않았다.
    """
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    st, state = _review_thread_run(
        tmp_path, {"thread_id": "th-bind-1"})
    # (1) the run data carries the node's return value
    assert state["data"]["review_thread"] == {"thread_id": "th-bind-1"}
    # (2) and the question the reviewer reads names that thread
    [ask] = st["asks"]
    assert ask["label"] == "peer-review"
    assert _report_thread_line(ask["prompt"]) == "th-bind-1"
    # (3) nothing was left as a literal reference
    assert "${data.review_thread" not in ask["prompt"]


def test_a_thread_that_could_not_be_opened_leaves_the_ask_unresolved(
        tmp_path, monkeypatch):
    """쓰레드를 열지 못한 회차는 그 사실이 ask 문안에 그대로 보인다 —
    노드는 ``thread_id: null``로 ok를 내고, 문안의 그 줄은 참조가 남는다.

    이 테스트가 함께 고정하는 것: bind는 **값이 null이어도 실행된다.** 그래서
    ask 문안에 남는 것은 ``data.review_thread``가 없어서가 아니라 그 값이
    비었기 때문이다 — 두 경우를 구별하지 못하면 「bind가 안 돌았다」와
    「쓰레드가 없었다」가 같은 화면이 된다.
    """
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    st, state = _review_thread_run(
        tmp_path, {"thread_id": None, "why": "thread_open refused"})
    assert state["data"]["review_thread"] == {"thread_id": None,
                                              "why": "thread_open refused"}
    [ask] = st["asks"]
    assert _report_thread_line(ask["prompt"]) == "${data.review_thread.thread_id}"


#: The nodes the end-watch loop runs, stubbed: every one prints its own name.
#: The self-improve nodes are the library's own (self-improve-common).
#: end-notice is not here: it runs before the gate, in settle (claunch-q4cqy.6).
END_NODES = ("end-hold", "end-new-task", "auto-release")
#: A value each self-improve node accepts.
SI_VALUES = {"self-improve-review": {"where": "c", "general": 1, "cflow": 1},
             "self-improve-discuss": {"items": [], "agreed": 0},
             "self-improve-register": {"issues": ["claunch-x"]}}


def _end_stubs():
    return {name: {"prompt": name} for name in END_NODES}


def _brief(*names):
    return dict(BRIEF, recommendation=names[0],
                options=[dict(BRIEF["options"][0], name=n) for n in names])


def test_self_improve_reviews_aligns_registers_and_asks_again(tmp_path, monkeypatch):
    """claunch-c4e6f: self-improve is a fourth answer to the end question.
    It runs the review, the discussion and the person's alignment gate --
    revise goes back to the discussion, register registers -- and then the
    end question is asked again, where new-task can start a registered
    issue. Nothing ends the run until one of end/hold/new-task is answered."""
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _safe_yaml(V2)
    flow = {"cflow": 2, "name": "self-improve-flow",
            "include": ["ask-common", "self-improve-common"],
            "nodes": _end_stubs(), "procedures": _end_procedures(),
            "body": [_find_id(doc["procedures"], "end-watch")]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    end_q = _brief("end", "hold", "new-task", "self-improve", "auto-release")
    align_q = _brief("register", "revise", "drop")

    def labels(st):
        return [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]]

    def report(st, label, value=None):
        iid = next(t["instance"] for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == label)
        return runtime.report(iid, "ok", SI_VALUES.get(label, value), **kw)

    def answer(st, brief, decision):
        st = report(st, "ask-frame", {"brief": brief})
        assert st["status"] == "waiting_approval"
        runtime.approve(None, decision=decision, reason="r", **kw)
        return runtime.status(**kw)

    st = answer(st, end_q, "self-improve")
    assert labels(st) == ["self-improve-review"]
    st = report(st, "self-improve-review")
    assert labels(st) == ["self-improve-discuss"]
    st = report(st, "self-improve-discuss")
    st = answer(st, align_q, "revise")          # back to the discussion
    assert labels(st) == ["self-improve-discuss"]
    st = report(st, "self-improve-discuss")
    st = answer(st, align_q, "register")
    assert labels(st) == ["self-improve-register"]
    st = report(st, "self-improve-register")
    # the end question again; drop on a second pass registers nothing
    st = answer(st, end_q, "self-improve")
    st = report(st, "self-improve-review")
    st = report(st, "self-improve-discuss")
    st = answer(st, align_q, "drop")
    assert labels(st) == ["ask-frame"]
    st = answer(st, end_q, "new-task")
    assert labels(st) == ["end-new-task"]
    st = report(st, "end-new-task")
    assert st["status"] == "done"


def _end_procedures():
    """The procedures the end-watch subtree calls that the canon defines.

    ``end-timeout`` is not in a library include: it is the value the 300 s
    window leaves when it closes unanswered (claunch-vd7ai), so the synthetic
    flows that compile ``end-watch`` alone carry the canon's own definition."""
    doc = _safe_yaml(V2)["procedures"]
    return {"end-timeout": doc["end-timeout"], "end-route": doc["end-route"]}


def _end_flow(tmp_path):
    """The end-watch loop compiled alone, with the end nodes stubbed."""
    from claude_launcher.cflow2 import frontend
    doc = _safe_yaml(V2)
    flow = {"cflow": 2, "name": "end-flow", "include": ["ask-common", "self-improve-common"],
            "nodes": _end_stubs(), "procedures": _end_procedures(),
            "body": [_find_id(doc["procedures"], "end-watch")]}
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _end_labels(st):
    # a finished run carries no 'tasks' key at all
    return [t["label"].rsplit("/", 1)[-1] for t in st.get("tasks", [])]


def _pose(st, brief, **kw):
    from claude_launcher.cflow2 import runtime
    iid = next(t["instance"] for t in st["tasks"]
               if t["label"].rsplit("/", 1)[-1] == "ask-frame")
    return runtime.report(iid, "ok", {"brief": brief}, **kw)


def test_the_end_question_times_out_into_auto_release_then_the_release_gate(
        tmp_path, monkeypatch):
    """claunch-q4cqy: the end question has a five-minute deadline; past it
    the run cleans up (auto-release) and asks again at release-decision,
    which has no deadline of its own. An explicit auto-release answer takes
    the same road."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, _brief("end", "hold", "new-task", "self-improve", "auto-release"), **kw)
    assert st["status"] == "waiting_approval"
    assert [a["node"] for a in st["asks"]]
    # the clock's pass five minutes after the question opened
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=302.0)
    assert _end_labels(st) == ["auto-release"], _end_labels(st)
    iid = st["tasks"][0]["instance"]
    st = runtime.report(iid, "ok", {}, cwd=kw["cwd"], scope=kw["scope"], now=310.0)
    assert _end_labels(st) == ["ask-frame"]
    st = _pose(st, _brief("end", "hold", "new-task"),
               cwd=kw["cwd"], scope=kw["scope"], now=320.0)
    assert st["status"] == "waiting_approval"
    # release-decision has no deadline: an hour later it is still the question
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=4000.0)
    assert _end_labels(st) == [] and st["status"] == "waiting_approval"
    runtime.approve(None, decision="end", reason="r",
                    cwd=kw["cwd"], scope=kw["scope"], now=4010.0)
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=4011.0)
    # claunch-q4cqy.6: the cleanup already ran and the notice already went out
    # before the gate, so end here runs no node -- the run just finishes.
    assert _end_labels(st) == [] and st["status"] == "done", _end_labels(st)


def test_an_answer_survives_the_window_closing_during_the_cleanup(
        tmp_path, monkeypatch):
    """claunch-vd7ai: the 300 s window wraps the question, not the branch its
    answer chose. s7458-d's run answered ``end`` with the cleanup already
    started; the cleanup took 4m24s, the window closed on it, the branch was
    cancelled and release-decision asked the same question again (journal
    441·442·448). The routing stands outside the window now, so the answer
    finishes the run however long the cleanup takes."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, _brief("end", "hold", "new-task", "self-improve", "auto-release"), **kw)
    assert st["status"] == "waiting_approval"
    # answered with two seconds of the window left
    runtime.approve(None, decision="end", reason="r",
                    cwd=kw["cwd"], scope=kw["scope"], now=298.0)
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=299.0)
    assert _end_labels(st) == ["auto-release"], _end_labels(st)
    # the window closes here; the cleanup is still the running node
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=700.0)
    assert _end_labels(st) == ["auto-release"], _end_labels(st)
    iid = st["tasks"][0]["instance"]
    st = runtime.report(iid, "ok", {}, cwd=kw["cwd"], scope=kw["scope"], now=710.0)
    assert st["status"] == "done"
    assert _end_labels(st) == []
    state = runtime.RunStore(kw["cwd"], kw["scope"]).load_state()
    assert [a for a in state["asks"].values() if a["status"] == "open"] == []


def test_a_late_hold_answer_still_holds_the_session(tmp_path, monkeypatch):
    """claunch-vd7ai: ``hold`` is the answer the old window dropped most
    visibly -- the branch was cancelled, the session was never held, and the
    same question stood again. Answered just inside the window, it now runs
    the cleanup and end-hold whatever the cleanup's duration."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, _brief("end", "hold", "new-task", "self-improve", "auto-release"), **kw)
    runtime.approve(None, decision="hold", reason="r",
                    cwd=kw["cwd"], scope=kw["scope"], now=295.0)
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=900.0)
    assert _end_labels(st) == ["auto-release"], _end_labels(st)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {},
                        cwd=kw["cwd"], scope=kw["scope"], now=910.0)
    assert _end_labels(st) == ["end-hold"], _end_labels(st)


def test_a_second_rounds_timeout_does_not_read_the_first_rounds_answer(
        tmp_path, monkeypatch):
    """claunch-vd7ai: a ``bind`` is not cleared at the loop boundary
    (cflow2/runtime.py), so routing that read the bound answer would take a
    self-improve pass's next silence as that same answer and run self-improve
    again. The window's timeout path binds its own value, so the second
    round's silence routes to the cleanup."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    sc = "m"

    def labels(st):
        return _end_labels(st)

    def report(st, label, value=None, now=1.0):
        iid = next(t["instance"] for t in st["tasks"]
                   if t["label"].rsplit("/", 1)[-1] == label)
        return runtime.report(iid, "ok", SI_VALUES.get(label, value), cwd=kw["cwd"],
                              scope=sc, now=now)

    def answer(st, decision, now):
        runtime.approve(None, decision=decision, reason="r", cwd=kw["cwd"], scope=sc, now=now)
        return runtime.status(cwd=kw["cwd"], scope=sc, now=now)

    end_q = _brief("end", "hold", "new-task", "self-improve", "auto-release")
    align_q = _brief("register", "revise", "drop")
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, end_q, cwd=kw["cwd"], scope=sc, now=1.0)
    st = answer(st, "self-improve", 10.0)
    assert labels(st) == ["self-improve-review"], labels(st)
    st = report(st, "self-improve-review", now=20.0)
    st = report(st, "self-improve-discuss", now=30.0)
    st = _pose(st, align_q, cwd=kw["cwd"], scope=sc, now=40.0)
    st = answer(st, "drop", 50.0)
    # the question is asked again, and this time nobody answers
    assert labels(st) == ["ask-frame"], labels(st)
    st = runtime.status(cwd=kw["cwd"], scope=sc, now=400.0)
    assert labels(st) == ["auto-release"], labels(st)


def test_the_end_window_wraps_the_question_and_the_routing_stands_outside_it():
    """claunch-vd7ai: the canon's shape, in words and in the IR -- the ask is
    the window's only body, the timeout path binds a value of its own, and the
    routing node that reads the answer sits after the window."""
    doc = _safe_yaml(V2)
    ask = _find_id(doc["procedures"], "end-decision")
    assert "cases" not in ask
    assert ask["with"]["choices"] == ["end", "hold", "new-task", "self-improve",
                                      "auto-release"]
    router = _find_id(doc["procedures"], "end-route")
    assert list(router["cases"]) == [*ask["with"]["choices"], "timeout"]
    timeout = doc["procedures"]["end-timeout"]
    assert timeout["body"] == [{"return": "ok", "value": {"decision": "timeout"}}]

    chart = _chart()
    body = chart.nodes["settle/end-watch.do"]
    labels = [chart.nodes[c].label for c in body.props["children"]]
    assert labels == ["end-deadline", "end-route", "release-watch"]
    assert [chart.nodes[c].label for c in chart.nodes["settle/end-deadline.do"].props["children"]] \
        == ["end-decision"]
    assert [chart.nodes[c].label for c in chart.nodes["settle/end-deadline.else"].props["children"]] \
        == ["end-timeout"]


def test_end_at_the_first_gate_cleans_up_then_finishes_the_run(
        tmp_path, monkeypatch):
    """claunch-q4cqy.6: end chosen at end-decision has not passed auto-release
    yet, so it runs the cleanup and then the run finishes -- release-decision
    is not asked again."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, _brief("end", "hold", "new-task", "self-improve", "auto-release"), **kw)
    assert st["status"] == "waiting_approval"
    runtime.approve(None, decision="end", reason="r", **kw)
    st = runtime.status(**kw)
    assert _end_labels(st) == ["auto-release"], _end_labels(st)
    iid = st["tasks"][0]["instance"]
    st = runtime.report(iid, "ok", {}, **kw)
    assert st["status"] == "done"
    assert _end_labels(st) == []
    # no release-decision behind the cleanup: the person already answered end
    state = runtime.RunStore(kw["cwd"], kw["scope"]).load_state()
    assert [a for a in state["asks"].values() if a["status"] == "open"] == []


def test_the_notice_runs_before_the_end_gate():
    """claunch-q4cqy.6: the notice is written on the turn the round just
    ended, while the context cache is still warm -- a session standing at the
    gate has an invalidated cache, so the one-line notice must not cost a
    prefill of that context. In settle the notice therefore sits after the
    retrospective and before end-watch, not inside the loop."""
    chart = _chart()
    settle = chart.nodes["settle.body"]
    children = settle.props["children"]

    def try_task(node_id):
        """The label of the single task a try{seq:[...]} wrapper runs."""
        node = chart.nodes[node_id]
        if node.type != "try":
            return None
        seq = chart.nodes[node.props["child"]]
        return chart.nodes[seq.props["children"][0]].label

    # after the retrospective's try, before the gate loop. The closure gate
    # (claunch-5sryb) stands first, ahead of settle-watch.
    assert chart.nodes[children[0]].label == "closure-gate"
    assert chart.nodes[children[1]].label == "settle-watch"
    # the retrospective's try opens with the agent's two-option pick
    # (claunch-1uvx5.7); the retrospective itself stands under its retrospect option
    assert try_task(children[2]) == "retro-choice"
    assert try_task(children[3]) == "end-notice"
    gate = next(c for c in children if chart.nodes[c].label == "end-watch")
    assert children.index(children[3]) < children.index(gate)
    # the notice is not a member of either gate's routing any more, and each
    # gate's end does its own part: the first gate's answer is routed outside
    # its window (claunch-vd7ai) and cleans up, the second is a bare break
    # (the cleanup already ran before it).
    first_end = chart.nodes["settle/end-route.cases.case.end"]
    assert [chart.nodes[c].label for c in first_end.props["children"]][0] == "auto-release"
    second_end = chart.nodes["settle/release-decision.cases.case.end"]
    assert len(second_end.props["children"]) == 1
    assert chart.nodes[second_end.props["children"][0]].props["op"] == "break"
    for case in (first_end, second_end):
        assert "settle/end-notice" not in str(chart.nodes[case.id].props)


def test_ending_the_session_at_an_end_gate_finishes_the_run(tmp_path, monkeypatch):
    """claunch-q4cqy: a person may answer the round's last question by ending
    the session instead of picking an option. The daemon's exit hook then
    leaves the state ``end`` would have left: the open ask closed, the run
    done -- not a run stranded at waiting_approval with no terminal left."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, _brief("end", "hold", "new-task", "self-improve", "auto-release"), **kw)
    assert st["status"] == "waiting_approval"
    ask = st["asks"][0]["ask"]
    done = runtime.end_on_session_exit(cwd=kw["cwd"], scope=kw["scope"], now=5.0)
    assert done["finished"] is True and done["ask"] == ask, done
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=6.0)
    assert st["status"] == "done"
    state = runtime.RunStore(kw["cwd"], kw["scope"]).load_state()
    assert state["asks"][ask]["status"] == "cancelled"
    # and it is not done twice
    again = runtime.end_on_session_exit(cwd=kw["cwd"], scope=kw["scope"], now=7.0)
    assert again["finished"] is False


def test_hold_keeps_the_run_open_and_asks_again_under_a_new_ask(
        tmp_path, monkeypatch):
    """claunch-llfac: hold no longer ends the run. From end-decision it cleans
    up first (as end does), runs end-hold and poses release-decision; from
    release-decision it runs end-hold and poses the same question again
    under a new ask id. The run stays waiting on a person -- so kill-on-end
    never applies and no keep-alive is needed -- until end or new-task."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, _brief("end", "hold", "new-task", "self-improve", "auto-release"), **kw)
    runtime.approve(None, decision="hold", reason="r", **kw)
    st = runtime.status(**kw)
    assert _end_labels(st) == ["auto-release"], _end_labels(st)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _end_labels(st) == ["end-hold"], _end_labels(st)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _end_labels(st) == ["ask-frame"], _end_labels(st)
    st = _pose(st, _brief("end", "hold", "new-task"), **kw)
    assert st["status"] == "waiting_approval"
    first = st["asks"][0]["ask"]
    # hold again at release-decision: end-hold, then the question anew
    runtime.approve(None, decision="hold", reason="r", **kw)
    st = runtime.status(**kw)
    assert _end_labels(st) == ["end-hold"], _end_labels(st)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _end_labels(st) == ["ask-frame"], _end_labels(st)
    st = _pose(st, _brief("end", "hold", "new-task"), **kw)
    assert st["status"] == "waiting_approval"
    second = st["asks"][0]["ask"]
    assert second != first
    # the reposed question is still an end gate: ending the session answers it
    done = runtime.end_on_session_exit(cwd=kw["cwd"], scope=kw["scope"], now=5.0)
    assert done["finished"] is True and done["ask"] == second, done
    assert runtime.status(**kw)["status"] == "done"


def test_the_parent_answers_hold_and_the_question_comes_back_under_a_new_ask(
        tmp_path, monkeypatch):
    """claunch-oggj8 (user instruction th-451b16): hold is in delegate.allow of
    both end questions, so the driver's parent may answer it. Its hold takes
    the same road as a person's -- auto-release and end-hold from end-decision,
    end-hold from release-decision -- and each time the question is posed
    again under a new ask id, so a person can still answer it."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _end_flow(tmp_path)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(chart, caps={}, driver="w1", driver_parent="boss", **kw)
    st = _pose(st, _brief("end", "hold", "new-task", "self-improve", "auto-release"), **kw)
    # with a parent the ask is the parent's first, so the run is not yet
    # waiting on a person -- the open ask is what both hands answer
    assert [a["node"] for a in st["asks"]]

    def parent_holds():
        before = runtime.status(**kw)["asks"][0]["ask"]
        out = runtime.approve(None, decision="hold", reason="child idle; keep it",
                              caller=runtime.CALLER_PARENT, by="boss", **kw)
        assert out["answered"]["decision"] == "hold"
        answered = [e for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
                    if e["event"] == "ask_answered"][-1]
        assert answered["by"] == "boss" and answered["channel"] == "parent"
        assert not [e for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
                    if e["event"] == "ask_delegated_refused"]
        return before

    first = parent_holds()
    st = runtime.status(**kw)
    assert _end_labels(st) == ["auto-release"], _end_labels(st)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _end_labels(st) == ["end-hold"], _end_labels(st)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _end_labels(st) == ["ask-frame"], _end_labels(st)
    st = _pose(st, _brief("end", "hold", "new-task"), **kw)
    # with a parent the ask is the parent's first, so the run is not yet
    # waiting on a person -- the open ask is what both hands answer
    assert [a["node"] for a in st["asks"]]
    second = parent_holds()
    assert second != first
    st = runtime.status(**kw)
    assert _end_labels(st) == ["end-hold"], _end_labels(st)
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _end_labels(st) == ["ask-frame"], _end_labels(st)
    st = _pose(st, _brief("end", "hold", "new-task"), **kw)
    # with a parent the ask is the parent's first, so the run is not yet
    # waiting on a person -- the open ask is what both hands answer
    assert [a["node"] for a in st["asks"]]
    third = st["asks"][0]["ask"]
    assert third not in (first, second)
    # the run is still open on the person's question: a person ends it
    runtime.approve(None, decision="end", reason="r", **kw)
    assert runtime.status(**kw)["status"] == "done"


def test_end_hold_sends_the_session_to_hold_without_keep_alive():
    """claunch-llfac: the hold answer means the session hold state (held_at,
    daemon/hold.py). keep-alive would keep the session out of the idle hold
    and delivery-hold would leave a woken session unable to be held again, so
    neither is set; `claunch hold` runs after release-decision is posed."""
    doc = _safe_yaml(V2)
    text = doc["nodes"]["end-hold"]["prompt"]
    watch = _find_id(doc["procedures"], "release-watch")
    release = watch["loop"]["do"][0]
    assert release["id"] == "release-decision"
    assert release["cases"]["hold"] == ["end-hold", {"continue": "release-watch"}]
    # `lit` keeps $CLAUNCH_SESSION as text; a bare with: string reads $ as an expression
    nudge = release["with"]["nudge"]["lit"]
    # every hold command the driver is told to run must name the session:
    # `claunch hold` has no CLAUNCH_SESSION fallback (error: no session given)
    import re
    from claude_launcher.cli import build_parser
    from claude_launcher.cli_sessions import _resolve_target
    commands = re.findall(r"`(claunch hold[^`]*)`", text + nudge)
    assert commands, "no hold command in end-hold / release-decision"
    for cmd in commands:
        if cmd == "claunch hold":
            continue  # quoted as the failing form, not as an instruction
        argv = cmd.replace("$CLAUNCH_SESSION", "s1").split()[1:]
        args = build_parser().parse_args(argv)
        assert _resolve_target(args) and args.session == "s1", cmd


def test_ending_the_session_away_from_an_end_gate_leaves_the_run_alone(
        tmp_path, monkeypatch):
    """A question that is not the end gate is somebody's real decision; a
    session dying does not answer it."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    from claude_launcher.cflow2 import frontend, runtime
    flow = {"cflow": 2, "name": "ask-flow", "include": ["ask-common"], "nodes": {},
            "body": [{"id": "cost-gate", "call": "ask-user",
                      "with": {"topic": "t"},
                      "cases": {"spend": [], "skip": []}}]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    kw = {"cwd": str(tmp_path), "scope": "n", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = _pose(st, dict(BRIEF, recommendation="spend", options=[
        dict(BRIEF["options"][0], name="spend"),
        dict(BRIEF["options"][1], name="skip")]), **kw)
    assert st["status"] == "waiting_approval"
    done = runtime.end_on_session_exit(cwd=kw["cwd"], scope=kw["scope"], now=5.0)
    assert done["finished"] is False and "not an end gate" in done["why"], done
    assert runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=6.0)["status"] == \
        "waiting_approval"


def test_self_improve_nodes_keep_registration_behind_the_person():
    """claunch-c4e6f: the review and the discussion create no issue; only
    register (after the person's register answer) does."""
    doc = _safe_yaml(V2)
    lib = _safe_yaml(SELF_IMPROVE)
    assert lib["kind"] == "library" and lib["include"] == ["ask-common"]
    nodes = dict(lib["procedures"]["self-improve"]["nodes"], **doc["nodes"])
    for name in ("self-improve-review", "self-improve-discuss", "self-improve-register"):
        assert name not in doc["nodes"], f"{name} lives in self-improve-common only"
    assert nodes["self-improve-review"]["executor"] == ["inline"]
    assert nodes["self-improve-review"]["returns"] == {
        "ok": {"where": "str", "general": "int", "cflow": "int"}}
    assert "board.write" not in nodes["self-improve-discuss"]["effects"]
    assert nodes["self-improve-register"]["returns"] == {"ok": {"issues": "list"}}
    # the person, not the worker, opens registration
    chart = _chart()
    align = next(n for n in chart.nodes.values() if n.label == "self-improve-align")
    _, w = _asked(chart, align)
    assert "from" not in w


def test_self_improve_is_a_library_procedure_any_v2_definition_can_call(tmp_path, monkeypatch):
    """claunch-c4e6f.1: the flow lives in self-improve-common, so a
    definition other than improv-worker-v2 includes it and calls it. It
    returns ok with the registered ids on register and without on drop,
    and the caller goes on to its own next node."""
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    flow = {"cflow": 2, "name": "other-flow", "include": ["self-improve-common"],
            "nodes": {"after": {"prompt": "after: ${result['improve'].value.issues}"}},
            "body": [{"id": "improve", "call": "self-improve",
                      "with": {"issue": "claunch-y", "workflow": "other-flow"}},
                     "after"]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    align_q = _brief("register", "revise", "drop")
    for scope, decision, issues in (("r", "register", ["claunch-x"]), ("d", "drop", None)):
        kw = {"cwd": str(tmp_path), "scope": scope, "now": 1.0}
        st = runtime.start(chart, caps={}, **kw)
        review = next(t for t in st["tasks"] if t["label"].endswith("self-improve-review"))
        assert "claunch-y" in review["prompt"] and "other-flow" in review["prompt"]
        for label in ("self-improve-review", "self-improve-discuss"):
            iid = next(t["instance"] for t in st["tasks"] if t["label"].endswith(label))
            st = runtime.report(iid, "ok", SI_VALUES[label], **kw)
        iid = next(t["instance"] for t in st["tasks"] if t["label"].endswith("ask-frame"))
        st = runtime.report(iid, "ok", {"brief": align_q}, **kw)
        runtime.approve(None, decision=decision, reason="r", **kw)
        st = runtime.status(**kw)
        if decision == "register":
            iid = next(t["instance"] for t in st["tasks"]
                       if t["label"].endswith("self-improve-register"))
            st = runtime.report(iid, "ok", SI_VALUES["self-improve-register"], **kw)
        assert [t["label"] for t in st["tasks"]] == ["after"]
        assert ("claunch-x" in st["tasks"][0]["prompt"]) == bool(issues)


def test_self_improve_without_an_issue_renders_the_issue_as_empty(tmp_path, monkeypatch):
    """claunch-8dzu2: a round with no claimed issue (no-issue-wait) leaves
    ``$data.claim.issue`` null. The engine turns a null argument into the
    param's default and leaves a reference to a null value unrendered, so
    without a default the review prompt carried the literal
    ``${params.issue}``. The param defaults to the empty string the
    description promises."""
    from claude_launcher.cflow2 import frontend, runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    flow = {"cflow": 2, "name": "other-flow", "include": ["self-improve-common"],
            "data": {"claim": {"issue": None}},
            "body": [{"id": "improve", "call": "self-improve",
                      "with": {"issue": "$data.claim.issue", "workflow": "other-flow"}}]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    st = runtime.start(chart, caps={}, cwd=str(tmp_path), now=1.0)
    review = next(t for t in st["tasks"] if t["label"].endswith("self-improve-review"))
    assert "${params.issue}" not in review["prompt"]
    assert "None" not in review["prompt"]
    # the line that carries the reference renders with nothing after its head
    [head] = {m.strip() for m in re.findall(r"^(.*)\$\{params\.issue\}\s*$",
                                             SELF_IMPROVE.read_text(encoding="utf-8"),
                                             re.MULTILINE)}
    assert head in [line.strip() for line in review["prompt"].split("\n")]


def test_improv_worker_calls_self_improve_with_its_own_issue_and_definition():
    """claunch-c4e6f.1: the worker hands the library its claimed issue, its
    canonical definition and the retrospective's RETRO comment as the basis."""
    doc = _safe_yaml(V2)
    assert "self-improve-common" in doc["include"]
    call = _find_id(doc["procedures"], "self-improve")
    assert call["call"] == "self-improve"
    assert call["with"]["issue"] == "$data.claim.issue"
    assert "improv-worker-v2.yaml" in call["with"]["workflow"]
    assert call["with"]["basis"]


# -- claunch-jbk5w: the landing wait paces the nudge, not the whole choice ----


def _watch_flow():
    """``land``의 착지 대기(``landing-watch-loop``) 그대로, 주변만 stub한 차트.

    착지 대기는 이제 상한이 없고 신호가 갈래를 연다(claunch-az237.20). 작은
    차트라서 절차·다음 스텝은 stub한다: await-landing의 갈래는 이름 붙은 task
    하나로, 거절 catch는 ``stub-declined``로 바꾼다. ``submit``·``request-cycle``
    루프는 신호의 ``continue: submit`` / ``continue: request-cycle``이 가리킬
    자리다.
    """
    import json

    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    body = doc["procedures"]["land"]["body"]
    loop = _find_id(body, "landing-watch-loop")
    attempt = loop["loop"]["do"][0]
    choose = _find_id(attempt["try"], "await-landing")["choose"]
    nodes = {}
    for name, opt in choose["options"].items():
        if name == "wait":
            continue
        nodes[f"stub-{name}"] = {"prompt": name}
        opt["then"] = [f"stub-{name}", {"return": "ok"}]
    nodes["stub-declined"] = {"prompt": "declined"}
    nodes["stub-landed"] = {"prompt": "landed"}
    attempt["catch"]["declined"] = ["stub-declined", {"return": "ok"}]
    outer = [{"id": "submit", "loop": {
        "while": "true", "max": 5,
        "do": [{"id": "request-cycle", "loop": {
            "while": "true", "max": 5,
            "do": [loop, "stub-landed", {"break": "request-cycle"}]}},
            {"break": "submit"}]}}]
    flow = {"cflow": 2, "name": "watch-flow",
            "inputs": {"relation": doc["inputs"]["relation"]},
            "returns": {"ok": {}}, "nodes": nodes, "body": outer + [{"return": "ok"}]}
    return loop, attempt, choose, frontend.compile_text(json.dumps(flow, ensure_ascii=False))


def _watch_timeouts(chart, tmp_path, windows=8):
    """창이 닫힐 때마다 다시 여는지만 본다: 상한에 서지 않고, 재촉하지 않는다."""
    from claude_launcher.cflow2 import runtime

    kw = {"cwd": str(tmp_path), "scope": "m"}
    t0 = 1_000_000.0
    runtime.start(chart, caps={}, now=t0, **kw)
    now = t0
    opens = 0
    for _ in range(windows):
        st = runtime.wait_tick(now, lambda probe, cwd: (1, "not yet"), **kw)
        assert not st.get("loop_limits"), "the landing wait handed over to a person"
        assert st["waits"], "the wait closed"
        opens += 1
        now = st["waits"][0]["due"]
    return opens, runtime.status(now=now, tick=False, **kw)


def test_the_landing_watch_has_no_cap_and_does_not_nudge():
    """claunch-az237.20: queued 이후 대기에는 상한이 없고, 같은 요청을 다시
    재촉하지 않는다. 깨우는 것은 착지 프로브·리더의 메시지(첫 줄 신호)·판정
    불가뿐이고, 사람에게 가는 알림은 데몬의 카드가 낸다."""
    loop, attempt, choose, _chart = _watch_flow()
    assert loop["loop"]["max"] == 10000, "실제로 닿지 않는 상한(관례)"
    assert "every" not in loop["loop"] and "between" not in loop["loop"]
    wait = _find_id(attempt["try"], "landing-watch")["wait"]
    assert wait["poll"] == {"seconds": 60, "strategy": "fibonacci", "max": 300}
    assert wait["seconds"] == {"seconds": 600, "strategy": "fibonacci", "max": 1800}
    assert wait["wake"]["signals"] == ["landed", "rebase", "remeasure", "decline"]
    # 창이 닫히면 다시 열 뿐이고, 재촉 트리거는 없다
    watch = _find_id(attempt["try"], "landing-watch")
    assert watch["on"]["timeout"] == {"continue": "landing-watch-loop"}
    assert not any(isinstance(n, dict) and n.get("triggers") for n in attempt["try"])
    # 요청 nudge는 선택지가 아니라 스텝이다
    assert "nudge" not in choose["options"]
    assert choose["options"]["wait"]["then"] == {"continue": "landing-watch-loop"}


def test_the_landing_watch_reopens_after_every_window(tmp_path):
    """창이 여덟 번 닫혀도 런은 서지 않는다 — 예전에는 세 번째 창에서
    loop_limit(약 2400 s)에 서고 그 뒤의 rebase 통지가 런을 깨우지 못했다."""
    _loop, _attempt, _choose, chart = _watch_flow()
    opens, st = _watch_timeouts(chart, tmp_path)
    assert opens == 8
    assert st["status"] == "running" and st["waits"]


def test_a_rebase_signal_routes_without_an_agent_choice(tmp_path):
    """첫 줄 `landing: rebase <sha>`는 엔진이 신호로 읽어 갈래를 연다 — 에이전트가
    문장을 해석하지 않는다(선택이 열리지 않는다)."""
    from claude_launcher.cflow2 import runtime

    _loop, _attempt, _choose, chart = _watch_flow()
    kw = {"cwd": str(tmp_path), "scope": "m"}
    t0 = 1_000_000.0
    runtime.start(chart, caps={}, now=t0, **kw)
    # 신호는 from이 가리키는 발신자에서만 인정된다(claunch-az237.27) — 착지
    # 요청이 라우팅된 뒤의 실제 상태처럼 소유자를 기록해 두고 s29가 보낸다.
    st = runtime.RunStore(**kw)
    with st.lock():
        state = st.load_state()
        state["landing_request"] = {"owner": "s29", "tip": "abc", "trigger_id": "r/t1"}
        st.commit(state, [])
    runtime.wait_tick(t0, lambda probe, cwd: (1, "not yet"), **kw)
    marked = runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "fyi",
                                 "body": "landing: rebase deadbeef\n본문은 자유 문장"}],
                               t0 + 5, **kw)
    assert marked
    st = runtime.wait_tick(t0 + 6, lambda probe, cwd: (1, "not yet"), **kw)
    assert not st.get("choices"), "the signal opened a choice instead of a branch"
    assert not st.get("asks")
    # rebase는 submit을 다시 열고, 감시는 새 창으로 다시 선다
    assert st["waits"] and st["waits"][0]["polls"] == 1
    woken = [e for e in runtime.journal(**kw) if e["event"] == "wait_woken"]
    assert woken and woken[-1]["signal"] == "rebase"


def test_a_free_text_notice_still_opens_the_choice(tmp_path):
    """옛 형식(자유 문장) 통지는 전환 기간 동안 지금처럼 선택을 연다."""
    from claude_launcher.cflow2 import runtime

    _loop, _attempt, _choose, chart = _watch_flow()
    kw = {"cwd": str(tmp_path), "scope": "m"}
    t0 = 1_000_000.0
    runtime.start(chart, caps={}, now=t0, **kw)
    runtime.wait_tick(t0, lambda probe, cwd: (1, "not yet"), **kw)
    runtime.mesh_wake([{"id": "m1", "from": "s29", "type": "say",
                        "body": "master 위로 rebase한 뒤 다시 요청해라"}], t0 + 5, **kw)
    st = runtime.wait_tick(t0 + 6, lambda probe, cwd: (1, "not yet"), **kw)
    assert [c["label"] for c in st["choices"]] == ["await-landing"]
    st = runtime.select(None, "landed", "merged e3fa3155", now=t0 + 40, **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-landed"]


def _settle_flow():
    """settle-watch as it is in the definition (claunch-qau1c); what follows
    it -- the retrospective and the end question -- is one stub task."""
    import json

    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    watch = _find_id(doc["procedures"], "settle-watch")
    flow = {"cflow": 2, "name": "settle-flow", "returns": {"ok": {}},
            "data": {"settle_probe": doc["data"]["settle_probe"]},
            "nodes": {"stub-end": {"prompt": "end question"}},
            "body": [watch, "stub-end", {"return": "ok"}]}
    return watch, frontend.compile_text(json.dumps(flow, ensure_ascii=False))


def _settle_start(tmp_path, monkeypatch, t0):
    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m"}
    _watch, chart = _settle_flow()
    st = runtime.start(chart, caps={}, now=t0, **kw)
    return st, kw


def _probe(code, out):
    return lambda cmd, cwd: (code, out)


#: What `claunch gate settle-ready` prints (gates/settle_ready.render).
WAITING_OUT = "waiting: x\n- claunch-a: 살아 있는 다른 세션 — assignee s1(살아 있음)가 닫기를 기다린다"
NOBODY_OUT = "nobody: x\n- claunch-b: 사람의 게이트 — assignee 없음, 라벨 user·verify"
ACT_OUT = "act: x\n- claunch-c: 이 세션 — 이 세션에 배정된 open 일감"


def test_the_settle_wait_is_the_daemons_probe():
    """d-budget (2026-12-03): the daemon checks every 60 s and ends the wait at
    30 minutes; the 3-minute x 10 recheck turns, settle-wait and settle-stall
    are gone (claunch-qau1c)."""
    watch, _chart_ = _settle_flow()
    [probe] = [n for n in watch["loop"]["do"] if n.get("id") == "settle-probe"]
    assert probe["wait"]["probe"] == ["claunch", "gate", "settle-ready"]
    assert (probe["wait"]["poll"], probe["wait"]["seconds"], probe["wait"]["undecided_max"]) \
        == (60, 1800, 1)
    assert probe["bind"] == "settle_probe"
    assert watch["loop"]["max"] == 20
    doc = _tracked_yaml(V2)
    assert "settle-wait" not in doc["nodes"]
    labels = _labels(_chart())
    assert not {"settle-poll", "settle-wait", "settle-stall"} & labels
    # the gate is one claunch runs from this checkout
    from claude_launcher import cli_gate

    assert cli_gate.GATES["settle-ready"] == "settle_ready"


def test_a_wait_on_which_nothing_changes_spends_no_turn(tmp_path, monkeypatch):
    """The acceptance criterion: no selected/reported entries pile up per cycle,
    and the 30-minute bound goes to the end question without waking the
    session; the brief's value carries each item and its mover."""
    from claude_launcher.cflow2 import runtime

    t0 = 1_000_000.0
    st, kw = _settle_start(tmp_path, monkeypatch, t0)
    [w] = st["waits"]
    assert w["node"].endswith("settle-probe")
    for k in range(1, 30):
        st = runtime.wait_tick(t0 + k * 60, _probe(1, WAITING_OUT), **kw)
        assert not st["tasks"] and not st["choices"], k
    events = [e["event"] for e in runtime.journal(**kw)]
    assert not {"selected", "reported", "select_held"} & set(events)
    st = runtime.wait_tick(t0 + 1801, _probe(1, WAITING_OUT), **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-end"]
    assert st["data"]["settle_probe"]["exit"] == 1
    assert "claunch-a: 살아 있는 다른 세션" in st["data"]["settle_probe"]["output"]


def test_nobody_or_a_persons_gate_goes_to_the_end_question_at_once(tmp_path, monkeypatch):
    """d-labels: an unassigned user+verify issue is a person's gate -- the end
    question opens without the 30-minute wait, with the probe's lines."""
    from claude_launcher.cflow2 import runtime

    t0 = 1_000_000.0
    st, kw = _settle_start(tmp_path, monkeypatch, t0)
    st = runtime.wait_tick(t0 + 60, _probe(3, NOBODY_OUT), **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-end"]
    assert st["data"]["settle_probe"]["exit"] == 3
    assert "claunch-b: 사람의 게이트" in st["data"]["settle_probe"]["output"]


def test_the_last_issue_closing_inside_the_wait_settles_at_the_next_poll(tmp_path, monkeypatch):
    """claunch-jbk5w's condition holds: settle ends while it is waiting."""
    from claude_launcher.cflow2 import runtime

    t0 = 1_000_000.0
    st, kw = _settle_start(tmp_path, monkeypatch, t0)
    st = runtime.wait_tick(t0 + 60, _probe(1, WAITING_OUT), **kw)
    assert not st["tasks"]
    st = runtime.wait_tick(t0 + 120, _probe(0, "settled: 남은 항목 없음"), **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-end"]
    assert st["data"]["settle_probe"]["output"].startswith("settled:")


@pytest.mark.parametrize("code", [4, 2])
def test_an_action_or_an_unreadable_source_wakes_the_session_once(tmp_path, monkeypatch, code):
    from claude_launcher.cflow2 import runtime

    t0 = 1_000_000.0
    st, kw = _settle_start(tmp_path, monkeypatch, t0)
    st = runtime.wait_tick(t0 + 60, _probe(code, ACT_OUT), **kw)
    [c] = st["choices"]
    assert c["label"] == "settle-check"
    assert [o["name"] for o in c["options"]] == ["settled", "acted", "stall"]
    assert "claunch-c: 이 세션" in c["prompt"]
    # acted: back to the probe's wait, with no turn until it answers again
    st = runtime.select(None, "acted", "unqueued claunch-c, pool ask sent", now=t0 + 70, **kw)
    assert [w["node"].rsplit("/", 1)[-1] for w in st["waits"]] == ["settle-probe"]
    assert not st["tasks"] and not st["choices"]
    # the probe reads the same state again -> 3 (gates/settle_ready.suppress_repeat)
    st = runtime.wait_tick(t0 + 140, _probe(3, NOBODY_OUT), **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-end"]


def test_stall_goes_to_the_end_question(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    t0 = 1_000_000.0
    st, kw = _settle_start(tmp_path, monkeypatch, t0)
    st = runtime.wait_tick(t0 + 60, _probe(4, ACT_OUT), **kw)
    st = runtime.select(None, "stall", "nothing for this session", now=t0 + 70, **kw)
    assert [t["label"] for t in st["tasks"]] == ["stub-end"]


# -- claunch-ygbsd: the session retrospective before the end decision ---------


def test_the_retrospective_reads_the_pack_and_runs_inline():
    doc = _safe_yaml(V2)
    assert doc["nodes"]["retrospective"]["executor"] == ["inline"]
    # Placed after the settlement and before the end decision.
    body = doc["procedures"]["settle"]["body"]
    ids = [b.get("id") if isinstance(b, dict) else b for b in body]
    retro = next(i for i, b in enumerate(body) if _is_retro_tail(b))
    assert ids.index("settle-watch") < retro < ids.index("end-watch")


def _is_retro_tail(b):
    """The settle tail where the agent picks retrospect or skip and the
    retrospective or the quiet record follows (claunch-1uvx5.7)."""
    return isinstance(b, dict) and isinstance(b.get("try"), dict) and any(
        isinstance(x, dict) and x.get("id") == "retro-choice" for x in b["try"].get("seq") or [])


@pytest.mark.parametrize("outcome", ["ok", "fail"])
def test_a_failed_retrospective_still_reaches_the_end_decision(tmp_path, monkeypatch, outcome):
    from claude_launcher.cflow2 import frontend, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _safe_yaml(V2)
    body = doc["procedures"]["settle"]["body"]
    retro = next(b for b in body if _is_retro_tail(b))

    def fix(x):     # a bare ``on:`` loads as True under YAML 1.1
        if isinstance(x, dict):
            return {("on" if k is True else k): fix(v) for k, v in x.items()}
        if isinstance(x, list):
            return [fix(v) for v in x]
        return x
    flow = {"cflow": 2, "name": "retro-flow",
            "nodes": {"retrospective": doc["nodes"]["retrospective"],
                      "end-stub": {"prompt": "end"}},
            "body": [fix(retro), "end-stub"]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    runtime.start(chart, caps={}, **kw)
    # the agent picks retrospect, so the retrospective stands
    st = runtime.select(None, "retrospect", "재작업 한 번", **kw)
    task = next(t for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == "retrospective")
    value = {"where": "claunch-x", "proposals": 2, "problems": 1} if outcome == "ok" else {}
    st = runtime.report(task["instance"], outcome, value, **kw)
    assert [t["label"] for t in st["tasks"]] == ["end-stub"]


# -- the round record (claunch-qs4l9) ----------------------------------------

#: The nodes where a round's exploration happens; each reports its tries and
#: gets the rule that says to leave them on the issue as they happen.
TRIES = ("implement", "architect", "investigate", "review", "targeted-test", "rebase")
#: Where each of them is a node: the implementation and the investigation are
#: sub procedures the worker calls (claunch-5h24e.2).
TRIES_IN = {"implement": "improv-work-v2", "architect": "improv-design-v2",
            "investigate": "improv-investigation-v2"}


def test_the_tries_rule_reaches_the_exploring_nodes_and_their_returns_require_it():
    from claude_launcher.cflow2 import runtime
    chart = _chart()
    assert "record-tries" in chart.rules
    doc = _safe_yaml(V2)
    assert doc["rules"]["record-tries"]["deliver"] == list(TRIES)
    for label in TRIES:
        name = TRIES_IN.get(label, "improv-worker-v2")
        by_label = {n.label: n for n in layers.load(name).nodes.values() if n.type == "task"}
        authored, _, rules = by_label[label].props["prompt"].partition("── 규칙 ──")
        # delivered by the compiler, not typed into each prompt
        assert "TRIED:" in rules, label
        assert "TRIED:" not in authored, label
        src = _safe_yaml(V2.parent / f"{name}.yaml")
        ok = src["nodes"][label]["returns"]["ok"]
        assert ok["tried"] == "list", label
        # required (an empty list is the answer for a round that went straight)
        without = {k: None for k in ok if k != "tried"}
        assert any("tried" in p for p in runtime.validate_result({"ok": ok}, "ok", without)), label
    work_ok = doc["nodes"]["work"]["returns"]["ok"]
    assert runtime.validate_result({"ok": work_ok}, "ok",
                                   {"files": [], "summary": "s", "tried": []}) == []


def test_wrapup_leaves_the_html_report_to_round_report():
    doc = _safe_yaml(V2)
    assert doc["nodes"]["wrapup"]["returns"]["ok"]["gaps"] == "list?"


def test_v2_wrapup_landing_is_the_reports_status_line():
    """claunch-1uvx5.6: the wrapup's ``landing`` sentence is stamped into the
    round report, so the wrapup says so and keeps its report in data."""
    doc = _safe_yaml(V2)
    assert doc["nodes"]["wrapup"]["returns"]["ok"]["artifacts"] == "list?"
    words = _words(doc["nodes"]["wrapup"]["prompt"])
    assert "claunch report stamp" in words
    assert "round-report" not in doc["nodes"]


# -- claunch-5itbf: an unroutable peer review is the agent's recorded choice ---


def _peer_review_loop(tmp_path):
    """The definition's peer-review loop (the review question and its
    unrouted handler) run on its own, followed by a marker task."""
    import json

    from claude_launcher.cflow2 import frontend, runtime

    doc = _tracked_yaml(V2)

    def find(o):
        if isinstance(o, dict):
            if o.get("id") == "peer-review-loop":
                return o
            o = list(o.values())
        if isinstance(o, list):
            for v in o:
                hit = find(v)
                if hit:
                    return hit
        return None

    flow = {"cflow": 2, "name": "peer-review-route",
            "returns": {"rework": {"reason": "str?", "rework": "bool"}},
            "nodes": {"peer-review": doc["nodes"]["peer-review"],
                      # The changes path now runs review-invite before it
                      # returns rework (claunch-u3hmg): the guest is chosen
                      # from the answer, so the invite sits after the ask.
                      # The helper carries a stub for it -- these tests are
                      # about the unroutable choice, not the invite.
                      "review-invite": {"prompt": "invite"},
                      "after": {"prompt": "after"}},
            "body": [find(doc["procedures"]) or find(doc["body"]), "after"]}
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    runtime.start(chart, cwd=str(tmp_path), scope="m", caps={}, now=1.0)
    return {"cwd": str(tmp_path), "scope": "m", "now": 1.0}


def _ambiguous_pool(**_):
    from claude_launcher.cflow import responders

    return responders.Pool(problem="session 'm' is in several meshes (gds6, temp)",
                           ambiguous=("gds6", "temp"))


def _reviewer_pool(**kw):
    from claude_launcher.cflow import responders

    if kw.get("mesh") != "gds6":
        return _ambiguous_pool()
    rev = responders.Responder(session="s-rev", handle="rev", role="reviewer", local=True,
                               reachability="idle")
    return responders.Pool(mesh="gds6", me="m", members={"rev": rev}, reachable={"rev"},
                           descendants={"rev"}, generation={"rev": 1})


def test_peer_review_declares_on_unroutable():
    chart = _chart()
    node = next(n for n in chart.nodes.values() if n.label == "peer-review")
    assert node.get("ask")["on_unroutable"] == "unrouted"
    assert node.get("ask")["otherwise"] == "self"  # self:pass still covers "nobody"
    assert "unrouted" in node.get("returns")
    choice = next(n for n in chart.nodes.values() if n.label == "review-unrouted")
    assert choice.type == "choose" and choice.get("chooser") == "agent"
    assert choice.get("require_reason") is True
    assert sorted(o["name"] for o in choice.get("options")) == [
        "direct-changes", "direct-pass", "retry", "skip"]


def test_unroutable_review_goes_to_the_agent_and_retry_asks_again(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import asks, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = _peer_review_loop(tmp_path)
    sent = []
    deliver = lambda rec, ctx: sent.append(ctx) or None  # noqa: E731
    asks.route(pool_fn=_ambiguous_pool, deliver_fn=deliver, **kw)
    st = runtime.status(tick=False, **kw)
    assert sent == [] and st["tasks"] == []
    (choice,) = st["choices"]
    assert choice["label"] == "review-unrouted" and "several meshes" in choice["prompt"]
    with pytest.raises(runtime.FlowError):
        runtime.select(None, "retry", **kw)  # require_reason
    runtime.set_mesh("gds6", caller=runtime.CALLER_USER, **kw)
    runtime.select(None, "retry", "named gds6 for the run", **kw)
    asks.route(pool_fn=_reviewer_pool, deliver_fn=deliver, **kw)
    (a,) = runtime.status(tick=False, **kw)["asks"]
    assert a["label"] == "peer-review" and a["asked"] == ["rev"]
    assert sent[-1]["mesh"] == "gds6"
    runtime.answer(a["ask"], "pass", "ok", by_session="s-rev", **kw)
    assert [t["label"] for t in runtime.status(tick=False, **kw)["tasks"]] == ["after"]
    picked = [e for e in runtime.journal(cwd=kw["cwd"], scope="m") if e["event"] == "selected"]
    assert picked and picked[-1].get("reason") == "named gds6 for the run"


@pytest.mark.parametrize("option,end", [("skip", "after"), ("direct-pass", "after"),
                                        ("direct-changes", "rework")])
def test_unroutable_review_options(tmp_path, monkeypatch, option, end):
    from claude_launcher.cflow2 import asks, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = _peer_review_loop(tmp_path)
    asks.route(pool_fn=_ambiguous_pool, deliver_fn=lambda *a: None, **kw)
    runtime.select("review-unrouted", option, "checked the board", **kw)
    st = runtime.status(tick=False, **kw)
    # ``direct-changes`` returns rework straight from the choice, so it never
    # reaches the loop's changes handler where review-invite now stands
    # (claunch-u3hmg): the run is done there and asks nothing further. The
    # other two break the loop, so they go on to the node after it.
    if end == "after":
        assert [t["label"] for t in st["tasks"]] == ["after"]
    else:
        assert st["status"] == "done" and st.get("outcome") == "rework"


# -- claunch-g0ttr.1: the request nudge waits for the daemon's routing --------


def test_the_request_nudge_is_sent_after_the_routing_result():
    """The landing push is routed when integration-request is left, so a
    nudge sent inside that step cannot know who holds the queue (s332 nudged
    its parent 41s before the push was skipped). The first landing-nudge
    sends it, from the daemon's ``landing request routed`` block
    (daemon/cflow2_clock.py types that head)."""
    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    req = " ".join(doc["nodes"]["integration-request"]["prompt"].split())
    assert "landing request routed" in req
    nudge = " ".join(doc["nodes"]["landing-nudge"]["prompt"].split())
    assert "landing request routed" in nudge


def test_the_landing_wait_no_longer_hands_over_to_a_person():
    """claunch-az237.20 (사용자 결정): 대기 상한을 없앴다. 예전에는 네 번째
    창(약 2400 s)에서 loop_limit에 서고, 그 뒤에 온 리더의 rebase 통지가
    런을 깨우지 못했다(런 20261127-051825-bebf89 18:06 상한, 20:01 통지)."""
    loop, _attempt, _choose, _chart = _watch_flow()
    assert loop["loop"]["max"] == 10000


# -- claunch-77cu6: the targeted-test self-gate and a skip that reaches the request


def test_the_test_decision_is_a_self_gate_with_measured_skip_conditions():
    """``skip`` is the agent's own call, with a reason, and leads to the
    test-skipped record."""
    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    decision = _find_id(doc, "test-decision")["choose"]
    assert decision["chooser"] == "agent" and decision["require_reason"] is True
    assert set(decision["options"]) == {"run", "skip"}
    assert decision["options"]["skip"]["then"] == "test-skipped"


def test_a_skipped_test_leaves_a_board_marker_the_landing_steps_read():
    """The skip is recorded once on the issue, by test-skipped."""
    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    assert "board.write" in doc["nodes"]["test-skipped"]["effects"]


def test_a_skip_goes_from_the_choice_to_commit_without_a_test_task(tmp_path, monkeypatch):
    """Routing: ``skip`` -> test-skipped -> commit; review and targeted-test
    are never entered."""
    from claude_launcher.cflow2 import runtime

    st, kw = _coding_item(tmp_path, monkeypatch, None)
    [work] = st["tasks"]
    st = runtime.report(work["instance"], "ok", {}, **kw)
    [choice] = st["choices"]
    assert choice["label"] == "test-decision"
    st = runtime.select(choice["instance"], "skip", reason="css only, no test names it", **kw)
    seen = []
    while st["tasks"]:
        [task] = st["tasks"]
        seen.append(task["label"])
        if task["label"] == "work":
            break
        st = runtime.report(task["instance"], "ok", {}, **kw)
    assert seen[:2] == ["test-skipped", "commit"]
    assert "review" not in seen and "targeted-test" not in seen


# -- claunch-az237.8.1: a person skips a running test from the header bar ------
# (the run's own skip doors, test-skip-gate and integration-test-skip-gate
# from claunch-dsr4o / claunch-h1xil, are gone)


def test_no_skip_gate_races_the_tests_loop():
    """Static shape: no door races the tests loop on either measurement path.
    A person's skip, reject and defer are the header bar's window verdict, read
    from the run's exit and receipt -- on the changed_tests path and, since
    claunch-az237.8.4, on the preview_land path too. ``test-continue-gate``
    (a button, claunch-uucld) and its ``user-continued`` outcome are gone."""
    chart = _chart()
    labels = {n.label for n in chart.nodes.values()}
    for gone in ("test-skip-gate", "integration-test-skip-gate",
                 "integration-test-skipped", "test-continue-gate"):
        assert gone not in labels, gone
    guards = [n for n in chart.nodes.values()
              if n.type == "try" and "deferred" in (n.get("catch") or {})]
    assert guards, "the loop's try still catches a header-bar defer"
    for guard in guards:
        catch = set(guard.get("catch"))
        assert "user-continued" not in catch and "user-skipped" not in catch
        assert {"deferred", "cannot-tell", "replan"} <= catch


def _to_review(tmp_path, monkeypatch, measure="preview"):
    from claude_launcher.cflow2 import runtime

    st, kw = _coding_item(tmp_path, monkeypatch, None, measure=measure)
    st = runtime.report(_one(st := _past_work_base(st, kw), "work"), "ok", {}, **kw)
    [choice] = st["choices"]
    st = runtime.select(choice["instance"], "run", reason="code change", **kw)
    st = _launch(st, kw)
    return st, kw


_REVIEWED = {"modules": ["tests/test_mesh.py"], "surfaces": "관련 표면 없음", "tried": []}
#: Review's report is the same on both paths now: the measurement kind is
#: decided at entry (claunch-dkoie), not read off the review.
_REVIEWED_PREVIEW = dict(_REVIEWED)

#: What tests-launch reports back (claunch-fnu6g.8, claunch-asfp8): the run it
#: launched or attached to, at the stamp path its launch's pointer names.
_LAUNCHED = {"done": "/scratch/targeted-launch-20261202T010203.exit", "pid": 4242,
             "launched": True, "attached": False, "branch": "s-branch"}


def _launch(st, kw):
    """Drive tests-launch: the round's targeted run is under way and the join
    par (tests-wait ∥ review) opens (claunch-fnu6g.8)."""
    from claude_launcher.cflow2 import runtime

    [task] = st["tasks"]
    assert task["label"].rsplit("/", 1)[-1] == "tests-launch", \
        [t["label"] for t in st["tasks"]]
    return runtime.report(task["instance"], "ok", dict(_LAUNCHED), **kw)


def _tests_wait_over(st, kw, code=0, at=None):
    """The join's wait branch settles: the probe answers ``code`` (0 = the run
    finished and wrote its done file, 3 = lost). A test has no probe runner of
    its own, so the tick is explicit — the same shape as ``_plan_clear``.
    ``at`` moves the clock forward for a probe that must poll again."""
    from claude_launcher.cflow2 import runtime

    return runtime.wait_tick(kw["now"] if at is None else at,
                             lambda cmd, cwd: (code, ""),
                             cwd=kw["cwd"], scope=kw["scope"])


# -- claunch-fnu6g.8: the join (tests-wait ∥ review) and the launch owner


def test_the_join_waits_for_both_the_test_and_the_review(tmp_path, monkeypatch):
    """settle: all — a finished review does not settle the join while the
    targeted run is still going; only the wait's answer releases the round to
    targeted-test, which reads that run's result (test ∥ review)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_review(tmp_path, monkeypatch)
    assert _active_labels(st) == ["review"]
    st = runtime.report(_one(st, "review"), "ok", _REVIEWED, **kw)
    assert st["tasks"] == [], "the join settled on the review alone"
    assert any("tests-wait" in str(w.get("node") or "") for w in st.get("waits") or [])
    st = _tests_wait_over(st, kw)
    assert _active_labels(st) == ["targeted-test"]


def test_a_lost_run_ends_the_wait_as_cannot_tell_not_as_a_pass(tmp_path, monkeypatch):
    """The probe answers 3 (no done file, the process is gone). Nothing writes
    the done file, so the wait must end by itself: three undecided polls
    (undecided_max) finish it undecidable, and the try sends the round to
    tests-cannot-tell — never to targeted-test with made-up numbers."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_review(tmp_path, monkeypatch)
    st = runtime.report(_one(st, "review"), "ok", _REVIEWED, **kw)
    for poll in range(1, 4):
        st = _tests_wait_over(st, kw, code=3, at=kw["now"] + 30 * poll)
        assert "targeted-test" not in [t["label"] for t in st["tasks"]], poll
    assert [t["label"] for t in st["tasks"]] == ["tests-cannot-tell"]
    assert _continue_gates(st) == []


def test_the_work_procedure_measures_before_implement():
    """claunch-dkoie, completion criterion 5: the work procedure computes the
    round's measurement kind before ``implement`` runs and turns it into the
    launch flag the implementation reads. Without this step the implementation
    launches changed_tests in every round, so a preview round runs its modules
    twice -- once in the worker tree, once through preview_land -- and the
    first run's receipt is never read while it holds the test window."""
    doc = _safe_yaml(WORK)
    body = doc["body"]
    measure = body[0]
    assert measure["id"] == "work-measure"
    call = measure["try"][0]
    assert call["call"] == "tests-measure"
    assert call["bind"] == "work_measure"
    # the same inputs the parent's tests-gate passes: a stacked child without
    # an upstream would otherwise measure against master here and against the
    # stack branch there, and the duplicate comes back (thread m-88ac7552)
    assert call["with"] == {"mode": "$params.mode", "base": "$params.base"}
    assert doc["params"]["mode"]["default"] == ""
    assert doc["params"]["base"]["default"] == "master"
    fallback = measure["catch"]["fail"]
    assert fallback["call"] == "tests-measure-fallback"
    assert fallback["bind"] == "work_measure", \
        "a failed entry calculation must still leave the launch flag a value"
    assert body[1] == {"call": "work-launch", "bind": "work_launch"}
    # the flag is computed before the group that runs implement
    assert "implement" in repr(body[2])

    flag = doc["procedures"]["work-launch"]
    cond = flag["body"][0]["cond"]
    assert cond[0]["if"] == "$data.work_measure.measure == 'preview'"
    assert cond[0]["then"]["value"]["launch"] is False
    assert cond[1]["else"]["value"]["launch"] is True

    impl = doc["nodes"]["implement"]["prompt"]
    assert "${data.work_launch.launch}" in impl
    assert "${data.work_launch.measure}" in impl
    assert "띄우지 않는다" in impl


def test_the_work_measure_call_resolves_the_included_procedure():
    """The call is statically expanded through the include; a definition that
    stops compiling (a missing procedure, a changed signature) must fail here
    rather than in a round."""
    chart = layers.load("improv-work-v2")
    under = [n.id for n in chart.nodes.values()
             if n.id.startswith("work-measure.try.0")]
    assert any(nid.endswith("/upstream") for nid in under), under
    assert any(nid.endswith("/measure") for nid in under), under


def test_the_work_call_receives_the_entry_inputs():
    """The work node passes branch-setup's mode/base into the procedure, so
    work-measure and the parent's tests-gate measure against the same target
    (claunch-dkoie, thread m-88ac7552)."""
    prompt = _safe_yaml(V2)["nodes"]["work"]["prompt"]
    assert "${result['branch-setup'].value.mode}" in prompt
    assert "${result['branch-setup'].value.base}" in prompt


@pytest.mark.parametrize("measure,expected", [("preview", "no"), ("targeted", "yes")])
def test_the_launch_flag_folds_from_the_measured_kind(tmp_path, measure, expected):
    """Both branches of the launch decision, run for real: the canonical
    condition is taken from ``work-launch`` and evaluated in a small chart, so
    a definition whose condition stops meaning "no launch on preview" or "launch
    on targeted" (and let tests-direct attach -- claunch-fnu6g.8) fails here.
    The test above pins which value each branch returns."""
    from claude_launcher.cflow2 import runtime
    from claude_launcher.cflow2.store import RunStore

    cond = _safe_yaml(WORK)["procedures"]["work-launch"]["body"][0]["cond"][0]["if"]
    # A value written by ``do: run`` is a {code, stdout, stderr, value} record;
    # the real ``work_measure`` comes from a procedure's return, so the fixture
    # seeds it the same way (a returned value, not a run record).
    chart = compile_text(textwrap.dedent(f"""
    cflow: 2
    name: t
    procedures:
      seed-measure:
        returns: {{ok: {{measure: str}}}}
        body:
          - {{return: ok, value: {{measure: "{measure}"}}}}
      launch-no:
        returns: {{ok: {{launch: bool}}}}
        body:
          - {{return: ok, value: {{launch: false}}}}
      launch-yes:
        returns: {{ok: {{launch: bool}}}}
        body:
          - {{return: ok, value: {{launch: true}}}}
    body:
      - {{call: seed-measure, bind: work_measure}}
      - cond:
          - if: "{cond}"
            then: {{call: launch-no, bind: launch_flag}}
          - else: {{call: launch-yes, bind: launch_flag}}
    """))
    runtime.start(chart, cwd=str(tmp_path), scope="t", caps={}, driver="drv",
                  now=1.0, force=True)
    state = RunStore(str(tmp_path), "t").load_state()
    assert state["data"]["work_measure"]["measure"] == measure
    assert state["data"]["launch_flag"]["launch"] is (expected == "yes")


def test_the_launch_owner_is_named_in_one_place():
    """Static shape (claunch-fnu6g.8, claunch-asfp8): implement launches in the
    result-wait form and does not wait; tests-launch attaches to the run its
    pointer names and launches only when this round has none. The done name
    carries the launch's stamp and the pointer is written *before* the command,
    so the previous round's done file is never read as this round's result."""
    work = {n.label: n for n in layers.load("improv-work-v2").nodes.values()}
    impl = work["implement"].get("prompt") or ""
    assert "targeted-launch-$stamp.exit" in impl
    assert "targeted-launch.current" in impl
    assert "기다리지 않는다" in impl
    # the pointer is written before the command starts (the parent's condition)
    assert impl.index("targeted-launch.current.tmp") < impl.index("<표적 명령>")

    worker = layers.load("improv-worker-v2")
    launches = [n for n in worker.nodes.values() if n.label == "tests-launch"]
    assert launches, "tests-launch is gone"
    for launch in launches:
        prompt = launch.get("prompt") or ""
        # the pointers are per measurement (claunch-dkoie): the direct path
        # names targeted-launch.current, the preview path preview-launch.current
        assert "targeted-launch.current" in prompt
        assert "preview-launch.current" in prompt
        assert "targeted-done --current" in prompt
        assert "다시 띄우지 않는다" in prompt
        assert prompt.index("<measure>-launch.current.tmp") < prompt.index("<측정 명령>")

    chart = _chart()
    # both measurement procedures start with tests-launch and then join the
    # wait with review (settle: all)
    joins = [n for n in chart.nodes.values()
             if n.type == "concurrent" and n.get("settle") == "all"
             and set(n.get("branches") or {}) == {"tests-wait", "review"}]
    assert len(joins) == 2, joins
    for join in joins:
        # the join is a step of a seq whose first step launched the run
        parent = chart.node(join.parent)
        assert parent.type == "seq", (join.id, parent.type)
        steps = [chart.node(c) for c in parent.props.get("children") or []]
        labels = [n.label for n in steps]
        assert labels[0] == "tests-launch", labels
        assert labels[1] == "tests-join", labels


def test_test_continued_records_the_pointer_named_done_path():
    """claunch-asfp8: the pending record's ``done`` is the stamp path the
    launch's pointer names. The watch keeps polling that path, so a re-launch
    under a fixed name would have swapped the file under the record."""
    doc = _tracked_yaml(V2)
    node = doc["nodes"]["test-continued"]
    prompt = node["prompt"]
    assert "<measure>-launch.current" in prompt
    assert "포인터" in prompt and "지어내지 않는다" in prompt
    [push] = [step for step in node["do"] if "push" in step]
    assert push["push"]["to"] == "pending_tests"
    assert push["push"]["item"]["done"] == "$result['test-continued'].value.done"


def test_a_header_bar_skip_records_the_marker_and_goes_on_to_commit(tmp_path, monkeypatch):
    """The path a person's skip takes (claunch-fnu6g.9, claunch-az237.33): the
    run exits 0 with ``human_verdict`` in its receipt, targeted-test reports
    ``skipped`` with no numbers (not zeroed), the loop ends there -- no
    re-measure -- and the branch after the join sends the round to
    test-skipped-user. That node records the round-level marker and the round
    commits and lands; nothing goes on pending_tests, because the skipped run
    already ended and the queue is for results that arrive later."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_review(tmp_path, monkeypatch)
    st = runtime.report(_one(st, "review"), "ok", _REVIEWED, **kw)
    st = _tests_wait_over(st, kw)
    verdict = {"verdict": "skip", "by": "user (web)", "reason": "slow"}
    done = "/s/targeted-launch.exit"
    st = runtime.report(_one(st, "targeted-test"), "ok",
                        {"modules": _MEASURED["modules"], "receipt": _MEASURED["receipt"],
                         "tried": _MEASURED["tried"], "human_verdict": verdict,
                         "skipped": True, "skip_reason": "slow",
                         "skipped_by": "user (web)", "done": done, "pid": 4242}, **kw)
    # the loop ended on the skip report itself: no second launch, no review,
    # and the round queues nothing for the round boundary to collect
    assert _active_labels(st) == ["test-skipped-user"], st["tasks"]
    assert _continue_gates(st) == []
    value = st["result"]["targeted-test"]["value"]
    assert value["skipped"] is True
    # no numbers at all -- null, never zero (0 would read as a green run)
    assert value.get("failed") is None and value.get("new_failed") is None, value
    assert value.get("passed") is None, value
    st = runtime.report(_one(st, "test-skipped-user"), "ok",
                        {"reason": "slow", "files": ["a.css"], "tip": "abc",
                         "receipt": _MEASURED["receipt"]}, **kw)
    assert _active_labels(st) == ["commit"], st["tasks"]
    view = runtime.collection_view(cwd=kw["cwd"], scope=kw["scope"])
    pending = (view["collections"].get("pending_tests") or {}).get("items")
    assert pending in (None, []), pending


def test_the_skip_report_ends_the_loop_and_names_the_skip_record_route():
    """Static shape (claunch-fnu6g.9, claunch-az237.33): the loop's until ends
    on ``skipped`` before the failure counts, targeted-test declares the skip
    fields (with the numbers optional -- a skip measured nothing), and the
    cond after the loop sends it to test-skipped-user rather than the pending
    queue."""
    from claude_launcher.cflow2 import runtime  # noqa: F401 - the chart compiles

    doc = _tracked_yaml(V2)
    returns = doc["nodes"]["targeted-test"]["returns"]["ok"]
    for field in ("skipped", "skip_reason", "skipped_by", "done", "pid"):
        assert field in returns, field
    for field in ("passed", "failed"):
        assert returns[field].endswith("?"), (field, returns[field])

    chart = _chart()
    loop = next(n for n in chart.nodes.values() if n.type == "loop" and n.label == "tests")
    # a loop's ``until`` is compiled into props["guard"] with mode "until".
    # It reads the value both procedures return through the call's bind
    # (claunch-dkoie): one name, wherever the route went.
    assert loop.get("mode") == "until", loop.props
    until = (loop.get("guard") or "").replace(" ", "")
    assert until.startswith("$data.tests_run.skipped==trueor"), until
    # the cond after the loop inside the same try: a skip goes to the skip
    # record node (test-skipped-user), never to the pending queue
    [after] = [n for n in chart.nodes.values()
               if n.parent == loop.parent and n.type == "cond"
               and any(b.get("guard") and "skipped" in b["guard"]
                       for b in (n.get("branches") or []))]
    [taken] = [b for b in after.props["branches"] if b.get("guard")]
    assert "skipped" in taken["guard"], taken["guard"]
    seq = chart.node(taken["child"])
    children = seq.props.get("children") or []
    assert any(c.endswith("test-skipped-user") for c in children), children
    assert not any("test-continued" in c for c in children), children


def test_the_user_skip_record_carries_the_files_and_the_landing_request_path():
    """Completion criteria 1 and 2 (claunch-az237.33): the new node records the
    marker at the pre-commit HEAD with the changed files and the receipt, says
    the round goes on to a normal landing request, and does not queue the run
    on pending_tests. test-continued keeps only the header-bar defer, and
    pending-measure lost its skip parameter."""
    doc = _tracked_yaml(V2)
    node = doc["nodes"]["test-skipped-user"]
    prompt = " ".join(node["prompt"].split())
    assert "TESTS SKIPPED @ <HEAD>: user — " in prompt
    assert "receipt: <영수증 경로> — files: <바뀐 파일" in prompt
    assert "tests: skipped (TESTS SKIPPED @ <해시>)" in prompt
    assert "pending_tests" in prompt and "올리지 않는다" in prompt
    assert "board.write" in node["effects"]

    continued = " ".join(doc["nodes"]["test-continued"]["prompt"].split())
    # the header-bar skip path and its `skip — ` prefix rule are gone
    assert "skip — " not in continued
    assert "**skip 길만 예외다**" not in continued
    assert "헤더바에서 그 실행을" in continued and "test-skipped-user" in continued
    assert "skip: true" not in continued

    measure = doc["procedures"]["pending-measure"]
    assert "skip" not in (measure.get("params") or {})
    assert len(measure["body"]) == 1 and "return" in measure["body"][0]


def test_a_user_skip_marker_is_valid_evidence_for_landing_and_rebase():
    """Completion criterion 3 (claunch-az237.33): the landing decision's check
    2, the rebase skip clause and integration-validation's skip clause all name
    a person's skip (``user — ``) as valid evidence, so a skipped round is not
    re-measured after landing is requested or a restack runs."""
    doc = _tracked_yaml(V2)
    [landing] = [step for step in doc["procedures"]["land"]["body"]
                 if isinstance(step, dict) and step.get("id") == "landing"]
    landing_prompt = " ".join(landing["choose"]["prompt"].split())
    assert "사람의 헤더바 skip" in landing_prompt
    assert "마커의 사유가 `user — `로 시작하면" in landing_prompt
    assert "셀프 게이트 셋으로 대조하지 않는다" in landing_prompt

    rebase = " ".join(doc["nodes"]["rebase"]["prompt"].split())
    assert "사람이 표적 실행 중 헤더바에서" in rebase
    assert "`user — `" in rebase
    assert "다시 재지 않는다" in rebase

    validation = " ".join(doc["nodes"]["integration-validation"]["prompt"].split())
    assert "사람이 표적 실행 중 헤더바에서" in validation
    assert "`user — `" in validation


def _pending_wait_until(doc):
    """The ``until`` the round loop's ``pending-wait`` carries."""
    rounds = _find_id(doc["body"], "rounds")
    gate = _find_id(rounds, "pending-gate")
    wait = _find_id(gate, "pending-wait")
    assert wait is not None, "pending-gate carries no pending-wait"
    return wait["wait"]["until"]


def test_a_skipped_pending_item_is_settled_and_the_watch_leaves_it_alone():
    """The vocabulary decision (claunch-fnu6g.9, parent condition 1): skipped
    is a real status and settled, so (a) the 60 s watch does not probe it and
    cannot turn it back into finished, and (b) it blocks neither ``done`` nor
    the ``pending-wait`` choice guard -- those count running/lost/finished/green
    only. claunch-az237.35 adds the other side: a settled skip is a *wake*
    reason for the wait (with running == 0), so it is named in ``until`` while
    staying out of the judgement guards."""
    from claude_launcher.cflow2 import collections

    doc = _tracked_yaml(V2)
    decl = doc["collections"]["pending_tests"]
    values = decl["status"]["values"]
    assert "skipped" in values and "finished" in values
    assert "skipped" in decl["status"]["settled"]

    spec = collections.normalize("pending_tests", decl)
    state = {"items": [{"branch": "s1-x", "status": "skipped",
                        "base": "master", "done": "/s/x.exit"}],
             "seq": 1}
    assert collections.unsettled(state, spec) == []

    # the round-end judgements are untouched: a skipped item is in none of them
    doc_text = V2.read_text(encoding="utf-8")
    for expr in ("count('pending_tests', 'running') == 0",
                 "count('pending_tests', 'lost') == 0",
                 "count('pending_tests', 'finished') == 0",
                 "count('pending_tests', 'green') == 0"):
        assert expr in doc_text, expr

    # the wake side (claunch-az237.35): the wait names the settled statuses.
    until = _pending_wait_until(doc)
    assert "count('pending_tests', 'skipped') > 0" in until
    assert "count('pending_tests', 'dropped') > 0" in until
    assert "count('pending_tests', 'running') == 0" in until
    # every declared status that can still produce a pending result is named:
    # a new pre-start status added later fails here until the wait is revisited.
    for status in values:
        if status in decl["status"]["settled"] or status in ("green", "red"):
            continue
        assert "count('pending_tests', '%s')" % status in until, status
    # ... and the judgement guards still do not count the settled statuses
    done = doc["procedures"]["queue-recheck"]["body"]["choose"]["options"]["done"]["when"]
    assert "skipped" not in done and "dropped" not in done
    pending = doc["procedures"]["queue-recheck"]["body"]["choose"]["options"]["pending-wait"]["when"]
    assert "skipped" not in pending and "dropped" not in pending


def _rounds_gate(doc):
    """The rounds loop and its pending-gate, for the wait's neighbours."""
    rounds = _find_id(doc["body"], "rounds")
    gate = _find_id(rounds, "pending-gate")
    assert gate is not None, "the rounds loop carries no pending-gate"
    return rounds, gate


def _pending_wait_collect_cond(doc):
    """The cond on ``pending-wait-collect``: what the wake path collects."""
    rounds, gate = _rounds_gate(doc)
    branch = _find_id(gate["cond"][0]["then"], "pending-wait-collect")
    assert branch is not None, "pending-gate carries no pending-wait-collect"
    return branch["cond"][0]["if"]


def test_a_lone_green_pending_row_wakes_the_wait_and_lands_its_round(tmp_path, monkeypatch):
    """claunch-jsnxt completion criteria 1 and 3: a queue holding one green row
    and no run in flight is a wake, the wake path collects nothing (green is
    already judged), and queue-recheck opens land-round instead of sleeping the
    7200 s clock into pending-hold."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    _set_item(kw, "s1-x", status="green")
    st = _wake(kw)
    # the wait ended without the timeout path: no pending-hold card, no collect
    assert not [t for t in st["tasks"] if "pending-hold" in t["label"]], st["tasks"]
    assert not [t for t in st["tasks"] if t["label"].endswith("pending-collect")]
    choice, names = _recheck_options(st)
    assert "land-round" in names and "done" not in names and "pending-wait" not in names
    st = runtime.select(choice["instance"], "land-round",
                        reason="only a green row is left to land", **kw)
    assert [t["label"] for t in st["tasks"]] == ["test-continued"]
    assert st["data"]["recheck"]["mode"] == "land-only"


def test_a_run_in_flight_beside_the_green_row_keeps_the_wait_asleep(tmp_path, monkeypatch):
    """Completion criterion 2 (claunch-jsnxt): green + running is not a wake --
    a run still out can add a row or end, and waking for the green alone would
    make the wait spin against queue-recheck while the run is pending."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    runtime.collection_op("push", "pending_tests", principal="driver",
                          item={"branch": "s1-y", "base": "master", "done": "/s/y.exit"},
                          cwd=kw["cwd"], scope=kw["scope"], now=2.0)
    _set_item(kw, "s1-x", status="green")
    st = _wake(kw)
    assert _pending_items(kw)["s1-y"]["status"] == "running"
    assert not st["tasks"] and not st["choices"], (st["tasks"], st["choices"])


def test_the_green_wake_does_not_skip_a_finished_row_beside_it(tmp_path, monkeypatch):
    """The green branch of ``until`` excludes lost and finished, so a finished
    row still wakes the wait through its own branch and reaches the boundary
    collect -- the collect is what judges it green, not the wake."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    runtime.collection_op("push", "pending_tests", principal="driver",
                          item={"branch": "s1-y", "base": "master", "done": "/s/y.exit"},
                          cwd=kw["cwd"], scope=kw["scope"], now=2.0)
    runtime.watch_apply(kw["cwd"], kw["scope"], "pending_tests", "s1-y", 0, now=2.0)
    _set_item(kw, "s1-x", status="green")
    st = _wake(kw)
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["pending-collect"]


def test_the_green_wake_branch_is_named_where_the_wait_is_declared():
    """Completion criterion 4 (claunch-jsnxt): the wake's three events are
    named in its ``until`` and in its ``describe``, so a later reader of the
    definition sees green beside the skip/drop wake. ``pending-wait-collect``
    stays the finished/lost gate -- green wakes the wait, it is not collected."""
    doc = _tracked_yaml(V2)
    until = _pending_wait_until(doc)
    assert "count('pending_tests', 'green') > 0" in until
    # the green branch carries all three zero-counters, so a lost or finished
    # row wakes through its own branch (and the agent collect) instead
    for expr in ("count('pending_tests', 'running') == 0",
                 "count('pending_tests', 'lost') == 0",
                 "count('pending_tests', 'finished') == 0"):
        assert expr in until, expr
    rounds, gate = _rounds_gate(doc)
    [wait] = [b for b in gate["cond"][0]["then"]
              if isinstance(b, dict) and b.get("id") == "pending-wait"]
    flat = " ".join(wait["wait"]["describe"].split())
    assert "skip·drop" in flat and "green" in flat and "잃었" in flat
    collect = _pending_wait_collect_cond(doc)
    assert "count('pending_tests', 'green')" not in collect


def test_the_land_only_round_carries_its_covered_branches_to_the_wrapup(tmp_path):
    """claunch-jsnxt: the wake alone does not finish the job. A land-only round
    that lands a green row must leave that row ``landed``, or queue-recheck's
    ``done`` guard (green == 0, ``:12142``) never opens and land-round is picked
    again with nothing left to land. That settlement reads
    ``result['branch-setup'].value.covers`` in the wrapup prompt (``:7000``),
    so every node between the plan and the wrapup has to carry the field.

    claunch-u7zh7 made branch-setup an engine task: the value map computes
    ``covers`` from ``result['branch-plan'].value.covers`` rather than the
    agent copying it from the setup prompt. Held at three levels: the returns
    declare it (the schema is what a report is checked against), the engine
    task's value names the plan's list, and the value the wrapup sentence
    references renders to the list the plan reported. The settlement itself
    is an agent sentence, not a gate -- that limit is on the issue
    (claunch-jsnxt)."""
    from claude_launcher.cflow2 import runtime

    doc = _tracked_yaml(V2)
    for name in ("branch-plan", "branch-setup", "branch-reuse",
                 "branch-in-place", "worktree-create"):
        assert "covers" in doc["nodes"][name]["returns"]["ok"], name
    setup = doc["nodes"]["branch-setup"]
    assert setup["executor"] == ["engine"]
    assert setup["value"]["covers"] == "$result['branch-plan'].value.covers"
    wrapup = " ".join(doc["nodes"]["wrapup"]["prompt"].split())
    assert "${result['branch-setup'].value.covers}" in wrapup

    # the returns accept the field a land-only round reports, and the value the
    # wrapup sentence interpolates is that list as written in the prompt
    covered = ["s1-a", "s1-b"]
    value = {"branch": "s1-b", "base": "master", "base_hash": "0" * 40,
             "worktree": str(tmp_path), "shared": False, "mode": "reuse",
             "covers": covered}
    schema = doc["nodes"]["branch-setup"]["returns"]["ok"]
    assert runtime.validate_result({"ok": schema}, "ok", value) == []
    rendered = runtime.render("${result['branch-setup'].value.covers}",
                              {"result": {"branch-setup": {"value": value}}})
    assert rendered == '["s1-a", "s1-b"]'


def test_the_plan_covers_reaches_the_wrapup_when_the_path_node_reports_none(
    tmp_path, monkeypatch,
):
    """claunch-jsnxt, review CHANGES REQUESTED @ c9324cefa, and claunch-u7zh7:
    holding the schema alone is not the contract. A land-only round takes
    ``branch-reuse`` (it creates no branch), and the earlier test filled
    ``branch-setup``'s value by hand -- so the node-to-node stretch was green
    while empty. Here the path node reports no ``covers``, which is the normal
    land-only path, and the engine task branch-setup still fills it from the
    plan.

    A real mini-run feeds branch-plan's list through branch-reuse (which
    reports no covers), lets the engine branch-setup compute its value, and
    reads the list in the next task's prompt; the same list then survives
    ``fill_optional`` and renders in the wrapup sentence."""
    import json

    from claude_launcher.cflow2 import frontend, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    doc.pop("spec", None)
    covered = ["s1-a", "s1-b"]
    plan_value = {"path": "branch-reuse", "mode": "reuse", "branch": "s1-b",
                  "base": "master", "base_hash": "0" * 40,
                  "worktree": "/w", "shared": False, "covers": covered}
    # what branch-reuse reports when it says only the fields it is told to:
    # every other field is there, covers is not
    path_without = {"branch": "s1-b", "base": "master", "base_hash": "0" * 40,
                    "worktree": "/w", "shared": False, "mode": "reuse"}

    # 1) the engine task takes covers from the plan, whatever the path node
    #    reported: a mini-run of the real nodes with a probe as the reader
    doc["body"] = [
        "branch-plan",
        {"cond": [{"if": "$result['branch-plan'].value.path == 'branch-reuse'",
                   "then": [{"seq": ["branch-reuse"], "bind": "branch_setup_path"}]}]},
        "branch-setup",
        "covers-probe",
    ]
    doc["nodes"]["covers-probe"] = {
        "prompt": "covered=${result['branch-setup'].value.covers}",
        "returns": {"ok": {}},
    }
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    kw = {"cwd": str(tmp_path), "scope": "covers", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    [task] = st["tasks"]
    assert task["label"] == "branch-plan"
    st = runtime.report(task["instance"], "ok", plan_value, **kw)
    [task] = st["tasks"]
    assert task["label"] == "branch-reuse"
    st = runtime.report(task["instance"], "ok", path_without, **kw)
    [task] = st["tasks"]
    assert task["label"] == "covers-probe"
    assert '["s1-a", "s1-b"]' in task["prompt"]
    setup_value = st["result"]["branch-setup"]["value"]
    assert setup_value["branch"] == "s1-b" and setup_value["mode"] == "reuse"

    # 2) three path nodes say they must report the list, prompt and done_when --
    #    the rule "a workflow prose fix reaches done_when" points here
    for name in ("branch-reuse", "branch-in-place", "worktree-create"):
        prompt = " ".join(doc["nodes"][name]["prompt"].split())
        done = " ".join(doc["nodes"][name]["done_when"].split())
        assert "covers" in prompt, name
        assert "covers" in done, name

    # 3) the value the plan alone supplies survives to the wrapup sentence:
    #    fill_optional keeps it, and the wrapup interpolates the list rather
    #    than the raw token
    filled = runtime.fill_optional({"ok": doc["nodes"]["branch-setup"]["returns"]["ok"]},
                                   "ok", setup_value)
    assert filled["covers"] == covered
    wrap_rendered = runtime.render(
        doc["nodes"]["wrapup"]["prompt"],
        {"result": {"branch-setup": {"value": filled}}})
    assert '["s1-a", "s1-b"]' in wrap_rendered
    assert "result['branch-setup'].value.covers" not in wrap_rendered


def test_pending_collect_judges_a_skip_receipt_as_skipped_not_green():
    """claunch-fnu6g.9 completion criterion 3: the collector reads the receipt
    (ran false, human_verdict skip) and moves the item to skipped -- not green,
    not red, no fix issue -- and its return carries the evidence a person needs
    (branch, tip, receipt), because settled rows leave the brief list."""
    doc = _tracked_yaml(V2)
    prompt = doc["nodes"]["pending-collect"]["prompt"]
    flat = " ".join(prompt.split())
    assert "ran" in flat and "human_verdict" in flat and "skip" in flat
    assert "status skipped" in flat
    assert "수정 이슈를 만들지 않는다" in flat
    assert "TESTS SKIPPED @ <tip>" in flat
    assert "전체를 읽는다" in flat  # settled rows are not in the brief view
    assert "skipped" in doc["nodes"]["pending-collect"]["returns"]["ok"]
    assert "skipped" in " ".join(doc["nodes"]["pending-collect"]["done_when"].split())

    # the round's own land leaves `TESTS PENDING` on the board; `TESTS SKIPPED`
    # is written by pending-collect when the receipt says the person skipped
    mark = " ".join(doc["nodes"]["tests-pending-mark"]["prompt"].split())
    assert "TESTS PENDING @ <tip>" in mark and "TESTS SKIPPED" in mark
    # the header-bar skip no longer rides test-continued's `skip — ` prefix
    # (claunch-az237.33: it goes to test-skipped-user instead)
    assert "skip — " not in " ".join(
        doc["nodes"]["test-continued"]["prompt"].split())
    assert "skip — " not in flat

    # the reset_at warning sits beside the declaration (parent condition 1)
    head = V2.read_text(encoding="utf-8").split("  pending_tests:", 1)[0][-3000:]
    assert "reset_at" in head


def test_a_skip_report_does_not_break_the_delegate_rework_guard():
    """s29-od's blocking finding (claunch-fnu6g.9): a skipped report carries no
    numbers, and the delegate rework branch compares `failed > 0`. The shipped
    guard has to be null-safe -- `null > 0` is an expression ERROR, not false,
    so before the fix a delegate round whose person skipped the targeted run
    failed at that step instead of reaching the pending route."""
    from claude_launcher.cflow2 import expr

    chart = _chart()
    [node] = [n for n in chart.nodes.values()
              if n.type == "cond"
              and any("tests_run.failed > 0" in str(b.get("guard") or "")
                      for b in (n.get("branches") or []))]
    [guard] = [b["guard"] for b in node.get("branches") or []
               if "tests_run.failed > 0" in str(b.get("guard") or "")]

    def env(**value):
        # the call's bind put the procedure's return under data.tests_run
        return {"data": {"inputs": {"session_routing": True},
                         "route": {"mode": "delegate"},
                         "tests_run": value}}

    # the skip report: blank numbers, never zero -- this raised ExprError
    assert expr.evaluate(guard, env(skipped=True, failed=None, new_failed=None)) is False
    assert expr.evaluate(guard, env(failed=0, new_failed=0)) is False
    assert expr.evaluate(guard, env(failed=3, new_failed=3)) is True


def test_a_skip_on_delegated_work_still_reaches_the_skip_record(tmp_path, monkeypatch):
    """The same finding driven through the real chart: a delegate round
    (session_routing on, route.mode delegate) whose targeted run the person
    skipped ends the loop and hands the round to test-skipped-user instead of
    failing at the rework guard (claunch-fnu6g.9, claunch-az237.33)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _routing_item(tmp_path, monkeypatch, {"session_routing": True},
                           stub_targeted=False)
    st = _plan_clear(runtime.report(_one(st, "coding-plan"), "ok",
                    {"brief": "b", "difficulty": "easy", "recommend": "delegate"}, **kw), kw)
    st = runtime.report(_one(st, "route-planned"), "ok", DELEGATE, **kw)
    st = runtime.report(_one(st, "delegate-work"), "ok", DONE, **kw)
    st = runtime.select(st["choices"][0]["instance"], "run", reason="fixture", **kw)
    st = _launch(st, kw)
    st = runtime.report(_one(st, "review"), "ok", {}, **kw)
    st = _tests_wait_over(st, kw)
    verdict = {"verdict": "skip", "by": "user (web)", "reason": "slow"}
    st = runtime.report(_one(st, "targeted-test"), "ok",
                        {"modules": _MEASURED["modules"], "receipt": _MEASURED["receipt"],
                         "tried": _MEASURED["tried"], "human_verdict": verdict,
                         "skipped": True, "skip_reason": "slow",
                         "skipped_by": "user (web)",
                         "done": "/s/targeted-launch.exit", "pid": 4242}, **kw)
    assert _active_labels(st) == ["test-skipped-user"], st["tasks"]
    assert _continue_gates(st) == []
    value = st["result"]["targeted-test"]["value"]
    assert value["skipped"] is True and value.get("failed") is None


def test_targeted_test_says_how_a_header_bar_verdict_is_read():
    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    assert "human_verdict" in doc["nodes"]["targeted-test"]["returns"]["ok"]


# -- claunch-uucld: a person's defer closes the round without the result


def _continue_gates(st):
    return [c for c in st["choices"]
            if c["label"].rsplit("/", 1)[-1] == "test-continue-gate"]


# -- claunch-az237.8.3: the header bar's Defer on the changed_tests path


def test_a_header_bar_defer_goes_to_test_continued(tmp_path, monkeypatch):
    """The path a person's defer takes: the root exits 75, targeted-test
    reports ``deferred`` with the runner's done file and pid, the try sends
    it to test-continued, and the run goes on to commit with the runner on
    pending_tests -- no continue gate pressed (there is none on this path)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_review(tmp_path, monkeypatch, measure="targeted")
    assert _continue_gates(st) == [], "the changed_tests path carries no gate"
    st = runtime.report(_one(st, "review"), "ok", _REVIEWED, **kw)
    st = _tests_wait_over(st, kw)
    done = "/s/window-defer/0123456789ab.done"
    st = runtime.report(_one(st, "targeted-test"), "deferred",
                        {"done": done, "pid": 5151, "reason": "(none)",
                         "by": "user (web)"}, **kw)
    assert [t["label"] for t in st["tasks"]] == ["test-continued"]
    assert st["result"]["targeted-test"]["outcome"] == "deferred"
    st = runtime.report(_one(st, "test-continued"), "ok",
                        {"branch": "s1-x", "base": "master", "done": done, "pid": 5151,
                         "reason": "(none)", "issue": "claunch-x", "open": True}, **kw)
    assert [t["label"] for t in st["tasks"]] == ["commit"]
    view = runtime.collection_view(cwd=kw["cwd"], scope=kw["scope"])
    [rec] = view["collections"]["pending_tests"]["items"]
    assert (rec["branch"], rec["status"], rec["done"], rec["pid"], rec["reason"]) == \
        ("s1-x", "running", done, 5151, "(none)")
    # completion criterion 3: the deferred changed_tests row says targeted
    assert (rec["measure"], rec["target_tip"]) == ("targeted", TARGET_TIP)


def test_a_header_bar_defer_of_the_landing_tree_measurement_goes_to_test_continued(
    tmp_path, monkeypatch
):
    """claunch-az237.8.4: the preview_land path is deferred from the header bar
    like the changed_tests one. preview_land exits 75 and its gate's runner
    leaves the ref and removes the worktree; targeted-test reports ``deferred``
    with the runner's done file, and the row on pending_tests says preview."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_review(tmp_path, monkeypatch, measure="preview")
    assert _continue_gates(st) == []
    st = runtime.report(_one(st, "review"), "ok", _REVIEWED_PREVIEW, **kw)
    st = _tests_wait_over(st, kw)
    done = "/s/window-defer/feedfacecafe.done"
    st = runtime.report(_one(st, "targeted-test"), "deferred",
                        {"done": done, "pid": 6161, "reason": "(none)",
                         "by": "user (web)"}, **kw)
    assert [t["label"] for t in st["tasks"]] == ["test-continued"]
    st = runtime.report(_one(st, "test-continued"), "ok",
                        {"branch": "s1-x", "base": "master", "done": done, "pid": 6161,
                         "reason": "(none)", "issue": "claunch-x", "open": True}, **kw)
    assert [t["label"] for t in st["tasks"]] == ["commit"]
    view = runtime.collection_view(cwd=kw["cwd"], scope=kw["scope"])
    [rec] = view["collections"]["pending_tests"]["items"]
    assert (rec["status"], rec["done"], rec["pid"]) == ("running", done, 6161)
    assert (rec["measure"], rec["target_tip"]) == ("preview", TARGET_TIP)


@pytest.mark.parametrize("measure", ["targeted", "preview"])
def test_neither_measurement_path_has_a_continue_gate(tmp_path, monkeypatch, measure):
    """Both paths are deferred from the header bar (claunch-az237.8.3 for
    changed_tests, claunch-az237.8.4 for preview_land); the route is decided at
    entry (claunch-dkoie), so no gate stands on either -- before or after
    review reports."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_review(tmp_path, monkeypatch, measure=measure)
    assert _continue_gates(st) == []
    st = runtime.report(_one(st, "review"), "ok", _REVIEWED, **kw)
    st = _tests_wait_over(st, kw)
    assert _active_labels(st) == ["targeted-test"]
    assert _continue_gates(st) == []


def test_targeted_test_declares_the_deferred_outcome():
    """The schema a header-bar defer reports against (claunch-az237.8.3). The
    prose that tells the agent when to pass ``--defer-aware`` is not pinned
    (claunch-3rngj); the routing it leads to is measured by the runtime tests
    above."""
    doc = _tracked_yaml(V2)
    node = doc["nodes"]["targeted-test"]
    assert set(node["returns"]["deferred"]) == {"done", "pid", "reason", "by"}


def _pending_run(tmp_path, monkeypatch):
    """The rounds loop with a trimmed round: the batch try runs test-continued
    then land, and land is only its tests-pending-route. Real: the rounds
    loop with its pending gates, worker-round's batch catch, queue-recheck,
    pending_tests with its watch.on, and the nodes' do: push / set."""
    import json

    from claude_launcher.cflow2 import frontend, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    doc.pop("spec", None)
    land = doc["procedures"]["land"]
    land["body"] = [_find_id(land["body"], "tests-pending-route")]
    batch = _find_id(doc["procedures"]["worker-round"]["body"], "batch")
    batch["loop"]["do"]["try"] = [
        {"seq": ["test-continued"], "bind": "pending"},
        {"id": "land", "call": "land", "with": {"mode": "full"}},
    ]
    doc["procedures"]["worker-round"]["body"] = [batch]
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    kw = {"cwd": str(tmp_path), "scope": "pending", "now": 1.0}
    return runtime.start(chart, caps={}, **kw), kw


def _collect_task(st):
    [task] = st["tasks"]
    assert task["label"].rsplit("/", 1)[-1] == "pending-collect", task["label"]
    return task["instance"]


def _recheck_options(st):
    # queue-recheck's choose has no id of its own: find it by its options
    found = [c for c in st["choices"]
             if "next-round" in [o["name"] for o in c["options"]]]
    assert len(found) == 1, (st["status"], [(c["label"]) for c in st["choices"]],
                             [t["label"] for t in st["tasks"]])
    [choice] = found
    return choice, [o["name"] for o in choice["options"]]


def _pending_items(kw):
    from claude_launcher.cflow2 import runtime

    view = runtime.collection_view(cwd=kw["cwd"], scope=kw["scope"])
    return {i["branch"]: i for i in view["collections"]["pending_tests"]["items"]}


def test_a_pending_round_closes_without_landing_and_lands_once_green(tmp_path, monkeypatch):
    """a header-bar defer end to end: the round closes tests-pending (no landing
    request), queue-recheck may not go to done while the run is out, the
    watch's exit 0 makes it finished, the boundary collect reads it, and a
    green record opens the land-only round."""
    from claude_launcher.cflow2 import runtime

    st, kw = _pending_run(tmp_path, monkeypatch)
    st = runtime.report(_one(st, "test-continued"), "ok",
                        {"branch": "s1-x", "base": "master", "done": "/s/x.exit", "pid": 7,
                         "open": True}, **kw)
    assert [t["label"] for t in st["tasks"]] == ["tests-pending-mark"]
    st = runtime.report(_one(st, "tests-pending-mark"), "ok",
                        {"open": False, "branch": "s1-x", "tip": "abc123",
                         "url": "https://example.invalid/pr/1"}, **kw)
    rec = _pending_items(kw)["s1-x"]
    assert (rec["status"], rec["tip"], rec["pr_url"]) == \
        ("running", "abc123", "https://example.invalid/pr/1")
    land_left = [e for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
                 if e.get("event") == "left" and "land" in str(e.get("node"))]
    assert land_left, [(e.get("event"), e.get("node"), e.get("outcome"))
                       for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])[-15:]]
    assert land_left[-1]["outcome"] == "tests-pending"
    # the round ended ok and queue-recheck is open: done is closed while the run is out
    choice, names = _recheck_options(st)
    assert "pending-wait" in names and "done" not in names and "land-round" not in names
    st = runtime.select(choice["instance"], "pending-wait", reason="nothing else queued", **kw)
    assert st["status"] == "running" and not st["tasks"]
    # the daemon's watch: exit 0 (done-file written) -> finished; the wait ends
    runtime.watch_apply(kw["cwd"], kw["scope"], "pending_tests", "s1-x", 0, now=2.0)
    st = runtime.status(cwd=kw["cwd"], scope=kw["scope"])
    assert _pending_items(kw)["s1-x"]["status"] == "finished"
    # the collect runs inside pending-collect-run, so its label carries the call site
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["pending-collect"]
    runtime.collection_op("set", "pending_tests", principal="driver", key="s1-x",
                          fields={"status": "green"}, cwd=kw["cwd"], scope=kw["scope"])
    st = runtime.report(_collect_task(st), "ok",
                        {"green": ["s1-x"], "red": [], "rerun": []}, **kw)
    choice, names = _recheck_options(st)
    assert "land-round" in names and "done" not in names
    st = runtime.select(choice["instance"], "land-round", reason="s1-x is green", **kw)
    # the land-only round starts: the batch runs again
    assert [t["label"] for t in st["tasks"]] == ["test-continued"]


#: The reason s7484-a's queue row carried (a person skipped the queued run).
_PERSON_SKIP_REASON = ("skip — 테스트 스킵하고 진행하자 "
                       "(user web; pending_verdict: a person skipped the run)")
#: A machine lost: the run ended without a measurement, nobody decided.
_MACHINE_LOST_REASON = ("lost (targeted-done; pending_verdict: the receipt says "
                        "the run did not measure)")


def _pending_tool(tmp_path):
    """The engine's ``do: run`` executes in the run cwd; give it the classifier
    it calls there (the canonical node's argv names ``tools/pending_lost.py``)."""
    import shutil

    target = tmp_path / "tools"
    target.mkdir(exist_ok=True)
    tools = Path(__file__).resolve().parents[1] / "tools"
    # pending_lost imports pending_verdict: the classifier reads the row's
    # receipt with the same judge the collector uses.
    for name in ("pending_lost.py", "pending_verdict.py"):
        shutil.copy(tools / name, target / name)


def _to_pending_wait(tmp_path, monkeypatch):
    """One deferred run on the queue, then queue-recheck's pending-wait pick."""
    from claude_launcher.cflow2 import runtime

    _pending_tool(tmp_path)
    st, kw = _pending_run(tmp_path, monkeypatch)
    st = runtime.report(_one(st, "test-continued"), "ok",
                        {"branch": "s1-x", "base": "master", "done": "/s/x.exit",
                         "pid": 7, "open": True}, **kw)
    st = runtime.report(_one(st, "tests-pending-mark"), "ok",
                        {"open": False, "branch": "s1-x", "tip": "abc123"}, **kw)
    choice, _ = _recheck_options(st)
    st = runtime.select(choice["instance"], "pending-wait",
                        reason="nothing else queued", **kw)
    assert st["status"] == "running" and not st["tasks"] and not st["choices"]
    return st, kw


def _set_item(kw, branch, **fields):
    from claude_launcher.cflow2 import runtime

    # now=2.0 keeps the fixture's clock before the 7200 s deadline; the change
    # itself may finish a ``wait: until`` in the same call.
    runtime.collection_op("set", "pending_tests", principal="driver", key=branch,
                          fields=fields, cwd=kw["cwd"], scope=kw["scope"], now=2.0)


def _wake(kw):
    from claude_launcher.cflow2 import runtime

    # A tick on the fixture's clock, before the 7200 s deadline: these tests
    # measure the until, not the timeout (the timeout path has its own test).
    return runtime.status(cwd=kw["cwd"], scope=kw["scope"], now=2.0)


def test_a_settled_skip_wakes_the_pending_wait_and_recheck_closes(tmp_path, monkeypatch):
    """s7484-a (claunch-az237.35): the queued run was skipped by a person after
    it was already on the queue. The wait must wake on that settled row and
    queue-recheck must close -- not sleep the 7200 s clock into pending-hold."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    _set_item(kw, "s1-x", status="skipped", reason=_PERSON_SKIP_REASON)
    st = _wake(kw)
    assert _pending_items(kw)["s1-x"]["status"] == "skipped"
    choice, names = _recheck_options(st)
    assert "done" in names and "pending-wait" not in names and "land-round" not in names
    assert not [t for t in st["tasks"] if "pending-hold" in t["label"]]
    st = runtime.select(choice["instance"], "done",
                        reason="only a settled skip is left", **kw)
    # done leaves the rounds loop for settle: the skip is not waited on again.
    entered = [e.get("node") for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
               if e.get("event") == "entered"]
    assert any("settle" in str(n) for n in entered), entered[-10:]
    labels = [t["label"] for t in st["tasks"]]
    assert not [x for x in labels if "pending-wait" in x or "pending-hold" in x], labels


def test_a_skip_does_not_wake_while_another_run_is_in_flight(tmp_path, monkeypatch):
    """A settled skip among rows still in flight is not a wake: the round keeps
    waiting for the run that can still produce a result (parent th-39550b)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    runtime.collection_op("push", "pending_tests", principal="driver",
                          item={"branch": "s1-y", "base": "master", "done": "/s/y.exit"},
                          cwd=kw["cwd"], scope=kw["scope"], now=2.0)
    _set_item(kw, "s1-x", status="skipped", reason=_PERSON_SKIP_REASON)
    st = _wake(kw)
    assert not st["tasks"] and not st["choices"], (st["tasks"], st["choices"])
    assert _pending_items(kw)["s1-y"]["status"] == "running"


def test_a_dropped_row_wakes_the_pending_wait(tmp_path, monkeypatch):
    """drop settles a row the same way a person's skip does (claunch-az237.35)."""
    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    _set_item(kw, "s1-x", status="dropped")
    st = _wake(kw)
    choice, names = _recheck_options(st)
    assert "done" in names and "pending-wait" not in names


def test_a_finished_row_beside_a_skip_is_collected_after_the_wake(tmp_path, monkeypatch):
    """finished 1 + skipped 1, running 0 (parent m-ea2ea281): the wait wakes on
    the finished row, the boundary collects it, and the skip does not change
    what the finished result means -- land-round opens, done stays closed."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    runtime.collection_op("push", "pending_tests", principal="driver",
                          item={"branch": "s1-y", "base": "master", "done": "/s/y.exit"},
                          cwd=kw["cwd"], scope=kw["scope"], now=2.0)
    runtime.watch_apply(kw["cwd"], kw["scope"], "pending_tests", "s1-y", 0, now=2.0)
    _set_item(kw, "s1-x", status="skipped", reason=_PERSON_SKIP_REASON)
    st = _wake(kw)
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["pending-collect"]
    _set_item(kw, "s1-y", status="green")
    st = runtime.report(_collect_task(st), "ok",
                        {"green": ["s1-y"], "red": [], "rerun": []}, **kw)
    choice, names = _recheck_options(st)
    assert "land-round" in names and "done" not in names


def test_a_lost_run_left_after_the_collect_goes_to_a_person(tmp_path, monkeypatch):
    """lost is outside the cap (it counts running only), so a collect that
    reports ok without starting the run again must not pass silently: the
    boundary asks a person (pending-hold) instead of opening the next step.
    The row's reason carries a machine verdict, so the person-skip triage
    leaves it for the collect task (direction b of th-39550b m-2aa89ac3)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    # the watch: exit 3 (no done-file, process gone) -> lost; the wait ends
    runtime.watch_apply(kw["cwd"], kw["scope"], "pending_tests", "s1-x", 3, now=2.0)
    _set_item(kw, "s1-x", reason=_MACHINE_LOST_REASON)
    st = _wake(kw)
    assert _pending_items(kw)["s1-x"]["status"] == "lost"
    # the collect reports ok but leaves the record lost
    st = runtime.report(_collect_task(st), "ok",
                        {"green": [], "red": [], "rerun": []}, **kw)
    entered = [e.get("node") for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
               if e.get("event") == "entered"]
    assert any("pending-hold" in str(n) for n in entered), entered[-10:]
    [ask] = st["tasks"]
    assert ask["label"].endswith("pending-hold-choice/ask-frame"), ask["label"]
    assert not [c for c in st["choices"]
                if "next-round" in [o["name"] for o in c["options"]]]


def test_a_person_skipped_lost_row_is_settled_without_a_card(tmp_path, monkeypatch):
    """The s7484-a state as a lost row (skip verdict + process gone): the
    engine's pending-lost-triage reads the exact ``pending_verdict:`` value and
    moves it to skipped -- no relaunch, no collect task, no pending-hold card
    (direction a of th-39550b m-2aa89ac3)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    _set_item(kw, "s1-x", status="lost", reason=_PERSON_SKIP_REASON)
    st = _wake(kw)
    assert _pending_items(kw)["s1-x"]["status"] == "skipped"
    assert not [t for t in st["tasks"] if "pending-hold" in t["label"]], st["tasks"]
    assert not [t for t in st["tasks"] if t["label"].endswith("pending-collect")]
    choice, names = _recheck_options(st)
    assert "done" in names and "pending-wait" not in names


def _receipt(tmp_path, **data):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_a_skip_receipt_settles_a_lost_row_and_the_card_stays_down(tmp_path, monkeypatch):
    """(a) The row's own receipt is the evidence (claunch-az237.35): a person's
    skip with no done file and no reason token -- the engine triage settles the
    row from the receipt and no card is raised."""
    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    receipt = _receipt(tmp_path, ran=False,
                       human_verdict={"verdict": "skip", "by": "user"})
    _set_item(kw, "s1-x", status="lost", receipt=receipt,
              done=str(tmp_path / "missing.exit"),
              reason="lost (the process is gone)")
    st = _wake(kw)
    assert _pending_items(kw)["s1-x"]["status"] == "skipped"
    assert not [t for t in st["tasks"] if "pending-hold" in t["label"]], st["tasks"]
    assert not [t for t in st["tasks"] if t["label"].endswith("pending-collect")]
    choice, names = _recheck_options(st)
    assert "done" in names and "pending-wait" not in names


def test_a_receipt_that_did_not_measure_keeps_the_row_lost(tmp_path, monkeypatch):
    """(b) ``ran: false`` without a human skip is a machine lost, not a
    decision. The receipt wins over the reason token: the row stays lost and
    the collect hands it to the hold card."""
    from claude_launcher.cflow2 import runtime

    st, kw = _to_pending_wait(tmp_path, monkeypatch)
    receipt = _receipt(tmp_path, ran=False)
    _set_item(kw, "s1-x", status="lost", receipt=receipt,
              reason=_PERSON_SKIP_REASON)
    st = _wake(kw)
    assert _pending_items(kw)["s1-x"]["status"] == "lost"
    st = runtime.report(_collect_task(st), "ok",
                        {"green": [], "red": [], "rerun": []}, **kw)
    entered = [e.get("node") for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
               if e.get("event") == "entered"]
    assert any("pending-hold" in str(n) for n in entered), entered[-10:]
    [ask] = st["tasks"]
    assert ask["label"].endswith("pending-hold-choice/ask-frame"), ask["label"]


def test_the_lost_triage_and_the_single_hold_card_are_wired():
    """claunch-az237.35: the round-boundary collect runs the engine's receipt
    triage (the reason token is only the fallback) before the agent task and
    before the card, and the stall card is gone -- one pending-hold serves the
    timeout and the undecided lost."""
    doc = _tracked_yaml(V2)
    procs = doc["procedures"]
    assert "pending-stall" not in procs and "pending-stall-apply" not in procs
    assert "pending-stall" not in V2.read_text(encoding="utf-8")

    triage = _find_id(procs["pending-collect-run"]["body"], "pending-lost-triage")
    loop = triage["try"][0]["foreach"]
    assert loop["in"] == "items('pending_tests', 'lost')"
    call = loop["do"][0]
    assert call["call"] == "pending-lost-one"
    assert call["with"] == {"branch": "$row.branch", "reason": "$row.reason",
                            "done": "$row.done", "receipt": "$row.receipt",
                            "tip": "$row.tip", "measure": "$row.measure",
                            "target_tip": "$row.target_tip"}

    one = procs["pending-lost-one"]["nodes"]["triage"]
    assert one["executor"] == ["engine"]
    cmd = one["do"][0]["run"]["cmd"]
    assert "'tools/pending_lost.py'" in cmd and "'--reason'" in cmd
    # the receipt is the evidence; the reason is the fallback (CHANGES
    # REQUESTED at 310e1de85 -- no writer guaranteed the token).
    for arg in ("'--receipt'", "'--done'", "'--measure'", "'--target-tip'"):
        assert arg in cmd, arg
    move = one["do"][1]
    assert move["set"]["fields"]["status"].strip("'\"") == "skipped"
    assert "person_skip" in move["when"]

    hold = procs["pending-hold"]
    [card] = hold["body"]
    topic = " ".join(card["with"]["topic"].split())
    assert "skipped·dropped는 settled" in topic
    assert "다시 묻지 않는다" in topic
    assert "그 영수증이 사람 skip인가" in topic
    assert "사유 토큰은 영수증을 못 읽을 때만" in topic
    assert set(card["cases"]) == {"rerun", "drop", "hold"}
    text = V2.read_text(encoding="utf-8")
    assert text.count("timeout: {call: pending-hold}") == 2  # wait + cap
    assert "then: {call: pending-hold}" in text                 # lost left


def test_a_lost_run_is_marked_by_the_watch():
    """watch.on maps the gate's codes: 0 finished, 3 lost; 1 and 2 change nothing."""
    from claude_launcher.cflow2 import frontend

    # the engine's loader: YAML 1.1 safe_load reads the key `on` as True
    doc = _tracked_yaml(V2)
    col = doc["collections"]["pending_tests"]
    assert col["watch"]["on"] == {0: {"set": {"status": "finished"}},
                                  3: {"set": {"status": "lost"}}}
    assert col["watch"]["probe"][:3] == ["claunch", "gate", "targeted-done"]
    assert col["status"]["settled"] == ["landed", "dropped", "skipped"]
    assert col["lifecycle"]["inherit"] is True
    assert "reset_at" not in col["lifecycle"], (
        "reset_at would drop settled rows and lose the skip evidence")
    assert doc["inputs"]["pending_max"]["set_by"] == ["user"]


def test_the_cannot_tell_marker_does_not_claim_the_run_was_lost():
    """Exit 2 is "the probe could not tell", not "the run is gone"
    (claunch-teq8u).

    A live pid gives 1 and a dead pid without a done-file gives 3; 2 is
    reached only when the gate cannot answer -- an empty ``--done`` path (a
    probe that did not get the session's ``$CLAUNCH_SCRATCH``,
    claunch-6i9b3), an unknown pid, or an OS that will not say. The node used
    to open with "표적 실행이 사라졌다(lost)", so a round whose probe merely
    failed to answer recorded the wrong cause for its tests.
    """
    doc = _safe_yaml(V2)
    prompt = doc["nodes"]["tests-cannot-tell"]["prompt"]
    assert "사라졌다(lost)" not in prompt, (
        "the marker must not assert the run is lost: exit 2 does not say that")
    assert "원인을 단정하지 않는다" in prompt
    # the three ways the gate reaches 2, and the one place it writes them down
    assert "no --done path" in prompt
    assert "stderr" in prompt
    assert "3(lost)으로 나온다" in prompt
    assert "원인 미상" in prompt, (
        "an unknown cause is recorded as unknown, never invented")


def test_the_cap_waits_before_a_new_round_when_pending_max_runs_are_out():
    doc = _safe_yaml(V2)
    rounds = _find_id(doc["body"], "rounds")
    ids = [c.get("id") for c in rounds["loop"]["do"] if isinstance(c, dict)]
    assert ids.index("pending-collect-gate") < ids.index("pending-gate") < ids.index("round")
    gate = _find_id(rounds, "pending-gate")
    cap = [b for b in gate["cond"] if "pending_max" in str(b.get("if", ""))]
    assert cap and "count('pending_tests', 'running') >= $data.inputs.pending_max" in cap[0]["if"]


# -- claunch-wuaup: the tests loop ends on new failures, not on preexisting ones


def _to_targeted_test(tmp_path, monkeypatch, measure="targeted"):
    from claude_launcher.cflow2 import runtime

    st, kw = _coding_item(tmp_path, monkeypatch, None, measure=measure)
    [work] = st["tasks"]
    st = runtime.report(work["instance"], "ok", {}, **kw)
    [choice] = st["choices"]
    st = runtime.select(choice["instance"], "run", reason="code change", **kw)
    st = _launch(st, kw)
    [review] = st["tasks"]
    assert review["label"].rsplit("/", 1)[-1] == "review"
    st = runtime.report(review["instance"], "ok",
                        {"modules": ["tests/test_mesh.py"], "surfaces": "관련 표면 없음",
                         "tried": []}, **kw)
    st = _tests_wait_over(st, kw)
    [measure] = st["tasks"]
    assert measure["label"].rsplit("/", 1)[-1] == "targeted-test"
    return measure, kw


_MEASURED = {"modules": ["tests/test_mesh.py"], "passed": 40, "tree": "abc",
             "env": "worktree venv", "receipt": "r.json", "tried": []}


@pytest.mark.parametrize("value, next_label", [
    # every failure also fails at the merge base: the loop ends
    ({"failed": 21, "new_failed": 0,
      "preexisting": ["tests/test_mesh.py::test_old"]}, "commit"),
    # one of them is this change's: the loop's next iteration launches a run
    # again and then returns to review (claunch-fnu6g.8)
    ({"failed": 22, "new_failed": 1,
      "preexisting": ["tests/test_mesh.py::test_old"]}, "tests-launch"),
    # a report without the split keeps the old condition (failed == 0)
    ({"failed": 2}, "tests-launch"),
    ({"failed": 0}, "commit"),
])
def test_the_tests_loop_judges_new_failures_only(tmp_path, monkeypatch, value, next_label):
    from claude_launcher.cflow2 import runtime

    measure, kw = _to_targeted_test(tmp_path, monkeypatch)
    st = runtime.report(measure["instance"], "ok", {**_MEASURED, **value}, **kw)
    assert _active_labels(st) == [next_label]


def test_the_targeted_test_prompt_says_how_preexisting_failures_are_reported():
    from claude_launcher.cflow2 import frontend

    doc = _tracked_yaml(V2)
    returns = doc["nodes"]["targeted-test"]["returns"]["ok"]
    assert returns["new_failed"] == "int?" and returns["preexisting"] == "list?"


# -- claunch-dkoie: the measurement kind is a value, not a prompt -------------


def test_the_entry_calculation_feeds_one_route_cond():
    """Static shape (completion criteria 1·3): the round computes the kind
    once, and one cond reads that value to call the two procedures. Both
    calls bind the same name, so the loop and the conds after it read one
    result shape whichever procedure ran."""
    chart = _chart()
    [measure_try] = [n for n in chart.nodes.values()
                     if n.type == "try" and n.label == "tests-measure-run"]
    [call] = [n for n in chart.nodes.values()
              if n.type == "scope" and str(n.parent).startswith(measure_try.id)
              and n.get("proc") == "tests-measure"]
    assert call.bind == "tests_measure"
    assert "branch-setup" in str(call.get("with_"))

    [route] = [n for n in chart.nodes.values()
               if n.type == "cond" and n.label == "tests-route"]
    [preview, direct] = route.get("branches")
    assert "$data.tests_measure.measure == 'preview'" in preview["guard"]
    assert direct["guard"] is None
    preview_call, direct_call = chart.node(preview["child"]), chart.node(direct["child"])
    assert (preview_call.get("proc"), direct_call.get("proc")) == \
        ("tests-preview", "tests-direct")
    assert preview_call.bind == direct_call.bind == "tests_run"


def test_both_procedures_return_the_same_shape():
    """The loop's ``bind: tests_run`` and every cond after it read one name:
    a field the preview procedure returns and the direct one does not is a
    branch that reads null only on one route."""
    doc = _tracked_yaml(V2)
    preview = doc["procedures"]["tests-preview"]["returns"]["ok"]
    direct = doc["procedures"]["tests-direct"]["returns"]["ok"]
    assert preview == direct
    for field in ("modules", "failed", "new_failed", "receipt", "skipped",
                  "done", "pid"):
        assert field in preview, field


def test_the_entry_calculation_uses_argv_only_and_folds_to_preview():
    """Static shape of ``tests-measure``: no shell (separate argv entries,
    target as its own element), ``parse: json`` for the count (an int), and
    the conservative fold -- mode=main is targeted, an unreadable count or a
    branch behind its target is preview, everything else targeted. A failed
    calculation falls back to preview."""
    chart = _chart()
    try_ = next(n for n in chart.nodes.values()
                if n.type == "try" and n.label == "tests-measure-run")
    # the count task is expanded once per target branch (upstream/base); they
    # carry the same argv, so the first is enough
    count = next(n for n in chart.nodes.values()
                 if n.type == "task" and n.label == "measure"
                 and "tests_probe.count_run" in str(
                     [s.get("into") for s in (n.props.get("do") or [])]))
    runs = {step["into"]: step for step in count.props["do"]}
    count_run = runs["tests_probe.count_run"]
    assert count_run["parse"] == "json", count_run
    assert count_run["allow_exit"] == [0, 128]
    assert count_run["cmd"][:4] == ["'git'", "'rev-list'", "'--count'", "$params.target"]
    assert count_run["cmd"][4:] == ["'--not'", "'HEAD'"]
    assert "$params.target" in count_run["cmd"], "target must be one argv element"

    [verdict] = [n for n in chart.nodes.values()
                 if n.type == "cond"
                 and any(b.get("guard") == "$params.mode == 'main'"
                         for b in (n.get("branches") or []))]
    guards = [b.get("guard") for b in verdict.get("branches")]
    assert guards[0] == "$params.mode == 'main'"
    # claunch-cevpi: the receiver's exemption sits between mode=main and the
    # count checks and routes to targeted. Asserted by the keys it reads, not
    # by the whole sentence (comparing the text with itself is how claunch-05eow
    # slipped through).
    assert guards[1] and "use_preview_test" in guards[1], guards[1]
    assert "emergency_merge" in guards[1], guards[1]
    # claunch-05eow: this assertion used to spell "$data.tests_probe.count.*"
    # and passed while every real round folded to preview -- it compared the
    # text with itself and never ran the expression. The bind is a flat name
    # now (runtime writes `bind` literally as a data key and reads `.` only as
    # a path in expressions), so the guard must name that same flat key.
    assert guards[2] == "$data.tests_probe_count.code != 0"
    assert guards[3] == "$data.tests_probe_count.ahead > 0"
    # both expansions of the count call must bind one flat key: a dotted
    # name lands beside tests_probe instead of inside it (claunch-05eow)
    count_binds = {n.bind for n in chart.nodes.values()
                   if n.type == "scope" and n.get("proc") == "tests-measure-count"}
    assert count_binds == {"tests_probe_count"}, count_binds
    assert guards[4] is None
    # the first two branches reroute to targeted (mode=main, then the receiver
    # exemption); the count failure and the behind-target branch reroute to
    # preview
    targets = [chart.node(b["child"]).label for b in verdict.get("branches")]
    assert targets[0] == "mark-targeted"
    assert targets[1] == "mark-targeted"
    assert targets[2] == targets[3] == "mark-preview"
    assert targets[4] == "mark-targeted"
    # the fallback is preview, not direct
    [fallback] = [n for n in chart.nodes.values()
                  if n.type == "control" and n.get("op") == "return"
                  and str(n.id).startswith(try_.id + ".catch")
                  and (n.get("value") or {}).get("measure", {}).get("lit") == "preview"]
    assert fallback, "the failed calculation must fold to preview"



def _engine_run_programs(node):
    """Every ``do: - run: {cmd: [...]}`` first argv element below ``node``."""
    if isinstance(node, dict):
        run = node.get("run")
        if isinstance(run, dict) and isinstance(run.get("cmd"), list) and run["cmd"]:
            yield run["cmd"][0]
        for value in node.values():
            yield from _engine_run_programs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _engine_run_programs(value)


def test_engine_runs_call_no_shell_builtin_program():
    """An engine ``run`` step execs its argv without a shell, on the daemon's
    PATH. On Windows that PATH has no Git Bash ``usr/bin``, so ``printf``
    failed with WinError 2 in ``mark-preview``/``mark-targeted`` and every
    entry calculation folded to preview (claunch-tbsay.1.1.1). The programs
    allowed here are the ones the daemon itself needs on any host."""
    allowed = {"'git'", "'claunch'", "'uv'"}
    programs = {p for path in sorted((WF_DIR / "v2").glob("*.yaml"))
                for p in _engine_run_programs(_safe_yaml(path))}
    assert programs, "the walk found no engine run step"
    assert programs <= allowed, sorted(programs - allowed)


def _run_the_entry_calculation(tmp_path, behind=0, landing=None):
    """Run the real ``tests-measure`` against a throwaway repository.

    The static shape test above compares the definition with itself; that is
    how claunch-05eow slipped through -- the count result landed under the
    literal key ``tests_probe.count`` and every guard read null, yet the test
    passed because it asserted the same wrong path. This runs the procedure's
    git calls and expression evaluation for real: a repository whose ``HEAD``
    is level with ``master`` (``behind=0``), or checked out on a ``topic``
    branch that stayed behind while ``master`` took ``behind`` more commits.

    ``landing`` (a dict) stands in for the ``data.landing_target`` the gate
    measured at the round's entry (claunch-cevpi): a fixture procedure returns
    it and ``bind`` writes it there before ``tests-measure`` runs, so the
    receiver-exemption guard is exercised with a real value. ``None`` leaves
    the declared default (an unmeasured answer) in place."""
    import json
    import subprocess
    from claude_launcher.cflow2 import runtime
    from claude_launcher.cflow2.store import RunStore

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, check=True,
                              capture_output=True, text=True)

    git("init", "-q", "-b", "master")
    git("config", "user.email", "measure@example.com")
    git("config", "user.name", "measure")
    (repo / "a.txt").write_text("a\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "one")
    if behind:
        git("branch", "topic")
        for n in range(behind):
            (repo / f"target-{n}.txt").write_text(f"{n}\n")
            git("add", f"target-{n}.txt")
            git("commit", "-q", "-m", f"target {n}")
        git("switch", "-q", "topic")
    master_tip = git("rev-parse", "master").stdout.strip()
    head_tip = git("rev-parse", "HEAD").stdout.strip()

    doc = _tracked_yaml(V2)
    body = [{"call": "tests-measure",
             "with": {"mode": "", "base": "master"},
             "bind": "tests_measure"}]
    if landing is not None:
        doc["procedures"]["landing-fixture"] = {
            "returns": {"ok": {"code": "int?", "value": "dict?"}},
            "body": [{"return": "ok", "value": landing}],
        }
        body.insert(0, {"call": "landing-fixture", "bind": "landing_target"})
    doc["body"] = body
    doc.pop("spec", None)
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    st = runtime.start(chart, caps={}, cwd=str(repo), scope="measure", now=1.0)
    # start() answers the brief status; the bound values are in the saved state
    return RunStore(str(repo), "measure").load_state(), master_tip, head_tip


def test_the_entry_calculation_reads_its_count_through_the_flat_bind(tmp_path):
    """Completion criteria 1·2 (claunch-05eow): a branch level with its target
    measures ``targeted`` with non-null ref·tip·ahead, and the count run stays
    inside ``tests_probe`` -- no literal ``tests_probe.count`` sibling.

    On the defective definition this run reported ``measure=preview`` with
    ``target_ref``/``target_tip``/``ahead``/``code`` all null: the guard read
    ``$data.tests_probe.count.code`` (missing -> null, ``null != 0`` true) and
    the return copied the same nulls."""
    st, master_tip, head_tip = _run_the_entry_calculation(tmp_path, behind=0)
    assert head_tip == master_tip
    value = st["data"]["tests_measure"]
    assert value["measure"] == "targeted", value
    assert value["target_ref"] == "refs/heads/master", value
    assert value["target_tip"] == master_tip, value
    assert value["ahead"] == 0, value
    assert value["code"] == 0, value
    probe = st["data"]["tests_probe"]
    assert probe["count_run"]["code"] == 0 and probe["count_run"]["value"] == 0, probe
    assert "tests_probe.count" not in st["data"]
    assert st["data"]["tests_probe_count"]["ahead"] == 0


def test_the_entry_calculation_folds_a_behind_branch_to_preview(tmp_path):
    """Completion criterion 1 (claunch-05eow): a branch one commit behind its
    target measures ``preview`` -- and still names the target ref·tip, so the
    preview launch keeps its ``--base``/``--expect-base`` values."""
    st, master_tip, head_tip = _run_the_entry_calculation(tmp_path, behind=1)
    assert head_tip != master_tip
    value = st["data"]["tests_measure"]
    assert value["measure"] == "preview", value
    assert value["target_ref"] == "refs/heads/master", value
    assert value["target_tip"] == master_tip, value
    assert value["ahead"] == 1, value
    assert value["code"] == 0, value


@pytest.mark.parametrize("use_preview, emergency", [
    (False, False),   # the leader turned the train measurement off
    (True, True),     # the leader is merging in emergency mode
])
def test_a_receiver_exemption_skips_preview_even_when_behind(
        tmp_path, use_preview, emergency):
    """Completion criterion 1 (claunch-cevpi): a branch behind its target
    measures ``targeted`` when the landing receiver exempted the pre-landing
    measurement -- use_preview_test=false or emergency_merge=true -- so the
    worker files its request without a landing-tree run."""
    landing = {"code": 0, "value": {
        "owner": "leaf", "use_preview_test": use_preview,
        "emergency_merge": emergency,
        "preview_read_at": "2026-12-02T04:45:00+00:00"}}
    st, master_tip, head_tip = _run_the_entry_calculation(
        tmp_path, behind=1, landing=landing)
    assert head_tip != master_tip
    value = st["data"]["tests_measure"]
    assert value["measure"] == "targeted", value
    assert value["target_ref"] == "refs/heads/master", value


def test_without_an_exemption_a_behind_branch_stays_preview(tmp_path):
    """Completion criterion 2 (claunch-cevpi): a receiver that did not exempt
    (the defaults true/false) keeps the previous rule -- behind means preview."""
    landing = {"code": 0, "value": {
        "owner": "leaf", "use_preview_test": True, "emergency_merge": False,
        "preview_read_at": "2026-12-02T04:45:00+00:00"}}
    st, master_tip, head_tip = _run_the_entry_calculation(
        tmp_path, behind=1, landing=landing)
    assert head_tip != master_tip
    assert st["data"]["tests_measure"]["measure"] == "preview"


@pytest.mark.parametrize("landing", [
    {"code": 2, "value": {"owner": None}},   # the gate could not tell
    {"code": 0, "value": {"owner": "leaf"}},  # keys absent (an older daemon)
])
def test_an_unknown_exemption_falls_back_to_measuring(tmp_path, landing):
    """Completion criterion 3 (claunch-cevpi): a gate that could not tell
    (exit 2) or an answer without the keys is not read as an exemption -- a
    behind branch still measures preview. Measure is the safe default."""
    st, master_tip, _ = _run_the_entry_calculation(
        tmp_path, behind=1, landing=landing)
    assert st["data"]["tests_measure"]["measure"] == "preview"


def test_the_two_procedures_probe_different_pointers():
    """Completion criterion 6 (claunch-asfp8): each procedure waits on its own
    pointer, so a preview round cannot read a targeted run's file (or the
    reverse), and neither probe names a fixed done path -- the done name
    carries the launch's stamp."""
    chart = _chart()
    waits = {str(n.get("probe") or ""): n.id
             for n in chart.nodes.values() if n.type == "wait"}
    preview = [p for p in waits if "preview-launch.current" in p]
    targeted = [p for p in waits if "targeted-launch.current" in p]
    assert len(preview) == 1 and len(targeted) == 1, waits
    assert "targeted-launch" not in preview[0].replace("preview-launch.current", "")
    assert "preview-launch" not in targeted[0].replace("targeted-launch.current", "")
    for probe in (preview[0], targeted[0]):
        assert "targeted-done --current" in probe
        assert ".exit" not in probe and ".pid" not in probe, probe


def test_pending_measure_copies_the_entry_value():
    """Completion criteria 2·4 (claunch-dkoie, claunch-az237.33): the queue
    row's measure comes from the entry calculation -- not from the agent's
    report. A skip measured nothing, and the header-bar skip no longer reaches
    this queue, so the procedure returns one shape instead of branching on
    ``skip``."""
    chart = _chart()
    scope_nodes = [n for n in chart.nodes.values()
                   if n.type == "scope" and n.get("proc") == "pending-measure"]
    assert scope_nodes
    for scope in scope_nodes:
        # neither call site passes a skip flag any more (defer only; the
        # header-bar skip goes to test-skipped-user)
        assert scope.get("with_") in (None, {}), scope.get("with_")
        seq = chart.node(scope.get("child"))
        [child_id] = seq.props["children"]
        ret = chart.node(child_id)
        assert ret.get("op") == "return", ret.props
        assert ret.get("value") == {
            "measure": {"expr": "$data.tests_measure.measure"},
            "target_tip": {"expr": "$data.tests_measure.target_tip"},
        }, ret.props
    # the push reads data.pending_measure, not the report (the node is
    # expanded once per call site: the defer catch is the only one)
    pushes = [step for n in chart.nodes.values() if n.label == "test-continued"
              for step in n.props.get("do") or [] if step.get("op") == "push"]
    assert len(pushes) == 1, len(pushes)
    for push in pushes:
        assert push["item"]["measure"] == "$data.pending_measure.measure"
        assert push["item"]["target_tip"] == "$data.pending_measure.target_tip"


# -- series batching (claunch-7r1qr) -------------------------------------------


def test_a_series_of_related_issues_lands_as_one_batch():
    """s791 landed claunch-iw5i8.1-.5 as five one-commit PRs. A series now
    stays on one branch and lands as one PR; the batch loop's cap is 10."""
    chart = _chart()
    labelled = {n.label: n for n in chart.nodes.values() if n.label}
    assert labelled["items"].get("max") == 10


def test_a_child_spawn_waits_for_the_spawn_request_block():
    """An agent's non-reviewer child spawn answers 202 pending since
    f9fccdd2 (claunch-iw5i8.16): the name arrives later in a
    [claunch spawn-request <id>] block. Every node that spawns a child
    carries the spawn-pending rule; a node that does not spawn does not
    (claunch-fuw9o)."""
    spawning = {
        "improv-worker-v2": ("wrapup",),
        # the worker's implementation, called from its work task (claunch-5h24e.2)
        "improv-work-v2": ("implement", "found-handoff"),
        "stack-v2": ("open",),
        "improv-leader-v2": ("handle-regression",),
    }
    # the head of the block the daemon types (daemon/spawn_gate.py)
    block = "[claunch spawn-request <id>]"
    for name, labels in spawning.items():
        labelled = {n.label: n for n in layers.load(name).nodes.values() if n.label}
        for label in labels:
            node = labelled[label]
            assert "spawn-pending" in (node.get("rules") or []), (name, label)
            assert block in _words(node.get("prompt")), (name, label)
    leader = {n.label: n for n in layers.load("improv-leader-v2").nodes.values() if n.label}
    assert "spawn-pending" not in (leader["wrapup"].get("rules") or [])
    # the definitions and texts outside improv-common say the same inline
    pkg = Path(claude_launcher.__file__).parent
    inline = [
        # the coordinator's member worker carries no improv-common rules
        # (claunch-az237.17), so its spawn node says it inline
        "workflows/v2/improv-child-spawn-v2.yaml", "workflows/v2/perf-monitor-v2.yaml",
        # reposync-merge-push-v2 no longer spawns: its conflict repair is a
        # procedure it calls (claunch-w1aml)
        "workflows/improv-worker.yaml",
        "workflows/improv-leader.yaml", "workflows/improv-pm.yaml", "workflows/stack.yaml",
        "workflows/e2e-session-roundtrip.yaml", "prompt_packs/child-agents.md",
        "mesh_install.py",
    ]
    for rel in inline:
        assert block in _words((pkg / rel).read_text(encoding="utf-8")), rel
    # the coordinator reaches the wait through the procedure it calls
    coordinator = (pkg / "workflows/v2/improv-coordinator-v2.yaml").read_text(encoding="utf-8")
    assert "improv-child-spawn-v2" in coordinator


# -- 재작업 예산: 3회까지 자율, 그 뒤는 사람 승인 (사용자 지시 2026-10-26) -----
#
# 「rework를 최대 3회까지 자율적으로 진행할 수 있도록 해줘. 이후에는 사용자
# 허가하에 추가 1회, 진행.」 예산의 계수는 ``rework-gate``의 방문 수다 — 그
# 노드는 재작업 한 바퀴마다 정확히 한 번 들어가고, 방문 수는 회차가 바뀌어도
# 런 전체에서 이어진다.

REWORK_BUDGET = 3


def _declined_tree(doc):
    """``landing-decline`` 절차의 본문 그대로 (claunch-az237.20).

    거절의 정산·재작업 예산·사람 게이트는 그 절차 하나가 진다 — 착지 대기의
    두 입구(첫 줄 `landing: decline` 신호, await-landing의 declined 선택)가
    같은 자리(catch)로 모이기 때문이다.
    """
    return doc["procedures"]["landing-decline"]["body"]


def _rework_budget_chart(tmp_path):
    """정의의 declined 갈래를, 그 갈래가 실제로 사는 모양(``land`` 프로시저 +
    batch 루프의 try/catch)으로 감싼 작은 차트."""
    from claude_launcher.cflow2 import frontend

    doc = _safe_yaml(V2)
    nodes = {k: doc["nodes"][k] for k in
             ("landing-declined", "rework-auto", "rework-gate", "landing-declined-hold")}
    flow = {
        "cflow": 2, "name": "rework-budget", "include": ["ask-common"],
        "procedures": {"land": {
            "params": {"mode": {"type": "str", "default": "full"}},
            "returns": {"rework": {"reason": "str", "rework": "bool"},
                        "held": {"reason": "str", "rework": "bool"}},
            "body": _declined_tree(doc)}},
        "nodes": nodes,
        "body": [{"id": "batch", "loop": {
            "while": "true", "max": 20,
            "do": [{"try": {"seq": [{"id": "land", "call": "land", "bind": "land_out",
                                     "with": {"mode": "'full'"}}]},
                    "catch": {"rework": {"continue": "batch"},
                              "held": {"break": "batch"}}}]}}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


BRIEF_REWORK = {"problem": "재작업을 재개할지 정한다", "recommendation": "rework", "why": "w",
                "options": [{"name": name, "summary": "s", "risk": "r", "outcome": "o",
                             "reversibility": "reversible"}
                            for name in ("rework", "hold")]}


def _drive_rework(tmp_path, monkeypatch, refusals):
    """착지 거절을 ``refusals`` 번 지나며 지나간 노드 라벨을 순서대로 낸다.

    지나간 노드는 짧은 라벨이고 ``ASK:<label>``은 사람 게이트에 선 자리다.
    게이트에 서면 ``rework``로 답하고 계속한다. 예산 안(3회)을 넘는 거절은
    게이트를 지나므로, 그 수만큼 게이트가 서는 것을 보고 멈춘다.
    """
    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_rework_budget_chart(tmp_path), caps={}, **kw)
    gates_expected = max(0, refusals - REWORK_BUDGET)
    path = []
    for _ in range(200):
        if st.get("asks"):
            ask = st["asks"][0]
            path.append("ASK:" + ask["label"].rsplit("/", 1)[-1])
            if path.count("ASK:ask-pose") == gates_expected:
                break
            runtime.approve(ask["instance"], decision="rework", reason="go", **kw)
            st = runtime.status(**kw)
            continue
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        if label == "ask-frame":
            runtime.report(task["instance"], "ok", {"brief": BRIEF_REWORK}, **kw)
        else:
            path.append(label)
            runtime.report(task["instance"], "ok",
                           {"reason": "declined", "issues": [], "msg": "x"}, **kw)
            if label == "landing-declined" and path.count("landing-declined") == refusals \
                    and gates_expected == 0:
                break
        st = runtime.status(**kw)
    return path


def test_the_autonomous_rework_budget_is_three_refusals(tmp_path, monkeypatch):
    """예산 안의 거절 세 번은 사람을 세우지 않는다 — ``rework-auto``가 예고하고
    ``rework-gate``가 예산을 센다. 네 번째 거절부터 게이트가 선다.

    s1895 실측: 이 게이트 하나가 회차를 20:28Z~03:29Z(약 7시간) 세웠다.
    """
    path = _drive_rework(tmp_path, monkeypatch, refusals=4)
    before_gate = path[:path.index("ASK:ask-pose")]
    assert before_gate.count("rework-gate") == REWORK_BUDGET, before_gate
    assert before_gate.count("rework-auto") == REWORK_BUDGET, before_gate
    assert "ASK:ask-pose" in path


def test_the_budget_gate_reads_the_gate_visits():
    """게이트의 조건은 ``$visits['rework-gate']``이고, 아직 방문이 없을 때(null)를
    먼저 본다 — ``null < 3``은 식 오류라 순서가 뒤집히면 첫 거절이 런을 죽인다."""
    from claude_launcher.cflow2 import runtime

    # 대표 노드를 인덱스로 짚지 않는다 — declined catch 에 스텝이 더 서면
    # (claunch-wh20u 의 재발행 갈래가 그랬다) .0 이 게이트가 아니게 된다.
    chart = runtime.load_definition("improv-worker-v2")
    ids = [nid for nid in chart.nodes
           if ".catch.declined." in nid and nid.endswith("/rework-budget")]
    assert len(ids) == 1, ids
    guard = chart.node(ids[0]).props["branches"][0]["guard"]
    assert "$visits['rework-gate']" in guard
    assert guard.index("== null") < guard.index("<")
    assert f"< {REWORK_BUDGET}" in guard


def test_the_budget_does_not_reset_between_rounds(tmp_path, monkeypatch):
    """방문 수는 런 전체에서 세므로 배치 패스가 바뀌어도 예산이 되살아나지
    않는다 — 예산을 쓴 뒤의 거절은 모두 게이트를 지난다."""
    path = _drive_rework(tmp_path, monkeypatch, refusals=5)
    assert path.count("ASK:ask-pose") == 2, path
    assert path.count("rework-auto") == REWORK_BUDGET, path


def test_hold_at_the_gate_ends_without_rework(tmp_path, monkeypatch):
    """예산을 다 쓴 뒤 사람이 hold를 고르면 되감지 않고 마감한다 — 승인 1회가
    「추가 1회」이고, 그 답이 hold면 그 1회는 쓰이지 않는다."""
    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_rework_budget_chart(tmp_path), caps={}, **kw)
    answered = False
    for _ in range(60):
        if st.get("asks"):
            ask = st["asks"][0]
            if ask["label"].endswith("ask-pose"):
                runtime.approve(ask["instance"], decision="hold", reason="별건으로 넘긴다", **kw)
                answered = True
            else:
                runtime.approve(ask["instance"], decision="rework", reason="go", **kw)
            st = runtime.status(**kw)
            continue
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        if task["label"].endswith("ask-frame"):
            runtime.report(task["instance"], "ok", {"brief": BRIEF_REWORK}, **kw)
        else:
            runtime.report(task["instance"], "ok",
                           {"reason": "declined", "issues": [], "msg": "x"}, **kw)
        st = runtime.status(**kw)
    assert answered

    state = runtime.RunStore(str(tmp_path), "m").load_state()
    assert state["status"] == "done"
    assert state["visits"]["rework-gate"] == REWORK_BUDGET
    # hold 갈래는 사람 게이트를 지나 곧바로 마감 절차로 간다 (rework-gate 없이)
    entered = [e["node"] for e in runtime.journal(cwd=str(tmp_path), scope="m")
               if e["event"] == "entered"]
    assert "land/landing-declined-hold" in entered
    assert entered.count("land/rework-gate") == REWORK_BUDGET
    assert state["data"]["land_out"] == {"reason": "declined", "rework": False}


# -- parallel_fork (claunch-dm09i) --------------------------------------------------


WORK_OK = {"files": ["a.py"], "summary": "s", "tried": []}


def test_parallel_fork_is_a_user_settable_bool_off_by_default():
    decl = _chart().meta["inputs"]["parallel_fork"]
    assert decl["type"] == "bool" and decl["default"] is False
    assert decl.get("set_by") == ["user"]


def _work_proc(tmp_path, monkeypatch, parallel):
    """improv-work-v2 the way the worker's work task reaches it: a flow_call
    (docs 2.12) from a task declaring ``calls: [improv-work-v2]``. The groups
    found and slices and slice-merge moved there from the worker's item
    (claunch-5h24e.2); the callee runs with a copy of the caller's data, so
    ``inputs.parallel_fork`` is the caller's. Returns the callee's status and
    its slot (``kw``, scope ``<caller>~c1``)."""
    import textwrap

    from claude_launcher.cflow2 import frontend, inputs, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    caller = frontend.compile_text(textwrap.dedent("""
        cflow: 2
        name: caller
        inputs:
          parallel_fork: {type: bool, default: false}
        nodes:
          work: {prompt: W, calls: [improv-work-v2]}
        body: [work]
    """))
    caller = inputs.apply(caller, {} if parallel is None else {"parallel_fork": parallel})
    base = {"cwd": str(tmp_path), "now": 1.0}
    runtime.start(caller, caps={}, scope="forking", driver="drv", **base)
    out = runtime.call("improv-work-v2", "work", None, scope="forking", **base)
    kw = {**base, "scope": out["called"]["scope"]}
    return runtime.status(**kw), kw


def _caller_back(kw):
    """The caller's work task once the callee returned: its call_result."""
    from claude_launcher.cflow2 import runtime

    st = runtime.status(cwd=kw["cwd"], scope="forking", now=kw["now"])
    assert "tasks" in st, st
    [work] = [t for t in st["tasks"] if t["label"] == "work"]
    return work["call_result"]


@pytest.mark.parametrize("parallel", [None, False])
def test_parallel_fork_off_keeps_work_alone_and_skips_slice_merge(tmp_path, monkeypatch,
                                                                  parallel):
    from claude_launcher.cflow2 import runtime

    st, kw = _work_proc(tmp_path, monkeypatch, parallel)
    assert [t["label"] for t in st["tasks"]] == ["implement"]
    slices = next(g for g in st["groups"] if g["name"] == "slices")
    assert slices["can_fork"] is False and slices["limit"] == 5
    with pytest.raises(runtime.FlowError, match="does not take members"):
        runtime.fork("slices", {"goal": "g", "paths": ["a.py"]}, **kw)
    st = runtime.report(st["tasks"][0]["instance"], "ok", WORK_OK, **kw)
    assert not st.get("tasks") and st["status"] == "done", st["status"]
    back = _caller_back(kw)
    assert back["outcome"] == "ok" and back["value"]["files"] == ["a.py"]


def test_parallel_fork_on_joins_every_slice_before_slice_merge(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _work_proc(tmp_path, monkeypatch, True)
    slices = next(g for g in st["groups"] if g["name"] == "slices")
    assert slices["can_fork"] is True and slices["member_executor"] == ["fork", "inline"]
    for i in range(2):
        runtime.fork("slices", {"goal": f"g{i}", "paths": [f"p{i}/"]}, **kw)
    st = runtime.status(**kw)
    # no daemon in a test: fork falls back inline and the slices come back here
    assert sorted(t["label"] for t in st["tasks"]) == ["implement", "slice-work", "slice-work"]
    assert "p0/" in " ".join(t["prompt"] for t in st["tasks"])
    work = next(t for t in st["tasks"] if t["label"] == "implement")
    st = runtime.report(work["instance"], "ok", WORK_OK, **kw)
    # the group waits for both slices
    assert [t["label"] for t in st["tasks"]] == ["slice-work", "slice-work"]
    for t in st["tasks"]:
        st = runtime.report(t["instance"], "ok",
                            {"files": ["p.py"], "summary": "x", "tests": "none"}, **kw)
    [merge] = st["tasks"]
    assert merge["label"] == "slice-merge" and "g0" in merge["prompt"]
    st = runtime.report(merge["instance"], "ok", {**WORK_OK, "files": ["a.py", "p.py"]}, **kw)
    assert st["status"] == "done"
    # the value the caller gets is slice-merge's, not implement's
    assert _caller_back(kw)["value"]["files"] == ["a.py", "p.py"]


def test_parallel_fork_limit_is_five_slices(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    _, kw = _work_proc(tmp_path, monkeypatch, True)
    for i in range(5):
        runtime.fork("slices", {"goal": f"g{i}", "paths": [f"p{i}/"]}, **kw)
    with pytest.raises(runtime.FlowError, match="limit of 5"):
        runtime.fork("slices", {"goal": "g5", "paths": ["p5/"]}, **kw)


# --------------------------------------------------------------------------- #
# A blocked landing request is a declared outcome, not fail
# (claunch-improver-integration-request-blocked-o6paj)
# --------------------------------------------------------------------------- #
def test_a_blocked_landing_request_is_a_declared_outcome():
    """The request node can say "I raised no request" without ``fail``.

    ``integration-request`` declared only ``ok``. ``validate_result`` always
    accepts ``fail`` (the engine's own failure result), so a session told to
    stand down had no other outcome to report. Nothing between that node and
    the round loop caught ``fail``, so ``rounds.do``'s next statement --
    ``recheck`` (queue-recheck) -- was skipped whole: run
    20261027-164135-3ad031, journal 02:33:08, five ``fail`` lines down to
    ``rounds@2 -> finally: settle``.
    """
    doc = _safe_yaml(V2)
    req = doc["nodes"]["integration-request"]
    assert set(req["returns"]) == {"ok", "blocked", "retry"}
    assert req["returns"]["blocked"] == {"reason": "str"}


def test_land_declares_and_routes_blocked_out_of_the_batch():
    """A declaration alone is dead: an uncaught ``blocked`` leaves the
    ``batch`` try as a non-ok result, and ``_loop_body_done`` completes it
    upward (``if outcome != OUTCOME_OK: _complete(...)``) -- the same escape
    as ``fail``."""
    doc = _safe_yaml(V2)
    land = doc["procedures"]["land"]
    # pr-submitted (claunch-ijkge) is the auto_merge=false ending: the round
    # stops at PR submission and the person merges, so it is a declared
    # outcome too and has to leave the batch the same way.
    # tests-pending (claunch-uucld): a header-bar defer closes the round before the request
    assert set(land["returns"]) == {"landed", "held", "rework", "blocked", "pr-submitted",
                                    "tests-pending"}
    # reason is required; the route fields are what a person's answer is
    # recorded with so the next round need not ask again (claunch-1aj1a.1),
    # and they are optional because the ``reframe`` answer carries none. The
    # place is ``repo`` + ``relation`` (the reuse condition), ``owner`` is
    # the receiver the evidence measured, and ``issue`` says what was
    # answered about.
    assert land["returns"]["blocked"] == {
        "reason": "str", "decision": "str?", "tip": "str?", "repo": "str?",
        "owner": "str?", "issue": "str?", "relation": "str?"}

    batch = _find_id(doc["procedures"]["worker-round"]["body"], "batch")
    # ``do: {try: [...], catch: {...}}`` -- a bare-key mapping, not a list
    [try_node] = [batch["loop"]["do"]] if isinstance(batch["loop"]["do"], dict) \
        else [c for c in batch["loop"]["do"] if isinstance(c, dict) and "try" in c]
    catch = try_node["catch"]
    assert set(catch) == {"rework", "landed", "held", "blocked", "pr-submitted",
                          "tests-pending"}
    # a blocked round is over: continuing would re-run the work that was just
    # refused a request, so it leaves the batch loop like held does. It also
    # marks the round (claunch-dglwq): a blocked round has no merge, so the
    # rounds loop must not let it reach settle. tests/test_worker_v2_blocked_settle.py
    # holds that gate; this line holds the mark it reads.
    assert catch["blocked"] == [
        {"id": "blocked-mark", "call": "round-blocked-mark",
         "with": {"blocked": True}, "bind": "blocked_round"},
        {"break": "batch"}]
    assert catch["rework"] == {"continue": "batch"}
    # a submitted round is over too: the PR is open and the merge is the
    # person's, so the batch must not re-run the work under another request.
    assert catch["pr-submitted"] == {"break": "batch"}
    assert catch["tests-pending"] == {"break": "batch"}


# --------------------------------------------------------------------------- #
# PR 제출에서 끝나는 회차: auto_merge (claunch-ijkge)
# --------------------------------------------------------------------------- #
def test_auto_merge_is_a_pr_input_defaulting_to_the_current_behaviour():
    """The user's shape for the variable: the default keeps today's path
    (landing request, parent's merge, landed), and the manual-merge path is
    the opt-in. A default of ``false`` would have changed every existing run
    into a run that stops at the PR."""
    doc = _safe_yaml(V2)
    spec = doc["inputs"]["auto_merge"]
    assert spec["type"] == "bool"
    assert spec["default"] is True
    assert spec["group"] == "PR"
    assert spec["set_by"] == ["user"]
    # the two switches it qualifies read the same inputs dict, so the help
    # text has to say it applies to the PR path only
    assert "로컬 착지에는 적용되지 않는다" in _words(spec["help"])


def test_auto_merge_false_ends_the_round_at_pr_submission():
    """``land``'s submit loop publishes the PR and, when auto_merge is off,
    ends the landing right there with its own outcome -- not by continuing to
    the landing request, which would put the parent back in the merge seat
    the person just took."""
    doc = _safe_yaml(V2)
    submit = _find_id(doc["procedures"]["land"]["body"], "submit")
    ids = [n.get("id") for n in submit["loop"]["do"] if isinstance(n, dict)]
    assert ids.index("publish") < ids.index("pr-submitted-route")
    route = _find_id(submit, "pr-submitted-route")
    branch = route["cond"][0]           # the if-branch; the second is the else
    assert "$data.landing.medium == 'pr'" in branch["if"]
    assert "$data.inputs.auto_merge == false" in branch["if"]
    # a stack-only round carries no work branch and no claim; the marker there
    # would have no issue to write to
    assert "$params.mode == 'full'" in branch["if"]
    mark, stop = branch["then"]
    assert mark == "pr-submitted-mark"
    assert stop["return"] == "pr-submitted"
    # the value is the PR the person merges, not a merge hash
    assert set(stop["value"]) == {"url", "number", "tip"}
    assert "pr_url" in stop["value"]["url"]
    assert "pr_number" in stop["value"]["number"]


def test_the_submitted_pr_marker_is_what_leaves_the_issue_in_review():
    """The round that submitted a PR reports the PR it opened."""
    doc = _safe_yaml(V2)
    task = doc["nodes"]["pr-submitted-mark"]
    assert set(task["returns"]["ok"]) == {"url", "number", "tip"}


def test_a_local_fallback_warns_the_person_before_the_branch_can_be_lost():
    """When PR submission is impossible (gh missing or logged out) the round
    falls back to a local branch. That branch lives only in this machine's
    checkout, so the person has to see the warning -- a board comment alone
    does not reach them."""
    doc = _safe_yaml(V2)
    submit = _find_id(doc["procedures"]["land"]["body"], "submit")
    warn = _find_id(submit, "local-warning")
    branch = warn["cond"][0]
    assert "$data.landing.medium == 'local'" in branch["if"]
    assert "$params.mode == 'full'" in branch["if"]
    # a person who chose local already knows; this warning is for the
    # automatic fallback only
    assert "force_pr != true" in branch["if"]
    assert "force_no_pr != true" in branch["if"]
    assert branch["then"] == ["pr-local-notice"]


def _local_warning_flow(landing, tmp_path):
    """`land`'s local-warning branch as a workflow of its own (claunch-ijkge.2).

    The medium is decided by the round's `remote-setup` task -- an agent reads
    the gh preflight -- so a test cannot make gh logged out. What it can do is
    seed the decision that follows, which is where this warning lives. The
    condition and the node come from the definition, so what is measured is
    the engine's routing plus the reason reaching the warning text.
    """
    doc = _safe_yaml(V2)
    submit = _find_id(doc["procedures"]["land"]["body"], "submit")
    warn = _find_id(submit, "local-warning")
    flow = {
        "cflow": 2,
        "name": "local-warning-flow",
        "params": {"mode": {"default": "full"}},
        "inputs": {"force_pr": {"type": "bool", "default": False},
                   "force_no_pr": {"type": "bool", "default": False}},
        "nodes": {"pr-local-notice": doc["nodes"]["pr-local-notice"],
                  "after": {"prompt": "after"}},
        "data": {"landing": landing, "claim": {"issue": "claunch-x"}},
        "body": [warn, "after"],
    }
    return compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                        resolve_include=layers.resolver(str(tmp_path)))


def test_a_local_landing_without_a_pr_leaves_a_warning_the_person_can_see(
        tmp_path, monkeypatch):
    """claunch-ijkge.2: a round that cannot publish a PR lands on a branch that
    exists only in this machine's checkout, so it has to say so -- reason
    included -- in a task the round actually runs. The structure test above
    pins the branch; this one pins that the branch fires and carries the
    reason, which is the part a person depends on."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    reason = "gh not logged in"
    chart = _local_warning_flow({"medium": "local", "reason": reason}, tmp_path)
    st = runtime.start(chart, caps={}, cwd=str(tmp_path), scope="m", now=1.0)
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["pr-local-notice"]
    prompt = _words(st["tasks"][0]["prompt"])
    assert reason in prompt            # the failure reaches the person


def test_a_person_who_chose_local_is_not_warned_about_the_branch(
        tmp_path, monkeypatch):
    """`force_no_pr` is the person's own answer. Warning them about the risk
    of the option they picked would be the round arguing with that answer, so
    the branch is gated on the switch too (not only on `medium == 'local'`)."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _local_warning_flow({"medium": "local", "reason": "user chose local"},
                                tmp_path)
    st = runtime.start(chart, caps={}, cwd=str(tmp_path), scope="m", now=1.0,
                       inputs={"force_no_pr": True})
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["after"]


def test_a_pr_landing_raises_no_local_warning(tmp_path, monkeypatch):
    """The warning belongs to the fallback, not to every round: a round whose
    landing record already says `pr` must not tell the person to run
    `gh auth login`."""
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = _local_warning_flow({"medium": "pr", "reason": "gh ok"}, tmp_path)
    st = runtime.start(chart, caps={}, cwd=str(tmp_path), scope="m", now=1.0)
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["after"]


def test_a_blocked_request_does_not_push_a_landing_row():
    """``_queue_triggers`` runs on every outcome (runtime._complete's
    ``-> triggers (at leave)``), so a ``when`` reading only ``relation``
    queues the push for a blocked round too -- "I raised no request" would
    raise one, re-adding a refused tip to an issue already in_review. The
    ``frozen`` push beside them always had this guard."""
    chart = _chart()
    node = next(n for n in chart.nodes.values() if n.label == "integration-request")
    land_pushes = [t for t in node.get("triggers") or []
                   if t.get("do") == "push" and (t.get("push") or {}).get("to")
                   in ("parent:landing", "leader:landing")]
    assert len(land_pushes) == 2
    for t in land_pushes:
        assert "$outcome == 'ok'" in t["when"], t["when"]
    # the pair still splits on relation -- the guard is added, not swapped in
    # (claunch-7l7z7: the split is `== 'stacked'` / `!= 'stacked'` so a relation
    # that is still empty falls on the leader side, as the definition reads it)
    assert {t["when"].replace(" and $outcome == 'ok'", "") for t in land_pushes} == {
        "$data.inputs.relation == 'stacked'",
        "$data.inputs.relation != 'stacked'",
    }
    for d in node.get("do") or []:
        if (d.get("item") or {}).get("name") == "'frozen'":
            assert "$outcome == 'ok'" in d["when"]


def test_a_blocked_request_reaches_queue_recheck(tmp_path, monkeypatch):
    """The wiring, driven: a ``blocked`` request keeps the round loop going.

    Fails on the pre-fix definition. ``land``'s ``submit`` loop leaves
    ``integration-request`` with ``blocked``; ``_loop_body_done`` completes
    that upward, and the ``batch`` try's catch turns it into ``break``, so
    ``worker-round`` ends ``ok`` and ``rounds.do`` reaches its next statement
    ``recheck``. Before the fix the node could only report ``fail``, which no
    layer caught: ``round`` and ``rounds`` failed and the run fell to
    ``finally: settle`` with ``queue-recheck`` never entered (run
    20261027-164135-3ad031, journal 02:33:08).

    What is real: the packaged ``rounds`` loop and the ``round`` → ``recheck``
    sequencing, ``worker-round``'s ``batch`` try **and its catch**, ``land``'s
    ``submit`` loop, and ``integration-request``'s declared returns (the
    engine validates the reported ``blocked`` against them). What is trimmed:
    ``submit``'s other steps (align, review, PR publish) and the work inside
    the batch -- those need git and a board, and none of them is the path
    under test.
    """
    import json

    from claude_launcher.cflow2 import frontend, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    doc.pop("spec", None)

    # land: keep the submit loop (and the packaged integration-request call
    # out of it), drop the stack cut, the upstream ask and the align/review/
    # publish steps around it.
    submit = [c for c in doc["procedures"]["land"]["body"]
              if isinstance(c, dict) and c.get("id") == "submit"][0]
    # a bare string is a node reference (the form the packaged definition uses)
    submit["loop"]["do"] = ["integration-request"]
    doc["procedures"]["land"]["body"] = [submit]

    # worker-round: keep the batch loop's try/catch, drop the work before land
    batch = _find_id(doc["procedures"]["worker-round"]["body"], "batch")
    batch["loop"]["do"]["try"] = [
        {"id": "land", "call": "land", "with": {"mode": "full",
                                                "allow": ["request", "escalate"]}}
    ]
    doc["procedures"]["worker-round"]["body"] = [batch]

    # the daemon performs triggers; the run under test has none
    doc["nodes"]["integration-request"].pop("triggers", None)

    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    kw = {"cwd": str(tmp_path), "scope": "blocked", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)

    [first] = st["tasks"]
    assert first["label"] == "integration-request", first["label"]
    st = runtime.report(first["instance"], "blocked",
                        {"reason": "reviewer brake is open"}, **kw)

    # queue-recheck's body is a choose, so reaching it shows up as an open
    # choice, not a task -- and the journal names the node either way.
    entered = [e for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
               if e.get("event") == "entered"
               and str(e.get("node", "")).startswith("recheck")]
    assert entered, [e.get("event") for e in
                     runtime.journal(cwd=kw["cwd"], scope=kw["scope"])[-12:]]
    assert st["status"] == "running"
    # ...and the round itself finished ok rather than failing the loop
    round_left = [e for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
                  if e.get("event") == "left" and e.get("node") == "round"]
    assert round_left and round_left[-1]["outcome"] == "ok", round_left


# -- claunch-d8scd: landing entry (start_at=landing) ------------------------


def test_landing_entry_seeds_the_first_round_and_the_recheck_is_the_invalidation():
    """``start_at=landing`` is a round kind for the FIRST round only.

    The seed step sits in front of the rounds loop, so it runs once. Every
    later round takes its kind from ``data.recheck.mode``, and queue-recheck
    rewrites that with ``full`` on both of its continuing answers — that
    rewrite is the invalidation, so the definition needs no reset node."""
    doc = _tracked_yaml(V2)

    steps = doc["body"]["try"]
    assert [s["id"] for s in steps] == ["entry-mode", "rounds"]

    arms = steps[0]["cond"]
    assert arms[0]["if"] == "$data.inputs.start_at == 'landing'"
    assert arms[0]["then"] == {"call": "landing-entry", "bind": "recheck"}
    assert list(arms[1]) == ["else"] and arms[1]["else"] == []

    entry = doc["procedures"]["landing-entry"]
    assert entry["body"] == [{"return": "ok",
                              "value": {"next": "next-round", "mode": "land-only"}}]

    # the switch is a start input with a default that keeps every existing run
    # on the full path
    assert doc["inputs"]["start_at"]["choices"] == ["full", "landing"]
    assert doc["inputs"]["start_at"]["default"] == "full"

    # the pending gates (claunch-uucld) stand before the round in each iteration
    [call] = [c for c in steps[1]["loop"]["do"] if c.get("id") == "round"]
    assert call["call"] == "worker-round"
    assert call["with"]["mode"] == "$data.recheck.mode"

    opts = doc["procedures"]["queue-recheck"]["body"]["choose"]["options"]
    assert opts["next-round"]["then"]["value"] == {"next": "next-round", "mode": "full"}
    assert opts["done"]["then"]["value"] == {"next": "done", "mode": "full"}


def _entry_mode_chart(doc, rounds):
    """The canon's ``entry-mode`` step and ``landing-entry`` procedure inside a
    skeleton whose rounds report back the ``mode`` they were called with.

    The queue-recheck stand-in answers ``second`` rather than ``full`` so a
    later round's kind is distinguishable from the seed's."""
    import json

    from claude_launcher.cflow2 import frontend, runtime

    entry = doc["body"]["try"][0]
    assert entry["id"] == "entry-mode"
    flow = {
        "cflow": 2, "name": "landing-entry",
        "inputs": {"start_at": {"type": "enum", "choices": ["full", "landing"],
                                "default": "full"}},
        "data": {"recheck": {"next": "next-round", "mode": "full"}},
        # a task after the loop keeps the run open, so start() answers with the
        # payload that carries `result` (a run that finishes inside start()
        # comes back as a summary without it)
        "nodes": {"after": {"title": "after", "prompt": "after",
                            "returns": {"ok": {}}}},
        "procedures": {
            "landing-entry": doc["procedures"]["landing-entry"],
            "worker-round": {"params": {"mode": {"type": "str", "default": ""}},
                             "returns": {"ok": {"mode": "str"}},
                             "body": [{"return": "ok",
                                       "value": {"mode": "$params.mode"}}]},
            "queue-recheck": {"returns": {"ok": {"next": "str", "mode": "str"}},
                              "body": [{"return": "ok",
                                        "value": {"next": "next-round",
                                                  "mode": "second"}}]},
        },
        "body": [entry, {"id": "rounds", "loop": {
            "while": f"$visits.round == null or $visits.round < {rounds}",
            "max": rounds,
            "do": [{"id": "round", "call": "worker-round", "bind": "round",
                    "with": {"mode": "$data.recheck.mode"}},
                   {"id": "recheck", "call": "queue-recheck", "bind": "recheck"}]}},
                 "after"],
    }
    return frontend.compile_text(json.dumps(flow, ensure_ascii=False)), runtime


def test_start_at_landing_calls_the_first_round_land_only(tmp_path):
    doc = _tracked_yaml(V2)
    chart, runtime = _entry_mode_chart(doc, rounds=1)
    kw = {"cwd": str(tmp_path), "scope": "landing", "now": 1.0}
    st = runtime.start(chart, caps={}, inputs={"start_at": "landing"}, **kw)
    assert st["result"]["round"]["value"] == {"mode": "land-only"}


def test_a_full_start_calls_the_first_round_full(tmp_path):
    """The default path is unchanged: a run that says nothing about its entry
    still hands ``full`` to the first round."""
    doc = _tracked_yaml(V2)
    chart, runtime = _entry_mode_chart(doc, rounds=1)
    kw = {"cwd": str(tmp_path), "scope": "full", "now": 1.0}
    st = runtime.start(chart, caps={}, inputs={"start_at": "full"}, **kw)
    assert st["result"]["round"]["value"] == {"mode": "full"}


def test_the_second_round_takes_the_recheck_kind_not_the_seed(tmp_path):
    """The seed runs once, in front of the loop. Round two takes whatever
    queue-recheck wrote, which in the canon is ``full``."""
    doc = _tracked_yaml(V2)
    chart, runtime = _entry_mode_chart(doc, rounds=2)
    kw = {"cwd": str(tmp_path), "scope": "landing-two", "now": 1.0}
    st = runtime.start(chart, caps={}, inputs={"start_at": "landing"}, **kw)
    assert st["result"]["round"]["value"] == {"mode": "second"}



# --------------------------------------------------------------------------- #
# the round's plan: opened at intake, written after the consult (claunch-r3j1o)
# --------------------------------------------------------------------------- #
def test_intake_opens_the_rounds_plan():
    """Entering intake rolls the plan to this round (trigger plan-round)."""
    doc = _safe_yaml(V2)
    assert {"do": "plan-round", "at": "enter"} in doc["nodes"]["intake"]["triggers"]


def test_the_plan_is_first_written_in_the_item_after_the_consult():
    """Both nodes that write the round's first plan -- coding-plan on the gate
    path, plan-seed without a gate -- sit in the item's plan step, so they run
    after consult-check and can take its reason's branch decision
    (claunch-tcczr). Neither stands before the consult."""
    chart = _chart()
    assert [n.id for n in chart.nodes.values() if n.label == "plan-seed"] == ["round/item/plan-seed"]
    assert [n.id for n in chart.nodes.values() if n.label == "coding-plan"] == ["round/item/coding-plan"]
    doc = _safe_yaml(V2)
    body = doc["procedures"]["worker-round"]["body"]
    [start] = [s for s in body if isinstance(s, dict) and s.get("id") == "round-start"]
    head = [s.get("id") if isinstance(s, dict) else s for s in start["cond"][1]["else"]]
    assert "plan-open" not in head and "plan-seed" not in head


def test_every_plan_writer_is_told_to_open_this_round_first():
    """The plan-panel rule is delivered to each node that writes the plan."""
    doc = _safe_yaml(V2)
    rule = doc["rules"]["plan-panel"]
    assert {"coding-plan", "plan-seed", "implement", "investigate"} <= set(rule["deliver"])


# -- claunch-95a64: a round with no selected work location reaches medium

def _else_less_conds(node, path=""):
    """Every ``cond`` list under ``node`` that has no ``else`` branch.

    The runtime fails such a cond when no guard matches
    (``cflow2/runtime.py`` ``_en_cond``), and the failure carries the whole
    round to settle."""
    out = []
    if isinstance(node, dict):
        branches = node.get("cond")
        if isinstance(branches, list) and not any(
                isinstance(b, dict) and "else" in b for b in branches):
            out.append(f"{path}/{node.get('id', '?')}")
        for key, value in node.items():
            out += _else_less_conds(value, f"{path}/{node.get('id', key)}")
    elif isinstance(node, list):
        for value in node:
            out += _else_less_conds(value, path)
    return out


@pytest.mark.parametrize("path", sorted((WF_DIR / "v2").glob("*.yaml")),
                         ids=lambda p: p.name)
def test_no_v2_cond_lacks_an_else(path):
    doc = yaml.load(path.read_text(encoding="utf-8"), Loader=frontend._Loader)
    assert _else_less_conds(doc) == []


def _work_setup_location_cond():
    """The real cond that follows branch-setup inside work-setup."""
    doc = _tracked_yaml(V2)

    def find(node):
        if isinstance(node, dict):
            if node.get("id") == "work-setup":
                return node
            for value in node.values():
                hit = find(value)
                if hit is not None:
                    return hit
        elif isinstance(node, list):
            for value in node:
                hit = find(value)
                if hit is not None:
                    return hit
        return None

    setup = find(doc)
    [steps] = [b["else"] for b in setup["cond"] if "else" in b]
    at = steps.index("branch-setup")
    nxt = steps[at + 1]
    assert "cond" in nxt and "workspace_move.worktree" in nxt["cond"][0]["if"]
    return nxt


def test_round_without_selected_location_passes_the_location_cond(tmp_path, monkeypatch):
    body = ["branch-setup", _work_setup_location_cond(), "wrapup"]
    st, kw = _procedure_run(tmp_path, monkeypatch, body, {},
                            data={"branch_setup_path": _branch_path("new")})
    # workspace_move.worktree is null: the cond passes on, the round goes on
    assert [t["label"] for t in st["tasks"]] == ["wrapup"]
    assert st["status"] == "running"
    assert "work-setup" not in str(st.get("result") or {})


# -- a work that finished only part, or failed with commits (claunch-az237.13) --


def _doc():
    from claude_launcher.cflow2 import frontend

    return _tracked_yaml(V2)


def _salvage_item(tmp_path, monkeypatch, past_base=True):
    """The real item route with the real ``work`` (its partial outcome) and the
    real ``work-salvage``/``work-followup``; only the steps after them are
    stubs. The run stands at work, past the work-base wait."""
    import json

    from claude_launcher.cflow2 import frontend, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _tracked_yaml(V2)
    doc["body"] = [{"call": "item"}]
    doc.pop("spec", None)
    for name in ("test-skipped", "commit"):
        doc["nodes"][name] = {"prompt": name}
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    kw = {"cwd": str(tmp_path), "scope": "salvage", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = runtime.report(_one(st, "plan-seed"), "ok", {"plan_waiting": 0}, **kw)
    st = runtime.wait_tick(kw["now"], lambda cmd, cwd: (0, ""), cwd=kw["cwd"], scope=kw["scope"])
    st = _window_expire(st, kw)
    return (_past_work_base(st, kw) if past_base else st), kw


PARTIAL = {"files": ["a.py"], "summary": "half", "tried": [], "remaining": "the other half"}
SALVAGED = {"files": ["a.py"], "summary": "abc1234 then the test broke", "tried": ["x"],
            "remaining": "make the test pass"}
FOLLOWUP = {"issue": "claunch-x.1", "commits": ["abc1234"]}


def test_the_work_base_wait_records_head_with_the_gate_before_work(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _salvage_item(tmp_path, monkeypatch, past_base=False)
    [wait] = st["waits"]
    assert "work-base" in wait["node"] and not st["tasks"]
    seen = []
    st = runtime.wait_tick(kw["now"], lambda cmd, cwd: (seen.append(cmd), (0, WORK_BASE))[1],
                           cwd=kw["cwd"], scope=kw["scope"])
    assert seen and list(seen[0])[-4:] == ["claunch", "gate", "abandoned-pr", "--record-head"]
    assert [t["label"] for t in st["tasks"]] == ["work"]


def test_a_partial_work_files_a_followup_then_goes_on_to_landing(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _salvage_item(tmp_path, monkeypatch)
    st = runtime.report(_one(st, "work"), "partial", PARTIAL, **kw)
    [task] = st["tasks"]
    assert task["label"] == "work-followup"
    # the follow-up reads the remaining scope the partial carried
    assert "the other half" in task["prompt"]
    st = runtime.report(task["instance"], "ok", FOLLOWUP, **kw)
    # the committed part takes the normal path: test-decision is next
    assert st["choices"] and "test-decision" in st["choices"][0]["label"]
    assert _finish_skip(st, kw)["status"] == "done"


def test_a_failed_work_with_commits_is_salvaged_into_the_same_path(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _salvage_item(tmp_path, monkeypatch)
    st = runtime.report(_one(st, "work"), "fail", {"reason": "the test broke"}, **kw)
    [task] = st["tasks"]
    assert task["label"] == "work-salvage"
    # it counts from the recorded HEAD, not from the merge-base
    assert f"{WORK_BASE}..HEAD" in task["prompt"]
    # the original fail reason reaches the salvage verbatim (claunch-az237.13.1)
    assert "the test broke" in task["prompt"]
    st = runtime.report(task["instance"], "ok", SALVAGED, **kw)
    [task] = st["tasks"]
    assert task["label"] == "work-followup"
    assert "make the test pass" in task["prompt"]
    st = runtime.report(task["instance"], "ok", FOLLOWUP, **kw)
    assert st["choices"] and "test-decision" in st["choices"][0]["label"]


def test_a_failed_work_without_commits_still_fails(tmp_path, monkeypatch):
    """0 commits after the recorded HEAD -- even when an earlier round left
    commits on the branch (s7435, th-a4ece0) -- keeps today's fail."""
    from claude_launcher.cflow2 import runtime

    st, kw = _salvage_item(tmp_path, monkeypatch)
    st = runtime.report(_one(st, "work"), "fail", {"reason": "nothing worked"}, **kw)
    st = runtime.report(_one(st, "work-salvage"), "empty", {"count": 0}, **kw)
    # the fail propagates as before: the run ends failed, nothing lands
    assert (st["status"], st["outcome"]) == ("failed", "fail")
    labels = [e.get("label") for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])]
    assert not any(str(l or "").endswith(("work-followup", "test-skipped", "commit"))
                   for l in labels)


def test_the_salvage_never_counts_from_the_merge_base():
    """An earlier round's commits (a tests-pending draft PR, a rebased branch
    not yet landed) are not this work's: the prompt counts from the recorded
    HEAD, which it reads through the ``work_base`` reference."""
    doc = _doc()
    text = doc["nodes"]["work-salvage"]["prompt"]
    assert "${data.work_base.output}..HEAD" in text


def test_every_packaged_v2_workflow_compiles(tmp_path):
    """The partial outcome is new on improv-work-v2's returns; every caller of
    a v2 procedure must still compile (s7435, th-a4ece0)."""
    from claude_launcher.cflow2 import runtime

    folder = V2.parent
    paths = sorted(folder.glob("*.yaml"))
    assert len(paths) > 1
    for path in paths:
        runtime.load_definition(path.stem, str(tmp_path))


def test_the_abandoned_gate_stands_before_land_and_only_for_pr_landing():
    rnd = _doc()["procedures"]["worker-round"]
    text = V2.read_text(encoding="utf-8")
    at = text.index("- id: abandoned-gate")
    gate = text[at:text.index("- id: land\n", at)]
    assert "$data.landing.medium == 'pr'" in gate
    assert "probe: [claunch, gate, abandoned-pr]" in gate
    assert "poll: 30" in gate and "undecided_max: 3" in gate
    assert "abandoned-unclear" in gate
    assert "'verdict: skip'" in gate and "'verdict: confirm'" in gate
    assert gate.count("{break: batch}") == 3
    assert rnd  # the procedure is still where the gate lives


def test_the_two_abandoned_questions_go_to_a_person():
    nodes = _doc()["nodes"]
    for name in ("abandoned-confirm", "abandoned-unclear"):
        ask = nodes[name]["ask"]
        assert ask["otherwise"] == "human" and ask["on_decline"] == "abandoned"


def test_an_unhandled_partial_fails_the_run_instead_of_passing(tmp_path):
    """What a caller of improv-work-v2 gets if it does not catch partial: the
    engine ends the run failed with that outcome, it does not go on to the
    next node as if the work were done (s7435, th-a4ece0)."""
    from claude_launcher.cflow2 import frontend, runtime

    chart = frontend.compile_text(
        "cflow: 2\nname: t\nnodes:\n"
        "  t: {prompt: T, returns: {ok: {}, partial: {x: str}}}\n"
        "  u: {prompt: U}\nbody: {seq: [t, u]}\n")
    kw = {"cwd": str(tmp_path), "scope": "t", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = runtime.report(st["tasks"][0]["instance"], "partial", {"x": "y"}, **kw)
    assert (st["status"], st["outcome"]) == ("failed", "partial")


# -- the abandoned-gate walked by the engine (claunch-az237.13.1) --


def _find_step(node, sid):
    if isinstance(node, dict):
        if node.get("id") == sid:
            return node
        node = list(node.values())
    if isinstance(node, list):
        for v in node:
            hit = _find_step(v, sid)
            if hit is not None:
                return hit
    return None


def _abandoned_gate(tmp_path, monkeypatch):
    """The real abandoned-gate (its wait, its three branches and the real
    abandoned-confirm/-unclear/-skip nodes) inside a ``batch`` loop like the
    one it stands in; landing medium is set by a stub, ``land`` is a stub."""
    import copy
    import json

    from claude_launcher.cflow2 import frontend, runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _doc()
    gate = copy.deepcopy(_find_step(doc, "abandoned-gate"))
    assert gate is not None
    doc["nodes"]["set-landing"] = {"prompt": "set-landing",
                                   "returns": {"ok": {"medium": "str"}}}
    doc["nodes"]["land-stub"] = {"prompt": "land-stub"}
    doc["body"] = [{"id": "batch", "loop": {"while": "true", "max": 2, "do": [
        {"seq": ["set-landing"], "bind": "landing"},
        gate, "land-stub", {"break": "batch"}]}}]
    doc.pop("spec", None)
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    kw = {"cwd": str(tmp_path), "scope": "abandoned", "now": 1.0}
    st = runtime.start(chart, caps={}, **kw)
    st = runtime.report(_one(st, "set-landing"), "ok", {"medium": "pr"}, **kw)
    return st, kw


def _abandoned_tick(kw, now, code, out):
    from claude_launcher.cflow2 import runtime

    return runtime.wait_tick(now, lambda cmd, cwd: (code, out),
                             cwd=kw["cwd"], scope=kw["scope"])


def _task_labels(st):
    return [t["label"] for t in st["tasks"]]


def test_abandoned_gate_clean_verdict_goes_on_to_land(tmp_path, monkeypatch):
    st, kw = _abandoned_gate(tmp_path, monkeypatch)
    assert any("abandoned-check" in w["node"] for w in st["waits"])
    st = _abandoned_tick(kw, 100.0, 0, "verdict: clean\n")
    assert _task_labels(st) == ["land-stub"]


def test_abandoned_gate_skip_verdict_holds_without_landing(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _abandoned_gate(tmp_path, monkeypatch)
    st = _abandoned_tick(kw, 100.0, 0, "verdict: skip\nPR #9 head abc\n")
    [task] = st["tasks"]
    assert task["label"] == "abandoned-skip" and "PR #9 head abc" in task["prompt"]
    st = runtime.report(task["instance"], "ok", {"reason": "held"}, **kw)
    assert st["status"] == "done" and "land-stub" not in str(st.get("result"))


def _abandoned_ask(st, kw, label, decision, now):
    from claude_launcher.cflow2 import runtime

    [ask] = [a for a in st.get("asks") or [] if label in str(a["label"])]
    return runtime.approve(ask["instance"], decision=decision, reason="r",
                           **dict(kw, now=now))


def test_abandoned_gate_confirm_approved_records_override_then_lands(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _abandoned_gate(tmp_path, monkeypatch)
    st = _abandoned_tick(kw, 100.0, 0, "verdict: confirm\nPR #9\n")
    st = _abandoned_ask(st, kw, "abandoned-confirm", "approve", 101.0)
    [task] = st["tasks"]
    assert task["label"] == "abandoned-confirm"
    st = runtime.report(task["instance"], "ok", {}, **kw)
    assert _task_labels(st) == ["land-stub"]


def test_abandoned_gate_confirm_rejected_goes_to_hold(tmp_path, monkeypatch):
    st, kw = _abandoned_gate(tmp_path, monkeypatch)
    st = _abandoned_tick(kw, 100.0, 0, "verdict: confirm\nPR #9\n")
    st = _abandoned_ask(st, kw, "abandoned-confirm", "decline", 101.0)
    assert _task_labels(st) == ["abandoned-skip"]


def _undecidable(st, kw):
    # three cannot-tell readings, 30 s apart, are the wait's undecided_max
    for t in (100.0, 131.0, 162.0):
        st = _abandoned_tick(kw, t, 2, "cannot tell: gh auth\n")
    return st


def test_abandoned_gate_re_measures_before_asking(tmp_path, monkeypatch):
    st, kw = _abandoned_gate(tmp_path, monkeypatch)
    st = _abandoned_tick(kw, 100.0, 2, "cannot tell\n")
    # one cannot-tell reading is not the answer: still waiting, nobody asked
    assert st["waits"] and not st["tasks"] and not (st.get("asks") or [])
    st = _abandoned_tick(kw, 131.0, 0, "verdict: clean\n")
    assert _task_labels(st) == ["land-stub"]


def test_abandoned_gate_unclear_approved_records_unchecked_then_lands(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    st, kw = _abandoned_gate(tmp_path, monkeypatch)
    st = _undecidable(st, kw)
    st = _abandoned_ask(st, kw, "abandoned-unclear", "approve", 200.0)
    [task] = st["tasks"]
    assert task["label"] == "abandoned-unclear"
    st = runtime.report(task["instance"], "ok", {}, **kw)
    assert _task_labels(st) == ["land-stub"]


def test_abandoned_gate_unclear_rejected_leaves_a_hold_comment(tmp_path, monkeypatch):
    """A person's refusal at abandoned-unclear goes through abandoned-skip,
    so the board says why the round did not land (claunch-az237.13.1)."""
    from claude_launcher.cflow2 import runtime

    st, kw = _abandoned_gate(tmp_path, monkeypatch)
    st = _undecidable(st, kw)
    st = _abandoned_ask(st, kw, "abandoned-unclear", "decline", 200.0)
    [task] = st["tasks"]
    assert task["label"] == "abandoned-skip"
    st = runtime.report(task["instance"], "ok", {"reason": "held"}, **kw)
    assert st["status"] == "done"



def test_a_started_issue_that_intake_reported_is_claimed_without_a_choice():
    """claunch-1uvx5.4: the board issue the daemon assigned at creation, when
    intake reports it back, is claimed by the engine; any other case is the
    agent's choice as before (the else branch)."""
    doc = _safe_yaml(V2)
    route = doc["procedures"]["resolve-issue"]["body"]
    assert route["id"] == "issue-check-route"
    first = route["cond"][0]
    assert first["if"] == ("$data.inputs.issue and "
                           "$result['intake-issue'].value.issue == $data.inputs.issue")
    assert first["then"] == {"return": "ok",
                             "value": {"how": "claimed", "issue": "$data.inputs.issue"}}
    choice = route["cond"][-1]["else"]
    assert choice["id"] == "issue-check" and choice["choose"]["chooser"] == "agent"
    assert set(choice["choose"]["options"]) == {"claimed", "no-issue-wait",
                                                "no-issue-auto", "unclaimed"}


@pytest.mark.parametrize("start,reported,choice", [
    ("claunch-aaaaa", "claunch-aaaaa", False),   # the started issue: claimed
    ("claunch-aaaaa", "claunch-bbbbb", True),    # a different issue: the agent's
    ("", "claunch-bbbbb", True),                 # no start issue: the agent's
    ("claunch-aaaaa", None, True),               # nothing reported: the agent's
])
def test_the_issue_route_decides_only_the_started_issue(tmp_path, monkeypatch,
                                                       start, reported, choice):
    from claude_launcher.cflow2 import runtime

    body = ["intake-issue", {"call": "resolve-issue", "bind": "claim"}, "wrapup"]
    values = {"issue": start} if start else {}
    st, kw = _procedure_run(tmp_path, monkeypatch, body, values)
    [task] = [t for t in st["tasks"] if t["label"] == "intake-issue"]
    st = runtime.report(task["instance"], "ok", {"issue": reported, "queue": []}, **kw)
    labels = [c["label"] for c in st.get("choices") or []]
    if choice:
        assert labels == ["issue-check"], st
    else:
        assert labels == [] and [t["label"] for t in st["tasks"]] == ["wrapup"], st
        assert st["data"]["claim"] == {"how": "claimed", "issue": "claunch-aaaaa"}


def test_a_task_node_with_do_run_still_waits_for_the_agent(tmp_path, monkeypatch):
    """A task with no ``executor`` is still finished by an agent report.

    ``do: run`` executes at the node's enter, but that alone does not hand
    the node to the engine: the engine-executed form is ``executor: [engine]``
    (claunch-vrlus.1, the next test). Both properties are worth a test of
    their own -- a task that nobody marked as the engine's must keep waiting,
    or a driver would never be told to do anything.
    """
    import json
    import sys

    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "run"
    d.mkdir()
    script = d / "v.py"
    script.write_text("print('{}')\n", encoding="utf-8")
    # the paths go into a quoted expression literal, where a Windows "\t"
    # (basetemp C:\t\...) reads as a tab: they are handed over with "/"
    doc = _tracked_yaml(V2)
    doc.pop("spec", None)
    node = doc["nodes"]["pending-verdict"] if "pending-verdict" in doc["nodes"] else None
    assert node is None, "the wiring landed: rewrite this test as the zero-turn proof"
    doc["nodes"]["probe"] = {
        "title": "probe",
        "effects": ["process.run"],
        "do": [{"run": {"cmd": [f"'{Path(sys.executable).as_posix()}'", f"'{script.as_posix()}'"], "into": "v",
                         "parse": "json"}, "at": "enter"}],
        "returns": {"ok": {}},
    }
    doc["body"] = [{"seq": ["probe"]}]
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    kw = {"cwd": str(d), "scope": "probe", "now": 1.0}
    runtime.start(chart, caps={}, **kw)
    st = runtime.status(cwd=str(d), scope="probe")
    assert st["status"] == "running" and [t["label"] for t in st["tasks"]] == ["probe"], st


def test_an_engine_task_runs_its_steps_and_finishes_without_a_report(tmp_path, monkeypatch):
    """``executor: [engine]``: the engine runs the steps and nobody reports.

    This is the shape ``pending-collect`` needs (claunch-vrlus.1): a ``run``
    binds the verdict into ``data`` and a ``set`` moves the finished row,
    both at enter, and the node is done -- no entry in ``tasks``, so the
    round does not wait for a turn on the green path.
    """
    import json
    import sys

    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "run"
    d.mkdir()
    script = d / "v.py"
    script.write_text('print("{}")\n', encoding="utf-8")
    doc = {
        "cflow": 2, "name": "engine-step",
        "collections": {"rows": {"kind": "queue", "key": "k", "item": {"k": "str"},
                                 "status": {"values": ["running", "green"],
                                            "initial": "running"}}},
        "nodes": {
            "seed": {"title": "seed", "executor": ["engine"], "effects": ["state.write"],
                     "do": [{"push": {"to": "rows", "item": {"k": "'b'"}}, "at": "enter"}]},
            "verdict": {"title": "verdict", "executor": ["engine"],
                        "effects": ["process.run", "state.write"],
                        "do": [{"run": {"cmd": [f"'{Path(sys.executable).as_posix()}'", f"'{script.as_posix()}'"],
                                        "into": "v", "parse": "json"}, "at": "enter"},
                               {"set": {"in": "rows", "key": "'b'",
                                        "fields": {"status": "'green'"}}, "at": "enter"}]},
        },
        "body": [{"seq": ["seed", "verdict"]}],
    }
    chart = frontend.compile_text(json.dumps(doc), resolve_include=layers.resolver())
    kw = {"cwd": str(d), "scope": "engine", "now": 1.0}
    runtime.start(chart, caps={}, **kw)
    st = runtime.status(cwd=str(d), scope="engine")
    assert st["status"] == "done", st
    assert not st.get("tasks"), \
        "an engine task must not wait for a report: %r" % (st.get("tasks"),)
    assert st["collections"]["rows"]["items"][0]["status"] == "green"


def test_a_definition_that_runs_a_command_checks_clean():
    """A ``run`` entry names no collection; the checker used to resolve its
    missing address and every definition with the vocabulary failed
    (claunch-vrlus found it while wiring pending-collect)."""
    doc = textwrap.dedent('''
        cflow: 2
        name: t
        body:
          - {seq: [a]}
        nodes:
          a:
            title: t
            effects: [process.run]
            do:
              - run: {cmd: ["'true'"], into: v, parse: line}
                at: enter
    ''')
    findings = check.check(compile_text(doc))
    assert [f.code for f in findings if f.level == "error"] == []


def test_an_engine_task_may_not_hand_work_to_somebody_else():
    """``ask``/``verify``/child-run keys need a runner; the engine is one."""
    doc = textwrap.dedent('''
        cflow: 2
        name: t
        body:
          - {seq: [a]}
        nodes:
          a:
            title: t
            executor: [engine]
            verify: {run: "true"}
            do:
              - run: {cmd: ["'true'"], into: v, parse: line}
                at: enter
    ''')
    with pytest.raises(frontend.FrontendError) as err:
        compile_text(doc)
    assert "executor 'engine'" in str(err.value)


def test_an_engine_task_value_builds_its_result_from_data(tmp_path, monkeypatch):
    """claunch-u7zh7: ``value:`` on an engine task gives the engine-computed
    result the shape the downstream already reads (``result['<node>'].value``
    and ``bind``) -- expressions over data bound by ``do:`` at enter and over
    earlier results. Without this an engine task ends with value None."""
    import sys

    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "run"
    d.mkdir()
    script = d / "v.py"
    script.write_text('print(\'{"word": "hi"}\')\n', encoding="utf-8")
    doc = {
        "cflow": 2, "name": "engine-value",
        "data": {"seed": {"n": 7}},
        "nodes": {
            "first": {"prompt": "first", "returns": {"ok": {"word": "str"}}},
            "join": {
                "title": "join", "executor": ["engine"], "effects": ["process.run"],
                "do": [{"run": {"cmd": [f"'{Path(sys.executable).as_posix()}'",
                                        f"'{script.as_posix()}'"],
                                 "into": "v", "parse": "json"}, "at": "enter"}],
                "returns": {"ok": {"word": "str", "from_first": "str", "n": "int"}},
                "value": {"word": "$data.v.value.word",
                          "from_first": "$result['first'].value.word",
                          "n": "$data.seed.n"},
            },
            "after": {"prompt": "word=${result['join'].value.word} "
                                "n=${result['join'].value.n} joined=${data.joined.word}"},
        },
        "body": ["first", {"seq": ["join"], "bind": "joined"}, "after"],
    }
    chart = frontend.compile_text(json.dumps(doc), resolve_include=layers.resolver())
    kw = {"cwd": str(d), "scope": "ev", "now": 1.0}
    runtime.start(chart, caps={}, **kw)
    [task] = runtime.status(**kw)["tasks"]
    assert task["label"] == "first"
    st = runtime.report(task["instance"], "ok", {"word": "hello"}, **kw)
    expected = {"word": "hi", "from_first": "hello", "n": 7}
    assert [t["label"] for t in st["tasks"]] == ["after"]
    assert st["result"]["join"] == {"outcome": "ok", "value": expected}
    assert st["data"]["joined"] == expected
    assert "word=hi n=7 joined=hi" in st["tasks"][0]["prompt"]


def test_an_engine_task_value_is_checked_against_returns(tmp_path, monkeypatch):
    """A value that does not fit the declared ``returns`` fails the node the
    way a failing enter step does, and the try/catch around it catches fail."""
    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "run"
    d.mkdir()
    doc = {
        "cflow": 2, "name": "engine-value-bad",
        "nodes": {
            "bad": {"title": "bad", "executor": ["engine"],
                    "returns": {"ok": {"n": "int"}},
                    "value": {"n": "not an int"}},
            "after": {"prompt": "after"},
        },
        "body": [{"try": ["bad"], "catch": {"fail": ["after"]}}],
    }
    chart = frontend.compile_text(json.dumps(doc), resolve_include=layers.resolver())
    kw = {"cwd": str(d), "scope": "evb", "now": 1.0}
    runtime.start(chart, caps={}, **kw)
    st = runtime.status(**kw)
    assert [t["label"] for t in st["tasks"]] == ["after"], st
    res = st["result"]["bad"]
    assert res["outcome"] == "fail" and "refused" in res["value"]["reason"]
    assert "must be int" in res["value"]["reason"]


def test_an_engine_task_value_resolves_commit_fields(tmp_path, monkeypatch):
    """claunch-u7zh7.1: a commit-typed field in a value map is resolved to the
    full hash the checkout names, the way a report's value is (_check_report)."""
    import subprocess

    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "run"
    d.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=d, check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "master")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (d / "a.txt").write_text("a\n", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-q", "-m", "one")
    full = git("rev-parse", "HEAD")
    doc = {
        "cflow": 2, "name": "engine-value-commit",
        "data": {"seed": {"short": full[:10]}},
        "nodes": {
            "join": {"title": "join", "executor": ["engine"],
                     "returns": {"ok": {"tip": "commit"}},
                     "value": {"tip": "$data.seed.short"}},
            "after": {"prompt": "after"},
        },
        "body": ["join", "after"],
    }
    chart = frontend.compile_text(json.dumps(doc), resolve_include=layers.resolver())
    kw = {"cwd": str(d), "scope": "evc", "now": 1.0}
    runtime.start(chart, caps={}, **kw)
    st = runtime.status(**kw)
    assert st["result"]["join"] == {"outcome": "ok", "value": {"tip": full}}, st
    assert [t["label"] for t in st["tasks"]] == ["after"]


def test_value_is_refused_for_a_task_the_agent_reports():
    """Only an engine task's result is built by the engine; an agent task's
    value is its report."""
    doc = textwrap.dedent('''
        cflow: 2
        name: t
        body: [a]
        nodes:
          a:
            prompt: a
            value: {x: "'v'"}
    ''')
    with pytest.raises(frontend.FrontendError) as err:
        compile_text(doc)
    assert "'value' is for an engine task" in str(err.value)


# -- claunch-5l7mj: retry option and the recheck before a person ------------


def _ask_node(label):
    from claude_launcher.cflow2 import runtime

    chart = runtime.load_definition("improv-worker-v2")
    return next(n for n in chart.nodes.values() if n.label == label)


def test_landing_question_offers_request_hold_retry_with_distinct_intents():
    """The card separates the three intents: request lands, hold freezes and
    closes the round, retry re-measures and asks again. ``retry`` being an
    option name switches the engine's person-only ``retry`` control off for
    this ask; ``to-parent`` stays."""
    from claude_launcher.cflow2 import runtime

    for label in ("landing-review", "landing-review-leader"):
        node = _ask_node(label)
        opts = node.get("ask")["options"]
        names = [o["name"] for o in opts] if isinstance(opts, list) else list(opts)
        assert names == ["request", "hold", "retry"], names
        by = {o["name"]: o for o in opts} if isinstance(opts, list) else opts
        assert by["retry"]["outcome"] == "retry"
        descs = [by[n]["description"] for n in names]
        assert descs[0].startswith("착지 진행")
        assert descs[1].startswith("착지 보류")
        assert descs[2].startswith("재측정") and "통합 요청도 회차 마감도 하지 않는다" in descs[2]
        prompt = node.get("ask")["prompt"]
        assert "고를 것은 셋이고 의도가 서로 다르다" in prompt
        assert "- retry — 아직 정하지 않는다" in prompt
        rec = {"resolution": runtime.RES_HUMAN, "from": node.get("ask")["from"],
               "options": opts}
        assert runtime._ask_retry_available(rec) is False
        assert runtime._ask_names(rec, runtime.ASK_TO_PARENT) is False


def test_the_recheck_measures_both_checks_at_five_minute_intervals():
    doc = _tracked_yaml(V2)
    proc = doc["procedures"]["landing-review-ready"]
    wait = proc["body"][0]["wait"]
    assert wait["poll"] == 300 and wait["seconds"] == 720 and wait["undecided_max"] == 3
    assert [c["id"] for c in wait["checks"]] == ["target", "responders"]
    assert "claunch gate landing-target --json" in wait["checks"][0]["probe"]
    assert wait["checks"][1]["probe"] == ["claunch", "cflow2", "responders", "$CFLOW_IN_NODE"]


@pytest.mark.parametrize("target,responders,state", [
    (0, 1, "no-responders"),
    (2, 0, "target-cannot-tell"),
    (2, 1, "target-cannot-tell"),
    (0, 2, "responders-cannot-tell"),
])
def test_no_responder_or_cannot_tell_asks_only_after_two_more_measurements(
        tmp_path, monkeypatch, target, responders, state):
    """The question opens only after three measurements (entry, +300 s,
    +600 s) all failed; before that there is no question for a person to
    answer. The verdict that kept it from the leader is named in
    ``data.landing_ready`` and in the question text."""
    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _review_route(tmp_path, "independent")
    calls = []
    probe = _ready_probe(target, responders, calls)
    st = _drive_ready(tmp_path, probe, [1.5, 150.0, 301.5, 450.0])
    assert not st.get("asks"), "the question opened before the second retry"
    # nothing to answer yet: a person cannot pre-empt the recheck
    with pytest.raises(runtime.FlowError):
        runtime.approve(None, decision="request", cwd=str(tmp_path), scope="m", now=451.0)
    st = _drive_ready(tmp_path, probe, [601.5, 730.0])
    assert calls.count("target") == 3 and calls.count("responders") == 3, calls
    [ask] = st["asks"]
    assert ask["label"] == "landing-review-leader"
    data = st.get("data") or {}
    assert data["landing_ready"]["state"] == state, data.get("landing_ready")
    assert f"`{state}`" in ask["prompt"]


def test_a_leader_found_on_a_retry_is_asked_without_waiting_further(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _review_route(tmp_path, "independent")
    calls = []
    probe = _ready_probe(0, [1, 0], calls)
    st = _drive_ready(tmp_path, probe, [1.5])
    assert not st.get("asks")
    st = _drive_ready(tmp_path, probe, [301.5])
    [ask] = st["asks"]
    assert (st.get("data") or {})["landing_ready"]["state"] == "ready"
    assert calls.count("responders") == 2


def test_a_retry_answer_rechecks_and_asks_the_same_question_again(tmp_path, monkeypatch):
    from claude_launcher.cflow2 import runtime

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _review_route(tmp_path, "independent")
    calls = []
    probe = _ready_probe(0, 0, calls)
    st = _drive_ready(tmp_path, probe, [1.5])
    [ask] = st["asks"]
    runtime.approve(None, decision="retry", reason="daemon restarted",
                    cwd=str(tmp_path), scope="m", now=2.0)
    st = runtime.status(cwd=str(tmp_path), scope="m", now=2.0, tick=False)
    assert st["status"] == "running" and not st.get("asks"), st.get("outcome")
    st = _drive_ready(tmp_path, probe, [2.5])
    [again] = st["asks"]
    assert again["label"] == "landing-review-leader"
    assert calls.count("responders") == 2
    runtime.approve(None, decision="request", cwd=str(tmp_path), scope="m", now=3.0)
    st = runtime.status(cwd=str(tmp_path), scope="m", now=3.0, tick=False)
    assert [t["label"] for t in st["tasks"]] == ["after"], st["tasks"]


def test_to_parent_still_hands_the_landing_question_over(tmp_path, monkeypatch):
    """The person's ``to-parent`` control is untouched by the new option:
    once the question fell to a person (no leader after the recheck), the
    card still offers it and it asks the driver's parent directly."""
    from claude_launcher.cflow2 import asks, runtime
    from claude_launcher.cflow2.store import RunStore

    class NoOne:
        mesh = "m"
        unreadable = False
        problem = ""
        wired = None

        def eligible(self, cand):
            return []

        def match(self, cand, **kw):
            return [], "nobody holds the role"

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    _review_route(tmp_path, "independent", driver="w1", driver_parent="boss")
    st = _drive_ready(tmp_path, _ready_probe(0, 1), [1.5, 301.5, 601.5, 730.0])
    assert st["data"]["landing_ready"]["state"] == "no-responders"

    def rec():
        return next(iter((RunStore(str(tmp_path), "m").load_state().get("asks")
                          or {}).values()))

    plan = asks.plan_route(rec(), NoOne(), parent="boss")
    runtime.ask_apply_route([plan], cwd=str(tmp_path), scope="m", now=731.0)
    assert rec()["resolution"] == runtime.RES_HUMAN
    card = runtime.status(cwd=str(tmp_path), scope="m", now=732.0, tick=False)["asks"][0]
    assert card["to_parent"] == "boss"
    assert "--option to-parent" in card["how"]
    out = runtime.approve(None, decision=runtime.ASK_TO_PARENT, reason="you know it",
                          caller=runtime.CALLER_USER, by="user",
                          cwd=str(tmp_path), scope="m", now=733.0)
    assert out["answered"]["decision"] == runtime.ASK_TO_PARENT
    plan = asks.plan_route(rec(), NoOne(), parent="boss")
    assert plan["direct"] == "parent"
    assert plan["asked"] == [{"session": "boss", "handle": "boss"}]
