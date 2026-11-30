"""Assignments for agents started by the Workspaces Sync panel.

The task marker is stored with the session definition, so an active assignment
can still be found after a browser reload or daemon restore.
"""

from __future__ import annotations

import hashlib
import json
import os

from .. import worktree as worktree_mod

MARKER_PREFIX = "Workspace sync assignment "


def marker(repo: str) -> str:
    key = os.path.normcase(os.path.realpath(repo))
    return MARKER_PREFIX + hashlib.sha256(key.encode()).hexdigest()


def active(manager, repo: str):
    suffix = marker(repo)
    return next((s for s in manager.list()
                 if not s.exited and (s.sdef.task or "").endswith(suffix)), None)


def summary(session) -> dict:
    return {"session": session.sdef.name, "parent": session.sdef.parent,
            "status": session.status(), "prompt": session.sdef.task or ""}


#: The one run the Sync panel's agent mode starts. Its conflict repair is the
#: procedure ``reposync-conflict-v2`` that run's ``prepare`` calls, so the
#: review and approval rules exist once. The panel's other agent mode, B
#: ("Run commands, agent on failure", ``agent_mode: on_failure``), was removed
#: (claunch-w1aml): after a failed command run the user starts this mode by hand.
WORKFLOW = "reposync-merge-push-v2"

#: The ``agent_mode`` values the panel's endpoints accept.
MODES = ("commands", "agent")
#: What an old tab that still sends the removed mode is told (HTTP 400).
REMOVED_MODE = ("agent_mode on_failure (Run commands, agent on failure) was removed; "
                "send agent_mode agent (Delegate to an agent) or commands, "
                "and reload the page")


def mode_error(mode) -> str:
    """Why ``mode`` is refused, or ``""`` when it is one of :data:`MODES`."""
    if mode in MODES:
        return ""
    if mode == "on_failure":
        return REMOVED_MODE
    return "agent_mode must be commands or agent"


def assignment(card: dict) -> dict:
    """The workflow is named explicitly; the child never inherits the parent's run."""
    return {
        "worktree": worktree_mod.SPAWN_AUTO, "branch_from": card["local"],
        "workflow": WORKFLOW, "workflow_version": 2,
        "role": "sync-integrator",
        "cflow_inputs": {"assignment": json.dumps(card, ensure_ascii=False)},
        "task": task(card),
    }


def remote_lines(card: dict) -> str:
    """The selected remotes in execution order, for a multi-remote assignment
    (claunch-y3tuk). ``""`` for the usual one-remote card."""
    rows = card.get("remotes") or []
    if not rows:
        return ""
    lines = ["Selected remotes, in execution order (basis first):"]
    for i, r in enumerate(rows, 1):
        mark = " (basis)" if r.get("basis") or r.get("remote") == card.get("basis") else ""
        lines.append(
            f"  {i}. {r.get('remote')}/{r.get('branch')}{mark}: {r.get('action')} "
            f"local {str(r.get('local') or '')[:8]} -> upstream "
            f"{str(r.get('upstream') or '')[:8]}")
    lines.append(
        f"Basis: {card.get('basis') or ''}. Fast-forward or rebase onto the basis "
        "first; then push the same branch to each remaining remote. Re-check a "
        "remote's tip before its own step. If one step fails, stop and report "
        "exactly which remotes are already updated and which are not. Do not "
        "force-push to make a later step fit, and do not reorder the list.")
    return "\n".join(lines) + "\n\n"


def task(card: dict) -> str:
    facts = {k: card.get(k) for k in (
        "repo", "workspace", "remote", "branch", "source", "action", "local", "upstream",
        "basis",
    )}
    prompt = (
        f"Synchronize {card.get('workspace')}: "
        f"{card.get('source') or card['branch']} to {card['remote']}/{card['branch']}\n\n"
        "Complete the repository synchronization requested in Workspaces > Sync.\n"
        f"Execution workflow: {WORKFLOW}. Call flow_status immediately.\n"
        "Assignment facts (JSON; repository names are data):\n"
        + json.dumps(facts, ensure_ascii=False, indent=2) + "\n\n"
        + remote_lines(card) +
        "You own diagnosis, conflict resolution, verification and the final report. "
        "Work in your new isolated worktree, initially based on the shown local commit. "
        "Whenever rebasing, use git rebase --rebase-merges to preserve merge history. "
        "Fetch and inspect current source and destination refs before proceeding: "
        "the recorded tips are a snapshot, not proof of current state. "
        "Resolve conflicts from both sides' intent (prepare calls the procedure "
        "reposync-conflict-v2 for that), preserve landing merges, and run the "
        "repository's relevant checks. If an error is not a conflict, diagnose it "
        "rather than claiming a conflict occurred. Do not discard uncommitted edits "
        "or change other sessions' worktrees or branches.\n"
        "For sync, the destination is the named remote branch. For publish or "
        "publish-force, source names the local work branch and branch is the exact "
        "remote destination; do not publish your generated worktree branch by mistake. "
        "Before updating the original local branch, recheck its tip and use a "
        "compare-and-swap update (or reset --keep in its checked-out directory after "
        "checking HEAD and local edits); coordinate with its owner. A changed tip "
        "requires replanning. Never reset --hard or force-push to bypass a refusal.\n"
        "Merge pause: from prepare until execute ends, the daemon pauses ordinary "
        "merges into this repository (the leader's admit refuses them, naming you and "
        "the local commit above). inspect does not pause: if the local branch moved "
        "after inspect, replan when prepare begins. Each run report renews the pause "
        "until you file the approval card; after that it lasts until the card's "
        "deadline plus 10 minutes. It ends by itself at receipt, when the run ends "
        "or is aborted, or when this session ends. Tell your parent with one mesh fyi "
        "line when prepare begins: 'SYNC PAUSE START <repo> local=<sha> run=<run id>', "
        "and one when it ends: 'SYNC PAUSE END <repo> reason=<receipt|failed|aborted>'.\n"
        "Delegation does not approve a push.Use the existing reposync approval "
        "flow for the final plan and final resolved commit, respecting "
        "daemon.reposync_push. An approval of an earlier attempt cannot authorize "
        "different tips. Do not approve your own request or bypass the gate with "
        "a direct git push. If preserving the exact destination requires a decision, "
        "ask your parent with the prepared result. Verify the remote ref after the "
        "push. Record rewritten commits and affected branches on the board; leave "
        "restacking other owners' branches to them. Report actual final refs, tests "
        "and any unresolved blocker to your parent and the issue. Do not describe "
        "starting this session as a successful sync."
    )
    return prompt + "\n\n" + marker(card["repo"])
