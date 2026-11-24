"""already-merged: a round whose commits are already in the target lands
without a person.

claunch-yzwut.2 (user instruction, thread th-e4c394). When a round's commits
reached the integration target by another route (a person merged the PR,
another branch carried them), ``land``'s ``landing`` sees delta 0 and
escalates, and the question ends in front of a person -- who picks
``merge-by-person`` or ``hold`` every time. ``already-merged`` sits right
before ``landing`` and lets an agent decide that one case: the driver, or its
parent worker through ``flow_select`` on the child's scope. Every other gate
stays a person's.

The drive below runs the real ``already-merged`` node from the packaged file
inside the smallest ``land`` that has its shape. ``confirm-landed`` (a daemon
probe in the real file) and ``landing`` (whose own behaviour other modules
pin) are stand-ins.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc() -> Dict[str, Any]:
    return yaml.safe_load(V2.read_text(encoding="utf-8"))


def _land_body(doc: Dict[str, Any]) -> List[Any]:
    return doc["procedures"]["land"]["body"]


def _node(body: List[Any], node_id: str) -> Dict[str, Any]:
    for item in body:
        if isinstance(item, dict) and item.get("id") == node_id:
            return item
    raise AssertionError(f"land lost {node_id}")


def _stub(title: str, returns: Dict[str, Any]) -> Dict[str, Any]:
    return {"title": title, "prompt": title, "done_when": title,
            "returns": returns, "effects": []}


def _chart(tmp_path):
    doc = _doc()
    gate = _node(_land_body(doc), "already-merged")
    nodes = {
        "branch-setup": _stub("branch setup", {"ok": {"base_hash": "str"}}),
        "landed": _stub("landed", {"ok": {"tip": "str", "merge": "str", "target": "str"}}),
        "landing-stand-in": _stub("landing", {"ok": {}}),
    }
    flow = {
        "cflow": 2, "name": "already-merged-drive",
        "data": {"landing": {"medium": "pr", "remote": "origin", "repo": "h/o/r",
                             "base": "master", "pr_url": None, "pr_number": None}},
        "procedures": {
            "confirm-landed": {"body": ["landed"]},
            # the real procedure: the landed branch writes the final status
            # into ``data.landing`` right after the check (claunch-ijkge.4.1.1)
            "landing-status": doc["procedures"]["landing-status"],
            "land": {
                "returns": doc["procedures"]["land"]["returns"],
                "body": [gate, "landing-stand-in",
                         {"return": "blocked", "value": {"reason": "went on to landing"}}],
            },
        },
        "nodes": nodes,
        "body": ["branch-setup", {"id": "land-call", "call": "land", "bind": "land_out"}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _drive(tmp_path, monkeypatch, option: str, *, parent: bool = False):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_chart(tmp_path), caps={}, driver="w1",
                       driver_parent="p1" if parent else "", **kw)
    path: List[str] = []
    for _ in range(20):
        if st.get("choices"):
            choice = st["choices"][0]
            path.append(choice["label"])
            if parent:
                st = runtime.select(choice["instance"], option, "measured", by="p1",
                                    caller=runtime.CALLER_PARENT, **kw)
            else:
                st = runtime.select(choice["instance"], option, "measured", **kw)
            continue
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        value: Dict[str, Any] = {}
        if label == "branch-setup":
            value = {"base_hash": "b0"}
        elif label == "landed":
            value = {"tip": "b1", "merge": "m1", "target": "origin/master"}
        st = runtime.report(task["instance"], "ok", value, **kw)
    return path, runtime.status(**kw)


def test_an_already_merged_round_lands_without_any_person_question(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch, "landed")
    assert path == ["branch-setup", "already-merged", "landed"], path
    # a non-ok outcome at the top ends the run "failed" and keeps the outcome
    assert st["status"] in ("done", "failed"), st
    assert st["outcome"] == "landed"
    assert st["value"]["merge"] == "m1"
    assert not st.get("asks")


def test_a_not_merged_round_goes_on_to_the_landing_it_had(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch, "not-landed")
    assert path == ["branch-setup", "already-merged", "landing-stand-in"], path
    assert st["outcome"] == "blocked"
    assert st["value"]["reason"] == "went on to landing"


def test_the_parent_worker_may_pick_it(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch, "landed", parent=True)
    assert path == ["branch-setup", "already-merged", "landed"], path
    assert st["outcome"] == "landed"


def test_the_gate_is_an_agent_choice_with_two_answers():
    gate = _node(_land_body(_doc()), "already-merged")["choose"]
    assert gate.get("chooser", "agent") == "agent"
    assert gate["require_reason"] is True
    assert set(gate["options"]) == {"landed", "not-landed"}


def test_it_stands_right_before_landing():
    ids = [item.get("id") for item in _land_body(_doc()) if isinstance(item, dict)]
    assert ids.index("already-merged") + 1 == ids.index("landing"), ids


def test_landed_goes_through_the_same_machine_check_as_already_landed():
    doc = _doc()
    gate = _node(_land_body(doc), "already-merged")["choose"]["options"]["landed"]["then"]
    assert gate[0] == {"call": "confirm-landed"}
    # the check's ok branch records the status it just confirmed
    # (claunch-ijkge.4.1.1), then ends the round as landed
    assert gate[1] == {"call": "landing-status", "bind": "landing",
                       "with": {"landing": "$data.landing", "status": "merged"}}
    assert gate[2]["return"] == "landed"
    probe = doc["procedures"]["confirm-landed"]["body"]["par"]["branches"]["probe"]
    assert "claunch gate landed-check" in probe["wait"]["probe"]


@pytest.mark.parametrize("needle", [
    # the same check confirm-landed's probe makes
    "claunch gate landed-check --target",
    # a round with no commits of its own is an analysis round, not a landing
    "${result['branch-setup'].value.base_hash}..HEAD",
    # the target is merge-ready's
    "merge-ready",
    # a parent may answer
    "flow_select",
])
def test_the_prompt_names_how_to_judge(needle):
    prompt = _node(_land_body(_doc()), "already-merged")["choose"]["prompt"]
    assert needle in prompt


def test_the_person_gates_stay_a_persons():
    doc = _doc()
    nodes = doc["nodes"]
    assert nodes["landing-review"]["ask"]["otherwise"] == "human"
    assert nodes["landing-review-leader"]["ask"]["otherwise"] == "human"
    topic = doc["procedures"]["landing-target-gate"]
    assert "merge-by-person" in yaml.safe_dump(topic, allow_unicode=True)


# --------------------------------------------------------------------------- #
# claunch-gukrf: the same judgement AFTER the sixth check said "no target"
# --------------------------------------------------------------------------- #
def _no_target_gate(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The agent's choice at the head of ``land``'s ``no-target`` branch."""
    tree = _find_land(doc, "landing-target")
    for item in tree["seq"]:
        if isinstance(item, dict) and item.get("id") == "landing-target-already-merged":
            return item
    raise AssertionError("land's no-target branch lost the already-merged choice")


