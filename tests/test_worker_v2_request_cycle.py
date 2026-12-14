"""The preview re-measure runs after the peer review (claunch-ary2g).

``merge_ready`` answers ``1`` (re-measure: the target moved, the merge is
clean) when the branch's evidence no longer describes the tree that would
land. ``align`` used to build the preview merge for that answer *before* the
peer review; a rework or a long review then threw the preview away (since
2026-11-10: 36 of 242 previews, 17.5 h). Now:

* ``align`` leaves on ``1`` without ``rebase`` (``until`` holds ``1`` too, so
  the loop does not spin to ``loop_limit``); ``3`` and the retired ``6`` go to
  ``rebase``, and ``else`` -- ``2`` and every code the gate never declared --
  stops at ``gate-cannot-tell`` (claunch-az237.10; its drive is in
  ``tests/test_merge_ready_stale_gate.py``).
* ``request-cycle`` wraps ``integration-validation-loop`` and ``await``. The
  validation loop measures ``merge_ready`` first on every pass: ``0`` sends the
  request, ``1``/``2`` run ``integration-validation`` (the preview), ``3``/``5``
  reopen ``submit``. ``ready`` goes back to the gate, so a request leaves only
  on ``0``. (``6``, the browser job's block, is gone: claunch-rq1x6 moved the
  job after landing, so ``merge_ready`` never answers it.)
* The leader's ``remeasure`` answer continues ``request-cycle``: the peer review
  is not reopened.

What these tests drive is the real ``align`` and ``request-cycle`` from the
packaged file inside the smallest ``submit`` that has their shape. The await
choice keeps its real ``rebase``/``remeasure`` routes; the steps around them
are stand-ins whose own behaviour other modules pin.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"

#: The engine's ``do: run`` steps exec their argv without a shell, on whatever
#: PATH the pytest process has. The sweep runs them under the daemon's PATH,
#: which has no Git ``usr/bin`` -- so a step that calls a bare ``printf`` fails
#: with ``cannot execute 'printf': [WinError 2]`` there and ``landing-target-now``
#: folds to ``fail``, which broke the ten path assertions below while the same
#: module passed on a shell PATH (claunch-m0cnx; claunch-ydx1e is the same
#: defect in ``test_cflow2_run_effect.py``). ``sys.executable`` is the
#: interpreter already running pytest, so this argv no longer depends on the
#: host PATH.
_PY = Path(sys.executable).as_posix()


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


def _keyed(tree: Any) -> Any:
    """PyYAML reads a bare ``on:`` key as ``True``; give it its name back."""
    if isinstance(tree, dict):
        return {("on" if k is True else k): _keyed(v) for k, v in tree.items()}
    if isinstance(tree, list):
        return [_keyed(v) for v in tree]
    return tree


def _stub(name: str, returns: Dict[str, Any]) -> Dict[str, Any]:
    return {"title": name, "prompt": name, "done_when": name,
            "returns": returns, "effects": []}


STUBBED = ("merge-ready", "rebase", "integration-validation", "gate-cannot-tell")


#: The round-entry and routing-time landing-target answers (claunch-cevpi,
#: claunch-6h3qc). ``landing`` is what remote-setup measured at the round's
#: entry; ``landing_now`` is the one the routing re-reads.
EXEMPT = {"code": 0, "value": {
    "owner": "leaf", "use_preview_test": False, "emergency_merge": False,
    "preview_read_at": "2026-12-02T10:03:09+00:00"}}
EXEMPT_EMERGENCY = {"code": 0, "value": {
    "owner": "leaf", "use_preview_test": True, "emergency_merge": True,
    "preview_read_at": "2026-12-02T10:03:09+00:00"}}
NOT_EXEMPT = {"code": 0, "value": {
    "owner": "leaf", "use_preview_test": True, "emergency_merge": False,
    "preview_read_at": "2026-12-02T10:03:09+00:00"}}
#: The gate could not tell (exit 2) or an older daemon without the keys.
UNREAD = {"code": 2, "value": {"owner": None}}


def _argv(*parts: str) -> List[str]:
    """Render an argv as cflow2 expression strings.

    Each argv item of a ``do: run`` step is a cflow2 expression, so a string
    constant carries its own quoting. ``repr`` picks it; ``yaml.safe_dump``
    (``_chart`` dumps the dict, it does not template YAML text) escapes it for
    the scalar, so the value must not be quoted a second time here -- that is
    the difference from ``tests/test_cflow2_run_effect.py``'s ``_cmd()``,
    whose items go through an ``%s`` in a YAML flow sequence.
    """
    return [repr(part) for part in parts]


def _landing_target_now(answer: Dict[str, Any]) -> Dict[str, Any]:
    """The engine task ``landing-target-now`` for the drive.

    It must bind the same record ``do: run`` writes -- ``{code, stdout,
    stderr, value, selected}`` -- so the guard has to read the exemption
    values under ``.value``. A guard one level up finds null and the branch
    dies silently while every non-exempt test still passes (claunch-6h3qc
    plan-accept condition 4): the exempt drive below is what pins it.
    The child exits 0, so ``code`` is 0; the payload is ``value``.

    The child is ``sys.executable``, never a binary off PATH (claunch-m0cnx,
    claunch-ydx1e): see ``_PY`` above. ``sys.stdout.write`` keeps the output
    free of the trailing ``\\r\\n`` that ``print`` adds on Windows, which
    ``parse: json`` would hand to ``json.loads`` unchanged.
    """
    payload = json.dumps(answer.get("value") or {}, ensure_ascii=False)
    code = "import sys; sys.stdout.write(%s)" % json.dumps(payload)
    return {
        "title": "landing-target-now",
        "executor": ["engine"],
        "effects": ["process.run"],
        "do": [{
            "run": {"cmd": _argv(_PY, "-c", code),
                    "into": "landing_target_now", "parse": "json",
                    "allow_exit": [0]},
            "at": "enter",
        }],
    }


def _flow(tmp_path, landing=None, landing_now=None) -> Dict[str, Any]:
    """The chart ``_chart`` compiles, as the dict it dumps.

    Split out so a test can inspect the steps the drive really execs
    (``test_the_drive_runs_no_program_off_the_host_path``) instead of parsing
    the compiled chart back.
    """
    doc = _doc()
    land = doc["procedures"]["land"]
    align = _find(land["body"], "id", "align")
    cycle = copy.deepcopy(_find(land["body"], "id", "request-cycle"))
    assert align is not None and cycle is not None, "land lost align or request-cycle"
    # the landing wait (claunch-az237.20): the body is the await-landing choice
    # with its real rebase / remeasure routes; the run ends on landed. The
    # watch probe, the typed signals and the steps after the loop are other
    # modules' to pin.
    wait = _find(cycle, "id", "landing-watch-loop")
    assert "self_answer" not in wait["loop"]   # no cap to extend
    choose = _find(wait["loop"]["do"], "id", "await-landing")
    opts = choose["choose"]["options"]
    choose["choose"]["options"] = {
        "landed": {"description": "landed",
                   "then": {"return": "landed", "value": {"merge": "'m1'"}}},
        "rebase": opts["rebase"],
        "remeasure": opts["remeasure"],
    }
    wait["loop"]["do"] = [choose]
    # the cycle's steps after the wait (confirm-landed, landing-status, the
    # landed return) are other modules' to pin, and the choice's ``landed``
    # returns from ``land`` directly, so this drive never reaches them.
    # the round report's async invoke (claunch-1uvx5.6) is test_round_report_flow's
    # to pin; without its await (cut below) the compiler refuses the handle.
    keep = [s for s in cycle["loop"]["do"]
            if not (isinstance(s, dict) and s.get("id") == "round-report-early")][:3]
    assert keep[1] == "landing-nudge"   # the request nudge, right after the request
    cycle["loop"]["do"] = keep
    # the stand-ins keep the real result schemas: a renamed field must break here
    nodes = {k: _stub(k, doc["nodes"][k]["returns"]) for k in STUBBED}
    nodes["integration-request"] = _stub("request", {"ok": {}, "retry": {}})
    # the request nudge runs right after the request (claunch-az237.20)
    nodes["landing-nudge"] = _stub("landing-nudge", {"ok": {"route": "str"}})
    nodes["peer-review"] = _stub("peer-review", {"ok": {}})
    # claunch-6h3qc: the routing re-reads the landing-target gate right before
    # integration-gate-route. None means "the same answer the entry saw"; a
    # test that wants the values to change mid-round passes its own.
    fresh = landing_now if landing_now is not None else (landing if landing is not None else NOT_EXEMPT)
    nodes["landing-target-now"] = _landing_target_now(fresh)
    flow = {
        "cflow": 2, "name": "request-cycle-drive",
        "returns": land["returns"],
        # the gate is measured through merge-measure (claunch-1uvx5.5); a moved
        # worktree sends every measure to the merge-ready task, which this
        # drive scripts. The probe's own routes are pinned in
        # tests/test_merge_ready_stale_gate.py.
        "data": {"workspace_move": {"worktree": "/elsewhere"},
                 # the round-entry answer remote-setup binds (claunch-cevpi);
                 # None is a run that never measured it
                 "landing_target": landing,
                 "merge_gate": {"code": None, "verdict": None, "target": None,
                                "output": None, "by": None}},
        "procedures": {
            "merge-measure": _keyed(doc["procedures"]["merge-measure"]),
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
    return flow


def _chart(tmp_path, landing=None, landing_now=None):
    flow = _flow(tmp_path, landing=landing, landing_now=landing_now)
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _gate(code: int) -> Dict[str, Any]:
    return {"code": code, "verdict": f"code {code}", "target": "master", "output": ""}


def _valid(state: str) -> Dict[str, Any]:
    return {"state": state, "tip": "b1", "target": "t1", "evidence": "preview p1"}


def _drive(tmp_path, monkeypatch, script: Dict[str, List[Any]], awaits=(),
           landing=None, landing_now=None):
    """Answer each task from ``script`` in turn and the await choice from
    ``awaits`` (as the driver). Returns the labels reached and the final
    status. ``landing`` is the round-entry landing-target answer bound as
    ``data.landing_target``; ``landing_now`` is the routing-time re-read
    (None: the same answer)."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_chart(tmp_path, landing=landing, landing_now=landing_now),
                       caps={}, **kw)
    answers = {k: list(v) for k, v in script.items()}
    # the request nudge is not under test here: it reports queued, once per
    # request (a test may cycle the loop more than once)
    answers.setdefault("landing-nudge", [{"route": "queued"}] * 8)
    awaits = list(awaits)
    path: List[str] = []
    for _ in range(80):
        if st.get("status") in ("waiting_approval",):
            path.append("LIMIT")
            break
        choices = {c["label"]: c for c in st.get("choices", [])}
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
                    "merge-ready", "integration-request", "landing-nudge", "await-landing"]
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
                    "landing-nudge", "await-landing"]


