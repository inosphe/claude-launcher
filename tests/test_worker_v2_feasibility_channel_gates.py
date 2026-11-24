"""Two pre-flight gates in ``improv-worker-v2`` (claunch-101wi).

1. **feasibility** -- before the round's items (and so before the coding
   approval gate), the agent judges whether doing the work is justified.
   ``justified`` goes on with no person in the way; ``unjustified`` stands a
   human approve/decline gate (``feasibility-gate``). A decline ends the
   round with no code change: ``feasibility-hold`` leaves a ``HOLD:`` and the
   batch loop is left for wrapup.
2. **landing-channel** -- right before the request that ``await-landing``
   waits on, the agent checks that a mesh channel to the request's receiver
   exists. The missing channel used to surface only after the await loop
   (25 nudges, ten minutes apart) ran out. ``no-channel`` asks the same
   question as "no landing target" (``landing-target-gate`` with ``cause:
   no-channel``, claunch-0poel) -- the human-only approve/decline gate it used
   to stand (``landing-channel-gate``) is gone. retry and merge-by-agent run
   ``submit`` again (the channel check stands again, or the round self-merges);
   the other answers end ``land`` before ``integration-request``, so the board
   is not moved to ``in_review``.

The runtime tests run the real nodes from the canon with their surroundings
stubbed, the pattern ``tests/test_cflow2_improv_worker.py`` uses for
``items-pass`` and the coding gate.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc() -> dict:
    return yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)


def _find(tree: Any, step_id: str) -> Any:
    """The mapping under ``tree`` whose ``id`` is ``step_id`` (depth first)."""
    if isinstance(tree, dict):
        if tree.get("id") == step_id:
            return tree
        tree = list(tree.values())
    if isinstance(tree, list):
        for sub in tree:
            got = _find(sub, step_id)
            if got is not None:
                return got
    return None


def _labels(st, key="tasks"):
    return [x["label"].split("/")[-1] for x in st[key]]


@pytest.fixture
def kw(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    return {"cwd": str(tmp_path), "scope": "gates"}


# --------------------------------------------------------------------------- #
# structure
# --------------------------------------------------------------------------- #
def test_feasibility_opens_the_batch_before_the_items():
    """Before items-pass, so before the item's coding-approval-check."""
    # the batch is the work round's body (claunch-5h24e.2: round-body's else)
    rbody = [n for n in _doc()["procedures"]["worker-round"]["body"]
             if isinstance(n, dict) and n.get("id") == "round-body"][0]
    [batch] = [s for s in rbody["cond"][-1]["else"] if s.get("id") == "batch"]
    steps = batch["loop"]["do"]["try"]
    ids = [s.get("id") if isinstance(s, dict) else s for s in steps]
    assert ids.index("feasibility") + 1 == ids.index("items-pass")


def test_landing_channel_stands_right_before_the_request():
    submit = _find(_doc()["procedures"]["land"]["body"], "submit")
    seq = submit["loop"]["do"]
    ids = [s.get("id") if isinstance(s, dict) else s for s in seq]
    # claunch-ary2g: request-cycle wraps the validation loop and await, so
    # the leader's remeasure re-enters it without reopening the review
    assert ids.index("landing-channel") + 1 == ids.index("request-cycle")
    cycle = _find(seq, "request-cycle")["loop"]["do"]
    inner = [s.get("id") if isinstance(s, dict) else s for s in cycle]
    assert inner == ["integration-validation-loop", "await"]
    validation = _find(seq, "integration-validation-loop")
    attempts = validation["loop"]["do"]
    assert any(isinstance(step, dict) and step.get("try") == ["integration-request"]
               for step in attempts)


@pytest.mark.parametrize("label,decline", [("feasibility-gate", "infeasible")])
def test_the_feasibility_gate_is_a_human_approval_with_no_timeout(label, decline):
    ask = _doc()["nodes"][label]["ask"]
    assert ask["otherwise"] == "human"
    assert "from" not in ask and "timeout" not in ask and "options" not in ask
    assert ask["urgent"] is True
    assert ask["on_decline"] == decline


@pytest.mark.parametrize("label,options", [("feasibility-check", ["justified", "unjustified"]),
                                           ("landing-channel",
                                            ["connected", "join-mesh", "no-channel"])])
def test_the_self_judgement_is_the_agents_with_a_reason(label, options):
    chart = layers.load("improv-worker-v2")
    [node] = [n for n in chart.nodes.values() if n.label == label]
    assert node.type == "choose" and node.get("chooser") == "agent"
    assert node.get("require_reason") is True
    assert [o["name"] for o in node.get("options")] == options


