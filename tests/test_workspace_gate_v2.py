"""Exercise the real workspace decision routes in the v2 worker graph."""

import json
from pathlib import Path

import yaml

from claude_launcher.cflow2 import frontend, inputs, layers, runtime, store


WORKFLOW = (Path(__file__).resolve().parents[1] / "src/claude_launcher/workflows/v2"
            / "improv-worker-v2.yaml")


def _find(value, label):
    if isinstance(value, dict):
        if value.get("id") == label:
            return value
        for child in value.values():
            found = _find(child, label)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find(child, label)
            if found is not None:
                return found
    return None


def _open(tmp_path):
    doc = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=frontend._Loader)
    attempts = _find(doc["procedures"]["worker-round"], "workspace-attempts")
    assert attempts is not None
    doc["nodes"]["after-workspace"] = {"prompt": "after workspace"}
    doc["body"] = [attempts, "after-workspace"]
    doc.pop("spec", None)
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=layers.resolver())
    chart = inputs.apply(chart, {})
    kw = {"cwd": str(tmp_path), "scope": "p", "now": 1.0}
    state = runtime.start(chart, caps={}, **kw)
    choice = next(c for c in state["choices"] if c["label"] == "workspace-check")
    state = runtime.select(choice["instance"], "mismatch", reason="exit 1", **kw)
    assert len(state["asks"]) == 1
    return state, kw


def test_recheck_choice_receives_saved_location(tmp_path):
    selected = str(tmp_path / "selected")
    move = {"worktree": selected, "repository": str(tmp_path), "branch": "s-feature",
            "base": "main", "base_hash": "a" * 40,
            "board_cwd": str(tmp_path), "run_cwd": str(tmp_path)}
    doc = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=frontend._Loader)
    doc["data"]["workspace_move"] = move
    doc["body"] = {"call": "workspace"}
    doc.pop("spec", None)
    chart = inputs.apply(frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                               resolve_include=layers.resolver()), {})
    state = runtime.start(chart, caps={}, cwd=str(tmp_path), scope="p", now=1.0)
    # The prompt renders the saved location as JSON, so a Windows path
    # appears with its backslashes escaped; compare in that form.
    assert json.dumps(selected) in state["choices"][0]["prompt"]
    assert "--board-cwd" in state["choices"][0]["prompt"]


def _answer(state, kw, option, reason=None):
    return runtime.approve(state["asks"][0]["instance"], decision=option,
                           reason=reason, **kw)


def test_current_records_override_before_continuing(tmp_path):
    state, kw = _open(tmp_path)
    state = _answer(state, kw, "current")
    assert len(state["tasks"]) == 1
    assert state["tasks"][0]["label"].endswith("workspace-override")
    state = runtime.report(state["tasks"][0]["instance"], "ok", {}, **kw)
    assert [task["label"] for task in state["tasks"]] == ["after-workspace"]


def test_retry_rechecks_and_failed_preparation_reopens_choice(tmp_path):
    state, kw = _open(tmp_path)
    state = _answer(state, kw, "retry")
    assert [choice["label"] for choice in state["choices"]] == ["workspace-check"]
    state = runtime.select(state["choices"][0]["instance"], "mismatch", reason="exit 1", **kw)
    state = _answer(state, kw, "new-worktree", str(tmp_path))
    assert len(state["tasks"]) == 1
    assert state["tasks"][0]["label"].endswith("workspace-prepare")
    state = runtime.report(state["tasks"][0]["instance"], "retry", {"reason": "invalid"}, **kw)
    assert len(state["asks"]) == 1
    assert state["asks"][0]["label"].endswith("workspace-gate")
    assert not state.get("tasks")


def test_new_worktree_is_bound_before_continuing(tmp_path):
    state, kw = _open(tmp_path)
    state = _answer(state, kw, "new-worktree", str(tmp_path))
    value = {"worktree": str(tmp_path / "wt"), "repository": str(tmp_path),
             "branch": "s-feature", "base": "main", "base_hash": "a" * 40,
             "board_cwd": str(tmp_path), "run_cwd": str(tmp_path)}
    state = runtime.report(state["tasks"][0]["instance"], "ok", value, **kw)
    assert state["data"]["workspace_move"] == value
    assert state["tasks"][0]["label"].endswith("workspace-activate")
    persisted = store.RunStore(kw["cwd"], kw["scope"]).load_state()
    assert persisted["status"] == "running"
    answer = persisted["result"]["workspace-gate"]["value"]
    assert answer["decision"] == "new-worktree"
    assert answer["by"] == "user"
    assert answer["reason"] == str(tmp_path)
    assert persisted["data"]["workspace_move"] == value
    runtime.report(state["tasks"][0]["instance"], "ok", {},
                   verify_runner=lambda *args: (0, "activated"), **kw)
    runtime.verify_join(30)
    state = runtime.status(**kw)
    assert [task["label"] for task in state["tasks"]] == ["after-workspace"]