@pytest.mark.parametrize("landing", [EXEMPT, EXEMPT_EMERGENCY])
def test_an_exempt_run_requests_on_a_moved_baseline_without_a_preview(
        tmp_path, monkeypatch, landing):
    """Completion criterion 1 (claunch-6h3qc): a receiver that exempts the
    pre-landing measurement -- ``use_preview_test=false`` or
    ``emergency_merge=true`` in the landing-target answer -- goes straight to
    the request on ``merge_ready`` 1 (baseline moved, merge clean).
    ``integration-validation`` (the preview merge) is not raised. The drive
    binds the re-read as the ``do: run`` record does (``{code, ..., value}``),
    so a guard reading one level above ``.value`` fails this test."""
    path, st = _drive(tmp_path, monkeypatch,
                      {"merge-ready": [_gate(0), _gate(1)],
                       "peer-review": [{}],
                       "integration-request": [{}]},
                      awaits=["landed"], landing=landing)
    assert path == ["merge-ready", "peer-review", "merge-ready",
                    "integration-request", "landing-nudge", "await-landing"]
    assert "integration-validation" not in path
    assert st["outcome"] == "landed"


def test_a_moved_baseline_without_the_exemption_still_previews(tmp_path, monkeypatch):
    """Completion criterion 2 (claunch-6h3qc): the defaults
    (use_preview_test=true, emergency_merge=false) keep the previous rule --
    a 1 runs ``integration-validation`` and the request leaves on the gate's 0."""
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(1), _gate(0)],
                      "peer-review": [{}],
                      "integration-validation": [_valid("ready")],
                      "integration-request": [{}]},
                     awaits=["landed"], landing=NOT_EXEMPT)
    assert path == ["merge-ready", "peer-review", "merge-ready",
                    "integration-validation", "merge-ready",
                    "integration-request", "landing-nudge", "await-landing"]


