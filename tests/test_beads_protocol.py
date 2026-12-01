"""The improv workflows and the board: one rule block, and who may do what.

The beads board became the system of record for work items after a shift
in which the leader kept the integration queue in its own context — and
lost a hand-off, a reassignment and a merge order to that. The rule that
fixes it is prose in three workflows (worker, leader, mid) across two
layers, which is exactly the kind of text that drifts one file at a time.
So the shared block is compared byte-for-byte across its copies, and the
role-specific halves are checked by the step graph each role walks.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_launcher.cflow import model, state as state_mod

PROJECT_OVERRIDES = Path(__file__).resolve().parents[1] / ".claunch" / "workflows"

#: The shared block starts at this marker and runs to the end of ``intake``'s
#: instructions; the worker's bundled copy is the reference the others are
#: compared against.
BLOCK_START = "── beads(br) 규칙 — 공통 ──"


def _bundled(name: str) -> Path:
    return Path(dict(state_mod.bundled_workflows())[name])


def _block(path: Path) -> str:
    text = model.load(path).steps["intake"].instructions
    start = text.find(BLOCK_START)
    assert start >= 0, f"{path.name} has no beads rule block"
    return text[start:]


# --------------------------------------------------------------------------- #
# one block, five files
# --------------------------------------------------------------------------- #
def test_the_improv_workflows_share_one_beads_rule_block():
    """Every copy, one rule. A block edited in one place would teach two
    protocols under one name — the leader would wait for a transition the
    worker was never told to make."""
    reference = _block(_bundled("improv-worker"))
    for path in (
        _bundled("improv-leader"),
        _bundled("improv-pm"),
        PROJECT_OVERRIDES / "improv-worker.yaml",
        PROJECT_OVERRIDES / "improv-leader.yaml",
    ):
        assert _block(path) == reference, (
            f"{path} carries a beads rule block that differs from the "
            f"bundled worker's — the rule drifted"
        )


def test_the_block_sits_in_every_intake():
    """The block is read where a round begins, in each workflow."""
    for name in ("improv-worker", "improv-leader"):
        wf = model.load(_bundled(name))
        assert BLOCK_START in wf.steps["intake"].instructions, name


# --------------------------------------------------------------------------- #
# the worker: creates, claims, hands back — never closes
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_creates_its_own_issue_and_claims_it(layer):
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    from claude_launcher.daemon import beads as daemon_beads

    intake = model.load(path).steps["intake"].instructions
    # A goal typed into the worker's terminal is registered under the label
    # the daemon reads it back by; two spellings would split the two.
    assert daemon_beads.USER_DIRECT_LABEL in intake


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_takes_the_issue_before_it_starts_the_round(layer):
    """claunch-xhk15 (v2 side: claunch-7m40p): intake transitioned the round
    issue to in_progress without ever writing the assignee, so an issue that
    arrived with an empty one stayed unassigned -- the session queue
    (``beads list --assignee``) and the landing router (``in_review_probe``
    reads by assignee) could not find the round's request. The rule is the
    v2 ``issue-claim`` fragment's, unchanged: three take branches (empty,
    this session's, or the holder ended) write ``--assignee $CLAUNCH_SESSION``
    and then the round-start transition; a live other holder is joined with
    a JOINED comment and no transition. v1's other claim sites
    (issue-auto, issue-adopt, issue-create) already carry it; intake was the
    one that lost it."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    step = model.load(path).steps["intake"]
    intake = " ".join(str(step.instructions).split())

    # the three take branches and the take command
    assert "비었거나 이미 이 세션 것이거나 그 세션이 종료됐으면" in intake, layer
    assert "--assignee $CLAUNCH_SESSION" in intake, layer
    # the join branch leaves the holder's assignee and the transition alone
    assert "그 assignee를 덮지 않고 join한다" in intake, layer
    assert "JOINED: $CLAUNCH_SESSION" in intake, layer
    assert "상태 전이는 보유 세션의 것이므로 하지 않고" in intake, layer
    # the take precedes the round-start transition, and the prompt says why
    take_at = intake.index("그 assignee를 덮지 않고 join한다")
    assert take_at < intake.index(
        "--status in_progress --external-ref <run id>/<id>", take_at
    ), f"{layer}: the round-start transition comes before the claim"
    assert "in_review_probe" in intake, layer

    # the completion contract says the same thing as the instructions
    # (claunch-xhk15 review): it names the claim verdict and makes the
    # round-start transition conditional on holding the assignee, so a join
    # round does not have to break the instructions to satisfy done_when.
    done = " ".join(str(step.done_when).split())
    assert "assignee를 잡았는가" in done, layer
    assert "join했는가" in done, layer
    assert "이 세션이 assignee일 때만" in done, layer
    assert "join이면 JOINED 코멘트를 남기고 전이하지 않는다" in done, layer


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_every_take_names_the_holder_it_read(layer):
    """claunch-iz604: the take command alone is refused by bd.

    ``bd update <id> --assignee <me>`` (and ``bd assign``, ``--claim``,
    ``unclaim``) exits 1 on an issue another actor holds in_progress —
    ``cannot reassign <id>: held by "<holder>" (in_progress)`` — whether or
    not that holder took a lease. bd cannot see whether the holding session
    is alive, so the branch this rule exists for ("the holder ended") is
    exactly the branch its command refuses: this repository leaves the issue
    in_progress when a session ends on hold or failure.

    The measured way through without ``--force`` is the holder-aware
    transfer bd's own help recommends: ``--if-assignee <the assignee just
    read>`` passes (exit 0) and a stale read writes nothing (exit 13), so a
    mismatch re-reads and re-judges instead of clobbering a live claim.
    ``--force`` stays out: it also overrides a live claim, which is the
    misuse bd warns about.

    Every take site carries the same command and the same reason sentence,
    and each site's completion contract names the guard, so a copy that is
    edited without the other two fails here rather than in a round.

    claunch-92p15: the guarantee is not a liveness check, and the sentence
    now says what the verdict actually reads — the assignee from ``beads
    show`` and the survival of that assignee's session (``claunch
    sessions``). The old wording ("the verdict reads only the show result")
    is asserted absent as well, so restoring it fails this test instead of
    only escaping the new-wording assertion.
    """
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    command = (
        "--if-assignee \"<방금 읽은 assignee — 비었으면 ''>\""
        " --assignee $CLAUNCH_SESSION"
    )
    reason = "(exit 1, `held by`)"
    for site in ("intake", "issue-auto", "issue-adopt"):
        step = wf.steps[site]
        text = " ".join(str(step.instructions).split())
        assert command in text, (layer, site)
        assert reason in text, (layer, site)
        assert "exit 13" in text, (layer, site)
        assert "다시 읽어 take/join을 재판정한다" in text, (layer, site)
        assert "이 보증은 보유자의 생존을 확인하지 않는다" in text, (layer, site)
        assert "보증을 생존 검사로 쓰지 않는다" in text, (layer, site)
        assert "`claunch sessions`" in text, (layer, site)
        assert "두 입력으로 한다" in text, (layer, site)
        assert "오직 위에서 읽은 show 결과로" not in text, (layer, site)
        assert "--force는 쓰지 않는다" in text, (layer, site)
        done = " ".join(str(step.done_when).split())
        assert "--if-assignee 보증" in done, (layer, site)


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_settles_its_issue_before_branch_setup(layer):
    """A round reaches ``branch-setup`` only through an issue verdict.

    ``intake`` alone used to carry the issue rules, and a session that
    arrived with no assignment (no daemon issue, no ``--no-issue`` order)
    slid into work with nothing on the board. The check phase pins the
    four verdicts and who owns each: facts are the agent's (does an issue
    stand? which board answer did the creation request give?), while adopting
    somebody else's record and proceeding with no record at all are a
    person's — ``chooser: user`` records the agent's pick as a proposal
    only, so the ``none`` option confirmed by a person IS the explicit
    consent the round journals.

    The two no-issue verdicts are the fix for the answer that used to be
    one. Both mean "nothing is on the board for you" and they say opposite
    things about what to do with that, so a single verdict left the session
    inferring which was meant — and a session told "no issue" went to the
    board looking for one. ``no-issue-wait`` goes straight to work with no
    search; ``no-issue-auto`` goes to a branch that searches and takes,
    with no user gate, because the person answered at creation time.

    "Straight to work" stopped meaning "straight to ``branch-setup``" when
    the location check was added in front of it (claunch-vc5ma): every
    verdict now lands on ``workspace-check``, which judges whether this
    directory is the one the round's work belongs to and routes on to
    ``branch-setup`` either by machine or by a person's approval. What this
    test pins is unchanged -- a round still reaches the branch only through
    an issue verdict -- and the route it takes there is
    ``tests/test_workspace_gate.py``'s.
    """
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    assert wf.steps["intake"].next == "issue-check"
    check = wf.steps["issue-check"].select
    assert check.chooser == "agent"                  # four readable facts
    assert check.options["claimed"].next == "workspace-check"
    assert check.options["no-issue-wait"].next == "workspace-check"
    assert check.options["no-issue-auto"].next == "issue-auto"
    assert check.options["unclaimed"].next == "issue-search"
    # the auto branch is the one that has no user gate, so it says out loud
    # that it takes the issue itself and how
    auto = wf.steps["issue-auto"]
    assert auto.next == "workspace-check", (
        f"{layer}: the auto branch takes its own issue and then joins the "
        "same place issue-adopt does — routing it through issue-adopt "
        "instead would strand the round when the board has nothing worth "
        "taking, and routing it past branch-setup would leave it without a "
        "branch to work on"
    )
    # the search files the candidates the deciding person reads
    assert wf.steps["issue-search"].next == "issue-decision"
    decision = wf.steps["issue-decision"].select
    assert decision.chooser == "user", (
        f"{layer}: adopting a record or proceeding without one is a "
        "person's call — an agent chooser would let the round consent "
        "to itself"
    )
    # adopt and create are two transitions, not one edge with two labels
    # (2026-09-21, user). While they shared a `next`, the engine saw a single
    # edge and the difference survived only in the human's `reason` prose --
    # which is not a machine-readable input: `require_reason` guarantees the
    # reason is non-empty, not that an issue id is recoverable from it.
    assert decision.options["adopt"].next == "issue-adopt"
    assert decision.options["create"].next == "issue-create"
    assert decision.options["none"].next == "workspace-check"
    assert decision.options["adopt"].next != decision.options["create"].next, (
        f"{layer}: adopt and create must not collapse into the same edge"
    )
    assert wf.steps["issue-adopt"].next == "workspace-check"
    assert wf.steps["issue-create"].next == "workspace-check"
    assert wf.steps["branch-setup"].next == "work"


