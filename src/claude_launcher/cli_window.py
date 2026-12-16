"""``claunch window`` -- the measurement window's command-line surface.

The window itself is the daemon's (``daemon/window.py``); this module is a
thin client over it. The point of the command is that the answer is *state
read from the arbiter*, not a process scan and not a chat message: any
session -- in a mesh or out of one (board ``claunch-fnhu``) -- can ask who
holds the machine's test window, take a place in its queue, and hand a grant
back.

Exit codes: ``0`` granted / read fine, ``1`` not granted (or nothing to
release), ``2`` the daemon could not be asked. A caller that cannot tell
apart "the daemon said no" from "the daemon could not be asked" would plan
its retry wrong, so the two do not share a code -- the same discipline
``tools/merge_ready.py`` gives its verdicts.

``window run`` and ``window wait`` return the command's own exit, so their
own refusals keep out of the codes a command uses: ``75`` deferred, ``86``
the command left processes behind, ``87`` (:data:`REATTACH_AMBIGUOUS_EXIT`)
two or more waiting requests of this session could be taken back and none
was chosen (claunch-yoqw5), ``127`` command not found. A detached run
(``run --detach``, claunch-0wuyj) adds ``69``
(:data:`window_task.DETACH_UNAVAILABLE_EXIT`): no daemon took the run, and
``70`` (:data:`window_task.TASK_LOST_EXIT`): ``wait`` found it dead.

``prioritize``, ``force``, ``acquire --force`` and ``limits --set/--clear``
(claunch-k7x63) are the operator's queue overrides (claunch-8kald). They are refused inside a managed session
(``$CLAUNCH_SESSION`` set), the rule ``claunch daemon restart`` already
applies: an agent that could reorder or force the machine's test queue
could always put itself first, and the queue would stop meaning anything.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

from . import daemon_client

#: ``window run`` found two or more waiting requests of this session for the
#: same command and cwd, took none and queued nothing (claunch-yoqw5). Apart
#: from 1/2 (a test command's own codes) and the 75/86/127 already in use.
REATTACH_AMBIGUOUS_EXIT = 87


def _client():
    client, report = daemon_client.connect_with_diagnosis()
    if client is None:
        print(
            f"cannot ask the window: {daemon_client.unreachable_reason(report)}",
            file=sys.stderr,
        )
        return None
    return client


def _operator_only(what: str) -> bool:
    """True (and a refusal printed) when this shell is a managed session."""
    session = os.environ.get("CLAUNCH_SESSION")
    if not session:
        return False
    print(
        f"refused: `claunch window {what}` is an operator command and this shell "
        f"is managed session {session!r}. Ask the operator to run it, or to use "
        "the Window page of the web UI.",
        file=sys.stderr,
    )
    return True


def _who(entry: dict) -> str:
    who = entry.get("session") or f"pid {entry.get('pid')}"
    if entry.get("session") and entry.get("instance"):
        # Another daemon instance on this machine shares the window
        # (claunch-afmzw); its session names are its own.
        who = f"{who}@{entry['instance']}"
    if not entry.get("session") and entry.get("requested_by"):
        # A sessionless run (a delayed sweep) names who it works for.
        who = f"{who} for {entry['requested_by']}"
    return who


def _fmt_holder(entry: dict) -> str:
    who = _who(entry)
    since = entry.get("acquired_at") or entry.get("enqueued_at") or "?"
    label = entry.get("label") or ""
    extra = []
    if entry.get("workers"):
        extra.append(f"-n {entry['workers']}")
    if entry.get("forced"):
        extra.append("forced")
    if entry.get("priority"):
        extra.append(f"priority {entry['priority']}")
    borrow = entry.get("borrow")
    if borrow:
        # Lent to another machine's daemon (claunch-ohsyx); it keeps its place.
        extra.append(f"borrowed by {borrow.get('machine') or '?'} ({borrow.get('phase') or '?'})")
    tags = f" [{', '.join(extra)}]" if extra else ""
    return (
        f"{entry.get('grant_id', '?')} {entry.get('cls', '?')}:{who} since {since}"
        + tags
        + (f" -- {label}" if label else "")
    )


def _fmt_leftover(view: dict) -> str:
    who = view.get("session") or view.get("requested_by") or "-"
    procs = "; ".join(
        f"pid {p.get('pid')} {p.get('name') or '?'}"
        + (f": {p.get('cmdline')}" if p.get("cmdline") else "")
        for p in view.get("processes") or []
    )
    return (
        f"{view.get('grant_id', '?')} {view.get('cls', '?')}:{who} at "
        f"{view.get('at') or '?'} -- {procs}"
    )


def _cmd_status(args) -> int:
    client = _client()
    if client is None:
        return 2
    status = client.get("/api/window")
    holders = status.get("holders") or []
    queue = status.get("queue") or []
    caps = status.get("caps") or {}
    targeted_cap = caps.get("targeted") or 0
    print(
        f"window: {len(holders)} holder(s), {len(queue)} waiting "
        f"(caps: sweep {caps.get('sweep', '?')}; targeted "
        f"{'bounded by the worker budget' if not targeted_cap else str(targeted_cap)}; "
        f"advisory -n {status.get('advisory_n_now', '?')}; "
        f"max wait {status.get('max_wait', '?')}s)"
    )
    limits = status.get("limits") or {}
    if limits:
        budget = status.get("worker_budget", limits.get("worker_budget", "?"))
        print(
            f"workers: {status.get('workers_in_use', '?')} of budget "
            f"{budget if budget else 'off'}; targeted width {limits.get('targeted_width', '?')}, "
            f"sweep width {limits.get('sweep_width', '?')}; "
            f"targeted per session {limits.get('targeted_per_session', '?') or 'unlimited'}"
        )
    lanes = status.get("lanes")
    if lanes:
        print(
            f"lanes: A targeted {lanes.get('targeted')}, B sweep {lanes.get('sweep')}, "
            f"C shared {lanes.get('shared')}; in use: targeted "
            f"{lanes.get('targeted_used')}, sweep {lanes.get('sweep_used')}"
        )
    elif limits:
        print("lanes: off (a sweep needs the window empty)")
    leftovers = status.get("leftovers") or []
    for entry in holders:
        print(f"  held: {_fmt_holder(entry)}")
    for i, entry in enumerate(queue, 1):
        print(f"  {i}. {_fmt_holder(entry)}")
    for view in leftovers:
        print(f"  leftover: {_fmt_leftover(view)}")
    if not holders and not queue and not leftovers:
        print("  free")
    _print_unwindowed(status.get("unwindowed") or {})
    return 0


def _cmd_leftovers(args) -> int:
    """Processes a memory reclaim could not end: what they are now, and the
    person's way to clear a record that keeps blocking new work."""
    client = _client()
    if client is None:
        return 2
    if args.clear:
        result = client.post("/api/window/leftovers/clear", {"grant_id": args.clear})
        print(f"cleared {result.get('cleared', 0)} leftover record(s)")
        leftovers = result.get("leftovers") or []
    else:
        leftovers = client.get("/api/window").get("leftovers") or []
    if args.json:
        import json

        print(json.dumps(leftovers, indent=2, ensure_ascii=False))
        return 0
    for view in leftovers:
        print(f"  leftover: {_fmt_leftover(view)}")
    if not leftovers:
        print("  none")
    return 0


def _print_unwindowed(view: dict) -> None:
    """Test load running without a grant (daemon/window_unwindowed.py)."""
    groups = view.get("groups") or []
    if not groups:
        return
    charges = {
        (c.get("session"), c.get("instance") or ""): c for c in view.get("charges") or []
    }
    charged = view.get("charged_workers") or 0
    print(
        f"unwindowed load (scanned {view.get('scanned_at') or '?'}): "
        f"{len(groups)} session(s), {charged} worker(s) charged against the budget"
        + ("" if view.get("charge", True) else " (charging off)")
    )
    for group in groups:
        who = _who(group)
        mib = int(group.get("rss_bytes") or 0) // (1 << 20)
        state = "orphan" if group.get("orphan") else (
            "held" if group.get("held") else ("live" if group.get("alive") else "?"))
        charge = charges.get((group.get("session"), group.get("instance") or ""))
        cost = f", charged {charge['charge']}" if charge else ", not charged"
        print(
            f"  {who} [{state}]: {group.get('processes')} process(es), "
            f"{group.get('workers')} worker(s), {mib} MiB, since {group.get('started_at') or '?'}"
            f"{cost}"
        )
        if group.get("sample"):
            print(f"    {group['sample']}")