def test_an_exempt_run_still_validates_a_cannot_tell(tmp_path, monkeypatch):
    """Completion criterion 3 (claunch-6h3qc): only 1 is skipped. 2 (cannot
    tell) does not know what the target is, so ``integration-validation``
    still stands and decides between preview, retry and review."""
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(2), _gate(0)],
                      "peer-review": [{}],
                      "integration-validation": [_valid("ready")],
                      "integration-request": [{}]},
                     awaits=["landed"], landing=EXEMPT)
    assert path == ["merge-ready", "peer-review", "merge-ready",
                    "integration-validation", "merge-ready",
                    "integration-request", "landing-nudge", "await-landing"]


def test_an_exemption_turned_off_mid_round_still_previews(tmp_path, monkeypatch):
    """Completion criterion 4 (claunch-6h3qc, plan-accept condition 3): the
    exemption is read at routing time, not from the round's entry. The entry
    said exempt but the leader turned it off before the request -- the 1 must
    run ``integration-validation`` again. Without the fresh re-read this test
    reverses the defect instead of fixing it."""
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(1), _gate(0)],
                      "peer-review": [{}],
                      "integration-validation": [_valid("ready")],
                      "integration-request": [{}]},
                     awaits=["landed"], landing=EXEMPT, landing_now=NOT_EXEMPT)
    assert "integration-validation" in path
    assert path[-1] == "await-landing"