def test_every_close_the_block_names_has_its_gate():
    """The rule may not name a gate a workflow does not have.

    The shared block hands closing to the assignee and names the gate that
    qualifies it: ``landed``, which proves the merge from git. A child that
    landed on a worker's stack is closed by that worker's ``stack`` run, in
    its ``land`` step, on the stack merge hash — the same kind of proof.
    """
    assert "landed" in model.load(_bundled("improv-worker")).steps
    assert "land" in model.load(_bundled("stack")).steps


# --------------------------------------------------------------------------- #
# the mesh layer learns the same split
# --------------------------------------------------------------------------- #
# The board was wired into the daemon (daemon/beads.py) and into the three
# workflows, but not into the layer that teaches an agent what to put in a
# message — so the payload rule had nowhere to live and members sent whatever
# they had in hand. These two pin the other end of it.
def test_the_mesh_skill_teaches_where_a_record_goes():
    from claude_launcher import mesh_install

    md = mesh_install.SKILL_MD
    assert "claunch beads" in md
    assert "Records go to the board, not the wire." in md
    assert "Then send the nudge." in md
    assert "Events stay on the wire." in md
    assert "another machine" in md               # the cross-machine exception
    assert "claunch beads list --status in_review --json" in md


def test_the_mesh_skill_forbids_it_in_the_layer_every_session_reads():
    """The profile layer is where a session with no cflow run and no assigned
    issue gets it — or does not. Measured empty in
    `claunch-beads-guidance-missing-from-profile-g77zs`."""
    from claude_launcher import mesh_install

    md = mesh_install.SKILL_MD
    assert "Never write to `.beads/issues.jsonl` yourself." in md
    # The command that overwrites a hand-written line. It was
    # ``claunch beads sync --flush-only`` under br; on bd the export is
    # ``bd export -o .beads/issues.jsonl``.
    assert "bd export -o .beads/issues.jsonl" in md
    assert "overwrites the file from the database" in md