def test_the_channel_check_names_its_commands():
    prompt = " ".join(_find(_doc()["procedures"]["land"]["body"],
                            "landing-channel")["choose"]["prompt"].split())
    for anchor in ("claunch gate landing-target --json", "claunch mesh members",
                   "connected pairs"):
        assert anchor in prompt
    # the fix the old channel gate named now sits in the question's retry option
    gate = " ".join(_gate_topic().split())
    assert "claunch mesh connect" in gate and "claunch mesh wire-requests" in gate


def _gate_topic() -> str:
    gate = _doc()["procedures"]["landing-target-gate"]["body"]
    return _find(gate, "landing-target-choice")["try"]["with"]["topic"]


# The shape of `claunch mesh members` output: handle, role, <daemon>/<session>,
# then "connected pairs" lines between handles. Here both handles differ from
# their session names, as s511-rev (session s523) does on the live mesh.
_ROSTER = """\
lead-x           leader     shared-daemon-main/s29       [busy]
w-feas           worker     shared-daemon-main/s5959     [busy]
other            worker     shared-daemon-main/s77       [idle]
connected pairs (2):
  lead-x <-> w-feas
  other <-> w-feas
"""


def _examples(prompt: str) -> tuple[str, str]:
    """The awk (handle lookup) and grep (edge) examples in the channel check."""
    flat = " ".join(prompt.split())
    awk = flat.split("claunch mesh members <메시> | awk ")[1].split("`")[0]
    grep = flat.split("claunch mesh members <메시> | grep -E ")[1].split("`")[0]
    return awk, grep


@pytest.mark.skipif(not (shutil.which("awk") and shutil.which("grep")),
                    reason="needs awk and grep")
def test_the_channel_check_maps_sessions_to_handles(tmp_path):
    """owner and $CLAUNCH_SESSION are session names; pairs are handles.

    Grepping pairs for session names finds nothing when a handle differs,
    so a real edge would read as no-channel and stand a person needlessly.
    """
    prompt = _find(_doc()["procedures"]["land"]["body"],
                   "landing-channel")["choose"]["prompt"]
    awk, grep = _examples(prompt)
    roster = tmp_path / "roster.txt"
    roster.write_text(_ROSTER, encoding="utf-8")

    def sh(cmd):
        return subprocess.run(["bash", "-c", f"cat {roster} | {cmd}"],
                              capture_output=True, text=True).stdout.strip()

    handles = {s: sh("awk " + awk.replace("<세션 이름>", s)) for s in ("s29", "s5959")}
    assert handles == {"s29": "lead-x", "s5959": "w-feas"}
    edge = grep.replace("<내 핸들>", handles["s5959"]).replace("<수신자 핸들>", handles["s29"])
    assert sh("grep -E " + edge) == "lead-x <-> w-feas"
    # the same pattern filled with session names finds no edge
    by_name = grep.replace("<내 핸들>", "s5959").replace("<수신자 핸들>", "s29")
    assert sh("grep -E " + by_name) == ""
    # the fix command the question names speaks handles too
    assert "<이 세션의 핸들> <수신자의 핸들>" in " ".join(_gate_topic().split())


@pytest.mark.parametrize("prefix", ["NO LANDING TARGET:", "NO LANDING CHANNEL:"])
def test_the_evidence_markers_are_not_brake_markers(prefix):
    """landing's fourth check greps BLOCKED / HOLD / CHANGES REQUESTED."""
    prompt = _doc()["nodes"]["landing-target-evidence"]["prompt"]
    marker = next(line.strip() for line in prompt.splitlines()
                  if line.strip().startswith(prefix))
    for brake in ("BLOCKED", "HOLD", "CHANGES REQUESTED"):
        assert brake not in marker


# --------------------------------------------------------------------------- #
# feasibility at runtime
# --------------------------------------------------------------------------- #
def _feasibility_run(kw, rework=False, sim=None):
    doc = _doc()
    feas = _find(doc["procedures"]["worker-round"]["body"], "feasibility")
    flow = {
        "cflow": 2, "name": "feasibility-gate-run",
        "data": {"land_out": {"rework": True} if rework else {},
                 "claim": {"issue": "X-1", "how": "claimed"},
                 "sim": sim or {"sim_id": None, "findings": None, "limits": []}},
        "nodes": {
            "feasibility-gate": doc["nodes"]["feasibility-gate"],
            "feasibility-hold": doc["nodes"]["feasibility-hold"],
            "items": {"prompt": "items"},
            "wrapup": {"prompt": "wrapup"},
        },
        "procedures": {
            "worker-round": {
                "params": {"mode": {"type": "str", "default": "full"}},
                "body": [{"id": "batch", "loop": {"while": "true", "max": 3, "do": {
                    "try": [feas, "items", {"break": "batch"}],
                    "catch": {"held": {"break": "batch"}}}}},
                    "wrapup"],
            },
        },
        "body": [{"call": "worker-round"}],
    }
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    return runtime.start(chart, caps={}, **kw)


