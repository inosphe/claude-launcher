"""Closing an issue another session holds, on a ``bd`` board (claunch-nw6b1, decision 8).

``bd close`` refuses an actor that is not the assignee::

    cannot close <id>: assignee is "worker-x", actor is "leader-y"; reclaim
    or use --force to override

The user's answer to open decision 8 is "reclaim first". Measured on bd 1.3.4
(isolated server board, 2026-11-17 09:5x UTC), ``reclaim`` RELEASES an issue,
and only when the issue's lease is stale:

=======================  ==========================  ===========================
command                  live claim                  expired lease
=======================  ==========================  ===========================
``bd close``             rc 1, the refusal above     --
``bd reclaim --id``      rc 0, "No stale leases to   rc 0, assignee cleared,
                         reclaim", nothing changes   status ``open``
close after reclaim      rc 1, the same refusal      rc 0, closed
=======================  ==========================  ===========================

So :func:`settle_close` has two branches, and ``reclaim``'s exit code says
nothing about which one it took: a live worker's issue answers rc 0 and is
still held. The assignee is read back after the reclaim and that, not the
reclaim's rc, decides.

- **released** (the holder's lease had expired): ``close`` runs and closes.
- **still held** (the holder is alive): ``close`` still runs, without
  ``--force``, so the refusal the caller sees is bd's own words -- they follow
  bd if it rewords them -- with one line added that the holder is alive and
  has to be coordinated with first.

``--force`` is never passed, on any branch. The user ruled it out for
decision 8 ("the ownership check effectively disappears"), and adding it
where ``reclaim`` did nothing would be that ruled-out option by another road.

MECHANISM ONLY: nothing in claunch calls this yet. The ``claunch beads``
argument form on bd is open decision 9, and the write path (CLI or HTTP) is
open decision 6; the call site is wired in phase P2.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

#: ``argv (after the binary) -> (returncode, stdout, stderr)``.
Runner = Callable[[List[str]], Tuple[int, str, str]]

#: Added under bd's refusal when the holder is still there after the reclaim.
HOLDER_ALIVE = (
    "the session holding {id} is alive (its lease is live, so reclaim "
    "released nothing): coordinate with {assignee!r} first. claunch does "
    "not close it with --force."
)


@dataclass
class SettleClose:
    """What :func:`settle_close` did, step by step.

    ``reclaim_rc`` and ``close_rc`` are kept apart on purpose: ``reclaim``
    answers 0 whether or not it released anything, so reading it as
    "closed" is the defect this record exists to avoid.
    """

    issue_id: str
    reclaim_rc: int
    holder_after_reclaim: Optional[str]
    close_rc: int
    closed: bool
    message: str
    argv: List[List[str]] = field(default_factory=list)


def _assignee(show_out: str) -> Optional[str]:
    try:
        doc = json.loads(show_out or "null")
    except ValueError:
        return None
    if isinstance(doc, list):
        doc = doc[0] if doc else {}
    if not isinstance(doc, dict):
        return None
    value = doc.get("assignee")
    return str(value) if value else None


def settle_close(
    run: Runner, issue_id: str, *, actor: str, reason: str,
) -> SettleClose:
    """Close ``issue_id`` as ``actor``: reclaim, read the holder back, close.

    Never passes ``--force``. See the module docstring for the two branches.
    """
    calls: List[List[str]] = []

    def call(argv: Sequence[str]) -> Tuple[int, str, str]:
        argv = list(argv)
        assert "--force" not in argv and "-f" not in argv, argv
        calls.append(argv)
        return run(argv)

    reclaim_rc, _, _ = call(
        ["reclaim", "--older-than", "0s", "--id", issue_id, "--actor", actor])
    _, show_out, _ = call(["show", issue_id, "--json"])
    holder = _assignee(show_out)
    close_rc, close_out, close_err = call(
        ["close", issue_id, "--reason", reason, "--actor", actor])
    closed = close_rc == 0
    if closed:
        message = (close_out or "").strip()
    else:
        message = (close_err or close_out or "").strip()
        if holder and holder != actor:
            message += "\n" + HOLDER_ALIVE.format(id=issue_id, assignee=holder)
    return SettleClose(
        issue_id=issue_id, reclaim_rc=reclaim_rc, holder_after_reclaim=holder,
        close_rc=close_rc, closed=closed, message=message, argv=calls,
    )
