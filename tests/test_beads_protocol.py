"""The improv workflows and the board: one rule block, and who may do what.

The beads board became the system of record for work items after a shift
in which the leader kept the integration queue in its own context — and
lost a hand-off, a reassignment and a merge order to that. The rule that
fixes it is prose in three workflows (worker, leader, mid) across two
layers, which is exactly the kind of text that drifts one file at a time.
So the shared block is pinned byte-for-byte, and the role-specific halves
are pinned by the commands each role is — and is not — told to run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_launcher.cflow import model, state as state_mod

PROJECT_OVERRIDES = Path(__file__).resolve().parents[1] / ".claunch" / "workflows"

#: The shared block starts at this marker and ends with this sentence; the
#: worker's bundled copy is the reference the others are compared against.
BLOCK_START = "── beads(br) 규칙 — 공통 ──"
BLOCK_END = "것만은 금지다."


def _bundled(name: str) -> Path:
    return Path(dict(state_mod.bundled_workflows())[name])


def _block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.find(BLOCK_START)
    assert start >= 0, f"{path.name} has no beads rule block"
    end = text.find(BLOCK_END, start)
    assert end >= 0, f"{path.name}'s beads rule block never ends"
    return text[start : end + len(BLOCK_END)]


def _without_block(text: str) -> str:
    start = text.find(BLOCK_START)
    end = text.find(BLOCK_END, start) + len(BLOCK_END)
    return text[:start] + text[end:]


# --------------------------------------------------------------------------- #
# one block, five files
# --------------------------------------------------------------------------- #
def test_the_improv_workflows_share_one_beads_rule_block():
    """Every copy, one rule. A block edited in one place would teach two
    protocols under one name — the leader would wait for a transition the
    worker was never told to make."""
    reference = _block(_bundled("improv-worker"))
    assert "claunch beads" in reference and "close뿐이다" in reference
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


def test_the_open_pool_criteria_section_is_part_of_the_shared_block():
    """The open-pool triage criteria live in the one shared block, not in a
    workflow's own half — a worker-only pin would teach the leader nothing
    about the pool it is the leader's to tidy."""
    block = _block(_bundled("improv-worker"))
    flat = " ".join(block.split())                     # prose wraps mid-phrase
    assert "── open 풀 판정 기준 ──" in block
    assert "--limit 0" in block                       # full-pool measurement, never the 50-row view
    assert "일괄 변경은 없다" in flat            # per-issue verdicts only, never a batch
    assert "merged 해시가 코멘트에 있는데 open인" in block
    assert "SESSION ENDED 코멘트가 있고 assignee 없이 3일" in block
    assert "재배정이 먼저" in block                 # reassignment before closing


def test_the_shared_block_defines_the_in_ready_transition_owners():
    """The new lane has explicit owners and an exit rule for every path."""
    block = _block(_bundled("improv-worker"))
    flat = " ".join(block.split())
    assert "open→in_ready는 리더" in flat
    assert "open 또는 in_ready→in_progress는 assignee 워커" in flat
    assert "in_ready→open은 리더" in flat
    assert "in_ready는 검토 결과를 유지" in flat
    assert "doc은 참조 전용(`in_ready`로 전이하지 않고 배정하지 않는다)" in flat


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
    wf = model.load(path)
    intake = wf.steps["intake"].instructions
    # A goal typed into the worker's terminal is the worker's to register...
    assert "--labels user-direct" in intake
    assert "claunch beads show" in intake            # ...or read, if the leader assigned it
    assert "--status in_progress" in intake          # and claimed either way
    assert "DECLINED:" in intake                     # a colliding leader assignment is handed back
    assert "in_progress" in wf.steps["intake"].done_when
    # Out-of-scope findings are filed, not fixed.
    assert "--labels found" in wf.steps["work"].instructions
    # The request is the in_review transition; hand-offs are issues.
    assert "--status in_review" in wf.steps["integration-request"].instructions
    assert "in_review" in wf.steps["integration-request"].done_when
    wrapup = wf.steps["wrapup"].instructions
    assert "--labels handoff" in wrapup
    assert "HOLD:" in wrapup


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
    assert "--status in_progress" in auto.instructions
    assert "JOINED" in auto.instructions
    assert "issue-decision" in auto.instructions, (
        f"{layer}: the branch has to say why the user gate is skipped here, "
        "or the next reader adds it back"
    )
    # the search files the candidates the deciding person reads
    assert wf.steps["issue-search"].next == "issue-decision"
    assert "search" in wf.steps["issue-search"].instructions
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
    adopt = wf.steps["issue-adopt"]
    assert adopt.next == "workspace-check"
    assert "--status in_progress" in adopt.instructions
    assert "JOINED" in adopt.instructions            # a live holder is joined, not taken
    assert "in_progress" in adopt.done_when
    mint = wf.steps["issue-create"]
    assert mint.next == "workspace-check"
    assert "--status in_progress" in mint.instructions
    assert "in_progress" in mint.done_when
    assert "JOINED" not in mint.instructions, (
        f"{layer}: a freshly minted issue has no holder to join -- a JOINED "
        "line on this branch describes something that cannot happen"
    )
    assert wf.steps["branch-setup"].next == "work"
    # an assigned-but-empty issue is filled from the opening task in intake,
    # where the issue is first read — not minted a second time
    assert "자리표시" in wf.steps["intake"].instructions


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_closes_only_its_own_landed_issue(layer):
    """The assignee closes its own issue; the leader still owns the JSONL.

    Closing used to be the leader's for two reasons, and only one of them
    survived: the sweep numbers that made up half the close reason, and the
    single ``.beads/issues.jsonl`` every worker branch would collide on.
    ``landed`` now proves the merge from git in the worker's own hands, so
    the first reason is met where the worker stands — while the second is
    untouched, because ``br close`` writes the DB and committing the JSONL
    is a separate step the leader keeps.

    So the pin moves rather than lifts. The worker may spell ``beads
    close`` in exactly one step — ``wrapup``, where the board is tidied —
    and nowhere else: spelling it in ``landed`` or ``integration-request``
    would close an issue before or without the proof. ``beads sync`` stays
    out of the worker's text entirely.
    """
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    own = _without_block(path.read_text(encoding="utf-8"))
    assert "claunch beads sync" not in own
    assert "워커가 하지 않는 것 둘" in own

    wf = model.load(path)
    # The shared block lives inside `intake`'s instructions and states the
    # rule for every role, so it is stripped here too: what is under test is
    # the worker's own text, step by step.
    spells = sorted(
        sid for sid, step in wf.steps.items()
        if "claunch beads close" in _without_block(
            (step.instructions or "")
            + ((step.select.prompt if step.select else "") or "")
        )
    )
    assert spells == ["wrapup"], f"beads close is spelled in {spells}"

    tidy = wf.steps["wrapup"].instructions
    # The reason has to come from the gate, not from a message: `landed`
    # exists because a notification is not evidence.
    assert "landed" in tidy and "merged <머지 해시>" in tidy
    assert "hold" in tidy  # ...and the frozen branch is still not closed


