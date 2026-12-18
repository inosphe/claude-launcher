"""tmux-flavored session subcommands (``new-session``, ``send-keys``, ...).

Kept out of ``cli.py`` for size; :func:`register` wires the subparsers in.
Every handler is a thin client of the daemon's HTTP API via
:mod:`daemon_client` — session commands auto-start the daemon like tmux, while
``claunch daemon ...`` manages it explicitly.

**Two doors make a session, and they are not interchangeable.**
``new-session`` is the human's: every field is spelled out, nothing is
inherited, no lineage is recorded and no policy applies — the caller is the
person who owns the machine. ``spawn`` is a session's: the child inherits what
its parent runs, is recorded as its parent's, joins its mesh, and counts
against the ``spawn`` policy.

``$CLAUNCH_SESSION`` is what tells them apart, and the daemon cannot see it —
an HTTP request carries no caller environment, and the same endpoint serves
the web UI. So the split is enforced here, in the CLI, which is the only place
that knows whose shell it is running in (see :func:`_use_spawn_instead`).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import sysconfig
import time
import webbrowser
from datetime import datetime, timezone
from typing import List, Optional, Tuple
from urllib.parse import quote, urlencode

from . import (
    cli_mesh,
    config as config_mod,
    daemon_client,
    harnesses,
    lineage,
    profile as profile_mod,
    projects,
    providers,
    stdio,
    store,
    worktree,
)
from .daemon import harness as harness_def
from .daemon import instance_manifest
from .daemon import paths as daemon_paths
from .daemon import restart_notice
from .daemon import runtime_state
from .daemon.clipty import CLI_TAB_ENV
from .daemon_client import DaemonClientError

#: How every hint in this module names the restart command. Agents read these
#: hints as much as operators do, and a bare "run 'claunch daemon restart'"
#: reads as an instruction to a session that has no authority to follow it:
#: a restart takes every managed session down, so only the operator restarts
#: (the CLI refuses the command in a managed session). The hint says so
#: in the same breath.
RESTART_HINT = (
    "'claunch daemon restart' -- an operator's command; an agent session "
    "asks the operator instead"
)


def _print_relay_status(client) -> None:
    """Session commands surface relay connectivity constantly (to stderr, so
    scripted stdout parsing stays safe)."""
    try:
        relay = client.get("/api/daemon").get("relay")
    except DaemonClientError:
        return
    print(cli_mesh.relay_line(relay), file=sys.stderr)


# --------------------------------------------------------------------------- #
# session commands
# --------------------------------------------------------------------------- #
INPUT_HELP = (
    "a start input of a cflow v2 workflow that declares 'inputs:', NAME=VALUE "
    "(repeatable; a name given twice becomes a list). Lists take one item per "
    "line or commas; invariants/acceptance take a JSON list of {text, probe}"
)
INPUTS_FILE_HELP = (
    "a JSON object of cflow v2 start inputs (name -> value); --input values "
    "are applied over it"
)


def _cflow_inputs(args: argparse.Namespace) -> Tuple[Optional[dict], Optional[str]]:
    """``(inputs, error)`` from ``--inputs-file`` and ``--input NAME=VALUE``;
    ``(None, None)`` when neither was given. The daemon validates the values
    against the workflow's declaration (``cflow2/inputs.py``)."""
    path = getattr(args, "inputs_file", None)
    pairs = getattr(args, "input", None) or []
    asked = getattr(args, "wizard_inputs", None)
    if not path and not pairs:
        return (dict(asked), None) if asked else (None, None)
    out: dict = {}
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
        except (OSError, ValueError) as exc:
            return None, f"--inputs-file {path}: {exc}"
        if not isinstance(loaded, dict):
            return None, f"--inputs-file {path}: expected a JSON object"
        out.update(loaded)
    seen = set()
    for item in pairs:
        name, sep, value = str(item).partition("=")
        name = name.strip()
        if not sep or not name:
            return None, f"--input expects NAME=VALUE, got {item!r}"
        if name in seen:
            prev = out[name]
            out[name] = (prev if isinstance(prev, list) else [prev]) + [value]
        else:
            out[name] = value
            seen.add(name)
    return out, None


TASK_FILE_HELP = (
    "read the opening instruction from PATH ('-' reads stdin) instead of "
    "--task. Use this for any task text that holds backticks, $ or quotes: "
    "a shell runs `...` and $(...) inside a double-quoted --task argument "
    "as commands before claunch starts (claunch-5hjjt)"
)


def _task_from_file(args: argparse.Namespace) -> Tuple[Optional[str], Optional[str]]:
    """``(task, error)`` from ``--task-file``; ``(None, None)`` when not given.

    The file (or stdin for ``-``) carries the text past the shell: a task
    passed as ``--task "..."`` has its backtick spans executed by the shell
    as command substitutions, which is how a task that quoted
    ``claunch daemon stop`` as a prohibition stopped the daemon
    (claunch-5hjjt).
    """
    path = getattr(args, "task_file", None)
    if not path:
        return None, None
    if getattr(args, "task", None):
        return None, "--task and --task-file cannot be combined; give one"
    try:
        if path == "-":
            raw = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") \
                else sys.stdin.read().encode("utf-8")
            text = raw.decode("utf-8")
        else:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
    except (OSError, ValueError) as exc:
        return None, f"--task-file {path}: {exc}"
    text = text.lstrip("\ufeff").strip()
    if not text:
        return None, f"--task-file {path}: the task text is empty"
    return text, None


def _cmd_new_session(args: argparse.Namespace) -> int:
    inside = os.environ.get("CLAUNCH_SESSION") or ""
    if inside and not args.detached:
        print(_use_spawn_instead(args, inside), file=sys.stderr)
        return 2
    if getattr(args, "wizard", False) and not _run_wizard(args):
        return 1
    if getattr(args, "harness", None):
        print(
            "error: --harness is read-only; select a profile whose harness is "
            "configured with 'claunch set-harness PROFILE HARNESS'",
            file=sys.stderr,
        )
        return 1
    if not args.profile:
        print("error: --profile is required; the profile selects the harness", file=sys.stderr)
        return 1
    if args.role and not getattr(args, "mesh", None):
        print("error: --role requires --mesh", file=sys.stderr)
        return 1
    if getattr(args, "subroles", None) and not getattr(args, "mesh", None):
        print("error: --subrole requires --mesh", file=sys.stderr)
        return 1
    # Resolve from the shared config without requiring a local directory: a
    # CLI may be pointed at a named daemon instance whose reconciled storage
    # is authoritative. The daemon still performs the existence check.
    selected = lineage.effective_harness(
        profile_mod.resolve_selector(args.profile)
    )
    selected_entry = harnesses.get(selected)
    if selected != harnesses.CLAUDE_HARNESS:
        claude_only = []
        for flag, given in (
            ("--resume", args.resume is not None),
            ("--fork-session", args.fork_session),
            ("--null", args.null_token),
        ):
            if given:
                claude_only.append(flag)
        if claude_only:
            print(
                f"error: {', '.join(claude_only)} only applies to the claude "
                f"harness; profile {args.profile!r} selects {selected!r}",
                file=sys.stderr,
            )
            return 1
    if args.borrow and not (selected_entry and selected_entry.borrowable):
        print(
            f"error: --borrow is not supported by harness {selected!r}; "
            "OAuth harnesses use the selected profile's own namespaced login",
            file=sys.stderr,
        )
        return 1
    chosen_model = getattr(args, "model", None)
    if chosen_model and selected_entry and chosen_model not in selected_entry.models:
        known = ", ".join(selected_entry.models) or "(none)"
        print(
            f"error: unknown model {chosen_model!r} for harness {selected!r} "
            f"(known: {known})",
            file=sys.stderr,
        )
        return 1
    chosen_mcp_servers = _mcp_servers_answer(
        getattr(args, "mcp_servers", None)
    )
    if chosen_mcp_servers is not None and selected != harnesses.CLAUDE_HARNESS:
        print(
            f"error: --mcp-servers only applies to the claude harness; "
            f"profile {args.profile!r} selects {selected!r}",
            file=sys.stderr,
        )
        return 1
    chosen_tools = _tools_answer(getattr(args, "tools", None))
    if chosen_tools is not None and selected_entry is not None:
        # The daemon refuses the same two things with a 400; refusing them
        # here names the harness and its list before a daemon is even started,
        # the way an unknown model is refused above.
        if not selected_entry.tools:
            print(
                f"error: --tools is not supported by harness {selected!r}; "
                "it declares no builtin tools",
                file=sys.stderr,
            )
            return 1
        unknown = [t for t in chosen_tools if t not in selected_entry.tools]
        if unknown:
            known = ", ".join(selected_entry.tools)
            print(
                f"error: unknown tool{'s' if len(unknown) > 1 else ''} "
                f"{', '.join(repr(t) for t in unknown)} for harness "
                f"{selected!r} (known: {known})",
                file=sys.stderr,
            )
            return 1
    if args.borrow:
        try:
            lender_name, lender_harness = profile_mod.split_selector(args.borrow)
        except profile_mod.ProfileError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if lender_harness:
            print(
                f"error: borrow targets a base profile; use {lender_name!r}, "
                f"not {args.borrow!r}",
                file=sys.stderr,
            )
            return 1
    env = {}
    for item in args.env or []:
        if "=" not in item:
            print(f"error: --env expects KEY=VALUE, got {item!r}", file=sys.stderr)
            return 1
        key, _, value = item.partition("=")
        env[key] = value
    extra = list(args.args or [])
    if extra and extra[0] == "--":
        extra = extra[1:]
    project_name = getattr(args, "project", None)
    if project_name:
        # Checked here, where the error can name the known projects, and
        # before a worktree is cut: the daemon checks again.
        projects.require(project_name)
    if args.cwd:
        cwd = os.path.abspath(args.cwd)
    else:
        # The project's default workspace stands in for the current
        # directory — a default, and only in the absence of -c. Blank when
        # the project has none (or its workspace is unregistered), and the
        # old answer applies.
        cwd = projects.default_cwd(project_name) or os.getcwd()
    # Resolved here and not in the daemon, on purpose. The daemon builds
    # sessions for three other callers too -- the web UI, a restore after a
    # restart, an agent's spawn -- and none of them has a terminal to ask in
    # or a repository in front of them; a restore in particular must reopen
    # the recorded directory, not invent a second one every boot. The CLI is
    # the only door with a human behind it, so the question is asked here and
    # the daemon is handed a plain, already-decided cwd.
    # A resumed conversation belongs to the directory it was held in (claude
    # stores transcripts per cwd), so it pins the launch there -- from the
    # flag, or from a conversation flag handed straight to the harness.
    tree = worktree.resolve(
        cwd,
        args.worktree,
        resuming=(
            selected == harnesses.CLAUDE_HARNESS
            and (args.resume is not None or harness_def.steers_conversation(extra))
        ),
        rebase_onto=getattr(args, "rebase_onto", "") or "",
        branch_from=getattr(args, "branch_from", "") or "",
    )
    worktree.announce(tree)
    if tree is not None:
        cwd = str(tree.path)
    # No pane label here, deliberately. A created session runs in the daemon's
    # PTY, not in this pane; labelling the shell that launched it would claim
    # the pane is showing an agent that is somewhere else, and nothing would
    # ever take the label off again. `attach` is where a pane really does
    # become a session's terminal, so that is where the label is set -- which
    # covers `-a` below and a later `claunch attach` with the same code.
    body = {
        "name": args.name or "",
        "profile": args.profile,
        "cwd": cwd,
        "args": extra,
        "env": env,
        "cols": args.cols,
        "rows": args.rows,
    }
    if args.restore is not None:
        body["restore"] = args.restore
    if project_name:
        body["project"] = project_name
    if args.role:
        body["role"] = args.role
    if getattr(args, "subroles", None):
        body["subroles"] = list(args.subroles)
    if getattr(args, "prompt_packs", None):
        body["prompt_packs"] = list(args.prompt_packs)
    if getattr(args, "no_daemon_prompt", False):
        body["daemon_prompt"] = False
    if getattr(args, "no_workspace_prompt", False):
        body["workspace_prompt"] = False
    if args.borrow:
        body["borrow"] = args.borrow
    if args.null_token:
        body["null_token"] = True
    if chosen_model:
        body["model"] = chosen_model
    if getattr(args, "effort", None):
        body["effort"] = args.effort
    if getattr(args, "kind", None):
        body["kind"] = args.kind
    # `is not None`, not truthiness: `[]` is the answer `--tools none` gives
    # and has to reach the daemon, where an ABSENT key means "the profile's
    # default".
    if chosen_tools is not None:
        body["tools"] = chosen_tools
    # Same rule for the MCP server selection: absent means the profile's
    # default (its mcp_servers_exclude applied), `[]` is "no MCP servers".
    if chosen_mcp_servers is not None:
        body["mcp_servers"] = chosen_mcp_servers
    # (the daemon echoes both back; _warn_dropped_auth reads that echo)
    # Decided at creation because they are what the session is FOR: a mesh it
    # is not in and a run it does not drive have to be arranged afterwards,
    # with the agent already sitting at a prompt not knowing either.
    # DEPRECATED --as (claunch-exo1o): a mesh handle is the session name. It
    # is not sent; an old script passing it gets a warning, not a failure.
    if args.handle:
        print(f"warning: --as {args.handle!r} is ignored -- a mesh handle is "
              f"always the session name (pass --role to pick a role)",
              file=sys.stderr)
    for key, value in (
        ("mesh", args.mesh),
        ("workflow", args.workflow), ("context", args.context),
        ("task", args.task), ("issue", getattr(args, "issue", None)),
        ("issue_text", getattr(args, "issue_text", None)),
    ):
        if value:
            body[key] = value
    inputs, bad = _cflow_inputs(args)
    if bad:
        print(f"error: {bad}", file=sys.stderr)
        return 1
    if inputs is not None:
        body["cflow_inputs"] = inputs
    # Only sent when it is the answer: a missing key means "mint one", which
    # is what every caller that has never heard of these flags wants. False is
    # the older spelling of "no issue, and do not go looking" and stays that,
    # so a script written before the answer was split keeps its meaning.
    if getattr(args, "no_issue_auto", False):
        body["beads"] = "none-auto"
    elif getattr(args, "no_issue", False):
        body["beads"] = False
    elif getattr(args, "issue_pending", False):
        body["beads"] = "existing-pending"
    if args.connect:
        body["connect"] = args.connect
    # `--resume` with no value is the picker, which argparse hands back as the
    # empty string — the same spelling the API uses, so it passes through.
    if args.resume is not None:
        body["resume"] = args.resume
        body["fork_session"] = args.fork_session
    elif args.fork_session:
        print(
            "error: --fork-session needs --resume [SESSION|UUID]", file=sys.stderr
        )
        return 1
    client = daemon_client.ensure_running()
    info = client.post("/api/sessions", body)
    joined_role = str((info.get("mesh") or {}).get("role") or "")
    print(
        f"created session {info['name']!r} "
        f"(harness: {info['harness']}"
        + (f", profile: {info['profile']}" if info.get("profile") else "")
        + (f", role: {joined_role}" if joined_role else "")
        # No pid yet when the daemon answered before the start (claunch-6qhv4).
        + (f", pid: {info.get('pid')}" if info.get("pid") else "")
        + ")"
    )
    _warn_dropped_auth(args, info)
    _warn_dropped_model(args, info)
    _warn_dropped_tools(args, info)
    _print_onboarding(info)
    if args.attach:
        from . import attach as attach_mod

        return attach_mod.attach(client, info["name"])
    print(
        f"attach: claunch attach {info['name']}  |  browser: {client.base_url}/  "
        f"|  capture: claunch capture-pane {info['name']}"
    )
    _print_relay_status(client)
    return 0


def _run_wizard(args: argparse.Namespace, *, spawn: bool = False) -> bool:
    """Fill ``args`` in from the terminal form. False when the user backed out.

    Deliberately *before* everything else in :func:`_cmd_new_session` and
    :func:`_cmd_spawn`, and deliberately writing back onto the same namespace:
    the wizard is a second way to answer these commands, not a second way to
    create a session. ``new-session``'s refusal from inside a managed session
    is checked first (an agent must not get a form either), and the worktree,
    the spawn policy, the onboarding payload and the attach that follow are
    the code that has always run.

    The daemon is started here rather than at create time because the form's
    lists -- harnesses, profiles, workspaces, roles, meshes, workflows,
    resumable conversations, and for ``spawn`` the parent's own budget -- are
    all things only it knows. Whether there is anyone to show a form to is
    settled first, so a scripted ``--wizard`` fails having started nothing.
    """
    from . import wizard as wizard_mod

    wizard_mod.require_terminal()
    client = daemon_client.ensure_running()
    sources = wizard_mod.DaemonSources(client)
    cwd = os.path.abspath(args.cwd) if getattr(args, "cwd", None) else os.getcwd()
    done = wizard_mod.run(
        args,
        sources=sources,
        cwd=cwd,
        form=wizard_mod.SpawnWizard if spawn else wizard_mod.Wizard,
    )
    # A v2 workflow that declares start inputs: ask them now, unless the
    # command line already gave some (docs/cflow-v2.md 2.6).
    chosen = str(getattr(args, "workflow", "") or "")
    if done and chosen and not getattr(args, "input", None) \
            and not getattr(args, "inputs_file", None):
        name = chosen[3:] if chosen.startswith("v2:") else chosen
        where = os.path.abspath(args.cwd) if getattr(args, "cwd", None) else cwd
        try:
            entries = sources.workflows(where)
        except Exception:  # noqa: BLE001 - no list, no form: the daemon still validates
            entries = []
        entry = next((e for e in entries if e.get("name") == name and e.get("version") == 2),
                     None)
        if entry and entry.get("inputs"):
            args.wizard_inputs = wizard_mod.ask_inputs(entry["inputs"])
    return done


def _warn_dropped_auth(args: argparse.Namespace, info: dict) -> None:
    """Say so when the daemon ignored --borrow/--null instead of honouring it.

    A daemon older than these flags reads no such key and builds the session
    anyway — which for auth is the worst kind of silence: the session comes
    up working, on the wrong login. The echo in the create/spawn response is
    how the caller can tell.
    """
    if (getattr(args, "borrow", None) and not info.get("borrow")) or (
        getattr(args, "null_token", False) and not info.get("null_token")
    ):
        print(
            "  warning: this daemon ignored the auth choice (--borrow/--null) "
            "and the session runs on the profile's own login -- the daemon "
            f"may predate these flags ({RESTART_HINT})",
            file=sys.stderr,
        )


def _warn_dropped_model(args: argparse.Namespace, info: dict) -> None:
    """Report an old daemon that created the session without its model."""
    selected = getattr(args, "model", None)
    if selected is None:
        return
    wanted = str(selected).strip() or None
    if (info.get("model") or None) != wanted:
        print(
            "  warning: this daemon ignored the model choice and the session "
            "uses its harness default -- restart the daemon before relying on "
            "--model",
            file=sys.stderr,
        )


def _tools_answer(text: Optional[str]) -> Optional[list]:
    """``--tools`` as the daemon reads it: absent, ``[]``, or a list of names.

    Three answers, because the daemon reads three: an ABSENT key takes the
    profile's default (or, on spawn, the parent's choice), an explicit
    ``[]`` is "no builtin tools", and a list is exactly those. The literal
    ``none`` is how the empty list is spelled on the command line -- a flag
    that takes a value has no way to take nothing.
    """
    if text is None:
        return None
    names = [part.strip() for part in str(text).split(",") if part.strip()]
    if len(names) == 1 and names[0].lower() == "none":
        return []
    return names


def _mcp_servers_answer(text: Optional[str]) -> Optional[list]:
    """``--mcp-servers`` as the daemon reads it: absent, ``[]``, or names.

    The same three answers as :func:`_tools_answer`: absent takes the
    profile's default selection (its ``mcp_servers_exclude`` applied), an
    explicit ``none`` is ``[]`` ("no MCP servers"), and a comma list names
    exactly the servers to attach.
    """
    return _tools_answer(text)


def _warn_dropped_tools(args: argparse.Namespace, info: dict) -> None:
    """Report an old daemon that created the session without its tools."""
    wanted = _tools_answer(getattr(args, "tools", None))
    if wanted is None:
        return
    if "tools" not in info or sorted(info.get("tools") or []) != sorted(wanted):
        print(
            "  warning: this daemon ignored the tools choice and the session "
            "uses its profile default -- restart the daemon before relying on "
            "--tools",
            file=sys.stderr,
        )


def _use_spawn_instead(args: argparse.Namespace, parent: str) -> str:
    """The refusal ``new-session`` gives when an agent runs it.

    ``new-session`` and ``spawn`` build the same thing by different rights.
    ``new-session`` is the human's: every field spelled out, no lineage, no
    limits — the caller is the person who owns the machine. ``spawn`` is a
    session's: the child inherits what its parent runs, is recorded as its
    parent's, joins its mesh, and counts against the spawn policy.

    An agent that reaches for the human door gets a session that answers to
    nobody: absent from its parent's subtree, in no mesh, with no way to
    report what it was made to do. That has happened, and it fails silently —
    the session comes up, works, and has nowhere to put the result. So the
    door is closed from inside a session, and closed with the other command
    already written out: an agent that is told only "use spawn" still has to
    translate its own flags, and translating ``-c DIR`` is exactly the step
    that sent it here.
    """
    from . import workspaces

    out = ["claunch spawn"]
    if args.name:
        out.append(f"-s {args.name}")
    notes = []
    if args.cwd:
        found = workspaces.find(args.cwd)
        if found is not None:
            out.append(f"--workspace {found.name}")
        else:
            notes.append(
                f"{args.cwd!r} is not a registered workspace, and a child "
                "cannot be sent to a bare path (spawn.allow_cwd) — the user "
                f"registers one with 'claunch workspace add {args.cwd}'"
            )
    for flag, value in (
        ("--mesh", args.mesh), ("--as", args.handle), ("--role", args.role),
        ("--workflow", args.workflow), ("--context", args.context),
        ("--task", args.task), ("--issue", getattr(args, "issue", None)),
        ("--issue-text", getattr(args, "issue_text", None)),
    ):
        if value:
            out.append(f"{flag} {value!r}" if " " in str(value) else f"{flag} {value}")
    for handle in args.connect or []:
        out.append(f"--connect {handle}")
    if args.profile:
        out.append(f"--profile {args.profile}")
        notes.append(
            "--profile needs spawn.allow_profile — without it the child "
            "runs under its parent's profile"
        )
    if args.borrow:
        out.append(f"--borrow {args.borrow}")
        notes.append(
            "--borrow needs spawn.allow_profile — without it the child "
            "authenticates the way its parent does"
        )
    if args.null_token:
        out.append("--null")
    # Both gated by the same key, so they share one note: two notes naming
    # one switch would read as two things to turn on.
    gated = []
    for flag, value in (
        ("--model", getattr(args, "model", None)),
        ("--tools", getattr(args, "tools", None)),
        ("--mcp-servers", getattr(args, "mcp_servers", None)),
    ):
        if value:
            out.append(f"{flag} {value}")
            gated.append(flag)
    if gated:
        notes.append(
            " and ".join(gated)
            + (" need" if len(gated) > 1 else " needs")
            + " spawn.allow_args"
        )
    for item in args.env or []:
        out.append(f"--env {item!r}" if " " in item else f"--env {item}")
    if args.env:
        notes.append("--env needs spawn.allow_env")
    if args.worktree is not worktree.ASK and args.worktree is not worktree.NEVER:
        # `spawn` grew a worktree of its own, so this is a translation now
        # rather than a refusal -- but only a named one travels: the child is
        # cut by the daemon, which has no pane to name a checkout after.
        out.append(
            f"--worktree {args.worktree}" if args.worktree
            else "--worktree <name>"
        )
        if not args.worktree:
            notes.append(
                "name the worktree: a child's is cut by the daemon, which has "
                "no Herdr pane to name one after"
            )
    extra = [a for a in (args.args or []) if a != "--"]
    if extra:
        # Last, always: everything after `--` reaches the harness verbatim,
        # so a flag appended behind it would be swallowed too.
        out.append("-- " + " ".join(extra))
        notes.append("extra harness args need spawn.allow_args")
    if not args.mesh:
        notes.append(
            "no --mesh needed: the child joins yours, and starts connected "
            "to you"
        )
    # ASCII only, like the session listing: this prints to a Windows console
    # as often as not, where an em dash arrives as a question mark.
    lines = [
        f"refused: you are inside the managed session {parent!r}, and "
        "'new-session' is the human's command -- it records no parent, joins "
        "no mesh, and would leave a session that cannot report back to you.",
        "",
        "spawn a child instead:",
        f"  {' '.join(out)}",
    ]
    if notes:
        lines.append("")
        lines.extend(f"  note: {n}" for n in notes)
    lines.extend([
        "",
        "'claunch spawn --help' lists the rest; the 'children' MCP tool says "
        "how many you may still spawn and which workspaces you may send one "
        "to. If you genuinely want a session that is not yours -- unrelated "
        "work, nothing to report -- pass --detached.",
    ])
    return "\n".join(lines)