def test_justified_goes_on_without_a_person(kw):
    st = _feasibility_run(kw)
    assert _labels(st, "choices") == ["feasibility-check"]
    with pytest.raises(runtime.FlowError, match="requires a reason"):
        runtime.select(st["choices"][0]["instance"], "justified", **kw)
    st = runtime.select(st["choices"][0]["instance"], "justified",
                        reason="1-5 all true", **kw)
    assert _labels(st) == ["items"] and not st.get("asks")


def test_unjustified_then_approved_records_and_goes_on(kw):
    st = _feasibility_run(kw)
    st = runtime.select(st["choices"][0]["instance"], "unjustified",
                        reason="2: already on master", **kw)
    assert not st["tasks"]
    [ask] = st["asks"]
    assert ask["label"].endswith("feasibility-gate")
    assert ask["urgent"] is True and ask["resolution"] == "human"
    assert "X-1" in ask["prompt"]
    with pytest.raises(runtime.FlowError):
        runtime.approve(None, caller="agent", **kw)
    # time alone does not release it
    assert runtime.status(**kw, now=time.time() + 10 ** 6)["asks"]
    runtime.approve(None, reason="go anyway", **kw)
    st = runtime.status(**kw)
    assert _labels(st) == ["feasibility-gate"]
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _labels(st) == ["items"]


def test_unjustified_then_declined_holds_and_skips_the_items(kw):
    st = _feasibility_run(kw)
    st = runtime.select(st["choices"][0]["instance"], "unjustified",
                        reason="4: needs a daemon restart", **kw)
    runtime.approve(None, decline=True, reason="not worth it", **kw)
    st = runtime.status(**kw)
    assert _labels(st) == ["feasibility-hold"]
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"reason": "not worth it"}, **kw)
    assert _labels(st) == ["wrapup"]


def test_a_rework_pass_does_not_judge_again(kw):
    st = _feasibility_run(kw, rework=True)
    assert not st["choices"] and _labels(st) == ["items"]


def test_a_sim_recheck_rework_pass_does_not_judge_again(kw):
    """sim-gate's rework binds data.sim (with a reason) and leaves land_out."""
    st = _feasibility_run(kw, sim={"reason": "rule R2 missed", "sim_id": "sim-1",
                                   "findings": "open", "limits": []})
    assert not st["choices"] and _labels(st) == ["items"]




# --------------------------------------------------------------------------- #
# landing-channel: no channel asks the "no landing target" question
# (claunch-0poel, user decision th-0fcb26 m-be5e5368)
# --------------------------------------------------------------------------- #
def _all_text(tree: Any) -> str:
    return yaml.safe_dump(tree, allow_unicode=True)


def test_the_human_only_channel_gate_is_gone():
    doc = _doc()
    assert "landing-channel-gate" not in doc["nodes"]
    text = V2.read_text(encoding="utf-8")
    assert "no-channel-declined" not in text
    assert "try: [landing-channel-gate]" not in text


def test_no_channel_calls_the_no_target_question_then_reruns_submit():
    """The same two-node pair as the no-target branch, then submit again:
    a retry re-measures the channel, a merge-by-agent reaches self-merge-route."""
    channel = _find(_doc()["procedures"]["land"]["body"], "landing-channel")
    branch = channel["choose"]["options"]["no-channel"]["then"]
    ask, arm, again = branch["seq"]
    assert ask["call"] == "landing-target-gate" and ask["bind"] == "landing_route"
    assert ask["with"]["cause"] == "no-channel"
    assert arm["call"] == "self-merge-arm" and arm["bind"] == "self_merge"
    assert arm["with"]["armed"] == "$data.landing_route.self_merge"
    assert again == {"continue": "submit"}
    # the no-target branch asks the same procedure, with the default cause
    no_target = _find(_doc()["procedures"]["land"]["body"], "landing-target-ask")
    assert no_target["call"] == "landing-target-gate"
    assert "cause" not in no_target.get("with", {})
    params = _doc()["procedures"]["landing-target-gate"]["params"]
    assert params["cause"]["default"] == "no-target"