def test_new_worktree_input_is_optional(tmp_path):
    """claunch-wulwa: the chart declares the path optional (an empty answer
    is the current repository), so every card reads it as optional."""
    state, _kw = _open(tmp_path)
    opts = {o["name"]: o for o in state["asks"][0]["options"]}
    assert opts["new-worktree"]["input"] == "optional"
    assert "비우면 현재 저장소" in opts["new-worktree"]["input_label"]
    assert "input" not in opts["retry"]


def test_new_worktree_without_a_path_reaches_prepare(tmp_path):
    """A person answering new-worktree with nothing typed -- the CLI's
    `cflow2 approve --option new-worktree` with no reason, or an empty card --
    is accepted and goes to workspace-prepare, which reads the empty reason
    as the current repository."""
    for n, reason in enumerate((None, "", "  ")):
        home = tmp_path / f"run{n}"
        home.mkdir()
        state, kw = _open(home)
        state = _answer(state, kw, "new-worktree", reason)
        assert len(state["tasks"]) == 1
        assert state["tasks"][0]["label"].endswith("workspace-prepare")
        assert "current-repository" in state["tasks"][0]["prompt"]


def test_stop_does_not_reach_work(tmp_path):def test_stop_does_not_reach_work(tmp_path):
    state, kw = _open(tmp_path)
    state = _answer(state, kw, "stop")
    assert len(state["asks"]) == 1
    assert state["asks"][0]["label"].endswith("workspace-stopped-hold")
    assert not state.get("tasks")
    assert not state.get("choices")
    state = _answer(state, kw, "resume")
    assert state["asks"][0]["label"].endswith("workspace-gate")


def test_restore_must_pass_verification_before_workspace(tmp_path):
    doc = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=frontend._Loader)
    doc["nodes"]["after-workspace"] = {"prompt": "after workspace"}
    doc["body"] = [{"seq": ["workspace-restore"], "bind": "workspace_move"},
                   "workspace-restore-check", "after-workspace"]
    doc.pop("spec", None)
    chart = inputs.apply(frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                               resolve_include=layers.resolver()), {})
    kw = {"cwd": str(tmp_path), "scope": "p", "now": 1.0}
    state = runtime.start(chart, caps={}, **kw)
    empty = {key: None for key in ("worktree", "repository", "branch", "base", "base_hash",
                                    "board_cwd", "run_cwd")}
    state = runtime.report(state["tasks"][0]["instance"], "ok", empty, **kw)
    check = state["tasks"][0]["instance"]
    runtime.report(check, "ok", {}, verify_runner=lambda *args: (1, "mismatch"), **kw)
    runtime.verify_join(30)
    state = runtime.status(**kw)
    assert state["tasks"][0]["label"].endswith("workspace-restore-check")
    assert state["tasks"][0]["last_verify"]["exit"] == 1
    runtime.report(check, "ok", {}, verify_runner=lambda *args: (0, "verified"), **kw)
    runtime.verify_join(30)
    state = runtime.status(**kw)
    assert [task["label"] for task in state["tasks"]] == ["after-workspace"]


def test_stack_only_restores_location_before_selecting_work(tmp_path):
    doc = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=frontend._Loader)
    doc["body"] = [n for n in doc["procedures"]["worker-round"]["body"]
                   if isinstance(n, dict) and n.get("id") == "round-start"][0]["cond"][0]["then"]
    doc.pop("spec", None)
    chart = inputs.apply(frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                               resolve_include=layers.resolver()), {})
    kw = {"cwd": str(tmp_path), "scope": "p", "now": 1.0}
    state = runtime.start(chart, caps={}, **kw)
    selected = str(tmp_path / "selected")
    move = {"worktree": selected, "repository": str(tmp_path), "branch": "s-feature",
            "base": "main", "base_hash": "a" * 40,
            "board_cwd": str(tmp_path), "run_cwd": str(tmp_path)}
    assert state["tasks"][0]["label"].endswith("workspace-restore")
    state = runtime.report(state["tasks"][0]["instance"], "ok", move, **kw)
    runtime.report(state["tasks"][0]["instance"], "ok", {},
                   verify_runner=lambda *args: (0, "verified"), **kw)
    runtime.verify_join(30)
    state = runtime.status(**kw)
    assert state["choices"][0]["label"] == "stack-round"
    assert json.dumps(selected) in state["choices"][0]["prompt"]