def test_every_close_the_block_names_has_its_gate():
    """The rule may not name a gate a workflow does not have.

    The shared block hands closing to the assignee and names the gate that
    qualifies it: ``landed``, which proves the merge from git. A child that
    landed on a worker's stack is closed by that worker's ``stack`` run, in
    its ``land`` step, on the stack merge hash — the same kind of proof. The
    mid worker that once had no such gate (``improv-mid``) is gone
    (claunch-u8wjx.3), and with it the leader's exception for its stack
    issue: the block names orphans only.
    """
    block = _flat(_block(_bundled("improv-worker")))
    assert "landed" in model.load(_bundled("improv-worker")).steps
    assert "stack 런의 land" in block
    assert "리더가 닫는 것은 하나뿐이다" in block
    assert "중간 워커" not in block and "스택 이슈" not in block
    land = model.load(_bundled("stack")).steps["land"].instructions
    assert "claunch beads close <자식 이슈>" in land


# --------------------------------------------------------------------------- #
# the leader: reconciles, registers, closes, commits the board
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_leader_owns_the_board_lifecycle(layer):
    path = (
        _bundled("improv-leader") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-leader.yaml"
    )
    wf = model.load(path)
    intake = wf.steps["intake"].instructions
    assert "ORPHANED" in intake                      # recovery after compaction/restart
    assert "보드 대조" in wf.steps["intake"].done_when
    standby = wf.steps["standby"].instructions
    assert "--status in_review" in standby           # the integration table IS the board
    assert "issue: <id>" in standby                  # spawn carries the id
    assert "BLOCKED:" in standby
    assert "REBASE REQUESTED" in wf.steps["integrate-preflight"].instructions
    # The close reason carries the sweep count, so the board is closed where
    # that number exists: the batch sweep step after the merge, not the
    # merge itself.
    sweep = wf.steps["sweep"].instructions
    assert "claunch beads close" in sweep
    # What carries the board's writes out to the export file. It was
    # ``br sync --flush-only``; on bd it is an explicit export, measured on
    # 1.3.4 to be the only thing that writes ``issues.jsonl``.
    assert "bd export -o .beads/issues.jsonl" in sweep
    assert "chore(beads)" in sweep
    assert "chore(beads)" in wf.steps["sweep"].done_when
    assert "claunch beads close" not in wf.steps["integrate"].instructions
    assert "claunch beads list" in wf.steps["wrapup"].instructions
    assert "claunch beads list" in wf.steps["wrapup"].ask.prompt


def test_the_leader_no_longer_keeps_the_table_in_a_select_reason():
    """The old rule — carry the whole tally table in ``standby``'s select
    reason — was the symptom. The reason now carries ids; the table is
    the board's ``in_review`` list."""
    for path in (_bundled("improv-leader"), PROJECT_OVERRIDES / "improv-leader.yaml"):
        standby = model.load(path).steps["standby"].instructions
        assert "이슈 id 목록" in standby
        assert "떠날 때 그 회차분을 reason에 실어라" not in standby


# --------------------------------------------------------------------------- #
# the stack run: parents its children, closes only them
# --------------------------------------------------------------------------- #
def test_the_stack_run_parents_children_and_closes_only_those():
    wf = model.load(_bundled("stack"))
    assert "--parent <회차 이슈>" in _flat(wf.steps["open"].instructions)
    assert "claunch beads close <자식 이슈>" in wf.steps["land"].instructions
    own = _bundled("stack").read_text(encoding="utf-8")  # carries no shared block
    # The only close a stack runs is on its own children, in the landing step.
    assert own.count("claunch beads close") == 1


