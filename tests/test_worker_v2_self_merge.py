"""merge-by-agent: the worker lands its own branch when nobody can take it.

claunch-yzwut (user decision, thread th-f8d4c3). ``landing-target-gate``
asks a person what to do when the sixth landing check finds no session to
route the request to. Its fourth answer, ``merge-by-agent``, keeps the
round going: alignment, peer review and PR publication run as usual, and
``land``'s ``submit`` then takes ``self-merge-route`` instead of the request
and the wait.

``self-merge`` is "rebase, then merge", made robust against a moving target
and against conflicts:

* each attempt fixes one target tip ``T`` (``self-merge-prepare``: fetch,
  always ``git rebase T``, ``range-diff`` against the reviewed patches, the
  targeted tests on the new tip, the receiver re-check);
* ``self-merge-apply`` publishes only while the target is still ``T``
  (compare-and-swap) and answers ``moved`` otherwise;
* three attempts, written as a three-tier ``try`` -- a ``loop`` would stop at
  its ``max`` for a person (``loop_limit``), and the third ``moved`` has to
  end as ``blocked``.

What these tests drive is the real procedure body and the real
``self-merge-route`` from the packaged file, wrapped in the smallest chart
that has the shape they live in (``land``'s ``submit`` loop). The stand-ins
are the steps around it whose own behaviour other modules pin: peer review,
the landing request, and ``confirm-landed`` (a daemon probe in the real file).
"""

from __future__ import annotations

import contextlib
import copy
import functools
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


@functools.lru_cache(maxsize=None)
def _parsed_doc(text: str) -> Dict[str, Any]:
    return yaml.safe_load(text)


def _doc() -> Dict[str, Any]:
    # plain mappings: the drive chart is re-dumped with safe_dump. None of the
    # pieces read here carries a bare ``on:`` key (YAML 1.1 reads it as True).
    # The package file is parsed once per process (keyed by its text, so an
    # edit is re-read) and each caller gets its own copy to mutate.
    return copy.deepcopy(_parsed_doc(V2.read_text(encoding="utf-8")))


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


def _stub(title: str, returns: Dict[str, Any]) -> Dict[str, Any]:
    return {"title": title, "prompt": title, "done_when": title,
            "returns": returns, "effects": []}