@pytest.mark.parametrize("landing_now", [UNREAD, {"code": 0, "value": {"owner": "leaf"}}])
def test_an_unread_exemption_still_previews_on_a_moved_baseline(
        tmp_path, monkeypatch, landing_now):
    """Completion criterion 5 (claunch-6h3qc): a gate that could not tell
    (exit 2) or an answer without the keys is not read as an exemption -- a 1
    keeps the preview. Measure is the safe default, the same fold tests-measure
    makes (claunch-cevpi)."""
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(1), _gate(0)],
                      "peer-review": [{}],
                      "integration-validation": [_valid("ready")],
                      "integration-request": [{}]},
                     awaits=["landed"], landing=EXEMPT, landing_now=landing_now)
    assert "integration-validation" in path


def test_the_exemption_branch_reads_the_fresh_value_under_value():
    """Static pin (claunch-6h3qc): the route reads the re-read record, and the
    values live under ``.value`` -- a guard one level up is null forever and
    only the non-exempt tests stay green (plan-accept condition 4)."""
    doc = _doc()
    cycle = _find(doc["procedures"]["land"]["body"], "id", "request-cycle")
    route = _find(cycle, "id", "integration-gate-route")
    branches = route["cond"]
    skip = [b for b in branches if isinstance(b, dict)
            and "landing_target_now" in str(b.get("if"))]
    assert len(skip) == 1, branches
    guard = skip[0]["if"]
    assert "code == 1" in guard, guard
    assert "landing_target_now.code == 0" in guard, guard
    assert "landing_target_now.value.use_preview_test" in guard, guard
    assert "landing_target_now.value.emergency_merge" in guard, guard
    assert skip[0]["then"] == []
    assert branches[-1].get("else") is not None
    assert branches.index(skip[0]) < len(branches) - 1
    # the re-read runs only on a moved baseline, and binds the record shape
    gate = _find(cycle, "id", "integration-landing-target")
    assert gate["cond"][0] == {"if": "$data.merge_gate.code == 1",
                               "then": "landing-target-now"}, gate["cond"]
    run = doc["nodes"]["landing-target-now"]["do"][0]["run"]
    assert run["into"] == "landing_target_now", run
    assert run["parse"] == "json", run
    assert run["allow_exit"] == [0, 1, 2], run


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
                    "merge-ready", "integration-request", "landing-nudge", "await-landing"]


