"""The preview re-measure runs after the peer review (claunch-ary2g).

``merge_ready`` answers ``1`` (re-measure: the target moved, the merge is
clean) when the branch's evidence no longer describes the tree that would
land. ``align`` used to build the preview merge for that answer *before* the
peer review; a rework or a long review then threw the preview away (since
2026-11-10: 36 of 242 previews, 17.5 h). Now:

* ``align`` leaves on ``1`` without ``rebase`` (``until`` holds ``1`` too, so
  the loop does not spin to ``loop_limit``); ``else`` gets only ``2``/``3``.
* ``request-cycle`` wraps ``integration-validation-loop`` and ``await``. The
  validation loop measures ``merge_ready`` first on every pass: ``0`` sends the
  request, ``1``/``2`` run ``integration-validation`` (the preview), ``3``/``5``
  reopen ``submit``, ``6`` runs the browser job. ``ready`` goes back to the gate,
  so a request leaves only on ``0``.
* The leader's ``remeasure`` answer continues ``request-cycle``: the peer review
  is not reopened.

What these tests drive is the real ``align`` and ``request-cycle`` from the
packaged file inside the smallest ``submit`` that has their shape. The await
choice keeps its real ``rebase``/``remeasure`` routes; the steps around them
are stand-ins whose own behaviour other modules pin.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List

import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc() -> Dict[str, Any]:
    return yaml.safe_load(V2.read_text(encoding="utf-8"))


def _find(tree: Any, key: str, value: Any) -> Any:
    if isinstance(tree, dict):
        if tree.get(key) == value:
            return tree
        for item in tree.values():
            found = _find(item, key, value)
            if found is not None:
                return found
    elif isinstance(tree, list):
        for item in tree:
            found = _find(item, key, value)
            if found is not None:
                return found
    return None


def _stub(name: str, returns: Dict[str, Any]) -> Dict[str, Any]:
    return {"title": name, "prompt": name, "done_when": name,
            "returns": returns, "effects": []}


STUBBED = ("merge-ready", "rebase", "browser-job", "browser-skipped",
           "integration-validation", "integration-test-skipped")


def _chart(tmp_path):
    doc = _doc()
    land = doc["procedures"]["land"]
    align = _find(land["body"], "id", "align")
    cycle = copy.deepcopy(_find(land["body"], "id", "request-cycle"))
    assert align is not None and cycle is not None, "land lost align or request-cycle"
    # await: keep the real rebase / remeasure routes, end the run on landed, and
    # drop the self_answer probe (it shells out) and the routes other modules pin
    wait = _find(cycle, "id", "await")
    wait["loop"].pop("self_answer", None)
    opts = wait["loop"]["do"]["choose"]["options"]
    wait["loop"]["do"]["choose"]["options"] = {
        "landed": {"description": "landed",
                   "then": {"return": "landed", "value": {"merge": "'m1'"}}},
        "rebase": opts["rebase"],
        "remeasure": opts["remeasure"],
    }
    # the stand-ins keep the real result schemas: a renamed field must break here
    nodes = {k: _stub(k, doc["nodes"][k]["returns"]) for k in STUBBED}
    nodes["integration-request"] = _stub("request", {"ok": {}, "retry": {}})
    nodes["peer-review"] = _stub("peer-review", {"ok": {}})
    flow = {
        "cflow": 2, "name": "request-cycle-drive",
        "returns": land["returns"],
        "procedures": {
            "land": {
                "returns": land["returns"],
                "body": [{"id": "submit",
                          "loop": {"while": "true", "max": 25,
                                   "do": [align, "peer-review", cycle]}}],
            },
        },
        "nodes": nodes,
        "body": [{"id": "land-call", "call": "land", "bind": "land_out"}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _gate(code: int) -> Dict[str, Any]:
    return {"code": code, "verdict": f"code {code}", "target": "master", "output": "",
            "browser_blocked": code == 6}


def _valid(state: str) -> Dict[str, Any]:
    return {"state": state, "tip": "b1", "target": "t1", "evidence": "preview p1"}


def _drive(tmp_path, monkeypatch, script: Dict[str, List[Any]], awaits=(), picks=()):
    """Answer each task from ``script`` in turn, the await choice from
    ``awaits`` (as the driver) and the browser skip gate from ``picks`` (as a
    person). Returns the labels reached and the final status."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_chart(tmp_path), caps={}, **kw)
    answers = {k: list(v) for k, v in script.items()}
    awaits, picks = list(awaits), list(picks)
    path: List[str] = []
    for _ in range(80):
        if st.get("status") in ("waiting_approval",):
            path.append("LIMIT")
            break
        choices = {c["label"]: c for c in st.get("choices", [])}
        if "integration-browser-skip-gate" in choices:
            path.append("integration-browser-skip-gate")
            assert picks, "the skip gate opened with no person's answer scripted"
            st = runtime.select(choices["integration-browser-skip-gate"]["instance"],
                                picks.pop(0), "playwright is down here",
                                caller=runtime.CALLER_USER, **kw)
            continue
        if "await-landing" in choices:
            path.append("await-landing")
            assert awaits, "await-landing opened with no answer scripted"
            st = runtime.select(choices["await-landing"]["instance"], awaits.pop(0),
                                "scripted", **kw)
            continue
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        assert answers.get(label), f"{label} reached with no answer scripted: {path}"
        st = runtime.report(task["instance"], "ok", answers[label].pop(0), **kw)
    return path, runtime.status(**kw)


REBASED = {"tip": "b2", "action": "rebase", "tried": []}


