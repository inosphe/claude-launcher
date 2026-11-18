"""The daemon asks back the reviewers it ended between two runs of the same
worker (claunch-4hpjw).

improv-worker-v2 keeps one child reviewer for a run. When the run reaches its
settle phase the daemon ends that reviewer (``cflow_clock``'s settle reap); if
the person then answers ``new-task``, the same driver starts a new run in the
same slot, and its peer-review is best taken by the reviewer that already
holds the previous run's review context. Asking for it back used to be the
agent's step (end-new-task called MCP ``resume_session``): prose the agent
could skip, filing a request with no deadline that sat on the dashboard until
somebody answered it.

The user's decision moves the ask to the daemon, which ended the reviewer in
the first place:

* the request is filed here, the moment the clock sees the new run take the
  slot (:meth:`cflow_clock.RunEventClock._finish_end`, successor branch);
* it goes through the same person's card as any resume request
  (:mod:`resume_gate`), with a :data:`TIMEOUT` deadline -- unanswered, it is
  approved and the reviewer comes back;
* a refused filing, a person's Reject and a failed respawn all leave the
  reviewer exited, and the new run's reviewer-ensure spawns a fresh one as it
  always did.

What is filed is recorded where the new run reads it: a ``REVIEWER RECYCLE:``
comment on the new run's issue (reviewer-ensure looks for it before it
spawns) and one line typed into the driver.
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable, List, Optional, Tuple

from . import resume_gate

log = logging.getLogger(__name__)

#: How long the person has to answer before the reviewer is resumed anyway.
TIMEOUT = 300.0

#: ``origin`` on the requests this module files.
ORIGIN = "reviewer-recycle"

#: The actor the board comment is stamped with: the daemon wrote it, not the
#: driver (a comment signed by the driver would read as its own step).
ACTOR = "claunch-daemon"

Comment = Callable[[str, str, str], Awaitable[None]]


def run_issue(slot: Tuple[str, str]) -> str:
    """The issue the run now in ``slot`` was started on (its ``issue``
    input), or "" when it has none or the slot cannot be read."""
    from ..cflow2 import runtime as v2_runtime

    try:
        state = v2_runtime.RunStore(*slot).load_state()
    except Exception:  # noqa: BLE001 -- no slot state: no issue to write on
        return ""
    inputs = (state.get("data") or {}).get("inputs") or {}
    return str(inputs.get("issue") or "").strip()


def reason_for(driver: str, reviewer: str, run_id: str, successor: str,
               issue: str) -> str:
    on = f" (issue {issue})" if issue else ""
    return (
        f"claunch daemon, for {driver}: {reviewer} reviewed {driver}'s run "
        f"{run_id} and was ended by the settle reap. {driver} has started its "
        f"next run {successor}{on}; resuming {reviewer} gives that run's "
        "peer-review the previous review context. Unanswered for "
        f"{int(TIMEOUT // 60)} minutes, it is resumed; Reject and {driver} "
        "spawns a fresh reviewer instead."
    )


def comment_line(reviewer: str, record: Optional[dict], refused: str = "") -> str:
    if record is not None:
        return (
            f"REVIEWER RECYCLE: {reviewer} resume-request {record['id']} "
            f"(filed by the claunch daemon; auto-approves at "
            f"{record.get('deadline') or '?'} if nobody answers)"
        )
    return f"REVIEWER RECYCLE: {reviewer} not requested -- {refused}"


def driver_note(reviewer: str, record: Optional[dict], refused: str = "",
                issue: str = "") -> str:
    head = "[claunch reviewer-recycle]"
    where = f" Recorded on {issue} as a REVIEWER RECYCLE comment." if issue else ""
    if record is not None:
        return (
            f"{head} the daemon asked to resume your reviewer {reviewer} for "
            f"this run (resume-request {record['id']}; the person's card "
            f"auto-approves at {record.get('deadline') or '?'}).{where} Your "
            "reviewer-ensure reads its outcome; do not file another."
        )
    return (
        f"{head} your reviewer {reviewer} was not asked back: {refused}.{where} "
        "Your reviewer-ensure spawns a fresh one."
    )


async def recycle(
    *,
    gate: resume_gate.ResumeGate,
    driver: str,
    run_id: str,
    successor: str,
    slot: Tuple[str, str],
    reviewers: List[str],
    comment: Optional[Comment] = None,
    tell: Optional[Callable[[str, str], bool]] = None,
) -> List[dict]:
    """File one resume request per reviewer the settle reap ended, and record
    each outcome. Returns ``[{reviewer, request?, refused?}]``.

    ``comment(cwd, issue, text)`` writes on the board; ``tell(session, text)``
    types into the driver. Either may be None (tests, a board-less daemon)."""
    issue = run_issue(slot)
    out: List[dict] = []
    for reviewer in reviewers:
        record: Optional[dict] = None
        refused = ""
        try:
            record = gate.submit(
                session=driver,
                target=reviewer,
                reason=reason_for(driver, reviewer, run_id, successor, issue),
                timeout=TIMEOUT,
                origin=ORIGIN,
            )
        except (resume_gate.GateBusy, resume_gate.GateRefused) as exc:
            refused = str(exc) or type(exc).__name__
        log.info(
            "reviewer recycle: %s for %r (run %s): %s", reviewer, driver,
            successor, record["id"] if record else f"not requested ({refused})",
        )
        row = {"reviewer": reviewer}
        if record is not None:
            row["request"] = record["id"]
        else:
            row["refused"] = refused
        out.append(row)
        if comment is not None and issue:
            try:
                await comment(slot[0], issue, comment_line(reviewer, record, refused))
            except Exception:  # noqa: BLE001 -- the driver is still told
                log.exception("reviewer recycle: could not comment on %s", issue)
        if tell is not None:
            try:
                tell(driver, driver_note(reviewer, record, refused, issue))
            except Exception:  # noqa: BLE001 -- the comment stands
                log.exception("reviewer recycle: could not tell %s", driver)
    return out


def board_comment(board) -> Comment:
    """``comment`` for :func:`recycle` over the daemon's board
    (:class:`beads.Board`): resolve the run directory's board, add one
    comment stamped :data:`ACTOR`."""

    async def comment(cwd: str, issue: str, text: str) -> None:
        root = await board.root_for(cwd)
        if root is None:
            return
        await board.br(root, ["comments", "add", issue, text], actor=ACTOR)

    return comment