def _cmd_spawn(args: argparse.Namespace) -> int:
    """Spawn a child of a session, exactly as that session's agent would.

    The same endpoint and the same policy — this is here so the arrangement
    can be built and inspected by hand, and so a refusal can be reproduced
    without an agent in the loop.

    **No worktree question is asked here, and none can be.** ``spawn`` is the
    agent's door: the caller is a session, not a person, so there is nobody to
    answer and a prompt would hang the child that was being created. A child
    inherits its parent's working directory, which means it is already in
    whatever worktree the parent was launched into — the isolation the
    question buys was bought once, upstream. A child that needs a checkout of
    its *own* gets it the way every other spawn directory is chosen: the user
    registers one with ``claunch workspace add`` and it is picked by name.

    ``--wizard`` does not change who this command is for. It is refused from
    inside a session like every other form, so the only caller who ever sees
    it is the person the parent picker exists for -- an agent has its parent
    in ``$CLAUNCH_SESSION`` and needs no list to pick from.
    """
    task, bad = _task_from_file(args)
    if bad:
        print(f"error: {bad}", file=sys.stderr)
        return 1
    if task is not None:
        args.task = task
    if getattr(args, "wizard", False) and not _run_wizard(args, spawn=True):
        return 1
    if getattr(args, "harness", None):
        print(
            "error: --harness is read-only; a child gets the harness of its "
            "profile (change --profile instead)",
            file=sys.stderr,
        )
        return 1
    env = {}
    for item in args.env or []:
        if "=" not in item:
            print(f"error: --env expects KEY=VALUE, got {item!r}", file=sys.stderr)
            return 1
        key, _, value = item.partition("=")
        env[key] = value
    extra = list(args.args or [])
    if extra and extra[0] == "--":
        extra = extra[1:]
    inputs, bad = _cflow_inputs(args)
    if bad:
        print(f"error: {bad}", file=sys.stderr)
        return 1
    if args.handle:
        print(f"warning: --as {args.handle!r} is ignored -- the child's mesh "
              f"handle is its session name (pass --role to pick a role)",
              file=sys.stderr)
    client = daemon_client.ensure_running()
    parent = args.parent or os.environ.get("CLAUNCH_SESSION")
    if not parent:
        print(
            "no parent session: pass one, or run this inside a managed "
            "session (which sets $CLAUNCH_SESSION)"
        )
        return 2
    payload = {
        k: v
        for k, v in (
            ("name", args.name),
            ("fork", getattr(args, "fork", False)),
            ("mesh", args.mesh),
            # DEPRECATED --as (claunch-exo1o): warned about below and sent
            # only so the daemon can read it as a role hint.
            ("handle", args.handle),
            ("role", args.role),
            ("subroles", getattr(args, "subroles", None)),
            ("prompt_packs", getattr(args, "prompt_packs", None)),
            ("connect", args.connect),
            ("workflow", args.workflow),
            ("context", args.context),
            ("notify_parent", getattr(args, "notify_parent", None)),
            ("task", args.task),
            ("issue", getattr(args, "issue", None)),
            ("issue_text", getattr(args, "issue_text", None)),
            ("profile", args.profile),
            ("borrow", args.borrow),
            ("null_token", args.null_token),
            ("model", getattr(args, "model", None)),
            ("effort", getattr(args, "effort", None)),
            ("args", extra),
            ("env", env),
            ("workspace", args.workspace),
            ("project", getattr(args, "project", None)),
            # Cut by the daemon, from the parent's own repository: the child
            # is on the daemon's filesystem and this CLI may not be, and a
            # path travelling in `cwd` is the door `spawn.allow_cwd` keeps
            # shut. See spawn.make_worktree.
            ("worktree", args.worktree),
            ("rebase_onto", args.rebase_onto),
            ("branch_from", getattr(args, "branch_from", None)),
            ("cflow_inputs", inputs),
        )
        if v
    }
    # An empty `--worktree ""` is an answer the daemon refuses with the right
    # spelling (claunch-ouvjx: auto | none | a name); dropped by the
    # comprehension above it would launch the child in the parent's
    # directory without a word.
    if args.worktree is not None and "worktree" not in payload:
        payload["worktree"] = args.worktree
    # `beads: False` is a falsey answer, and the comprehension above keeps
    # only truthy values — it has to be set after, or "no issue" would read
    # as "you did not say". Its auto twin is a string and would survive the
    # comprehension, but it is settled here with it so the two answers to one
    # question are read in one place.
    if getattr(args, "no_issue_auto", False):
        payload["beads"] = "none-auto"
    elif getattr(args, "no_issue", False):
        payload["beads"] = False
    elif getattr(args, "issue_pending", False):
        payload["beads"] = "existing-pending"
    # And again: the daemon prompt rides by default, so only the False that
    # --no-daemon-prompt sets is ever sent.
    if getattr(args, "no_daemon_prompt", False):
        payload["daemon_prompt"] = False
    if getattr(args, "no_workspace_prompt", False):
        payload["workspace_prompt"] = False
    # The wizard uses an explicit empty model to remove the parent's pin and
    # return to the selected harness default.  Keep that distinct from an
    # omitted value, which inherits the parent.
    if getattr(args, "model", None) == "":
        payload["model"] = ""
    if getattr(args, "effort", None) == "":
        payload["effort"] = ""
    # Same again for tools: `[]` is what `--tools none` sends, and the
    # comprehension above would drop it. Absent means "inherit the parent's".
    chosen_tools = _tools_answer(getattr(args, "tools", None))
    if chosen_tools is not None:
        payload["tools"] = chosen_tools
    chosen_mcp_servers = _mcp_servers_answer(
        getattr(args, "mcp_servers", None)
    )
    if chosen_mcp_servers is not None:
        payload["mcp_servers"] = chosen_mcp_servers
    try:
        result = client.post(f"/api/sessions/{parent}/children", payload)
    except daemon_client.DaemonClientError as exc:
        print(exc)
        return 1
    if result.get("pending"):
        # An agent's spawn waits for the person (claunch-iw5i8.16).
        request = result.get("request") or {}
        print(f"spawn request {request.get('id')} is waiting for the person "
              f"(deadline {request.get('deadline')})")
        print(f"  {result.get('note') or ''}".rstrip())
        return 0
    child = result.get("session") or {}
    # Before the success line, not after: a warning that scrolls past the
    # thing it is about reads as being about whatever came next.
    for warning in result.get("warnings") or ():
        print(f"warning: {warning}")
    print(f"spawned {child.get('name')} (child of {parent})")
    wanted_tree = str(args.worktree or "").strip()
    if wanted_tree.lower() == "none":
        wanted_tree = ""
    if wanted_tree:
        landed = os.path.basename(str(child.get("cwd") or "").rstrip("/\\"))
        # `auto` is named by the daemon (worktree.child_name:
        # <parent>-<child>-<stamp>), so only its prefix can be checked.
        if wanted_tree.lower() == "auto":
            prefix = worktree.child_name(parent, str(child.get("name") or ""))
            mismatch = not landed.startswith(prefix.rsplit("-", 2)[0])
        else:
            mismatch = landed != os.path.basename(wanted_tree.rstrip("/"))
        if mismatch:
            # A daemon older than this reads no 'worktree' key and ignores it
            # silently, which would leave the child in the shared checkout the
            # flag was used to escape -- the one failure worth being loud about.
            print(
                f"  warning: asked for worktree {args.worktree!r} but the child "
                f"is in {child.get('cwd')} -- this daemon may predate worktree "
                f"spawning ({RESTART_HINT})",
                file=sys.stderr,
            )
        else:
            print(f"  in {child['cwd']}")
    if args.workspace and child.get("cwd"):
        # The one field that was asked for by name and answered by path:
        # printing it is how the caller sees the registry resolved.
        print(f"  in {child['cwd']}")
    _warn_dropped_auth(args, child)
    _warn_dropped_model(args, child)
    _warn_dropped_tools(args, child)
    _print_onboarding(result)
    if args.attach and child.get("name"):
        from . import attach as attach_mod

        return attach_mod.attach(client, child["name"])
    return 0


def _print_onboarding(result: dict) -> None:
    """Report the legs a create/spawn asked for, one line each.

    Each is reported separately because each can fail on its own: the session
    exists even when the mesh join is what went wrong, and a caller told only
    "created" would go looking for a member that is not there.
    """
    launch = result.get("launch") or {}
    if isinstance(launch, dict) and launch.get("state") == "pending":
        # The daemon answered before arranging (claunch-6qhv4): the legs below
        # are not in this answer. A leg that fails is reported on the session
        # (and to its parent) as it happens.
        print("  starting: the issue link, mesh join and run are arranged in the "
              "background -- a failure files the session as failed")
    mesh = result.get("mesh") or {}
    if mesh:
        if mesh.get("ok"):
            # `connected_to` is now the whole answer — the join wires the
            # member and everything it did not wire is closed, so there is no
            # second "and cut off from" list to print. "nobody" is a real
            # outcome (a mesh whose rules connect nothing but the parent, and
            # a member with no parent in it) and reads better than an empty
            # list, which looks like the field failed to arrive.
            reach = ", ".join(mesh.get("connected_to") or []) or "nobody yet"
            print(f"  mesh {mesh.get('mesh')}: joined as {mesh.get('handle')}, "
                  f"can reach {reach}")
            for peer, err in sorted((mesh.get("connect_errors") or {}).items()):
                print(f"  could not connect to {peer}: {err}")
        else:
            # A remote join that pended is a WAIT, not a failure: the primary
            # has not answered yet. Collapsed into one line with `or`, this
            # printed "mesh join failed: {'pending': True, ...}" -- the reader
            # was told the join had failed, and handed a dict. The round-1
            # incident (claunch-ryvvf) read exactly that for s59/s60, which
            # were waiting on an answer, and the diagnosis took a round.
            # The web card takes the same branch (claunch-mv4nu, d8408352);
            # the two paths saying the same sentence is the point.
            error = mesh.get("error")
            pending = mesh.get("pending")
            if error:
                print(f"  mesh join failed: {error}")
            elif pending:
                who = pending.get("primary") if isinstance(pending, dict) else None
                print(
                    "  mesh join pending: waiting for "
                    f"{who or 'the mesh owner'} to approve"
                )
            else:
                print("  mesh join failed: no reason given")
    channel = result.get("parent_channel") or {}
    if channel:
        print(f"  parent channel {channel['mesh']}: "
              f"{channel['parent_handle']} <-> {channel['child_handle']}")
        print(f"  send to child: claunch mesh send {channel['mesh']} "
              f"{channel['child_handle']} \"...\"")
    flow = result.get("workflow") or {}
    if flow:
        print(
            f"  workflow {flow.get('workflow')}: "
            + ("started" if flow.get("ok") else f"failed -- {flow.get('error')}")
        )
    board = result.get("beads") or {}
    if board.get("issue"):
        # Compared as literals rather than against daemon.beads' constants:
        # this is the daemon's JSON answer, so the strings ARE the contract,
        # and the CLI does not import the daemon package to read one.
        mode = board.get("mode")
        if mode == "joined":
            # The one outcome a human must not have to go looking for: the
            # session is NOT the assignee, and somebody else still is.
            held = board.get("held_by") or "another session"
            went = board.get("notified")
            print(f"  issue {board['issue']}: JOINED -- {held} holds it and "
                  "keeps the assignment; the two settle ownership"
                  + (f" (told {held} on mesh {went})" if went else ""))
        elif mode == "assigned":
            print(f"  issue {board['issue']}: assigned to it")
        elif board.get("from_issue_text"):
            print(f"  issue {board['issue']}: created from the issue text")
        else:
            print(f"  issue {board['issue']}: created from the task")
    if result.get("task"):
        print("  opening task will be typed in once it settles")


def _rebrief_unavailable(name: str, exc: Exception, ident: str = "") -> str:
    """What a session hears when its re-briefing could not be fetched.

    Same shape as the block it replaces, and deliberately so: the agent has
    just lost the conversation-carried half of what it knew, and a bare error
    line does not tell it that. This says which half is missing, that the
    daemon -- not the session -- is what failed, and the one command that
    fixes it once the daemon answers again.

    It does not restate parent/mesh/run/task: every one of those is read from
    the daemon, and the daemon is what could not be reached. Guessing them
    from the environment would put stale answers in front of an agent that
    cannot tell them from fresh ones.

    ``ident`` is the id the caller asked for, when it asked for one. It is
    not decoration: the two callers are missing different things and recover
    by different commands. Naming the whole briefing at a caller that wanted
    one block is wrong on both counts, and the protocol line is the half that
    costs something -- "run the same command again" is only true if the
    command it prints is the one that was run. An agent that follows it
    literally after ``--id`` would fetch the whole briefing and still not
    hold the text it came for.
    """
    if ident:
        missing = (
            f"what is missing: the one block you asked for by id ({ident}) "
            "-- not the whole re-briefing, which is a separate call. Whether "
            "that id is still held is unknown from here: the daemon is what "
            "stores the text and it is what did not answer."
        )
        protocol = (
            "protocol: do not read this as 'no such id' -- that is a "
            "different answer and it arrives on stderr with exit 1. Run "
            f"`claunch rebrief --id {ident}` again; it will answer once the "
            "daemon is back. If it keeps failing, say that the text is "
            "unrecoverable for now rather than reconstructing it from memory "
            "-- reconstructing it is the thing the id exists to avoid."
        )
    else:
        missing = (
            "what is missing: who is reachable on your mesh, which replies "
            "you owe, where your cflow run stands, your parent and children, "
            "and your opening task. None of it is in this conversation any "
            "more."
        )
        protocol = (
            "protocol: do not carry on as if the summary above were "
            "complete. Run `claunch rebrief` again -- it is the same command "
            "and it will answer once the daemon is back. If it keeps "
            "failing, say so rather than guessing at the missing state."
        )
    head = "# claunch rebrief: unavailable"
    if ident:
        head += f" [text id: {ident}]"
    return "\n".join(
        [
            "---",
            head + " -- machine-generated",
            f"session: {name}",
            "what happened: your context was compacted or cleared, and the "
            "re-briefing that restores the derived half of it could not be "
            f"fetched -- the daemon did not answer ({exc}).",
            missing,
            protocol,
            "---",
        ]
    )


def _report_hook_conversation(client, name: str) -> None:
    """Hand the daemon the session id the harness's hook payload carries.

    claude runs this command as its SessionStart hook on ``compact`` and
    ``clear`` (:data:`harness.REBRIEF_HOOK_SETTINGS`) and pipes the hook
    payload to stdin — measured 2026-09-15: ``{"session_id", "transcript_path",
    "cwd", "hook_event_name": "SessionStart", "source": "startup|compact|
    clear|resume"}``. ``/clear`` mints a NEW session id and continues in a new
    transcript file; until the daemon hears that id, its definition keeps the
    pre-clear one, and a restore would reopen (and the transcript page would
    read) the conversation the session just left. This is the report that
    closes that gap; the daemon no-ops when the id is the one already pinned.

    Never fatal: the hook fires once, at the moment the context was lost, and
    its real job is the briefing on stdout. A payload that cannot be parsed
    or posted costs the pin only, and the next hook firing posts again.
    """
    if sys.stdin is None or sys.stdin.isatty():
        return  # a human at a terminal: nothing piped, and no hook payload
    try:
        raw = stdio.read_stdin()
    except OSError:
        return
    if not raw.strip():
        return
    try:
        payload = json.loads(raw)
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    if payload.get("hook_event_name") != "SessionStart":
        return
    conversation_id = str(payload.get("session_id") or "").strip()
    if not conversation_id:
        return
    try:
        client.post(
            f"/api/sessions/{name}/conversation",
            {
                "conversation_id": conversation_id,
                "source": str(payload.get("source") or ""),
                "transcript_path": str(payload.get("transcript_path") or ""),
            },
        )
    except DaemonClientError:
        pass


def _rebrief_pack(name: str, pack: str) -> int:
    """``claunch rebrief --pack``: load an mcp- prompt pack (claunch-6esft).

    Unlike the hook form, an unreachable daemon is an ordinary error here:
    the agent asked for one pack on purpose and is reading the exit code.
    """
    try:
        found = daemon_client.ensure_running().get(
            f"/api/sessions/{name}/rebrief?pack={quote(pack, safe='')}"
        )
    except DaemonClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if found.get("status") != "loaded":
        loadable = ", ".join(found.get("loadable") or ()) or "none"
        print(f"{found.get('note') or 'no such pack'} (loadable: {loadable})",
              file=sys.stderr)
        return 1
    print(found.get("text") or "")
    return 0


def _cmd_rebrief(args: argparse.Namespace) -> int:
    """Print a session's re-briefing — the SessionStart hook's whole job.

    Every claude session's hook runs this bare on ``compact``/``clear`` (see
    :data:`harness.REBRIEF_HOOK_SETTINGS`), and claude reads the stdout back
    into context — so stdout carries the block and nothing else, and a session
    with nothing to be told prints nothing there. The aside goes to stderr,
    for the human running it by hand: silence would read as the command
    failing, when it is the answer.

    An unreachable daemon is the one failure answered on stdout rather than
    raised (:func:`_rebrief_unavailable`): a hook that fires once, at the
    moment the context was lost, has no second chance, and an error the agent
    never sees leaves it working from a summary it believes is complete.
    """
    name = args.session or os.environ.get("CLAUNCH_SESSION")
    if not name:
        print(
            "error: no session: pass --session NAME, or run this inside a "
            "managed session (which sets $CLAUNCH_SESSION)",
            file=sys.stderr,
        )
        return 2
    # Read before the try, not inside it. This comes from the argv the caller
    # typed and needs no daemon, and the except branch below has to know which
    # of the two calls it is answering -- computed inside, it would be unbound
    # exactly when ensure_running() is what raised.
    ident = (getattr(args, "id", "") or "").strip()
    pack = (getattr(args, "pack", "") or "").strip()
    if pack:
        return _rebrief_pack(name, pack)
    try:
        client = daemon_client.ensure_running()
        # First duty of the hook form: tell the daemon which conversation
        # this session is actually on (a /clear minted a new id). Before the
        # briefing fetch, so a daemon that goes down mid-hook loses nothing
        # but the pin, which the next hook firing restores.
        _report_hook_conversation(client, name)
        if ident:
            # One addressed block instead of the whole briefing. Printed as
            # plain text on stdout like the block is, because the caller is an
            # agent reading it back into context, not a program parsing it.
            #
            # Inside the same try as the whole-briefing fetch, and for a
            # sharper version of the same reason: a session calling with an id
            # has already worked out that the text is gone from its context.
            # An error it cannot see would leave it believing the id it holds
            # is unrecoverable rather than momentarily unreachable.
            found = client.get(
                f"/api/sessions/{name}/rebrief?id={quote(ident, safe='')}"
            )
            if found.get("status") == "recalled":
                print(f"# claunch rebrief: {found.get('kind')} [text id: {ident}]")
                print(found.get("text") or "")
                return 0
            if found.get("status") == "loaded":
                # an mcp- pack's id: the text arrives with its own header
                print(found.get("text") or "")
                return 0
            # The daemon answered and has no such id -- a different fact from
            # not reaching it, and the caller must be able to tell them apart.
            print(found.get("note") or f"no block with id {ident!r}", file=sys.stderr)
            return 1
        block = client.get(f"/api/sessions/{name}/rebrief").get("block") or ""
    except DaemonClientError as exc:
        # The one failure that costs something. This command is a hook, it
        # fires exactly once, and the moment it fires is the moment the
        # session's derived context has just been squeezed or thrown away --
        # so a daemon that cannot be reached here is not a retry away, it is
        # a re-briefing the session never gets. Observed: s167, 2026-08-26
        # 13:19:27Z, 'daemon did not come up within 15s', 21 seconds after
        # its compaction, and nothing told it.
        #
        # The answer goes to STDOUT, because stdout is the half claude reads
        # back into context and stderr is not: an error the agent cannot see
        # is the same as no error at all. Exit 0 for the same reason a hook
        # is declared non-blocking -- failing the hook does not un-compact
        # anything, and a session that at least knows what it is missing can
        # ask for it again.
        print(_rebrief_unavailable(name, exc, ident))
        return 0
    if not block:
        print(
            f"(nothing to re-brief for {name!r}: no mesh membership, no cflow "
            "run, no parent or children, no recorded task)",
            file=sys.stderr,
        )
        return 0
    print(block)
    return 0


#: One line for why a backlog is still a backlog, keyed by the daemon's own
#: state word (``/queued``'s ``state``, walked in the delivery gate's order —
#: see :func:`daemon.api._session_queued`). The web banner says the same thing
#: in :func:`queuedReason`; this is that sentence for a terminal.
_QUEUE_HOLD_REASON = {
    "exited": "the session has exited — its backlog is delivered if it is respawned",
    "hold": "delivery is pinned shut here — release it with 'claunch delivery-hold --off'",
    "busy": "the agent is mid-turn",
    "keyboard": "a keyboard is active on this session",
    "paced": "the mesh just typed a block in here — it is spacing the next one",
    "settling": "nothing is holding it — the next delivery tick types it in",
}


def _resolve_session(args: argparse.Namespace) -> Optional[str]:
    """The session a delivery command is about: the argument, or the one we
    are running inside. Prints its own error, so callers return 2 on None."""
    name = getattr(args, "session", None) or os.environ.get("CLAUNCH_SESSION")
    if not name:
        print(
            "error: no session: pass NAME, or run this inside a managed "
            "session (which sets $CLAUNCH_SESSION)",
            file=sys.stderr,
        )
    return name


def _cmd_retro(args: argparse.Namespace) -> int:
    """Send a session the retrospective prompt pack, or print it.

    The retrospective is an on-demand pack (prompt_packs.ON_DEMAND): never in
    an opening, sent to a session that is already running. Bare, this types
    it into the session's terminal -- the person's door for a session whose
    run did not end normally, so it was never asked by the run's last node.
    ``--print`` writes the same text to stdout instead and touches nothing:
    that is how a run's node has the agent read it in its own turn.

    The pack ends by recording the retrospective on the dashboard's
    Retrospection page (claunch-lmnlv). Sent bare, the daemon heads the block
    with ``auto record=true``: the person who sent it asked for it, so it is
    recorded at once; ``--review`` makes it a wrap-up draft the person
    confirms. ``--print`` (the run's node) names no value: the node gives its
    run input ``retrospection_auto_record``.
    """
    name = _resolve_session(args)
    if not name:
        return 2
    path = f"/api/sessions/{quote(name, safe='')}/retrospective"
    query = {}
    if args.pack:
        query["pack"] = args.pack
    if getattr(args, "review", False) and not args.print:
        query["auto"] = "0"
    if query:
        path += "?" + urlencode(query)
    try:
        client = daemon_client.ensure_running()
        if args.print:
            print(client.get(path).get("block") or "")
            return 0
        doc = client.post(path)
    except daemon_client.DaemonClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if doc.get("delivered"):
        print(f"sent the {doc.get('pack')} pack to {name!r}")
        return 0
    print(f"{name!r} did not take the {doc.get('pack')} pack (session not "
          "running or not reading input)", file=sys.stderr)
    return 1


def _cmd_deliver_now(args: argparse.Namespace) -> int:
    """Type a session's held backlog into it now, because a person said so.

    The terminal's half of the dashboard's "deliver now" button — the same
    endpoint, so the same thing happens. It exists because the button did
    not: :meth:`MeshManager.flush_session` had exactly one caller, the HTTP
    route the web UI posts to, which left every operator who works from a
    shell with no way to overrule a hold at all.

    Every hold a person is in a position to overrule is dropped: the pinned
    hold, the mid-turn idle-gate, and the keyboard holds inside
    :meth:`Session.deliver` (an unsent line in the composer is submitted
    ahead of the delivery rather than refusing it). A session that has exited
    keeps its backlog, and that is reported rather than dressed up — exit 1,
    so a script can tell "I delivered it" from "I asked".
    """
    name = _resolve_session(args)
    if not name:
        return 2
    client = daemon_client.ensure_running()
    info = client.post(f"/api/sessions/{name}/queued/flush")
    flushed = int(info.get("flushed") or 0)
    handles = info.get("handles") or []
    queued = info.get("queued") or {}
    left = len(queued.get("messages") or [])
    if flushed:
        where = f" ({', '.join(handles)})" if handles else ""
        print(f"delivered {flushed} message(s) into {name!r}{where}")
    elif not left:
        print(f"nothing was queued for {name!r} — nothing to deliver")
        return 0
    else:
        print(f"nothing was delivered into {name!r}")
    if left:
        reason = _QUEUE_HOLD_REASON.get(
            str(queued.get("state") or ""), "still held"
        )
        print(f"  {left} message(s) still queued — {reason}")
    return 0 if flushed else 1