def _find_land(doc: Dict[str, Any], node_id: str) -> Dict[str, Any]:
    def walk(tree: Any) -> Any:
        if isinstance(tree, dict):
            if tree.get("id") == node_id:
                return tree
            for value in tree.values():
                found = walk(value)
                if found is not None:
                    return found
        elif isinstance(tree, list):
            for value in tree:
                found = walk(value)
                if found is not None:
                    return found
        return None

    found = walk(doc["procedures"]["land"]["body"])
    assert found is not None, f"{node_id} moved"
    return found


def test_no_target_lets_the_agent_close_a_round_that_landed_meanwhile():
    """The measured case (claunch-gukrf, s6900): the round's ``already-merged``
    gate answered ``not-landed`` at 06:35 -- truthfully -- and the leader merged
    the branch afterwards. The no-target branch then asked a person, who chose
    ``merge-by-person``, which means "a person merges this by hand" -- not what
    had happened. This choice closes that case without a person."""
    gate = _no_target_gate(_doc())["choose"]
    assert gate.get("chooser", "agent") == "agent"
    assert gate["require_reason"] is True
    assert set(gate["options"]) == {"landed", "not-landed"}, sorted(gate["options"])


def test_it_stands_before_the_replay_the_re_measure_and_the_person_gate():
    """A recorded ``merge-by-person`` replays as ``blocked``; a merge that
    happened afterwards would be invisible to it forever. So this choice comes
    first -- before the replay, the re-measure and the person's question."""
    tree = _find_land(_doc(), "landing-target")
    ids = [item.get("id") for item in tree["seq"] if isinstance(item, dict)]
    assert ids[0] == "landing-target-already-merged", ids
    assert ids.index("landing-target-replay") > 0
    assert ids.index("landing-target-retry") > ids.index("landing-target-replay")
    assert ids.index("landing-target-reroute") > ids.index("landing-target-retry")


def test_not_merged_is_an_empty_tree_so_the_rest_of_the_branch_runs():
    """Choosing ``not-landed`` must not end the round: the replay, re-measure
    and person's gate are still the fallback, and they are the nodes after
    this choice in the same seq."""
    option = _no_target_gate(_doc())["choose"]["options"]["not-landed"]
    assert option["then"] == []


def test_landed_cannot_be_taken_by_a_round_with_no_commit():
    """The question is about a commit. A round that made none (an analysis
    round) has nothing for the gate to measure, so the option is unavailable
    rather than a trap the agent walks into and gets refused from."""
    option = _no_target_gate(_doc())["choose"]["options"]["landed"]
    assert option["when"] == "$data.commit.tip"


