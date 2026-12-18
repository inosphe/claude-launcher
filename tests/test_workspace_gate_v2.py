"""Exercise the real workspace decision routes in the v2 worker graph."""

import json
import sys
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


BRIEF_RISK = ("현재 위치가 잘못되었는데 current를 고르면 잘못된 저장소에 변경이 "
              "생길 수 있다")


def _flat(text):
    """Whitespace-insensitive form: a sentence in a YAML block is wrapped."""
    return " ".join(str(text).split())
BRIEF = {"code": 1,
         "axes": "issue repository: mismatch (expected other-repo, here claunch)\n"
                 "session location: match\n"
                 "worktree occupancy: could not tell",
         "recommendation": "new-worktree",
         "why": "the issue's repository axis is broken, and that axis is reversible "
                "only by working in the right repository",
         "risk": "a wrong target path makes the creation fail and the question is asked again"}


def _brief(state, kw, value=None):
    """Report the brief step the gate now waits behind (claunch-az237.23)."""
    assert [task["label"] for task in state["tasks"]][0].endswith("workspace-brief")
    return runtime.report(state["tasks"][0]["instance"], "ok", value or BRIEF, **kw)


def _probe(kw, code=2, output="cannot tell: no board", *, late=1.0):
    """One daemon tick: the workspace probe (claunch-1uvx5.5) answers ``code``.
    2 stands the agent's workspace-check choice, the path most tests drive."""
    call = {k: v for k, v in kw.items() if k != "now"}
    runtime.wait_tick(kw.get("now", 1.0) + late,
                      probe_runner=lambda command, *a, **k: (code, output), **call)
    return runtime.status(**call)


def _start_open(tmp_path):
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
    return runtime.start(chart, caps={}, **kw), kw


def _open(tmp_path):
    _state, kw = _start_open(tmp_path)
    state = _probe(kw)
    choice = next(c for c in state["choices"] if c["label"] == "workspace-check")
    state = runtime.select(choice["instance"], "mismatch", reason="exit 1", **kw)
    state = _brief(state, kw)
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
    runtime.start(chart, caps={}, cwd=str(tmp_path), scope="p", now=1.0)
    state = _probe({"cwd": str(tmp_path), "scope": "p", "now": 1.0})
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
    _answer(state, kw, "retry")
    state = _probe(kw)
    assert [choice["label"] for choice in state["choices"]] == ["workspace-check"]
    state = runtime.select(state["choices"][0]["instance"], "mismatch", reason="exit 1", **kw)
    state = _brief(state, kw)
    state = _answer(state, kw, "new-worktree", str(tmp_path))
    assert len(state["tasks"]) == 1
    assert state["tasks"][0]["label"].endswith("workspace-prepare")
    state = runtime.report(state["tasks"][0]["instance"], "retry", {"reason": "invalid"}, **kw)
    # a failed preparation re-enters the decision loop, so the brief measures
    # again before the question is asked again
    state = _brief(state, kw)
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


def test_the_question_carries_the_brief(tmp_path):
    """claunch-az237.23 (th-d13b6e): the person answering the gate used to have
    to read the journal for the axes, and the card carried no recommendation.
    The ask prompt now renders the brief the step before it reported."""
    state, _kw = _open(tmp_path)
    prompt = state["asks"][0]["prompt"]
    assert str(BRIEF["code"]) in prompt
    for line in BRIEF["axes"].splitlines():
        assert line in prompt
    assert BRIEF["recommendation"] in prompt
    assert BRIEF["why"] in prompt
    assert BRIEF["risk"] in prompt


def test_a_current_recommendation_carries_its_risk_sentence(tmp_path):
    """The one case the issue makes mandatory: recommending current must state
    what going on in the wrong place can cost."""
    brief = dict(BRIEF, recommendation="current", risk=BRIEF_RISK)
    state, kw = _open(tmp_path)
    # _open already reported the default brief; a second entry (retry from the
    # gate re-enters the loop) is what a current recommendation looks like
    _answer(state, kw, "retry")
    state = _probe(kw)
    state = runtime.select(state["choices"][0]["instance"], "mismatch",
                           reason="exit 1", **kw)
    state = _brief(state, kw, brief)
    prompt = state["asks"][0]["prompt"]
    assert "권장안: current" in prompt
    assert BRIEF_RISK in prompt


