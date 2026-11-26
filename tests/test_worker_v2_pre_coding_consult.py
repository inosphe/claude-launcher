"""The pre-coding consultation stage in ``improv-worker-v2`` (claunch-xpnae).

s6383 carried a user's question through the round's items and into the coding
approval gate; the person rejected that gate and forced the run to wrapup.
The round now judges the request right after the issue is claimed:
``consult-check`` is the agent's own gate, and ``consult`` stands no person in
the way — it opens ``pre-coding-consult-hold``, which answers the question,
creates no branch, changes nothing in the repository, and keeps the task open
until the user's next message. A work instruction reported from the hold
continues the round into the branch setup and the coding gate.

claunch-tcczr (th-8d1c24) narrowed the judgement: ``work`` is the default, a
choice the user must make goes into the plan as a decision (plan-wait holds
work for it), and ``consult`` is kept for two cases only — the user said to
discuss without working, or no target can be named at all. The hold answers
in the user's thread, since a terminal answer raises no dashboard notice.

The runtime tests run the real node from the canon with its surroundings
stubbed, the pattern ``tests/test_worker_v2_feasibility_channel_gates.py``
uses for ``feasibility`` and the landing channel.
"""

from __future__ import annotations

import json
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
    return {"cwd": str(tmp_path), "scope": "consult"}


# --------------------------------------------------------------------------- #
# structure
# --------------------------------------------------------------------------- #
def test_the_consult_stage_stands_after_the_claim_and_before_the_branch():
    """After resolve-issue (the issue is known) and before workspace, branch
    setup, items and land — so a consultation creates no branch and no code."""
    body = _doc()["procedures"]["worker-round"]["body"]
    # by id: the round opens with round-blocked-reset (claunch-k3p0g)
    byid = {s.get("id"): s for s in body if isinstance(s, dict)}
    steps = byid["round-start"]["cond"][1]["else"]
    ids = [s.get("id") if isinstance(s, dict) else s for s in steps]
    assert ids.index("pre-coding-consult") == ids.index("resolve") + 1
    # the round kind (claunch-5h24e.1) is decided after the consult, and the
    # work round's setup (workspace, branch) stands after it
    assert ids.index("pre-coding-consult") < ids.index("round-kind") < ids.index("work-setup")
    setup = steps[ids.index("work-setup")]["cond"][1]["else"]
    sids = [s.get("id") if isinstance(s, dict) else s for s in setup]
    # the workspace call stands inside the retry loop ``workspace-attempts``
    # (claunch-95a64 follow-up: 1d7cbc3a8), before the branch is set up
    assert "workspace-attempts" in sids and "branch-setup" in sids
    assert sids.index("workspace-attempts") < sids.index("branch-setup")
    attempts = setup[sids.index("workspace-attempts")]["loop"]["do"]["try"]
    assert {"call": "workspace"} in attempts
    # the batch (feasibility, items, land) is the work round's body
    [b] = [s for s in byid["round-body"]["cond"][-1]["else"] if s.get("id") == "batch"]
    batch = [s.get("id") if isinstance(s, dict) else s for s in b["loop"]["do"]["try"]]
    assert "feasibility" in batch and "items-pass" in batch and "land" in batch


def test_the_judgement_is_the_agents_with_a_reason():
    chart = layers.load("improv-worker-v2")
    [node] = [n for n in chart.nodes.values() if n.label == "consult-check"]
    assert node.type == "choose" and node.get("chooser") == "agent"
    assert node.get("require_reason") is True
    assert [o["name"] for o in node.get("options")] == ["work", "consult"]


def test_consult_stands_no_person_in_the_way():
    """A consult is a hold, not a question: no ask anywhere in the branch."""
    doc = _doc()
    for name in ("consult-check", "pre-coding-consult-hold"):
        assert "ask" not in doc["nodes"].get(name, {})
    options = _find(doc["procedures"]["worker-round"]["body"], "consult-check")["choose"]["options"]
    assert options["consult"]["then"] == ["pre-coding-consult-hold"]


def test_the_hold_task_moves_nothing_in_the_repository():
    hold = _doc()["nodes"]["pre-coding-consult-hold"]
    chart = layers.load("improv-worker-v2")
    [node] = [n for n in chart.nodes.values() if n.label == "pre-coding-consult-hold"]
    assert node.type == "task"
    effects = hold.get("effects") or []
    assert "fs.write" not in effects
    assert not [e for e in effects if e.startswith("git")]
    assert list(hold["returns"]["ok"]) == ["work"]


def test_the_hold_tells_the_user_in_a_thread():
    hold = _doc()["nodes"]["pre-coding-consult-hold"]
    assert "thread.write" in hold["effects"]


# --------------------------------------------------------------------------- #
# the stage at runtime
# --------------------------------------------------------------------------- #
def _consult_run(kw, mode="full"):
    doc = _doc()
    stage = _find(doc["procedures"]["worker-round"]["body"], "pre-coding-consult")
    flow = {
        "cflow": 2, "name": "pre-coding-consult-run",
        "data": {"claim": {"issue": "X-1", "how": "claimed"}},
        "nodes": {
            "pre-coding-consult-hold": doc["nodes"]["pre-coding-consult-hold"],
            "after": {"prompt": "after"},
        },
        "procedures": {
            "worker-round": {
                "params": {"mode": {"type": "str", "default": mode}},
                "body": [[stage, "after"]],
            },
        },
        "body": [{"call": "worker-round"}],
    }
    chart = frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    return runtime.start(chart, caps={}, **kw)


def test_work_goes_on_without_a_person(kw):
    st = _consult_run(kw)
    assert _labels(st, "choices") == ["consult-check"]
    with pytest.raises(runtime.FlowError, match="requires a reason"):
        runtime.select(st["choices"][0]["instance"], "work", **kw)
    st = runtime.select(st["choices"][0]["instance"], "work",
                        reason="사용자가 파일 수정을 지시했다", **kw)
    assert _labels(st) == ["after"] and not st.get("asks")


def test_consult_holds_without_asking_and_without_the_next_step(kw):
    st = _consult_run(kw)
    st = runtime.select(st["choices"][0]["instance"], "consult",
                        reason="질문 형태이고 바꿀 대상이 없다", **kw)
    assert _labels(st) == ["pre-coding-consult-hold"]
    assert not st.get("asks") and not st.get("choices")
    # no timeout releases the hold: it stays until the person speaks again
    later = runtime.status(**{**kw, "now": time.time() + 10 ** 6})
    assert _labels(later) == ["pre-coding-consult-hold"] and not later.get("asks")


def test_a_work_instruction_from_the_hold_continues_the_round(kw):
    st = _consult_run(kw)
    st = runtime.select(st["choices"][0]["instance"], "consult",
                        reason="확인 요청", **kw)
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"work": "X를 Y로 바꾼다"}, **kw)
    assert _labels(st) == ["after"] and not st.get("asks")


@pytest.mark.parametrize("mode", ["land-only", "stack-only"])
def test_a_round_without_coding_does_not_judge(kw, mode):
    st = _consult_run(kw, mode=mode)
    assert not st["choices"] and _labels(st) == ["after"]