def test_the_question_names_both_cases():
    topic = " ".join(_gate_topic().split())
    assert "「수신자가 없음」" in topic
    assert "「수신자는 있으나 메시 간선이 없음」" in topic
    evidence = " ".join(_doc()["nodes"]["landing-target-evidence"]["prompt"].split())
    assert "${params.cause}" in evidence
    assert "claunch gate landing-target --connect --json" in evidence
    # an exit 0 with no edge still asks: the evidence does not short-circuit
    assert "1의 exit가 0이어도 이 경우는 질문이 선다" in evidence


def test_self_merge_hands_back_only_when_the_receiver_is_reachable():
    """With a receiver but no edge, ``target`` would go back to the channel
    check, ask again, and a parent answering merge-by-agent would loop with
    no person (claunch-0poel). target needs exit 0 and channel.connected."""
    prep = " ".join(_doc()["nodes"]["self-merge-prepare"]["prompt"].split())
    assert "claunch gate landing-target --connect --json" in prep
    assert "종료 코드 0이고 `channel.connected`가 참이면" in prep
    assert "`channel.connected`가 거짓이면" in prep and "target이 아니다" in prep


def _stub(prompt, returns):
    return {"prompt": prompt, "returns": returns}


def _channel_run(kw):
    doc = _doc()
    channel = _find(doc["procedures"]["land"]["body"], "landing-channel")
    gate_returns = {"ok": {"decision": "str", "reason": "str", "self_merge": "bool?"},
                    "blocked": {"reason": "str", "decision": "str?"},
                    "held": {"reason": "str", "rework": "bool", "decision": "str?"}}
    flow = {
        "cflow": 2, "name": "landing-channel-run",
        "inputs": {"relation": {"type": "string", "default": "independent"}},
        "data": {"self_merge": {"armed": False, "reason": None},
                 "landing_route": {"decision": None, "reason": None},
                 "claim": {"issue": "X-1"}},
        "nodes": {
            "landing-channel-join-gate": doc["nodes"]["landing-channel-join-gate"],
            "landing-channel-join-open": doc["nodes"]["landing-channel-join-open"],
            "gate-asked": _stub("gate asked: cause ${params.cause}", gate_returns),
            "self-merge-run": _stub("self merge", {"ok": {}}),
            "integration-request": _stub("integration-request", {"ok": {}}),
            "after-landed": {"prompt": "after-landed"},
            "after-blocked": {"prompt": "after-blocked"},
            "after-held": {"prompt": "after-held"},
        },
        "procedures": {
            "self-merge-arm": doc["procedures"]["self-merge-arm"],
            "landing-target-gate": {
                "params": {"relation": {"type": "str", "default": ""},
                           "cause": {"type": "str", "default": "no-target"}},
                "returns": gate_returns,
                "body": ["gate-asked",
                         {"return": "ok",
                          "value": {"decision": "$result['gate-asked'].value.decision",
                                    "reason": "$result['gate-asked'].value.reason",
                                    "self_merge": "$result['gate-asked'].value.self_merge"}}]},
            "land": {
                "returns": {"landed": {"merge": "str"}, "blocked": {"reason": "str"},
                            "held": {"reason": "str", "rework": "bool"}},
                "body": [{"id": "submit", "loop": {"while": "true", "max": 5, "do": [
                    {"id": "self-merge-route", "cond": [
                        {"if": "$data.self_merge.armed == true",
                         "then": {"seq": ["self-merge-run",
                                          {"return": "landed", "value": {"merge": "self"}}]}},
                        {"else": []}]},
                    channel, "integration-request",
                    {"return": "landed", "value": {"merge": "abc"}}]}}],
            },
        },
        "body": [{"try": [{"call": "land"}],
                  "catch": {"landed": "after-landed", "blocked": "after-blocked",
                            "held": "after-held"}}],
    }
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False),
                                  resolve_include=layers.resolver(kw["cwd"]))
    return runtime.start(chart, caps={}, **kw)


def _no_channel(kw, st, why="owner s29, no edge s29 <-> w-1"):
    assert _labels(st, "choices") == ["landing-channel"]
    st = runtime.select(st["choices"][0]["instance"], "no-channel", reason=why, **kw)
    assert _labels(st) == ["gate-asked"] and not st.get("asks")
    assert "cause no-channel" in st["tasks"][0]["prompt"]
    return st


def test_connected_goes_to_the_request(kw):
    st = _channel_run(kw)
    st = runtime.select(st["choices"][0]["instance"], "connected",
                        reason="lead-x <-> w-1 in mesh claunch", **kw)
    assert _labels(st) == ["integration-request"] and not st.get("asks")