def test_review_from_the_validation_reopens_submit(tmp_path, monkeypatch):
    path, _ = _drive(tmp_path, monkeypatch,
                     {"merge-ready": [_gate(0), _gate(1), _gate(0), _gate(0)],
                      "peer-review": [{}, {}],
                      "integration-validation": [_valid("review")],
                      "integration-request": [{}]},
                     awaits=["landed"])
    assert path.count("peer-review") == 2


def test_the_drive_runs_no_program_off_the_host_path():
    """claunch-m0cnx, claunch-ydx1e: the drive's ``do: run`` step must exec
    an interpreter this process already knows, never a name resolved through
    PATH.

    The sweep runs these tests under the daemon's PATH, which has no Git
    ``usr/bin``. A bare ``printf`` there failed with ``cannot execute
    'printf': [WinError 2]``, ``landing-target-now`` folded to ``fail``, and
    the ten path assertions in this module broke while the same module passed
    on a shell PATH -- so the defect is invisible to a run that merely looks
    green. This pins the argv itself: every ``cmd`` first element is either
    the running interpreter or a program the repository keeps on every host.
    """
    allowed = {"'git'", "'claunch'", "'uv'"}
    here = repr(_PY)
    flow = _flow(Path("."))
    found: List[str] = []

    def walk(node):
        if isinstance(node, dict):
            run = node.get("run")
            if isinstance(run, dict) and isinstance(run.get("cmd"), list) and run["cmd"]:
                found.append(run["cmd"][0])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(flow)
    assert found, "the drive's chart carries no do: run step"
    assert [p for p in found if p != here and p not in allowed] == [], found


def test_the_request_cycle_has_no_browser_route():
    """claunch-rq1x6: the browser job runs after landing, so the validation
    loop routes on no ``code == 6`` and holds no browser skip gate."""
    land = _doc()["procedures"]["land"]["body"]
    cycle = _find(land, "id", "request-cycle")
    text = yaml.safe_dump(cycle, allow_unicode=True)
    assert "code == 6" not in text
    assert _find(cycle, "id", "integration-browser-skip-gate") is None
    assert "browser-job" not in text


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
                    "landing-nudge", "await-landing",
                    "merge-ready", "integration-validation", "merge-ready",
                    "integration-request", "landing-nudge", "await-landing"]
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
    assert branches[-1] == {"else": "gate-cannot-tell"}
    assert any(b.get("then") == "rebase" and "code == 3" in b.get("if", "")
               for b in branches)
    assert any(b.get("if", "").endswith("code == 1") for b in branches)
    wait = _find(land, "id", "await-landing")
    assert wait["choose"]["options"]["remeasure"]["then"] == {"continue": "request-cycle"}
    assert wait["choose"]["options"]["rebase"]["then"] == {"continue": "submit"}
    assert _find(land, "id", "integration-browser-skip-gate") is None
    effects = doc["nodes"]["integration-validation"]["effects"]
    assert "git.rebase" not in effects
