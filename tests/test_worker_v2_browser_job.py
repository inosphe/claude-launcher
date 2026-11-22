"""The browser job in ``land``'s alignment loop (claunch-ry8in.3).

``merge_ready`` answers ``6`` (``BROWSER_BLOCKED``) with ``blocked: browser
job <state>`` when a branch is otherwise ready but owes the browser job (its
change reaches the harnesses, ``browser.required``) and the job's receipt for
the tip tree is missing or holds a regression / cannot-tell. ``merge-ready``
reports that code, and the alignment loop routes on ``code == 6`` to run
``browser-job`` instead of ``rebase``. A regression or cannot-tell opens
``browser-skip-gate`` for a person (or the parent): ``skip`` records the
``BROWSER SKIPPED @ <tip>`` marker and measures again, ``fix`` returns
``rework``.

What these tests drive is the real ``align`` loop from the packaged file,
inside the smallest ``land`` that has the shape it lives in. The steps
around it are stand-ins whose own behaviour other modules pin.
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


def _chart(tmp_path):
    doc = _doc()
    procs = doc["procedures"]
    align = _find(procs["land"]["body"], "id", "align")
    assert align is not None, "land lost its align loop"
    # the stand-ins keep the real result schemas: a renamed field must break here
    nodes = {k: _stub(k, doc["nodes"][k]["returns"])
             for k in ("merge-ready", "rebase", "browser-job", "browser-skipped")}
    nodes["integration-request"] = _stub("request", {"ok": {}})
    flow = {
        "cflow": 2, "name": "browser-job-drive",
        # the land outcomes end this stand-in run, so it declares them as its own
        "returns": procs["land"]["returns"],
        "procedures": {
            "land": {
                "returns": procs["land"]["returns"],
                "body": [align, "integration-request",
                         {"return": "landed", "value": {"merge": "'m1'"}}],
            },
        },
        "nodes": nodes,
        "body": [{"id": "land-call", "call": "land", "bind": "land_out"}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


READY = {"code": 0, "verdict": "ready: aligned", "target": "master", "output": "",
         "browser_blocked": False}
BLOCKED = {"code": 6, "verdict": "blocked: browser job no receipt", "target": "master",
           "output": "browser: required, no receipt", "browser_blocked": True}
REMEASURE = {"code": 1, "verdict": "re-measure: baseline moved", "target": "master",
             "output": "", "browser_blocked": False}


def _job(verdict: str, code: int) -> Dict[str, Any]:
    return {"verdict": verdict, "exit": code, "receipt": "/r/tree-abc.json",
            "tip": "b1", "summary": f"{verdict}: x_browser.cjs"}


def _drive(tmp_path, monkeypatch, script: Dict[str, List[Any]], picks=()):
    """Answer each task from ``script`` in turn; answer the skip gate from
    ``picks`` as a person. Returns the labels reached and the final status."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_chart(tmp_path), caps={}, **kw)
    answers = {k: list(v) for k, v in script.items()}
    picks = list(picks)
    path: List[str] = []
    for _ in range(60):
        gate = [c for c in st.get("choices", []) if c["label"] == "browser-skip-gate"]
        if gate:
            path.append("browser-skip-gate")
            assert picks, "the skip gate opened with no person's answer scripted"
            option = picks.pop(0)
            st = runtime.select(gate[0]["instance"], option, "playwright is down here",
                                caller=runtime.CALLER_USER, **kw)
            continue
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        value = answers[label].pop(0) if answers.get(label) else {}
        st = runtime.report(task["instance"], "ok", value, **kw)
    return path, runtime.status(**kw)


def test_not_required_goes_straight_to_the_request(tmp_path, monkeypatch):
    """browser.required false: merge_ready never blocks on the job, and the
    loop neither runs it nor asks anyone."""
    path, st = _drive(tmp_path, monkeypatch, {"merge-ready": [READY]})
    assert path == ["merge-ready", "integration-request"]
    assert st["status"] == "done" and st["outcome"] == "landed"


def test_a_moved_baseline_still_goes_to_rebase(tmp_path, monkeypatch):
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [REMEASURE, READY],
                      "rebase": [{"tip": "b1", "action": "preview", "tried": []}]})
    assert path == ["merge-ready", "rebase", "merge-ready", "integration-request"]


def test_required_runs_the_job_then_measures_again(tmp_path, monkeypatch):
    """A pass (or unstable: the receipt's verdict is ok) needs no person."""
    path, st = _drive(tmp_path, monkeypatch,
                      {"merge-ready": [BLOCKED, READY],
                       "browser-job": [_job("ok", 0)]})
    assert path == ["merge-ready", "browser-job", "merge-ready", "integration-request"]
    assert "rebase" not in path and st["outcome"] == "landed"


def test_the_loop_routes_on_the_exit_code_not_the_flag(tmp_path, monkeypatch):
    """merge_ready's ``6`` is the browser block; ``1`` stays re-measure even if
    the driver mis-set ``browser_blocked`` (claunch-ry8in.3: the code is the
    one value both the gate and the loop read alike)."""
    unflagged = dict(BLOCKED, browser_blocked=False)
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [unflagged, READY],
                      "browser-job": [_job("ok", 0)]})
    assert path == ["merge-ready", "browser-job", "merge-ready", "integration-request"]
    flagged_one = dict(REMEASURE, browser_blocked=True)
    path, _ = _drive(tmp_path / "b", monkeypatch,
                     {"merge-ready": [flagged_one, READY],
                      "rebase": [{"tip": "b1", "action": "preview", "tried": []}]})
    assert path == ["merge-ready", "rebase", "merge-ready", "integration-request"]


def test_a_regression_asks_a_person_and_skip_records_the_marker(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch,
                      {"merge-ready": [BLOCKED, READY],
                       "browser-job": [_job("regression", 1)],
                       "browser-skipped": [{"marker": "BROWSER SKIPPED @ b1: down",
                                            "tip": "b1"}]},
                      picks=["skip"])
    assert path == ["merge-ready", "browser-job", "browser-skip-gate", "browser-skipped",
                    "merge-ready", "integration-request"]
    assert st["outcome"] == "landed"


def test_cannot_tell_asks_a_person_and_fix_returns_rework(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch,
                      {"merge-ready": [BLOCKED],
                       "browser-job": [_job("cannot_tell", 2)]},
                      picks=["fix"])
    assert path == ["merge-ready", "browser-job", "browser-skip-gate"]
    assert st["outcome"] == "rework"
    assert st["value"]["rework"] is True
    assert st["value"]["reason"] == "cannot_tell: x_browser.cjs"


def test_the_skip_gate_is_a_persons_answer(tmp_path, monkeypatch):
    """The driver may not take it: chooser is user or the parent."""
    doc = _doc()
    gate = _find(doc["procedures"]["land"]["body"], "id", "browser-skip-gate")
    assert gate["choose"]["chooser"] == ["user", "parent"]
    assert gate["choose"]["require_reason"] is True
    assert set(gate["choose"]["options"]) == {"skip", "fix"}