def _cmd_acquire(args) -> int:
    force = bool(getattr(args, "force", False))
    if force and _operator_only("acquire --force"):
        return 2
    if force and args.session:
        print(
            "refused: a forced grant is the operator's own, pid-tracked hold; "
            "drop --session",
            file=sys.stderr,
        )
        return 2
    client = _client()
    if client is None:
        return 2
    body = {
        "class": args.cls,
        "session": args.session or os.environ.get("CLAUNCH_SESSION"),
        "pid": os.getpid(),
        "label": args.label or "",
        "wait": args.wait,
    }
    if getattr(args, "workers", None):
        body["workers"] = args.workers
    if getattr(args, "priority", 0):
        body["priority"] = args.priority
    if force:
        body["force"] = True
    result = client.post(
        "/api/window/acquire", body, timeout=max(5.0, float(args.wait) + 5.0)
    )
    if result.get("granted"):
        print(
            f"granted: {result['grant_id']} (advisory -n {result.get('advisory_n', '?')})"
            + (" -- forced" if result.get("forced") else "")
        )
        return 0
    if result.get("error"):
        print(f"refused: {result['error']}", file=sys.stderr)
        return 2
    window = result.get("window") or {}
    holders = [_fmt_holder(h) for h in window.get("holders") or []]
    if result.get("timeout"):
        print(
            f"not granted: still waiting after --wait {args.wait}s; "
            f"held by {', '.join(holders) or '(unknown)'}",
            file=sys.stderr,
        )
    else:
        reason = result.get("reason")
        print(
            f"not granted: position {result.get('position', '?')}"
            + (f" ({reason})" if reason else "")
            + f"; held by {', '.join(holders) or '(unknown)'}",
            file=sys.stderr,
        )
    return 1


def _cmd_release(args) -> int:
    client = _client()
    if client is None:
        return 2
    body = {}
    if args.grant_id:
        body["grant_id"] = args.grant_id
    else:
        body["session"] = args.session or os.environ.get("CLAUNCH_SESSION")
    if not body.get("session") and not body.get("grant_id"):
        print(
            "release wants --grant-id, or a session ($CLAUNCH_SESSION is unset "
            "and --session was not given)",
            file=sys.stderr,
        )
        return 2
    result = client.post("/api/window/release", body)
    released = result.get("released", 0)
    if released:
        print(f"released: {released}")
        return 0
    print("nothing to release (no such grant)", file=sys.stderr)
    return 1


def _cmd_cancel(args) -> int:
    client = _client()
    if client is None:
        return 2
    body = {}
    if args.grant_id:
        body["grant_id"] = args.grant_id
    else:
        body["session"] = args.session or os.environ.get("CLAUNCH_SESSION")
    if not body.get("session") and not body.get("grant_id"):
        print(
            "cancel wants --grant-id, or a session ($CLAUNCH_SESSION is unset "
            "and --session was not given)",
            file=sys.stderr,
        )
        return 2
    result = client.post("/api/window/cancel", body)
    cancelled = result.get("cancelled", 0)
    if cancelled:
        print(f"cancelled: {cancelled}")
        return 0
    print("nothing to cancel (no such waiting request)", file=sys.stderr)
    return 1


def _cmd_prioritize(args) -> int:
    if _operator_only("prioritize"):
        return 2
    client = _client()
    if client is None:
        return 2
    body = {"grant_id": args.grant_id}
    if args.priority is not None:
        body["priority"] = args.priority
    try:
        result = client.post("/api/window/prioritize", body)
    except daemon_client.DaemonClientError as exc:
        print(f"not prioritized: {exc}", file=sys.stderr)
        return 1
    if result.get("error"):
        print(f"not prioritized: {result['error']}", file=sys.stderr)
        return 1
    where = "granted now" if result.get("granted") else f"position {result.get('position')}"
    print(f"priority {result.get('priority')}: {args.grant_id} ({where})")
    return 0


def _cmd_force(args) -> int:
    if _operator_only("force"):
        return 2
    client = _client()
    if client is None:
        return 2
    try:
        result = client.post("/api/window/force", {"grant_id": args.grant_id})
    except daemon_client.DaemonClientError as exc:
        print(f"not forced: {exc}", file=sys.stderr)
        return 1
    if result.get("error") or not result.get("forced"):
        print(f"not forced: {result.get('error') or 'no such waiting request'}", file=sys.stderr)
        return 1
    holder = result.get("holder") or {}
    print(f"forced: {_fmt_holder(holder)}")
    return 0


def _parse_limit_args(sets, clears) -> dict:
    changes = {}
    for item in sets or []:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"--set wants name=value, got {item!r}")
        changes[key.strip()] = value.strip()
    for key in clears or []:
        changes[key.strip()] = None
    return changes


def _print_limits(view: dict) -> None:
    values = view.get("values") or {}
    overrides = view.get("overrides") or {}
    bounds = view.get("bounds") or {}
    if view.get("editable"):
        print(f"limits: set on this daemon ({view.get('by') or 'default'})")
    elif view.get("source") == "published":
        print(
            f"limits: published by the main daemon ({view.get('by') or 'default'}); "
            "change them there"
        )
    else:
        print("limits: this daemon's config (no main daemon has published limits yet)")
    for key in bounds or values:
        low, high = (bounds.get(key) or [None, None])[:2]
        mark = "  (override)" if key in overrides else ""
        print(f"  {key:<22} {values.get(key, '-')!s:>5}   range {low}..{high}{mark}")
    if view.get("set_at"):
        print(f"  last changed {view['set_at']} by {view.get('set_by') or '?'}")


def _cmd_limits(args) -> int:
    try:
        changes = _parse_limit_args(args.set, args.clear)
    except ValueError as exc:
        print(f"not changed: {exc}", file=sys.stderr)
        return 1
    if changes and _operator_only("limits --set/--clear"):
        return 2
    client = _client()
    if client is None:
        return 2
    try:
        if changes:
            view = client.put(
                "/api/window/limits", {"limits": changes, "by": "cli"}
            )
        else:
            view = client.get("/api/window/limits")
    except daemon_client.DaemonClientError as exc:
        print(f"not changed: {exc}" if changes else f"cannot read limits: {exc}", file=sys.stderr)
        return 1
    if view.get("error"):
        print(f"not changed: {view['error']}", file=sys.stderr)
        return 1
    if args.json:
        import json

        print(json.dumps(view, indent=2, ensure_ascii=False))
        return 0
    _print_limits(view)
    return 0


def _fmt_seconds(value) -> str:
    if value is None:
        return "-"
    value = float(value)
    if value < 60:
        return f"{value:.0f}s"
    if value < 3600:
        return f"{value / 60:.1f}m"
    return f"{value / 3600:.1f}h"


def _fmt_result(result) -> str:
    if not result:
        return "unreported"
    counts = ", ".join(
        f"{result[k]} {k}"
        for k in ("passed", "failed", "errors", "skipped", "timeouts")
        if result.get(k)
    )
    return f"{result.get('outcome', '?')}" + (f" ({counts})" if counts else "")


def _fmt_no_grant_ends(by_end) -> str:
    """The grant-less rows behind ``gave up waiting``, so nothing vanishes.

    ``gave up waiting`` counts only the rows whose wait hit the ceiling; the
    rest of the rows that got no grant ended for other reasons (the holding
    session ended, its client went away, a person withdrew it). Printed
    beside it, the total reads the same as before the count was narrowed
    (claunch-d4klf).
    """
    if not isinstance(by_end, dict) or not by_end:
        return ""
    total = sum(by_end.values())
    parts = ", ".join(f"{k} {v}" for k, v in sorted(by_end.items()))
    return f" [no grant {total}: {parts}]"