# --------------------------------------------------------------------------- #
# 기록은 코멘트에, 신호는 메시지에
# --------------------------------------------------------------------------- #
# The board became the system of record for work *items*; the evidence about
# that work stayed on the wire, because the shared block said comments carry
# pointers only while the landing step asked for a whole bundle in the
# message. So both were written and only the message was paid for: in one
# measured hour of a six-worker mesh (mesh-0824, seq 740..859) 438,243
# characters were typed into terminals, and 54% of them were fyi/ack —
# records that by their own intent asked nobody for anything. These pins keep
# the two halves of the rule pointing the same way.
#
# Prose is asserted through _flat: the yaml wraps a sentence wherever the
# column runs out, so a phrase pinned verbatim would break on a re-wrap that
# changed nothing. Markers an agent greps for (LANDING REQUEST, STACK) are
# pinned raw on purpose — those must survive on one line, or the instruction
# teaches a wrapped marker.
def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_block_sends_the_record_to_the_board_and_keeps_the_message_a_nudge():
    b = _block(_bundled("improv-worker"))
    flat = _flat(b)
    assert "기록은 코멘트에, 신호는 메시지에" in flat
    # the bundle has a home, and a way in that survives a long payload
    assert "claunch beads comments add <id> -f <파일>" in flat
    # ...and is not also spent on the wire
    assert "같은 것을 메시지 본문에 다시 싣지 않는다" in flat
    assert "nudge" in flat
    # a shared convention is not a work item, but is still read back
    assert "--type doc" in flat
    # ...and because it is read back, its current value is the body. Comments
    # carry the history of how that ruling stood and was corrected. A doc
    # whose conventions live only in comments goes stale in the body with no
    # warning and no exit code (claunch-qj03), so pin both halves of the fork.
    assert "규범 내용(규약·정의·판정식)은 본문에 두고, 고칠 때 본문을 고친다" in flat
    assert "그 판정이 어떻게 서고 어떻게 정정됐는지의 이력을 쌓는다" in flat
    # the clause that sent the rule itself into the comments is gone
    assert "갱신은 그 코멘트로 쌓는다" not in flat
    # the one place the split does not stand up
    assert "다른 머신의 멤버는 이 저장소의 보드에 닿지 않는다" in flat
    # the clause that used to force the evidence into the message is gone
    assert "포인터와 판정만" not in flat


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_puts_its_evidence_in_a_comment_not_in_the_message(layer):
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    req = wf.steps["integration-request"].instructions
    assert "LANDING REQUEST @ <tip>" in req      # grepped verbatim: keep it inline
    assert "claunch beads comments add <id> -f <파일>" in _flat(req)
    assert "메시지 본문에 다시 싣지 않는다" in _flat(req)
    # done_when has to agree, or the step keeps passing on the old behaviour
    dw = _flat(wf.steps["integration-request"].done_when)
    assert "LANDING REQUEST" in dw and "nudge" in dw
    # the completion report is what the parent decides landing on, so it goes
    # to the board as well
    commit = _flat(wf.steps["commit"].instructions)
    assert "claunch beads comments add <id> -f <파일>" in commit
    assert "nudge" in commit


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_leader_reads_the_queue_from_the_board_and_pulls_selectively(layer):
    """Moving the bundle to the board is only half the saving — a leader that
    then opens every comment has bought nothing. The nudge's value line is
    what decides which one to open."""
    path = (
        _bundled("improv-leader") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-leader.yaml"
    )
    whole = _flat(path.read_text(encoding="utf-8"))
    standby = model.load(path).steps["standby"].instructions
    assert "LANDING REQUEST @ <tip>" in standby
    flat = _flat(standby)
    assert "claunch beads list --status in_review --json" in flat
    assert "골라서 당긴다" in flat
    # a certified rule is a doc issue with an id to broadcast, not prose
    assert "--type doc" in flat
    # and the table is the board's: the journal cross-check in `integrate` no
    # longer claims mesh fyi is what builds it
    assert "표는 mesh fyi로만 쌓이므로" not in whole


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_leader_moves_triaged_work_into_in_ready_before_assignment(layer):
    path = (
        _bundled("improv-leader") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-leader.yaml"
    )
    wf = model.load(path)
    intake = _flat(wf.steps["intake"].instructions)
    standby = _flat(wf.steps["standby"].instructions)
    assert "--status in_ready --status in_progress --status in_review" in intake
    assert "update <id> --status in_ready" in standby
    assert standby.index("update <id> --status in_ready") < standby.index(
        "update <id> --assignee <세션>"
    )