def test_a_moved_baseline_goes_to_the_review_without_rebase(tmp_path, monkeypatch):
    """align: 1 leaves the loop (no rebase, no loop_limit) and the preview is
    built once, after the review; the request waits for the gate's 0."""
    path, st = _drive(tmp_path, monkeypatch,
                      {"merge-ready": [_gate(1), _gate(1), _gate(0)],
                       "peer-review": [{}],
                       "integration-validation": [_valid("ready")],
                       "integration-request": [{}]},
                      awaits=["landed"])
    assert path == ["merge-ready", "peer-review",
                    "merge-ready", "integration-validation",
                    "merge-ready", "integration-request", "await-landing"]
    assert "rebase" not in path and st["outcome"] == "landed"


def test_ready_alone_does_not_send_the_request(tmp_path, monkeypatch):
    """integration-validation's ready is checked by merge_ready: a 1 after it
    measures again instead of requesting."""
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(1), _gate(1), _gate(0)],
                      "peer-review": [{}],
                      "integration-validation": [_valid("ready"), _valid("ready")],
                      "integration-request": [{}]},
                     awaits=["landed"])
    i = path.index("integration-request")
    assert path[i - 1] == "merge-ready"
    assert path.count("integration-validation") == 2


def test_a_clean_gate_skips_the_validation(tmp_path, monkeypatch):
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(0)],
                      "peer-review": [{}],
                      "integration-request": [{}]},
                     awaits=["landed"])
    assert path == ["merge-ready", "peer-review", "merge-ready", "integration-request",
                    "await-landing"]


def test_a_conflict_still_rebases_before_the_review(tmp_path, monkeypatch):
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(3), _gate(0), _gate(0)],
                      "rebase": [REBASED],
                      "peer-review": [{}],
                      "integration-request": [{}]},
                     awaits=["landed"])
    assert path[:4] == ["merge-ready", "rebase", "merge-ready", "peer-review"]


def test_a_conflict_at_the_request_reopens_submit(tmp_path, monkeypatch):
    """3 in the validation loop: the rebase changes the tip, so align rebases
    and the review runs again."""
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(3), _gate(3), _gate(0), _gate(0)],
                      "rebase": [REBASED],
                      "peer-review": [{}, {}],
                      "integration-request": [{}]},
                     awaits=["landed"])
    assert path == ["merge-ready", "peer-review", "merge-ready",
                    "merge-ready", "rebase", "merge-ready", "peer-review",
                    "merge-ready", "integration-request", "await-landing"]


def test_review_from_the_validation_reopens_submit(tmp_path, monkeypatch):
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(1), _gate(0), _gate(0)],
                      "peer-review": [{}, {}],
                      "integration-validation": [_valid("review")],
                      "integration-request": [{}]},
                     awaits=["landed"])
    assert path.count("peer-review") == 2


def test_the_browser_block_at_the_request_runs_the_job(tmp_path, monkeypatch):
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(6), _gate(0)],
                      "peer-review": [{}],
                      "browser-job": [{"verdict": "regression", "exit": 1, "receipt": "/r",
                                       "tip": "b1", "summary": "regression: x"}],
                      "browser-skipped": [{"marker": "BROWSER SKIPPED @ b1: down",
                                           "tip": "b1"}],
                      "integration-request": [{}]},
                     awaits=["landed"], picks=["skip"])
    assert path == ["merge-ready", "peer-review", "merge-ready", "browser-job",
                    "integration-browser-skip-gate", "browser-skipped",
                    "merge-ready", "integration-request", "await-landing"]


def test_remeasure_does_not_reopen_the_review(tmp_path, monkeypatch):
    """The leader's remeasure: the tip is the one the reviewer passed, so only
    the request-cycle runs again (no align, no peer-review)."""
    path, st = _drive(tmp_path, monkeypatch,
                      {"merge-ready": [_gate(0), _gate(0), _gate(1), _gate(0)],
                       "peer-review": [{}],
                       "integration-validation": [_valid("ready")],
                       "integration-request": [{}, {}]},
                      awaits=["remeasure", "landed"])
    assert path == ["merge-ready", "peer-review", "merge-ready", "integration-request",
                    "await-landing",
                    "merge-ready", "integration-validation", "merge-ready",
                    "integration-request", "await-landing"]
    assert path.count("peer-review") == 1
    assert st["outcome"] == "landed"


def test_rebase_from_the_leader_reopens_submit(tmp_path, monkeypatch):
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(0), _gate(3), _gate(0), _gate(0)],
                      "rebase": [REBASED],
                      "peer-review": [{}, {}],
                      "integration-request": [{}, {}]},
                     awaits=["rebase", "landed"])
    assert path.count("peer-review") == 2 and "rebase" in path


def test_the_shape_the_tests_rely_on():
    """Static pins of the packaged file (claunch-ary2g)."""
    doc = _doc()
    land = doc["procedures"]["land"]["body"]
    align = _find(land, "id", "align")
    assert "== 1" in align["loop"]["until"]
    branches = align["loop"]["do"][1]["cond"]
    assert branches[-1] == {"else": "rebase"}
    assert any(b.get("if", "").endswith("code == 1") for b in branches)
    wait = _find(land, "id", "await-landing")
    assert wait["choose"]["options"]["remeasure"]["then"] == {"continue": "request-cycle"}
    assert wait["choose"]["options"]["rebase"]["then"] == {"continue": "submit"}
    gate = _find(land, "id", "integration-browser-skip-gate")
    assert gate["choose"]["chooser"] == ["user", "parent"]
    assert set(gate["choose"]["options"]) == {"skip", "fix"}
    effects = doc["nodes"]["integration-validation"]["effects"]
    assert "git.rebase" not in effects
