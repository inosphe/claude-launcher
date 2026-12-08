"""``claunch workspace ...`` — the directories a session may be spawned in.

See :mod:`claude_launcher.workspaces` for what a workspace is and why the web
UI's directory field is a picker over these rather than a text box.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

from . import workspaces


def _cmd_add(args: argparse.Namespace) -> int:
    # Registering a directory is vouching for it, which is the person's call.
    # The same table the spec import and the fleet launch consult
    # (``permissions.workspace.register``) decides whether a managed session
    # may do it on its own. A person's own shell (no ``CLAUNCH_SESSION``) is
    # always allowed.
    from . import permissions
    from .daemon import actors
    declared = actors.env_header()
    actor = (actors.parse_header(declared) if declared
             else {"kind": actors.USER, "via": actors.VIA_CLI})
    allowed, why = permissions.allows("workspace.register", actor)
    if not allowed:
        print(f"error: {why}", file=sys.stderr)
        return 1
    before = {w.name for w in workspaces.list_all()}
    ws = workspaces.add(args.path or os.getcwd(), name=args.name)
    verb = "added" if ws.name not in before else "workspace"
    print(f"{verb} {ws.name!r} -> {ws.path}")
    print(
        "pick it as the directory when creating a session "
        "(web UI, or 'claunch new-session -c <path>')"
    )
    return 0


def _cmd_ls(_args: argparse.Namespace) -> int:
    entries = workspaces.list_all()
    if not entries:
        print(
            "no workspaces yet; register one with "
            "'claunch workspace add <dir>' (or '.' for the current directory)"
        )
        return 0
    width = max(len(w.name) for w in entries)
    for w in entries:
        # A missing directory is reported, not hidden: the entry is still the
        # user's, and an unplugged drive should read as "not here right now"
        # rather than as the workspace having vanished.
        note = "" if w.exists() else "   (missing)"
        print(f"{w.name:<{width}}  {w.path}{note}")
    return 0


def _cmd_rm(args: argparse.Namespace) -> int:
    ws = workspaces.remove(args.workspace)
    print(f"removed workspace {ws.name!r} (the directory itself is untouched)")
    return 0


def _base_verified(repo: str, base: str, base_hash: str) -> bool:
    """The recorded commit must still be on the named base branch."""
    from .daemon import work_checkout
    if not base or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base_hash):
        return False
    ref = work_checkout._git(repo, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
    if ref is None or ref.returncode != 0:
        return False
    ancestor = work_checkout._git(repo, "merge-base", "--is-ancestor", base_hash, ref.stdout.strip())
    return ancestor is not None and ancestor.returncode == 0


def _cmd_activate(_args: argparse.Namespace) -> int:
    """Persist a checkout only after this run records the person's choice."""
    from .cflow2 import store
    from .daemon import work_checkout, work_location

    session = os.environ.get("CLAUNCH_SESSION", "")
    cwd = os.path.abspath(os.getcwd())
    if not session:
        print("error: work location activation requires a claunch session", file=sys.stderr)
        return 2
    try:
        state = store.RunStore(cwd, session).load_state()
        tree = work_checkout.approved_move(state, cwd)
        selected = (state.get("data") or {}).get("workspace_move") or {}
        if not isinstance(selected, dict):
            raise work_location.WorkLocationError("invalid work location in the run")
        board = str(selected.get("board_cwd") or "")
        if (not tree or not board or not os.path.isdir(board) or
                not str(selected.get("branch") or "").startswith(session + "-")):
            raise work_location.WorkLocationError("the run has no valid user-selected worktree")
        base = str(selected.get("base") or "")
        base_hash = str(selected.get("base_hash") or "")
        head = work_checkout._git(tree, "rev-parse", "--verify", "HEAD")
        if (head is None or head.returncode != 0 or head.stdout.strip() != base_hash or
                not _base_verified(str(selected.get("repository") or ""), base, base_hash)):
            raise work_location.WorkLocationError("the new worktree does not match the recorded base commit")
        status = work_checkout._git(tree, "status", "--porcelain", "--untracked-files=all")
        if status is None or status.returncode != 0 or status.stdout.strip():
            raise work_location.WorkLocationError("the new worktree is not clean")
        from . import daemon_client, workspace_check
        client = daemon_client.connect()
        if client is None or workspace_check.occupancy_axis(client, session, tree, strict_unknown=True).ok is not True:
            raise work_location.WorkLocationError("worktree occupancy could not be confirmed")
        from . import cli_beads
        original_board, chosen_board = cli_beads.resolve(cwd), cli_beads.resolve(board)
        issue = str(((state.get("data") or {}).get("claim") or {}).get("issue") or "")
        if chosen_board != original_board or (issue and original_board is None):
            raise work_location.WorkLocationError("the selected board differs from the run's board")
        record = {key: str(selected[key]) for key in
                  ("worktree", "repository", "branch", "base", "base_hash", "run_cwd", "board_cwd")}
        record["issue"] = issue
        record["board_db"] = str(original_board.db) if original_board else ""
        work_location.write(session, record)
        # The approved tree is where the round works; move the session into it
        # (claunch-fnu6g E). The daemon decides -- it re-reads the gate answer
        # -- so this call cannot start a move the gate never approved. A
        # harness that cannot be migrated stays where it is and uses the saved
        # location; only a gate refusal fails this verifier.
        outcome = _ask_daemon_to_move(client, session)
    except (store.StoreError, work_location.WorkLocationError, KeyError, OSError) as exc:
        print(f"error: cannot activate work location: {exc}", file=sys.stderr)
        return 2
    print(f"work location: {tree}" + (
        "" if outcome.get("moved")
        else f" (staying in place: {outcome.get('reason') or 'not moved'})"))
    return 0