def test_the_stack_run_keeps_the_stack_table_on_the_board():
    """The stack table changes on every landing. Sent as a message it is the
    same table re-typed into the parent's terminal once per child."""
    wf = model.load(_bundled("stack"))
    assert "STACK @ <스택 tip>" in _flat(wf.steps["open"].instructions)
    assert "메시지로 돌리지 않는다" in _flat(wf.steps["open"].instructions)
    land = _flat(wf.steps["land"].instructions)
    assert "STACK @ <새 tip>" in land
    assert "STACK @ <새 tip>" in _flat(wf.steps["land"].done_when)
    # restack is an event, not a record, so it goes to the children directly
    assert "restack 공지" in land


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


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_every_layer_forbids_editing_the_export_file(layer):
    """`.beads/issues.jsonl` is an export of `.beads/beads.db`, and a line
    written into it by hand reaches no database and survives no flush. The
    sentence sits in the shared block, so it reaches every role in both
    layers; the installer plants the matching deny rule
    (tests/test_board_guard.py) for the sessions that read no workflow."""
    for name in ("improv-worker", "improv-leader", "improv-pm"):
        path = _bundled(name) if layer == "bundled" else PROJECT_OVERRIDES / f"{name}.yaml"
        if layer == "project" and not path.exists():
            continue
        block = _flat(_block(path))
        assert "`.beads/issues.jsonl`을 직접 고치는 것은 금지다" in block
        # What overwrites a hand-written line. It was `br sync --flush-only`;
        # on bd the export is an explicit command, so the danger is named by
        # the export that replaces the file.
        assert "다음 export가 그 파일을" in block
        assert "bd import -i" in block              # what the reverse breaks
        assert "sed -i" in block                    # the shell spelling too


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
def test_the_shared_block_defines_the_queue_and_the_batch():
    """A session's queue is a reading of the board (assignee), the dashboard
    writes only that, and a queue lands as one batch: every role reads the
    same paragraph, so the leader's table and the worker's transitions agree
    on what a batch row is."""
    block = _block(_bundled("improv-worker"))
    flat = " ".join(block.split())
    assert "── 큐(queue)·배치(batch) 규칙 ──" in block
    assert "assignee가 그 세션인 활성 이슈" in flat
    assert "--assignee <세션> --status open --status in_ready --status in_progress --limit 0 --json" in flat
    assert "priority 오름차순" in flat
    assert "`QUEUED`/`UNQUEUED` 코멘트" in flat
    assert "상태(status)는 손대지 않는다" in flat        # the dashboard writes no status
    assert "착지 요청은 한 번이다" in flat
    assert "`batch: <id,...>`" in flat
    assert "assignee가 이슈마다 `merged <해시>`로 한다" in flat
    assert "UNQUEUED: <세션> landed without it" in flat
    # leftover rows are re-read by queue-recheck before any return to pool,
    # and what a session files itself it also assigns -- to a live child or
    # to itself -- so the loop works it off instead of leaving it in the
    # backlog (claunch-034c4, 2026-09-23, replacing claunch-qac7's narrow
    # propose-only self exception). Only what it cannot take up stays in pool.
    assert "워커의 queue-recheck가 다시 읽는다" in flat
    assert "── 스스로 만든 이슈는 만든 세션이 처리한다 ──" in block
    assert "claunch-034c4" in flat
    assert "DELEGATED: from <원회차 id> to <자식>" in flat
    assert "SELF-QUEUED: from <원회차 id>" in flat
    # self has a per-run cap below the engine's loop guard (claunch-zc5ga)
    assert "`visits.intake`)가 10 이상이면 self 대신 pool로 보낸다" in flat
    assert "건수 상한은 두지 않는다" not in flat
    # a child is handed a row only while it will still read its queue, and
    # the label the daemon releases it by is written with the assignee
    assert "--assignee <자식> --add-label delegated" in flat
    assert "아직 queue-recheck 앞에 있으면" in flat
    assert "UNQUEUED by leader: <이유>" in flat          # the leader keeps a veto
    assert "워커가 자기 후속 이슈를 스스로 배정해 큐를 채우는 것은 원칙적으로 금지다" not in flat
    assert "회차당 최대 2건" not in flat


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_loops_over_its_queue_before_it_lands(layer):
    """commit -> queue-next -> (item-intake -> work ...)* -> stack-cut -> landing
    (stack-cut and stack-merge are skipped unless a stack sub run stands).

    The loop is closed by a select whose material is the board (one listing),
    whose ``next`` branch requires an issue to transition, and whose
    ``drained`` branch is the whole landing procedure -- there is no lazy
    exit. The batch cap is counted here and the ambiguous case drains."""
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
    prompt = " ".join(gate.select.prompt.split())
    assert "--assignee $CLAUNCH_SESSION --status open --status in_ready --limit 0 --json" in prompt
    assert "5개" in prompt                          # the batch cap
    assert "모호하면 drained다" in prompt             # the tie-break
    item = wf.steps["item-intake"]
    assert item.next == "work"
    text = " ".join(item.instructions.split())
    assert "--status in_progress --external-ref <run id>/<id>`" in text
    assert "새 브랜치를 만들지 않고" in text            # one branch per batch
    # intake reads the queue but transitions only the primary issue
    intake = " ".join(wf.steps["intake"].instructions.split())
    assert "--assignee $CLAUNCH_SESSION --status open --status in_ready --status in_progress --limit 0 --json" in intake
    assert "전이하는 것은 주 이슈 하나다" in intake
    assert "큐의 나머지 일감" in " ".join(wf.steps["intake"].done_when.split())


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_worker_lands_a_batch_once_and_settles_every_issue(layer):
    """One nudge per batch, every issue to in_review, a COMMIT comment on the
    issue the commit belongs to, at wrapup a close per landed issue, and the
    return-to-pool for what was queued but never taken up lives one step
    later, in ``queue-recheck`` -- wrapup no longer touches those rows,
    because the next step may turn them into the next round."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    commit = " ".join(wf.steps["commit"].instructions.split())
    assert "그 커밋이 속한 일감의 이슈" in commit
    assert "큐에 일감이 남아 있으면 이 nudge는 보내지 않는다" in commit
    req = " ".join(wf.steps["integration-request"].instructions.split())
    assert "── 배치 회차(이 브랜치에 실린 일감이 둘 이상) ──" in req
    assert "실린 이슈 **전부**를 in_review로 전이한다" in req
    assert "`LANDING REQUEST @ <tip> batch: <id1,id2,...>`" in req
    assert "`LANDING REQUEST @ <tip> (batch of <주 이슈 id>)`" in req
    assert "배치면 실린 이슈 전부" in " ".join(wf.steps["integration-request"].done_when.split())
    # landing is a select: its text is the prompt, not instructions
    landing = " ".join((wf.steps["landing"].select.prompt or "").split())
    assert "배치 회차면 실린 이슈마다 본다" in landing   # a brake on any issue escalates
    wrapup = " ".join(wf.steps["wrapup"].instructions.split())
    assert "배치 회차면 **실린 이슈마다** 같은 사유로 닫는다" in wrapup
    assert "여기서 손대지 않는다 — 상태도 assignee도 그대로다" in wrapup
    assert "UNQUEUED: $CLAUNCH_SESSION landed without it" not in wrapup
    # one report per landing — the phrase now lives in the round-report skill
    # (claunch-mxxm); the yaml quotes the skill instead of carrying the spec
    assert "배치 회차면 주 이슈 id 하나로 한 장" not in wrapup
    from claude_launcher import report_spec

    assert "one page from the primary issue's id" in report_spec.SKILL_MD
    recheck = " ".join((wf.steps["queue-recheck"].select.prompt or "").split())
    assert '--assignee ""' in recheck
    assert "UNQUEUED: $CLAUNCH_SESSION landed without it" in recheck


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
    prompt = " ".join(gate.select.prompt.split())
    assert "--assignee $CLAUNCH_SESSION --status open --status in_ready --status in_progress --limit 0 --json" in prompt
    assert "답을 기다리지 않는다 — 보드가 답이다" in prompt   # the board, not the ask, decides
    assert "모호하면 done이다" in prompt                       # the tie-break
    assert "여기서 스스로 자기 배정을 치지 않는다" in prompt     # wrapup assigned; read-only here
    assert "`SELF-QUEUED:` 이슈는 이 세션이 만든 일이므로 착수할 수 있으면 next-round다" in prompt
    # a self-queued row returned to the pool here was never in wrapup's pool
    # ask, and settle-wait asks nobody -- so the ask goes out here (claunch-zc5ga)
    assert "여기가 그 처분을 묻는 유일한 자리다" in prompt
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
    # intake knows a revisit: the primary issue is the head of the queue
    intake = " ".join(wf.steps["intake"].instructions.split())
    assert "재방문 회차(queue-recheck가 next-round로 보낸 것" in intake
    assert "주 이슈는 큐의 첫 일감(priority 오름차순 → created_at)" in intake
    # wrapup narrows self-registered follow-ups, assigns spawn/self/pool,
    # and settle-check/settle-wait are the machine backstop before the session
    # can end (claunch-380z: a session that only filed a follow-up must not
    # go quiet without it being seen)
    wrapup = " ".join(wf.steps["wrapup"].instructions.split())
    assert "협소하게 해석한다" in wrapup
    assert "만든 이슈를 backlog로 두고 끝내지 않는다" in wrapup
    assert "── 생성 이슈 정산 — spawn/self/pool 세 갈래로 배정 ──" in wrapup
    assert "**이 자리에서 직접 친다**" in wrapup
    assert "--assignee <자식>" in wrapup                 # a live child's area
    assert "--assignee $CLAUNCH_SESSION" in wrapup       # otherwise the session itself
    assert "이 세션이 착수할 수 없는 것, 그리고 self 상한에 닿은 것이다" in wrapup
    assert "10 이상이면 self를 치지 않고 pool로 보낸다" in wrapup
    assert "--assignee <자식> --add-label delegated" in wrapup
    assert "그 자식은 큐를 다시 읽지 않는다" in wrapup
    assert "`br`에는 생성자로 거르는 옵션이 없다" in wrapup
    assert "settle-check가 기계로 다시 확인한다" in wrapup
    # a row still assigned to the ending session is nobody's hand
    settle_prompt = " ".join(settle.select.prompt.split())
    assert "assignee가 **이 세션 자신**인 것도 미정산이다" in settle_prompt
    assert "queue-recheck의 done 규칙을 그 항목에 적용한다" in settle_prompt
    # queue-next hands drained rows forward instead of to wrapup
    qn = " ".join(wf.steps["queue-next"].select.prompt.split())
    assert "착지 뒤 queue-recheck가 다시 읽는다" in qn
    assert "wrapup이 풀에 되돌린다" not in qn


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_leader_reads_a_batch_as_one_candidate(layer):
    """N in_review rows at one tip are one branch: reviewed once, merged
    once, and closed by the assignee per issue -- never by the leader."""
    path = (
        _bundled("improv-leader") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-leader.yaml"
    )
    text = " ".join(path.read_text(encoding="utf-8").split())
    assert "**배치 행**" in text
    assert "**브랜치 하나 = 후보 하나**" in text
    assert "행 수로 후보 수를 세지 않고" in text
    assert "리더가 대신 닫지 않는다" in text
    assert "--no-ff 한 번으로 머지하고" in text
    assert "실린 이슈 id를 전부 적는다" in text


def test_the_delegation_label_is_the_one_the_daemon_releases_by():
    """The wrapup writes ``--add-label delegated`` and the daemon's exit sweep
    releases rows by that label (claunch-zc5ga); two spellings would silently
    leave a dead child's row stuck again."""
    from claude_launcher.daemon import beads as daemon_beads

    wrapup = " ".join(model.load(_bundled("improv-worker")).steps["wrapup"].instructions.split())
    assert f"--add-label {daemon_beads.DELEGATED_LABEL}" in wrapup