def _cmd_history(args) -> int:
    client = _client()
    if client is None:
        return 2
    query = [f"limit={args.limit}"]
    if args.days:
        query.append(f"days={args.days}")
    if args.cls:
        query.append(f"class={args.cls}")
    if args.session:
        query.append(f"session={args.session}")
    try:
        answer = client.get("/api/window/history?" + "&".join(query))
    except daemon_client.DaemonClientError as exc:
        print(f"cannot read the window history: {exc}", file=sys.stderr)
        return 2
    if args.json:
        import json

        print(json.dumps(answer, indent=1, ensure_ascii=False))
        return 0
    print(
        f"window history: last {answer.get('days')} day(s), {answer.get('total', 0)} "
        f"entr(ies) (the log keeps {answer.get('retention_days', 7)} days, then drops them)"
    )
    for cls, st in ((answer.get("stats") or {}).get("classes") or {}).items():
        wait, held = st.get("wait_seconds") or {}, st.get("held_seconds") or {}
        outcomes = ", ".join(f"{v} {k}" for k, v in sorted((st.get("outcomes") or {}).items()))
        print(
            f"  {cls}: {st.get('runs', 0)} run(s) [{outcomes or 'none'}]; "
            f"wait p50 {_fmt_seconds(wait.get('p50'))} p90 {_fmt_seconds(wait.get('p90'))} "
            f"max {_fmt_seconds(wait.get('max'))}; held p50 {_fmt_seconds(held.get('p50'))} "
            f"p90 {_fmt_seconds(held.get('p90'))} max {_fmt_seconds(held.get('max'))}; "
            f"gave up waiting {st.get('gave_up_waiting', 0)}, forced {st.get('forced', 0)}"
            + _fmt_no_grant_ends(st.get("no_grant_ends"))
        )
    for entry in answer.get("entries") or []:
        who = _who(entry)
        print(
            f"  {entry.get('ended_at', '?')} {entry.get('cls', '?')}:{who} "
            f"{entry.get('end', '?')} wait {_fmt_seconds(entry.get('wait_seconds'))} "
            f"held {_fmt_seconds(entry.get('held_seconds'))} -n {entry.get('workers') or '-'} "
            f"{_fmt_result(entry.get('result'))}"
            + (" forced" if entry.get("forced") else "")
            + (f" -- {entry['label']}" if entry.get("label") else "")
        )
    return 0


def _reported(grant_id: str) -> bool:
    """True when something already attached a result to this held grant (a
    pytest under it reports its own, with counts the wrapper does not have)."""
    client = daemon_client.connect()
    if client is None:
        return False
    try:
        state = client.get("/api/window", timeout=3.0)
    except daemon_client.DaemonClientError:
        return False
    return any(h.get("grant_id") == grant_id and h.get("result")
               for h in state.get("holders") or [])


def _cmd_setup(args) -> int:
    """``window setup [TREE]``: :func:`tree_setup.ensure` once, for a caller
    without claunch's dependencies (``tools/changed_tests.py`` in a fresh
    tree's empty ``.venv``, ``tree_setup.ensure_external``). It does not keep
    the tree's lock: the caller takes it shared itself. Exit 1 when a step
    failed, 0 otherwise (also when the setting is off -- the status says so)."""
    import json

    from . import tree_setup

    try:
        result = tree_setup.ensure(Path(args.tree))
    except tree_setup.SetupFailed as exc:
        print(f"window setup: {exc}", file=sys.stderr)
        return 1
    finally:
        tree_setup.release_all()
    if args.json:
        print(json.dumps({"status": result.status, "reason": result.reason}))
    else:
        print(f"window setup: {result.status}" + (f" ({result.reason})" if result.reason else ""))
    return 0


def _cmd_run(args) -> int:
    """Hold the window for one command of any kind (claunch-ersj2).

    pytest in this repository takes the window through tests/conftest.py; a
    command that does not -- another repository's npm or cargo test, a script
    -- runs here under a grant instead, so it waits its turn and shows on the
    Window page. A pytest inside it inherits the grant instead of queueing
    behind it. Exit status is the command's; 1 when no grant was given.
    A person's verdict (claunch-az237.8) replaces it: ``skip`` exits 0,
    ``reject`` 1, with a ``HUMAN VERDICT:`` line on stderr -- given while
    waiting, the command never runs; given while it runs, the daemon has
    ended the command's processes and this wrapper reads the verdict.

    ``--defer-aware`` (claunch-az237.8.1) also lets a person defer the run:
    the command then runs under a runner (this same ``window run`` started
    again, in its own session), and on ``defer`` this process exits 75 at once
    while the runner runs the command to the end and writes its exit to the
    done file it names. It is on by default (claunch-tp3ih.1) and the flag is
    still accepted, so older callers and workflow prose keep working.
    """
    import shlex
    import subprocess
    import time

    from . import test_window

    command = list(args.command or [])
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("window run wants a command: claunch window run [options] -- <command>",
              file=sys.stderr)
        return 2
    if getattr(args, "detach", False):
        return _run_detached(args, command)
    # The tree's environment, before the window is asked for (claunch-fdb2r):
    # on with daemon.window_setup, a slot is never held while uv sync / npm ci
    # runs. A deferred runner comes here again, finds the stamp fresh and only
    # takes the tree's lock shared.
    from . import tree_setup

    try:
        tree_setup.ensure(Path.cwd(), no_setup=getattr(args, "no_setup", False))
    except tree_setup.SetupFailed as exc:
        print(f"window run: the tree could not be prepared, so the command did not run "
              f"(--no-setup runs it as the tree is): {exc}", file=sys.stderr)
        return 1
    # The same command line as this process, run as its runner on a defer.
    runner = [sys.executable, "-c",
              "import sys; from claude_launcher.cli import main; sys.exit(main())",
              *sys.argv[1:]]
    # Defer is on by default (claunch-tp3ih.1). ``--defer-aware`` is still
    # accepted so older callers and workflow prose do not break; it asks for
    # what the default already is. There is no caller's flag to turn it off:
    # a command that cannot hand its work to a runner (a tree deleted after
    # the run) simply does not read the verdict, and the daemon refuses a
    # defer on it (``daemon/window.py`` judge).
    defer_aware = True
    no_lend = bool(getattr(args, "no_lend", False))
    # In a session the request is kept in its open windows, and a request of
    # the same session, cwd and command takes a kept place back
    # (claunch-yoqw5). The commit is recorded, not matched.
    track = test_window.run_track(command) if os.environ.get("CLAUNCH_SESSION") else None
    try:
        grant = test_window.acquire(
            args.cls,
            label=args.label or shlex.join(command)[:200],
            wait=args.wait,
            workers=args.workers or 0,
            # This root reads a person's verdict when its child ends.
            verdict_aware=True,
            defer_aware=defer_aware,
            # A pool worker whose workspace allows commands may run it there
            # (claunch-i5bqz.32); the answer is then a RemoteResult. With
            # --no-lend nothing is sent to lend: the local window is waited.
            borrow_command=None if no_lend else command,
            track=track,
            no_lend=no_lend,
        )
    except test_window.ReattachAmbiguous as exc:
        _print_candidates("window run", exc)
        return REATTACH_AMBIGUOUS_EXIT
    except test_window.RemoteResult as exc:
        return _replay_remote(exc)
    except test_window.QueuedDefer as exc:
        # Deferred while it waited (claunch-az237.8.3): the runner takes the
        # place in the queue and runs the command; this root exits 75.
        if not defer_aware or test_window.is_runner():
            print(f"window run: {exc}", file=sys.stderr)
            return 1
        try:
            return test_window.defer_waiting(exc, runner)
        except test_window.WindowUnavailable as why:
            print(f"window run: {why}", file=sys.stderr)
            return 1
    except test_window.HumanVerdict as exc:
        print(f"window run: {exc}", file=sys.stderr)
        return exc.exit_code
    except test_window.WindowUnavailable as exc:
        print(f"window run: {exc}", file=sys.stderr)
        return 1
    if grant.source == "daemon":
        # Run for a detached run (claunch-0wuyj): its record learns the grant.
        from . import window_task

        window_task.note_grant(grant.grant_id, test_window.head_commit(Path.cwd()))
    if getattr(grant, "adopted", False) and not test_window.is_runner():
        _measured_lines("window run", grant, Path.cwd())
    if defer_aware and grant.source == "daemon" \
            and not test_window.is_runner():
        try:
            return test_window.run_deferrable(grant, runner)
        finally:
            grant.release()
    started = time.monotonic()
    measured = test_window.head_commit(Path.cwd())
    leftover: dict = {}
    try:
        try:
            code, leftover = test_window.run_command_report(command, grant.child_env())
        except FileNotFoundError:
            print(f"window run: command not found: {command[0]}", file=sys.stderr)
            code = 127
        verdict = grant.verdict()
        if verdict is not None and verdict["verdict"] in test_window.ENDING_VERDICTS:
            print(f"window run: {test_window.verdict_line(verdict)}", file=sys.stderr)
            code = test_window.VERDICT_EXIT[verdict["verdict"]]
        if test_window.reportable(grant.grant_id) and not _reported(grant.grant_id):
            test_window.report_result(grant.grant_id, {
                "outcome": "passed" if code == 0 else "failed" if code == 1 else "error",
                "exit_code": code,
                "duration": round(time.monotonic() - started, 1),
                **({"commit": measured} if measured else {}),
                **leftover,
            })
    finally:
        grant.release()
    return test_window.runner_exit(code)


