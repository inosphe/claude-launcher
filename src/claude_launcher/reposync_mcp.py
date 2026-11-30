"""MCP access to ``claunch reposync`` for agent sessions (claunch-dh73y).

One tool, ``repo_sync``. A push to the shared remote needs a person's
approval unless ``daemon.reposync_push`` is ``auto``; an agent cannot give
it. The first call files the plan and returns ``waiting_approval`` with a
request id, the person presses Approve in the web UI, and a second call with
that ``request`` carries the plan out -- only if the branch and the remote
are still where they were when it was approved.
"""

from __future__ import annotations

from urllib.parse import quote
from typing import Optional

from . import daemon_client, mcp_rpc, reposync, reposync_flow as flow
from claude_launcher import request_context

TOOLS = [
    {
        "name": "repo_sync",
        "description": (
            "Managed PR-only targets use local_status, local_request and local_apply. "
            "local_request returns an explicit operator resolution when a manager is absent; "
            "never silently appoint a worker. local_apply is only for the bound local-sync-manager. "
            "Keep a repository in step with its clones on other machines through "
            "the remote they share. Clones are matched by remote ADDRESS (host/"
            "owner/repo), never by remote or workspace name. Actions: 'status' "
            "(remotes here, peers sharing them with each one's master against ours, "
            "what a sync would do, other machines' shared branches, local branches "
            "the remote master does not hold -- as of the last fetch), 'plan' "
            "(fetch and plan master, change nothing), 'sync' (master: fast-forward, "
            "or rebase --rebase-merges onto the remote when both sides moved, then "
            "push), 'branch_push' (push a work branch as <this machine>/<branch>), "
            "'branch_pull' (fetch <machine>/<branch>, fast-forward only). "
            "Pass dry_run=true with 'sync' or 'branch_push' to fetch and plan "
            "without the approval gate, the rebase, or the push: the call "
            "answers with status 'dry_run' and the plan card, and nothing "
            "changes locally or on the remote -- the way to exercise the "
            "push path safely before asking a person to approve it. "
            "A push "
            "waits for a person's approval in the web UI unless the user set "
            "daemon.reposync_push=auto: the first call answers 'waiting_approval' "
            "with a request id -- tell the user, end your turn, and call again with "
            "'request' once they approved. After a rebase the result lists branches "
            "left on old commits with the 'git rebase --onto' for each; it moves "
            "none of them, and neither should you without their owner. "
            "You, the calling agent, retain responsibility when a rebase or push "
            "fails: inspect current refs and the error, reproduce and resolve "
            "conflicts in an isolated worktree preserving merge history, run "
            "relevant checks, and finish the synchronization within your authority. "
            "A failed mechanical rebase is aborted and its temporary worktree is "
            "removed; do not assume a rebase remains in progress. Preserve local "
            "edits and other owners' branches. Replan when tips change and obtain "
            "approval for the final resolved tips through the existing gate; do "
            "not reuse stale approval or bypass it with a direct push. Verify "
            "the final remote ref and report the real outcome, or a concrete "
            "blocker requiring the user's decision. Do not stop at relaying a "
            "command error. This tool does not spawn a recovery session for you."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["status", "plan", "sync", "branch_push", "branch_pull", "local_status", "local_request", "local_apply"]},
                "local_request": {"type": "object", "description": "Durable local-sync request binding; see local_status policy. local_apply: request_id and epoch."},
                "workspace": {"type": "string",
                              "description": "workspace name or path (default: this session's directory)"},
                "remote": {"type": "string", "description": "local remote to sync through"},
                "branch": {"type": "string",
                           "description": "sync/plan: default master then main; branch_*: the work branch"},
                "machine": {"type": "string", "description": "branch_pull: the machine that published it"},
                "peer": {"type": "array", "items": {"type": "string"},
                         "description": "status/plan/sync: consult only these relay peers"},
                "force_with_lease": {"type": "boolean",
                                     "description": "branch_push: allow rewriting this machine's own copy"},
                "request": {"type": "string",
                            "description": "sync/branch_push: the approval request id a previous call returned"},
                "dry_run": {"type": "boolean",
                            "description": "sync/branch_push: fetch and plan only, then answer "
                                           "status 'dry_run' with the plan card; no approval "
                                           "gate, rebase, or push, no local or remote change"},
            },
            "required": ["action"],
        },
    },
]


class ReposyncMcpError(Exception):
    pass


def _remote(repo: str, args: dict, c) -> str:
    if args.get("remote"):
        return reposync.choose_remote(repo, args["remote"])
    rows, _ = flow.discover(repo, c, args.get("peer") or ())
    return reposync.choose_remote(repo, None, [r["key"] for r in rows] if rows else None)


def _status(args: dict) -> dict:
    repo, workspace = flow.resolve_repo(args.get("workspace"))
    c = flow.client()
    me, _ = flow.relay_identity(c)
    rows, problems = flow.discover(repo, c, args.get("peer") or ())
    doc = {"repo": repo, "workspace": workspace, "machine": me,
           "remotes": reposync.remote_keys(repo), "peers": rows, "problems": problems}
    # status does not fetch ('plan' does): the plan and the facts beside it
    # stand on the remote-tracking refs as the last fetch left them
    try:
        remote = reposync.choose_remote(repo, args.get("remote"),
                                        [r["key"] for r in rows] if rows else None)
        p = reposync.plan(repo, remote, args.get("branch"), do_fetch=False)
    except reposync.SyncError as exc:
        doc["plan_error"] = str(exc)
        return doc
    key = reposync.url_key(reposync.remotes(repo).get(remote, ""))
    doc["plan"] = flow.plan_card(p, workspace=workspace, key=key)
    doc["fetched"] = False
    doc.update(flow.plan_facts(repo, p, rows, me))
    return doc