@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_v1_peer_review_question_takes_the_issue_from_the_nudge(layer):
    """v1 does not render ``${...}`` in a select prompt, so the reviewer
    learns the issue from the worker's nudge. Picking it off the board's
    in_progress list judged a HOLD-ed earlier issue instead, and missed a
    re-asked round whose issue is already in_review (claunch-etrow, the v1
    side of claunch-106mn)."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    prompt = " ".join(wf.steps["peer-review"].select.prompt.split())
    assert "`<id> 리뷰 요청 — <브랜치> @ <tip>`" in prompt
    assert "--status in_progress --status in_review --json" in prompt
    assert "후보가 둘 이상이면 추측하지 말고 abstain한다" in prompt
    assert "그대로 in_progress(재요청 회차면 in_review)" in prompt


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_v1_landing_gate_separates_a_rereview_from_an_unresolved_marker(layer):
    """claunch-eyz0s.2.1 — the port of the v2 ordering fix.

    v1's ``landing`` check 4 asked only "is an unresolved CHANGES REQUESTED /
    HOLD / BLOCKED on this issue". The one session that can clear a reviewer's
    marker (``peer-review``) runs *after* ``landing``, so a rework round could
    never pass the gate: it escalated to a person every time. v2 fixed this
    (claunch-eyz0s.2, three days lost waiting on a person); this pins the port.

    Three sentences carry the fix, and each is load-bearing:
    · the marker types are separated, with where each one is cleared;
    · a rework round's 「재심 대기」 is judged by three git/board outputs;
    · the order that makes that safe is named, with its honest scope limit.
    """
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    text = " ".join(model.load(path).steps["landing"].select.prompt.split())

    # 1. the three markers and where each is cleared
    assert "마커는 셋이고, 푸는 자리도 셋이다" in text
    assert "`HOLD:` — 상위 세션 또는 사람의 제동이다" in text
    assert "이 세션은 풀 수 없다" in text
    # 2. 「미해소」와 「재심 대기」를 가르는 판정 — 명령의 출력 셋
    assert "**재심 대기**" in text
    assert "git merge-base --is-ancestor <tip> HEAD" in text
    assert "git rev-list --count <tip>..HEAD" in text
    assert "셋 중 하나라도 안 서면 escalate다" in text
    # 3. 그 판정이 안전한 이유는 순서이고, 순서의 보장 범위도 적혀 있어야 한다
    assert "`integration-request` **앞에서** 돈다" in text
    assert "**다만 그 순서는 리뷰어가 답했을 때의 보장이다**" in text
    # 순서를 재심 뒤로 옮기면 이 문장이 항변한다
    assert "`peer-review`가 `integration-request` **앞에서**" in text


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_v1_gate_pins_the_narrowed_tip_reading(layer):
    """The port carried the narrowed tip reading into v1, but nothing pinned it
    there: replacing the paragraph with the old 「줄 어디에서 찾든 tip」 survived
    every test (s511-rev·s1262-rev·s490-rev, each with its own mutation). The
    rule is what keeps an upper session's quoted hash from being read as a
    reviewer's tip, so v1 needs the same three assertions v2 has — body
    exclusion, its escalate consequence, and the two-slot disagreement."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    text = " ".join(model.load(path).steps["landing"].select.prompt.split())
    # 좁힌 판독 — 두 자리만 tip이다
    assert "**tip의 자리는 둘 중 하나다 — 그 둘만 tip이다.**" in text
    assert "그 줄의 마지막 토큰" in text
    # 본문 안의 해시는 tip이 아니다 → tip 없는 마커 → escalate
    assert "**줄 본문 안의 다른 `@ <hex>`는 tip이 아니다**" in text
    assert "그 줄은 tip 없는 마커이므로 escalate다" in text
    # 두 자리가 다른 해시를 가리키면 판독 불가
    assert "서로 다른 해시를 가리키면 판독 불가라 escalate다" in text
    # 옛 판독으로 되돌리면 이 문장이 항변한다
    assert "줄 어디에서 찾든" not in text


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_v1_gate_separates_the_upper_by_comment_author_not_by_prefix(layer):
    """The gate used to separate the upper's brake from a reviewer's verdict by
    the line's *prefix* (``PR-REVIEW #<번호>``). Three measured lines written by
    the same upper (s29) carry no prefix and were therefore read as reviewer
    verdicts: ``CHANGES REQUESTED @ 568b0d19…`` (claunch-o8pb7),
    ``CHANGES REQUESTED @ acc16d7b (s29):`` (claunch-u9m6z) and a trailing
    ``@ b606bc15`` (claunch-75kfl). The ground is *who wrote the line*
    (claunch-eyz0s.2.1.1).

    The first implementation narrowed "upper" to the first
    ``landing-review`` responder group and compared ``[sNNN]`` against the
    roster's handle column. Both are wrong: ``resolves`` is a top-level
    ``any(asks)``, the first group is the worker in a parent-worker
    configuration (the leader is in none), and ``[sNNN]`` is a session name.
    The default is therefore flipped — only the three review-verdict branches
    are reviews; everything else is a brake; the prefix is the last fallback.
    """
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    text = " ".join(model.load(path).steps["landing"].select.prompt.split())
    # the flipped default
    assert "기본값은 「제동」이고, 리뷰어만 뺀다" in text
    # where the subject is read from, and that it is a session name
    assert "`[sNNN] at <시각>` 꼴의 머리" in text
    assert "그 `[sNNN]`은 **세션 이름**이다" in text
    # the roster comparison is the third column
    assert "첫 열(핸들)이 아니라 셋째 열의 세션 이름" in text
    for pair in ("`s404-rev`의 세션은 `s573`", "`s511-rev`는 `s523`",
                 "`s5874-indep-leader`는 `s5878`"):
        assert pair in text, pair
    # the three review-verdict branches, tested before the brake default
    assert "리뷰 판정 셋 중 하나에" in text and "먼저 걸리면" in text
    assert "(a) 그 세션의 role이 `reviewer`다" in text
    assert "`peer-review` 질문에 **실제로 답한**" in text
    assert "`groups[].asks`로는 갈리지 않는다" in text
    assert "`leader (sibling)` 그룹의 `asks`에 상위 리더(`s29`)가 들어" in text
    assert "ask_answered {\"ask\": \"<ask id>\", \"by\": \"<...>\"}" in text
    # the journal's `by` is a handle, so it takes the third-column mapping
    assert "다만 그 `by`는 **핸들**이다" in text
    assert "저널을 읽을 수 없으면 (b)는 서지 않는다" in text
    # the roster query must include closed sessions
    assert "**`--state all`로 읽는다**" in text
    assert "`--state all`로도 그 세션이 안 나오면" in text
    # (c) is a fallback only; a line form alone must not promote a brake
    assert "는 **role을 읽지 못했을 때의 대체**이고" in text
    assert "꼴만으로는 리뷰 판정이라 하지 않는다" in text
    # a session absent from the roster is a brake, one way only
    assert "**명부에 없는 세션은 제동이다 — 예외 없이 한 갈래다.**" in text
    assert "머리는 있는데 그 세션이 명부에 없으면 접두를 보지 않고 제동이다" in text
    # the prefix fallback must not flip the brake default either
    assert "아니면 **여전히" in text and "제동이다**" in text
    assert "머리가 없으면 셋 다 서지 않는다" in text
    # own comments are neither: ordering keeps them out of both lists
    assert "**자기 코멘트는 이 갈래에 들지 않는다.**" in text
    # everything else is a brake, including a session absent from the roster
    assert "**그 밖의 전부 — 상위의 제동이다.**" in text
    # "absent" means absent under `--state all`, the flag (a) names; that flag
    # keeps closed sessions, so a finished reviewer is not absent
    assert "**명부에 없는 세션**(`--state all`로도 안 나오는 세션이므로" in text
    assert "그 세션이 명부(`claunch mesh members <mesh> --state all`)에서" in text
    # (b) is per line and per run, and compares against the line's author
    assert "**줄 단위**다" in text
    assert "그 답이 **이 줄**을 낳았다" in text
    assert "**그 줄을 쓴 세션**의 이름과 같으면 (b)의 후보다" in text
    assert "저널은 **런 전체**를 읽는다" in text
    # the pairing value is the ask_opened..ask_answered window — ask_answered
    # carries no tip (s404-rev, s490-rev, s511-rev, s1236-rev2, s648-rev).
    # The v1 names must be the ones the v1 engine emits: `ask_opened`, not
    # `ask_routed`; `step`/`visit`, not `instance`; `by_session` is on the
    # responder branch (s648-rev, confirmed in cflow/engine.py by s1389-rev).
    assert "`ask_answered`에는" in text
    assert "`ask_opened`와 `ask_answered`의 시각" in text
    assert "`step`이 `peer-review`인" in text
    assert "`by_session`에 그대로 있다" in text
    # the pairing must FILTER on something. The clause "ask_answered's `at`
    # lies between ask_opened's `at` and ask_answered's `at`" is the interval's
    # own endpoint, so it is true by definition and rejects nothing
    # (s1262-rev). The predicate is the line head's time plus `step`
    # (claunch-nj5yq defect 1).
    assert "거르는 값은 **머리 시각**과" in text
    assert "정의상 늘 참이고 아무것도 거르지 않는다(s1262-rev 지적)" in text
    assert "그 절은 조건이 아니라 판독 절차의 서술이므로 술어로 쓰지 않는다" in text
    # the minute/second boundary rule — the board head is minute-granular,
    # the journal `at` is second-granular, so the head is widened to its whole
    # minute and the test is overlap (s490-rev, s597-rev; claunch-nj5yq
    # defect 2).
    assert "**분과 초의 경계는 머리 쪽을 그 분 전체로 펼쳐 정한다**" in text
    assert "`[HH:MM:00, HH:MM:59]` 구간으로 펼치고" in text
    assert "겹치면** 든다(양 끝 포함, 겹침 판정)" in text
    assert "내림도 올림도 쓰지 않는다" in text
    # The JUSTIFICATION must be true. This sentence has now been wrong twice:
    # first "overlap sits between floor and ceil" (it is the widest), then
    # "overlap is their union" — which s597-rev disproved: with an ask that
    # opens and closes inside one minute (10:05:10–10:05:40, head 10:05)
    # floor and ceil are BOTH false and only overlap is true. Overlap is a
    # strict superset of the union.
    assert "**겹침이 셋 가운데 가장 넓다**" in text
    assert "내림은 여는 분의 줄을" in text
    assert "빠뜨리고(구간 10:05:30–10:29:08에서 머리 10:05는 내림 False·" in text
    assert "올림은 답한 분의 줄을 빠뜨린다(머리 10:29가" in text
    assert "**포함하고 그보다 넓다**" in text
    assert "10:05:10–10:05:40, 머리 10:05) 내림·올림이 둘 다 False인데" in text
    assert "겹침만 True다(s597-rev 재심)" in text
    assert "「둘의 합집합」이라고" in text
    assert "적지 않는다" in text
    # the sentence it replaces names the three it covers -- a bare pronoun
    # ("앞의 셋") does not say which values it means (s511-rev)
    assert "**내림과 올림 둘 다를 덮고 그 둘을 합친 것보다도 넓다**" in text
    assert "앞의 셋을 전부 덮는다" not in text
    # the predicate itself is pinned whole, both bounds and both directions:
    # flipping either operator (`<=` -> `<`, `>=` -> `>`) changes nothing the
    # other assertions see, so the sentence is asserted verbatim (s404-rev,
    # s490-rev, s1236-rev2 -- each measured the flip green)
    assert (
        "겹침의 술어는 `HH:MM:00 <= 답의 at` 이고 `HH:MM:59 >= ask_opened의 at` "
        "둘 다인 것이고" in text
    )
    assert "**값을 치르는 자리도 적는다**" in text
    assert "ask가 열리기 **전** 같은" in text
    assert "경우 (b)가 **서는** 방향이다" in text
    # the false forms must not survive
    assert "내림하면 답 직전 1분의 앞 줄까지" not in text
    assert "겹침은 그 둘의 합집합이고" not in text
    assert "겹침 판정이" not in text
    # board-write-first is a RULE the pairing stands on, not an observation,
    # and its enforcement point is named (claunch-nj5yq defect 3)
    assert "**이 짝짓기는 「응답자가 보드에 먼저 쓰고 답한다」는 규칙" in text
    assert "관측된 습관이 아니라 규칙이다" in text
    assert "그 지시문이 이 규칙의 강제" in text
    # "v1 always emits by_session" was responder-only: the person-answer path
    # (cflow select/approve override) writes by_session None and no visit
    # (engine.py:1099-1106) — s1262-rev, s511-rev, s404-rev; claunch-nj5yq
    # defect 4. Pinning the code sites keeps the claim from widening again.
    assert "**응답자 갈래에서만** 그 필드가 있다" in text
    assert "`cflow/engine.py:5398`" in text
    assert "`by_session`이 `None`이고 `visit`도 없다(`engine.py:1099-1106`)" in text
    # "늘 싣지 않는다" read as "never emits at all", contradicting the
    # sentence right before it (s511-rev). The scope must be "not always".
    assert "v1은 그 필드를 **늘 싣는 것은 아니다**" in text
    assert "「이 답은 응답자 갈래가 아니다」로 읽는다" in text
    # the v2 runtime citation must be accurate: the changes/pass emit has
    # `by` only, the abstain emit also carries `by_session` (s597-rev
    # measured runtime.py:6622 @ bfece51f)
    assert "**`changes`·`pass` 답 emit" in text
    assert "`abstain` emit(`:6622`" in text
    assert "`by_session`을 함께 싣는다**" in text
    # no dangling reference: four reviewers caught this paragraph promising a
    # fallback below that the canon does not carry (s648-rev, s490-rev,
    # s1389-rev, s1236-rev2). The handle-to-session mapping lives in (a); the
    # paragraph must point there and must not quote the dead phrase either,
    # or the "phrase absent" check would pass on its own explanation.
    assert "이 문단이 앞선 회차에 약속한 폴백은 v1 정본 어디에도" in text
    assert "위 (a)이고 거기에 그 변환이 있다" in text
    assert "아래 폴백" not in text
    # the names the v1 engine does not emit appear only to be ruled out —
    # the prose names them precisely so the next reader does not copy them
    # back in (s648-rev: v1 emits ask_opened and has no ask_routed at all)
    assert "v1에는 `ask_routed` 이벤트가 없고" in text
    assert "`instance`도 `channel`도 없다" in text
    assert "「답 이후 첫 줄」은 방향이 반대다" in text
    assert "줄의 `@ <tip>`은 이 판정에 쓰지 않는다" in text
    # the line count is never pinned in the prose — the journal grows
    assert "줄 수를 문면에 박지 않는다" in text
    # the `resolves` fact the first implementation got wrong
    assert "`resolves`는 최상위에" in text
    assert "그룹마다의 `resolves` 필드는 없다" in text
    # the parent-worker anchor
    assert "부모 워커가 답하는 편성에서 첫 그룹은 worker(ancestor)이고" in text
    # the prefix survives only as the fallback, both directions stated
    assert "**줄 머리 접두가 마지막 대체다**" in text
    assert "`PR-REVIEW #<번호>`로 시작하면 제동이고" in text
    assert "주체가 리뷰어인 줄은 접두가 붙어 있어도 리뷰 판정이고" in text
    assert "주체가 리뷰어가 아닌 줄은 접두가 없어도 제동이다" in text
    # the three measured lines and their measured author
    assert "claunch-o8pb7" in text and "claunch-u9m6z" in text and "claunch-75kfl" in text
    assert "셋 다 상위(s29)가 쓴 줄이다" in text
    # the prefix case that *was* caught still sits there as the fallback example
    assert "`PR-REVIEW #530 CHANGES REQUESTED @ e6daa14b: …`" in text
    # the ordering claim survives the rewrite
    assert "이 규칙이 자리 규칙보다" in text and "앞선다" in text


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_v1_gate_pins_its_three_load_bearing_sentences(layer):
    """Three sentences of the v1 check 4 survived every mutation (s490-rev,
    claunch-eyz0s.2.1 rework). Mutating the canon *and* the project layer to
    the same bytes left all four modules at 250 passed, so none of them was
    pinned:

    1. a tip-less ``CHANGES REQUESTED`` "cannot be told apart on the board --
       then it is escalate". Flip it to 「read as 재심 대기」 and the upper
       session's decline becomes a waiting review.
    2. ``BLOCKED`` is cleared only by a ``CLEARED`` naming the *same* tip.
       Drop the same-tip condition and a stale lift from an earlier tip
       clears a brake it never addressed.
    3. the evidence bundle must carry ``미해소 마커: …`` or ``미해소 마커 없음``.
       Delete that line and the upper session reads a round as reviewed when
       the marker is still open.

    Each assertion below names the sentence itself, so the mutation that
    removes or inverts it fails here rather than passing silently."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    text = " ".join(model.load(path).steps["landing"].select.prompt.split())
    # 1. tip 없는 마커는 어느 회차의 판정인지 갈리지 않는다 → escalate
    assert "판정인지 보드에서 갈리지 않는다 — 그때는 escalate다" in text
    # 2. CLEARED는 같은 tip만 푼다
    assert "같은 tip의 `CLEARED: ... @ <tip>`가 풀고" in text
    assert "다른 tip의 CLEARED는 풀지 않는다" in text
    # 3. 증거 묶음의 미해소 마커 줄
    assert "`미해소 마커: CHANGES REQUESTED @ <tip> — 재심은 <무응답 통과>`" in text
    assert "`미해소 마커 없음`" in text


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


@pytest.mark.parametrize("layer", ["bundled", "project"])
def test_the_v1_peer_review_question_orders_the_board_line_before_the_answer(layer):
    """Check 4 pairing (b) stands on "the responder writes the board line
    BEFORE answering": the comment head's minute must not fall past the
    journal's `at`. The gate prose calls this the rule's enforcement point,
    so the enforcement point itself has to carry the rule -- in both layers,
    or the prose names a place where nothing is enforced (s597-rev measured
    this on the v1 side: rewriting the sentence to "이 코멘트는 답 뒤에
    남겨도 된다" left the 3-module selection fully green)."""
    path = (
        _bundled("improv-worker") if layer == "bundled"
        else PROJECT_OVERRIDES / "improv-worker.yaml"
    )
    wf = model.load(path)
    question = " ".join(str(wf.steps["peer-review"].select.prompt or "").split())
    assert "**이 코멘트를 이 답보다 먼저 남긴다.**" in question
    assert "코멘트 머리 시각이" in question
    assert "답의 저널 `at`보다 앞서야" in question
    assert "구간 밖으로 나가고 (b)는 그 줄을 놓쳐 제동으로" in question
    # and the failure direction is stated, so the rule is not mistaken for a
    # correctness gate
    assert "escalate 방향이라 잘못된 통과는 아니다" in question
    # a failed board write must not silently become "answer first"
    assert "보드 쓰기가 실패하면 답하기 전에 그 사실을 밝히고" in question
    # the opposite order must not survive
    assert "답 뒤에 남겨도 된다" not in question