def _detach_retry() -> float:
    """How long ``run --detach`` waits for a daemon to take the run:
    ``CLAUNCH_WINDOW_DAEMON_RETRY``, else ``daemon.window_detach_retry``."""
    from . import window_task

    try:
        from . import store

        configured = float(store.daemon_config().get(
            "window_detach_retry", window_task.DEFAULT_RETRY))
    except Exception:  # noqa: BLE001
        configured = window_task.DEFAULT_RETRY
    return window_task.retry_budget(configured)


def _run_detached(args, command: list) -> int:
    """``window run --detach`` (claunch-0wuyj): hand the run to the daemon,
    which starts a task process outside the session's job, and print its id.

    The run waits for the window, runs and keeps its result in the
    session's ``window-tasks`` directory; ``claunch window wait <id>``
    follows it or reads its result, after a daemon restart or a harness
    exit too. The same session, cwd and command while one is live answer
    that run instead of starting another."""
    import time

    from . import test_window, window_task

    session = os.environ.get("CLAUNCH_SESSION", "").strip()
    if not session:
        print("window run --detach: a detached run belongs to a session; "
              "$CLAUNCH_SESSION is not set", file=sys.stderr)
        return 2
    cwd = Path.cwd()
    body = {
        "session": session,
        "cwd": str(cwd),
        "argv": list(command),
        # Handed to the task process; the daemon writes none of it to disk.
        "env": dict(os.environ),
        "fingerprint": test_window.command_fingerprint(command),
        "commit": test_window.head_commit(cwd),
        "options": {
            "cls": args.cls, "wait": args.wait, "label": args.label,
            "workers": args.workers, "no_lend": bool(getattr(args, "no_lend", False)),
            "no_setup": bool(getattr(args, "no_setup", False)),
        },
    }
    budget = _detach_retry()
    deadline = time.monotonic() + budget
    told = False
    answer = None
    while True:
        client = daemon_client.connect()
        if client is not None:
            try:
                answer = client.post("/api/window/detached", body, timeout=30.0)
                break
            except daemon_client.DaemonClientError as exc:
                why = str(exc)
        else:
            why = "no daemon answers"
        if time.monotonic() >= deadline:
            print(f"window run --detach: DETACH UNAVAILABLE: {why} (waited "
                  f"{budget:.0f}s); nothing was started", file=sys.stderr)
            return window_task.DETACH_UNAVAILABLE_EXIT
        if not told:
            told = True
            print(f"window run --detach: {why}; trying for up to {budget:.0f}s",
                  file=sys.stderr, flush=True)
        time.sleep(min(3.0, max(0.05, deadline - time.monotonic())))
    if answer.get("ambiguous"):
        print("window run --detach: REATTACH AMBIGUOUS: two or more live detached "
              "runs of this session match this command and cwd", file=sys.stderr)
        for cand in answer["ambiguous"]:
            print(f"  {cand.get('id')}  {cand.get('state')}  since "
                  f"{cand.get('created_at') or '?'}  at {str(cand.get('commit') or '?')[:12]}",
                  file=sys.stderr)
        print("window run --detach: follow one with `claunch window wait <id>`",
              file=sys.stderr, flush=True)
        return REATTACH_AMBIGUOUS_EXIT
    if answer.get("error") or not answer.get("id"):
        print(f"window run --detach: {answer.get('error') or 'no id in the answer'}",
              file=sys.stderr)
        return 1
    task_id = answer["id"]
    if answer.get("reattached"):
        print(f"window run --detach: this command already runs as {task_id} "
              f"({answer.get('state')}); nothing new was started", file=sys.stderr)
    withheld = answer.get("env_withheld") or []
    if withheld:
        print(f"window run --detach: {len(withheld)} secret-looking variable(s) handed "
              "to the run and kept out of its files", file=sys.stderr)
    print(task_id, flush=True)
    print(f"window run --detach: follow it or read its result with "
          f"`claunch window wait {task_id}`", file=sys.stderr, flush=True)
    return 0


def _wait_detached(args) -> int:
    """``window wait <wd-id>``: follow a detached run's output to its end,
    or print a finished one's (claunch-0wuyj). Exits with the command's
    code; 70 for a dead run; 1 when ``--wait`` ran out first."""
    import time

    from . import window_task

    session = os.environ.get("CLAUNCH_SESSION", "").strip()
    task_id = str(args.request_id)
    if not window_task.valid_id(task_id):
        print(f"window wait: {task_id!r} is not a detached run id (wd- and 12 hex "
              "digits); nothing was read", file=sys.stderr)
        return 2
    directory = window_task.tasks_dir(session)
    st = window_task.status(directory, task_id)
    if st["state"] is None:
        print(f"window wait: {st['why']} in session {session}", file=sys.stderr)
        return 1
    out = window_task.files(directory, task_id)["out"]
    offset = 0
    deadline = time.monotonic() + max(0.0, float(args.wait))
    sink = getattr(sys.stdout, "buffer", None)

    def drain() -> None:
        nonlocal offset
        data, offset, skipped = window_task.read_output(out, offset)
        if skipped:
            sys.stderr.write(f"window wait: [{skipped} bytes of output were cut]\n")
        if data:
            if sink is not None:
                sink.write(data)
                sink.flush()
            else:
                sys.stdout.write(_stdout_writable(data.decode("utf-8", "replace")))
                sys.stdout.flush()

    if st["state"] in window_task.LIVE_STATES:
        print(f"window wait: {task_id} is {st['state']}; following its output",
              file=sys.stderr, flush=True)
    while st["state"] in window_task.LIVE_STATES:
        drain()
        if time.monotonic() >= deadline:
            print(f"window wait: {task_id} still {st['state']} after {args.wait:.0f}s; "
                  "it goes on", file=sys.stderr)
            return 1
        time.sleep(0.5)
        st = window_task.status(directory, task_id)
    drain()
    rec = st["record"] or {}
    if st["state"] == window_task.LOST or rec.get("outcome") in ("killed", "not_durable"):
        why = st.get("why") or rec.get("reason") or rec.get("outcome")
        print(f"window wait: DETACHED RUN LOST: {task_id}: {why}", file=sys.stderr)
        return window_task.TASK_LOST_EXIT
    commit = rec.get("commit")
    print(f"window wait: {task_id} ended ({rec.get('outcome') or 'done'}, exit "
          f"{rec.get('exit_code')}); it measured {str(commit or '?')[:12]}",
          file=sys.stderr, flush=True)
    code = rec.get("exit_code")
    return int(code) if isinstance(code, int) else 1