def _plan(args: dict, c) -> tuple:
    repo, workspace = flow.resolve_repo(args.get("workspace"))
    remote = _remote(repo, args, c)
    p = reposync.plan(repo, remote, args.get("branch"))
    key = reposync.url_key(reposync.remotes(repo).get(remote, ""))
    return p, flow.plan_card(p, workspace=workspace, key=key)


def _sync(args: dict) -> dict:
    c = flow.client()
    p, card = _plan(args, c)
    if args.get("dry_run"):
        return {"status": "dry_run", "plan": p.to_dict(), "card": card}
    approval = {"mode": "none"}
    if p.pushes:
        gate = flow.authorize(c, card, args.get("request"))
        if not gate["go"]:
            return {**gate, "plan": card}
        approval = flow.gate_approval(gate)
    entry = flow.history_entry(p.repo, kind="master", workspace=card.get("workspace"),
                               remote=p.remote, branch=p.branch, by=flow.actor(),
                               approval=approval)
    result = flow.recorded(entry, lambda: reposync.execute(p, scratch=flow.scratch()),
                           flow.master_done(p))
    reposync.git(p.repo, "config", reposync.REMOTE_CONFIG, p.remote, check=False)
    board = []
    if result.rewritten:
        board = flow.annotate_board(p.repo, result.rewritten, remote=p.remote, branch=p.branch)
    return {"status": "done", **result.to_dict(), "board": board}


def _branch_push(args: dict) -> dict:
    branch = args.get("branch")
    if not branch:
        raise ReposyncMcpError("branch_push needs 'branch'")
    repo, workspace = flow.resolve_repo(args.get("workspace"))
    c = flow.client()
    me, _ = flow.relay_identity(c)
    remote = reposync.choose_remote(repo, args.get("remote"))
    sha = reposync.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
    if not sha:
        raise ReposyncMcpError(f"no local branch {branch!r}")
    target = reposync.shared_ref(me, branch)
    force = bool(args.get("force_with_lease"))
    card = {
        "repo": repo, "workspace": workspace, "remote": remote, "branch": target,
        "action": "publish-force" if force else "publish", "local": sha, "upstream": "",
        "summary": f"push {branch} {sha[:8]} to {remote}/{target}"
                   + (" (force-with-lease)" if force else ""),
    }
    if args.get("dry_run"):
        return {"status": "dry_run", "plan": card}
    gate = flow.authorize(c, card, args.get("request"))
    if not gate["go"]:
        return {**gate, "plan": card}
    entry = flow.history_entry(repo, kind="publish", workspace=workspace, remote=remote,
                               branch=branch, by=flow.actor(), approval=flow.gate_approval(gate),
                               ref=target, force=force)
    flow.recorded(entry, lambda: reposync.publish_branch(repo, remote, branch, me,
                                                         force_with_lease=force),
                  lambda _ref: {"after": sha, "pushed": True})
    return {"status": "done", "remote": remote, "ref": target, "sha": sha}


def _branch_pull(args: dict) -> dict:
    if not args.get("machine") or not args.get("branch"):
        raise ReposyncMcpError("branch_pull needs 'machine' and 'branch'")
    repo, workspace = flow.resolve_repo(args.get("workspace"))
    remote = reposync.choose_remote(repo, args.get("remote"))
    entry = flow.history_entry(repo, kind="pull", workspace=workspace, remote=remote,
                               branch=args["branch"], by=flow.actor(),
                               approval={"mode": "none"},
                               ref=reposync.shared_ref(args["machine"], args["branch"]))
    local, sha = flow.recorded(
        entry, lambda: reposync.receive_branch(repo, remote, args["machine"], args["branch"]),
        lambda got: {"after": got[1], "pushed": False})
    return {"status": "done", "remote": remote, "branch": local, "sha": sha}


def call_tool(name: str, args: dict) -> dict:
    if name != "repo_sync":
        raise ReposyncMcpError(f"unknown tool {name!r}")
    action = args.get("action")
    try:
        if action in ("local_status", "local_request", "local_apply"):
            _, workspace = flow.resolve_repo(args.get("workspace"))
            if not workspace:
                raise ReposyncMcpError("local synchronization requires a registered workspace")
            endpoint = "/api/local-sync/workspaces/" + quote(workspace, safe="")
            client = flow.client()
            if action == "local_status":
                return client.get(endpoint + "/status")
            payload = dict(args.get("local_request") or {})
            if action == "local_apply":
                payload["session"] = request_context.getenv("CLAUNCH_SESSION", "")
                return client.post(endpoint + "/apply", payload)
            payload["requester"] = request_context.getenv("CLAUNCH_SESSION", "")
            return client.post(endpoint + "/request", payload)
        if action == "status":
            return _status(args)
        if action == "plan":
            p, card = _plan(args, flow.client())
            return {"plan": p.to_dict(), "card": card}
        if action == "sync":
            return _sync(args)
        if action == "branch_push":
            return _branch_push(args)
        if action == "branch_pull":
            return _branch_pull(args)
    except (reposync.SyncError, flow.FlowError) as exc:
        error = ReposyncMcpError(str(exc))
        # the log-only evidence (thread stacks of a git timeout, claunch-jtiaw)
        # rides along; mcp_rpc writes it to mcp-server.log, not to the agent
        error.diagnostic = getattr(exc, "diagnostic", None)
        raise error from None
    raise ReposyncMcpError(f"unknown action {action!r}")


SERVER = mcp_rpc.Server(
    name="claunch-reposync",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(ReposyncMcpError, daemon_client.DaemonClientError),
)