def _chart(tmp_path):
    """``self-merge`` and ``self-merge-route`` from the packaged file inside a
    ``land`` whose ``submit`` is peer review -> self-merge-route -> request."""
    doc = _doc()
    procs = doc["procedures"]
    route = _find(procs["land"]["body"], "id", "self-merge-route")
    assert route is not None, "land lost self-merge-route"
    nodes = {k: doc["nodes"][k] for k in
             ("self-merge-prepare", "self-merge-apply", "self-merge-record")}
    nodes["peer-review"] = _stub("peer review", {"ok": {}})
    nodes["integration-request"] = _stub("request", {"ok": {}})
    nodes["landed"] = _stub("landed", {"ok": {"tip": "str", "merge": "str",
                                               "target": "str"}})
    flow = {
        "cflow": 2, "name": "self-merge-drive",
        "data": {"self_merge": {"armed": False, "reason": None},
                 # ``worktree`` rides in the record (gds6-zvwm.3.3.1): every
                 # step that writes ``data.landing`` whole must carry it, or a
                 # self-merge round silently loses the checkout the landing
                 # gate reads. It is here so the retip below can be measured --
                 # with the key absent, a dropped wiring answers ``None`` and
                 # no test notices.
                 "landing": {"medium": "pr", "remote": "origin", "repo": "h/o/r",
                             "base": "master", "pr_url": None, "pr_number": 7,
                             "tip": "b0", "status": "open",
                             "worktree": "/w/self-merge-round"},
                 "claim": {"issue": "x-1", "how": "claimed"}},
        "procedures": {
            "self-merge": procs["self-merge"],
            "self-merge-arm": procs["self-merge-arm"],
            "confirm-landed": {"body": ["landed"]},
            # the real procedure: every landed branch writes the final status
            # into ``data.landing`` right after the check (claunch-ijkge.4.1.1)
            "landing-status": procs["landing-status"],
            # the real procedure: prepare's rebased tip goes into
            # ``data.landing.tip`` before apply reads it (gds6-zvwm.2)
            "landing-retip": procs["landing-retip"],
            "land": {
                "returns": procs["land"]["returns"],
                "body": [
                    {"id": "arm", "call": "self-merge-arm",
                     "with": {"armed": True, "reason": "person picked merge-by-agent"},
                     "bind": "self_merge"},
                    {"id": "submit", "loop": {"while": "true", "max": 5, "do": [
                        "peer-review", route, "integration-request",
                        {"return": "blocked", "value": {"reason": "requested"}}]}}],
            },
        },
        "nodes": nodes,
        # land's outcome is the run's: a finished run's status carries it as
        # ``outcome``/``value`` (its data and results are no longer shown)
        "body": [{"id": "land-call", "call": "land", "bind": "land_out"}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


PREPARED = {"target": "master", "target_tip": "t0", "tip": "b1", "reviewed_tip": "b0",
            "range_diff": "같음: = 1줄, reviewed b0 -> tip b1", "tests": "12 passed"}

#: The board a reviewed round carries: one review pass at the tip that was
#: reviewed.
REVIEWED = "REVIEWED: pass @ b0c1d2e (s7091-rev, peer-review ask2-d474d665)"


def _review_runner(comments, calls: Optional[List[int]] = None):
    """A ``verify_runner`` that answers ``self-merge-prepare``'s verify by
    calling the packaged gate's own ``main`` with ``comments`` as the board.

    The decision under test is the gate's, not a re-statement of it here: a
    runner that recomputed the rule would keep passing after the gate changed
    (``.claude`` memory: probe-must-replay-real-decision). ``main`` is called
    in-process so no daemon and no board are needed; every other command the
    run issues is passed through to the real runner, which is what the
    stand-ins around this step expect.

    ``runner.calls`` lists the exit codes the gate answered. A test reads it
    to tell "the guard let this through" apart from "the guard was never
    asked" -- which is the difference between the ok case and the step's
    ``verify`` having been dropped from the definition.
    """
    from claude_launcher.gates import review_marker as gate

    calls = calls if calls is not None else []

    def runner(cmd, cwd, env, timeout):
        command = cmd if isinstance(cmd, str) else " ".join(str(x) for x in cmd)
        if "gate review-marker" in command:
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                code = gate.main(["--comments", json.dumps(comments)])
            calls.append(code)
            return code, buf_out.getvalue() + buf_err.getvalue()
        return runtime.default_verify_runner(cmd, cwd, env, timeout)

    runner.calls = calls
    return runner


def _drive(tmp_path, monkeypatch, script: Dict[str, List[Any]], comments=None,
           calls: Optional[List[int]] = None):
    """Run the chart. ``script`` maps a short label to the (outcome, value)
    answers it gives in turn; a label not in it answers ok with a stub value.
    Returns the labels reached in order and the final status.

    ``self-merge-prepare`` now carries a ``verify`` (``claunch gate
    review-marker``, claunch-mhydc), so every ok report of it runs a command
    before it applies. ``comments`` is the issue's board as the gate reads it:
    the runner below calls the gate's own ``main`` with that list, so the
    decision under test is the packaged one and not a copy of it here.
    """
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    runner = _review_runner(comments if comments is not None else [REVIEWED], calls=calls)
    st = runtime.start(_chart(tmp_path), caps={}, **kw)
    path: List[str] = []
    answers = {k: list(v) for k, v in script.items()}
    for _ in range(100):
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        if answers.get(label):
            outcome, value = answers[label].pop(0)
        elif label == "self-merge-prepare":
            outcome, value = "ok", PREPARED
        elif label == "self-merge-apply":
            outcome, value = "ok", {"merge": "m1", "tip": "b1", "target": "master"}
        elif label == "landed":
            outcome, value = "ok", {"tip": "b1", "merge": "m1", "target": "master"}
        elif label == "self-merge-record":
            outcome, value = "ok", {"merge": "m1"}
        else:
            outcome, value = "ok", {}
        st = runtime.report(task["instance"], outcome, value, verify_runner=runner, **kw)
        if st.get("verifying"):
            runtime.verify_join(30)
            st = runtime.status(**kw)
        if st.get("tasks") and st["tasks"][0].get("last_verify"):
            break  # the step's verify refused the report: nothing more to answer
    return path, runtime.status(**kw)


def _land(st) -> Dict[str, Any]:
    # a non-ok outcome at the top ends the run "failed" and keeps the outcome
    assert st["status"] in ("done", "failed"), st
    return {"outcome": st["outcome"], "value": st["value"] or {}}


def test_a_clean_attempt_lands_and_records_the_unrun_sweep(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch, {})
    assert path == ["peer-review", "self-merge-prepare", "self-merge-apply",
                    "landed", "self-merge-record"], path
    assert _land(st)["outcome"] == "landed", _land(st)
    assert _land(st)["value"]["merge"] == "m1"
    # the request is never filed on this path
    assert "integration-request" not in path


def test_a_moved_target_starts_the_attempt_over_from_the_fetch(tmp_path, monkeypatch):
    """compare-and-swap refused once: the second attempt fixes a new T and
    rebases again before it publishes."""
    path, st = _drive(tmp_path, monkeypatch, {
        "self-merge-apply": [("moved", {"reason": "master moved t0 -> t1"})]})
    assert path.count("self-merge-prepare") == 2, path
    assert path.count("self-merge-apply") == 2, path
    assert _land(st)["outcome"] == "landed", _land(st)


def test_three_moved_targets_end_blocked_instead_of_waiting_on_a_loop_limit(
        tmp_path, monkeypatch):
    moved = ("moved", {"reason": "moved"})
    path, st = _drive(tmp_path, monkeypatch, {"self-merge-apply": [moved, moved, moved]})
    assert path.count("self-merge-apply") == 3, path
    assert "landed" not in path, path
    assert _land(st)["outcome"] == "blocked", _land(st)
    assert "세 번" in _land(st)["value"]["reason"]
    assert not st.get("loop_limits"), st.get("loop_limits")


def test_a_rebase_that_changed_the_patches_goes_back_to_review(tmp_path, monkeypatch):
    """range-diff found a changed patch: submit runs again from the top, so the
    new tip is reviewed before anything is merged."""
    path, st = _drive(tmp_path, monkeypatch, {
        "self-merge-prepare": [("review", {"reason": "range-diff: 1 patch changed"})]})
    assert path[:3] == ["peer-review", "self-merge-prepare", "peer-review"], path
    assert path.index("self-merge-apply") > 2, path
    assert _land(st)["outcome"] == "landed", _land(st)


def test_a_receiver_that_appeared_hands_the_round_back_to_the_request(
        tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch, {
        "self-merge-prepare": [("target", {"reason": "owner s29"})]})
    assert "self-merge-apply" not in path, path
    assert "integration-request" in path, path
    # the round lands through the request (the stand-in ends land blocked)
    assert _land(st)["value"]["reason"] == "requested", _land(st)


def test_an_unresolved_conflict_or_red_targets_is_rework(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch, {
        "self-merge-prepare": [("rework", {"reason": "conflict in a.py", "rework": True})]})
    assert "self-merge-apply" not in path, path
    assert _land(st)["outcome"] == "rework", _land(st)


def test_a_dirty_target_checkout_is_blocked_and_not_retried(tmp_path, monkeypatch):
    path, st = _drive(tmp_path, monkeypatch, {
        "self-merge-apply": [("blocked", {"reason": "root checkout has changes"})]})
    assert path.count("self-merge-apply") == 1, path
    assert _land(st)["outcome"] == "blocked", _land(st)


# --------------------------------------------------------------------------- #
# the review-marker guard actually blocks (claunch-mhydc)
#
# ``self-merge-prepare`` step 1 is a guard: a branch with no standing review
# pass must not reach ``self-merge-apply``. It was prose only, and in the round
# that filed the issue the marker was already on the board, so the blocked
# branch had never run -- nothing distinguished a guard that works from one
# that does not answer. These three measure the blocked branch: the step's
# verify is ``claunch gate review-marker``, and each case hands it a board.
# --------------------------------------------------------------------------- #
def _blocked_by_review(path, st, calls) -> str:
    """The prepare task is still active with a failed verify, nothing merged.

    ``calls`` must hold the gate's refusal: without it, this would read the
    same either way -- a step whose ``verify`` was deleted and one whose guard
    answered no both leave the task active. Asserting the gate ran (and
    refused) is what makes the three cases measure the guard.
    """
    assert "self-merge-apply" not in path, path
    assert st["tasks"], st
    task = st["tasks"][0]
    assert task["label"].rsplit("/", 1)[-1] == "self-merge-prepare", task["label"]
    last = task.get("last_verify")
    assert last and last["exit"] != 0, last
    assert calls and calls[-1] == 1, calls
    return str(last.get("tail") or "")


def test_a_board_with_no_review_marker_blocks_the_self_merge(tmp_path, monkeypatch):
    """No ``REVIEWED: pass`` at all: the guard answers blocked, so the round
    neither applies its merge nor records one."""
    calls: List[int] = []
    path, st = _drive(tmp_path, monkeypatch, {}, comments=["SELF-QUEUED: from x-1"],
                      calls=calls)
    tail = _blocked_by_review(path, st, calls)
    assert "blocked" in tail and "REVIEWED: pass" in tail, tail
    assert "self-merge-record" not in path, path


def test_a_change_request_after_the_pass_blocks_the_self_merge(tmp_path, monkeypatch):
    """A pass, then a later ``CHANGES REQUESTED @``: the last marker is the
    change request, so the review that passed does not stand."""
    calls: List[int] = []
    path, st = _drive(tmp_path, monkeypatch, {}, comments=[
        REVIEWED, "CHANGES REQUESTED @ b0c1d2e: 이름을 고쳐라 (s7091-rev)"], calls=calls)
    tail = _blocked_by_review(path, st, calls)
    assert "CHANGES REQUESTED" in tail, tail


def test_a_pass_alone_lets_the_self_merge_through(tmp_path, monkeypatch):
    """The guard's ok branch: a standing pass, nothing after it. The gate is
    asserted to have been asked and to have said yes -- a step that lost its
    ``verify`` would land this branch with nothing having checked it."""
    calls: List[int] = []
    path, st = _drive(tmp_path, monkeypatch, {}, comments=[REVIEWED], calls=calls)
    assert calls == [0], calls
    assert path[:3] == ["peer-review", "self-merge-prepare", "self-merge-apply"], path
    assert _land(st)["outcome"] == "landed", _land(st)


# --------------------------------------------------------------------------- #
# the landing record follows the rebase (gds6-zvwm.2)
# --------------------------------------------------------------------------- #
def _rendered(placeholder: str, value: str) -> List[str]:
    """What ``self-merge-apply``'s packaged prompt reads once ``placeholder``
    is ``value``: every source line that carries it, from the reference up
    to the next reference or the line end, whitespace collapsed. The
    expectation is read from the definition, so a reworded prompt does not
    break it -- only a reference that stops being substituted does."""
    out = []
    for line in _doc()["nodes"]["self-merge-apply"]["prompt"].splitlines():
        if placeholder in line:
            tail = line[line.index(placeholder) + len(placeholder):]
            if "${" in tail:
                tail = tail[:tail.index("${")]
            out.append(" ".join((value + tail).split()))
    assert out, placeholder
    return out


def _until_apply(tmp_path, monkeypatch, prepared: List[Dict[str, Any]],
                 moved: int = 0):
    """Drive to the ``moved``-th+1 ``self-merge-apply``; return its status."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    st = runtime.start(_chart(tmp_path), caps={}, **kw)
    preps = list(prepared)
    runner = _review_runner([REVIEWED])
    for _ in range(50):
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        if label == "self-merge-apply":
            if moved == 0:
                return st, task
            moved -= 1
            st = runtime.report(task["instance"], "moved", {"reason": "moved"}, **kw)
            continue
        value = preps.pop(0) if label == "self-merge-prepare" else {}
        st = runtime.report(task["instance"], "ok", value, verify_runner=runner, **kw)
        if st.get("verifying"):
            runtime.verify_join(30)
            st = runtime.status(**kw)
    raise AssertionError("never reached self-merge-apply")


def test_the_rebased_tip_replaces_the_reviewed_tip_in_the_landing_record(
        tmp_path, monkeypatch):
    """PR #965: prepare rebased 173571070 to 3e537ff2d and apply merged the
    new tip, but data.landing.tip stayed on the reviewed one, so the landing
    evidence named a commit that was never merged."""
    st, task = _until_apply(tmp_path, monkeypatch, [PREPARED])
    landing = st["data"]["landing"]
    assert landing["tip"] == "b1", landing
    # every other field of the record is carried as it was
    assert (landing["pr_number"], landing["repo"], landing["status"]) == (7, "h/o/r", "open")
    # including the worktree: the retip rewrites ``data.landing`` whole, so a
    # dropped wiring here leaves the landing gate with no checkout to read
    # (gds6-zvwm.3.3.1 -- the reviewer's mutant: delete this line's wiring and
    # every other self-merge test stays green)
    assert landing["worktree"] == "/w/self-merge-round", landing
    # apply's compare-and-swap is spelled with that tip, and the prompt shows
    # the reviewed tip and the range-diff it was checked with
    prompt = " ".join(task["prompt"].split())
    for ref, value in (("${data.landing.tip}", "b1"),
                       ("${result['self-merge-prepare'].value.reviewed_tip}", "b0"),
                       ("${result['self-merge-prepare'].value.range_diff}",
                        PREPARED["range_diff"])):
        for want in _rendered(ref, value):
            assert want in prompt, (want, prompt)


def test_a_second_attempt_carries_its_own_rebased_tip(tmp_path, monkeypatch):
    second = dict(PREPARED, target_tip="t1", tip="b2")
    st, _ = _until_apply(tmp_path, monkeypatch, [PREPARED, second], moved=1)
    assert st["data"]["landing"]["tip"] == "b2", st["data"]["landing"]


def test_apply_reads_the_landing_record_for_the_tip_it_publishes():
    node = _doc()["nodes"]["self-merge-apply"]
    assert "${data.landing.tip}" in node["prompt"]
    assert "${result['self-merge-prepare'].value.tip}" not in node["prompt"]
    prep = _doc()["nodes"]["self-merge-prepare"]
    assert "range_diff" in prep["returns"]["ok"], prep["returns"]


def test_every_attempt_retips_between_prepare_and_apply():
    body = _doc()["procedures"]["self-merge"]["body"]
    seqs = []

    def walk(tree):
        if isinstance(tree, dict):
            if "try" in tree:
                seqs.append(tree["try"]["seq"])
            for v in tree.values():
                walk(v)
        elif isinstance(tree, list):
            for v in tree:
                walk(v)
    walk(body)
    assert len(seqs) == 3, seqs
    for seq in seqs:
        assert seq[0] == "self-merge-prepare" and seq[2] == "self-merge-apply", seq
        assert seq[1]["call"] == "landing-retip" and seq[1]["bind"] == "landing", seq
        assert seq[1]["with"]["tip"] == "$result['self-merge-prepare'].value.tip", seq


# --------------------------------------------------------------------------- #
# the packaged definition's own wiring
# --------------------------------------------------------------------------- #
def test_only_an_armed_round_reaches_the_self_merge():
    route = _find(_doc()["procedures"]["land"]["body"], "id", "self-merge-route")
    [armed, other] = route["cond"]
    assert armed["if"] == "$data.self_merge.armed == true", armed
    assert other["else"] == [], other


def test_every_land_starts_unarmed():
    """The mark is per round: the person's decision (landing_route) outlives
    the round, the mark does not -- or a later round with a receiver would
    merge on its own."""
    body = _doc()["procedures"]["land"]["body"]
    first = body[0]
    assert first["id"] == "self-merge-reset", first
    assert first["call"] == "self-merge-arm" and first["with"] == {"armed": False}, first
    assert first["bind"] == "self_merge", first


def test_the_gate_answer_arms_the_round():
    """Two answers come back ``ok`` now: ``merge-by-agent`` and ``retry``
    (claunch-304cj). Only the first is a self landing, so the node after the
    call reads the gate's ``self_merge`` value instead of assuming the ok
    answer was merge-by-agent."""
    doc = _doc()
    tree = _find(doc["procedures"]["land"]["body"], "id", "landing-target")
    miss = _find(tree, "id", "landing-target-reroute")["cond"][-1]["else"]
    ids = [n.get("id") for n in miss]
    assert ids == ["landing-target-ask", "landing-target-arm"], ids
    assert miss[1]["with"]["armed"] == "$data.landing_route.self_merge", miss[1]
    assert miss[1]["bind"] == "self_merge", miss[1]
    gate = doc["procedures"]["landing-target-gate"]
    # The answers' trees are the catch outside the 300-second window
    # (claunch-az237.6); each ends with the gate's own return.
    answers = _find(gate["body"], "id", "landing-target-decide")["catch"]

    def ret(name):
        [r] = [step for step in answers[name] if "return" in step]
        return r
    # merge-by-agent's ok carries the mark; retry's ok (and the no-answer
    # re-measure's) clears it, because a round with a receiver lands through
    # the request
    assert ret("answer-merge-by-agent")["value"]["decision"] == "merge-by-agent"
    assert ret("answer-merge-by-agent")["value"]["self_merge"] is True
    for name in ("answer-retry", "answer-timeout"):
        assert ret(name)["return"] == "ok", name
        assert ret(name)["value"]["self_merge"] is False, name


def test_the_record_step_marks_the_unrun_sweep_and_tells_the_leader():
    """D4: the worker does not run T2, and says so where it is read back --
    the issue (two markers) and the leader (one fyi). The markers avoid the
    three words the landing's fourth check reads as a brake."""
    node = _doc()["nodes"]["self-merge-record"]
    prompt = " ".join(node["prompt"].split())
    assert "merged <머지 해시>" in prompt
    assert "SWEEP NOT RUN: self-merge <머지 해시>" in prompt
    assert "leader 역할 세션이 있으면 그 세션에 fyi" in prompt
    assert "「SWEEP NOT RUN」" in prompt
    done = " ".join(node["done_when"].split())
    assert "`SWEEP NOT RUN: self-merge <머지 해시>`" in done
    assert "fyi의 메시지 id나 리더가 없다는 사실" in done
    assert set(node["effects"]) >= {"board.write", "mesh.send"}, node["effects"]
    assert "마커에 BLOCKED·HOLD·CHANGES REQUESTED를 넣지 않는다" in prompt


def test_the_apply_step_declares_a_merge_without_a_fixed_target():
    """claunch-yzwut.1: the merge target is ``$data.landing.base`` -- a stacked
    child's is its parent's stack branch -- and an effect target is a static
    string. An untargeted ``git.merge`` hits every target in the check
    (``_effect_hits``), so the master ban still warns on this node."""
    from claude_launcher.cflow2 import check
    effects = _doc()["nodes"]["self-merge-apply"]["effects"]
    merges = [e for e in effects if check.split_effect(e)[0] == "git.merge"]
    assert merges == ["git.merge"], effects
    assert check._effect_hits("git.merge", "git.merge", "master")


def test_the_merge_step_is_compare_and_swap():
    prompt = " ".join(_doc()["nodes"]["self-merge-apply"]["prompt"].split())
    assert "--match-head-commit" in prompt
    assert "merge --ff-only M" in prompt
    assert "git update-ref refs/heads/<기준> M T" in prompt
    assert "moved" in prompt
    prep = " ".join(_doc()["nodes"]["self-merge-prepare"]["prompt"].split())
    assert "항상 `git rebase T`" in prep
    assert "git range-diff" in prep
    assert "claunch gate landing-target --connect --json" in prep  # claunch-0poel


# --------------------------------------------------------------------------- #
# claunch-pxir7.5: the pr merge re-reads the target right before it merges
# --------------------------------------------------------------------------- #
def _pr_step(prompt: str) -> str:
    """The ``· pr:`` bullet of apply's prompt, up to the ``· local:`` one."""
    start = prompt.index("· pr:")
    return prompt[start:prompt.index("· local:", start)]


def test_the_pr_merge_re_reads_the_target_before_it_merges():
    """``--match-head-commit`` pins the head only. pxir7.3 merged while master
    moved 93e896362 -> d1877e398, onto a base nobody had measured. The pr step
    reads the target with ``git ls-remote`` first and answers ``moved`` when it
    is not the T prepare pinned -- the procedure's next attempt then fixes a
    new T and rebases, range-diffs and re-measures on it."""
    pr = " ".join(_pr_step(_doc()["nodes"]["self-merge-apply"]["prompt"]).split())
    check = pr.index("git ls-remote ${data.landing.remote} refs/heads/<기준>")
    merge = pr.index("gh pr merge")
    assert check < merge, pr
    between = pr[check:merge]
    assert "T와 다르면" in between and "**moved**" in between, between
    # the merge is spelled once, after the check: no second path skips it
    assert pr.count("gh pr merge") == 1, pr


def test_the_pr_merge_reads_remote_and_target_from_the_run_not_a_fixed_name():
    """A stacked child's target is its parent's stack branch, and the remote
    is whatever remote-setup found: neither is spelled as origin/master."""
    pr = _pr_step(_doc()["nodes"]["self-merge-apply"]["prompt"])
    for fixed in ("origin/master", "origin master", "refs/heads/master"):
        assert fixed not in pr, fixed
    assert "${data.landing.remote}" in pr


def test_a_base_that_moved_inside_the_merge_is_recorded_and_not_undone():
    """GitHub has no base-pinning merge argument, so the seconds between the
    check and the merge stay open. When M^1 is not T the merge stands (an
    undo is one more write to the target) and apply's report carries the
    drift in an optional ``base_drift`` field."""
    apply = _doc()["nodes"]["self-merge-apply"]
    assert apply["returns"]["ok"]["base_drift"] == "str?", apply["returns"]


def test_apply_names_the_pinned_target_and_remote_of_its_own_attempt(
        tmp_path, monkeypatch):
    """The ls-remote compares against prepare's T of *this* attempt: after a
    moved, the second apply's prompt carries the second T."""
    target_tip = "${result['self-merge-prepare'].value.target_tip}"
    st, task = _until_apply(tmp_path, monkeypatch, [PREPARED])
    prompt = " ".join(task["prompt"].split())
    for want in _rendered(target_tip, "t0") + _rendered("${data.landing.remote}", "origin"):
        assert want in prompt, (want, prompt)
    second = dict(PREPARED, target_tip="t1", tip="b2")
    again = tmp_path / "again"
    again.mkdir()
    st, task = _until_apply(again, monkeypatch, [PREPARED, second], moved=1)
    prompt = " ".join(task["prompt"].split())
    for want in _rendered(target_tip, "t1"):
        assert want in prompt, (want, prompt)


def test_a_base_moved_answer_reruns_rebase_range_diff_and_tests(tmp_path, monkeypatch):
    """The answer the new check gives is the existing ``moved``: the next
    attempt starts at prepare (fetch, rebase T, range-diff, targeted tests)
    and only then reaches apply again."""
    path, st = _drive(tmp_path, monkeypatch, {
        "self-merge-apply": [("moved", {"reason": "base moved: T t0 → t1"})]})
    first = path.index("self-merge-apply")
    assert path[first + 1] == "self-merge-prepare", path
    assert path.count("self-merge-apply") == 2, path
    assert _land(st)["outcome"] == "landed", _land(st)


# --------------------------------------------------------------------------- #
# claunch-yzwut.1: a replayed merge-by-agent goes on only on a measured "none"
# --------------------------------------------------------------------------- #
def _retry_chart(tmp_path):
    """The packaged ``landing-target-retry`` wait and ``landing-target-reroute``
    cond after a replayed ``merge-by-agent`` has armed the round. The gate the
    else asks is a stand-in that answers ``merge-by-agent`` (the one answer
    that comes back ok); ``after`` marks that the branch finished ok."""
    doc = _doc()
    land = doc["procedures"]["land"]["body"]
    retry = _find(land, "id", "landing-target-retry")
    reroute = _find(land, "id", "landing-target-reroute")
    assert retry is not None and reroute is not None
    # a bare ``on:`` loads as True under YAML 1.1; put the key back for the re-dump
    retry = {("on" if k is True else k): v for k, v in retry.items()}
    nodes = {"gate-asked": _stub("gate asked", {"ok": {"decision": "str", "reason": "str"}}),
             "after": _stub("after", {"ok": {}})}
    flow = {
        "cflow": 2, "name": "self-merge-retry-drive",
        "inputs": {"relation": {"type": "string", "default": "stacked"}},
        "data": {"self_merge": {"armed": False, "reason": None},
                 "landing_route": {"decision": None, "reason": None}},
        "procedures": {
            "self-merge-arm": doc["procedures"]["self-merge-arm"],
            "landing-target-gate": {
                "params": {"relation": {"type": "str", "default": "stacked"}},
                "returns": {"ok": {"decision": "str", "reason": "str"}},
                "body": [{"id": "gate-call", "seq": ["gate-asked"]},
                         {"return": "ok",
                          "value": {"decision": "merge-by-agent",
                                    "reason": "person picked merge-by-agent"}}]},
        },
        "nodes": nodes,
        "body": [{"id": "replay-arm", "call": "self-merge-arm",
                  "with": {"armed": True, "reason": "replayed"}, "bind": "self_merge"},
                 retry, reroute, "after"],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _drive_retry(tmp_path, monkeypatch, exit_code: int):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "r"}
    st = runtime.start(_retry_chart(tmp_path), caps={}, now=1.0, **kw)
    path: List[str] = []
    for t in (1.0, 61.0, 121.0, 181.0, 241.0):
        st = runtime.wait_tick(t, probe_runner=lambda probe, cwd, *a, **k: (exit_code, ""), **kw)
    for _ in range(10):
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        st = runtime.report(task["instance"], "ok",
                            {"decision": "merge-by-agent", "reason": "r"} if label == "gate-asked" else {},
                            now=300.0, **kw)
    return path, runtime.status(**kw)


def test_a_replayed_answer_goes_on_unasked_when_every_re_measure_says_none(
        tmp_path, monkeypatch):
    """Three 1s run the clock out (timeout): "no receiver" was measured this
    round, which is the premise the person's merge-by-agent rests on."""
    path, st = _drive_retry(tmp_path, monkeypatch, 1)
    assert path == ["after"], path


def test_a_replayed_answer_is_asked_again_when_the_re_measure_cannot_decide(
        tmp_path, monkeypatch):
    """Three 2s end the wait undecidable: "no receiver" was not measured, so
    the round does not merge on the stored answer -- it asks the person, and a
    renewed merge-by-agent arms it again."""
    path, st = _drive_retry(tmp_path, monkeypatch, 2)
    assert path == ["gate-asked", "after"], path
