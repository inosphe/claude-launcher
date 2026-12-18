"""already-merged: a round whose commits are already in the target lands
without a person -- and without an agent's turn.

claunch-yzwut.2 (user instruction, thread th-e4c394). When a round's commits
reached the integration target by another route (a person merged the PR,
another branch carried them), ``land``'s ``landing`` sees delta 0 and
escalates, and the question ends in front of a person -- who picks
``merge-by-person`` or ``hold`` every time. ``already-merged`` sits right
before ``landing`` and closes that one case.

It used to be an agent's choice (``chooser: agent``) whose prompt was three
commands; the answer is one exit code, so the engine measures it now
(claunch-1uvx5.4): both places -- ``already-merged`` before ``landing`` and
``landing-target-already-merged`` at the head of the no-target branch
(claunch-gukrf) -- call ``landing-target-landed-recheck``, the procedure the
person's answers already run through (claunch-az237.6). Its probe is
``claunch gate landed-check --tip --landing``; a ``0`` with a commit on
record goes through ``confirm-landed`` to ``landed``, anything else goes on.

The drives below run the packaged procedures (recheck, confirm-landed,
landing-status, landed-unclear and the ``landed`` record) inside the
smallest ``land`` that has the shape; only the probes are stubbed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc() -> Dict[str, Any]:
    return yaml.safe_load(V2.read_text(encoding="utf-8"))


def _keyed(tree: Any) -> Any:
    """PyYAML reads a bare ``on:`` key as ``True``; give it its name back."""
    if isinstance(tree, dict):
        return {("on" if k is True else k): _keyed(v) for k, v in tree.items()}
    if isinstance(tree, list):
        return [_keyed(v) for v in tree]
    return tree


def _land_body(doc: Dict[str, Any]) -> List[Any]:
    return doc["procedures"]["land"]["body"]


def _node(body: List[Any], node_id: str) -> Dict[str, Any]:
    for item in body:
        if isinstance(item, dict) and item.get("id") == node_id:
            return item
    raise AssertionError(f"land lost {node_id}")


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


def _no_target_gate(doc: Dict[str, Any]) -> Dict[str, Any]:
    tree = _find_land(doc, "landing-target")
    for item in tree["seq"]:
        if isinstance(item, dict) and item.get("id") == "landing-target-already-merged":
            return item
    raise AssertionError("land's no-target branch lost the already-merged check")


def _stub(title: str, returns: Dict[str, Any]) -> Dict[str, Any]:
    return {"title": title, "prompt": title, "done_when": title,
            "returns": returns, "effects": []}


# --------------------------------------------------------------------------- #
# shape
# --------------------------------------------------------------------------- #
def test_both_places_call_the_recheck_instead_of_asking_an_agent():
    doc = _doc()
    gate = _node(_land_body(doc), "already-merged")
    assert gate == {"id": "already-merged", "call": "landing-target-landed-recheck"}, gate
    assert _no_target_gate(doc) == {"id": "landing-target-already-merged",
                                    "call": "landing-target-landed-recheck"}
    # the agent's re-check task the old choice needed is gone with it
    assert "already-merged-check" not in doc["nodes"]


def test_it_stands_right_before_landing():
    ids = [item.get("id") for item in _land_body(_doc()) if isinstance(item, dict)]
    assert ids.index("already-merged") + 1 == ids.index("landing"), ids


def test_it_stands_before_the_replay_the_re_measure_and_the_person_gate():
    """A recorded ``merge-by-person`` replays as ``blocked``; a merge that
    happened afterwards would be invisible to it forever. So the check comes
    first -- before the replay, the re-measure and the person's question."""
    tree = _find_land(_doc(), "landing-target")
    ids = [item.get("id") for item in tree["seq"] if isinstance(item, dict)]
    assert ids[0] == "landing-target-already-merged", ids
    assert ids.index("landing-target-replay") > 0
    assert ids.index("landing-target-retry") > ids.index("landing-target-replay")
    assert ids.index("landing-target-reroute") > ids.index("landing-target-retry")


def test_the_recheck_measures_the_rounds_commit_once_and_confirms_before_landed():
    doc = _doc()
    body = doc["procedures"]["landing-target-landed-recheck"]["body"]
    probe = body[0]["wait"]
    assert probe["probe"] == "claunch gate landed-check --tip --landing"
    assert probe["undecided_max"] == 1
    route = body[1]["cond"]
    # landed only with a commit on record and the probe's 0
    assert "$data.commit.tip" in route[0]["if"] and "'ok'" in route[0]["if"]
    then = route[0]["then"]
    assert then[0] == {"call": "confirm-landed"}
    assert then[1] == {"call": "landing-status", "bind": "landing",
                       "with": {"landing": "$data.landing", "status": "merged"}}
    assert then[2]["return"] == "landed"
    confirm = doc["procedures"]["confirm-landed"]["body"]["concurrent"]["branches"]["probe"]
    assert "claunch gate landed-check" in confirm["wait"]["probe"]


def test_the_person_gates_stay_a_persons():
    doc = _doc()
    nodes = doc["nodes"]
    assert nodes["landing-review"]["ask"]["otherwise"] == "human"
    assert nodes["landing-review-leader"]["ask"]["otherwise"] == "human"
    topic = doc["procedures"]["landing-target-gate"]
    assert "merge-by-person" in yaml.safe_dump(topic, allow_unicode=True)


