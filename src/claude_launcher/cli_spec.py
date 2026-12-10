"""``claunch spec ...`` — check, plan and import a work spec.

``check``, ``preview`` and ``plan`` have no side effects: they print the
validator's errors (with the YAML line each is about), the sessions and work
the spec describes, or the ordered actions an import would take -- ``plan``
reads the board to mark each issue and dependency new or existing
(:func:`workspec_import.mark_board`). ``import`` runs them
(:mod:`claude_launcher.workspec_import`). ``delete`` removes an imported
spec's issues from the board through the daemon's epic manager route
(:mod:`claude_launcher.spec_delete`). The format is ``docs/work-spec.md``.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional
from pathlib import Path

from . import workspec, workspec_import


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise workspec.SpecError(f"cannot read {path}: {exc}") from None


def _load(path: str) -> dict:
    return workspec.load(_read(path))


def _drops(args: argparse.Namespace) -> list:
    return list(getattr(args, "drop_edge", None) or [])


def _dropped_lines(path: str, text: str, dropped: list) -> list:
    """One line per ``--drop-edge`` edge, at the ``blocked_by`` line of the
    spec it leaves out: ``<file>:<line>: dropped: issues.<a>.blocked_by: <b>``."""
    errs = [f"issues.{a}.blocked_by: {b}" for a, b in dropped]
    lines = workspec.locate(text, errs) if text else [None] * len(errs)
    return [(f"{path}:{line}: " if line else "") + f"dropped: {e}"
            for e, line in zip(errs, lines)]


def _cmd_check(args: argparse.Namespace) -> int:
    """Each error as ``<file>:<line>: <error>`` (the line the error is
    about, :func:`workspec.locate`), so an editor or an agent jumps to it.
    ``--drop-edge`` checks the spec without those ``blocked_by`` lines and
    names each one it left out (claunch-8ue0a)."""
    text = ""
    dropped: list = []
    try:
        text = _read(args.file)
        doc, dropped = workspec.drop_edges(workspec.load(text), _drops(args))
        errs = workspec.validate(doc)
    except workspec.SpecError as exc:
        errs = str(exc).split("\n") if text else [str(exc)]
    for e, line in zip(errs, workspec.locate(text, errs) if text else
                       [None] * len(errs)):
        print(f"{args.file}:{line}: {e}" if line else e)
    for line in _dropped_lines(args.file, text, dropped):
        print(line)
    if not errs:
        print("ok")
    return 1 if errs else 0


def _cmd_preview(args: argparse.Namespace) -> int:
    """The sessions and the work a valid spec describes (no writes, no
    leader choice): :func:`workspec.preview`."""
    try:
        doc = _load(args.file)
    except workspec.SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    errs = workspec.validate(doc)
    if errs:
        print(f"error: {len(errs)} problem(s); run claunch spec check "
              f"{args.file}", file=sys.stderr)
        return 2
    view = workspec.preview(doc)
    if args.json:
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return 0
    print("sessions:")
    for s in view["sessions"]:
        role = " + ".join([s["role"], *s["subroles"]])
        extra = (f" queue={','.join(s['queue'])}" if s["queue"] else "") + \
                (f" reviews={','.join(s['reviews'])}" if s["reviews"] else "")
        name = s["id"] + (f" ({s['mode']})" if s["kind"] == "leader" else "")
        print(f"  {'  ' * s['depth']}{name:24} {s['kind']:9} {role:16} "
              f"{s['workflow'] or '-'}{extra}")
    print("tasks (wave = start order by blocked_by):")
    for t in sorted(view["tasks"], key=lambda t: (t["wave"], t["priority"])):
        extra = (f" after={','.join(t['blocked_by'])}" if t["blocked_by"]
                 else "") + \
                (f" waits={','.join(t['gated_by'])}" if t["gated_by"] else "")
        print(f"  {t['wave']}  {t['key']:16} {t['type']:7} P{t['priority']} "
              f"{t['assignee'] or '-':12} {t['title']}{extra}")
    return 0


#: ``spec plan --diff`` could not read the board, so it cannot say what is
#: new. 2 is an invalid spec and 3 a permission refusal (``import``).
EXIT_BOARD_UNREAD = 4


def _board_backend(doc: dict) -> "workspec_import.Backend":
    """The backend ``spec plan`` reads the board through: the spec's
    workspace board via ``claunch beads``. Only its read methods are
    called (:class:`workspec_import.BoardView`); no daemon is started or
    asked, since the board reads do not go through the daemon API."""
    return workspec_import.DaemonBackend(None, workspec_import.board_dir(doc))


def _read_board(doc: dict):
    """(:class:`workspec_import.BoardView`, None) or (None, why)."""
    try:
        return workspec_import.BoardView.read(_board_backend(doc), doc), None
    except (workspec.SpecError, workspec_import.SpecImportError,
            NotImplementedError, OSError) as exc:
        return None, str(exc)


def _summary_line(summary: dict) -> str:
    i, d = summary["issues"], summary["deps"]
    line = (f"new: {i['new']} issue(s), {d['new']} dependency edge(s); "
            f"exists: {i['exists']} issue(s), {d['exists']} dependency edge(s)")
    if i["unknown"] or d["unknown"]:
        line += (f"; unknown: {i['unknown']} issue(s), "
                 f"{d['unknown']} dependency edge(s)")
    return line


def _cmd_plan(args: argparse.Namespace) -> int:
    """The actions an import would take, each issue and dep marked with
    what the board already holds (``board=new|exists|unknown``,
    claunch-3oipp). ``--diff`` prints only the new ones and a count."""
    try:
        doc, dropped = workspec.drop_edges(_load(args.file), _drops(args))
        actions = workspec.plan(doc, args.leader or "")
    except workspec.SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    gone = [{"do": "dep", "issue": a, "blocked_by": b,
             "board": workspec_import.DROPPED} for a, b in dropped]
    view, why = _read_board(doc)
    if view is None:
        print(f"note: the board was not read, so issues and dependencies are "
              f"marked unknown: {why}", file=sys.stderr)
    marked = workspec_import.mark_board(actions, view)
    summary = workspec_import.board_summary(marked)
    diff = bool(getattr(args, "diff", False))
    if diff:
        if view is None:
            print("error: --diff needs the board to tell what is new",
                  file=sys.stderr)
            return EXIT_BOARD_UNREAD
        marked = [a for a in marked if a.get("board") == workspec_import.NEW]
    if args.json:
        body = ({"actions": marked, "summary": summary, "dropped": gone}
                if diff else marked + gone)
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return 0
    for act in marked + gone:
        print(workspec_import.describe(act))
    if diff:
        print(_summary_line(summary)
              + (f"; dropped: {len(gone)} dependency edge(s)" if gone else ""))
    return 0


def _actor():
    """Who is running this CLI: the managed session's shell, or a person.

    The same reading the daemon does from the request header
    (:func:`claude_launcher.daemon.actors.env_header`), applied to the CLI so
    a managed session cannot walk around the ``permissions`` table by using
    ``claunch spec import`` instead of the HTTP route (claunch-e6iew §2/§4).
    """
    from .daemon import actors
    declared = actors.env_header()
    parsed = actors.parse_header(declared) if declared else None
    return parsed or {"kind": actors.USER, "via": actors.VIA_CLI}


def _cmd_import(args: argparse.Namespace) -> int:
    from . import permissions
    from .daemon_client import DaemonClientError, ensure_running
    allowed, why = permissions.allows("spec.import", _actor())
    if not allowed:
        print(f"error: {why}", file=sys.stderr)
        return 3
    text = ""
    try:
        text = _read(args.file)
        doc = workspec.load(text)
        # refuse before connecting
        workspec.plan(workspec.drop_edges(doc, _drops(args))[0],
                      args.leader or "")
        base = workspec_import.board_dir(doc)
    except workspec.SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    backend = workspec_import.DaemonBackend(ensure_running(), base)
    code = 0
    try:
        log = workspec_import.execute(
            doc, backend, leader_choice=args.leader or "",
            profile=args.profile or "", base_dir=base,
            drop_edges=_drops(args))
    except (workspec_import.SpecImportError, DaemonClientError) as exc:
        log = getattr(exc, "log", [])
        print(f"error: {exc}", file=sys.stderr)
        for line in _cycle_lines(args.file, text,
                                 getattr(exc, "cycle", None) or []):
            print(line, file=sys.stderr)
        if isinstance(exc, workspec_import.SpecRefused):
            print("nothing was written; rerunning the same spec refuses "
                  "again", file=sys.stderr)
        else:
            print("what ran before it is kept; rerun the same command to "
                  "continue", file=sys.stderr)
        code = 1
    proposal = None
    if code == 0 and doc.get("planner"):
        proposal = _import_proposal(backend, doc, args.profile or "")
    if args.json:
        print(json.dumps(log, ensure_ascii=False, indent=2))
    else:
        for row in log:
            print(f"{row['do']:12} {row['what']:20} {row['result']:8} "
                  f"{row['detail']}".rstrip())
    if proposal is not None:
        print(f"fleet proposal: {proposal.get('status')} — {proposal.get('why')}",
              file=sys.stderr if args.json else sys.stdout)
    return code


def _cycle_lines(path: str, text: str, cycle: list) -> list:
    """The spec lines of a refused cycle (claunch-8ue0a), each at its YAML
    line: ``<file>:<line>: issues.<a>.blocked_by: <b> (spec|board ...)``."""
    errs = [f"issues.{e['from']}.blocked_by: {e['to']}" for e in cycle
            if e.get("in_spec")]
    lines = iter(workspec.locate(text, errs) if text else [None] * len(errs))
    out = []
    for e in cycle:
        if not e.get("in_spec"):
            continue
        line = next(lines)
        where = (f"spec edge; --drop-edge {e['from']}:{e['to']}"
                 if e["source"] == "spec" else
                 f"on the board too ({e['from_id']} blocked by {e['to_id']})")
        out.append((f"{path}:{line}: " if line else "")
                   + f"issues.{e['from']}.blocked_by: {e['to']} ({where})")
    return out


def _import_proposal(backend, doc: dict, profile: str) -> Optional[dict]:
    """The Fleet proposal a milestone spec's import ends with
    (claunch-dwwyx): the daemon files it, as it does for an import on
    the 명세 import modal. A daemon that cannot answer leaves the import as it is."""
    from .daemon_client import DaemonClientError
    try:
        reply = backend.client.post("/api/fleet/import-proposal", {
            "name": doc.get("name"), "workspace": doc.get("workspace") or "",
            "project": doc.get("project") or "", "profile": profile})
    except (DaemonClientError, OSError) as exc:
        return {"status": "refused", "why": f"the daemon did not answer: {exc}"}
    return (reply or {}).get("fleet_proposal") if isinstance(reply, dict) else None


#: Seconds ``spec delete`` waits for the daemon: the deletion reads the whole
#: board twice, exports the set and deletes it, each a ``claunch beads`` fork.
DELETE_TIMEOUT = 600.0


def _cmd_delete(args: argparse.Namespace) -> int:
    """``claunch spec delete <name> --workspace <ws>``: the Fleet epic
    manager's 「에픽 삭제」 (claunch-0h6d4) from a shell. Without ``--yes``
    it prints the preview and changes nothing; with it the daemon deletes
    (the same route, so the same refusals, record and Fleet cleanup)."""
    from . import permissions
    from .daemon_client import DaemonClientError, ensure_running
    if args.yes:
        allowed, why = permissions.allows("spec.import", _actor())
        if not allowed:
            print(f"error: {why}", file=sys.stderr)
            return 3
    from urllib.parse import quote
    route = f"/api/fleet/epics/{quote(args.name, safe='')}/"
    body = {"workspace": args.workspace, "allow_outside": bool(args.allow_outside)}
    client = ensure_running()
    try:
        if args.yes:
            reply = client.post(route + "delete", {**body, "confirm": args.name},
                                timeout=DELETE_TIMEOUT)
        else:
            reply = client.post(route + "delete-preview", body, timeout=DELETE_TIMEOUT)
    except DaemonClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(reply, ensure_ascii=False, indent=2))
        return 0
    if args.yes:
        print(f"deleted {reply.get('count')} issue(s) of spec {args.name}; "
              f"record: {reply.get('record')}")
        if reply.get("remaining"):
            print(f"still on the board: {', '.join(reply['remaining'])}")
            return 1
        fl = reply.get("fleet") or {}
        if fl.get("declined"):
            print(f"declined proposals: {', '.join(fl['declined'])}")
        if fl.get("queue_ended"):
            print(f"queue rows failed: {', '.join(fl['queue_ended'])}")
        return 0
    p = reply.get("preview") or {}
    st = p.get("by_status") or {}
    print(f"spec {args.name}: {p.get('count', 0)} issue(s), epic {p.get('epic') or '-'}")
    print("  " + ", ".join(f"{k} {v}" for k, v in st.items()))
    print(f"  dependencies: {p.get('dependencies', 0)}")
    for o in p.get("outside") or []:
        print(f"  outside dependent: {o['id']} ({o['status']}) {o['title']} -> "
              f"{', '.join(o['on'])}")
    fl = p.get("fleet") or {}
    for prop in fl.get("proposals") or []:
        print(f"  fleet proposal {prop['id']} ({prop['status']}) is declined on deletion")
    reasons = [r["why"] for r in p.get("refusals") or []] + list(fl.get("blocking") or [])
    for why in reasons:
        print(f"  refused: {why}")
    if p.get("ok"):
        print(f"nothing deleted. Run again with --yes to delete "
              f"({'--allow-outside given' if args.allow_outside else 'irreversible'})")
        return 0
    return 1


def _drop_edge_arg(p) -> None:
    p.add_argument(
        "--drop-edge", action="append", default=[], metavar="FROM:TO",
        help="leave the spec's 'FROM blocked_by TO' line out (repeatable): "
             "FROM is the blocked issue's key, TO the key it waits on. An "
             "edge the spec does not have is refused; a dropped edge is "
             "printed and, on import, commented on the spec's epic")


def register(sub) -> None:
    p = sub.add_parser(
        "spec",
        help="check, plan or import a work spec (docs/work-spec.md)",
    )
    ssub = p.add_subparsers(dest="spec_cmd", required=True)

    c = ssub.add_parser("check", help="validate a work spec; exit 1 on errors")
    c.add_argument("file")
    _drop_edge_arg(c)
    c.set_defaults(func=_cmd_check)

    v = ssub.add_parser(
        "preview", help="show the sessions and work a valid spec describes")
    v.add_argument("file")
    v.add_argument("--json", action="store_true")
    v.set_defaults(func=_cmd_preview)

    for name, func, helptext in (
        ("plan", _cmd_plan, "print the actions an import would take, each issue "
                            "and dependency marked board=new|exists against "
                            "the board (no writes)"),
        ("import", _cmd_import, "create the issues, mesh and sessions a spec "
                                "describes; rerunning continues it"),
    ):
        s = ssub.add_parser(name, help=helptext)
        s.add_argument("file")
        s.add_argument(
            "--leader", default="",
            help="own | shared:<session> — overrides the spec's leader.mode "
                 "(required when it is 'ask')")
        s.add_argument("--json", action="store_true")
        _drop_edge_arg(s)
        if name == "plan":
            s.add_argument(
                "--diff", action="store_true",
                help="print only the issues and dependency edges the board "
                     "does not have yet (board=new) and a count of new and "
                     "existing ones; exit 4 when the board cannot be read")
        if name == "import":
            s.add_argument(
                "--profile", default="",
                help="profile for an own leader (a new top-level session)")
        s.set_defaults(func=func)

    d = ssub.add_parser(
        "delete",
        help="delete a spec's issues (external_ref spec:<name>:*) from its "
             "board so the name imports again; previews unless --yes")
    d.add_argument("name", help="the spec name (the epic manager's row)")
    d.add_argument("--workspace", required=True,
                   help="the registered workspace whose board holds the spec")
    d.add_argument("--yes", action="store_true",
                   help="delete (irreversible); without it only the preview runs")
    d.add_argument("--allow-outside", action="store_true",
                   help="delete even though issues outside the set depend on it "
                        "(their dependency is removed)")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=_cmd_delete)