def test_landed_re_measures_the_named_commit_before_it_ends_the_round():
    """The agent's answer is checked by the same machine question the
    workflow's own landed-wait asks (claunch-gukrf: "the daemon's mechanical
    judgement as a backstop"). ``already-merged-check`` runs the gate with
    ``--tip`` -- the round's own commit -- before ``confirm-landed``."""
    doc = _doc()
    then = _no_target_gate(doc)["choose"]["options"]["landed"]["then"]
    assert then[0] == "already-merged-check", then
    assert {"call": "confirm-landed"} in then, then
    node = doc["nodes"]["already-merged-check"]
    assert node["verify"] == "claunch gate landed-check --tip"
    # the verify names the run's commit through the probe environment, not a
    # shell expansion (cmd.exe does not read $VAR)
    assert "$" not in node["verify"], node["verify"]


def test_the_check_task_is_reported_before_the_round_ends_as_landed():
    """``already-merged-check`` declares a result the branch reports, so a
    verify that fails sends the task back instead of ending the round."""
    doc = _doc()
    assert doc["nodes"]["already-merged-check"]["returns"] == {"ok": {"tip": "str"}}
    then = _no_target_gate(doc)["choose"]["options"]["landed"]["then"]
    status = [x for x in then if isinstance(x, dict) and x.get("call") == "landing-status"]
    assert status and status[0]["bind"] == "landing", then
    assert then[-1]["return"] == "landed", then


@pytest.mark.parametrize("needle", [
    "claunch gate landed-check --tip",
    "0 — 그 커밋이 통합 대상에 있다",
    "2 — 판정 불가",
    "not-landed",
])
def test_the_prompt_names_the_mechanical_question(needle):
    """A choice an agent is asked to judge must name the command that answers
    it -- the same rule the sixth check follows."""
    prompt = " ".join(_no_target_gate(_doc())["choose"]["prompt"].split())
    assert needle in prompt


def _no_target_chart(tmp_path, gate: Dict[str, Any]):
    """The real ``landing-target`` choice inside the smallest flow that has its
    shape. ``already-merged-check``, ``confirm-landed`` and ``landing-status``
    are stand-ins; the fallback the ``not-landed`` answer reaches is one too."""
    nodes = {
        "already-merged-check": _stub("check", {"ok": {"tip": "str"}}),
        # named ``landed`` because the branch's return reads
        # ``$result.landed.value.merge`` -- the real procedure's node id
        "landed": _stub("landed", {"ok": {"tip": "str", "merge": "str",
                                          "target": "str"}}),
        "fallback": _stub("fallback", {"ok": {}}),
    }
    flow = {
        "cflow": 2, "name": "no-target-already-merged-drive",
        "data": {"commit": {"commits": ["b1"], "tip": "b1"},
                 "landing": {"medium": "pr"}},
        "procedures": {
            "landing-status": _doc()["procedures"]["landing-status"],
            # the real procedure is a daemon probe; its behaviour is pinned
            # elsewhere (test_worker_v2_already_merged's own landed tests)
            "confirm-landed": {"body": ["landed"]},
            "land": {
                "returns": _doc()["procedures"]["land"]["returns"],
                "body": [gate, "fallback"],
            },
        },
        "nodes": nodes,
        "body": [{"id": "land-call", "call": "land", "bind": "land_out"}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _drive_no_target(tmp_path, monkeypatch, option: str):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    chart = _no_target_chart(tmp_path, _no_target_gate(_doc()))
    st = runtime.start(chart, caps={}, driver="w1", **kw)
    path: List[str] = []
    for _ in range(20):
        if st.get("choices"):
            path.append(st["choices"][0]["label"])
            st = runtime.select(st["choices"][0]["instance"], option, "measured", **kw)
            continue
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        if label == "already-merged-check":
            value = {"tip": "b1"}
        elif label == "landed":
            value = {"tip": "b1", "merge": "m1", "target": "origin/master"}
        else:
            value = {}
        st = runtime.report(task["instance"], "ok", value, **kw)
    return path, runtime.status(**kw)


def test_a_landed_answer_closes_the_round_without_a_person(tmp_path, monkeypatch):
    path, st = _drive_no_target(tmp_path, monkeypatch, "landed")
    assert path == ["landing-target-already-merged", "already-merged-check",
                    "landed"], path
    assert st["status"] in ("done", "failed"), st
    assert st["outcome"] == "landed"
    assert st["value"]["merge"] == "m1"
    assert not st.get("asks")


def test_a_not_merged_answer_goes_on_to_the_rest_of_the_branch(tmp_path, monkeypatch):
    path, st = _drive_no_target(tmp_path, monkeypatch, "not-landed")
    assert path == ["landing-target-already-merged", "fallback"], path
    assert not st.get("asks")
