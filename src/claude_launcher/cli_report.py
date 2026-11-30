"""``claunch report ...`` — the round report a session leaves behind.

A session ending a round writes one HTML page and the daemon indexes it under
the session's name. This command is the whole interface to that: ``path`` says
where to write, ``save`` takes a page written elsewhere, ``ls`` shows what a
session has left, and ``check`` is the exit code a workflow's ``verify`` can
gate on, and ``stamp`` fills a written page's landing-status line once the
round's landing is known (claunch-1uvx5.6). See :mod:`claude_launcher.reports`
for the naming and location rules and why they are what they are.

``--name <purpose>`` turns any of them from the round report to an *artifact*:
a page filed the same way for any purpose, at any point of a round. Without
it, ``path``/``save`` mean the round report and ``check`` asks only about the
round report, so an artifact filed mid-round cannot pass the wrapup gate.

Every subcommand defaults ``--session`` to ``$CLAUNCH_SESSION``, so inside a
claunch session none of them needs an argument.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

from . import reports
from .daemon import paths


def _run_scope() -> str:
    """The session name a cflow run here is keyed to, if exactly one is.

    The last resort of :func:`_session`, and it exists for one concrete case:
    ``claunch report check`` is written to be a workflow's ``verify``. The
    engine runs a verify with the MCP server's environment, where
    ``CLAUNCH_SESSION`` is set — but a *human* advancing the same run from
    their own shell (``claunch cflow next``) runs that same command without
    it, and a verify that failed only because a person pressed the button
    would be a gate on the wrong thing. Resolution order matches
    ``claunch cflow``'s own (``cli_cflow._resolve_run``): flag, env, then the
    directory's single run. More than one run here is ambiguity, so it is
    declined rather than guessed.
    """
    try:
        from .cflow import state as cflow_state
    except Exception:
        return ""
    here = Path(cflow_state.resolve_cwd())
    for cwd in (here, *here.parents):
        scopes = cflow_state.scopes_in(str(cwd))
        if len(scopes) == 1:
            return scopes[0]
        if scopes:
            return ""
    return ""


def _session(args: argparse.Namespace) -> str:
    name = (
        getattr(args, "session", None)
        or os.environ.get("CLAUNCH_SESSION")
        or _run_scope()
        or ""
    ).strip()
    if not name:
        raise reports.ReportError(
            "no session: run this inside a claunch session (CLAUNCH_SESSION is "
            "set there) or name one with --session <name>"
        )
    return reports.check_session(name)


def _cmd_path(args: argparse.Namespace) -> int:
    path = reports.target(
        _session(args), args.issue, new=args.new, name=args.name,
        since=reports.parse_since(args.since),
    )
    print(path)
    return 0


def _cmd_save(args: argparse.Namespace) -> int:
    dest = reports.save(
        _session(args), Path(args.file), args.issue, new=args.new, name=args.name,
        since=reports.parse_since(args.since),
    )
    print(dest)
    return 0


def _print_rows(rows: List[dict]) -> None:
    for row in rows:
        issue = row["issue"] or "-"
        name = row.get("name") or "(round)"
        print(
            f"{row['at']}  {row['session']:<10}  {issue:<16}  {name:<16}  "
            f"{row['size']:>7}B  {row['path']}"
        )


def _by_name(rows: List[dict], name: Optional[str]) -> List[dict]:
    """Narrow rows to one artifact name; no name leaves every row."""
    name = reports.check_name(name)
    if not name:
        return rows
    return [r for r in rows if r.get("name") == name]


def _cmd_ls(args: argparse.Namespace) -> int:
    """What is on disk: one session's reports, or one issue's across all of them.

    ``--issue`` deliberately does *not* resolve a session first. It is the
    lookup a person makes when the session is the part they no longer have —
    a closed issue, its round finished days ago, the pane long gone — so
    requiring ``$CLAUNCH_SESSION`` or ``--session`` would refuse exactly the
    question it exists to answer.
    """
    if args.issue and not getattr(args, "session", None):
        rows = _by_name(reports.for_issue(args.issue), args.name)
        if args.json:
            print(json.dumps({"issue": args.issue, "reports": rows}, indent=2))
            return 0
        if not rows:
            print(f"no report for issue {args.issue} in {paths.reports_root()}")
            return 0
        _print_rows(rows)
        return 0

    session = _session(args)
    rows = _by_name(reports.listing(session), args.name)
    if args.issue:
        want = reports.issue_slug(args.issue)
        rows = [r for r in rows if reports.issue_slug(r["issue"]) == want]
    if args.json:
        print(json.dumps({"session": session, "reports": rows}, indent=2))
        return 0
    if not rows:
        where = reports.dir_for(session)
        forr = f" for issue {args.issue}" if args.issue else ""
        print(f"{session}: no report yet{forr} ({where})")
        return 0
    _print_rows(rows)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    """Exit 0 only if this session has left a readable report.

    Written to be a ``verify``: the failure is printed with the command that
    fixes it, because the agent that trips this gate reads the output and
    nothing else. Note what it does *not* claim — the check is per session,
    not per run. That is exact for improv-worker (one session, one round) and
    would need a run id in the filename to be exact for a workflow that loops.

    Without ``--name`` only round reports count: an artifact filed earlier in
    the round is a different page and says nothing about how the round ended.
    """
    session = _session(args)
    name = reports.check_name(getattr(args, "name", None))
    rows = reports.listing(session)
    rows = _by_name(rows, name) if name else reports.round_reports(rows)
    if args.issue:
        want = reports.issue_slug(args.issue)
        rows = [r for r in rows if reports.issue_slug(r["issue"]) == want]
    if rows:
        row = rows[0]
        print(f"report ok: {row['path']} ({row['size']}B, issue {row['issue'] or '-'})")
        return 0
    where = reports.dir_for(session)
    for_issue = f" for issue {args.issue}" if args.issue else ""
    what = f"artifact {name!r}" if name else "round report"
    print(
        f"no {what}{for_issue} for {session} in {where}\n"
        f"  write one: claunch report path"
        + (f" --issue {args.issue}" if args.issue else "")
        + (f" --name {name}" if name else "")
        + " prints the file to create,\n"
        f"  or hand over a page written elsewhere: claunch report save <file.html>\n"
        f"  it must be real HTML and at least {reports.MIN_BYTES} bytes — an empty "
        "file at the right path is not a report",
        file=sys.stderr,
    )
    return 1


#: ``report stamp`` exit code when there is nothing to stamp (no page path, no
#: status text, or the page is gone). Not 1: a workflow runs ``stamp`` as a
#: wait probe, where 1 means "not yet" and would poll again for an answer that
#: will not change.
STAMP_NOTHING = 3


def _run_value(env_name: str, key: str) -> str:
    """One field of a cflow v2 data value the engine put in the probe's
    environment as JSON (``CFLOW_DATA_<NAME>``)."""
    raw = os.environ.get(env_name) or ""
    try:
        doc = json.loads(raw) if raw else None
    except ValueError:
        return ""
    if not isinstance(doc, dict):
        return ""
    value = doc.get(key)
    return value.strip() if isinstance(value, str) else ""


def _cmd_stamp(args: argparse.Namespace) -> int:
    """Fill the landing-status line of a written round report.

    ``--from-run`` reads both halves from the cflow v2 run that runs this
    command as a probe: the page path from ``CFLOW_DATA_ROUND_REPORT`` (what
    the report procedure returned) and the line from ``CFLOW_DATA_ROUND_CLOSE``
    (the wrapup report's ``landing`` field). ``--path``/``--text`` override
    either half.
    """
    path = args.path or (_run_value("CFLOW_DATA_ROUND_REPORT", "path") if args.from_run else "")
    text = args.text or (_run_value("CFLOW_DATA_ROUND_CLOSE", "landing") if args.from_run else "")
    if not path:
        print("nothing to stamp: no report path (the round wrote no page)", file=sys.stderr)
        return STAMP_NOTHING
    if not text:
        print("nothing to stamp: no landing-status text", file=sys.stderr)
        return STAMP_NOTHING
    if not Path(path).is_file():
        print(f"nothing to stamp: {path} does not exist", file=sys.stderr)
        return STAMP_NOTHING
    if not text.startswith("착지 상태"):
        text = f"착지 상태: {text}"
    how = reports.stamp_landing(Path(path), text)
    print(f"stamped ({how}): {path}: {text}")
    return 0


def check_main(argv: Optional[List[str]] = None) -> int:
    """``report check`` without building the whole CLI — the gate's entry point.

    ``tools/report_check.py`` calls this rather than :func:`cli.main`, and the
    difference is not style. A gate runs under ``uv run --no-sync``, which is a
    promise never to populate the worktree's ``.venv``; in a worktree nobody
    synced by hand, the only packages that exist are the standard library and
    this checkout's own ``src``. :func:`cli.main` builds every subparser, and
    one of them imports :mod:`claude_launcher.harnesses`, which imports
    ``yaml`` — so routing the gate through it fails with
    ``ModuleNotFoundError: No module named 'yaml'`` (measured) before it ever
    reaches the check. Everything reached from here is standard library plus
    :mod:`claude_launcher.reports`, so the gate holds on a bare interpreter.

    Same flags and same exit codes as ``claunch report check``: 0 when a
    readable report exists, 1 when it does not, 2 when the session cannot be
    named.
    """
    parser = argparse.ArgumentParser(
        prog="report check",
        description="exit 0 only if this session has left a readable round report",
    )
    parser.add_argument(
        "--session", help="session name (default: $CLAUNCH_SESSION)"
    )
    parser.add_argument("--issue", help="require the report to be for this issue")
    parser.add_argument(
        "--name", help="check this artifact instead of the round report"
    )
    args = parser.parse_args(argv)
    args.report_func = _cmd_check
    return _cmd(args)


def _cmd(args: argparse.Namespace) -> int:
    try:
        return args.report_func(args)
    except reports.ReportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def register(sub) -> None:
    p = sub.add_parser(
        "report",
        help="a session's round report or artifact (HTML), where the daemon indexes it",
        description=(
            "One HTML page per round, written to "
            "<daemon dir>/reports/<session>/<UTC stamp>-<issue>.html and served "
            "by the daemon at /api/sessions/<session>/reports/<file>. Outside "
            "every repository, so writing one never dirties a working tree. "
            "With --name, an artifact for any purpose is filed the same way as "
            "<UTC stamp>-<issue>--<name>.html; with no issue (no board), the "
            "issue half is 'no-issue' and the page is found through the session "
            "and the Reports page."
        ),
    )
    rsub = p.add_subparsers(dest="report_command", required=True)

    p_path = rsub.add_parser(
        "path",
        help="print the file this session's report should be written to",
        description=(
            "Idempotent: asking twice for the same session and issue returns "
            "the same file, so revising a report overwrites it instead of "
            "leaving two half-reports behind. --since <round start> keeps a "
            "later round from getting an earlier round's file back: only a "
            "file stamped at or after that time is reused. --new forces a "
            "fresh one."
        ),
    )
    p_path.add_argument("--issue", help="board issue id this round is for")
    p_path.add_argument(
        "--new", action="store_true",
        help="mint a new file even if one already exists for this issue",
    )
    p_path.add_argument(
        "--since",
        help=(
            "the round's start (ISO 8601): reuse only a file stamped at or "
            "after it, so an earlier round's report is never overwritten"
        ),
    )
    p_path.set_defaults(report_func=_cmd_path)

    p_save = rsub.add_parser(
        "save", help="copy an HTML file into the indexed location"
    )
    p_save.add_argument("file", help="the .html page to file as this round's report")
    p_save.add_argument("--issue", help="board issue id this round is for")
    p_save.add_argument("--new", action="store_true", help="do not reuse an existing file")
    p_save.add_argument(
        "--since",
        help=(
            "the round's start (ISO 8601): reuse only a file stamped at or "
            "after it, so an earlier round's report is never overwritten"
        ),
    )
    p_save.set_defaults(report_func=_cmd_save)

    p_ls = rsub.add_parser(
        "ls", aliases=["list"],
        help="list a session's reports, or an issue's across every session",
        description=(
            "With no --issue, this session's reports. With --issue and no "
            "--session, every session's report for that issue — the lookup for "
            "a closed issue whose session is gone. With both, one session's "
            "reports narrowed to that issue."
        ),
    )
    p_ls.add_argument("--issue", help="board issue id to look up")
    p_ls.add_argument("--json", action="store_true", help="machine-readable output")
    p_ls.set_defaults(report_func=_cmd_ls)

    p_check = rsub.add_parser(
        "check",
        help="exit 0 only if this session has left a readable report (for verify)",
    )
    p_check.add_argument("--issue", help="require the report to be for this issue")
    p_check.set_defaults(report_func=_cmd_check)

    p_stamp = rsub.add_parser(
        "stamp",
        help="fill a written report's landing-status line (data-claunch-landing)",
        description=(
            "Replace the text of the page's element marked data-claunch-landing "
            "(or insert that line after <body>) and change nothing else. A "
            "workflow runs it after the round closes, so a report written while "
            "the round waited for its landing still ends with the landing's "
            "outcome. Exit 0 stamped, 3 nothing to stamp, 2 error."
        ),
    )
    p_stamp.add_argument("--path", help="the report file (default with --from-run: the run's round_report.path)")
    p_stamp.add_argument("--text", help="the status line (default with --from-run: the wrapup's landing field)")
    p_stamp.add_argument(
        "--from-run", action="store_true",
        help="read the path and the line from the cflow v2 probe environment "
        "(CFLOW_DATA_ROUND_REPORT, CFLOW_DATA_ROUND_CLOSE)",
    )
    p_stamp.set_defaults(report_func=_cmd_stamp, func=_cmd)

    for parser in (p_path, p_save, p_ls, p_check):
        parser.add_argument(
            "--session", help="session name (default: $CLAUNCH_SESSION)"
        )
        parser.add_argument(
            "--name",
            help=(
                "artifact purpose name (e.g. design-note): a page filed for any "
                "purpose, kept apart from the round report. Omit for the round "
                "report"
            ),
        )
        parser.set_defaults(func=_cmd)