def _cmd_delivery_hold(args: argparse.Namespace) -> int:
    """Pin a session shut, or let it go again — the opposite of
    :func:`_cmd_deliver_now` and the other half of the same pair.

    With neither flag it toggles, which is what the header chip's click does;
    the flags are for a script that must not depend on what the state was.
    Nothing is dropped either way: messages accepted while held stay in their
    mesh log and go in when it is released, or when somebody says 'deliver
    now' — a hold with no way past it would be a trap rather than a setting.
    """
    name = _resolve_session(args)
    if not name:
        return 2
    want = True if args.on else (False if args.off else None)
    client = daemon_client.ensure_running()
    info = client.post(
        f"/api/sessions/{name}/queued/hold",
        {} if want is None else {"hold": want},
    )
    held = bool(info.get("hold"))
    waiting = len((info.get("queued") or {}).get("messages") or [])
    if held:
        print(
            f"session {name!r} delivery held — nothing is typed in here "
            f"until it is released ('claunch delivery-hold {name} --off') "
            f"or somebody says 'claunch deliver-now {name}'"
        )
    else:
        print(
            f"session {name!r} delivery released — the ordinary gate is "
            "back, so a message still waits out a running turn"
        )
    if waiting:
        print(f"  {waiting} message(s) waiting")
    return 0


def _by_lineage(sessions):
    """Order sessions parent-before-child, yielding ``(session, depth)``.

    Spawned sessions are indented under the one that created them, so a fleet
    reads as the tree it is. A session whose parent is not in the list (an
    exited record cleared away, a hand-edited definition) is shown as a root
    rather than dropped — the listing's job is to account for every session,
    and a cycle or a dangling name must not make one invisible.
    """
    by_name = {s["name"]: s for s in sessions}
    children = {}
    roots = []
    for s in sessions:
        parent = s.get("parent")
        if parent and parent in by_name and parent != s["name"]:
            children.setdefault(parent, []).append(s)
        else:
            roots.append(s)
    out = []
    seen = set()

    def walk(node, depth):
        if node["name"] in seen:
            return
        seen.add(node["name"])
        out.append((node, depth))
        for child in children.get(node["name"], []):
            walk(child, depth + 1)

    for root in roots:
        walk(root, 0)
    for s in sessions:  # anything a cycle kept out of the walk
        if s["name"] not in seen:
            out.append((s, 0))
    return out


#: Rows ``claunch sessions`` asks for when ``--limit`` is not given
#: (claunch-pxir7.2). The daemon's own default is every row; the bound is the
#: CLI's, so the clients that read the whole list keep reading it. The value in
#: force is the daemon setting ``sessions_default_limit`` (claunch-2ybw3.16,
#: read on every call by :func:`sessions_default_limit`); this is its default.
SESSIONS_DEFAULT_LIMIT = 50
#: The range the API accepts for ``sessions_default_limit`` (0 = no limit).
SESSIONS_LIMIT_MAX = 10000


def sessions_default_limit(cfg: Optional[dict] = None) -> Optional[int]:
    """Rows a ``claunch sessions`` with no ``--limit`` asks for, ``None`` for
    every row (the setting's 0). An unreadable or unusable value keeps
    :data:`SESSIONS_DEFAULT_LIMIT`."""
    if cfg is None:
        try:
            cfg = store.daemon_config()
        except Exception:  # noqa: BLE001 - an unreadable config keeps the default
            cfg = {}
    value = cfg.get("sessions_default_limit", SESSIONS_DEFAULT_LIMIT)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        value = SESSIONS_DEFAULT_LIMIT
    value = min(SESSIONS_LIMIT_MAX, max(0, int(value)))
    return value or None

#: The partitions (session.session_category) each ``--state`` keeps, for the
#: footer lines that count held and exited rows off the daemon's ``counts``.
_STATE_CATEGORIES = {
    "all": ("running", "hold", "delayed", "killed", "paused", "failed", "archived"),
    "current": ("running", "hold", "delayed", "killed", "paused", "failed"),
    "active": ("running",),
}


def _sessions_query(params: dict) -> str:
    pairs = [f"{k}={quote(str(v), safe='')}" for k, v in params.items()
             if v not in (None, "")]
    return ("?" + "&".join(pairs)) if pairs else ""


def _session_row_state(s: dict) -> str:
    """The partition a row of an older daemon (no ``counts``) belongs to."""
    if s.get("archived_at"):
        return "archived"
    if s.get("status") != "exited":
        return "running"
    if s.get("held_at"):
        return "delayed" if s.get("delayed_at") else "hold"
    if s.get("failed_at"):
        return "failed"
    return "paused" if s.get("paused_at") else "killed"


def _parent_mark(s: dict) -> str:
    """The note a top-level row carries about its parent, from the daemon's
    marks (daemon/session_listing.py): gone or outside the read's scope, or
    in scope but on another page or under another directory."""
    if s.get("orphan_of"):
        return f"(orphan of {s['orphan_of']})"
    lost, why = s.get("parent_not_listed"), s.get("parent_state")
    if lost and why == "filtered":
        return f"(parent {lost} filtered out)"
    if lost and why == "removed":
        return f"(orphan of {lost})"
    if lost:
        return f"(orphan of {lost}: {why})"
    if s.get("parent_off_page") and s.get("parent"):
        return f"(parent {s['parent']} not in this listing)"
    return ""


def _cmd_sessions(_args: argparse.Namespace) -> int:
    project_filter = getattr(_args, "project", None) or ""
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        if not daemon_client.is_absent(why):
            # Not "no sessions": we did not get to look. Said on stderr and
            # with a non-zero status because the two failures have to be
            # distinguishable to something that only counts lines -- a caller
            # piping this into `grep -c` reads an unconfirmed look as an empty
            # roster, which is how a live session once got reported as retired.
            print(
                f"{daemon_client.unreachable_reason(why)}; the session list "
                f"was not read",
                file=sys.stderr,
            )
            return 1
        print(f"{daemon_client.unreachable_reason(why)}; no sessions")
        return 0
    # Inside a managed session the list narrows to that session's project
    # unless --project says otherwise (see projects.listing_scope).
    scope = projects.listing_scope(
        project_filter,
        environ=os.environ,
        fetch_own=lambda name: client.get(f"/api/sessions/{name}").get("project"),
    )
    project_filter = scope.project
    show_all = bool(getattr(_args, "all", False))
    if show_all:
        state = "all"
    elif getattr(_args, "archived", False):
        state = "archived"
    else:
        state = getattr(_args, "state", None) or "current"
    limit = getattr(_args, "limit", None)
    default_limit = sessions_default_limit()
    if limit is None:
        limit = None if show_all else default_limit
    elif limit == 0:
        limit = None
    # The name may come as ``--search TEXT`` or as a bare positional
    # (``claunch sessions s7458-l``). The flag wins when both are given: it is
    # the one the caller spelled out. Agents asked for one session by name and,
    # finding no positional, piped the whole roster through grep -- 7.7 s and
    # 45 MB of output for ten rows (measured 2026-11-30).
    search = str(
        getattr(_args, "search", None) or getattr(_args, "name", None) or ""
    ).strip() or None
    filters = {
        "state": state,
        "mesh": getattr(_args, "mesh", None),
        "q": search,
        "parent": getattr(_args, "parent", None),
    }
    params = dict(filters, project=project_filter or None, limit=limit,
                  cursor=getattr(_args, "cursor", None) if limit else None)
    doc = client.get(f"/api/sessions{_sessions_query(params)}")
    # An older daemon ignores ``project`` only if it predates it; narrowing
    # again here is free and keeps the one-project view honest.
    sessions = [s for s in doc.get("sessions", [])
                if projects.matches(s.get("project"), project_filter)]
    total = doc.get("total", len(sessions))
    counts = doc.get("counts")
    if not isinstance(counts, dict):
        counts = {}
        for s in sessions:
            counts[_session_row_state(s)] = counts.get(_session_row_state(s), 0) + 1
    hidden = 0
    if scope.own:
        # How many rows the session's own project left out: one count-only
        # read (``limit=0`` answers totals, no rows) instead of the whole
        # roster (claunch-pxir7.2).
        everywhere = client.get(f"/api/sessions{_sessions_query(dict(filters, limit=0))}")
        if "total" in everywhere:
            hidden = max(0, int(everywhere.get("total") or 0) - int(total or 0))
        else:  # an older daemon answered rows, not a count
            hidden = len([s for s in everywhere.get("sessions", [])
                          if not projects.matches(s.get("project"), project_filter)])
    # The widening command carries the name search: with a search in force the
    # hidden rows are the name's matches elsewhere, and "claunch sessions
    # --project all" would make the caller filter again.
    footer = projects.scope_footer(
        scope, hidden=hidden, noun="session",
        command=f"claunch sessions {search}" if search else "claunch sessions",
    )
    archived_hidden = 0 if state in ("all", "archived") else int(counts.get("archived") or 0)
    if not sessions:
        if search:
            # Not "no sessions": a name was asked for, and saying nothing
            # matched is the answer. The project is named when one narrowed
            # the read, because that is the usual reason a name that exists
            # elsewhere found nothing.
            print(
                f"no session name contains {search!r}"
                + (f" in project {project_filter!r}" if project_filter else "")
            )
            # The scope footer below already says whether the same name was
            # found in other projects, and it carries the widening command.
        elif project_filter:
            print(f"no sessions in project {project_filter!r}")
        else:
            print("no sessions; create one with 'claunch new-session --profile <name>'")
        if archived_hidden:
            print(f"{archived_hidden} archived session(s) not shown: "
                  f"'claunch sessions --archived' lists them")
        if footer:
            print(footer)
        return 0
    for s, depth in _by_lineage(sessions):
        state_label = s["status"]
        if state_label == "exited":
            code = s.get("exit_code")
            if s.get("delayed_at"):
                # Waiting in the boot's restore queue (claunch-0j6gb.2).
                state_label = "delayed"
            elif s.get("held_at"):
                # Asleep, not ended: a message wakes it (claunch-5l35i). Read
                # as "exited", an agent took a held peer for gone and stopped
                # writing to it (claunch-1vqm4).
                state_label = "held"
            elif s.get("failed_at"):
                # Ended on its own, nobody asked (claunch-0j6gb.1).
                state_label = f"failed({code})" if code is not None else "failed"
            else:
                state_label = f"exited({code})" if code is not None else "exited"
        prof = s.get("profile") or "-"
        # ASCII only: this prints to a Windows console as often as not, and
        # the box-drawing characters arrive there as mojibake.
        label = ("  " * (depth - 1) + "`- " + s["name"] if depth else s["name"])[:16]
        # The project column is only drawn when the list is not already
        # narrowed to one, so the one-project view reads as it always did.
        proj = "" if project_filter else f"{projects.normalize(s.get('project')):<10} "
        # A declared kind rides the harness column (``pi/pi-durable``): the
        # same CLI, run for a different purpose.
        harness = s["harness"] + (f"/{s['kind']}" if s.get("kind") else "")
        brief = progress_brief(s.get("progress"))
        # A top-level row whose parent is gone is an orphan, not a root a
        # human started (claunch-ikiys) -- the daemon marks it against the
        # read's whole scope, not this page (claunch-pxir7.2).
        mark = "" if depth else _parent_mark(s)
        print(
            f"{label:<16} [{state_label:<10}] {harness:<8} {prof:<12} {proj}"
            f"{s['cols']}x{s['rows']}  {s.get('cwd', '')}"
            + (f"  | {brief}" if brief else "")
            + (f"  {mark}" if mark else "")
        )
    # The footer counts the read's whole scope, not this page (AMEND 7).
    kept = _STATE_CATEGORIES.get(state, (state,))
    asleep = sum(int(counts.get(c) or 0) for c in ("hold", "delayed") if c in kept)
    dead = sum(int(counts.get(c) or 0) for c in ("killed", "paused", "failed") if c in kept)
    if asleep:
        print(
            f"\n{asleep} held/delayed session(s) are asleep, not ended: "
            f"a mesh message to one wakes it and is delivered once it is up"
        )
    if dead:
        example = next((s["name"] for s in sessions
                        if s.get("status") == "exited" and not s.get("held_at")), "<session>")
        print(
            ("" if asleep else "\n")
            + f"{dead} exited session(s) kept for respawn: "
            f"'claunch respawn {example}' revives one, "
            f"'claunch clear-sessions' drops them all"
            + (" (and the held ones)" if asleep else "")
        )
    if archived_hidden:
        print(f"{archived_hidden} archived session(s) not shown: "
              f"'claunch sessions --archived' lists them")
    next_cursor = doc.get("next_cursor")
    if next_cursor:
        again = ["claunch sessions"]
        for flag, value in (("--state", None if state == "current" else state),
                            ("--project", getattr(_args, "project", None)),
                            ("--mesh", filters["mesh"]), ("--parent", filters["parent"]),
                            ("--search", filters["q"]),
                            ("--limit", None if limit == default_limit else limit)):
            if value:
                again.append(f"{flag} {value}")
        again.append(f"--cursor {next_cursor}")
        print(f"showing {len(sessions)} of {total} (most recently active first); "
              f"next page: {' '.join(again)}")
    if footer:
        print(footer)
    _print_relay_status(client)
    return 0