def test_no_channel_then_retry_checks_the_channel_again(kw):
    """(a)+(b): exit 0 with no edge asks; retry re-runs submit, the channel
    check stands again, and once the edge is there the request goes."""
    st = _no_channel(kw, _channel_run(kw))
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"decision": "retry", "reason": "edge opened", "self_merge": False}, **kw)
    assert _labels(st, "choices") == ["landing-channel"] and not st["tasks"]
    st = runtime.select(st["choices"][0]["instance"], "connected",
                        reason="lead-x <-> w-1 now", **kw)
    assert _labels(st) == ["integration-request"]


def test_no_channel_then_merge_by_agent_self_merges_without_asking_again(kw):
    """(d): merge-by-agent arms the round and the next pass self-merges; the
    channel check and the question do not stand again."""
    st = _no_channel(kw, _channel_run(kw))
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"decision": "merge-by-agent", "reason": "parent picked",
                         "self_merge": True}, **kw)
    assert _labels(st) == ["self-merge-run"] and not st["choices"]
    st = runtime.report(st["tasks"][0]["instance"], "ok", {}, **kw)
    assert _labels(st) == ["after-landed"]


@pytest.mark.parametrize("outcome,value,after", [
    ("blocked", {"reason": "person merges", "decision": "merge-by-person"}, "after-blocked"),
    ("held", {"reason": "frozen", "rework": False, "decision": "freeze-and-close"}, "after-held"),
])
def test_no_channel_then_a_closing_answer_ends_land_before_the_request(kw, outcome, value, after):
    st = _no_channel(kw, _channel_run(kw))
    st = runtime.report(st["tasks"][0]["instance"], outcome, value, **kw)
    assert _labels(st) == [after]


# --------------------------------------------------------------------------- #
# landing-channel: the receiver is only in another mesh (gds6-l9uv)
# --------------------------------------------------------------------------- #
def _join_mesh(kw, st=None):
    st = st or _channel_run(kw)
    st = runtime.select(st["choices"][0]["instance"], "join-mesh",
                        reason="owner s29; channel.join claunch", **kw)
    [ask] = st["asks"]
    assert ask["label"].endswith("landing-channel-join-gate")
    assert ask["urgent"] is True and ask["resolution"] == "human"
    assert {o["name"] for o in ask["options"]} == {"approve", "reject"}
    return st


def test_the_join_gate_is_a_person_s_with_a_five_minute_default_approve():
    """The user's words (th-58a683 m-659e1d62): a gate a person can confirm,
    five minutes, approve on timeout."""
    doc = _doc()
    branch = _find(doc["procedures"]["land"]["body"],
                   "landing-channel")["choose"]["options"]["join-mesh"]["then"]
    deadline = branch["try"][0]
    assert deadline["timeout"]["seconds"] == 300
    assert deadline["timeout"]["do"] == ["landing-channel-join-gate"]
    assert deadline["timeout"]["else"] == []
    assert branch["try"][1] == "landing-channel-join-open"
    gate = doc["nodes"]["landing-channel-join-gate"]["ask"]
    assert gate["otherwise"] == "human" and "from" not in gate
    assert "300초 안에 답하지 않으면 approve와 같이 진행한다" in gate["prompt"]
    open_prompt = " ".join(doc["nodes"]["landing-channel-join-open"]["prompt"].split())
    assert "claunch gate landing-target --connect --join --json" in open_prompt


def test_join_approved_opens_the_channel_then_requests(kw):
    _join_mesh(kw)
    runtime.approve(None, decision="approve", reason="ok", **kw)
    st = runtime.status(**kw)
    assert _labels(st) == ["landing-channel-join-open"]
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"receiver": "s29", "mesh": "claunch",
                         "channel": "connected (joined) w-1 <-> s29"}, **kw)
    assert _labels(st) == ["integration-request"] and not st.get("asks")


def test_nobody_answering_in_five_minutes_is_approve(kw):
    _join_mesh(kw)
    st = runtime.status(**kw, now=time.time() + 301)
    assert not st.get("asks")
    assert _labels(st) == ["landing-channel-join-open"]


def test_join_rejected_asks_the_no_target_question(kw):
    _join_mesh(kw)
    runtime.approve(None, decision="reject", reason="not that mesh", **kw)
    st = runtime.status(**kw)
    assert _labels(st) == ["gate-asked"] and not st.get("asks")
    assert "cause no-channel" in st["tasks"][0]["prompt"]


def test_a_failed_join_asks_the_no_target_question(kw):
    _join_mesh(kw)
    st = runtime.status(**kw, now=time.time() + 301)
    st = runtime.report(st["tasks"][0]["instance"], "no-join",
                        {"reason": "joining mesh 'claunch' failed"}, **kw)
    assert _labels(st) == ["gate-asked"]
    assert "cause no-channel" in st["tasks"][0]["prompt"]