def _ask_daemon_to_move(client, session: str) -> dict:
    """Ask the daemon to move ``session`` into its approved tree.

    Nothing is raised for a daemon that cannot carry the session (a
    non-claude harness, no pinned conversation, a transient error): the
    location is already written and the round continues in place. A gate
    refusal (HTTP 409) is raised -- the run says a move was approved, so a
    verifier that walked past it would let the round run somewhere the gate
    did not choose."""
    post = getattr(client, "post", None)
    if post is None:
        return {"moved": False, "stay": True, "reason": "no daemon connection"}
    from . import daemon_client
    try:
        return post(f"/api/sessions/{session}/activate-work-location", {}, timeout=120.0)
    except daemon_client.DaemonClientError as exc:
        if getattr(exc, "status", None) == 409:
            from .daemon import work_location
            raise work_location.WorkLocationError(str(exc)) from exc
        return {"moved": False, "stay": True, "reason": str(exc)}


def _cmd_current_repository(args: argparse.Namespace) -> int:
    """The workspace-gate's empty new-worktree answer, as the move reads it
    (claunch-wulwa): workspace-prepare prints this instead of guessing, and
    ``approved_move`` validates against the same function."""
    from .daemon import work_checkout
    cwd = os.path.abspath(args.cwd or os.getcwd())
    repo = work_checkout.current_repository(cwd)
    if not repo:
        print(f"error: {cwd} is not in a git repository whose main checkout could be read",
              file=sys.stderr)
        return 2
    print(repo)
    return 0


_LOCATION_FIELDS = ("worktree", "repository", "branch", "base", "base_hash", "board_cwd", "run_cwd")


def _check_location_board(record: dict) -> None:
    from . import cli_beads
    from .daemon import work_location
    try:
        current = cli_beads.resolve(record["board_cwd"])
    except (OSError, ValueError) as exc:
        raise work_location.WorkLocationError(f"cannot resolve saved board: {exc}") from exc
    current_db = str(current.db) if current else ""
    def normalize(value):
        return os.path.normcase(os.path.abspath(value)) if value else ""
    if normalize(current_db) != normalize(record["board_db"]):
        raise work_location.WorkLocationError("the saved board now resolves to a different database")


def _location(session: str, cwd: str) -> dict:
    from .daemon import work_location
    if not session:
        return {key: None for key in _LOCATION_FIELDS}
    record = work_location.read(session)
    if record is None:
        return {key: None for key in _LOCATION_FIELDS}
    work_location.validated(session, cwd)
    _check_location_board(record)
    return {key: record.get(key) for key in _LOCATION_FIELDS}


def _cmd_location(_args: argparse.Namespace) -> int:
    from .daemon import work_location
    try:
        session = os.environ.get("CLAUNCH_SESSION", "")
        result = _location(session, os.path.abspath(os.getcwd()))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except work_location.WorkLocationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _data_env_name(name: str) -> str:
    """The variable a cflow2 verify gets a top-level run data key in
    (``cflow2.runtime._data_env_name``)."""
    return "CFLOW_DATA_" + re.sub(r"[^A-Za-z0-9]", "_", str(name)).upper()