def _print_candidates(who: str, exc) -> None:
    print(f"{who}: REATTACH AMBIGUOUS: {exc}", file=sys.stderr)
    for cand in exc.candidates:
        print(f"  {cand.get('request_id')}  asked {cand.get('enqueued_at') or '?'}  "
              f"at {str(cand.get('commit') or '?')[:12]}  {cand.get('label') or ''}",
              file=sys.stderr)
    print(f"{who}: take one with `claunch window wait <request_id>`", file=sys.stderr,
          flush=True)


def _measured_lines(who: str, grant, cwd: Path) -> None:
    """Say which commit the result about to come measures (claunch-yoqw5):
    a place taken back was asked at an older commit, and the command runs
    on the tree as it is now."""
    from . import test_window

    now = test_window.head_commit(cwd)
    asked = grant.asked_commit
    print(f"{who}: took back waiting request {grant.grant_id}; this result measures "
          f"{(now or 'an untracked tree')[:12]}", file=sys.stderr)
    if asked and now and asked != now:
        print(f"{who}: WARNING: the request was asked at {asked[:12]} and HEAD is now "
              f"{now[:12]}", file=sys.stderr)
    sys.stderr.flush()


def _cmd_wait(args) -> int:
    """Take a waiting request of this session back by id and run its command
    in its cwd, or show the result of one that ended (claunch-yoqw5).
    Exits as ``window run``: the command's code, 1 when not granted."""
    import time

    from . import test_window

    if not os.environ.get("CLAUNCH_SESSION"):
        print("window wait: names a request of this session; $CLAUNCH_SESSION is not set",
              file=sys.stderr)
        return 2
    if str(args.request_id).startswith("wd-"):
        return _wait_detached(args)
    try:
        grant = test_window.acquire("targeted", wait=args.wait, adopt=args.request_id)
    except test_window.WaitedRequestEnded as exc:
        rec = exc.record
        result = rec.get("result") or {}
        commit = rec.get("commit")
        print(f"window wait: this result measured {str(commit or '?')[:12]}", file=sys.stderr)
        now = test_window.head_commit(rec.get("cwd") or ".") if rec.get("cwd") else None
        if commit and now and commit != now:
            print(f"window wait: WARNING: HEAD of {rec.get('cwd')} is now {now[:12]}",
                  file=sys.stderr)
        code = result.get("exit_code")
        print(f"window wait: request {rec.get('request_id')} ended "
              f"({rec.get('end') or 'ended'}{'' if code is None else f', exit {code}'}); "
              "'claunch window history' has its row", file=sys.stderr, flush=True)
        return int(code) if isinstance(code, int) else 1
    except test_window.WindowUnavailable as exc:
        print(f"window wait: {exc}", file=sys.stderr)
        return 1
    track = grant.track or {}
    argv = list(track.get("argv") or [])
    cwd = Path(track.get("cwd") or ".")
    if not argv:
        grant.release()
        print(f"window wait: request {grant.grant_id} has no command to run", file=sys.stderr)
        return 1
    _measured_lines("window wait", grant, cwd)
    started = time.monotonic()
    code = 1
    try:
        os.chdir(cwd)
        measured = test_window.head_commit(cwd)
        try:
            code, leftover = test_window.run_command_report(argv, grant.child_env())
        except FileNotFoundError:
            print(f"window wait: command not found: {argv[0]}", file=sys.stderr)
            code, leftover = 127, {}
        if test_window.reportable(grant.grant_id) and not _reported(grant.grant_id):
            test_window.report_result(grant.grant_id, {
                "outcome": "passed" if code == 0 else "failed" if code == 1 else "error",
                "exit_code": code,
                "duration": round(time.monotonic() - started, 1),
                **({"commit": measured} if measured else {}),
                **leftover,
            })
    finally:
        grant.release()
    return code