def test_the_gate_definition_keeps_its_shape():
    """The option names, the outcome mapping, the optional path input and the
    responder contract (claunch-fnu6g E): the tree's owner answers first, up
    to 300 s, and a person is the fallback. The additive options do not
    rename ``current``/``retry``/``stop`` -- live runs already hold asks with
    those names. ``work_checkout.current_repository`` still reads the empty
    reason of a move answer.
    """
    doc = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=frontend._Loader)
    brief = doc["nodes"]["workspace-brief"]
    ask = doc["nodes"]["workspace-gate"]["ask"]
    assert ask.get("otherwise") == "human"
    assert ask["from"] == [{"owner": True}]
    assert ask["timeout"] == 300
    options = ask["options"]
    assert list(options) == ["current", "new-worktree", "new-worktree-copy",
                             "override", "take-over", "retry", "stop"]
    assert {name: opt["outcome"] for name, opt in options.items()} == {
        "current": "current", "new-worktree": "relocate",
        "new-worktree-copy": "relocate-copy", "override": "co-write",
        "take-over": "taken-over", "retry": "retry", "stop": "stopped"}
    assert options["new-worktree"]["input"] == "optional"
    assert options["new-worktree-copy"]["input"] == "optional"
    assert options["new-worktree-copy"]["input_label"] == \
        options["new-worktree"]["input_label"]
    # take over is a person's option only, and the engine enforces the flag.
    assert options["take-over"]["by"] == "user"
    flat = _flat(options["override"]["description"])
    assert "섞" in flat and "오염" in flat, (
        "override must warn about mixed commits and polluted measurements")
    for field in ("code", "axes", "recommendation", "why", "risk"):
        assert f"${{result['workspace-brief'].value.{field}}}" in ask["prompt"]
    assert set(brief["returns"]["ok"]) == {"code", "axes", "recommendation", "why", "risk"}
    for field in ("code", "axes", "recommendation", "why", "risk"):
        assert field in brief["done_when"]
    assert _flat(BRIEF_RISK) in _flat(brief["prompt"]), (
        "the brief must carry the current-recommendation risk sentence verbatim")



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


def test_stop_does_not_reach_work(tmp_path):
    state, kw = _open(tmp_path)
    state = _answer(state, kw, "stop")
    assert len(state["asks"]) == 1
    assert state["asks"][0]["label"].endswith("workspace-stopped-hold")
    assert not state.get("tasks")
    assert not state.get("choices")
    state = _answer(state, kw, "resume")
    state = _brief(state, kw)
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
    # workspace-restore는 engine 태스크다(claunch-u7zh7): 엔진이 복원을 실행하고
    # 바로 검증 단계가 선다(격리된 테스트 홈에는 저장된 위치가 없어 null 복원).
    assert state["tasks"][0]["label"].endswith("workspace-restore-check")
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
    selected = str(tmp_path / "selected")
    move = {"worktree": selected, "repository": str(tmp_path), "branch": "s-feature",
            "base": "main", "base_hash": "a" * 40,
            "board_cwd": str(tmp_path), "run_cwd": str(tmp_path)}
    # workspace-restore는 engine 태스크다(claunch-u7zh7): 명령이 낼 값을 스텁으로 준다.
    script = tmp_path / "loc.py"
    script.write_text(f"import json\nprint({json.dumps(move)!r})\n", encoding="utf-8")
    doc["nodes"]["workspace-restore"]["do"][0]["run"]["cmd"] = [
        f"'{Path(sys.executable).as_posix()}'", f"'{script.as_posix()}'"]
    doc.pop("spec", None)
    chart = inputs.apply(frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                               resolve_include=layers.resolver()), {})
    kw = {"cwd": str(tmp_path), "scope": "p", "now": 1.0}
    state = runtime.start(chart, caps={}, **kw)
    assert state["tasks"][0]["label"].endswith("workspace-restore-check")
    runtime.report(state["tasks"][0]["instance"], "ok", {},
                   verify_runner=lambda *args: (0, "verified"), **kw)
    runtime.verify_join(30)
    state = runtime.status(**kw)
    assert state["choices"][0]["label"] == "stack-round"
    assert json.dumps(selected) in state["choices"][0]["prompt"]



# --------------------------------------------------------------------------- #
# the engine's probe (claunch-1uvx5.5)
# --------------------------------------------------------------------------- #
def test_the_probe_reads_the_runs_own_data():
    doc = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=frontend._Loader)
    probe = _find(doc["procedures"]["workspace"], "workspace-probe")["wait"]
    assert probe["probe"] == ["claunch", "workspace", "check", "--from-run"]
    assert probe["undecided_max"] == 1 and probe["poll"] > probe["seconds"]
    route = _find(doc["procedures"]["workspace"], "workspace-probe-route")["cond"]
    assert route[-1]["else"]["id"] == "workspace-check"


def test_a_matching_probe_goes_on_without_a_choice(tmp_path):
    _state, kw = _start_open(tmp_path)
    state = _probe(kw, 0, "match")
    assert not state.get("choices") and not state.get("asks")
    assert [task["label"] for task in state["tasks"]] == ["after-workspace"]


def test_a_mismatch_probe_goes_to_the_brief_without_a_choice(tmp_path):
    """1 is "not yet" to a wait: the deadline closes it with the exit."""
    _state, kw = _start_open(tmp_path)
    _probe(kw, 1, "issue repository: mismatch")
    state = _probe(kw, 1, "issue repository: mismatch", late=12.0)
    assert not state.get("choices")
    state = _brief(state, kw)
    assert state["asks"][0]["label"].endswith("workspace-gate")


def test_a_late_pass_still_reads_the_first_answer(tmp_path):
    """A daemon pass later than the probe's seconds applies the first
    answer before the deadline (runtime, claunch-1uvx5.5)."""
    _state, kw = _start_open(tmp_path)
    state = _probe(kw, 0, "match", late=60.0)
    assert not state.get("choices")
    assert [task["label"] for task in state["tasks"]] == ["after-workspace"]