# --------------------------------------------------------------------------- #
# drives
# --------------------------------------------------------------------------- #
def _chart(tmp_path, gate: Dict[str, Any], *, tip: Any = "b1"):
    doc = _doc()
    procs = {name: _keyed(doc["procedures"][name]) for name in (
        "landing-target-landed-recheck", "confirm-landed", "landing-status",
        "landed-unclear")}
    procs["land"] = {
        "returns": doc["procedures"]["land"]["returns"],
        "body": [gate, "landing-stand-in",
                 {"return": "blocked", "value": {"reason": "went on to landing"}}],
    }
    flow = {
        "cflow": 2, "name": "already-merged-drive",
        "include": doc["include"],
        "collections": {"signals": doc["collections"]["signals"]},
        "data": {"commit": {"commits": ["b1"] if tip else [], "tip": tip},
                 "landing": {"medium": "pr", "remote": "origin", "repo": "h/o/r",
                             "base": "master", "pr_url": None, "pr_number": None}},
        "procedures": procs,
        "nodes": {"landed": _keyed(doc["nodes"]["landed"]),
                  "landing-stand-in": _stub("landing", {"ok": {}})},
        "body": [{"id": "land-call", "call": "land", "bind": "land_out"}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _drive(tmp_path, monkeypatch, gate: Dict[str, Any], landed_exit: int, *,
           tip: Any = "b1"):
    """Start the chart, let the recheck's probe answer ``landed_exit`` (and
    confirm-landed's ``--require-clean`` probe 0), record ``landed`` when it
    stands. Returns (task labels in order, probes run, status)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m"}
    st = runtime.start(_chart(tmp_path, gate, tip=tip), caps={}, driver="w1",
                       now=1.0, **kw)
    probes: List[str] = []

    def probe(command, *a, **k):
        text = " ".join(command) if isinstance(command, (list, tuple)) else str(command)
        probes.append(text)
        return (0, "") if "--require-clean" in text else (landed_exit, "")

    path: List[str] = []
    at = 2.0
    for _ in range(12):
        runtime.wait_tick(at, probe_runner=probe, **kw)
        at += 1.0
        st = runtime.status(**kw)
        assert not st.get("choices"), st["choices"]
        if not st.get("tasks"):
            if st["status"] != "running":
                break
            continue
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        value: Dict[str, Any] = {}
        if label == "landed":
            value = {"tip": "b1", "merge": "m1", "target": "origin/master"}
        runtime.report(task["instance"], "ok", value, now=at, **kw)
        if label == "landing-stand-in":
            break
    return path, probes, runtime.status(**kw)


def test_an_already_merged_round_lands_without_a_choice(tmp_path, monkeypatch):
    gate = _node(_land_body(_doc()), "already-merged")
    path, probes, st = _drive(tmp_path, monkeypatch, gate, 0)
    assert path == ["landed"], path
    assert any("landed-check --tip --landing" in p for p in probes), probes
    assert st["outcome"] == "landed", st
    assert st["value"]["merge"] == "m1"
    assert not st.get("asks")


def test_not_yet_goes_on_to_the_landing_it_had(tmp_path, monkeypatch):
    gate = _node(_land_body(_doc()), "already-merged")
    path, _probes, st = _drive(tmp_path, monkeypatch, gate, 1)
    assert path == ["landing-stand-in"], path
    assert st["outcome"] == "blocked"
    assert st["value"]["reason"] == "went on to landing"


def test_cannot_tell_is_not_landed(tmp_path, monkeypatch):
    """``2`` (a commit this checkout lacks; a branch that never moved off its
    base) is never pushed to ``landed``."""
    gate = _node(_land_body(_doc()), "already-merged")
    path, _probes, st = _drive(tmp_path, monkeypatch, gate, 2)
    assert path == ["landing-stand-in"], path
    assert st["outcome"] == "blocked"


def test_a_round_with_no_commit_on_record_is_not_landed(tmp_path, monkeypatch):
    """An analysis round has no commit to name: even a probe that says 0 does
    not end it as landed (the recheck's guard on ``data.commit.tip``)."""
    gate = _node(_land_body(_doc()), "already-merged")
    path, _probes, st = _drive(tmp_path, monkeypatch, gate, 0, tip=None)
    assert path == ["landing-stand-in"], path


def test_the_no_target_check_closes_a_round_that_landed_meanwhile(tmp_path, monkeypatch):
    """The measured case (claunch-gukrf, s6900): the round answered not
    landed at first, the leader merged the branch afterwards, and the
    no-target branch then asked a person. The same probe now closes it."""
    path, _probes, st = _drive(tmp_path, monkeypatch, _no_target_gate(_doc()), 0)
    assert path == ["landed"], path
    assert st["outcome"] == "landed"
    assert not st.get("asks")


def test_the_no_target_check_goes_on_when_not_merged(tmp_path, monkeypatch):
    path, _probes, st = _drive(tmp_path, monkeypatch, _no_target_gate(_doc()), 1)
    assert path == ["landing-stand-in"], path