def _cmd_attach(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    name = args.session
    if not name:
        # ``state=active`` is exactly what this reads -- the running sessions
        # -- and naming it keeps the read off the archived records the list
        # no longer sends by default (claunch-0ephi.9).
        sessions = client.get("/api/sessions?state=active").get("sessions", [])
        live = [s["name"] for s in sessions if s["status"] != "exited"]
        if not live:
            print("error: no running sessions to attach to", file=sys.stderr)
            return 1
        if len(live) > 1:
            print(
                "error: several sessions are running — pick one: " + ", ".join(live),
                file=sys.stderr,
            )
            return 1
        name = live[0]
    from . import attach as attach_mod

    return attach_mod.attach(client, name)


def _cmd_respawn(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    info = client.post(f"/api/sessions/{args.session}/respawn")
    print(
        f"session {info['name']!r} respawned (pid {info.get('pid')})"
        + (" — resuming its conversation" if info.get("harness") == "claude" else "")
    )
    if args.attach:
        from . import attach as attach_mod

        return attach_mod.attach(client, info["name"])
    return 0


def _cmd_hold(args: argparse.Namespace) -> int:
    """End a running session's program now and file it as held
    (claunch-5l35i); attaching to it, a mesh message or a cflow notice wakes
    it, and ``claunch respawn`` is the manual way back."""
    client = daemon_client.ensure_running()
    pin = bool(getattr(args, "pin", False))
    path = f"/api/sessions/{args.session}/hold"
    query = [q for q, on in (("force=1", args.force), ("pin=1", pin)) if on]
    info = client.post(path + ("?" + "&".join(query) if query else ""))
    if info.get("already_exited"):
        if pin and info.get("pinned"):
            print(f"session {info['name']!r} is held and now pinned — no automatic "
                  f"wake ends it; 'claunch hold --wake {info['name']}' or "
                  f"'claunch respawn {info['name']}' brings it back")
        else:
            print(f"session {info['name']!r} has already exited — nothing to hold")
        return 0
    if pin:
        print(
            f"session {info['name']!r} is on a pinned hold — messages, notices "
            f"and attaches do not wake it; 'claunch hold --wake {info['name']}' "
            f"or 'claunch respawn {info['name']}' brings it back"
        )
        return 0
    print(
        f"session {info['name']!r} is on hold — it wakes on attach or a "
        f"message; 'claunch respawn {info['name']}' brings it back by hand"
    )
    return 0


def _cmd_hold_many(args: argparse.Namespace) -> int:
    """``claunch hold --pin --names-file FILE``: one bulk request."""
    text = (sys.stdin.read() if args.names_file == "-"
            else open(args.names_file, encoding="utf-8").read())
    names = [line.strip() for line in text.splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if args.session:
        names.insert(0, args.session)
    client = daemon_client.ensure_running()
    out = client.post("/api/sessions/hold-pinned",
                      {"names": names, "force": bool(args.force)}, timeout=300.0)
    for key in ("held", "pinned", "skipped", "missing"):
        rows = out.get(key) or []
        print(f"{key}: {len(rows)}" + (f" ({', '.join(rows)})"
                                       if rows and key != "held" and key != "pinned" else ""))
    for row in out.get("errors") or []:
        print(f"error: {row.get('name')}: {row.get('error')}", file=sys.stderr)
    return 1 if out.get("errors") else 0


def _cmd_hold_wake(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    info = client.post(f"/api/sessions/{args.session}/wake", timeout=120.0)
    if info.get("woken"):
        print(f"session {info['name']!r} woken (pid {info.get('pid')})")
    else:
        print(f"session {info['name']!r} was not held — nothing to wake")
    return 0


def _cmd_hold_dispatch(args: argparse.Namespace) -> int:
    if getattr(args, "names_file", None):
        if not args.pin:
            print("error: --names-file needs --pin", file=sys.stderr)
            return 2
        return _cmd_hold_many(args)
    if not _resolve_target(args):
        return 1
    if getattr(args, "wake", False):
        return _cmd_hold_wake(args)
    return _cmd_hold(args)


def _cmd_migrate_session(args: argparse.Namespace) -> int:
    """Move a session (kill, carry its conversation, relaunch) elsewhere."""
    body: dict = {"children": bool(args.children)}
    if args.project:
        body["project"] = args.project
    if args.to:
        # Resolved against *this* shell before it travels: the daemon would
        # resolve a relative path against its own cwd, which is nowhere the
        # person typing stands.
        body["cwd"] = os.path.abspath(args.to)
    else:
        body["worktree"] = args.worktree_name or ""
    client = daemon_client.ensure_running()
    # Roomy on purpose: a migrate is a graceful shutdown (up to ~5s), a git
    # worktree add, and a relaunch — per session, children included.
    info = client.post(
        f"/api/sessions/{args.session}/migrate", body, timeout=120.0
    )
    wt = info.get("worktree")
    where = (
        f"worktree {wt['name']!r} (branch {wt['branch']!r}, "
        f"{'created' if wt['created'] else 'reused'}): {wt['path']}"
        if wt
        else info.get("cwd", "")
    )
    carried = (
        " — conversation carried" if info.get("transcript_moved")
        else ""
    )
    project = f" — project {info['project']!r}" if info.get("project") else ""
    slots = info.get("slots_moved") or []
    moved_slots = (
        f" — {len(slots)} cflow run slot(s) moved: {', '.join(slots)}"
        if slots
        else ""
    )
    print(f"session {info['name']!r} migrated to {where}{carried}{project}{moved_slots}")
    refiled = info.get("mirrors_refiled") or []
    for row in refiled:
        print(
            f"  mesh {row['mesh']!r} re-filed with it: "
            f"{row['was']} -> {row['now']}"
        )
    failed = False
    for child in info.get("children") or []:
        if child.get("ok"):
            print(f"  child {child['name']!r} migrated too")
        else:
            failed = True
            print(
                f"  child {child['name']!r} NOT migrated: {child.get('error')}",
                file=sys.stderr,
            )
    if args.attach:
        from . import attach as attach_mod

        return attach_mod.attach(client, info["name"])
    return 1 if failed else 0


def _cmd_reborrow(args: argparse.Namespace) -> int:
    """Restart a session on another answer to "whose token"."""
    client = daemon_client.ensure_running()
    body = {"borrow": args.borrow}  # None for --none and --null alike
    if args.null_token:
        body["null_token"] = True
    # Roomy like a migrate: a graceful shutdown plus a relaunch.
    info = client.post(
        f"/api/sessions/{args.session}/reborrow", body, timeout=120.0
    )
    if info.get("borrow"):
        what = f"now borrowing {info['borrow']!r}'s token"
    elif info.get("null_token"):
        what = "now running with no token (--null)"
    else:
        what = f"back on profile {info.get('profile')!r}'s own token"
    print(f"session {info['name']!r} restarted, {what} (pid {info.get('pid')})")
    if args.attach:
        from . import attach as attach_mod

        return attach_mod.attach(client, info["name"])
    return 0


def _cmd_skip_permissions(args: argparse.Namespace) -> int:
    """Restart a session with permission prompts off (or back on)."""
    client = daemon_client.ensure_running()
    # Roomy like a migrate: a graceful shutdown plus a relaunch.
    info = client.post(
        f"/api/sessions/{args.session}/skip-permissions",
        {"skip": args.mode == "on"},
        timeout=120.0,
    )
    skipping = "--dangerously-skip-permissions" in (info.get("args") or [])
    print(
        f"session {info['name']!r} restarted, "
        + (
            "now skipping permission prompts — claude acts without asking "
            "(pid {})".format(info.get("pid"))
            if skipping
            else "asking before it acts again (pid {})".format(info.get("pid"))
        )
    )
    if args.attach:
        from . import attach as attach_mod

        return attach_mod.attach(client, info["name"])
    return 0


def _cmd_clear_sessions(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    doc = client.delete("/api/sessions" + ("?logs=1" if args.logs else ""))
    removed = doc.get("removed") or []
    # Kept, not failed: a record a mesh row still names stays, because the row
    # and the record are one fact and half of it left behind is a member
    # nobody can respawn or reach. Printed either way — an omission this
    # command does not mention reads as the clear not having taken.
    kept = doc.get("kept") or []
    if not removed:
        print("no exited sessions to clear" if not kept else "nothing cleared")
    else:
        print(
            f"cleared {len(removed)} exited session record(s): {', '.join(removed)}"
            + (" (output logs deleted too)" if args.logs else "")
        )
    for k in kept:
        meshes = ", ".join(m["mesh"] for m in k.get("meshes") or [])
        print(
            f"kept {k['name']!r} — still a member of {meshes}. "
            f"'claunch mesh leave' it first, then clear again."
        )
    return 0


def _keys_timeout() -> float:
    """How long ``send-keys`` waits on the daemon. Text (and a paste) may be
    held while a human types at that terminal — up to the daemon's
    ``CLAUNCH_TYPING_HOLD_TIMEOUT`` (see ``Session.send_keys``) — and the
    request must outlive that hold, or the CLI reports a failure for keys
    the daemon then goes on to type."""
    hold = float(os.environ.get("CLAUNCH_TYPING_HOLD_TIMEOUT") or 30.0)
    return hold + 15.0


def _cmd_send_keys(args: argparse.Namespace) -> int:
    keys: List[str] = list(args.keys)
    if keys and keys[0] == "--":
        keys = keys[1:]
    if args.paste:
        # One paste, not per-argument keys: '-' reads stdin (the natural way
        # to hand over genuinely multiline text), else args joined by spaces.
        text = stdio.read_stdin() if keys == ["-"] else " ".join(keys)
        if not text:
            print("error: no text to paste", file=sys.stderr)
            return 1
        client = daemon_client.ensure_running()
        client.post(
            f"/api/sessions/{args.session}/keys",
            {"paste": text, "enter": bool(args.enter)},
            timeout=_keys_timeout(),
        )
        return 0
    if not keys:
        print("error: no keys given", file=sys.stderr)
        return 1
    client = daemon_client.ensure_running()
    client.post(
        f"/api/sessions/{args.session}/keys",
        {"keys": keys, "literal": bool(args.literal)},
        timeout=_keys_timeout(),
    )
    return 0


def progress_brief(prog) -> str:
    """One line for a session's published progress (daemon/progress.py).

    ``stage 3/10 (2 active) text``, each part only when published; ``""``
    when there is nothing to show.
    """
    if not isinstance(prog, dict):
        return ""
    parts = []
    if prog.get("stage"):
        parts.append(str(prog["stage"]))
    done, total = prog.get("done"), prog.get("total")
    if total is not None:
        parts.append(f"{done if done is not None else 0}/{total}")
    elif done is not None:
        parts.append(str(done))
    if prog.get("active") is not None:
        parts.append(f"({prog['active']} active)")
    if prog.get("text"):
        parts.append(str(prog["text"]))
    return " ".join(parts)


def _cmd_progress(args: argparse.Namespace) -> int:
    """Publish, clear or show a session's progress (daemon/progress.py)."""
    name = args.target or os.environ.get("CLAUNCH_SESSION") or ""
    if not name:
        print(
            "error: no session -- pass -t SESSION, or run inside a managed "
            "session (CLAUNCH_SESSION)",
            file=sys.stderr,
        )
        return 1
    client = daemon_client.ensure_running()
    path = f"/api/sessions/{name}/progress"
    fields = {
        key: getattr(args, key)
        for key in ("stage", "done", "total", "active", "text", "file", "url")
        if getattr(args, key) is not None
    }
    if args.clear and fields:
        print("error: --clear takes no other field", file=sys.stderr)
        return 1
    if args.clear:
        out = client.delete(path)
    elif fields:
        out = client.post(path, fields)
    else:
        out = client.get(path)
    prog = out.get("progress")
    if args.json:
        print(json.dumps(prog, ensure_ascii=False))
    elif prog:
        print(progress_brief(prog) or "(no summary fields)")
        for key in ("file", "url"):
            if prog.get(key):
                print(f"{key}: {prog[key]}")
        if prog.get("at"):
            print(f"at: {prog['at']}")
    else:
        print(f"no progress published for {name!r}")
    return 0


def _cmd_notice(args: argparse.Namespace) -> int:
    text = " ".join(args.text).strip()
    if not text:
        print("error: no text given", file=sys.stderr)
        return 1
    client = daemon_client.ensure_running()
    body = {"text": text, "level": args.level}
    if args.ttl is not None:
        body["ttl"] = args.ttl
    out = client.post(f"/api/sessions/{args.session}/notice", body)
    viewers = out.get("viewers", 0)
    if not viewers:
        print(
            f"[claunch] nobody is looking at {args.session!r} -- the notice was "
            "shown to no one (use send-keys/deliver for the agent itself)",
            file=sys.stderr,
        )
    return 0


def _cmd_capture_pane(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    query = []
    if args.history:
        query.append("history=1")
    if args.json:
        query.append("format=json")
    if args.no_trim:
        query.append("trim=0")
    suffix = ("?" + "&".join(query)) if query else ""
    payload = client.get(f"/api/sessions/{args.session}/capture{suffix}", raw=True)
    out = payload.decode("utf-8", errors="replace")
    sys.stdout.write(out)
    if out and not out.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def _cmd_wait_for(args: argparse.Namespace) -> int:
    state = "exited" if args.exited else "idle"
    client = daemon_client.ensure_running()
    query = f"?state={state}&timeout={args.timeout}"
    if args.idle_threshold is not None:
        query += f"&threshold={args.idle_threshold}"
    try:
        info = client.get(
            f"/api/sessions/{args.session}/wait{query}",
            timeout=float(args.timeout) + 15.0,
        )
    except DaemonClientError as exc:
        if "timed out" in str(exc):
            print(f"timeout: session {args.session!r} did not become {state}", file=sys.stderr)
            return 1
        raise
    print(f"session {args.session!r} is {info.get('status')}")
    return 0


def _cmd_archive_session(args: argparse.Namespace) -> int:
    """Re-file an already archived session: archive's clean of its directory
    runs again under the current deletion rules (claunch-ef0q8). Only an
    archived record is accepted -- filing a live or merely exited session is
    the web UI's verb, not this one."""
    client = daemon_client.ensure_running()
    name = args.session
    info = client.get(f"/api/sessions/{name}")
    if not info.get("archived_at"):
        print(
            f"session {name!r} is not archived — archive-session only re-judges "
            "the directory an archived session left behind; archive it in the "
            "web UI first",
            file=sys.stderr,
        )
        return 1
    client.post(f"/api/sessions/{name}/archive")
    print(
        f"session {name!r} archived again — its directory is cleaned in the "
        "background if the current rules let it go"
    )
    return 0


def _cmd_kill_session(args: argparse.Namespace) -> int:
    """End a running session. On one that has already exited this does
    nothing and says so — the record stays, and stays respawnable, because
    dropping it is a different verb ('clear-sessions', or the web UI's
    remove button), never this one."""
    client = daemon_client.ensure_running()
    suffix = "?force=1" if args.force else ""
    body = {"reason": getattr(args, "reason", "") or ""}
    if getattr(args, "skip_end_decision", False):
        body["skip_end_decision"] = True
    info = client.post(f"/api/sessions/{args.session}/kill{suffix}", body)
    if info.get("end_requested"):
        # The target's run stands on its end decision: the person is asked to
        # answer 'end' there instead of a kill request (claunch-g08xz.1).
        print(
            f"session {args.session!r} was not killed: its run stands on its "
            f"end decision ({info.get('decision')}), so the user is asked on the "
            f"web UI (nudge {info.get('nudge')}) to answer 'end' there, which "
            "ends it through its workflow. Its exit is the answer; do not run "
            "this again. --skip-end-decision files a plain kill request instead."
        )
        return 0
    if info.get("pending"):
        # Run from a managed session's shell: an agent's kill of another
        # session waits for a person (claunch-5aysr).
        print(
            f"session {args.session!r} was not killed: kill request "
            f"{info.get('kill_request')} waits for the user's approval on the "
            "web UI's notification card. The answer is typed into this "
            "session's terminal; do not run this again."
        )
        return 0
    if info.get("unpaused"):
        print(
            f"session {args.session!r} was paused — it is now filed as "
            "killed, so resuming the paused sessions no longer brings it "
            f"back. It is still respawnable ('claunch respawn {args.session}')."
        )
    elif info.get("unheld"):
        print(
            f"session {args.session!r} was on hold — it is now filed as "
            "killed and no longer wakes on attach or a message. It is still "
            f"respawnable ('claunch respawn {args.session}')."
        )
    elif info.get("already_exited"):
        code = info.get("exit_code")
        print(
            f"session {args.session!r} had already exited"
            + (f" (exit code {code})" if code is not None else "")
            + " — nothing to kill. It is still respawnable "
            f"('claunch respawn {args.session}'); "
            "'claunch clear-sessions' drops the record."
        )
    elif info.get("winding_down"):
        print(
            f"session {args.session!r} is winding down — it was asked to "
            "settle its board issues first, then it will be terminated. "
            "Run this again to stop it now."
        )
    else:
        print(f"session {args.session!r} killed")
    return 0


def _read_text_arg(args: argparse.Namespace) -> str:
    """The wrap-up/handoff text: positional, or ``-f FILE`` (``-`` = stdin).
    A long report is written to a file first — a shell argument is the
    wrong place for four paragraphs — so the file spelling is the usual one."""
    path = getattr(args, "file", None)
    if path:
        if path == "-":
            return stdio.read_stdin()
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return str(getattr(args, "text", None) or "")


def _cmd_quick_fork(args: argparse.Namespace) -> int:
    """``claunch quick-fork [SESSION]`` copies a session's conversation into a
    child with a marker on top; ``claunch quick-fork merge [TEXT|-f FILE]``
    is the way back, run from inside the copy (or ``-t COPY`` from outside):
    with text it hands the wrap-up in and the copy ends, without text it
    asks the copy to write one (the operator's press)."""
    client = daemon_client.ensure_running()
    if args.session == "merge":
        target = getattr(args, "session_t", None) or os.environ.get("CLAUNCH_SESSION")
        if not target:
            print(
                "error: which quick-fork? run this inside it, or name it: "
                "claunch quick-fork merge -t <copy> [-f FILE]",
                file=sys.stderr,
            )
            return 1
        text = _read_text_arg(args)
        body = {"kind": "merge"}
        if text.strip():
            body["text"] = text
        elif os.environ.get("CLAUNCH_SESSION"):
            # A request filed from inside a session: the daemon refuses it
            # for a quick-fork that may not merge on its own -- that request
            # is the operator's press.
            body["actor"] = os.environ["CLAUNCH_SESSION"]
        info = client.post(f"/api/sessions/{target}/handoff", body)
        if info.get("undelivered"):
            # No live session above the copy: nothing was typed anywhere and
            # the copy was kept. The daemon's note says where the text went.
            print(f"not merged: {info.get('note') or 'no live session to merge into'}")
            return 1
        if info.get("completed"):
            print(
                f"merged: the wrap-up was typed into {info['target']!r}"
                + (f" (origin {info['origin']!r} has ended — delegated to the "
                   "nearest live session above it)" if info.get("delegated") else "")
                + (f"; session {target!r} ended" if info.get("ended") else
                   f"; session {target!r} could NOT be ended — kill it yourself")
            )
        else:
            print(
                f"merge requested: session {target!r} was asked to write its "
                f"wrap-up and hand it in; it goes to {info['target']!r} and the "
                "session ends then. 'claunch kill-session' stops it without one."
            )
        return 0
    origin = getattr(args, "session_t", None) or args.session or os.environ.get("CLAUNCH_SESSION")
    if not origin:
        print("error: no session given (claunch quick-fork <session>)", file=sys.stderr)
        return 1
    body: dict = {}
    if getattr(args, "as_name", None):
        body["name"] = args.as_name
    if getattr(args, "task", None):
        body["task"] = args.task
    # The copy joins nothing by default. These two are how you say otherwise.
    # A bare `.` is passed straight through: the route reads it as "the
    # origin's", which it answers by letting the spawn path's own
    # inheritance run — so the name is never resolved twice, and never here
    # from a session list that may have moved on.
    if getattr(args, "mesh", None):
        body["mesh"] = str(args.mesh).strip()
    if getattr(args, "workflow", None):
        body["workflow"] = str(args.workflow).strip()
    # The copy's v2 start inputs, the same flags and the same check as a
    # spawn's (claunch-fqkqt.1): the daemon refuses them for no workflow.
    inputs, bad = _cflow_inputs(args)
    if bad:
        print(f"error: {bad}", file=sys.stderr)
        return 1
    if inputs is not None:
        body["cflow_inputs"] = inputs
    if getattr(args, "role", None):
        # The daemon refuses an exclusive role (leader) a live member holds,
        # and a role with no mesh to hold it in.
        body["role"] = str(args.role).strip()
    if getattr(args, "sibling", False):
        body["sibling"] = True
    if getattr(args, "allow_self_merge", False):
        body["self_merge_allowed"] = True
    info = client.post(f"/api/sessions/{origin}/quick-fork", body)
    child = info["session"]
    got = info.get("quick_fork") or {}
    joined = []
    if got.get("mesh"):
        joined.append(f"mesh {got['mesh']}")
    if got.get("role"):
        joined.append(f"role {got['role']}")
    if got.get("workflow"):
        joined.append(f"workflow {got['workflow']}")
    where = got.get("cwd") or "the origin's directory"
    print(
        f"quick-fork {child['name']!r} of {origin!r} started (pid {child.get('pid')}, "
        f"marker {info.get('marker')}) — a copy of its conversation from here"
        + (", in " + " and ".join(joined) if joined else "")
        + (
            (f", as a sibling under {got['parent']!r}" if got.get("parent")
             else ", as a sibling root session")
            if got.get("sibling") else ""
        )
        + "."
    )
    # Said every time, not only when it bites: the copy stands in the
    # origin's checkout because a fork cannot be moved out of one, and the
    # person who just pressed this is the only one who can keep the two
    # sessions off the same files.
    print(
        f"It shares this checkout ({where}) — a fork cannot be given one of "
        "its own, so both sessions edit the same files. Keep them to "
        "different areas."
    )
    if child.get("self_merge_allowed"):
        print(
            "From inside it, when the work is done: "
            "claunch quick-fork merge -f <wrap-up file>"
        )
    else:
        print(
            "It merges only when you ask: press merge in the web UI, or "
            f"claunch quick-fork merge -t {child['name']} from your own shell."
        )
    for w in info.get("warnings") or []:
        print(f"warning: {w}")
    if getattr(args, "attach", False):
        from . import attach as attach_mod

        return attach_mod.attach(client, child["name"])
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    """``claunch handoff --to C [TEXT|-f FILE]`` from inside D (or ``-t D``):
    with text, the handoff is typed into C and D ends; without, D is asked
    to write one. ``--cancel`` withdraws a pending request."""
    client = daemon_client.ensure_running()
    source = getattr(args, "session_t", None) or os.environ.get("CLAUNCH_SESSION")
    if not source:
        print(
            "error: which session hands off? run this inside it, or name it "
            "with -t <session>",
            file=sys.stderr,
        )
        return 1
    if getattr(args, "cancel", False):
        info = client.delete(f"/api/sessions/{source}/handoff")
        print(f"withdrawn: the {info.get('kind')} request on {source!r} (to {info.get('target')!r})")
        return 0
    if not args.to:
        print("error: --to <session> is required", file=sys.stderr)
        return 1
    text = _read_text_arg(args)
    body = {"to": args.to, "kind": "handoff"}
    if text.strip():
        body["text"] = text
    elif os.environ.get("CLAUNCH_SESSION"):
        # Who filed the request: refused for a quick-fork that may not end
        # on its own (see 'quick-fork merge' above).
        body["actor"] = os.environ["CLAUNCH_SESSION"]
    info = client.post(f"/api/sessions/{source}/handoff", body)
    if info.get("completed"):
        print(
            f"handed off: the handoff was typed into {info['target']!r}"
            + (f"; session {source!r} ended" if info.get("ended") else
               f"; session {source!r} could NOT be ended — kill it yourself")
        )
    else:
        print(
            f"handoff requested: session {source!r} was asked to write a handoff "
            f"for {info['target']!r} and hand it in; it ends then. "
            "'claunch handoff --cancel' withdraws, 'claunch kill-session' stops it without one."
        )
    return 0


def _cmd_set_model(args: argparse.Namespace) -> int:
    """Set the model a session's *next* launch starts on.

    The running program keeps the model it started with — a harness picks one
    at startup — so this lands at the next restore or respawn.

    Usually nothing needs this: the daemon watches what each session actually
    answers on and writes that into the saved definition itself, which is what
    keeps a model switched inside the harness from being undone at the next
    daemon restart. Reach for this when that cannot see the answer — a session
    that has not taken a turn yet, a model id the registry does not map (the
    session's detail view names it), or a deliberate "bring it back on
    something else". ``--clear`` puts it back on the harness default.
    """
    client = daemon_client.ensure_running()
    chosen = "" if getattr(args, "clear", False) else str(args.model or "")
    info = client.post(
        f"/api/sessions/{args.session}/model", {"model": chosen}
    )
    saved = info.get("model")
    if saved:
        print(
            f"session {args.session!r} will next start on {saved!r} "
            "— the running program keeps the model it started with"
        )
    else:
        print(
            f"session {args.session!r} model choice cleared "
            "— it will next start on the harness default"
        )
    return 0


def _cmd_set_model_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    if not getattr(args, "clear", False) and not getattr(args, "model", None):
        print("error: give a model, or --clear to drop the choice", file=sys.stderr)
        return 1
    return _cmd_set_model(args)


def _cmd_keep_alive(args: argparse.Namespace) -> int:
    """Set (or clear) a session's keep-alive flag.

    The flag is the user-side half of the daemon's kill-on-end: a finished
    one-shot run's driving session is recorded and ended automatically, and
    this is how a session a user said "don't close me" to survives that —
    the ending record is still written, the termination is skipped. Clear it
    (``off``) when the context is no longer wanted: after that the session
    may be ended like any other."""
    client = daemon_client.ensure_running()
    suffix = "?off=1" if getattr(args, "off", False) else ""
    info = client.post(f"/api/sessions/{args.session}/keep-alive{suffix}")
    flag = bool(info.get("keep_alive"))
    print(
        f"session {args.session!r} keep-alive "
        + ("set" if flag else "cleared")
        + " — a finished run records its ending but "
        + ("leaves this session running" if flag else "terminates this session")
    )
    return 0


def _cmd_resize(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    client.post(
        f"/api/sessions/{args.session}/resize", {"cols": args.cols, "rows": args.rows}
    )
    return 0


# --------------------------------------------------------------------------- #
# daemon commands
# --------------------------------------------------------------------------- #
def _report_compact_problems() -> None:
    """Print every profile whose auto_compact_at exceeds its context_window.

    The daemon starts anyway -- the other profiles are fine -- and refuses to
    create or restore a session on a listed profile with the same message.
    """
    try:
        problems = providers.compact_problems()
    except (providers.ProviderError, store.StoreError) as exc:
        print(f"error: could not check profiles: {exc}", file=sys.stderr)
        return
    for problem in problems.values():
        print(f"error: {problem}", file=sys.stderr)
    if problems:
        print(
            f"error: sessions on {', '.join(sorted(problems))} will be refused "
            "until this is fixed",
            file=sys.stderr,
        )


#: Set on the detached child a CLI tab's restart hands itself to, as a record
#: of what that process is. The decision to hand off is not made from it: the
#: child is already told apart by having the tab marker removed
#: (``_hand_off_restart``), and an inherited copy of this one used to disable
#: the hand-off in the shells that need it (see ``_restart_must_run_detached``
#: and ``session_env.ONE_SHOT_ENV``).
RESTART_DETACHED_ENV = "CLAUNCH_RESTART_DETACHED"

#: Exit status of a restart refused before it stopped anything, because the
#: command as given could not finish here. Distinct from 1 (the command ran
#: and failed) and 2 (the PTY host runs older code).
RESTART_REFUSED = 3


def _detach_supported() -> bool:
    """Whether this platform can start the restart outside the daemon's tree.

    POSIX only. On Windows every session child is put in a job object
    (``pty_backend`` -> ``win_job.ProcessJob.for_pid``) whose limits are
    ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` with no ``BREAKAWAY_OK``, so a
    ``DETACHED_PROCESS`` child stays a job member and dies with the daemon
    exactly as an attached one does. Handing off there would move the
    failure rather than fix it, so the tab keeps the immediate path on
    Windows and the start is still lost there (claunch-k9fpi: unresolved on
    win32).
    """
    return sys.platform != "win32"


def _restart_must_run_detached() -> bool:
    """Whether this restart cannot run in the shell that is asking for it.

    True in the dashboard's CLI tab (``clipty.CLI_TAB_ENV``). Any other shell
    -- an operator's terminal, a session's shell -- keeps the ordinary
    immediate path, and so does every shell on a platform where the hand-off
    cannot leave the daemon's job (see ``_detach_supported``; there the tab
    refuses the restart instead, see ``_restart_refusal``).

    The question is asked of the tab marker alone. ``RESTART_DETACHED_ENV``
    marks the handed-off child, and the child is told apart by not carrying
    the tab marker at all -- it is removed on the way in. Consulting the
    detached marker here as well made an inherited copy switch the hand-off
    off in the shells that need it: the child spawns the successor daemon,
    which passes its environment to every session and tab shell, so the
    second restart in a row ran in a tab that "was" the detached child, died
    with its shell, and left no daemon (claunch-cli-tab-restart-marker-leak-0kz8o).
    """
    return _detach_supported() and bool(os.environ.get(CLI_TAB_ENV))


def _session_refusal(action: str) -> Optional[str]:
    """Why ``daemon start``/``stop`` does not run in a managed session, or None.

    ``stop`` had no check: a session's shell ran it at once, and on
    2026-12-17 a shell command substitution inside a ``claunch spawn --task``
    argument did exactly that and took 37 sessions down (claunch-5hjjt).
    ``start`` is refused with it so that a session never decides when a
    daemon the operator stopped comes back. Like the restart refusal this
    reads ``CLAUNCH_SESSION`` only: the operator's own shell has no such
    variable and keeps the immediate path.
    """
    session = os.environ.get("CLAUNCH_SESSION")
    if not session:
        return None
    done = "started" if action == "start" else "stopped"
    return (f"error: daemon {action} cannot run inside a managed session "
            f"({session}); nothing was {done}. It is the operator's command: "
            f"ask the user to run it from an external terminal.")


def _restart_refusal(args: argparse.Namespace) -> Optional[str]:
    """Why this restart cannot do what it was asked, or None to go ahead.

    Asked before anything is stopped. A restart that stops the daemon and
    cannot start a successor leaves nothing running, so the combinations that
    would end that way are refused up front, with the reason, instead of being
    attempted and lost:

    - the dashboard's CLI tab on a platform without a working hand-off: the
      shutdown ends the shell this command runs in, and the child that would
      outlive it cannot leave the daemon's job (claunch-k9fpi on win32,
      claunch-cli-tab-restart-windows-bheas);
    - ``--all`` with ``--force``: the per-instance loop takes the ordinary
      path for each instance and reads neither the wedged branch nor a force;
      the flag would be dropped without a word;
    - ``--with-pty-host`` with ``--keep-stale-host``: one replaces the PTY
      host and relaunches its sessions, the other keeps a host running older
      code as it is.
    """
    with_host = bool(getattr(args, "with_pty_host", False))
    keep_stale = bool(getattr(args, "keep_stale_host", False))
    clock_request = (os.environ.get(restart_notice.RESTART_CLOCK_ENV) == "1"
                     and not getattr(args, "force", False)
                     and not getattr(args, "all", False))
    if os.environ.get("CLAUNCH_SESSION") and not clock_request:
        return ("error: daemon restart cannot run inside a managed session; "
                "nothing was stopped. Run it from an external terminal.")
    if getattr(args, "all", False) and getattr(args, "force", False):
        return (
            "--all and --force cannot be combined: --all restarts every "
            "instance that answers, one ordinary restart each, while --force "
            "is about the single daemon that does not answer. Nothing was "
            "stopped -- force that instance first, then run --all, or drop "
            "one of the two."
        )
    if with_host and keep_stale:
        return (
            "--with-pty-host and --keep-stale-host contradict each other: "
            "the first ends the PTY host so the new daemon starts one on the "
            "code on disk, the second keeps a host that runs older code. "
            "Nothing was stopped -- pick one."
        )
    if os.environ.get(CLI_TAB_ENV) and not _detach_supported():
        return (
            "refused: this is the dashboard's CLI tab, and the daemon ends "
            "that shell as part of the shutdown this command asks for. On "
            "this platform the restart cannot move itself outside that shell "
            "(a child of the tab stays inside the daemon's job, which does "
            "not allow a breakaway -- claunch-cli-tab-restart-windows-bheas), "
            "so it would stop the daemon and never start the successor. "
            "Nothing was stopped. Run the restart from a terminal that does "
            "not belong to the daemon -- an SSH or desktop shell -- and add "
            "--force there if the daemon has stopped answering."
        )
    return None


def _hand_off_restart(*, force: bool = False, with_pty_host: bool = False,
                      keep_stale: bool = False, all_instances: bool = False,
                      reason: Optional[str] = None) -> int:
    """Continue this restart in a process the daemon's shutdown cannot reach.

    The CLI tab's shell is spawned as a session leader (``pty_backend.
    _UnixPty`` runs ``os.setsid`` + ``TIOCSCTTY``) and the daemon terminates
    it as part of its own shutdown (``api._close_cli_shell``). When a session
    leader dies the kernel sends SIGHUP to its foreground process group --
    which is this very command -- so a restart typed into that tab dies
    between ``stop()`` and the successor spawn and the daemon stays down
    (claunch-k9fpi: shutdown requested 23:11:14, ``_close_cli_shell`` took its
    full 2s grace at 23:11:18, teardown ended 23:11:29, and no
    ``spawn_daemon`` line ever followed).

    So the tab does what a shell cannot: it starts the same command again with
    ``start_new_session``, which leaves the child in a session of its own, out
    of the dying shell's process group. The child runs the ordinary path --
    record the notice, stop, retry the successor spawn -- and this process
    returns immediately, because it is about to be killed and has nothing
    left to report.

    Every flag travels with it, ``--all`` included: that loop restarts each
    instance in turn, and the instance the tab is attached to is one of them,
    so running the loop in the tab would lose the start and every instance
    after it (claunch-k9fpi). The checks that refuse a restart -- the WEDGED
    verdict with its ``--force`` recommendation, the stale-keep refusal --
    have already run in this process and printed to the tab before it gets
    here; the child re-runs them against the state it finds.

    Windows is deliberately not detached here (see ``_detach_supported``).
    """
    argv = ["daemon", "restart"]
    if all_instances:
        argv.append("--all")
    if force:
        argv.append("--force")
    if with_pty_host:
        argv.append("--with-pty-host")
    if keep_stale:
        argv.append("--keep-stale-host")
    if reason:
        argv += ["--reason", reason]
    env = dict(os.environ)
    env.pop(CLI_TAB_ENV, None)     # so the child takes the ordinary path
    env[RESTART_DETACHED_ENV] = "1"
    env["CLAUNCH_RESTART_MODE_CONFIRMED"] = "1"
    # The child outlives the pty, so its stdout/stderr go to the daemon log
    # rather than a terminal that is being torn down with the daemon.
    try:
        sink: object = open(daemon_paths.log_file(), "ab")
    except OSError:
        sink = subprocess.DEVNULL
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=sink, stderr=sink,
                  env=env, close_fds=True, start_new_session=True)
    try:
        subprocess.Popen(
            [sys.executable, "-c",
             "import sys; from claude_launcher.cli import main; sys.exit(main())",
             *argv],
            **kwargs,
        )
    except OSError as exc:
        print(f"could not hand the restart to a detached process: {exc}",
              file=sys.stderr)
        return 1
    finally:
        if sink is not subprocess.DEVNULL:
            try:
                sink.close()      # the child keeps its own copy of the fd
            except OSError:
                pass
    print(
        "restart handed to a detached process: this CLI tab's shell is "
        "killed as part of the daemon's shutdown, so the restart cannot run "
        "in it (claunch-k9fpi). The successor's log goes to "
        f"{daemon_paths.log_file()}; check it with 'claunch daemon status'."
    )
    return 0


def _confirm_restart_mode() -> bool:
    """Confirm a change of interpreter build before stopping a daemon."""
    info = daemon_client.status()
    gil = info.get("gil") if isinstance(info, dict) else None
    current = gil.get("build") if isinstance(gil, dict) else None
    target = "free-threaded" if sysconfig.get_config_var("Py_GIL_DISABLED") else "gil"
    if current not in ("gil", "free-threaded") or current == target:
        return True
    print(f"warning: daemon uses {current}; restart will use {target}.", file=sys.stderr)
    try:
        return input("Proceed with restart? [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, OSError):
        return False


def _confirm_all_restart_modes() -> bool:
    saved = {var: os.environ.get(var) for var in
             (daemon_paths.INSTANCE_ENV, *instance_manifest.ENV_VARS)}
    try:
        for name in daemon_paths.known_instances():
            if name:
                os.environ[daemon_paths.INSTANCE_ENV] = name
            else:
                os.environ.pop(daemon_paths.INSTANCE_ENV, None)
            try:
                instance_manifest.apply()
            except instance_manifest.InstanceManifestError:
                continue
            if not _confirm_restart_mode():
                return False
        return True
    finally:
        for var, value in saved.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value


def _cmd_daemon(args: argparse.Namespace) -> int:
    action = args.action
    if action in ("start", "stop"):
        refusal = _session_refusal(action)
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return RESTART_REFUSED
    if action in ("start", "restart"):
        _report_compact_problems()
    if action == "start":
        if daemon_client.connect() is not None:
            print("daemon is already running")
            return 0
        client = daemon_client.connect_or_start()
        print(f"daemon started at {client.base_url}")
        return 0
    if action == "stop":
        # A stop is recorded for the same reason a restart is, and for only
        # one of the two reasons: nobody is owed a notice (nothing is coming
        # back to send one), but the successor needs the alibi. Without this
        # line an operator's 'daemon stop' followed later by 'daemon start'
        # looks, from inside the new daemon, exactly like a restart nobody
        # asked for -- and it would say so, wrongly, to every session it
        # brought back.
        restart_notice.record_request_from_env(kind=restart_notice.KIND_STOP)
        if daemon_client.stop():
            print("daemon stopped")
        else:
            print("daemon is not running")
        return 0
    if action == "restart":
        # Nothing below is worth doing if the command as given cannot finish:
        # it would stop a daemon that no process left here can start again.
        refusal = _restart_refusal(args)
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return RESTART_REFUSED
        with_host = bool(getattr(args, "with_pty_host", False))
        keep_stale = bool(getattr(args, "keep_stale_host", False))
        clock_request = os.environ.pop(restart_notice.RESTART_CLOCK_ENV, "") == "1"
        confirmed = os.environ.pop("CLAUNCH_RESTART_MODE_CONFIRMED", "") == "1"
        # The gated restart is spawned by the running daemon with its own
        # interpreter, so that path cannot switch interpreter builds.
        if not confirmed and not (clock_request and os.environ.get("CLAUNCH_SESSION")):
            check = _confirm_all_restart_modes if getattr(args, "all", False) else _confirm_restart_mode
            if not check():
                print("restart cancelled; nothing was stopped", file=sys.stderr)
                return RESTART_REFUSED
        # The CLI tab's shell is killed by the shutdown this command asks
        # for, so whatever half runs after the stop has to run somewhere that
        # shutdown cannot reach (claunch-k9fpi). --all takes the whole loop
        # with it: the instance the tab is attached to is in that loop, so a
        # loop left here loses that instance's start and every one after it.
        if getattr(args, "all", False):
            if _restart_must_run_detached():
                return _hand_off_restart(
                    all_instances=True,
                    with_pty_host=with_host,
                    keep_stale=keep_stale,
                )
            return _restart_all_instances(with_pty_host=with_host,
                                          keep_stale=keep_stale)
        # --force stops the daemon directly too, so it is handed off before
        # anything talks to a daemon that this process is about to lose.
        if getattr(args, "force", False):
            if _restart_must_run_detached():
                return _hand_off_restart(
                    force=True,
                    with_pty_host=with_host,
                    keep_stale=keep_stale,
                    reason=getattr(args, "reason", None),
                )
            return _force_replace(getattr(args, "reason", None) or "",
                                  with_pty_host=with_host, keep_stale=keep_stale)
        # The ordinary path talks to the daemon, so it only works while the
        # daemon is listening. A wedged one cannot be asked anything -- say so
        # here rather than leaving the operator with "did not come up in 15s",
        # which reads as a broken install instead of a daemon to replace.
        # One full-budget round of silence buys a second look, not a verdict:
        # the brief -- the only place --force is ever recommended -- prints
        # after two consecutive rounds agree.
        report = daemon_client.diagnose()
        if report["state"] == daemon_client.WEDGED:
            print(
                f"no answer in {report['budget']:.0f}s (pid {report['pid']} "
                f"alive) — looking once more before judging",
                file=sys.stderr,
            )
            confirm = daemon_client.diagnose()
            if confirm["state"] == daemon_client.WEDGED:
                _print_wedged(report, confirm)
                return 1
            report = confirm  # it moved between looks — busy, not wedged
        # A keep restart onto a PTY host whose code changed on disk would
        # leave it running the old code (claunch-xnnct.3): refuse here, with
        # the files and both ways forward, before a gate request is filed.
        if _stale_keep_refused(with_host, keep_stale, report):
            return 2
        if clock_request and os.environ.get("CLAUNCH_SESSION"):
            return _gated_restart(getattr(args, "reason", None) or "",
                                  with_pty_host=with_host, keep_stale=keep_stale)
        # The checks above are the ones whose output the operator has to see,
        # so they ran in the shell the operator is looking at. Everything
        # below this line is a stop followed by a start, and this shell does
        # not survive the stop -- so from the tab, the two are handed to a
        # process in a session of its own (claunch-k9fpi). The child repeats
        # the checks against whatever state it finds, writing to the log.
        if _restart_must_run_detached():
            return _hand_off_restart(
                with_pty_host=with_host,
                keep_stale=keep_stale,
                reason=getattr(args, "reason", None),
            )
        # Written first, and this order is the whole fix. Everything below
        # this line runs in a turn that is about to die: the daemon takes
        # every terminal attached to it down, so the print at the end reaches
        # a stdout nobody will read. Only what is on disk before the stop can
        # be handed back to the asker once a daemon exists again.
        restart_notice.record_request_from_env()
        client = daemon_client.restart(with_pty_host=with_host, keep_stale=keep_stale)
        print(f"daemon restarted at {client.base_url}{_host_suffix(with_host)}")
        return 0
    if action == "status":
        info = daemon_client.status()
        if info is None:
            # "cannot connect" is not the same fact as "not running", and
            # reporting them as one is what makes a wedged daemon look like an
            # absent one -- the operator then starts a replacement that stands
            # down against a lock the absent daemon is still holding.
            # status is a quick command, so it gets a quick budget -- and a
            # quick budget only earns an observation. The WEDGED verdict (and
            # any mention of --force) belongs to the full-budget path in
            # restart, which can afford to out-wait a busy daemon.
            report = daemon_client.diagnose(
                budget=daemon_client.OBSERVATION_BUDGET
            )
            if report["state"] == daemon_client.UNRESPONSIVE:
                _print_unanswered(report)
                return 1
            if report["state"] == daemon_client.STALE_RECORD:
                print(f"daemon is not running ({report['why']})")
                return 1
            print("daemon is not running")
            return 1
        print(f"pid:      {info.get('pid')}")
        if info.get("instance"):
            print(f"instance: {info.get('instance')}")
        print(f"address:  http://{info.get('host')}:{info.get('port')}")
        print(f"version:  {info.get('version')}")
        print(f"started:  {info.get('started_at')}")
        print(f"uptime:   {info.get('uptime')}s")
        running = info.get("running")
        print(
            f"sessions: {info.get('sessions')}"
            + (f" ({running} running, rest exited)" if running is not None else "")
        )
        print(f"log:      {daemon_paths.log_file()}")
        print(cli_mesh.relay_line(info.get("relay")))
        line = _pty_host_line(info.get("pty_host"))
        if line:
            print(line)
        return 0
    raise AssertionError(f"unknown daemon action {action!r}")


def _pty_host_line(state) -> str:
    """``daemon status``'s PTY host line from ``/api/daemon``'s ``pty_host``
    (claunch-xnnct.3); empty for a daemon older than the field."""
    if not isinstance(state, dict):
        return ""
    kind = state.get("state")
    if kind == "off":
        return "pty host: off (sessions run in the daemon)"
    if kind == "unreachable":
        pid = state.get("pid")
        return ("pty host: unreachable -- pty_host is on, sessions spawn in the daemon"
                + (f" (pid {pid} could not be used)" if pid else ""))
    line = (f"pty host: pid {state.get('pid')}, {state.get('sessions', 0)} session(s), "
            f"code {state.get('code') or '(none reported)'}")
    if kind == "stale":
        line += (f"\n  PTY host pid {state.get('pid')} runs older code -- "
                 "'claunch daemon restart --with-pty-host' to update it")
    return line


def _stale_keep_refused(with_pty_host: bool, keep_stale: bool,
                        report: Optional[dict] = None) -> bool:
    """Print the refusal and return True when a keep restart would leave the
    PTY host on older code (claunch-xnnct.3). ``--with-pty-host`` replaces
    the host and ``--keep-stale-host`` says keep it anyway, so neither is
    checked; no answer (no daemon, or one older than the check) goes ahead.
    ``report`` is the caller's diagnosis, reused so the check probes nothing."""
    if with_pty_host or keep_stale:
        return False
    check = daemon_client.restart_check(report)
    if not check or not check.get("stale"):
        return False
    print(check.get("message") or "refused: the PTY host runs older code", file=sys.stderr)
    print("  " + (check.get("hint") or "").replace("\n", "\n  "), file=sys.stderr)
    return True


def _host_suffix(with_pty_host: bool) -> str:
    """What a restart did with the PTY host, for its one-line report."""
    return " (with the PTY host: sessions relaunched)" if with_pty_host else ""


def _shutdown_pty_host() -> None:
    """End the PTY host of this daemon instance and its sessions, if one runs
    (``--force --with-pty-host``: the daemon that would ask it is wedged)."""
    if sys.platform == "win32":
        return
    from .daemon.ptyhost import client as ptyhost_client

    directory = daemon_paths.ptyhost_dir()
    if ptyhost_client.host_alive(directory) is None:
        return
    try:
        ptyhost_client.HostClient.connect(directory).shutdown_host()
        print("PTY host ended with its sessions")
    except Exception as exc:  # busy (the wedged daemon still holds it) or gone
        print(f"could not end the PTY host ({exc}); it stays running and the "
              "new daemon adopts its sessions", file=sys.stderr)


def _gated_restart(reason: str = "", *, with_pty_host: bool = False,
                   keep_stale: bool = False) -> int:
    """A managed session's restart request, waited out to its outcome.

    The ordinary path above stops the daemon on the spot — and with it the
    turn that asked, which is the whole thing the approval gate exists to
    stop. This path asks the daemon to open the gate instead, then waits:

    - the **user** (not the asker) approves or rejects in the web UI;
    - an unanswered gate counts as approved after its deadline and the
      daemon restarts itself;
    - either way the request is attributed to this session, so when the
      restart does go out the successor daemon hands the outcome back as a
      restart notice — this turn dies with the daemon and the notice is what
      it reads afterwards.

    When nothing dies (a rejection, a daemon that went away, an absent
    daemon at request time) this command reports it and the caller's turn
    carries on.

    ``--all`` does not pass through here — its per-instance iteration wants
    the immediate path — and neither does ``--force`` when the daemon cannot
    be asked at all: a wedged daemon has no gate to wait behind, so the
    wedge branch stays immediate. ``--force`` against a daemon that IS
    answering falls through to this same gate, because then there is
    nothing to force: a session's restart waits here whatever spelling
    asked for it.

    ``reason`` (``--reason``) travels with the request and is printed in
    full on the web UI's card, so the person deciding can see why the
    restart is wanted. It is sent only when given: a daemon older than the
    field ignores it and the request is still filed. ``with_pty_host``
    (``--with-pty-host``) travels the same way as ``pty_host: "full"``, and
    the approval -- the person's or the clock's -- restarts in that mode.
    """
    report = daemon_client.diagnose()
    state = report["state"]
    if state in (daemon_client.NOT_RUNNING, daemon_client.STALE_RECORD):
        # A restart with nothing running is a start, exactly as on the
        # immediate path — there is no daemon to host a gate.
        client = daemon_client.connect_or_start()
        print(f"daemon started at {client.base_url}")
        return 0
    if state != daemon_client.SERVING:
        # Announced but not answering: the gate lives in the daemon, so the
        # ordinary choices are this or --force, like the immediate path.
        print(daemon_client.unreachable_reason(report), file=sys.stderr)
        return 1
    session = os.environ.get("CLAUNCH_SESSION") or "?"
    client, seen = daemon_client.connect_with_diagnosis()
    if client is None:
        # Gone between the diagnosis and the ask — start nothing behind its
        # back; the caller re-runs the command.
        print("daemon went away before the request could be filed", file=sys.stderr)
        # Per-probe duration and error (claunch-9gm02): a timeout and a
        # refusal read the same in the sentence above.
        print(
            f"  second look: {seen.get('state')} -- {seen.get('why')}\n"
            + (daemon_client.format_probe_trace(seen) or "  (no probes)"),
            file=sys.stderr,
        )
        return 1
    body = {"session": session}
    reason = (reason or "").strip()
    if reason:
        body["reason"] = reason
    if with_pty_host:
        body["pty_host"] = "full"
    if keep_stale:
        body["keep_stale"] = True
    try:
        resp = client.post("/api/daemon/restart-request", body)
    except DaemonClientError as exc:
        print(f"could not request the restart: {exc}", file=sys.stderr)
        return 1
    record = (resp or {}).get("request") or {}

    def _deadline(rec):
        """This record's deadline, or None. It MOVES: the web UI's Extend
        pushes it out while the request stays pending, so the loop below
        re-reads it every poll instead of trusting the one filed here."""
        try:
            parsed = datetime.fromisoformat((rec or {}).get("deadline") or "")
        except (AttributeError, TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    deadline_at = _deadline(record)
    extensions = int(record.get("extensions") or 0)
    # The waiting announcement goes to stderr, the scripted-console channel
    # (the file's own convention: stdout stays parseable).
    print(
        f"an agent session has no authority to restart the daemon itself; "
        f"restart requested by session {session} — the web UI decides: "
        "the operator approves or rejects it there, and an unanswered "
        "request counts as approved after its timeout and restarts on its own",
        file=sys.stderr,
    )
    if deadline_at is not None:
        print(
            f"  counts as approved at {deadline_at.isoformat(timespec='minutes')} "
            "(this command waits for the outcome)",
            file=sys.stderr,
        )
    if reason:
        print(f"  reason: {reason}", file=sys.stderr)
    if record.get("pty_host") == "full":
        print("  with the PTY host: sessions end and are relaunched", file=sys.stderr)
    poll_secs = 2.0
    try:
        while True:
            if deadline_at is not None and datetime.now(timezone.utc) >= deadline_at:
                print("no answer before the deadline — counting as approved", file=sys.stderr)
                return 0
            time.sleep(poll_secs)
            try:
                resp = client.get("/api/daemon/restart-request")
            except DaemonClientError as exc:
                # The daemon is gone or stopped answering while the request
                # was pending. If a restart is what took it down, this turn
                # is already dead and never reaches this line; reaching it
                # means the request died unanswered.
                print(
                    f"cannot reach the daemon while the request was pending: "
                    f"{exc} — nothing will restart unless it comes back",
                    file=sys.stderr,
                )
                return 1
            record = (resp or {}).get("request")
            if not record:
                print(
                    "the restart request is gone without a decision — the "
                    "daemon may have restarted through another door",
                    file=sys.stderr,
                )
                return 1
            moved = int(record.get("extensions") or 0)
            if moved > extensions:
                extensions = moved
                deadline_at = _deadline(record) or deadline_at
                when = (
                    deadline_at.isoformat(timespec="minutes")
                    if deadline_at is not None else "later"
                )
                print(
                    f"  the operator extended the request — it now counts as "
                    f"approved at {when}",
                    file=sys.stderr,
                )
            status = record.get("status")
            if status == "rejected":
                print(
                    "the restart request was rejected — nothing was restarted",
                    file=sys.stderr,
                )
                if record.get("refused"):
                    # The clock does not pick for a stale PTY host
                    # (claunch-xnnct.3); ask again with one of the two.
                    print(f"  {record['refused']}", file=sys.stderr)
                    print("  ask again with --with-pty-host or --keep-stale-host",
                          file=sys.stderr)
                return 1
            if status == "approved":
                # The daemon is going down; the outcome travels as a restart
                # notice if this turn survives the trip at all.
                return 0
    except KeyboardInterrupt:
        print(
            "interrupted — the request stays open in the web UI until its "
            "deadline",
            file=sys.stderr,
        )
        return 1


def _print_unanswered(report: dict) -> None:
    """An unanswered short look, said as an observation and nothing more.

    Seconds cannot tell a busy daemon from a wedged one -- ensure_running
    itself sits out START_TIMEOUT of the same silence for a starting daemon.
    So no verdict and no --force here: just what was seen, and where the
    verdict-grade look lives.
    """
    print(
        f"daemon is announced but did not answer: {report['why']}",
        file=sys.stderr,
    )
    print(
        f"  a look this short cannot tell busy from stuck; "
        f"'claunch daemon restart' watches for "
        f"{daemon_client.VERDICT_BUDGET:.0f}s before judging",
        file=sys.stderr,
    )


def _log_progress_line() -> str:
    """Whether daemon.log has grown lately -- reported, never judged.

    A wedged event loop takes the daemon's logging down with it, so recent
    growth argues "alive but starving". The converse is weak and the line
    says so: a relay that is reconnecting logs a retry at least every
    BACKOFF_MAX seconds, but a connected, idle daemon may legitimately write
    nothing at all -- silence in the log must not be read as death.
    """
    log = daemon_paths.log_file()
    try:
        age = max(0.0, time.time() - log.stat().st_mtime)
    except OSError:
        return "daemon.log: missing or unreadable — no progress signal to read"
    line = f"daemon.log last grew {age:.0f}s ago"
    try:  # the bound lives with the relay; its aiohttp import stays lazy here
        from .daemon.relay_uplink import BACKOFF_MAX
    except ImportError:
        return line
    return line + (
        f" (a reconnecting relay logs at least every {BACKOFF_MAX:.0f}s; an "
        f"idle connected daemon may write nothing — weak evidence either way)"
    )


def _print_wedged(report: dict, confirm: dict) -> None:
    """The WEDGED verdict, and the decision brief that has to go with it.

    Printed only after two consecutive full-budget rounds answered nothing --
    and even then --force stays a recommendation carrying its evidence, its
    cost and its alternative, because from out here the tool cannot prove
    the daemon will never answer again. The tool judges; the person decides.
    """
    print(f"daemon is WEDGED: {report['why']}", file=sys.stderr)
    print(
        f"  confirmed twice: {report['probes'] + confirm['probes']} probes "
        f"across {report['budget'] + confirm['budget']:.0f}s in two "
        f"consecutive rounds, 0 answered",
        file=sys.stderr,
    )
    print(
        "  it still holds the singleton lock, so a replacement cannot start "
        "while it lives",
        file=sys.stderr,
    )
    print(f"  {_log_progress_line()}", file=sys.stderr)
    print(
        "  caveat: from the outside this tool cannot tell a permanently "
        "stalled daemon from one starving under load — daemons have been "
        "observed to answer nothing for minutes at a stretch and then "
        "recover on their own",
        file=sys.stderr,
    )
    print(
        "  recover with: claunch daemon restart --force  (ends that process "
        "tree and every live session in it; the new daemon restores only "
        "the sessions marked for restore; an operator's command -- an agent "
        "session asks the operator instead)",
        file=sys.stderr,
    )
    print(
        "  or wait: a starving daemon may come back by itself — re-run "
        "'claunch daemon status' in a few minutes and force only if it "
        "stays silent",
        file=sys.stderr,
    )


def _force_replace(reason: str = "", *, with_pty_host: bool = False,
                   keep_stale: bool = False) -> int:
    """Replace a daemon that cannot be asked to leave.

    Reserved for the wedged case and never automatic: ending the process
    skips the drain a graceful shutdown does, and a single missed health
    check is a normal thing on a loaded machine. So the state is re-checked
    here -- two consecutive rounds of the full verdict budget -- and anything
    that answers even once is sent down the ordinary path instead.
    """
    report = daemon_client.diagnose()
    if report["state"] == daemon_client.WEDGED:
        print(
            f"no answer in {report['budget']:.0f}s (pid {report['pid']} "
            f"alive) — confirming once more before ending anything",
            file=sys.stderr,
        )
        # Acting on the fresher look makes two consecutive full-budget
        # rounds of silence the price of ending anything; a daemon that
        # answers (or dies) between the looks takes its own branch below.
        report = daemon_client.diagnose()
    state = report["state"]
    if state == daemon_client.SERVING:
        print(
            "daemon is answering — no force needed; "
            "restarting it the ordinary way",
            file=sys.stderr,
        )
        if _stale_keep_refused(with_pty_host, keep_stale, report):
            return 2
        restart_notice.record_request_from_env(via="cli-force")
        client = daemon_client.restart(with_pty_host=with_pty_host, keep_stale=keep_stale)
        print(f"daemon restarted at {client.base_url}{_host_suffix(with_pty_host)}")
        return 0
    if state == daemon_client.NOT_RUNNING:
        client = daemon_client.connect_or_start()
        print(f"daemon started at {client.base_url}")
        return 0
    pid = report.get("pid") or 0
    if state == daemon_client.WEDGED:
        print(f"daemon pid {pid} is wedged ({report['why']}); ending it")
        # A killed daemon is still a restart somebody asked for, so it leaves
        # the same record. The stale_record branch below deliberately does
        # not: there the daemon was already dead when this command arrived,
        # and claiming that death was asked for would excuse exactly the boot
        # the notice exists to flag.
        restart_notice.record_request_from_env(via="cli-force")
        if not daemon_client.terminate_process(int(pid)):
            print(
                f"error: could not end pid {pid} — end it by hand, "
                "then run 'claunch daemon start'",
                file=sys.stderr,
            )
            return 1
        print(f"pid {pid} ended (its sessions went with it, except ones in a "
              "PTY host, which keep running for the new daemon to adopt; the "
              "new daemon restores the ones marked for it)")
    else:  # stale_record: the process is already gone, only the file remains
        print(f"clearing a stale record for pid {pid}")
    if with_pty_host:
        _shutdown_pty_host()
    client = daemon_client.connect_or_start()
    print(f"daemon restarted at {client.base_url}")
    return 0


def _restart_all_instances(*, with_pty_host: bool = False,
                           keep_stale: bool = False) -> int:
    """Restart every daemon instance that is currently serving.

    The client stack resolves all its paths through ``CLAUNCH_DAEMON``, and a
    spawned daemon inherits the environment — so iterating means swapping the
    variable per instance. Instances that merely have state on disk but no
    live server are left alone (restart should not *start* servers you shut
    down on purpose).
    """
    instances = daemon_paths.known_instances()
    if not instances:
        print("no daemon instances found")
        return 0
    # Swapping the instance also swaps its manifest (home, port), so
    # every variable that can move is saved and put back afterwards.
    saved = {
        var: os.environ.get(var)
        for var in (daemon_paths.INSTANCE_ENV, *instance_manifest.ENV_VARS)
    }
    restarted = 0
    try:
        for name in instances:
            if name:
                os.environ[daemon_paths.INSTANCE_ENV] = name
            else:
                os.environ.pop(daemon_paths.INSTANCE_ENV, None)
            label = name or "default"
            try:
                instance_manifest.apply()
            except instance_manifest.InstanceManifestError as exc:
                print(f"{label}: {exc} -- skipped")
                continue
            if daemon_client.connect() is None:
                print(f"{label}: not running -- skipped")
                continue
            if _stale_keep_refused(with_pty_host, keep_stale):
                print(f"{label}: PTY host runs older code -- skipped")
                continue
            # Per instance, because every path this module reads resolves
            # through CLAUNCH_DAEMON -- the record lands in the instance
            # directory whose daemon is about to be stopped.
            restart_notice.record_request_from_env()
            daemon_client.stop(mode="full" if with_pty_host else "keep",
                               keep_stale=keep_stale)
            time.sleep(0.3)
            client = daemon_client.connect_or_start()
            restarted += 1
            print(f"{label}: restarted at {client.base_url}")
    finally:
        for var, value in saved.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
    print(f"{restarted} daemon(s) restarted")
    return 0


def _restart_hold_print(doc: dict, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return
    if not doc.get("active"):
        line = "no restart hold stands"
        if doc.get("deferred"):
            line += f" ({doc['deferred']} deferred restart(s) still to go out)"
        print(line)
        return
    print(f"restart hold until {doc.get('until')} "
          f"(cap {doc.get('cap_at')}, daemon.restart_hold_max "
          f"{doc.get('max_minutes'):g} min)")
    for hold in doc.get("holds") or []:
        print(f"  {hold.get('session') or '(person)'}: until {hold.get('until')}"
              f" -- {hold.get('reason') or '-'}")
    if doc.get("deferred"):
        print(f"deferred restarts waiting: {doc['deferred']}")


def _cmd_daemon_restart_hold(args: argparse.Namespace) -> int:
    """``claunch daemon restart-hold`` (claunch-uvm1o): put up, release or
    show the time-bounded hold on workflow restarts. Through the daemon's API
    when one answers -- it raises the dashboard's card -- and on the record
    file directly when none does (the daemon reopens the card at boot). Any
    session may hold; ``--release`` removes the caller's own holds, or every
    hold when a person (no ``CLAUNCH_SESSION``) runs it. There is no flag
    that lifts a hold to restart now: that is the card's button, a person's."""
    from .daemon import restart_hold

    session = os.environ.get("CLAUNCH_SESSION", "").strip()
    if args.until is not None and args.release:
        print("error: --until and --release contradict each other", file=sys.stderr)
        return 2
    if args.until is None and args.reason:
        print("error: --reason goes with --until", file=sys.stderr)
        return 2
    client = daemon_client.connect()
    try:
        if args.until is not None:
            if client is not None:
                doc = client.post("/api/daemon/restart-hold", {
                    "until": args.until, "reason": args.reason or "", "session": session,
                }).get("hold") or {}
            else:
                doc = restart_hold.add(restart_hold.parse_until(args.until),
                                       args.reason or "", session)
            asked = restart_hold.iso(restart_hold.parse_until(args.until))
            if not args.json:
                print(f"restart hold put up: asked until {asked}, "
                      f"in force until {doc.get('until')}"
                      + ("" if client is not None else
                         " (no daemon answered; written to the record, its card "
                         "opens when the daemon starts)"))
        elif args.release:
            if client is not None:
                answer = client.delete("/api/daemon/restart-hold")
                removed, doc = answer.get("released", 0), answer.get("hold") or {}
            else:
                mine = session or None
                removed = restart_hold.release(mine)
                if mine and not removed and restart_hold.holders():
                    print(f"error: {mine} holds nothing here: only the session that "
                          "put a hold up, or a person, may release it", file=sys.stderr)
                    return 1
                doc = restart_hold.status()
            if not args.json:
                print(f"released {removed} hold(s)")
        else:
            doc = (client.get("/api/daemon/restart-hold").get("hold") or {}
                   if client is not None else restart_hold.status())
    except restart_hold.HoldRefused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except daemon_client.DaemonClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json or args.until is None:
        _restart_hold_print(doc, as_json=args.json)
    return 0


def _cmd_daemon_token(args: argparse.Namespace) -> int:
    if args.rotate:
        token = runtime_state.rotate_token()
        print(token)
        print(
            f"token rotated; restart the daemon ({RESTART_HINT}) so it "
            "picks up the new value",
            file=sys.stderr,
        )
        return 0
    print(runtime_state.load_or_create_token())
    return 0


_CONFIG_KEYS = tuple(store.DAEMON_DEFAULTS)

#: Keys the daemon re-reads from the config file at runtime (the cflow
#: reminder, stall-ping and event clocks read them every tick), so an edit
#: needs no restart.
_LIVE_KEYS = (
    # read by daemon/vm_api.py on every VM request
    "vm_enabled",
    "cflow_reminder", "cflow_reminder_interval",
    # read by daemon/cflow2_clock.py at every re-nudge check (claunch-2ybw3.11)
    "cflow2_renudge_interval",
    # read by daemon/cflow2_clock.py at every child-stalled check (claunch-tb1ux)
    "cflow2_child_stall", "cflow2_child_stall_after",
    # read by daemon/cflow2_clock.py at every fork-pool check (claunch-az237.11.1)
    "cflow2_fork_queue_max",
    # read by daemon/cflow2_clock.py at every fork-callee check (claunch-i4fne)
    "cflow2_fork_callee_max",
    "cflow_ping", "cflow_ping_interval", "cflow_ping_message",
    # read by /api/model-prices on every dashboard poll (claunch-efihh)
    "model_price_currency",
    "cflow_events", "cflow_child_gate_close", "prompter_url",
    "qa_nudge", "qa_nudge_min_confidence", "qa_nudge_cooldown",
    # read by daemon/session_shells.py at each shell activity nudge
    "shell_activity_nudge", "shell_activity_nudge_cooldown",
    "qa_nudge_max_chars", "jev_model", "jev_base_url", "jev_api_key_env",
    # read by the mega-thread router on every routing (claunch-v5nhp)
    "jev_model_megathread", "jev_model_qa_nudge",
    "megathread_threshold_ratio", "megathread_jev_budget_tokens",
    # read by the create form's topic preview (claunch-vz96l), a separate
    # ceiling over the same ledger
    "megathread_draft_budget_tokens",
    "megathread_max_chars", "megathread_concurrency",
    # read at each session spawn
    "wsl_hide_reg_exe",
    # read at each claude spawn (daemon/mcp_transport.py, claunch-2tt2r.2)
    "mcp_transport",
    # read by the auto-archive clock on every tick
    "auto_archive_killed_days", "auto_archive_interval_s", "auto_archive_batch",
    # read by the basetemp reaper's periodic pass on every pass (claunch-ssroc)
    "basetemp_sweep_hours", "basetemp_orphan_days",
    # read by the reposync CLI itself on every sync, never by the daemon
    "reposync_push",
    # read by the daemon on every sync pause check (claunch-z6da6)
    "reposync_pause_precard_s",
    # read by the daemon at each browser login and each request
    # (daemon/login_sessions.py, claunch-vagw7)
    "web_login_lifetime_days",
    # read by daemon/reminder_cadence.py, cflow2/reply_delta.py and
    # daemon/compaction_state.py at each reminder / reply / signal
    # (claunch-2ybw3.2, .8; the Settings card of claunch-2ybw3.9)
    "session_reminder_reduce", "session_reminder_full_every",
    "flow_reply_reduce", "flow_reply_full_every", "flow_reply_schema", "compaction",
    # read by threads_mcp.policy on every thread tool call, by
    # daemon/restart_wait.default_timeout on every await_daemon_restart and
    # by ``claunch sessions`` on every call (claunch-2ybw3.16)
    "restart_wait_timeout",
    # read by daemon/restart_hold.py on every hold and judgement (claunch-uvm1o)
    "restart_hold_max",
    "thread_read_context", "thread_guest_tail", "thread_guest_unread",
    "thread_list_excerpt", "thread_reply_brief", "sessions_default_limit",
)


#: Keys that set whether a person approves what an agent does. A managed
#: session (CLAUNCH_SESSION set) may read them but not write them.
#: reposync_pause_precard_s: a leader that could shorten it would lift the
#: sync merge pause it is held to (claunch-z6da6).
#: vm_softnet, vm_softnet_block: they decide what a guest can reach on the
#: host's network; an agent that could turn them off would lift the isolation
#: its own VM runs under (vm-setup-8s6).
#: vm_enabled: whether the daemon runs VMs at all is the person's choice.
#: restart_hold_max: an agent that could raise it would lengthen the restart
#: holds agents put up past what the person set (claunch-uvm1o).
_PERSON_ONLY_KEYS = ("reposync_push", "reposync_pause_precard_s",
                     "vm_softnet", "vm_softnet_block", "vm_enabled",
                     "restart_hold_max")


def _cmd_daemon_config(args: argparse.Namespace) -> int:
    cfg = store.daemon_config()
    if not args.key:
        for key in _CONFIG_KEYS:
            print(f"{key}: {cfg[key]}")
        return 0
    if args.key not in _CONFIG_KEYS:
        print(
            f"error: unknown daemon setting {args.key!r} "
            f"(known: {', '.join(_CONFIG_KEYS)})",
            file=sys.stderr,
        )
        return 1
    if args.value is None:
        print(cfg[args.key])
        return 0
    if args.key == "notice_delivery":
        print("error: notice_delivery is a nested block -- edit it with "
              "'claunch daemon notice-delivery --set <path>=<value>'",
              file=sys.stderr)
        return 1
    if args.key in _PERSON_ONLY_KEYS and os.environ.get("CLAUNCH_SESSION"):
        print(
            f"error: {args.key} is the person's to set (it decides what an agent "
            "session may do or reach), so an agent session cannot change it -- "
            "ask the user to set it from their own shell",
            file=sys.stderr,
        )
        return 1
    if args.key == "mcp_transport":
        from . import install

        if args.value.strip().lower() not in install.TRANSPORTS:
            print(f"error: mcp_transport must be one of {', '.join(install.TRANSPORTS)}",
                  file=sys.stderr)
            return 1
        args.value = args.value.strip().lower()
    if args.key == "flow_reply_schema":
        from .cflow2 import reply_schema

        if args.value.strip().lower() not in reply_schema.SCHEMAS:
            print(f"error: flow_reply_schema must be one of "
                  f"{', '.join(reply_schema.SCHEMAS)}", file=sys.stderr)
            return 1
        args.value = args.value.strip().lower()
    if args.key == "vm_softnet_block":
        from .daemon import vm_tart

        _, block = vm_tart.parse_softnet(True, args.value)
        if block == vm_tart.SOFTNET_BLOCK and args.value.replace(" ", "") != vm_tart.SOFTNET_BLOCK:
            print("error: vm_softnet_block must be a comma-separated list of CIDRs "
                  f"(e.g. {vm_tart.SOFTNET_BLOCK})", file=sys.stderr)
            return 1
    store.set_daemon_field(args.key, _parse_value(args.value))
    print(f"{args.key} = {args.value}")
    if daemon_client.connect() is not None:
        if args.key in _LIVE_KEYS:
            print("(applies within one clock tick; no restart needed)",
                  file=sys.stderr)
        else:
            print(f"(restart the daemon to apply: {RESTART_HINT})",
                  file=sys.stderr)
    return 0


def _cmd_daemon_notice_delivery(args: argparse.Namespace) -> int:
    """``claunch daemon notice-delivery``: the notice strategy table
    (claunch-2ybw3.1). Written straight to the config file like ``daemon
    config``; the daemon reads it at each delivery, so nothing restarts."""
    import json as _json

    from .daemon import delivery_strategy as ds

    if args.kinds:
        for prefix, kind, module in ds.NOTICE_KINDS:
            forced = "  (immediate only)" if kind in ds.FORCED_NOTICE_KINDS else ""
            print(f"{kind:24} {prefix}  [{module}]{forced}")
        return 0
    if args.history:
        print(_json.dumps(ds.history("notice_delivery"), indent=2, ensure_ascii=False))
        return 0
    if getattr(args, "preset", None):
        # claunch-trh9f.6: the preset's kinds table replaces the block's, on
        # the same write path as --set (history, --revert undoes it).
        try:
            result = ds.apply_notice_preset(args.preset, dry_run=bool(getattr(args, "dry_run", False)))
        except ds.StrategyError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        _print_preset_changes(result["changes"], result["preset"], result["dry_run"])
        for line in result["warnings"]:
            print(f"warning: {line}", file=sys.stderr)
        if not result["dry_run"]:
            print(_json.dumps(result["after"], indent=2, ensure_ascii=False))
        return 0
    if getattr(args, "dry_run", False):
        print("error: --dry-run goes with --preset", file=sys.stderr)
        return 1
    if args.revert:
        found, value = ds.previous_value("notice_delivery")
        if not found:
            print("error: no recorded notice_delivery change to revert", file=sys.stderr)
            return 1

        def change(_before):
            return value
    elif args.set:
        from .cli_mesh import _dotted_patch

        patch: dict = {}
        for item in args.set:
            path, sep, value = item.partition("=")
            if not sep or not path:
                print(f"error: --set needs path=value, got {item!r}", file=sys.stderr)
                return 1
            if "." not in path:
                patch[path] = _parse_value(value) if value.lower() not in ("null", "none") else None
                continue
            part, err = _dotted_patch([item])
            if err:
                print(f"error: {err}", file=sys.stderr)
                return 1
            patch = ds.merge_block(patch, part)

        def change(before):
            return ds.merge_block(before, patch)
    else:
        raw = store.daemon_config().get("notice_delivery")
        try:
            value = ds.normalize_notice_delivery(raw)
        except ds.StrategyError as exc:
            print(f"error: daemon.notice_delivery is unreadable: {exc}", file=sys.stderr)
            return 1
        print(_json.dumps(value, indent=2, ensure_ascii=False))
        print(f"preset: {ds.notice_preset_of(value)}", file=sys.stderr)
        return 0
    # The same write path as PUT /api/notice-delivery (claunch-2ybw3.11): the
    # patch is merged over the block the file holds at write time.
    try:
        _before, after, warnings = ds.save_notice_delivery(change)
    except ds.StrategyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for line in warnings:
        print(f"warning: {line}", file=sys.stderr)
    print(_json.dumps(after, indent=2, ensure_ascii=False))
    return 0


def _print_preset_changes(changes, preset: str, dry_run: bool) -> None:
    """The rows a delivery preset changes, one per line, on stderr (stdout
    keeps the JSON). Shared by ``claunch daemon notice-delivery --preset``
    and ``claunch mesh policy --preset`` (claunch-trh9f.6)."""
    import json as _json

    head = "would change" if dry_run else "changed"
    if not changes:
        print(f"preset {preset}: nothing to change", file=sys.stderr)
        return
    print(f"preset {preset}: {head} {len(changes)} row(s)", file=sys.stderr)
    for row in changes:
        before = _json.dumps(row["before"], ensure_ascii=False, sort_keys=True)
        after = _json.dumps(row["after"], ensure_ascii=False, sort_keys=True)
        print(f"  {row['key']}: {before} -> {after}", file=sys.stderr)


def _parse_value(raw: str):
    low = raw.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


#: Settable relay uplink keys (token is write-only via config file /
#: CLAUNCH_RELAY_TOKEN, never printed back).
_RELAY_KEYS = ("url", "name", "token", "verify_tls")


def _relay_token_set(cfg: dict, ident: str) -> bool:
    """Whether this relay has a token from the config file or the environment."""
    from .daemon.relay_uplink import _env_suffix

    return bool(
        cfg.get("token")
        or os.environ.get(f"CLAUNCH_RELAY_TOKEN_{_env_suffix(ident)}")
        or os.environ.get("CLAUNCH_RELAY_TOKEN")
    )


def _print_relay_entry(cfg: dict, *, prefix: str = "") -> None:
    ident = cfg.get("id") or "relay1"
    print(f"{prefix}[{ident}]")
    print(f"{prefix}  url:        {cfg.get('url') or '(unset)'}")
    print(f"{prefix}  name:       {cfg.get('name') or '(hostname)'}")
    print(f"{prefix}  token:      "
          f"{'set' if _relay_token_set(cfg, ident) else '(unset)'}")
    print(f"{prefix}  verify_tls: {cfg.get('verify_tls', True)}")


def _instance_rows(m) -> List[tuple]:
    """(item, value) lines saying what instance ``m`` shares and what it owns."""
    def shared(what):
        return f"shared ({what})"
    return [
        ("state", str(daemon_paths.base_home() / "daemons" / m.name)),
        ("home", str(m.home) if m.home else shared(str(daemon_paths.base_home()))),
        ("config", str((m.home or daemon_paths.base_home()) / config_mod.CONFIG_NAME)
         + ("" if m.home else " (shared)")),
        ("port", str(m.port) if m.port else "ephemeral (see its daemon.json)"),
    ]


def _cmd_daemon_instance_create(args: argparse.Namespace) -> int:
    try:
        name = daemon_paths.validate_instance(args.name)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    path = instance_manifest.manifest_path(name)
    if path.exists() and not args.force:
        print(f"error: {path} already exists (--force replaces it)", file=sys.stderr)
        return 1
    if args.seed and not args.home:
        print("error: --seed needs --home (it seeds the config file in that new home)",
              file=sys.stderr)
        return 2
    try:
        m = instance_manifest.parse(name, path, {"home": args.home, "port": args.port})
        instance_manifest.check_conflicts(m)
    except instance_manifest.InstanceManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.seed:
        seeded = _seed_instance_config(m.home / config_mod.CONFIG_NAME)
        if seeded is not None:
            print(seeded)
    if m.home is not None:
        m.home.mkdir(parents=True, exist_ok=True)
    instance_manifest.write(m)
    print(f"wrote {path}")
    for item, value in _instance_rows(m):
        print(f"  {item:<7} {value}")
    print(f"use it with: claunch -L {name} ...")
    return 0


def _seed_instance_config(target) -> Optional[str]:
    """Copy the config file this command reads to ``target``, minus ``sync:``.

    The ``sync:`` block is left out on purpose: the merge base is kept per
    launcher home, so a second home pushing to the same namespace would merge
    against a base it never agreed on. Never overwrites an existing file.
    """
    import yaml

    if target.exists():
        return f"not seeded: {target} already exists (left as it is)"
    source = config_mod.sync_file()
    doc = {}
    if source.is_file():
        doc = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    doc.pop("sync", None)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8",
    )
    return (f"seeded {target} from {source} (without sync:; profile logins "
            "are not copied -- log in again under the new home)")


def _cmd_daemon_instance_show(args: argparse.Namespace) -> int:
    name = args.name or daemon_paths.instance()
    if not name:
        print("error: name an instance (or use -L NAME); the default instance "
              "has no manifest", file=sys.stderr)
        return 2
    try:
        m = instance_manifest.load(name)
    except (ValueError, instance_manifest.InstanceManifestError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if m is None:
        print(f"instance {name!r} has no manifest: it shares the home, config "
              f"file and profiles of {daemon_paths.base_home()}")
        print(f"  create one with: claunch daemon instance create {name} --home ...")
        return 0
    print(f"instance {name!r} ({m.path})")
    for item, value in _instance_rows(m):
        print(f"  {item:<7} {value}")
    return 0


def _cmd_daemon_instance_ls(args: argparse.Namespace) -> int:
    names = [n for n in daemon_paths.known_instances() if n]
    if not names:
        print("no named instances")
        return 0
    for name in names:
        try:
            m = instance_manifest.load(name)
        except instance_manifest.InstanceManifestError as exc:
            print(f"{name}: bad manifest -- {exc}")
            continue
        if m is None:
            print(f"{name}: no manifest (shares home and config)")
            continue
        parts = [f"home={m.home or 'shared'}", f"port={m.port or 'ephemeral'}"]
        print(f"{name}: " + " ".join(parts))
    return 0


def _cmd_daemon_relay(args: argparse.Namespace) -> int:
    relays = store.relays_config()
    target = getattr(args, "relay", None)

    if getattr(args, "remove", None):
        if not store.remove_relay(args.remove):
            print(f"error: no relay {args.remove!r} configured", file=sys.stderr)
            return 1
        print(f"removed relay {args.remove!r}")
        _relay_restart_hint()
        return 0

    if not args.key:
        if not relays:
            print("(no relay configured)")
            print(
                "\nadd one with 'claunch daemon relay url wss://HOST/agent' and "
                "'claunch daemon relay token <TOKEN>'; a second one with "
                "'claunch daemon relay --relay <handle> url wss://OTHER/agent'",
                file=sys.stderr,
            )
            return 0
        for cfg in relays:
            _print_relay_entry(cfg)
        if not all(_relay_token_set(c, c.get("id") or "") for c in relays):
            print(
                "\nset a token with 'claunch daemon relay token <TOKEN>' or the "
                "CLAUNCH_RELAY_TOKEN env var (matches relay.toml backend_token); "
                "with several relays use CLAUNCH_RELAY_TOKEN_<HANDLE>",
                file=sys.stderr,
            )
        return 0

    if args.key not in _RELAY_KEYS:
        print(
            f"error: unknown relay setting {args.key!r} (known: {', '.join(_RELAY_KEYS)})",
            file=sys.stderr,
        )
        return 1

    # Which entry this key belongs to: the named handle, else the first (which
    # is the only one a single-relay config has).
    if target is None:
        cfg = relays[0] if relays else {}
    else:
        cfg = next((c for c in relays if c.get("id") == target), {})

    if args.value is None:
        if target is not None and not cfg:
            print(f"error: no relay {target!r} configured", file=sys.stderr)
            return 1
        if args.key == "token":
            print("set" if _relay_token_set(cfg, cfg.get("id") or target or "")
                  else "(unset)")
        else:
            print(cfg.get(args.key, ""))
        return 0

    clear = args.value == "" or args.value.lower() == "none"
    store.set_relay_field(
        args.key, None if clear else _parse_value(args.value), relay=target
    )
    where = f" on relay {target!r}" if target else ""
    if args.key == "token" and not clear:
        print(f"token = set{where}")
    else:
        print(f"{args.key} = {'(cleared)' if clear else args.value}{where}")
    _relay_restart_hint()
    return 0


def _relay_restart_hint() -> None:
    if daemon_client.connect() is not None:
        print(f"(restart the daemon to apply: {RESTART_HINT})", file=sys.stderr)


def _cmd_web(args: argparse.Namespace) -> int:
    client = daemon_client.ensure_running()
    url = client.base_url + "/"
    print(url)
    print("login token: claunch daemon token", file=sys.stderr)
    if args.open:
        webbrowser.open(url)
    return 0


def _cmd_reparent(args: argparse.Namespace) -> int:
    """Move a session under another parent, as an operator.

    The agents' ``reparent`` tool sends the same request with an ``actor``,
    which scopes it to the caller's own subtree; this command sends none, so
    it can move anything — the same split as ``kill-session`` against the
    tool's ``kill``. The daemon's own refusals (a cycle, an exited parent, the
    depth limit) apply to both.
    """
    client = daemon_client.ensure_running()
    try:
        result = client.post(
            f"/api/sessions/{args.session}/parent", {"parent": args.parent}
        )
    except daemon_client.DaemonClientError as exc:
        print(exc)
        return 1
    was = result.get("previous") or "a root"
    print(
        f"{result.get('session')}: now a child of {result.get('parent')} "
        f"(was {was}), depth {result.get('depth')}"
    )
    for edge in result.get("connected") or []:
        print(f"  mesh {edge['mesh']}: connected {edge['a']} <-> {edge['b']}")
    return 0


def _cmd_detach(args: argparse.Namespace) -> int:
    """End a session's parent/child relation, as an operator (claunch-mz09h).

    The agents' ``detach`` tool sends the same request with an ``actor``;
    this command sends none, so it can detach any session that has a parent.
    """
    client = daemon_client.ensure_running()
    try:
        result = client.post(f"/api/sessions/{args.session}/detach", {})
    except daemon_client.DaemonClientError as exc:
        print(exc)
        return 1
    print(f"{result.get('session')}: detached from {result.get('previous')}, now a root")
    for edge in result.get("cut") or []:
        print(f"  mesh {edge['mesh']}: cut {edge['a']} <-> {edge['b']}")
    return 0


# --------------------------------------------------------------------------- #
# parser wiring
# --------------------------------------------------------------------------- #
#: The board answer, worded once because ``new-session`` and ``spawn`` ask it
#: the same way. Four shapes: say nothing and the daemon mints an issue from
#: the task, name one and it is adopted, and two ways of having none --
#: ``--no-issue``, which also says not to go looking for one, and
#: ``--no-issue-auto``, which says the opposite.
ISSUE_HELP = (
    "put this session on an EXISTING board issue instead of minting one from "
    "the task. What that means is the daemon's call, not the flag's: an issue "
    "nobody holds is assigned to the session, one a running session holds is "
    "joined without moving the assignment, and both sessions are told so "
    "they can settle it"
)
NOISSUE_HELP = (
    "no board issue at all -- neither minted nor adopted -- and the session "
    "is told not to go looking for one either: its goal is --task, and with "
    "no --task it waits for the user to type one (without this flag, a "
    "session created with --task gets an issue minted for it)"
)
NOISSUE_AUTO_HELP = (
    "no board issue is minted or adopted for the session, but the session is "
    "told to pick its own off the board and assign itself -- the other half "
    "of --no-issue, split out because one flag meant both and the session "
    "was left guessing which"
)
ISSUE_PENDING_HELP = (
    "the session works an EXISTING board issue that is not picked yet: "
    "nothing is minted or assigned, and the session is told to wait until "
    "you or its parent name the issue, then record it (a v2 run's start "
    "input 'issue', via flow_input) and take it"
)
ISSUETEXT_HELP = (
    "what the minted issue SAYS, written here instead of being read off "
    "--task. Its first line becomes the title and the whole of it the goal, "
    "so the board can hold the specification while --task holds only the "
    "first instruction; the session is told to go read it. Without this the "
    "issue is minted from --task, exactly as before"
)


def register(sub) -> None:
    """Attach all session/daemon subparsers to ``claunch``'s subparsers."""
    p_new = sub.add_parser(
        "new-session",
        aliases=["new"],
        help="spawn a harness (claude, ...) in a daemon-managed PTY session "
             "-- the human's command; from inside a session use 'claunch spawn'",
    )
    p_new.add_argument(
        "--wizard", action="store_true",
        help="pick every field from a form in this terminal instead of "
        "spelling them out as flags -- profile (with its read-only harness), borrow/null, "
        "directory, worktree, role, resume, mesh, workflow and whether to "
        "attach, each from the list the daemon publishes. Any flag given "
        "alongside it pre-fills its field",
    )
    p_new.add_argument("-s", "--name", help="session name (auto-generated if omitted)")
    p_new.add_argument("--profile", help="claunch profile (required; selects the harness)")
    p_new.add_argument(
        "--model",
        help="model alias for the selected profile harness (Claude: "
        "haiku/sonnet/opus/fable; Codex: luna/terra/sol/astra/gpt6-sol/gpt6-luna)",
    )
    p_new.add_argument("--effort", help="reasoning effort for the selected harness")
    p_new.add_argument(
        "--kind", metavar="WORD",
        help="what this session is for, shown beside its harness in the list, "
        "the API and the dashboard (e.g. 'pi-durable'); a lowercase word of "
        "1-32 characters. Optional, set at creation only, not inherited by "
        "spawned children",
    )
    p_new.add_argument(
        "--tools", metavar="NAMES",
        help="comma-separated builtin tools claunch adds to the harness "
        "(Pi: full_read, flow_status, flow_select, flow_report); omitted takes the profile's default, the literal "
        "'none' means no builtin tools",
    )
    p_new.add_argument(
        "--mcp-servers", dest="mcp_servers", metavar="NAMES",
        help="comma-separated MCP servers the session attaches (claude only: "
        "names from the profile's mcpServers); omitted takes the profile's "
        "default (its mcp_servers_exclude applied), the literal 'none' means "
        "no MCP servers",
    )
    auth = p_new.add_mutually_exclusive_group()
    auth.add_argument(
        "--borrow", metavar="NAME",
        help="use base profile NAME's shared token for this session, keeping "
        "--profile's harness/config/env/skills; Claude also borrows NAME's "
        "provider/backend, API-key harnesses only project the token; reapplied "
        "on every restore",
    )
    auth.add_argument(
        "--null", dest="null_token", action="store_true",
        help="launch with no OAuth token at all: nothing is injected and any "
        "inherited CLAUDE_CODE_OAUTH_TOKEN is cleared, so claude starts "
        "unauthenticated (log in with /login inside)",
    )
    p_new.add_argument(
        "--harness", default=None,
        help="deprecated/read-only: configure it on the profile with set-harness",
    )
    p_new.add_argument(
        "-c", "--cwd",
        help="working directory (default: the project's default workspace, "
        "else the current dir)",
    )
    p_new.add_argument(
        "--project", "-P", metavar="NAME",
        help="file the session under this project ('claunch project ls' "
        "lists them; default: the 'default' project)",
    )
    wt = p_new.add_mutually_exclusive_group()
    wt.add_argument(
        "--worktree", nargs="?", const="", default=worktree.ASK, metavar="NAME",
        help="run the session in a git worktree of that directory instead of "
        "the directory itself, so it cannot collide with agents working in "
        "the same checkout; bare, the worktree is named after this Herdr pane "
        "and the current time. Asked interactively when neither this nor "
        "--no-worktree is given -- except with --resume, which pins the "
        "launch to the directory holding that conversation",
    )
    wt.add_argument(
        "--no-worktree", dest="worktree", action="store_const",
        const=worktree.NEVER,
        help="use the directory as it stands, and do not ask",
    )
    p_new.add_argument(
        "--rebase-onto", dest="rebase_onto", metavar="BRANCH",
        help="with a REUSED --worktree, rebase it onto BRANCH before the "
        "agent is let in -- a checkout you come back to is as far behind as "
        "the day you left it. Local only (no fetch); a rebase that cannot be "
        "done cleanly refuses the launch rather than half-doing it. (With a "
        "NEW --worktree it is still read as --branch-from, for older scripts)",
    )
    p_new.add_argument(
        "--branch-from", dest="branch_from", metavar="REF",
        help="with a NEW --worktree, start its branch at REF instead of the "
        "repository's HEAD: a branch, a commit, or another worktree's name "
        "(its checked-out branch; committed work only). Refused for a "
        "worktree or branch that already exists, and together with "
        "--rebase-onto",
    )
    p_new.add_argument("--cols", type=int, default=120)
    p_new.add_argument("--rows", type=int, default=30)
    p_new.add_argument("--env", action="append", metavar="KEY=VALUE", help="extra env override")
    p_new.add_argument(
        "--role",
        help="run as this role — leader, operator, worker, reviewer or "
        "specialist (aliases accepted): requires --mesh; its stance is "
        "delivered in the session opening and recovered by reminders",
    )
    p_new.add_argument(
        "--subrole", dest="subroles", action="append", metavar="ROLE",
        help="a further role the session also answers for (repeatable): "
        "requires --mesh; e.g. --role leader --subrole reviewer",
    )
    p_new.add_argument(
        "--prompt-pack", dest="prompt_packs", action="append", metavar="ID",
        help="a prompt pack to put into its opening (repeatable): the "
        "session's workspace's copy when installed (Settings > Install), "
        "else claunch's own. Packs the role or a subrole requires are added "
        "without being named. An on-demand pack (retrospective) is refused: "
        "it is sent later with 'claunch retro'",
    )
    p_new.add_argument(
        "--no-daemon-prompt", dest="no_daemon_prompt", action="store_true",
        help="leave this daemon's own prompt (Settings > Daemon prompt) out of "
        "the opening; every session gets it otherwise",
    )
    p_new.add_argument(
        "--no-workspace-prompt", dest="no_workspace_prompt", action="store_true",
        help="leave the workspace's own prompt (its packs headed 'delivery: "
        "always') out of the opening; every session created there gets it "
        "otherwise",
    )
    p_new.add_argument(
        "--resume", nargs="?", const="", metavar="SESSION|UUID",
        help="open an existing conversation instead of a new one: another "
        "session's name, a conversation uuid, or bare for claude's picker",
    )
    p_new.add_argument(
        "--fork-session", dest="fork_session", action="store_true",
        help="with --resume, work on a COPY of that conversation and leave "
        "the original untouched",
    )
    restore = p_new.add_mutually_exclusive_group()
    restore.add_argument(
        "--restore", dest="restore", action="store_true", default=None,
        help="relaunch this session when the daemon restarts",
    )
    restore.add_argument(
        "--no-restore", dest="restore", action="store_false",
        help="do not relaunch on daemon restart",
    )
    p_new.add_argument("--mesh", help="mesh to join at creation")
    # DEPRECATED (claunch-exo1o): the handle is always the session name;
    # hidden and ignored so old scripts keep running.
    p_new.add_argument("--as", dest="handle", help=argparse.SUPPRESS)
    p_new.add_argument(
        "--connect", action="append", metavar="HANDLE",
        help="a member it may message (repeatable); without any it can reach "
             "the whole mesh",
    )
    p_new.add_argument(
        "--workflow",
        help="cflow workflow to start for it; '-' records that you declined "
        "a run (a mesh leader sees it on the roster)",
    )
    p_new.add_argument("--context", help="context string for that workflow run")
    p_new.add_argument("--input", action="append", metavar="NAME=VALUE", help=INPUT_HELP)
    p_new.add_argument("--inputs-file", metavar="PATH", help=INPUTS_FILE_HELP)
    p_new.add_argument(
        "--task", help="opening instruction typed in once it has booted"
    )
    # The board answer, in the four shapes it has: say nothing and the daemon
    # mints an issue from --task, name one and it is adopted, --no-issue and
    # there is none, --no-issue-auto and there is none but the session goes
    # and takes one itself. Mutually exclusive because "this issue, and also
    # none" is not a question the daemon could answer -- and the last two are
    # in the group for the same reason: they are contradictory instructions
    # about the same absence, which is what made one flag covering both a
    # thing the session had to guess at.
    n_issue = p_new.add_mutually_exclusive_group()
    n_issue.add_argument("--issue", metavar="ID", help=ISSUE_HELP)
    n_issue.add_argument(
        "--no-issue", action="store_true", dest="no_issue", help=NOISSUE_HELP,
    )
    n_issue.add_argument(
        "--no-issue-auto", action="store_true", dest="no_issue_auto",
        help=NOISSUE_AUTO_HELP,
    )
    n_issue.add_argument(
        "--issue-pending", action="store_true", dest="issue_pending",
        help=ISSUE_PENDING_HELP,
    )
    # In the same group as the other two: the text only has meaning under the
    # answer that mints, so "this text, and also that existing issue" and
    # "this text, and also no issue" are both contradictions and are refused
    # here rather than silently resolved by the daemon.
    n_issue.add_argument(
        "--issue-text", metavar="TEXT", dest="issue_text", help=ISSUETEXT_HELP,
    )
    p_new.add_argument(
        "-a", "--attach", action="store_true",
        help="attach this terminal to the new session right away (detach: Ctrl+])",
    )
    p_new.add_argument(
        "--detached", action="store_true",
        help="create it even from inside a managed session, as nobody's child "
             "-- no parent recorded, no mesh inherited. Refused without this, "
             "because a session created by a session is a child and 'claunch "
             "spawn' is what makes one",
    )
    p_new.add_argument(
        "args", nargs=argparse.REMAINDER,
        help="extra arguments passed to the harness (prefix with -- if they start with -)",
    )
    p_new.set_defaults(func=_cmd_new_session)

    p_spawn = sub.add_parser(
        "spawn",
        help="spawn a CHILD of a session (inherits its harness/profile/cwd), "
             "optionally enrolling it in a mesh -- what an agent's 'spawn' "
             "tool does",
    )
    p_spawn.add_argument(
        "--wizard", action="store_true",
        help="pick the child from a form in this terminal: which session it "
        "is a child of (with what that parent may still spawn), and its "
        "profile (with its read-only harness), borrow/null, workspace, mesh, role, workflow, "
        "opening task, extra args and whether to attach -- each "
        "from the list the daemon publishes. Any flag given alongside it "
        "pre-fills its field",
    )
    p_spawn.add_argument(
        "--parent", help="parent session (default: $CLAUNCH_SESSION)"
    )
    p_spawn.add_argument(
        "--notify-parent", choices=("on", "off"), default=None,
        help="off: no default parent-child signals (stalled/error/gone) "
        "for this child (claunch-0d6c2)",
    )
    p_spawn.add_argument(
        "--fork", action="store_true",
        help="give the child a COPY of the PARENT's conversation "
        "(Claude --resume/--fork-session or Codex fork), so it starts with "
        "everything the parent knows instead of the opening task alone -- "
        "the parent's own conversation is left untouched. Needs the Claude or Codex "
        "harness and a parent that has one, and cannot be combined with "
        "--workspace or --worktree: claude keeps transcripts per directory, "
        "so a child started elsewhere would find nothing to open",
    )
    p_spawn.add_argument("-s", "--name", help="child session name")
    p_spawn.add_argument(
        "--mesh",
        help="mesh to enrol the child in (default: the parent's own, opening "
             "one for the pair if it is in none; '-' for only a parent channel)",
    )
    # DEPRECATED (claunch-exo1o): see new-session's --as.
    p_spawn.add_argument("--as", dest="handle", help=argparse.SUPPRESS)
    p_spawn.add_argument("--role", help="the child's mesh role")
    p_spawn.add_argument(
        "--subrole", dest="subroles", action="append", metavar="ROLE",
        help="a further role the child also answers for (repeatable)",
    )
    p_spawn.add_argument(
        "--prompt-pack", dest="prompt_packs", action="append", metavar="ID",
        help="a prompt pack to put into its opening (repeatable): the "
        "session's workspace's copy when installed (Settings > Install), "
        "else claunch's own. Packs the role or a subrole requires are added "
        "without being named. An on-demand pack (retrospective) is refused: "
        "it is sent later with 'claunch retro'",
    )
    p_spawn.add_argument(
        "--no-daemon-prompt", dest="no_daemon_prompt", action="store_true",
        help="leave this daemon's own prompt (Settings > Daemon prompt) out of "
        "the opening; every session gets it otherwise",
    )
    p_spawn.add_argument(
        "--no-workspace-prompt", dest="no_workspace_prompt", action="store_true",
        help="leave the workspace's own prompt (its packs headed 'delivery: "
        "always') out of the opening; every session created there gets it "
        "otherwise",
    )
    p_spawn.add_argument(
        "--connect", action="append", metavar="HANDLE",
        help="another member the child may message (repeatable); it can "
             "always reach its parent",
    )
    p_spawn.add_argument(
        "--workflow",
        help="cflow workflow to start for the child; omitted, it takes the "
             "one the parent's own run pairs children with "
             "(default_child_cflow), and none when there is no pair. "
             "'-' declines that pair",
    )
    p_spawn.add_argument("--context", help="context string for that workflow run")
    p_spawn.add_argument("--input", action="append", metavar="NAME=VALUE", help=INPUT_HELP)
    p_spawn.add_argument("--inputs-file", metavar="PATH", help=INPUTS_FILE_HELP)
    p_spawn.add_argument("--task", help="opening instruction typed into the child")
    p_spawn.add_argument("--task-file", metavar="PATH", dest="task_file",
                         help=TASK_FILE_HELP)
    s_issue = p_spawn.add_mutually_exclusive_group()
    s_issue.add_argument("--issue", metavar="ID", help=ISSUE_HELP)
    s_issue.add_argument(
        "--no-issue", action="store_true", dest="no_issue", help=NOISSUE_HELP,
    )
    s_issue.add_argument(
        "--no-issue-auto", action="store_true", dest="no_issue_auto",
        help=NOISSUE_AUTO_HELP,
    )
    s_issue.add_argument(
        "--issue-pending", action="store_true", dest="issue_pending",
        help=ISSUE_PENDING_HELP,
    )
    s_issue.add_argument(
        "--issue-text", metavar="TEXT", dest="issue_text", help=ISSUETEXT_HELP,
    )
    p_spawn.add_argument(
        "--harness", help="deprecated/read-only: the selected profile owns it"
    )
    p_spawn.add_argument(
        "--profile",
        help="a different profile for the child (needs spawn.allow_profile; "
             "inherited from the parent otherwise)",
    )
    p_spawn.add_argument(
        "--model",
        help="model alias for the child; inherited when omitted and governed "
        "by spawn.allow_args when changed",
    )
    p_spawn.add_argument("--effort", help="reasoning effort for the child")
    p_spawn.add_argument(
        "--tools", metavar="NAMES",
        help="comma-separated builtin tools for the child (Pi: full_read, flow_status, flow_select, flow_report); "
        "inherited when omitted, 'none' means no builtin tools, and governed "
        "by spawn.allow_args when changed",
    )
    p_spawn.add_argument(
        "--mcp-servers", dest="mcp_servers", metavar="NAMES",
        help="comma-separated MCP servers for the child (claude only); "
        "inherited when omitted, 'none' means no MCP servers, and governed "
        "by spawn.allow_args when changed",
    )
    s_auth = p_spawn.add_mutually_exclusive_group()
    s_auth.add_argument(
        "--borrow", metavar="NAME",
        help="authenticate the child with profile NAME's token (and backend) "
        "while it keeps its own config -- needs spawn.allow_profile, the "
        "same gate as --profile: both decide whose login the child holds",
    )
    s_auth.add_argument(
        "--null", dest="null_token", action="store_true",
        help="launch the child with no OAuth token at all -- it starts "
        "logged out (/login inside). Never gated: this takes a credential "
        "away rather than granting one",
    )
    p_spawn.add_argument(
        "--env", action="append", metavar="KEY=VALUE",
        help="extra env override for the child (needs spawn.allow_env)",
    )
    p_spawn.add_argument(
        "-a", "--attach", action="store_true",
        help="attach this terminal to the child right away (detach: Ctrl+])",
    )
    p_spawn.add_argument(
        "--worktree", metavar="auto|none|NAME",
        help="the child's git checkout: 'auto' cuts a new worktree of its "
        "parent's repository named <parent>-<child>-<stamp>, 'none' runs it "
        "in the parent's directory, any other word is a worktree of that "
        "name (re-entered when it exists). 'true', 'false' and '' are "
        "refused. Needs spawn.allow_worktree (not for 'none'), which is on "
        "by default",
    )
    p_spawn.add_argument(
        "--rebase-onto", dest="rebase_onto", metavar="BRANCH",
        help="with a REUSED --worktree, rebase it onto BRANCH first (usually "
        "the parent's own branch); a rebase that cannot be done cleanly "
        "refuses the spawn",
    )
    p_spawn.add_argument(
        "--branch-from", dest="branch_from", metavar="REF",
        help="with a NEW --worktree, start the child's branch at REF: a "
        "branch, a commit, or another worktree's name (its checked-out "
        "branch). Refused for a worktree that already exists, and together "
        "with --rebase-onto",
    )
    p_spawn.add_argument(
        "--workspace", "-w", metavar="NAME",
        help="run the child in a registered workspace instead of the "
             "parent's directory ('claunch workspace ls' lists them; "
             "spawn.allow_workspace turns this off). The child's board is "
             "the one in that directory, so --issue is looked up THERE",
    )
    p_spawn.add_argument(
        "--project", "-P", metavar="NAME",
        help="file the child under this project instead of the parent's "
             "('claunch project ls' lists them); without --workspace/"
             "--worktree the child starts in that project's default "
             "workspace when it has one. The label does not follow the "
             "directory: name this too when --workspace belongs to another "
             "project",
    )
    p_spawn.add_argument(
        "args", nargs=argparse.REMAINDER,
        help="extra arguments passed to the harness, REPLACING the inherited "
             "ones (prefix with -- if they start with -; needs "
             "spawn.allow_args)",
    )
    p_spawn.set_defaults(func=_cmd_spawn)

    p_reparent = sub.add_parser(
        "reparent",
        help="move a session (and its subtree) under another parent -- the "
             "operator's form of the agents' 'reparent' tool, which is scoped "
             "to their own subtree; this one is not",
    )
    p_reparent.add_argument("session", help="the session to move")
    p_reparent.add_argument("parent", help="its new parent")
    p_reparent.set_defaults(func=_cmd_reparent)

    p_detach = sub.add_parser(
        "detach",
        help="end a session's parent/child relation: it becomes a root and "
             "its former parent no longer reaches it past mesh wiring -- the "
             "operator's form of the agents' 'detach' tool",
    )
    p_detach.add_argument("session", help="the child session to detach")
    p_detach.set_defaults(func=_cmd_detach)

    p_ls = sub.add_parser("sessions", aliases=["lss"], help="list daemon-managed sessions")
    p_ls.add_argument(
        "--project", "-P", metavar="NAME",
        help="only the sessions filed under this project; inside a managed "
             "session the list is that session's project unless this says "
             "otherwise, and 'all' lists every project",
    )
    p_ls.add_argument(
        "--limit", "-n", type=int, metavar="N",
        help=f"rows per page (default: the daemon setting sessions_default_limit, "
             f"{SESSIONS_DEFAULT_LIMIT} unless changed; 0 = no limit). "
             "A page holds live sessions first, then the most recently "
             "active; the next-page line names the --cursor to pass",
    )
    p_ls.add_argument("--cursor", metavar="TOKEN",
                      help="continue after the page that printed this token")
    p_ls.add_argument(
        "--all", "-a", action="store_true",
        help="every session, archived included, on one page",
    )
    p_ls.add_argument("--archived", action="store_true",
                      help="only the archived sessions")
    p_ls.add_argument(
        "--state", metavar="STATE",
        choices=("all", "active", "current", "killed", "paused", "hold",
                 "delayed", "failed", "archived"),
        help="which sessions by state (default current: everything not archived)",
    )
    p_ls.add_argument("--mesh", metavar="MESH", help="only members of this mesh")
    p_ls.add_argument("--parent", metavar="SESSION",
                      help="only the sessions this one spawned")
    p_ls.add_argument("--search", "-s", metavar="TEXT",
                      help="only sessions whose name contains TEXT (any case); "
                           "a bare NAME argument does the same")
    p_ls.add_argument(
        "name", nargs="?",
        help="only sessions whose name contains NAME -- the same as --search "
             "TEXT, for the common 'which sessions are this one and its "
             "children' question ('claunch sessions s7458-l')",
    )
    p_ls.epilog = (
        "Paging limits: a page is cut by recent activity, so a session that "
        "prints while you page can move to an earlier page (shown twice or "
        "not at all). A child whose parent is on another page or under "
        "another directory is drawn at the top level and marked '(parent X "
        "not in this listing)'. '(orphan of X: <why>)' means the parent is "
        "outside the listing's state/project scope; '(parent X filtered "
        "out)' means only --mesh/--search left it out."
    )
    p_ls.set_defaults(func=_cmd_sessions)

    p_attach = sub.add_parser(
        "attach",
        aliases=["attach-session", "a"],
        help="attach this terminal to a session, tmux-style (detach: Ctrl+])",
    )
    p_attach.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_attach.add_argument(
        "session", nargs="?",
        help="session name (may be omitted when exactly one session is running)",
    )
    p_attach.set_defaults(func=_cmd_attach_dispatch)

    p_respawn = sub.add_parser(
        "respawn",
        help="relaunch an exited session (claude resumes its own conversation)",
    )
    p_respawn.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_respawn.add_argument("session", nargs="?")
    p_respawn.add_argument(
        "-a", "--attach", action="store_true", help="attach once respawned"
    )
    p_respawn.set_defaults(func=_cmd_respawn_dispatch)

    p_hold = sub.add_parser(
        "hold",
        help="end a running session's program but keep the session; it wakes "
        "with its conversation on attach or a message",
    )
    p_hold.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_hold.add_argument("session", nargs="?")
    p_hold.add_argument(
        "-f", "--force", action="store_true", help="SIGKILL instead of SIGTERM"
    )
    p_hold.add_argument(
        "--pin", action="store_true",
        help="pinned hold: no mesh message, notice, attach or restore wakes it "
        "(only --wake or 'claunch respawn'); also pins an already held record",
    )
    p_hold.add_argument(
        "--names-file", metavar="FILE",
        help="with --pin: pinned-hold every session named in FILE (one per "
        "line, '-' for stdin) in one request",
    )
    p_hold.add_argument(
        "--wake", action="store_true",
        help="bring a held (or pinned) session back now",
    )
    p_hold.set_defaults(func=_cmd_hold_dispatch)

    p_send = sub.add_parser(
        "send-keys",
        help="send keys to a session (tmux semantics: Enter, Escape, C-c, ... or literal text)",
    )
    p_send.add_argument("-l", "--literal", action="store_true", help="send arguments as literal text")
    p_send.add_argument(
        "-p", "--paste", action="store_true",
        help="inject as one (bracketed) paste — newlines don't submit; '-' reads stdin",
    )
    p_send.add_argument(
        "--enter", action="store_true", help="with --paste: press Enter after the paste"
    )
    p_send.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)  # tmux muscle memory
    p_send.add_argument("session", nargs="?")
    p_send.add_argument("keys", nargs=argparse.REMAINDER)
    p_send.set_defaults(func=_cmd_send_keys_dispatch)

    p_progress = sub.add_parser(
        "progress",
        help="publish, clear or show a session's progress line",
        description=(
            "With fields: replace SESSION's published progress with them. With "
            "--clear: remove it. With neither: print it. The daemon shows it in "
            "'claunch sessions', the session list API and the dashboard; it "
            "never opens --file. A program inside the session's terminal can "
            "publish the same record without this command by writing "
            "ESC ] 777;claunch;progress;<JSON> BEL to its output."
        ),
    )
    p_progress.add_argument(
        "-t", "--target", metavar="SESSION",
        help="the session (default: $CLAUNCH_SESSION)",
    )
    p_progress.add_argument("--stage", help="current stage name (64 chars)")
    p_progress.add_argument("--done", type=int, help="items done (with --total: done/total)")
    p_progress.add_argument("--total", type=int, help="items in all")
    p_progress.add_argument("--active", type=int, help="items in flight right now")
    p_progress.add_argument("--text", help="one line of detail (200 chars)")
    p_progress.add_argument("--file", help="path of a fuller status file (shown, never read)")
    p_progress.add_argument("--url", help="link to a fuller status view")
    p_progress.add_argument("--clear", action="store_true", help="remove the published progress")
    p_progress.add_argument("--json", action="store_true", help="print the record as JSON")
    p_progress.set_defaults(func=_cmd_progress)

    p_notice = sub.add_parser(
        "notice",
        help="show a line to whoever is watching a session (never typed into it)",
        description=(
            "Show TEXT for a few seconds to every viewer of SESSION -- over row 1 "
            "of a 'claunch attach' terminal, as a banner on the web terminal. "
            "Nothing reaches the program in the session; for that use send-keys "
            "or deliver."
        ),
    )
    p_notice.add_argument("session")
    p_notice.add_argument("text", nargs=argparse.REMAINDER, help="the line to show")
    p_notice.add_argument(
        "--ttl", type=float, default=None, help="seconds to keep it up (default 6, max 60)"
    )
    p_notice.add_argument(
        "--level", choices=("info", "warn", "error"), default="info",
        help="colour: info (blue), warn (yellow), error (red)",
    )
    p_notice.set_defaults(func=_cmd_notice)

    p_cap = sub.add_parser(
        "capture-pane", help="print a session's current screen (or scrollback)"
    )
    p_cap.add_argument("-p", action="store_true", help=argparse.SUPPRESS)  # tmux compat no-op
    p_cap.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_cap.add_argument("session", nargs="?")
    p_cap.add_argument("--history", action="store_true", help="dump scrolled-off lines instead")
    p_cap.add_argument("--json", action="store_true", help="JSON output (lines + cursor + status)")
    p_cap.add_argument("--no-trim", action="store_true", help="keep trailing blank lines")
    p_cap.set_defaults(func=_cmd_capture_pane_dispatch)

    p_wait = sub.add_parser(
        "wait-for", help="block until a session becomes idle (or exits)"
    )
    p_wait.add_argument("session")
    which = p_wait.add_mutually_exclusive_group()
    which.add_argument("--idle", action="store_true", help="wait for idle (default)")
    which.add_argument("--exited", action="store_true", help="wait for process exit")
    p_wait.add_argument("--timeout", type=float, default=300.0, metavar="SECS")
    p_wait.add_argument(
        "--idle-threshold", type=float, default=None, metavar="SECS",
        help="seconds of screen quiet that count as idle (default: daemon setting)",
    )
    p_wait.set_defaults(func=_cmd_wait_for)

    p_rebrief = sub.add_parser(
        "rebrief",
        help="print a session's current briefing (mesh, run, parent, task), "
             "re-derived from the daemon -- run automatically by the claude "
             "SessionStart hook after /compact or /clear, and by hand after "
             "any context loss",
    )
    p_rebrief.add_argument(
        "--session", help="session to brief (default: $CLAUNCH_SESSION)"
    )
    p_rebrief.add_argument(
        "--id",
        help="print only the block with this content id (as printed next to "
             "the text when it was given), instead of the whole briefing",
    )
    p_rebrief.add_argument(
        "--pack",
        help="print an mcp-* prompt pack (e.g. mcp-qa) for this session, "
             "whether or not it was ticked at creation",
    )
    p_rebrief.set_defaults(func=_cmd_rebrief)

    p_retro = sub.add_parser(
        "retro",
        help="send a running session the retrospective prompt pack (review "
             "its own work and the cflow definition it followed) -- for a "
             "session whose run did not end normally; --print writes the "
             "text to stdout instead",
    )
    p_retro.add_argument(
        "session", nargs="?",
        help="session to send it to (default: $CLAUNCH_SESSION)",
    )
    p_retro.add_argument(
        "--print", action="store_true",
        help="print the text instead of typing it into the session",
    )
    p_retro.add_argument(
        "--pack", default="",
        help="another on-demand pack id (default: retrospective)",
    )
    p_retro.add_argument(
        "--review", action="store_true",
        help="leave the Retrospection record as a wrap-up draft for you to "
             "confirm instead of recording it at once (the default)",
    )
    p_retro.set_defaults(func=_cmd_retro)

    p_flush = sub.add_parser(
        "deliver-now",
        help="type a session's held mesh backlog into it now -- the terminal's "
             "half of the dashboard's 'deliver now' button; overrules a pinned "
             "hold, a running turn and a live keyboard (an unsent line in the "
             "composer is submitted first, never typed over)",
    )
    p_flush.add_argument(
        "session", nargs="?",
        help="session to deliver into (default: $CLAUNCH_SESSION)",
    )
    p_flush.set_defaults(func=_cmd_deliver_now)

    p_hold = sub.add_parser(
        "delivery-hold",
        help="pin a session shut so nothing is typed into it, or release it "
             "(no flag toggles) -- the opposite of deliver-now; nothing is "
             "dropped, a held backlog goes in when it is released",
    )
    p_hold.add_argument(
        "session", nargs="?",
        help="session to hold (default: $CLAUNCH_SESSION)",
    )
    hold_which = p_hold.add_mutually_exclusive_group()
    hold_which.add_argument("--on", action="store_true", help="hold it shut")
    hold_which.add_argument("--off", action="store_true", help="release it")
    p_hold.set_defaults(func=_cmd_delivery_hold)

    p_migrate = sub.add_parser(
        "migrate-session",
        help="move a session to a git worktree (or another directory): stop "
             "it, carry its claude conversation, relaunch it there",
    )
    p_migrate.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_migrate.add_argument("session", nargs="?")
    where = p_migrate.add_mutually_exclusive_group(required=True)
    where.add_argument(
        "--worktree", dest="worktree_name", nargs="?", const="", metavar="NAME",
        help="move into this worktree of the session's own repository "
             "(created under .claude/worktrees/, or reused; omit NAME for "
             "<session>-<time>)",
    )
    where.add_argument(
        "--to", metavar="DIR",
        help="move into an existing directory instead of a worktree",
    )
    p_migrate.add_argument(
        "--children", action="store_true",
        help="also migrate the session's descendants that stand in the same "
             "directory (those already elsewhere stay put)",
    )
    p_migrate.add_argument(
        "--project", metavar="NAME",
        help="also re-file the session under this project (default: keep its "
             "current project; followers always keep theirs)",
    )
    p_migrate.add_argument(
        "-a", "--attach", action="store_true", help="attach once migrated"
    )
    p_migrate.set_defaults(func=_cmd_migrate_session_dispatch)

    p_reborrow = sub.add_parser(
        "reborrow",
        help="restart a session on another answer to 'whose token' "
             "(--borrow NAME, --none for its own, --null for none): stop "
             "it, relaunch it with the auth swapped — same name, same "
             "conversation, same directory",
    )
    p_reborrow.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_reborrow.add_argument("session", nargs="?")
    p_reborrow.add_argument(
        "borrow", nargs="?", metavar="NAME",
        help="profile whose token (and provider) the relaunch borrows",
    )
    p_reborrow.add_argument(
        "--none", action="store_true",
        help="run on the session's own profile token (clears --null too)",
    )
    p_reborrow.add_argument(
        "--null", dest="null_token", action="store_true",
        help="run with no token at all (the create form's --null)",
    )
    p_reborrow.add_argument(
        "-a", "--attach", action="store_true", help="attach once restarted"
    )
    p_reborrow.set_defaults(func=_cmd_reborrow_dispatch)

    p_skip = sub.add_parser(
        "skip-permissions",
        help="restart a session with claude's "
             "--dangerously-skip-permissions added (on) or removed (off) — "
             "stop it, relaunch it with the flag toggled: same name, same "
             "conversation, same directory",
    )
    p_skip.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_skip.add_argument("session", nargs="?")
    p_skip.add_argument("mode", nargs="?", choices=("on", "off"))
    p_skip.add_argument(
        "-a", "--attach", action="store_true", help="attach once restarted"
    )
    p_skip.set_defaults(func=_cmd_skip_permissions_dispatch)

    p_kill = sub.add_parser(
        "kill-session",
        help="kill a running session (an exited one is left alone)",
    )
    p_kill.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_kill.add_argument("session", nargs="?")
    p_kill.add_argument("--force", action="store_true", help="skip graceful terminate")
    p_kill.add_argument(
        "--reason", default="",
        help="from inside a managed session: why the target should end, shown "
             "on the approval card an agent's kill waits behind",
    )
    p_kill.add_argument(
        "--skip-end-decision", action="store_true",
        help="from inside a managed session: file the kill request even when "
             "the target's run stands on its end decision (by default the user "
             "is asked to answer 'end' there instead)",
    )
    p_kill.set_defaults(func=_cmd_kill_session_dispatch)

    p_archive = sub.add_parser(
        "archive-session",
        help="re-judge an archived session's leftover directory (runs archive's "
             "clean again under the current deletion rules)",
    )
    p_archive.add_argument("session")
    p_archive.set_defaults(func=_cmd_archive_session)

    p_qf = sub.add_parser(
        "quick-fork",
        help="copy a session's conversation into a child marked 'forked from "
             "here'; 'quick-fork merge' (from inside the copy) hands the "
             "wrap-up back to the origin and ends the copy",
    )
    p_qf.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_qf.add_argument(
        "session", nargs="?",
        help="the session to copy (default: $CLAUNCH_SESSION) — or the word "
             "'merge' to hand a copy's wrap-up back",
    )
    p_qf.add_argument(
        "text", nargs="?",
        help="with 'merge': the wrap-up text (or -f FILE); without text the "
             "copy is asked to write one",
    )
    p_qf.add_argument("-f", "--file", help="with 'merge': read the wrap-up from FILE ('-' = stdin)")
    p_qf.add_argument("--as", dest="as_name", help="name for the copy (default: <origin>-qf<n>)")
    p_qf.add_argument("--task", help="what the copy should do, typed under the marker")
    p_qf.add_argument(
        "--allow-self-merge", action="store_true",
        help="let the copy merge on its own when it decides the work is done. "
             "Default: it merges only after an operator's merge request",
    )
    p_qf.add_argument(
        "--mesh",
        help="put the copy in this mesh ('.' = the origin's, which OPENS one "
             "between the two when the origin is in none). Default: none - a "
             "scratch copy answers to nobody",
    )
    p_qf.add_argument(
        "--workflow",
        help="start the copy on this cflow workflow ('.' = the pair the "
             "origin's run declares for a child, default_child_cflow -- not "
             "the origin's own workflow). Default: none",
    )
    p_qf.add_argument(
        "--role",
        help="the copy's role in its mesh (requires --mesh). An exclusive "
             "role (leader) a live member holds is refused. The copy's "
             "opening says when it differs from the origin's",
    )
    p_qf.add_argument("--input", action="append", metavar="NAME=VALUE", help=INPUT_HELP)
    p_qf.add_argument("--inputs-file", metavar="PATH", help=INPUTS_FILE_HELP)
    p_qf.add_argument(
        "--sibling", action="store_true",
        help="place the copy beside the origin, under the origin's parent "
             "(a root when the origin has none), instead of as its child",
    )
    p_qf.add_argument("-a", "--attach", action="store_true", help="attach to the copy once started")
    p_qf.set_defaults(func=_cmd_quick_fork)

    p_ho = sub.add_parser(
        "handoff",
        help="hand this session's work to another session and end this one: "
             "with text (or -f FILE) the handoff is typed into --to and this "
             "session ends; without, this session is asked to write one",
    )
    p_ho.add_argument("-t", dest="session_t", help="the session handing off (default: $CLAUNCH_SESSION)")
    p_ho.add_argument("--to", help="the session that receives the handoff")
    p_ho.add_argument("text", nargs="?", help="the handoff text (or -f FILE)")
    p_ho.add_argument("-f", "--file", help="read the handoff from FILE ('-' = stdin)")
    p_ho.add_argument("--cancel", action="store_true", help="withdraw a pending handoff/merge request")
    p_ho.set_defaults(func=_cmd_handoff)

    p_model = sub.add_parser(
        "set-model",
        help="choose the model a session's next launch starts on "
             "(the running program keeps the one it started with)",
    )
    p_model.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_model.add_argument("session", nargs="?")
    p_model.add_argument(
        "model", nargs="?",
        help="a model the session's harness declares (Claude: haiku/sonnet/"
             "opus/fable; Codex: luna/terra/sol/astra/gpt6-sol/gpt6-luna)",
    )
    p_model.add_argument(
        "--clear", action="store_true",
        help="drop the saved choice — the next launch uses the harness default",
    )
    p_model.set_defaults(func=_cmd_set_model_dispatch)

    p_keep = sub.add_parser(
        "keep-alive",
        help="protect a session from the automatic end-of-run kill "
             "(record is still written); 'off' lifts the protection",
    )
    p_keep.add_argument("-t", dest="session_t", help=argparse.SUPPRESS)
    p_keep.add_argument("session", nargs="?")
    p_keep.add_argument(
        "off", nargs="?", choices=("off",),
        help="clear the flag — the session may be ended at its run's close",
    )
    p_keep.set_defaults(func=_cmd_keep_alive_dispatch)

    p_clear = sub.add_parser(
        "clear-sessions",
        aliases=["clear"],
        help="drop the records of all exited sessions (running ones are kept)",
    )
    p_clear.add_argument(
        "--logs",
        action="store_true",
        help=(
            "also delete their session directories — the captured output, "
            "scratch and uploads (the same clean `archive` performs). Names "
            "are not freed: the session-name counter only moves forward, so a "
            "deleted session's number is never assigned again"
        ),
    )
    p_clear.set_defaults(func=_cmd_clear_sessions)

    p_resize = sub.add_parser("resize", help="resize a session's terminal")
    p_resize.add_argument("session")
    p_resize.add_argument("cols", type=int)
    p_resize.add_argument("rows", type=int)
    p_resize.set_defaults(func=_cmd_resize)

    p_daemon = sub.add_parser("daemon", help="manage the session daemon")
    dsub = p_daemon.add_subparsers(dest="daemon_command", required=True)
    for action in ("start", "stop", "status", "restart"):
        if action in ("stop", "restart"):
            # Both take every attached terminal and managed session down. The
            # help says who may run them, because agents read --help too.
            p = dsub.add_parser(
                action,
                help=f"{action} the daemon (operator command -- an agent "
                     "session has no authority to run it itself)",
                description=(
                    f"{action.capitalize()} the daemon. Every attached "
                    "terminal and every managed session goes down with it. "
                    "This is an operator's command: an agent session has no "
                    "authority to run it on its own, and asks the operator "
                    "instead. "
                    + (
                        "Run from inside a managed session (CLAUNCH_SESSION "
                        "set) it restarts nothing on the spot -- it files a "
                        "request that the operator approves or rejects in "
                        "the web UI (unanswered, it counts as approved after "
                        "its timeout)."
                        if action == "restart"
                        else "Run from inside a managed session "
                        "(CLAUNCH_SESSION set) it is refused and stops "
                        "nothing."
                    )
                ),
            )
        elif action == "start":
            p = dsub.add_parser(
                action,
                help="start the daemon (operator command -- refused inside "
                     "a managed session)",
                description=(
                    "Start the daemon if none is running. This is an "
                    "operator's command: run from inside a managed session "
                    "(CLAUNCH_SESSION set) it is refused and starts nothing."
                ),
            )
        else:
            p = dsub.add_parser(action, help=f"{action} the daemon")
        if action == "restart":
            p.add_argument(
                "--all", action="store_true",
                help="restart every running daemon instance (the default one "
                     "and all named -L instances)",
            )
            p.add_argument(
                "--force", action="store_true",
                help="for a daemon that has stopped answering: end its "
                     "process (and its sessions) and start a fresh one -- "
                     "the only way past a lock a wedged daemon still holds",
            )
            p.add_argument(
                "--reason", metavar="TEXT", default=None,
                help="why the restart is needed. From inside a managed "
                     "session it travels with the approval request and is "
                     "shown in full on the web UI's card, so the operator "
                     "can judge it (e.g. the merges the live daemon does "
                     "not serve yet). Ignored on the immediate path",
            )
            p.add_argument(
                "--with-pty-host", dest="with_pty_host", action="store_true",
                help="with the daemon setting pty_host on, also end the PTY "
                     "host and its sessions; the new daemon starts a new host "
                     "and relaunches them (--resume). Without it the sessions "
                     "keep running and the new daemon adopts them -- use this "
                     "when the PTY host's own code changed. Rides the approval "
                     "request from inside a managed session",
            )
            p.add_argument(
                "--keep-stale-host", dest="keep_stale_host", action="store_true",
                help="keep the sessions on the PTY host even when its code "
                     "differs from what the restarted daemon will load; "
                     "without it such a restart is refused (exit 2) and "
                     "names the changed files",
            )
        p.set_defaults(func=_cmd_daemon, action=action)
    p_hold = dsub.add_parser(
        "restart-hold",
        help="hold the daemon's workflow restarts until a time (any session "
             "may); --release removes your own hold",
        description=(
            "Hold the restarts the daemon's RestartClock runs for workflows "
            "(a merge to master) until a time. Restarts asked for meanwhile "
            "wait and go out once, together, when the hold ends. A hold "
            "reaches at most daemon.restart_hold_max minutes (default 120) "
            "from now, and holds that follow one another never reach past "
            "that from the first. The dashboard shows a card for it; only a "
            "person, from that card, restarts past a hold. With no option it "
            "prints the hold that stands."
        ),
    )
    p_hold.add_argument("--until", metavar="TIME", default=None,
                        help="+90m, +2h, 90 (minutes), or a UTC time such as "
                             "2026-12-17T03:30:00Z")
    p_hold.add_argument("--reason", metavar="TEXT", default=None,
                        help="why; shown on the dashboard's card")
    p_hold.add_argument("--release", action="store_true",
                        help="remove your session's holds (a person's shell: every hold)")
    p_hold.add_argument("--json", action="store_true", help="print the record as JSON")
    p_hold.set_defaults(func=_cmd_daemon_restart_hold)
    p_token = dsub.add_parser("token", help="print the API/web login token")
    p_token.add_argument("--rotate", action="store_true", help="generate a new token")
    p_token.set_defaults(func=_cmd_daemon_token)
    p_cfg = dsub.add_parser("config", help="show or set daemon settings (in ~/.claude-launcher/.claunch.yaml)")
    p_cfg.add_argument("key", nargs="?")
    p_cfg.add_argument("value", nargs="?")
    p_cfg.set_defaults(func=_cmd_daemon_config)
    p_nd = dsub.add_parser(
        "notice-delivery",
        help="show or edit daemon.notice_delivery, the delivery strategy per "
             "notice kind (applies at the next delivery, no restart)",
    )
    p_nd.add_argument(
        "--set", action="append", metavar="PATH=VALUE",
        help="e.g. --set kinds.cflow2_renudge.mode=observe "
             "--set kinds.cflow2_renudge.as=immediate "
             "--set kinds.cflow2_renudge.backoff.base=600 "
             "--set enabled=false (null removes a key)",
    )
    p_nd.add_argument("--revert", action="store_true",
                      help="put back the value the last recorded change replaced")
    p_nd.add_argument("--history", action="store_true",
                      help="print the recorded changes")
    p_nd.add_argument("--kinds", action="store_true",
                      help="list the notice kinds and the headers they are read from")
    p_nd.add_argument("--preset", choices=("performance", "eco"),
                      help="replace the kinds table with a fixed preset "
                           "(recorded in the history; --revert undoes it)")
    p_nd.add_argument("--dry-run", action="store_true",
                      help="with --preset: print what would change, write nothing")
    p_nd.set_defaults(func=_cmd_daemon_notice_delivery)

    p_relay = dsub.add_parser(
        "relay",
        help="show or set the relay uplink (reach this daemon from outside the LAN)",
    )
    p_relay.add_argument("key", nargs="?", help="url | name | token | verify_tls")
    p_relay.add_argument("value", nargs="?", help="new value ('' or none to clear)")
    p_relay.add_argument(
        "--relay",
        metavar="HANDLE",
        help="which relay the key belongs to (a new handle adds a second "
             "uplink; omit for the first/only one)",
    )
    p_relay.add_argument(
        "--remove",
        metavar="HANDLE",
        help="delete the relay uplink with this handle",
    )
    p_relay.set_defaults(func=_cmd_daemon_relay)

    p_inst = dsub.add_parser(
        "instance",
        help="declare what a named -L instance shares (home, config file, port)",
        description=(
            "A named instance (claunch -L NAME) always has its own daemon "
            "state, but shares the launcher home (profiles and the config "
            "file <home>/.claunch.yaml) with the default daemon unless its manifest "
            "(<home>/daemons/NAME/instance.yaml) says otherwise. Once written, "
            "'claunch -L NAME ...' applies it on its own."
        ),
    )
    isub = p_inst.add_subparsers(dest="instance_command", required=True)
    p_ic = isub.add_parser("create", help="write an instance's manifest")
    p_ic.add_argument("name", help="the instance name, as given to -L")
    p_ic.add_argument("--home", help="its own launcher home (profiles, workflows, "
                      "sync merge base, and the config file <home>/.claunch.yaml); "
                      "omitted = shared")
    p_ic.add_argument("--port", type=int, help="a fixed port; omitted = ephemeral")
    p_ic.add_argument("--seed", action="store_true",
                      help="copy the current config file into the new home (without "
                      "its sync: block; never overwrites)")
    p_ic.add_argument("--force", action="store_true", help="replace an existing manifest")
    p_ic.set_defaults(func=_cmd_daemon_instance_create)
    p_is = isub.add_parser("show", help="print what an instance shares and owns")
    p_is.add_argument("name", nargs="?", help="instance name (default: the -L instance)")
    p_is.set_defaults(func=_cmd_daemon_instance_show)
    p_il = isub.add_parser("ls", help="list named instances and their manifests")
    p_il.set_defaults(func=_cmd_daemon_instance_ls)

    p_web = sub.add_parser("web", help="print the web UI URL")
    p_web.add_argument("--open", action="store_true", help="also open it in the browser")
    p_web.set_defaults(func=_cmd_web)


def _resolve_target(args: argparse.Namespace) -> bool:
    """Support tmux-style ``-t SESSION`` by shifting args when it was used."""
    if getattr(args, "session_t", None):
        if args.session is not None:
            # both -t and a positional: positional is actually part of keys
            rest = getattr(args, "keys", None)
            if rest is not None:
                rest.insert(0, args.session)
        args.session = args.session_t
    if not args.session:
        print("error: no session given", file=sys.stderr)
        return False
    return True


def _cmd_attach_dispatch(args: argparse.Namespace) -> int:
    # ``-t`` tmux muscle memory; unlike the others, no session at all is fine
    # (attach auto-picks when exactly one session is running).
    if getattr(args, "session_t", None):
        args.session = args.session_t
    return _cmd_attach(args)


def _cmd_respawn_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    return _cmd_respawn(args)


def _cmd_send_keys_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    return _cmd_send_keys(args)


def _cmd_capture_pane_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    return _cmd_capture_pane(args)


def _cmd_migrate_session_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    return _cmd_migrate_session(args)


def _cmd_reborrow_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    # Exactly one answer to "whose token": a lender's name, --none for the
    # session's own, --null for none at all. Both and neither are the same
    # refusal the daemon would give, said before the round-trip.
    picks = sum((args.borrow is not None, args.none, args.null_token))
    if picks != 1:
        print(
            "error: pass exactly one — a profile NAME to borrow, --none for "
            "its own token, or --null for no token",
            file=sys.stderr,
        )
        return 1
    if args.none:
        args.borrow = None
    return _cmd_reborrow(args)


def _cmd_skip_permissions_dispatch(args: argparse.Namespace) -> int:
    # ``-t S on``: with -t given, the first positional is the mode, not the
    # session — argparse cannot tell them apart, so shift by hand.
    if getattr(args, "session_t", None):
        if args.session is not None and args.mode is None:
            args.mode = args.session
        args.session = args.session_t
    if not args.session:
        print("error: no session given", file=sys.stderr)
        return 1
    if not args.mode:
        print("error: pass 'on' or 'off'", file=sys.stderr)
        return 1
    return _cmd_skip_permissions(args)


def _cmd_kill_session_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    return _cmd_kill_session(args)


def _cmd_keep_alive_dispatch(args: argparse.Namespace) -> int:
    if not _resolve_target(args):
        return 1
    return _cmd_keep_alive(args)