def _cmd_verify_location(args: argparse.Namespace) -> int:
    from .daemon import work_location
    try:
        actual = _location(os.environ.get("CLAUNCH_SESSION", ""), os.path.abspath(os.getcwd()))
        # A run that never bound the key (taken over through the end-decision
        # new-task) exports it empty or not at all: that is no move data, the
        # same as `{}` (claunch-ktkja). Anything else that fails to parse stays
        # an error. The key is workspace_move unless the step names another:
        # improv-worker-v2 checks each restore attempt in workspace_restore so a
        # failed attempt never reaches workspace_move (claunch-jj0ts).
        key = getattr(args, "data", None) or "workspace_move"
        raw = os.environ.get(_data_env_name(key), "")
        reported = json.loads(raw) if raw.strip() else {}
        if not isinstance(reported, dict):
            raise work_location.WorkLocationError(f"run data {key} is not an object")
        # The report's returns declare every field optional ("str?"), so a
        # report that leaves a field out binds without it: a missing key is
        # null here, the same as `claunch workspace location` prints
        # (claunch-r96ba: `{}` with no saved location failed forever).
        reported = {key: reported.get(key) for key in _LOCATION_FIELDS}
    except (work_location.WorkLocationError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # A mismatch is an answer, not a tool failure: exit 1, the code the
    # workspace-restore-check step reads as 「불일치」 (claunch-jj0ts). Exit 2
    # stays for what kept the command from comparing at all.
    if reported != actual:
        print("error: run data does not match the saved work location", file=sys.stderr)
        return 1
    return 0


def _cmd_refresh_location(_args: argparse.Namespace) -> int:
    """Record this round's branch after branch-setup in the selected repository."""
    from .cflow2 import store
    from .daemon import work_checkout, work_location

    session = os.environ.get("CLAUNCH_SESSION", "")
    cwd = os.path.abspath(os.getcwd())
    try:
        if not session:
            return 0
        saved = work_location.read(session)
        if saved is None:
            return 0
        _check_location_board(saved)
        state = store.RunStore(cwd, session).load_state()
        reported = (state.get("result") or {}).get("branch-setup") or {}
        if (state.get("status") != "running" or not isinstance(reported, dict) or
                reported.get("outcome") != "ok"):
            raise work_location.WorkLocationError("no completed branch-setup in the active run")
        result = reported.get("value") or {}
        if not isinstance(result, dict):
            raise work_location.WorkLocationError("invalid branch-setup result")
        branch = str(result.get("branch") or "")
        tree = str(result.get("worktree") or "")
        if not branch.startswith(session + "-") or not tree:
            raise work_location.WorkLocationError("branch-setup did not report a session-owned worktree")
        updated = dict(saved, worktree=tree, branch=branch,
                       base=str(result.get("base") or ""), base_hash=str(result.get("base_hash") or ""))
        if not updated["base"] or not updated["base_hash"]:
            raise work_location.WorkLocationError("branch-setup did not report its base")
        work_location.validate_record(updated, cwd)
        from . import daemon_client, workspace_check
        client = daemon_client.connect()
        if client is None or workspace_check.occupancy_axis(client, session, tree, strict_unknown=True).ok is not True:
            raise work_location.WorkLocationError("worktree occupancy could not be confirmed")
        if not _base_verified(updated["repository"], updated["base"], updated["base_hash"]):
            raise work_location.WorkLocationError("the reported base does not match its commit")
        if result.get("mode") == "new":
            head = work_checkout._git(tree, "rev-parse", "--verify", "HEAD")
            if head is None or head.returncode != 0 or head.stdout.strip() != updated["base_hash"]:
                raise work_location.WorkLocationError("the new branch does not start at its recorded base")
            status = work_checkout._git(tree, "status", "--porcelain", "--untracked-files=all")
            if status is None or status.returncode != 0 or status.stdout.strip():
                raise work_location.WorkLocationError("the new branch's worktree is not clean")
        updated["issue"] = str(((state.get("data") or {}).get("claim") or {}).get("issue") or "")
        work_location.write(session, updated)
        return 0
    except (store.StoreError, work_location.WorkLocationError, OSError, TypeError, ValueError) as exc:
        print(f"error: cannot update work location: {exc}", file=sys.stderr)
        return 2


def _cmd_code(args: argparse.Namespace) -> int:
    """Open (or stop, or list) a workspace's VS Code server via the daemon.

    The server lives in the daemon (daemon/vscode.py); this prints the URL to
    open, with the daemon's own address in front. Reaching it from a browser
    needs the dashboard's login, the same as every other page of it.
    """
    from . import daemon_client

    client = daemon_client.ensure_running()
    status = client.get("/api/vscode")
    if not status.get("supported"):
        print(f"error: {status.get('reason') or 'not supported here'}", file=sys.stderr)
        return 1
    if args.stop:
        if not args.workspace:
            print("error: --stop needs the workspace (and --worktree) to stop", file=sys.stderr)
            return 1
        key = args.workspace + (f"~{args.worktree}" if args.worktree else "")
        client.post("/api/vscode/stop", {"key": key})
        print(f"stopped {key}")
        return 0
    if not args.workspace and not args.session:
        servers = status.get("servers") or []
        if not servers:
            print("no VS Code servers running")
            return 0
        for s in servers:
            print(f"{s['key']:<40} {s['state']:<9} pid {s.get('pid') or '-':<8} "
                  f"conns {s['connections']}  {s['folder']}")
        return 0
    install = status.get("install") or {}
    if not install.get("installed"):
        if not args.install:
            print(
                f"code-server {install.get('version', '')} is not installed; rerun with "
                "--install to download it (about 220 MB), or open it from the dashboard",
                file=sys.stderr,
            )
            return 1
        client.post("/api/vscode/install")
        print(f"installing code-server {install.get('version', '')} ...", flush=True)
        while True:
            time.sleep(1.0)
            install = client.get("/api/vscode").get("install") or {}
            if install.get("installed"):
                break
            if install.get("state") == "failed":
                print(f"error: install failed: {install.get('error')}", file=sys.stderr)
                return 1
    body = {"session": args.session} if args.session else {"workspace": args.workspace}
    if args.worktree and not args.session:
        body["worktree"] = args.worktree
    opened = client.post("/api/vscode/open", body, timeout=90.0)
    print(f"{client.base_url}/{opened['path']}")
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "workspace",
        aliases=["ws"],
        help="manage the directories sessions can be spawned in",
    )
    wsub = p.add_subparsers(dest="workspace_command", required=True)

    from . import workspace_check

    p_check = wsub.add_parser(
        "check", help="check the session's repository and linked worktree occupancy"
    )
    workspace_check.add_arguments(p_check)
    p_check.set_defaults(func=workspace_check.check)

    p_activate = wsub.add_parser(
        "activate", help="persist the worktree selected in this session's current run"
    )
    p_activate.set_defaults(func=_cmd_activate)
    p_location = wsub.add_parser("location", help="show this session's saved work location")
    p_location.set_defaults(func=_cmd_location)
    p_verify_location = wsub.add_parser("verify-location", help="verify run data against the saved work location")
    p_verify_location.add_argument(
        "--data", default="workspace_move", metavar="KEY",
        help="the run data key holding the reported location (default: workspace_move)")
    p_verify_location.set_defaults(func=_cmd_verify_location)
    p_refresh_location = wsub.add_parser("refresh-location", help="record this round's selected branch")
    p_refresh_location.set_defaults(func=_cmd_refresh_location)
    p_current = wsub.add_parser(
        "current-repository",
        help="print the repository a new-worktree answer with no path means "
             "(the main checkout of this directory's repository)")
    p_current.add_argument("--cwd", default=None,
                           help="the run's directory (default: the current directory)")
    p_current.set_defaults(func=_cmd_current_repository)

    p_add = wsub.add_parser(
        "add", help="register a directory as a workspace (it must exist)"
    )
    p_add.add_argument(
        "path", nargs="?", help="directory to register (default: current directory)"
    )
    p_add.add_argument(
        "--name", help="name to show in pickers (default: the directory's own name)"
    )
    p_add.set_defaults(func=_cmd_add)

    p_ls = wsub.add_parser("ls", aliases=["list"], help="list registered workspaces")
    p_ls.set_defaults(func=_cmd_ls)

    p_rm = wsub.add_parser(
        "rm", aliases=["remove"], help="unregister a workspace (by name or path)"
    )
    p_rm.add_argument("workspace", help="workspace name, or the directory it points at")
    p_rm.set_defaults(func=_cmd_rm)

    p_code = wsub.add_parser(
        "code",
        help="open a workspace (or one of its worktrees) in VS Code in the browser",
        description=(
            "Start the workspace's code-server in the daemon and print the URL. "
            "With no workspace, list the running servers."
        ),
    )
    p_code.add_argument("workspace", nargs="?", help="registered workspace name")
    p_code.add_argument("--worktree", help="a worktree of that workspace (.claude/worktrees/<name>)")
    p_code.add_argument("--session", help="open the server for this session's directory instead")
    p_code.add_argument("--install", action="store_true",
                        help="download code-server first if it is missing")
    p_code.add_argument("--stop", action="store_true", help="stop that server")
    p_code.set_defaults(func=_cmd_code)