def _stdout_writable(text: str) -> str:
    """Return *text* safe to write to ``sys.stdout`` without an encoding error."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    errors = getattr(sys.stdout, "errors", None) or "strict"
    try:
        text.encode(encoding, errors)
    except (LookupError, UnicodeEncodeError):
        try:
            return text.encode(encoding, "replace").decode(encoding, "replace")
        except LookupError:
            return text
    return text


def _replay_remote(exc) -> int:
    """End ``window run`` as the command ended on a pool worker
    (claunch-i5bqz.32): its output on stdout, then one line a caller can read
    on stderr -- ``window run: REMOTE RESULT exit N on <worker>`` -- and the
    command's exit code. A caller that waits for a file the command writes
    locally (a result file) finds none: the line is how it learns the run
    happened elsewhere."""
    remote = exc.remote or {}
    machine = remote.get("machine") or "another machine"
    text = remote.get("output") or ""
    if remote.get("output_truncated"):
        text = "[... earlier output cut; the tail follows]\n" + text
    if text:
        sys.stdout.write(_stdout_writable(text if text.endswith("\n") else text + "\n"))
        sys.stdout.flush()
    print(f"window run: REMOTE RESULT exit {exc.exit_code} on {machine} "
          f"({remote.get('platform') or '?'}, tree {str(remote.get('tree') or '')[:12]})",
          file=sys.stderr, flush=True)
    return exc.exit_code


def _cmd_guard(args) -> int:
    """The Claude Code PreToolUse hook (``daemon/window_guard``): the tool call on
    stdin, a deny decision on stdout or nothing. Any failure allows the call."""
    try:
        import json

        from .daemon import window_guard
        reply = window_guard.decide(json.loads(sys.stdin.read() or "{}"))
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - fail-open
        pass
    return 0


def _cmd_kill_guard(args) -> int:
    """The Claude Code PreToolUse hook for ``pkill``/``killall`` (``daemon/kill_guard``).
    It sits beside the window guard because both are Bash hooks; it has nothing to do
    with the test window. Any failure allows the call."""
    try:
        import json

        from .daemon import kill_guard
        reply = kill_guard.decide(json.loads(sys.stdin.read() or "{}"))
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - fail-open
        pass
    return 0


def _cmd_refs(args) -> int:
    """The measuring refs of window requests (claunch-i5bqz.19): the local
    ``refs/claunch/window/*`` and the remote ``refs/claunch/pool/*``. A dry
    run unless ``--apply``; only orphans (no request or job accounts for them)
    are ever deleted, and deleting is a person's: a session is refused.

    ``--preview`` reads the landing preview refs instead
    (``daemon/preview_refs.py``, claunch-c3o8x): ``refs/claunch/preview/*``,
    which nothing used to reclaim. ``--older-than`` defaults to
    :data:`PREVIEW_DEFAULT_OLDER_THAN` days and the plan prints the age it
    used; it follows the same dry-run-unless-``--apply`` shape."""
    if getattr(args, "preview", False):
        return _cmd_preview_refs(args)
    client = _client()
    if client is None:
        return 2
    state = client.get("/api/pool/refs")
    rows = state.get("refs") or []
    shown = [r for r in rows if args.all or r.get("state") != "live"]
    for row in shown:
        extra = f" orphan for {row['orphan_for']}s" if row.get("orphan_for") is not None else ""
        print(f"  {row.get('where'):<6} {row.get('state'):<11} {row.get('workspace') or '-':<14} "
              f"{row.get('ref') or '(ls-remote failed)'}{extra}  [{row.get('top')}]")
    orphans = [r for r in rows if r.get("state") == "orphan"]
    live = sum(1 for r in rows if r.get("state") == "live")
    print(f"{len(orphans)} orphan ref(s), {live} live "
          f"(the daemon deletes an orphan after {state.get('grace', '?')}s)")
    if not args.clean:
        return 0
    if not args.apply:
        print(f"dry run: would delete {len(orphans)} orphan ref(s) -- pass --apply")
        return 0
    try:
        out = client.post("/api/pool/refs/cleanup", {"apply": True, "refs": None})
    except daemon_client.DaemonClientError as exc:
        print(f"claunch window refs: {exc}", file=sys.stderr)
        return 1
    for row in out.get("deleted") or []:
        print(f"  deleted {row.get('where')} {row.get('ref')}")
    for row in out.get("refused") or []:
        print(f"  kept {row.get('ref')}: {row.get('why')}")
    return 0


#: The age ``--preview`` counts from when ``--older-than`` is left out
#: (2026-12-03 user decision, th-e35274). Two weeks: requiring the argument
#: meant a forgotten one read as "nothing happened", and a typo
#: (``30`` -> ``3``) costs the same whether or not a default exists. The
#: real guard against deleting too much is the plan being the default --
#: nothing is deleted without ``--apply``, and the plan prints the age it
#: used.
PREVIEW_DEFAULT_OLDER_THAN = 14.0


def _cmd_preview_refs(args) -> int:
    """The landing preview refs (``refs/claunch/preview/*``, claunch-c3o8x).

    A plan unless ``--apply``; only a person may apply. ``--older-than``
    defaults to :data:`PREVIEW_DEFAULT_OLDER_THAN` days. The daemon judges
    (it alone knows which worktrees, sessions and landing rows still read a
    ref); this command only reads its answer.
    """
    age = getattr(args, "older_than", None)
    if age is None:
        age = PREVIEW_DEFAULT_OLDER_THAN
    top = getattr(args, "repo", None) or os.getcwd()
    client = _client()
    if client is None:
        return 2
    from urllib.parse import quote

    query = f"?top={quote(top)}&older_than={age:g}"
    try:
        plan = client.get("/api/preview-refs" + query)
    except daemon_client.DaemonClientError as exc:
        # ``status`` is the daemon's own answer. 404 means this daemon
        # predates the endpoint (the code is installed, the process is not),
        # and only that case is worth a restart. ``None`` means no answer
        # came at all -- an unreachable daemon is a different problem, and a
        # message that reads "404" only by accident is not this one.
        if exc.status == 404:
            print(
                f"claunch window refs --preview: the daemon does not have "
                f"/api/preview-refs yet -- restart the daemon to load it ({exc})",
                file=sys.stderr,
            )
        else:
            print(f"claunch window refs --preview: {exc}", file=sys.stderr)
        return 2
    counts = plan.get("counts") or {}
    candidates = plan.get("candidates") or []
    kept = plan.get("kept") or []
    if args.all:
        for row in candidates:
            print(f"  delete  {row.get('ref')}  {row.get('age_days')}d  ({row.get('sha', '')[:12]})")
        for row in kept:
            print(f"  keep    {row.get('ref')}  {row.get('why')}")
    print(f"{counts.get('before', plan.get('total', 0))} preview ref(s): "
          f"{counts.get('candidates', len(candidates))} would be deleted, "
          f"{counts.get('kept', len(kept))} kept "
          f"(--older-than {plan.get('older_than_days', age):g} days)")
    if not args.clean:
        return 0
    if not args.apply:
        print(f"dry run: would delete {len(candidates)} preview ref(s) -- pass --apply")
        return 0
    try:
        out = client.post("/api/preview-refs/cleanup",
                          {"top": top, "older_than": age})
    except daemon_client.DaemonClientError as exc:
        print(f"claunch window refs --preview: {exc}", file=sys.stderr)
        return 1
    for ref in out.get("deleted") or []:
        print(f"  deleted {ref}")
    for row in out.get("failed") or []:
        print(f"  kept {row.get('ref')}: {row.get('why')}")
    before = (out.get("before") or {})
    after = (out.get("after") or {})
    print(f"{len(out.get('deleted') or [])} deleted "
          f"({before.get('total', '?')} -> {after.get('total', '?')} preview ref(s)"
          + (f", mode {out['mode']}" if out.get("mode") else "") + ")")
    if out.get("failed"):
        print(f"{len(out['failed'])} ref(s) were not deleted -- see above", file=sys.stderr)
        return 1
    return 0


def _iso_age(iso: str) -> str:
    """How long ago an ISO timestamp was, ``-`` when it does not parse."""
    if not iso:
        return "-"
    from datetime import datetime, timezone

    try:
        at = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "-"
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    seconds = max(0, (datetime.now(timezone.utc) - at).total_seconds())
    for limit, suffix in ((60, "s"), (3600, "m"), (86400, "h")):
        if seconds < limit:
            return f"{int(seconds)}{suffix}"
    return f"{int(seconds / 86400)}d"


def _cmd_pool_leases(args) -> int:
    """What the pool runs right now and what waits (claunch-i5bqz.22)."""
    client = _client()
    if client is None:
        return 2
    try:
        state = client.get("/api/pool/leases")
    except daemon_client.DaemonClientError as exc:
        print(f"claunch window pool leases: {exc}", file=sys.stderr)
        return 2
    if args.json:
        import json

        print(json.dumps(state, ensure_ascii=False, indent=1))
        return 0
    leases = [l for l in state.get("leases") or [] if l.get("state") == "active"]
    jobs = state.get("jobs") or []
    print(f"{len(leases)} running lease(s), {len(jobs)} job(s) waiting for a worker")
    for lease in leases:
        job = lease.get("job") or {}
        origin = job.get("origin") or {}
        last = lease.get("last_progress_at") or lease.get("issued_at")
        print(f"  {lease.get('lease_id')}  {lease.get('worker_id')}  "
              f"{lease.get('phase') or '-':<9} {job.get('kind') or '?':<8} "
              f"{job.get('workspace') or '?':<12} {str(job.get('commit') or '')[:8] or '?':<8} "
              f"asked by {origin.get('session') or origin.get('requester') or origin.get('owner') or '-':<12} "
              f"issued {_iso_age(lease.get('issued_at'))} ago, "
              f"last progress {_iso_age(last)} ago")
        doing = _lease_activity(lease)
        if doing:
            print(f"      {doing}")
    for job in jobs:
        origin = job.get("origin") or {}
        print(f"  waiting  {job.get('job_id')}  {job.get('kind') or '?':<8} "
              f"{job.get('workspace') or '?':<12} {str(job.get('commit') or '')[:8] or '?':<8} "
              f"asked by {origin.get('session') or origin.get('requester') or origin.get('owner') or '-'}")
    return 0


def _lease_activity(lease: dict) -> str:
    """What the lease is doing inside its phase (claunch-i5bqz.26.1): the
    worker's ``activity`` and the .23 facts, one line; "" when it says none."""
    act = lease.get("activity") or {}
    parts = []
    if isinstance(act.get("phase_age"), (int, float)):
        parts.append(f"{act['phase_age']:.0f}s in {lease.get('phase') or 'phase'}")
    py = act.get("pytest") or {}
    if "percent" in py:
        parts.append(f"pytest {py['percent']}%" + (f" of {py['total']}" if "total" in py else ""))
    elif "total" in py:
        parts.append(f"pytest collected {py['total']}")
    if act.get("pid"):
        parts.append(f"pid {act['pid']}")
    if lease.get("last_output_at"):
        parts.append(f"last output {_iso_age(lease['last_output_at'])} ago")
    if lease.get("proc_alive") is False:
        parts.append("process ended")
    if act.get("command"):
        parts.append(f"$ {act['command']}")
    return ", ".join(parts)


def _cmd_pool_stop(args) -> int:
    """Stop a lease (return|skip|reject) or a waiting job (skip). The daemon
    refuses a session: these are a person's (docs 4.5a)."""
    client = _client()
    if client is None:
        return 2
    path = (f"/api/pool/leases/{args.id}/{args.command}"
            if args.target == "lease" else f"/api/pool/jobs/{args.id}/skip")
    try:
        out = client.post(path, {"reason": args.reason} if args.reason else {})
    except daemon_client.DaemonClientError as exc:
        print(f"claunch window pool: {exc}", file=sys.stderr)
        return 1
    if args.json:
        import json

        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    lease, job = out.get("lease") or {}, out.get("job") or {}
    line = f"{out.get('action')}: "
    if lease:
        line += f"lease {lease.get('lease_id')} is {lease.get('state')}"
    if job:
        line += (", " if lease else "") + f"job {job.get('job_id')} is {job.get('state')}"
    print(line)
    return 0


#: Seconds between reads of ``--follow``.
FOLLOW_EVERY = 2.0


def _log_get(client, path: str, **query):
    from urllib.parse import urlencode

    query = {k: v for k, v in query.items() if v is not None}
    return client.get(path + ("?" + urlencode(query) if query else ""))


def _print_chunk(chunk: dict, asked: Optional[int]) -> int:
    """Write a chunk's text; a hole before it (trimmed by the retention
    limit) is said. The offset to read from next."""
    if asked is not None and chunk.get("start", 0) > asked:
        sys.stdout.write(f"[{chunk['start'] - asked} bytes no longer kept]\n")
    sys.stdout.write(chunk.get("text") or "")
    sys.stdout.flush()
    return int(chunk.get("end") or 0)


def _cmd_pool_log(args) -> int:
    """A lease's output by phase, while it runs and after (claunch-i5bqz.26)."""
    import json
    import time

    client = _client()
    if client is None:
        return 2
    path = f"/api/pool/leases/{args.id}/log"
    try:
        if args.phase:
            doc = _log_get(client, path, phase=args.phase, offset=args.offset)
            if args.json and not args.follow:
                print(json.dumps(doc, ensure_ascii=False, indent=1))
                return 0
            offsets = {args.phase: _print_chunk(doc["chunk"], args.offset)}
        else:
            doc = _log_get(client, path)
            if args.json and not args.follow:
                print(json.dumps(doc, ensure_ascii=False, indent=1))
                return 0
            offsets = {}
            for tail in doc.get("tails") or []:
                print(f"== {tail['phase']} ({tail.get('size', 0)} bytes"
                      + (f", {tail['dropped']} dropped" if tail.get("dropped") else "") + ") ==")
                offsets[tail["phase"]] = _print_chunk(tail, None)
            if not doc.get("tails"):
                print(f"(no output yet; the lease is {doc.get('state') or 'unknown here'})")
        shown = args.phase or (list(offsets)[-1] if offsets else None)
        while args.follow:
            more = False
            for item in doc.get("phases") or []:
                phase = item["phase"]
                if args.phase and phase != args.phase:
                    continue
                if item.get("size", 0) <= offsets.get(phase, 0):
                    continue
                if phase != shown:
                    print(f"== {phase} ==")
                    shown = phase
                chunk = _log_get(client, path, phase=phase, offset=offsets.get(phase, 0))["chunk"]
                offsets[phase] = _print_chunk(chunk, offsets.get(phase, 0))
                more = True
            if not more and doc.get("state") != "active":
                break
            if not more:
                time.sleep(FOLLOW_EVERY)
            doc = _log_get(client, path, limit=1024)
    except daemon_client.DaemonClientError as exc:
        print(f"claunch window pool log: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def _cmd_pool_worker_log(args) -> int:
    """A worker process's own log as its daemon keeps it (claunch-i5bqz.26)."""
    import json
    import time

    client = _client()
    if client is None:
        return 2
    path = f"/api/pool/workers/{args.id}/log"
    try:
        doc = _log_get(client, path, offset=args.offset)
        if args.json and not args.follow:
            print(json.dumps(doc, ensure_ascii=False, indent=1))
            return 0
        offset = _print_chunk(doc["chunk"], args.offset)
        while args.follow:
            chunk = _log_get(client, path, offset=offset)["chunk"]
            if chunk.get("end", 0) > offset or chunk.get("start", 0) > offset:
                offset = _print_chunk(chunk, offset)
            else:
                time.sleep(FOLLOW_EVERY)
    except daemon_client.DaemonClientError as exc:
        print(f"claunch window pool worker-log: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def register(sub) -> None:
    p_window = sub.add_parser(
        "window",
        help="the machine's measurement window: who may run tests right now",
    )
    wsub = p_window.add_subparsers(dest="window_command", required=True)

    p = wsub.add_parser("status", help="who holds the window and who waits")
    p.set_defaults(func=_cmd_status)

    p = wsub.add_parser(
        "acquire",
        help="ask for the window (exit 1 = held by someone else, 2 = cannot ask)",
    )
    p.add_argument(
        "--class",
        dest="cls",
        choices=["sweep", "targeted", "heavy"],
        default="sweep",
        help="sweep = a full-suite run, exclusive (default); targeted = a "
        "nodeid-selected run, shared up to the cap",
    )
    p.add_argument(
        "--wait",
        type=float,
        nargs="?",
        const=5400.0,  # test_window.DEFAULT_WAIT
        default=0.0,
        metavar="SECONDS",
        help="queue and wait (default with no value: up to 90 minutes, the "
        "daemon's window_max_wait cuts a longer wait; omitted: ask once)",
    )
    p.add_argument("--label", help="what the window is being used for")
    p.add_argument("--priority", type=int, default=0,
                   help="queue priority; negative values run behind normal tests")
    p.add_argument(
        "--session",
        help="holder name (default: $CLAUNCH_SESSION; empty = a manual, "
        "pid-tracked hold)",
    )
    p.add_argument(
        "--workers",
        type=int,
        metavar="N",
        help="the xdist width this run wants; the grant never exceeds it "
        "(default: the class ceiling)",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="operator only: grant now, past every cap, budget and "
        "exclusivity rule (refused inside a managed session)",
    )
    p.set_defaults(func=_cmd_acquire)

    p = wsub.add_parser(
        "run",
        help="run one command under a grant: wait for the window, run, release "
        "(for tests that do not take the window themselves)",
    )
    p.add_argument("--class", dest="cls", choices=["sweep", "targeted", "heavy"],
                   default="targeted",
                   help="targeted (default) shares the window up to the cap; "
                   "sweep runs alone; heavy = a heavy non-pytest run (UBT, "
                   "gen_dts, headless, PIE, GTest) in its own lane of "
                   "window_heavy_cap (default 1)")
    p.add_argument("--wait", type=float, default=5400.0,  # test_window.DEFAULT_WAIT
                   metavar="SECONDS",
                   help="how long to queue for the grant (default 5400; the "
                   "daemon's window_max_wait cuts a longer wait)")
    p.add_argument("--label", help="what runs (default: the command line)")
    p.add_argument("--workers", type=int, metavar="N",
                   help="the parallel width the command uses (default: the class "
                   "ceiling); the grant's width is in $CLAUNCH_WINDOW_ADVISORY_N")
    p.add_argument("--defer-aware", action="store_true",
                   help="accepted for compatibility: a person can defer this "
                   "run from the window (on by default since claunch-tp3ih.1; "
                   "claunch-az237.8.1). On a defer this process exits 75 and "
                   "the command runs to the end in a runner that writes its "
                   "exit to a done file")
    p.add_argument("--no-setup", action="store_true",
                   help="do not check or prepare the tree first (daemon.window_setup, "
                   "claunch-fdb2r)")
    p.add_argument("--no-lend", action="store_true",
                   help="wait for this machine's window: the request is never lent to "
                   "the worker pool or a peer (claunch-yoqw5)")
    p.add_argument("--detach", action="store_true",
                   help="hand the run to the daemon and print its id at once: it waits, "
                   "runs and keeps its result past a daemon restart or this session's "
                   "harness exiting; `claunch window wait <id>` follows it (claunch-0wuyj)")
    p.add_argument("command", nargs=argparse.REMAINDER,
                   help="-- then the command and its arguments")
    p.set_defaults(func=_cmd_run)

    p = wsub.add_parser(
        "wait",
        help="take a waiting `window run` request of this session back by id and run "
        "its command in its cwd, or show the result of one that ended (claunch-yoqw5)",
    )
    p.add_argument("request_id", help="the request (the open window lines of a "
                   "reminder, or the candidates `window run` printed), or a detached "
                   "run's wd- id")
    p.add_argument("--wait", type=float, default=5400.0, metavar="SECONDS",
                   help="how long to queue for the grant (default 5400)")
    p.set_defaults(func=_cmd_wait)

    p = wsub.add_parser(
        "setup",
        help="check a work tree against its last setup and prepare it when it changed "
        "(.claunch/pool.yaml, else the lockfile rule); what window run does first "
        "when daemon.window_setup is on",
    )
    p.add_argument("tree", nargs="?", default=".", help="the work tree (default: here)")
    p.add_argument("--json", action="store_true",
                   help="end with one JSON line: {status, reason}")
    p.set_defaults(func=_cmd_setup)

    p = wsub.add_parser(
        "refs",
        help="the measuring refs of window requests (refs/claunch/window/*, "
        "refs/claunch/pool/*): list them, and clean up the orphans; "
        "--preview reads the landing preview refs instead",
    )
    p.add_argument("--all", action="store_true", help="also list the live ones")
    p.add_argument("--clean", action="store_true",
                   help="delete the orphans (a dry run unless --apply; a person's, "
                   "refused inside a managed session)")
    p.add_argument("--apply", action="store_true", help="with --clean: really delete")
    p.add_argument("--preview", action="store_true",
                   help="read refs/claunch/preview/* (landing previews nothing used "
                   "to reclaim) instead of the window/pool refs")
    p.add_argument("--older-than", type=float, metavar="DAYS",
                   help=f"with --preview: only refs whose commit is at least this "
                   f"many days old (default: {PREVIEW_DEFAULT_OLDER_THAN:g})")
    p.add_argument("--repo", metavar="PATH",
                   help="with --preview: the repository to read (default: here)")
    p.set_defaults(func=_cmd_refs)

    p = wsub.add_parser("release", help="hand a grant back")
    p.add_argument("--grant-id", help="the grant to release (default: all of "
                                      "this session's)")
    p.add_argument("--session", help="whose grants (default: $CLAUNCH_SESSION)")
    p.set_defaults(func=_cmd_release)

    p = wsub.add_parser("cancel", help="withdraw a waiting request")
    p.add_argument("--grant-id", help="the waiting request to withdraw (default: "
                                      "all of this session's)")
    p.add_argument("--session", help="whose waiting requests (default: $CLAUNCH_SESSION)")
    p.set_defaults(func=_cmd_cancel)

    p = wsub.add_parser(
        "prioritize",
        help="operator only: move a waiting request up the queue (refused "
        "inside a managed session)",
    )
    p.add_argument("grant_id", help="the waiting request (ids: `claunch window status`)")
    p.add_argument(
        "--priority",
        type=int,
        help="explicit priority; higher goes first, 0 is the default, negative "
        "demotes (omitted: to the top)",
    )
    p.set_defaults(func=_cmd_prioritize)

    p = wsub.add_parser(
        "force",
        help="operator only: grant a waiting request now, past every limit "
        "(refused inside a managed session)",
    )
    p.add_argument("grant_id", help="the waiting request (ids: `claunch window status`)")
    p.set_defaults(func=_cmd_force)

    p = wsub.add_parser(
        "limits",
        help="the test window's limits (caps, widths, worker budget); "
        "--set/--clear are operator only and work on the main daemon",
    )
    p.add_argument(
        "--set", action="append", metavar="NAME=VALUE",
        help="override one limit, e.g. --set worker_budget=8 (repeatable)",
    )
    p.add_argument(
        "--clear", action="append", metavar="NAME",
        help="drop an override so the config default applies again (repeatable)",
    )
    p.add_argument("--json", action="store_true", help="the API answer as JSON")
    p.set_defaults(func=_cmd_limits)

    p = wsub.add_parser(
        "history",
        help="test runs the window granted: wait, hold, result, and statistics "
        "(the daemon keeps 7 days of this log and drops older entries)",
    )
    p.add_argument("--days", type=float, help="look back this many days (at most 7)")
    p.add_argument("--class", dest="cls", choices=["sweep", "targeted", "heavy"])
    p.add_argument("--session", help="only this holder session")
    p.add_argument("--limit", type=int, default=20, help="entries to list (default 20)")
    p.add_argument("--json", action="store_true", help="the API answer as JSON")
    p.set_defaults(func=_cmd_history)

    p = wsub.add_parser(
        "leftovers",
        help="processes a memory reclaim left running (they keep new sweeps and "
        "heavy runs out until they end or their record is cleared)",
    )
    p.add_argument(
        "--clear", metavar="GRANT", default="",
        help="clear the leftover record of GRANT (or 'all'): the way out when a "
        "process cannot be ended; does not end processes",
    )
    p.add_argument("--json", action="store_true", help="the leftovers as JSON")
    p.set_defaults(func=_cmd_leftovers)

    p = wsub.add_parser(
        "pool",
        help="the test worker pool's running leases and waiting jobs, and "
        "stopping one that is stuck (a person's; a session is refused)",
    )
    poolsub = p.add_subparsers(dest="pool_command", required=True)
    pp = poolsub.add_parser("leases", help="what runs now and what waits, with "
                                           "how long since the worker last reported")
    pp.add_argument("--json", action="store_true", help="the API answer as JSON")
    pp.set_defaults(func=_cmd_pool_leases)
    pp = poolsub.add_parser(
        "lease",
        help="stop a running lease: return (back to the window queue, this worker "
        "kept off it), skip (back to the queue, an attempt more), reject (run it here)",
    )
    pp.add_argument("id", help="the lease id (`claunch window pool leases`)")
    pp.add_argument("command", choices=["return", "skip", "reject"])
    pp.add_argument("--reason", help="why; kept on the lease with who did it")
    pp.add_argument("--json", action="store_true", help="the API answer as JSON")
    pp.set_defaults(target="lease", func=_cmd_pool_stop)
    pp = poolsub.add_parser("job", help="skip a job no worker has taken yet")
    pp.add_argument("id", help="the job id (`claunch window pool leases`)")
    pp.add_argument("command", choices=["skip"])
    pp.add_argument("--reason", help="why; kept on the job with who did it")
    pp.add_argument("--json", action="store_true", help="the API answer as JSON")
    pp.set_defaults(target="job", func=_cmd_pool_stop)
    pp = poolsub.add_parser(
        "log",
        help="a lease's output by phase (fetching, checkout, setup, testing, "
        "reporting), running or finished within the retention limit")
    pp.add_argument("id", help="the lease id (`claunch window pool leases`)")
    pp.add_argument("--phase", choices=["fetching", "checkout", "setup", "testing", "reporting"],
                    help="one phase; without it, the newest part of each")
    pp.add_argument("--offset", type=int, help="with --phase: from this byte (default: the newest part)")
    pp.add_argument("--follow", "-f", action="store_true",
                    help="keep printing new output until the lease ends")
    pp.add_argument("--json", action="store_true", help="the API answer as JSON")
    pp.set_defaults(func=_cmd_pool_log)
    pp = poolsub.add_parser(
        "worker-log",
        help="a worker process's own log: registration, heartbeat failures, "
        "policy decisions, errors")
    pp.add_argument("id", help="the worker id (the WORKER screen, /api/pool)")
    pp.add_argument("--offset", type=int, help="from this byte (default: the newest part)")
    pp.add_argument("--follow", "-f", action="store_true", help="keep printing what comes")
    pp.add_argument("--json", action="store_true", help="the API answer as JSON")
    pp.set_defaults(func=_cmd_pool_worker_log)

    p = wsub.add_parser("guard", help=argparse.SUPPRESS)   # the PreToolUse hook; not for people
    p.set_defaults(func=_cmd_guard)
    p = wsub.add_parser("kill-guard", help=argparse.SUPPRESS)   # the pkill/killall hook; not for people
    p.set_defaults(func=_cmd_kill_guard)