def test_the_packaged_stances_know_a_record_has_a_home():
    """A stance that never names the board leaves `mesh send` the only channel
    an agent knows it has. The stance is one or two sentences and the rest of
    a packaged role's guidance is its role pack, so the two are read
    together, the way a session created with the role receives them."""
    from claude_launcher import prompt_packs
    from claude_launcher.daemon import mesh_roles

    rs = mesh_roles.resolve()
    for name in ("leader", "worker"):
        guidance = rs.get(name).stance + "".join(
            prompt_packs.shipped(p).body
            for p in prompt_packs.DEFAULT_ROLE_PACKS[name]
        )
        assert "board" in guidance, name


# --------------------------------------------------------------------------- #
# queues and batches: many issues per session, one landing per branch
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_loops_over_its_queue_before_it_lands(layer):
    """commit -> queue-next -> (item-intake -> work ...)* -> stack-cut -> landing
    (stack-cut and stack-merge are skipped unless a stack sub run stands).

    The loop is closed by a select whose material is the board (one listing),
    whose ``next`` branch requires an issue to transition, and whose
    ``drained`` branch is the whole landing procedure -- there is no lazy
    exit."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    assert wf.steps["commit"].next == "queue-next"
    gate = wf.steps["queue-next"]
    assert gate.select is not None and gate.select.chooser == "agent"
    assert gate.select.require_reason is True
    assert {k: o.next for k, o in gate.select.options.items()} == {
        "next": "item-intake", "drained": "stack-cut",
    }
    item = wf.steps["item-intake"]
    assert item.next == "work"


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_rechecks_its_queue_after_landing_and_loops(layer):
    """wrapup -> queue-recheck -> (intake ... | settle-check -> end-gate).

    A round used to be a session: landing drained the queue back to the pool
    and the session ended, so a second assignment meant a second spawn. Now
    the step after wrapup re-reads the board (the same queue command every
    role uses); an assignable row loops the run back to ``intake`` (a new
    round, new branch, new landing -- the run's visit counter is the loop
    guard), and only when nothing is assignable does the run reach
    ``settle-check`` -- and only then are the leftover rows unqueued. The
    queue is filled by the leader/operator, and by wrapup's settlement, which
    assigns every issue the session filed itself to a live child or to the
    session (claunch-034c4, 2026-09-23) -- so a self-queued row is exactly
    what turns queue-recheck into the next round.
    """
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    assert wf.start == "intake"
    assert wf.steps["wrapup"].next == "queue-recheck"
    gate = wf.steps["queue-recheck"]
    assert gate.select is not None and gate.select.chooser == "agent"
    assert gate.select.require_reason is True
    assert {k: o.next for k, o in gate.select.options.items()} == {
        "next-round": "intake", "done": "settle-check", "stack-round": "stack-round",
    }
    # end-gate is reached only through settle-check's `settled`
    assert not any(
        s.next == "end-gate" for s in wf.steps.values() if s.next
    )
    settle = wf.steps["settle-check"]
    assert {k: o.next for k, o in settle.select.options.items()} == {
        "settled": "end-gate", "unsettled": "settle-wait",
    }
    # The wait is the clock's now, and asks nobody (2026-09-21, user). It used
    # to be a delegated select put to the leader with a single option, `acted`,
    # whose answer could not move the run -- the next settle-check re-reads the
    # same board regardless -- and which fell to a person whenever no leader
    # was routable, asking them to confirm a board write they had not made.
    wait = wf.steps["settle-wait"]
    assert wait.timer is not None and wait.select is None
    assert wait.timer.then == "settle-check"
    assert wait.timer.after == "settle-stall"          # bounded, and a person decides at the end


def test_the_delegation_label_is_the_one_the_daemon_releases_by():
    """The wrapup writes ``--add-label delegated`` and the daemon's exit sweep
    releases rows by that label (claunch-zc5ga); two spellings would silently
    leave a dead child's row stuck again."""
    from claude_launcher.daemon import beads as daemon_beads

    wrapup = " ".join(model.load(_bundled("improv-worker")).steps["wrapup"].instructions.split())
    assert f"--add-label {daemon_beads.DELEGATED_LABEL}" in wrapup


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_v1_reviewer_writes_the_tip_it_judged(layer):
    """The gate reads ``@ <tip>`` to tell a reviewer's verdict from the upper
    session's decline, so the reviewer has to write it -- in both places that
    instruct a reviewer (the spawned reviewer's task and the peer-review
    question). One side only leaves the other path emitting tip-less markers,
    which check 4 escalates (claunch-eyz0s.2.1, porting claunch-eyz0s.2)."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    reviewer = " ".join(str(wf.steps["reviewer-ensure"].instructions or "").split())
    question = " ".join(str(wf.steps["peer-review"].select.prompt or "").split())
    for where, text in (("reviewer-ensure", reviewer), ("peer-review", question)):
        assert "CHANGES REQUESTED @ <tip>: <무엇을>" in text, (where, text[:300])
